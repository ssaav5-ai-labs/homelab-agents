"""The ``inventory_lab`` tool: inventory the cluster and rank the chaos catalog's faults.

Deterministic, read-only, no LLM call. Fetches Kubernetes resources and Grafana
Prometheus data through the loopback MCP sidecars, builds one inventory row per
workload (Deployment, StatefulSet, DaemonSet), then ranks every chaos fault
against the inventoried targets.

-----------
Scoring rules (deterministic, documented here)
-----------

Each fault is scored likelihood x impact, each 1..5, with a ``reasons`` list
that cites the concrete findings.

**Likelihood** (starts at 2):
- +2 if replicas == 1
- +1 if no readiness probe
- +1 if memory limit/peak ratio >= 0.8 (+2 instead for a memory fault: one whose
  ``inject.stressors`` has a ``memory`` entry)
- +1 if restarts_7d >= 3
- +1 if node spread == 1 with replicas > 1
Cap 5.

**Impact** (starts at 2):
- +2 if replicas == 1 (no failover)
- +1 if no PDB (pdb false; unknown adds nothing)
- +1 if the fault's expected_signal includes a ChaosLab burn alert (SLO-bearing)
Cap 5.

**Exclusions** (applied before scoring):
- Drop any target whose namespace is in ``exclusions.namespaces`` unless an
  ``exceptions`` entry has the same fault id, namespace and selector.
- Exclude a workload if ALL its pods are on nodes in ``exclusions.nodes``.
  If some pods are on excluded nodes, add ``excluded_nodes_present: true``.

Each +n adds a reason string like ``"single replica (replicas=1)"``,
``"memory limit at 92% of 7-day peak (256Mi limit, 236Mi peak)"``, or
``"5 restarts in 7 days"``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import yaml

from .capacity import (
    GRAFANA_MCP_URL,
    K8S_MCP_URL,
    MIB,
    PEAK_QUERY,
    PROMETHEUS_DATASOURCE_UID,
    _as_items,
    _prometheus_series,
    parse_memory_quantity,
    parse_peaks,
    parse_replicasets,
)
from .mcp_client import McpResult, call_tool

logger = logging.getLogger("sre-crews.inventory")

RESTART_QUERY = (
    "sum by (namespace, pod) (increase(kube_pod_container_status_restarts_total"
    '{cluster="homelab"}[7d]))'
)

MAX_OUTPUT_CHARS = 6000


class InventoryUnavailable(Exception):
    """A required fetch failed; the inventory is withheld."""


def _owner_of_workload(pod: dict[str, Any], rs_owner: dict[str, str]) -> tuple[str, str] | None:
    """Return (kind, name) of the top-level workload owning this pod, or None."""
    refs = (pod.get("metadata") or {}).get("ownerReferences") or []
    if not refs:
        return None
    ref = refs[0]
    kind = ref.get("kind", "")
    name = ref.get("name", "?")
    if kind == "ReplicaSet":
        return ("Deployment", rs_owner.get(name, name))
    if kind in ("StatefulSet", "DaemonSet"):
        return (kind, name)
    if kind == "Deployment":
        return (kind, name)
    return None


@dataclass
class WorkloadInventoryRow:
    namespace: str
    name: str
    kind: str
    replicas: int
    ready_replicas: int
    has_readiness_probe: bool
    has_liveness_probe: bool
    pdb: bool | None
    memory_peak_limit_ratio: float | None
    memory_peak_bytes: int
    memory_limit_bytes: int
    restarts_7d: int | None
    node_spread: int
    node_names: list[str]
    pod_template_labels: dict[str, str]
    excluded_nodes_present: bool = False


@dataclass
class FaultRankingEntry:
    fault_id: str
    fault_name: str
    namespace: str
    workload: str
    likelihood: int
    impact: int
    score: int
    reasons: list[str]
    expected_action: str


def _parse_deployment(item: dict[str, Any]) -> WorkloadInventoryRow | None:
    if not isinstance(item, dict):
        return None
    metadata = item.get("metadata") or {}
    spec = item.get("spec") or {}
    status = item.get("status") or {}
    namespace = metadata.get("namespace", "")
    name = metadata.get("name", "")
    if not namespace or not name:
        return None
    replicas = spec.get("replicas", 0) or 0
    ready = status.get("readyReplicas", 0) or 0
    template = spec.get("template") or {}
    tm = template.get("metadata") or {}
    labels = dict(tm.get("labels") or {})
    containers = (template.get("spec") or {}).get("containers") or []
    has_readiness = _all_containers_have_probe(containers, "readinessProbe")
    has_liveness = _all_containers_have_probe(containers, "livenessProbe")
    return WorkloadInventoryRow(
        namespace=namespace,
        name=name,
        kind="Deployment",
        replicas=int(replicas),
        ready_replicas=int(ready),
        has_readiness_probe=has_readiness,
        has_liveness_probe=has_liveness,
        pdb=None,
        memory_peak_limit_ratio=None,
        memory_peak_bytes=0,
        memory_limit_bytes=0,
        restarts_7d=None,
        node_spread=0,
        node_names=[],
        pod_template_labels=labels,
    )


def _parse_statefulset(item: dict[str, Any]) -> WorkloadInventoryRow | None:
    if not isinstance(item, dict):
        return None
    metadata = item.get("metadata") or {}
    spec = item.get("spec") or {}
    status = item.get("status") or {}
    namespace = metadata.get("namespace", "")
    name = metadata.get("name", "")
    if not namespace or not name:
        return None
    replicas = spec.get("replicas", 0) or 0
    ready = status.get("readyReplicas", 0) or 0
    template = spec.get("template") or {}
    tm = template.get("metadata") or {}
    labels = dict(tm.get("labels") or {})
    containers = (template.get("spec") or {}).get("containers") or []
    has_readiness = _all_containers_have_probe(containers, "readinessProbe")
    has_liveness = _all_containers_have_probe(containers, "livenessProbe")
    return WorkloadInventoryRow(
        namespace=namespace,
        name=name,
        kind="StatefulSet",
        replicas=int(replicas),
        ready_replicas=int(ready),
        has_readiness_probe=has_readiness,
        has_liveness_probe=has_liveness,
        pdb=None,
        memory_peak_limit_ratio=None,
        memory_peak_bytes=0,
        memory_limit_bytes=0,
        restarts_7d=None,
        node_spread=0,
        node_names=[],
        pod_template_labels=labels,
    )


def _parse_daemonset(item: dict[str, Any]) -> WorkloadInventoryRow | None:
    if not isinstance(item, dict):
        return None
    metadata = item.get("metadata") or {}
    spec = item.get("spec") or {}
    status = item.get("status") or {}
    namespace = metadata.get("namespace", "")
    name = metadata.get("name", "")
    if not namespace or not name:
        return None
    replicas = status.get("desiredNumberScheduled", 0) or 0
    ready = status.get("numberReady", 0) or 0
    template = spec.get("template") or {}
    tm = template.get("metadata") or {}
    labels = dict(tm.get("labels") or {})
    containers = (template.get("spec") or {}).get("containers") or []
    has_readiness = _all_containers_have_probe(containers, "readinessProbe")
    has_liveness = _all_containers_have_probe(containers, "livenessProbe")
    return WorkloadInventoryRow(
        namespace=namespace,
        name=name,
        kind="DaemonSet",
        replicas=int(replicas),
        ready_replicas=int(ready),
        has_readiness_probe=has_readiness,
        has_liveness_probe=has_liveness,
        pdb=None,
        memory_peak_limit_ratio=None,
        memory_peak_bytes=0,
        memory_limit_bytes=0,
        restarts_7d=None,
        node_spread=0,
        node_names=[],
        pod_template_labels=labels,
    )


def _all_containers_have_probe(containers: list[Any], probe_name: str) -> bool:
    if not containers:
        return False
    for c in containers:
        if not isinstance(c, dict):
            return False
        if not c.get(probe_name):
            return False
    return True


def _match_pdb_selector(pdb_selector: dict[str, str], pod_labels: dict[str, str]) -> bool:
    if not pdb_selector:
        return False
    for k, v in pdb_selector.items():
        if pod_labels.get(k) != v:
            return False
    return True


def _parse_pdbs(structured: Any) -> list[dict[str, str]]:
    """Extract PDB matchLabels selectors from a resources_list result."""
    out: list[dict[str, str]] = []
    for pdb_item in _as_items(structured):
        if not isinstance(pdb_item, dict):
            continue
        spec = pdb_item.get("spec") or {}
        selector = spec.get("selector") or {}
        match_labels = selector.get("matchLabels") or {}
        if match_labels:
            out.append(dict(match_labels))
    return out


def _parse_restarts(
    result: McpResult, pod_to_workload: dict[tuple[str, str], tuple[str, str]]
) -> dict[tuple[str, str], int]:
    """Parse restart query results and aggregate per workload (namespace, name)."""
    restarts: dict[tuple[str, str], int] = {}
    for series in _prometheus_series(result):
        metric = series.get("metric") or {}
        ns = str(metric.get("namespace", ""))
        pod_name = str(metric.get("pod", ""))
        key = pod_to_workload.get((ns, pod_name))
        if key is None:
            continue
        value = series.get("value")
        if isinstance(value, list | tuple) and len(value) >= 2:
            try:
                r = int(float(value[1]))
            except (TypeError, ValueError):
                continue
            if r > 0:
                restarts[key] = restarts.get(key, 0) + r
    return restarts


def _load_catalog() -> dict[str, Any]:
    try:
        from importlib.resources import files as _files

        text = _files("sre_crews.data").joinpath("chaos-catalog.yaml").read_text()
        return yaml.safe_load(text)
    except Exception:
        catalog_path = __file__.rsplit("/", 2)[0] + "/data/chaos-catalog.yaml"
        with open(catalog_path) as fh:
            return yaml.safe_load(fh)


def _labels_match(target_selector: dict[str, str], workload_labels: dict[str, str]) -> bool:
    if not target_selector:
        return False
    for k, v in target_selector.items():
        if workload_labels.get(k) != v:
            return False
    return True


def _is_burn_alert(expected_signal: Any) -> bool:
    if isinstance(expected_signal, list):
        return any("Burn" in str(s) for s in expected_signal)
    return "Burn" in str(expected_signal)


def _is_memory_fault(fault: dict[str, Any]) -> bool:
    stressors = (fault.get("inject") or {}).get("stressors") or {}
    return isinstance(stressors, dict) and "memory" in stressors


def _fmt_bytes(b: int) -> str:
    if b >= 1024 * MIB:
        return f"{b // (1024 * MIB)}Gi"
    return f"{b // MIB}Mi"


def _score_fault(
    fault: dict[str, Any],
    workload: WorkloadInventoryRow,
) -> FaultRankingEntry:
    fault_id = fault.get("id", "?")
    fault_name = fault.get("name", "?")
    exp_action = fault.get("expected_action", "none") or "none"
    expected_signal = fault.get("expected_signal", [])
    is_memory_fault = _is_memory_fault(fault)

    reasons: list[str] = []
    likelihood = 2
    impact = 2

    if workload.replicas == 1:
        likelihood += 2
        reasons.append(f"single replica (replicas={workload.replicas})")
        impact += 2
        reasons.append("single replica (no failover)")

    if not workload.has_readiness_probe:
        likelihood += 1
        reasons.append("no readiness probe")

    if workload.memory_peak_limit_ratio is not None:
        ratio = workload.memory_peak_limit_ratio
        if ratio >= 0.8:
            limit_str = _fmt_bytes(workload.memory_limit_bytes)
            peak_str = _fmt_bytes(workload.memory_peak_bytes)
            pct = int(ratio * 100)
            reason = f"memory limit at {pct}% of 7-day peak ({limit_str} limit, {peak_str} peak)"
            likelihood += 2 if is_memory_fault else 1
            reasons.append(reason)

    if workload.restarts_7d is not None and workload.restarts_7d >= 3:
        likelihood += 1
        reasons.append(f"{workload.restarts_7d} restarts in 7 days")

    if workload.node_spread == 1 and workload.replicas > 1:
        likelihood += 1
        reasons.append(
            f"all {workload.replicas} replicas on one node "
            f"({workload.node_names[0] if workload.node_names else 'unknown'})"
        )

    if workload.pdb is False:
        impact += 1
        reasons.append("no PDB")

    if _is_burn_alert(expected_signal):
        impact += 1
        reasons.append("SLO-bearing (ChaosLab burn alert)")

    likelihood = min(likelihood, 5)
    impact = min(impact, 5)

    return FaultRankingEntry(
        fault_id=fault_id,
        fault_name=fault_name,
        namespace=workload.namespace,
        workload=workload.name,
        likelihood=likelihood,
        impact=impact,
        score=likelihood * impact,
        reasons=reasons,
        expected_action=exp_action,
    )


async def _fetch_k8s_resource(api_version: str, kind: str) -> McpResult:
    return await call_tool(
        K8S_MCP_URL,
        "resources_list",
        {"apiVersion": api_version, "kind": kind},
    )


async def _fetch_restarts(
    pod_to_wl: dict[tuple[str, str], tuple[str, str]],
) -> dict[tuple[str, str], int] | None:
    """Restarts per workload, or None if the query failed (an empty dict means none)."""
    try:
        result = await call_tool(
            GRAFANA_MCP_URL,
            "query_prometheus",
            {
                "datasourceUid": PROMETHEUS_DATASOURCE_UID,
                "expr": RESTART_QUERY,
                "queryType": "instant",
                "endTime": "now",
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("restarts query failed: %s", exc)
        return None
    return _parse_restarts(result, pod_to_wl)


async def _fetch_peaks() -> dict[tuple[str, str, str], int]:
    try:
        result = await call_tool(
            GRAFANA_MCP_URL,
            "query_prometheus",
            {
                "datasourceUid": PROMETHEUS_DATASOURCE_UID,
                "expr": PEAK_QUERY,
                "queryType": "instant",
                "endTime": "now",
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("peaks query failed: %s", exc)
        return {}
    return parse_peaks(result)


def _build_rows(
    workloads: list[WorkloadInventoryRow],
    pdbs: list[dict[str, str]],
    pdb_ok: bool,
    peaks: dict[tuple[str, str, str], int],
    restarts: dict[tuple[str, str], int] | None,
    nodes_per_workload: dict[tuple[str, str], set[str]],
    container_limits: dict[tuple[str, str], dict[str, int]],
    excluded_nodes: list[str],
) -> list[WorkloadInventoryRow]:
    for row in workloads:
        key = (row.namespace, row.name)

        if not pdb_ok:
            row.pdb = None
        else:
            row.pdb = any(_match_pdb_selector(ml, row.pod_template_labels) for ml in pdbs)

        limits_for_wl = container_limits.get(key, {})
        max_ratio = None
        best_limit = 0
        best_peak = 0
        for cname, limit in limits_for_wl.items():
            wl_key = (row.namespace, row.name, cname)
            peak = peaks.get(wl_key)
            if peak is not None and peak > 0 and limit > 0:
                ratio = peak / limit
                if max_ratio is None or ratio > max_ratio:
                    max_ratio = ratio
                    best_limit = limit
                    best_peak = peak
        row.memory_peak_limit_ratio = max_ratio
        row.memory_limit_bytes = best_limit
        row.memory_peak_bytes = best_peak

        row.restarts_7d = None if restarts is None else restarts.get(key, 0)

        nodes = nodes_per_workload.get(key, set())
        row.node_spread = len(nodes)
        row.node_names = sorted(nodes)

        if excluded_nodes and nodes:
            all_excluded = all(n in excluded_nodes for n in nodes)
            if not all_excluded and any(n in excluded_nodes for n in nodes):
                row.excluded_nodes_present = True

    return workloads


def _map_pods_to_workloads(
    pods: list[Any], rs_owner: dict[str, str]
) -> tuple[
    dict[tuple[str, str], tuple[str, str]],
    dict[tuple[str, str], set[str]],
    dict[tuple[str, str], dict[str, int]],
]:
    pod_to_wl: dict[tuple[str, str], tuple[str, str]] = {}
    nodes_per_wl: dict[tuple[str, str], set[str]] = {}
    limits_per_wl: dict[tuple[str, str], dict[str, int]] = {}

    for pod in _as_items(pods):
        if not isinstance(pod, dict):
            continue
        metadata = pod.get("metadata") or {}
        spec = pod.get("spec") or {}
        ns = metadata.get("namespace", "")
        pod_name = metadata.get("name", "")
        node = spec.get("nodeName", "")

        owner = _owner_of_workload(pod, rs_owner)
        if owner is None:
            continue
        wl_key = (ns, owner[1])
        pod_to_wl[(ns, pod_name)] = wl_key

        if node:
            nodes_per_wl.setdefault(wl_key, set()).add(node)

        for container in spec.get("containers") or []:
            if not isinstance(container, dict):
                continue
            cname = container.get("name", "")
            resources = container.get("resources") or {}
            limits = resources.get("limits") or {}
            mem = parse_memory_quantity(limits.get("memory", ""))
            if mem > 0:
                limits_per_wl.setdefault(wl_key, {})[cname] = mem

    return pod_to_wl, nodes_per_wl, limits_per_wl


def _apply_exclusions(
    fault_targets: list[tuple[dict[str, Any], WorkloadInventoryRow]],
    exclusions: dict[str, Any],
) -> list[tuple[dict[str, Any], WorkloadInventoryRow]]:
    excluded_namespaces: list[str] = exclusions.get("namespaces", []) or []
    excluded_nodes: list[str] = exclusions.get("nodes", []) or []
    exceptions: list[dict[str, Any]] = exclusions.get("exceptions", []) or []

    def _is_exception(fault_id: str, ns: str, selector: dict[str, str]) -> bool:
        for exc in exceptions:
            if exc.get("fault") != fault_id:
                continue
            if exc.get("namespace") != ns:
                continue
            exc_sel = exc.get("selector") or {}
            if dict(exc_sel) == dict(selector):
                return True
        return False

    result: list[tuple[dict[str, Any], WorkloadInventoryRow]] = []
    for fault, wl in fault_targets:
        fault_id = fault.get("id", "")

        if excluded_nodes and wl.node_names:
            if all(n in excluded_nodes for n in wl.node_names):
                continue

        if wl.namespace in excluded_namespaces:
            target = fault.get("target") or {}
            selector = dict(target.get("selector") or {})
            if not _is_exception(fault_id, wl.namespace, selector):
                continue

        result.append((fault, wl))

    return result


async def _fetch_workloads_and_pods() -> tuple[
    list[WorkloadInventoryRow],
    dict[tuple[str, str], tuple[str, str]],
    dict[tuple[str, str], set[str]],
    dict[tuple[str, str], dict[str, int]],
]:
    try:
        deploys_result = await _fetch_k8s_resource("apps/v1", "Deployment")
        sts_result = await _fetch_k8s_resource("apps/v1", "StatefulSet")
        ds_result = await _fetch_k8s_resource("apps/v1", "DaemonSet")
        rs_result = await _fetch_k8s_resource("apps/v1", "ReplicaSet")
        pods_result = await _fetch_k8s_resource("v1", "Pod")
        rs_owner = parse_replicasets(rs_result.structured)
        pod_to_wl, nodes_per_wl, limits_per_wl = _map_pods_to_workloads(
            pods_result.structured, rs_owner
        )

        workloads: list[WorkloadInventoryRow] = []
        for item in _as_items(deploys_result.structured):
            row = _parse_deployment(item)
            if row:
                workloads.append(row)
        for item in _as_items(sts_result.structured):
            row = _parse_statefulset(item)
            if row:
                workloads.append(row)
        for item in _as_items(ds_result.structured):
            row = _parse_daemonset(item)
            if row:
                workloads.append(row)
    except InventoryUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise InventoryUnavailable(f"k8s ({exc})") from exc

    if not workloads:
        raise InventoryUnavailable("k8s (no workloads)")

    return workloads, pod_to_wl, nodes_per_wl, limits_per_wl


async def _fetch_pdbs() -> tuple[list[dict[str, str]], bool]:
    try:
        result = await _fetch_k8s_resource("policy/v1", "PodDisruptionBudget")
        return _parse_pdbs(result.structured), True
    except Exception as exc:  # noqa: BLE001
        logger.warning("PDB fetch failed: %s", exc)
        return [], False


def _rank_faults(
    catalog: dict[str, Any],
    rows: list[WorkloadInventoryRow],
) -> tuple[list[FaultRankingEntry], list[str]]:
    faults = catalog.get("faults") or []
    exclusions = catalog.get("exclusions") or {}

    workloads_by_ns_name = {(r.namespace, r.name): r for r in rows}

    fault_targets: list[tuple[dict[str, Any], WorkloadInventoryRow]] = []
    for fault in faults:
        target = fault.get("target")
        if not target:
            continue
        target_ns = target.get("namespace", "")
        target_sel = target.get("selector") or {}
        for _key, row in workloads_by_ns_name.items():
            if row.namespace != target_ns:
                continue
            if _labels_match(dict(target_sel), row.pod_template_labels):
                fault_targets.append((fault, row))

    filtered = _apply_exclusions(fault_targets, exclusions)

    ranked = []
    for fault, row in filtered:
        entry = _score_fault(fault, row)
        ranked.append(entry)

    ranked.sort(key=lambda e: (-e.score, e.fault_id))

    return ranked, []


def _format_output(
    rows: list[WorkloadInventoryRow],
    ranking: list[FaultRankingEntry],
    warnings: list[str],
) -> str:
    now = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    top = ranking[:10]

    lines: list[str] = []
    if top:
        lines.append("rank | fault | target | score | top reason")
        lines.append("-" * 60)
        for i, entry in enumerate(top, 1):
            target = f"{entry.namespace}/{entry.workload}"
            reason = entry.reasons[0] if entry.reasons else "-"
            lines.append(f"  {i}  | {entry.fault_id}  | {target} | {entry.score} | {reason}")
    else:
        lines.append("(no faults matched inventoried workloads)")

    ranked_keys = {(e.namespace, e.workload) for e in ranking}
    workload_rows: list[dict[str, Any]] = []
    for r in rows:
        wkey = (r.namespace, r.name)
        if wkey in ranked_keys or r.replicas == 1:
            workload_rows.append(_row_to_dict(r))
    for r in rows:
        wkey = (r.namespace, r.name)
        if wkey not in ranked_keys and r.replicas != 1:
            if len(workload_rows) < 30:
                workload_rows.append(_row_to_dict(r))

    output: dict[str, Any] = {
        "generated_at": now,
        "workloads": workload_rows,
        "ranking": [
            {
                "fault_id": e.fault_id,
                "fault_name": e.fault_name,
                "namespace": e.namespace,
                "workload": e.workload,
                "likelihood": e.likelihood,
                "impact": e.impact,
                "score": e.score,
                "reasons": e.reasons,
                # No expected_action: the agents call this tool, and the
                # expected fix is part of the ground truth the scorer hides.
            }
            for e in ranking
        ],
        "warnings": warnings,
    }

    def render() -> str:
        output_json = json.dumps(output, default=str)
        return "\n".join(lines) + "\n\n```json\n" + output_json + "\n```"

    # Shrink step by step until it fits: top 10 faults, then only the ranked
    # targets' rows, then no workload rows at all (the ranking stays whole).
    combined = render()
    if len(combined) > MAX_OUTPUT_CHARS:
        output["ranking"] = output["ranking"][:10]
        targets = {(e["namespace"], e["workload"]) for e in output["ranking"]}
        output["workloads"] = [
            w
            for w in output["workloads"]
            if (w["namespace"], w["name"]) in targets or w["replicas"] == 1
        ]
        combined = render()
    if len(combined) > MAX_OUTPUT_CHARS:
        output["workloads"] = [
            w for w in output["workloads"] if (w["namespace"], w["name"]) in targets
        ]
        output["warnings"] = [*warnings, "output truncated: only the ranked targets' workload rows"]
        combined = render()
    if len(combined) > MAX_OUTPUT_CHARS:
        output["workloads"] = []
        output["warnings"] = [*warnings, "output truncated: workload rows dropped"]
        combined = render()
    return combined


def _row_to_dict(r: WorkloadInventoryRow) -> dict[str, Any]:
    return {
        "namespace": r.namespace,
        "name": r.name,
        "kind": r.kind,
        "replicas": r.replicas,
        "ready_replicas": r.ready_replicas,
        "has_readiness_probe": r.has_readiness_probe,
        "has_liveness_probe": r.has_liveness_probe,
        "pdb": r.pdb,
        "memory_peak_limit_ratio": r.memory_peak_limit_ratio,
        "restarts_7d": r.restarts_7d,
        "node_spread": r.node_spread,
        "node_names": r.node_names,
        "excluded_nodes_present": r.excluded_nodes_present,
    }


async def inventory_lab() -> str:
    warnings: list[str] = []

    try:
        workloads, pod_to_wl, nodes_per_wl, limits_per_wl = await _fetch_workloads_and_pods()
    except InventoryUnavailable as exc:
        return f"inventory unavailable: {exc}"

    pdbs, pdb_ok = await _fetch_pdbs()
    if not pdb_ok:
        warnings.append(
            "PDBs unavailable (policy/v1 access may not be granted); pdb=null for all workloads"
        )

    peaks = await _fetch_peaks()
    if not peaks:
        warnings.append("Grafana peaks unavailable; memory_peak_limit_ratio=null for all workloads")

    restarts = await _fetch_restarts(pod_to_wl)
    if restarts is None:
        warnings.append("Grafana restarts unavailable; restarts_7d=null for all workloads")

    catalog = _load_catalog()
    excluded_nodes = (catalog.get("exclusions") or {}).get("nodes") or []

    rows = _build_rows(
        workloads,
        pdbs,
        pdb_ok,
        peaks,
        restarts,
        nodes_per_wl,
        limits_per_wl,
        excluded_nodes,
    )

    ranking, ranking_warnings = _rank_faults(catalog, rows)
    warnings.extend(ranking_warnings)

    return _format_output(rows, ranking, warnings)


# ---------------------------------------------------------------------------
# Direct data source (chaos runner): same parsing and ranking, no MCP sidecars
# ---------------------------------------------------------------------------

RESIDUE_LOOKBACK = timedelta(days=7)  # matches RESTART_QUERY's [7d]


class InventorySource(Protocol):
    """Where rank_faults gets its data. Shapes match what the MCP path parses."""

    def k8s_list(self, api_version: str, kind: str) -> Any:
        """``{"items": [...]}`` of plain dicts, as the kubernetes MCP server returns."""
        ...

    def prom(self, expr: str, at: datetime | None = None) -> list[dict[str, Any]]:
        """Instant query: the ``data.result`` series list. Raises on failure."""
        ...


def _series_result(series: list[dict[str, Any]]) -> McpResult:
    # The MCP parsers accept a bare series list as structured content.
    return McpResult(text="", structured=series)


def subtract_restarts(
    total: dict[tuple[str, str], int],
    windows_counts: list[dict[tuple[str, str], int]],
) -> dict[tuple[str, str], int]:
    """``total`` minus each window's counts per key, floored at 0."""
    result = dict(total)
    for counts in windows_counts:
        for key, count in counts.items():
            if key in result:
                result[key] = max(0, result[key] - count)
    return result


