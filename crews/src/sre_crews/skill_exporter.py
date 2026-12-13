"""Turn Hermes's own skill patches into homelab-agents PRs (ADR-0044, #79).

With ``skills.write_approval: true`` Hermes never applies a skill it writes: it
stages the write as ``<HERMES_HOME>/pending/skills/<id>.json``. This exporter
runs beside Hermes (a sidecar sharing that volume), and for each staged record:

1. folds its operations (create, edit, patch, write_file, remove_file, delete,
   or a batch of them) onto the skill files on homelab-agents ``main``;
2. opens one PR (branch ``hermes/skill-<id>``, label ``source:hermes``) with the
   result under ``hermes-skills/<name>/``, through a GitHub App that can push
   branches and open PRs but never merge;
3. deletes the staged record, so the merged Git copy is the only one Hermes
   ever loads (git-sync).

A record that can't be applied cleanly (a patch whose anchor isn't found once,
a path outside the skill) stays staged and is logged. The PR then goes through
the boundary label, blinding check and eval gate like any other skill PR.

    python -m sre_crews.skill_exporter              # dry run: print what would be opened
    python -m sre_crews.skill_exporter --live       # open PRs, delete exported records
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from sre_crews.redact import redact_text

logger = logging.getLogger(__name__)

AGENTS_REPO = "ssaav5-ai-labs/homelab-agents"
SKILLS_DIR = "hermes-skills"
LABEL = "source:hermes"
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_ID = re.compile(r"^[0-9a-f]{4,32}$")


class ExportError(ValueError):
    pass


class SkillRepo(Protocol):
    def read(self, path: str) -> str | None: ...

    def branch_exists(self, branch: str) -> bool: ...

    def open_pr(
        self,
        branch: str,
        files: dict[str, str | None],
        title: str,
        body: str,
        label: str = LABEL,
    ) -> str: ...


@dataclass
class Export:
    record_id: str
    files: dict[str, str | None] = field(default_factory=dict)  # path -> content (None: delete)
    title: str = ""
    body: str = ""


def _skill_path(name: str, file_path: str = "SKILL.md") -> str:
    if not _NAME.match(name or ""):
        raise ExportError(f"bad skill name {name!r}")
    parts = Path(file_path).parts
    if not parts or Path(file_path).is_absolute() or ".." in parts:
        raise ExportError(f"bad file path {file_path!r}")
    return f"{SKILLS_DIR}/{name}/{'/'.join(parts)}"


def _patch(base: str | None, old: str, new: str, replace_all: Any) -> str:
    if base is None:
        raise ExportError("patch on a file that doesn't exist")
    if not old.strip() or old == new:
        raise ExportError("empty or no-op patch")
    count = base.count(old)
    if count == 0 or (count > 1 and not replace_all):
        raise ExportError(f"patch anchor found {count} times")
    return base.replace(old, str(new)) if replace_all else base.replace(old, str(new), 1)


_FRONTMATTER_KEY = re.compile(r"[A-Za-z_][\w-]*:")


class NoChange(ExportError):
    """The record matches main: nothing to export (a duplicate or a no-op)."""


def _skill_md(content: str) -> str:
    """Hermes can hand back SKILL.md without its opening ``---`` (homelab-agents
    #95): put it back when the file plainly starts with frontmatter keys."""
    text = content.lstrip("\ufeff")
    first = text.split("\n", 1)[0]
    if not text.startswith("---") and _FRONTMATTER_KEY.match(first) and "\n---" in text:
        text = "---\n" + text
    return text if text.endswith("\n") else text + "\n"


def fold(ops: Iterable[dict[str, Any]], repo: SkillRepo) -> dict[str, str | None]:
    """Apply Hermes's operations in order; return the files they change."""
    files: dict[str, str | None] = {}

    def current(path: str) -> str | None:
        return files[path] if path in files else repo.read(path)

    for op in ops:
        action, name = op.get("action", ""), op.get("name") or ""
        if action in {"create", "edit"}:
            files[_skill_path(name)] = op.get("content") or ""
        elif action == "write_file":
            files[_skill_path(name, op.get("file_path") or "")] = op.get("file_content") or ""
        elif action == "patch":
            path = _skill_path(name, op.get("file_path") or "SKILL.md")
            files[path] = _patch(
                current(path),
                op.get("old_string") or "",
                op.get("new_string") or "",
                op.get("replace_all"),
            )
        elif action == "remove_file":
            files[_skill_path(name, op.get("file_path") or "")] = None
        elif action == "delete":
            raise ExportError("deleting a whole skill isn't exported; do it by hand")
        else:
            raise ExportError(f"unknown action {action!r}")
    return {
        p: _skill_md(c) if c is not None and p.endswith("/SKILL.md") else c
        for p, c in files.items()
    }


def _same(new: str | None, base: str | None) -> bool:
    if new is None or base is None:
        return new is base
    return new.rstrip("\n") == base.rstrip("\n")


def build_export(record: dict[str, Any], repo: SkillRepo) -> Export:
    rid = str(record.get("id", ""))
    if not _ID.match(rid):
        raise ExportError(f"bad record id {rid!r}")
    payload = record.get("payload") or {}
    ops = payload.get("operations") if payload.get("action") == "batch" else [payload]
    files = fold([op for op in ops or [] if isinstance(op, dict)], repo)
    if not files:
        raise ExportError("no file changes")
    files = {p: c for p, c in files.items() if not _same(c, repo.read(p))}
    if not files:
        raise NoChange("no change against main")
    summary = redact_text(str(record.get("summary") or "skill update"))[:100]
    names = sorted({p.split("/")[1] for p in files})
    title = f"hermes: {summary}" if summary else f"hermes: update {', '.join(names)}"
    lines = [
        f"Skill write staged by Hermes (pending id `{rid}`, origin "
        f"`{record.get('origin', 'unknown')}`), exported by `skill_exporter` (ADR-0044).",
        "",
        "Files:",
        *[f"- `{p}`: {'deleted' if c is None else 'updated'}" for p, c in sorted(files.items())],
        "",
        "This PR goes through the boundary label, the blinding check and the eval gate. "
        "Learnings-only changes that pass may be merged by Claude; anything labelled "
        "`needs-human` waits for the operator.",
    ]
    return Export(rid, files, title[:120], "\n".join(lines))


def pending_records(pending_dir: Path) -> list[tuple[Path, dict[str, Any]]]:
    out = []
    for path in sorted(pending_dir.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("unreadable pending record %s", path.name)
            continue
        if isinstance(record, dict):
            out.append((path, record))
    return out


def export_all(pending_dir: Path, repo: SkillRepo, live: bool, out: Any = sys.stdout) -> int:
    """Export every staged record; return how many failed."""
    failed = 0
    for path, record in pending_records(pending_dir):
        event: dict[str, Any] = {"event": "skill_export", "id": record.get("id")}
        try:
            ex = build_export(record, repo)
            branch = f"hermes/skill-{ex.record_id}"
            if repo.branch_exists(branch):
                event["result"] = "already exported"
            elif live:
                event["pr"] = repo.open_pr(branch, ex.files, ex.title, ex.body)
                event["result"] = "pr opened"
            else:
                event["result"] = "dry run"
                event["files"] = sorted(ex.files)
            if live:
                path.unlink(missing_ok=True)
        except NoChange as exc:
            event["result"] = f"skipped: {exc}"
            if live:
                path.unlink(missing_ok=True)
        except ExportError as exc:
            failed += 1
            event["result"] = f"left staged: {exc}"
        out.write(json.dumps(event, sort_keys=True) + "\n")
    return failed


class GitHubSkillRepo:
    """homelab-agents through the exporter's GitHub App (branches and PRs only)."""

    def __init__(self, transport: Any) -> None:
        self._t = transport  # a GitHubRecords pointed at homelab-agents

    def _api(self, method: str, path: str, body: dict | None = None) -> Any:
        return self._t._call(method, f"/repos/{AGENTS_REPO}{path}", self._t._token(), body)

    def read(self, path: str, ref: str = "main") -> str | None:
        import base64

        from .chaos_runner.durable import RecordsUnavailable

        try:
            got = self._api("GET", f"/contents/{path}?ref={ref}")
        except RecordsUnavailable as exc:
            if str(exc).endswith("HTTP 404"):
                return None
            raise
        return base64.b64decode(got.get("content", "")).decode()

    def _sha(self, path: str, ref: str) -> str | None:
        from .chaos_runner.durable import RecordsUnavailable

        try:
            return self._api("GET", f"/contents/{path}?ref={ref}").get("sha")
        except RecordsUnavailable:
            return None

    def branch_exists(self, branch: str) -> bool:
        from .chaos_runner.durable import RecordsUnavailable

        try:
            self._api("GET", f"/git/ref/heads/{branch}")
            return True
        except RecordsUnavailable:
            return False

    def open_pr(
        self,
        branch: str,
        files: dict[str, str | None],
        title: str,
        body: str,
        label: str = LABEL,
    ) -> str:
        import base64

        main = self._api("GET", "/git/ref/heads/main")["object"]["sha"]
        self._api("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": main})
        for path, content in sorted(files.items()):
            sha = self._sha(path, branch)
            msg = f"hermes: {path}"
            if content is None:
                if sha:
                    body_ = {"message": msg, "sha": sha, "branch": branch}
                    self._api("DELETE", f"/contents/{path}", body_)
                continue
            req = {
                "message": msg,
                "branch": branch,
                "content": base64.b64encode(content.encode()).decode(),
            }
            if sha:
                req["sha"] = sha
            self._api("PUT", f"/contents/{path}", req)
        pr = self._api(
            "POST", "/pulls", {"title": title, "head": branch, "base": "main", "body": body}
        )
        self._api("POST", f"/issues/{pr['number']}/labels", {"labels": [label]})
        return pr["html_url"]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sre_crews.skill_exporter")
    p.add_argument("--live", action="store_true", help="open PRs and delete exported records")
    p.add_argument("--interval", type=int, default=0, help="repeat every N seconds (sidecar)")
    args = p.parse_args(argv)
    from .chaos_runner.durable import GitHubRecords

    pending = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "pending" / "skills"
    transport = GitHubRecords(
        os.environ.get("EXPORTER_GITHUB_APP_ID"),
        os.environ.get("EXPORTER_GITHUB_APP_INSTALLATION_ID"),
        os.environ.get("EXPORTER_GITHUB_APP_PRIVATE_KEY"),
        AGENTS_REPO,
    )
    repo = GitHubSkillRepo(transport)
    while True:
        export_all(pending, repo, args.live)
        if not args.interval:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
