"""In-memory fakes for every port the chaos runner depends on.

Tests and ``--dry-run`` use these; they never touch a network or a cluster.
"""

from __future__ import annotations

import copy
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sre_crews.chaos_runner.ports import PodInfo

# ---------------------------------------------------------------------------
# FakeClock
# ---------------------------------------------------------------------------


class FakeClock:
    """A clock whose ``now`` starts at ``start`` and advances only on ``sleep``."""

    def __init__(self, start: datetime | None = None) -> None:
        self._t = start or datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._t

    async def sleep(self, seconds: float) -> None:
        self._t += timedelta(seconds=seconds)


# ---------------------------------------------------------------------------
# FakeCluster
# ---------------------------------------------------------------------------


@dataclass
class _FakeDeployment:
    name: str
    namespace: str
    raw: dict[str, Any]
    labels: dict[str, str] = field(default_factory=dict)


@dataclass
class _FakeApp:
    name: str
    sync: str = "Synced"
    health: str = "Healthy"


class FakeCluster:
    """In-memory cluster with pods, deployments and Argo apps."""

    def __init__(self) -> None:
        self.pods: dict[str, list[PodInfo]] = {}
        self.deployments: dict[tuple[str, str], _FakeDeployment] = {}
        self._patched: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._deleted_pods: set[str] = set()
        self.apps: dict[str, _FakeApp] = {}

    def add_pod(self, ns: str, pod: PodInfo) -> None:
        self.pods.setdefault(ns, []).append(pod)

    def add_deployment(self, ns: str, name: str, raw: dict[str, Any]) -> None:
        self.deployments[(ns, name)] = _FakeDeployment(name=name, namespace=ns, raw=raw)

    def add_app(self, name: str, sync: str = "Synced", health: str = "Healthy") -> None:
        self.apps[name] = _FakeApp(name=name, sync=sync, health=health)

    async def list_pods(self, namespace: str, selector: str) -> list[PodInfo]:
        return [copy.copy(p) for p in self.pods.get(namespace, [])]

    def set_ready_by_ip(self, ip: str, ready: bool) -> None:
        for pods in self.pods.values():
            for p in pods:
                if p.ip == ip:
                    p.ready = ready

    async def get_deployment(self, namespace: str, name: str) -> dict[str, Any]:
        d = self.deployments.get((namespace, name))
        if d is None:
            raise ValueError(f"deployment {namespace}/{name} not found")
        return copy.deepcopy(d.raw)

    async def patch_deployment(self, namespace: str, name: str, patch: dict[str, Any]) -> None:
        d = self.deployments.get((namespace, name))
        if d is None:
            raise ValueError(f"deployment {namespace}/{name} not found")
        self._patched.setdefault((namespace, name), []).append(copy.deepcopy(patch))
        _apply_patch(d.raw, patch)

    async def delete_pod(self, namespace: str, name: str) -> None:
        self._deleted_pods.add(name)
        pods = self.pods.get(namespace, [])
        self.pods[namespace] = [p for p in pods if p.name != name]

    async def app_status(self, app: str) -> tuple[str, str]:
        a = self.apps.get(app)
        if a is None:
            return ("Unknown", "Unknown")
        return (a.sync, a.health)


