"""Per-topic usage tracker.

Aggregates context size, session token totals, cost, and rate-limit info
from Claude Code stream-json events. Used to render the pinned-message
status header for each Telegram topic.

Two data paths feed the tracker:

- ``observe_event(channel_key, raw)`` — raw stream-json events from a
  live agent run. Extracts ``assistant.message.usage``,
  ``rate_limit_event``, and the final ``result.usage`` / ``result.modelUsage``
  payloads.
- ``set_context(channel_key, used, total)`` — out-of-band ``/context``
  query results, used when the live stream's ``input_tokens`` does not
  reflect the post-resume context size accurately enough.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from telegram_bot.core.types import ChannelKey

_BAR_WIDTH = 6
_FILLED = "█"
_EMPTY = "░"


@dataclass
class _RateLimit:
    """Single rate-limit window state (5-hour or weekly)."""

    status: str = "unknown"  # "allowed" | "warning" | "exceeded" | "unknown"
    resets_at: int | None = None  # unix epoch seconds
    last_seen_ts: float = 0.0  # monotonic time of last event


@dataclass
class TopicUsageState:
    """Per-topic accumulated usage state."""

    # Context
    context_used: int | None = None
    context_total: int | None = None
    context_pct: float | None = None  # 0..1, set by set_context (authoritative)

    # Cumulative session tokens (from result.usage)
    session_input: int = 0
    session_output: int = 0
    session_cache_read: int = 0
    session_cache_creation: int = 0
    session_cost_usd: float = 0.0
    turns: int = 0

    # Last seen model name from stream
    model: str | None = None

    # Rate limits (per-account, but stored per-topic for simplicity)
    five_hour: _RateLimit = field(default_factory=_RateLimit)
    weekly: _RateLimit = field(default_factory=_RateLimit)

    last_updated: float = 0.0


class UsageTracker:
    """Aggregates usage events per (chat_id, thread_id) channel."""

    def __init__(self) -> None:
        self._states: dict[ChannelKey, TopicUsageState] = {}

    def get(self, channel_key: ChannelKey) -> TopicUsageState:
        state = self._states.get(channel_key)
        if state is None:
            state = TopicUsageState()
            self._states[channel_key] = state
        return state

    def clear(self, channel_key: ChannelKey) -> None:
        self._states.pop(channel_key, None)

    def observe_event(self, channel_key: ChannelKey, raw: dict[str, Any]) -> None:
        """Feed one raw stream-json event into the tracker.

        Safe to call on any event type — non-relevant events are no-ops.
        Never raises on malformed payloads (logs nothing, just skips).
        """
        event_type = raw.get("type")
        state = self.get(channel_key)
        now = time.monotonic()

        try:
            if event_type == "assistant":
                _ingest_assistant(state, raw)
            elif event_type == "rate_limit_event":
                _ingest_rate_limit(state, raw, now)
            elif event_type == "result":
                _ingest_result(state, raw)
        except (TypeError, KeyError, ValueError):
            # Defensive: never let a malformed event break the stream pipeline.
            return

        state.last_updated = now

    def set_context(self, channel_key: ChannelKey, used: int, total: int) -> None:
        """Set authoritative context size from an out-of-band ``/context`` query."""
        state = self.get(channel_key)
        state.context_used = used
        state.context_total = total
        state.context_pct = (used / total) if total > 0 else None
        state.last_updated = time.monotonic()

    def format_pin(
        self, channel_key: ChannelKey, *, engine: str, exec_mode: str
    ) -> tuple[str, str]:
        """Return ``(first_line, second_line)`` for the pinned message.

        First line is compact and stays in the topic header.
        Second line carries engine/model/session breakdown (visible on expand).
        """
        state = self.get(channel_key)
        first = _format_first_line(state)
        second = _format_second_line(state, engine=engine, exec_mode=exec_mode)
        return first, second


def _ingest_assistant(state: TopicUsageState, raw: dict[str, Any]) -> None:
    """Extract per-turn usage from an ``assistant`` event."""
    message = raw.get("message")
    if not isinstance(message, dict):
        return
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return
    model = message.get("model")
    if isinstance(model, str) and model and model != "<synthetic>":
        state.model = model

    input_tokens = _coerce_int(usage.get("input_tokens"))
    cache_read = _coerce_int(usage.get("cache_read_input_tokens"))
    cache_create = _coerce_int(usage.get("cache_creation_input_tokens"))
    # Approximation: full prompt size = input + cache_read + cache_create.
    # Updated each assistant message; the final ``set_context`` call
    # overrides this with the authoritative ``/context`` reading.
    if state.context_pct is None:
        used = input_tokens + cache_read + cache_create
        if used > 0 and state.context_total:
            state.context_used = used


def _ingest_rate_limit(state: TopicUsageState, raw: dict[str, Any], now: float) -> None:
    """Extract status + reset time from a ``rate_limit_event``."""
    info = raw.get("rate_limit_info")
    if not isinstance(info, dict):
        return
    limit_type = info.get("rateLimitType")
    status_raw = info.get("status")
    resets_at = _coerce_int(info.get("resetsAt")) or None

    target: _RateLimit | None
    if limit_type == "five_hour":
        target = state.five_hour
    elif limit_type == "weekly":
        target = state.weekly
    else:
        target = None
    if target is None:
        return

    target.status = status_raw if isinstance(status_raw, str) else "unknown"
    target.resets_at = resets_at
    target.last_seen_ts = now


def _ingest_result(state: TopicUsageState, raw: dict[str, Any]) -> None:
    """Extract cumulative session usage + context window from a ``result`` event."""
    cost = raw.get("total_cost_usd")
    if isinstance(cost, int | float):
        state.session_cost_usd = float(cost)

    num_turns = _coerce_int(raw.get("num_turns"))
    if num_turns:
        state.turns = num_turns

    usage = raw.get("usage")
    if isinstance(usage, dict):
        state.session_input = _coerce_int(usage.get("input_tokens"))
        state.session_output = _coerce_int(usage.get("output_tokens"))
        state.session_cache_read = _coerce_int(usage.get("cache_read_input_tokens"))
        state.session_cache_creation = _coerce_int(usage.get("cache_creation_input_tokens"))

    model_usage = raw.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        # First (often only) model entry — pick its contextWindow.
        first_model_name, first_model = next(iter(model_usage.items()))
        if isinstance(first_model, dict):
            ctx_window = _coerce_int(first_model.get("contextWindow"))
            if ctx_window:
                state.context_total = ctx_window
            if isinstance(first_model_name, str) and first_model_name:
                state.model = first_model_name


def _coerce_int(value: Any) -> int:
    """Return value as int, or 0 for None/non-numeric inputs."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def _format_first_line(state: TopicUsageState) -> str:
    """Compact one-line status: context bar + rate-limit windows."""
    parts: list[str] = []
    parts.append(_format_context_segment(state))

    five_h = _format_rate_segment("5Ч", state.five_hour)
    if five_h:
        parts.append(five_h)
    weekly = _format_rate_segment("7Д", state.weekly)
    if weekly:
        parts.append(weekly)
    return " | ".join(parts)


