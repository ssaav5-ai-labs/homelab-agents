"""lab-remediate policy tests (ADR-0040): every refusal, every breaker trigger,
fail-closed start, shadow mode, rate limits and the one-JSON-line log.

No cluster: a FakeStore and a FakeCluster stand in for the state ConfigMap and
the Kubernetes API. The clock is patched.
"""

import asyncio
import itertools
import json
import logging

import pytest

from sre_crews import lab_remediate as lr

T0 = 1_000_000.0
_uids = itertools.count()


class FakeStore:
    def __init__(self, state=None, writable=True):
        self.state = state
        self.writable = writable
        self.saves = 0

    def load(self):
        if self.state is None:
            return None
        return lr.State.from_json(self.state.to_json())

    def save(self, state):
        if not self.writable:
            raise RuntimeError("configmap update forbidden")
        self.saves += 1
        self.state = lr.State.from_json(state.to_json())


def closed():
    return lr.State(breaker="closed", breaker_reason="reset by test")


def pod(name, ready=True, owner_kind="ReplicaSet", owner_name="podinfo-5d8f7c9b6", h="5d8f7c9b6"):
    return {
        "name": name,
        "uid": f"uid-{name}-{next(_uids)}",
        "owner_kind": owner_kind,
        "owner_name": owner_name,
        "labels": {"app.kubernetes.io/name": "podinfo", "pod-template-hash": h},
        "ready": ready,
    }


class FakeCluster:
    def __init__(self):
        self.node_list = [
            {"name": "k3s-01", "ready": True, "unschedulable": False},
            {"name": "k3s-02", "ready": True, "unschedulable": False},
            {"name": "k3s-03", "ready": True, "unschedulable": False},
        ]
        self.pod_map = {
            ("chaos-lab", "podinfo-5d8f7c9b6-aaaaa"): pod("podinfo-5d8f7c9b6-aaaaa"),
            ("chaos-lab", "podinfo-5d8f7c9b6-bbbbb"): pod("podinfo-5d8f7c9b6-bbbbb"),
        }
        self.deployments = {
            ("chaos-lab", "podinfo"): {"selector": "app.kubernetes.io/name=podinfo"}
        }
        self.apps = {
            "chaos-lab": {"sync": "OutOfSync", "health": "Degraded", "operation_running": False}
        }
        self.trouble = set()
        self.mutations = []
        self.heal = True  # deleted pods get a Ready replacement, syncs succeed

    # reads
    def nodes(self):
        return [dict(n) for n in self.node_list]

    def pod(self, namespace, name):
        return self.pod_map.get((namespace, name))

    def deployment(self, namespace, name):
        return self.deployments.get((namespace, name))

    def pods(self, namespace, selector):
        want = dict(kv.split("=", 1) for kv in selector.split(",") if kv)
        return [
            dict(p)
            for (ns, _), p in self.pod_map.items()
            if ns == namespace and want.items() <= p["labels"].items()
        ]

    def namespaces_in_trouble(self):
        return set(self.trouble)

    def app(self, name):
        return dict(self.apps[name]) if name in self.apps else None

    # writes
    def delete_pod(self, namespace, name):
        self.mutations.append(("delete_pod", namespace, name))
        old = self.pod_map.get((namespace, name)) or {}
        self.pod_map.pop((namespace, name), None)
        if self.heal:
            if old.get("owner_kind") == "StatefulSet":  # same name, new uid
                self.pod_map[(namespace, name)] = pod(
                    name, owner_kind="StatefulSet", owner_name=old["owner_name"]
                )
            else:
                new = f"{name[:-5]}zzz{len(self.mutations):02d}"
                self.pod_map[(namespace, new)] = pod(new)

    def sync_app(self, name):
        self.mutations.append(("sync_app", name))
        if self.heal:
            self.apps[name] = {"sync": "Synced", "health": "Healthy", "operation_running": False}

    def set_unschedulable(self, node, value):
        self.mutations.append(("set_unschedulable", node, value))
        for n in self.node_list:
            if n["name"] == node:
                n["unschedulable"] = value


