"""Harness freeze and Hermes memory check for game days (ADR-0044, #85)."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json

import pytest

from sre_crews.chaos_runner.config import RunnerConfig
from sre_crews.chaos_runner.fakes import FakeHarness, FakeRecords, make_fake_ports
from sre_crews.chaos_runner.freeze import (
    HERMES_CONFIG,
    baseline_path,
    check_harness,
    code_fingerprint,
    config_fingerprint,
    memory_is_off,
)
from sre_crews.chaos_runner.runner import run_cycle


def run(coro):
    return asyncio.run(coro)


def cfg(**kw):
    return RunnerConfig(game_day="gd2", **kw)


def test_first_cycle_records_the_baseline_then_matches():
    src, rec = FakeHarness(), FakeRecords()
    first = run(check_harness(cfg(), src, rec))
    assert first["ok"] and first["baseline"]
    saved = json.loads(rec.files["game-days/gd2/harness.json"])
    assert saved["game_day"] == "gd2" and "code" in saved["fingerprint"]
    again = run(check_harness(cfg(), src, rec))
    assert again["ok"] and not again["baseline"]


def test_a_changed_alert_rule_stops_the_cycle():
    src, rec = FakeHarness(), FakeRecords()
    run(check_harness(cfg(), src, rec))
    src.files["platform/monitoring/rules.yaml"] = "groups: [changed]\n"
    got = run(check_harness(cfg(), src, rec))
    assert not got["ok"]
    assert "platform/monitoring/rules.yaml" in got["reason"]


def test_skills_may_change_and_are_recorded():
    src, rec = FakeHarness(), FakeRecords()
    run(check_harness(cfg(), src, rec))
    src.skills_commit = "def5678"
    got = run(check_harness(cfg(), src, rec))
    assert got["ok"] and got["skills_commit"] == "def5678"


def test_fault_list_may_change_but_timeouts_may_not():
    base = config_fingerprint(cfg())
    assert config_fingerprint(cfg(faults=["F2", "F6"], run_id="20261213T000000Z-aaaaaa")) == base
    assert config_fingerprint(cfg(detect_timeout=60)) != base


def test_hermes_memory_must_be_off():
    assert memory_is_off("memory:\n  memory_enabled: false\n  user_profile_enabled: false\n")
    assert not memory_is_off("memory:\n  memory_enabled: false\n")  # profile left on by default
    assert not memory_is_off("agent: {}\n")
    src = FakeHarness()
    src.files[HERMES_CONFIG] = "agent: {}\n"
    got = run(check_harness(cfg(), src, FakeRecords()))
    assert not got["ok"] and "memory is on" in got["reason"]


def test_code_fingerprint_is_stable_and_game_day_is_validated():
    assert code_fingerprint() == code_fingerprint()
    with pytest.raises(ValueError):
        baseline_path("../main")


def test_game_day_cycle_stops_before_selecting_when_memory_is_on(tmp_path):
    ports = make_fake_ports()
    ports.harness.files[HERMES_CONFIG] = "agent: {}\n"
    c = dataclasses.replace(cfg(), output_dir=str(tmp_path))
    out = io.StringIO()
    result = run(run_cycle(c, ports, 1, faults=["F8"], out=out))
    assert result.stopped and "memory is on" in result.stopped
    assert result.scores == []
    assert "not started" in ports.approvals.posted[-1]
    assert '"event": "select"' not in out.getvalue()


def test_non_game_day_runs_skip_the_check(tmp_path):
    ports = make_fake_ports()
    ports.harness = None  # would fail the check if it ran
    c = RunnerConfig(output_dir=str(tmp_path))
    out = io.StringIO()
    run(run_cycle(c, ports, 1, faults=["F8"], out=out))
    assert '"event": "harness"' not in out.getvalue()
