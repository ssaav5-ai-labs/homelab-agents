"""Test triage sender filtering, text extraction, and IMAP proxy connect."""

import os
import socket
import ssl
import subprocess
import sys
from pathlib import Path

import pytest

from job_search.triage import _allowed_senders, _connect_via_proxy, _extract, _ProxyIMAP4
from tests.fixtures import read_fixture


def test_allowed_senders_default():
    senders = _allowed_senders()
    assert "jobalerts-noreply@linkedin.com" in senders


def test_allowed_senders_from_env(monkeypatch):
    monkeypatch.setenv("TRIAGE_ALLOWED_SENDERS",
                       "jobalerts-noreply@linkedin.com, jobs-noreply@linkedin.com")
    senders = _allowed_senders()
    assert "jobalerts-noreply@linkedin.com" in senders
    assert "jobs-noreply@linkedin.com" in senders


def test_extract_allows_linkedin_sender():
    raw = read_fixture("is-hiring.eml")
    from_addr, dedup_key, plain, html, used_fallback, rejected = _extract(raw)
    assert "linkedin.com" in from_addr.lower()
    assert "Platform Reliability Engineer" in plain
    assert len(dedup_key) == 64
    assert used_fallback
    assert not rejected


def test_extract_rejects_unknown_sender():
    raw = read_fixture("spam.eml")
    from_addr, dedup_key, plain, html, used_fallback, rejected = _extract(raw)
    assert rejected
    assert plain == ""
    assert html == ""
    assert len(dedup_key) == 64


def test_extract_returns_plain_and_html():
    raw = read_fixture("is-hiring.eml")
    _from_addr, dedup_key, plain, html, used_fallback, rejected = _extract(raw)
    assert len(plain) > 0
    assert "AcmeCloud" in plain
    assert len(dedup_key) == 64
    assert not rejected


def test_triage_disabled_by_default():
    from job_search import triage
    assert not triage.ENABLED


def test_module_entry_point_runs_main():
    src = Path(__file__).resolve().parent.parent / "src"
    env = dict(os.environ)
    env["JOB_TRIAGE_ENABLED"] = "0"
    env["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    env["PYTHONPATH"] = str(src) + os.pathsep + env.get("PYTHONPATH", "")

    proc = subprocess.run(
        [sys.executable, "-m", "job_search.triage"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(src),
        timeout=120,
    )

    output = proc.stdout + proc.stderr
    assert proc.returncode == 0
    assert "job triage disabled" in output


def test_extract_dedup_key_stable_for_same_message_id():
    raw = read_fixture("is-hiring.eml")
    r1 = _extract(raw)
    r2 = _extract(raw)
    assert r1[1] == r2[1]
    assert len(r1[1]) == 64


def test_extract_fallback_key_when_no_message_id():
    raw = read_fixture("spam.eml")
    from_addr, dedup_key, plain, html, used_fallback, rejected = _extract(raw)
    assert rejected
    assert len(dedup_key) == 64
    assert plain == ""


def test_extract_fallback_key_used():
    import hashlib

    no_message_id = (
        b"From: LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>\r\n"
        b"Date: Mon, 01 Jan 2024 10:00:00 +0000\r\n"
        b"Subject: Test Alert\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"Some body text\r\n"
    )
    result = _extract(no_message_id)
    from_addr, dedup_key, plain, html, used_fallback, rejected = result
    assert "linkedin" in from_addr.lower()
    assert not rejected
    assert used_fallback
    assert len(dedup_key) == 64
    expected = hashlib.sha256(
        b"Mon, 01 Jan 2024 10:00:00 +0000|"
        b"LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>|Test Alert"
    ).hexdigest()
    assert dedup_key == expected


def test_rejected_sender_still_returns_dedup_key():
    non_linkedin = (
        b"From: Bad Sender <spammer@example.com>\r\n"
        b"Date: Mon, 01 Jan 2024 10:00:00 +0000\r\n"
        b"Subject: Buy stuff\r\n"
        b"Message-ID: <abc123@example.com>\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"Spam body\r\n"
    )
    from_addr, dedup_key, plain, html, used_fallback, rejected = _extract(non_linkedin)
    assert rejected
    assert "spammer@example.com" in from_addr.lower()
    assert len(dedup_key) == 64
    assert plain == ""
    assert html == ""
    assert not used_fallback


class _FakeProxySocket:
    def __init__(self, response):
        self.sent = b""
        self._response = response

    def sendall(self, data):
        self.sent += data

    def recv(self, _n):
        return self._response


def test_connect_via_proxy_sends_connect_line(monkeypatch):
    fake = _FakeProxySocket(b"HTTP/1.1 200 Connection established\r\n\r\n")
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout=None: fake)
    ctx = ssl.create_default_context()
    monkeypatch.setattr(ctx, "wrap_socket", lambda sock, server_hostname: (sock, server_hostname))

    result = _connect_via_proxy("http://proxy.example.com:3128", "imap.gmail.com", 993, ctx)

    assert result == (fake, "imap.gmail.com")
    assert fake.sent == b"CONNECT imap.gmail.com:993 HTTP/1.1\r\nHost: imap.gmail.com:993\r\n\r\n"


def test_connect_via_proxy_rejects_non_200(monkeypatch):
    fake = _FakeProxySocket(b"HTTP/1.1 403 Forbidden\r\n\r\n")
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout=None: fake)
    ctx = ssl.create_default_context()

    with pytest.raises(ConnectionError, match="403"):
        _connect_via_proxy("http://proxy.example.com:3128", "imap.gmail.com", 993, ctx)


