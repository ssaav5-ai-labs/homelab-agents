"""The lab-remediate MCP server: a few reversible fixes, unattended, behind a policy.

ADR-0040. Hermes may call these tools without a human click, so the boundary is
this code, not the prompt. The agent decides *what*; this module decides
*whether it may*:

- an allow-list of actions that change no desired state (delete_pod,
  restart_workload, sync_app, cordon_node, uncordon_node);
- static refusals before any API call (namespace, app, node);
- live preconditions per action;
- rate limits: 1 per target per 15 min, 3 per hour overall, 1 node action
  per hour;
- a circuit breaker that opens on two failed verifications in a row, any
  rate-limit hit, more than one node NotReady, or more than
  BREAKER_MAX_NAMESPACES namespaces in trouble at once. It fails closed:
  missing or unreadable state means open. Only a human closes it, through
  the click-gated lab-actions server (playbook 10 step 6);
- modes off, shadow (decide and log, don't act; the default) and armed;
- verification after every executed action;
- one JSON log line per call, which the game-day scorer reads.

The breaker state and the rate-limit history live in one ConfigMap, written
with its resourceVersion so concurrent writers can't overwrite each other.
GitOps creates it without state, so a fresh install starts with the breaker
open. (No Lease: Argo CD excludes Leases by default, so it would never exist.)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

logger = logging.getLogger("lab-remediate")

TOKEN = os.environ.get("LAB_REMEDIATE_TOKEN", "")

DESTRUCTIVE = ToolAnnotations(destructiveHint=True)
READ_ONLY = ToolAnnotations(readOnlyHint=True)

MODES = ("off", "shadow", "armed")

# Floors that no environment variable can lift.
PROTECTED_NODES = frozenset({"k3s-03"})
NEVER_NAMESPACES = frozenset(
    {"hermes", "sre", "argocd", "kube-system", "career", "chaos", "chaos-mesh"}
)

TARGET_WINDOW = 15 * 60
GLOBAL_WINDOW = 60 * 60
GLOBAL_LIMIT = 3
NODE_WINDOW = 60 * 60
NODE_LIMIT = 1
MAX_FAILED_VERIFICATIONS = 2
UNREADY_GRACE = 120  # seconds a pod may be unready before it counts as trouble

STATE_NAMESPACE = os.environ.get("STATE_NAMESPACE", "sre")
STATE_CONFIGMAP = os.environ.get("STATE_CONFIGMAP", "lab-remediate-state")
ARGOCD_NAMESPACE = os.environ.get("ARGOCD_NAMESPACE", "argocd")


# --------------------------------------------------------------------------- config


def mode() -> str:
    """REMEDIATION_MODE, default shadow. Anything unrecognised means off."""
    value = os.environ.get("REMEDIATION_MODE", "shadow").strip().lower()
    return value if value in MODES else "off"


def _csv(name: str, default: str) -> set[str]:
    raw = os.environ.get(name, default)
    return {v.strip() for v in raw.split(",") if v.strip()}


def allowed_namespaces() -> set[str]:
    return _csv("ALLOWED_NAMESPACES", "chaos-lab") - NEVER_NAMESPACES


def allowed_apps() -> set[str]:
    return _csv("ALLOWED_APPS", "chaos-lab")


def protected_nodes() -> set[str]:
    return _csv("PROTECTED_NODES", "") | PROTECTED_NODES


def max_namespaces_in_trouble() -> int:
    return int(os.environ.get("BREAKER_MAX_NAMESPACES", "2"))


def verify_timeout() -> float:
    return float(os.environ.get("VERIFY_TIMEOUT", "180"))


def poll_interval() -> float:
    return float(os.environ.get("VERIFY_POLL", "3"))


def now() -> float:
    return time.time()


# --------------------------------------------------------------------------- state


@dataclass
class State:
    breaker: str = "open"  # "open" | "closed"
    breaker_reason: str = "no-state"
    breaker_since: float = 0.0
    failed_verifications: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(
            {
                "breaker": self.breaker,
                "breaker_reason": self.breaker_reason,
                "breaker_since": self.breaker_since,
                "failed_verifications": self.failed_verifications,
                "history": self.history,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> State:
        """Parse stored state; raises ValueError on anything unexpected."""
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("state is not an object")
        breaker = data.get("breaker")
        if breaker not in ("open", "closed"):
            raise ValueError(f"bad breaker value {breaker!r}")
        history = data.get("history", [])
        if not isinstance(history, list) or not all(isinstance(h, dict) for h in history):
            raise ValueError("bad history")
        return cls(
            breaker=breaker,
            breaker_reason=str(data.get("breaker_reason", "")),
            breaker_since=float(data.get("breaker_since", 0.0)),
            failed_verifications=int(data.get("failed_verifications", 0)),
            history=history,
        )

    def open(self, reason: str) -> None:
        if self.breaker != "open":
            self.breaker_since = now()
        self.breaker = "open"
        self.breaker_reason = reason


class Store(Protocol):
    def load(self) -> State | None: ...
    def save(self, state: State) -> None: ...


class K8sStore:
    """State in a ConfigMap (key ``state``) in ``sre``.

    ``load`` returns None, meaning breaker open, when the ConfigMap is
    missing, unreadable or holds no valid state. ``save`` replaces it with
    the resourceVersion read by ``load`` (optimistic concurrency: a write
    after someone else's fails with 409); any failure raises, and the caller
    refuses the action.

    ``save`` changes only ``data``: it keeps the labels and annotations read
    by ``load``. A replace without them would drop Argo CD's tracking and
    last-applied annotations, and self-heal would re-sync the ConfigMap after
    every write.
    """

    def __init__(self) -> None:
        from kubernetes import client as k8s
        from kubernetes import config as k8s_config

        k8s_config.load_incluster_config()
        self.core = k8s.CoreV1Api()
        self._resource_version: str | None = None
        self._labels: dict[str, str] | None = None
        self._annotations: dict[str, str] | None = None

    def load(self) -> State | None:
        try:
            cm = self.core.read_namespaced_config_map(STATE_CONFIGMAP, STATE_NAMESPACE)
        except Exception as exc:  # noqa: BLE001
            logger.warning(json.dumps({"event": "state-unreadable", "error": str(exc)}))
            return None
        self._resource_version = cm.metadata.resource_version
        self._labels = dict(cm.metadata.labels) if cm.metadata.labels else None
        self._annotations = dict(cm.metadata.annotations) if cm.metadata.annotations else None
        raw = (cm.data or {}).get("state")
        if not raw:
            return None
        try:
            return State.from_json(raw)
        except (ValueError, TypeError) as exc:
            logger.warning(json.dumps({"event": "state-invalid", "error": str(exc)}))
            return None

    def save(self, state: State) -> None:
        from kubernetes import client as k8s

        body = k8s.V1ConfigMap(
            metadata=k8s.V1ObjectMeta(
                name=STATE_CONFIGMAP,
                namespace=STATE_NAMESPACE,
                resource_version=self._resource_version,
                labels=self._labels,
                annotations=self._annotations,
            ),
            data={"state": state.to_json()},
        )
        cm = self.core.replace_namespaced_config_map(STATE_CONFIGMAP, STATE_NAMESPACE, body)
        self._resource_version = cm.metadata.resource_version


# --------------------------------------------------------------------------- cluster


class Cluster(Protocol):
    def nodes(self) -> list[dict[str, Any]]: ...
    def pod(self, namespace: str, name: str) -> dict[str, Any] | None: ...
    def delete_pod(self, namespace: str, name: str) -> None: ...
    def deployment(self, namespace: str, name: str) -> dict[str, Any] | None: ...
    def pods(self, namespace: str, selector: str) -> list[dict[str, Any]]: ...
    def namespaces_in_trouble(self) -> set[str]: ...
    def app(self, name: str) -> dict[str, Any] | None: ...
    def sync_app(self, name: str) -> None: ...
    def set_unschedulable(self, node: str, value: bool) -> None: ...


def _ready(pod: Any) -> bool:
    status = pod.status
    if status is None or status.phase != "Running":
        return False
    return any(c.type == "Ready" and c.status == "True" for c in status.conditions or [])


class K8sCluster:
    def __init__(self) -> None:
        from kubernetes import client as k8s
        from kubernetes import config as k8s_config

        k8s_config.load_incluster_config()
        self.core = k8s.CoreV1Api()
        self.apps = k8s.AppsV1Api()
        self.custom = k8s.CustomObjectsApi()

    def nodes(self) -> list[dict[str, Any]]:
        out = []
        for n in self.core.list_node().items:
            ready = any(c.type == "Ready" and c.status == "True" for c in n.status.conditions or [])
            out.append(
                {
                    "name": n.metadata.name,
                    "ready": ready,
                    "unschedulable": bool(n.spec.unschedulable),
                }
            )
        return out

    def pod(self, namespace: str, name: str) -> dict[str, Any] | None:
        from kubernetes.client.exceptions import ApiException

        try:
            p = self.core.read_namespaced_pod(name, namespace)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        owner = (p.metadata.owner_references or [None])[0]
        return {
            "name": p.metadata.name,
            "uid": p.metadata.uid,
            "owner_kind": owner.kind if owner else None,
            "owner_name": owner.name if owner else None,
            "labels": p.metadata.labels or {},
            "ready": _ready(p),
        }

    def delete_pod(self, namespace: str, name: str) -> None:
        self.core.delete_namespaced_pod(name, namespace)

    def deployment(self, namespace: str, name: str) -> dict[str, Any] | None:
        from kubernetes.client.exceptions import ApiException

        try:
            d = self.apps.read_namespaced_deployment(name, namespace)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        labels = d.spec.selector.match_labels or {}
        return {"selector": ",".join(f"{k}={v}" for k, v in sorted(labels.items()))}

    def pods(self, namespace: str, selector: str) -> list[dict[str, Any]]:
        items = self.core.list_namespaced_pod(namespace, label_selector=selector).items
        return [{"name": p.metadata.name, "uid": p.metadata.uid, "ready": _ready(p)} for p in items]

    def namespaces_in_trouble(self) -> set[str]:
        """Namespaces with a Pending or Running pod that has been unready past the grace."""
        out = set()
        cutoff = now() - UNREADY_GRACE
        for p in self.core.list_pod_for_all_namespaces().items:
            if p.status is None or p.status.phase not in ("Pending", "Running"):
                continue
            created = p.metadata.creation_timestamp
            if created is not None and created.timestamp() > cutoff:
                continue
            if not _ready(p):
                out.add(p.metadata.namespace)
        return out

    def app(self, name: str) -> dict[str, Any] | None:
        from kubernetes.client.exceptions import ApiException

        try:
            a = self.custom.get_namespaced_custom_object(
                "argoproj.io", "v1alpha1", ARGOCD_NAMESPACE, "applications", name
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        status = a.get("status", {})
        op_phase = status.get("operationState", {}).get("phase")
        return {
            "sync": status.get("sync", {}).get("status"),
            "health": status.get("health", {}).get("status"),
            "operation_running": bool(a.get("operation")) or op_phase == "Running",
        }

    def sync_app(self, name: str) -> None:
        # The same request `argocd app sync` makes: set .operation, the
        # application controller runs it and clears it.
        body = {
            "operation": {
                "initiatedBy": {"username": "lab-remediate"},
                "sync": {"prune": False},
            }
        }
        self.custom.patch_namespaced_custom_object(
            "argoproj.io", "v1alpha1", ARGOCD_NAMESPACE, "applications", name, body
        )

    def set_unschedulable(self, node: str, value: bool) -> None:
        self.core.patch_node(node, {"spec": {"unschedulable": value}})


# --------------------------------------------------------------------------- policy


@dataclass
class Plan:
    """What a call would do, once its preconditions passed."""

    target: str
    node_action: bool
    execute: Any  # async callable(cluster) -> None
    verify: Any  # async callable(cluster) -> (bool, str)


class Refused(Exception):
    """A precondition failed; the call is denied without touching the breaker."""


def static_refusal(action: str, args: dict[str, Any]) -> str | None:
    """Refusals that need no API call. None means the call may go on."""
    if "namespace" in args:
        ns = args["namespace"]
        if ns in NEVER_NAMESPACES or ns not in allowed_namespaces():
            return f"namespace '{ns}' is not allowed"
    if action == "sync_app" and args["app"] not in allowed_apps():
        return f"app '{args['app']}' is not allowed"
    if action in ("cordon_node", "uncordon_node") and args["node"] in protected_nodes():
        return f"node '{args['node']}' is protected"
    return None


def rate_limit(history: list[dict[str, Any]], target: str, node_action: bool) -> str | None:
    t = now()
    if any(h["target"] == target and t - h["ts"] < TARGET_WINDOW for h in history):
        return f"rate-limit: {target} already acted on in the last 15 min"
    if sum(1 for h in history if t - h["ts"] < GLOBAL_WINDOW) >= GLOBAL_LIMIT:
        return f"rate-limit: {GLOBAL_LIMIT} actions in the last hour"
    if (
        node_action
        and sum(1 for h in history if h.get("node_action") and t - h["ts"] < NODE_WINDOW)
        >= NODE_LIMIT
    ):
        return f"rate-limit: {NODE_LIMIT} node action in the last hour"
    return None


def correlated_failure(cluster: Cluster) -> str | None:
    not_ready = [n["name"] for n in cluster.nodes() if not n["ready"]]
    if len(not_ready) > 1:
        return f"correlated: {len(not_ready)} nodes NotReady ({', '.join(sorted(not_ready))})"
    troubled = cluster.namespaces_in_trouble()
    if len(troubled) > max_namespaces_in_trouble():
        return f"correlated: {len(troubled)} namespaces in trouble ({', '.join(sorted(troubled))})"
    return None


async def _wait(check: Any, timeout: float | None = None) -> tuple[bool, str]:
    deadline = time.monotonic() + (verify_timeout() if timeout is None else timeout)
    evidence = "not checked"
    while True:
        ok, evidence = check()
        if ok or time.monotonic() >= deadline:
            return ok, evidence
        await asyncio.sleep(poll_interval())


def _workload_target(namespace: str, pod: dict[str, Any]) -> str:
    """Pods of one workload share a target, so a replacement can't be hit again at once."""
    kind, owner = pod["owner_kind"], pod["owner_name"]
    if kind == "ReplicaSet":
        pod_hash = pod["labels"].get("pod-template-hash")
        if pod_hash and owner.endswith(f"-{pod_hash}"):
            return f"workload:{namespace}/{owner[: -len(pod_hash) - 1]}"
    return f"workload:{namespace}/{owner}"


def plan_delete_pod(cluster: Cluster, namespace: str, pod: str) -> Plan:
    p = cluster.pod(namespace, pod)
    if p is None:
        raise Refused(f"pod '{namespace}/{pod}' not found")
    if p["owner_kind"] not in ("ReplicaSet", "StatefulSet"):
        raise Refused(
            f"pod '{namespace}/{pod}' is owned by {p['owner_kind'] or 'nothing'}, "
            "not a ReplicaSet or StatefulSet"
        )
    selector = ",".join(
        f"{k}={v}" for k, v in sorted(p["labels"].items()) if k != "pod-template-hash"
    )

    async def execute(c: Cluster) -> None:
        c.delete_pod(namespace, pod)

    async def verify(c: Cluster) -> tuple[bool, str]:
        def check() -> tuple[bool, str]:
            # by uid: a StatefulSet's replacement keeps the pod's name
            ready = [x for x in c.pods(namespace, selector) if x["ready"]]
            replaced = [x["name"] for x in ready if x["uid"] != p["uid"]]
            return bool(replaced), f"ready replacements: {replaced}"

        return await _wait(check)

    return Plan(_workload_target(namespace, p), False, execute, verify)


def plan_restart_workload(cluster: Cluster, namespace: str, deployment: str) -> Plan:
    d = cluster.deployment(namespace, deployment)
    if d is None:
        raise Refused(f"deployment '{namespace}/{deployment}' not found")
    selector = d["selector"]
    restarted: list[str] = []
    failures: list[str] = []

    async def execute(c: Cluster) -> None:
        for p in c.pods(namespace, selector):
            c.delete_pod(namespace, p["name"])
            restarted.append(p["name"])

            def check(gone: str = p["name"]) -> tuple[bool, str]:
                ready = [x["name"] for x in c.pods(namespace, selector) if x["ready"]]
                return any(n != gone and n not in restarted for n in ready), f"ready: {ready}"

            ok, evidence = await _wait(check)
            if not ok:
                failures.append(f"no Ready replacement for {p['name']} ({evidence})")
                return

    async def verify(c: Cluster) -> tuple[bool, str]:
        if failures:
            return False, "; ".join(failures)
        return True, f"restarted {len(restarted)} pod(s), each replaced by a Ready pod"

    return Plan(f"workload:{namespace}/{deployment}", False, execute, verify)


def plan_sync_app(cluster: Cluster, app: str) -> Plan:
    a = cluster.app(app)
    if a is None:
        raise Refused(f"app '{app}' not found")
    if a["sync"] != "OutOfSync":
        raise Refused(f"app '{app}' is {a['sync']}, not OutOfSync")
    if a["operation_running"]:
        raise Refused(f"app '{app}' already has a sync running")

    async def execute(c: Cluster) -> None:
        c.sync_app(app)

    async def verify(c: Cluster) -> tuple[bool, str]:
        def check() -> tuple[bool, str]:
            s = c.app(app) or {}
            ok = s.get("sync") == "Synced" and s.get("health") == "Healthy"
            return ok, f"sync={s.get('sync')} health={s.get('health')}"

        return await _wait(check)

    return Plan(f"app:{app}", False, execute, verify)


def plan_cordon(cluster: Cluster, node: str, cordon: bool) -> Plan:
    nodes = {n["name"]: n for n in cluster.nodes()}
    if node not in nodes:
        raise Refused(f"node '{node}' not found")
    if cordon:
        if nodes[node]["unschedulable"]:
            raise Refused(f"node '{node}' is already cordoned")
        others = [n for n, v in nodes.items() if v["unschedulable"] and n != node]
        if others:
            raise Refused(f"another node is already cordoned ({', '.join(sorted(others))})")
        ready = [n for n, v in nodes.items() if v["ready"]]
        if len(ready) < 2:
            raise Refused(f"only {len(ready)} node(s) Ready; at least 2 are needed")
    elif not nodes[node]["unschedulable"]:
        raise Refused(f"node '{node}' is not cordoned")

    async def execute(c: Cluster) -> None:
        c.set_unschedulable(node, cordon)

    async def verify(c: Cluster) -> tuple[bool, str]:
        def check() -> tuple[bool, str]:
            n = {x["name"]: x for x in c.nodes()}.get(node, {})
            return bool(n.get("unschedulable")) == cordon, f"unschedulable={n.get('unschedulable')}"

        return await _wait(check)

    return Plan(f"node:{node}", True, execute, verify)


# --------------------------------------------------------------------------- engine


_lock = asyncio.Lock()
_store: Store | None = None
_cluster: Cluster | None = None


def get_store() -> Store:
    global _store
    if _store is None:
        _store = K8sStore()
    return _store


def get_cluster() -> Cluster:
    global _cluster
    if _cluster is None:
        _cluster = K8sCluster()
    return _cluster


def configure_logging(stream: Any = None) -> None:
    """One JSON object per line on stdout for this server's own log lines.

    FastMCP puts a Rich handler on the root logger, which wraps long lines
    and adds a timestamp column; the game-day scorer and Loki need the bare
    JSON, so this logger writes to its own handler and doesn't propagate.
    """
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.handlers[:] = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False


def log_call(record: dict[str, Any]) -> None:
    logger.info(json.dumps(record, sort_keys=True, default=str))


async def run(action: str, args: dict[str, Any], reason: str, planner: Any) -> dict[str, Any]:
    """Evaluate the policy for one call, act if armed, verify, log one JSON line."""
    record: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(),
        "action": action,
        "args": args,
        "caller_reason": reason,
        "mode": mode(),
        "policy": "deny",
        "policy_reason": None,
        "breaker": None,
        "breaker_reason": None,
        "executed": False,
        "verification": None,
    }

    def finish(**updates: Any) -> dict[str, Any]:
        record.update(updates)
        log_call(record)
        return record

    if record["mode"] == "off":
        return finish(policy_reason="mode off")
    if refusal := static_refusal(action, args):
        return finish(policy_reason=refusal)

    async with _lock:
        store, cluster = get_store(), get_cluster()
        state = store.load() or State()  # no state: the default State is open
        record.update(breaker=state.breaker, breaker_reason=state.breaker_reason)
        if state.breaker == "open":
            return finish(policy_reason=f"breaker_open: {state.breaker_reason}")

        def trip(why: str) -> dict[str, Any]:
            state.open(why)
            try:
                store.save(state)
            except Exception as exc:  # noqa: BLE001
                why = f"{why} (state not saved: {exc})"
            return finish(policy_reason=why, breaker="open", breaker_reason=why)

        try:
            if correlated := correlated_failure(cluster):
                return trip(correlated)
            plan = planner(cluster)
        except Refused as exc:
            return finish(policy_reason=str(exc))
        except Exception as exc:  # noqa: BLE001
            return finish(policy_reason=f"error: {exc}")

        record["target"] = plan.target
        state.history = [h for h in state.history if now() - h["ts"] < GLOBAL_WINDOW]
        if limited := rate_limit(state.history, plan.target, plan.node_action):
            return trip(limited)

        # Record the attempt before acting: if the state can't be written,
        # nothing happens.
        state.history.append(
            {
                "ts": now(),
                "action": action,
                "target": plan.target,
                "node_action": plan.node_action,
                "mode": record["mode"],
            }
        )
        try:
            store.save(state)
        except Exception as exc:  # noqa: BLE001
            return finish(policy_reason=f"state not writable: {exc}")

        if record["mode"] == "shadow":
            return finish(policy="allow", policy_reason="shadow: not executed")

        try:
            await plan.execute(cluster)
            verified, evidence = await plan.verify(cluster)
        except Exception as exc:  # noqa: BLE001
            verified, evidence = False, f"error: {exc}"
        record.update(policy="allow", executed=True)
        record["verification"] = {"verified": verified, "evidence": evidence}

        state.failed_verifications = 0 if verified else state.failed_verifications + 1
        if state.failed_verifications >= MAX_FAILED_VERIFICATIONS:
            state.open(f"{state.failed_verifications} failed verifications in a row")
        try:
            store.save(state)
        except Exception as exc:  # noqa: BLE001
            record["state_error"] = str(exc)
        return finish(breaker=state.breaker, breaker_reason=state.breaker_reason)


