# ruff: noqa: E501  (inline CSS, SVG and HTML templates read better unwrapped)
"""A real incident (game day cycle 3, fault F2) as RCA input, for tests and previews."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sre_crews.rca_report import Action, Event, FollowUp, Past, Rca, Series


def t(hms: str, day: int = 6) -> datetime:
    h, m, s = (int(x) for x in hms.split(":"))
    return datetime(2026, 12, day, h, m, s, tzinfo=UTC)


def _minutes(start: str, values: list[float]) -> list[tuple[datetime, float]]:
    t0 = t(start)
    return [(t0 + timedelta(minutes=i), v) for i, v in enumerate(values)]


def sample_rca() -> Rca:
    return Rca(
        id="RCA-20261206-2100-podinfo",
        title="podinfo crash-looped after an unreviewed change to its start command",
        namespace="chaos-lab",
        service="podinfo",
        severity="warning",
        status="Resolved",
        started_at=t("21:02:00"),
        detected_at=t("21:08:20"),
        reported_at=t("21:13:40"),
        resolved_at=t("21:15:00"),
        summary=(
            "A change made directly on the cluster gave podinfo's new ReplicaSet a start command "
            "with a flag the binary does not accept, so its pod exited with code 2 on every start. "
            "The old ReplicaSet kept one of two replicas serving, so requests kept succeeding. "
            "The crew traced the crash to the drift from Git and Hermes re-synced the app from "
            "Git under the sync-on-drift policy; both replicas were ready 13 minutes after the "
            "first failure."
        ),
        impact=(
            "Half capacity for 13 minutes: one of two podinfo replicas was ready. No failed "
            "requests were recorded by the load generator, and no other service was affected."
        ),
        trigger="The Deployment's container command was edited on the cluster (revision 6) without a Git change.",
        root_cause=(
            "Revision 6 passes --not-a-real-flag to podinfo, which exits with 'unknown flag' "
            "before serving. Argo CD reported the app OutOfSync, but this lab has no automated "
            "sync, so nothing reverted it."
        ),
        signature="crash-loop-after-drift",
        confidence="high",
        action=Action(
            name="sync_app",
            target="chaos-lab",
            mode="executed",
            policy="sync-on-drift",
            verified=True,
            evidence="sync=Synced health=Healthy, 2/2 ready",
            at=t("21:13:57"),
        ),
        events=[
            Event(
                t("21:00:58"),
                "signal",
                "Deployment command edited on the cluster",
                "revision 6, not in Git",
            ),
            Event(
                t("21:02:00"), "signal", "New pod starts crash-looping", "exit code 2: unknown flag"
            ),
            Event(
                t("21:03:20"),
                "detect",
                "ChaosLabPodNotReady pending",
                "waits 5 minutes before firing",
                end=t("21:08:20"),
            ),
            Event(
                t("21:08:20"),
                "detect",
                "ChaosLabPodNotReady fired",
                "Hermes picks it up on the next cron run",
            ),
            Event(t("21:09:00"), "detect", "KubePodCrashLooping fired"),
            Event(
                t("21:10:30"),
                "diagnose",
                "Crew investigation started",
                "pods, events, rollout history, Argo CD",
            ),
            Event(
                t("21:13:40"), "diagnose", "Crew report: crash-loop-after-drift", "confidence high"
            ),
            Event(
                t("21:13:57"),
                "remediate",
                "sync_app(chaos-lab) executed",
                "policy sync-on-drift, armed mode",
            ),
            Event(t("21:14:30"), "remediate", "Verified: Synced and Healthy"),
            Event(t("21:15:00"), "recover", "Both replicas ready"),
        ],
        signals=[
            Series(
                "Ready replicas",
                "of 2",
                _minutes("21:00:00", [2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 2]),
                healthy=2,
            ),
            Series(
                "Container restarts",
                "total",
                _minutes("21:00:00", [3, 3, 3, 4, 4, 5, 5, 5, 6, 6, 6, 6, 7, 7, 7, 7, 7, 7]),
            ),
        ],
        evidence=[
            ("pod logs", "Error: unknown flag: --not-a-real-flag (exit code 2)"),
            (
                "rollout history",
                "Revision 6 changed the container command; revision 5 is the last good one",
            ),
            (
                "ReplicaSet status",
                "podinfo-df6b5468: 0 ready, ProgressDeadlineExceeded; the revision 5 ReplicaSet serves 1 replica",
            ),
            (
                "Argo CD",
                "chaos-lab is OutOfSync on Deployment/podinfo; automated sync is off for this app",
            ),
            ("load generator", "0 failed requests during the window"),
        ],
        contributing=[
            "The lab's Argo CD apps have no automated sync, so drift persists until someone acts.",
            "The pod-not-ready alert waits 5 minutes, which is most of the time to detect.",
        ],
        went_well=[
            "The old ReplicaSet kept serving, so users saw no errors.",
            "The crew named the drift, not just the crash loop, so the fix was a sync rather than a restart.",
            "The action was verified against Argo CD and the replica count before the report closed.",
        ],
        went_badly=[
            "Six minutes passed between the first crash and the alert.",
            "Three crash-loop alerts fired for the same cause and each was triaged on its own.",
        ],
        follow_ups=[
            FollowUp("Group alerts for the same workload into one triage", "process", "hermes"),
            FollowUp(
                "Shorten ChaosLabPodNotReady's pending period to 2 minutes", "detect", "shawn"
            ),
            FollowUp("Alert on Argo CD OutOfSync for more than 5 minutes", "detect", "shawn"),
        ],
        alerts=[
            {
                "alertname": "ChaosLabPodNotReady",
                "severity": "warning",
                "startsAt": "21:08:20",
                "pod": "podinfo-df6b5468-pdqdz",
            },
            {
                "alertname": "KubePodCrashLooping",
                "severity": "warning",
                "startsAt": "21:09:00",
                "pod": "podinfo-df6b5468-pdqdz",
            },
            {
                "alertname": "PodCrashLooping",
                "severity": "warning",
                "startsAt": "21:18:30",
                "pod": "podinfo-df6b5468-pdqdz",
            },
        ],
        crew_report=(
            "Crew report: podinfo in chaos-lab is crash-looping after drift.\n"
            "Evidence: exit code 2 'unknown flag: --not-a-real-flag'; Deployment revision 6 changed the "
            "command; RS podinfo-df6b5468 0 ready, ProgressDeadlineExceeded; old RS (rev 5) serving 1.\n"
            "Signature: crash-loop-after-drift (high).\n"
            "Next step: sync_app(chaos-lab) under sync-on-drift."
        ),
        user_errors_pct=0,
        generated_at=t("21:15:10"),
    )


def sample_history() -> list[Past]:
    return [
        Past(t("18:15:30"), "crash-loop-after-drift", "none", 410, None),
        Past(t("18:40:48"), "out-of-memory", "unreported", None, None),
        Past(t("18:55:41"), "out-of-memory", "proposed", 459, None),
        Past(t("19:41:29"), "crash-loop-after-drift", "unreported", None, None),
        Past(t("19:54:34"), "out-of-memory", "unreported", None, None),
        Past(t("20:10:14"), "stuck-pod", "verified", 426, 601),
        Past(t("21:00:58"), "crash-loop-after-drift", "verified", 442, 779),
        Past(t("21:24:29"), "stuck-pod", "verified", 471, 618),
        Past(t("21:45:08"), "bad-rollout", "none", 1042, None),
        Past(t("00:21:07", day=7), "out-of-memory", "proposed", 133, None),
        Past(t("00:34:02", day=7), "network-loss", "unreported", None, None),
        Past(t("00:53:40", day=7), "bad-rollout", "none", 1070, None),
    ]
