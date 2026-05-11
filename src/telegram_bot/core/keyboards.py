"""Core keyboard layouts — topic and stream mode controls."""

from __future__ import annotations

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from telegram_bot.core.messages import t
from telegram_bot.core.services.resume_listing import SessionEntry

RESUME_PAGE_SIZE = 9
_RESUME_BUTTONS_PER_ROW = 3
_TELEGRAM_BUTTON_TEXT_LIMIT = 64


_REPLY_MODEL_LABELS: dict[str, tuple[tuple[str, str], ...]] = {
    "claude": (("sonnet", "SON"), ("opus", "OPS"), ("haiku", "HIK")),
    "codex": (("gpt-5", "G5"), ("gpt-5-mini", "G5M"), ("gpt-5-codex", "G5C")),
}

_REPLY_PERMISSION_LABELS: tuple[tuple[str, str], ...] = (
    ("default", "🔔 ask"),
    ("plan", "📋 plan"),
    ("acceptEdits", "✏️ auto"),
    ("bypassPermissions", "🔓 bypass"),
)


def _check(active: bool, text: str) -> str:
    return f"✅ {text}" if active else text


def topic_keyboard(
    *,
    engine: str = "claude",
    model: str | None = None,
    permission_mode: str | None = None,
) -> ReplyKeyboardMarkup:
    """Reply keyboard with model picker, new-chat/cancel, and permission picker.

    Top row (5): three model presets + 🔄 (new chat) + ✕ (cancel). Currently
    active model gets a ✅ prefix. Bottom row (4): permission_mode pickers
    with ✅ on the active one. Telegram cannot edit a reply keyboard in place,
    so each tap is followed by a short ack message that re-sends the keyboard
    with the updated ✅ position.
    """
    presets = _REPLY_MODEL_LABELS.get(engine, _REPLY_MODEL_LABELS["claude"])
    top_row = [KeyboardButton(text=_check(model == value, label)) for value, label in presets]
    top_row.extend(
        [
            KeyboardButton(text=t("ui.btn_new_chat")),
            KeyboardButton(text=t("ui.btn_cancel")),
        ]
    )
    bottom_row = [
        KeyboardButton(text=_check(permission_mode == value, label))
        for value, label in _REPLY_PERMISSION_LABELS
    ]
    return ReplyKeyboardMarkup(
        keyboard=[top_row, bottom_row],
        is_persistent=True,
        resize_keyboard=True,
    )


def reply_model_label_to_value(text: str, engine: str) -> str | None:
    """Map a tapped reply-keyboard model button back to its preset value.

    Accepts both plain (``"SON"``) and active-marked (``"✅ SON"``) forms.
    """
    stripped = text.removeprefix("✅ ").strip()
    presets = _REPLY_MODEL_LABELS.get(engine, ())
    for value, label in presets:
        if label == stripped:
            return value
    return None


def reply_permission_label_to_value(text: str) -> str | None:
    """Map a tapped reply-keyboard permission button back to its mode value."""
    stripped = text.removeprefix("✅ ").strip()
    for value, label in _REPLY_PERMISSION_LABELS:
        if label == stripped:
            return value
    return None


def reply_model_button_texts() -> set[str]:
    """All possible texts a model button may carry (with/without ✅)."""
    out: set[str] = set()
    for presets in _REPLY_MODEL_LABELS.values():
        for _value, label in presets:
            out.add(label)
            out.add(f"✅ {label}")
    return out


def reply_permission_button_texts() -> set[str]:
    """All possible texts a permission button may carry (with/without ✅)."""
    out: set[str] = set()
    for _value, label in _REPLY_PERMISSION_LABELS:
        out.add(label)
        out.add(f"✅ {label}")
    return out


def stream_mode_keyboard(current: str | None = None) -> InlineKeyboardMarkup:
    """Three-button picker for per-topic stream_mode.

    Marks the currently active mode with ✅ so the user can see what's on
    without reading the caption twice.
    """

    def _label(mode: str, text: str) -> str:
        return f"✅ {text}" if current == mode else text

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_label("verbose", "📜 verbose"),
                    callback_data="stream_mode:verbose",
                ),
                InlineKeyboardButton(
                    text=_label("live", "🔄 live"),
                    callback_data="stream_mode:live",
                ),
                InlineKeyboardButton(
                    text=_label("minimal", "🤫 minimal"),
                    callback_data="stream_mode:minimal",
                ),
            ],
        ],
    )


def exec_mode_keyboard(current: str | None = None) -> InlineKeyboardMarkup:
    """Two-button picker for per-topic exec_mode.

    Marks the currently active mode with ✅ so the user can see what's on
    without reading the caption twice.
    """

    def _label(mode: str, text: str) -> str:
        return f"✅ {text}" if current == mode else text

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_label("subprocess", t("ui.exec_mode_label_subprocess")),
                    callback_data="exec_mode:subprocess",
                ),
                InlineKeyboardButton(
                    text=_label("tmux", t("ui.exec_mode_label_tmux")),
                    callback_data="exec_mode:tmux",
                ),
            ],
        ],
    )


