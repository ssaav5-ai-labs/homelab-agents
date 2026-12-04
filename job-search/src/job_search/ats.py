"""Fetch full job descriptions from public ATS APIs.

Supports Greenhouse, Lever and Ashby. Any other host is refused. LinkedIn
URLs return a refusal message.
"""

from __future__ import annotations

import json
import logging
import re
import time
from html import unescape
from urllib.parse import urlparse

import requests

logger = logging.getLogger("job-search")

ALLOWED_HOSTS = {
    "boards-api.greenhouse.io",
    "api.lever.co",
    "api.ashbyhq.com",
}

_TIMEOUT = 20
_MAX_BYTES = 1_048_576

BANNED_DOMAINS = {"linkedin.com", "www.linkedin.com"}


class AtsError(Exception):
    pass


def fetch_description(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or ""

    for domain in BANNED_DOMAINS:
        if host == domain or host.endswith(f".{domain}"):
            return (
                "LinkedIn links can't be fetched: "
                "paste the ad's text, or the employer's own job link"
            )

    if host not in ALLOWED_HOSTS:
        raise AtsError(f"host {host} is not an allowed ATS API")

    try:
        resp = requests.get(url, timeout=_TIMEOUT, stream=True)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise AtsError(f"ATS request failed: {exc}") from exc

    content_length = resp.headers.get("content-length")
    if content_length and int(content_length) > _MAX_BYTES:
        raise AtsError(f"response too large: {content_length} bytes")

    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=8192):
        chunks.append(chunk)
        total += len(chunk)
        if total > _MAX_BYTES:
            raise AtsError(f"response exceeded {_MAX_BYTES} byte cap")

    return b"".join(chunks).decode("utf-8", errors="replace")


def extract_text_from_json(data: dict, source: str) -> str:
    if source == "greenhouse":
        return data.get("content", "")
    if source == "lever":
        parts = []
        for section in data.get("sections", []):
            parts.append(section.get("text", ""))
        return "\n\n".join(parts)
    if source == "ashby":
        return data.get("descriptionHtml", "") or data.get("description", "")
    return str(data)


# --- Lookup by company + title (used by daily triage) -----------------------------

_LOOKUP_TIMEOUT = 8
_COMPANY_SUFFIXES = re.compile(
    r"\b(ltd|limited|inc|llc|plc|gmbh|group|technologies|technology|labs|hq|ireland|uk)\b\.?",
    re.IGNORECASE,
)
_STOPWORDS = {"the", "of", "and", "&", "-", "–", "a", "an", "in", "for", "at", "remote", "hybrid"}


def _slug_candidates(company: str) -> list[str]:
    base = _COMPANY_SUFFIXES.sub(" ", company.split("|")[0]).lower()
    words = re.findall(r"[a-z0-9]+", base)
    if not words:
        return []
    joined = "".join(words)
    dashed = "-".join(words)
    return [joined] if joined == dashed else [joined, dashed]


def _title_tokens(title: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if w not in _STOPWORDS}


def title_similarity(a: str, b: str) -> float:
    ta, tb = _title_tokens(a), _title_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _html_to_text(html: str) -> str:
    text = unescape(html or "")
    text = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _get_json(url: str):
    """GET an allowed ATS API URL and parse JSON; ``None`` on any failure (404 = no board)."""
    try:
        with requests.get(url, timeout=_LOOKUP_TIMEOUT, stream=True) as resp:
            if resp.status_code != 200:
                return None
            body = bytearray()
            for chunk in resp.iter_content(chunk_size=65536):
                body.extend(chunk)
                if len(body) > 8 * _MAX_BYTES:
                    return None
        return json.loads(body.decode("utf-8", errors="replace"))
    except (requests.RequestException, ValueError):
        return None


def _greenhouse_text(slug: str, job_id) -> str:
    data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{int(job_id)}")
    return _html_to_text(data.get("content", "")) if isinstance(data, dict) else ""


def _board_jobs(slug: str) -> list[tuple[str, str, str]]:
    """Return ``[(title, text, url)]`` from the first ATS that has a public board for ``slug``.

    Greenhouse lists titles only (big boards are many MB with content); its text is
    fetched per job, after a title match, and stored as ``"greenhouse:<id>"``.
    """
    data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    if isinstance(data, dict) and data.get("jobs"):
        return [(j.get("title", ""), f"greenhouse:{j.get('id', '')}",
                 j.get("absolute_url", "")) for j in data["jobs"] if j.get("id")]
    data = _get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if isinstance(data, list) and data:
        out = []
        for j in data:
            parts = [j.get("descriptionPlain", "")]
            for lst in j.get("lists", []) or []:
                parts.append(f"{lst.get('text', '')}\n{_html_to_text(lst.get('content', ''))}")
            parts.append(j.get("additionalPlain", ""))
            out.append((j.get("text", ""), "\n\n".join(p for p in parts if p),
                        j.get("hostedUrl", "")))
        return out
    data = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if isinstance(data, dict) and data.get("jobs"):
        return [(j.get("title", ""), j.get("descriptionPlain", "")
                 or _html_to_text(j.get("descriptionHtml", "")), j.get("jobUrl", ""))
                for j in data["jobs"]]
    return []


class AdLookup:
    """Find a role's full ad on the employer's public Greenhouse, Lever or Ashby board.

    Boards are cached per company for the run, so a digest with several roles from one
    employer costs one set of requests. ``budget_s`` caps the total time spent on
    lookups; after that every role is scored title-only. Never touches LinkedIn.
    """

    def __init__(self, min_similarity: float = 0.6, budget_s: float | None = None):
        self.min_similarity = min_similarity
        self.budget_s = budget_s
        self.spent_s = 0.0
        self._boards: dict[str, tuple[str, list[tuple[str, str, str]]]] = {}

    @property
    def exhausted(self) -> bool:
        return self.budget_s is not None and self.spent_s >= self.budget_s

    def _jobs_for(self, company: str) -> tuple[str, list[tuple[str, str, str]]]:
        key = company.strip().lower()
        if key not in self._boards:
            found: tuple[str, list[tuple[str, str, str]]] = ("", [])
            for slug in _slug_candidates(company):
                jobs = _board_jobs(slug)
                if jobs:
                    found = (slug, jobs)
                    break
            self._boards[key] = found
        return self._boards[key]

    def find(self, company: str, title: str) -> tuple[str, str]:
        """Return ``(ad_text, url)`` for the best title match, or ``("", "")``."""
        if not company or not title:
            return "", ""
        key = company.strip().lower()
        if key not in self._boards and self.exhausted:
            return "", ""
        started = time.monotonic()
        try:
            slug, jobs = self._jobs_for(company)
            best, best_sim = None, 0.0
            for job in jobs:
                sim = title_similarity(title, job[0])
                if sim > best_sim:
                    best, best_sim = job, sim
            if not best or best_sim < self.min_similarity:
                return "", ""
            text = best[1]
            if text.startswith("greenhouse:"):
                text = _greenhouse_text(slug, text.split(":", 1)[1])
            return (text, best[2]) if text.strip() else ("", "")
        finally:
            self.spent_s += time.monotonic() - started