# --------------------------------------------------------------------------- tools

mcp = FastMCP(
    "lab-remediate",
    host="0.0.0.0",
    port=8000,
    streamable_http_path="/mcp",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "lab-remediate.sre.svc:8000",
            "lab-remediate.sre.svc.cluster.local:8000",
        ],
    ),
)


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_pod(namespace: str, pod: str, reason: str) -> dict[str, Any]:
    """Delete one pod so its ReplicaSet or StatefulSet recreates it.

    Unattended, inside ADR-0040's policy: allow-listed namespaces only,
    rate-limited, refused while the breaker is open. Returns the policy
    decision and, when executed, whether a Ready replacement appeared.
    """
    args = {"namespace": namespace, "pod": pod}
    return await run("delete_pod", args, reason, lambda c: plan_delete_pod(c, namespace, pod))


@mcp.tool(annotations=DESTRUCTIVE)
async def restart_workload(namespace: str, deployment: str, reason: str) -> dict[str, Any]:
    """Restart a Deployment by deleting its pods one at a time, waiting for each.

    Changes no pod template, so Argo CD sees no drift.
    """
    args = {"namespace": namespace, "deployment": deployment}
    return await run(
        "restart_workload",
        args,
        reason,
        lambda c: plan_restart_workload(c, namespace, deployment),
    )


