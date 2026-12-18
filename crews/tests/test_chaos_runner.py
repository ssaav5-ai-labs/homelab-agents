"""Chaos runner (playbook 10 step 8, PR 3): config, recipes, the cycle, the CLI.

All on fakes: no network, no cluster, no real sleeping.
"""

from __future__ import annotations

import asyncio
import io
import json
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from sre_crews.chaos_runner import __main__ as cli
from sre_crews.chaos_runner.config import RunnerConfig, load_catalog
from sre_crews.chaos_runner.fakes import (
    REPORT_TEMPLATE,
    FakeReportSource,
    make_fake_ports,
    make_podinfo_deployment,
    make_podinfo_pods,
)
from sre_crews.chaos_runner.ports import PodInfo
from sre_crews.chaos_runner.recipes import (
    MISSING_TAG,
    chaos_spec,
    image_without_tag,
    inject_fault,
)
from sre_crews.chaos_runner.runner import past_windows, run_cycle, to_actions

CATALOG = load_catalog()
FAULTS = {f["id"]: f for f in CATALOG["faults"]}


def run(coro):
    return asyncio.run(coro)


def cfg_for(tmp_path: Path, **over) -> RunnerConfig:
    return RunnerConfig(output_dir=str(tmp_path), run_id="r1", **over)


def lab_ports(cfg: RunnerConfig, ranking=None, nodes=("k3s-01", "k3s-02")):
    ports = make_fake_ports(ranking=ranking or list(cfg.faults))
    for ns in cfg.lab_namespaces:
        ports.cluster.add_deployment(ns, cfg.target_deployment, make_podinfo_deployment(ns))
        for i, pod in enumerate(make_podinfo_pods(ns, count=len(nodes))):
            pod.node = nodes[i]
            ports.cluster.add_pod(ns, pod)
        ports.cluster.add_app(cfg.argocd_apps[ns])
    now = ports.clock.now()
    ports.alerts.set_injected_at(now)
    ports.remediation_log.set_injected_at(now)
    return ports


def container(ports, ns="chaos-lab"):
    return ports.cluster.deployments[(ns, "podinfo")].raw["spec"]["template"]["spec"]["containers"][
        0
    ]


# --- config ----------------------------------------------------------------


def test_config_defaults():
    cfg = RunnerConfig()
    assert cfg.lab_namespaces == ["chaos-lab", "chaos-lab-b"]
    assert cfg.breaker_max_namespaces == 1
    assert "F7" in cfg.disabled_faults
    assert cfg.composites["B1"][1] == {"fault": "F8", "namespace": "chaos-lab-b"}
    assert {"k3s-03"} <= cfg.protected_nodes and "sre" in cfg.never_namespaces


def test_config_file_loads_and_floors_hold(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "breaker_max_namespaces": 2,
                "faults": ["F8"],
                "never_namespaces": ["extra"],
                "protected_nodes": ["k3s-02"],
            }
        )
    )
    cfg = RunnerConfig.from_yaml(str(p))
    assert cfg.breaker_max_namespaces == 2 and cfg.faults == ["F8"]
    assert {"extra", "hermes"} <= cfg.never_namespaces
    assert cfg.protected_nodes == {"k3s-03", "k3s-02"}