@pytest.fixture
def env(monkeypatch):
    clock = {"t": T0}
    monkeypatch.setattr(lr, "now", lambda: clock["t"])
    monkeypatch.setenv("REMEDIATION_MODE", "armed")
    monkeypatch.delenv("ALLOWED_NAMESPACES", raising=False)
    monkeypatch.delenv("ALLOWED_APPS", raising=False)
    monkeypatch.delenv("PROTECTED_NODES", raising=False)
    monkeypatch.setenv("VERIFY_TIMEOUT", "0")
    monkeypatch.setenv("VERIFY_POLL", "0")
    store, cluster = FakeStore(closed()), FakeCluster()
    monkeypatch.setattr(lr, "_store", store)
    monkeypatch.setattr(lr, "_cluster", cluster)

    class Env:
        pass

    e = Env()
    e.store, e.cluster, e.clock, e.monkeypatch = store, cluster, clock, monkeypatch
    return e


def call(coro):
    return asyncio.run(coro)


def delete(name="podinfo-5d8f7c9b6-aaaaa", ns="chaos-lab"):
    return call(lr.delete_pod(ns, name, "test"))


# --------------------------------------------------------------------------- modes


def test_mode_defaults_to_shadow(monkeypatch):
    monkeypatch.delenv("REMEDIATION_MODE", raising=False)
    assert lr.mode() == "shadow"


def test_unknown_mode_means_off(monkeypatch):
    monkeypatch.setenv("REMEDIATION_MODE", "yolo")
    assert lr.mode() == "off"


def test_mode_off_refuses_without_touching_anything(env):
    env.monkeypatch.setenv("REMEDIATION_MODE", "off")
    r = delete()
    assert r["policy"] == "deny" and r["policy_reason"] == "mode off"
    assert env.cluster.mutations == [] and env.store.saves == 0


def test_shadow_decides_but_does_not_act(env):
    env.monkeypatch.setenv("REMEDIATION_MODE", "shadow")
    r = delete()
    assert r["policy"] == "allow" and r["policy_reason"] == "shadow: not executed"
    assert r["executed"] is False
    assert env.cluster.mutations == []
    assert env.store.state.history[-1]["mode"] == "shadow"


def test_shadow_still_rate_limits(env):
    env.monkeypatch.setenv("REMEDIATION_MODE", "shadow")
    delete()
    r = delete("podinfo-5d8f7c9b6-bbbbb")  # same workload
    assert r["policy"] == "deny" and r["policy_reason"].startswith("rate-limit")
    assert env.cluster.mutations == []


# --------------------------------------------------------------------------- static refusals


def test_namespace_outside_allow_list_refused(env):
    r = delete(ns="llm-gateway")
    assert r["policy_reason"] == "namespace 'llm-gateway' is not allowed"
    assert env.cluster.mutations == [] and env.store.saves == 0


def test_never_namespace_refused_even_if_env_allows_it(env):
    env.monkeypatch.setenv("ALLOWED_NAMESPACES", "chaos-lab,hermes,kube-system")
    for ns in ("hermes", "kube-system"):
        assert delete(ns=ns)["policy_reason"] == f"namespace '{ns}' is not allowed"
    assert env.cluster.mutations == []


def test_restart_refuses_namespace(env):
    r = call(lr.restart_workload("sre", "lab-actions", "test"))
    assert r["policy_reason"] == "namespace 'sre' is not allowed"


def test_app_outside_allow_list_refused(env):
    r = call(lr.sync_app("llm-gateway", "test"))
    assert r["policy_reason"] == "app 'llm-gateway' is not allowed"
    assert env.cluster.mutations == []


@pytest.mark.parametrize("tool", [lr.cordon_node, lr.uncordon_node])
def test_k3s_03_refused_for_node_actions(env, tool):
    r = call(tool("k3s-03", "test"))
    assert r["policy_reason"] == "node 'k3s-03' is protected"
    assert env.cluster.mutations == []


