from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from telegram_bot.core.config import Settings
from telegram_bot.core.handlers import commands
from telegram_bot.core.handlers.tail import handle_tail_command
from telegram_bot.core.services import cc_modes
from telegram_bot.core.services.bot_commands import build_bot_commands
from telegram_bot.core.services.bot_mcp_runtime import ensure_bot_runtime_mcp_config
from telegram_bot.core.services.claude import SessionManager
from telegram_bot.core.services.providers import CODEX_ADAPTER, choose_available_engine
from telegram_bot.core.services.topic_config import TopicConfig


def test_public_settings_default_cwd_is_generic(monkeypatch) -> None:
    for name in ("BOT_LANG", "PROJECT_ROOT", "DEFAULT_CWD", "TOPIC_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)

    settings = Settings(_env_file=None, telegram_bot_token="test-token")

    assert settings.bot_lang == "en"
    assert settings.project_root == "."
    assert settings.default_cwd == "."
    assert settings.topic_config_path == "./topic_config.json"


def test_public_relative_file_cache_dir_is_agent_readable(tmp_path: Path) -> None:
    root = tmp_path / "bot"
    settings = Settings(
        _env_file=None,
        telegram_bot_token="test-token",
        project_root=str(root),
        default_cwd=".",
        file_cache_dir="./data",
    )
    session_manager = SessionManager(settings)

    assert session_manager.file_cache_dir == str((root / "data").resolve())


def test_public_start_wires_live_buffer_before_restore_all() -> None:
    source = Path("src/telegram_bot/__main__.py").read_text(encoding="utf-8")

    assert "tmux_manager.wire_live_buffer(bot=bot, topic_config=topic_config)" in source
    assert source.index("tmux_manager.wire_live_buffer") < source.index("tmux_manager.restore_all")


def test_session_switch_keyboard_uses_get_settings() -> None:
    """Regression: the session-switch notification must read settings via
    get_settings(channel_key) so DMs (thread_id=None) get their model/permission
    markers from the per-chat bucket. The old get_topic(thread_id) path returned
    None for DMs, rendering an unmarked resume keyboard."""
    source = Path("src/telegram_bot/__main__.py").read_text(encoding="utf-8")

    assert "settings = topic_config.get_settings(channel_key)" in source
    # The DM-dropping pattern must be gone.
    assert "get_topic(thread_id) if thread_id is not None else None" not in source


def test_public_prompt_modes_are_available() -> None:
    prompts_dir = Path("src/telegram_bot/prompts")
    assert {path.name for path in prompts_dir.glob("*.md")} == {
        "default.md",
        "task-manager.md",
    }
    for mode in ("free", "task"):
        assert cc_modes._get_mode_prompt(mode)
    assert cc_modes._get_mode_prompt("task") == (prompts_dir / "task-manager.md").read_text()


def test_private_prompts_overlay(monkeypatch, tmp_path: Path) -> None:
    """A private overlay dir replaces same-name public prompts and adds new modes."""
    overlay = tmp_path / "private-prompts"
    overlay.mkdir()
    (overlay / "default.md").write_text("PRIVATE OVERRIDE")
    (overlay / "dispatcher.md").write_text("PRIVATE DISPATCHER")

    monkeypatch.setattr(cc_modes, "_PRIVATE_PROMPTS_DIR", overlay)
    monkeypatch.setattr(cc_modes, "_mode_prompts_cache", ((), {}))

    # "free" falls back to default.md when free.md is missing — overlay wins.
    assert cc_modes._get_mode_prompt("free") == "PRIVATE OVERRIDE"  # type: ignore[arg-type]
    # New mode introduced only by the overlay is discovered via the scan cache.
    assert cc_modes._mode_prompts_cache[1].get("dispatcher") == "PRIVATE DISPATCHER"
    # Public-only files remain readable.
    assert "task-manager" in cc_modes._mode_prompts_cache[1]


def test_public_prompt_modes_have_bot_mcp_tools() -> None:
    required = {
        "mcp__bot__send_message",
        "mcp__bot__send_image",
        "mcp__bot__send_document",
    }

    for mode in ("free", "task"):
        tools = set(cc_modes._MODE_TOOLS[mode].split(","))
        assert required <= tools
        assert "mcp__bot__send_file" not in tools


def test_free_mode_allows_skill_for_topic_setup() -> None:
    tools = set(cc_modes._MODE_TOOLS["free"].split(","))

    assert "Skill" in tools


def test_engine_selection_falls_back_to_available_cli(monkeypatch) -> None:
    monkeypatch.setattr(
        "telegram_bot.core.services.providers.is_engine_available",
        lambda engine: engine == "codex",
    )

    assert choose_available_engine("claude") == "codex"


def test_topic_config_parses_public_runtime_fields(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    mcp_config = project / ".mcp.json"
    mcp_config.write_text("{}", encoding="utf-8")
    config_path = tmp_path / "topic_config.json"
    config_path.write_text(
        json.dumps(
            {
                "topics": {
                    "42": {
                        "name": "Demo",
                        "type": "project",
                        "mode": "free",
                        "cwd": str(project),
                        "mcp_config": str(mcp_config),
                        "stream_mode": "minimal",
                        "exec_mode": "tmux",
                        "engine": "codex",
                        "permission_mode": "plan",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    topic = TopicConfig(str(config_path), ".").get_topic(42)

    assert topic.name == "Demo"
    assert topic.mode == "free"
    assert topic.cwd == str(project)
    assert topic.mcp_config == str(mcp_config)
    assert topic.stream_mode == "minimal"
    assert topic.exec_mode == "tmux"
    assert topic.engine == "codex"
    assert topic.permission_mode == "plan"


def test_topic_config_invalid_permission_mode_falls_back(tmp_path: Path) -> None:
    config_path = tmp_path / "topic_config.json"
    config_path.write_text(
        json.dumps(
            {
                "topics": {
                    "1": {
                        "name": "X",
                        "type": "assistant",
                        "mode": "free",
                        "permission_mode": "totally-bogus",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    topic = TopicConfig(str(config_path), ".").get_topic(1)

    assert topic.permission_mode == "bypassPermissions"


def test_topic_config_default_permission_mode_for_unconfigured_topic(tmp_path: Path) -> None:
    config_path = tmp_path / "topic_config.json"
    config_path.write_text(json.dumps({"topics": {}}), encoding="utf-8")

    topic = TopicConfig(str(config_path), ".").get_topic(999)

    assert topic.permission_mode == "bypassPermissions"


def test_update_permission_mode_persists(tmp_path: Path) -> None:
    import asyncio

    config_path = tmp_path / "topic_config.json"
    config_path.write_text(json.dumps({"topics": {}}), encoding="utf-8")
    config = TopicConfig(str(config_path), ".")

    ok = asyncio.run(config.update_permission_mode((123, 7), "acceptEdits"))
    assert ok is True

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    assert raw["topics"]["7"]["permission_mode"] == "acceptEdits"
    assert config.get_topic(7).permission_mode == "acceptEdits"


def test_update_permission_mode_rejects_invalid(tmp_path: Path) -> None:
    import asyncio

    config_path = tmp_path / "topic_config.json"
    config_path.write_text(json.dumps({"topics": {}}), encoding="utf-8")
    config = TopicConfig(str(config_path), ".")

    ok = asyncio.run(config.update_permission_mode((123, 7), "garbage"))  # type: ignore[arg-type]
    assert ok is False


def test_shift_tab_count_within_tui_cycle() -> None:
    from telegram_bot.core.handlers.commands import _shift_tab_count

    assert _shift_tab_count("default", "default") == 0
    assert _shift_tab_count("default", "acceptEdits") == 1
    assert _shift_tab_count("default", "plan") == 2
    assert _shift_tab_count("plan", "default") == 1
    assert _shift_tab_count("acceptEdits", "default") == 2


def test_shift_tab_count_bypass_requires_respawn() -> None:
    from telegram_bot.core.handlers.commands import _shift_tab_count

    assert _shift_tab_count("bypassPermissions", "plan") is None
    assert _shift_tab_count("default", "bypassPermissions") is None


def test_topic_config_parses_env_override(tmp_path: Path) -> None:
    config_path = tmp_path / "topic_config.json"
    config_path.write_text(
        json.dumps(
            {
                "topics": {
                    "7": {
                        "name": "Overflow",
                        "type": "assistant",
                        "mode": "free",
                        "env": {"ANTHROPIC_API_KEY": "sk-ant-overflow"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    topic = TopicConfig(str(config_path), ".").get_topic(7)

    assert topic.env == {"ANTHROPIC_API_KEY": "sk-ant-overflow"}


def test_topic_config_env_defaults_to_none_when_missing(tmp_path: Path) -> None:
    config_path = tmp_path / "topic_config.json"
    config_path.write_text(
        json.dumps(
            {
                "topics": {
                    "8": {
                        "name": "Plain",
                        "type": "assistant",
                        "mode": "free",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    topic = TopicConfig(str(config_path), ".").get_topic(8)

    assert topic.env is None


def test_topic_config_env_round_trip_preserves_field(tmp_path: Path) -> None:
    """Editing one field via update_* must not strip a sibling env override."""
    import asyncio

    config_path = tmp_path / "topic_config.json"
    config_path.write_text(
        json.dumps(
            {
                "topics": {
                    "9": {
                        "name": "RT",
                        "type": "assistant",
                        "mode": "free",
                        "env": {"FOO": "bar"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    config = TopicConfig(str(config_path), ".")
    # Touch the file via a normal update path; env must survive.
    asyncio.run(config.update_engine((123, 9), "claude"))

    reloaded = TopicConfig(str(config_path), ".").get_topic(9)
    assert reloaded.env == {"FOO": "bar"}
    assert reloaded.engine == "claude"


def test_topic_config_env_with_bad_shape_is_dropped(tmp_path: Path) -> None:
    config_path = tmp_path / "topic_config.json"
    config_path.write_text(
        json.dumps(
            {
                "topics": {
                    "10": {
                        "name": "Bad",
                        "type": "assistant",
                        "mode": "free",
                        "env": {"OK": "ok", "BAD": 42},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    topic = TopicConfig(str(config_path), ".").get_topic(10)
    assert topic.env is None


def test_spawn_tmux_emits_e_flags_for_extra_env(tmp_path: Path, monkeypatch) -> None:
    """`extra_env` must materialize as `-e KEY=VALUE` flags before startup_cmd."""
    import asyncio

    from telegram_bot.core.services import tmux_manager as tmux_module
    from telegram_bot.core.services.tmux_manager import TmuxManager

    captured_argv: list[list[str]] = []

    class _FakeCompleted:
        def __init__(self) -> None:
            self.returncode = 0
            self.stdout = ""
            self.stderr = ""

    def _fake_run(argv, *args, **kwargs):
        captured_argv.append(list(argv))
        return _FakeCompleted()

    async def _fake_true(*args, **kwargs):
        return True

    monkeypatch.setattr(tmux_module.subprocess, "run", _fake_run)
    monkeypatch.setattr(tmux_module, "await_prompt_ready", _fake_true)
    monkeypatch.setattr(TmuxManager, "_probe_input_ready", lambda *a, **kw: _fake_true())

    mgr = TmuxManager.__new__(TmuxManager)
    mgr._sessions_dir = tmp_path / "sessions"  # type: ignore[attr-defined]
    mgr._spawn_deadlines = {}  # type: ignore[attr-defined]

    async def run_spawn() -> None:
        await mgr._spawn_tmux(
            name="t-test",
            session_dir=tmp_path / "sess",
            cwd=str(tmp_path),
            startup_cmd=["claude", "--help"],
            channel_key=None,
            provider="claude",
            extra_env={"ANTHROPIC_API_KEY": "sk-ant-x", "FOO": "bar"},
        )

    asyncio.run(run_spawn())

    new_session_argv = next(
        (argv for argv in captured_argv if len(argv) >= 2 and argv[1] == "new-session"),
        None,
    )
    assert new_session_argv is not None, captured_argv
    assert "-e" in new_session_argv
    assert "ANTHROPIC_API_KEY=sk-ant-x" in new_session_argv
    assert "FOO=bar" in new_session_argv
    # The `-e` flags must precede the startup command.
    first_e = new_session_argv.index("-e")
    claude_idx = new_session_argv.index("claude")
    assert first_e < claude_idx


def test_codex_provider_parser_smoke() -> None:
    parsed = CODEX_ADAPTER.parse_exec_event('{"type":"thread.started","thread_id":"abc"}')

    assert parsed.session_id == "abc"
    assert parsed.events == []


def test_public_command_handlers_are_wired() -> None:
    assert commands.handle_resume is not None
    assert commands.handle_stream_mode is not None
    assert commands.handle_mode_command is not None
    assert commands.handle_engine_command is not None
    assert commands.handle_model_command is not None
    assert commands.on_model_click is not None
    assert handle_tail_command is not None


def test_public_bot_command_menu_is_public_only() -> None:
    command_names = {command.command for command in build_bot_commands("ru")}

    assert "clear" in command_names
    assert "tui" in command_names
    assert "tail" in command_names
    assert "model" in command_names
    assert "new" not in command_names
    assert "day" not in command_names


def test_model_is_bot_reserved_command() -> None:
    """Routing must intercept /model so the bot owns the picker (not the TUI)."""
    from telegram_bot.core.tui.routing import BOT_RESERVED_COMMANDS, route_slash_command

    assert "/model" in BOT_RESERVED_COMMANDS
    assert route_slash_command("/model") == "bot"
    assert route_slash_command("/model sonnet") == "bot"
    # /modes (hypothetical typo) must not collide with /mode.
    assert route_slash_command("/modes") == "tui"


def test_model_keyboard_marks_current_and_provider_specific() -> None:
    """Picker shows engine-specific presets and ✅ on the active value."""
    from telegram_bot.core.keyboards import MODEL_PRESETS, model_keyboard

    claude_kb = model_keyboard("claude", "opus")
    labels = [btn.text for row in claude_kb.inline_keyboard for btn in row]
    assert any(label.startswith("✅") and "Opus" in label for label in labels)
    assert all("GPT" not in label for label in labels)

    codex_kb = model_keyboard("codex", None)
    codex_callbacks = {btn.callback_data for row in codex_kb.inline_keyboard for btn in row}
    for value, _label in MODEL_PRESETS["codex"]:
        assert f"model:{value}" in codex_callbacks
    # default must be checked when current is None
    default_btn = codex_kb.inline_keyboard[-1][0]
    assert default_btn.text.startswith("✅")
    assert default_btn.callback_data == "model:__default__"


def test_model_default_tokens_normalize_to_none() -> None:
    """`/model default|none|reset|unset` must clear the override."""
    from telegram_bot.core.handlers.commands import _MODEL_DEFAULT_TOKENS

    assert {"default", "none", "reset", "unset", "__default__"} <= _MODEL_DEFAULT_TOKENS


def test_public_start_registers_bot_commands() -> None:
    source = Path("src/telegram_bot/__main__.py").read_text(encoding="utf-8")

    assert "setup_bot_commands(bot)" in source
    assert source.index("setup_bot_commands(bot)") < source.index("dp.start_polling")


def test_mcp_bot_server_imports() -> None:
    path = Path("mcp-servers/bot/server.py")
    spec = importlib.util.spec_from_file_location("public_bot_mcp_server", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert hasattr(module, "send_message")
    assert hasattr(module, "send_image")
    assert hasattr(module, "send_document")
    assert not hasattr(module, "send_file")


def test_runtime_mcp_path_is_absolute(tmp_path: Path, monkeypatch) -> None:
    """The returned path is consumed by `claude --mcp-config` running with a
    different cwd. A relative path resolves against claude's cwd and the file
    is then "not found", so the TUI exits before readiness — surfaced to the
    user as a generic `CC TUI start timeout`.
    """
    project_root = tmp_path / "project"
    project_root.mkdir()
    bot_root = tmp_path / "bot"
    bot_root.mkdir()
    monkeypatch.chdir(bot_root)

    relative_runtime = Path("tmux_sessions") / "cc-test" / "mcp.runtime.json"

    returned = ensure_bot_runtime_mcp_config(
        base_mcp_config=None,
        channel_key=(-100, 8),
        runtime_path=relative_runtime,
        project_root=project_root,
    )

    expected = (bot_root / relative_runtime).resolve()
    assert Path(returned) == expected
    assert Path(returned).is_absolute()
    assert expected.is_file()
    payload = json.loads(expected.read_text(encoding="utf-8"))
    assert payload["mcpServers"]["bot"]["env"]["TELEGRAM_CHAT_ID"] == "-100"
    assert payload["mcpServers"]["bot"]["env"]["TELEGRAM_THREAD_ID"] == "8"


class _SubprocessShortCircuitError(Exception):
    """Sentinel exception used by tests to short-circuit subprocess spawn."""


def test_run_cc_stream_passes_topic_env_to_subprocess(tmp_path: Path, monkeypatch) -> None:
    """Per-topic env must be merged on top of os.environ for the spawned CLI.

    Subprocess exec_mode is the default — without this plumbing the spawned
    `claude` ignores the topic's `ANTHROPIC_API_KEY` and falls back to the
    bot's subscription token (the bug this patch fixes).
    """
    import asyncio
    import contextlib

    from telegram_bot.core.services import claude as claude_module
    from telegram_bot.core.services.claude import SessionData

    settings = Settings(
        _env_file=None,
        telegram_bot_token="test-token",
        project_root=str(tmp_path),
        default_cwd=".",
    )
    manager = SessionManager(settings)

    captured_kwargs: dict[str, object] = {}

    async def _fake_create_subprocess_exec(*args, **kwargs):
        captured_kwargs.update(kwargs)
        captured_kwargs["__argv__"] = args
        raise _SubprocessShortCircuitError("short-circuit before stream read")

    monkeypatch.setattr(
        claude_module.asyncio, "create_subprocess_exec", _fake_create_subprocess_exec
    )
    # PATH is the canary for "os.environ was preserved, not replaced".
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    session = SessionData(
        cwd=str(tmp_path),
        mcp_config=str(tmp_path / ".mcp.bot.json"),
        chat_id=1,
        thread_id=42,
        engine="claude",
        extra_env={"ANTHROPIC_API_KEY": "sk-ant-per-topic", "PATH": "/override"},
    )

    async def _on_event(_event):
        return None

    async def _run() -> None:
        with contextlib.suppress(_SubprocessShortCircuitError):
            await manager._run_cc_stream("hi", session, _on_event)

    asyncio.run(_run())

    env = captured_kwargs.get("env")
    assert isinstance(env, dict), captured_kwargs
    # Topic override wins.
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-per-topic"
    assert env["PATH"] == "/override"
    # os.environ entries that the topic didn't override must survive — pick
    # any other env var set in the test process. HOME is set by pytest/uv.
    assert "HOME" in env


def test_run_cc_stream_omits_env_when_no_topic_override(tmp_path: Path, monkeypatch) -> None:
    """Without per-topic env, subprocess inherits parent env (env=None)."""
    import asyncio
    import contextlib

    from telegram_bot.core.services import claude as claude_module
    from telegram_bot.core.services.claude import SessionData

    settings = Settings(
        _env_file=None,
        telegram_bot_token="test-token",
        project_root=str(tmp_path),
        default_cwd=".",
    )
    manager = SessionManager(settings)

    captured_kwargs: dict[str, object] = {}

    async def _fake_create_subprocess_exec(*args, **kwargs):
        captured_kwargs.update(kwargs)
        raise _SubprocessShortCircuitError("short-circuit")

    monkeypatch.setattr(
        claude_module.asyncio, "create_subprocess_exec", _fake_create_subprocess_exec
    )

    session = SessionData(
        cwd=str(tmp_path),
        mcp_config=str(tmp_path / ".mcp.bot.json"),
        chat_id=1,
        thread_id=43,
        engine="claude",
        extra_env=None,
    )

    async def _on_event(_event):
        return None

    async def _run() -> None:
        with contextlib.suppress(_SubprocessShortCircuitError):
            await manager._run_cc_stream("hi", session, _on_event)

    asyncio.run(_run())

    assert captured_kwargs.get("env") is None


def _resume_modal_env_pairs(cmd: list[str]) -> dict[str, str]:
    """Extract `KEY=VAL` env-prefix pairs that precede `claude` in a startup argv."""
    claude_idx = cmd.index("claude")
    return dict(part.split("=", 1) for part in cmd[1:claude_idx])


def test_tmux_startup_args_suppress_resume_modal(tmp_path: Path) -> None:
    """Both new-session and resume argv must wrap `claude` with the env prefix
    that disables CC's interactive 'Resume from summary' modal — otherwise the
    bot deadlocks on a modal it cannot dismiss via send-keys."""
    settings = Settings(
        _env_file=None,
        telegram_bot_token="test-token",
        project_root=str(tmp_path),
        default_cwd=".",
    )
    manager = SessionManager(settings)

    resume_cmd = manager.build_tmux_startup_args(resume_session_id="abc-123")
    new_cmd = manager.build_tmux_startup_args(session_id_new="def-456")

    for cmd in (resume_cmd, new_cmd):
        assert cmd[0] == "env"
        assert cmd.index("env") < cmd.index("claude")
        pairs = _resume_modal_env_pairs(cmd)
        assert pairs["CLAUDE_CODE_RESUME_THRESHOLD_MINUTES"].isdigit()
        assert pairs["CLAUDE_CODE_RESUME_TOKEN_THRESHOLD"].isdigit()
        # effectively-infinite, not the 70-min / 100k defaults
        assert int(pairs["CLAUDE_CODE_RESUME_THRESHOLD_MINUTES"]) > 70
        assert int(pairs["CLAUDE_CODE_RESUME_TOKEN_THRESHOLD"]) > 100_000

    assert "--resume" in resume_cmd
    assert "--session-id" in new_cmd


def test_build_resume_startup_cmd_accepts_channel_key(tmp_path: Path) -> None:
    """Regression: the resurrect path in restore_all must call
    build_resume_startup_cmd with channel_key=, not the removed thread_id=."""
    from telegram_bot.core.services.tmux_recovery import build_resume_startup_cmd

    settings = Settings(
        _env_file=None,
        telegram_bot_token="test-token",
        project_root=str(tmp_path),
        default_cwd=".",
    )
    manager = SessionManager(settings)

    cmd = build_resume_startup_cmd(
        "claude",
        cwd=str(tmp_path),
        session_id="abc-123",
        mode="free",
        mcp_config="",
        model=None,
        session_manager=manager,
        channel_key=(1, 42),
    )

    assert cmd[0] == "env"
    assert "--resume" in cmd