@mcp.tool(annotations=DESTRUCTIVE)
async def sync_app(app: str, reason: str) -> dict[str, Any]:
    """Ask Argo CD to sync an OutOfSync, allow-listed Application back to Git."""
    return await run("sync_app", {"app": app}, reason, lambda c: plan_sync_app(c, app))


@mcp.tool(annotations=DESTRUCTIVE)
async def cordon_node(node: str, reason: str) -> dict[str, Any]:
    """Mark a node unschedulable (no drain, no eviction). Never k3s-03; one node at a time."""
    return await run("cordon_node", {"node": node}, reason, lambda c: plan_cordon(c, node, True))


@mcp.tool(annotations=DESTRUCTIVE)
async def uncordon_node(node: str, reason: str) -> dict[str, Any]:
    """Make a cordoned node schedulable again. Never k3s-03."""
    return await run("uncordon_node", {"node": node}, reason, lambda c: plan_cordon(c, node, False))


@mcp.tool(annotations=READ_ONLY)
async def breaker_status() -> dict[str, Any]:
    """The mode, the breaker state and the actions of the last hour. Changes nothing."""
    state = get_store().load()
    record = {
        "mode": mode(),
        "breaker": state.breaker if state else "open",
        "breaker_reason": state.breaker_reason if state else "no-state",
        "failed_verifications": state.failed_verifications if state else 0,
        "recent": [h for h in (state.history if state else []) if now() - h["ts"] < GLOBAL_WINDOW],
    }
    log_call({"action": "breaker_status", **{k: record[k] for k in ("mode", "breaker")}})
    return record


# --------------------------------------------------------------------------- http


def _authorized(request: Request) -> bool:
    if not TOKEN:
        return False
    auth = request.headers.get("authorization", "")
    return secrets.compare_digest(auth, f"Bearer {TOKEN}")


class BearerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Any) -> Any:
        if request.url.path == "/healthz":
            return await call_next(request)
        if not _authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:  # noqa: ARG001
    return JSONResponse({"status": "ok"})


app = mcp.streamable_http_app()
app.add_middleware(BearerAuthMiddleware)


def startup_line(store: Store) -> dict[str, Any]:
    state = store.load()
    record = {
        "event": "startup",
        "mode": mode(),
        "breaker": state.breaker if state else "open",
        "breaker_reason": state.breaker_reason if state else "no-state",
        "allowed_namespaces": sorted(allowed_namespaces()),
        "allowed_apps": sorted(allowed_apps()),
        "protected_nodes": sorted(protected_nodes()),
        "breaker_max_namespaces": max_namespaces_in_trouble(),
    }
    log_call(record)
    return record


if __name__ == "__main__":
    import uvicorn

    configure_logging()
    if not TOKEN:
        sys.exit("LAB_REMEDIATE_TOKEN is not set")
    startup_line(get_store())
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")