def test_k3s_03_stays_protected_when_env_sets_other_nodes(env):
    env.monkeypatch.setenv("PROTECTED_NODES", "k3s-02")
    assert lr.protected_nodes() == {"k3s-02", "k3s-03"}
    assert call(lr.cordon_node("k3s-02", "t"))["policy_reason"] == "node 'k3s-02' is protected"


# --------------------------------------------------------------------------- fail closed


def test_missing_state_means_breaker_open(env):
    env.store.state = None
    r = delete()
    assert r["policy"] == "deny"
    assert r["policy_reason"] == "breaker_open: no-state"
    assert r["breaker"] == "open" and r["breaker_reason"] == "no-state"
    assert env.cluster.mutations == []


@pytest.mark.parametrize(
    "raw", ["", "not json", "[]", '{"breaker": "half"}', '{"breaker": "closed", "history": 3}']
)
def test_unreadable_state_is_rejected(raw):
    with pytest.raises((ValueError, TypeError)):
        lr.State.from_json(raw)


def test_startup_line_reports_open_without_state(caplog):
    caplog.set_level(logging.INFO, logger="lab-remediate")
    record = lr.startup_line(FakeStore(None))
    assert (record["breaker"], record["breaker_reason"]) == ("open", "no-state")
    assert json.loads(caplog.records[-1].getMessage())["event"] == "startup"


def test_startup_line_reports_breaker_threshold(monkeypatch):
    monkeypatch.setenv("BREAKER_MAX_NAMESPACES", "1")
    assert lr.startup_line(FakeStore(None))["breaker_max_namespaces"] == 1


def test_open_breaker_refuses(env):
    env.store.state = lr.State(breaker="open", breaker_reason="rate-limit: test")
    r = delete()
    assert r["policy_reason"] == "breaker_open: rate-limit: test"
    assert env.cluster.mutations == []


def test_unwritable_state_refuses_before_acting(env):
    env.store.writable = False
    r = delete()
    assert r["policy"] == "deny" and r["policy_reason"].startswith("state not writable")
    assert env.cluster.mutations == []


# --------------------------------------------------------------------------- preconditions


def test_delete_pod_not_found(env):
    assert delete("nope")["policy_reason"] == "pod 'chaos-lab/nope' not found"


@pytest.mark.parametrize("kind", [None, "Job", "DaemonSet", "Node"])
def test_delete_pod_needs_replicaset_or_statefulset_owner(env, kind):
    env.cluster.pod_map[("chaos-lab", "loose")] = pod("loose", owner_kind=kind, owner_name="x")
    r = delete("loose")
    assert r["policy"] == "deny" and "not a ReplicaSet or StatefulSet" in r["policy_reason"]
    assert env.cluster.mutations == []


def test_delete_pod_statefulset_owner_allowed(env):
    env.cluster.pod_map = {
        ("chaos-lab", "db-0"): pod("db-0", owner_kind="StatefulSet", owner_name="db")
    }
    r = delete("db-0")
    assert r["policy"] == "allow" and r["target"] == "workload:chaos-lab/db"
    assert r["verification"]["verified"] is True  # same name, new uid


def test_restart_missing_deployment(env):
    r = call(lr.restart_workload("chaos-lab", "nope", "t"))
    assert r["policy_reason"] == "deployment 'chaos-lab/nope' not found"


def test_sync_app_not_found(env):
    env.cluster.apps.clear()
    assert call(lr.sync_app("chaos-lab", "t"))["policy_reason"] == "app 'chaos-lab' not found"


def test_sync_app_must_be_out_of_sync(env):
    env.cluster.apps["chaos-lab"]["sync"] = "Synced"
    r = call(lr.sync_app("chaos-lab", "t"))
    assert r["policy_reason"] == "app 'chaos-lab' is Synced, not OutOfSync"
    assert env.cluster.mutations == []


def test_sync_app_refused_while_sync_running(env):
    env.cluster.apps["chaos-lab"]["operation_running"] = True
    assert "already has a sync running" in call(lr.sync_app("chaos-lab", "t"))["policy_reason"]


def test_cordon_unknown_node(env):
    assert call(lr.cordon_node("k3s-09", "t"))["policy_reason"] == "node 'k3s-09' not found"


