"""Background pin-refresher: event-driven with periodic sanity sweep.

Two ticks share the same loop body:

- ``DRAIN_INTERVAL_SEC`` (5 s) — pulls topics from
  ``UsageTracker.drain_dirty()`` and refreshes only those whose state
  actually changed since the last edit. This is the hot path; in steady
  state, the loop wakes up, finds an empty set, and goes back to sleep.

- ``SANITY_SWEEP_INTERVAL_SEC`` (10 min) — re-renders every known
  topic, regardless of dirty state. Catches stale pins after a long
  offline period (resets_at moved into the past, formatted ETA wants to
  refresh) and any topic the dirty-set logic missed.

The loop body is wrapped in try/except so a single Telegram error in
one topic does not kill the background task. The pin manager already
serializes per-(chat,thread) and per-chat (1.2 s gate, 429 backoff),
so this refresher just enqueues work.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable

from aiogram import Bot

from telegram_bot.core.services.pin_manager import PinManager
from telegram_bot.core.services.usage_tracker import UsageTracker
from telegram_bot.core.types import ChannelKey

logger = logging.getLogger(__name__)

DRAIN_INTERVAL_SEC = 5.0
SANITY_SWEEP_INTERVAL_SEC = 10 * 60.0
PER_TOPIC_STAGGER_SEC = 0.2

# Resolves (engine, exec_mode) for one topic. Provided by the caller so
# the refresher does not have to import session_manager / topic_config —
# keeps the dependency graph one-way.
TopicMeta = tuple[str, str]
MetaResolver = Callable[[ChannelKey], TopicMeta]


class PinRefresher:
    """Drains the usage_tracker dirty set and runs periodic sanity sweeps."""

    def __init__(
        self,
        *,
        bot: Bot,
        usage_tracker: UsageTracker,
        pin_manager: PinManager,
        meta_resolver: MetaResolver,
        drain_interval_sec: float = DRAIN_INTERVAL_SEC,
        sanity_sweep_interval_sec: float = SANITY_SWEEP_INTERVAL_SEC,
        per_topic_stagger_sec: float = PER_TOPIC_STAGGER_SEC,
    ) -> None:
        self._bot = bot
        self._tracker = usage_tracker
        self._pm = pin_manager
        self._resolve_meta = meta_resolver
        self._drain_interval = drain_interval_sec
        self._sanity_interval = sanity_sweep_interval_sec
        self._stagger = per_topic_stagger_sec
        self._task: asyncio.Task[None] | None = None
        # Initialize to "now" so the first tick does NOT immediately
        # trigger a sweep — sweep fires only after the configured
        # interval elapses (or on demand from the test, by passing
        # sanity_sweep_interval_sec=0).
        self._last_sanity_sweep = time.monotonic()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._last_sanity_sweep = time.monotonic()
        self._task = asyncio.create_task(self._run(), name="pin-refresher")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        self._task = None

    async def _run(self) -> None:
        logger.info(
            "PinRefresher started (drain=%ss, sweep=%ss)",
            self._drain_interval,
            self._sanity_interval,
        )
        try:
            while True:
                try:
                    await self._tick()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("PinRefresher tick failed", exc_info=True)
                await asyncio.sleep(self._drain_interval)
        except asyncio.CancelledError:
            logger.info("PinRefresher stopped")
            raise

    async def _tick(self) -> None:
        keys = self._tracker.drain_dirty()
        now = time.monotonic()

        if (now - self._last_sanity_sweep) >= self._sanity_interval:
            # Sanity sweep: refresh every known topic. Catches stale ETAs
            # after long offline periods and anything the dirty set missed.
            keys = keys | self._collect_all_keys()
            self._last_sanity_sweep = now
            logger.info("PinRefresher sanity sweep over %d topics", len(keys))

        if not keys:
            return

        for key in keys:
            try:
                await self._refresh_one(key)
            except Exception:
                logger.warning("PinRefresher: refresh failed for %s", key, exc_info=True)
            if self._stagger > 0:
                await asyncio.sleep(self._stagger)

    def _collect_all_keys(self) -> set[ChannelKey]:
        # Both sources return fresh copies — safe to union without
        # holding a lock against concurrent mutation.
        return self._tracker.known_keys() | self._pm.known_keys()

    async def _refresh_one(self, key: ChannelKey) -> None:
        engine, exec_mode = self._resolve_meta(key)
        first, second = self._tracker.format_pin(key, engine=engine, exec_mode=exec_mode)
        text = f"{first}\n{second}" if second else first
        await self._pm.refresh(self._bot, key, text)


# Type alias re-export for callers that want to type their refresh task.
RefresherFactory = Callable[[Bot, UsageTracker, PinManager, MetaResolver], Awaitable[PinRefresher]]
