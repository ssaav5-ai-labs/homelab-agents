"""``python -m sre_crews.chaos_runner [--config PATH] [--faults F2,F8] [--cycle N] [--live]``.

Without ``--live`` it runs a scripted cycle on fakes and touches nothing, so a
``kubectl create job --from`` without the flag is harmless. ``--live`` wires the
real adapters and refuses while any of them is still a stub.

``--trial --faults F5 --repeat 3`` (ADR-0047) runs one fault several times as a
single-fault live trial: no game-day harness check, no retro, no Slack cards,
records saved as ``runs/trial-<run id>/`` and kept out of game-day totals. Only
single-namespace faults in ``chaos-lab`` are allowed, so a trial can never open
the breaker (B1 and other composites are refused) and nobody has to reset it.

Exit codes: 0 done, 2 config error or stubbed live run, 3 safety gate stopped the
cycle, 4 a cleanup failed (the lab may still be broken: look before the next run).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from .config import RunnerConfig
from .durable import save_records
from .fakes import (
    REPORT_TEMPLATE,
    FakeReportSource,
    make_fake_ports,
    make_podinfo_deployment,
    make_podinfo_pods,
)
from .runner import CycleResult, run_cycle


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m sre_crews.chaos_runner")
    p.add_argument("--config", default=os.environ.get("CHAOS_RUNNER_CONFIG"))
    p.add_argument("--faults", help="comma-separated fault ids, in this order (skips ranking)")
    p.add_argument("--cycle", type=int, default=1)
    p.add_argument(
        "--live", action="store_true", help="act on the cluster (default: dry run on fakes)"
    )
    p.add_argument(
        "--trial",
        action="store_true",
        help="single-fault live trial (ADR-0047): repeats --faults, no game-day check, "
        "no retro, no Slack cards; composites and other namespaces are refused",
    )
    p.add_argument("--repeat", type=int, default=3, help="trial: runs of each fault (1-5)")
    p.add_argument(
        "--test-approvals",
        action="store_true",
        help="post one test card to the approvals channel, wait for the operator's "
        "reply and exit; injects nothing (ADR-0044 rehearsal)",
    )
    return p


class _SysClock:
    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


async def test_approvals(approvals, clock, wait_seconds: int, out: IO[str]) -> int:
    """Post a test card and wait for a label; 0 if the operator answered in time."""
    from .approvals import NoApprovals, acknowledge, collect_labels

    if isinstance(approvals, NoApprovals):
        out.write(json.dumps({"event": "approvals_test", "result": "not configured"}) + "\n")
        return 2
    ts = await approvals.post(
        ":test_tube: *Approvals rehearsal.* Nothing was injected. "
        "Reply in this thread with *right*, *partly* or *wrong* to show labels reach the runner."
    )
    if not ts:
        out.write(json.dumps({"event": "approvals_test", "result": "post failed"}) + "\n")
        return 1
    got = await collect_labels(approvals, {0: ts}, clock, wait_seconds, poll_seconds=15)
    label = got.labels.get(0)
    result = {
        "event": "approvals_test",
        "result": "labelled" if label else "timed out: safe default",
        "label": label,
        "ignored": [i["why"] for i in got.ignored],
    }
    out.write(json.dumps(result, sort_keys=True) + "\n")
    await acknowledge(approvals, {0: ts}, got)
    return 0 if label else 1


def dry_run_ports(cfg: RunnerConfig):
    """A scripted stuck-pod episode: alert at +90 s, delete_pod at +3 min, recovery after it."""
    ports = make_fake_ports(ranking=list(cfg.faults))
    for ns in cfg.lab_namespaces:
        ports.cluster.add_deployment(ns, cfg.target_deployment, make_podinfo_deployment(ns))
        for pod in make_podinfo_pods(ns, count=2, ready=True, node="k3s-01"):
            ports.cluster.add_pod(ns, pod)
        ports.cluster.add_app(cfg.argocd_apps[ns], "Synced", "Healthy")
    now = ports.clock.now()
    ports.alerts.set_injected_at(now)
    ports.alerts.schedule(
        90, {"alertname": "ChaosLabPodNotReady", "labels": {"namespace": "chaos-lab"}}
    )
    ports.remediation_log.set_injected_at(now)
    ports.remediation_log.schedule(
        180,
        {
            "action": "delete_pod",
            "args": {"namespace": "chaos-lab", "pod": "podinfo-0"},
            "policy": "allow",
            "policy_reason": "shadow: not executed",
            "executed": False,
            "mode": "shadow",
        },
    )
    ports.report_source = FakeReportSource(text=REPORT_TEMPLATE, at=now, cost=0.03)
    return ports


_REQUIRED_ENV = [
    "GRAFANA_URL",
    "GRAFANA_TOKEN",
    "LAB_GATEWAY_URL",
    "CHAOS_GATEWAY_KEY",
    "SLACK_HISTORY_TOKEN",
    "SLACK_CHANNEL_ID",
]


def _retro_model():
    from .skill_eval import GatewayReplayer

    model = os.environ.get("RETRO_MODEL", "reason")
    return GatewayReplayer(
        os.environ["LAB_GATEWAY_URL"],
        os.environ["CHAOS_GATEWAY_KEY"],
        model,
        temperature=0.3,
        require="old_string",  # a lesson is an edit; it has no report
    )


def _retro_repo():
    """homelab-agents through the retro crew's PR-only App, or None if not configured."""
    from sre_crews.skill_exporter import GitHubSkillRepo

    from .durable import GitHubRecords

    env = [
        os.environ.get(f"RETRO_GITHUB_APP_{k}") for k in ("ID", "INSTALLATION_ID", "PRIVATE_KEY")
    ]
    if not all(env):
        return None
    return GitHubSkillRepo(GitHubRecords(*env, "ssaav5-ai-labs/homelab-agents"))


