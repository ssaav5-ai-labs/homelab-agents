"""What has to outlive the runner's Job: past fault windows and the episode records.

The Job writes to an emptyDir, so both would vanish when it ends.

- Fault windows (times only, no fault id) are already on stdout as ``inject`` and
  ``cleanup`` events, and every pod log is shipped to Grafana Cloud Loki.
  ``LokiWindows`` reads them back. If Loki fails, the result is no windows:
  Select then ranks without discounting residue.
- Episode records carry the ground truth, so they never go to stdout (Loki, which
  the agents can query) or to anything readable in the cluster. ``GitHubRecords``
  commits them to a private repo that only the runner's GitHub App writes to and
  no agent reads. homelab-agents is public, so it is never the destination.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .runner import windows_from_events

logger = logging.getLogger("chaos-runner.durable")

Http = Callable[..., Any]  # urlopen-compatible: (Request, timeout=...) -> response

LOKI_QUERY = '{namespace="chaos", container="runner"} |= "\\"event\\""'
# Longest a fault stays in: watch_timeout (1200 s) + report_grace (300 s).
OPEN_WINDOW = timedelta(seconds=1500)
RECORD_FILES = ("run.jsonl", "episodes.jsonl")
RECORDS_DIR = "runs"
_RUN_ID = re.compile(r"^[0-9A-Za-z-]{1,64}$")


# ---------------------------------------------------------------------------
# Fault windows from Loki
# ---------------------------------------------------------------------------


def _event_of(line: str) -> dict[str, Any] | None:
    """The runner's JSON event in a log line (CRI-prefixed or bare)."""
    start = line.find("{")
    if start < 0:
        return None
    try:
        ev = json.loads(line[start:])
    except json.JSONDecodeError:
        return None
    return ev if isinstance(ev, dict) and "event" in ev else None


def windows_from_streams(
    streams: list[dict[str, Any]], open_end: timedelta = OPEN_WINDOW
) -> list[tuple[datetime, datetime]]:
    """Loki streams -> windows. Each Job pod is its own stream, and slots restart per run."""
    by_pod: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for stream in streams:
        labels = stream.get("stream") or {}
        key = str(labels.get("pod") or labels.get("job") or json.dumps(labels, sort_keys=True))
        for value in stream.get("values") or []:
            if not isinstance(value, list | tuple) or len(value) < 2:
                continue
            ev = _event_of(str(value[1]))
            if ev is None:
                continue
            try:
                ts = int(value[0])
            except (TypeError, ValueError):
                ts = 0
            by_pod.setdefault(key, []).append((ts, ev))
    windows: list[tuple[datetime, datetime]] = []
    for events in by_pod.values():
        events.sort(key=lambda e: e[0])
        windows += windows_from_events([ev for _, ev in events], open_end)
    return sorted(windows)


class LokiWindows:
    """FaultWindows port: the runner's own inject/cleanup events, read back from Loki."""

    def __init__(
        self,
        grafana_url: str,
        token: str,
        datasource_uid: str = "grafanacloud-logs",
        http: Http = urlopen,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._url = grafana_url.rstrip("/")
        self._token = token
        self._uid = datasource_uid
        self._http = http
        self._now = clock

    @classmethod
    def from_env(cls) -> LokiWindows:
        # Unverified until step 10's first cycle: the Loki datasource UID on
        # Grafana Cloud (the Prometheus one is grafanacloud-prom).
        return cls(
            os.environ["GRAFANA_URL"],
            os.environ["GRAFANA_TOKEN"],
            os.environ.get("LOKI_DATASOURCE_UID", "grafanacloud-logs"),
        )

    async def past(self, since: datetime) -> list[tuple[datetime, datetime]]:
        params = urlencode(
            {
                "query": LOKI_QUERY,
                "start": str(int(since.timestamp() * 1e9)),
                "end": str(int(self._now().timestamp() * 1e9)),
                "limit": "5000",
                "direction": "forward",
            }
        )
        url = f"{self._url}/api/datasources/proxy/uid/{self._uid}/loki/api/v1/query_range?{params}"
        req = Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {self._token}")
        try:
            with self._http(req, timeout=20) as resp:
                data = json.loads(resp.read())
            if data.get("status") != "success":
                raise ValueError("no success status")
            streams = (data.get("data") or {}).get("result")
            if not isinstance(streams, list):
                raise ValueError("result is not a stream list")
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Loki fault windows unavailable (%s): no residue discount", type(exc).__name__
            )
            return []
        return windows_from_streams(streams)


# ---------------------------------------------------------------------------
# Episode records to the private records repo
# ---------------------------------------------------------------------------


class RecordsUnavailable(Exception):
    """The records could not be saved. The message never carries a token or key."""


