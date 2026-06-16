"""Tests for tmux-mode topic_keyboard wiring in streaming.py.

Regression guard for the 2026-06-15 fix: after the exec_mode=tmux default
flip (commit 972043d), the bottom reply keyboard stopped appearing because
the tmux path streams text/result events directly without going through
``_send_final_response`` where the keyboard was attached. ``_build_topic_keyboard``
restores the legacy behaviour for the tmux path.
"""

from __future__ import annotations

from types import SimpleNamespace

from aiogram.enums import ChatType

from telegram_bot.core.handlers.streaming import _build_topic_keyboard
from telegram_bot.core.services.topic_config import TopicSettings


def _ctx(
    *,
    chat_type: ChatType,
    thread_id: int | None,
    topic_config: object | None,
) -> SimpleNamespace:
    """Minimal stand-in for ``_StreamCtx`` — only the fields the helper reads."""
    chat = SimpleNamespace(type=chat_type)
    message = SimpleNamespace(chat=chat)
    channel_key = (123, thread_id)
    return SimpleNamespace(
        message=message,
        channel_key=channel_key,
        topic_config=topic_config,
    )


def _topic_config_stub(settings_by_key: dict[tuple[int, int | None], TopicSettings]) -> SimpleNamespace:
    """Stub mimicking ``TopicConfig.get_settings`` — the only method the helper calls.

    Real ``TopicConfig`` requires ``config_path`` + ``project_root`` and reads
    a JSON file on every ``get_settings``; both are irrelevant here.
    """
    def get_settings(channel_key: tuple[int, int | None]) -> TopicSettings:
        return settings_by_key.get(channel_key, _default_settings())
    return SimpleNamespace(get_settings=get_settings)


def _default_settings() -> TopicSettings:
    return TopicSettings(name="", type="assistant", mode="free", cwd=None, mcp_config=None)


def test_returns_default_keyboard_in_private_chat() -> None:
    """DM now gets the topic keyboard like forum topics do (refactor 2026-06-16)."""
    cfg = _topic_config_stub({})
    kb = _build_topic_keyboard(_ctx(chat_type=ChatType.PRIVATE, thread_id=None, topic_config=cfg))
    assert kb is not None
    assert len(kb.keyboard) == 2  # model row + permission row


def test_returns_default_keyboard_in_group_without_topic_config() -> None:
    kb = _build_topic_keyboard(_ctx(chat_type=ChatType.SUPERGROUP, thread_id=5, topic_config=None))
    assert kb is not None
    assert len(kb.keyboard) == 2  # model row + permission row


def test_returns_default_keyboard_in_group_without_thread() -> None:
    cfg = _topic_config_stub({})
    kb = _build_topic_keyboard(_ctx(chat_type=ChatType.SUPERGROUP, thread_id=None, topic_config=cfg))
    assert kb is not None


def test_marks_active_model_and_permission_from_topic_settings() -> None:
    settings = TopicSettings(
        name="ops",
        type="assistant",
        mode="free",
        cwd=None,
        mcp_config=None,
        engine="claude",
        model="opus",
        permission_mode="bypassPermissions",
    )
    cfg = _topic_config_stub({(123, 7): settings})
    kb = _build_topic_keyboard(_ctx(chat_type=ChatType.SUPERGROUP, thread_id=7, topic_config=cfg))
    assert kb is not None
    top_row = [b.text for b in kb.keyboard[0]]
    bottom_row = [b.text for b in kb.keyboard[1]]
    assert "✅ OPS" in top_row
    assert any("✅" in t and "bypass" in t for t in bottom_row)


def test_marks_active_model_in_private_chat_from_dm_settings() -> None:
    """DM bucket lookup: chat_id=123, thread_id=None → settings from _dms."""
    settings = TopicSettings(
        name="",
        type="assistant",
        mode="free",
        cwd=None,
        mcp_config=None,
        engine="claude",
        model="sonnet",
        permission_mode="acceptEdits",
    )
    cfg = _topic_config_stub({(123, None): settings})
    kb = _build_topic_keyboard(_ctx(chat_type=ChatType.PRIVATE, thread_id=None, topic_config=cfg))
    assert kb is not None
    top_row = [b.text for b in kb.keyboard[0]]
    bottom_row = [b.text for b in kb.keyboard[1]]
    assert "✅ SON" in top_row
    assert any("✅" in t and "auto" in t for t in bottom_row)