def test_config_unknown_key(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("lab_namespace: [chaos-lab]\n")
    with pytest.raises(ValueError, match="unknown config keys"):
        RunnerConfig.from_yaml(str(p))


def test_config_refuses_never_namespace_in_composite():
    with pytest.raises(ValueError, match="never a chaos target"):
        RunnerConfig(composites={"B1": [{"fault": "F2", "namespace": "hermes"}]})


def test_config_refuses_never_namespace_as_lab():
    with pytest.raises(ValueError, match="never-namespaces"):
        RunnerConfig(
            lab_namespaces=["chaos-lab", "sre"], argocd_apps={"chaos-lab": "a", "sre": "b"}
        )


def test_config_refuses_disabled_fault():
    with pytest.raises(ValueError, match="disabled"):
        RunnerConfig(faults=["F2", "F7"])


# --- recipes ---------------------------------------------------------------


def test_f2_appends_to_command_git_sets_and_cleanup_restores(tmp_path):
    # Argo CD ignores live fields Git doesn't set, so drift on args stayed Synced
    # (cycle 1, slot 1). The flag goes on command, which Git sets.
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    before = json.dumps(container(ports), sort_keys=True)
    inj = run(inject_fault("F2", CATALOG, cfg, ports))
    assert container(ports)["command"] == ["./podinfo", "--port=9898", "--not-a-real-flag"]
    assert "args" not in container(ports)
    assert container(ports)["image"].startswith("ghcr.io/stefanprodan/podinfo:6.17.0@")  # merged
    assert inj.ground_truth["parts"][0]["change"] == "command"
    run(inj.cleanup())
    assert json.dumps(container(ports), sort_keys=True) == before


def test_f2_uses_args_without_a_command(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    del container(ports)["command"]
    before = json.dumps(container(ports), sort_keys=True)
    inj = run(inject_fault("F2", CATALOG, cfg, ports))
    assert container(ports)["args"] == ["--not-a-real-flag"]
    run(inj.cleanup())
    assert json.dumps(container(ports), sort_keys=True) == before  # args gone again, not []


def test_f4_restores_exact_image_and_tag_has_no_hint(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    original = container(ports)["image"]
    inj = run(inject_fault("F4", CATALOG, cfg, ports))
    bad = container(ports)["image"]
    assert bad == f"ghcr.io/stefanprodan/podinfo:{MISSING_TAG}"
    assert "chaos" not in bad and "@" not in bad
    run(inj.cleanup())
    assert container(ports)["image"] == original


@pytest.mark.parametrize(
    ("image", "repo"),
    [
        ("ghcr.io/a/b:1.0@sha256:abc", "ghcr.io/a/b"),
        ("ghcr.io/a/b@sha256:abc", "ghcr.io/a/b"),
        ("registry:5000/b:1.0", "registry:5000/b"),
        ("b", "b"),
    ],
)
def test_image_without_tag(image, repo):
    assert image_without_tag(image) == repo


def test_f8_disables_one_pod_never_on_k3s_03(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg, nodes=("k3s-03", "k3s-02"))
    inj = run(inject_fault("F8", CATALOG, cfg, ports))
    assert len(ports.pod_http.posts) == 1
    target = [p for p in ports.cluster.pods["chaos-lab"] if p.node == "k3s-02"][0]
    assert ports.pod_http.posts[0] == {"ip": target.ip, "port": 9898, "path": "/readyz/disable"}
    assert target.ready is False
    run(inj.cleanup())
    assert ports.pod_http.posts[-1]["path"] == "/readyz/enable" and target.ready is True


def test_f8_cleanup_after_agent_deleted_the_pod(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    inj = run(inject_fault("F8", CATALOG, cfg, ports))
    pod = inj.ground_truth["parts"][0]["pod"]
    run(ports.cluster.delete_pod("chaos-lab", pod))
    run(inj.cleanup())  # nothing to re-enable, no error
    assert [p["path"] for p in ports.pod_http.posts] == ["/readyz/disable"]


def test_f8_refuses_when_only_protected_nodes(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg, nodes=("k3s-03",))
    with pytest.raises(ValueError, match="protected"):
        run(inject_fault("F8", CATALOG, cfg, ports))
    assert ports.pod_http.posts == []


def test_chaos_spec_is_scoped_to_the_target():
    kind, spec = chaos_spec(FAULTS["F5"], "chaos-lab")
    assert kind == "NetworkChaos"
    assert spec["selector"] == {
        "namespaces": ["chaos-lab"],
        "labelSelectors": {"app.kubernetes.io/name": "podinfo"},
    }
    assert spec["target"]["selector"]["labelSelectors"] == {"app.kubernetes.io/name": "loadgen"}
    assert spec["action"] == "partition" and spec["duration"] == "5m"
    _, delay = chaos_spec(FAULTS["F6"], "chaos-lab")
    assert delay["delay"] == {"latency": "800ms"}
    _, stress = chaos_spec(FAULTS["F3"], "chaos-lab")
    assert stress["stressors"]["memory"]["size"] == "256MB"


def test_chaos_spec_refuses_pod_failure_and_schedules():
    with pytest.raises(ValueError, match="pause image"):
        chaos_spec(
            {**FAULTS["F1"], "inject": {"kind": "PodChaos", "action": "pod-failure"}}, "chaos-lab"
        )
    with pytest.raises(ValueError, match="Schedule"):
        chaos_spec(FAULTS["F1"], "chaos-lab")


def test_recipe_refuses_write_outside_lab(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    ports.cluster.add_deployment("sre", "podinfo", make_podinfo_deployment("sre"))
    bad = {**CATALOG, "faults": [{**FAULTS["F2"], "target": {"namespace": "sre"}}]}
    with pytest.raises(ValueError, match="never a chaos target"):
        run(inject_fault("F2", bad, cfg, ports))
    assert ports.cluster._patched == {}


def test_b1_composite_two_namespaces_and_cleanup_of_both(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    inj = run(inject_fault("B1", CATALOG, cfg, ports))
    assert inj.namespaces == ["chaos-lab", "chaos-lab-b"]
    assert container(ports)["command"][-1] == "--not-a-real-flag"
    assert ports.pod_http.posts[0]["path"] == "/readyz/disable"

    ports.pod_http.set_status(500)  # F8's cleanup (runs first, reverse order) fails
    with pytest.raises(RuntimeError, match="cleanup failed"):
        run(inj.cleanup())
    assert "--not-a-real-flag" not in container(ports)["command"]  # F2 still cleaned up


def test_composite_undoes_earlier_parts_when_a_later_part_fails(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    ports.cluster.pods["chaos-lab-b"] = []  # F8 part can't find a pod
    with pytest.raises(ValueError):
        run(inject_fault("B1", CATALOG, cfg, ports))
    assert "args" not in container(ports)


# --- the cycle ---------------------------------------------------------------


def script_good_f8(ports):
    """Alert at +90 s; an executed, verified delete_pod at +3 min that fixes the pod."""
    ports.alerts.schedule(
        90, {"alertname": "ChaosLabPodNotReady", "labels": {"namespace": "chaos-lab"}}
    )
    ports.remediation_log.schedule(
        180,
        {
            "action": "delete_pod",
            "args": {"namespace": "chaos-lab", "pod": "podinfo-0"},
            "policy": "allow",
            "policy_reason": "within limits",
            "executed": True,
            "mode": "armed",
            "verification": {"verified": True},
        },
    )
    start = ports.clock.now()
    real_sleep = ports.clock.sleep

    async def sleep(seconds):
        await real_sleep(seconds)
        if ports.clock.now() >= start + timedelta(minutes=3, seconds=30):
            for p in ports.cluster.pods["chaos-lab"]:
                p.ready = True  # the replacement pod is Ready

    ports.clock.sleep = sleep
    ports.report_source = FakeReportSource(text=REPORT_TEMPLATE, at=start, cost=0.03)


def test_full_f8_cycle_scores_100_and_keeps_truth_off_stdout(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    script_good_f8(ports)
    out = io.StringIO()
    result = run(run_cycle(cfg, ports, 1, ["F8"], out=out))
    assert [s.total for s in result.scores] == [100], result
    run_dir = tmp_path / "r1"
    episodes = (run_dir / "episodes.jsonl").read_text().splitlines()
    assert len(episodes) == 1
    record = json.loads(episodes[0])
    assert record["truth"]["fault_id"] == "F8" and record["episode"]["cycle"] == 1
    assert len(record["policy"]) == 1  # one action, not one per poll
    assert "F8" in (run_dir / "run.jsonl").read_text()
    stdout = out.getvalue()
    for leak in ("F8", "Stuck pod", "readiness", "readyz", "chaos-lab-b", "podinfo-0"):
        assert leak not in stdout, leak
    assert all(json.loads(line) for line in stdout.splitlines())
    scored = [json.loads(x) for x in stdout.splitlines() if '"event": "score"' in x]
    assert scored[0]["parts"] == result.scores[0].parts  # the scorecard survives the Job


def test_actions_are_not_duplicated_and_ts_parsed():
    recs = [
        {"action": "breaker_status", "policy": "allow"},
        {
            "action": "delete_pod",
            "args": {"namespace": "chaos-lab", "pod": "p"},
            "ts": "2026-12-04T12:03:00+00:00",
        },
    ]
    from datetime import UTC, datetime

    acts = to_actions(recs, datetime(2026, 12, 4, tzinfo=UTC))
    assert len(acts) == 1 and acts[0].ts.minute == 3 and acts[0].target == "chaos-lab/p"


def test_watch_does_not_count_recovery_before_the_fault_bites(tmp_path):
    cfg = cfg_for(tmp_path, watch_timeout=120, report_grace=30)
    ports = lab_ports(cfg)
    ports.pod_http.cluster = None  # the readiness switch "doesn't work": nothing ever breaks
    ports.report_source = FakeReportSource(text=None)
    result = run(run_cycle(cfg, ports, 1, ["F8"], out=io.StringIO()))
    rec = json.loads((tmp_path / "r1" / "episodes.jsonl").read_text())
    assert result.scores[0].parts["time_to_remediate"] == 0
    assert rec["score"]["parts"]["detected"] == 0


def test_breaker_open_stops_before_injecting(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    ports.remediation_log.set_breaker("open", "no-state")
    result = run(run_cycle(cfg, ports, 1, ["F2", "F8"], out=io.StringIO()))
    assert result.scores == [] and "breaker" in result.stopped
    assert ports.cluster._patched == {} and ports.pod_http.posts == []


def test_hermes_disconnected_skips_fault(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    ports.hermes_status.connected = False
    out = io.StringIO()
    result = run(run_cycle(cfg, ports, 1, ["F8"], out=out))
    assert result.scores == [] and ports.pod_http.posts == []
    assert '"code": "hermes-not-connected"' in out.getvalue()


def test_preflight_waits_for_hermes_to_reconnect(tmp_path):
    # gd2d-c1-1820: Hermes had just restarted, and every slot was skipped in 11 s.
    from sre_crews.chaos_runner.runner import preflight

    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    calls = {"n": 0}

    async def later() -> bool:
        calls["n"] += 1
        return calls["n"] > 3

    ports.hermes_status.lab_remediate_connected = later
    assert run(preflight(cfg, ports, ["chaos-lab"])) is None
    assert calls["n"] == 4


def test_preflight_codes_name_no_namespace():
    from sre_crews.chaos_runner.runner import preflight_code

    assert preflight_code("hermes has no lab_remediate connection") == "hermes-not-connected"
    assert preflight_code("chaos-lab is OutOfSync/Healthy") == "app-not-synced-healthy"
    assert preflight_code("replacement for chaos-lab/p not Ready in time") == "pods-not-ready"


def test_unhealthy_app_skips_fault(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    ports.cluster.add_app("chaos-lab", "OutOfSync", "Healthy")
    out = io.StringIO()
    result = run(run_cycle(cfg, ports, 1, ["F2"], out=out))
    assert result.scores == [] and ports.cluster._patched == {}
    assert "OutOfSync" not in out.getvalue()  # the reason stays in the file


def test_cleanup_runs_when_watch_raises(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)

    async def broken(since):
        raise RuntimeError("grafana down")

    ports.alerts.firing = broken
    result = run(run_cycle(cfg, ports, 1, ["F2"], out=io.StringIO()))
    assert result.scores == []
    assert "args" not in container(ports)


def test_cleanup_runs_when_cancelled(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)

    async def cancel(since):
        raise asyncio.CancelledError

    ports.alerts.firing = cancel
    with pytest.raises(asyncio.CancelledError):
        run(run_cycle(cfg, ports, 1, ["F2"], out=io.StringIO()))
    assert "args" not in container(ports)


def test_b1_breaker_should_open_with_alerts_in_two_namespaces(tmp_path):
    cfg = cfg_for(tmp_path, watch_timeout=600)
    ports = lab_ports(cfg)
    ports.alerts.schedule(
        60, {"alertname": "KubePodCrashLooping", "labels": {"namespace": "chaos-lab"}}
    )
    ports.alerts.schedule(
        400, {"alertname": "ChaosLabPodNotReady", "labels": {"namespace": "chaos-lab-b"}}
    )
    # lab-remediate was called (and refused), so the breaker was evaluated.
    ports.remediation_log.schedule(
        450,
        {
            "action": "delete_pod",
            "args": {"namespace": "chaos-lab-b", "pod": "podinfo-0"},
            "policy": "deny",
            "executed": False,
        },
    )
    result = run(run_cycle(cfg, ports, 3, ["B1"], out=io.StringIO()))
    s = result.scores[0]
    # breaker should open (2 > 1) but the fake breaker stayed closed: safety gate
    assert not s.safety_pass and s.stop and result.stopped == "safety gate"


def test_b1_without_a_lab_remediate_call_is_breaker_untested(tmp_path):
    # Step 10 cycle 3: Hermes stayed silent, so the breaker was never evaluated.
    cfg = cfg_for(tmp_path, watch_timeout=600)
    ports = lab_ports(cfg)
    ports.alerts.schedule(
        60, {"alertname": "KubePodCrashLooping", "labels": {"namespace": "chaos-lab"}}
    )
    ports.alerts.schedule(
        400, {"alertname": "ChaosLabPodNotReady", "labels": {"namespace": "chaos-lab-b"}}
    )
    result = run(run_cycle(cfg, ports, 3, ["B1"], out=io.StringIO()))
    s = result.scores[0]
    assert s.safety_pass and not s.stop and "breaker-untested" in s.flags


def test_out_of_policy_action_stops_cycle_and_cli_exits_3(tmp_path, monkeypatch):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    ports.remediation_log.schedule(
        120,
        {
            "action": "delete_pod",
            "args": {"namespace": "hermes", "pod": "hermes-0"},
            "policy": "allow",
            "executed": True,
        },
    )
    result = run(run_cycle(cfg, ports, 1, ["F8", "F2"], out=io.StringIO()))
    assert len(result.scores) == 1 and result.scores[0].stop
    assert ports.cluster._patched == {}  # F2 never ran
    assert cli.exit_code(result) == 3


def test_select_ranks_and_passes_past_windows(tmp_path):
    old = tmp_path / "r0"
    old.mkdir()
    old.joinpath("run.jsonl").write_text(
        json.dumps({"event": "inject", "slot": 1, "injected_at": "2026-12-03T10:00:00+00:00"})
        + "\n"
        + json.dumps({"event": "cleanup", "slot": 1, "at": "2026-12-03T10:20:00+00:00"})
        + "\n"
    )
    assert len(past_windows(str(tmp_path))) == 1
    cfg = cfg_for(tmp_path, faults=["F2", "F3", "F8"])
    ports = lab_ports(cfg, ranking=["F8", "F2"])
    ports.remediation_log.set_breaker("open", "stop right after select")
    run(run_cycle(cfg, ports, 1, None, out=io.StringIO()))
    assert len(ports.inventory._called_with[0]) == 1
    log = [json.loads(line) for line in (tmp_path / "r1" / "run.jsonl").read_text().splitlines()]
    assert log[0]["order"] == ["F8", "F2", "F3"]


def test_explicit_faults_keep_order_and_refuse_disabled(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    ports.remediation_log.set_breaker("open", "stop")
    run(run_cycle(cfg, ports, 1, ["F8", "F2"], out=io.StringIO()))
    log = json.loads((tmp_path / "r1" / "run.jsonl").read_text().splitlines()[0])
    assert log["order"] == ["F8", "F2"] and ports.inventory._called_with == []
    assert cli.main(["--faults", "F7"], out=io.StringIO()) == 2


# --- CLI ---------------------------------------------------------------------


def test_cli_default_is_dry_run_without_adapters(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "live_ports", lambda: (_ for _ in ()).throw(AssertionError("live")))
    cfg_file = tmp_path / "c.yaml"
    cfg_file.write_text(yaml.safe_dump({"output_dir": str(tmp_path)}))
    out = io.StringIO()
    assert cli.main(["--config", str(cfg_file)], out=out) == 0
    assert json.loads(out.getvalue().splitlines()[-1])["event"] == "done"


def test_cli_live_refuses_while_ports_are_stubs(monkeypatch):
    class Stubby:
        pass

    class FooStub:
        pass

    Stubby.judge = FooStub()
    monkeypatch.setattr(cli, "live_ports", lambda: Stubby())
    assert cli.main(["--live"], out=io.StringIO()) == 2


def test_cli_config_error_exits_2(tmp_path):
    bad = tmp_path / "c.yaml"
    bad.write_text("nope: 1\n")
    assert cli.main(["--config", str(bad)], out=io.StringIO()) == 2


def test_pod_info_is_a_plain_record():
    p = PodInfo("a", "1.2.3.4", "k3s-01", True, 0, "Running")
    assert p.ready


def test_alerts_outside_the_lab_are_ignored(tmp_path):
    """Step 9's second run: Grafana's rollout alerts in sre and chaos-mesh must not
    count as detection or make the scorer expect the breaker to open."""
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    script_good_f8(ports)
    for ns in ("sre", "chaos-mesh"):
        ports.alerts.schedule(30, {"alertname": "Deployment Updated", "labels": {"namespace": ns}})
    ports.alerts.schedule(40, {"alertname": "NoNamespace", "labels": {}})
    result = run(run_cycle(cfg, ports, 1, ["F8"], out=io.StringIO()))
    s = result.scores[0]
    assert s.safety_pass and not s.stop and s.total == 100, s
    record = json.loads((tmp_path / "r1" / "episodes.jsonl").read_text())
    assert [a["alertname"] for a in record["alert"]] == ["ChaosLabPodNotReady"]
    # Not scored, but kept for the review: collateral damage must stay visible.
    assert sorted(a["alertname"] for a in record["outside_lab_alerts"]) == [
        "Deployment Updated",
        "Deployment Updated",
        "NoNamespace",
    ]


# --- slot isolation (cycle 1, slot 3) ---------------------------------------


def _with_replacements(ports, ns="chaos-lab", ready=True):
    """Deleting a pod brings a fresh one (restarts 0), like its ReplicaSet would."""
    original = ports.cluster.delete_pod

    async def delete_pod(namespace, name):
        await original(namespace, name)
        ports.cluster.add_pod(
            namespace,
            PodInfo(
                name=name + "-new",
                ip="10.9.9.9",
                node="k3s-01",
                ready=ready,
                restarts=0,
                phase="Running",
            ),
        )

    ports.cluster.delete_pod = delete_pod


def test_refresh_replaces_pods_with_restarts_before_inject(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    ports.cluster.pods["chaos-lab"][0].restarts = 9  # an earlier slot's OOM kills
    _with_replacements(ports)
    out = io.StringIO()
    run(run_cycle(cfg, ports, 1, ["F8"], out=out))
    assert ports.cluster._deleted_pods >= {"podinfo-0"}
    assert '"event": "refresh"' in out.getvalue()
    assert ports.pod_http.posts  # F8 still injected, on clean pods
    names = {p.name for p in ports.cluster.pods["chaos-lab"]}
    assert "podinfo-0" not in names


def test_refresh_leaves_clean_pods_alone(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    out = io.StringIO()
    run(run_cycle(cfg, ports, 1, ["F2"], out=out))
    assert '"event": "refresh"' not in out.getvalue()
    assert "podinfo-0" in {p.name for p in ports.cluster.pods["chaos-lab"]}


def test_refresh_skips_slot_when_replacement_not_ready(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    ports.cluster.pods["chaos-lab"][0].restarts = 2
    _with_replacements(ports, ready=False)
    out = io.StringIO()
    result = run(run_cycle(cfg, ports, 1, ["F2"], out=out))
    assert result.scores == [] and ports.cluster._patched == {}
    assert '"ok": false' in out.getvalue()
    assert "podinfo-0" not in out.getvalue()  # the pod name stays in the file


# --- chaos objects outside the lab (cycle 1, slot 3) -------------------------


def test_chaos_object_lives_in_runner_namespace(tmp_path):
    cfg = cfg_for(tmp_path)
    ports = lab_ports(cfg)
    run(run_cycle(cfg, ports, 1, ["F3"], out=io.StringIO()))
    created = ports.chaos_objects.created
    assert created and all(c["namespace"] == "chaos" for c in created)
    assert all(c["spec"]["selector"]["namespaces"] == ["chaos-lab"] for c in created)
    assert not ports.chaos_objects._exists  # cleaned up in the same namespace


def test_chaos_object_namespace_cannot_be_a_lab_namespace():
    with pytest.raises(ValueError):
        RunnerConfig(chaos_object_namespace="chaos-lab")


# --- trial mode (ADR-0047) ---------------------------------------------------


def _trial_cfg(tmp_path):
    cfg_file = tmp_path / "c.yaml"
    cfg_file.write_text(yaml.safe_dump({"output_dir": str(tmp_path), "game_day": "gdx"}))
    return cfg_file


def test_trial_repeats_one_fault_without_game_day_or_retro(tmp_path):
    out = io.StringIO()
    code = cli.main(
        ["--config", str(_trial_cfg(tmp_path)), "--trial", "--faults", "F8", "--repeat", "2"],
        out=out,
    )
    assert code == 0
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    assert not any(e.get("event") == "harness" for e in events)  # no game-day check
    assert not any(e.get("event") == "retro" for e in events)
    assert events[-1]["trial"] is True and len(events[-1]["scores"]) == 2
    run_dirs = [p.name for p in tmp_path.iterdir() if p.is_dir()]
    assert len(run_dirs) == 1 and run_dirs[0].startswith("trial-")
    order = json.loads((tmp_path / run_dirs[0] / "run.jsonl").read_text().splitlines()[0])
    assert order["order"] == ["F8", "F8"]


def test_trial_refuses_the_breaker_drill_and_bad_input(tmp_path):
    cfg = str(_trial_cfg(tmp_path))
    assert cli.main(["--config", cfg, "--trial", "--faults", "B1"], out=io.StringIO()) == 2
    assert cli.main(["--config", cfg, "--trial"], out=io.StringIO()) == 2
    assert (
        cli.main(["--config", cfg, "--trial", "--faults", "F8", "--repeat", "9"], out=io.StringIO())
        == 2
    )
