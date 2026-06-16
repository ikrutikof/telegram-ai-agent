"""One-shot: inject fake utilization into a topic's pin and edit it via Bot API.

Usage:
    uv run python scripts/preview_pin_format.py <chat_id> <thread_id> <util_5h> [util_7d]

util values are 0..1 floats. Example:
    uv run python scripts/preview_pin_format.py -1003903468771 491 0.18 0.47
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from telegram_bot.core.services.usage_tracker import (  # noqa: E402
    UsageTracker,
    _RateLimit,
)


def _read_token() -> str:
    env = ROOT / ".env"
    for line in env.read_text().splitlines():
        if line.startswith("TELEGRAM_BOT_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("TELEGRAM_BOT_TOKEN not found in .env")


def _read_pin_state(chat_id: int, thread_id: int) -> int:
    state_path = ROOT / "pinned_status.json"
    raw = json.loads(state_path.read_text())
    key = f"{chat_id}:{thread_id}"
    rec = raw.get(key)
    if not rec:
        raise SystemExit(f"no pinned_status.json entry for {key}")
    return int(rec["message_id"])


async def main() -> None:
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(2)

    chat_id = int(sys.argv[1])
    thread_id = int(sys.argv[2])
    util_5h = float(sys.argv[3])
    util_7d = float(sys.argv[4]) if len(sys.argv) > 4 else None

    message_id = _read_pin_state(chat_id, thread_id)
    token = _read_token()

    tracker = UsageTracker()
    state = tracker.get((chat_id, thread_id))
    state.context_used = 263_000
    state.context_total = 1_000_000
    state.context_pct = 0.263
    state.session_input = 6
    state.session_output = 292
    state.session_cache_read = 262_000
    state.session_cost_usd = 0.144
    state.model = "claude-opus-4-7[1m]"
    now = time.time()
    state.five_hour = _RateLimit(
        status="warning" if util_5h >= 0.8 else "allowed",
        resets_at=int(now + 5400),
        utilization=util_5h,
        last_seen_ts=time.monotonic(),
    )
    if util_7d is not None:
        state.weekly = _RateLimit(
            status="warning" if util_7d >= 0.8 else "allowed",
            resets_at=int(now + 4 * 86400 + 8 * 3600),
            utilization=util_7d,
            last_seen_ts=time.monotonic(),
        )

    first, second = tracker.format_pin(
        (chat_id, thread_id), engine="claude", exec_mode="subprocess"
    )
    text = f"{first}\n{second}"
    print("preview text:")
    print(text)

    import aiohttp

    url = f"https://api.telegram.org/bot{token}/editMessageText"
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
    async with aiohttp.ClientSession() as s, s.post(url, json=payload) as r:
        body = await r.json()
        print("telegram response:", body.get("ok"), body.get("description", ""))


if __name__ == "__main__":
    asyncio.run(main())