def test_cordon_only_one_node_at_a_time(env):
    env.cluster.node_list[1]["unschedulable"] = True
    r = call(lr.cordon_node("k3s-01", "t"))
    assert r["policy_reason"] == "another node is already cordoned (k3s-02)"


def test_cordon_needs_two_ready_nodes(env):
    # one NotReady node doesn't trip the breaker, but leaves one Ready node of two
    env.cluster.node_list = env.cluster.node_list[:2]
    env.cluster.node_list[1]["ready"] = False
    r = call(lr.cordon_node("k3s-01", "t"))
    assert r["policy_reason"] == "only 1 node(s) Ready; at least 2 are needed"


def test_cordon_already_cordoned(env):
    env.cluster.node_list[0]["unschedulable"] = True
    assert (
        call(lr.cordon_node("k3s-01", "t"))["policy_reason"] == "node 'k3s-01' is already cordoned"
    )


def test_uncordon_needs_a_cordoned_node(env):
    assert call(lr.uncordon_node("k3s-01", "t"))["policy_reason"] == "node 'k3s-01' is not cordoned"


def test_precondition_refusal_leaves_breaker_closed(env):
    delete("nope")
    assert env.store.state.breaker == "closed"


# --------------------------------------------------------------------------- happy paths


def test_armed_delete_pod_executes_and_verifies(env):
    r = delete()
    assert r["policy"] == "allow" and r["executed"] is True
    assert r["verification"]["verified"] is True
    assert env.cluster.mutations == [("delete_pod", "chaos-lab", "podinfo-5d8f7c9b6-aaaaa")]
    assert r["target"] == "workload:chaos-lab/podinfo"


def test_armed_restart_workload_replaces_each_pod(env):
    r = call(lr.restart_workload("chaos-lab", "podinfo", "t"))
    assert r["verification"]["verified"] is True
    assert [m[0] for m in env.cluster.mutations] == ["delete_pod", "delete_pod"]


def test_armed_sync_app_verifies_synced_healthy(env):
    r = call(lr.sync_app("chaos-lab", "t"))
    assert r["verification"] == {"verified": True, "evidence": "sync=Synced health=Healthy"}


def test_armed_cordon_then_uncordon_is_rate_limited(env):
    assert call(lr.cordon_node("k3s-01", "t"))["verification"]["verified"] is True
    env.clock["t"] += 20 * 60
    r = call(lr.uncordon_node("k3s-01", "t"))
    assert r["policy_reason"] == "rate-limit: 1 node action in the last hour"
    assert env.store.state.breaker == "open"


# --------------------------------------------------------------------------- rate limits


def test_same_target_within_15_minutes_denied_and_breaker_opens(env):
    delete()
    env.clock["t"] += 14 * 60
    r = delete("podinfo-5d8f7c9b6-bbbbb")  # other pod, same Deployment
    assert r["policy"] == "deny" and r["policy_reason"].startswith(
        "rate-limit: workload:chaos-lab/podinfo"
    )
    assert env.store.state.breaker == "open"
    assert len(env.cluster.mutations) == 1


def test_same_target_after_15_minutes_allowed(env):
    delete()
    env.clock["t"] += 15 * 60 + 1
    assert delete("podinfo-5d8f7c9b6-bbbbb")["policy"] == "allow"


def test_three_actions_per_hour_overall(env):
    env.cluster.deployments[("chaos-lab", "a")] = {"selector": "x=a"}
    env.cluster.deployments[("chaos-lab", "b")] = {"selector": "x=b"}
    delete()  # 1: workload podinfo
    call(lr.restart_workload("chaos-lab", "a", "t"))  # 2
    call(lr.restart_workload("chaos-lab", "b", "t"))  # 3
    r = call(lr.sync_app("chaos-lab", "t"))  # 4
    assert r["policy_reason"] == "rate-limit: 3 actions in the last hour"
    assert env.store.state.breaker == "open"


