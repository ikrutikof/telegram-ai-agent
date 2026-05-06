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
# Per-chat ceiling: Telegram's documented limit is roughly 1 message/second
# per chat. With 30+ topics in the same supergroup, the per-record throttle
# is not enough — without a per-chat gate, a single refresher tick can queue
# 30 edits into one chat in <2 s and trigger 429 storms.
_MIN_CHAT_INTERVAL_SEC = 1.2


@dataclass
class _PinnedRecord:
    message_id: int
    last_text: str = ""
    last_edit_ts: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class _ChatGate:
    """Per-chat serialization + last-edit timestamp + 429 backoff window."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_edit_ts: float = 0.0
    backoff_until: float = 0.0


class PinManager:
    """Owns one pinned status message per (chat_id, thread_id) channel."""

    def __init__(self, state_path: Path) -> None:
        self._state_path = state_path
        self._records: dict[ChannelKey, _PinnedRecord] = {}
        self._chat_gates: dict[int, _ChatGate] = {}
        self._save_lock = asyncio.Lock()
        self._load_state()

    def known_keys(self) -> set[ChannelKey]:
        """Snapshot of all channel keys currently tracked (safe to iterate)."""
        return set(self._records.keys())

    def _gate_for(self, chat_id: int) -> _ChatGate:
        gate = self._chat_gates.get(chat_id)
        if gate is None:
            gate = _ChatGate()
            self._chat_gates[chat_id] = gate
        return gate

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
                tmp_path = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
                fd = os.open(
                    str(tmp_path),
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    0o600,
                )
                try:
                    os.write(fd, json.dumps(payload).encode())
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.replace(tmp_path, self._state_path)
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

        gate = self._gate_for(chat_id)
        async with rec.lock:
            now = time.monotonic()
            if rec.message_id and rec.last_text == text:
                return
            if rec.message_id and (now - rec.last_edit_ts) < _MIN_EDIT_INTERVAL_SEC:
                return
            # Cheap fast-path check before grabbing the per-chat lock —
            # avoids serializing on the chat gate just to bail out.
            if now < gate.backoff_until:
                return

            async with gate.lock:
                # Re-check after acquiring chat-wide lock: another thread
                # in this chat may have just edited.
                now = time.monotonic()
                if now < gate.backoff_until:
                    return
                wait = _MIN_CHAT_INTERVAL_SEC - (now - gate.last_edit_ts)
                if wait > 0:
                    await asyncio.sleep(wait)

                try:
                    if rec.message_id == 0:
                        await self._create_and_pin(bot, chat_id, thread_id, text, rec)
                    else:
                        await self._edit(bot, chat_id, rec, text)
                except TelegramRetryAfter as exc:
                    # Telegram-imposed cool-down — back off this whole chat
                    # so the refresher doesn't keep hammering.
                    gate.backoff_until = time.monotonic() + float(exc.retry_after)
                    logger.info(
                        "PinManager 429 in chat %s, backoff %ss",
                        chat_id,
                        exc.retry_after,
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
                        rec.last_edit_ts = time.monotonic()
                        gate.last_edit_ts = time.monotonic()
                        return
                    else:
                        logger.warning("PinManager edit/pin failed for %s: %s", channel_key, exc)
                        return

                stamp = time.monotonic()
                rec.last_text = text
                rec.last_edit_ts = stamp
                gate.last_edit_ts = stamp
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
