"""Per-call trace lines for the crews' tool calls.

Every tool call the crew makes during an investigation produces one JSON log
line on the "sre-crews.trace" logger. Investigation start/end lines are also
logged.

Uses the CrewAI event bus (crewai.events.event_bus.crewai_event_bus) to hook
into tool execution events without monkeypatching. Only the ToolUsage* events
are traced: MCP tools reach the agent as ``MCPNativeTool`` (a BaseTool), so an
MCP call already emits ToolUsage* events. CrewAI's MCP client also emits
MCPToolExecution* events for the same call; handling those as well would log
every MCP call twice.

A single contextvar holds a mutable dict with episode-scoped state (seq,
tool_count, tool_start, etc.) so that the thread-pool-dispatched sync handlers
share state via the dict object rather than through contextvar reassignment
(which would be isolated by contextvars.copy_context).
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from crewai.events.event_bus import crewai_event_bus
from crewai.events.types.tool_usage_events import (
    ToolUsageErrorEvent,
    ToolUsageFinishedEvent,
    ToolUsageStartedEvent,
)

from .redact import redact, redact_text

TRACE_LOGGER_NAME = "sre-crews.trace"
trace_logger = logging.getLogger(TRACE_LOGGER_NAME)

ARG_LIMIT = 500
RESULT_LIMIT = 1500
_EPISODE_KEY_LEN = 12

# Mutable dict shared across all context copies — handlers mutate it in-place
# so state is visible regardless of contextvars.copy_context isolation.
_trace_state: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "trace_state", default=None
)


def episode_key(alert: dict[str, Any]) -> str:
    """Stable short id: sha256 of alertname + sorted labels + startsAt, first 12 hex chars.

    Label-order independent: sorts labels alphabetically before hashing.
    """
    labels = alert.get("labels")
    if isinstance(labels, dict):
        sorted_labels = ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
        alertname = labels.get("alertname", "")
    else:
        sorted_labels = json.dumps(labels, sort_keys=True) if labels else ""
        alertname = ""

    starts_at = alert.get("startsAt", "") or ""
    raw = f"{alertname}|{sorted_labels}|{starts_at}"
    return hashlib.sha256(raw.encode()).hexdigest()[:_EPISODE_KEY_LEN]


def configure_trace_logging(stream: Any = None) -> None:
    """One JSON object per line on stdout, without Rich wrapping or propagation.

    FastMCP puts a Rich handler on the root logger that wraps long lines and
    adds a timestamp column; the game-day scorer and Loki need the bare JSON,
    so this logger writes to its own handler and does not propagate to root.
    """
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    trace_logger.handlers[:] = [handler]
    trace_logger.setLevel(logging.INFO)
    trace_logger.propagate = False


def _log_record(record: dict[str, Any]) -> None:
    trace_logger.info(json.dumps(record, sort_keys=True, default=str))


def _handle_tool_start(_source: Any, event: Any) -> None:
    state = _trace_state.get()
    if state is None:
        return
    state["tool_start"] = time.monotonic()


def _handle_tool_finish(_source: Any, event: Any) -> None:
    state = _trace_state.get()
    if state is None:
        return
    start = state.get("tool_start", 0.0)
    duration_ms = int((time.monotonic() - start) * 1000) if start else None

    state["seq"] = state.get("seq", 0) + 1
    state["tool_count"] = state.get("tool_count", 0) + 1

    tool_name = event.tool_name
    tool_args = getattr(event, "tool_args", None)

    result_value = ""
    if hasattr(event, "output"):
        result_value = event.output if event.output is not None else ""
    elif hasattr(event, "result"):
        result_value = event.result if event.result is not None else ""

    _emit_tool_line(
        state=state,
        ok=True,
        tool_name=tool_name,
        tool_args=tool_args,
        result_value=result_value,
        duration_ms=duration_ms,
    )


def _handle_tool_error(_source: Any, event: Any) -> None:
    state = _trace_state.get()
    if state is None:
        return
    start = state.get("tool_start", 0.0)
    duration_ms = int((time.monotonic() - start) * 1000) if start else None

    state["seq"] = state.get("seq", 0) + 1
    state["tool_count"] = state.get("tool_count", 0) + 1

    _emit_tool_line(
        state=state,
        ok=False,
        tool_name=event.tool_name,
        tool_args=getattr(event, "tool_args", None),
        result_value=getattr(event, "error", str(event)),
        duration_ms=duration_ms,
    )


def _emit_tool_line(
    state: dict[str, Any],
    ok: bool,
    tool_name: str,
    tool_args: Any,
    result_value: Any,
    duration_ms: int | None,
) -> None:
    args_str = json.dumps(redact(tool_args, limit=None), default=str)
    if len(args_str) > ARG_LIMIT:
        args_str = args_str[:ARG_LIMIT] + f"… [{len(args_str) - ARG_LIMIT} more chars]"

    result_str = redact_text(str(result_value), limit=RESULT_LIMIT)

    _log_record(
        {
            "event": "tool_call",
            "episode": state["episode"],
            "seq": state["seq"],
            "tool": tool_name,
            "args": args_str,
            "result": result_str,
            "ok": ok,
            "duration_ms": duration_ms,
            "ts": datetime.now(UTC).isoformat(),
        }
    )


@contextmanager
def trace_investigation(episode: str):
    """Scope tool-trace listeners to one investigation episode.

    Registers handlers on the CrewAI event bus before the crew runs and
    unregisters them afterwards.  A contextvar-scoped mutable state dict
    ensures that concurrent investigations (should they happen later) cannot
    mix, even though the server currently serialises with ``_busy``.
    """
    state: dict[str, Any] = {
        "episode": episode,
        "seq": 0,
        "tool_count": 0,
        "tool_start": 0.0,
    }
    token = _trace_state.set(state)

    _log_record(
        {
            "event": "investigation",
            "episode": episode,
            "phase": "start",
            "tool_calls": 0,
            "ts": datetime.now(UTC).isoformat(),
        }
    )
    investigation_start = time.monotonic()

    crewai_event_bus.register_handler(ToolUsageStartedEvent, _handle_tool_start)
    crewai_event_bus.register_handler(ToolUsageFinishedEvent, _handle_tool_finish)
    crewai_event_bus.register_handler(ToolUsageErrorEvent, _handle_tool_error)

    try:
        yield
    finally:
        # Handlers run on the bus's thread pool; let queued ones finish so the
        # end line comes after every tool line and counts them all.
        crewai_event_bus.flush(timeout=5.0)
        crewai_event_bus.off(ToolUsageStartedEvent, _handle_tool_start)
        crewai_event_bus.off(ToolUsageFinishedEvent, _handle_tool_finish)
        crewai_event_bus.off(ToolUsageErrorEvent, _handle_tool_error)

        duration_ms = int((time.monotonic() - investigation_start) * 1000)
        _log_record(
            {
                "event": "investigation",
                "episode": episode,
                "phase": "end",
                "tool_calls": state["tool_count"],
                "duration_ms": duration_ms,
                "ts": datetime.now(UTC).isoformat(),
            }
        )

        _trace_state.reset(token)