def _window_restart_query(start: datetime, end: datetime) -> str:
    seconds = max(1, int((end - start).total_seconds()))
    return (
        "sum by (namespace, pod) (increase(kube_pod_container_status_restarts_total"
        f'{{cluster="homelab"}}[{seconds}s]))'
    )


def _residue_free_restarts(
    source: InventorySource,
    pod_to_wl: dict[tuple[str, str], tuple[str, str]],
    exclude_windows: list[tuple[datetime, datetime]],
    now: datetime,
) -> dict[tuple[str, str], int] | None:
    """7-day restarts per workload minus those inside the runner's own fault windows.

    None (restarts unknown) if any query fails: counting the runner's own
    residue would steer it back to the faults it already injected.
    """
    try:
        total = _parse_restarts(_series_result(source.prom(RESTART_QUERY, now)), pod_to_wl)
        windows_counts = [
            _parse_restarts(
                _series_result(source.prom(_window_restart_query(start, end), end)), pod_to_wl
            )
            for start, end in exclude_windows
            if end > now - RESIDUE_LOOKBACK and end > start
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("restarts query failed: %s", type(exc).__name__)
        return None
    return subtract_restarts(total, windows_counts)


async def rank_faults(
    source: InventorySource,
    exclude_windows: list[tuple[datetime, datetime]],
    now: datetime | None = None,
) -> list[FaultRankingEntry]:
    """Rank catalog faults like inventory_lab, from ``source``, without the runner's residue."""
    now = now or datetime.now(timezone.utc)  # noqa: UP017
    try:
        rs_owner = parse_replicasets(source.k8s_list("apps/v1", "ReplicaSet"))
        pod_to_wl, nodes_per_wl, limits_per_wl = _map_pods_to_workloads(
            source.k8s_list("v1", "Pod"), rs_owner
        )
        workloads: list[WorkloadInventoryRow] = []
        for kind, parse in (
            ("Deployment", _parse_deployment),
            ("StatefulSet", _parse_statefulset),
            ("DaemonSet", _parse_daemonset),
        ):
            for item in _as_items(source.k8s_list("apps/v1", kind)):
                row = parse(item)
                if row:
                    workloads.append(row)
    except Exception as exc:  # noqa: BLE001
        raise InventoryUnavailable(f"k8s ({type(exc).__name__})") from exc
    if not workloads:
        raise InventoryUnavailable("k8s (no workloads)")

    try:
        pdbs, pdb_ok = _parse_pdbs(source.k8s_list("policy/v1", "PodDisruptionBudget")), True
    except Exception as exc:  # noqa: BLE001
        logger.warning("PDB fetch failed: %s", type(exc).__name__)
        pdbs, pdb_ok = [], False

    try:
        peaks = parse_peaks(_series_result(source.prom(PEAK_QUERY, now)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("peaks query failed: %s", type(exc).__name__)
        peaks = {}

    restarts = _residue_free_restarts(source, pod_to_wl, exclude_windows, now)

    catalog = _load_catalog()
    excluded_nodes = (catalog.get("exclusions") or {}).get("nodes") or []
    rows = _build_rows(
        workloads, pdbs, pdb_ok, peaks, restarts, nodes_per_wl, limits_per_wl, excluded_nodes
    )
    ranking, _warnings = _rank_faults(catalog, rows)
    return ranking


class _KubernetesPromSource:
    """InventorySource over a kubernetes ApiClient and the runner's PromClient."""

    _LISTS = {
        "Deployment": ("AppsV1Api", "list_deployment_for_all_namespaces"),
        "StatefulSet": ("AppsV1Api", "list_stateful_set_for_all_namespaces"),
        "DaemonSet": ("AppsV1Api", "list_daemon_set_for_all_namespaces"),
        "ReplicaSet": ("AppsV1Api", "list_replica_set_for_all_namespaces"),
        "Pod": ("CoreV1Api", "list_pod_for_all_namespaces"),
        "PodDisruptionBudget": ("PolicyV1Api", "list_pod_disruption_budget_for_all_namespaces"),
    }

    def __init__(self, api_client: Any, prom: Any) -> None:
        self._api = api_client
        self._prom = prom

    def k8s_list(self, api_version: str, kind: str) -> Any:
        from kubernetes import client as k8s

        if kind not in self._LISTS:
            raise ValueError(f"unsupported kind {kind}")
        api_name, method = self._LISTS[kind]
        result = getattr(getattr(k8s, api_name)(self._api), method)()
        # sanitize gives the camelCase API dicts the MCP server returns.
        return {"items": [self._api.sanitize_for_serialization(i) for i in result.items]}

    def prom(self, expr: str, at: datetime | None = None) -> list[dict[str, Any]]:
        return self._prom.query(expr, at)


class DirectInventory:
    """The runner's Inventory port: fault ids, best first; [] means keep config order."""

    def __init__(self, source: InventorySource) -> None:
        self._source = source

    @classmethod
    def from_env(cls) -> DirectInventory:
        from kubernetes import client as k8s

        from .chaos_runner.adapters import PromClient, load_kube

        load_kube()
        return cls(_KubernetesPromSource(k8s.ApiClient(), PromClient.from_env()))

    async def rank(self, exclude_windows: list[tuple[datetime, datetime]]) -> list[str]:
        try:
            ranking = await rank_faults(self._source, exclude_windows)
        except Exception as exc:  # noqa: BLE001
            logger.warning("inventory ranking failed: %s", exc)
            return []
        return list(dict.fromkeys(e.fault_id for e in ranking))