def _format_context_segment(state: TopicUsageState) -> str:
    pct = state.context_pct
    if pct is None and state.context_used and state.context_total:
        pct = state.context_used / state.context_total

    bar = _bar(pct if pct is not None else 0.0)
    if state.context_used is not None and state.context_total:
        size = f"{_format_tokens(state.context_used)}/{_format_tokens(state.context_total)}"
    else:
        size = "—"
    return f"КН {bar} {size}"  # noqa: RUF001 — Cyrillic UI literal


def _format_rate_segment(label: str, rl: _RateLimit) -> str:
    """Render a 5h/weekly indicator. Returns empty string if unseen."""
    if rl.status == "unknown" and rl.resets_at is None:
        return ""
    icon = _status_icon(rl.status)
    if rl.resets_at:
        eta = _format_eta(rl.resets_at)
        return f"{label} {icon} {eta}"
    return f"{label} {icon}"


def _format_second_line(state: TopicUsageState, *, engine: str, exec_mode: str) -> str:
    """Detailed second line: engine, model, session totals, cost."""
    chunks: list[str] = [engine]
    if state.model:
        chunks.append(state.model)
    chunks.append(exec_mode)

    if state.session_input or state.session_output or state.session_cache_read:
        chunks.append(
            "сессия: "
            f"{_format_tokens(state.session_input)} in / "
            f"{_format_tokens(state.session_output)} out / "
            f"{_format_tokens(state.session_cache_read)} cache"
        )
    if state.session_cost_usd:
        chunks.append(f"${state.session_cost_usd:.4f}")
    return " · ".join(chunks)


def _bar(pct: float, width: int = _BAR_WIDTH) -> str:
    """Render a progress bar like ``[██░░░░]`` for ``pct ∈ [0, 1]``."""
    pct = max(0.0, min(1.0, pct))
    filled = round(pct * width)
    return "[" + _FILLED * filled + _EMPTY * (width - filled) + "]"


def _format_tokens(n: int) -> str:
    """Compact token display: 24500 → '24k', 1500000 → '1.5m', 1000000 → '1m'."""
    if n >= 1_000_000:
        whole = n / 1_000_000
        if whole == int(whole):
            return f"{int(whole)}m"
        return f"{whole:.1f}m"
    if n >= 1_000:
        return f"{n // 1000}k"
    return str(n)


def _format_eta(unix_ts: int) -> str:
    """Render reset time as compact ``2h14m`` / ``45m`` / ``4d8h``."""
    delta = unix_ts - int(time.time())
    if delta <= 0:
        return "now"
    days = delta // 86400
    hours = (delta % 86400) // 3600
    minutes = (delta % 3600) // 60
    if days:
        return f"{days}d{hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h{minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"


def _status_icon(status: str) -> str:
    """Map rate-limit status to a single-char icon."""
    if status == "allowed":
        return "✓"
    if status in ("warning", "approaching"):
        return "⚠"
    if status in ("exceeded", "limited", "blocked"):
        return "⛔"
    return "?"
