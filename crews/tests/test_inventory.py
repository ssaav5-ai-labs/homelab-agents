import asyncio
import json

import pytest

from sre_crews import inventory as inv
from sre_crews import server
from sre_crews.capacity import MIB
from sre_crews.mcp_client import McpResult

# ---------------------------------------------------------------------------
# Helpers: fake Kubernetes resources as returned by resources_list
# ---------------------------------------------------------------------------


def _deploy(name, ns, replicas=2, ready=2, labels=None, containers=None):
    if containers is None:
        containers = [{"name": "app"}]
    return {
        "metadata": {"name": name, "namespace": ns},
        "spec": {
            "replicas": replicas,
            "template": {
                "metadata": {"labels": labels or {"app": name}},
                "spec": {"containers": containers},
            },
        },
        "status": {"readyReplicas": ready},
    }


def _sts(name, ns, replicas=2, ready=2, labels=None, containers=None):
    if containers is None:
        containers = [{"name": "app"}]
    return {
        "metadata": {"name": name, "namespace": ns},
        "spec": {
            "replicas": replicas,
            "template": {
                "metadata": {"labels": labels or {"app": name}},
                "spec": {"containers": containers},
            },
        },
        "status": {"readyReplicas": ready},
    }


def _ds(name, ns, desired=3, ready=3, labels=None, containers=None):
    if containers is None:
        containers = [{"name": "app"}]
    return {
        "metadata": {"name": name, "namespace": ns},
        "spec": {
            "template": {
                "metadata": {"labels": labels or {"app": name}},
                "spec": {"containers": containers},
            },
        },
        "status": {"desiredNumberScheduled": desired, "numberReady": ready},
    }


def _pod(name, ns, owner_kind, owner_name, node="node1", containers=None):
    if containers is None:
        containers = [{"name": "app"}]
    return {
        "metadata": {
            "name": name,
            "namespace": ns,
            "ownerReferences": [{"kind": owner_kind, "name": owner_name}],
        },
        "spec": {"nodeName": node, "containers": containers},
    }


def _pdb(name, ns, match_labels):
    return {
        "metadata": {"name": name, "namespace": ns},
        "spec": {"selector": {"matchLabels": match_labels}},
    }


# ---------------------------------------------------------------------------
# Parsing tests
# ---------------------------------------------------------------------------


class TestParseDeployment:
    def test_basic(self):
        d = _deploy("app", "ns", replicas=3, ready=2)
        row = inv._parse_deployment(d)
        assert row.namespace == "ns"
        assert row.name == "app"
        assert row.kind == "Deployment"
        assert row.replicas == 3
        assert row.ready_replicas == 2

    def test_probes(self):
        d = _deploy(
            "app",
            "ns",
            containers=[
                {"name": "c1", "readinessProbe": {"httpGet": {"path": "/"}}},
                {"name": "c2", "readinessProbe": {"httpGet": {"path": "/"}}},
            ],
        )
        row = inv._parse_deployment(d)
        assert row.has_readiness_probe is True
        assert row.has_liveness_probe is False

    def test_missing_probe(self):
        d = _deploy(
            "app",
            "ns",
            containers=[
                {"name": "c1", "readinessProbe": {"httpGet": {"path": "/"}}},
                {"name": "c2"},
            ],
        )
        row = inv._parse_deployment(d)
        assert row.has_readiness_probe is False

    def test_liveness_probe(self):
        d = _deploy(
            "app",
            "ns",
            containers=[
                {"name": "c1", "livenessProbe": {"httpGet": {"path": "/"}}},
                {"name": "c2", "livenessProbe": {"httpGet": {"path": "/"}}},
            ],
        )
        row = inv._parse_deployment(d)
        assert row.has_liveness_probe is True
        assert row.has_readiness_probe is False

    def test_no_containers(self):
        d = _deploy("app", "ns", containers=[])
        row = inv._parse_deployment(d)
        assert row.has_readiness_probe is False
        assert row.has_liveness_probe is False


