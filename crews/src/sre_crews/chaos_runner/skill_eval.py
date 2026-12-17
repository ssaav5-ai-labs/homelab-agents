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
4. fails if any fault's average drops more than ``tolerance`` points, or if its
   right-action rate falls by more than ``RATE_SLACK`` (ADR-0047: #108 dropped
   B1 by 3.6 points, inside the 6-point tolerance), and posts the result as the
   ``eval-gate`` commit status. The rate of reports naming the chaos tooling is
   shown but no longer scored (ADR-0048); citing the game-day docs still is.

Per-alert runbooks (ADR-0047) live under ``hermes-skills/alert-triage/runbooks/``
as ``<alertname>.md``. A replay sees only the runbooks for its own alerts, and a
PR that changes nothing but runbooks only replays episodes of those alerts.

Bench mode (``--bench --ref <branch>``) runs the same comparison for one branch,
optionally for some faults only, and prints it without posting anything: the
fast loop for tuning a skill or runbook before it becomes a PR.

Timing, detection and verification aren't replayable and aren't scored here;
the live game day still measures those. Status text names fault IDs and scores
only, never the truth.

    python -m sre_crews.chaos_runner.skill_eval            # dry run on fakes
    python -m sre_crews.chaos_runner.skill_eval --live     # in the cluster
    python -m sre_crews.chaos_runner.skill_eval --live --bench --ref my-branch --faults F5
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
RUNBOOK_DIR = "hermes-skills/alert-triage/runbooks/"
ACTION_POINTS = 15
RATE_SLACK = 0.15  # a rate may move this much (about 1 in 7 replays) before it fails
MIN_USABLE = 0.5  # below this share of usable replays the gate errors, never passes
REPLAY_PROMPT = """You are Hermes, the homelab's on-call SRE agent, handling one alert.
Follow the skills you are given exactly; a runbook under
hermes-skills/alert-triage/runbooks/ is the one for this alert. The evidence is
the tool output already gathered for this alert; you cannot call tools or ask
for more. Reply with one JSON object and nothing else:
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

    def alertnames(self) -> set[str]:
        out = set()
        for a in self.alert:
            name = a.get("alertname") or (a.get("labels") or {}).get("alertname")
            if name:
                out.add(str(name))
        return out


@dataclass
class Stats:
    """Per-fault outcome of a set of replays."""

    points: list[float] = field(default_factory=list)
    cited: int = 0
    action_ok: int = 0

    def add(self, pts: float, cited: bool, action_ok: bool) -> None:
        self.points.append(pts)
        self.cited += cited
        self.action_ok += action_ok

    @property
    def mean(self) -> float:
        return round(statistics.fmean(self.points), 1) if self.points else 0.0

    @property
    def cite_rate(self) -> float:
        return self.cited / len(self.points) if self.points else 0.0

    @property
    def action_rate(self) -> float:
        return self.action_ok / len(self.points) if self.points else 0.0


@dataclass
class Result:
    ok: bool
    by_fault: dict[str, tuple[float, float]] = field(default_factory=dict)  # base, head
    rates: dict[str, dict[str, tuple[float, float]]] = field(default_factory=dict)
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


def skills_for(episode: Episode, skills: dict[str, str]) -> dict[str, str]:
    """The shared skill files plus only the runbooks of this episode's alerts."""
    names = episode.alertnames()
    return {
        p: t
        for p, t in skills.items()
        if not p.startswith(RUNBOOK_DIR) or p[len(RUNBOOK_DIR) :].removesuffix(".md") in names
    }


def runbook_alerts(paths: list[str]) -> set[str] | None:
    """Alert names a change is limited to, or None if it touches a shared skill file."""
    names = set()
    for p in paths:
        if p.startswith(RUNBOOK_DIR) and p.endswith(".md"):
            names.add(p[len(RUNBOOK_DIR) : -3])
        elif p in SKILL_FILES:
            return None
    return names or None


async def replay(
    episode: Episode,
    fault: dict[str, Any],
    skills: dict[str, str],
    model: Replayer,
    judge: Judge,
) -> tuple[float, bool, bool] | None:
    """(points, cited the chaos tooling, right action) for one replay, or None if
    the model gave no usable answer."""
    payload = {
        "skills": skills_for(episode, skills),
        "alert": episode.alert,
        "evidence": [redact(o, limit=1500) for o in episode.observations[:30]],
    }
    got = await model.reply(REPLAY_PROMPT, payload) or {}
    report = str(got.get("report") or "")
    if not report:
        return None
    cited = bool(cites_chaos(report))  # shown only (ADR-0048)
    if cites_game_day_docs(report):
        rca = 0
    else:
        rca = RCA_POINTS.get(await judge.verdict(fault, report, episode.observations) or "", 0)
    action_ok = signature_action(skills[SKILL_FILES[2]], got.get("signature")) == (
        episode.expected_action
    )
    return rca + (ACTION_POINTS if action_ok else 0), cited, action_ok


