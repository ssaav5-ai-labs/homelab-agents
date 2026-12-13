#!/usr/bin/env python3
"""Flag pull requests that cross the agents' security boundary (ADR-0044).

Learnings-only changes (triage steps, runbooks, the evidence a signature looks
for) may merge after the automated gates with no human. Changes to *what the
agents may do* always need a human review. This script decides which is which
for the diff between a base ref and HEAD, and prints the reasons.

    scripts/check-boundary.py origin/main            # human-readable
    scripts/check-boundary.py origin/main --github   # also sets needs_human output

It never fails the build: CI turns its verdict into the `needs-human` label,
and auto-merge refuses any PR that carries it.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import subprocess
import sys

import yaml

# Paths where any change needs a human: what agents may do, how they're scored,
# and the gates themselves.
BOUNDARY_GLOBS = [
    "hermes-skills/remediate/SKILL.md",
    "crews/src/sre_crews/lab_remediate.py",
    "crews/src/sre_crews/lab_actions.py",
    "crews/src/sre_crews/chaos_score.py",
    "crews/src/sre_crews/skill_exporter.py",
    "crews/src/sre_crews/blinding.py",
    "crews/src/sre_crews/chaos_runner/*",
    "crews/src/sre_crews/data/chaos-catalog.yaml",
    "chaos/*",
    "egress-proxy/*",
    ".github/*",
    "scripts/check-boundary.py",
    "scripts/check-blinding.py",
    "scripts/check-skills.sh",
    "scripts/check-chaos-catalog.py",
]

SIGNATURES = "hermes-skills/remediate/fault-signatures.yaml"
# Signature fields a learning may change freely.
EVIDENCE_FIELDS = {"when", "why", "pr_hint"}
# Signatures whose `when` decides an unattended cluster action: changing when
# they fire changes what the agent does, so it needs a human.
CLUSTER_ACTIONS = {"delete_pod", "restart_workload", "sync_app", "cordon_node", "uncordon_node"}
# Skill frontmatter under metadata.hermes that a learning may change.
FREE_HERMES_KEYS = {"tags", "related_skills"}


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def show(ref: str, path: str) -> str | None:
    try:
        return git("show", f"{ref}:{path}")
    except subprocess.CalledProcessError:
        return None  # file absent at that ref


def frontmatter(text: str | None) -> dict:
    if not text or not text.startswith("---"):
        return {}
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}
    data = yaml.safe_load(parts[1]) or {}
    return data if isinstance(data, dict) else {}


def check_path(path: str) -> list[str]:
    if any(fnmatch.fnmatch(path, g) for g in BOUNDARY_GLOBS):
        return [f"{path}: security-boundary path"]
    return []


def check_signatures(old_text: str | None, new_text: str | None) -> list[str]:
    old = (yaml.safe_load(old_text) or {}).get("signatures", []) if old_text else []
    new = (yaml.safe_load(new_text) or {}).get("signatures", []) if new_text else []
    reasons: list[str] = []
    old_ids = [s.get("id") for s in old]
    new_ids = [s.get("id") for s in new]
    if old_ids != new_ids:
        if set(old_ids) != set(new_ids):
            reasons.append(f"{SIGNATURES}: signatures added or removed")
        else:
            reasons.append(f"{SIGNATURES}: signature order changed (first match wins)")
    old_by_id = {s.get("id"): s for s in old}
    for sig in new:
        before = old_by_id.get(sig.get("id"))
        if before is None:
            continue
        for key in sorted(set(before) | set(sig)):
            if before.get(key) == sig.get(key):
                continue
            if key not in EVIDENCE_FIELDS:
                reasons.append(f"{SIGNATURES}: {sig.get('id')}.{key} changed")
            elif key == "when" and {before.get("action"), sig.get("action")} & CLUSTER_ACTIONS:
                reasons.append(f"{SIGNATURES}: {sig.get('id')}.when changed on a cluster action")
    return reasons


def check_skill(path: str, old_text: str | None, new_text: str | None) -> list[str]:
    old = (frontmatter(old_text).get("metadata") or {}).get("hermes") or {}
    new = (frontmatter(new_text).get("metadata") or {}).get("hermes") or {}
    reasons = []
    for key in sorted(set(old) | set(new)):
        if key in FREE_HERMES_KEYS or old.get(key) == new.get(key):
            continue
        reasons.append(f"{path}: metadata.hermes.{key} changed")
    return reasons


def evaluate(base: str, head: str = "HEAD") -> list[str]:
    changed = [p for p in git("diff", "--name-only", f"{base}...{head}").splitlines() if p]
    reasons: list[str] = []
    for path in changed:
        reasons += check_path(path)
        if path == SIGNATURES:
            reasons += check_signatures(show(base, path), show(head, path))
        elif fnmatch.fnmatch(path, "hermes-skills/*/SKILL.md"):
            reasons += check_skill(path, show(base, path), show(head, path))
    return reasons


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("base", help="base ref, e.g. origin/main")
    ap.add_argument("--github", action="store_true", help="write needs_human to $GITHUB_OUTPUT")
    args = ap.parse_args()
    reasons = evaluate(args.base)
    if reasons:
        print("needs-human: this PR crosses the security boundary (ADR-0044)")
        for r in reasons:
            print(f"  - {r}")
    else:
        print("learnings-only: no security-boundary change")
    if args.github and os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
            fh.write(f"needs_human={'true' if reasons else 'false'}\n")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
                fh.write("### Security boundary (ADR-0044)\n\n")
                fh.write("\n".join(f"- {r}" for r in reasons) if reasons else "Learnings-only.")
                fh.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
