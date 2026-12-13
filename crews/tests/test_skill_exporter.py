"""Exporting Hermes's staged skill writes as PRs (ADR-0044, #79)."""

from __future__ import annotations

import io
import json

import pytest

from sre_crews.skill_exporter import ExportError, build_export, export_all, fold


class FakeRepo:
    def __init__(self, files=None, branches=()):
        self.files = dict(files or {})
        self.branches = set(branches)
        self.prs = []

    def read(self, path):
        return self.files.get(path)

    def branch_exists(self, branch):
        return branch in self.branches

    def open_pr(self, branch, files, title, body):
        self.prs.append({"branch": branch, "files": files, "title": title, "body": body})
        self.branches.add(branch)
        return f"https://example.invalid/pr/{len(self.prs)}"


TRIAGE = "hermes-skills/alert-triage/SKILL.md"


def record(payload, rid="5e23701d", summary="check readiness first"):
    return {"id": rid, "origin": "background_review", "summary": summary, "payload": payload}


def test_patch_folds_onto_main():
    repo = FakeRepo({TRIAGE: "1. read pods\n2. read events\n"})
    files = fold(
        [
            {
                "action": "patch",
                "name": "alert-triage",
                "old_string": "2. read events",
                "new_string": "2. read events\n3. call /readyz on unready pods",
            }
        ],
        repo,
    )
    assert files == {TRIAGE: "1. read pods\n2. read events\n3. call /readyz on unready pods\n"}


def test_batch_ops_apply_in_order():
    repo = FakeRepo()
    files = fold(
        [
            {"action": "create", "name": "lab-status", "content": "v1 body"},
            {"action": "patch", "name": "lab-status", "old_string": "v1", "new_string": "v2"},
            {
                "action": "write_file",
                "name": "lab-status",
                "file_path": "ref/notes.md",
                "file_content": "n",
            },
        ],
        repo,
    )
    assert files == {
        "hermes-skills/lab-status/SKILL.md": "v2 body",
        "hermes-skills/lab-status/ref/notes.md": "n",
    }


@pytest.mark.parametrize(
    "op",
    [
        {"action": "patch", "name": "alert-triage", "old_string": "missing", "new_string": "x"},
        {"action": "patch", "name": "alert-triage", "old_string": "read", "new_string": "x"},
        {"action": "write_file", "name": "alert-triage", "file_path": "../remediate/SKILL.md"},
        {"action": "create", "name": "../evil", "content": "x"},
        {"action": "delete", "name": "alert-triage"},
        {"action": "explode", "name": "alert-triage"},
    ],
)
def test_unsafe_or_unclean_ops_are_refused(op):
    repo = FakeRepo({TRIAGE: "1. read pods\n2. read events\n"})
    with pytest.raises(ExportError):
        fold([op], repo)


def test_export_names_the_files_and_redacts_the_summary():
    repo = FakeRepo({TRIAGE: "a"})
    ex = build_export(
        record(
            {"action": "edit", "name": "alert-triage", "content": "b"},
            summary="token=ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        ),
        repo,
    )
    assert ex.files == {TRIAGE: "b"}
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in ex.title
    assert f"`{TRIAGE}`: updated" in ex.body


def write(dirpath, rec):
    (dirpath / f"{rec['id']}.json").write_text(json.dumps(rec))


def test_live_export_opens_a_pr_and_clears_the_record(tmp_path):
    repo = FakeRepo({TRIAGE: "a"})
    write(tmp_path, record({"action": "edit", "name": "alert-triage", "content": "b"}))
    out = io.StringIO()
    assert export_all(tmp_path, repo, live=True, out=out) == 0
    assert repo.prs[0]["branch"] == "hermes/skill-5e23701d"
    assert not list(tmp_path.glob("*.json"))
    assert json.loads(out.getvalue())["result"] == "pr opened"


def test_failures_stay_staged_and_reruns_dont_duplicate(tmp_path):
    repo = FakeRepo({TRIAGE: "a"}, branches={"hermes/skill-aaaa1111"})
    write(
        tmp_path,
        record(
            {"action": "patch", "name": "alert-triage", "old_string": "zz", "new_string": "y"},
            rid="bbbb2222",
        ),
    )
    write(
        tmp_path, record({"action": "edit", "name": "alert-triage", "content": "b"}, rid="aaaa1111")
    )
    out = io.StringIO()
    assert export_all(tmp_path, repo, live=True, out=out) == 1
    assert repo.prs == []  # aaaa1111 already has a branch; bbbb2222 can't apply
    assert [p.name for p in tmp_path.glob("*.json")] == ["bbbb2222.json"]


def test_dry_run_changes_nothing(tmp_path):
    repo = FakeRepo({TRIAGE: "a"})
    write(tmp_path, record({"action": "edit", "name": "alert-triage", "content": "b"}))
    export_all(tmp_path, repo, live=False, out=io.StringIO())
    assert repo.prs == [] and len(list(tmp_path.glob("*.json"))) == 1
