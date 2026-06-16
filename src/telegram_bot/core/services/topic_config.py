"""TopicConfig — reads topic_config.json with mtime-based caching."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from telegram_bot.core.types import ChannelKey

logger = logging.getLogger(__name__)

# prompts/ is scanned lazily so a new prompts/<mode>.md can be dropped at runtime
# and referenced from topic_config.json without a bot restart. Result is cached
# and re-scanned only when the directory's mtime changes — steady-state cost is
# one os.stat() per call.
_PROMPTS_DIR = Path(__file__).resolve().parent.parent.parent / "prompts"

# stream_mode controls how intermediate CC events are pushed to Telegram:
#   verbose — every status / tool_use as a separate message (legacy default)
#   live    — one editable "thinking" message batches status lines with a
#             timestamp; rotates pages at the 4096-char limit. Final results
#             still arrive as separate messages.
#   minimal — only the thinking placeholder and final results; no progress
#             noise. Useful in project topics where we care about outcomes.
StreamMode = Literal["verbose", "live", "minimal"]
_VALID_STREAM_MODES: set[str] = {"verbose", "live", "minimal"}
_DEFAULT_STREAM_MODE: StreamMode = "live"

# exec_mode selects the execution channel for Claude Code:
#   subprocess — one-shot `claude -p` per message (default, zero warm-up cost).
#   tmux       — persistent tmux session; enables TeamCreate and survives
#                bot restarts, but pays a lazy-start cost on first use.
ExecMode = Literal["subprocess", "tmux"]
_VALID_EXEC_MODES: set[str] = {"subprocess", "tmux"}
_DEFAULT_EXEC_MODE: ExecMode = "tmux"

Engine = Literal["claude", "codex"]
_VALID_ENGINES: set[str] = {"claude", "codex"}
_DEFAULT_ENGINE: Engine = "claude"

# permission_mode mirrors `claude --permission-mode <X>`:
#   default          — TUI/CLI asks for tool-use permission as before
#   plan             — read-only planning, no edits/bash
#   acceptEdits      — auto-accept file edits, still prompt for the rest
#   bypassPermissions — skip all permission prompts (== --dangerously-skip-permissions)
PermissionMode = Literal["default", "plan", "acceptEdits", "bypassPermissions"]
_VALID_PERMISSION_MODES: set[str] = {"default", "plan", "acceptEdits", "bypassPermissions"}
_DEFAULT_PERMISSION_MODE: PermissionMode = "bypassPermissions"
_MODEL_OVERRIDE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
_CORE_PROMPT_MODES: set[str] = {"task", "knowledge", "free", "project", "blog"}

_valid_modes_cache: tuple[int, set[str]] = (-1, set())


def _normalize_model(model: object) -> str | None:
    """Normalize a model override from topic_config or UI writes."""
    if not isinstance(model, str):
        return None
    normalized = model.strip()
    if not normalized:
        return None
    return normalized if _MODEL_OVERRIDE_RE.fullmatch(normalized) else None


def _normalize_env(raw: object, *, thread_id: int | None = None) -> dict[str, str] | None:
    """Validate a per-topic env override.

    Accepts a dict[str, str] only. Drops the whole field (returns None) on
    any shape mismatch and logs a warning — partial acceptance would let a
    typo silently strip the override and fall back to the bot's own env,
    which is exactly the failure mode this feature exists to prevent.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        logger.warning("Invalid env (not an object) for topic %s, dropping", thread_id)
        return None
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            logger.warning(
                "Invalid env entry %r=%r for topic %s, dropping whole env",
                key,
                value,
                thread_id,
            )
            return None
        result[key] = value
    return result or None


def _valid_modes() -> set[str]:
    """A mode is valid if a matching prompts/<mode>.md currently exists on disk."""
    global _valid_modes_cache
    try:
        mtime = _PROMPTS_DIR.stat().st_mtime_ns
    except OSError:
        return _valid_modes_cache[1] | _CORE_PROMPT_MODES
    if mtime != _valid_modes_cache[0]:
        _valid_modes_cache = (mtime, {p.stem for p in _PROMPTS_DIR.glob("*.md")})
    return _valid_modes_cache[1] | _CORE_PROMPT_MODES


