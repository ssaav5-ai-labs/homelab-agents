"""Freeze the harness for a game day, so score changes trace to skills (ADR-0044).

Game day 2 asks whether the agents got better. That only means something if
everything *except* the agents' skills stays the same from the baseline cycle to
the last one. With ``game_day`` set in the runner config, every cycle first:

1. fingerprints the harness: the scorer, judges, fault recipes and runner code
   in this image; the runner config (minus what may change per cycle); and, from
   homelab-gitops, the alert rules, lab-remediate's deployment (mode and policy)
   and Hermes's managed config;
2. checks Hermes's memory is off, so nothing carries over between cycles except
   merged skills (Hermes keeps no per-cycle reset; game days turn it off);
3. records the homelab-agents commit the cycle runs against (the skills);
4. compares the fingerprint with the game day's baseline in the records repo,
   writing the baseline on the first cycle. Any difference stops the cycle.

Skills, fault signatures' evidence and runbooks live in homelab-agents and are
deliberately *not* fingerprinted: they are what's allowed to change.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Protocol

import yaml

GITOPS_REPO = "ssaav5-ai-labs/homelab-gitops"
SKILLS_REPO = "ssaav5-ai-labs/homelab-agents"
FROZEN_GITOPS = (
    "platform/monitoring/rules.yaml",
    "platform/sre-crews/lab-remediate-deployment.yaml",
    "platform/hermes/managed/config.yaml",
)
HERMES_CONFIG = "platform/hermes/managed/config.yaml"
# Runner code in this image that decides scores and faults (relative to sre_crews/).
FROZEN_CODE = (
    "chaos_score.py",
    "lab_remediate.py",
    "data/chaos-catalog.yaml",
    "chaos_runner/*.py",
)
# Config fields that may differ between cycles of one game day.
CONFIG_FREE = frozenset({"faults", "run_id", "output_dir", "game_day"})
_GAME_DAY = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


class HarnessSource(Protocol):
    async def file(self, repo: str, path: str) -> str: ...

    async def head(self, repo: str) -> str: ...


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def code_fingerprint(root: Path | None = None) -> str:
    root = root or Path(__file__).resolve().parents[1]
    h = hashlib.sha256()
    for pattern in FROZEN_CODE:
        for path in sorted(root.glob(pattern)):
            h.update(str(path.relative_to(root)).encode())
            h.update(path.read_bytes())
    return h.hexdigest()


def config_fingerprint(cfg: Any) -> str:
    data = {k: v for k, v in dataclasses.asdict(cfg).items() if k not in CONFIG_FREE}
    return _sha(json.dumps(data, sort_keys=True, default=sorted).encode())


def memory_is_off(hermes_config: str) -> bool:
    mem = (yaml.safe_load(hermes_config) or {}).get("memory") or {}
    return mem.get("memory_enabled") is False and mem.get("user_profile_enabled") is False


def baseline_path(game_day: str) -> str:
    if not _GAME_DAY.match(game_day):
        raise ValueError(f"bad game_day {game_day!r}: lowercase letters, digits and hyphens")
    return f"game-days/{game_day}/harness.json"


def changed(baseline: dict[str, str], current: dict[str, str]) -> list[str]:
    return sorted(k for k in set(baseline) | set(current) if baseline.get(k) != current.get(k))


async def check_harness(cfg: Any, source: HarnessSource, records: Any) -> dict[str, Any]:
    """Return {"ok": bool, "reason": str, "skills_commit": str, "baseline": bool}."""
    files = {p: await source.file(GITOPS_REPO, p) for p in FROZEN_GITOPS}
    current = {"code": code_fingerprint(), "config": config_fingerprint(cfg)}
    current.update({p: _sha(t.encode()) for p, t in files.items()})
    skills = await source.head(SKILLS_REPO)
    out: dict[str, Any] = {"ok": True, "reason": "", "skills_commit": skills, "baseline": False}
    if not memory_is_off(files[HERMES_CONFIG]):
        out.update(ok=False, reason="Hermes memory is on: turn it off for the game day")
        return out
    path = baseline_path(cfg.game_day)
    raw = await records.read(path)
    if raw is None:
        body = {"game_day": cfg.game_day, "run_id": cfg.run_id, "fingerprint": current}
        await records.put(path, json.dumps(body, indent=2, sort_keys=True).encode())
        out["baseline"] = True
        return out
    diff = changed(json.loads(raw)["fingerprint"], current)
    if diff:
        out.update(ok=False, reason="harness changed since the baseline: " + ", ".join(diff))
    return out
