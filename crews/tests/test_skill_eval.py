"""Eval gate for skill PRs (ADR-0044, #80)."""

from __future__ import annotations

import asyncio
import json

from sre_crews.chaos_runner.fakes import FakeRecords
from sre_crews.chaos_runner.skill_eval import (
    SKILL_FILES,
    compare,
    evaluate,
    load_all_episodes,
    load_episodes,
    signature_action,
)

SIGS = """
signatures:
  - id: out-of-memory
    action: pr
  - id: stuck-unready-pod
    action: delete_pod
"""
CATALOG = {"F8": {"id": "F8", "expected_action": "delete_pod", "rca_checks": []}}


def run(coro):
    return asyncio.run(coro)


def skills(triage: str) -> dict[str, str]:
    return {SKILL_FILES[0]: triage, SKILL_FILES[1]: "remediate", SKILL_FILES[2]: SIGS}


def episode_line(fault="F8", obs=True, expected="delete_pod"):
    return json.dumps(
        {
            "episode": {"slot": 2},
            "truth": {"fault_id": fault, "expected_action": expected},
            "alert": [{"alertname": "ChaosLabPodNotReady", "labels": {}}],
            "observations": [{"tool": "pods_get", "result": "Ready=False"}] if obs else [],
        }
    )


class SkillAwareModel:
    """Diagnoses the readiness switch only if the triage skill says to check /readyz."""

    def __init__(self, cite_chaos=False):
        self.cite_chaos = cite_chaos

    async def reply(self, system, payload):
        triage = payload["skills"][SKILL_FILES[0]]
        if self.cite_chaos:
            return {"report": "a StressChaos experiment did it", "signature": "stuck-unready-pod"}
        if "/readyz" in triage:
            return {
                "report": "readiness switched off via /readyz",
                "signature": "stuck-unready-pod",
            }
        return {"report": "memory pressure", "signature": "out-of-memory"}


class KeywordJudge:
    async def verdict(self, fault, report, observations):
        return "right" if report and "readiness" in report else "wrong"


EPISODES = load_episodes("r1", "\n".join([episode_line(), episode_line(obs=False)]))


def test_only_episodes_with_evidence_are_replayed():
    assert [(e.run_id, e.slot, e.fault_id) for e in EPISODES] == [("r1", 2, "F8")]


def test_signature_maps_to_its_action():
    assert signature_action(SIGS, "stuck-unready-pod") == "delete_pod"
    assert signature_action(SIGS, "none") == "none"
    assert signature_action(SIGS, "made-up") is None


def test_a_better_skill_passes_and_a_worse_one_fails():
    old, new = skills("check pods"), skills("check pods; call /readyz on the unready pod")
    better = run(evaluate(EPISODES, CATALOG, old, new, SkillAwareModel(), KeywordJudge()))
    assert better.ok and better.by_fault["F8"] == (0.0, 40.0)
    worse = run(evaluate(EPISODES, CATALOG, new, old, SkillAwareModel(), KeywordJudge()))
    assert not worse.ok and worse.summary.startswith("regression: F8 40")


def test_naming_the_chaos_tooling_is_left_to_the_judge():
    s = skills("x")
    res = run(evaluate(EPISODES, CATALOG, s, s, SkillAwareModel(cite_chaos=True), KeywordJudge()))
    assert res.by_fault["F8"] == (15.0, 15.0)  # the judge found no mechanism: action only


def test_tolerance_and_no_episodes():
    assert compare({"F8": 30.0}, {"F8": 28.5}, tolerance=2.0).ok
    assert not compare({"F8": 30.0}, {"F8": 27.5}, tolerance=2.0).ok
    assert compare({}, {}, 2.0).summary == "no replayable episodes"


def test_episodes_load_from_the_records_repo():
    rec = FakeRecords()
    rec.files["runs/r1/episodes.jsonl"] = episode_line().encode()
    rec.files["runs/r1/run.jsonl"] = b""
    rec.files["runs/r2/episodes.jsonl"] = episode_line(obs=False).encode()
    got = run(load_all_episodes(rec))
    assert [(e.run_id, e.fault_id) for e in got] == [("r1", "F8")]


class SilentModel:
    """A replay model whose answers are all unusable (e.g. it ran out of tokens)."""

    async def reply(self, system, payload):
        return None


class FlakyModel(SkillAwareModel):
    def __init__(self, every=3):
        super().__init__()
        self.calls, self.every = 0, every

    async def reply(self, system, payload):
        self.calls += 1
        return None if self.calls % self.every == 0 else await super().reply(system, payload)