class GitHubRecords:
    """RecordStore port: one commit per file to ``runs/<run_id>/`` on the records repo's main."""

    API = "https://api.github.com"

    def __init__(
        self,
        app_id: str | None,
        installation_id: str | None,
        private_key: str | None,
        repo: str,
        http: Http = urlopen,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._app_id = app_id
        self._installation_id = installation_id
        self._key = private_key
        self._repo = repo
        self._http = http
        self._now = now

    @classmethod
    def from_env(cls) -> GitHubRecords:
        return cls(
            os.environ.get("GITHUB_APP_ID") or None,
            os.environ.get("GITHUB_APP_INSTALLATION_ID") or None,
            os.environ.get("GITHUB_APP_PRIVATE_KEY") or None,
            os.environ.get("CHAOS_RECORDS_REPO", "ssaav5-ai-labs/homelab-chaos-records"),
        )

    def _missing(self) -> list[str]:
        names = {
            "GITHUB_APP_ID": self._app_id,
            "GITHUB_APP_INSTALLATION_ID": self._installation_id,
            "GITHUB_APP_PRIVATE_KEY": self._key,
        }
        return [name for name, value in names.items() if not value]

    def _app_jwt(self) -> str:
        import jwt

        now = int(self._now())
        payload = {"iat": now - 60, "exp": now + 540, "iss": str(self._app_id)}
        try:
            return jwt.encode(payload, self._key, algorithm="RS256")
        except Exception as exc:  # noqa: BLE001 - never echo the key
            raise RecordsUnavailable(f"app key unusable: {type(exc).__name__}") from None

    def _call(self, method: str, path: str, bearer: str, body: dict | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = Request(f"{self.API}{path}", data=data, method=method)
        req.add_header("Authorization", f"Bearer {bearer}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with self._http(req, timeout=20) as resp:
                raw = resp.read()
        except HTTPError as exc:
            raise RecordsUnavailable(f"{method} {path}: HTTP {exc.code}") from None
        except Exception as exc:  # noqa: BLE001
            raise RecordsUnavailable(f"{method} {path}: {type(exc).__name__}") from None
        return json.loads(raw) if raw else {}

    def _token(self) -> str:
        if missing := self._missing():
            raise RecordsUnavailable("GitHub App not configured: " + ", ".join(missing))
        token = self._call(
            "POST", f"/app/installations/{self._installation_id}/access_tokens", self._app_jwt()
        ).get("token")
        if not token:
            raise RecordsUnavailable("no installation token")
        return token

    async def read(self, path: str) -> bytes | None:
        """A file from the records repo, or None if it doesn't exist."""
        try:
            got = self._call("GET", f"/repos/{self._repo}/contents/{path}", self._token())
        except RecordsUnavailable as exc:
            if str(exc).endswith("HTTP 404"):
                return None
            raise
        return base64.b64decode(got.get("content", ""))

    async def listdir(self, path: str) -> list[str]:
        """Names in a records-repo directory; empty if it doesn't exist."""
        try:
            got = self._call("GET", f"/repos/{self._repo}/contents/{path}", self._token())
        except RecordsUnavailable as exc:
            if str(exc).endswith("HTTP 404"):
                return []
            raise
        return sorted(e["name"] for e in got if isinstance(e, dict) and "name" in e)

    async def set_status(self, sha: str, state: str, description: str, context: str) -> None:
        """A commit status on this repo (the eval gate's App installation)."""
        self._call(
            "POST",
            f"/repos/{self._repo}/statuses/{sha}",
            self._token(),
            {"state": state, "description": description[:140], "context": context},
        )

    async def put(self, path: str, content: bytes) -> None:
        """Create a file in the records repo (never overwrites: no sha is sent)."""
        self._call(
            "PUT",
            f"/repos/{self._repo}/contents/{path}",
            self._token(),
            {
                "message": f"chaos records: {path}",
                "content": base64.b64encode(content).decode(),
                "branch": "main",
            },
        )

    async def save(self, run_id: str, files: dict[str, bytes]) -> str:
        if not _RUN_ID.match(run_id):
            raise RecordsUnavailable("bad run id")
        token = self._token()
        for name, content in sorted(files.items()):
            path = f"{RECORDS_DIR}/{run_id}/{name}"
            self._call(
                "PUT",
                f"/repos/{self._repo}/contents/{path}",
                token,
                {
                    "message": f"chaos run {run_id}: {name}",
                    "content": base64.b64encode(content).decode(),
                    "branch": "main",
                },
            )
        return f"https://github.com/{self._repo}/tree/main/{RECORDS_DIR}/{run_id}"


def record_files(run_dir: Path) -> dict[str, bytes]:
    """The run's files worth keeping; empty if nothing was injected (no episodes)."""
    if not (run_dir / "episodes.jsonl").is_file():
        return {}
    return {n: (run_dir / n).read_bytes() for n in RECORD_FILES if (run_dir / n).is_file()}


async def save_records(
    run_dir: Path, run_id: str, ports: Any, out: IO[str], hold_seconds: int
) -> bool:
    """Save the run's records. If that fails, hold the pod so a human can copy them out.

    Returns True when saved or when there was nothing to save. Stdout gets the
    outcome and the local path, never the records themselves.
    """
    files = record_files(run_dir)
    if not files:
        return True
    try:
        where = await ports.records.save(run_id, files)
    except Exception as exc:  # noqa: BLE001 - RecordsUnavailable or a bug: same fallback
        reason = str(exc) if isinstance(exc, RecordsUnavailable) else type(exc).__name__
        out.write(
            json.dumps(
                {
                    "event": "records_unsaved",
                    "path": str(run_dir),
                    "reason": reason,
                    "hold_seconds": hold_seconds,
                },
                sort_keys=True,
            )
            + "\n"
        )
        out.flush()
        if hold_seconds > 0:
            await ports.clock.sleep(hold_seconds)
        return False
    out.write(json.dumps({"event": "records_saved", "where": where}, sort_keys=True) + "\n")
    return True
