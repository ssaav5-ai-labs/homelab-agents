"""Retro crew: lessons from scored episodes, as skill PRs (ADR-0044, #82)."""

from __future__ import annotations

import asyncio
import io
import json

from sre_crews.chaos_runner.config import load_catalog
from sre_crews.chaos_runner.retro import LABEL, RETRO_FILES, propose, run_retro, shortfall
from sre_crews.chaos_runner.runner import RunLog

CATALOG = load_catalog()
F8 = next(f for f in CATALOG["faults"] if f["id"] == "F8")
TRIAGE = RETRO_FILES["alert-triage"]
SIGS = RETRO_FILES["fault-signatures"]
SKILLS = {
    TRIAGE: "## Steps\n1. Read the pod and its events.\n2. Check recent rollouts.\n",
    SIGS: "signatures: []\n",
}


def run(coro):
    return asyncio.run(coro)


def episode(rca=12, action=15, report="pod not Ready", missed=("mechanism",), slot=3):
    """Like game day 1's F8 in cycle 3: right pod and symptom, mechanism missed."""
    checks = [
        {"id": c, "result": "miss" if c in missed else "hit"}
        for c in ("where", "symptom", "mechanism")
    ]
    return {
        "episode": {"slot": slot},
        "truth": {"fault_id": "F8", "expected_action": "delete_pod"},
        "report": report,
        "score": {"parts": {"rca": rca, "right_action": action}},
        "judging": {"primary": {"checks": checks}},
        "alert": [{"alertname": "ChaosLabPodNotReady"}],
        "observations": [{"tool": "pods_get", "result": "Ready=False, restartCount 0"}],
    }


class Model:
    def __init__(self, reply):
        self.reply_value, self.seen = reply, None

    async def reply(self, system, payload):
        self.seen = payload
        return self.reply_value


READINESS = {
    "file": "alert-triage",
    "old_string": "2. Check recent rollouts.",
    "new_string": "2. Check recent rollouts.\n3. If a pod is Running with 0 restarts but never "
    "Ready, call its readiness endpoint and read the reply: the app may be reporting "
    "itself unready on purpose.",
    "why": "A Running pod that never turns Ready: read its readiness endpoint's reply",
}


class Repo:
    def __init__(self, branches=()):
        self.branches, self.prs = set(branches), []

    def read(self, path):
        return SKILLS[path]

    def branch_exists(self, b):
        return b in self.branches

    def open_pr(self, branch, files, title, body, label="x"):
        self.prs.append(
            {"branch": branch, "files": files, "title": title, "body": body, "label": label}
        )
        return f"https://example.invalid/{len(self.prs)}"


def test_game_day_1_f8_gets_a_readiness_lesson():
    model = Model(READINESS)
    lesson, why = run(propose(episode(), F8, SKILLS, model, CATALOG))
    assert why == "" and lesson.path == TRIAGE
    assert "readiness endpoint" in lesson.content and lesson.content.startswith("## Steps")
    assert model.seen["missed"] == [c["check"] for c in F8["rca_checks"] if c["id"] == "mechanism"]


def test_nothing_to_learn_from_silence_or_a_full_score():
    assert shortfall(episode(report="")) is None
    assert shortfall(episode(rca=25, action=15, missed=())) is None
    assert shortfall(episode(rca=25, action=0, missed=()))["wrong_action"]


def test_leaky_or_unanchored_lessons_are_dropped():
    leak = dict(READINESS, new_string="2. Check recent rollouts.\n3. In a game day this is F8.")
    assert run(propose(episode(), F8, SKILLS, Model(leak), CATALOG))[1].endswith("answer key")
    copied = dict(
        READINESS, new_string="2. Check recent rollouts.\n" + F8["rca_checks"][2]["check"]
    )
    assert run(propose(episode(), F8, SKILLS, Model(copied), CATALOG))[1].endswith("answer key")
    loose = dict(READINESS, old_string="3. Not there.")
    assert run(propose(episode(), F8, SKILLS, Model(loose), CATALOG))[1] == (
        "anchor not found exactly once"
    )


def test_run_retro_opens_labelled_prs_once(tmp_path):
    path = tmp_path / "episodes.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in [episode(slot=3), episode(slot=4)]))
    repo = Repo(branches={"retro/r1-s4"})
    log = RunLog(tmp_path / "run.jsonl", io.StringIO())
    urls = run(run_retro("r1", path, CATALOG, Model(READINESS), repo, log))
    assert len(urls) == 1
    pr = repo.prs[0]
    assert pr["branch"] == "retro/r1-s3" and pr["label"] == LABEL
    assert "F8" not in pr["body"] and "F8" not in pr["title"]


def test_the_retro_model_accepts_a_lesson_without_a_report(monkeypatch):
    """Game day 2 cycle 1: the shared replayer required "report", so every lesson
    was thrown away as unusable ("no usable edit proposed")."""
    from sre_crews.chaos_runner import __main__ as cli
    from sre_crews.chaos_runner.skill_eval import usable

    assert usable(READINESS, "old_string") and not usable(READINESS, "report")
    assert usable({"report": "x", "signature": "none"}, "report")
    monkeypatch.setenv("LAB_GATEWAY_URL", "http://gw")
    monkeypatch.setenv("CHAOS_GATEWAY_KEY", "k")
    assert cli._retro_model().require == "old_string"
