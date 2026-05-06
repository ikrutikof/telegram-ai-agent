"""Unit tests for UsageTracker and the /context markdown parser."""

from __future__ import annotations

from telegram_bot.core.services.context_query import (
    parse_context_markdown,
)
from telegram_bot.core.services.usage_tracker import (
    UsageTracker,
    _bar,
    _format_eta,
    _format_rate_segment,
    _format_tokens,
    _RateLimit,
)


def test_format_tokens_compact() -> None:
    assert _format_tokens(0) == "0"
    assert _format_tokens(123) == "123"
    assert _format_tokens(1_000) == "1k"
    assert _format_tokens(24_500) == "24k"
    assert _format_tokens(1_000_000) == "1m"
    assert _format_tokens(1_500_000) == "1.5m"


def test_bar_clamping_and_width() -> None:
    assert _bar(0.0) == "[░░░░░░]"
    assert _bar(1.0) == "[██████]"
    assert _bar(0.5) == "[███░░░]"
    # Out-of-range pct must still fit width.
    assert len(_bar(-1.0)) == 8  # "[" + 6 cells + "]"
    assert len(_bar(2.5)) == 8


def test_format_eta_pieces() -> None:
    import time

    now = int(time.time())
    assert _format_eta(now - 5) == "now"
    assert _format_eta(now + 90) == "1m"  # rounds down to whole minutes
    assert _format_eta(now + 3600) == "1h"
    assert _format_eta(now + 3600 + 14 * 60) == "1h14m"
    assert _format_eta(now + 4 * 86400 + 8 * 3600) == "4d8h"


def test_parse_context_markdown_basic() -> None:
    md = "## Context Usage\n\n**Model:** claude-opus-4-7  \n**Tokens:** 27k / 1m (3%)\n"
    parsed = parse_context_markdown(md)
    assert parsed == (27_000, 1_000_000)


def test_parse_context_markdown_decimal() -> None:
    md = "**Tokens:** 24.5k / 1m (2%)"
    parsed = parse_context_markdown(md)
    assert parsed == (24_500, 1_000_000)


def test_parse_context_markdown_no_units() -> None:
    md = "**Tokens:** 500 / 200000 (0%)"
    parsed = parse_context_markdown(md)
    assert parsed == (500, 200_000)


def test_parse_context_markdown_no_match() -> None:
    assert parse_context_markdown("nope") is None
    assert parse_context_markdown("**Tokens:**") is None


def test_tracker_assistant_event_picks_up_context_estimate() -> None:
    tracker = UsageTracker()
    key = (1, None)
    tracker.observe_event(
        key,
        {
            "type": "result",
            "modelUsage": {
                "claude-opus-4-7": {"contextWindow": 1_000_000, "maxOutputTokens": 64000}
            },
        },
    )
    tracker.observe_event(
        key,
        {
            "type": "assistant",
            "message": {
                "model": "claude-opus-4-7",
                "usage": {
                    "input_tokens": 10,
                    "cache_creation_input_tokens": 11_000,
                    "cache_read_input_tokens": 16_000,
                    "output_tokens": 5,
                },
            },
        },
    )
    state = tracker.get(key)
    assert state.context_total == 1_000_000
    assert state.context_used == 27_010
    assert state.model == "claude-opus-4-7"


def test_tracker_set_context_overrides_estimate() -> None:
    tracker = UsageTracker()
    key = (1, 2)
    tracker.set_context(key, used=27_000, total=1_000_000)
    state = tracker.get(key)
    assert state.context_used == 27_000
    assert state.context_total == 1_000_000
    assert state.context_pct is not None
    assert abs(state.context_pct - 0.027) < 1e-6


def test_tracker_rate_limit_event_lives_on_account_not_topic() -> None:
    tracker = UsageTracker()
    key = (1, 2)
    tracker.observe_event(
        key,
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "rateLimitType": "five_hour",
                "status": "allowed",
                "resetsAt": 1777700400,
                "utilization": 0.18,
            },
        },
    )
    # Rate-limit fields are NOT attached to the topic state — they live
    # on the account-wide AccountRateLimits shared by every topic.
    state = tracker.get(key)
    assert not hasattr(state, "five_hour"), "rate-limit must not duplicate per-topic"
    assert tracker.account_rate.five_hour.status == "allowed"
    assert tracker.account_rate.five_hour.resets_at == 1777700400
    assert tracker.account_rate.five_hour.utilization == 0.18


def test_tracker_rate_limit_marks_all_topics_dirty() -> None:
    tracker = UsageTracker()
    tracker.set_context((1, 100), used=1000, total=1_000_000)
    tracker.set_context((1, 200), used=2000, total=1_000_000)
    tracker.drain_dirty()  # clear after seeding

    tracker.observe_event(
        (999, None),
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "rateLimitType": "five_hour",
                "status": "allowed",
                "resetsAt": 1777700400,
                "utilization": 0.42,
            },
        },
    )
    drained = tracker.drain_dirty()
    # Both pre-existing topics + the new (999, None) one — global RL update
    # must invalidate every known topic's pin.
    assert (1, 100) in drained
    assert (1, 200) in drained
    assert (999, None) in drained


def test_tracker_format_pin_shares_account_rate_across_topics() -> None:
    tracker = UsageTracker()
    tracker.observe_event(
        (1, None),
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "rateLimitType": "five_hour",
                "status": "allowed",
                "resetsAt": int(__import__("time").time()) + 3600,
                "utilization": 0.42,
            },
        },
    )
    tracker.set_context((1, 10), used=24_500, total=1_000_000)
    tracker.set_context((1, 20), used=850_000, total=1_000_000)
    first_a, _ = tracker.format_pin((1, 10), engine="claude", exec_mode="subprocess")
    first_b, _ = tracker.format_pin((1, 20), engine="claude", exec_mode="subprocess")
    # Per-topic context differs, but the 5h segment (account-wide) is identical.
    assert "24k" in first_a and "850k" in first_b
    assert "42%" in first_a and "42%" in first_b


