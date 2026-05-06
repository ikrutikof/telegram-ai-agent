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


def test_public_prompt_modes_are_available() -> None:
    prompts_dir = Path("src/telegram_bot/prompts")
    assert {path.name for path in prompts_dir.glob("*.md")} == {
        "default.md",
        "task-manager.md",
    }
    for mode in ("free", "task"):
        assert cc_modes._get_mode_prompt(mode)
    assert cc_modes._get_mode_prompt("task") == (prompts_dir / "task-manager.md").read_text()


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

    ok = asyncio.run(config.update_permission_mode(7, "acceptEdits"))
    assert ok is True

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    assert raw["topics"]["7"]["permission_mode"] == "acceptEdits"
    assert config.get_topic(7).permission_mode == "acceptEdits"


def test_update_permission_mode_rejects_invalid(tmp_path: Path) -> None:
    import asyncio

    config_path = tmp_path / "topic_config.json"
    config_path.write_text(json.dumps({"topics": {}}), encoding="utf-8")
    config = TopicConfig(str(config_path), ".")

    ok = asyncio.run(config.update_permission_mode(7, "garbage"))  # type: ignore[arg-type]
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
