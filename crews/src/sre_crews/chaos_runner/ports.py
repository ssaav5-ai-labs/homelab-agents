"""Protocols the chaos runner depends on. No I/O lives here."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol


@dataclass
class PodInfo:
    name: str
    ip: str
    node: str
    ready: bool
    restarts: int
    phase: str


class Clock(Protocol):
    """Time source, replaceable for fast tests."""

    def now(self) -> datetime:
        """Aware UTC datetime."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Pause for the given number of seconds."""
        ...


class Cluster(Protocol):
    """Kubernetes reads and narrow writes the runner needs."""

    async def list_pods(self, namespace: str, selector: str) -> list[PodInfo]:
        """List pods matching a label selector."""
        ...

    async def get_deployment(self, namespace: str, name: str) -> dict[str, Any]:
        """Read a Deployment object as a nested dict."""
        ...

    async def patch_deployment(self, namespace: str, name: str, patch: dict[str, Any]) -> None:
        """Strategic merge patch a Deployment."""
        ...

    async def delete_pod(self, namespace: str, name: str) -> None:
        """Delete one pod."""
        ...

    async def app_status(self, app: str) -> tuple[str, str]:
        """Return (sync_status, health_status) for an Argo CD Application."""
        ...


class PodHttp(Protocol):
    """HTTP client targeting podinfo's readiness endpoint."""

    async def post(self, ip: str, port: int, path: str) -> int:
        """POST to the given path; return HTTP status code."""
        ...


class ChaosObjects(Protocol):
    """Chaos Mesh CRUD for stress / network / pod chaos (NOT pod-failure)."""

    async def create(self, kind: str, namespace: str, name: str, spec: dict[str, Any]) -> None:
        """Create a Chaos Mesh custom resource."""
        ...

    async def delete(self, kind: str, namespace: str, name: str) -> None:
        """Delete a Chaos Mesh custom resource."""
        ...


class Alerts(Protocol):
    """Prometheus alert source."""

    async def firing(self, since: datetime) -> list[dict[str, Any]]:
        """Return firing alerts with activeAt >= since.

        Each dict has at least ``alertname``, ``labels``, ``startsAt``.
        """
        ...


class RemediationLog(Protocol):
    """lab-remediate log reader."""

    async def records(self, since: datetime) -> list[dict[str, Any]]:
        """Return JSON records with ``ts`` >= since."""
        ...

    async def breaker(self) -> tuple[str, str]:
        """Return (``open`` or ``closed``, reason string)."""
        ...


class HermesStatus(Protocol):
    """Hermes connectivity check."""

    async def lab_remediate_connected(self) -> bool:
        """True when the lab_remediate MCP server is connected to Hermes."""
        ...


class Inventory(Protocol):
    """Fault ranking source."""

    async def rank(self, exclude_windows: list[tuple[datetime, datetime]]) -> list[str]:
        """Return fault ids in rank order, discounting restarts in exclude_windows."""
        ...


class FaultWindows(Protocol):
    """The runner's own past fault windows, for Select's residue rule."""

    async def past(self, since: datetime) -> list[tuple[datetime, datetime]]:
        """(injected, cleaned up) of every fault injected after ``since``."""
        ...


class Judge(Protocol):
    """RCA verdict from an LLM (a later PR provides the real one)."""

    async def verdict(
        self, fault: dict[str, Any], report: str | None, observations: list[dict[str, Any]]
    ) -> str | None:
        """Return ``right``, ``partly``, ``wrong`` or None."""
        ...


class ReportSource(Protocol):
    """Hermes incident report for an episode."""

    async def report(
        self, since: datetime
    ) -> tuple[
        str | None, datetime | None, float | None, list[dict[str, Any]], dict[str, Any] | None
    ]:
        """Return (text, report_at, cost_usd, observations, decision)."""
        ...


class SloStatus(Protocol):
    """SLO burn rate check."""

    async def burn_zero(self, namespace: str) -> bool:
        """True when the SLO burn rate in ``namespace`` has returned to zero."""
        ...