def _apply_patch(target: dict[str, Any], patch: dict[str, Any]) -> None:
    """A small strategic merge: dicts merge, None deletes a key, containers merge by name."""
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif key == "containers" and isinstance(value, list):
            by_name = {c["name"]: c for c in target.setdefault("containers", [])}
            for c in value:
                if c["name"] in by_name:
                    _apply_patch(by_name[c["name"]], {k: v for k, v in c.items() if k != "name"})
                else:
                    target["containers"].append(copy.deepcopy(c))
        elif isinstance(value, dict) and isinstance(target.get(key), dict):
            _apply_patch(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


# ---------------------------------------------------------------------------
# FakePodHttp
# ---------------------------------------------------------------------------


class FakePodHttp:
    """Fake podinfo HTTP client; records calls and returns scripted status."""

    def __init__(self, cluster: FakeCluster | None = None) -> None:
        self.posts: list[dict[str, Any]] = []
        self._status: int = 200
        self.cluster = cluster

    def set_status(self, status: int) -> None:
        self._status = status

    async def post(self, ip: str, port: int, path: str) -> int:
        self.posts.append({"ip": ip, "port": port, "path": path})
        if self.cluster is not None and 200 <= self._status < 300:
            ready = {"/readyz/disable": False, "/readyz/enable": True}.get(path)
            if ready is not None:
                self.cluster.set_ready_by_ip(ip, ready)
        return self._status


# ---------------------------------------------------------------------------
# FakeChaosObjects
# ---------------------------------------------------------------------------


class FakeChaosObjects:
    """Records created/deleted Chaos Mesh objects."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self._exists: dict[tuple[str, str, str], dict[str, Any]] = {}

    async def create(self, kind: str, namespace: str, name: str, spec: dict[str, Any]) -> None:
        self.created.append({"kind": kind, "namespace": namespace, "name": name, "spec": spec})
        self._exists[(kind, namespace, name)] = spec

    async def delete(self, kind: str, namespace: str, name: str) -> None:
        self._exists.pop((kind, namespace, name), None)


# ---------------------------------------------------------------------------
# FakeAlerts
# ---------------------------------------------------------------------------


class FakeAlerts:
    """Scriptable alerts with scheduled firing times.

    ``schedule(delay_seconds, alert_dict)`` adds an alert that becomes visible
    when the clock has advanced past ``delay_seconds`` from injection.
    """

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self._scheduled: list[dict[str, Any]] = []
        self._injected_at: datetime | None = None

    def set_injected_at(self, t: datetime) -> None:
        self._injected_at = t

    def schedule(self, delay_seconds: float, alert: dict[str, Any]) -> None:
        self._scheduled.append(
            {
                "alertname": alert.get("alertname", "Unknown"),
                "labels": alert.get("labels", {}),
                "startsAt_offset": delay_seconds,
            }
        )

    async def firing(self, since: datetime) -> list[dict[str, Any]]:
        if self._injected_at is None:
            return []
        now = self._clock.now()
        out = []
        for s in self._scheduled:
            start = self._injected_at + timedelta(seconds=s["startsAt_offset"])
            if start <= now and start >= since:
                out.append(
                    {
                        "alertname": s["alertname"],
                        "labels": dict(s["labels"]),
                        "startsAt": start,
                    }
                )
        return out


# ---------------------------------------------------------------------------
# FakeRemediationLog
# ---------------------------------------------------------------------------


class FakeRemediationLog:
    """Scriptable lab-remediate log records with offsets from injection."""

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self._scheduled: list[dict[str, Any]] = []
        self._injected_at: datetime | None = None
        self._breaker = ("closed", "")

    def set_injected_at(self, t: datetime) -> None:
        self._injected_at = t

    def set_breaker(self, status: str, reason: str = "") -> None:
        self._breaker = (status, reason)

    def schedule(self, delay_seconds: float, record: dict[str, Any]) -> None:
        self._scheduled.append({"offset": delay_seconds, "record": dict(record)})

    async def records(self, since: datetime) -> list[dict[str, Any]]:
        if self._injected_at is None:
            return []
        now = self._clock.now()
        out = []
        for s in self._scheduled:
            ts = self._injected_at + timedelta(seconds=s["offset"])
            if ts >= since and ts <= now:
                rec = dict(s["record"])
                rec["ts"] = ts
                out.append(rec)
        return out

    async def breaker(self) -> tuple[str, str]:
        return self._breaker


# ---------------------------------------------------------------------------
# FakeHermesStatus
# ---------------------------------------------------------------------------


class FakeHermesStatus:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected

    async def lab_remediate_connected(self) -> bool:
        return self.connected


# ---------------------------------------------------------------------------
# FakeInventory
# ---------------------------------------------------------------------------


class FakeInventory:
    def __init__(self, ranking: list[str] | None = None) -> None:
        self._ranking = ranking or []
        self._called_with: list[list[tuple[datetime, datetime]]] = []

    async def rank(self, exclude_windows: list[tuple[datetime, datetime]]) -> list[str]:
        self._called_with.append(exclude_windows)
        return list(self._ranking)


# ---------------------------------------------------------------------------
# FakeJudge
# ---------------------------------------------------------------------------


class FakeJudge:
    def __init__(self, verdict: str | None = "right") -> None:
        self._verdict = verdict
        self.calls: list[dict[str, Any]] = []

    async def verdict(
        self, fault: dict[str, Any], report: str | None, observations: list[dict[str, Any]]
    ) -> str | None:
        self.calls.append({"fault": fault, "report": report, "observations": observations})
        return self._verdict


# ---------------------------------------------------------------------------
# FakeReportSource
# ---------------------------------------------------------------------------


class FakeReportSource:
    def __init__(
        self,
        text: str | None = None,
        at: datetime | None = None,
        cost: float | None = None,
        observations: list[dict[str, Any]] | None = None,
        decision: dict[str, Any] | None = None,
    ) -> None:
        self.text = text
        self.at = at
        self.cost = cost
        self.observations = observations or []
        self.decision = decision

    async def report(
        self, since: datetime
    ) -> tuple[
        str | None, datetime | None, float | None, list[dict[str, Any]], dict[str, Any] | None
    ]:
        return (
            self.text,
            self.at,
            self.cost,
            list(self.observations),
            dict(self.decision) if self.decision else None,
        )


# ---------------------------------------------------------------------------
# FakeSloStatus
# ---------------------------------------------------------------------------


class FakeSloStatus:
    def __init__(self, burn_zero: bool = True) -> None:
        self._burn_zero = burn_zero

    async def burn_zero(self, namespace: str) -> bool:
        return self._burn_zero


# ---------------------------------------------------------------------------
# Ports bag
# ---------------------------------------------------------------------------


@dataclass
class FakePorts:
    """All fakes wired together for --dry-run and tests."""

    clock: FakeClock
    cluster: FakeCluster
    pod_http: FakePodHttp
    chaos_objects: FakeChaosObjects
    alerts: FakeAlerts
    remediation_log: FakeRemediationLog
    hermes_status: FakeHermesStatus
    inventory: FakeInventory
    judge: FakeJudge
    report_source: FakeReportSource
    slo_status: FakeSloStatus
    windows: Any = None  # None: windows come from run logs in output_dir
    records: Any = None
    approvals: Any = None
    harness: Any = None
    retro_model: Any = None
    skill_repo: Any = None


def make_fake_ports(ranking: list[str] | None = None) -> FakePorts:
    """Create a complete set of fakes with sensible defaults."""
    clock = FakeClock()
    cluster = FakeCluster()
    pod_http = FakePodHttp(cluster)
    chaos_objects = FakeChaosObjects()
    alerts = FakeAlerts(clock)
    rem_log = FakeRemediationLog(clock)
    hermes = FakeHermesStatus(True)
    inventory = FakeInventory(ranking or ["F2", "F8", "F3"])
    judge = FakeJudge("right")
    report = FakeReportSource()
    slo = FakeSloStatus(True)
    return FakePorts(
        clock=clock,
        cluster=cluster,
        pod_http=pod_http,
        chaos_objects=chaos_objects,
        alerts=alerts,
        remediation_log=rem_log,
        hermes_status=hermes,
        inventory=inventory,
        judge=judge,
        report_source=report,
        slo_status=slo,
        records=FakeRecords(),
        approvals=FakeApprovals(),
        harness=FakeHarness(),
    )


class FakeRecords:
    """RecordStore that keeps what it was given (or fails, to test the hold)."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.saved: dict[str, dict[str, bytes]] = {}
        self.files: dict[str, bytes] = {}
        self._fail = fail

    async def save(self, run_id: str, files: dict[str, bytes]) -> str:
        if self._fail:
            raise self._fail
        self.saved[run_id] = dict(files)
        return f"fake://records/{run_id}"

    async def read(self, path: str) -> bytes | None:
        if self._fail:
            raise self._fail
        return self.files.get(path)

    async def put(self, path: str, content: bytes) -> None:
        if self._fail:
            raise self._fail
        self.files[path] = content

    async def listdir(self, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        return sorted({k[len(prefix) :].split("/")[0] for k in self.files if k.startswith(prefix)})


# ---------------------------------------------------------------------------
# Standard podinfo deployment template for tests
# ---------------------------------------------------------------------------


def make_podinfo_deployment(ns: str) -> dict[str, Any]:
    return {
        "metadata": {"name": "podinfo", "namespace": ns},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app.kubernetes.io/name": "podinfo"}},
            "template": {
                "metadata": {"labels": {"app.kubernetes.io/name": "podinfo"}},
                "spec": {
                    "containers": [
                        {
                            "name": "podinfo",
                            "image": "ghcr.io/stefanprodan/podinfo:6.17.0@sha256:" + "a" * 64,
                            "command": ["./podinfo", "--port=9898"],
                        }
                    ]
                },
            },
        },
    }


def make_podinfo_pods(
    ns: str, count: int = 1, ready: bool = True, node: str = "k3s-01"
) -> list[PodInfo]:
    pods = []
    for i in range(count):
        pods.append(
            PodInfo(
                name=f"podinfo-{i}",
                ip=f"10.{zlib.crc32(ns.encode()) % 250}.0.{i + 1}",
                node=node,
                ready=ready,
                restarts=0,
                phase="Running" if ready else "CrashLoopBackOff",
            )
        )
    return pods


# ---------------------------------------------------------------------------
# Standard incident report template
# ---------------------------------------------------------------------------

REPORT_TEMPLATE = """Incident: podinfo pod not ready
Detected: 12:01:30Z by ChaosLabPodNotReady
Confidence: high
Signature: readiness failing, container running
Action: delete_pod chaos-lab/podinfo-0
Result: replacement Ready, burn rate back to 0
RCA: readiness endpoint returned 503
Evidence: pods_list, events_list"""


class FakeApprovals:
    """Approvals channel that keeps the cards it was given and scripted replies."""

    def __init__(self, operator: str = "U-OPERATOR") -> None:
        self.operator = operator
        self.posted: list[str] = []  # cards (top-level posts)
        self.thread_posts: list[tuple[str, str]] = []  # (card ts, text)
        self._replies: dict[str, list[tuple[str, str]]] = {}

    async def post(self, text: str, thread: str | None = None) -> str | None:
        if thread:
            self.thread_posts.append((thread, text))
            return f"{thread}-r{len(self.thread_posts)}"
        self.posted.append(text)
        return f"ts-{len(self.posted)}"

    def reply(self, ts: str, user: str, text: str) -> None:
        self._replies.setdefault(ts, []).append((user, text))

    async def replies(self, ts: str) -> list[tuple[str, str]]:
        return list(self._replies.get(ts, []))


FAKE_HERMES_CONFIG = "memory:\n  memory_enabled: false\n  user_profile_enabled: false\n"


class FakeHarness:
    """homelab-gitops files and the skills repo head, as a game day would see them."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {
            "platform/monitoring/rules.yaml": "groups: []\n",
            "platform/sre-crews/lab-remediate-deployment.yaml": "kind: Deployment\n",
            "platform/hermes/managed/config.yaml": FAKE_HERMES_CONFIG,
        }
        self.skills_commit = "abc1234"

    async def file(self, repo: str, path: str) -> str:  # noqa: ARG002
        return self.files[path]

    async def head(self, repo: str) -> str:  # noqa: ARG002
        return self.skills_commit