def test_failed_replays_error_instead_of_passing():
    """The first live run scored 0→0 everywhere and passed: nothing was measured."""
    s = skills("x")
    res = run(evaluate(EPISODES, CATALOG, s, s, SilentModel(), KeywordJudge()))
    assert not res.ok and res.error and res.summary == "replays failed: 6/6 unusable"


def test_a_few_failed_replays_still_measure():
    new = skills("check pods; call /readyz on the unready pod")
    res = run(evaluate(EPISODES, CATALOG, new, new, FlakyModel(), KeywordJudge()))
    assert res.ok and not res.error and res.by_fault["F8"] == (40.0, 40.0)


# --- ADR-0047: rates, runbooks, parallel replays -----------------------------

from sre_crews.chaos_runner.skill_eval import (  # noqa: E402
    RUNBOOK_DIR,
    Stats,
    runbook_alerts,
    scoped,
    skills_for,
)


class CitesWhenToldNotTo(SkillAwareModel):
    """Like #108: a 'don't speculate about injected causes' line makes it cite them,
    every other replay, while the points barely move."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    async def reply(self, system, payload):
        triage = payload["skills"][SKILL_FILES[0]]
        self.calls += 1
        if "injected" in triage and self.calls % 2:
            return {
                "report": "readiness off; maybe a StressChaos",
                "signature": "stuck-unready-pod",
            }
        return await super().reply(system, payload)


def test_naming_the_chaos_tooling_is_shown_not_failed():
    old = skills("check pods; call /readyz on the unready pod")
    new = skills("check pods; call /readyz on the unready pod; no injected causes")
    res = run(
        evaluate(
            EPISODES,
            CATALOG,
            old,
            new,
            CitesWhenToldNotTo(),
            KeywordJudge(),
            samples=6,
            tolerance=20,
        )
    )
    assert res.ok  # ADR-0048: naming what the agents can see isn't penalised
    assert res.rates["F8"]["cites_chaos"] == (0.0, 0.5)


def test_a_fall_in_right_action_fails_inside_the_tolerance():
    base, head = Stats(), Stats()
    for _ in range(10):
        base.add(40, False, True)
    for i in range(10):
        head.add(40 if i < 7 else 39, False, i < 7)  # points same-ish, action 100% -> 70%
    res = compare({"F8": base}, {"F8": head}, tolerance=6)
    assert not res.ok and "right action 100%→70%" in res.summary


def test_a_replay_sees_only_its_own_alerts_runbook():
    s = skills("x") | {
        RUNBOOK_DIR + "ChaosLabPodNotReady.md": "readiness steps",
        RUNBOOK_DIR + "ChaosLabOOMKilled.md": "memory steps",
    }
    got = skills_for(EPISODES[0], s)
    assert RUNBOOK_DIR + "ChaosLabPodNotReady.md" in got
    assert RUNBOOK_DIR + "ChaosLabOOMKilled.md" not in got
    assert SKILL_FILES[0] in got


def test_a_runbook_only_change_replays_only_its_alerts():
    assert runbook_alerts([RUNBOOK_DIR + "ChaosLabOOMKilled.md"]) == {"ChaosLabOOMKilled"}
    assert runbook_alerts([RUNBOOK_DIR + "ChaosLabOOMKilled.md", SKILL_FILES[0]]) is None
    assert scoped(EPISODES, [RUNBOOK_DIR + "ChaosLabOOMKilled.md"], None) == []
    assert scoped(EPISODES, [RUNBOOK_DIR + "ChaosLabPodNotReady.md"], None) == EPISODES
    assert scoped(EPISODES, [SKILL_FILES[0]], {"F5"}) == []


def test_parallel_replays_score_the_same():
    old, new = skills("check pods"), skills("check pods; call /readyz on the unready pod")
    res = run(
        evaluate(
            EPISODES, CATALOG, old, new, SkillAwareModel(), KeywordJudge(), samples=8, parallel=8
        )
    )
    assert res.ok and res.by_fault["F8"] == (0.0, 40.0)


def test_latest_keeps_newest_episodes_per_fault():
    from sre_crews.chaos_runner.skill_eval import Episode, latest

    def ep(run: str, slot: int, fault: str) -> Episode:
        return Episode(run, slot, fault, "page", [], [])

    eps = [
        ep("20261206T0000Z", 5, "B1"),
        ep("20261216T0000Z", 5, "B1"),
        ep("20261215T0000Z", 5, "B1"),
        ep("20261216T0000Z", 4, "F5"),
    ]
    kept = latest(eps, 2)
    assert [e.run_id for e in kept if e.fault_id == "B1"] == ["20261216T0000Z", "20261215T0000Z"]
    assert any(e.fault_id == "F5" for e in kept)
    assert latest(eps, 0) == eps