def test_proxy_imap_reads_greeting_through_tunnel():
    class FakeTunnel:
        def __init__(self):
            self.sent = b""
            self._tag = b""
            self._stage = 0

        def sendall(self, data):
            self.sent += data
            self._tag = data.split(b" ")[0]

        def makefile(self, _mode):
            return self

        def readline(self, _n):
            if self._stage == 0:
                self._stage = 1
                return b"* OK IMAP4rev1 Service Ready\r\n"
            if self._stage == 1:
                self._stage = 2
                return b"* CAPABILITY IMAP4rev1\r\n"
            if self._stage == 2:
                self._stage = 3
                return self._tag + b" OK CAPABILITY completed\r\n"
            return b""

    tunnel = FakeTunnel()
    conn = _ProxyIMAP4("imap.gmail.com", 993, tunnel)

    assert conn.sock is tunnel
    assert conn.welcome == b"* OK IMAP4rev1 Service Ready"

def test_tier_lines_group_and_keep_source_line():
    import re

    from job_search.parse import RoleRecord
    from job_search.triage import _tier_lines

    def role(t, i):
        return RoleRecord(title=t, company="AcmeCloud", location="Dublin",
                          url=f"https://www.linkedin.com/comm/jobs/view/{i}/?trk=x",
                          source="linkedin", source_id=str(i))

    scored = [
        (role("Head of Platform", 1), {"score": 82, "why": "fits"}, None),
        (role("Platform Lead", 2), {"score": 55, "why": "scope"}, "location: London"),
        (role("IT Manager", 3), {"score": 20, "why": "no"}, None),
    ]
    text = "\n".join(_tier_lines(scored, 70, 50))
    assert text.index("### High (70+)") < text.index("Head of Platform")
    assert text.index("### Medium (50-69)") < text.index("Platform Lead")
    assert text.index("### Low (under 50)") < text.index("IT Manager")
    assert "⚑ location: London" in text
    assert "https://www.linkedin.com/jobs/view/2/" in text and "trk=" not in text
    assert len(re.findall(r"- Source: linkedin \((\d+)\)", text)) == 3


def test_tier_lines_empty():
    from job_search.triage import _tier_lines

    assert _tier_lines([], 70, 50) == []


