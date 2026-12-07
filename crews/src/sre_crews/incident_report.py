"""Turn Hermes' incident summary into a stored HTML RCA (see ``rca_report``).

Hermes calls the ``incident_report`` tool after the crew report and any
lab-remediate action, passing what it already knows as JSON. This module
parses that leniently (an LLM wrote it), adds the workload's signals from
Prometheus, renders the page and stores it under an unguessable key with a
one-line history record for the patterns charts. Hermes then downloads the
file and attaches it to its Slack reply.

Storage is a directory (``RCA_DIR``). Without a volume it lasts as long as the
pod, which is enough for the download; the history needs a volume to span
more than one pod lifetime.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .capacity import GRAFANA_MCP_URL, PROMETHEUS_DATASOURCE_UID, _prometheus_series
from .mcp_client import call_tool
from .rca_report import (
    EVENT_LANES,
    OUTCOMES,
    STATUSES,
    Action,
    Event,
    FollowUp,
    Past,
    Rca,
    Series,
    render_html,
)

logger = logging.getLogger("sre-crews")

KEY = re.compile(r"^[A-Za-z0-9_-]{22,64}$")
HISTORY_DAYS = 30
MAX_EVENTS = 40
MAX_ITEMS = 12
MAX_TEXT = 2000


def rca_dir() -> Path:
    return Path(os.environ.get("RCA_DIR", "/tmp/rca"))


def base_url() -> str:
    return os.environ.get("RCA_BASE_URL", "http://sre-crews.sre.svc:8000")


# --- lenient parsing --------------------------------------------------------


def _text(value: Any, default: str = "", limit: int = MAX_TEXT) -> str:
    if value is None:
        return default
    return str(value).strip()[:limit] or default


def _time(value: Any, ref: datetime | None = None) -> datetime | None:
    """ISO 8601, epoch seconds, or HH:MM[:SS] on ``ref``'s day (UTC)."""
    if value in (None, ""):
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(float(value), UTC)
    raw = str(value).strip()
    try:
        t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    except ValueError:
        pass
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", raw)
    if m and ref:
        h, mi, s = int(m[1]), int(m[2]), int(m[3] or 0)
        return ref.astimezone(UTC).replace(hour=h, minute=mi, second=s, microsecond=0)
    return None


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [_text(v, limit=500) for v in value[:MAX_ITEMS] if _text(v)]


def _action(raw: Any, ref: datetime) -> Action:
    if not isinstance(raw, dict):
        return Action("none", "", "none")
    verified = raw.get("verified")
    mode = _text(raw.get("mode"), "none").lower()
    if mode not in ("executed", "shadow", "proposed", "none"):
        mode = "executed" if verified is not None else "none"
    return Action(
        name=_text(raw.get("name"), "none", 60),
        target=_text(raw.get("target"), "", 120),
        mode=mode,
        policy=_text(raw.get("policy"), "", 60),
        verified=verified if isinstance(verified, bool) else None,
        evidence=_text(raw.get("evidence"), "", 300),
        at=_time(raw.get("at"), ref),
    )