class TestParseStatefulSet:
    def test_basic(self):
        s = _sts("db", "ns", replicas=3, ready=3)
        row = inv._parse_statefulset(s)
        assert row.kind == "StatefulSet"
        assert row.replicas == 3
        assert row.ready_replicas == 3


class TestParseDaemonSet:
    def test_basic(self):
        d = _ds("agent", "ns", desired=4, ready=4)
        row = inv._parse_daemonset(d)
        assert row.kind == "DaemonSet"
        assert row.replicas == 4
        assert row.ready_replicas == 4


# ---------------------------------------------------------------------------
# PDB matching
# ---------------------------------------------------------------------------


class TestPdbMatching:
    def test_match(self):
        assert inv._match_pdb_selector({"app": "foo"}, {"app": "foo", "extra": "x"}) is True

    def test_no_match(self):
        assert inv._match_pdb_selector({"app": "foo"}, {"app": "bar"}) is False

    def test_empty_selector(self):
        assert inv._match_pdb_selector({}, {"app": "foo"}) is False

    def test_parse_pdbs(self):
        structured = {
            "items": [
                _pdb("pdb1", "ns", {"app": "foo"}),
                _pdb("pdb2", "ns", {"app": "bar"}),
            ]
        }
        result = inv._parse_pdbs(structured)
        assert result == [{"app": "foo"}, {"app": "bar"}]


# ---------------------------------------------------------------------------
# Build rows: integration of all enrichment
# ---------------------------------------------------------------------------


def _make_row(ns, name, kind="Deployment", replicas=2, labels=None, probes=True):
    containers = []
    if probes:
        containers = [{"name": "app", "readinessProbe": {}, "livenessProbe": {}}]
    else:
        containers = [{"name": "app"}]
    kwargs = dict(name=name, ns=ns, replicas=replicas, containers=containers, labels=labels)
    if kind == "Deployment":
        return inv._parse_deployment(_deploy(**kwargs))
    elif kind == "StatefulSet":
        return inv._parse_statefulset(_sts(**kwargs))
    else:
        return inv._parse_statefulset(_sts(**kwargs))


class TestBuildRows:
    def test_pdb_match(self):
        labels = {"app.kubernetes.io/name": "podinfo"}
        rows = [_make_row("chaos-lab", "podinfo", replicas=2, labels=labels)]
        pdbs = [{"app.kubernetes.io/name": "podinfo"}]
        result = inv._build_rows(rows, pdbs, True, {}, {}, {}, {}, [])
        assert result[0].pdb is True

    def test_pdb_no_match(self):
        rows = [_make_row("chaos-lab", "podinfo", replicas=2, labels={"app": "podinfo"})]
        pdbs = [{"app.kubernetes.io/name": "traefik"}]
        result = inv._build_rows(rows, pdbs, True, {}, {}, {}, {}, [])
        assert result[0].pdb is False

    def test_pdb_null_when_fetch_fails(self):
        rows = [_make_row("chaos-lab", "podinfo", replicas=2)]
        result = inv._build_rows(rows, [], False, {}, {}, {}, {}, [])
        assert result[0].pdb is None

    def test_peak_limit_ratio(self):
        rows = [_make_row("chaos-lab", "podinfo", replicas=2)]
        limits = {("chaos-lab", "podinfo"): {"app": 256 * MIB}}
        peaks = {("chaos-lab", "podinfo", "app"): 236 * MIB}
        result = inv._build_rows(rows, [], True, peaks, {}, {}, limits, [])
        assert result[0].memory_peak_limit_ratio == pytest.approx(236 / 256)
        assert result[0].memory_limit_bytes == 256 * MIB
        assert result[0].memory_peak_bytes == 236 * MIB

    def test_peak_limit_ratio_no_limit(self):
        rows = [_make_row("chaos-lab", "podinfo", replicas=2)]
        result = inv._build_rows(rows, [], True, {}, {}, {}, {}, [])
        assert result[0].memory_peak_limit_ratio is None

    def test_node_spread(self):
        rows = [_make_row("chaos-lab", "podinfo", replicas=2)]
        nodes = {("chaos-lab", "podinfo"): {"node1", "node2"}}
        result = inv._build_rows(rows, [], True, {}, {}, nodes, {}, [])
        assert result[0].node_spread == 2
        assert result[0].node_names == ["node1", "node2"]

    def test_restarts(self):
        rows = [_make_row("chaos-lab", "podinfo", replicas=2)]
        restarts = {("chaos-lab", "podinfo"): 5}
        result = inv._build_rows(rows, [], True, {}, restarts, {}, {}, [])
        assert result[0].restarts_7d == 5

    def test_no_restarts_is_zero_and_failed_query_is_null(self):
        rows = [_wl(restarts_7d=None)]
        assert inv._build_rows(rows, [], True, {}, {}, {}, {}, [])[0].restarts_7d == 0
        rows = [_wl(restarts_7d=None)]
        assert inv._build_rows(rows, [], True, {}, None, {}, {}, [])[0].restarts_7d is None

    def test_excluded_nodes_present(self):
        rows = [_make_row("chaos-lab", "podinfo", replicas=2)]
        nodes = {("chaos-lab", "podinfo"): {"node1", "k3s-03"}}
        result = inv._build_rows(rows, [], True, {}, {}, nodes, {}, ["k3s-03"])
        assert result[0].excluded_nodes_present is True

    def test_all_excluded_nodes_no_flag(self):
        rows = [_make_row("chaos-lab", "podinfo", replicas=2)]
        nodes = {("chaos-lab", "podinfo"): {"node1", "node2"}}
        result = inv._build_rows(rows, [], True, {}, {}, nodes, {}, ["k3s-03"])
        assert result[0].excluded_nodes_present is False