def test_format_rate_segment_with_utilization() -> None:
    import time as _time

    future = int(_time.time()) + 3600 + 14 * 60  # 1h14m ahead
    rl = _RateLimit(status="allowed", resets_at=future, utilization=0.18, last_seen_ts=0.0)
    seg = _format_rate_segment("5Ч", rl)
    assert seg.startswith("5Ч [")
    assert "18%" in seg
    assert "1h14m" in seg
    # No status icon for "allowed".
    assert "✓" not in seg and "⚠" not in seg


def test_format_rate_segment_warning_adds_icon() -> None:
    rl = _RateLimit(status="warning", resets_at=None, utilization=0.87)
    seg = _format_rate_segment("5Ч", rl)
    assert "87%" in seg
    assert "⚠" in seg


def test_format_rate_segment_falls_back_without_utilization() -> None:
    import time as _time

    future = int(_time.time()) + 7200
    rl = _RateLimit(status="allowed", resets_at=future, utilization=None)
    seg = _format_rate_segment("5Ч", rl)
    assert "✓" in seg
    assert "%" not in seg


def test_format_rate_segment_empty_when_nothing_seen() -> None:
    assert _format_rate_segment("5Ч", _RateLimit()) == ""


def test_tracker_format_pin_returns_two_lines() -> None:
    tracker = UsageTracker()
    key = (1, 2)
    tracker.set_context(key, used=24_500, total=1_000_000)
    tracker.observe_event(
        key,
        {
            "type": "result",
            "total_cost_usd": 0.075,
            "num_turns": 1,
            "usage": {
                "input_tokens": 6,
                "output_tokens": 7,
                "cache_read_input_tokens": 16_000,
                "cache_creation_input_tokens": 11_000,
            },
            "modelUsage": {
                "claude-opus-4-7": {"contextWindow": 1_000_000, "maxOutputTokens": 64_000}
            },
        },
    )
    first, second = tracker.format_pin(key, engine="claude", exec_mode="subprocess")
    assert "КН" in first  # noqa: RUF001 — Cyrillic UI literal
    assert "[" in first and "]" in first
    assert "claude" in second
    assert "subprocess" in second
    assert "claude-opus-4-7" in second


def test_tracker_format_pin_without_data_is_safe() -> None:
    tracker = UsageTracker()
    key = (1, None)
    first, second = tracker.format_pin(key, engine="claude", exec_mode="tmux")
    assert first.startswith("КН ")  # noqa: RUF001 — Cyrillic UI literal
    assert "tmux" in second


def test_tracker_dump_load_roundtrip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import asyncio
    import time as _time

    state_path = tmp_path / "usage_state.json"
    tracker = UsageTracker(state_path=state_path)
    tracker.set_context((42, 99), used=27_000, total=1_000_000)
    tracker.observe_event(
        (42, 99),
        {
            "type": "result",
            "total_cost_usd": 0.5,
            "usage": {"input_tokens": 6, "output_tokens": 7, "cache_read_input_tokens": 100},
            "modelUsage": {"claude-opus-4-7": {"contextWindow": 1_000_000}},
        },
    )
    tracker.observe_event(
        (42, 99),
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "rateLimitType": "five_hour",
                "status": "warning",
                "resetsAt": int(_time.time()) + 3600,
                "utilization": 0.71,
            },
        },
    )
    asyncio.run(tracker.dump())

    reloaded = UsageTracker(state_path=state_path)
    reloaded.load()
    state = reloaded.get((42, 99))
    assert state.context_used == 27_000
    assert state.session_cost_usd == 0.5
    assert state.model == "claude-opus-4-7"
    assert reloaded.account_rate.five_hour.status == "warning"
    assert reloaded.account_rate.five_hour.utilization == 0.71


def test_tracker_load_resets_expired_window(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import asyncio
    import time as _time

    state_path = tmp_path / "usage_state.json"
    tracker = UsageTracker(state_path=state_path)
    tracker.observe_event(
        (1, None),
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "rateLimitType": "five_hour",
                "status": "warning",
                "resetsAt": int(_time.time()) - 60,  # already expired
                "utilization": 0.95,
            },
        },
    )
    asyncio.run(tracker.dump())

    reloaded = UsageTracker(state_path=state_path)
    reloaded.load()
    # Expired window must be reset, not loaded as "warning -1m".
    assert reloaded.account_rate.five_hour.status == "unknown"
    assert reloaded.account_rate.five_hour.resets_at is None
    assert reloaded.account_rate.five_hour.utilization is None


def test_tracker_load_rejects_unknown_version(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import json as _json

    state_path = tmp_path / "usage_state.json"
    state_path.write_text(_json.dumps({"version": 999, "topics": {}}))
    tracker = UsageTracker(state_path=state_path)
    tracker.load()  # must not raise
    assert tracker.known_keys() == set()


def test_tracker_drain_dirty_clears_set() -> None:
    tracker = UsageTracker()
    tracker.set_context((1, 1), used=100, total=1000)
    tracker.set_context((1, 2), used=200, total=1000)
    drained = tracker.drain_dirty()
    assert drained == {(1, 1), (1, 2)}
    # Second drain returns empty — set was cleared.
    assert tracker.drain_dirty() == set()
