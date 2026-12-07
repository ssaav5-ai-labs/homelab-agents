import asyncio
import json
from datetime import UTC, datetime

from rca_fixture import sample_history
from starlette.testclient import TestClient

from sre_crews import incident_report as ir
from sre_crews import server

NOW = datetime(2026, 12, 6, 21, 15, 10, tzinfo=UTC)

PAYLOAD = {
    "title": "podinfo crash-looped after drift",
    "namespace": "chaos-lab",
    "service": "podinfo",
    "started_at": "2026-12-06T21:02:00Z",
    "signature": "crash-loop-after-drift",
    "confidence": "high",
    "alerts": [
        {
            "alertname": "ChaosLabPodNotReady",
            "severity": "warning",
            "startsAt": "2026-12-06T21:08:20Z",
        }
    ],
    "action": {
        "name": "sync_app",
        "target": "chaos-lab",
        "mode": "executed",
        "verified": True,
        "at": "21:13:57",
    },
    "events": [
        {"at": "21:02:00", "lane": "signal", "label": "crash loop"},
        {"at": "nonsense"},
        "junk",
    ],
    "evidence": [{"source": "pod logs", "finding": "unknown flag"}],
    "went_well": "one string is fine",
}


def test_build_rca_is_lenient_and_fills_known_facts():
    rca = ir.build_rca(PAYLOAD, now=NOW)
    assert rca.id == "RCA-20261206-2102-podinfo"
    assert rca.detected_at == datetime(2026, 12, 6, 21, 8, 20, tzinfo=UTC)
    assert rca.action.at == datetime(2026, 12, 6, 21, 13, 57, tzinfo=UTC)
    assert rca.status == "Resolved"  # verified action
    assert rca.resolved_at == rca.action.at
    assert rca.went_well == ["one string is fine"]
    lanes = sorted(e.lane for e in rca.events)
    assert lanes == ["detect", "remediate", "signal"]  # alert and action added
    assert ir.outcome(rca) == "verified"


def test_id_is_a_safe_file_name():
    rca = ir.build_rca({**PAYLOAD, "service": "Pod Info/../x"}, now=NOW)
    assert rca.id == "RCA-20261206-2102-podinfo..x"


def test_empty_payload_still_renders():
    rca = ir.build_rca({}, now=NOW)
    assert rca.status == "Open"
    assert ir.outcome(rca) == "none"


def test_signal_queries_strip_injection():
    q = ir.signal_queries('chaos-lab"}) or vector(1', "podinfo")
    assert all('"}) or' not in expr for _, _, expr, _ in q)


def test_store_history_and_page(tmp_path, monkeypatch):
    monkeypatch.setenv("RCA_DIR", str(tmp_path))
    rca = ir.build_rca(PAYLOAD, now=NOW)
    key = ir.store(rca, "<p>page</p>")
    assert ir.read_page(key) == "<p>page</p>"
    assert ir.read_page("../history") is None
    assert ir.read_page("x" * 30) is None
    history = ir.load_history(now=NOW)
    assert [(p.signature, p.outcome, p.ttd_s, p.ttr_s) for p in history] == [
        ("crash-loop-after-drift", "verified", 380.0, 717.0)
    ]


def test_tool_end_to_end_without_prometheus(tmp_path, monkeypatch):
    monkeypatch.setenv("RCA_DIR", str(tmp_path))

    async def no_signals(rca):
        return []

    monkeypatch.setattr(ir, "fetch_signals", no_signals)
    out = json.loads(asyncio.run(ir.incident_report(PAYLOAD)))
    assert out["file"].endswith(".html")
    key = out["url"].rsplit("/", 1)[1].removesuffix(".html")
    client = TestClient(server.app)
    resp = client.get(f"/rca/{key}.html")  # no bearer token: the key is the credential
    assert resp.status_code == 200
    assert "podinfo crash-looped after drift" in resp.text
    assert resp.headers["cache-control"] == "no-store"
    assert client.get("/rca/" + "a" * 32 + ".html").status_code == 404
    assert client.post("/mcp").status_code == 401  # everything else still needs the token


def test_history_fixture_is_valid():
    assert all(p.outcome in ir.OUTCOMES for p in sample_history())