# ---------------------------------------------------------------------------
# Scoring rules
# ---------------------------------------------------------------------------


def _wl(**kwargs):
    defaults = {
        "namespace": "chaos-lab",
        "name": "podinfo",
        "kind": "Deployment",
        "replicas": 2,
        "ready_replicas": 2,
        "has_readiness_probe": True,
        "has_liveness_probe": True,
        "pdb": True,
        "memory_peak_limit_ratio": None,
        "memory_peak_bytes": 0,
        "memory_limit_bytes": 0,
        "restarts_7d": 0,
        "node_spread": 2,
        "node_names": ["node1", "node2"],
        "pod_template_labels": {"app.kubernetes.io/name": "podinfo"},
    }
    defaults.update(kwargs)
    return inv.WorkloadInventoryRow(**defaults)


LABEL_SEL = {"app.kubernetes.io/name": "podinfo"}


def _fault(**kwargs):
    defaults = {
        "id": "F1",
        "name": "Test Fault",
        "target": {"namespace": "chaos-lab", "selector": LABEL_SEL},
        "expected_signal": [],
        "expected_action": "none",
    }
    defaults.update(kwargs)
    return defaults


class TestScoring:
    def test_baseline(self):
        entry = inv._score_fault(_fault(), _wl())
        assert entry.likelihood == 2
        assert entry.impact == 2
        assert entry.score == 4

    def test_single_replica_likelihood(self):
        wl = _wl(replicas=1, node_spread=1, node_names=["node1"])
        entry = inv._score_fault(_fault(), wl)
        assert entry.likelihood >= 4
        assert "single replica (replicas=1)" in entry.reasons

    def test_single_replica_impact(self):
        wl = _wl(replicas=1, node_spread=1, node_names=["node1"])
        entry = inv._score_fault(_fault(), wl)
        assert "single replica (no failover)" in entry.reasons

    def test_no_readiness_probe(self):
        entry = inv._score_fault(_fault(), _wl(has_readiness_probe=False))
        assert "no readiness probe" in entry.reasons
        assert entry.likelihood >= 3

    def test_high_memory_ratio(self):
        wl = _wl(
            memory_peak_limit_ratio=0.9,
            memory_limit_bytes=256 * MIB,
            memory_peak_bytes=230 * MIB,
        )
        entry = inv._score_fault(_fault(), wl)
        assert any("memory limit at" in r for r in entry.reasons)
        assert "90%" in " ".join(entry.reasons)

    def test_memory_fault_double(self):
        wl = _wl(
            memory_peak_limit_ratio=0.9,
            memory_limit_bytes=256 * MIB,
            memory_peak_bytes=230 * MIB,
        )
        memory = _fault(id="F9", inject={"kind": "StressChaos", "stressors": {"memory": {}}})
        entry = inv._score_fault(memory, wl)
        assert entry.likelihood == 4
        # The id doesn't matter: F3 without a memory stressor gets the plain +1.
        assert inv._score_fault(_fault(id="F3"), wl).likelihood == 3

    def test_restarts(self):
        entry = inv._score_fault(_fault(), _wl(restarts_7d=5))
        assert any("5 restarts" in r for r in entry.reasons)

    def test_node_spread_single_with_multi_replica(self):
        wl = _wl(replicas=3, node_spread=1, node_names=["node1"])
        entry = inv._score_fault(_fault(), wl)
        assert any("all 3 replicas on one node" in r for r in entry.reasons)

    def test_no_pdb(self):
        entry = inv._score_fault(_fault(), _wl(pdb=False))
        assert "no PDB" in entry.reasons

    def test_pdb_null_adds_nothing(self):
        entry_null = inv._score_fault(_fault(), _wl(pdb=None))
        entry_true = inv._score_fault(_fault(), _wl(pdb=True))
        assert entry_null.impact == entry_true.impact

    def test_burn_alert(self):
        entry = inv._score_fault(_fault(expected_signal=["ChaosLabBurnFast"]), _wl())
        assert "SLO-bearing" in " ".join(entry.reasons)

    def test_cap_likelihood_at_5(self):
        wl = _wl(
            replicas=1,
            has_readiness_probe=False,
            memory_peak_limit_ratio=0.95,
            memory_limit_bytes=256 * MIB,
            memory_peak_bytes=243 * MIB,
            restarts_7d=10,
            node_spread=1,
            node_names=["node1"],
        )
        entry = inv._score_fault(_fault(), wl)
        assert entry.likelihood <= 5

    def test_cap_impact_at_5(self):
        wl = _wl(
            replicas=1,
            node_spread=1,
            node_names=["node1"],
            pdb=False,
        )
        entry = inv._score_fault(_fault(expected_signal=["ChaosLabBurnFast"]), wl)
        assert entry.impact <= 5