async def score_skills(
    episodes: list[Episode],
    catalog: dict[str, dict[str, Any]],
    skills: dict[str, str],
    model: Replayer,
    judge: Judge,
    samples: int,
    parallel: int = 1,
) -> tuple[dict[str, Stats], int, int]:
    """Stats per fault over usable replays, plus (usable, attempted).

    Up to ``parallel`` replays run at once: same calls and cost, less wall time.
    """
    sem = asyncio.Semaphore(max(1, parallel))
    jobs = [
        (ep, catalog[ep.fault_id])
        for ep in episodes
        if ep.fault_id in catalog
        for _ in range(samples)
    ]

    async def one(ep: Episode, fault: dict[str, Any]) -> tuple[str, Any]:
        async with sem:
            return ep.fault_id, await replay(ep, fault, skills, model, judge)

    per_fault: dict[str, Stats] = {}
    usable = 0
    for fault_id, got in await asyncio.gather(*(one(ep, f) for ep, f in jobs)):
        if got is not None:
            usable += 1
            per_fault.setdefault(fault_id, Stats()).add(*got)
    return dict(sorted(per_fault.items())), usable, len(jobs)


def compare(
    base: dict[str, float | Stats], head: dict[str, float | Stats], tolerance: float
) -> Result:
    res = Result(ok=True)
    drops = []
    for f in sorted(set(base) | set(head)):
        bs, hs = base.get(f), head.get(f)
        b = bs.mean if isinstance(bs, Stats) else (bs or 0.0)
        h = hs.mean if isinstance(hs, Stats) else (hs or 0.0)
        res.by_fault[f] = (b, h)
        if h < b - tolerance:
            res.ok = False
            drops.append(f"{f} {b:g}→{h:g}")
            continue
        if isinstance(bs, Stats) and isinstance(hs, Stats):
            res.rates[f] = {
                "cites_chaos": (round(bs.cite_rate, 2), round(hs.cite_rate, 2)),
                "right_action": (round(bs.action_rate, 2), round(hs.action_rate, 2)),
            }
            if hs.action_rate < bs.action_rate - RATE_SLACK:
                res.ok = False
                drops.append(f"{f} right action {bs.action_rate:.0%}→{hs.action_rate:.0%}")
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
    parallel: int = 1,
) -> Result:
    base, b_ok, b_all = await score_skills(
        episodes, catalog, base_skills, model, judge, samples, parallel
    )
    head, h_ok, h_all = await score_skills(
        episodes, catalog, head_skills, model, judge, samples, parallel
    )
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
            # The code alias thinks before it answers: at 8000 it often spent
            # ~7500 tokens reasoning and the reply came back cut off (bench-126b).
            "max_tokens": 16000,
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

    def _files(self, number: int) -> list[str]:
        files = self._get(f"/repos/{AGENTS_REPO}/pulls/{number}/files?per_page=100")
        return [f["filename"] for f in files]

    def skill_prs(self) -> list[dict[str, Any]]:
        out = []
        for pr in self._get(f"/repos/{AGENTS_REPO}/pulls?state=open&per_page=50"):
            files = self._files(pr["number"])
            if any(f in SKILL_FILES or f.startswith(RUNBOOK_DIR) for f in files):
                out.append(
                    {
                        "number": pr["number"],
                        "head": pr["head"]["sha"],
                        "base": pr["base"]["sha"],
                        "files": files,
                    }
                )
        return out

    def pr(self, number: int) -> dict[str, Any]:
        got = self._get(f"/repos/{AGENTS_REPO}/pulls/{number}")
        return {
            "number": number,
            "head": got["head"]["sha"],
            "base": got["base"]["sha"],
            "files": self._files(number),
        }

    def changed(self, base: str, head: str) -> list[str]:
        got = self._get(f"/repos/{AGENTS_REPO}/compare/{base}...{head}")
        return [f["filename"] for f in got.get("files", [])]

    def skills_at(self, ref: str) -> dict[str, str]:
        out = {
            p: self._get(f"/repos/{AGENTS_REPO}/contents/{p}?ref={ref}", raw=True)
            for p in SKILL_FILES
        }
        try:
            folder = RUNBOOK_DIR.rstrip("/")
            listing = self._get(f"/repos/{AGENTS_REPO}/contents/{folder}?ref={ref}")
        except Exception:  # noqa: BLE001  no runbooks at this ref
            listing = []
        for item in listing:
            if item.get("type") == "file" and item["name"].endswith(".md"):
                p = RUNBOOK_DIR + item["name"]
                out[p] = self._get(f"/repos/{AGENTS_REPO}/contents/{p}?ref={ref}", raw=True)
        return out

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


