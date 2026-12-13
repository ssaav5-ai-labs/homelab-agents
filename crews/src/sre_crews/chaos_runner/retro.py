"""Retro crew: turn a cycle's scored episodes into skill lessons, as PRs (ADR-0044, #82).

After a cycle is scored, the runner knows what Hermes missed: which hidden
checks its root cause failed, and whether its fault signature led to the right
action. For each episode where Hermes reported but fell short, the retro model
(gateway alias ``reason``, ADR-0008) sees Hermes's skills, the alert, the
recorded evidence, Hermes's report and what was missed, and proposes **one**
small edit to ``alert-triage`` or to a signature's evidence.

The truth stays out of the lesson. The proposal must:
- apply cleanly (its anchor found exactly once in the current skill on ``main``);
- pass the same blinding rules as CI on every added line (no fault IDs, chaos or
  game-day terms, no grading check copied verbatim).

Then it becomes a PR on homelab-agents (branch ``retro/<run>-s<slot>``, label
``source:retro``) through a PR-only GitHub App, and goes through the boundary
label, blinding check and eval gate like any other skill PR. The PR body names
the run and slot (records are private) and never the fault.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sre_crews.blinding import catalog_terms, findings
from sre_crews.redact import redact, redact_text

RETRO_FILES = {
    "alert-triage": "hermes-skills/alert-triage/SKILL.md",
    "fault-signatures": "hermes-skills/remediate/fault-signatures.yaml",
}
LABEL = "source:retro"
LESSON_PROMPT = """You review one incident that an on-call AI agent handled, after the fact.
You are told what its diagnosis missed and what the right response was. Propose ONE
small edit to the agent's skills so that next time it collects the evidence, or draws
the conclusion, that it missed.

Rules for the edit:
- Describe symptoms, evidence and what they mean, the way an on-call engineer sees them.
- Never say how the failure was caused or tested. Never mention chaos tools,
  experiments, game days, injected faults or fault IDs, and never quote the missed
  checks word for word.
- Keep it short: a step or a sentence, not a rewrite.

Reply with one JSON object and nothing else:
{"file": "alert-triage" or "fault-signatures",
 "old_string": "<exact existing text to anchor on, copied from that file>",
 "new_string": "<the anchor text with your addition>",
 "why": "<one sentence about the symptom and evidence, for the PR title>"}"""


@dataclass
class Lesson:
    run_id: str
    slot: int
    path: str
    content: str
    why: str


def shortfall(episode: dict[str, Any]) -> dict[str, Any] | None:
    """What Hermes missed in an episode it reported on, or None if nothing to learn."""
    if not episode.get("report"):
        return None  # silent: an alerting or harness gap, not a skill one
    parts = (episode.get("score") or {}).get("parts") or {}
    judging = episode.get("judging") or {}
    checks = (judging.get("primary") or {}).get("checks") or []
    missed = [c.get("id") for c in checks if c.get("result") == "miss"]
    wrong_action = parts.get("right_action", 0) == 0
    if parts.get("rca", 0) >= 25 and not wrong_action:
        return None
    return {"missed": [m for m in missed if m], "wrong_action": wrong_action}


def _added_lines(old: str, new: str) -> list[str]:
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0)
    return [ln[1:] for ln in diff if ln.startswith("+") and not ln.startswith("+++")]


async def propose(
    episode: dict[str, Any],
    fault: dict[str, Any],
    skills: dict[str, str],
    model: Any,
    catalog: dict[str, Any],
) -> tuple[Lesson | None, str]:
    """One lesson for an episode, or None with the reason it was dropped."""
    gap = shortfall(episode)
    if gap is None:
        return None, "nothing to learn"
    check_text = {c["id"]: c["check"] for c in fault.get("rca_checks") or [] if c.get("id")}
    payload = {
        "skills": {k: skills[p] for k, p in RETRO_FILES.items()},
        "alert": episode.get("alert") or [],
        "evidence": [redact(o, limit=800) for o in (episode.get("observations") or [])[:20]],
        "agent_report": redact_text(str(episode.get("report")), limit=3000),
        "missed": [check_text[m] for m in gap["missed"] if m in check_text],
        "right_response": fault.get("expected_action"),
        "agent_chose_wrong_action": gap["wrong_action"],
    }
    got = await model.reply(LESSON_PROMPT, payload) or {}
    path = RETRO_FILES.get(str(got.get("file")))
    old, new = str(got.get("old_string") or ""), str(got.get("new_string") or "")
    if not path or not old.strip() or old == new:
        return None, "no usable edit proposed"
    base = skills[path]
    if base.count(old) != 1:
        return None, "anchor not found exactly once"
    content = base.replace(old, new, 1)
    ids, checks = catalog_terms(catalog)
    why = " ".join(str(got.get("why") or "").split())[:100]
    if any(findings(line, ids, checks) for line in [*_added_lines(base, content), why]):
        return None, "dropped: would leak the answer key"
    slot = int((episode.get("episode") or {}).get("slot", 0))
    return Lesson(str(episode.get("run_id", "")), slot, path, content, why or "triage lesson"), ""


async def run_retro(
    run_id: str, episodes_path: Path, catalog: dict[str, Any], model: Any, repo: Any, log: Any
) -> list[str]:
    """Propose and open lesson PRs for one run's episodes; return the PR URLs."""
    if not episodes_path.is_file():
        return []
    faults = {f["id"]: f for f in catalog.get("faults", [])}
    skills = {p: repo.read(p) or "" for p in RETRO_FILES.values()}
    urls = []
    for line in episodes_path.read_text().splitlines():
        if not line.strip():
            continue
        ep = json.loads(line)
        fault = faults.get((ep.get("truth") or {}).get("fault_id", ""))
        slot = int((ep.get("episode") or {}).get("slot", 0))
        if fault is None:
            continue
        ep.setdefault("run_id", run_id)
        lesson, why_not = await propose(ep, fault, skills, model, catalog)
        if lesson is None:
            log.event("retro", {"slot": slot, "result": why_not})
            continue
        branch = f"retro/{run_id}-s{slot}"
        if repo.branch_exists(branch):
            log.event("retro", {"slot": slot, "result": "already proposed"})
            continue
        body = (
            f"Lesson proposed by the retro crew from run `{run_id}`, slot {slot} "
            "(episode in the private records repo), ADR-0044.\n\n"
            f"Why: {lesson.why}\n\nFile: `{lesson.path}`\n\n"
            "Goes through the boundary label, blinding check and eval gate like any skill PR."
        )
        url = repo.open_pr(
            branch, {lesson.path: lesson.content}, f"retro: {lesson.why}", body, label=LABEL
        )
        log.event("retro", {"slot": slot, "result": "pr opened", "pr": url})
        urls.append(url)
    return urls
