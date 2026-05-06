"""Unit tests for PinRefresher background task."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from telegram_bot.core.services.pin_refresher import PinRefresher
from telegram_bot.core.services.usage_tracker import UsageTracker


class _FakePinManager:
    """Minimal stand-in for PinManager: records refresh calls + known keys."""

    def __init__(self, known: set[tuple[int, int | None]] | None = None) -> None:
        self.calls: list[tuple[tuple[int, int | None], str]] = []
        self._known = known or set()
        self.refresh = AsyncMock(side_effect=self._record)

    async def _record(self, _bot: Any, channel_key: tuple[int, int | None], text: str) -> None:
        self.calls.append((channel_key, text))

    def known_keys(self) -> set[tuple[int, int | None]]:
        return set(self._known)


def _meta(_key: tuple[int, int | None]) -> tuple[str, str]:
    return ("claude", "subprocess")


@pytest.mark.asyncio
async def test_refresher_drains_dirty_topics_only() -> None:
    tracker = UsageTracker()
    tracker.set_context((1, 10), used=100, total=1000)
    tracker.set_context((1, 20), used=200, total=1000)
    pm = _FakePinManager(known={(1, 10), (1, 20), (1, 30)})

    refresher = PinRefresher(
        bot=object(),  # type: ignore[arg-type]
        usage_tracker=tracker,
        pin_manager=pm,  # type: ignore[arg-type]
        meta_resolver=_meta,
        per_topic_stagger_sec=0.0,
    )
    await refresher._tick()

    refreshed_keys = {key for key, _ in pm.calls}
    # Only the two dirty topics — (1, 30) is known to PinManager but
    # has no state changes, so dirty set didn't include it.
    assert refreshed_keys == {(1, 10), (1, 20)}
    # After tick, dirty set is empty.
    assert tracker.drain_dirty() == set()


@pytest.mark.asyncio
async def test_refresher_sanity_sweep_includes_all_known() -> None:
    tracker = UsageTracker()
    tracker.set_context((1, 10), used=100, total=1000)
    tracker.drain_dirty()  # simulate already-refreshed state
    pm = _FakePinManager(known={(1, 10), (1, 20)})

    refresher = PinRefresher(
        bot=object(),  # type: ignore[arg-type]
        usage_tracker=tracker,
        pin_manager=pm,  # type: ignore[arg-type]
        meta_resolver=_meta,
        sanity_sweep_interval_sec=0.0,  # force sweep on first tick
        per_topic_stagger_sec=0.0,
    )
    await refresher._tick()

    refreshed_keys = {key for key, _ in pm.calls}
    # Sanity sweep refreshes every topic the tracker OR PinManager
    # knows about, regardless of dirty state.
    assert refreshed_keys == {(1, 10), (1, 20)}


@pytest.mark.asyncio
async def test_refresher_survives_per_topic_exception() -> None:
    tracker = UsageTracker()
    tracker.set_context((1, 10), used=100, total=1000)
    tracker.set_context((1, 20), used=200, total=1000)

    pm = _FakePinManager(known={(1, 10), (1, 20)})
    call_count = {"n": 0}

    async def flaky_refresh(_bot: Any, channel_key: tuple[int, int | None], _text: str) -> None:
        call_count["n"] += 1
        if channel_key == (1, 10):
            raise RuntimeError("simulated Telegram failure")
        pm.calls.append((channel_key, _text))

    pm.refresh = flaky_refresh  # type: ignore[assignment]

    refresher = PinRefresher(
        bot=object(),  # type: ignore[arg-type]
        usage_tracker=tracker,
        pin_manager=pm,  # type: ignore[arg-type]
        meta_resolver=_meta,
        per_topic_stagger_sec=0.0,
    )
    await refresher._tick()  # must not raise

    # Second topic still got refreshed despite first one failing.
    assert call_count["n"] == 2
    assert (1, 20) in {key for key, _ in pm.calls}


@pytest.mark.asyncio
async def test_refresher_handles_concurrent_dirty_set_mutation() -> None:
    """Drain returns a snapshot — mutations during iteration are safe."""
    tracker = UsageTracker()
    for i in range(50):
        tracker.set_context((1, i), used=i * 100, total=1000)
    pm = _FakePinManager()

    async def mutate_during_refresh(
        _bot: Any, channel_key: tuple[int, int | None], _text: str
    ) -> None:
        # Add another dirty topic mid-iteration. Must not crash.
        tracker.set_context((1, 999), used=1, total=1000)
        pm.calls.append((channel_key, _text))

    pm.refresh = mutate_during_refresh  # type: ignore[assignment]

    refresher = PinRefresher(
        bot=object(),  # type: ignore[arg-type]
        usage_tracker=tracker,
        pin_manager=pm,  # type: ignore[arg-type]
        meta_resolver=_meta,
        per_topic_stagger_sec=0.0,
    )
    await refresher._tick()

    # Original 50 refreshed; (1, 999) is now dirty for the next tick.
    assert len(pm.calls) == 50
    assert (1, 999) in tracker.drain_dirty()


@pytest.mark.asyncio
async def test_refresher_idle_tick_is_noop() -> None:
    tracker = UsageTracker()
    pm = _FakePinManager()
    refresher = PinRefresher(
        bot=object(),  # type: ignore[arg-type]
        usage_tracker=tracker,
        pin_manager=pm,  # type: ignore[arg-type]
        meta_resolver=_meta,
        per_topic_stagger_sec=0.0,
    )
    await refresher._tick()
    assert pm.calls == []


@pytest.mark.asyncio
async def test_refresher_start_stop_cycle() -> None:
    tracker = UsageTracker()
    pm = _FakePinManager()
    refresher = PinRefresher(
        bot=object(),  # type: ignore[arg-type]
        usage_tracker=tracker,
        pin_manager=pm,  # type: ignore[arg-type]
        meta_resolver=_meta,
        drain_interval_sec=0.05,
        per_topic_stagger_sec=0.0,
    )
    refresher.start()
    await asyncio.sleep(0.15)  # let it tick a few times
    await refresher.stop()
    # Idempotent stop — second call should not raise.
    await refresher.stop()
