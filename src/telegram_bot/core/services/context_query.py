"""Out-of-band ``/context`` query helper.

Spawns a one-shot ``claude -p /context`` subprocess against an existing
session id (forked, non-persisted) and returns parsed (used, total)
token counts. Used by the pinned-status pipeline to populate the
context-usage bar with a single source of truth.

Forking + ``--no-session-persistence`` ensures we never write to the
user's transcript and the spawned process exits immediately after
replying with the synthetic ``/context`` markdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re

logger = logging.getLogger(__name__)

# Markdown line we parse: "**Tokens:** 27k / 1m (3%)"
_TOKENS_RE = re.compile(
    r"\*\*Tokens:\*\*\s*"
    r"(?P<used>[\d.]+)\s*(?P<used_unit>[kKmM]?)\s*/\s*"
    r"(?P<total>[\d.]+)\s*(?P<total_unit>[kKmM]?)"
)

_QUERY_TIMEOUT_SEC = 15.0


async def query_context(
    session_id: str,
    cwd: str,
    *,
    binary: str = "claude",
) -> tuple[int, int] | None:
    """Run ``claude -p /context`` on ``session_id`` and return (used, total).

    Returns ``None`` on timeout, missing binary, parse failure, or any
    subprocess error — callers must treat absent context as "unknown"
    rather than zero. Never raises.
    """
    cmd = [
        binary,
        "-p",
        "/context",
        "--resume",
        session_id,
        "--fork-session",
        "--no-session-persistence",
        "--output-format",
        "json",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
        )
    except FileNotFoundError:
        logger.warning("query_context: binary %r not found", binary)
        return None
    except OSError:
        logger.warning("query_context: failed to spawn", exc_info=True)
        return None

    try:
        stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=_QUERY_TIMEOUT_SEC)
    except TimeoutError:
        logger.info("query_context: timed out after %.0fs, killing", _QUERY_TIMEOUT_SEC)
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return None

    if proc.returncode != 0:
        logger.info("query_context: non-zero exit %d", proc.returncode)
        return None

    try:
        payload = json.loads(stdout_bytes.decode(errors="replace"))
    except json.JSONDecodeError:
        logger.info("query_context: non-JSON output")
        return None

    if not isinstance(payload, dict):
        return None
    result_md = payload.get("result")
    if not isinstance(result_md, str):
        return None

    return parse_context_markdown(result_md)


def parse_context_markdown(markdown: str) -> tuple[int, int] | None:
    """Extract (used_tokens, total_tokens) from a ``/context`` markdown result."""
    match = _TOKENS_RE.search(markdown)
    if match is None:
        return None
    used = _parse_token_value(match.group("used"), match.group("used_unit"))
    total = _parse_token_value(match.group("total"), match.group("total_unit"))
    if used is None or total is None or total <= 0:
        return None
    return used, total


def _parse_token_value(raw: str, unit: str) -> int | None:
    """Convert ``("24.5", "k")`` → 24500, ``("1", "m")`` → 1000000."""
    try:
        value = float(raw)
    except ValueError:
        return None
    multiplier = 1
    if unit and unit.lower() == "k":
        multiplier = 1_000
    elif unit and unit.lower() == "m":
        multiplier = 1_000_000
    return round(value * multiplier)
