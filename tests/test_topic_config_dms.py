"""Tests for DM bucket support in TopicConfig (refactor 2026-06-16).

Covers:
- DM round-trip: write via channel_key with thread_id=None lands in the `dms`
  JSON bucket keyed by chat_id, and `get_settings` reads it back.
- Bucket isolation: writing to a DM (chat_id) does not affect the topics bucket,
  and vice versa.
- Backward compatibility: legacy JSON without a `dms` key still parses; the
  `topics` bucket continues to work; `get_topic(thread_id)` keeps reading from
  `_topics` only.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from telegram_bot.core.services.topic_config import TopicConfig


def _write_config(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def test_dm_round_trip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "topic_config.json"
    _write_config(cfg_path, {"topics": {}, "dms": {}, "routing": {}})
    cfg = TopicConfig(str(cfg_path), str(tmp_path))

    chat_id = 680026
    key = (chat_id, None)

    ok = asyncio.run(cfg.update_model(key, "opus"))
    assert ok

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "dms" in raw
    assert str(chat_id) in raw["dms"]
    assert raw["dms"][str(chat_id)]["model"] == "opus"
    assert raw["topics"] == {}  # DM write must not leak into topics

    settings = cfg.get_settings(key)
    assert settings.model == "opus"


def test_topic_and_dm_isolation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "topic_config.json"
    _write_config(cfg_path, {"topics": {}, "dms": {}, "routing": {}})
    cfg = TopicConfig(str(cfg_path), str(tmp_path))

    chat_id = 555
    thread_id = 42
    dm_key = (chat_id, None)
    topic_key = (chat_id, thread_id)

    assert asyncio.run(cfg.update_permission_mode(dm_key, "plan"))
    assert asyncio.run(cfg.update_permission_mode(topic_key, "acceptEdits"))

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw["dms"][str(chat_id)]["permission_mode"] == "plan"
    assert raw["topics"][str(thread_id)]["permission_mode"] == "acceptEdits"

    assert cfg.get_settings(dm_key).permission_mode == "plan"
    assert cfg.get_settings(topic_key).permission_mode == "acceptEdits"


def test_backcompat_legacy_json_without_dms(tmp_path: Path) -> None:
    """Legacy file with only `topics` must load; missing `dms` defaults to empty."""
    cfg_path = tmp_path / "topic_config.json"
    _write_config(
        cfg_path,
        {
            "topics": {
                "10": {
                    "name": "ops",
                    "type": "assistant",
                    "mode": "free",
                    "model": "sonnet",
                    "permission_mode": "bypassPermissions",
                }
            },
            "routing": {},
        },
    )
    cfg = TopicConfig(str(cfg_path), str(tmp_path))

    topic_settings = cfg.get_settings((100, 10))
    assert topic_settings.model == "sonnet"
    assert topic_settings.permission_mode == "bypassPermissions"

    # DM lookup falls back to defaults (no dms bucket on disk yet).
    dm_settings = cfg.get_settings((100, None))
    assert dm_settings.model is None
    assert dm_settings.name == ""  # default


def test_first_dm_write_creates_bucket(tmp_path: Path) -> None:
    """Writing into a DM on a legacy file (no `dms` key) must create the bucket."""
    cfg_path = tmp_path / "topic_config.json"
    _write_config(cfg_path, {"topics": {}, "routing": {}})
    cfg = TopicConfig(str(cfg_path), str(tmp_path))

    chat_id = 99
    assert asyncio.run(cfg.update_engine_model((chat_id, None), "codex", None))

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "dms" in raw
    assert raw["dms"][str(chat_id)]["engine"] == "codex"
    assert raw["dms"][str(chat_id)]["model"] is None


def test_legacy_get_topic_ignores_dms(tmp_path: Path) -> None:
    """`get_topic(thread_id)` must keep reading from `_topics` only — even when
    a DM entry exists under the same numeric id in `_dms`."""
    cfg_path = tmp_path / "topic_config.json"
    _write_config(
        cfg_path,
        {
            "topics": {},
            "dms": {
                "777": {
                    "name": "dm-user",
                    "type": "assistant",
                    "mode": "free",
                    "model": "haiku",
                }
            },
            "routing": {},
        },
    )
    cfg = TopicConfig(str(cfg_path), str(tmp_path))

    # 777 lives in dms, not topics → legacy reader sees defaults, not haiku.
    assert cfg.get_topic(777).model is None
    # Modern reader sees the DM entry via channel_key.
    assert cfg.get_settings((777, None)).model == "haiku"


def test_atomic_write_via_os_replace(tmp_path: Path) -> None:
    """No `.tmp` leftover after a successful DM write."""
    cfg_path = tmp_path / "topic_config.json"
    _write_config(cfg_path, {"topics": {}, "dms": {}, "routing": {}})
    cfg = TopicConfig(str(cfg_path), str(tmp_path))

    assert asyncio.run(cfg.update_stream_mode((42, None), "live"))
    leftovers = list(tmp_path.glob("topic_config.json.tmp"))
    assert not leftovers
