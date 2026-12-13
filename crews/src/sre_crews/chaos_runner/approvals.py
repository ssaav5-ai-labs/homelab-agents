"""Human decisions during a game day, in a private Slack channel (ADR-0044).

The runner posts cards to the approvals channel; the human answers from a phone.
Cards never carry fault IDs or the ground truth: they name the run and slot and
point at the private records repo, so nothing in Slack can leak the answer key.

- **Judge disagreement:** when the two RCA judges disagree, the lower verdict
  counts (the safe default) and a card asks the operator to label the episode
  by replying in its thread with ``right``, ``partly`` or ``wrong``. Only the
  operator's Slack user ID counts; other replies are ignored and logged. No
  answer before the wait ends leaves the lower verdict in place.
- **Cycle digest:** one card per cycle with each slot's score and flags, and how
  many labels are still wanted.

PR approvals don't happen here: a ``needs-human`` PR is approved in GitHub
(ADR-0044 option 1), and the breaker is reset through Hermes's own approval
buttons on lab-actions.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

LABELS = ("right", "partly", "wrong")


class Approvals(Protocol):
    operator: str

    async def post(self, text: str, thread: str | None = None) -> str | None:
        """Post a card (or a reply in ``thread``); return its ts, or None if not posted."""
        ...

    async def replies(self, ts: str) -> list[tuple[str, str]]:
        """Thread replies to a card, oldest first, as (user_id, text)."""
        ...


class NoApprovals:
    """Used when the approvals channel isn't configured: posts nothing."""

    operator = ""

    async def post(self, text: str, thread: str | None = None) -> str | None:  # noqa: ARG002
        return None

    async def replies(self, ts: str) -> list[tuple[str, str]]:  # noqa: ARG002
        return []


def parse_label(text: str) -> str | None:
    """The label a reply gives: its first word, if that's right, partly or wrong."""
    words = re.findall(r"[a-z]+", text.lower())
    return words[0] if words and words[0] in LABELS else None


def judge_card(run_id: str, cycle: int, slot: int) -> str:
    return (
        f":scales: *Judges disagreed* on run `{run_id}`, cycle {cycle}, slot {slot}.\n"
        "The lower verdict counts until you label it.\n"
        f"Read the episode in the records repo (`runs/{run_id}/episodes.jsonl`, slot {slot}), "
        "then reply in this thread with *right*, *partly* or *wrong*."
    )


def digest_card(
    run_id: str,
    cycle: int,
    slots: Sequence[tuple[int, Any]],
    stopped: str | None,
    labels_wanted: int,
) -> str:
    lines = [f":bar_chart: *Cycle {cycle} done* (run `{run_id}`)"]
    for slot, s in slots:
        flags = f" · {', '.join(s.flags)}" if s.flags else ""
        lines.append(f"• slot {slot}: {s.total}/100{flags}")
    if not slots:
        lines.append("• no slot was scored")
    if stopped:
        lines.append(f":octagonal_sign: stopped: {stopped}")
    if labels_wanted:
        lines.append(f":hourglass: {labels_wanted} judge label(s) wanted: reply in their threads")
    else:
        lines.append("Nothing is waiting for you.")
    return "\n".join(lines)


@dataclass
class LabelResult:
    labels: dict[int, str] = field(default_factory=dict)
    ignored: list[dict[str, Any]] = field(default_factory=list)


async def collect_labels(
    approvals: Approvals,
    cards: dict[int, str],
    clock: Any,
    wait_seconds: int,
    poll_seconds: int = 60,
) -> LabelResult:
    """Wait up to ``wait_seconds`` for the operator to label each card (slot -> ts).

    The operator's latest valid reply wins. Replies from anyone else, or that
    aren't a label, are ignored and returned so the run log can record them.
    """
    result = LabelResult()
    seen: set[tuple[str, int]] = set()
    waited = 0
    while True:
        for slot, ts in cards.items():
            for i, (user, text) in enumerate(await approvals.replies(ts)):
                label = parse_label(text)
                if user == approvals.operator and label:
                    result.labels[slot] = label
                elif (ts, i) not in seen:
                    why = "not the operator" if user != approvals.operator else "not a label"
                    result.ignored.append({"slot": slot, "user": user, "why": why})
                seen.add((ts, i))
        if len(result.labels) == len(cards) or waited >= wait_seconds:
            return result
        step = min(poll_seconds, wait_seconds - waited)
        await clock.sleep(step)
        waited += step


TIMED_OUT = ":hourglass_flowing_sand: No reply in time: the safe default stands."


async def acknowledge(approvals: Approvals, cards: dict[int, str], got: LabelResult) -> None:
    """Answer each card in its thread, so the outcome shows on the phone too."""
    for slot, ts in cards.items():
        label = got.labels.get(slot)
        text = f":white_check_mark: Recorded *{label}*." if label else TIMED_OUT
        await approvals.post(text, thread=ts)