def test_history_older_than_an_hour_is_dropped(env):
    delete()
    env.clock["t"] += 61 * 60
    delete("podinfo-5d8f7c9b6-bbbbb")
    assert len(env.store.state.history) == 1


# --------------------------------------------------------------------------- breaker triggers


def test_two_nodes_not_ready_opens_breaker(env):
    env.cluster.node_list[0]["ready"] = False
    env.cluster.node_list[1]["ready"] = False
    r = delete()
    assert r["policy_reason"] == "correlated: 2 nodes NotReady (k3s-01, k3s-02)"
    assert env.store.state.breaker == "open"
    assert env.cluster.mutations == []


def test_more_than_two_namespaces_in_trouble_opens_breaker(env):
    env.cluster.trouble = {"chaos-lab", "kube-system", "monitoring"}
    r = delete()
    assert r["policy_reason"].startswith("correlated: 3 namespaces in trouble")
    assert env.store.state.breaker == "open"


def test_two_namespaces_in_trouble_do_not_open_breaker(env):
    env.cluster.trouble = {"chaos-lab", "kube-system"}
    assert delete()["policy"] == "allow"


def test_two_failed_verifications_in_a_row_open_breaker(env):
    env.cluster.heal = False
    env.cluster.pod_map[("chaos-lab", "podinfo-5d8f7c9b6-bbbbb")]["ready"] = False
    r1 = delete()
    assert r1["verification"]["verified"] is False and env.store.state.breaker == "closed"
    env.clock["t"] += 60
    r2 = call(lr.sync_app("chaos-lab", "t"))  # never turns Synced
    assert r2["verification"]["verified"] is False
    assert env.store.state.breaker == "open"
    assert env.store.state.breaker_reason == "2 failed verifications in a row"


def test_a_verified_action_resets_the_failure_count(env):
    env.cluster.heal = False
    env.cluster.pod_map[("chaos-lab", "podinfo-5d8f7c9b6-bbbbb")]["ready"] = False
    delete()
    assert env.store.state.failed_verifications == 1
    env.cluster.heal = True
    env.clock["t"] += 60
    call(lr.sync_app("chaos-lab", "t"))
    assert env.store.state.failed_verifications == 0
    assert env.store.state.breaker == "closed"


# --------------------------------------------------------------------------- log and tools


def test_one_json_log_line_per_call(env, caplog):
    caplog.set_level(logging.INFO, logger="lab-remediate")
    env.monkeypatch.setenv("REMEDIATION_MODE", "shadow")
    delete()
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.name == "lab-remediate"]
    assert len(lines) == 1
    line = lines[0]
    for key in (
        "action",
        "args",
        "caller_reason",
        "mode",
        "policy",
        "policy_reason",
        "breaker",
        "verification",
        "executed",
    ):
        assert key in line
    assert (line["mode"], line["policy"], line["breaker"]) == ("shadow", "allow", "closed")


def test_tools_and_annotations():
    by_name = {t.name: t for t in asyncio.run(lr.mcp.list_tools())}
    assert set(by_name) == {
        "delete_pod",
        "restart_workload",
        "sync_app",
        "cordon_node",
        "uncordon_node",
        "breaker_status",
    }
    assert "reset_breaker" not in by_name  # click-gated, lives in lab-actions
    for name in set(by_name) - {"breaker_status"}:
        assert by_name[name].annotations.destructiveHint is True
    assert by_name["breaker_status"].annotations.readOnlyHint is True


def test_breaker_status_without_state_reports_open(env):
    env.store.state = None
    status = call(lr.breaker_status())
    assert (status["breaker"], status["breaker_reason"]) == ("open", "no-state")


# --------------------------------------------------------------------------- K8sStore


class _Meta:
    def __init__(self, rv, labels=None, annotations=None):
        self.resource_version = rv
        self.labels = labels
        self.annotations = annotations


ARGO_LABELS = {"app.kubernetes.io/instance": "sre-crews"}
ARGO_ANNOTATIONS = {
    "argocd.argoproj.io/tracking-id": "sre-crews:/ConfigMap:sre/lab-remediate-state",
    "kubectl.kubernetes.io/last-applied-configuration": "{}",
}


