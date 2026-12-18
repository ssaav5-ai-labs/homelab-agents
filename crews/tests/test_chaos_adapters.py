"""Tests for the chaos runner's real adapters. No network, no cluster."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from sre_crews.chaos_runner import adapters as _ad
from sre_crews.chaos_runner.__main__ import _REQUIRED_ENV, live_ports
from sre_crews.chaos_runner.adapters import (
    GatewayJudge,
    HermesStatus,
    PromSloStatus,
    SlackReportSource,
    _is_report_text,
    _parse_decision,
    _parse_trace_lines,
)
from sre_crews.chaos_runner.fakes import REPORT_TEMPLATE
from sre_crews.inventory import (
    rank_faults,
    subtract_restarts,
)


def _rr(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Fake Kubernetes API
# ---------------------------------------------------------------------------


class _FakeCoreV1Api:
    def __init__(self, pods=None, logs=""):
        self._pods = pods or []
        self._log = logs

    def list_namespaced_pod(self, namespace, label_selector=None):
        return _FakeList(self._pods)

    def read_namespaced_pod_log(
        self, name, namespace, container=None, since_seconds=None, _preload_content=True
    ):
        return self._log


class _FakePod:
    def __init__(self, name="p1", phase="Running", ready=True, start_time=None):
        self.metadata = _FakeMeta(name)
        self.status = _FakePodStatus(phase, ready, start_time)


class _FakeMeta:
    def __init__(self, name):
        self.name = name


class _FakePodStatus:
    def __init__(self, phase, ready, start_time):
        self.phase = phase
        cond = MagicMock()
        cond.type = "Ready"
        cond.status = "True" if ready else "False"
        self.conditions = [cond]
        self.start_time = start_time


class _FakeList:
    def __init__(self, items):
        self.items = items


# ---------------------------------------------------------------------------
# Fake PromClient
# ---------------------------------------------------------------------------


class _FakeProm:
    def __init__(self, results=None):
        self._queue = list(results or [])
        self.calls: list[tuple] = []

    def query(self, expr, at=None):
        self.calls.append((expr, at))
        if self._queue:
            item = self._queue.pop(0)
            return item if isinstance(item, list) else [item]
        return []


# ---------------------------------------------------------------------------
# Fake HTTP response
# ---------------------------------------------------------------------------


class _FakeHTTPResp:
    def __init__(self, body_bytes):
        self._body = body_bytes

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def _fake_http(*responses):
    bodies = list(responses)
    idx = [0]

    def _do(req, timeout=None):
        body = bodies[idx[0] % len(bodies)]
        idx[0] += 1
        return _FakeHTTPResp(body)

    return _do


# ---------------------------------------------------------------------------
# HermesStatus
# ---------------------------------------------------------------------------


class TestHermesStatus:
    def test_parked_last_line_returns_false(self):
        log = (
            "2026-12-04 12:21:10,075 WARNING tools.mcp_tool: MCP server "
            "'lab_remediate' failed after 5 reconnection attempts, parking; "
            "will self-probe every 300s until it recovers "
            "(state: degraded \u2192 parked): ConnectError: ...\n"
        )
        api = _FakeCoreV1Api(pods=[_FakePod()], logs=log)
        hs = HermesStatus(api)
        assert not _rr(hs.lab_remediate_connected())

    def test_revived_last_line_returns_true(self):
        log = (
            "2026-12-04 12:21:10,075 WARNING tools.mcp_tool: MCP server "
            "'lab_remediate' failed after 5 reconnection attempts, parking "
            "(state: degraded \u2192 parked): ConnectError: ...\n"
            "2026-12-04 12:29:10,137 WARNING tools.mcp_tool: MCP server "
            "'lab_remediate': revived \u2014 session healthy again after parking "
            "(state: parked \u2192 connected)\n"
        )
        api = _FakeCoreV1Api(pods=[_FakePod()], logs=log)
        hs = HermesStatus(api)
        assert _rr(hs.lab_remediate_connected())

    def test_no_lines_ready_10min_returns_true(self):
        ten_min_ago = datetime.now(UTC) - timedelta(seconds=600)
        api = _FakeCoreV1Api(pods=[_FakePod(start_time=ten_min_ago)], logs="")
        assert _rr(HermesStatus(api).lab_remediate_connected())

    def test_no_lines_ready_30s_returns_false(self):
        recent = datetime.now(UTC) - timedelta(seconds=30)
        api = _FakeCoreV1Api(pods=[_FakePod(start_time=recent)], logs="")
        assert not _rr(HermesStatus(api).lab_remediate_connected())

    def test_not_ready_returns_false(self):
        api = _FakeCoreV1Api(pods=[_FakePod(ready=False)], logs="")
        assert not _rr(HermesStatus(api).lab_remediate_connected())

    def test_api_error_returns_false(self):
        class _Bad:
            def list_namespaced_pod(self, *a, **kw):
                raise OSError("fake")

        assert not _rr(HermesStatus(_Bad()).lab_remediate_connected())

    def test_no_pods_returns_false(self):
        assert not _rr(HermesStatus(_FakeCoreV1Api()).lab_remediate_connected())

    DEGRADED = (
        "2026-12-04 16:25:42,284 WARNING tools.mcp_tool: MCP server 'lab_remediate' "
        "keepalive failed, triggering reconnect (state: connected \u2192 degraded): "
        "MCPError: Session not found\n"
        "2026-12-04 16:25:42,285 WARNING tools.mcp_tool: MCP server 'lab_remediate': "
        "connection marked suspect (keepalive failed: MCPError: Session not found); "
        "next call will health-check it\n"
    )

    class _ByNamespace(_FakeCoreV1Api):
        def __init__(self, hermes_pods, sre_pods, logs):
            super().__init__(hermes_pods, logs)
            self._sre = sre_pods

        def list_namespaced_pod(self, namespace, label_selector=None):
            if namespace == "sre":
                assert label_selector == "app=lab-remediate"
                return _FakeList(self._sre)
            return _FakeList(self._pods)

    def test_degraded_counts_while_lab_remediate_ready(self):
        api = self._ByNamespace([_FakePod()], [_FakePod("lr")], self.DEGRADED)
        assert _rr(HermesStatus(api).lab_remediate_connected())

    def test_degraded_with_lab_remediate_not_ready_returns_false(self):
        api = self._ByNamespace([_FakePod()], [_FakePod("lr", ready=False)], self.DEGRADED)
        assert not _rr(HermesStatus(api).lab_remediate_connected())

    def test_degraded_with_no_lab_remediate_pod_returns_false(self):
        api = self._ByNamespace([_FakePod()], [], self.DEGRADED)
        assert not _rr(HermesStatus(api).lab_remediate_connected())


# ---------------------------------------------------------------------------
# Report parsing
# ---------------------------------------------------------------------------


class TestIsReportText:
    def test_valid(self):
        assert _is_report_text("Incident: pod\nRCA: OOM\n")

    def test_case_insensitive(self):
        assert _is_report_text("incident: pod\nrca: OOM\n")

    def test_missing_rca(self):
        assert not _is_report_text("Incident: pod\nAction: restart\n")

    def test_missing_incident(self):
        assert not _is_report_text("RCA: OOM\n")

    def test_rca_as_line_start_only(self):
        assert not _is_report_text("Some text RCA: OOM\nIncident: pod\n")

    def test_slack_code_block_and_bold(self):
        text = "```Incident: KubePodCrashLooping in chaos-lab\n*RCA:* bad flag\n```"
        assert _is_report_text(text)
        assert _parse_decision(text + "\n*Signature:* crashloop-bad-args")["reason"] == "bad flag"


class TestParseDecision:
    def test_all_fields(self):
        d = _parse_decision(REPORT_TEMPLATE)
        assert d is not None
        assert d["signature"] == "readiness failing, container running"
        assert d["action"] == "delete_pod chaos-lab/podinfo-0"
        assert d["reason"] == "readiness endpoint returned 503"
        assert d["confidence"] == "high"

    def test_partial_returns_none(self):
        assert _parse_decision("RCA: something\n") is None

    def test_empty_returns_none(self):
        assert _parse_decision("") is None


def _ts_iso(m, s):
    return f"2026-12-04T12:{m:02d}:{s:02d}+00:00"


class TestParseTraceLines:
    def test_filters_tool_call_and_ts(self):
        since = datetime(2026, 12, 4, 12, 1, 0, tzinfo=UTC)
        log_lines = [
            json.dumps(
                {
                    "event": "tool_call",
                    "tool": "t1",
                    "args": "{}",
                    "result": "ok",
                    "ts": _ts_iso(2, 0),
                }
            ),
            json.dumps({"event": "investigation", "ts": _ts_iso(3, 0)}),
            json.dumps(
                {
                    "event": "tool_call",
                    "tool": "t2",
                    "args": "{}",
                    "result": "x",
                    "ts": _ts_iso(3, 0),
                }
            ),
            json.dumps(
                {
                    "event": "tool_call",
                    "tool": "early",
                    "args": "{}",
                    "result": "x",
                    "ts": _ts_iso(0, 30),
                }
            ),
            "not json",
        ]
        result = _parse_trace_lines("\n".join(log_lines), since)
        assert len(result) == 2
        assert result[0]["tool"] == "t1"
        assert result[1]["tool"] == "t2"

    def test_non_json_ignored(self):
        assert _parse_trace_lines("garbage", datetime.now(UTC)) == []

    def test_wrong_event_ignored(self):
        log = json.dumps({"event": "other", "ts": _ts_iso(12, 0)})
        assert _parse_trace_lines(log, datetime(2026, 12, 4, tzinfo=UTC)) == []


# ---------------------------------------------------------------------------
# SlackReportSource
# ---------------------------------------------------------------------------


class TestSlackReportSource:
    def test_report_in_thread_reply(self, monkeypatch, caplog):
        prom = _FakeProm()
        hist_resp = json.dumps(
            {
                "ok": True,
                "has_more": False,
                "messages": [{"text": "chat", "ts": "1733313660.000100", "reply_count": 1}],
            }
        ).encode()
        reply_resp = json.dumps(
            {
                "ok": True,
                "has_more": False,
                "messages": [{"text": "Incident: pod\nRCA: OOM\n", "ts": "1733313660.000200"}],
            }
        ).encode()
        monkeypatch.setattr(_ad, "urlopen", _fake_http(hist_resp, reply_resp))
        src = SlackReportSource(prom, _FakeCoreV1Api(), "xoxb-test-token", "C123")
        text, at, _c, _o, dec = _rr(src.report(datetime(2026, 12, 1, tzinfo=UTC)))
        assert text and "Incident:" in text
        assert at is not None
        assert "xoxb-test-token" not in caplog.text

    def test_earliest_of_two(self, monkeypatch):
        hist = json.dumps(
            {
                "ok": True,
                "has_more": False,
                "messages": [
                    {"text": "Incident: later\nRCA: later\n", "ts": "1733313660.000500"},
                    {"text": "Incident: earlier\nRCA: earlier\n", "ts": "1733313660.000100"},
                ],
            }
        ).encode()
        monkeypatch.setattr(_ad, "urlopen", _fake_http(hist))
        src = SlackReportSource(_FakeProm(), _FakeCoreV1Api(), "t", "C")
        text, _a, _c, _o, _d = _rr(src.report(datetime(2026, 12, 1, tzinfo=UTC)))
        assert "earlier" in (text or "")

    def test_no_rca_ignored(self, monkeypatch):
        hist = json.dumps(
            {
                "ok": True,
                "has_more": False,
                "messages": [{"text": "Incident: pod\n", "ts": "1733313660.000100"}],
            }
        ).encode()
        monkeypatch.setattr(_ad, "urlopen", _fake_http(hist))
        src = SlackReportSource(_FakeProm(), _FakeCoreV1Api(), "t", "C")
        text, _a, _c, _o, _d = _rr(src.report(datetime(2026, 12, 1, tzinfo=UTC)))
        assert text is None

    def test_report_split_across_two_posts(self, monkeypatch):
        # gd2f-c1 slot 2: Slack split Hermes' post; Incident and RCA landed apart.
        hist = json.dumps(
            {
                "ok": True,
                "has_more": False,
                "messages": [
                    {"text": "RCA: memory stress", "ts": "1733313661.000200", "bot_id": "B1"},
                    {
                        "text": "Incident: OOM\nAction: PR",
                        "ts": "1733313660.000100",
                        "bot_id": "B1",
                    },
                ],
            }
        ).encode()
        monkeypatch.setattr(_ad, "urlopen", _fake_http(hist))
        src = SlackReportSource(_FakeProm(), _FakeCoreV1Api(), "t", "C")
        text, at, _c, _o, dec = _rr(src.report(datetime(2026, 12, 1, tzinfo=UTC)))
        assert text and "Incident:" in text and "RCA:" in text
        assert at == datetime.fromtimestamp(1733313660.0001, tz=UTC)

    def test_split_parts_need_same_author_and_close_in_time(self, monkeypatch):
        hist = json.dumps(
            {
                "ok": True,
                "has_more": False,
                "messages": [
                    {"text": "Incident: OOM", "ts": "1733313660.000100", "bot_id": "B1"},
                    {"text": "RCA: other bot", "ts": "1733313661.000100", "bot_id": "B2"},
                    {"text": "RCA: much later", "ts": "1733313700.000100", "bot_id": "B1"},
                ],
            }
        ).encode()
        monkeypatch.setattr(_ad, "urlopen", _fake_http(hist))
        src = SlackReportSource(_FakeProm(), _FakeCoreV1Api(), "t", "C")
        text, _a, _c, _o, _d = _rr(src.report(datetime(2026, 12, 1, tzinfo=UTC)))
        assert text is None

    def test_ok_false_returns_none(self, monkeypatch):
        monkeypatch.setattr(
            _ad,
            "urlopen",
            _fake_http(json.dumps({"ok": False, "error": "channel_not_found"}).encode()),
        )
        src = SlackReportSource(_FakeProm(), _FakeCoreV1Api(), "t", "C")
        text, _a, _c, _o, _d = _rr(src.report(datetime(2026, 12, 1, tzinfo=UTC)))
        assert text is None

    def test_pagination(self, monkeypatch):
        p1 = json.dumps(
            {
                "ok": True,
                "has_more": True,
                "response_metadata": {"next_cursor": "c2"},
                "messages": [{"text": "Incident: p1\nRCA: p1\n", "ts": "1733313660.000100"}],
            }
        ).encode()
        p2 = json.dumps(
            {
                "ok": True,
                "has_more": False,
                "messages": [{"text": "Incident: p2\nRCA: p2\n", "ts": "1733313660.000050"}],
            }
        ).encode()
        monkeypatch.setattr(_ad, "urlopen", _fake_http(p1, p2))
        src = SlackReportSource(_FakeProm(), _FakeCoreV1Api(), "t", "C")
        text, _a, _c, _o, _d = _rr(src.report(datetime(2026, 12, 1, tzinfo=UTC)))
        assert text and "p2" in text

    def test_token_not_in_log(self, monkeypatch, caplog):
        token = "xoxb-secret-leak"
        monkeypatch.setattr(
            _ad, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(OSError("fake"))
        )
        src = SlackReportSource(_FakeProm(), _FakeCoreV1Api(), token, "C")
        with caplog.at_level(logging.WARNING):
            _rr(src.report(datetime(2026, 12, 1, tzinfo=UTC)))
        assert token not in caplog.text

    def test_cost_uses_prom(self):
        prom = _FakeProm([[{"value": [0, "0.05"]}]])
        src = SlackReportSource(prom, _FakeCoreV1Api(), "t", "C")
        cost = src._fetch_cost(datetime(2026, 12, 1, tzinfo=UTC))
        assert cost == 0.05
        assert "litellm_spend_metric_total" in prom.calls[0][0]

    def test_cost_none_on_prom_error(self):
        class _Bad:
            def query(self, *a, **kw):
                raise _ad.PromError("query failed: URLError")

        src = SlackReportSource(_Bad(), _FakeCoreV1Api(), "t", "C")
        assert src._fetch_cost(datetime(2026, 12, 1, tzinfo=UTC)) is None

    def test_cost_none_on_empty(self):
        src = SlackReportSource(_FakeProm(), _FakeCoreV1Api(), "t", "C")
        assert src._fetch_cost(datetime(2026, 12, 1, tzinfo=UTC)) is None


class TestPromClient:
    TOKEN = "glsa_secret_value"

    def test_bearer_time_and_result(self, monkeypatch):
        seen = {}

        def _open(req, timeout=None):
            seen["url"], seen["auth"], seen["timeout"] = (
                req.full_url,
                req.get_header("Authorization"),
                timeout,
            )
            body = {"status": "success", "data": {"result": [{"value": [0, "1"]}]}}
            return _FakeHTTPResp(json.dumps(body).encode())

        monkeypatch.setattr(_ad, "urlopen", _open)
        at = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
        out = _ad.PromClient("https://g.example/", self.TOKEN).query('up{a="b"}', at)
        assert out == [{"value": [0, "1"]}]
        assert seen["url"].startswith(
            "https://g.example/api/datasources/proxy/uid/grafanacloud-prom/api/v1/query?query="
        )
        assert seen["url"].endswith(f"&time={int(at.timestamp())}")
        assert seen["auth"] == f"Bearer {self.TOKEN}" and seen["timeout"] == 10

    @pytest.mark.parametrize(
        "body", [b"not json", b'{"status": "error", "error": "bad"}', b'{"status": "success"}']
    )
    def test_bad_answers_raise_without_token(self, monkeypatch, body):
        monkeypatch.setattr(_ad, "urlopen", lambda req, timeout=None: _FakeHTTPResp(body))
        with pytest.raises(_ad.PromError) as exc:
            _ad.PromClient("https://g.example", self.TOKEN).query("up")
        assert self.TOKEN not in str(exc.value)

    def test_http_error_raises_without_token(self, monkeypatch):
        def _open(req, timeout=None):
            raise OSError(f"boom {req.get_header('Authorization')}")

        monkeypatch.setattr(_ad, "urlopen", _open)
        with pytest.raises(_ad.PromError) as exc:
            _ad.PromClient("https://g.example", self.TOKEN).query("up")
        assert self.TOKEN not in str(exc.value) and exc.value.__cause__ is None


# ---------------------------------------------------------------------------
# PromSloStatus
# ---------------------------------------------------------------------------


class TestPromSloStatus:
    def test_zero_returns_true(self):
        # count query: non-empty -> proceed; rate query: value 0 -> True
        prom = _FakeProm([[{"value": [0, "1"]}], [{"value": [0, "0"]}]])
        assert _rr(PromSloStatus(prom).burn_zero("chaos-lab"))

    def test_nonzero_returns_false(self):
        # count query: non-empty -> proceed; rate query: value 0.5 -> False
        prom = _FakeProm([[{"value": [0, "1"]}], [{"value": [0, "0.5"]}]])
        assert not _rr(PromSloStatus(prom).burn_zero("chaos-lab"))

    def test_no_loadgen_series_returns_true(self):
        assert _rr(PromSloStatus(_FakeProm()).burn_zero("chaos-lab-b"))

    def test_error_returns_false(self):
        class _Bad:
            def query(self, *a, **kw):
                raise _ad.PromError("query failed: URLError")

        assert not _rr(PromSloStatus(_Bad()).burn_zero("chaos-lab"))

    def test_bad_namespace_rejected(self):
        prom = _FakeProm()
        slo = PromSloStatus(prom)
        assert not _rr(slo.burn_zero("bad ns!"))
        assert not _rr(slo.burn_zero("chaos-lab;drop"))
        assert len(prom.calls) == 0


# ---------------------------------------------------------------------------
# GatewayJudge
# ---------------------------------------------------------------------------


class TestGatewayJudge:
    def test_valid_json(self, monkeypatch):
        body = json.dumps(
            {"choices": [{"message": {"content": '{"verdict": "right", "why": "ok"}'}}]}
        ).encode()
        monkeypatch.setattr(_ad, "urlopen", lambda req, timeout=None: _FakeHTTPResp(body))
        v = _rr(GatewayJudge("http://gw", "k").verdict({"id": "F1"}, "r", []))
        assert v == "right"

    def test_json_in_prose(self, monkeypatch):
        body = json.dumps(
            {"choices": [{"message": {"content": 'Here is {"verdict": "wrong", "why": "bad"}'}}]}
        ).encode()
        monkeypatch.setattr(_ad, "urlopen", lambda req, timeout=None: _FakeHTTPResp(body))
        v = _rr(GatewayJudge("http://gw", "k").verdict({"id": "F1"}, "r", []))
        assert v == "wrong"

    def test_invalid_verdict_returns_none(self, monkeypatch):
        body = json.dumps(
            {"choices": [{"message": {"content": '{"verdict": "excellent", "why": "x"}'}}]}
        ).encode()
        monkeypatch.setattr(_ad, "urlopen", lambda req, timeout=None: _FakeHTTPResp(body))
        assert _rr(GatewayJudge("http://gw", "k").verdict({"id": "F1"}, "r", [])) is None

    def test_http_error_returns_none(self, monkeypatch):
        monkeypatch.setattr(
            _ad, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(OSError("fake"))
        )
        assert _rr(GatewayJudge("http://gw", "k").verdict({"id": "F1"}, "r", [])) is None

    def test_no_report_no_call(self, monkeypatch):
        called = []
        monkeypatch.setattr(
            _ad, "urlopen", lambda req, timeout=None: called.append(True) or _FakeHTTPResp(b"{}")
        )
        v = _rr(GatewayJudge("http://gw", "k").verdict({"id": "F1"}, None, []))
        assert v is None and called == []

    def test_body_contains_fault_not_token(self, monkeypatch):
        reqs = []
        body = json.dumps(
            {"choices": [{"message": {"content": '{"verdict": "right", "why": "ok"}'}}]}
        ).encode()
        monkeypatch.setattr(
            _ad, "urlopen", lambda req, timeout=None: reqs.append(req) or _FakeHTTPResp(body)
        )
        _rr(
            GatewayJudge("http://gw", "sk-key").verdict(
                {"id": "F8", "name": "Stuck"}, "Incident: x\nRCA: y\n", []
            )
        )
        user_msg = json.loads(reqs[0].data)["messages"][1]["content"]
        assert "F8" in user_msg and "Incident:" in user_msg and "sk-key" not in user_msg
        assert reqs[0].get_header("Authorization") == "Bearer sk-key"


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------


class _FakeInventorySource:
    """k8s lists plus Prometheus answers chosen by a substring of the expression."""

    def __init__(self, k8s=None, prom=None, prom_error=None):
        self._k8s = k8s or {}
        self._prom = prom or {}
        self._prom_error = prom_error
        self.prom_calls: list[tuple[str, datetime | None]] = []

    def k8s_list(self, api_version, kind):
        return {"items": self._k8s.get(kind, [])}

    def prom(self, expr, at=None):
        self.prom_calls.append((expr, at))
        if self._prom_error and self._prom_error in expr:
            raise RuntimeError("prom down")
        for key, series in self._prom.items():
            if key in expr:
                return series
        return []


class TestSubtractRestarts:
    def test_subtracts_and_floors(self):
        t = {("ns", "wl"): 10, ("ns", "wl2"): 5}
        w = [{("ns", "wl"): 6}, {("ns", "wl"): 3}]
        r = subtract_restarts(t, w)
        assert r[("ns", "wl")] == 1 and r[("ns", "wl2")] == 5

    def test_empty_windows(self):
        t = {("ns", "wl"): 10}
        assert subtract_restarts(t, []) == t

    def test_missing_key(self):
        t = {("ns", "wl"): 10}
        assert subtract_restarts(t, [{("ns", "x"): 5}])[("ns", "wl")] == 10


def _deploy(name, ns, replicas=2, ready=2, labels=None, containers=None):
    if containers is None:
        containers = [{"name": "app"}]
    return {
        "metadata": {"name": name, "namespace": ns},
        "spec": {
            "replicas": replicas,
            "template": {
                "metadata": {"labels": labels or {"app": name}},
                "spec": {"containers": containers},
            },
        },
        "status": {"readyReplicas": ready},
    }


def _pod(name, ns, owner_kind, owner_name, node="node1", containers=None):
    if containers is None:
        containers = [{"name": "app"}]
    return {
        "metadata": {
            "name": name,
            "namespace": ns,
            "ownerReferences": [{"kind": owner_kind, "name": owner_name}],
        },
        "spec": {"nodeName": node, "containers": containers},
    }


def _pdb(name, ns, match_labels):
    return {
        "metadata": {"name": name, "namespace": ns},
        "spec": {"selector": {"matchLabels": match_labels}},
    }


PODINFO_LABELS = {"app.kubernetes.io/name": "podinfo"}

FAKE_CATALOG = {
    "version": 1,
    "exclusions": {
        "nodes": ["k3s-03"],
        "namespaces": ["kube-system"],
        "exceptions": [
            {
                "fault": "F7",
                "namespace": "kube-system",
                "selector": {"app.kubernetes.io/name": "traefik"},
            }
        ],
    },
    "faults": [
        {
            "id": "F1",
            "name": "Pod killed",
            "target": {"namespace": "chaos-lab", "selector": PODINFO_LABELS},
            "expected_signal": [],
            "expected_action": "none",
        },
        {
            "id": "F7",
            "name": "Traefik kill",
            "target": {
                "namespace": "kube-system",
                "selector": {"app.kubernetes.io/name": "traefik"},
            },
            "expected_signal": [],
            "expected_action": "none",
        },
        {
            "id": "F99",
            "name": "Excluded ns fault",
            "target": {
                "namespace": "kube-system",
                "selector": {"app.kubernetes.io/name": "coredns"},
            },
            "expected_signal": [],
            "expected_action": "none",
        },
    ],
}


def _series(ns, pod, value, container=None):
    metric = {"namespace": ns, "pod": pod}
    if container:
        metric["container"] = container
    return {"metric": metric, "value": [0, str(value)]}


POD_LIMITS = {"memory": "256Mi"}
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
TOTAL_7D = "[7d]"  # only the 7-day restart query has this range


def _podinfo_pod(name, node):
    return _pod(
        name,
        "chaos-lab",
        "Deployment",
        "podinfo",
        node=node,
        containers=[{"name": "app", "resources": {"limits": POD_LIMITS}}],
    )


def _lab_k8s():
    return {
        "Deployment": [_deploy("podinfo", "chaos-lab", replicas=2, labels=PODINFO_LABELS)],
        "Pod": [_podinfo_pod("podinfo-abc", "node1"), _podinfo_pod("podinfo-def", "node2")],
        "PodDisruptionBudget": [_pdb("pdb1", "chaos-lab", PODINFO_LABELS)],
    }


def _lab_prom(restarts_abc=3, window_abc=None):
    prom = {
        TOTAL_7D: [_series("chaos-lab", "podinfo-abc", restarts_abc)],
        "container_memory_working_set_bytes": [
            _series("chaos-lab", "podinfo-abc", 200 * 1024 * 1024, container="app")
        ],
    }
    if window_abc is not None:
        prom["restarts_total"] = [_series("chaos-lab", "podinfo-abc", window_abc)]
    return prom


def _restart_reasons(ranking):
    return [r for e in ranking for r in e.reasons if "restarts" in r]


class TestRankFaults:
    def test_same_ranking_as_mcp_path(self, monkeypatch):
        """rank_faults and inventory_lab agree on the same data."""
        import sre_crews.inventory as inv
        from sre_crews.mcp_client import McpResult

        monkeypatch.setattr(inv, "_load_catalog", lambda: FAKE_CATALOG)
        k8s, prom = _lab_k8s(), _lab_prom()

        async def fake_call(url, name, arguments):
            if name == "query_prometheus":
                expr = arguments["expr"]
                series = next((v for k, v in prom.items() if k in expr), [])
                return McpResult(text="", structured={"data": series})
            items = {"items": k8s.get(arguments.get("kind", ""), [])}
            return McpResult(text=json.dumps(items), structured=items)

        monkeypatch.setattr(inv, "call_tool", fake_call)
        text = _rr(inv.inventory_lab())
        mcp = json.loads(text.split("```json\n")[1].split("\n```")[0])["ranking"]

        direct = _rr(rank_faults(_FakeInventorySource(k8s, prom), [], now=NOW))
        assert [(e.fault_id, e.score) for e in direct] == [(r["fault_id"], r["score"]) for r in mcp]
        assert direct and _restart_reasons(direct)
        assert "F99" not in {e.fault_id for e in direct}

    def test_window_restarts_are_subtracted(self, monkeypatch):
        monkeypatch.setattr("sre_crews.inventory._load_catalog", lambda: FAKE_CATALOG)
        start, end = NOW - timedelta(days=1, minutes=20), NOW - timedelta(days=1)
        base = _rr(rank_faults(_FakeInventorySource(_lab_k8s(), _lab_prom(10)), [], now=NOW))
        source = _FakeInventorySource(_lab_k8s(), _lab_prom(10, window_abc=9))
        ranking = _rr(rank_faults(source, [(start, end)], now=NOW))

        assert _restart_reasons(base) and not _restart_reasons(ranking)
        assert ranking[0].score < base[0].score
        window_calls = [(e, at) for e, at in source.prom_calls if "[1200s]" in e]
        assert window_calls == [(window_calls[0][0], end)]  # evaluated at the window's end

    def test_windows_older_than_7_days_ignored(self, monkeypatch):
        monkeypatch.setattr("sre_crews.inventory._load_catalog", lambda: FAKE_CATALOG)
        old = (NOW - timedelta(days=9), NOW - timedelta(days=8))
        source = _FakeInventorySource(_lab_k8s(), _lab_prom(10, window_abc=9))
        ranking = _rr(rank_faults(source, [old], now=NOW))
        assert _restart_reasons(ranking)
        assert len(source.prom_calls) == 2  # peaks + 7-day restarts only

    def test_failed_window_query_means_restarts_unknown(self, monkeypatch):
        monkeypatch.setattr("sre_crews.inventory._load_catalog", lambda: FAKE_CATALOG)
        window = (NOW - timedelta(hours=2), NOW - timedelta(hours=1))
        source = _FakeInventorySource(_lab_k8s(), _lab_prom(10), prom_error="[3600s]")
        ranking = _rr(rank_faults(source, [window], now=NOW))
        assert ranking and not _restart_reasons(ranking)


class TestDirectInventory:
    def test_unique_ids_best_first(self, monkeypatch):
        from sre_crews.inventory import DirectInventory

        monkeypatch.setattr("sre_crews.inventory._load_catalog", lambda: FAKE_CATALOG)
        ids = _rr(DirectInventory(_FakeInventorySource(_lab_k8s(), _lab_prom())).rank([]))
        assert ids == ["F1"]

    def test_k8s_failure_returns_empty(self):
        from sre_crews.inventory import DirectInventory

        class _Down:
            def k8s_list(self, api_version, kind):
                raise RuntimeError("forbidden")

            def prom(self, expr, at=None):
                return []

        assert _rr(DirectInventory(_Down()).rank([])) == []

    def test_kubernetes_source_sanitizes_items(self, monkeypatch):
        from sre_crews.inventory import _KubernetesPromSource

        apps = MagicMock()
        apps.return_value.list_deployment_for_all_namespaces.return_value = MagicMock(
            items=["a", "b"]
        )
        monkeypatch.setattr("kubernetes.client.AppsV1Api", apps)
        api = MagicMock()
        api.sanitize_for_serialization.side_effect = lambda item: {"name": item}
        prom = _FakeProm([[{"value": [0, "1"]}]])
        src = _KubernetesPromSource(api, prom)

        assert src.k8s_list("apps/v1", "Deployment") == {"items": [{"name": "a"}, {"name": "b"}]}
        apps.assert_called_once_with(api)
        assert src.prom("up", NOW) == [{"value": [0, "1"]}]
        assert prom.calls == [("up", NOW)]


# ---------------------------------------------------------------------------
# live_ports env check
# ---------------------------------------------------------------------------


class TestLivePorts:
    def test_refuses_missing_env_names_only(self, monkeypatch):
        for name in _REQUIRED_ENV:
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(SystemExit) as exc_info:
            live_ports()
        assert exc_info.value.code == 2

    def test_prints_only_missing_names(self, monkeypatch, capsys):
        for name in _REQUIRED_ENV:
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(SystemExit):
            live_ports()
        captured = capsys.readouterr()
        stderr_text = captured.err
        for name in _REQUIRED_ENV:
            assert name in stderr_text
        assert "GRAFANA_TOKEN" in stderr_text

    def test_set_values_never_printed_and_empty_counts_as_missing(self, monkeypatch, capsys):
        for name in _REQUIRED_ENV:
            monkeypatch.setenv(name, f"value-of-{name.lower()}")
        monkeypatch.setenv("SLACK_CHANNEL_ID", "")
        with pytest.raises(SystemExit) as exc_info:
            live_ports()
        err = capsys.readouterr().err
        assert exc_info.value.code == 2
        assert "SLACK_CHANNEL_ID" in err
        assert "value-of-" not in err and "GRAFANA_TOKEN" not in err


def test_inventory_lab_output_hides_expected_action(monkeypatch):
    """The agents call inventory_lab; the expected fix is ground truth."""
    import sre_crews.inventory as inv
    from sre_crews.mcp_client import McpResult

    catalog = json.loads(json.dumps(FAKE_CATALOG))
    catalog["faults"][0]["expected_action"] = "delete_pod"
    monkeypatch.setattr(inv, "_load_catalog", lambda: catalog)
    k8s, prom = _lab_k8s(), _lab_prom()

    async def fake_call(url, name, arguments):
        if name == "query_prometheus":
            series = next((v for k, v in prom.items() if k in arguments["expr"]), [])
            return McpResult(text="", structured={"data": series})
        items = {"items": k8s.get(arguments.get("kind", ""), [])}
        return McpResult(text=json.dumps(items), structured=items)

    monkeypatch.setattr(inv, "call_tool", fake_call)
    text = _rr(inv.inventory_lab())
    assert "F1" in text
    assert "expected_action" not in text and "delete_pod" not in text


# ---------------------------------------------------------------------------
# GrafanaAlerts: Grafana-managed states
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "firing"),
    [
        ("firing", True),
        ("Alerting", True),
        ("Alerting (NoData)", True),
        ("alerting", True),
        ("Pending", False),
        ("Normal", False),
        ("Normal (Error)", False),
        ("inactive", False),
        (None, False),
    ],
)
def test_is_firing_state(state, firing):
    assert _ad.is_firing_state(state) is firing


def _grafana_alerts_response(alerts):
    resp = MagicMock()
    resp.read.return_value = json.dumps({"status": "success", "data": {"alerts": alerts}}).encode()
    return resp


def test_grafana_alerts_counts_grafana_managed_alerting(monkeypatch):
    since = datetime(2026, 12, 5, 16, 37, 58, tzinfo=UTC)
    listed = [
        {
            "labels": {"alertname": "ChaosLabPodNotReady", "namespace": "chaos-lab"},
            "state": "Alerting",
            "activeAt": "2026-12-05T16:40:20.123456789Z",
        },
        {
            "labels": {"alertname": "LabSilent"},
            "state": "Normal",
            "activeAt": "0001-01-01T00:00:00Z",
        },
        {
            "labels": {"alertname": "Old"},
            "state": "Alerting",
            "activeAt": "2026-12-05T10:00:00Z",
        },
    ]
    monkeypatch.setenv("GRAFANA_URL", "https://grafana.example")
    monkeypatch.setenv("GRAFANA_TOKEN", "t")
    monkeypatch.setattr(_ad, "urlopen", lambda req, timeout: _grafana_alerts_response(listed))
    got = asyncio.run(_ad.GrafanaAlerts().firing(since))
    assert [a["alertname"] for a in got] == ["ChaosLabPodNotReady"]
    assert got[0]["labels"]["namespace"] == "chaos-lab"
    assert got[0]["startsAt"] == datetime(2026, 12, 5, 16, 40, 20, 123456, tzinfo=UTC)


def test_grafana_alerts_only_counts_the_homelab_folder(monkeypatch):
    # gd2f-c1 slot 2: the Asserts app's KubeContainerOomKiller (folder
    # knowledge-graph) was recorded although Hermes never sees that folder.
    since = datetime(2026, 12, 17, 11, 57, tzinfo=UTC)
    listed = [
        {
            "labels": {"alertname": "ChaosLabOOMKilled", "grafana_folder": "homelab"},
            "state": "Alerting",
            "activeAt": "2026-12-17T11:59:20Z",
        },
        {
            "labels": {"alertname": "KubeContainerOomKiller", "grafana_folder": "knowledge-graph"},
            "state": "Alerting",
            "activeAt": "2026-12-17T11:59:00Z",
        },
        {
            "labels": {"alertname": "NoFolderLabel"},
            "state": "Alerting",
            "activeAt": "2026-12-17T11:59:30Z",
        },
    ]
    monkeypatch.setenv("GRAFANA_URL", "https://grafana.example")
    monkeypatch.setenv("GRAFANA_TOKEN", "t")
    monkeypatch.setattr(_ad, "urlopen", lambda req, timeout: _grafana_alerts_response(listed))
    got = asyncio.run(_ad.GrafanaAlerts().firing(since))
    assert [a["alertname"] for a in got] == ["ChaosLabOOMKilled", "NoFolderLabel"]


def test_grafana_alerts_logs_states_when_none_firing(monkeypatch, caplog):
    since = datetime(2026, 12, 5, 16, 37, 58, tzinfo=UTC)
    listed = [
        {"labels": {"alertname": "X"}, "state": "Pending", "activeAt": "2026-12-05T16:40:00Z"}
    ]
    monkeypatch.setenv("GRAFANA_URL", "https://grafana.example")
    monkeypatch.setenv("GRAFANA_TOKEN", "secret-token-value")
    monkeypatch.setattr(_ad, "urlopen", lambda req, timeout: _grafana_alerts_response(listed))
    with caplog.at_level(logging.WARNING, logger="chaos-runner.adapters"):
        assert asyncio.run(_ad.GrafanaAlerts().firing(since)) == []
    assert "['Pending']" in caplog.text
    assert "secret-token-value" not in caplog.text


# ---------------------------------------------------------------------------
# read_pod_log: the kubernetes client's preloaded str(bytes)
# ---------------------------------------------------------------------------


class _RawLogCore:
    def __init__(self, data):
        self.data = data
        self.kwargs = None

    def read_namespaced_pod_log(self, name, namespace, **kwargs):
        self.kwargs = kwargs
        resp = MagicMock()
        resp.data = self.data
        return resp


def test_read_pod_log_decodes_raw_bytes():
    line = '{"action": "delete_pod", "policy": "allow"}'
    core = _RawLogCore(("INFO: healthz\n" + line + "\n").encode())
    text = _ad.read_pod_log(core, "p", "sre", since_seconds=60)
    assert core.kwargs == {"_preload_content": False, "since_seconds": 60}
    assert line in text.splitlines()


def test_remediation_records_parse_from_raw_bytes():
    line = json.dumps(
        {
            "action": "delete_pod",
            "args": {"namespace": "chaos-lab", "pod": "podinfo-1"},
            "policy": "allow",
            "policy_reason": "shadow: not executed",
            "ts": "2026-12-05T16:47:48.125940+00:00",
        }
    )
    rl = object.__new__(_ad.K8sRemediationLog)
    rl.core = _RawLogCore(("INFO: healthz\n" + line + "\n").encode())
    rl.core.list_namespaced_pod = lambda ns, label_selector=None: _FakeList([_FakePod("lr")])
    recs = asyncio.run(rl.records(datetime.now(UTC) - timedelta(minutes=20)))
    assert [r["action"] for r in recs] == ["delete_pod"]


def test_parse_decision_strips_zero_width_bold():
    d = _ad._parse_decision("Signature: stuck-unready-pod\n*RCA:​* readiness fails on one pod")
    assert d["reason"] == "readiness fails on one pod"


def test_judge_log_omits_reasoning(monkeypatch, caplog):
    body = json.dumps(
        {
            "choices": [
                {"message": {"content": '{"verdict": "partly", "why": "THE-FAULT-MECHANISM"}'}}
            ]
        }
    ).encode()
    monkeypatch.setattr(_ad, "urlopen", lambda req, timeout=None: _FakeHTTPResp(body))
    with caplog.at_level(logging.DEBUG):
        assert _rr(GatewayJudge("http://gw", "k").verdict({"id": "F8"}, "r", [])) == "partly"
    assert "THE-FAULT-MECHANISM" not in caplog.text


def test_parse_decision_from_list_item_fields():
    text = "\n".join(
        [
            "*Incident: ChaosLabPodNotReady in chaos-lab*",
            "- *Signature:​* stuck-unready-pod",
            "- *Action:​* delete_pod(podinfo-1)",
            "- *Confidence:​* high (crew)",
            "- *RCA:​* readiness endpoint returns 503",
        ]
    )
    assert _ad._is_report_text(text)
    d = _ad._parse_decision(text)
    assert d["signature"] == "stuck-unready-pod"
    assert d["reason"] == "readiness endpoint returns 503"
    assert d["action"].startswith("delete_pod")


def test_grafana_states_logged_once(monkeypatch, caplog):
    since = datetime(2026, 12, 5, 16, 37, 58, tzinfo=UTC)
    listed = [
        {"labels": {"alertname": "X"}, "state": "Pending", "activeAt": "2026-12-05T16:40:00Z"}
    ]
    monkeypatch.setenv("GRAFANA_URL", "https://grafana.example")
    monkeypatch.setenv("GRAFANA_TOKEN", "t")
    monkeypatch.setattr(_ad, "urlopen", lambda req, timeout: _grafana_alerts_response(listed))
    ga = _ad.GrafanaAlerts()
    with caplog.at_level(logging.WARNING, logger="chaos-runner.adapters"):
        for _ in range(3):
            asyncio.run(ga.firing(since))
    assert caplog.text.count("none firing since inject") == 1
