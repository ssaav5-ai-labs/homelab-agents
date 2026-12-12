"""scripts/check-blinding.py: skill PRs can't leak the game-day answer key (ADR-0044)."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_SCRIPT = REPO / "scripts" / "check-blinding.py"
_spec = importlib.util.spec_from_file_location("check_blinding", _SCRIPT)
cb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cb)

IDS, CHECKS = cb.catalog_terms()


def hits(line):
    return cb.findings(line, IDS, CHECKS)


@pytest.mark.parametrize(
    "line",
    [
        "If you see this pattern it is F3.",
        "Treat B1 as a correlated failure.",
        "Look for a StressChaos object in the namespace.",
        "Pods annotated by chaos-mesh.org mean an experiment.",
        "The chaos-runner injects these on a schedule.",
        "During a game day, report and don't act.",
        "See chaos/catalog.yaml for the expected action.",
        "This is a held-out case; the answer key says none.",
    ],
)
def test_leaks_are_flagged(line):
    assert hits(line), line


@pytest.mark.parametrize(
    "line",
    [
        "Check pods in chaos-lab and chaos-lab-b first.",
        "If the last termination reason is OOMKilled, compare usage with the limit.",
        "A stuck pod that is Running but not Ready: call /readyz and read the response.",
        "Use F-strings in Python examples sparingly.",
        "Version 3 of the skill; FAQ below.",
    ],
)
def test_symptom_wording_passes(line):
    assert hits(line) == [], line


def test_catalog_check_copied_verbatim_is_flagged():
    assert any("verbatim" in h for h in hits("Note: " + CHECKS[0]))


def test_only_added_lines_under_hermes_skills(tmp_path, monkeypatch):
    def g(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@example.invalid")
    g("config", "user.name", "t")
    skill = tmp_path / "hermes-skills" / "alert-triage" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("Don't consult chaos or game-day docs.\n")  # existing line: never flagged
    (tmp_path / "notes.md").write_text("")
    g("add", "-A")
    g("commit", "-qm", "base")
    g("checkout", "-qb", "pr")
    skill.write_text(skill.read_text() + "Check readiness with /readyz.\n")
    (tmp_path / "notes.md").write_text("F3 is OOM\n")  # outside hermes-skills/
    g("commit", "-qam", "change")
    monkeypatch.chdir(tmp_path)
    assert cb.added_lines("main") == [
        ("hermes-skills/alert-triage/SKILL.md", "Check readiness with /readyz.")
    ]
