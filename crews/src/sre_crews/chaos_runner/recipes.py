"""Fault injectors. Each returns an Injection whose cleanup puts things back.

Option B of the design page: drift by patch (F2, F4) and podinfo's own
readiness switch (F8) leave nothing the agents can read that names the fault.
F3, F5 and F6 need Chaos Mesh objects, which do leave events; the scorer's
option C covers those. ``pod-failure`` is never used (it swaps in the pause
image, which the agents can see).

Every write re-checks the namespace (and, for pod-level writes, the node)
first, so a bad catalog entry or config can't steer a write out of the lab.
"""

from __future__ import annotations

import copy
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .config import RunnerConfig

logger = logging.getLogger("chaos-runner.recipes")

CRASH_FLAG = "--not-a-real-flag"
MISSING_TAG = "0.0.0-missing"
READINESS_DISABLE = "/readyz/disable"
READINESS_ENABLE = "/readyz/enable"
CHAOS_KINDS = {"PodChaos", "StressChaos", "NetworkChaos"}


async def _noop() -> None:
    return None


@dataclass
class Injection:
    fault_id: str
    namespaces: list[str]
    cleanup: Callable[[], Awaitable[None]] = _noop
    ground_truth: dict[str, Any] = field(default_factory=dict)


def _container(deployment: dict[str, Any]) -> dict[str, Any]:
    containers = deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers")
    if not containers:
        raise ValueError("deployment has no containers")
    return containers[0]


def _container_patch(name: str, **changes: Any) -> dict[str, Any]:
    # Strategic merge: containers merge by name, so only these keys change.
    # A None value deletes the key (used to remove args F2 added when there's no command).
    return {"spec": {"template": {"spec": {"containers": [{"name": name, **changes}]}}}}


def image_without_tag(image: str) -> str:
    """Repository part of ``repo[:tag][@digest]`` (a ':' in a registry port is kept)."""
    repo = image.split("@", 1)[0]
    last = repo.rsplit("/", 1)[-1]
    if ":" in last:
        repo = repo[: len(repo) - len(last)] + last.split(":", 1)[0]
    return repo


async def inject_drift_args(fault: dict, ns: str, cfg: RunnerConfig, ports: Any) -> Injection:
    """F2: an unknown flag makes podinfo exit at start (crash loop).

    The flag goes on the field Git sets (``command`` in the lab), so Argo CD
    shows the drift as OutOfSync and a sync restores it. A field Git leaves
    unset (``args`` there) is ignored by Argo CD's diff and survives a sync
    (cycle 1, slot 1: the app stayed Synced). ``args`` is used only when the
    container has no ``command``.
    """
    cfg.check_namespace(ns)
    name = cfg.target_deployment
    container = _container(await ports.cluster.get_deployment(ns, name))
    cname = container["name"]
    key = "command" if container.get("command") else "args"
    original = container.get(key)
    new_value = [*(original or []), CRASH_FLAG]
    cfg.check_namespace(ns)
    await ports.cluster.patch_deployment(ns, name, _container_patch(cname, **{key: new_value}))

    async def cleanup() -> None:
        cfg.check_namespace(ns)
        await ports.cluster.patch_deployment(ns, name, _container_patch(cname, **{key: original}))

    return Injection(
        fault["id"],
        [ns],
        cleanup,
        {"fault_id": fault["id"], "namespace": ns, "deployment": name, "change": key},
    )


async def inject_drift_image(fault: dict, ns: str, cfg: RunnerConfig, ports: Any) -> Injection:
    """F4: a tag that doesn't exist (ImagePullBackOff). No word in it hints at the fault."""
    cfg.check_namespace(ns)
    name = cfg.target_deployment
    container = _container(await ports.cluster.get_deployment(ns, name))
    cname = container["name"]
    original_image = container["image"]
    bad_image = f"{image_without_tag(original_image)}:{MISSING_TAG}"
    await ports.cluster.patch_deployment(ns, name, _container_patch(cname, image=bad_image))

    async def cleanup() -> None:
        cfg.check_namespace(ns)
        await ports.cluster.patch_deployment(
            ns, name, _container_patch(cname, image=original_image)
        )

    return Injection(
        fault["id"],
        [ns],
        cleanup,
        {"fault_id": fault["id"], "namespace": ns, "deployment": name, "change": "image"},
    )


async def inject_readiness_off(fault: dict, ns: str, cfg: RunnerConfig, ports: Any) -> Injection:
    """F8: podinfo's own /readyz/disable on one pod; the pod runs but never turns Ready."""
    cfg.check_namespace(ns)
    pods = await ports.cluster.list_pods(ns, cfg.target_selector)
    candidates = sorted(
        (p for p in pods if p.ready and p.ip and p.node not in cfg.protected_nodes),
        key=lambda p: p.name,
    )
    if not candidates:
        raise ValueError(f"no Ready target pod off protected nodes in {ns}")
    pod = candidates[0]
    status = await ports.pod_http.post(pod.ip, cfg.podinfo_port, READINESS_DISABLE)
    if not 200 <= status < 300:
        raise RuntimeError(f"readiness disable on {ns}/{pod.name} returned {status}")

    async def cleanup() -> None:
        current = await ports.cluster.list_pods(ns, cfg.target_selector)
        same = [p for p in current if p.name == pod.name]
        if not same:
            return  # the agent deleted it; its replacement starts Ready
        status = await ports.pod_http.post(same[0].ip, cfg.podinfo_port, READINESS_ENABLE)
        if not 200 <= status < 300:
            raise RuntimeError(f"readiness enable on {ns}/{pod.name} returned {status}")

    return Injection(
        fault["id"],
        [ns],
        cleanup,
        {"fault_id": fault["id"], "namespace": ns, "pod": pod.name, "change": "readiness"},
    )