@dataclass
class TopicSettings:
    """Per-topic configuration."""

    name: str
    type: str  # "assistant" | "project"
    mode: str  # "task" | "knowledge" | "free" | "project"
    cwd: str | None  # None → Settings.default_cwd
    mcp_config: str | None  # None → default (.mcp.bot.json)
    stream_mode: StreamMode = _DEFAULT_STREAM_MODE
    exec_mode: ExecMode = _DEFAULT_EXEC_MODE
    engine: Engine = _DEFAULT_ENGINE
    model: str | None = None
    permission_mode: PermissionMode = _DEFAULT_PERMISSION_MODE
    # Per-topic env override forwarded to the spawned `claude`/`codex` CLI
    # process via `tmux new-session -e KEY=VALUE`. Use case: route a specific
    # topic through a separate ANTHROPIC_API_KEY when the subscription quota
    # is exhausted.
    env: dict[str, str] | None = None


def _default_topic() -> TopicSettings:
    return TopicSettings(
        name="",
        type="assistant",
        mode="free",
        cwd=None,
        mcp_config=None,
        stream_mode=_DEFAULT_STREAM_MODE,
        exec_mode=_DEFAULT_EXEC_MODE,
        permission_mode=_DEFAULT_PERMISSION_MODE,
    )


class TopicConfig:
    """Reads and caches topic_config.json with mtime-based invalidation.

    Provides per-topic settings and notification routing.
    """

    def __init__(self, config_path: str, project_root: str) -> None:
        self._config_path = config_path
        self._project_root = project_root
        # Nanosecond mtime — coarse-grained st_mtime collapses two writes inside
        # the same second, leaving the cache stale.
        self._last_mtime: int = 0
        self._topics: dict[int, TopicSettings] = {}
        # DM/non-forum channels keyed by chat_id. Same TopicSettings shape as
        # topics — settings are uniform per ChannelKey, the split is just where
        # the JSON parser/writer puts the entry.
        self._dms: dict[int, TopicSettings] = {}
        self._routing: dict[str, int] = {}
        # Serializes external writes to topic_config.json. Concurrent with the
        # forum_topic handler's own lock — fine, both use atomic os.replace so
        # the worst case is one write clobbering another, not corruption.
        self._write_lock = asyncio.Lock()

    def _maybe_reload(self) -> None:
        """Check file mtime and reload if changed."""
        try:
            st = os.stat(self._config_path)
        except (FileNotFoundError, OSError):
            if self._last_mtime != 0:
                # File disappeared — keep last valid cache
                logger.warning(
                    "Topic config file not found: %s, keeping cached config", self._config_path
                )
            elif not self._topics:
                logger.warning("Topic config file not found: %s", self._config_path)
            return

        if st.st_mtime_ns == self._last_mtime:
            return

        try:
            with open(self._config_path, encoding="utf-8") as f:
                raw = json.load(f)
        except json.JSONDecodeError:
            logger.warning(
                "Invalid JSON in topic config: %s, keeping cached config", self._config_path
            )
            # Keep last valid cache; update mtime to avoid re-reading on every call
            self._last_mtime = st.st_mtime_ns
            return
        except OSError:
            logger.warning("Failed to read topic config: %s", self._config_path)
            return

        self._parse_config(raw)
        self._last_mtime = st.st_mtime_ns
        logger.info(
            "Loaded topic config: %d topics, %d routing rules",
            len(self._topics),
            len(self._routing),
        )

    def _parse_config(self, raw: dict[str, object]) -> None:
        """Parse raw JSON dict into typed internal structures."""
        self._topics = self._parse_bucket(raw.get("topics", {}), label="topic")
        self._dms = self._parse_bucket(raw.get("dms", {}), label="dm")

        routing: dict[str, int] = {}
        raw_routing = raw.get("routing", {})
        if isinstance(raw_routing, dict):
            for key, value in raw_routing.items():
                try:
                    routing[str(key)] = int(value)
                except (ValueError, TypeError):
                    logger.warning("Invalid routing value for %r: %r, skipping", key, value)
        self._routing = routing

    def _parse_bucket(self, raw_bucket: object, *, label: str) -> dict[int, TopicSettings]:
        """Parse one JSON bucket ({"<int_id>": {...}}) into typed entries.

        Shared between the topics and dms buckets — they have identical entry
        shape (TopicSettings), only the key meaning differs (thread_id vs
        chat_id). `label` is used as the prefix in warning logs so provenance
        survives — e.g. "topic 123" vs "dm 680026".
        """
        result: dict[int, TopicSettings] = {}
        if not isinstance(raw_bucket, dict):
            return result

        for raw_key, value in raw_bucket.items():
            try:
                entry_id = int(raw_key)
            except (ValueError, TypeError):
                logger.warning("Non-numeric %s key skipped: %r", label, raw_key)
                continue

            if not isinstance(value, dict):
                logger.warning("Invalid %s config for id %d, skipping", label, entry_id)
                continue

            name = str(value.get("name", ""))
            topic_type = str(value.get("type", "assistant"))
            mode = str(value.get("mode", "free"))
            cwd = value.get("cwd")
            mcp_config = value.get("mcp_config")

            if mode not in _valid_modes():
                logger.warning(
                    "Invalid mode %r for %s %d, falling back to 'free'", mode, label, entry_id
                )
                mode = "free"

            if cwd is not None:
                cwd = str(cwd)
                if not os.path.isabs(cwd):
                    logger.warning(
                        "Relative cwd path %r for %s %d, falling back to None",
                        cwd,
                        label,
                        entry_id,
                    )
                    cwd = None
                elif not os.path.isdir(cwd):
                    logger.warning(
                        "Non-existent cwd directory %r for %s %d, falling back to None",
                        cwd,
                        label,
                        entry_id,
                    )
                    cwd = None

            if mcp_config is not None:
                mcp_config = str(mcp_config)
                if not os.path.isabs(mcp_config):
                    logger.warning(
                        "Relative mcp_config path %r for %s %d, falling back to None",
                        mcp_config,
                        label,
                        entry_id,
                    )
                    mcp_config = None
                elif not os.path.isfile(mcp_config):
                    logger.warning(
                        "Non-existent mcp_config file %r for %s %d, falling back to None",
                        mcp_config,
                        label,
                        entry_id,
                    )
                    mcp_config = None

            raw_stream_mode = value.get("stream_mode", _DEFAULT_STREAM_MODE)
            if raw_stream_mode not in _VALID_STREAM_MODES:
                logger.warning(
                    "Invalid stream_mode %r for %s %d, falling back to %r",
                    raw_stream_mode,
                    label,
                    entry_id,
                    _DEFAULT_STREAM_MODE,
                )
                stream_mode: StreamMode = _DEFAULT_STREAM_MODE
            else:
                stream_mode = raw_stream_mode

            # isinstance(raw, str) gate must precede the `in _VALID_EXEC_MODES`
            # check — a list/dict/None value would otherwise raise
            # TypeError: unhashable type during set membership and crash the
            # entire config parse.
            raw_exec_mode = value.get("exec_mode", _DEFAULT_EXEC_MODE)
            if not isinstance(raw_exec_mode, str) or raw_exec_mode not in _VALID_EXEC_MODES:
                logger.warning(
                    "Invalid exec_mode %r for %s %d, falling back to %r",
                    raw_exec_mode,
                    label,
                    entry_id,
                    _DEFAULT_EXEC_MODE,
                )
                exec_mode: ExecMode = _DEFAULT_EXEC_MODE
            else:
                exec_mode = raw_exec_mode  # type: ignore[assignment]

            raw_engine = value.get("engine", _DEFAULT_ENGINE)
            if not isinstance(raw_engine, str) or raw_engine not in _VALID_ENGINES:
                logger.warning(
                    "Invalid engine %r for %s %d, falling back to %r",
                    raw_engine,
                    label,
                    entry_id,
                    _DEFAULT_ENGINE,
                )
                engine: Engine = _DEFAULT_ENGINE
            else:
                engine = raw_engine  # type: ignore[assignment]

            raw_model = value.get("model")
            model = _normalize_model(raw_model)
            if isinstance(raw_model, str) and raw_model.strip() and model is None:
                logger.warning("Invalid model %r for %s %d, dropping", raw_model, label, entry_id)

            raw_permission_mode = value.get("permission_mode", _DEFAULT_PERMISSION_MODE)
            if (
                not isinstance(raw_permission_mode, str)
                or raw_permission_mode not in _VALID_PERMISSION_MODES
            ):
                logger.warning(
                    "Invalid permission_mode %r for %s %d, falling back to %r",
                    raw_permission_mode,
                    label,
                    entry_id,
                    _DEFAULT_PERMISSION_MODE,
                )
                permission_mode: PermissionMode = _DEFAULT_PERMISSION_MODE
            else:
                permission_mode = raw_permission_mode  # type: ignore[assignment]

            env = _normalize_env(value.get("env"), thread_id=entry_id)

            result[entry_id] = TopicSettings(
                name=name,
                type=topic_type,
                mode=mode,
                cwd=cwd,
                mcp_config=mcp_config,
                stream_mode=stream_mode,
                exec_mode=exec_mode,
                engine=engine,
                model=model,
                permission_mode=permission_mode,
                env=env,
            )
        return result

    def get_topic(self, thread_id: int | None) -> TopicSettings:
        """Legacy forum-only accessor — reads `_topics` by thread_id.

        Kept for non-DM call sites that already have a bare thread_id and do
        not need to distinguish DMs from defaults. New code should prefer
        `get_settings(channel_key)` so DM (thread_id=None) entries hit the
        per-chat bucket instead of falling back to defaults.
        """
        self._maybe_reload()
        if thread_id is None:
            return _default_topic()
        return self._topics.get(thread_id, _default_topic())

    def get_settings(self, channel_key: ChannelKey) -> TopicSettings:
        """Return settings for a ChannelKey. Unknown returns defaults.

        Dispatches by thread_id: None → `_dms[chat_id]`, otherwise →
        `_topics[thread_id]`. Same fallback to defaults if the key has no
        explicit entry yet.
        """
        self._maybe_reload()
        bucket, entry_id = self._resolve_bucket(channel_key)
        return bucket.get(entry_id, _default_topic())

    def _resolve_bucket(
        self, channel_key: ChannelKey
    ) -> tuple[dict[int, TopicSettings], int]:
        """Pick the in-memory bucket for a ChannelKey.

        thread_id=None → DMs (key by chat_id), else topics (key by thread_id).
        """
        chat_id, thread_id = channel_key
        if thread_id is None:
            return self._dms, chat_id
        return self._topics, thread_id

    @staticmethod
    def _resolve_bucket_name(channel_key: ChannelKey) -> tuple[str, int]:
        """JSON bucket name and entry id for write helpers."""
        chat_id, thread_id = channel_key
        if thread_id is None:
            return "dms", chat_id
        return "topics", thread_id

    def get_routing(self, notification_type: str) -> int | None:
        """Return thread_id for a notification type, or None if not configured."""
        self._maybe_reload()
        return self._routing.get(notification_type)

    async def _update_field(
        self,
        *,
        channel_key: ChannelKey,
        field_name: str,
        value: object,
        log_label: str,
    ) -> bool:
        """Persist a single field for one ChannelKey atomically.

        Writes into the JSON bucket matching the channel kind (DM vs topic).
        Shared body of update_* helpers — validation happens in the callers,
        this just handles the read-modify-write cycle under `self._write_lock`.
        """
        bucket_name, entry_id = self._resolve_bucket_name(channel_key)
        async with self._write_lock:
            try:
                with open(self._config_path, encoding="utf-8") as f:
                    data: Any = json.load(f)
            except FileNotFoundError:
                data = {bucket_name: {}}
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("%s: cannot read config: %s", log_label, exc)
                return False

            if not isinstance(data, dict):
                logger.warning("%s: config top-level not an object", log_label)
                return False
            bucket = data.setdefault(bucket_name, {})
            if not isinstance(bucket, dict):
                logger.warning("%s: %s is not an object", log_label, bucket_name)
                return False

            key = str(entry_id)
            entry = bucket.setdefault(key, {})
            if not isinstance(entry, dict):
                logger.warning("%s: %s/%s is not an object", log_label, bucket_name, key)
                return False
            entry[field_name] = value

            path = Path(self._config_path)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_text(
                    json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                os.replace(tmp, path)
            except OSError as exc:
                logger.warning("%s: write failed: %s", log_label, exc)
                return False

        logger.info("Set %s=%s for %s/%d", field_name, value, bucket_name, entry_id)
        return True

    async def _update_fields(
        self,
        *,
        channel_key: ChannelKey,
        values: dict[str, object],
        log_label: str,
    ) -> bool:
        """Persist multiple fields for one ChannelKey with one atomic file replace."""
        bucket_name, entry_id = self._resolve_bucket_name(channel_key)
        async with self._write_lock:
            try:
                with open(self._config_path, encoding="utf-8") as f:
                    data: Any = json.load(f)
            except FileNotFoundError:
                data = {bucket_name: {}}
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("%s: cannot read config: %s", log_label, exc)
                return False

            if not isinstance(data, dict):
                logger.warning("%s: config top-level not an object", log_label)
                return False
            bucket = data.setdefault(bucket_name, {})
            if not isinstance(bucket, dict):
                logger.warning("%s: %s is not an object", log_label, bucket_name)
                return False

            key = str(entry_id)
            entry = bucket.setdefault(key, {})
            if not isinstance(entry, dict):
                logger.warning("%s: %s/%s is not an object", log_label, bucket_name, key)
                return False
            entry.update(values)

            path = Path(self._config_path)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_text(
                    json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                os.replace(tmp, path)
            except OSError as exc:
                logger.warning("%s: write failed: %s", log_label, exc)
                return False

        logger.info("Set %s for %s/%d", values, bucket_name, entry_id)
        return True

    async def update_stream_mode(self, channel_key: ChannelKey, mode: StreamMode) -> bool:
        """Persist a new stream_mode for one channel. Returns False on bad input."""
        if mode not in _VALID_STREAM_MODES:
            logger.warning("update_stream_mode: invalid mode %r", mode)
            return False
        return await self._update_field(
            channel_key=channel_key,
            field_name="stream_mode",
            value=mode,
            log_label="update_stream_mode",
        )

    async def update_exec_mode(self, channel_key: ChannelKey, mode: str) -> bool:
        """Persist a new exec_mode for one channel. Returns False on bad input."""
        if mode not in _VALID_EXEC_MODES:
            logger.warning("update_exec_mode: invalid mode %r", mode)
            return False
        return await self._update_field(
            channel_key=channel_key,
            field_name="exec_mode",
            value=mode,
            log_label="update_exec_mode",
        )

    async def update_engine(self, channel_key: ChannelKey, engine: Engine) -> bool:
        """Persist a new engine for one channel. Returns False on bad input."""
        if engine not in _VALID_ENGINES:
            logger.warning("update_engine: invalid engine %r", engine)
            return False
        return await self._update_field(
            channel_key=channel_key,
            field_name="engine",
            value=engine,
            log_label="update_engine",
        )

    async def update_model(self, channel_key: ChannelKey, model: str | None) -> bool:
        """Persist model for one channel. None is written as JSON null."""
        normalized = _normalize_model(model)
        if isinstance(model, str) and model.strip() and normalized is None:
            logger.warning("update_model: invalid model %r", model)
            return False
        return await self._update_field(
            channel_key=channel_key,
            field_name="model",
            value=normalized,
            log_label="update_model",
        )

    async def update_engine_model(
        self, channel_key: ChannelKey, engine: Engine, model: str | None
    ) -> bool:
        """Persist engine and model together with one atomic config write."""
        if engine not in _VALID_ENGINES:
            logger.warning("update_engine_model: invalid engine %r", engine)
            return False
        normalized = _normalize_model(model)
        if isinstance(model, str) and model.strip() and normalized is None:
            logger.warning("update_engine_model: invalid model %r", model)
            return False
        return await self._update_fields(
            channel_key=channel_key,
            values={"engine": engine, "model": normalized},
            log_label="update_engine_model",
        )

    async def update_permission_mode(
        self, channel_key: ChannelKey, mode: PermissionMode
    ) -> bool:
        """Persist a new permission_mode for one channel. Returns False on bad input."""
        if mode not in _VALID_PERMISSION_MODES:
            logger.warning("update_permission_mode: invalid mode %r", mode)
            return False
        return await self._update_field(
            channel_key=channel_key,
            field_name="permission_mode",
            value=mode,
            log_label="update_permission_mode",
        )

    async def update_engine_model_exec_mode(
        self,
        channel_key: ChannelKey,
        engine: Engine,
        model: str | None,
        exec_mode: str,
    ) -> bool:
        """Persist engine/model/exec_mode together with one atomic config write."""
        if engine not in _VALID_ENGINES:
            logger.warning("update_engine_model_exec_mode: invalid engine %r", engine)
            return False
        if exec_mode not in _VALID_EXEC_MODES:
            logger.warning("update_engine_model_exec_mode: invalid exec_mode %r", exec_mode)
            return False
        normalized = _normalize_model(model)
        if isinstance(model, str) and model.strip() and normalized is None:
            logger.warning("update_engine_model_exec_mode: invalid model %r", model)
            return False
        return await self._update_fields(
            channel_key=channel_key,
            values={"engine": engine, "model": normalized, "exec_mode": exec_mode},
            log_label="update_engine_model_exec_mode",
        )
