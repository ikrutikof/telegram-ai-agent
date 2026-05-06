"""Per-topic usage tracker.

Aggregates context size, session token totals, cost, and rate-limit info
from Claude Code stream-json events. Used to render the pinned-message
status header for each Telegram topic.

State is split into two layers:

- ``_topic_states`` — per-(chat,thread) data: context, session totals, model.
- ``_account_rate``  — account-global rate-limit windows (5h / weekly).
  Rate limits come from the Anthropic API and apply to the whole bot
  account, so duplicating them per topic was a bug; ``_format_pin``
  composes per-topic context with the shared account_rate at render time.

Two data paths feed the tracker:

- ``observe_event(channel_key, raw)`` — raw stream-json events from a
  live agent run. Extracts ``assistant.message.usage``,
  ``rate_limit_event`` (writes to account_rate, not topic state), and
  the final ``result.usage`` / ``result.modelUsage`` payloads.
- ``set_context(channel_key, used, total)`` — out-of-band ``/context``
  query results, used when the live stream's ``input_tokens`` does not
  reflect the post-resume context size accurately enough.

A *dirty set* tracks topics whose rendered pin would differ from the
last saved version; ``PinRefresher`` drains this set on a tick and only
re-renders those topics. A global rate-limit update marks every known
topic dirty so the next tick refreshes them all at once.

State is persisted to ``usage_state.json`` with atomic write + version
field; on load, expired rate-limit windows are reset so a long-offline
bot does not show ``-2h`` ETAs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telegram_bot.core.types import ChannelKey

logger = logging.getLogger(__name__)

_BAR_WIDTH = 6
_RATE_BAR_WIDTH = 4
_FILLED = "█"
_EMPTY = "░"

_STATE_SCHEMA_VERSION = 1
_SAVE_DEBOUNCE_SEC = 5.0


@dataclass
class _RateLimit:
    """Single rate-limit window state (5-hour or weekly)."""

    status: str = "unknown"  # "allowed" | "warning" | "exceeded" | "unknown"
    resets_at: int | None = None  # unix epoch seconds
    utilization: float | None = None  # 0..1, fraction of window consumed
    last_seen_ts: float = 0.0  # monotonic time of last event


@dataclass
class AccountRateLimits:
    """Account-wide rate-limit windows. Shared across all topics."""

    five_hour: _RateLimit = field(default_factory=_RateLimit)
    weekly: _RateLimit = field(default_factory=_RateLimit)


@dataclass
class TopicUsageState:
    """Per-topic accumulated usage state.

    Rate limits are NOT stored here — they live in ``AccountRateLimits``
    on the parent ``UsageTracker`` and are merged in at render time.
    """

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

    last_updated: float = 0.0


class UsageTracker:
    """Aggregates usage events per (chat_id, thread_id) channel."""

    def __init__(self, state_path: Path | None = None) -> None:
        self._topic_states: dict[ChannelKey, TopicUsageState] = {}
        self._account_rate = AccountRateLimits()
        self._dirty: set[ChannelKey] = set()
        self._state_path = state_path
        self._save_lock = asyncio.Lock()
        self._save_task: asyncio.Task[None] | None = None

    @property
    def account_rate(self) -> AccountRateLimits:
        return self._account_rate

    def known_keys(self) -> set[ChannelKey]:
        """Return a snapshot of all topics the tracker has ever seen."""
        return set(self._topic_states.keys())

    def get(self, channel_key: ChannelKey) -> TopicUsageState:
        state = self._topic_states.get(channel_key)
        if state is None:
            state = TopicUsageState()
            self._topic_states[channel_key] = state
        return state

    def clear(self, channel_key: ChannelKey) -> None:
        self._topic_states.pop(channel_key, None)
        self._dirty.discard(channel_key)
        self._request_save()

    def mark_dirty(self, channel_key: ChannelKey) -> None:
        """Flag a single topic as needing a pin refresh."""
        self._dirty.add(channel_key)

    def mark_all_dirty(self, keys: set[ChannelKey] | None = None) -> None:
        """Flag every known topic (or the supplied set) as dirty.

        Used after an ``AccountRateLimits`` update — every pin in every
        topic shows the same 5h/weekly segment, so all need re-rendering.
        """
        targets = keys if keys is not None else set(self._topic_states.keys())
        self._dirty.update(targets)

    def drain_dirty(self) -> set[ChannelKey]:
        """Return and clear the dirty set in one atomic operation."""
        drained = self._dirty
        self._dirty = set()
        return drained

    def observe_event(self, channel_key: ChannelKey, raw: dict[str, Any]) -> None:
        """Feed one raw stream-json event into the tracker.

        Safe to call on any event type — non-relevant events are no-ops.
        Never raises on malformed payloads (logs nothing, just skips).
        Updates the dirty set + schedules a debounced state save.
        """
        event_type = raw.get("type")
        state = self.get(channel_key)
        now = time.monotonic()

        try:
            if event_type == "assistant":
                _ingest_assistant(state, raw)
                self._dirty.add(channel_key)
            elif event_type == "rate_limit_event":
                changed = _ingest_rate_limit(self._account_rate, raw, now)
                if changed:
                    # Account-wide change — refresh every topic.
                    self.mark_all_dirty()
            elif event_type == "result":
                _ingest_result(state, raw)
                self._dirty.add(channel_key)
        except (TypeError, KeyError, ValueError):
            # Defensive: never let a malformed event break the stream pipeline.
            return

        state.last_updated = now
        self._request_save()

    def set_context(self, channel_key: ChannelKey, used: int, total: int) -> None:
        """Set authoritative context size from an out-of-band ``/context`` query."""
        state = self.get(channel_key)
        state.context_used = used
        state.context_total = total
        state.context_pct = (used / total) if total > 0 else None
        state.last_updated = time.monotonic()
        self._dirty.add(channel_key)
        self._request_save()

    def format_pin(
        self, channel_key: ChannelKey, *, engine: str, exec_mode: str
    ) -> tuple[str, str]:
        """Return ``(first_line, second_line)`` for the pinned message.

        First line is compact and stays in the topic header.
        Second line carries engine/model/session breakdown (visible on expand).
        """
        state = self.get(channel_key)
        first = _format_first_line(state, self._account_rate)
        second = _format_second_line(state, engine=engine, exec_mode=exec_mode)
        return first, second

    # ---------- Persistence ----------

    def load(self) -> None:
        """Synchronously load state from disk. Safe to call before event loop start.

        Expired rate-limit windows are reset (status → "unknown",
        resets_at → None) so a long-offline bot does not display
        negative/stale ETAs on the first refresh.
        """
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text())
        except (OSError, json.JSONDecodeError):
            logger.warning(
                "Failed to read %s, starting with empty state",
                self._state_path,
                exc_info=True,
            )
            return
        if not isinstance(data, dict):
            return
        version = data.get("version")
        if version != _STATE_SCHEMA_VERSION:
            logger.warning(
                "usage_state.json version %r unsupported (want %d), starting fresh",
                version,
                _STATE_SCHEMA_VERSION,
            )
            return

        now_unix = int(time.time())

        raw_account = data.get("account_rate")
        if isinstance(raw_account, dict):
            self._account_rate = _account_rate_from_json(raw_account, now_unix=now_unix)

        raw_topics = data.get("topics")
        if isinstance(raw_topics, dict):
            for raw_key, raw_state in raw_topics.items():
                ckey = _parse_channel_key(raw_key)
                if ckey is None or not isinstance(raw_state, dict):
                    continue
                self._topic_states[ckey] = _topic_state_from_json(raw_state)

        logger.info(
            "UsageTracker: loaded %d topics from %s",
            len(self._topic_states),
            self._state_path,
        )

    async def dump(self) -> None:
        """Atomically write state to disk. Safe to call concurrently."""
        if self._state_path is None:
            return
        async with self._save_lock:
            payload = {
                "version": _STATE_SCHEMA_VERSION,
                "account_rate": _account_rate_to_json(self._account_rate),
                "topics": {
                    _serialize_channel_key(ckey): _topic_state_to_json(state)
                    for ckey, state in self._topic_states.items()
                },
            }
            try:
                await asyncio.to_thread(_atomic_write_json, self._state_path, payload)
            except OSError:
                logger.warning("Failed to save %s", self._state_path, exc_info=True)

    def _request_save(self) -> None:
        """Schedule a debounced background save (no-op if no running loop)."""
        if self._state_path is None:
            return
        if self._save_task is not None and not self._save_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._save_task = loop.create_task(self._debounced_save())

    async def _debounced_save(self) -> None:
        try:
            await asyncio.sleep(_SAVE_DEBOUNCE_SEC)
        except asyncio.CancelledError:
            return
        with contextlib.suppress(Exception):
            await self.dump()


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


def _ingest_rate_limit(account_rate: AccountRateLimits, raw: dict[str, Any], now: float) -> bool:
    """Extract status + reset time + utilization from a ``rate_limit_event``.

    Returns True if any field actually changed (so the caller knows to
    mark every topic dirty).
    """
    info = raw.get("rate_limit_info")
    if not isinstance(info, dict):
        return False
    limit_type = info.get("rateLimitType")
    if limit_type == "five_hour":
        target = account_rate.five_hour
    elif limit_type == "weekly":
        target = account_rate.weekly
    else:
        return False

    status_raw = info.get("status")
    new_status = status_raw if isinstance(status_raw, str) else "unknown"
    new_resets_at = _coerce_int(info.get("resetsAt")) or None
    util_raw = info.get("utilization")
    new_util: float | None
    if isinstance(util_raw, int | float) and not isinstance(util_raw, bool):
        new_util = float(util_raw)
    else:
        new_util = None

    changed = (
        target.status != new_status
        or target.resets_at != new_resets_at
        or target.utilization != new_util
    )
    target.status = new_status
    target.resets_at = new_resets_at
    target.utilization = new_util
    target.last_seen_ts = now
    return changed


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


def _format_first_line(state: TopicUsageState, account_rate: AccountRateLimits) -> str:
    """Compact one-line status: context bar + rate-limit windows."""
    parts: list[str] = []
    parts.append(_format_context_segment(state))

    five_h = _format_rate_segment("5Ч", account_rate.five_hour)
    if five_h:
        parts.append(five_h)
    weekly = _format_rate_segment("7Д", account_rate.weekly)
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
    """Render a 5h/weekly indicator. Returns empty string if unseen.

    With utilization data: ``5Ч [█░░░] 18% 2h14m`` (+ icon if status is
    warning/exceeded). Without it, falls back to the older icon-only
    form ``5Ч ✓ 2h14m``.
    """
    if rl.status == "unknown" and rl.resets_at is None and rl.utilization is None:
        return ""
    pieces: list[str] = [label]
    if rl.utilization is not None:
        bar = _bar(rl.utilization, width=_RATE_BAR_WIDTH)
        pct = round(max(0.0, min(1.0, rl.utilization)) * 100)
        pieces.append(f"{bar} {pct}%")
        if rl.status in ("warning", "approaching", "exceeded", "limited", "blocked"):
            pieces.append(_status_icon(rl.status))
    else:
        pieces.append(_status_icon(rl.status))
    if rl.resets_at:
        pieces.append(_format_eta(rl.resets_at))
    return " ".join(pieces)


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


# ---------- JSON serialization helpers ----------


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Write JSON atomically: temp file + fsync + os.replace.

    Ensures readers never observe a half-written or empty file even if
    the process is killed mid-write.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(payload, ensure_ascii=False).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, path)
    os.chmod(path, 0o600)


def _serialize_channel_key(ckey: ChannelKey) -> str:
    chat_id, thread_id = ckey
    return f"{chat_id}:{thread_id if thread_id is not None else ''}"


def _parse_channel_key(raw: str) -> ChannelKey | None:
    if ":" not in raw:
        return None
    chat_part, thread_part = raw.split(":", 1)
    try:
        chat_id = int(chat_part)
    except ValueError:
        return None
    thread_id: int | None
    if thread_part == "":
        thread_id = None
    else:
        try:
            thread_id = int(thread_part)
        except ValueError:
            return None
    return (chat_id, thread_id)


def _rate_limit_to_json(rl: _RateLimit) -> dict[str, Any]:
    return {
        "status": rl.status,
        "resets_at": rl.resets_at,
        "utilization": rl.utilization,
    }


def _rate_limit_from_json(raw: dict[str, Any], *, now_unix: int) -> _RateLimit:
    status_raw = raw.get("status")
    status = status_raw if isinstance(status_raw, str) else "unknown"
    resets_at_raw = raw.get("resets_at")
    resets_at = resets_at_raw if isinstance(resets_at_raw, int) else None
    util_raw = raw.get("utilization")
    utilization: float | None
    if isinstance(util_raw, int | float) and not isinstance(util_raw, bool):
        utilization = float(util_raw)
    else:
        utilization = None
    # Window already elapsed → reset to "unknown" so the next refresh
    # doesn't show a negative ETA.
    if resets_at is not None and resets_at <= now_unix:
        return _RateLimit()
    return _RateLimit(status=status, resets_at=resets_at, utilization=utilization)


def _account_rate_to_json(account: AccountRateLimits) -> dict[str, Any]:
    return {
        "five_hour": _rate_limit_to_json(account.five_hour),
        "weekly": _rate_limit_to_json(account.weekly),
    }


def _account_rate_from_json(raw: dict[str, Any], *, now_unix: int) -> AccountRateLimits:
    account = AccountRateLimits()
    five = raw.get("five_hour")
    if isinstance(five, dict):
        account.five_hour = _rate_limit_from_json(five, now_unix=now_unix)
    weekly = raw.get("weekly")
    if isinstance(weekly, dict):
        account.weekly = _rate_limit_from_json(weekly, now_unix=now_unix)
    return account


def _topic_state_to_json(state: TopicUsageState) -> dict[str, Any]:
    return {
        "context_used": state.context_used,
        "context_total": state.context_total,
        "context_pct": state.context_pct,
        "session_input": state.session_input,
        "session_output": state.session_output,
        "session_cache_read": state.session_cache_read,
        "session_cache_creation": state.session_cache_creation,
        "session_cost_usd": state.session_cost_usd,
        "turns": state.turns,
        "model": state.model,
    }


def _topic_state_from_json(raw: dict[str, Any]) -> TopicUsageState:
    state = TopicUsageState()
    for field_name in (
        "context_used",
        "context_total",
        "session_input",
        "session_output",
        "session_cache_read",
        "session_cache_creation",
        "turns",
    ):
        value = raw.get(field_name)
        if isinstance(value, int):
            setattr(state, field_name, value)
    pct = raw.get("context_pct")
    if isinstance(pct, int | float) and not isinstance(pct, bool):
        state.context_pct = float(pct)
    cost = raw.get("session_cost_usd")
    if isinstance(cost, int | float) and not isinstance(cost, bool):
        state.session_cost_usd = float(cost)
    model = raw.get("model")
    if isinstance(model, str):
        state.model = model
    return state
