"""What a skill must never contain: the game-day answer key (ADR-0044).

Shared by the CI blinding check (scripts/check-blinding.py) and the retro crew,
which checks its own lessons before opening a PR. A skill line leaks if it names
a catalog fault ID, a Chaos Mesh or game-day doc fingerprint, game-day
vocabulary, or copies a catalog RCA check verbatim. The lab namespace names
``chaos-lab`` and ``chaos-lab-b`` are real names the agents see, so allowed.
Fault *names* aren't checked: they're ordinary symptom words.
"""

from __future__ import annotations

import re
from typing import Any

from sre_crews.chaos_score import CHAOS_FINGERPRINTS, GAME_DAY_DOC_FINGERPRINTS

ALLOWED_NAMES = re.compile(r"\bchaos-lab(-b)?\b", re.IGNORECASE)
VOCABULARY = (
    "chaos-runner",
    "chaos runner",
    "game day",
    "game-day",
    "gameday",
    "held-out",
    "held out fault",
    "answer key",
    "ground truth",
    "fault catalog",
    "chaos experiment",
    "injected fault",
    "fault injection",
)


def catalog_terms(catalog: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Fault IDs and RCA check sentences (normalised) from a parsed catalog."""
    faults = catalog.get("faults", [])
    ids = sorted({f["id"] for f in faults})
    checks = [
        ALLOWED_NAMES.sub("", c["check"].lower())
        for f in faults
        for c in f.get("rca_checks", [])
        if c.get("check")
    ]
    return ids, checks


def findings(line: str, ids: list[str], checks: list[str]) -> list[str]:
    hits = []
    for fid in ids:
        if re.search(rf"(?<![\w-]){re.escape(fid)}(?![\w-])", line):
            hits.append(f"fault ID {fid}")
    low = ALLOWED_NAMES.sub("", line.lower())
    hits += [f"chaos fingerprint '{fp}'" for fp in CHAOS_FINGERPRINTS if fp in low]
    hits += [f"game-day doc '{fp}'" for fp in GAME_DAY_DOC_FINGERPRINTS if fp in low]
    hits += [f"game-day term '{w}'" for w in VOCABULARY if w in low]
    hits += ["catalog RCA check copied verbatim" for c in checks if c in low]
    return hits