_DEFAULT_MODEL_TOKEN = "__default__"
MODEL_PRESETS: dict[str, tuple[tuple[str, str], ...]] = {
    "claude": (
        ("sonnet", "Sonnet"),
        ("opus", "Opus"),
        ("haiku", "Haiku"),
    ),
    "codex": (
        ("gpt-5", "GPT-5"),
        ("gpt-5-mini", "GPT-5 mini"),
        ("gpt-5-codex", "GPT-5 codex"),
    ),
}


def model_keyboard(engine: str, current_model: str | None) -> InlineKeyboardMarkup:
    """Provider-specific model picker with a default-fallback button.

    The "default" button writes ``null`` to ``topic_config.json`` so the
    provider falls back to its baked-in default. Currently active value
    is marked with ✅; for unknown overrides (e.g. a full model id typed
    via ``/model claude-sonnet-4-6``) no preset is checked.
    """
    presets = MODEL_PRESETS.get(engine, ())

    def _label(value: str, text: str) -> str:
        return f"✅ {text}" if current_model == value else text

    def _default_label(text: str) -> str:
        return f"✅ {text}" if current_model is None else text

    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for value, label in presets:
        row.append(
            InlineKeyboardButton(
                text=_label(value, label),
                callback_data=f"model:{value}",
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton(
                text=_default_label(t("ui.model_default_button")),
                callback_data=f"model:{_DEFAULT_MODEL_TOKEN}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


_PERMISSION_MODE_LABELS: tuple[tuple[str, str], ...] = (
    ("default", "🔔 ask"),
    ("plan", "📋 plan"),
    ("acceptEdits", "✏️ auto-edit"),
    ("bypassPermissions", "🔓 bypass"),
)


def permission_mode_keyboard(current: str | None = None) -> InlineKeyboardMarkup:
    """Four-button picker for per-topic permission_mode.

    Mirrors `claude --permission-mode <X>`. The currently active value is
    marked with ✅ so the user sees what's on without re-reading the caption.
    """

    def _label(mode: str, text: str) -> str:
        return f"✅ {text}" if current == mode else text

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_label(value, label),
                    callback_data=f"permission_mode:{value}",
                )
                for value, label in _PERMISSION_MODE_LABELS[:2]
            ],
            [
                InlineKeyboardButton(
                    text=_label(value, label),
                    callback_data=f"permission_mode:{value}",
                )
                for value, label in _PERMISSION_MODE_LABELS[2:]
            ],
        ],
    )


def engine_keyboard(current_engine: str | None = None) -> InlineKeyboardMarkup:
    """Two-button picker for provider engine."""

    def _engine_label(engine: str, text: str) -> str:
        return f"✅ {text}" if current_engine == engine else text

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_engine_label("claude", "Claude Code"),
                    callback_data="engine:claude",
                ),
                InlineKeyboardButton(
                    text=_engine_label("codex", "Codex"),
                    callback_data="engine:codex",
                ),
            ],
        ],
    )


def resume_keyboard(
    entries: tuple[SessionEntry, ...] | list[SessionEntry],
    *,
    page: int,
    current_session_id: str | None,
    token: str,
) -> InlineKeyboardMarkup:
    """Inline picker for /resume sessions."""
    total_pages = max(1, (len(entries) + RESUME_PAGE_SIZE - 1) // RESUME_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * RESUME_PAGE_SIZE
    rows: list[list[InlineKeyboardButton]] = []
    _ = current_session_id
    end = min(start + RESUME_PAGE_SIZE, len(entries))
    row: list[InlineKeyboardButton] = []
    for idx in range(start, end):
        row.append(
            InlineKeyboardButton(
                text=str(idx + 1),
                callback_data=f"rs:s:{token}:{idx}",
            )
        )
        if len(row) == _RESUME_BUTTONS_PER_ROW:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    rows.append(
        [
            InlineKeyboardButton(text="◀", callback_data=f"rs:p:{token}:{max(page - 1, 0)}"),
            InlineKeyboardButton(
                text=f"Стр. {page + 1} из {total_pages}",
                callback_data=f"rs:p:{token}:{page}",
            ),
            InlineKeyboardButton(
                text="▶",
                callback_data=f"rs:p:{token}:{min(page + 1, total_pages - 1)}",
            ),
        ]
    )
    rows.append([InlineKeyboardButton(text="✕", callback_data=f"rs:cancel:{token}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size // 1024}K"
    return f"{size / (1024 * 1024):.1f}M"


def _format_age(mtime: float) -> str:
    import time

    age = max(0, int(time.time() - mtime))
    if age < 60:
        return f"{age}s"
    if age < 3600:
        return f"{age // 60}m"
    if age < 86400:
        return f"{age // 3600}h"
    return f"{age // 86400}d"


def _truncate_button_text(text: str) -> str:
    if len(text) <= _TELEGRAM_BUTTON_TEXT_LIMIT:
        return text
    return text[: _TELEGRAM_BUTTON_TEXT_LIMIT - 1].rstrip() + "…"
