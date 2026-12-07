# ruff: noqa: E501  (inline CSS, SVG and HTML templates read better unwrapped)
"""Incident RCA as one self-contained HTML file (Hermes posts it to Slack).

Pure rendering: an ``Rca`` (what happened, from the crew report, lab-remediate's
record and Prometheus) and an optional incident ``history`` go in, one HTML
document comes out. No network, no LLM. The file must open anywhere a Slack
download lands, so every chart is inline SVG drawn here, the only script is a
small tooltip helper, and the web fonts fall back to the system sans and mono.

Sections follow a standard postmortem: summary, impact, key times, timeline,
signals, root cause, evidence, remediation, what went well and what didn't,
follow-ups, and the 30-day incident and remediation patterns. Every value is
HTML-escaped and passed through ``redact`` first: crew output quotes cluster
text, which is untrusted.
"""

from __future__ import annotations

import html
import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from .redact import redact_text

# --- data -------------------------------------------------------------------

STATUSES = ("Resolved", "Mitigated", "Monitoring", "Open")
EVENT_LANES = ("signal", "detect", "diagnose", "remediate", "recover")
LANE_TITLES = {
    "signal": "Signal",
    "detect": "Detection",
    "diagnose": "Diagnosis",
    "remediate": "Remediation",
    "recover": "Recovery",
}
OUTCOMES = ("verified", "proposed", "failed", "none", "unreported")
OUTCOME_TITLES = {
    "verified": "Fixed and verified",
    "proposed": "PR proposed",
    "failed": "Action failed",
    "none": "No action",
    "unreported": "No report",
}


@dataclass(frozen=True)
class Event:
    at: datetime
    lane: str  # one of EVENT_LANES
    label: str
    detail: str = ""
    end: datetime | None = None  # a span (e.g. an alert's pending window)


@dataclass(frozen=True)
class Series:
    """One signal over the incident window, minute by minute."""

    name: str
    unit: str
    points: list[tuple[datetime, float]]
    healthy: float | None = None  # the value the signal returns to
    step: bool = True  # counts and states draw as steps, rates as lines


@dataclass(frozen=True)
class Action:
    name: str  # sync_app, delete_pod, pr, page, none
    target: str
    mode: str  # executed, shadow, proposed, none
    policy: str = ""
    verified: bool | None = None
    evidence: str = ""
    at: datetime | None = None


@dataclass(frozen=True)
class FollowUp:
    item: str
    kind: str  # prevent, detect, mitigate, process
    owner: str = "unassigned"
    status: str = "open"


@dataclass(frozen=True)
class Past:
    """One earlier incident, for the patterns section."""

    at: datetime
    signature: str
    outcome: str  # one of OUTCOMES
    ttd_s: float | None = None
    ttr_s: float | None = None  # fault start to a verified fix


@dataclass
class Rca:
    id: str
    title: str
    namespace: str
    service: str
    severity: str  # warning, critical
    status: str  # one of STATUSES
    started_at: datetime
    detected_at: datetime | None
    reported_at: datetime | None
    resolved_at: datetime | None
    summary: str
    impact: str
    trigger: str
    root_cause: str
    signature: str
    confidence: str
    action: Action
    events: list[Event] = field(default_factory=list)
    signals: list[Series] = field(default_factory=list)
    evidence: list[tuple[str, str]] = field(default_factory=list)
    contributing: list[str] = field(default_factory=list)
    went_well: list[str] = field(default_factory=list)
    went_badly: list[str] = field(default_factory=list)
    follow_ups: list[FollowUp] = field(default_factory=list)
    alerts: list[dict] = field(default_factory=list)
    crew_report: str = ""
    user_errors_pct: float | None = None
    generated_at: datetime | None = None


# --- helpers ----------------------------------------------------------------


def _e(text: object) -> str:
    return html.escape(redact_text(str(text)), quote=True)


def _hm(t: datetime | None) -> str:
    return t.astimezone(UTC).strftime("%H:%M:%S") if t else "—"


