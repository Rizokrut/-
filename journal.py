from __future__ import annotations

import asyncio
import html
import logging
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup

import database as db
from config import CHANNEL_ID, LOG_CHAT_ID

logger = logging.getLogger(__name__)

EVENT_LABELS = {
    "bot_start": "🚀 запуск",
    "user_start": "👋 /start",
    "sub_blocked": "🔒 нет подписки",
    "post_published": "📝 пост",
    "post_rejected": "🚫 отклонён",
    "post_deleted": "🗑 удалён",
    "media_pending": "🛡 медиа на проверке",
    "media_approved": "✅ медиа одобрено",
    "media_rejected": "❌ медиа отклонено",
    "report": "🚩 жалоба",
    "report_click": "🚩 клик по жалобе",
    "report_rate_limited": "⏳ лимит жалоб",
    "report_resolved": "✅ жалоба закрыта",
    "nick_set": "🎭 ник",
    "mute": "🔇 мут",
    "unmute": "🔊 размут",
    "admin_add": "➕ админ",
    "admin_remove": "➖ админ",
    "broadcast_start": "📢 рассылка",
    "broadcast_done": "📢 рассылка завершена",
    "export_db": "💾 экспорт БД",
    "import_db": "📥 импорт БД",
    "error": "⚠️ ошибка",
    "permissions_missing": "🔑 нет прав",
    "daily_digest": "📊 дайджест",
}


def internal_channel_id() -> str:
    raw = str(CHANNEL_ID or "").strip()
    digits = raw.lstrip("-")
    if digits.startswith("100") and len(digits) > 10:
        return digits[3:]
    return digits


def post_url(channel_msg_id: int | None) -> str:
    if not channel_msg_id:
        return ""
    return f"https://t.me/c/{internal_channel_id()}/{int(channel_msg_id)}"


def post_link(channel_msg_id: int | None, label: str | None = None) -> str:
    url = post_url(channel_msg_id)
    if not url:
        return ""
    return f'<a href="{url}">{html.escape(label or f"#{channel_msg_id}")}</a>'


def user_link(
    user_id: int | None,
    name: str | None = None,
    username: str | None = None,
) -> str:
    if not user_id:
        return "—"
    label = html.escape(name or str(user_id))
    if username:
        return (
            f'<a href="https://t.me/{html.escape(username.lstrip("@"))}">{label}</a>'
            f' · <a href="tg://user?id={int(user_id)}">{int(user_id)}</a>'
        )
    return f'<a href="tg://user?id={int(user_id)}">{label} · {int(user_id)}</a>'


def user_name(user: dict[str, Any] | None) -> str:
    if not user:
        return "—"
    full = " ".join(
        part for part in (user.get("first_name"), user.get("last_name")) if part
    ).strip()
    return full or (user.get("username") or str(user.get("telegram_id") or "—"))


async def safe_call(coro, *, attempts: int = 3):
    """Retry a Telegram API call on 429 / temporary network errors."""
    for attempt in range(attempts):
        try:
            return await coro()
        except TelegramRetryAfter as exc:
            if attempt >= attempts - 1:
                raise
            await asyncio.sleep(exc.retry_after + 0.5)
        except TelegramNetworkError:
            if attempt >= attempts - 1:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))
    return None


async def notify_admins(
    bot: Bot,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    disable_notification: bool = False,
) -> None:
    seen: set[int] = set()
    for admin_id in await db.list_admins():
        if admin_id in seen:
            continue
        seen.add(admin_id)
        try:
            await safe_call(
                lambda: bot.send_message(
                    admin_id,
                    text,
                    reply_markup=reply_markup,
                    disable_notification=disable_notification,
                    disable_web_page_preview=True,
                )
            )
        except Exception:
            logger.exception("notify admin %s", admin_id)


async def send_log(
    bot: Bot,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if not LOG_CHAT_ID:
        return
    try:
        await safe_call(
            lambda: bot.send_message(
                LOG_CHAT_ID,
                text,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        )
    except Exception:
        logger.exception("send log to %s", LOG_CHAT_ID)


def post_preview(post: dict[str, Any], limit: int = 350) -> str:
    body = (post.get("text") or post.get("caption") or "").strip()
    if len(body) > limit:
        body = body[: limit - 1].rstrip() + "…"
    if not body:
        body = f"[{html.escape(str(post.get('kind') or 'медиа'))}]"
    return html.escape(body)


async def mirror_post(bot: Bot, post: dict[str, Any]) -> None:
    author = user_link(
        post.get("user_id"),
        post.get("first_name") or post.get("username") or str(post.get("user_id")),
        post.get("username"),
    )
    nick = html.escape(post.get("nick") or "")
    text = (
        f"📝 <b>Пост {post_link(post.get('channel_msg_id'), '#' + str(post.get('post_no') or post.get('channel_msg_id')))}</b>\n"
        f"Автор: {author}"
        + (f" · ник <b>{nick}</b>" if nick else "")
        + f"\n{post_preview(post)}"
    )
    await send_log(bot, text)


async def mirror_report(
    bot: Bot,
    post: dict[str, Any],
    reporter_id: int,
    report_id: int,
    reason: str = "",
    count: int | None = None,
) -> None:
    author = user_link(
        post.get("user_id"),
        post.get("first_name") or post.get("username") or str(post.get("user_id")),
        post.get("username"),
    )
    reporter = await db.get_user(reporter_id)
    reporter_link = user_link(
        reporter_id,
        user_name(reporter) if reporter else str(reporter_id),
        (reporter or {}).get("username"),
    )
    text = (
        f"🚩 <b>Жалоба #{report_id}</b> на {post_link(post.get('channel_msg_id'), 'пост')}\n"
        f"Автор: {author}\n"
        f"Пожаловался: {reporter_link}\n"
        f"Причина: <b>{html.escape(reason or '—')}</b>\n"
        f"Жалоб на пост: <b>{count or post.get('report_count') or 1}</b>\n"
        f"{post_preview(post)}"
    )
    await send_log(bot, text)


async def mirror_admin(bot: Bot, text: str) -> None:
    await send_log(bot, text)


async def mirror_error(bot: Bot, text: str) -> None:
    await send_log(bot, f"⚠️ <b>Ошибка</b>\n{html.escape(text)[:3500]}")