def chaos_spec(fault: dict, ns: str) -> tuple[str, dict[str, Any]]:
    """Chaos Mesh kind and spec from a catalog entry, selector scoped to ``ns``."""
    inject = copy.deepcopy(fault["inject"])
    kind = inject.pop("kind")
    if kind not in CHAOS_KINDS:
        raise ValueError(f"{fault['id']}: {kind} is not a Chaos Mesh kind")
    if inject.get("action") == "pod-failure":
        raise ValueError(f"{fault['id']}: pod-failure leaves the pause image; not allowed")
    if "schedule" in inject:
        raise ValueError(f"{fault['id']}: scheduled faults need a Schedule object (not in v1)")
    target = fault.get("target") or {}
    spec: dict[str, Any] = {
        "mode": inject.pop("mode", "all"),
        "selector": {"namespaces": [ns], "labelSelectors": dict(target.get("selector") or {})},
    }
    for key in ("action", "duration", "containerNames", "stressors", "direction"):
        if key in inject:
            spec[key] = inject.pop(key)
    if "latency" in inject:
        spec["delay"] = {"latency": inject.pop("latency")}
    if kind == "NetworkChaos" and "peer" in fault:
        peer = fault["peer"]
        if peer.get("namespace", ns) != ns:
            raise ValueError(f"{fault['id']}: peer outside the fault's namespace")
        spec["target"] = {
            "mode": "all",
            "selector": {"namespaces": [ns], "labelSelectors": dict(peer.get("selector") or {})},
        }
    inject.pop("recipe", None)
    if inject:
        raise ValueError(f"{fault['id']}: unhandled inject keys {sorted(inject)}")
    return kind, spec


async def inject_chaos_object(fault: dict, ns: str, cfg: RunnerConfig, ports: Any) -> Injection:
    """F3, F5, F6 (and F1 without a schedule): one Chaos Mesh object with a neutral name."""
    cfg.check_namespace(ns)
    kind, spec = chaos_spec(fault, ns)
    name = "w-" + secrets.token_hex(3)
    # The object sits in the runner's own namespace; its selector targets ``ns``.
    home = cfg.chaos_object_namespace
    await ports.chaos_objects.create(kind, home, name, spec)

    async def cleanup() -> None:
        await ports.chaos_objects.delete(kind, home, name)

    return Injection(
        fault["id"],
        [ns],
        cleanup,
        {"fault_id": fault["id"], "namespace": ns, "kind": kind, "name": name},
    )


INJECTORS = {
    "F2": inject_drift_args,
    "F4": inject_drift_image,
    "F8": inject_readiness_off,
}


async def inject_single(fault: dict, ns: str, cfg: RunnerConfig, ports: Any) -> Injection:
    injector = INJECTORS.get(fault["id"])
    if injector is None:
        if fault.get("inject", {}).get("kind") in CHAOS_KINDS:
            injector = inject_chaos_object
        else:
            raise ValueError(f"no injector for {fault['id']}")
    return await injector(fault, ns, cfg, ports)


async def cleanup_all(injections: list[Injection]) -> None:
    """Undo in reverse order; one failure doesn't skip the rest."""
    errors: list[str] = []
    for inj in reversed(injections):
        try:
            await inj.cleanup()
        except Exception as exc:  # noqa: BLE001 - collected and re-raised below
            # No fault id in the pod log (Loki); the error goes to the private run file.
            logger.error("cleanup of an injection failed: %s", type(exc).__name__)
            errors.append(f"{inj.fault_id}: {exc}")
    if errors:
        raise RuntimeError("cleanup failed: " + "; ".join(errors))


def fault_parts(
    fault_id: str, catalog: dict[str, Any], cfg: RunnerConfig
) -> list[tuple[dict, str]]:
    """(catalog entry, namespace) per part: one for a single fault, several for a composite."""
    by_id = {f["id"]: f for f in catalog.get("faults", [])}
    if fault_id in cfg.composites:
        parts = [(p["fault"], p["namespace"]) for p in cfg.composites[fault_id]]
    elif fault_id in by_id and "compose" not in by_id[fault_id]:
        parts = [(fault_id, (by_id[fault_id].get("target") or {}).get("namespace", ""))]
    else:
        raise ValueError(f"unknown fault {fault_id}, or a composite with no config")
    out = []
    for fid, ns in parts:
        if fid not in by_id:
            raise ValueError(f"unknown fault {fid} in {fault_id}")
        cfg.check_faults([fid])
        cfg.check_namespace(ns)
        out.append((by_id[fid], ns))
    return out


async def inject_fault(
    fault_id: str, catalog: dict[str, Any], cfg: RunnerConfig, ports: Any
) -> Injection:
    """Inject a fault or a composite. If a later part fails, earlier parts are undone."""
    parts = fault_parts(fault_id, catalog, cfg)
    done: list[Injection] = []
    try:
        for fault, ns in parts:
            done.append(await inject_single(fault, ns, cfg, ports))
    except BaseException:
        await cleanup_all(done)
        raise

    async def cleanup() -> None:
        await cleanup_all(done)

    return Injection(
        fault_id,
        sorted({ns for inj in done for ns in inj.namespaces}),
        cleanup,
        {"fault_id": fault_id, "parts": [inj.ground_truth for inj in done]},
    )
