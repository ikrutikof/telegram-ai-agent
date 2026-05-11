"""Unit tests for the topic reply-keyboard and its label/value helpers."""

from __future__ import annotations

import pytest

from telegram_bot.core.keyboards import (
    reply_model_button_texts,
    reply_model_label_to_value,
    reply_permission_button_texts,
    reply_permission_label_to_value,
    topic_keyboard,
)


def test_topic_keyboard_layout_two_rows_with_expected_button_counts() -> None:
    kb = topic_keyboard()
    assert len(kb.keyboard) == 2
    assert len(kb.keyboard[0]) == 5  # 3 model presets + 🔄 + ✕
    assert len(kb.keyboard[1]) == 4  # 4 permission modes


@pytest.mark.parametrize(
    "engine,model,expected_label",
    [
        ("claude", "sonnet", "✅ SON"),
        ("claude", "opus", "✅ OPS"),
        ("claude", "haiku", "✅ HIK"),
        ("codex", "gpt-5", "✅ G5"),
        ("codex", "gpt-5-mini", "✅ G5M"),
        ("codex", "gpt-5-codex", "✅ G5C"),
    ],
)
def test_topic_keyboard_marks_active_model_with_check(
    engine: str, model: str, expected_label: str
) -> None:
    kb = topic_keyboard(engine=engine, model=model)
    top_row_texts = [b.text for b in kb.keyboard[0]]
    assert expected_label in top_row_texts


def test_topic_keyboard_no_check_when_model_unknown_for_engine() -> None:
    # full model id (e.g. typed via /model claude-sonnet-4-6) is not a preset
    kb = topic_keyboard(engine="claude", model="claude-sonnet-4-6")
    top_row_texts = [b.text for b in kb.keyboard[0]]
    assert all(not text.startswith("✅") for text in top_row_texts[:3])


@pytest.mark.parametrize(
    "permission_mode,expected_label",
    [
        ("default", "✅ 🔔 ask"),
        ("plan", "✅ 📋 plan"),
        ("acceptEdits", "✅ ✏️ auto"),
        ("bypassPermissions", "✅ 🔓 bypass"),
    ],
)
def test_topic_keyboard_marks_active_permission_mode(
    permission_mode: str, expected_label: str
) -> None:
    kb = topic_keyboard(permission_mode=permission_mode)
    bottom_row_texts = [b.text for b in kb.keyboard[1]]
    assert expected_label in bottom_row_texts


def test_topic_keyboard_codex_engine_shows_codex_presets() -> None:
    kb = topic_keyboard(engine="codex")
    top_row_texts = [b.text for b in kb.keyboard[0]]
    assert "G5" in top_row_texts
    assert "G5M" in top_row_texts
    assert "G5C" in top_row_texts
    assert "SON" not in top_row_texts


@pytest.mark.parametrize(
    "engine,text,expected",
    [
        ("claude", "SON", "sonnet"),
        ("claude", "✅ SON", "sonnet"),
        ("claude", "OPS", "opus"),
        ("codex", "G5", "gpt-5"),
        ("codex", "✅ G5C", "gpt-5-codex"),
        ("claude", "G5", None),  # cross-engine tap
        ("codex", "SON", None),
        ("claude", "unknown", None),
    ],
)
def test_reply_model_label_to_value(engine: str, text: str, expected: str | None) -> None:
    assert reply_model_label_to_value(text, engine) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("🔔 ask", "default"),
        ("✅ 🔔 ask", "default"),
        ("📋 plan", "plan"),
        ("✏️ auto", "acceptEdits"),
        ("🔓 bypass", "bypassPermissions"),
        ("✅ 🔓 bypass", "bypassPermissions"),
        ("garbage", None),
    ],
)
def test_reply_permission_label_to_value(text: str, expected: str | None) -> None:
    assert reply_permission_label_to_value(text) == expected


def test_reply_model_button_texts_includes_both_marked_and_unmarked_for_all_engines() -> None:
    texts = reply_model_button_texts()
    for plain in ("SON", "OPS", "HIK", "G5", "G5M", "G5C"):
        assert plain in texts
        assert f"✅ {plain}" in texts


def test_reply_permission_button_texts_includes_both_marked_and_unmarked() -> None:
    texts = reply_permission_button_texts()
    for plain in ("🔔 ask", "📋 plan", "✏️ auto", "🔓 bypass"):
        assert plain in texts
        assert f"✅ {plain}" in texts