# ---------------------------------------------------------------------------
# Map pods to workloads
# ---------------------------------------------------------------------------


class TestMapPodsToWorkloads:
    def test_deployment_via_replicaset(self):
        pods = [_pod("app-7b9c4d-xyz", "chaos-lab", "ReplicaSet", "app-7b9c4d", node="node1")]
        rs_owner = {"app-7b9c4d": "app"}
        pod_to_wl, nodes, limits = inv._map_pods_to_workloads(pods, rs_owner)
        assert pod_to_wl == {("chaos-lab", "app-7b9c4d-xyz"): ("chaos-lab", "app")}
        assert nodes == {("chaos-lab", "app"): {"node1"}}

    def test_statefulset_direct(self):
        pods = [_pod("db-0", "ns", "StatefulSet", "db", node="node1")]
        pod_to_wl, nodes, limits = inv._map_pods_to_workloads(pods, {})
        assert pod_to_wl == {("ns", "db-0"): ("ns", "db")}

    def test_daemonset_direct(self):
        pods = [_pod("agent-abc", "ns", "DaemonSet", "agent", node="node1")]
        pod_to_wl, nodes, limits = inv._map_pods_to_workloads(pods, {})
        assert pod_to_wl == {("ns", "agent-abc"): ("ns", "agent")}

    def test_pod_without_owner(self):
        pods = [_pod("orphan", "ns", "", "")]
        pods[0]["metadata"]["ownerReferences"] = []
        pod_to_wl, _, _ = inv._map_pods_to_workloads(pods, {})
        assert len(pod_to_wl) == 0

    def test_container_limits(self):
        pods = [
            {
                "metadata": {
                    "name": "app-xyz",
                    "namespace": "chaos-lab",
                    "ownerReferences": [{"kind": "Deployment", "name": "app"}],
                },
                "spec": {
                    "nodeName": "node1",
                    "containers": [
                        {
                            "name": "app",
                            "resources": {"limits": {"memory": "256Mi"}},
                        }
                    ],
                },
            }
        ]
        _, _, limits = inv._map_pods_to_workloads(pods, {})
        assert limits[("chaos-lab", "app")]["app"] == 256 * MIB


