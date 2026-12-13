import asyncio
import json

import pytest

from sre_crews import lab_actions, lab_remediate


def test_validate_restart_refuses_unknown_namespace():
    assert (
        lab_actions.validate_restart("hermes", "litellm", {"llm-gateway", "monitoring"}, set())
        == "namespace 'hermes' is not allowed"
    )


def test_validate_restart_refuses_denied_workload():
    assert (
        lab_actions.validate_restart(
            "llm-gateway", "postgres", {"llm-gateway"}, {("llm-gateway", "postgres")}
        )
        == "deployment 'llm-gateway/postgres' is denied"
    )


def test_validate_restart_allows_allowed_workload():
    assert (
        lab_actions.validate_restart(
            "monitoring", "alloy-operator", {"llm-gateway", "monitoring"}, set()
        )
        is None
    )


def test_denied_workloads_parses_env(monkeypatch):
    monkeypatch.setenv("DENIED_WORKLOADS", "llm-gateway/postgres, llm-gateway/litellm")
    assert lab_actions.denied_workloads() == {
        ("llm-gateway", "postgres"),
        ("llm-gateway", "litellm"),
    }


def test_restart_workload_refuses_before_api_call(monkeypatch):
    async def would_call_api(namespace, deployment):
        raise AssertionError("restart_workload reached the API for a refused request")

    monkeypatch.setattr(lab_actions, "_do_restart", would_call_api)
    monkeypatch.setenv("ALLOWED_NAMESPACES", "llm-gateway,monitoring")

    async def scenario() -> str:
        return await lab_actions.restart_workload("hermes", "litellm", "test")

    assert asyncio.run(scenario()) == "namespace 'hermes' is not allowed"


def test_restart_workload_refuses_denied_workload_before_api_call(monkeypatch):
    async def would_call_api(namespace, deployment):
        raise AssertionError("restart_workload reached the API for a denied workload")

    monkeypatch.setattr(lab_actions, "_do_restart", would_call_api)
    monkeypatch.setenv("ALLOWED_NAMESPACES", "llm-gateway,monitoring")
    monkeypatch.setenv("DENIED_WORKLOADS", "llm-gateway/postgres")

    async def scenario() -> str:
        return await lab_actions.restart_workload("llm-gateway", "postgres", "test")

    assert asyncio.run(scenario()) == "deployment 'llm-gateway/postgres' is denied"


def test_tool_and_annotations():
    listed = asyncio.run(lab_actions.mcp.list_tools())
    by_name = {t.name: t for t in listed}
    assert set(by_name) == {"restart_workload", "reset_breaker"}
    for name in by_name:
        assert by_name[name].annotations.destructiveHint is True
        assert by_name[name].annotations.readOnlyHint is not True


# --------------------------------------------------------------------------- reset_breaker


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
    """lab-remediate's state ConfigMap, with resourceVersion checks."""

    def __init__(self, data=None, exists=True):
        self.cm = _CM(data, "1", dict(ARGO_LABELS), dict(ARGO_ANNOTATIONS)) if exists else None

    def read_namespaced_config_map(self, name, namespace):
        assert (name, namespace) == ("lab-remediate-state", "sre")
        if self.cm is None:
            raise RuntimeError("(404) Not Found")
        return self.cm

    def replace_namespaced_config_map(self, name, namespace, body):
        if self.cm is None:
            raise RuntimeError("(404) Not Found")
        if body.metadata.resource_version != self.cm.metadata.resource_version:
            raise RuntimeError("(409) Conflict")
        rv = str(int(self.cm.metadata.resource_version) + 1)
        self.cm = _CM(body.data, rv, body.metadata.labels, body.metadata.annotations)
        return self.cm

    def state(self):
        return lab_remediate.State.from_json(self.cm.data["state"])


def store_for(core):
    store = object.__new__(lab_remediate.K8sStore)
    store.core = core
    store._resource_version = None
    store._labels = store._annotations = None
    return store


def open_state():
    return lab_remediate.State(
        breaker="open",
        breaker_reason="rate-limit: chaos-lab/podinfo",
        breaker_since=1.0,
        failed_verifications=2,
        history=[{"ts": 1.0, "action": "delete_pod", "target": "chaos-lab/podinfo"}],
    )


def test_reset_closes_and_keeps_history():
    core = FakeCoreV1({"state": open_state().to_json()})
    result = lab_actions.close_breaker(store_for(core), "looked at the drill")
    state = core.state()
    assert state.breaker == "closed"
    assert state.breaker_reason == "reset by human: looked at the drill"
    assert state.failed_verifications == 0
    assert state.history == open_state().history
    assert result["previous_breaker"] == "open"
    assert result["previous_reason"] == "rate-limit: chaos-lab/podinfo"
    assert result["history_kept"] == 1


def test_reset_from_no_state_writes_fresh_closed_state():
    core = FakeCoreV1(data=None)
    result = lab_actions.close_breaker(store_for(core), "first reset after install")
    assert core.state().breaker == "closed"
    assert core.state().history == []
    assert (result["previous_breaker"], result["previous_reason"]) == ("open", "no-state")


def test_reset_needs_a_reason():
    core = FakeCoreV1({"state": open_state().to_json()})
    with pytest.raises(ValueError):
        lab_actions.close_breaker(store_for(core), "  ")
    assert core.state().breaker == "open"


def test_reset_loses_a_race_instead_of_overwriting():
    """lab-remediate writes between our load and save: 409, nothing overwritten."""
    core = FakeCoreV1({"state": open_state().to_json()})

    class RacingStore:
        def __init__(self):
            self.inner = store_for(core)

        def load(self):
            state = self.inner.load()
            other = store_for(core)
            other.load()
            other.save(open_state())  # lab-remediate's concurrent write
            return state

        def save(self, state):
            self.inner.save(state)

    with pytest.raises(RuntimeError, match="409"):
        lab_actions.close_breaker(RacingStore(), "race")
    assert core.state().breaker == "open"


def test_reset_breaker_tool_reports_errors_without_raising(monkeypatch):
    monkeypatch.setattr(lab_actions, "get_store", lambda: store_for(FakeCoreV1(exists=False)))
    out = asyncio.run(lab_actions.reset_breaker("cm missing"))
    assert out.startswith("error:") and "404" in out


def test_reset_breaker_tool_returns_json(monkeypatch):
    core = FakeCoreV1({"state": open_state().to_json()})
    monkeypatch.setattr(lab_actions, "get_store", lambda: store_for(core))
    out = json.loads(asyncio.run(lab_actions.reset_breaker("ok")))
    assert out["breaker"] == "closed"


def test_reset_keeps_configmap_labels_and_annotations():
    core = FakeCoreV1({"state": open_state().to_json()})
    lab_actions.close_breaker(store_for(core), "keep metadata")
    assert core.cm.metadata.labels == ARGO_LABELS
    assert core.cm.metadata.annotations == ARGO_ANNOTATIONS
