"""Unit tests for PinManager state persistence and refresh logic."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText

from telegram_bot.core.services.pin_manager import PinManager, _parse_key, _serialize_key


def _make_bad_request(message: str) -> TelegramBadRequest:
    """Build a TelegramBadRequest with a placeholder method (for tests)."""
    return TelegramBadRequest(
        method=EditMessageText(text="x", chat_id=1, message_id=1),
        message=message,
    )


def test_serialize_and_parse_key_roundtrip() -> None:
    assert _serialize_key((1, 2)) == "1:2"
    assert _serialize_key((1, None)) == "1:"
    assert _parse_key("1:2") == (1, 2)
    assert _parse_key("1:") == (1, None)
    assert _parse_key("bogus") is None
    assert _parse_key("1:abc") is None


def test_load_state_handles_missing_and_corrupt(tmp_path: Path) -> None:
    PinManager(state_path=tmp_path / "missing.json")  # no exception
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    PinManager(state_path=bad)  # logs and returns


def test_load_state_reads_valid_records(tmp_path: Path) -> None:
    state_path = tmp_path / "pinned_status.json"
    state_path.write_text(
        json.dumps(
            {
                "100:200": {"message_id": 5, "last_text": "hello"},
                "300:": {"message_id": 9, "last_text": "world"},
            }
        )
    )
    pm = PinManager(state_path=state_path)
    assert pm._records[(100, 200)].message_id == 5
    assert pm._records[(100, 200)].last_text == "hello"
    assert pm._records[(300, None)].message_id == 9


class _FakeBot:
    """Minimal Bot stub that records send/edit/pin calls."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.pinned: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.next_msg_id = 100

    async def send_message(
        self,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
        disable_notification: bool = True,
    ) -> Any:
        msg_id = self.next_msg_id
        self.next_msg_id += 1
        self.sent.append(
            {
                "chat_id": chat_id,
                "text": text,
                "thread_id": message_thread_id,
                "disable_notification": disable_notification,
                "message_id": msg_id,
            }
        )

        class _M:
            pass

        m = _M()
        m.message_id = msg_id  # type: ignore[attr-defined]
        return m

    async def pin_chat_message(
        self,
        chat_id: int,
        message_id: int,
        disable_notification: bool = True,
    ) -> None:
        self.pinned.append(
            {"chat_id": chat_id, "message_id": message_id, "silent": disable_notification}
        )

    async def edit_message_text(
        self,
        text: str,
        chat_id: int,
        message_id: int,
    ) -> None:
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text})


async def test_refresh_creates_and_pins_when_no_record(tmp_path: Path) -> None:
    pm = PinManager(state_path=tmp_path / "pin.json")
    bot = _FakeBot()
    await pm.refresh(bot, (10, 20), "hello")
    assert len(bot.sent) == 1
    assert bot.sent[0]["text"] == "hello"
    assert bot.sent[0]["disable_notification"] is True
    assert len(bot.pinned) == 1
    # State persisted
    saved = json.loads((tmp_path / "pin.json").read_text())
    assert "10:20" in saved


async def test_refresh_idempotent_on_same_text(tmp_path: Path) -> None:
    pm = PinManager(state_path=tmp_path / "pin.json")
    bot = _FakeBot()
    await pm.refresh(bot, (10, 20), "hello")
    await pm.refresh(bot, (10, 20), "hello")  # same text → no-op
    assert len(bot.sent) == 1
    assert len(bot.edited) == 0


async def test_refresh_throttles_rapid_edits(tmp_path: Path) -> None:
    pm = PinManager(state_path=tmp_path / "pin.json")
    bot = _FakeBot()
    await pm.refresh(bot, (10, 20), "first")
    # Different text, called immediately — should be throttled out.
    await pm.refresh(bot, (10, 20), "second")
    assert len(bot.edited) == 0


async def test_refresh_handles_message_not_modified(tmp_path: Path) -> None:
    pm = PinManager(state_path=tmp_path / "pin.json")
    bot = _FakeBot()
    await pm.refresh(bot, (10, 20), "hello")
    rec = pm._records[(10, 20)]
    rec.last_edit_ts -= 10  # bypass throttle

    async def edit_raises_not_modified(*_a: Any, **_kw: Any) -> None:
        raise _make_bad_request("Bad Request: message is not modified")

    bot.edit_message_text = edit_raises_not_modified  # type: ignore[assignment]
    await pm.refresh(bot, (10, 20), "different")
    # No exception bubbled; record updated to the new text optimistically.
    assert pm._records[(10, 20)].last_text == "different"


async def test_refresh_recreates_after_message_deleted(tmp_path: Path) -> None:
    pm = PinManager(state_path=tmp_path / "pin.json")
    bot = _FakeBot()
    await pm.refresh(bot, (10, 20), "hello")
    rec = pm._records[(10, 20)]
    rec.last_edit_ts -= 10

    async def edit_raises_not_found(*_a: Any, **_kw: Any) -> None:
        raise _make_bad_request("Bad Request: message to edit not found")

    bot.edit_message_text = edit_raises_not_found  # type: ignore[assignment]
    await pm.refresh(bot, (10, 20), "second")
    # send_message called twice: initial + recreate.
    assert len(bot.sent) == 2
    assert bot.sent[1]["text"] == "second"