# ---------------------------------------------------------------------------
# Exclusions
# ---------------------------------------------------------------------------

CARGO_LABELS = {"app.kubernetes.io/name": "podinfo"}
COREDNS_LABELS = {"app.kubernetes.io/name": "coredns"}
TRAEFIK_LABELS = {"app.kubernetes.io/name": "traefik"}

FAKE_CATALOG = {
    "version": 1,
    "exclusions": {
        "nodes": ["k3s-03"],
        "namespaces": ["kube-system"],
        "exceptions": [
            {
                "fault": "F7",
                "namespace": "kube-system",
                "selector": TRAEFIK_LABELS,
            }
        ],
    },
    "faults": [
        {
            "id": "F1",
            "name": "Pod killed",
            "target": {
                "namespace": "chaos-lab",
                "selector": CARGO_LABELS,
            },
            "expected_signal": [],
            "expected_action": "none",
        },
        {
            "id": "F7",
            "name": "Traefik kill",
            "target": {
                "namespace": "kube-system",
                "selector": TRAEFIK_LABELS,
            },
            "expected_signal": [],
            "expected_action": "none",
        },
        {
            "id": "F99",
            "name": "Excluded ns fault",
            "target": {
                "namespace": "kube-system",
                "selector": COREDNS_LABELS,
            },
            "expected_signal": [],
            "expected_action": "none",
        },
    ],
}


class TestExclusions:
    def test_excluded_namespace_never_appears(self):
        rows = [
            _wl(namespace="kube-system", name="coredns", pod_template_labels=COREDNS_LABELS),
            _wl(namespace="chaos-lab", name="podinfo", pod_template_labels=CARGO_LABELS),
        ]
        ranking, _ = inv._rank_faults(FAKE_CATALOG, rows)
        fault_ids = {e.fault_id for e in ranking}
        assert "F1" in fault_ids
        assert "F99" not in fault_ids

    def test_f7_traefik_exception_appears(self):
        rows = [
            _wl(namespace="kube-system", name="traefik", pod_template_labels=TRAEFIK_LABELS),
            _wl(namespace="chaos-lab", name="podinfo", pod_template_labels=CARGO_LABELS),
        ]
        ranking, _ = inv._rank_faults(FAKE_CATALOG, rows)
        fault_ids = {e.fault_id for e in ranking}
        assert "F7" in fault_ids

    def test_all_pods_on_excluded_node_never_appears(self):
        rows = [
            _wl(
                namespace="chaos-lab",
                name="podinfo",
                pod_template_labels=CARGO_LABELS,
                node_spread=1,
                node_names=["k3s-03"],
            ),
        ]
        ranking, _ = inv._rank_faults(FAKE_CATALOG, rows)
        assert len(ranking) == 0

    def test_some_pods_excluded_is_included(self):
        rows = [
            _wl(
                namespace="chaos-lab",
                name="podinfo",
                pod_template_labels=CARGO_LABELS,
                node_spread=2,
                node_names=["k3s-03", "k3s-02"],
                excluded_nodes_present=True,
            ),
        ]
        ranking, _ = inv._rank_faults(FAKE_CATALOG, rows)
        fault_ids = {e.fault_id for e in ranking}
        assert "F1" in fault_ids


