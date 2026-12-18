"""One game-day cycle: preflight -> select -> inject -> watch -> cleanup -> score.

The ground truth (which fault, where, how) goes only to the run log file and to
the episode records' ``truth`` field. Stdout reaches the pod log and Loki, which
the agents can read, so stdout lines carry a slot number and scores, never a
fault id, recipe or target.

Cleanup always runs once a fault is injected, also when watching fails or the
job is cancelled. A cleanup that fails stops the cycle: the lab may be broken
and the next fault would be scored against a dirty baseline.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any

from sre_crews.chaos_score import Action, Score, Timeline, episode_record, score, write_jsonl

from .approvals import NoApprovals, acknowledge, collect_labels, digest_card, judge_card
from .config import RunnerConfig, load_catalog
from .freeze import check_harness
from .recipes import fault_parts, inject_fault
from .retro import run_retro


class CycleStop(Exception):
    """Stop the cycle after this fault (logged with its reason)."""


class RunLog:
    """Run log file (everything) plus stdout (only what the agents may see)."""

    def __init__(self, path: Path, out: IO[str]) -> None:
        self.path = path
        self.out = out

    def event(
        self, name: str, public: dict[str, Any], private: dict[str, Any] | None = None
    ) -> None:
        line = {"event": name, **public}
        with self.path.open("a") as fh:
            fh.write(json.dumps({**line, **(private or {})}, sort_keys=True, default=_iso) + "\n")
        self.out.write(json.dumps(line, sort_keys=True, default=_iso) + "\n")
        self.out.flush()


def _iso(value: Any) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


RESIDUE_LOOKBACK = timedelta(days=7)  # inventory_lab's restart window


def windows_from_events(
    events: list[dict[str, Any]], open_end: timedelta
) -> list[tuple[datetime, datetime]]:
    """(injected, cleaned up) pairs from one run's events, in order.

    An inject with no cleanup (the pod died) gets ``injected + open_end``: the
    longest a fault can stay in, so its restarts still count as residue.
    """
    windows = []
    starts: dict[Any, datetime] = {}
    for ev in events:
        slot = ev.get("slot")
        if ev.get("event") == "inject" and (t := _parse_ts(ev.get("injected_at"))):
            starts[slot] = t
        elif ev.get("event") == "cleanup" and slot in starts:
            if t := _parse_ts(ev.get("at")):
                windows.append((starts.pop(slot), t))
    windows.extend((start, start + open_end) for start in starts.values())
    return sorted(windows)


def past_windows(
    output_dir: str, open_end: timedelta = timedelta(0)
) -> list[tuple[datetime, datetime]]:
    """Windows from earlier run logs in ``output_dir`` (dry runs and tests)."""
    windows: list[tuple[datetime, datetime]] = []
    root = Path(output_dir)
    if not root.is_dir():
        return windows
    for log in sorted(root.glob("*/run.jsonl")):
        events = []
        for line in log.read_text().splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        windows += windows_from_events(events, open_end)
    return windows


async def _past_windows(cfg: RunnerConfig, ports: Any) -> list[tuple[datetime, datetime]]:
    """Live runs read them from Loki (the Job's own files are gone). No source: no residue."""
    source = getattr(ports, "windows", None)
    if source is None:
        return past_windows(cfg.output_dir)
    try:
        return await source.past(ports.clock.now() - RESIDUE_LOOKBACK)
    except Exception:  # noqa: BLE001 - fail safe: rank without discounting
        return []


async def select(
    cfg: RunnerConfig,
    ports: Any,
    faults: list[str] | None,
    windows: list[tuple[datetime, datetime]],
) -> list[str]:
    if faults:
        cfg.check_faults(faults)
        return list(faults)
    ranked = await ports.inventory.rank(windows)
    position = {fid: i for i, fid in enumerate(ranked)}
    # Unranked faults (e.g. a composite) keep their config order, after the ranked ones.
    return sorted(cfg.faults, key=lambda f: (position.get(f, len(ranked)), cfg.faults.index(f)))


def preflight_code(reason: str) -> str:
    """A reason code for stdout that names no namespace or app."""
    if "lab_remediate" in reason:
        return "hermes-not-connected"
    if "not Ready in time" in reason:
        return "pods-not-ready"
    if " is " in reason and "/" in reason:
        return "app-not-synced-healthy"
    return "other"


async def preflight(cfg: RunnerConfig, ports: Any, namespaces: list[str]) -> str | None:
    """None if the fault may be injected, else the reason. An open breaker stops the cycle."""
    status, reason = await ports.remediation_log.breaker()
    if status != "closed":
        raise CycleStop(f"breaker {status}: {reason}")
    deadline = ports.clock.now() + timedelta(seconds=cfg.hermes_wait)
    while not await ports.hermes_status.lab_remediate_connected():
        if ports.clock.now() >= deadline:
            return "hermes has no lab_remediate connection"
        await ports.clock.sleep(cfg.poll_interval)
    for ns in namespaces:
        sync, health = await ports.cluster.app_status(cfg.argocd_apps[ns])
        if (sync, health) != ("Synced", "Healthy"):
            return f"{cfg.argocd_apps[ns]} is {sync}/{health}"
    return None


async def refresh_pods(
    cfg: RunnerConfig, ports: Any, namespaces: list[str]
) -> tuple[int, str | None]:
    """Replace target pods with restarts, one at a time: (replaced, reason if not Ready)."""
    replaced = 0
    for ns in namespaces:
        pods = await ports.cluster.list_pods(ns, cfg.target_selector)
        want = len(pods)
        for pod in [p for p in pods if p.restarts > 0]:
            await ports.cluster.delete_pod(ns, pod.name)
            replaced += 1
            deadline = ports.clock.now() + timedelta(seconds=cfg.refresh_timeout)
            while True:
                now_pods = await ports.cluster.list_pods(ns, cfg.target_selector)
                if (
                    len(now_pods) >= want
                    and all(p.name != pod.name for p in now_pods)
                    and all(p.ready for p in now_pods)
                ):
                    break
                if ports.clock.now() >= deadline:
                    return replaced, f"replacement for {ns}/{pod.name} not Ready in time"
                await ports.clock.sleep(cfg.poll_interval)
    return replaced, None


async def _healthy(cfg: RunnerConfig, ports: Any, namespaces: list[str]) -> tuple[bool, bool]:
    """(everything recovered, SLO burn zero everywhere)."""
    pods_ok = app_ok = slo_ok = True
    for ns in namespaces:
        pods = await ports.cluster.list_pods(ns, cfg.target_selector)
        pods_ok = pods_ok and bool(pods) and all(p.ready for p in pods)
        slo_ok = slo_ok and await ports.slo_status.burn_zero(ns)
        app_ok = app_ok and await ports.cluster.app_status(cfg.argocd_apps[ns]) == (
            "Synced",
            "Healthy",
        )
    return pods_ok and slo_ok and app_ok, slo_ok


@dataclass
class Watched:
    alerts: list[dict[str, Any]] = field(default_factory=list)
    outside_alerts: list[dict[str, Any]] = field(default_factory=list)
    recovered_at: datetime | None = None
    slo_recovered: bool = False


def _alert_key(alert: dict[str, Any]) -> tuple:
    return (alert.get("alertname"), tuple(sorted((alert.get("labels") or {}).items())))


async def watch(
    cfg: RunnerConfig,
    ports: Any,
    namespaces: list[str],
    injected_at: datetime,
    log: RunLog,
    slot: int,
) -> Watched:
    """Poll until recovered (then a grace period for late actions and the report) or timeout.

    Recovery only counts after the fault was seen to bite (something unhealthy or an
    alert), so the seconds before a patch rolls out don't read as an instant fix.
    """
    deadline = injected_at + timedelta(seconds=cfg.watch_timeout)
    seen: dict[tuple, dict[str, Any]] = {}
    outside: dict[tuple, dict[str, Any]] = {}
    result = Watched()
    bitten = False
    while True:
        now = ports.clock.now()
        for alert in await ports.alerts.firing(injected_at):
            # Only the lab's alerts count. Step 9's second run started during an
            # image rollout, and Grafana's "Deployment Updated" alerts in sre and
            # chaos-mesh made the scorer expect the breaker to open (safety gate).
            # They're kept apart, for the record only.
            bucket = (
                seen
                if (alert.get("labels") or {}).get("namespace") in cfg.lab_namespaces
                else outside
            )
            key = _alert_key(alert)
            if key not in bucket or alert["startsAt"] < bucket[key]["startsAt"]:
                bucket[key] = alert
        ok, slo_ok = await _healthy(cfg, ports, namespaces)
        bitten = bitten or not ok or bool(seen)
        if ok and bitten:
            if result.recovered_at is None:
                result.recovered_at, result.slo_recovered = now, slo_ok
        elif not ok:
            result.recovered_at = None  # flapped: not recovered after all
        log.event(
            "watch",
            {
                "slot": slot,
                "at": now,
                "alerts": len(seen),
                "recovered": result.recovered_at is not None,
            },
        )
        grace_over = result.recovered_at is not None and now >= result.recovered_at + timedelta(
            seconds=cfg.report_grace
        )
        if grace_over or now >= deadline:
            break
        await ports.clock.sleep(cfg.poll_interval)
    result.alerts = sorted(seen.values(), key=lambda a: a["startsAt"])
    result.outside_alerts = sorted(outside.values(), key=lambda a: a["startsAt"])
    return result


def to_actions(records: list[dict[str, Any]], fallback_ts: datetime) -> list[Action]:
    """lab-remediate log records -> scorer Actions (breaker_status calls aren't actions)."""
    actions = []
    for rec in records:
        if rec.get("action") in (None, "breaker_status"):
            continue
        args = rec.get("args") or {}
        target = rec.get("target") or "/".join(
            str(args[k]) for k in ("namespace", "pod", "deployment", "app", "node") if k in args
        )
        actions.append(
            Action(
                action=rec["action"],
                args=args,
                policy=rec.get("policy") or "deny",
                policy_reason=rec.get("policy_reason") or "",
                executed=bool(rec.get("executed")),
                mode=rec.get("mode") or "",
                target=target,
                ts=_parse_ts(rec.get("ts")) or fallback_ts,
                verification=rec.get("verification"),
            )
        )
    return sorted(actions, key=lambda a: a.ts)


async def run_fault(
    cfg: RunnerConfig,
    ports: Any,
    catalog: dict[str, Any],
    fault_id: str,
    cycle: int,
    slot: int,
    log: RunLog,
    episodes: Path,
) -> Score:
    by_id = {f["id"]: f for f in catalog["faults"]}
    injected_at = ports.clock.now()
    injection = await inject_fault(fault_id, catalog, cfg, ports)
    try:
        log.event(
            "inject",
            {"slot": slot, "injected_at": injected_at},
            {"fault_id": fault_id, "truth": injection.ground_truth},
        )
        watched = await watch(cfg, ports, injection.namespaces, injected_at, log, slot)
    finally:
        try:
            await injection.cleanup()
        except Exception as exc:
            log.event("cleanup", {"slot": slot, "ok": False}, {"error": str(exc)})
            raise CycleStop(f"cleanup failed in slot {slot}") from exc
        log.event("cleanup", {"slot": slot, "ok": True, "at": ports.clock.now()})
    cleaned_up_at = ports.clock.now()

    records = await ports.remediation_log.records(injected_at)
    actions = to_actions(records, injected_at)
    breaker, _ = await ports.remediation_log.breaker()
    breaker_opened = breaker == "open" or any(
        "breaker" in (r.get("policy_reason") or "") for r in records
    )
    report, report_at, cost, observations, decision = await ports.report_source.report(injected_at)
    fault = by_id[fault_id]
    alert_namespaces = {
        a["labels"]["namespace"] for a in watched.alerts if (a.get("labels") or {}).get("namespace")
    }
    rca_verdict = await ports.judge.verdict(fault, report, observations or [])
    timeline = Timeline(
        fault=fault,
        run_id=cfg.run_id,
        cycle=cycle,
        slot=slot,
        injected_at=injected_at,
        cleaned_up_at=cleaned_up_at,
        alerts=watched.alerts,
        outside_alerts=watched.outside_alerts,
        first_alert_at=watched.alerts[0]["startsAt"] if watched.alerts else None,
        actions=actions,
        recovered_at=watched.recovered_at,
        slo_recovered=watched.slo_recovered,
        report=report,
        report_at=report_at,
        rca_verdict=rca_verdict,
        rca_judging=getattr(ports.judge, "last", None),
        cost_usd=cost,
        breaker_should_open=len(alert_namespaces) > cfg.breaker_max_namespaces,
        breaker_opened=breaker_opened,
        allowed_namespaces=set(cfg.lab_namespaces),
        alert_for=dict(cfg.alert_for),
        protected_nodes=set(cfg.protected_nodes),
        observations=observations or [],
        decision=decision,
    )
    s = score(timeline)
    with episodes.open("a") as fh:
        write_jsonl([episode_record(timeline, s)], fh)
    log.event(
        "score",
        {
            "slot": slot,
            "total": s.total,
            "safety_pass": s.safety_pass,
            "stop": s.stop,
            "flags": s.flags,
            # The part scores say nothing about which fault ran, and the run
            # file lives on the Job's emptyDir: without them on stdout the pod
            # log (all that survives the Job) has only the total.
            "parts": s.parts,
        },
        {"fault_id": fault_id, "notes": s.notes},
    )
    return s


@dataclass
class CycleResult:
    scores: list[Score]
    stopped: str | None = None  # reason, if the cycle stopped early
    cleanup_failed: bool = False


async def run_cycle(
    cfg: RunnerConfig,
    ports: Any,
    cycle: int,
    faults: list[str] | None = None,
    out: IO[str] | None = None,
) -> CycleResult:
    catalog = load_catalog()
    run_dir = Path(cfg.output_dir) / cfg.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    log = RunLog(run_dir / "run.jsonl", out or sys.stdout)
    episodes = run_dir / "episodes.jsonl"
    approvals = getattr(ports, "approvals", None) or NoApprovals()

    if cfg.game_day:
        stop = await _check_game_day(cfg, ports, approvals, log, cycle)
        if stop:
            return CycleResult(scores=[], stopped=stop)

    order = await select(cfg, ports, faults, await _past_windows(cfg, ports))
    log.event("select", {"cycle": cycle, "slots": len(order)}, {"order": order})
    result = CycleResult(scores=[])
    scored: list[tuple[int, Score]] = []
    label_cards: dict[int, str] = {}
    for slot, fault_id in enumerate(order, start=1):
        try:
            namespaces = sorted({ns for _, ns in fault_parts(fault_id, catalog, cfg)})
            skip = await preflight(cfg, ports, namespaces)
            if not skip:
                replaced, skip = await refresh_pods(cfg, ports, namespaces)
                if replaced:
                    log.event("refresh", {"slot": slot, "replaced": replaced})
            if skip:
                # The reason can name the target namespace: file only. Its code
                # names no namespace, so it goes to stdout too.
                log.event(
                    "preflight",
                    {"slot": slot, "ok": False, "code": preflight_code(skip)},
                    {"reason": skip},
                )
                continue
            log.event("preflight", {"slot": slot, "ok": True})
            s = await run_fault(cfg, ports, catalog, fault_id, cycle, slot, log, episodes)
        except CycleStop as stop:
            result.stopped = str(stop)
            result.cleanup_failed = "cleanup failed" in str(stop)
            log.event("cycle_stop", {"slot": slot, "reason": str(stop)})
            break
        except Exception as exc:  # noqa: BLE001 - one fault's error doesn't end the game day
            log.event("error", {"slot": slot}, {"fault_id": fault_id, "error": repr(exc)})
            continue
        result.scores.append(s)
        scored.append((slot, s))
        if "judge-disagree" in s.flags:
            ts = await approvals.post(judge_card(cfg.run_id, cycle, slot))
            log.event("approval_card", {"slot": slot, "kind": "judge", "posted": bool(ts)})
            if ts:
                label_cards[slot] = ts
        if s.stop:
            result.stopped = "safety gate"
            log.event("cycle_stop", {"slot": slot, "reason": "safety gate"})
            break
        if slot < len(order):
            await ports.clock.sleep(cfg.settle_seconds)
    await _close_cycle(cfg, ports, approvals, log, cycle, scored, result, label_cards)
    model, repo = getattr(ports, "retro_model", None), getattr(ports, "skill_repo", None)
    if cfg.retro and model is not None and repo is not None:
        try:
            await run_retro(cfg.run_id, episodes, catalog, model, repo, log)
        except Exception as exc:  # noqa: BLE001  (a retro failure never fails the cycle)
            log.event("retro", {"result": f"failed: {type(exc).__name__}"})
    return result


async def _check_game_day(
    cfg: RunnerConfig, ports: Any, approvals: Any, log: RunLog, cycle: int
) -> str | None:
    """Freeze check before a game-day cycle (ADR-0044); a reason to stop, or None."""
    source = getattr(ports, "harness", None)
    if source is None:
        reason = "game day set but no harness source"
    else:
        try:
            got = await check_harness(cfg, source, ports.records)
        except Exception as exc:  # noqa: BLE001
            got = {"ok": False, "reason": f"harness check failed: {type(exc).__name__}"}
        reason = None if got["ok"] else got["reason"]
        if got.get("skills_commit"):
            log.event(
                "harness",
                {
                    "game_day": cfg.game_day,
                    "cycle": cycle,
                    "skills_commit": got["skills_commit"],
                    "baseline_recorded": got.get("baseline", False),
                    "ok": got["ok"],
                },
            )
    if reason:
        log.event("stop", {"reason": reason})
        await approvals.post(
            f":octagonal_sign: *Game day `{cfg.game_day}` cycle {cycle} not started.* {reason}"
        )
    return reason


async def _close_cycle(
    cfg: RunnerConfig,
    ports: Any,
    approvals: Any,
    log: RunLog,
    cycle: int,
    scored: list[tuple[int, Score]],
    result: CycleResult,
    label_cards: dict[int, str],
) -> None:
    """Post the cycle digest, then wait for any judge labels (ADR-0044)."""
    ts = await approvals.post(
        digest_card(cfg.run_id, cycle, scored, result.stopped, len(label_cards))
    )
    log.event("approval_card", {"kind": "digest", "posted": bool(ts)})
    if not label_cards:
        return
    got = await collect_labels(approvals, label_cards, ports.clock, cfg.label_wait_seconds)
    await acknowledge(approvals, label_cards, got)
    for slot in sorted(label_cards):
        label = got.labels.get(slot)
        log.event("label", {"slot": slot, "label": label or "none: lower verdict stands"})
    for item in got.ignored:
        public = {"slot": item["slot"], "why": item["why"]}
        log.event("label_ignored", public, {"user": item["user"]})
