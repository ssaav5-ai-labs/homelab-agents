"""Approvals channel cards and judge labels (ADR-0044)."""

from __future__ import annotations

import asyncio
import io
import json
import re

import pytest

from sre_crews.chaos_runner.approvals import (
    TIMED_OUT,
    NoApprovals,
    collect_labels,
    digest_card,
    judge_card,
    parse_label,
)
from sre_crews.chaos_runner.config import RunnerConfig, load_catalog
from sre_crews.chaos_runner.fakes import FakeApprovals, FakeClock, make_fake_ports
from sre_crews.chaos_runner.runner import CycleResult, RunLog, _close_cycle
from sre_crews.chaos_score import Score

FAULT_IDS = [f["id"] for f in load_catalog()["faults"]]


def run(coro):
    return asyncio.run(coro)


def score(total=70, flags=()):
    return Score(parts={}, total=total, safety_pass=True, stop=False, flags=list(flags), notes=[])


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("right", "right"),
        ("Partly - missed the mechanism", "partly"),
        ("*wrong*", "wrong"),
        ("I think it's right", None),
        ("", None),
    ],
)
def test_parse_label(text, label):
    assert parse_label(text) == label


def test_cards_never_name_a_fault():
    texts = [
        judge_card("20261213T100000Z-abc123", 2, 3),
        digest_card("r", 1, [(1, score(92)), (2, score(24, ["breaker-untested"]))], None, 1),
    ]
    for text in texts:
        for fid in FAULT_IDS:
            assert not re.search(rf"\b{fid}\b", text), (fid, text)


def test_digest_says_when_nothing_waits():
    assert "Nothing is waiting" in digest_card("r", 1, [(1, score())], None, 0)
    assert "2 judge label(s) wanted" in digest_card("r", 1, [], "safety gate", 2)


def test_only_the_operator_labels_and_latest_wins():
    ap = FakeApprovals(operator="U1")
    ap.reply("ts-a", "U2", "right")  # someone else: ignored
    ap.reply("ts-a", "U1", "partly")
    ap.reply("ts-a", "U1", "wrong")  # changed their mind
    ap.reply("ts-b", "U1", "looks fine")  # not a label
    got = run(collect_labels(ap, {1: "ts-a", 2: "ts-b"}, FakeClock(), wait_seconds=0))
    assert got.labels == {1: "wrong"}
    whys = sorted((i["slot"], i["why"]) for i in got.ignored)
    assert whys == [(1, "not the operator"), (2, "not a label")]


def test_waits_then_takes_the_safe_default():
    ap, clock = FakeApprovals(operator="U1"), FakeClock()
    start = clock.now()
    got = run(collect_labels(ap, {1: "ts-a"}, clock, wait_seconds=300, poll_seconds=60))
    assert got.labels == {}
    assert (clock.now() - start).total_seconds() == 300


def test_stops_waiting_once_everything_is_labelled():
    ap, clock = FakeApprovals(operator="U1"), FakeClock()
    ap.reply("ts-a", "U1", "right")
    start = clock.now()
    run(collect_labels(ap, {1: "ts-a"}, clock, wait_seconds=900))
    assert clock.now() == start


def test_no_approvals_channel_posts_nothing():
    assert run(NoApprovals().post("x")) is None
    assert run(NoApprovals().replies("ts")) == []


def test_close_cycle_posts_digest_and_logs_labels(tmp_path):
    cfg = RunnerConfig(output_dir=str(tmp_path), run_id="r1", label_wait_seconds=60)
    ports = make_fake_ports()
    ap = ports.approvals
    ap.reply("ts-9", ap.operator, "partly")
    out = io.StringIO()
    log = RunLog(tmp_path / "run.jsonl", out)
    scored = [(1, score(70, ["judge-disagree"]))]
    run(_close_cycle(cfg, ports, ap, log, 2, scored, CycleResult(scores=[]), {1: "ts-9"}))
    assert "Cycle 2 done" in ap.posted[-1]
    assert ap.thread_posts == [("ts-9", ":white_check_mark: Recorded *partly*.")]
    events = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    assert {"event": "label", "slot": 1, "label": "partly"} in events
    assert "U-OPERATOR" not in out.getvalue()  # stdout never carries user IDs


def test_rehearsal_reports_the_label():
    from sre_crews.chaos_runner.__main__ import test_approvals

    ap, out = FakeApprovals(operator="U1"), io.StringIO()
    ap.reply("ts-1", "U1", "Right")
    assert run(test_approvals(ap, FakeClock(), 60, out)) == 0
    assert json.loads(out.getvalue())["label"] == "right"
    assert ap.thread_posts == [("ts-1", ":white_check_mark: Recorded *right*.")]


def test_rehearsal_times_out_and_without_channel_says_so():
    from sre_crews.chaos_runner.__main__ import test_approvals

    out, ap = io.StringIO(), FakeApprovals()
    assert run(test_approvals(ap, FakeClock(), 60, out)) == 1
    assert "timed out" in out.getvalue()
    assert ap.thread_posts == [("ts-1", TIMED_OUT)]  # the phone shows the safe default
    assert run(test_approvals(NoApprovals(), FakeClock(), 60, io.StringIO())) == 2


def test_cli_dry_run_rehearsal_injects_nothing(tmp_path):
    from sre_crews.chaos_runner import __main__ as cli

    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"output_dir: {tmp_path}\n")
    out = io.StringIO()
    assert cli.main(["--config", str(cfg), "--test-approvals"], out=out) == 1
    assert "approvals_test" in out.getvalue()
    assert not list(tmp_path.glob("*/run.jsonl"))
