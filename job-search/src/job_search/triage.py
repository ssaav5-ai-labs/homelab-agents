"""Daily job-triage entry point (CronJob).

Reads unseen job-alert emails from the dedicated mailbox via IMAP
(BODY.PEEK, read-only), filters by allowed From addresses, parses them,
applies deterministic rules, scores with ``fast``, and writes
``digests/YYYY-MM-DD.md`` into the vault.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import imaplib
import logging
import os
import re
import socket
import ssl
import sys
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from .ats import AdLookup
from .parse import parse_alert as _parse_alert
from .rules import evaluate_rules
from .score import score_role as _score_role
from .vault import (
    read_digest,
    read_processed_state,
    read_recent_digests,
    read_roles,
    render_processed_state,
    write_digest_and_state,
)

logger = logging.getLogger("job-search.triage")

ENABLED = os.environ.get("JOB_TRIAGE_ENABLED", "0") in ("1", "true", "yes")
# Backfill: re-assess every alert in the IMAP window, ignoring processed.txt and
# the recent-digest dedupe, and write digests/<date>-backfill.md (not posted by Hermes).
BACKFILL = os.environ.get("TRIAGE_BACKFILL", "0") in ("1", "true", "yes")
_JOB_ID_RE = re.compile(r"/jobs/view/(\d+)")


def _since_days() -> int:
    return int(os.environ.get("TRIAGE_SINCE_DAYS", "2"))

_DEFAULT_ALLOWED_SENDERS = "jobalerts-noreply@linkedin.com"


def _allowed_senders() -> set[str]:
    raw = os.environ.get("TRIAGE_ALLOWED_SENDERS", _DEFAULT_ALLOWED_SENDERS)
    return {a.strip().lower() for a in raw.split(",") if a.strip()}


def _connect_via_proxy(
    proxy_url: str, host: str, port: int, ctx: ssl.SSLContext
) -> ssl.SSLSocket:
    """Open a CONNECT tunnel through an HTTP proxy and wrap it in TLS."""
    pr = urlparse(proxy_url)
    if pr.scheme != "http":
        raise ValueError(f"IMAP_PROXY must be an http:// URL, got {proxy_url!r}")
    sock = socket.create_connection((pr.hostname, pr.port or 3128), timeout=30)
    sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("proxy closed during CONNECT")
        buf += chunk
    status = buf.split(b"\r\n", 1)[0].decode(errors="replace")
    if status.split()[1] != "200":
        raise ConnectionError(f"proxy CONNECT refused: {status}")
    return ctx.wrap_socket(sock, server_hostname=host)


class _ProxyIMAP4(imaplib.IMAP4):
    """IMAP4 over a pre-built CONNECT tunnel; ``_create_socket`` returns the TLS socket."""

    def __init__(self, host: str, port: int, tunnel_socket: ssl.SSLSocket, timeout: int = 30):
        self._tunnel_socket = tunnel_socket
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout) -> ssl.SSLSocket:
        return self._tunnel_socket


def _imap_connect() -> imaplib.IMAP4:
    host = os.environ["IMAP_HOST"]
    user = os.environ["IMAP_USER"]
    password = os.environ["IMAP_APP_PASSWORD"]

    ctx = ssl.create_default_context()
    proxy = os.environ.get("IMAP_PROXY")
    if proxy:
        tunnel = _connect_via_proxy(proxy, host, 993, ctx)
        conn = _ProxyIMAP4(host, 993, tunnel, timeout=30)
    else:
        conn = imaplib.IMAP4_SSL(host, 993, ssl_context=ctx)
    conn.login(user, password)
    return conn


def _fetch_new_alerts(conn: imaplib.IMAP4) -> list[bytes]:
    conn.select("INBOX", readonly=True)
    since = (datetime.now(UTC).date() - timedelta(days=_since_days())).strftime("%d-%b-%Y")
    typ, data = conn.search(None, "SINCE", since)
    if typ != "OK":
        logger.warning("IMAP SEARCH failed: %s", typ)
        return []
    ids = data[0].split()
    if not ids:
        logger.info("no messages since %s", since)
        return []

    logger.info("fetching %d messages since %s with BODY.PEEK", len(ids), since)
    bodies: list[bytes] = []
    for msg_id in ids:
        typ, data = conn.fetch(msg_id, "(BODY.PEEK[])")
        if typ != "OK":
            logger.warning("IMAP FETCH %s failed: %s", msg_id, typ)
            continue
        bodies.append(data[0][1])

    return bodies


def _extract(msg_bytes: bytes) -> tuple[str, str, str, str, bool, bool]:
    """Return (from_addr, dedup_key, plain, html, used_fallback, rejected).

    ``dedup_key`` is the sha256 of the Message-ID header, or of ``Date|From|Subject``
    when there is no Message-ID (``used_fallback`` is then True). ``rejected`` is True
    when the sender is not in the allowed list (plain and html are empty in that case).
    """
    msg = email.message_from_bytes(msg_bytes, policy=email.policy.default)
    from_addr = msg.get("From", "")

    message_id = (msg.get("Message-ID") or "").strip()
    used_fallback = not message_id
    if message_id:
        dedup_key = hashlib.sha256(message_id.encode()).hexdigest()
    else:
        combined = "|".join([msg.get("Date", ""), from_addr, msg.get("Subject", "")])
        dedup_key = hashlib.sha256(combined.encode()).hexdigest()

    from_addr_low = from_addr.lower()
    allowed = _allowed_senders()
    if not any(addr in from_addr_low for addr in allowed):
        logger.info("ignoring message from %s (not in allowed senders)", from_addr)
        return from_addr, dedup_key, "", "", used_fallback, True

    plain = ""
    html = ""
    for part in msg.walk():
        ct = part.get_content_type()
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        decoded = payload.decode("utf-8", errors="replace")
        if ct == "text/plain" and not plain:
            plain = decoded
        elif ct == "text/html" and not html:
            html = decoded

    return from_addr, dedup_key, plain, html, used_fallback, False


def _shortlist_lines(role, result: dict) -> list[str]:
    return [
        f"### {role.title} at {role.company}",
        f"- Score: {result.get('score', '?')}/100{_basis(result)}",
        f"- Why: {result.get('why', '')}",
        f"- Gaps: {result.get('gaps', '')}",
        f"- URL: {_short_url(role)}",
        f"- Source: {role.source} ({role.source_id})",
        "",
    ]


def _tier(score: int, threshold: int, medium: int) -> str:
    if score >= threshold:
        return "high"
    if score >= medium:
        return "medium"
    return "low"


def _tier_counts(scored: list, threshold: int, medium: int) -> dict[str, int]:
    counts = {"high": 0, "medium": 0, "low": 0}
    for _role, result, _flag in scored:
        counts[_tier(result.get("score", 0), threshold, medium)] += 1
    return counts


def _short_url(role) -> str:
    if role.source == "linkedin" and role.source_id:
        return f"https://www.linkedin.com/jobs/view/{role.source_id}/"
    return role.url


def _tier_lines(scored: list, threshold: int, medium: int) -> list[str]:
    """Every scored role, grouped High / Medium / Low, so the profile can be tuned.

    Each entry keeps a ``- Source:`` line so the digest dedupe still matches it.
    """
    if not scored:
        return []
    names = {"high": f"High ({threshold}+)", "medium": f"Medium ({medium}-{threshold - 1})",
             "low": f"Low (under {medium})"}
    lines = ["## All scored roles"]
    for tier in ("high", "medium", "low"):
        group = [x for x in scored if _tier(x[1].get("score", 0), threshold, medium) == tier]
        if not group:
            continue
        lines.append(f"### {names[tier]}")
        for role, result, flag in group:
            where = f" · {role.location}" if role.location else ""
            mark = f" · ⚑ {flag}" if flag else ""
            lines.append(f"- **{result.get('score', '?')}** {role.title} at {role.company}"
                         f"{where}{mark}{_basis(result)}")
            lines.append(f"  - Why: {result.get('why', '')}")
            lines.append(f"  - Source: {role.source} ({role.source_id}) · {_short_url(role)}")
        lines.append("")
    return lines


def _title_only_text(role) -> str:
    lines = [f"Title: {role.title}", f"Company: {role.company}"]
    if role.location:
        lines.append(f"Location: {role.location}")
    return "\n".join(lines)


def _score_one(role, lookup: AdLookup) -> dict:
    """Score on the full ad when one is found (alert text or public ATS), else title-only."""
    if role.description:
        return _score_role(role.description, title=role.title)
    try:
        ad, url = lookup.find(role.company, role.title)
    except Exception as exc:  # a lookup failure must never cost the role its score
        logger.warning("ad lookup failed for %s: %s", role.company, exc)
        ad, url = "", ""
    if ad:
        result = _score_role(f"{role.title} at {role.company}\n\n{ad}", title=role.title)
        result["ad_url"] = url
        return result
    return _score_role(_title_only_text(role), title=role.title, title_only=True)


def _basis(result: dict) -> str:
    if result.get("ad_url"):
        return f" · full ad: {result['ad_url']}"
    if result.get("title_only"):
        return " · title-only"
    return ""


def run() -> None:
    if not ENABLED:
        logger.info("job triage disabled (JOB_TRIAGE_ENABLED!=1)")
        return

    started = time.monotonic()
    logger.info("triage started")
    today = datetime.now(UTC).strftime("%Y-%m-%d")

    processed_state = read_processed_state()

    digest_name = f"{today}-backfill" if BACKFILL else today
    existing_digest = "" if BACKFILL else read_digest(today)
    job_links = 0

    try:
        conn = _imap_connect()
    except Exception as exc:
        logger.error("IMAP connect failed: %s", exc)
        lines = [f"# Triage {today}", "", f"IMAP connect failed: {exc}"]
        state_text = render_processed_state(processed_state, today)
        write_digest_and_state(today, "\n".join(lines), state_text)
        return
    logger.info("IMAP login ok")

    try:
        alerts = _fetch_new_alerts(conn)
        conn.logout()
    except Exception as exc:
        logger.error("IMAP fetch failed: %s", exc)
        conn.logout()
        lines = [f"# Triage {today}", "", f"IMAP fetch failed: {exc}"]
        state_text = render_processed_state(processed_state, today)
        write_digest_and_state(today, "\n".join(lines), state_text)
        return
    logger.info("alerts fetched=%d", len(alerts))

    all_records = []
    ignored = 0
    already_processed = 0
    for raw in alerts:
        extracted = _extract(raw)
        _from_addr, dedup_key, plain, html, used_fallback, rejected = extracted
        if dedup_key in processed_state and not BACKFILL:
            already_processed += 1
            logger.info("email already processed: %s", dedup_key)
            continue
        processed_state[dedup_key] = today
        if rejected:
            ignored += 1
            continue
        if plain:
            records = _parse_alert(plain, "text/plain")
            if not records and html:
                records = _parse_alert(html, "text/html")
        elif html:
            records = _parse_alert(html, "text/html")
        else:
            continue
        job_links += len(set(_JOB_ID_RE.findall(plain or html)))
        all_records.extend(records)

    parsed_count = len(all_records)
    logger.info(
        "parsed %d records from %d job links, ignored %d messages, already processed=%d",
        parsed_count, job_links,
        ignored, already_processed,
    )

    recent_digests = read_recent_digests(14)
    recent_source_ids: set[str] = set()
    for content in recent_digests.values():
        for m in re.finditer(r"- Source: linkedin \((\d+)\)", content):
            recent_source_ids.add(m.group(1))
    for role in read_roles():
        if role.get("source_id"):
            recent_source_ids.add(role["source_id"])

    if recent_source_ids and not BACKFILL:
        filtered = []
        digest_skipped = 0
        for rec in all_records:
            if rec.source_id in recent_source_ids:
                digest_skipped += 1
                continue
            filtered.append(rec)
        logger.info("digest dedupe skipped=%d", digest_skipped)
        all_records = filtered

    evaluated = evaluate_rules(all_records)
    # roles already in the pipeline (roles/) are not re-scored
    to_score = [(r, reason) for r, reason in evaluated
                if not (reason or "").startswith("seen:")]
    passed = [r for r, reason in to_score if not reason]
    logger.info("kept=%d flagged=%d", len(passed), len(to_score) - len(passed))

    scored = []
    lookup = AdLookup(budget_s=float(os.environ.get("TRIAGE_LOOKUP_BUDGET_S", "300")))
    ads_found = 0
    for i, role_flag in enumerate(to_score, 1):
        role, flag = role_flag
        if i % 10 == 0:
            logger.info("scoring %d/%d (ads found=%d, lookup %.0fs, elapsed %.0fs)", i,
                        len(to_score), ads_found, lookup.spent_s, time.monotonic() - started)
        try:
            result = _score_one(role, lookup)
            if result.get("ad_url"):
                ads_found += 1
            scored.append((role, result, flag))
        except Exception as exc:
            logger.error("score failed: %s", exc)
    logger.info("full ads found=%d of %d (lookup %.0fs%s)", ads_found, len(to_score),
                lookup.spent_s, ", budget used up" if lookup.exhausted else "")

    scored.sort(key=lambda x: x[1].get("score", 0), reverse=True)
    cap = int(os.environ.get("DAILY_CAP", "5"))
    threshold = int(os.environ.get("SHORTLIST_THRESHOLD", "70"))
    medium = int(os.environ.get("TIER_MEDIUM", "50"))
    shortlist = [(r, s) for r, s, flag in scored
                 if not flag and s.get("score", 0) >= threshold][:cap]
    logger.info("shortlisted=%d scored=%d", len(shortlist), len(scored))
    tier_lines = _tier_lines(scored, threshold, medium)

    if existing_digest and scored:
        new_lines = []
        for role, result in shortlist:
            new_lines.extend(_shortlist_lines(role, result))
        new_lines.extend(tier_lines)
        digest_content = existing_digest.rstrip() + "\n\n" + "\n".join(new_lines)
    else:
        counts = _tier_counts(scored, threshold, medium)
        lines = [
            f"# {'Backfill' if BACKFILL else 'Daily'} digest {today}",
            "",
            f"Alerts: {len(alerts)}, ignored: {ignored}, already processed: {already_processed}, "
            f"after rules: {len(passed)}, shortlist: {len(shortlist)}",
            f"Job links in new emails: {job_links}, parsed roles: {parsed_count}",
            f"Scored: {len(scored)} (high {counts['high']}, medium {counts['medium']}, "
            f"low {counts['low']}; ⚑ = failed a profile rule)",
            f"Full ads found on public job boards: {ads_found} of {len(scored)} "
            f"(the rest are scored on title, company and location only)",
            f"Threshold: {threshold}, medium from: {medium}, cap: {cap}",
            "",
        ]

        if shortlist:
            lines.append("## Shortlist")
            for role, result in shortlist:
                lines.extend(_shortlist_lines(role, result))
        else:
            lines.append("No roles above threshold.")
            lines.append("")

        lines.extend(tier_lines)

        digest_content = "\n".join(lines)

    state_text = render_processed_state(processed_state, today)
    commit_sha = write_digest_and_state(digest_name, digest_content, state_text)
    logger.info("digest path=%s", f"job-search/digests/{digest_name}.md")
    logger.info("commit sha=%s", commit_sha)
    logger.info("done in %.1fs", time.monotonic() - started)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        run()
    except Exception as exc:
        logger.error("triage failed: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()