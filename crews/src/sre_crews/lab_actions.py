"""The lab-actions MCP server: write actions behind an approval gate.

Separate from the read-only crews server. ``restart_workload`` deletes a
Deployment's pods one at a time so the Deployment recreates them (a
``kubectl rollout restart`` would edit the pod template, which Argo CD's
self-heal reverts). It is destructive, so Hermes marks the server untrusted
and every call waits for an explicit approval; alert-driven (unattended)
sessions deny it (ADR-0029).

Refusals happen before any API call: a namespace outside ``ALLOWED_NAMESPACES``
or a deployment named in ``DENIED_WORKLOADS`` is turned down server-side.

``reset_breaker`` closes lab-remediate's circuit breaker (ADR-0040). Only a
human closes it, so it lives here, behind the same approval; nothing in this
server can open it or change anything else in the state.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from typing import Any

from kubernetes import client as k8s
from kubernetes import config as k8s_config
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from sre_crews import lab_remediate

logger = logging.getLogger("lab-actions")

TOKEN = os.environ["LAB_ACTIONS_TOKEN"]

DESTRUCTIVE = ToolAnnotations(destructiveHint=True)

REPLACEMENT_TIMEOUT = 120  # seconds

mcp = FastMCP(
    "lab-actions",
    host="0.0.0.0",
    port=8000,
    streamable_http_path="/mcp",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "lab-actions.sre.svc:8000",
            "lab-actions.sre.svc.cluster.local:8000",
        ],
    ),
)


def allowed_namespaces() -> set[str]:
    raw = os.environ.get("ALLOWED_NAMESPACES", "")
    return {n.strip() for n in raw.split(",") if n.strip()}


def denied_workloads() -> set[tuple[str, str]]:
    raw = os.environ.get("DENIED_WORKLOADS", "")
    out: set[tuple[str, str]] = set()
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        namespace, sep, name = entry.partition("/")
        if sep and namespace and name:
            out.add((namespace, name))
    return out


def validate_restart(
    namespace: str,
    deployment: str,
    allowed: set[str],
    denied: set[tuple[str, str]],
) -> str | None:
    """Return the reason the restart is refused, or ``None`` if it may proceed."""
    if namespace not in allowed:
        return f"namespace '{namespace}' is not allowed"
    if (namespace, deployment) in denied:
        return f"deployment '{namespace}/{deployment}' is denied"
    return None


def _pod_is_ready(pod: Any) -> bool:
    status = pod.status
    if status is None or status.phase != "Running":
        return False
    for condition in status.conditions or []:
        if condition.type == "Ready" and condition.status == "True":
            return True
    return False


async def _wait_for_replacement(
    core: Any,
    namespace: str,
    label_selector: str,
    deleted_name: str,
    timeout: int = REPLACEMENT_TIMEOUT,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pods = core.list_namespaced_pod(
            namespace=namespace, label_selector=label_selector
        ).items
        for pod in pods:
            if pod.metadata.name != deleted_name and _pod_is_ready(pod):
                return
        await asyncio.sleep(2)
    raise TimeoutError(f"no Ready replacement pod for {deleted_name} within {timeout}s")


async def _do_restart(namespace: str, deployment: str) -> str:
    k8s_config.load_incluster_config()
    apps = k8s.AppsV1Api()
    core = k8s.CoreV1Api()

    dep = apps.read_namespaced_deployment(name=deployment, namespace=namespace)
    selector = (dep.spec.selector.match_labels) or {}
    label_selector = ",".join(f"{k}={v}" for k, v in sorted(selector.items()))
    pods = core.list_namespaced_pod(
        namespace=namespace, label_selector=label_selector
    ).items

    restarted = 0
    for pod in pods:
        core.delete_namespaced_pod(name=pod.metadata.name, namespace=namespace)
        await _wait_for_replacement(core, namespace, label_selector, pod.metadata.name)
        restarted += 1
    return f"restarted {restarted} pod(s) of {namespace}/{deployment}"


@mcp.tool(annotations=DESTRUCTIVE)
async def restart_workload(namespace: str, deployment: str, reason: str) -> str:
    """Restart a Deployment by deleting its pods one at a time.

    The Deployment recreates each pod. Only namespaces in ALLOWED_NAMESPACES are
    accepted, and DENIED_WORKLOADS is refused outright. Every call is logged.
    """
    logger.info(
        "restart requested namespace=%s deployment=%s reason=%s",
        namespace,
        deployment,
        reason,
    )
    refused = validate_restart(
        namespace, deployment, allowed_namespaces(), denied_workloads()
    )
    if refused:
        logger.info("restart refused namespace=%s deployment=%s", namespace, deployment)
        return refused
    try:
        result = await _do_restart(namespace, deployment)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "restart error namespace=%s deployment=%s error=%s",
            namespace,
            deployment,
            exc,
        )
        return f"error: {exc}"
    logger.info("restart done namespace=%s deployment=%s", namespace, deployment)
    return result


def get_store() -> lab_remediate.Store:
    """lab-remediate's state store (its ConfigMap in ``sre``); patched in tests."""
    return lab_remediate.K8sStore()


def close_breaker(store: lab_remediate.Store, reason: str) -> dict[str, Any]:
    """Close the breaker, keeping the action history so the rate limits still count.

    No state, or state that can't be parsed, starts a fresh closed state. The
    write carries the ConfigMap's resourceVersion, so a concurrent change by
    lab-remediate fails (409) instead of being overwritten; the error is raised.
    """
    reason = reason.strip()
    if not reason:
        raise ValueError("a reason is required")
    previous = store.load()
    state = lab_remediate.State(
        breaker="closed",
        breaker_reason=f"reset by human: {reason}",
        breaker_since=lab_remediate.now(),
        failed_verifications=0,
        history=previous.history if previous else [],
    )
    store.save(state)
    return {
        "breaker": "closed",
        "previous_breaker": previous.breaker if previous else "open",
        "previous_reason": previous.breaker_reason if previous else "no-state",
        "history_kept": len(state.history),
    }


@mcp.tool(annotations=DESTRUCTIVE)
async def reset_breaker(reason: str) -> str:
    """Close lab-remediate's circuit breaker after a human has looked at why it opened.

    Only offer this when the human asks for it. The action history is kept, so
    the rate limits still apply. It can't open the breaker or change the mode.
    """
    try:
        result = close_breaker(get_store(), reason)
    except Exception as exc:  # noqa: BLE001
        logger.error(json.dumps({"event": "reset_breaker", "result": "error", "error": str(exc)}))
        return f"error: {exc}"
    logger.info(json.dumps({"event": "reset_breaker", "reason": reason, **result}, sort_keys=True))
    return json.dumps(result, sort_keys=True)


def _authorized(request: Request) -> bool:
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


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")
