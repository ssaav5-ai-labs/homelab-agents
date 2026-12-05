"""The RCA judge: per-fault rubric, and the two-model panel (Qwen first, Sonnet on escalation)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
import yaml

from sre_crews.chaos_runner import adapters as _ad
from sre_crews.chaos_runner.adapters import GatewayJudge, JudgePanel, verdict_from_checks
from sre_crews.chaos_score import score

REPO = Path(__file__).resolve().parents[2]
RUBRIC = [
    {"id": "where", "check": "names the pod"},
    {"id": "symptom", "check": "says readiness fails"},
    {"id": "mechanism", "check": "says the app reports not-ready"},
]
FAULT = {"id": "F8", "name": "Stuck pod", "rca_checks": RUBRIC}


class _Resp:
    def __init__(self, content):
        self._b = json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _gateway(monkeypatch, answers: dict[str, str]):
    """Patch urlopen: answers maps model alias -> raw content. Records bodies sent."""
    sent: list[dict] = []

    def fake(req, timeout=None):
        body = json.loads(req.data)
        sent.append(body)
        content = answers.get(body["model"])
        if content is None:
            raise OSError("model not allowed")
        return _Resp(content)

    monkeypatch.setattr(_ad, "urlopen", fake)
    return sent


def _checks(**results):
    return json.dumps(
        {
            "checks": [
                {"id": k, "result": v, "quote": f"quote for {k}" if v == "hit" else ""}
                for k, v in results.items()
            ]
        }
    )


class _Judge:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def judge(self, fault, report, observations):
        self.calls += 1
        return self.result


def _res(verdict, unsure=False):
    return {"model": "m", "verdict": verdict, "unsure": unsure, "checks": []}


# --- rubric -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("hits", "verdict"),
    [
        ({"where": "hit", "symptom": "hit", "mechanism": "hit"}, "right"),
        ({"where": "miss", "symptom": "miss", "mechanism": "hit"}, "right"),
        ({"where": "hit", "symptom": "hit", "mechanism": "miss"}, "partly"),
        ({"where": "hit", "symptom": "miss", "mechanism": "unsure"}, "partly"),
        ({"where": "miss", "symptom": "miss", "mechanism": "miss"}, "wrong"),
    ],
)
def test_verdict_from_checks(hits, verdict):
    checks = [{"id": k, "result": v} for k, v in hits.items()]
    assert verdict_from_checks(checks, RUBRIC) == verdict


def test_rubric_judge_sends_checks_and_parses(monkeypatch):
    sent = _gateway(
        monkeypatch, {"judge-qwen": _checks(where="hit", symptom="hit", mechanism="miss")}
    )
    out = asyncio.run(GatewayJudge("http://gw", "k").judge(FAULT, "report", []))
    assert out["verdict"] == "partly" and out["unsure"] is False
    assert [c["id"] for c in out["checks"]] == ["where", "symptom", "mechanism"]
    body = sent[0]
    assert body["model"] == "judge-qwen" and body["temperature"] == 0
    user = json.loads(body["messages"][1]["content"])
    assert user["checks"][2] == {"id": "mechanism", "check": "says the app reports not-ready"}
    assert "rca_checks" not in user["injected_fault"]


def test_missing_or_malformed_check_is_unsure(monkeypatch):
    _gateway(
        monkeypatch, {"judge-qwen": json.dumps({"checks": [{"id": "where", "result": "yes"}]})}
    )
    out = asyncio.run(GatewayJudge("http://gw", "k").judge(FAULT, "report", []))
    assert out["unsure"] is True
    assert {c["result"] for c in out["checks"]} == {"unsure"}


def test_no_rubric_falls_back_to_holistic_verdict(monkeypatch):
    _gateway(monkeypatch, {"judge-qwen": '{"verdict": "right", "why": "x"}'})
    out = asyncio.run(GatewayJudge("http://gw", "k").judge({"id": "F1"}, "report", []))
    assert out["verdict"] == "right" and out["checks"] == []


def test_judge_logs_no_quotes(monkeypatch, caplog):
    secret = "THE-FAULT-MECHANISM-QUOTE"
    content = json.dumps({"checks": [{"id": "mechanism", "result": "hit", "quote": secret}]})
    _gateway(monkeypatch, {"judge-qwen": content})
    with caplog.at_level(logging.DEBUG):
        asyncio.run(GatewayJudge("http://gw", "k").judge(FAULT, "report", []))
    assert secret not in caplog.text


# --- panel ------------------------------------------------------------------


def _panel(first, second, rng=0.99):
    return JudgePanel(_Judge(first), _Judge(second), audit_rate=0.2, rng=lambda: rng)


def test_panel_primary_only_when_confident():
    p = _panel(_res("right"), _res("wrong"))
    assert asyncio.run(p.verdict(FAULT, "r", [])) == "right"
    assert p.secondary.calls == 0
    assert p.last["escalated"] is None and p.last["disagree"] is False


def test_panel_audit_sample_escalates_and_takes_lower_on_disagreement():
    p = _panel(_res("right"), _res("partly"), rng=0.1)
    assert asyncio.run(p.verdict(FAULT, "r", [])) == "partly"
    assert p.last["escalated"] == "audit sample" and p.last["disagree"] is True


def test_panel_unsure_escalates_agreeing():
    p = _panel(_res("partly", unsure=True), _res("partly"))
    assert asyncio.run(p.verdict(FAULT, "r", [])) == "partly"
    assert p.last["escalated"] == "primary unsure" and p.last["disagree"] is False


def test_panel_primary_failure_uses_secondary():
    p = _panel(None, _res("right"))
    assert asyncio.run(p.verdict(FAULT, "r", [])) == "right"
    assert p.last["escalated"] == "primary failed" and p.last["disagree"] is False


def test_panel_both_fail_or_no_report():
    p = _panel(None, None)
    assert asyncio.run(p.verdict(FAULT, "r", [])) is None
    q = _panel(_res("right"), _res("right"))
    assert asyncio.run(q.verdict(FAULT, None, [])) is None
    assert q.primary.calls == 0 and q.last is None


def test_panel_end_to_end_over_gateway(monkeypatch):
    sent = _gateway(
        monkeypatch,
        {
            "judge-qwen": _checks(where="hit", symptom="hit", mechanism="unsure"),
            "judge-sonnet": _checks(where="hit", symptom="hit", mechanism="hit"),
        },
    )
    panel = JudgePanel(
        GatewayJudge("http://gw", "k", "judge-qwen"),
        GatewayJudge("http://gw", "k", "judge-sonnet"),
        rng=lambda: 0.99,
    )
    assert asyncio.run(panel.verdict(FAULT, "r", [])) == "partly"
    assert [b["model"] for b in sent] == ["judge-qwen", "judge-sonnet"]
    assert panel.last["disagree"] is True


def test_panel_from_env(monkeypatch):
    monkeypatch.setenv("LAB_GATEWAY_URL", "http://gw")
    monkeypatch.setenv("CHAOS_GATEWAY_KEY", "k")
    p = JudgePanel.from_env()
    assert (p.primary.model, p.secondary.model, p.audit_rate) == ("judge-qwen", "judge-sonnet", 0.2)


# --- scorer and catalog ------------------------------------------------------


def test_disagreement_flags_episode():
    from test_chaos_score import perfect  # noqa: PLC0415

    s = score(perfect(rca_verdict="partly", rca_judging={"disagree": True}))
    assert "judge-disagree" in s.flags and s.parts["rca"] == 12
    assert "judge-disagree" not in score(perfect(rca_judging={"disagree": False})).flags


def test_every_catalog_fault_has_a_mechanism_check():
    catalog = yaml.safe_load((REPO / "chaos" / "catalog.yaml").read_text())
    for fault in catalog["faults"]:
        ids = [c["id"] for c in fault.get("rca_checks") or []]
        assert "mechanism" in ids, fault["id"]
        assert all(c.get("check") for c in fault["rca_checks"]), fault["id"]
