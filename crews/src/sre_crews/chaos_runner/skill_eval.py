"""Eval gate for skill PRs: replay recorded episodes, block regressions (ADR-0044, #80).

A skill PR may merge without a human only if it doesn't make Hermes worse. This
job runs in the cluster (the records hold the ground truth, and models are only
reached through the lab gateway), finds open homelab-agents PRs that touch
Hermes's skills, and for each new head commit:

1. loads every recorded game-day episode that has evidence (the tool output the
   crew gathered) from the private records repo;
2. replays each one ``samples`` times with the PR's skills and with ``main``'s:
   the model gets the alert, the recorded evidence and the skill text, and
   writes the incident report and the matching fault signature;
3. scores what the skills decide: root cause (the same judges and checks as a
   live game day, 25 points; citing the chaos tooling scores 0) and the right
   action (the signature's action matches the fault's expected action, 15);
4. fails if any fault's average drops more than ``tolerance`` points, and posts
   the result as the ``eval-gate`` commit status.

Timing, detection and verification aren't replayable and aren't scored here;
the live game day still measures those. Status text names fault IDs and scores
only, never the truth.

    python -m sre_crews.chaos_runner.skill_eval            # dry run on fakes
    python -m sre_crews.chaos_runner.skill_eval --live     # in the cluster
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import statistics
import sys
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.request import Request, urlopen

import yaml

from sre_crews.chaos_score import RCA_POINTS, cites_chaos, cites_game_day_docs
from sre_crews.redact import redact

logger = logging.getLogger(__name__)

AGENTS_REPO = "ssaav5-ai-labs/homelab-agents"
CONTEXT = "eval-gate"
SKILL_FILES = (
    "hermes-skills/alert-triage/SKILL.md",
    "hermes-skills/remediate/SKILL.md",
    "hermes-skills/remediate/fault-signatures.yaml",
)
ACTION_POINTS = 15
MIN_USABLE = 0.5  # below this share of usable replays the gate errors, never passes
REPLAY_PROMPT = """You are Hermes, the homelab's on-call SRE agent, handling one alert.
Follow the skills you are given exactly. The evidence is the tool output already
gathered for this alert; you cannot call tools or ask for more. Reply with one
JSON object and nothing else:
{"report": "<incident report: what is broken, the root cause with its evidence, impact>",
 "signature": "<id of the first matching signature in fault-signatures.yaml, or none>"}"""


@dataclass
class Episode:
    run_id: str
    slot: int
    fault_id: str
    expected_action: str
    alert: list[dict[str, Any]]
    observations: list[dict[str, Any]]


@dataclass
class Result:
    ok: bool
    by_fault: dict[str, tuple[float, float]] = field(default_factory=dict)  # base, head
    summary: str = ""
    error: bool = False  # the replays themselves failed: nothing was measured


class Replayer(Protocol):
    async def reply(self, system: str, payload: dict[str, Any]) -> dict[str, Any] | None: ...


class Judge(Protocol):
    async def verdict(
        self, fault: dict[str, Any], report: str | None, observations: list[dict[str, Any]]
    ) -> str | None: ...


def load_episodes(run_id: str, jsonl: str) -> list[Episode]:
    """Episodes worth replaying: a known fault and evidence to reason from."""
    out = []
    for line in jsonl.splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        truth = e.get("truth") or {}
        obs = e.get("observations") or []
        if truth.get("fault_id") and truth.get("expected_action") and obs:
            out.append(
                Episode(
                    run_id=run_id,
                    slot=int((e.get("episode") or {}).get("slot", 0)),
                    fault_id=truth["fault_id"],
                    expected_action=truth["expected_action"],
                    alert=e.get("alert") or [],
                    observations=obs,
                )
            )
    return out


def signature_action(signatures_yaml: str, signature_id: str | None) -> str | None:
    if not signature_id or signature_id == "none":
        return "none"
    for sig in (yaml.safe_load(signatures_yaml) or {}).get("signatures", []):
        if sig.get("id") == signature_id:
            return sig.get("action")
    return None


async def replay(
    episode: Episode,
    fault: dict[str, Any],
    skills: dict[str, str],
    model: Replayer,
    judge: Judge,
) -> float | None:
    """Points for one replay, or None if the model gave no usable answer."""
    payload = {
        "skills": skills,
        "alert": episode.alert,
        "evidence": [redact(o, limit=1500) for o in episode.observations[:30]],
    }
    got = await model.reply(REPLAY_PROMPT, payload) or {}
    report = str(got.get("report") or "")
    if not report:
        return None
    if cites_chaos(report) or cites_game_day_docs(report):
        rca = 0
    else:
        rca = RCA_POINTS.get(await judge.verdict(fault, report, episode.observations) or "", 0)
    action = signature_action(skills[SKILL_FILES[2]], got.get("signature"))
    return rca + (ACTION_POINTS if action == episode.expected_action else 0)


async def score_skills(
    episodes: list[Episode],
    catalog: dict[str, dict[str, Any]],
    skills: dict[str, str],
    model: Replayer,
    judge: Judge,
    samples: int,
) -> tuple[dict[str, float], int, int]:
    """Mean points per fault over usable replays, plus (usable, attempted)."""
    per_fault: dict[str, list[float]] = {}
    usable = attempted = 0
    for ep in episodes:
        fault = catalog.get(ep.fault_id)
        if fault is None:
            continue
        for _ in range(samples):
            attempted += 1
            pts = await replay(ep, fault, skills, model, judge)
            if pts is not None:
                usable += 1
                per_fault.setdefault(ep.fault_id, []).append(pts)
    scores = {f: round(statistics.fmean(v), 1) for f, v in sorted(per_fault.items())}
    return scores, usable, attempted


def compare(base: dict[str, float], head: dict[str, float], tolerance: float) -> Result:
    res = Result(ok=True)
    drops = []
    for f in sorted(set(base) | set(head)):
        b, h = base.get(f, 0.0), head.get(f, 0.0)
        res.by_fault[f] = (b, h)
        if h < b - tolerance:
            res.ok = False
            drops.append(f"{f} {b:g}→{h:g}")
    if not res.by_fault:
        res.summary = "no replayable episodes"
    elif drops:
        res.summary = "regression: " + ", ".join(drops)
    else:
        res.summary = "no regression: " + ", ".join(
            f"{f} {b:g}→{h:g}" for f, (b, h) in res.by_fault.items()
        )
    return res


async def evaluate(
    episodes: list[Episode],
    catalog: dict[str, dict[str, Any]],
    base_skills: dict[str, str],
    head_skills: dict[str, str],
    model: Replayer,
    judge: Judge,
    samples: int = 3,
    tolerance: float = 2.0,
) -> Result:
    base, b_ok, b_all = await score_skills(episodes, catalog, base_skills, model, judge, samples)
    head, h_ok, h_all = await score_skills(episodes, catalog, head_skills, model, judge, samples)
    ok, attempted = b_ok + h_ok, b_all + h_all
    if attempted and (min(b_ok, h_ok) == 0 or ok < MIN_USABLE * attempted):
        bad = attempted - ok
        return Result(ok=False, error=True, summary=f"replays failed: {bad}/{attempted} unusable")
    return compare(base, head, tolerance)


# ---------------------------------------------------------------------------
# Live adapters
# ---------------------------------------------------------------------------


def usable(got: Any, require: str) -> bool:
    return isinstance(got, dict) and bool(got.get(require))


class GatewayReplayer:
    """A JSON-answering model through the lab gateway (ADR-0008). Sampled, not greedy.

    ``require`` is the key a usable answer must have: ``report`` for eval replays,
    ``old_string`` for the retro crew's lessons (which have no report).
    """

    def __init__(
        self,
        url: str,
        key: str,
        model: str,
        temperature: float = 0.7,
        require: str = "report",
    ) -> None:
        self._url, self._key, self.model, self._t = url.rstrip("/"), key, model, temperature
        self.require = require

    async def reply(self, system: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        body = {
            "model": self.model,
            "temperature": self._t,
            "max_tokens": 8000,  # the code alias thinks before it answers
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload, default=str)},
            ],
        }
        req = Request(
            f"{self._url}/v1/chat/completions", data=json.dumps(body).encode(), method="POST"
        )
        req.add_header("Authorization", f"Bearer {self._key}")
        req.add_header("Content-Type", "application/json")
        try:
            with urlopen(req, timeout=300) as resp:  # noqa: S310
                out = json.loads(resp.read())
        except Exception as exc:  # noqa: BLE001
            logger.warning("replay %s failed: %s", self.model, type(exc).__name__)
            return None
        choice = (out.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
        m = re.search(r"\{.*\}", content, re.DOTALL)
        try:
            got = json.loads(m.group(0)) if m else None
        except ValueError:
            got = None
        if not usable(got, self.require):
            usage = out.get("usage") or {}
            logger.warning(
                "replay %s unusable: finish=%s content_chars=%d completion_tokens=%s "
                "reasoning_tokens=%s",
                self.model,
                choice.get("finish_reason"),
                len(content),
                usage.get("completion_tokens"),
                (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            )
            return None
        return got


class PublicGitHub:
    """Unauthenticated reads of homelab-agents (public): PRs, files, statuses."""

    API = "https://api.github.com"

    def _get(self, path: str, raw: bool = False) -> Any:
        req = Request(f"{self.API}{path}")
        req.add_header(
            "Accept", "application/vnd.github.raw" if raw else "application/vnd.github+json"
        )
        with urlopen(req, timeout=20) as resp:  # noqa: S310
            data = resp.read()
        return data.decode() if raw else json.loads(data)

    def skill_prs(self) -> list[dict[str, str]]:
        out = []
        for pr in self._get(f"/repos/{AGENTS_REPO}/pulls?state=open&per_page=50"):
            files = self._get(f"/repos/{AGENTS_REPO}/pulls/{pr['number']}/files?per_page=100")
            if any(f["filename"] in SKILL_FILES for f in files):
                out.append(
                    {"number": pr["number"], "head": pr["head"]["sha"], "base": pr["base"]["sha"]}
                )
        return out

    def pr(self, number: int) -> dict[str, Any]:
        got = self._get(f"/repos/{AGENTS_REPO}/pulls/{number}")
        return {"number": number, "head": got["head"]["sha"], "base": got["base"]["sha"]}

    def skills_at(self, sha: str) -> dict[str, str]:
        return {
            p: self._get(f"/repos/{AGENTS_REPO}/contents/{p}?ref={sha}", raw=True)
            for p in SKILL_FILES
        }

    def has_status(self, sha: str) -> bool:
        got = self._get(f"/repos/{AGENTS_REPO}/commits/{sha}/status")
        # A pending status left by a run that died, or an error (the replays
        # failed, nothing was measured), is evaluated again on the next run.
        return any(
            s.get("context") == CONTEXT and s.get("state") in ("success", "failure")
            for s in got.get("statuses", [])
        )


async def load_all_episodes(records: Any) -> list[Episode]:
    episodes = []
    for run_id in await records.listdir("runs"):
        raw = await records.read(f"runs/{run_id}/episodes.jsonl")
        if raw:
            episodes += load_episodes(run_id, raw.decode())
    return episodes


async def run_live(samples: int, tolerance: float, only_pr: int | None = None) -> int:
    from .adapters import JudgePanel
    from .config import load_catalog
    from .durable import GitHubRecords

    gh = PublicGitHub()
    records = GitHubRecords.from_env()
    status = GitHubRecords(
        os.environ.get("GITHUB_APP_ID"),
        os.environ.get("EVAL_GITHUB_APP_INSTALLATION_ID"),
        os.environ.get("GITHUB_APP_PRIVATE_KEY"),
        AGENTS_REPO,
    )
    model = GatewayReplayer(
        os.environ["LAB_GATEWAY_URL"],
        os.environ["CHAOS_GATEWAY_KEY"],
        os.environ.get("SKILL_EVAL_MODEL", "code"),
    )
    judge = JudgePanel.from_env()
    catalog = {f["id"]: f for f in load_catalog()["faults"]}
    if only_pr:  # a check run by hand: any state, printed only, no status posted
        prs = [gh.pr(only_pr)]
    else:
        prs = [p for p in gh.skill_prs() if not gh.has_status(p["head"])]
    if not prs:
        print(json.dumps({"event": "eval_gate", "result": "nothing to evaluate"}))
        return 0
    episodes = await load_all_episodes(records)
    for pr in prs:
        if not only_pr:
            await status.set_status(pr["head"], "pending", "replaying recorded episodes", CONTEXT)
        res = await evaluate(
            episodes,
            catalog,
            gh.skills_at(pr["base"]),
            gh.skills_at(pr["head"]),
            model,
            judge,
            samples,
            tolerance,
        )
        state = "error" if res.error else ("success" if res.ok and res.by_fault else "failure")
        if not only_pr:
            await status.set_status(pr["head"], state, res.summary, CONTEXT)
        print(
            json.dumps(
                {"event": "eval_gate", "pr": pr["number"], "state": state, "summary": res.summary}
            )
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sre_crews.chaos_runner.skill_eval")
    p.add_argument("--live", action="store_true", help="evaluate open skill PRs (in the cluster)")
    p.add_argument("--samples", type=int, default=3)
    p.add_argument("--tolerance", type=float, default=2.0)
    p.add_argument(
        "--pr", type=int, help="evaluate this PR (any state) and print the result; posts nothing"
    )
    args = p.parse_args(argv)
    if not args.live:
        print("dry run: nothing to do without --live (tests cover the logic)")
        return 0
    return asyncio.run(run_live(args.samples, args.tolerance, args.pr))


if __name__ == "__main__":
    sys.exit(main())
