#!/usr/bin/env python3
"""Fail a PR whose skill changes would leak the game-day answer key (ADR-0044).

The retro crew learns from scored episodes, so it knows the ground truth. A
"lesson" such as "an OOM in chaos-lab is StressChaos" would teach Hermes to read
the experiment instead of the symptoms, and every later score would be
meaningless. This check looks only at lines a PR *adds* under hermes-skills/
and fails on:

- fault IDs from the chaos catalog (F1, B1, ...);
- Chaos Mesh fingerprints and game-day doc fingerprints (shared with the scorer,
  so a skill can't teach what an RCA is penalised for citing);
- the catalog's RCA check sentences, verbatim;
- game-day vocabulary: chaos-runner, game day, held-out, answer key, ...

Fault *names* aren't checked: most are ordinary symptom words ("OOM kill",
"stuck pod") that a good lesson should use. The lab namespaces `chaos-lab` and
`chaos-lab-b` are real names the agents see, so they're allowed. Existing lines
are never flagged, only additions.

    scripts/check-blinding.py origin/main
"""

from __future__ import annotations

import fnmatch
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "crews" / "src"))
from sre_crews.blinding import catalog_terms as _catalog_terms  # noqa: E402
from sre_crews.blinding import findings  # noqa: E402,F401

CATALOG = REPO / "chaos" / "catalog.yaml"
SCOPE = ["hermes-skills/*"]


def catalog_terms() -> tuple[list[str], list[str]]:
    return _catalog_terms(yaml.safe_load(CATALOG.read_text()))


def added_lines(base: str) -> list[tuple[str, str]]:
    diff = subprocess.run(
        ["git", "diff", "--unified=0", "--no-color", f"{base}...HEAD", "--", *SCOPE],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    out, path = [], ""
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else ""
        elif raw.startswith("+") and not raw.startswith("+++") and path:
            if any(fnmatch.fnmatch(path, g) for g in SCOPE):
                out.append((path, raw[1:]))
    return out


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    ids, checks = catalog_terms()
    problems = []
    for path, line in added_lines(sys.argv[1]):
        for hit in findings(line, ids, checks):
            problems.append(f"{path}: {hit}: {line.strip()[:120]}")
    if problems:
        print("blinding check failed: these added lines would leak the answer key (ADR-0044)")
        for p in problems:
            print(f"  - {p}")
        print("Describe symptoms and evidence an on-call engineer would see instead.")
        return 1
    print("blinding check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