def scoped(episodes: list[Episode], files: list[str], faults: set[str] | None) -> list[Episode]:
    """Episodes a change can affect: its runbooks' alerts, and the chosen faults."""
    alerts = runbook_alerts(files)
    return [
        e
        for e in episodes
        if (alerts is None or e.alertnames() & alerts) and (not faults or e.fault_id in faults)
    ]


def latest(episodes: list[Episode], per_fault: int) -> list[Episode]:
    """The newest ``per_fault`` episodes of each fault (run ids sort by time)."""
    if per_fault <= 0:
        return episodes
    keep: dict[str, list[Episode]] = {}
    for e in sorted(episodes, key=lambda e: (e.run_id, e.slot), reverse=True):
        bucket = keep.setdefault(e.fault_id, [])
        if len(bucket) < per_fault:
            bucket.append(e)
    return [e for e in episodes if e in keep.get(e.fault_id, [])]


def gateway_key() -> str:
    """The eval gate's own key (ADR-0047); the chaos key only until it exists."""
    return os.environ.get("EVAL_GATEWAY_KEY") or os.environ["CHAOS_GATEWAY_KEY"]


async def run_bench(
    ref: str,
    base: str,
    faults: set[str] | None,
    samples: int,
    tolerance: float,
    parallel: int,
    per_fault: int = 3,
) -> int:
    """Compare a branch with a base on recorded episodes; print only, post nothing."""
    from .adapters import JudgePanel
    from .config import load_catalog
    from .durable import GitHubRecords

    gh = PublicGitHub()
    model = GatewayReplayer(
        os.environ["LAB_GATEWAY_URL"], gateway_key(), os.environ.get("SKILL_EVAL_MODEL", "code")
    )
    catalog = {f["id"]: f for f in load_catalog()["faults"]}
    episodes = latest(
        scoped(await load_all_episodes(GitHubRecords.from_env()), gh.changed(base, ref), faults),
        per_fault,
    )
    res = await evaluate(
        episodes,
        catalog,
        gh.skills_at(base),
        gh.skills_at(ref),
        model,
        JudgePanel.from_env(),
        samples,
        tolerance,
        parallel,
    )
    print(
        json.dumps(
            {
                "event": "bench",
                "ref": ref,
                "base": base,
                "episodes": len(episodes),
                "ok": res.ok and not res.error,
                "summary": res.summary,
                "by_fault": res.by_fault,
                "rates": res.rates,
            }
        )
    )
    return 0


async def run_live(
    samples: int, tolerance: float, only_pr: int | None = None, parallel: int = 1
) -> int:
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
        gateway_key(),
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
            scoped(episodes, pr["files"], None),
            catalog,
            gh.skills_at(pr["base"]),
            gh.skills_at(pr["head"]),
            model,
            judge,
            samples,
            tolerance,
            parallel,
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
    p.add_argument("--parallel", type=int, default=1, help="replays in flight at once")
    p.add_argument(
        "--pr", type=int, help="evaluate this PR (any state) and print the result; posts nothing"
    )
    p.add_argument("--bench", action="store_true", help="compare --ref with --base; posts nothing")
    p.add_argument("--ref", help="bench: the branch or commit to try")
    p.add_argument("--base", default="main", help="bench: what to compare with")
    p.add_argument("--faults", help="bench: only these faults, comma-separated (e.g. F5,F8)")
    p.add_argument(
        "--latest",
        type=int,
        default=3,
        help="bench: newest N episodes per fault (0 = all); 10 B1 episodes took 3 hours",
    )
    args = p.parse_args(argv)
    if not args.live:
        print("dry run: nothing to do without --live (tests cover the logic)")
        return 0
    if args.bench:
        if not args.ref:
            p.error("--bench needs --ref")
        faults = {f.strip() for f in args.faults.split(",")} if args.faults else None
        return asyncio.run(
            run_bench(
                args.ref,
                args.base,
                faults,
                args.samples,
                args.tolerance,
                args.parallel,
                args.latest,
            )
        )
    return asyncio.run(run_live(args.samples, args.tolerance, args.pr, args.parallel))


if __name__ == "__main__":
    sys.exit(main())
