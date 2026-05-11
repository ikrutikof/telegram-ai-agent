"""Claude Code modes and their system prompts / tool whitelists.

Extracted from `claude.py`. The public core ships generic tools only;
assistant-specific MCP tools are attached at runtime via
`SessionManager.extend_mode_tools`.

Prompts live in `src/telegram_bot/prompts/<mode>.md` and are re-read
per-call with an mtime cache, so a prompt change lands without a bot
restart.

A private directory can be layered on top via the ``BOT_PRIVATE_PROMPTS_DIR``
environment variable. Files with the same name override their public
counterparts and additional `<mode>.md` files extend the available mode set.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

_PROMPTS_DIR = Path(__file__).resolve().parent.parent.parent / "prompts"


def _resolve_private_prompts_dir() -> Path | None:
    raw = os.environ.get("BOT_PRIVATE_PROMPTS_DIR")
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_dir() else None


_PRIVATE_PROMPTS_DIR = _resolve_private_prompts_dir()


def _prompt_dirs() -> tuple[Path, ...]:
    """Return prompt dirs in lookup order: private overlay first, then public."""
    if _PRIVATE_PROMPTS_DIR is not None:
        return (_PRIVATE_PROMPTS_DIR, _PROMPTS_DIR)
    return (_PROMPTS_DIR,)


_MODE_PROMPT_FALLBACKS: dict[str, tuple[str, ...]] = {
    "task": ("task.md", "task-manager.md", "default.md"),
    "knowledge": ("knowledge.md", "default.md"),
    "free": ("free.md", "default.md"),
    "project": ("project.md", "default.md"),
    "blog": ("blog.md", "default.md"),
}


def _read_prompt_with_fallback(mode: str) -> str:
    """Read the mode prompt, falling back to public generic prompt names.

    Private overlay dir is searched first for each candidate filename.
    """
    for filename in _MODE_PROMPT_FALLBACKS[mode]:
        for base in _prompt_dirs():
            try:
                return (base / filename).read_text()
            except FileNotFoundError:
                continue
    return ""


# Preload prompts once at import so the first `_get_mode_prompt` call is
# cheap. Public builds may ship only default.md and task-manager.md.
TASK_MODE_PROMPT = _read_prompt_with_fallback("task")
KNOWLEDGE_MODE_PROMPT = _read_prompt_with_fallback("knowledge")
FREE_MODE_PROMPT = _read_prompt_with_fallback("free")
PROJECT_MODE_PROMPT = _read_prompt_with_fallback("project")
BLOG_MODE_PROMPT = _read_prompt_with_fallback("blog")

Mode = Literal["task", "knowledge", "free", "project", "blog"]

# Default mode used when no per-topic mode is configured (auto-registered topics).
DEFAULT_MODE: Mode = "free"

# --- Allowed tools per mode ---
#
# Core keeps only generic tools. Assistant-specific MCP tools are attached
# by the private entry point via SessionManager.extend_mode_tools.

_BOT_MCP_TOOLS = "mcp__bot__send_message,mcp__bot__send_image,mcp__bot__send_document"

TASK_MODE_TOOLS = f"Skill,{_BOT_MCP_TOOLS},Read,Grep,Glob,Bash,Agent"
KNOWLEDGE_MODE_TOOLS = f"Skill,{_BOT_MCP_TOOLS},Read,Write,Edit,Grep,Glob,Bash,Agent"
FREE_MODE_TOOLS = f"Skill,{_BOT_MCP_TOOLS},Read,Write,Edit,Grep,Glob,Bash,Agent"
PROJECT_MODE_TOOLS = f"{_BOT_MCP_TOOLS},Read,Write,Edit,Grep,Glob,Bash,Agent,Skill"
BLOG_MODE_TOOLS = f"Skill,{_BOT_MCP_TOOLS},Read,Write,Edit,Grep,Glob,Bash,Agent"

_MODE_TOOLS: dict[str, str] = {
    "task": TASK_MODE_TOOLS,
    "knowledge": KNOWLEDGE_MODE_TOOLS,
    "free": FREE_MODE_TOOLS,
    "project": PROJECT_MODE_TOOLS,
    "blog": BLOG_MODE_TOOLS,
    "dispatcher": FREE_MODE_TOOLS,
    "backend": FREE_MODE_TOOLS,
    "frontend": FREE_MODE_TOOLS,
    "biggeek-hub": FREE_MODE_TOOLS,
    "macov-net": FREE_MODE_TOOLS,
}

# prompts/ content is looked up per call with an mtime-cached scan, so a new
# prompts/<mode>.md dropped at runtime is picked up without a bot restart.
# Cache key is a tuple of mtimes across all active dirs (public + optional
# private overlay) so adding a file in either dir invalidates the cache.
_mode_prompts_cache: tuple[tuple[int, ...], dict[str, str]] = ((), {})


def _scan_prompts() -> dict[str, str]:
    """Merge prompts from public + private dirs. Private wins on collisions."""
    merged: dict[str, str] = {}
    for base in reversed(_prompt_dirs()):
        for p in base.glob("*.md"):
            merged[p.stem] = p.read_text()
    return merged


def _get_mode_prompt(mode: Mode) -> str:
    """Return the system prompt for a mode; fall back to 'free' if missing."""
    global _mode_prompts_cache
    mtimes: list[int] = []
    for base in _prompt_dirs():
        try:
            mtimes.append(base.stat().st_mtime_ns)
        except OSError:
            mtimes.append(-1)
    key = tuple(mtimes)
    if key != _mode_prompts_cache[0]:
        _mode_prompts_cache = (key, _scan_prompts())
    prompts = _mode_prompts_cache[1]
    if mode in prompts:
        return prompts[mode]
    if mode == "task" and "task-manager" in prompts:
        return prompts["task-manager"]
    return prompts.get("free", prompts.get("default", ""))
