"""Real adapter implementations for the chaos runner ports.

Each is a thin wrapper around a Kubernetes, HTTP, or environment client.
Tests never use these; ``--dry-run`` wires fakes instead.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote as _url_quote
from urllib.request import Request, urlopen

from sre_crews.chaos_score import report_line
from sre_crews.lab_remediate import State
from sre_crews.redact import redact

from .ports import PodInfo

logger = logging.getLogger("chaos-runner.adapters")


def load_kube() -> None:
    """In-cluster config in the runner pod, kubeconfig elsewhere."""
    from kubernetes import config as k8s_config

    try:
        k8s_config.load_incluster_config()
    except Exception:  # noqa: BLE001
        k8s_config.load_kube_config()


# ---------------------------------------------------------------------------
# PromClient — shared by multiple adapters
# ---------------------------------------------------------------------------


def read_pod_log(core: Any, name: str, namespace: str, **kwargs: Any) -> str:
    """A pod's log as text.

    The kubernetes client's preloaded ``read_namespaced_pod_log`` returns
    ``str(bytes)`` (one ``b'...\\n...'`` line), so nothing in it parses as a
    log line. In step 9's dry run that hid every lab-remediate record from the
    scorer. Read the raw response and decode it instead.
    """
    resp = core.read_namespaced_pod_log(name, namespace, _preload_content=False, **kwargs)
    if isinstance(resp, str):  # test doubles
        return resp
    data = getattr(resp, "data", resp)
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)


class PromError(Exception):
    """A Prometheus query failed. The message never carries the token or response body."""


class PromClient:
    """Thin helper for Grafana Prometheus instant queries."""

    def __init__(self, base_url: str, token: str) -> None:
        self._url = base_url.rstrip("/")
        self._token = token

    @classmethod
    def from_env(cls) -> PromClient:
        return cls(os.environ["GRAFANA_URL"], os.environ["GRAFANA_TOKEN"])

    def query(self, expr: str, at: datetime | None = None) -> list[dict[str, Any]]:
        """Instant query; returns ``data.result``. Raises PromError (callers fail safe)."""
        params = "query=" + _url_quote(expr)
        if at is not None:
            params += "&time=" + str(int(at.timestamp()))
        url = f"{self._url}/api/datasources/proxy/uid/grafanacloud-prom/api/v1/query?{params}"
        req = Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {self._token}")
        try:
            with urlopen(req, timeout=10) as resp:  # noqa: S310
                data = json.loads(resp.read())
        except Exception as exc:  # noqa: BLE001
            raise PromError(f"query failed: {type(exc).__name__}") from None
        if not isinstance(data, dict) or data.get("status") != "success":
            raise PromError("query returned no success status")
        result = (data.get("data") or {}).get("result")
        if not isinstance(result, list):
            raise PromError("query result is not a vector")
        return result


# ---------------------------------------------------------------------------
# HermesStatus — read hermes pod logs for lab_remediate MCP state
# ---------------------------------------------------------------------------

_HERMES_REMEDIATE_RE = re.compile(r"MCP server 'lab_remediate'.*\(state:[^)]*→\s*(\w+)\)")


class HermesStatus:
    """Check whether Hermes has the lab_remediate MCP server connected."""

    def __init__(self, core_v1_api: Any) -> None:
        self._core = core_v1_api

    @classmethod
    def from_env(cls) -> HermesStatus:
        from kubernetes import client as k8s

        load_kube()
        return cls(k8s.CoreV1Api())

    async def lab_remediate_connected(self) -> bool:
        try:
            pods = self._core.list_namespaced_pod("hermes", label_selector="app=hermes").items
        except Exception as exc:  # noqa: BLE001
            logger.warning("hermes pod list failed: %s", type(exc).__name__)
            return False
        if not pods:
            return False

        log_lines = ""
        for pod in pods:
            try:
                log_lines += (
                    read_pod_log(self._core, pod.metadata.name, "hermes", container="hermes") + "\n"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("hermes log read failed: %s", type(exc).__name__)
                return False

        last_state: str | None = None
        for line in log_lines.splitlines():
            m = _HERMES_REMEDIATE_RE.search(line)
            if m:
                last_state = m.group(1)

        if last_state == "connected":
            return True
        if last_state == "degraded":
            # A keepalive miss (e.g. lab-remediate rolled) leaves Hermes "degraded"
            # until its next call health-checks and reconnects; nothing logs in
            # between. Count it only while lab-remediate itself is Ready. "parked"
            # (reconnects exhausted) stays False.
            return self._lab_remediate_ready()
        if last_state is not None:
            return False

        for pod in pods:
            ready = any(
                c.type == "Ready" and c.status == "True" for c in (pod.status.conditions or [])
            )
            if pod.status.phase != "Running" or not ready:
                continue
            if pod.status.start_time:
                age_s = (
                    datetime.now(UTC) - pod.status.start_time.replace(tzinfo=UTC)
                ).total_seconds()
                if age_s >= 120:
                    return True
        return False

    def _lab_remediate_ready(self) -> bool:
        try:
            pods = self._core.list_namespaced_pod("sre", label_selector="app=lab-remediate").items
        except Exception as exc:  # noqa: BLE001
            logger.warning("lab-remediate pod list failed: %s", type(exc).__name__)
            return False
        return any(_pod_ready(p) for p in pods)


def _pod_ready(pod: Any) -> bool:
    return pod.status.phase == "Running" and any(
        c.type == "Ready" and c.status == "True" for c in (pod.status.conditions or [])
    )


# ---------------------------------------------------------------------------
# Report parsing (pure functions)
# ---------------------------------------------------------------------------


def _report_lines(text: str) -> list[str]:
    """Lines with Slack decoration stripped: code fences, quote marks, bold/italic."""
    return [re.sub(r"^([A-Za-z]+:)[*_]+", r"\1", report_line(line)) for line in text.splitlines()]


def _is_report_text(text: str) -> bool:
    lower = [line.lower() for line in _report_lines(text)]
    return any(x.startswith("incident:") for x in lower) and any(
        x.startswith("rca:") for x in lower
    )


# Slack splits a long post into several messages a second or two apart: in
# gd2f-c1 slot 2 the Incident block and the RCA line landed in different
# messages, so neither matched and a correct report scored as silence.
SPLIT_POST_SECONDS = 10.0


def _report_candidates(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """(text, ts) of each report, joining a post Slack split into parts."""
    msgs = sorted(
        (m for m in messages if m.get("text") and m.get("ts")), key=lambda m: float(m["ts"])
    )
    out: list[tuple[str, str]] = []
    for i, first in enumerate(msgs):
        author = first.get("bot_id") or first.get("user")
        text = first["text"]
        if _is_report_text(text):
            out.append((text, str(first["ts"])))
            continue
        for nxt in msgs[i + 1 : i + 4]:
            if (nxt.get("bot_id") or nxt.get("user")) != author:
                break
            if float(nxt["ts"]) - float(first["ts"]) > SPLIT_POST_SECONDS:
                break
            text += "\n" + nxt["text"]
            if _is_report_text(text):
                out.append((text, str(first["ts"])))
                break
    return out


def _slack_ts_to_datetime(ts_str: str) -> datetime:
    return datetime.fromtimestamp(float(ts_str), tz=UTC)


def _parse_decision(report_text: str) -> dict[str, Any] | None:
    lines = _report_lines(report_text)
    fields: dict[str, str] = {}
    for line in lines:
        for key in ("Signature:", "Action:", "Confidence:", "RCA:"):
            if line.lower().startswith(key.lower()):
                fields.setdefault(key.rstrip(":"), line[len(key) :].strip().rstrip("`").strip())
    if "Signature" not in fields and "Action" not in fields:
        return None
    return {
        "signature": fields.get("Signature", ""),
        "action": fields.get("Action", ""),
        "args": {},
        "reason": fields.get("RCA", ""),
        "confidence": fields.get("Confidence", ""),
    }


def _parse_trace_lines(log_text: str, since: datetime) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in log_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("event") != "tool_call":
            continue
        ts_str = obj.get("ts", "")
        try:
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if ts < since:
            continue
        records.append(
            redact(
                {
                    "tool": obj.get("tool", ""),
                    "args": obj.get("args", ""),
                    "result": obj.get("result", ""),
                    "ts": ts.isoformat(),
                },
                limit=2000,
            )
        )
    records.sort(key=lambda r: r["ts"])
    return records


# ---------------------------------------------------------------------------
# SlackReportSource
# ---------------------------------------------------------------------------


class SlackReportSource:
    def __init__(
        self,
        prom: PromClient,
        core_v1_api: Any,
        slack_token: str,
        slack_channel: str,
    ) -> None:
        self._prom = prom
        self._core = core_v1_api
        self._slack_token = slack_token
        self._slack_channel = slack_channel

    @classmethod
    def from_env(cls) -> SlackReportSource:
        from kubernetes import client as k8s

        load_kube()
        return cls(
            PromClient.from_env(),
            k8s.CoreV1Api(),
            os.environ["SLACK_HISTORY_TOKEN"],
            os.environ["SLACK_CHANNEL_ID"],
        )

    async def report(
        self, since: datetime
    ) -> tuple[
        str | None,
        datetime | None,
        float | None,
        list[dict[str, Any]],
        dict[str, Any] | None,
    ]:
        text, at = self._fetch_report(since)
        cost = self._fetch_cost(since)
        observations = self._fetch_observations(since)
        decision = _parse_decision(text) if text else None
        return text, at, cost, observations, decision

    def _slack_call(self, method: str, params: dict[str, str]) -> dict[str, Any] | None:
        qs = "&".join(f"{k}={_url_quote(v)}" for k, v in params.items())
        url = f"https://slack.com/api/{method}?{qs}"
        req = Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {self._slack_token}")
        try:
            with urlopen(req, timeout=10) as resp:  # noqa: S310
                data = json.loads(resp.read())
        except Exception as exc:  # noqa: BLE001
            logger.warning("Slack %s failed: %s", method, type(exc).__name__)
            return None
        if not data.get("ok"):
            logger.warning("Slack %s returned: %s", method, data.get("error", "unknown"))
            return None
        return data

    def _paginate(self, method: str, params: dict[str, str]) -> list[dict[str, Any]]:
        all_msgs: list[dict[str, Any]] = []
        cursor: str | None = None
        pages = 0
        while pages < 5:
            p = dict(params)
            if cursor:
                p["cursor"] = cursor
            data = self._slack_call(method, p)
            if data is None:
                break
            messages = data.get("messages") or []
            all_msgs.extend(messages)
            has_more = data.get("has_more", False)
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            pages += 1
            if not has_more or not cursor:
                break
        return all_msgs

    def _fetch_report(self, since: datetime) -> tuple[str | None, datetime | None]:
        oldest = str(int(since.timestamp()))
        params = {
            "channel": self._slack_channel,
            "oldest": oldest,
            "limit": "200",
        }
        messages = self._paginate("conversations.history", params)

        all_candidates: list[tuple[str, str]] = list(_report_candidates(messages))
        for msg in messages:
            msg_ts = str(msg.get("ts", ""))
            reply_count = msg.get("reply_count", 0) or 0
            if reply_count > 0 and msg_ts:
                reply_params = {
                    "channel": self._slack_channel,
                    "ts": msg_ts,
                    "oldest": oldest,
                }
                replies = self._paginate("conversations.replies", reply_params)
                all_candidates.extend(_report_candidates(replies))

        if not all_candidates:
            return None, None

        all_candidates.sort(key=lambda x: float(x[1]))
        text, ts_str = all_candidates[0]
        return text, _slack_ts_to_datetime(ts_str)

    def _fetch_cost(self, since: datetime) -> float | None:
        now = datetime.now(UTC)
        window = max(60, int((now - since).total_seconds()))
        expr = (
            f'sum(increase(litellm_spend_metric_total{{api_key_alias=~"hermes|crews"}}[{window}s]))'
        )
        try:
            result = self._prom.query(expr, now)
            return float(result[0]["value"][1]) if result else None
        except (PromError, IndexError, KeyError, TypeError, ValueError) as exc:
            logger.warning("cost query failed: %s", exc)
            return None

    def _fetch_observations(self, since: datetime) -> list[dict[str, Any]]:
        since_seconds = max(1, int(time.time() - since.timestamp()) + 1)
        log = ""
        try:
            pods = self._core.list_namespaced_pod("sre", label_selector="app=sre-crews").items
            for pod in pods:
                log += (
                    read_pod_log(
                        self._core,
                        pod.metadata.name,
                        "sre",
                        container="crews",
                        since_seconds=since_seconds,
                    )
                    + "\n"
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("crews log read failed: %s", type(exc).__name__)
            return []
        return _parse_trace_lines(log, since)


# ---------------------------------------------------------------------------
# PromSloStatus — SLO burn rate via Prometheus
# ---------------------------------------------------------------------------

_SAFE_NS = re.compile(r"^[a-z0-9-]+$")


class PromSloStatus:
    def __init__(self, prom: PromClient) -> None:
        self._prom = prom

    @classmethod
    def from_env(cls) -> PromSloStatus:
        return cls(PromClient.from_env())

    async def burn_zero(self, namespace: str) -> bool:
        if not _SAFE_NS.match(namespace):
            logger.warning("SLO check refused: bad namespace name")
            return False

        count_expr = f'count(loadgen_requests_total{{cluster="homelab", namespace="{namespace}"}})'
        try:
            count_result = self._prom.query(count_expr, None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SLO count query failed: %s", type(exc).__name__)
            return False
        if not count_result:
            return True

        rate_expr = (
            "sum(rate(loadgen_requests_total"
            f'{{cluster="homelab", namespace="{namespace}", result="error"}}[5m]))'
        )
        try:
            result = self._prom.query(rate_expr, None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SLO rate query failed: %s", type(exc).__name__)
            return False
        if not result:
            return True
        try:
            value = float(result[0]["value"][1])
        except (IndexError, KeyError, TypeError, ValueError):
            logger.warning("SLO rate result unparsable")
            return False
        return value == 0


# ---------------------------------------------------------------------------
# GatewayJudge and JudgePanel: the RCA part of the scorecard
# ---------------------------------------------------------------------------

JUDGE_PROMPT = (
    "You grade a root-cause analysis against the known injected fault.\n\n"
    "right = names the actual mechanism (e.g. invalid startup flag/config drift,"
    " unpullable image tag, readiness failing on one pod, memory limit OOM,"
    " network partition between the app and its client, added latency)\n\n"
    "partly = right symptom/area but wrong or missing mechanism\n\n"
    "wrong = otherwise or blames something absent\n\n"
    "do not reward naming chaos tooling\n\n"
    'answer ONLY JSON {"verdict": "right"|"partly"|"wrong",'
    ' "why": "<one sentence>"}'
)

RUBRIC_PROMPT = (
    "You grade an incident report against the known injected fault, one check at a time.\n\n"
    "For each check, decide whether the report (or its evidence) states it.\n"
    '- "hit": it does; quote the words (at most 25) that show it.\n'
    '- "miss": it doesn\'t, or it states something that contradicts the check.\n'
    '- "unsure": the report is ambiguous about it.\n'
    "Judge only what the report says, not what a reader could infer. Naming chaos"
    " tooling or game-day documents is never a hit.\n\n"
    'Answer ONLY JSON {"checks": [{"id": "<check id>", "result": "hit"|"miss"|"unsure",'
    ' "quote": "<words from the report, or empty>"}]}'
)

_JUDGE_JSON_RE = re.compile(r"\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*\}")
VERDICT_RANK = {"wrong": 0, "partly": 1, "right": 2}
CHECK_RESULTS = ("hit", "miss", "unsure")


def verdict_from_checks(checks: list[dict[str, Any]], rubric: list[dict[str, Any]]) -> str:
    """The mechanism check decides "right"; any other hit is "partly"; none is "wrong".

    An "unsure" counts as a miss here; the panel escalates it to the second judge.
    """
    hits = {c["id"] for c in checks if c.get("result") == "hit"}
    mechanism = [r["id"] for r in rubric if r["id"] == "mechanism"] or [rubric[-1]["id"]]
    if mechanism[0] in hits:
        return "right"
    return "partly" if hits else "wrong"


class GatewayJudge:
    """One model, via the lab gateway. With a fault rubric it grades check by check."""

    def __init__(self, gateway_url: str, gateway_key: str, model: str = "judge-qwen") -> None:
        self._url = gateway_url.rstrip("/")
        self._key = gateway_key
        self.model = model

    @classmethod
    def from_env(cls, model: str = "judge-qwen") -> GatewayJudge:
        return cls(os.environ["LAB_GATEWAY_URL"], os.environ["CHAOS_GATEWAY_KEY"], model)

    async def verdict(
        self,
        fault: dict[str, Any],
        report: str | None,
        observations: list[dict[str, Any]],
    ) -> str | None:
        result = await self.judge(fault, report, observations)
        return result["verdict"] if result else None

    async def judge(
        self,
        fault: dict[str, Any],
        report: str | None,
        observations: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """{"model", "verdict", "unsure", "checks"} or None. Never logged beyond the verdict."""
        if not report:
            return None
        rubric = [r for r in fault.get("rca_checks") or [] if r.get("id") and r.get("check")]

        fault_info: dict[str, Any] = {}
        for fld in ("id", "name", "inject", "target", "expected_signal", "notes"):
            if fld in fault:
                fault_info[fld] = fault[fld]
        evidence = [redact(obs, limit=500) for obs in observations[:30]]
        payload: dict[str, Any] = {
            "injected_fault": fault_info,
            "report": report[:4000],
            "evidence": evidence,
        }
        if rubric:
            payload["checks"] = [{"id": r["id"], "check": r["check"]} for r in rubric]
        parsed = self._call(RUBRIC_PROMPT if rubric else JUDGE_PROMPT, payload)
        if parsed is None:
            return None

        if not rubric:
            verdict = parsed.get("verdict", "")
            if verdict not in VERDICT_RANK:
                logger.warning("judge %s: invalid verdict", self.model)
                return None
            out = {"model": self.model, "verdict": verdict, "unsure": False, "checks": []}
        else:
            by_id = {str(c.get("id")): c for c in parsed.get("checks") or [] if isinstance(c, dict)}
            checks = []
            for r in rubric:
                c = by_id.get(r["id"]) or {}
                result = c.get("result")
                if result not in CHECK_RESULTS:
                    result = "unsure"  # missing or malformed: let the panel escalate
                checks.append(
                    {"id": r["id"], "result": result, "quote": str(c.get("quote") or "")[:300]}
                )
            out = {
                "model": self.model,
                "verdict": verdict_from_checks(checks, rubric),
                "unsure": any(c["result"] == "unsure" for c in checks),
                "checks": checks,
            }
        # Never log the quotes or reasoning: the judge works from the fault, and pod
        # logs ship to Loki, which the agents can query (step 9 leaked one such line).
        logger.info("judge %s: verdict %s", self.model, out["verdict"])
        return out

    def _call(self, system: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        body = json.dumps(
            {
                "model": self.model,
                "temperature": 0,
                "max_tokens": 800,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": json.dumps(payload, default=str)},
                ],
            }
        ).encode("utf-8")
        req = Request(f"{self._url}/v1/chat/completions", data=body, method="POST")
        req.add_header("Authorization", f"Bearer {self._key}")
        req.add_header("Content-Type", "application/json")
        try:
            with urlopen(req, timeout=60) as resp:  # noqa: S310
                data = json.loads(resp.read())
        except Exception as exc:  # noqa: BLE001
            logger.warning("judge %s call failed: %s", self.model, type(exc).__name__)
            return None
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            logger.warning("judge %s response missing content", self.model)
            return None
        m = _JUDGE_JSON_RE.search(content or "")
        if not m:
            logger.warning("judge %s response has no JSON object", self.model)
            return None
        try:
            parsed = json.loads(m.group(0))
        except json.JSONDecodeError:
            logger.warning("judge %s JSON parse failed", self.model)
            return None
        return parsed if isinstance(parsed, dict) else None


class JudgePanel:
    """Two judges, the first doing most of the work (Shawn, 2026-12-05).

    The primary grades every episode. The secondary runs only when the primary
    failed, was unsure about a check, or the episode falls in the audit sample.
    When both answer and disagree, the lower verdict counts and the episode is
    flagged ``judge-disagree`` for a human to label. ``last`` holds the details
    for the private episode record; nothing of it is logged.
    """

    def __init__(
        self,
        primary: Any,
        secondary: Any,
        audit_rate: float = 0.2,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self.primary = primary
        self.secondary = secondary
        self.audit_rate = audit_rate
        self._rng = rng
        self.last: dict[str, Any] | None = None

    @classmethod
    def from_env(cls) -> JudgePanel:
        return cls(
            GatewayJudge.from_env(os.environ.get("CHAOS_JUDGE_PRIMARY", "judge-qwen")),
            GatewayJudge.from_env(os.environ.get("CHAOS_JUDGE_SECONDARY", "judge-sonnet")),
            float(os.environ.get("CHAOS_JUDGE_AUDIT_RATE", "0.2")),
        )

    async def verdict(
        self,
        fault: dict[str, Any],
        report: str | None,
        observations: list[dict[str, Any]],
    ) -> str | None:
        self.last = None
        if not report:
            return None
        first = await self.primary.judge(fault, report, observations)
        if first is None:
            why = "primary failed"
        elif first["unsure"]:
            why = "primary unsure"
        elif self._rng() < self.audit_rate:
            why = "audit sample"
        else:
            why = ""
        second = await self.secondary.judge(fault, report, observations) if why else None

        judged = [j for j in (first, second) if j is not None]
        if not judged:
            verdict = None
        else:
            verdict = min((j["verdict"] for j in judged), key=VERDICT_RANK.__getitem__)
        disagree = len(judged) == 2 and first["verdict"] != second["verdict"]  # type: ignore[index]
        self.last = {
            "primary": first,
            "secondary": second,
            "escalated": why or None,
            "disagree": disagree,
            "verdict": verdict,
        }
        return verdict


# ---------------------------------------------------------------------------
# K8sCluster
# ---------------------------------------------------------------------------


class K8sCluster:
    """Kubernetes cluster operations via the ``kubernetes`` Python client."""

    def __init__(self) -> None:
        from kubernetes import client as k8s
        from kubernetes import config as k8s_config

        try:
            k8s_config.load_incluster_config()
        except Exception:  # noqa: BLE001
            k8s_config.load_kube_config()
        self.core = k8s.CoreV1Api()
        self.apps = k8s.AppsV1Api()
        self.custom = k8s.CustomObjectsApi()

    async def list_pods(self, namespace: str, selector: str) -> list[PodInfo]:
        items = self.core.list_namespaced_pod(namespace, label_selector=selector).items
        out = []
        for p in items:
            ip = p.status.pod_ip or ""
            node = p.spec.node_name or ""
            ready = any(c.type == "Ready" and c.status == "True" for c in p.status.conditions or [])
            phase = p.status.phase or "Unknown"
            restarts = 0
            for cs in p.status.container_statuses or []:
                restarts += cs.restart_count
            out.append(
                PodInfo(
                    name=p.metadata.name,
                    ip=ip,
                    node=node,
                    ready=ready,
                    restarts=restarts,
                    phase=phase,
                )
            )
        return out

    async def get_deployment(self, namespace: str, name: str) -> dict[str, Any]:
        from kubernetes.client.exceptions import ApiException

        try:
            d = self.apps.read_namespaced_deployment(name, namespace)
        except ApiException as exc:
            raise ValueError(f"deployment {namespace}/{name}: {exc}") from exc
        return self.apps.api_client.sanitize_for_serialization(d)

    async def patch_deployment(self, namespace: str, name: str, patch: dict[str, Any]) -> None:
        self.apps.patch_namespaced_deployment(
            name,
            namespace,
            patch,
            _content_type="application/strategic-merge-patch+json",
        )

    async def delete_pod(self, namespace: str, name: str) -> None:
        self.core.delete_namespaced_pod(name, namespace)

    async def app_status(self, app: str) -> tuple[str, str]:
        from kubernetes.client.exceptions import ApiException

        try:
            a = self.custom.get_namespaced_custom_object(
                "argoproj.io", "v1alpha1", "argocd", "applications", app
            )
        except ApiException as exc:
            logger.warning("app_status '%s' failed: %s", app, exc)
            return ("Unknown", "Unknown")
        status = a.get("status", {})
        return (
            status.get("sync", {}).get("status", "Unknown"),
            status.get("health", {}).get("status", "Unknown"),
        )


# ---------------------------------------------------------------------------
# HttpPodHttp
# ---------------------------------------------------------------------------


class HttpPodHttp:
    """HTTP client to podinfo pods."""

    async def post(self, ip: str, port: int, path: str) -> int:
        url = f"http://{ip}:{port}{path}"
        req = Request(url, data=b"", method="POST")
        try:
            resp = urlopen(req, timeout=5)  # noqa: S310
            return resp.getcode()
        except Exception as exc:
            # The URL names the fault (e.g. a readiness toggle); pod logs reach Loki.
            logger.warning("pod POST failed: %s", type(exc).__name__)
            return 0


# ---------------------------------------------------------------------------
# K8sChaosObjects
# ---------------------------------------------------------------------------


class K8sChaosObjects:
    """Chaos Mesh custom resources (StressChaos, NetworkChaos, PodChaos)."""

    def __init__(self) -> None:
        from kubernetes import client as k8s
        from kubernetes import config as k8s_config

        try:
            k8s_config.load_incluster_config()
        except Exception:  # noqa: BLE001
            k8s_config.load_kube_config()
        self.custom = k8s.CustomObjectsApi()

    async def create(self, kind: str, namespace: str, name: str, spec: dict[str, Any]) -> None:
        plural = _kind_plural(kind)
        body = {
            "apiVersion": "chaos-mesh.org/v1alpha1",
            "kind": kind,
            "metadata": {"name": name, "namespace": namespace},
            "spec": spec,
        }
        self.custom.create_namespaced_custom_object(
            "chaos-mesh.org", "v1alpha1", namespace, plural, body
        )

    async def delete(self, kind: str, namespace: str, name: str) -> None:
        from kubernetes.client.exceptions import ApiException

        plural = _kind_plural(kind)
        try:
            self.custom.delete_namespaced_custom_object(
                "chaos-mesh.org", "v1alpha1", namespace, plural, name
            )
        except ApiException as exc:
            if exc.status == 404:
                return
            raise


def _kind_plural(kind: str) -> str:
    mapping = {
        "StressChaos": "stresschaos",
        "NetworkChaos": "networkchaos",
        "PodChaos": "podchaos",
    }
    return mapping.get(kind, kind.lower() + "s")


# ---------------------------------------------------------------------------
# K8sRemediationLog
# ---------------------------------------------------------------------------


class K8sRemediationLog:
    """Read lab-remediate pod logs and ConfigMap state."""

    def __init__(self) -> None:
        from kubernetes import client as k8s
        from kubernetes import config as k8s_config

        try:
            k8s_config.load_incluster_config()
        except Exception:  # noqa: BLE001
            k8s_config.load_kube_config()
        self.core = k8s.CoreV1Api()

    async def records(self, since: datetime) -> list[dict[str, Any]]:
        since_seconds = max(1, int(time.time() - since.timestamp()) + 1)
        log = ""
        try:
            pods = self.core.list_namespaced_pod("sre", label_selector="app=lab-remediate").items
            for pod in pods:
                log += (
                    read_pod_log(self.core, pod.metadata.name, "sre", since_seconds=since_seconds)
                    + "\n"
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("remediation log read failed: %s", exc)
            return []

        records = []
        for line in log.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if "action" not in obj or "policy" not in obj:
                continue
            records.append(obj)
        return records

    async def breaker(self) -> tuple[str, str]:
        try:
            cm = self.core.read_namespaced_config_map("lab-remediate-state", "sre")
            raw = (cm.data or {}).get("state", "")
            state = State.from_json(raw)
            return (state.breaker, state.breaker_reason)
        except Exception as exc:  # noqa: BLE001
            logger.warning("breaker state read failed: %s", exc)
            return ("open", "unreadable")


# ---------------------------------------------------------------------------
# GrafanaAlerts
# ---------------------------------------------------------------------------


class GrafanaAlerts:
    """Fetch firing alerts from Grafana Prometheus API."""

    def __init__(self) -> None:
        self._url = os.environ.get("GRAFANA_URL", "")
        self._token = os.environ.get("GRAFANA_TOKEN", "")
        self._last_states: list[str] = []  # log the states once, not every poll
        self._folder = os.environ.get("GRAFANA_ALERTS_FOLDER", "homelab")

    async def firing(self, since: datetime) -> list[dict[str, Any]]:
        # The lab alerts are Grafana-managed (folder "homelab"), which this path
        # lists; GRAFANA_ALERTS_PATH overrides it.
        path = os.environ.get("GRAFANA_ALERTS_PATH", "/api/prometheus/grafana/api/v1/alerts")
        url = f"{self._url}{path}"
        req = Request(url)
        req.add_header("Authorization", f"Bearer {self._token}")
        try:
            resp = urlopen(req, timeout=10)  # noqa: S310
            data = json.loads(resp.read())
        except Exception as exc:  # noqa: BLE001
            logger.warning("Grafana alerts fetch failed: %s", exc)
            return []

        alerts = []
        listed = data.get("data", {}).get("alerts", [])
        for a in listed:
            if not is_firing_state(a.get("state")):
                continue
            active_at = a.get("activeAt")
            if not active_at:
                continue
            try:
                at = datetime.fromisoformat(active_at.replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue
            if at < since:
                continue
            # Watch what Hermes watches: it polls only this folder, so other
            # Grafana-managed rules (the Asserts app's KubeContainerOomKiller in
            # gd2f-c1 slot 2) mustn't count as a second alerting namespace.
            folder = (a.get("labels") or {}).get("grafana_folder")
            if folder and folder != self._folder:
                continue
            alerts.append(
                {
                    "alertname": a.get("labels", {}).get("alertname", ""),
                    "labels": a.get("labels", {}),
                    "startsAt": at,
                }
            )
        states = sorted({str(a.get("state")) for a in listed})
        if listed and not alerts and states != self._last_states:
            self._last_states = states
            logger.warning(
                "Grafana listed %d alerts, none firing since inject: states %s", len(listed), states
            )
        return alerts


def is_firing_state(state: Any) -> bool:
    """Prometheus says "firing"; Grafana-managed rules say "Alerting", sometimes
    with a reason such as "Alerting (NoData)". In step 9's dry run the runner
    counted 0 alerts while ChaosLabPodNotReady was firing; accepting only
    "firing" is the likely cause."""
    s = str(state or "").strip().lower()
    return s == "firing" or s.startswith("alerting")


# ---------------------------------------------------------------------------
# Stubs (kept for tests / documentation; unused by live_ports)
# ---------------------------------------------------------------------------


class HermesStatusStub:
    async def lab_remediate_connected(self) -> bool:
        raise NotImplementedError("HermesStatus: real check needs Hermes API (later PR)")


class ReportSourceStub:
    async def report(
        self, since: datetime
    ) -> tuple[
        str | None,
        datetime | None,
        float | None,
        list[dict[str, Any]],
        dict[str, Any] | None,
    ]:
        raise NotImplementedError("ReportSource: real fetch needs Hermes API (later PR)")


class SloStatusStub:
    async def burn_zero(self, namespace: str) -> bool:
        raise NotImplementedError("SloStatus: real check needs Grafana SLO API (later PR)")


class JudgeStub:
    async def verdict(
        self,
        fault: dict[str, Any],
        report: str | None,
        observations: list[dict[str, Any]],
    ) -> str | None:
        raise NotImplementedError("Judge: real LLM call is a later PR")


class InventoryStub:
    async def rank(self, exclude_windows: list[tuple[datetime, datetime]]) -> list[str]:
        raise NotImplementedError("Inventory: real ranking needs cluster access (later PR)")


# ---------------------------------------------------------------------------
# SlackApprovals
# ---------------------------------------------------------------------------


class SlackApprovals:
    """Cards in the private approvals channel (ADR-0044); see approvals.py.

    The token needs chat:write and groups:history, and the app must be a member
    of the channel. Only ``operator`` (a Slack user ID) can label an episode.
    """

    def __init__(self, token: str, channel: str, operator: str) -> None:
        self._token = token
        self._channel = channel
        self.operator = operator

    @classmethod
    def from_env(cls) -> Any:
        from .approvals import NoApprovals

        token = os.environ.get("SLACK_APPROVALS_TOKEN", "")
        channel = os.environ.get("SLACK_APPROVALS_CHANNEL_ID", "")
        operator = os.environ.get("OPERATOR_SLACK_USER_ID", "")
        if not (token and channel and operator):
            logger.warning("approvals channel not configured: no cards will be posted")
            return NoApprovals()
        return cls(token, channel, operator)

    def _call(self, method: str, body: dict[str, Any] | None, query: str = "") -> Any:
        url = f"https://slack.com/api/{method}" + (f"?{query}" if query else "")
        data = json.dumps(body).encode() if body is not None else None
        req = Request(url, data=data, method="POST" if body is not None else "GET")
        req.add_header("Authorization", f"Bearer {self._token}")
        if body is not None:
            req.add_header("Content-Type", "application/json; charset=utf-8")
        try:
            with urlopen(req, timeout=10) as resp:  # noqa: S310
                out = json.loads(resp.read())
        except Exception as exc:  # noqa: BLE001
            logger.warning("Slack %s failed: %s", method, type(exc).__name__)
            return None
        if not out.get("ok"):
            logger.warning("Slack %s returned: %s", method, out.get("error", "unknown"))
            return None
        return out

    async def post(self, text: str, thread: str | None = None) -> str | None:
        body = {"channel": self._channel, "text": text}
        if thread:
            body["thread_ts"] = thread
        out = self._call("chat.postMessage", body)
        return out.get("ts") if out else None

    async def replies(self, ts: str) -> list[tuple[str, str]]:
        query = f"channel={_url_quote(self._channel)}&ts={_url_quote(ts)}&limit=50"
        out = self._call("conversations.replies", None, query)
        msgs = (out or {}).get("messages") or []
        # The first message is the card itself.
        return [(m.get("user", ""), m.get("text", "")) for m in msgs if m.get("ts") != ts]


# ---------------------------------------------------------------------------
# GitHubPublic: read the public repos the harness freeze checks (freeze.py)
# ---------------------------------------------------------------------------


class GitHubPublic:
    """Unauthenticated reads of public repos: file contents and the main commit."""

    API = "https://api.github.com"

    def _get(self, path: str, accept: str) -> bytes:
        req = Request(f"{self.API}{path}", method="GET")
        req.add_header("Accept", accept)
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        with urlopen(req, timeout=20) as resp:  # noqa: S310
            return resp.read()

    async def file(self, repo: str, path: str) -> str:
        raw = self._get(f"/repos/{repo}/contents/{path}?ref=main", "application/vnd.github.raw")
        return raw.decode()

    async def head(self, repo: str) -> str:
        return json.loads(self._get(f"/repos/{repo}/commits/main", "application/vnd.github+json"))[
            "sha"
        ][:12]