class _CM:
    def __init__(self, data, rv, labels=None, annotations=None):
        self.data = data
        self.metadata = _Meta(rv, labels, annotations)


class FakeCoreV1:
    """The two ConfigMap calls K8sStore makes, with resourceVersion checks."""

    def __init__(self, data=None, exists=True):
        self.cm = _CM(data, "1", dict(ARGO_LABELS), dict(ARGO_ANNOTATIONS)) if exists else None
        self.replaced = []

    def read_namespaced_config_map(self, name, namespace):
        assert (name, namespace) == (lr.STATE_CONFIGMAP, lr.STATE_NAMESPACE)
        if self.cm is None:
            raise RuntimeError("(404) Not Found")
        return self.cm

    def replace_namespaced_config_map(self, name, namespace, body):
        if body.metadata.resource_version != self.cm.metadata.resource_version:
            raise RuntimeError("(409) Conflict")
        rv = str(int(self.cm.metadata.resource_version) + 1)
        # A replace stores exactly what it is sent: missing labels/annotations are dropped.
        self.cm = _CM(body.data, rv, body.metadata.labels, body.metadata.annotations)
        self.replaced.append(body)
        return self.cm


def k8s_store(core):
    store = object.__new__(lr.K8sStore)  # skip in-cluster config
    store.core = core
    store._resource_version = None
    store._labels = store._annotations = None
    return store


def test_k8s_store_needs_only_the_configmap():
    """No Lease (Argo CD excludes Leases): a ConfigMap alone is enough."""
    core = FakeCoreV1({"state": closed().to_json()})
    store = k8s_store(core)
    assert store.load().breaker == "closed"
    assert not hasattr(store, "coord")


def test_k8s_store_open_when_configmap_missing_or_empty():
    assert k8s_store(FakeCoreV1(exists=False)).load() is None
    assert k8s_store(FakeCoreV1(data=None)).load() is None
    assert k8s_store(FakeCoreV1({"state": "not json"})).load() is None


def test_k8s_store_save_uses_resource_version_from_load():
    core = FakeCoreV1({"state": closed().to_json()})
    store = k8s_store(core)
    state = store.load()
    state.open("test")
    store.save(state)
    assert core.replaced[-1].metadata.resource_version == "1"
    assert lr.State.from_json(core.cm.data["state"]).breaker == "open"
    store.save(state)  # the store keeps the new resourceVersion
    assert core.cm.metadata.resource_version == "3"


def test_k8s_store_concurrent_write_conflicts():
    core = FakeCoreV1({"state": closed().to_json()})
    a, b = k8s_store(core), k8s_store(core)
    sa, sb = a.load(), b.load()
    a.save(sa)
    with pytest.raises(RuntimeError, match="409"):
        b.save(sb)


# --------------------------------------------------------------------------- logging


@pytest.fixture
def own_logging():
    log = logging.getLogger("lab-remediate")
    saved = (log.handlers[:], log.level, log.propagate)
    yield
    log.handlers[:], log.level, log.propagate = saved[0], saved[1], saved[2]


def test_log_lines_are_single_line_json(own_logging):
    import io

    out = io.StringIO()
    lr.configure_logging(out)
    lr.startup_line(FakeStore(None))
    lines = out.getvalue().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert (record["event"], record["breaker_reason"]) == ("startup", "no-state")
    assert not logging.getLogger("lab-remediate").propagate


def test_k8s_store_save_keeps_labels_and_annotations():
    """Only data changes: Argo CD's tracking and last-applied annotations survive,
    so self-heal doesn't re-sync the ConfigMap after every state write."""
    core = FakeCoreV1({"state": closed().to_json()})
    store = k8s_store(core)
    state = store.load()
    state.open("test")
    store.save(state)
    assert core.cm.metadata.labels == ARGO_LABELS
    assert core.cm.metadata.annotations == ARGO_ANNOTATIONS
    store.load()
    store.save(state)  # still kept on a second write
    assert core.cm.metadata.annotations == ARGO_ANNOTATIONS
