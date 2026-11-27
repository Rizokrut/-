from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.types import TelegramObject

import database as db
import journal

logger = logging.getLogger(__name__)


class RetryMiddleware(BaseMiddleware):
    """Repeat an update handler when Telegram asks to wait or the network blips."""

    def __init__(self, attempts: int = 3) -> None:
        self.attempts = attempts

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        for attempt in range(self.attempts):
            try:
                return await handler(event, data)
            except TelegramRetryAfter as exc:
                if attempt >= self.attempts - 1:
                    raise
                logger.warning("Telegram retry_after=%s", exc.retry_after)
                await asyncio.sleep(exc.retry_after + 0.5)
            except TelegramNetworkError:
                if attempt >= self.attempts - 1:
                    raise
                await asyncio.sleep(1.5 * (attempt + 1))
        return None


class ErrorLogMiddleware(BaseMiddleware):
    """Write unhandled update errors to the journal and to the log group."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        try:
            return await handler(event, data)
        except Exception as exc:
            logger.exception("update handler failed")
            actor_id = getattr(getattr(event, "from_user", None), "id", None)
            try:
                await db.log_event(
                    "error",
                    severity="error",
                    actor_id=actor_id,
                    data={"error": repr(exc)[:2000]},
                )
                bot = data.get("bot")
                if bot is not None:
                    await journal.mirror_error(
                        bot,
                        f"{type(exc).__name__}: {exc}",
                    )
            except Exception:
                logger.exception("could not write error event")
            raise
