"""Pinned status-message manager.

Maintains one pinned message per Telegram topic that displays current
session usage. Survives bot restart via ``pinned_status.json`` runtime
state file. Handles throttling, "not modified" cases, and message
deletion (recreate on next refresh).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from telegram_bot.core.types import ChannelKey

logger = logging.getLogger(__name__)

# Telegram allows ~1 message edit per second sustained — be conservative.
_MIN_EDIT_INTERVAL_SEC = 1.5


@dataclass
class _PinnedRecord:
    message_id: int
    last_text: str = ""
    last_edit_ts: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class PinManager:
    """Owns one pinned status message per (chat_id, thread_id) channel."""

    def __init__(self, state_path: Path) -> None:
        self._state_path = state_path
        self._records: dict[ChannelKey, _PinnedRecord] = {}
        self._save_lock = asyncio.Lock()
        self._load_state()

    def _load_state(self) -> None:
        if not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text())
        except (OSError, json.JSONDecodeError):
            logger.warning("Failed to read %s, starting fresh", self._state_path)
            return
        if not isinstance(data, dict):
            return
        for raw_key, raw_val in data.items():
            ckey = _parse_key(raw_key)
            if ckey is None or not isinstance(raw_val, dict):
                continue
            mid = raw_val.get("message_id")
            text = raw_val.get("last_text", "")
            if isinstance(mid, int) and isinstance(text, str):
                self._records[ckey] = _PinnedRecord(message_id=mid, last_text=text)
        logger.info("PinManager: loaded %d pinned-message records", len(self._records))

    async def _save_state(self) -> None:
        async with self._save_lock:
            payload = {
                _serialize_key(ckey): {"message_id": rec.message_id, "last_text": rec.last_text}
                for ckey, rec in self._records.items()
            }
            try:
                self._state_path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(
                    str(self._state_path),
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    0o600,
                )
                try:
                    os.write(fd, json.dumps(payload).encode())
                finally:
                    os.close(fd)
                os.chmod(self._state_path, 0o600)
            except OSError:
                logger.warning("Failed to save %s", self._state_path, exc_info=True)

    async def refresh(
        self,
        bot: Bot,
        channel_key: ChannelKey,
        text: str,
    ) -> None:
        """Create-and-pin or edit the topic's status message.

        Throttled: skips if called within ``_MIN_EDIT_INTERVAL_SEC`` of last
        successful edit. Idempotent on identical text. Recreates the message
        if Telegram reports it was deleted.
        """
        if not text:
            return
        chat_id, thread_id = channel_key

        rec = self._records.get(channel_key)
        if rec is None:
            rec = _PinnedRecord(message_id=0)
            self._records[channel_key] = rec

        async with rec.lock:
            now = time.monotonic()
            if rec.message_id and rec.last_text == text:
                return
            if rec.message_id and (now - rec.last_edit_ts) < _MIN_EDIT_INTERVAL_SEC:
                return

            try:
                if rec.message_id == 0:
                    await self._create_and_pin(bot, chat_id, thread_id, text, rec)
                else:
                    await self._edit(bot, chat_id, rec, text)
            except TelegramRetryAfter as exc:
                logger.info(
                    "PinManager rate limited, retry_after=%ss for channel %s",
                    exc.retry_after,
                    channel_key,
                )
                return
            except TelegramBadRequest as exc:
                # Stale message_id — message was deleted by user. Recreate.
                if "message to edit not found" in str(exc).lower():
                    logger.info("Pinned message gone for %s, recreating", channel_key)
                    rec.message_id = 0
                    rec.last_text = ""
                    try:
                        await self._create_and_pin(bot, chat_id, thread_id, text, rec)
                    except (TelegramBadRequest, TelegramRetryAfter):
                        logger.warning(
                            "PinManager recreate failed for %s",
                            channel_key,
                            exc_info=True,
                        )
                        return
                elif "message is not modified" in str(exc).lower():
                    rec.last_text = text
                    rec.last_edit_ts = now
                    return
                else:
                    logger.warning("PinManager edit/pin failed for %s: %s", channel_key, exc)
                    return

            rec.last_text = text
            rec.last_edit_ts = now
        await self._save_state()

    async def _create_and_pin(
        self,
        bot: Bot,
        chat_id: int,
        thread_id: int | None,
        text: str,
        rec: _PinnedRecord,
    ) -> None:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            message_thread_id=thread_id,
            disable_notification=True,
        )
        try:
            await bot.pin_chat_message(
                chat_id=chat_id,
                message_id=sent.message_id,
                disable_notification=True,
            )
        except TelegramBadRequest:
            # Pinning may fail in private chats or when bot lacks rights —
            # we still keep the message and edit it on subsequent refreshes.
            logger.info(
                "pin_chat_message refused for chat=%s thread=%s — keeping unpinned",
                chat_id,
                thread_id,
            )
        rec.message_id = sent.message_id

    async def _edit(self, bot: Bot, chat_id: int, rec: _PinnedRecord, text: str) -> None:
        await bot.edit_message_text(
            text=text,
            chat_id=chat_id,
            message_id=rec.message_id,
        )

    def forget(self, channel_key: ChannelKey) -> None:
        """Drop in-memory record (does not delete the Telegram message)."""
        self._records.pop(channel_key, None)


def _serialize_key(ckey: ChannelKey) -> str:
    chat_id, thread_id = ckey
    return f"{chat_id}:{thread_id if thread_id is not None else ''}"


def _parse_key(raw: str) -> ChannelKey | None:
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