# ---------------------------------------------------------------------------
# Full inventory_lab integration tests (mocked network)
# ---------------------------------------------------------------------------


def _mk_mcp_result(items):
    structured = {"items": items}
    return McpResult(text=json.dumps(structured), structured=structured)


POD_LIMITS = {"memory": "256Mi"}
PODINFO_LABELS = {"app.kubernetes.io/name": "podinfo"}


def _podinfo_pod(name, node="node1"):
    return _pod(
        name,
        "chaos-lab",
        "Deployment",
        "podinfo",
        node=node,
        containers=[{"name": "app", "resources": {"limits": POD_LIMITS}}],
    )


class TestInventoryLab:
    def test_pdb_fetch_failure_returns_null_and_warning(self, monkeypatch):
        async def fake_call(url, name, arguments):
            kind = arguments.get("kind", "")
            if "PodDisruptionBudget" in str(kind):
                raise RuntimeError("forbidden")
            if kind == "Deployment":
                return _mk_mcp_result(
                    [
                        _deploy("podinfo", "chaos-lab", replicas=2, labels=PODINFO_LABELS),
                    ]
                )
            if kind in ("StatefulSet", "DaemonSet", "ReplicaSet"):
                return _mk_mcp_result([])
            if kind == "Pod":
                return _mk_mcp_result(
                    [
                        _pod("podinfo-abc", "chaos-lab", "Deployment", "podinfo", node="node1"),
                    ]
                )
            if name == "query_prometheus":
                return McpResult(text="", structured={"data": []})
            return _mk_mcp_result([])

        monkeypatch.setattr(inv, "call_tool", fake_call)
        monkeypatch.setattr(inv, "_load_catalog", lambda: FAKE_CATALOG)

        result = asyncio.run(inv.inventory_lab())
        assert "PDBs unavailable" in result
        output = json.loads(result.split("```json\n")[1].split("\n```")[0])
        assert output["workloads"][0]["pdb"] is None
        assert len(output["ranking"]) > 0

    def test_k8s_fetch_failure_returns_unavailable(self, monkeypatch):
        async def fake_fail(url, name, arguments):
            if name == "query_prometheus":
                return McpResult(text="", structured={"data": []})
            raise RuntimeError("connection refused")

        monkeypatch.setattr(inv, "call_tool", fake_fail)
        result = asyncio.run(inv.inventory_lab())
        assert result == "inventory unavailable: k8s (connection refused)"

    def test_full_ranking_with_fake_data(self, monkeypatch):
        async def fake_call(url, name, arguments):
            kind = arguments.get("kind", "")
            if kind == "Deployment":
                return _mk_mcp_result(
                    [
                        _deploy("podinfo", "chaos-lab", replicas=2, labels=PODINFO_LABELS),
                    ]
                )
            if kind in ("StatefulSet", "DaemonSet", "ReplicaSet"):
                return _mk_mcp_result([])
            if kind == "Pod":
                return _mk_mcp_result(
                    [
                        _podinfo_pod("podinfo-abc", node="node1"),
                        _podinfo_pod("podinfo-def", node="node2"),
                    ]
                )
            if kind == "PodDisruptionBudget":
                pdb = _pdb("pdb1", "chaos-lab", PODINFO_LABELS)
                return _mk_mcp_result([pdb])
            if name == "query_prometheus":
                expr = arguments.get("expr", "")
                if "restarts" in expr:
                    return McpResult(
                        text="",
                        structured={
                            "data": [
                                {
                                    "metric": {
                                        "namespace": "chaos-lab",
                                        "pod": "podinfo-abc",
                                    },
                                    "value": [0, "3"],
                                },
                                {
                                    "metric": {
                                        "namespace": "chaos-lab",
                                        "pod": "podinfo-def",
                                    },
                                    "value": [0, "2"],
                                },
                            ]
                        },
                    )
                return McpResult(
                    text="",
                    structured={
                        "data": [
                            {
                                "metric": {
                                    "namespace": "chaos-lab",
                                    "pod": "podinfo-abc",
                                    "container": "app",
                                },
                                "value": [0, str(200 * MIB)],
                            },
                        ]
                    },
                )
            return _mk_mcp_result([])

        monkeypatch.setattr(inv, "call_tool", fake_call)
        monkeypatch.setattr(inv, "_load_catalog", lambda: FAKE_CATALOG)

        result = asyncio.run(inv.inventory_lab())
        assert "```json" in result
        output = json.loads(result.split("```json\n")[1].split("\n```")[0])
        assert len(output["ranking"]) > 0
        assert len(output["workloads"]) > 0
        wl = output["workloads"][0]
        assert wl["namespace"] == "chaos-lab"
        assert wl["name"] == "podinfo"
        assert wl["replicas"] == 2
        assert wl["pdb"] is True
        assert wl["node_spread"] == 2
        assert wl["restarts_7d"] == 5


