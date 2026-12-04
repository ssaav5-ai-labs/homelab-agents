"""Fault windows from Loki and episode records to the private records repo. No network."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from sre_crews.chaos_runner import __main__ as cli
from sre_crews.chaos_runner.config import RunnerConfig
from sre_crews.chaos_runner.durable import (
    GitHubRecords,
    LokiWindows,
    RecordsUnavailable,
    record_files,
    save_records,
    windows_from_streams,
)
from sre_crews.chaos_runner.fakes import FakeClock, FakeRecords
from sre_crews.chaos_runner.runner import run_cycle, windows_from_events

T0 = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


def run(coro):
    return asyncio.run(coro)


def ev(name, slot, **kw):
    return {"event": name, "slot": slot, **kw}


class Resp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# --- windows ------------------------------------------------------------------


def test_windows_pair_inject_and_cleanup_and_close_open_ones():
    events = [
        ev("inject", 1, injected_at=T0.isoformat()),
        ev("cleanup", 1, at=(T0 + timedelta(minutes=20)).isoformat()),
        ev("inject", 2, injected_at=(T0 + timedelta(hours=1)).isoformat()),  # pod died
    ]
    got = windows_from_events(events, timedelta(seconds=1500))
    assert got == [
        (T0, T0 + timedelta(minutes=20)),
        (T0 + timedelta(hours=1), T0 + timedelta(hours=1, seconds=1500)),
    ]


def _line(event: dict, cri: bool = False) -> str:
    raw = json.dumps(event)
    return f"2026-12-03T10:00:00.1Z stdout F {raw}" if cri else raw


def test_streams_keep_runs_apart_and_skip_noise():
    # Two Jobs, both with slot 1: pairing must not cross pods.
    a = [
        ["1", _line(ev("inject", 1, injected_at=T0.isoformat()))],
        ["2", "not json"],
        ["3", _line({"event": "watch", "slot": 1})],
        ["4", _line(ev("cleanup", 1, at=(T0 + timedelta(minutes=5)).isoformat()), cri=True)],
    ]
    t1 = T0 + timedelta(days=1)
    b = [
        ["9", _line(ev("cleanup", 1, at=(t1 + timedelta(minutes=7)).isoformat()))],
        ["8", _line(ev("inject", 1, injected_at=t1.isoformat()))],  # out of order in the stream
    ]
    streams = [{"stream": {"pod": "dry-a"}, "values": a}, {"stream": {"pod": "dry-b"}, "values": b}]
    assert windows_from_streams(streams) == [
        (T0, T0 + timedelta(minutes=5)),
        (t1, t1 + timedelta(minutes=7)),
    ]


def test_loki_query_shape_and_parse():
    seen = {}
    now = T0 + timedelta(days=2)

    def http(req, timeout=None):
        seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
        body = {
            "status": "success",
            "data": {
                "result": [
                    {
                        "stream": {"pod": "p"},
                        "values": [
                            ["1", _line(ev("inject", 1, injected_at=T0.isoformat()))],
                            [
                                "2",
                                _line(ev("cleanup", 1, at=(T0 + timedelta(minutes=3)).isoformat())),
                            ],
                        ],
                    }
                ]
            },
        }
        return Resp(json.dumps(body).encode())

    loki = LokiWindows("https://g.example/", "glsa_x", http=http, clock=lambda: now)
    got = run(loki.past(T0 - timedelta(days=5)))
    assert got == [(T0, T0 + timedelta(minutes=3))]
    url = urlparse(seen["url"])
    assert url.path == "/api/datasources/proxy/uid/grafanacloud-logs/loki/api/v1/query_range"
    q = parse_qs(url.query)
    assert q["query"] == ['{namespace="chaos", container="runner"} |= "\\"event\\""']
    assert q["start"] == [str(int((T0 - timedelta(days=5)).timestamp() * 1e9))]
    assert q["end"] == [str(int(now.timestamp() * 1e9))]
    assert seen["auth"] == "Bearer glsa_x"


@pytest.mark.parametrize(
    "http",
    [
        lambda req, timeout=None: (_ for _ in ()).throw(OSError("down")),
        lambda req, timeout=None: Resp(b'{"status": "error"}'),
        lambda req, timeout=None: Resp(b"<html>"),
    ],
)
def test_loki_failure_means_no_windows(http, caplog):
    assert run(LokiWindows("https://g", "glsa_secret", http=http).past(T0)) == []
    assert "glsa_secret" not in caplog.text


class Windows:
    def __init__(self, result=None, fail=False):
        self.result, self.fail, self.since = result or [], fail, None

    async def past(self, since):
        self.since = since
        if self.fail:
            raise RuntimeError("loki down")
        return self.result


@pytest.mark.parametrize("fail", [False, True])
def test_run_cycle_ranks_with_the_windows_port_and_fails_safe(tmp_path, fail):
    cfg = RunnerConfig(output_dir=str(tmp_path), run_id="r1")
    ports = cli.dry_run_ports(cfg)
    ports.remediation_log.set_breaker("open", "stop right after select")
    window = (T0, T0 + timedelta(minutes=20))
    ports.windows = Windows([window], fail=fail)
    run(run_cycle(cfg, ports, 1, None, out=io.StringIO()))
    assert ports.windows.since == ports.clock.now() - timedelta(days=7)
    assert ports.inventory._called_with == [[] if fail else [window]]


# --- records ------------------------------------------------------------------


@pytest.fixture(scope="module")
def app_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


class FakeGitHub:
    def __init__(self, fail_on: str | None = None, code: int = 403):
        self.calls: list[tuple[str, str, str, dict | None]] = []
        self.fail_on, self.code = fail_on, code

    def __call__(self, req, timeout=None):
        body = json.loads(req.data) if req.data else None
        path = req.full_url.removeprefix("https://api.github.com")
        self.calls.append((req.get_method(), path, req.get_header("Authorization"), body))
        if self.fail_on and self.fail_on in path:
            raise HTTPError(req.full_url, self.code, "nope", {}, io.BytesIO(b"{}"))
        if path.endswith("/access_tokens"):
            return Resp(b'{"token": "ghs_installtoken"}')
        return Resp(b'{"content": {}}')


def test_records_committed_to_private_repo_main(app_key):
    pem, public = app_key
    gh = FakeGitHub()
    store = GitHubRecords("123", "456", pem, "org/records", http=gh, now=lambda: 1_800_000_000)
    files = {"episodes.jsonl": b'{"truth": {"fault_id": "F8"}}\n', "run.jsonl": b"{}\n"}
    where = run(store.save("20261204T170000Z-abc123", files))

    method, path, auth, _ = gh.calls[0]
    assert (method, path) == ("POST", "/app/installations/456/access_tokens")
    claims = jwt.decode(
        auth.removeprefix("Bearer "),
        public,
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims["iss"] == "123" and claims["exp"] - claims["iat"] <= 600
    puts = gh.calls[1:]
    assert [(m, p) for m, p, _, _ in puts] == [
        ("PUT", "/repos/org/records/contents/runs/20261204T170000Z-abc123/episodes.jsonl"),
        ("PUT", "/repos/org/records/contents/runs/20261204T170000Z-abc123/run.jsonl"),
    ]
    assert all(a == "Bearer ghs_installtoken" and b["branch"] == "main" for _, _, a, b in puts)
    assert base64.b64decode(puts[0][3]["content"]) == files["episodes.jsonl"]
    assert where.endswith("org/records/tree/main/runs/20261204T170000Z-abc123")


def test_records_default_repo_is_the_private_one(monkeypatch):
    for name in ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("CHAOS_RECORDS_REPO", raising=False)
    store = GitHubRecords.from_env()
    assert store._repo == "ssaav5-ai-labs/homelab-chaos-records"
    with pytest.raises(RecordsUnavailable) as exc:
        run(store.save("r1", {"episodes.jsonl": b"x"}))
    assert "GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID, GITHUB_APP_PRIVATE_KEY" in str(exc.value)


def test_records_http_error_names_the_call_not_the_secrets(app_key):
    pem, _ = app_key
    gh = FakeGitHub(fail_on="/contents/", code=404)
    store = GitHubRecords("123", "456", pem, "org/records", http=gh)
    with pytest.raises(RecordsUnavailable) as exc:
        run(store.save("r1", {"episodes.jsonl": b"x"}))
    msg = str(exc.value)
    assert "HTTP 404" in msg and "ghs_installtoken" not in msg and "PRIVATE KEY" not in msg
    assert exc.value.__cause__ is None


def test_records_bad_key_and_bad_run_id(app_key):
    pem, _ = app_key
    with pytest.raises(RecordsUnavailable) as exc:
        run(GitHubRecords("1", "2", "not a key", "o/r", http=FakeGitHub()).save("r1", {"a": b"x"}))
    assert "not a key" not in str(exc.value)
    with pytest.raises(RecordsUnavailable):
        run(GitHubRecords("1", "2", pem, "o/r", http=FakeGitHub()).save("../main", {"a": b"x"}))


class Ports:
    def __init__(self, records):
        self.records = records
        self.clock = FakeClock()


def _run_dir(tmp_path, episodes=True):
    d = tmp_path / "r1"
    d.mkdir()
    (d / "run.jsonl").write_text('{"event": "inject", "fault_id": "F8"}\n')
    if episodes:
        (d / "episodes.jsonl").write_text('{"truth": {"fault_id": "F8"}}\n')
    return d


def test_save_records_success_and_nothing_to_save(tmp_path):
    out, ports = io.StringIO(), Ports(FakeRecords())
    d = _run_dir(tmp_path)
    assert run(save_records(d, "r1", ports, out, 1800))
    assert set(ports.records.saved["r1"]) == {"run.jsonl", "episodes.jsonl"}
    assert json.loads(out.getvalue())["event"] == "records_saved"

    empty = tmp_path / "e"
    empty.mkdir()
    assert record_files(empty) == {}
    assert run(save_records(empty, "e", Ports(FakeRecords()), io.StringIO(), 1800))


def test_save_records_failure_holds_the_pod_and_keeps_truth_off_stdout(tmp_path):
    out = io.StringIO()
    ports = Ports(FakeRecords(fail=RecordsUnavailable("POST /x: HTTP 500")))
    start = ports.clock.now()
    assert not run(save_records(_run_dir(tmp_path), "r1", ports, out, 1800))
    line = json.loads(out.getvalue())
    assert line["event"] == "records_unsaved" and line["reason"] == "POST /x: HTTP 500"
    assert ports.clock.now() - start == timedelta(seconds=1800)
    assert "F8" not in out.getvalue() and "truth" not in out.getvalue()


# --- CLI ----------------------------------------------------------------------


def _cfg_file(tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text(yaml.safe_dump({"output_dir": str(tmp_path), "records_hold_seconds": 7}))
    return str(f)


def test_cli_dry_run_saves_records_to_the_fake(tmp_path):
    out = io.StringIO()
    assert cli.main(["--config", _cfg_file(tmp_path)], out=out) == 0
    events = [json.loads(x)["event"] for x in out.getvalue().splitlines()]
    assert "records_saved" in events and events[-1] == "done"


def test_cli_live_exits_5_when_records_unsaved(tmp_path, monkeypatch):
    cfg = RunnerConfig.from_yaml(_cfg_file(tmp_path))
    ports = cli.dry_run_ports(cfg)
    ports.records = FakeRecords(fail=RecordsUnavailable("GitHub App not configured: GITHUB_APP_ID"))
    monkeypatch.setattr(cli, "live_ports", lambda: ports)
    out = io.StringIO()
    before = ports.clock.now()
    assert cli.main(["--live", "--config", _cfg_file(tmp_path), "--faults", "F8"], out=out) == 5
    unsaved = [json.loads(x) for x in out.getvalue().splitlines() if "records_unsaved" in x]
    assert unsaved and unsaved[0]["hold_seconds"] == 7
    assert ports.clock.now() - before >= timedelta(seconds=7)
