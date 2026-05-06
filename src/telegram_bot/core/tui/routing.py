"""Slash-command routing: bot-handled vs forwarded to tmux TUI.

Commands listed in `BOT_RESERVED_COMMANDS` are handled server-side and NOT
forwarded to the Claude CLI pane. Everything else (e.g. `/compact`, `/mcp`)
goes to the TUI.

`/model` is bot-reserved: the bot persists the model override in
`topic_config.json` and resets the active session, which works uniformly in
both subprocess and tmux exec modes. The Claude CLI's own `/model` picker
inside tmux is therefore intentionally inaccessible — the bot owns the
model selection.

Note: `/stop` was removed per Decision 12 — use `/cancel` or the in-bot
Stop button instead. `/tail` is handled by tail.py's aiogram Command handler
before the text catch-all; it is intentionally not in BOT_RESERVED_COMMANDS.
"""

from __future__ import annotations

from typing import Literal

BOT_RESERVED_COMMANDS = frozenset(
    {
        "/start",
        "/new",
        "/clear",
        "/mode",
        "/engine",
        "/model",
        "/resume",
        "/kill",
        "/cancel",
        "/stream",
        "/language",
        "/day",
        "/tui",
    }
)


def route_slash_command(text: str) -> Literal["bot", "tui"]:
    """Return "bot" if the text's first token is bot-reserved, else "tui".

    Only the FIRST whitespace-separated token is examined so e.g.
    "/modes" (unknown) still falls through to TUI without matching "/mode".
    """
    first = text.split(maxsplit=1)[0] if text else ""
    return "bot" if first in BOT_RESERVED_COMMANDS else "tui"
