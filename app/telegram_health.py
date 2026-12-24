"""Track actual Telegram polling, not just the HTTP server's availability."""
from __future__ import annotations

import time
from datetime import datetime, timezone

from aiogram.methods import GetMe, GetUpdates


class TelegramHealth:
    def __init__(self, *, stale_after: float = 100.0) -> None:
        self.stale_after = stale_after
        self.last_success: float | None = None
        self.last_success_at: str | None = None
        self.last_error: str | None = None

    async def __call__(self, make_request, bot, method):
        if not isinstance(method, (GetMe, GetUpdates)):
            return await make_request(bot, method)
        try:
            result = await make_request(bot, method)
        except Exception as exc:
            # Exception messages may contain a URL with the bot token.
            self.last_error = type(exc).__name__
            raise
        self.last_error = None
        if isinstance(method, GetUpdates):
            self.last_success = time.monotonic()
            self.last_success_at = datetime.now(timezone.utc).isoformat()
        return result

    def snapshot(self) -> dict:
        if self.last_error:
            status = "error"
        elif self.last_success is None:
            status = "starting"
        elif time.monotonic() - self.last_success > self.stale_after:
            status = "stale"
        else:
            status = "ok"
        return {
            "status": status,
            "last_success_at": self.last_success_at,
            "last_error": self.last_error,
        }