def _run_triage(monkeypatch, backfill: bool, processed: dict):
    from job_search import triage

    raw = read_fixture("multi-job-digest.eml")
    _, key, *_ = triage._extract(raw)
    written = {}

    class _Conn:
        def logout(self):
            pass

    monkeypatch.setattr(triage, "ENABLED", True)
    monkeypatch.setattr(triage, "BACKFILL", backfill)
    monkeypatch.setattr(triage, "_imap_connect", lambda: _Conn())
    monkeypatch.setattr(triage, "_fetch_new_alerts", lambda conn: [raw])
    monkeypatch.setattr(triage, "read_processed_state",
                        lambda: {k: "2026-11-20" for k in processed.get("keys", [])} | (
                            {key: "2026-11-20"} if processed.get("this") else {}))
    monkeypatch.setattr(triage, "read_digest", lambda d: "")
    monkeypatch.setattr(triage, "read_recent_digests", lambda days: {})
    monkeypatch.setattr(triage, "read_roles", lambda: [])
    monkeypatch.setattr(triage, "evaluate_rules",
                        lambda recs: [(r, "location: London") for r in recs])
    calls = processed.setdefault("calls", [])

    def _fake_score(text, title="", title_only=False):
        calls.append((text, title, title_only))
        return {"score": 40, "why": "w", "title_only": title_only}

    class _Lookup:
        spent_s = 0.0
        exhausted = False

        def __init__(self, **kw):
            pass

        def find(self, company, title):
            return (("Full ad text", "https://boards.greenhouse.io/x/jobs/1")
                    if processed.get("ad") else ("", ""))

    monkeypatch.setattr(triage, "_score_role", _fake_score)
    monkeypatch.setattr(triage, "AdLookup", _Lookup)
    monkeypatch.setattr(triage, "write_digest_and_state",
                        lambda name, content, state: written.update(name=name, content=content,
                                                                    state=state) or "sha")
    triage.run()
    return written, key


def test_backfill_reassesses_processed_email(monkeypatch):
    written, key = _run_triage(monkeypatch, backfill=True, processed={"this": True})
    assert written["name"].endswith("-backfill")
    assert written["content"].startswith("# Backfill digest")
    assert "already processed: 0" in written["content"]
    assert "### Low (under 50)" in written["content"]
    assert "⚑ location: London" in written["content"]
    assert key in written["state"]


def test_daily_skips_processed_email(monkeypatch):
    written, _ = _run_triage(monkeypatch, backfill=False, processed={"this": True})
    assert "-backfill" not in written["name"]
    assert "already processed: 1" in written["content"]
    assert "Job links in new emails: 0, parsed roles: 0" in written["content"]


def test_digest_reports_job_links_vs_parsed(monkeypatch):
    written, _ = _run_triage(monkeypatch, backfill=False, processed={})
    import re
    m = re.search(r"Job links in new emails: (\d+), parsed roles: (\d+)", written["content"])
    assert m and int(m.group(1)) > 0 and m.group(1) == m.group(2)


def test_since_days_env(monkeypatch):
    from job_search.triage import _since_days

    assert _since_days() == 2
    monkeypatch.setenv("TRIAGE_SINCE_DAYS", "30")
    assert _since_days() == 30


def test_triage_scores_title_only_when_no_ad(monkeypatch):
    processed: dict = {}
    written, _ = _run_triage(monkeypatch, backfill=True, processed=processed)
    assert processed["calls"] and all(c[2] for c in processed["calls"])
    assert all(c[0].startswith("Title: ") and c[1] for c in processed["calls"])
    assert "· title-only" in written["content"]
    assert "Full ads found on public job boards: 0 of" in written["content"]


def test_triage_scores_full_ad_when_found(monkeypatch):
    processed: dict = {"ad": True}
    written, _ = _run_triage(monkeypatch, backfill=True, processed=processed)
    assert processed["calls"] and not any(c[2] for c in processed["calls"])
    assert all("Full ad text" in c[0] for c in processed["calls"])
    assert "full ad: https://boards.greenhouse.io/x/jobs/1" in written["content"]
    assert "title-only" not in written["content"].split("## All scored roles")[1]


def test_score_one_survives_lookup_error(monkeypatch):
    from job_search import triage
    from job_search.parse import RoleRecord

    class _Boom:
        def find(self, company, title):
            raise RuntimeError("proxy down")

    monkeypatch.setattr(triage, "_score_role",
                        lambda text, title="", title_only=False: {"score": 1,
                                                                  "title_only": title_only})
    role = RoleRecord(title="Head of SRE", company="Acme", location="Dublin")
    assert triage._score_one(role, _Boom())["title_only"] is True