def build_rca(payload: dict[str, Any], now: datetime | None = None) -> Rca:
    """An ``Rca`` from Hermes' JSON; missing parts become dashes, not errors."""
    now = now or datetime.now(UTC)
    alerts = [a for a in payload.get("alerts") or [] if isinstance(a, dict)][:MAX_ITEMS]
    first_alert = min(
        (t for t in (_time(a.get("startsAt"), now) for a in alerts) if t), default=None
    )
    started = _time(payload.get("started_at"), now) or first_alert or now
    detected = _time(payload.get("detected_at"), started) or first_alert
    action = _action(payload.get("action"), started)
    namespace = _text(payload.get("namespace"), "unknown", 63)
    service = _text(payload.get("service"), "unknown", 63)

    events = []
    for raw in (payload.get("events") or [])[:MAX_EVENTS]:
        if not isinstance(raw, dict):
            continue
        at = _time(raw.get("at"), started)
        lane = _text(raw.get("lane") or raw.get("phase"), "signal").lower()
        if at is None:
            continue
        events.append(
            Event(
                at=at,
                lane=lane if lane in EVENT_LANES else "signal",
                label=_text(raw.get("label") or raw.get("event"), "event", 200),
                detail=_text(raw.get("detail"), "", 300),
                end=_time(raw.get("end"), started),
            )
        )
    # The facts Hermes always has, so the timeline is never empty.
    known = {(e.lane, e.at) for e in events}
    for t, lane, label in (
        (first_alert, "detect", f"{alerts[0].get('alertname', 'Alert')} fired" if alerts else ""),
        (action.at, "remediate", f"{action.name}({action.target}) {action.mode}"),
    ):
        if t and (lane, t) not in known and label:
            events.append(Event(t, lane, label))

    status = _text(payload.get("status"), "", 20).capitalize()
    if status not in STATUSES:
        status = "Resolved" if action.verified else "Open"
    errors = payload.get("user_errors_pct")

    return Rca(
        id=f"RCA-{started:%Y%m%d-%H%M}-{re.sub(r'[^a-z0-9.-]', '', service.lower()) or 'unknown'}",
        title=_text(payload.get("title"), f"{service} in {namespace}", 160),
        namespace=namespace,
        service=service,
        severity="critical" if _text(payload.get("severity")).lower() == "critical" else "warning",
        status=status,
        started_at=started,
        detected_at=detected,
        reported_at=_time(payload.get("reported_at"), started) or now,
        resolved_at=_time(payload.get("resolved_at"), started)
        or (action.at if action.verified else None),
        summary=_text(payload.get("summary"), "No summary was given."),
        impact=_text(payload.get("impact"), "Not assessed."),
        trigger=_text(payload.get("trigger"), "Unknown."),
        root_cause=_text(payload.get("root_cause"), "Not established."),
        signature=_text(payload.get("signature"), "", 60),
        confidence=_text(payload.get("confidence"), "unknown", 20),
        action=action,
        events=events,
        evidence=[
            (_text(e.get("source"), "source", 60), _text(e.get("finding"), "", 400))
            for e in (payload.get("evidence") or [])[:MAX_ITEMS]
            if isinstance(e, dict)
        ],
        contributing=_strings(payload.get("contributing")),
        went_well=_strings(payload.get("went_well")),
        went_badly=_strings(payload.get("went_badly")),
        follow_ups=[
            FollowUp(
                _text(f.get("item"), "", 300),
                _text(f.get("kind"), "process", 20),
                _text(f.get("owner"), "unassigned", 40),
            )
            for f in (payload.get("follow_ups") or [])[:MAX_ITEMS]
            if isinstance(f, dict) and f.get("item")
        ],
        alerts=[
            {
                "alertname": _text(a.get("alertname"), "", 100),
                "severity": _text(a.get("severity"), "", 20),
                "startsAt": _text(a.get("startsAt"), "", 40),
                "pod": _text(a.get("pod"), "", 120),
            }
            for a in alerts
        ],
        crew_report=_text(payload.get("crew_report"), "", 6000),
        user_errors_pct=float(errors) if isinstance(errors, int | float) else None,
        generated_at=now,
    )


def outcome(rca: Rca) -> str:
    a = rca.action
    if a.mode == "executed":
        return "verified" if a.verified else "failed"
    if a.mode == "proposed" or a.name == "pr":
        return "proposed"
    return "none"


# --- signals ------------------------------------------------------------------


def _quote(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "", value)


def signal_queries(namespace: str, service: str) -> list[tuple[str, str, str, float | None]]:
    ns, svc = _quote(namespace), _quote(service)
    return [
        (
            "Ready replicas",
            "ready",
            f'sum(kube_deployment_status_replicas_ready{{namespace="{ns}", deployment="{svc}"}})',
            None,
        ),
        (
            "Container restarts",
            "total",
            f'sum(kube_pod_container_status_restarts_total{{namespace="{ns}", pod=~"{svc}-.*"}})',
            None,
        ),
    ]


