"""scripts/check-boundary.py: learnings-only changes pass, changes to what the
agents may do are flagged needs-human (ADR-0044)."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_SCRIPT = REPO / "scripts" / "check-boundary.py"
_spec = importlib.util.spec_from_file_location("check_boundary", _SCRIPT)
cb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cb)

SIGS = """
version: 1
signatures:
  - id: out-of-memory
    when: [a container's last termination reason is OOMKilled]
    action: pr
    why: limit too low
  - id: stuck-unready-pod
    when: [one pod Running but not Ready]
    action: delete_pod
    why: a fresh pod clears it
"""

SKILL = """---
name: alert-triage
description: x
metadata:
  hermes:
    tags: [sre]
    requires_toolsets: [terminal]
---
# body
"""


def test_evidence_on_report_only_signature_is_learning():
    new = SIGS.replace("why: limit too low", "why: the limit in Git is too low")
    new = new.replace("is OOMKilled]", "is OOMKilled, or exit code 137]")
    assert cb.check_signatures(SIGS, new) == []


def test_when_on_cluster_action_needs_human():
    new = SIGS.replace("one pod Running but not Ready", "any pod not Ready")
    assert any("stuck-unready-pod.when" in r for r in cb.check_signatures(SIGS, new))


def test_action_change_needs_human():
    new = SIGS.replace("action: pr", "action: restart_workload")
    assert any("out-of-memory.action" in r for r in cb.check_signatures(SIGS, new))


def test_added_or_reordered_signature_needs_human():
    added = SIGS + "  - id: new-one\n    when: [x]\n    action: none\n"
    assert any("added or removed" in r for r in cb.check_signatures(SIGS, added))
    lines = SIGS.split("  - id: ")
    reordered = lines[0] + "  - id: " + lines[2] + "  - id: " + lines[1]
    assert any("order changed" in r for r in cb.check_signatures(SIGS, reordered))


def test_skill_toolsets_need_human_but_tags_do_not():
    assert cb.check_skill("s", SKILL, SKILL.replace("[sre]", "[sre, k8s]")) == []
    more = SKILL.replace("[terminal]", "[terminal, mcp-lab_remediate]")
    assert cb.check_skill("s", SKILL, more) == ["s: metadata.hermes.requires_toolsets changed"]
    assert cb.check_skill("s", None, SKILL) == ["s: metadata.hermes.requires_toolsets changed"]
    assert cb.check_skill("s", SKILL, SKILL.replace("# body", "# better steps")) == []


@pytest.mark.parametrize(
    ("path", "boundary"),
    [
        ("hermes-skills/remediate/SKILL.md", True),
        ("crews/src/sre_crews/chaos_runner/adapters.py", True),
        (".github/workflows/ci.yml", True),
        ("chaos/catalog.yaml", True),
        ("hermes-skills/alert-triage/SKILL.md", False),
        ("crews/src/sre_crews/investigate.py", False),
    ],
)
def test_boundary_paths(path, boundary):
    assert bool(cb.check_path(path)) is boundary


def test_evaluate_on_a_real_diff(tmp_path, monkeypatch):
    def g(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@example.invalid")
    g("config", "user.name", "t")
    sig = tmp_path / "hermes-skills" / "remediate" / "fault-signatures.yaml"
    sig.parent.mkdir(parents=True)
    sig.write_text(SIGS)
    g("add", "-A")
    g("commit", "-qm", "base")
    g("checkout", "-qb", "pr")
    sig.write_text(SIGS.replace("action: pr", "action: delete_pod"))
    g("commit", "-qam", "change")
    monkeypatch.chdir(tmp_path)
    assert any("out-of-memory.action" in r for r in cb.evaluate("main"))
