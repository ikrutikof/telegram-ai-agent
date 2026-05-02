"""Unit tests for UsageTracker and the /context markdown parser."""

from __future__ import annotations

from telegram_bot.core.services.context_query import (
    parse_context_markdown,
)
from telegram_bot.core.services.usage_tracker import (
    UsageTracker,
    _bar,
    _format_eta,
    _format_tokens,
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


def test_tracker_rate_limit_event_ingestion() -> None:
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
            },
        },
    )
    state = tracker.get(key)
    assert state.five_hour.status == "allowed"
    assert state.five_hour.resets_at == 1777700400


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