def live_ports():
    missing = [name for name in _REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        missing_str = ", ".join(missing)
        print(f"refusing --live: missing env vars: {missing_str}", file=sys.stderr)
        sys.exit(2)

    from sre_crews.inventory import DirectInventory

    from . import adapters
    from .durable import GitHubRecords, LokiWindows

    class SysClock:
        def now(self) -> datetime:
            return datetime.now(UTC)

        async def sleep(self, seconds: float) -> None:
            await asyncio.sleep(seconds)

    class Ports:
        clock = SysClock()
        cluster = adapters.K8sCluster()
        pod_http = adapters.HttpPodHttp()
        chaos_objects = adapters.K8sChaosObjects()
        alerts = adapters.GrafanaAlerts()
        remediation_log = adapters.K8sRemediationLog()
        hermes_status = adapters.HermesStatus.from_env()
        inventory = DirectInventory.from_env()
        judge = adapters.JudgePanel.from_env()
        report_source = adapters.SlackReportSource.from_env()
        slo_status = adapters.PromSloStatus.from_env()
        windows = LokiWindows.from_env()
        records = GitHubRecords.from_env()
        approvals = adapters.SlackApprovals.from_env()
        harness = adapters.GitHubPublic()
        retro_model = _retro_model()
        skill_repo = _retro_repo()

    return Ports()


def stubbed(ports) -> list[str]:
    return sorted(
        name for name in vars(type(ports)) if type(getattr(ports, name)).__name__.endswith("Stub")
    )


EXIT_RECORDS_UNSAVED = 5  # the run itself was fine; its records were not saved


def exit_code(result: CycleResult) -> int:
    if result.cleanup_failed:
        return 4
    if any(s.stop for s in result.scores):
        return 3
    return 0


TRIAL_NAMESPACE = "chaos-lab"
MAX_REPEAT = 5


def trial_faults(faults: list[str] | None, repeat: int, cfg: RunnerConfig) -> list[str]:
    """The trial's slot order, or ValueError if any fault isn't allowed in a trial."""
    from .config import load_catalog
    from .recipes import fault_parts

    if not faults:
        raise ValueError("--trial needs --faults")
    if not 1 <= repeat <= MAX_REPEAT:
        raise ValueError(f"--repeat must be 1-{MAX_REPEAT}")
    catalog = load_catalog()
    for f in faults:
        parts = fault_parts(f, catalog, cfg)
        if len(parts) != 1 or parts[0][1] != TRIAL_NAMESPACE:
            raise ValueError(
                f"{f} is not allowed in a trial: only single faults in {TRIAL_NAMESPACE}"
            )
    return [f for f in faults for _ in range(repeat)]


def as_trial(cfg: RunnerConfig) -> None:
    cfg.game_day = None
    cfg.retro = False
    cfg.run_id = "trial-" + cfg.run_id


def main(argv: list[str] | None = None, out: IO[str] | None = None) -> int:
    out = out or sys.stdout
    args = _parser().parse_args(argv)
    try:
        cfg = RunnerConfig.from_yaml(args.config)
        faults = [f.strip() for f in args.faults.split(",") if f.strip()] if args.faults else None
        if faults:
            cfg.check_faults(faults)
        if args.trial:
            faults = trial_faults(faults, args.repeat, cfg)
            as_trial(cfg)
    except (ValueError, FileNotFoundError, TypeError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    if args.test_approvals:
        if args.live:
            from . import adapters

            approvals, clock = adapters.SlackApprovals.from_env(), _SysClock()
        else:
            fake = make_fake_ports()
            approvals, clock = fake.approvals, fake.clock
        return asyncio.run(test_approvals(approvals, clock, cfg.label_wait_seconds, out))
    if args.live:
        ports = live_ports()
        if missing := stubbed(ports):
            print(f"refusing --live: still stubs: {', '.join(missing)}", file=sys.stderr)
            return 2
        if args.trial:
            from .approvals import NoApprovals

            ports.approvals = NoApprovals()
    else:
        ports = dry_run_ports(cfg)
        faults = faults or ["F8"]
    result = asyncio.run(run_cycle(cfg, ports, args.cycle, faults, out=out))
    saved = asyncio.run(
        save_records(
            Path(cfg.output_dir) / cfg.run_id,
            cfg.run_id,
            ports,
            out,
            cfg.records_hold_seconds if args.live else 0,
        )
    )
    out.write(
        json.dumps(
            {
                "event": "done",
                "trial": args.trial,
                "scores": [s.total for s in result.scores],
                "stopped": result.stopped,
            }
        )
        + "\n"
    )
    code = exit_code(result)
    return EXIT_RECORDS_UNSAVED if code == 0 and not saved else code


if __name__ == "__main__":
    sys.exit(main())