async def fetch_signals(rca: Rca) -> list[Series]:
    """Minute-step series around the incident; any failure just drops the chart."""
    t0 = rca.started_at - timedelta(minutes=3)
    t1 = (rca.resolved_at or rca.generated_at or datetime.now(UTC)) + timedelta(minutes=3)
    out = []
    for name, unit, expr, healthy in signal_queries(rca.namespace, rca.service):
        try:
            result = await call_tool(
                GRAFANA_MCP_URL,
                "query_prometheus",
                {
                    "datasourceUid": PROMETHEUS_DATASOURCE_UID,
                    "expr": expr,
                    "queryType": "range",
                    "startTime": t0.isoformat(),
                    "endTime": t1.isoformat(),
                    "stepSeconds": 60,
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("rca signal=%s skipped error=%s", name, exc)
            continue
        series = _prometheus_series(result)
        if not series:
            continue
        points = []
        for ts, value in series[0].get("values") or []:
            try:
                points.append((datetime.fromtimestamp(float(ts), UTC), float(value)))
            except (TypeError, ValueError):
                continue
        if len(points) >= 2:
            first = points[0][1] if name == "Ready replicas" else healthy
            out.append(Series(name, unit, points, healthy=first))
    return out


# --- storage ------------------------------------------------------------------


def _history_file() -> Path:
    return rca_dir() / "history.jsonl"


def load_history(now: datetime | None = None) -> list[Past]:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=HISTORY_DAYS)
    out = []
    try:
        lines = _history_file().read_text().splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            raw = json.loads(line)
            at = datetime.fromisoformat(raw["at"])
        except (ValueError, KeyError, TypeError):
            continue
        if at >= cutoff and raw.get("outcome") in OUTCOMES:
            out.append(
                Past(
                    at, raw.get("signature", ""), raw["outcome"], raw.get("ttd_s"), raw.get("ttr_s")
                )
            )
    return out


def past_of(rca: Rca) -> Past:
    """This incident as a history row: times from first signal to alert and to a verified fix."""
    a, done = rca.started_at, outcome(rca)
    return Past(
        at=a,
        signature=rca.signature,
        outcome=done,
        ttd_s=(rca.detected_at - a).total_seconds() if rca.detected_at else None,
        ttr_s=(rca.action.at - a).total_seconds() if rca.action.at and done == "verified" else None,
    )


def store(rca: Rca, html: str) -> str:
    """Write the page under a new unguessable key and append the history row."""
    key = secrets.token_urlsafe(24)
    rca_dir().mkdir(parents=True, exist_ok=True)
    (rca_dir() / f"{key}.html").write_text(html)
    p = past_of(rca)
    record = {
        "at": p.at.isoformat(),
        "id": rca.id,
        "signature": p.signature,
        "outcome": p.outcome,
        "ttd_s": p.ttd_s,
        "ttr_s": p.ttr_s,
    }
    with _history_file().open("a") as fh:
        fh.write(json.dumps(record) + "\n")
    return key


def read_page(key: str) -> str | None:
    if not KEY.fullmatch(key):
        return None
    try:
        return (rca_dir() / f"{key}.html").read_text()
    except OSError:
        return None


async def incident_report(payload: dict[str, Any]) -> str:
    rca = build_rca(payload)
    if not rca.signals:
        rca.signals = await fetch_signals(rca)
    history = load_history()
    page = render_html(rca, [*history, past_of(rca)])
    key = store(rca, page)
    url = f"{base_url()}/rca/{key}.html"
    logger.info("call=incident_report id=%s outcome=%s", rca.id, outcome(rca))
    return json.dumps({"id": rca.id, "file": f"{rca.id}.html", "url": url})