# ---------------------------------------------------------------------------
# Ranking: sorting and output structure
# ---------------------------------------------------------------------------


class TestRanking:
    def test_sorted_by_score_desc_then_fault_id(self):
        wl = _wl(
            namespace="chaos-lab",
            name="podinfo",
            replicas=1,
            node_spread=1,
            node_names=["node1"],
            pod_template_labels=CARGO_LABELS,
        )
        cat = {
            "faults": [
                {
                    "id": "F2",
                    "name": "B",
                    "target": {
                        "namespace": "chaos-lab",
                        "selector": CARGO_LABELS,
                    },
                    "expected_signal": [],
                    "expected_action": "none",
                },
                {
                    "id": "F1",
                    "name": "A",
                    "target": {
                        "namespace": "chaos-lab",
                        "selector": CARGO_LABELS,
                    },
                    "expected_signal": [],
                    "expected_action": "none",
                },
            ],
            "exclusions": {},
        }
        ranking, _ = inv._rank_faults(cat, [wl])
        assert ranking[0].fault_id == "F1"
        assert ranking[1].fault_id == "F2"

    def test_compose_entries_skipped(self):
        cat = {
            "faults": [
                {
                    "id": "B1",
                    "name": "Drill",
                    "compose": ["F2", "F7"],
                    "expected_signal": [],
                    "expected_action": "page",
                },
            ],
            "exclusions": {},
        }
        ranking, _ = inv._rank_faults(cat, [])
        assert len(ranking) == 0


# ---------------------------------------------------------------------------
# Catalog copy test
# ---------------------------------------------------------------------------


def test_catalog_copy_equals_real_catalog():
    import os

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    real = os.path.join(repo_root, "chaos", "catalog.yaml")
    copy = os.path.join(
        os.path.dirname(__file__),
        "..",
        "src",
        "sre_crews",
        "data",
        "chaos-catalog.yaml",
    )
    with open(real) as f:
        real_content = f.read()
    with open(copy) as f:
        copy_content = f.read()
    assert real_content == copy_content, "chaos-catalog.yaml copy differs from chaos/catalog.yaml"


# ---------------------------------------------------------------------------
# Server registration test
# ---------------------------------------------------------------------------


def test_inventory_lab_registered_as_read_only_tool():
    listed = asyncio.run(server.mcp.list_tools())
    by_name = {t.name: t for t in listed}
    assert "inventory_lab" in by_name
    assert by_name["inventory_lab"].annotations.readOnlyHint is True


def test_output_fits_with_many_single_replica_workloads():
    rows = [_wl(name=f"app-{i:02d}", namespace=f"ns-{i:02d}", replicas=1) for i in range(60)]
    rows.append(_wl())
    ranking, _ = inv._rank_faults({"faults": [_fault()], "exclusions": {}}, rows)
    out = inv._format_output(rows, ranking, [])
    assert len(out) <= inv.MAX_OUTPUT_CHARS
    data = json.loads(out.split("```json")[1].split("```")[0])
    assert [r["workload"] for r in data["ranking"]] == ["podinfo"]
    assert any("truncated" in w for w in data["warnings"])