def _dur(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def _between(a: datetime | None, b: datetime | None) -> float | None:
    return (b - a).total_seconds() if a and b else None


def _offset(t: datetime, t0: datetime) -> str:
    s = int((t - t0).total_seconds())
    sign = "−" if s < 0 else "+"
    m, s = divmod(abs(s), 60)
    return f"T{sign}{m}:{s:02d}"


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1.0
    mag = 10 ** math.floor(math.log10(v))
    for f in (1, 2, 2.5, 5, 10):
        if v <= f * mag:
            return f * mag
    return 10 * mag


# --- charts (inline SVG) ----------------------------------------------------

W = 720  # viewBox width of the wide charts


def _time_axis(t0: datetime, t1: datetime, x0: float, x1: float, y: float, h: float) -> str:
    """Ticks every 2 or 5 minutes across [t0, t1], with hairline grid up to y-h."""
    span = (t1 - t0).total_seconds()
    step = 120 if span <= 1500 else 300 if span <= 3600 else 900
    first = t0.replace(second=0, microsecond=0)
    while (first.minute * 60) % step:
        first += timedelta(minutes=1)
    out = []
    t = first
    while t <= t1:
        x = x0 + (t - t0).total_seconds() / span * (x1 - x0)
        out.append(
            f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{y - h:.1f}" y2="{y:.1f}" class="grid"/>'
            f'<text x="{x:.1f}" y="{y + 16:.1f}" class="tick" text-anchor="middle">'
            f"{t.strftime('%H:%M')}</text>"
        )
        t += timedelta(seconds=step)
    return "".join(out)


def timeline_svg(rca: Rca) -> str:
    """Swimlanes: one row per phase, events as dots, spans as bars."""
    if not rca.events:
        return ""
    times = [e.at for e in rca.events] + [e.end for e in rca.events if e.end]
    t0 = min([*times, rca.started_at]) - timedelta(minutes=1)
    t1 = max([*times, rca.resolved_at or rca.started_at]) + timedelta(minutes=1)
    x0, x1, top, lane_h = 112, W - 16, 12, 38
    lanes = [lane for lane in EVENT_LANES if any(e.lane == lane for e in rca.events)]
    y_axis = top + lane_h * len(lanes)
    span = (t1 - t0).total_seconds()

    def x(t: datetime) -> float:
        return x0 + (t - t0).total_seconds() / span * (x1 - x0)

    parts = [_time_axis(t0, t1, x0, x1, y_axis, y_axis - top)]
    # Impact window: from the first signal to recovery.
    if rca.resolved_at:
        parts.append(
            f'<rect x="{x(rca.started_at):.1f}" y="{top}" width="{x(rca.resolved_at) - x(rca.started_at):.1f}" '
            f'height="{y_axis - top}" class="impact"/>'
        )
    for i, lane in enumerate(lanes):
        cy = top + lane_h * i + lane_h / 2
        parts.append(
            f'<text x="0" y="{cy + 4:.1f}" class="lane">{LANE_TITLES[lane]}</text>'
            f'<line x1="{x0}" x2="{x1}" y1="{cy:.1f}" y2="{cy:.1f}" class="lane-rule"/>'
        )
        for e in [e for e in rca.events if e.lane == lane]:
            tip = _e(f"{_hm(e.at)} UTC · {e.label}" + (f" — {e.detail}" if e.detail else ""))
            if e.end:
                parts.append(
                    f'<rect x="{x(e.at):.1f}" y="{cy - 7:.1f}" width="{max(4, x(e.end) - x(e.at)):.1f}" '
                    f'height="14" rx="4" class="span lane-{lane}" data-tip="{tip}" tabindex="0"/>'
                )
            else:
                parts.append(
                    f'<circle cx="{x(e.at):.1f}" cy="{cy:.1f}" r="6" class="dot lane-{lane}" '
                    f'data-tip="{tip}" tabindex="0"/>'
                )
    height = y_axis + 26
    return (
        f'<svg viewBox="0 0 {W} {height}" class="chart" role="img" '
        f'aria-label="Incident timeline by phase">{"".join(parts)}</svg>'
    )


def signal_svg(s: Series, rca: Rca) -> str:
    """A small line or step chart of one signal, with the alert and action marked."""
    if not s.points:
        return ""
    w, h, x0, x1, top, bottom = 340, 150, 34, 330, 10, 118
    t0, t1 = s.points[0][0], s.points[-1][0]
    span = max(1.0, (t1 - t0).total_seconds())
    vmax = _nice_max(max(v for _, v in s.points) or 1)

    def x(t: datetime) -> float:
        return x0 + (t - t0).total_seconds() / span * (x1 - x0)

    def y(v: float) -> float:
        return bottom - v / vmax * (bottom - top)

    parts = []
    for frac in (0, 0.5, 1):
        v = vmax * frac
        label = f"{v:g}" if v == int(v) else f"{v:.2g}"
        parts.append(
            f'<line x1="{x0}" x2="{x1}" y1="{y(v):.1f}" y2="{y(v):.1f}" class="{"axis" if frac == 0 else "grid"}"/>'
            f'<text x="{x0 - 6}" y="{y(v) + 4:.1f}" class="tick" text-anchor="end">{label}</text>'
        )
    for t in (t0, t0 + (t1 - t0) / 2, t1):
        parts.append(
            f'<text x="{x(t):.1f}" y="{bottom + 18}" class="tick" text-anchor="middle">{t.strftime("%H:%M")}</text>'
        )
    if s.healthy is not None:
        parts.append(
            f'<line x1="{x0}" x2="{x1}" y1="{y(s.healthy):.1f}" y2="{y(s.healthy):.1f}" class="healthy"/>'
        )
    marks = [(rca.detected_at, "alert"), (rca.action.at, "fix")]
    for t, label in marks:
        if t and t0 <= t <= t1:
            right = x(t) > (x0 + x1) / 2
            parts.append(
                f'<line x1="{x(t):.1f}" x2="{x(t):.1f}" y1="{top}" y2="{bottom}" class="marker"/>'
                f'<text x="{x(t) + (-4 if right else 4):.1f}" y="{bottom - 4}" class="marker-label" '
                f'text-anchor="{"end" if right else "start"}">{_e(label)}</text>'
            )
    pts = []
    for i, (t, v) in enumerate(s.points):
        if s.step and i:
            pts.append(f"{x(t):.1f},{y(s.points[i - 1][1]):.1f}")
        pts.append(f"{x(t):.1f},{y(v):.1f}")
    parts.append(f'<polyline points="{" ".join(pts)}" class="line"/>')
    # Hover targets, one per minute, wider than the mark.
    step_w = (x1 - x0) / max(1, len(s.points) - 1)
    for t, v in s.points:
        tip = _e(f"{t.strftime('%H:%M')} UTC · {v:g} {s.unit}")
        parts.append(
            f'<rect x="{x(t) - step_w / 2:.1f}" y="{top}" width="{step_w:.1f}" height="{bottom - top}" '
            f'class="hit" data-tip="{tip}"/>'
        )
    return (
        f'<figure class="signal"><figcaption>{_e(s.name)} <span>{_e(s.unit)}</span></figcaption>'
        f'<svg viewBox="0 0 {w} {h}" class="chart" role="img" aria-label="{_e(s.name)}">'
        f"{''.join(parts)}</svg></figure>"
    )


def patterns_svg(history: list[Past]) -> str:
    """Incidents by signature, stacked by outcome (horizontal bars)."""
    if not history:
        return ""
    by_sig: dict[str, Counter] = {}
    for p in history:
        by_sig.setdefault(p.signature or "no signature", Counter())[p.outcome] += 1
    rows = sorted(by_sig.items(), key=lambda kv: -sum(kv[1].values()))
    x0, x1, row_h, top = 170, W - 40, 30, 8
    vmax = _nice_max(max(sum(c.values()) for _, c in rows))
    parts = []
    for i in range(int(vmax) + 1):
        if vmax > 10 and i % 2:
            continue
        xx = x0 + i / vmax * (x1 - x0)
        parts.append(
            f'<line x1="{xx:.1f}" x2="{xx:.1f}" y1="{top}" y2="{top + row_h * len(rows)}" class="grid"/>'
            f'<text x="{xx:.1f}" y="{top + row_h * len(rows) + 16}" class="tick" text-anchor="middle">{i}</text>'
        )
    for r, (sig, counts) in enumerate(rows):
        cy = top + r * row_h
        parts.append(f'<text x="0" y="{cy + 19}" class="lane">{_e(sig)}</text>')
        xx = x0
        for outcome in OUTCOMES:
            n = counts.get(outcome, 0)
            if not n:
                continue
            wseg = n / vmax * (x1 - x0)
            tip = _e(f"{sig}: {n} × {OUTCOME_TITLES[outcome]}")
            parts.append(
                f'<rect x="{xx:.1f}" y="{cy + 6}" width="{max(2, wseg - 2):.1f}" height="18" rx="3" '
                f'class="out-{outcome}" data-tip="{tip}" tabindex="0"/>'
            )
            xx += wseg
        parts.append(
            f'<text x="{xx + 6:.1f}" y="{cy + 19}" class="value">{sum(counts.values())}</text>'
        )
    height = top + row_h * len(rows) + 24
    return (
        f'<svg viewBox="0 0 {W} {height}" class="chart" role="img" '
        f'aria-label="Incidents by signature and outcome">{"".join(parts)}</svg>'
    )


def speed_svg(history: list[Past]) -> str:
    """Time to detect and to recover per incident, in minutes, over time."""
    pts = [p for p in history if p.ttd_s is not None or p.ttr_s is not None]
    if not pts:
        return ""
    pts.sort(key=lambda p: p.at)
    x0, x1, top, bottom = 40, W - 16, 12, 170
    vmax = _nice_max(max((v or 0) / 60 for p in pts for v in (p.ttd_s, p.ttr_s)))
    n = len(pts)

    def x(i: int) -> float:
        return x0 + (i + 0.5) / n * (x1 - x0)

    def y(v: float) -> float:
        return bottom - v / vmax * (bottom - top)

    parts = []
    for frac in (0, 0.25, 0.5, 0.75, 1):
        v = vmax * frac
        parts.append(
            f'<line x1="{x0}" x2="{x1}" y1="{y(v):.1f}" y2="{y(v):.1f}" class="{"axis" if frac == 0 else "grid"}"/>'
            f'<text x="{x0 - 6}" y="{y(v) + 4:.1f}" class="tick" text-anchor="end">{v:g}</text>'
        )
    for i, p in enumerate(pts):
        if n <= 14 or i % 2 == 0:
            parts.append(
                f'<text x="{x(i):.1f}" y="{bottom + 16}" class="tick" text-anchor="middle">'
                f"{p.at.strftime('%H:%M')}</text>"
            )
        if p.ttd_s is not None and p.ttr_s is not None:
            parts.append(
                f'<line x1="{x(i):.1f}" x2="{x(i):.1f}" y1="{y(p.ttd_s / 60):.1f}" '
                f'y2="{y(p.ttr_s / 60):.1f}" class="stem"/>'
            )
        for key, v in (("ttd", p.ttd_s), ("ttr", p.ttr_s)):
            if v is None:
                continue
            name = "detect" if key == "ttd" else "remediate"
            tip = _e(
                f"{p.at.strftime('%d %b %H:%M')} · {p.signature or 'no signature'} · time to {name} {_dur(v)}"
            )
            shape = (
                f'<circle cx="{x(i):.1f}" cy="{y(v / 60):.1f}" r="5" class="pt-{key}" data-tip="{tip}" tabindex="0"/>'
                if key == "ttd"
                else f'<rect x="{x(i) - 5:.1f}" y="{y(v / 60) - 5:.1f}" width="10" height="10" rx="2" '
                f'class="pt-{key}" data-tip="{tip}" tabindex="0"/>'
            )
            parts.append(shape)
    parts.append(f'<text x="{x0}" y="{top - 2}" class="tick">minutes</text>')
    return (
        f'<svg viewBox="0 0 {W} {bottom + 26}" class="chart" role="img" '
        f'aria-label="Time to detect and to fix per incident">{"".join(parts)}</svg>'
    )


# --- page -------------------------------------------------------------------

STYLE = """
:root{
  /* Layout: a postmortem document, one 880px column; figures break out to full card width. */
  --bg:#f3f5f7; --surface:#ffffff; --ink:#131820; --ink-2:#56606c; --rule:#e1e5ea; --axis:#c2c8cf;
  --accent:#1d5c8c; --accent-soft:#e6eff7; --impact:rgba(220,60,61,.07);
  --s1:#257de0; --s2:#f47230; --s3:#00b894; --s5:#6a4ce2;
  --good:#0aac23; --good-ink:#006c10; --warning:#fbb315; --serious:#f18a59; --critical:#dc3c3d;
  --neutral:#9aa3ad; --tip-bg:#131820; --tip-ink:#f3f5f7;
  --display:"IBM Plex Sans Condensed","Arial Narrow",system-ui,sans-serif;
  --body:"IBM Plex Sans",system-ui,-apple-system,"Segoe UI",sans-serif;
  --mono:"IBM Plex Mono",ui-monospace,"SFMono-Regular",Menlo,monospace;
}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){
  --bg:#0e1114; --surface:#161a1f; --ink:#e7eaee; --ink-2:#98a2ad; --rule:#262c33; --axis:#474e57;
  --accent:#74aee0; --accent-soft:#1a2836; --impact:rgba(235,98,99,.10);
  --s1:#338ced; --s2:#e76624; --s3:#00a888; --s5:#9887ef;
  --good-ink:#53c556; --neutral:#6b737c; --tip-bg:#e7eaee; --tip-ink:#0e1114; color-scheme:dark}}
:root[data-theme="dark"]{
  --bg:#0e1114; --surface:#161a1f; --ink:#e7eaee; --ink-2:#98a2ad; --rule:#262c33; --axis:#474e57;
  --accent:#74aee0; --accent-soft:#1a2836; --impact:rgba(235,98,99,.10);
  --s1:#338ced; --s2:#e76624; --s3:#00a888; --s5:#9887ef;
  --good-ink:#53c556; --neutral:#6b737c; --tip-bg:#e7eaee; --tip-ink:#0e1114; color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 var(--body);-webkit-font-smoothing:antialiased}
.page{max-width:880px;margin:0 auto;padding-block:32px 64px;
  padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px));
  display:grid;gap:20px}
.page>*,.grid2>*{min-width:0}
header.doc{display:grid;gap:10px;padding-bottom:8px}
.eyebrow{font:500 12px/1 var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--ink-2);
  display:flex;gap:12px;flex-wrap:wrap}
h1{font:600 clamp(26px,4.4vw,38px)/1.12 var(--display);margin:0;text-wrap:balance;letter-spacing:-.005em}
h2{font:600 19px/1.2 var(--display);margin:0 0 12px;letter-spacing:.01em}
h3{font:600 14px/1.3 var(--body);margin:0 0 6px}
.chips{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.chip{display:inline-flex;align-items:center;gap:6px;font:500 12.5px/1 var(--body);padding:6px 10px;border-radius:999px;
  border:1px solid var(--rule);background:var(--surface);color:var(--ink)}
.chip svg{width:12px;height:12px}
.chip.good{border-color:color-mix(in srgb,var(--good) 45%,transparent)}
.chip.warning{border-color:color-mix(in srgb,var(--warning) 60%,transparent)}
.chip.critical{border-color:color-mix(in srgb,var(--critical) 55%,transparent)}
.mono{font-family:var(--mono);font-size:.92em}
.card{background:var(--surface);border:1px solid var(--rule);border-radius:10px;padding:20px 22px;min-width:0}
.lede{font-size:17px;line-height:1.55;max-width:68ch;margin:0}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--rule);
  border:1px solid var(--rule);border-radius:10px;overflow:hidden}
.stat{background:var(--surface);padding:14px 16px;display:grid;gap:4px;min-width:0}
.stat .k{font:500 11.5px/1.2 var(--mono);text-transform:uppercase;letter-spacing:.06em;color:var(--ink-2)}
.stat .v{font:600 26px/1.1 var(--display)}
.stat .n{font-size:12.5px;color:var(--ink-2)}
@media (max-width:640px){.stats{grid-template-columns:repeat(2,minmax(0,1fr))}}
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px}
@media (max-width:720px){.grid2{grid-template-columns:1fr}}
dl.facts{display:grid;grid-template-columns:max-content 1fr;gap:8px 18px;margin:0}
dl.facts dt{color:var(--ink-2);font-size:13px}
dl.facts dd{margin:0;min-width:0;overflow-wrap:anywhere}
ul.clean{margin:0;padding-left:18px;display:grid;gap:6px}
.table-wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:13.5px}
th{font:500 11.5px/1.2 var(--mono);text-transform:uppercase;letter-spacing:.05em;color:var(--ink-2);text-align:left;
  padding:8px 10px;border-bottom:1px solid var(--rule)}
td{padding:9px 10px;border-bottom:1px solid var(--rule);vertical-align:top}
td.t{font-family:var(--mono);font-variant-numeric:tabular-nums;white-space:nowrap;color:var(--ink-2)}
tr:last-child td{border-bottom:0}
.lanekey{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:8px;vertical-align:1px}
.chart{width:100%;height:auto;display:block;overflow:visible}
.chart text{font-family:var(--body)}
.chart .tick{font-size:11px;fill:var(--ink-2);font-family:var(--mono)}
.chart .lane{font-size:12.5px;fill:var(--ink)}
.chart .value{font-size:12px;fill:var(--ink);font-family:var(--mono)}
.chart .grid{stroke:var(--rule);stroke-width:1}
.chart .axis{stroke:var(--axis);stroke-width:1}
.chart .lane-rule{stroke:var(--rule);stroke-dasharray:2 4}
.chart .impact{fill:var(--impact)}
.chart .dot{stroke:var(--surface);stroke-width:2}
.chart .span{opacity:.85}
.lane-signal{fill:var(--critical)} .lane-detect{fill:var(--s2)} .lane-diagnose{fill:var(--s1)}
.lane-remediate{fill:var(--s5)} .lane-recover{fill:var(--good)}
.chart .line{fill:none;stroke:var(--s1);stroke-width:2;stroke-linejoin:round}
.chart .healthy{stroke:var(--good);stroke-width:1.5;stroke-dasharray:4 4}
.chart .marker{stroke:var(--ink-2);stroke-width:1;stroke-dasharray:3 3}
.chart .marker-label{font-size:10.5px;fill:var(--ink-2)}
.chart .hit{fill:transparent}
.chart .hit:hover{fill:color-mix(in srgb,var(--s1) 10%,transparent)}
.chart .stem{stroke:var(--axis);stroke-width:1.5}
.pt-ttd{fill:var(--s2);stroke:var(--surface);stroke-width:2}
.pt-ttr{fill:var(--s1);stroke:var(--surface);stroke-width:2}
.out-verified{fill:var(--good)} .out-proposed{fill:var(--s1)} .out-failed{fill:var(--critical)}
.out-none{fill:var(--neutral)} .out-unreported{fill:none;stroke:var(--neutral);stroke-width:1.5;stroke-dasharray:3 2}
.wide{overflow-x:auto;margin-inline:-4px;padding-inline:4px}
.wide>svg{min-width:600px}
@media (max-width:640px){.off,.ph-label{display:none}td.t{padding-right:4px}}
figure.signal{margin:0;min-width:0}
figure.signal figcaption{font:600 13px/1.3 var(--body);margin-bottom:6px}
figure.signal figcaption span{font-weight:400;color:var(--ink-2);margin-left:4px}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12.5px;color:var(--ink-2);margin-top:10px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
.legend i.round{border-radius:50%}
.action{display:grid;grid-template-columns:auto 1fr;gap:14px;align-items:start}
.badge{width:40px;height:40px;border-radius:10px;display:grid;place-items:center;background:var(--accent-soft);color:var(--accent)}
.badge svg{width:22px;height:22px}
.quote{font-family:var(--mono);font-size:12.5px;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink-2);
  background:var(--bg);border-radius:8px;padding:12px 14px;margin:10px 0 0;max-height:420px;overflow:auto}
details summary{cursor:pointer;font-weight:500}
.kind{font:500 11px/1 var(--mono);text-transform:uppercase;letter-spacing:.05em;padding:4px 7px;border-radius:4px;
  background:var(--accent-soft);color:var(--accent)}
footer{font-size:12.5px;color:var(--ink-2);display:flex;gap:14px;flex-wrap:wrap;justify-content:space-between}
#tip{position:fixed;pointer-events:none;background:var(--tip-bg);color:var(--tip-ink);font:12.5px/1.35 var(--body);
  padding:6px 9px;border-radius:6px;max-width:320px;z-index:5;opacity:0;transition:opacity .08s}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
@media (prefers-reduced-motion:reduce){#tip{transition:none}}
@media print{body{background:#fff}.card{break-inside:avoid}}
"""

TIP_JS = """
(function(){var t=document.getElementById('tip');if(!t)return;
function show(e){var s=e.target.getAttribute&&e.target.getAttribute('data-tip');if(!s){t.style.opacity=0;return}
t.textContent=s;t.style.opacity=1;var r=e.clientX!==undefined&&e.type!=='focusin'?{x:e.clientX,y:e.clientY}:
(function(b){return{x:b.left+b.width/2,y:b.top}})(e.target.getBoundingClientRect());
var w=t.offsetWidth,x=Math.min(window.innerWidth-w-8,Math.max(8,r.x-w/2));t.style.left=x+'px';t.style.top=(r.y-t.offsetHeight-12)+'px'}
document.addEventListener('mousemove',show);document.addEventListener('focusin',show);
document.addEventListener('mouseleave',function(){t.style.opacity=0});})();
"""

ICON_CHECK = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8.5l3 3 7-7" fill="none" stroke="var(--good)" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>'
ICON_WARN = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 2l6.5 11.5h-13z" fill="var(--warning)"/><path d="M8 6.5v3.2M8 11.6v.1" stroke="#0b0b0b" stroke-width="1.6" stroke-linecap="round"/></svg>'
ICON_CRIT = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5" fill="var(--critical)"/><path d="M8 4.8v3.8M8 11v.1" stroke="#fff" stroke-width="1.6" stroke-linecap="round"/></svg>'
ICON_OPEN = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="5.5" fill="none" stroke="var(--serious)" stroke-width="2"/></svg>'
ICON_WRENCH = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14.7 6.3a4 4 0 0 0-5.4 5.2L4 16.8V20h3.2l5.3-5.3a4 4 0 0 0 5.2-5.4l-2.6 2.6-2.4-.6-.6-2.4z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>'


def _status_chip(status: str) -> str:
    icon = ICON_CHECK if status == "Resolved" else ICON_OPEN
    cls = "good" if status == "Resolved" else "warning"
    return f'<span class="chip {cls}">{icon}{_e(status)}</span>'


def _severity_chip(sev: str) -> str:
    icon = ICON_CRIT if sev == "critical" else ICON_WARN
    cls = "critical" if sev == "critical" else "warning"
    return f'<span class="chip {cls}">{icon}Severity: {_e(sev)}</span>'


def _action_text(a: Action) -> tuple[str, str]:
    if a.mode == "executed":
        verdict = (
            "verified" if a.verified else "not verified" if a.verified is False else "unchecked"
        )
        return f"{a.name}({a.target})", f"Executed and {verdict}"
    if a.mode == "shadow":
        return f"{a.name}({a.target})", "Decided in shadow mode, not executed"
    if a.mode == "proposed":
        return a.name, "Proposed to a human"
    return "No action", "Nothing was changed"


def render_parts(rca: Rca, history: list[Past] | None = None) -> tuple[str, str, str]:
    """(title, style, body) so a caller can wrap or embed the page."""
    history = history or []
    ttd = _between(rca.started_at, rca.detected_at)
    ttdiag = _between(rca.detected_at, rca.reported_at)
    ttr = _between(rca.started_at, rca.resolved_at)
    act_title, act_note = _action_text(rca.action)
    t_ref = rca.started_at

    stats = [
        (
            "Time to detect",
            _dur(ttd),
            f"first signal {_hm(rca.started_at)} → alert {_hm(rca.detected_at)}",
        ),
        ("Time to diagnose", _dur(ttdiag), f"report posted {_hm(rca.reported_at)}"),
        ("Time to recover", _dur(ttr), f"healthy again {_hm(rca.resolved_at)}"),
        (
            "User-facing errors",
            "—" if rca.user_errors_pct is None else f"{rca.user_errors_pct:g}%",
            "peak share of failed requests",
        ),
    ]
    stats_html = "".join(
        f'<div class="stat"><span class="k">{k}</span><span class="v">{_e(v)}</span><span class="n">{_e(n)}</span></div>'
        for k, v, n in stats
    )

    events = sorted(rca.events, key=lambda e: e.at)
    lane_colors = {
        "signal": "var(--critical)",
        "detect": "var(--s2)",
        "diagnose": "var(--s1)",
        "remediate": "var(--s5)",
        "recover": "var(--good)",
    }
    rows = "".join(
        f'<tr><td class="t">{_hm(e.at)}</td><td class="t off">{_offset(e.at, t_ref)}</td>'
        f'<td><span class="lanekey" style="background:{lane_colors.get(e.lane, "var(--neutral)")}"></span>'
        f'<span class="ph-label">{LANE_TITLES.get(e.lane, e.lane)}</span></td><td>{_e(e.label)}'
        + (
            f'<div class="n" style="color:var(--ink-2);font-size:12.5px">{_e(e.detail)}</div>'
            if e.detail
            else ""
        )
        + "</td></tr>"
        for e in events
    )
    lanes_legend = "".join(
        f'<span><i class="round" style="background:{lane_colors[lane]}"></i>{LANE_TITLES[lane]}</span>'
        for lane in EVENT_LANES
        if any(e.lane == lane for e in events)
    )

    signals = "".join(signal_svg(s, rca) for s in rca.signals[:4])
    evidence = "".join(
        f'<tr><td class="mono" style="white-space:nowrap">{_e(tool)}</td><td>{_e(finding)}</td></tr>'
        for tool, finding in rca.evidence
    )
    follow = "".join(
        f'<tr><td>{_e(f.item)}</td><td><span class="kind">{_e(f.kind)}</span></td>'
        f"<td>{_e(f.owner)}</td><td>{_e(f.status)}</td></tr>"
        for f in rca.follow_ups
    )
    alerts = "".join(
        f'<tr><td class="mono">{_e(a.get("alertname", ""))}</td><td>{_e(a.get("severity", ""))}</td>'
        f'<td class="t">{_e(a.get("startsAt", ""))}</td><td class="mono">{_e(a.get("pod", "") or "")}</td></tr>'
        for a in rca.alerts
    )

    def bullets(items: list[str]) -> str:
        return "<ul class='clean'>" + "".join(f"<li>{_e(i)}</li>" for i in items) + "</ul>"

    patterns = ""
    if history:
        n = len(history)
        fixed = sum(1 for p in history if p.outcome == "verified")
        ttds = sorted(p.ttd_s for p in history if p.ttd_s is not None)
        med = ttds[len(ttds) // 2] if ttds else None
        same = sum(1 for p in history if p.signature == rca.signature)
        outcome_legend = "".join(
            f'<span><i class="out-{o}" style="{"border:1.5px dashed var(--neutral)" if o == "unreported" else f"background:var(--{ {'verified': 'good', 'proposed': 's1', 'failed': 'critical', 'none': 'neutral'}[o] })"}"></i>{OUTCOME_TITLES[o]}</span>'
            for o in OUTCOMES
            if any(p.outcome == o for p in history)
        )
        patterns = f"""
<section class="card" aria-labelledby="pat">
  <h2 id="pat">Incident and remediation patterns</h2>
  <p style="margin:0 0 14px;color:var(--ink-2);max-width:68ch">The last {n} incidents in this lab, including this one.
  {fixed} were fixed automatically and verified; the median time to detect is {_dur(med)}.
  This signature has been seen {same} time{"s" if same != 1 else ""}.</p>
  <div class="grid2" style="grid-template-columns:1fr">
    <div><h3>By signature and outcome</h3><div class="wide">{patterns_svg(history)}</div><div class="legend">{outcome_legend}</div></div>
    <div><h3>Minutes from fault to alert, and to a verified fix</h3><div class="wide">{speed_svg(history)}</div>
      <div class="legend"><span><i class="round" style="background:var(--s2)"></i>Time to detect</span>
      <span><i style="background:var(--s1)"></i>Time to verified fix</span></div></div>
  </div>
</section>"""

    body = f"""
<div class="page">
<header class="doc">
  <div class="eyebrow"><span>Incident report</span><span>{_e(rca.id)}</span><span>{_e(rca.namespace)} / {_e(rca.service)}</span></div>
  <h1>{_e(rca.title)}</h1>
  <div class="chips">{_status_chip(rca.status)}{_severity_chip(rca.severity)}
    <span class="chip">Signature <span class="mono">{_e(rca.signature or "none")}</span></span>
    <span class="chip">Confidence {_e(rca.confidence)}</span>
    <span class="chip mono">{rca.started_at.strftime("%d %b %Y %H:%M")} UTC</span></div>
</header>

<section class="card" aria-labelledby="sum"><h2 id="sum">Summary</h2><p class="lede">{_e(rca.summary)}</p></section>

<div class="stats" role="list">{stats_html}</div>

<section class="card" aria-labelledby="tl">
  <h2 id="tl">Timeline</h2>
  <div class="wide">{timeline_svg(rca)}</div>
  <div class="legend">{lanes_legend}<span><i style="background:var(--impact);border:1px solid var(--rule)"></i>Impact window</span></div>
  <div class="table-wrap" style="margin-top:14px"><table><thead><tr><th>UTC</th><th class="off">Offset</th><th><span class="ph-label">Phase</span></th><th>Event</th></tr></thead>
  <tbody>{rows}</tbody></table></div>
</section>

{f'<section class="card" aria-labelledby="sig"><h2 id="sig">Signals</h2><div class="grid2">{signals}</div></section>' if signals else ""}

<div class="grid2">
  <section class="card" aria-labelledby="imp"><h2 id="imp">Impact</h2><p style="margin:0">{_e(rca.impact)}</p></section>
  <section class="card" aria-labelledby="rc"><h2 id="rc">Root cause</h2>
    <dl class="facts"><dt>Trigger</dt><dd>{_e(rca.trigger)}</dd><dt>Cause</dt><dd>{_e(rca.root_cause)}</dd></dl>
    {("<h3 style='margin-top:14px'>Contributing factors</h3>" + bullets(rca.contributing)) if rca.contributing else ""}
  </section>
</div>

<section class="card" aria-labelledby="rem">
  <h2 id="rem">Remediation</h2>
  <div class="action"><div class="badge">{ICON_WRENCH}</div>
  <div><div class="mono" style="font-size:15px;font-weight:500">{_e(act_title)}</div>
  <div class="chips" style="margin-top:8px">
    {('<span class="chip good">' + ICON_CHECK + _e(act_note) + "</span>") if rca.action.verified else ('<span class="chip">' + _e(act_note) + "</span>")}
    {f'<span class="chip">Policy {_e(rca.action.policy)}</span>' if rca.action.policy else ""}
    {f'<span class="chip mono">{_hm(rca.action.at)} UTC</span>' if rca.action.at else ""}</div>
  {f'<p style="margin:10px 0 0;color:var(--ink-2)">Verification: <span class="mono">{_e(rca.action.evidence)}</span></p>' if rca.action.evidence else ""}
  </div></div>
</section>

{f'<section class="card" aria-labelledby="ev"><h2 id="ev">Evidence</h2><div class="table-wrap"><table><thead><tr><th>Source</th><th>Finding</th></tr></thead><tbody>{evidence}</tbody></table></div></section>' if evidence else ""}

<div class="grid2">
  <section class="card" aria-labelledby="ww"><h2 id="ww">What went well</h2>{bullets(rca.went_well)}</section>
  <section class="card" aria-labelledby="wb"><h2 id="wb">What didn't</h2>{bullets(rca.went_badly)}</section>
</div>

{f'<section class="card" aria-labelledby="fu"><h2 id="fu">Follow-ups</h2><div class="table-wrap"><table><thead><tr><th>Item</th><th>Type</th><th>Owner</th><th>Status</th></tr></thead><tbody>{follow}</tbody></table></div></section>' if follow else ""}

{patterns}

<section class="card" aria-labelledby="ap"><h2 id="ap">Appendix</h2>
  {f'<h3>Alerts</h3><div class="table-wrap"><table><thead><tr><th>Alert</th><th>Severity</th><th>Fired</th><th>Pod</th></tr></thead><tbody>{alerts}</tbody></table></div>' if alerts else ""}
  {f'<details style="margin-top:14px"><summary>Crew report as posted</summary><div class="quote">{_e(rca.crew_report)}</div></details>' if rca.crew_report else ""}
</section>

<footer><span>Written by the SRE crew from cluster evidence; times in UTC.</span>
<span class="mono">{_e(rca.id)} · generated {(rca.generated_at or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M")} UTC</span></footer>
</div>
<div id="tip" role="tooltip"></div>
"""
    title = f"{rca.id}: {rca.title}"
    return title, STYLE, body


FONTS = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500'
    '&family=IBM+Plex+Sans+Condensed:wght@600&family=IBM+Plex+Sans:wght@400;500;600&display=swap">'
)


def render_html(rca: Rca, history: list[Past] | None = None) -> str:
    """The full, self-contained HTML document."""
    title, style, body = render_parts(rca, history)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        f"<title>{_e(title)}</title>{FONTS}<style>{style}</style></head>"
        f"<body>{body}<script>{TIP_JS}</script></body></html>"
    )
