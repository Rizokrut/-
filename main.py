import asyncio
import csv
import html
import io
import logging
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import database as db
import journal
import timeutil
from config import (
    ADMIN_ID,
    BOT_TOKEN,
    CHANNEL_ID,
    CHANNEL_URL,
    LOG_CHAT_ID,
)
from middlewares import ErrorLogMiddleware, RetryMiddleware
from storage import SQLiteStorage

TZ = timeutil.TZ
NIGHT_START = 2   # 02:00
NIGHT_END = 7     # 07:00
NIGHT_COOLDOWN_SEC = 30 * 60  # 30 минут в ночном режиме
NICK_MIN = 2
NICK_MAX = 20
NICK_CHANGE_COOLDOWN_SEC = 24 * 3600  # ник раз в сутки

# варианты кулдауна (минуты)
COOLDOWN_OPTIONS = (1, 5, 10, 15, 20)
# варианты ручного мута (минуты); 0 = навсегда (до снятия)
MUTE_OPTIONS = (5, 15, 30, 60, 180, 0)

MAX_TEXT_LEN = 3500
MAX_CAPTION_LEN = 900
MAX_FILE_MB = 50
REPORT_WINDOW_SEC = 600
REPORT_MAX_PER_WINDOW = 3
REPORT_MAX_PER_DAY = 10
REPORT_CLICK_WINDOW_SEC = 600
REPORT_CLICK_MAX = 5
REPORT_SESSION_TTL_SEC = 900
REPORT_REASON_MAX = 300
BLOCKED_EXTENSIONS = {
    ".exe", ".msi", ".msix", ".appx", ".bat", ".cmd", ".com", ".pif",
    ".scr", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".ps1",
    ".psm1", ".jar", ".apk", ".dll", ".sys", ".drv", ".cpl", ".hta",
    ".reg", ".lnk", ".iso", ".img", ".vhd", ".vhdx", ".deb", ".rpm",
    ".dmg", ".pkg", ".torrent",
}
RESERVED_NICKS = {
    "admin", "админ", "administrator", "moderator", "модератор",
    "owner", "владелец", "support", "поддержка", "bot", "бот",
    "spletni", "сплетни", "spletni_gubkinabot", "spltnigubkinabot",
    "gubkin", "гбукин", "гubkin",
}


def is_owner(user_id: int) -> bool:
    return int(user_id) == int(ADMIN_ID)


def channel_chat_id():
    raw = str(CHANNEL_ID or "").strip()
    if raw.startswith("-") and raw[1:].isdigit():
        return int(raw)
    if raw.isdigit():
        return int(raw)
    return raw


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

router = Router()

# тексты кнопок главного меню
GOSSIP_BTN = "Сплетни"
NICK_BTN = "Ник"
GOSSIP_BTN_OLD = "💬 Сплетни"
NICK_BTN_OLD = "🎭 Ник"
GOSSIP_TEXTS = {GOSSIP_BTN, GOSSIP_BTN_OLD}
NICK_TEXTS = {NICK_BTN, NICK_BTN_OLD}

# premium-emoji из набора randomchek_by_emsetbot
GOSSIP_ICON_ID = "5199517559208034314"  # 😍
NICK_ICON_ID = "5197516628434106894"    # 😎

MENU = {
    GOSSIP_BTN,
    "📜 Правила",
    "↩️ Ответить",
    NICK_BTN,
    "👤 Админ",
    GOSSIP_BTN_OLD,
    NICK_BTN_OLD,
}
ADMIN_MENU = {
    "📊 Статистика",
    "🗂 Журнал",
    "🔎 Поиск по логу",
    "⏱ Кулдаун",
    "🌙 Ночной режим",
    "🔇 Снять мут",
    "🚫 Дать мут",
    "📢 Рассылка",
    "👥 Список админов",
    "➕ Добавить админа",
    "➖ Удалить админа",
    "💾 Экспорт БД",
    "📥 Импорт БД",
    "↩️ Назад",
}
ALL_BUTTONS = MENU | ADMIN_MENU
ADMIN_TG = "https://t.me/gubkinhelp"

# ссылки / кликабельное
LINK_RE = re.compile(
    r"("
    r"https?://|"
    r"www\.|"
    r"t\.me/|"
    r"telegram\.me/|"
    r"tg://|"
    r"@[\w\d_]{4,}|"
    r"(?:[\w-]+\.)+(?:com|ru|net|org|io|me|xyz|info|pro|tv|cc|app|dev|site|online|link|click|top|live|shop|store|blog|page|tech|cloud|ai|uz|kz|by|ua|su)"
    r")",
    re.IGNORECASE,
)
TG_POST_RE = re.compile(
    r"(https?://)?(t\.me|telegram\.me)/(c/\d+/|(?P<user>[A-Za-z0-9_]+)/)(?P<mid>\d+)",
    re.IGNORECASE,
)
# ник: буквы (лат/кир), цифры, _ - пробел; без ссылок
# только буквы и цифры (лат/кир), без пробелов, _ и -
NICK_RE = re.compile(r"^[^\W_]{2,20}$", re.UNICODE)

_counter = {"n": 0}


class Flow(StatesGroup):
    reply_wait_fwd = State()
    reply_wait_text = State()
    admin_unmute = State()
    admin_mute_pick = State()
    admin_mute_duration = State()
    admin_add = State()
    admin_remove = State()
    admin_import_db = State()
    admin_import_confirm = State()
    admin_broadcast = State()
    admin_log_search = State()
    admin_log_date = State()
    report_reason = State()
    set_nick = State()


# ─── клавиатуры ───────────────────────────────────────────────────────────────

def menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text=GOSSIP_BTN,
                    style="primary",
                    icon_custom_emoji_id=GOSSIP_ICON_ID,
                ),
                KeyboardButton(
                    text=NICK_BTN,
                    style="primary",
                    icon_custom_emoji_id=NICK_ICON_ID,
                ),
            ],
            [KeyboardButton(text="📜 Правила"), KeyboardButton(text="↩️ Ответить")],
            [KeyboardButton(text="👤 Админ")],
        ],
        resize_keyboard=True,
    )


def admin_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📊 Статистика"), KeyboardButton(text="🗂 Журнал")],
            [KeyboardButton(text="🔎 Поиск по логу"), KeyboardButton(text="⏱ Кулдаун")],
            [KeyboardButton(text="🌙 Ночной режим"), KeyboardButton(text="📢 Рассылка")],
            [KeyboardButton(text="🚫 Дать мут"), KeyboardButton(text="🔇 Снять мут")],
            [KeyboardButton(text="👥 Список админов")],
            [KeyboardButton(text="➕ Добавить админа"), KeyboardButton(text="➖ Удалить админа")],
            [KeyboardButton(text="💾 Экспорт БД"), KeyboardButton(text="📥 Импорт БД")],
            [KeyboardButton(text="↩️ Назад")],
        ],
        resize_keyboard=True,
    )


def sub_kb() -> InlineKeyboardMarkup:
    rows = []
    if CHANNEL_URL:
        rows.append([InlineKeyboardButton(text="Подписаться", url=CHANNEL_URL)])
    rows.append(
        [InlineKeyboardButton(text="Проверить подписку", callback_data="chk")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _dispatch_menu(message: Message, state: FSMContext) -> None:
    """Повторно обработать кнопку меню после выхода из FSM-состояния."""
    text = message.text or ""
    mapping = {
        GOSSIP_BTN: gossip_hint,
        GOSSIP_BTN_OLD: gossip_hint,
        "📜 Правила": rules,
        "↩️ Ответить": reply_start,
        NICK_BTN: nick_start,
        NICK_BTN_OLD: nick_start,
        "👤 Админ": admin_link,
        "📊 Статистика": admin_stats,
        "🗂 Журнал": admin_journal,
        "🔎 Поиск по логу": admin_log_search_start,
        "⏱ Кулдаун": admin_cooldown,
        "🌙 Ночной режим": admin_night,
        "🔇 Снять мут": admin_unmute_start,
        "🚫 Дать мут": admin_mute_start,
        "📢 Рассылка": admin_broadcast_start,
        "👥 Список админов": admin_list,
        "➕ Добавить админа": admin_add_start,
        "➖ Удалить админа": admin_remove_start,
        "💾 Экспорт БД": export_db,
        "📥 Импорт БД": import_db_start,
        "↩️ Назад": admin_back,
    }
    handler = mapping.get(text)
    if handler:
        await handler(message, state)


def cooldown_kb(current: int) -> InlineKeyboardMarkup:
    rows = []
    row = []
    for m in COOLDOWN_OPTIONS:
        mark = " ✅" if m == current else ""
        row.append(
            InlineKeyboardButton(
                text=f"{m} мин{mark}",
                callback_data=f"cd:{m}",
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def night_kb(enabled: bool) -> InlineKeyboardMarkup:
    label = "Выключить 🌙" if enabled else "Включить 🌙"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data="night:toggle")]
        ]
    )


def mute_offer_kb(uid: int) -> InlineKeyboardMarkup:
    """Одна кнопка — чтобы случайно не выдать мут."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⛔️ Закрыть рот",
                    callback_data=f"mutemenu:{uid}",
                )
            ]
        ]
    )


def mute_duration_kb(uid: int) -> InlineKeyboardMarkup:
    rows = []
    row = []
    labels = {
        5: "5 мин",
        15: "15 мин",
        30: "30 мин",
        60: "1 ч",
        180: "3 ч",
        0: "∞ навсегда",
    }
    for m in MUTE_OPTIONS:
        row.append(
            InlineKeyboardButton(
                text=labels.get(m, f"{m} мин"),
                callback_data=f"mute:{uid}:{m}",
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton(
                text="Отмена",
                callback_data=f"mute:cancel:{uid}",
                style="danger",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ─── форматирование / фильтры ─────────────────────────────────────────────────

def format_post(text: str, number: int | str, nick: str | None = None) -> str:
    body = html.escape((text or "").strip())
    if nick:
        sign = f"<b>(c) {html.escape(nick)}</b>"
    else:
        sign = f"<b>№{number}</b>"
    if body:
        return f"{body}\n{sign}"
    return sign


def split_post_link(text: str) -> tuple[int | None, str]:
    raw = (text or "").strip()
    if not raw:
        return None, ""
    match = TG_POST_RE.search(raw)
    if not match:
        return None, raw
    mid = int(match.group("mid"))
    rest = (raw[: match.start()] + raw[match.end() :]).strip()
    return mid, rest


def has_forbidden_links(text: str, allow_post_link: bool = False) -> bool:
    """Проверяет кликабельное/ссылки. allow_post_link — одна ссылка на пост канала ок."""
    if not text:
        return False
    cleaned = text
    if allow_post_link:
        cleaned = TG_POST_RE.sub("", cleaned)
    return bool(LINK_RE.search(cleaned))


# entity-типы, которые делают текст кликабельным
_FORBIDDEN_ENTITIES = {
    "url",
    "text_link",
    "mention",
    "text_mention",
    "email",
    "phone_number",
}


def message_has_forbidden_entities(message: Message, allow_post_link: bool = False) -> bool:
    """Блокирует кликабельные entities Telegram (даже без сырого URL в тексте)."""
    entities = list(message.entities or []) + list(message.caption_entities or [])
    if not entities:
        return False
    text = message.text or message.caption or ""
    for ent in entities:
        et = getattr(ent, "type", None)
        et_s = et.value if hasattr(et, "value") else str(et)
        if et_s not in _FORBIDDEN_ENTITIES:
            continue
        if allow_post_link and et_s in ("url", "text_link"):
            try:
                chunk = text[ent.offset : ent.offset + ent.length]
            except Exception:
                chunk = ""
            url = getattr(ent, "url", None) or chunk
            if TG_POST_RE.search(str(url or "")):
                continue  # разрешённая ссылка на пост канала
        return True
    return False


def validate_nick(raw: str) -> str | None:
    """Вернёт очищенный ник или None если невалидный."""
    nick = (raw or "").strip()
    if len(nick) < NICK_MIN or len(nick) > NICK_MAX:
        return None
    if not NICK_RE.match(nick):
        return None
    if has_forbidden_links(nick):
        return None
    if nick.casefold() in RESERVED_NICKS:
        return None
    return nick


def nick_delete_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑 Удалить ник",
                    callback_data="nick:del",
                    style="danger",
                )
            ]
        ]
    )


def _nick_age_sec(user: dict | None) -> float | None:
    """Секунд с последней смены ника (на другой), или None."""
    if not user or not user.get("nick_changed_at"):
        return None
    try:
        changed = datetime.fromisoformat(
            str(user["nick_changed_at"]).replace(" ", "T")
        )
        return time.time() - changed.replace(tzinfo=None).timestamp()
    except Exception:
        logger.exception("nick age parse")
        return None


def is_night_hours() -> bool:
    now = datetime.now(TZ)
    return NIGHT_START <= now.hour < NIGHT_END


def fmt_left(seconds: float) -> str:
    sec = max(0, int(seconds))
    mins, s = divmod(sec, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours} ч {mins} мин"
    if mins:
        return f"{mins} мин {s} сек"
    return f"{s} сек"


# ─── счётчик постов ───────────────────────────────────────────────────────────

MARKER = re.compile(r"·n:(\d+)·")


async def _clean_old_counter_marker(bot: Bot) -> None:
    if await db.get_setting("counter_marker_cleaned", "") == "1":
        return
    try:
        chat = await bot.get_chat(channel_chat_id())
        desc = getattr(chat, "description", None) or ""
        if MARKER.search(desc):
            cleaned = MARKER.sub("", desc).strip()
            await bot.set_chat_description(channel_chat_id(), cleaned)
        await db.set_setting("counter_marker_cleaned", "1")
    except Exception:
        logger.exception("remove old counter marker")


async def load_counter(bot: Bot) -> None:
    """Load the post number from SQLite; migrate it from the old channel marker once."""
    saved = await db.get_setting("post_counter", "")
    if saved != "":
        _counter["n"] = int(saved)
        await _clean_old_counter_marker(bot)
        return
    try:
        chat = await bot.get_chat(channel_chat_id())
        desc = getattr(chat, "description", None) or ""
        match = MARKER.search(desc)
        number = int(match.group(1)) if match else 0
        await db.set_post_counter(number)
        _counter["n"] = number
        await _clean_old_counter_marker(bot)
    except Exception:
        logger.exception("load_counter")
        _counter["n"] = 0


async def next_number(bot: Bot) -> int:
    n = await db.next_post_number()
    _counter["n"] = n
    return n


# ─── доступ / антифлуд ────────────────────────────────────────────────────────

async def is_member(bot: Bot, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(channel_chat_id(), user_id)
        if member.status in ("member", "administrator", "creator"):
            return True
        if member.status == "restricted":
            return bool(getattr(member, "is_member", False))
        return False
    except Exception:
        logger.exception("get_chat_member")
        return False


async def flood_ok(message: Message) -> bool:
    """Кулдаун + ночной режим + ручной мут. Админы без ограничений."""
    uid = message.from_user.id
    try:
        await db.touch_user(
            uid,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            last_name=message.from_user.last_name,
        )
    except Exception:
        logger.exception("touch_user")
    if await db.is_admin(uid):
        return True

    now = time.time()
    rate = await db.get_rate(uid)

    muted = float(rate.get("muted_until") or 0)
    if muted > now:
        left = muted - now
        await message.answer(
            f"🔇 Мут ещё {fmt_left(left)}."
        )
        return False

    last = rate.get("last_sent_at")
    last_f = float(last) if last else 0.0

    # ночной режим (Ташкент 02:00–07:00)
    night_on = await db.get_night_mode()
    if night_on and is_night_hours():
        need = NIGHT_COOLDOWN_SEC
        if last_f and now - last_f < need:
            left = need - (now - last_f)
            await message.answer(
                "🌙 Ночной режим (02:00–07:00, Ташкент).\n"
                f"Куда так быстро, ковбой? Сможешь отправить ещё через: {fmt_left(left)}"
            )
            return False
        await db.set_rate(uid, now, 0, 0)
        return True

    # обычный кулдаун
    cd_min = await db.get_cooldown_min()
    need = max(0, cd_min) * 60
    if need > 0 and last_f and now - last_f < need:
        left = need - (now - last_f)
        await message.answer(
            f"Куда так быстро, ковбой? Сможешь отправить ещё через: {fmt_left(left)}"
        )
        return False

    await db.set_rate(uid, now, 0, 0)
    return True


async def gate(message: Message) -> bool:
    if await db.is_admin(message.from_user.id):
        return True
    if await db.is_blocked(message.from_user.id):
        await message.answer("🚫 Доступ к боту закрыт администратором.")
        return False
    if not await is_member(message.bot, message.from_user.id):
        await db.log_event(
            "sub_blocked",
            actor_id=message.from_user.id,
            chat_id=message.chat.id,
            message_id=message.message_id,
            data={"text": (message.text or message.caption or "")[:300]},
        )
        await message.answer(
            "📢 Сначала подпишись на канал со сплетнями.",
            reply_markup=sub_kb(),
        )
        return False
    return True


def _from_our_channel(message: Message) -> bool:
    cid, mid = _forward_channel_id(message)
    return bool(cid and str(cid) == str(channel_chat_id()) and mid)


def _forward_channel_id(message: Message) -> tuple[str | None, int | None]:
    src = message.forward_from_chat
    mid = message.forward_from_message_id
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        chat = getattr(origin, "chat", None)
        if chat is not None:
            src = chat
        mid = getattr(origin, "message_id", mid)
    cid = str(src.id) if src else None
    return cid, int(mid) if mid else None


# ─── хендлеры: старт / подписка / меню ────────────────────────────────────────

@router.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    try:
        await db.touch_user(
            message.from_user.id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            last_name=message.from_user.last_name,
        )
        await db.log_event(
            "user_start",
            actor_id=message.from_user.id,
            chat_id=message.chat.id,
            data={"username": message.from_user.username},
        )
    except Exception:
        logger.exception("touch_user start")
    if not await gate(message):
        return
    await message.answer(
        "<b>🤫 Отправляй 100% анонимные сообщения.</b>\n\n"
        "Бот автоматически закинет в канал.\n"
        "Ответ на пост: кинь ссылку на сообщение и текст в одном сообщении.\n"
        "Ник: кнопка «Ник» — вместо номера будет (c) твой ник.",
        reply_markup=menu_kb(),
    )


@router.callback_query(F.data == "chk")
async def check_sub(callback: CallbackQuery) -> None:
    if await is_member(callback.bot, callback.from_user.id):
        await callback.message.answer("Подписан, свой. /start", reply_markup=menu_kb())
        await callback.answer()
        return
    await callback.answer("Ещё не подписан", show_alert=True)


@router.message(F.text == "📜 Правила")
async def rules(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "📜 <b>Правила</b>\n"
        "1. Запрещено оскорблять студентов, администрацию и преподавательский состав филиала (по возможности)\n"
        "2. Нельзя флудить/спамить\n"
        "3. Запрещена реклама и любые ссылки / упоминания (@)\n"
        "4. Запрещается обращаться к администрации канала, чтобы узнать автора сообщения\n\n"
        "Нарушение этих правил (в особенности 1 и 2) может привести к пожизненному бану."
    )


@router.message(F.text == "↩️ Ответить")
async def reply_start(message: Message, state: FSMContext) -> None:
    if not await gate(message):
        return
    await state.set_state(Flow.reply_wait_fwd)
    await message.answer(
        "↩️ Перешли пост из канала или пришли ссылку на него.\n"
        "Можно сразу: ссылка + текст ответа."
    )


@router.message(Flow.reply_wait_fwd)
async def reply_got_fwd(message: Message, state: FSMContext) -> None:
    # кнопки меню обрабатывают свои хендлеры — только сбрасываем state
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return
    cid, mid = _forward_channel_id(message)
    if cid and str(cid) == str(channel_chat_id()) and mid:
        await state.update_data(reply_to=mid)
        await state.set_state(Flow.reply_wait_text)
        await message.answer("✍️ Пиши текст ответа.")
        return
    await state.clear()
    await publish_text(message)


@router.message(F.text == "👤 Админ")
async def admin_link(message: Message, state: FSMContext) -> None:
    await state.clear()
    try:
        is_adm = await db.is_admin(message.from_user.id)
    except Exception:
        logger.exception("is_admin")
        is_adm = message.from_user.id == ADMIN_ID

    if is_adm:
        try:
            cd = await db.get_cooldown_min()
            night = await db.get_night_mode()
        except Exception:
            logger.exception("admin settings")
            cd, night = 1, True
        night_s = "вкл" if night else "выкл"
        await message.answer(
            "🛠 <b>Админ-меню</b>\n"
            f"• ⏱ Кулдаун: <b>{cd} мин</b>\n"
            f"• 🌙 Ночной режим: <b>{night_s}</b> (02:00–07:00 Ташкент, раз в 30 мин)\n"
            "• 🗂 Журнал: посты, пользователи, жалобы, действия, ошибки\n"
            "• 🔎 Поиск по логу: текст, @username или ID\n"
            "• 📢 Рассылка всем, кто писал в канал\n"
            "• 🚫 / 🔇 Дать / снять мут\n"
            "• 👥 / ➕ / ➖ Админы (добавляет/удаляет только владелец)\n"
            "• 💾 / 📥 Экспорт и импорт базы (только владелец)\n"
            "• ↩️ Назад",
            reply_markup=admin_kb(),
        )
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Написать @gubkinhelp", url=ADMIN_TG)]
        ]
    )
    await message.answer("Связь с админом:", reply_markup=kb)


@router.message(F.text == "🗂 Журнал")
async def admin_journal_button(message: Message, state: FSMContext) -> None:
    await admin_journal(message, state)


@router.message(F.text == "🔎 Поиск по логу")
async def admin_log_search_button(message: Message, state: FSMContext) -> None:
    await admin_log_search_start(message, state)


# ─── ник ───────────────────────────────────────────────────────────────────────

@router.message(F.text.in_(NICK_TEXTS))
async def nick_start(message: Message, state: FSMContext) -> None:
    if not await gate(message):
        return
    await state.clear()
    current = await db.get_nick(message.from_user.id)
    if current:
        text = (
            f"🎭 <b>Твой ник:</b> <b>(c) {html.escape(current)}</b>\n\n"
            "Можешь поставить новый — он заменит текущий.\n\n"
            "<b>Правила</b>\n"
            f"• {NICK_MIN}–{NICK_MAX} символов\n"
            "• только буквы и цифры\n"
            "• без пробелов, эмодзи и ссылок\n\n"
            "Сменить на другой можно раз в 24 часа.\n"
            "Если удалить ник, этот же можно вернуть без ожидания.\n\n"
            "Отправь новый ник одним сообщением."
        )
        await state.set_state(Flow.set_nick)
        await message.answer(text, reply_markup=nick_delete_kb())
        return

    text = (
        "🎭 <b>Ник</b>\n\n"
        "Ник подписывает твои посты вместо номера:\n"
        "<b>(c) твой_ник</b>\n\n"
        "<b>Как поставить</b>\n"
        f"1. Придумай ник: {NICK_MIN}–{NICK_MAX} символов.\n"
        "2. Можно только буквы и цифры — без пробелов, эмодзи и ссылок.\n"
        "3. Отправь его одним сообщением — бот сразу сохранит.\n\n"
        "Ник увидят все в канале. Поменять его на другой можно раз в 24 часа.\n"
        "Пока ник не задан, под постами будет номер.\n\n"
        "Например: <code>gubkin2026</code>"
    )
    await state.set_state(Flow.set_nick)
    await message.answer(text, reply_markup=menu_kb())


@router.callback_query(F.data == "nick:del")
async def nick_delete_cb(callback: CallbackQuery, state: FSMContext) -> None:
    await db.clear_nick(callback.from_user.id)
    await db.log_event("nick_clear", actor_id=callback.from_user.id)
    await state.clear()
    try:
        await callback.message.edit_text(
            "✅ <b>Ник удалён</b>\n"
            "Под постами снова будет номер.\n"
            "Вернуть этот же ник можно в любой момент, другой — через 24 часа."
        )
    except Exception:
        await callback.message.answer(
            "✅ <b>Ник удалён</b>\n"
            "Под постами снова будет номер.\n"
            "Вернуть этот же ник можно в любой момент, другой — через 24 часа.",
            reply_markup=menu_kb(),
        )
    await callback.answer("Ник удалён")


@router.message(Flow.set_nick, F.text)
async def nick_set(message: Message, state: FSMContext) -> None:
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return

    raw = (message.text or "").strip()
    nick = validate_nick(raw)
    if not nick:
        await message.answer(
            "🚫 <b>Ник не подошёл</b>\n\n"
            f"Нужно {NICK_MIN}–{NICK_MAX} символов: только буквы и цифры, "
            "без пробелов, эмодзи и ссылок.\n"
            "Попробуй ещё раз. Например: <code>gubkin2026</code>"
        )
        return

    user = await db.get_user(message.from_user.id)
    current = ((user or {}).get("nick") or "").strip()
    last = ((user or {}).get("last_nick") or "").strip()
    age = _nick_age_sec(user)

    # уже стоит этот же — ок
    if current and nick == current:
        await state.clear()
        await message.answer(
            f"ℹ️ <b>Этот ник уже стоит</b>\n"
            f"Твой ник: <b>(c) {html.escape(nick)}</b>\n\n"
            "Можешь оставить его или прислать другой.",
            reply_markup=menu_kb(),
        )
        return

    # восстановление того же ника после удаления — без сдвига таймера
    if not current and last and nick == last:
        await db.set_nick(message.from_user.id, nick, bump_changed=False)
        await db.log_event("nick_set", actor_id=message.from_user.id, data={"nick": nick})
        await state.clear()
        await message.answer(
            f"✅ <b>Ник восстановлен</b>\n"
            f"Теперь под постами снова: <b>(c) {html.escape(nick)}</b>",
            reply_markup=menu_kb(),
        )
        return

    # смена на другой (или первый раз после другого) — кулдаун
    if last and nick != last and age is not None and age < NICK_CHANGE_COOLDOWN_SEC:
        left = NICK_CHANGE_COOLDOWN_SEC - age
        await message.answer(
            f"⏳ <b>Пока нельзя поставить другой ник</b>\n\n"
            f"Следующая смена будет через <b>{fmt_left(left)}</b>.\n"
            + (
                f"До этого можно вернуть только прежний: "
                f"<b>(c) {html.escape(last)}</b>."
                if last
                else ""
            )
        )
        return

    await db.set_nick(message.from_user.id, nick, bump_changed=True)
    await db.log_event("nick_set", actor_id=message.from_user.id, data={"nick": nick})
    await state.clear()
    await message.answer(
        f"✅ <b>Ник сохранён</b>\n"
        f"Теперь под твоими постами будет: <b>(c) {html.escape(nick)}</b>",
        reply_markup=menu_kb(),
    )


# ─── админ: статистика / кулдаун / ночь ───────────────────────────────────────

@router.message(F.text == "📊 Статистика")
async def admin_stats(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    await state.clear()
    start, end, _ = timeutil.day_bounds()
    stats = await db.get_stats(start, end)
    cd = await db.get_cooldown_min()
    night = await db.get_night_mode()
    night_s = "вкл" if night else "выкл"
    night_now = "да 🌙" if (night and is_night_hours()) else "нет"
    size_mb = stats["db_size"] / 1024 / 1024
    report_kb_rows = [
        [
            InlineKeyboardButton(text="🗂 Открыть журнал", callback_data="j:menu"),
            InlineKeyboardButton(text="📤 CSV за день", callback_data="j:csv:today"),
        ],
        [InlineKeyboardButton(text="💾 Бэкап БД", callback_data="j:bak")],
    ]
    await message.answer(
        f"📊 <b>Статистика</b>\n"
        f"Постов всего: <b>{stats['posts_total']}</b> · сегодня: <b>{stats['posts_period']}</b>\n"
        f"Удалено сегодня: <b>{stats['posts_deleted']}</b>\n"
        f"Пользователей: <b>{stats['users_total']}</b> · новых: <b>{stats['users_new']}</b>\n"
        f"Активных сегодня: <b>{stats['users_active']}</b>\n"
        f"С никами: <b>{stats['nicks']}</b> · в муте: <b>{stats['muted']}</b>\n"
        f"Жалоб открыто: <b>{stats['reports_open']}</b> · медиа на модерации: <b>{stats['media_pending']}</b>\n"
        f"Ошибок сегодня: <b>{stats['errors']}</b> · база: <b>{size_mb:.2f} МБ</b>\n"
        f"Текущий номер: <b>№{_counter['n']}</b>\n"
        f"Кулдаун: <b>{cd} мин</b>\n"
        f"Ночной режим: <b>{night_s}</b> (сейчас: {night_now})",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=report_kb_rows),
    )


@router.message(F.text == "⏱ Кулдаун")
async def admin_cooldown(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    await state.clear()
    current = await db.get_cooldown_min()
    await message.answer(
        f"⏱ <b>Кулдаун между сообщениями</b>\n"
        f"Сейчас: <b>{current} мин</b>\n\n"
        "Выбери новый интервал. При слишком частой отправке юзер увидит:\n"
        "«Куда так быстро, ковбой? Сможешь отправить ещё через: …»",
        reply_markup=cooldown_kb(current),
    )


@router.callback_query(F.data.startswith("cd:"))
async def admin_cooldown_set(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    try:
        minutes = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Ошибка")
        return
    if minutes not in COOLDOWN_OPTIONS:
        await callback.answer("Недоступно")
        return
    await db.set_cooldown_min(minutes)
    await db.log_event(
        "setting_cooldown",
        actor_id=callback.from_user.id,
        data={"minutes": minutes},
    )
    await callback.message.edit_text(
        f"✅ Кулдаун установлен: <b>{minutes} мин</b>",
        reply_markup=cooldown_kb(minutes),
    )
    await callback.answer(f"{minutes} мин")


@router.message(F.text == "🌙 Ночной режим")
async def admin_night(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    await state.clear()
    enabled = await db.get_night_mode()
    status = "включён ✅" if enabled else "выключен ❌"
    now_t = datetime.now(TZ).strftime("%H:%M")
    await message.answer(
        f"🌙 <b>Ночной режим</b>\n"
        f"Статус: <b>{status}</b>\n"
        f"Окно: 02:00–07:00 (Ташкент)\n"
        f"Интервал ночью: раз в 30 минут\n"
        f"Сейчас в Ташкенте: <b>{now_t}</b>\n"
        f"Сейчас ночь: <b>{'да' if is_night_hours() else 'нет'}</b>",
        reply_markup=night_kb(enabled),
    )


@router.callback_query(F.data == "night:toggle")
async def admin_night_toggle(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    enabled = await db.get_night_mode()
    new = not enabled
    await db.set_night_mode(new)
    await db.log_event(
        "setting_night",
        actor_id=callback.from_user.id,
        data={"enabled": new},
    )
    status = "включён ✅" if new else "выключен ❌"
    now_t = datetime.now(TZ).strftime("%H:%M")
    await callback.message.edit_text(
        f"🌙 <b>Ночной режим</b>\n"
        f"Статус: <b>{status}</b>\n"
        f"Окно: 02:00–07:00 (Ташкент)\n"
        f"Интервал ночью: раз в 30 минут\n"
        f"Сейчас в Ташкенте: <b>{now_t}</b>\n"
        f"Сейчас ночь: <b>{'да' if is_night_hours() else 'нет'}</b>",
        reply_markup=night_kb(new),
    )
    await callback.answer("Вкл" if new else "Выкл")


# ─── админ: рассылка ──────────────────────────────────────────────────────────

@router.message(F.text == "📢 Рассылка")
async def admin_broadcast_start(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    recipients = await db.list_broadcast_recipients()
    await state.set_state(Flow.admin_broadcast)
    await message.answer(
        f"📢 <b>Рассылка</b>\n"
        f"Получателей в базе бота: <b>{len(recipients)}</b>\n\n"
        "⚠️ Telegram <b>не даёт</b> боту список подписчиков канала.\n"
        "Пишем тем, кто хотя бы раз открыл бота /start или отправил сплетню.\n\n"
        "Пришли текст или медиа — уйдёт всем из базы.\n"
        "Отмена — любая кнопка меню.",
        reply_markup=admin_kb(),
    )


@router.message(Flow.admin_broadcast)
async def admin_broadcast_do(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        await state.clear()
        return
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return

    recipients = await db.list_broadcast_recipients()
    if not recipients:
        await state.clear()
        await message.answer(
            "База пустая: никто ещё не писал боту.\n"
            "Список подписчиков канала через Bot API получить нельзя.\n"
            "После /start у юзеров они появятся в рассылке.\n"
            "Сохраняй БД через «💾 Экспорт БД» перед деплоем.",
            reply_markup=admin_kb(),
        )
        return

    await state.clear()
    await db.log_event(
        "broadcast_start",
        actor_id=message.from_user.id,
        data={"total": len(recipients)},
    )
    status_msg = await message.answer(
        f"⏳ Рассылка на {len(recipients)} чел.…"
    )

    ok = 0
    fail = 0
    for i, uid in enumerate(recipients):
        try:
            await journal.safe_call(
                lambda uid=uid: message.bot.copy_message(
                    chat_id=uid,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                )
            )
            ok += 1
        except Exception:
            fail += 1
            logger.exception("broadcast to %s", uid)
        if (i + 1) % 20 == 0:
            await asyncio.sleep(1.0)
        else:
            await asyncio.sleep(0.05)

    await db.log_event(
        "broadcast_done",
        actor_id=message.from_user.id,
        data={"ok": ok, "fail": fail, "total": len(recipients)},
    )
    await journal.mirror_admin(
        message.bot,
        f"📢 Рассылка: отправлено {ok}, ошибок {fail} из {len(recipients)}",
    )
    try:
        await status_msg.edit_text(
            f"✅ Рассылка завершена\n"
            f"Успешно: <b>{ok}</b>\n"
            f"Не доставлено: <b>{fail}</b>\n"
            f"(блок бота / нет диалога / удалили чат)"
        )
    except Exception:
        await message.answer(
            f"✅ Рассылка: ок {ok}, ошибок {fail}",
            reply_markup=admin_kb(),
        )


# ─── админ: мут / размут ──────────────────────────────────────────────────────

@router.message(F.text == "🔇 Снять мут")
async def admin_unmute_start(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    await state.set_state(Flow.admin_unmute)
    muted = await db.list_muted(time.time())
    lines = []
    for uid, until in muted[:20]:
        left = until - time.time()
        lines.append(f"• <code>{uid}</code> — ещё {fmt_left(left)}")
    extra = ""
    if lines:
        extra = "\n\nСейчас в муте:\n" + "\n".join(lines)
    await message.answer(
        "Введи <code>telegram_id</code> пользователя, которому снять мут:"
        + extra,
        reply_markup=admin_kb(),
    )


@router.message(Flow.admin_unmute, F.text)
async def admin_unmute_do(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        await state.clear()
        return
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return
    try:
        uid = int(message.text.strip())
    except ValueError:
        await message.answer("Нужен числовой telegram_id.")
        return
    rate = await db.get_rate(uid)
    await db.set_rate(uid, rate.get("last_sent_at") or 0, rate.get("streak") or 0, 0)
    await db.log_event(
        "unmute", actor_id=message.from_user.id, target_user_id=uid
    )
    await state.clear()
    await journal.mirror_admin(
        message.bot,
        f"🔊 Размут: {journal.user_link(uid)} (админ {message.from_user.id})",
    )
    await message.answer(f"✅ Мут снят у <code>{uid}</code>", reply_markup=admin_kb())


@router.message(F.text == "🚫 Дать мут")
async def admin_mute_start(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    await state.set_state(Flow.admin_mute_pick)
    authors = await db.list_post_authors(30)
    if not authors:
        await message.answer(
            "В базе пока нет авторов постов.\n"
            "Можно ввести telegram_id вручную.",
            reply_markup=admin_kb(),
        )
        return
    # inline кнопки по авторам
    rows = []
    for uid in authors[:24]:
        rows.append(
            [
                InlineKeyboardButton(
                    text=str(uid),
                    callback_data=f"mutepick:{uid}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="Ввести id вручную", callback_data="mutepick:manual")]
    )
    await message.answer(
        "🚫 <b>Дать мут</b>\n"
        "Выбери автора из последних постов канала или введи id:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("mutepick:"))
async def admin_mute_pick(callback: CallbackQuery, state: FSMContext) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    part = callback.data.split(":", 1)[1]
    if part == "manual":
        await state.set_state(Flow.admin_mute_pick)
        await callback.message.answer(
            "Введи <code>telegram_id</code> для мута:",
            reply_markup=admin_kb(),
        )
        await callback.answer()
        return
    try:
        uid = int(part)
    except ValueError:
        await callback.answer("Ошибка")
        return
    await state.update_data(mute_uid=uid)
    await state.set_state(Flow.admin_mute_duration)
    await callback.message.answer(
        f"Срок мута для <code>{uid}</code>:",
        reply_markup=mute_duration_kb(uid),
    )
    await callback.answer()


@router.message(Flow.admin_mute_pick, F.text)
async def admin_mute_pick_text(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        await state.clear()
        return
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return
    try:
        uid = int(message.text.strip())
    except ValueError:
        await message.answer("Нужен числовой telegram_id.")
        return
    await state.update_data(mute_uid=uid)
    await state.set_state(Flow.admin_mute_duration)
    await message.answer(
        f"Срок мута для <code>{uid}</code>:",
        reply_markup=mute_duration_kb(uid),
    )


@router.callback_query(F.data.startswith("mutemenu:"))
async def admin_mute_menu(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    try:
        uid = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Ошибка")
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=mute_duration_kb(uid))
    except Exception:
        await callback.message.answer(
            f"Срок мута для <code>{uid}</code>:",
            reply_markup=mute_duration_kb(uid),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("mute:"))
async def admin_mute_do(callback: CallbackQuery, state: FSMContext) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) < 2:
        await callback.answer()
        return
    if parts[1] == "cancel":
        await state.clear()
        uid = None
        if len(parts) >= 3:
            try:
                uid = int(parts[2])
            except ValueError:
                uid = None
        try:
            if uid is not None and callback.message.text and "Автор" in (
                callback.message.text or ""
            ):
                await callback.message.edit_reply_markup(
                    reply_markup=mute_offer_kb(uid)
                )
            elif uid is not None:
                await callback.message.edit_text("Отменено.")
            else:
                await callback.message.edit_text("Отменено.")
        except Exception:
            await callback.answer("Отменено")
            return
        await callback.answer("Отменено")
        return
    if len(parts) != 3:
        await callback.answer("Ошибка")
        return
    try:
        uid = int(parts[1])
        minutes = int(parts[2])
    except ValueError:
        await callback.answer("Ошибка")
        return

    if minutes == 0:
        until = time.time() + 10 * 365 * 24 * 3600
        label = "навсегда (до снятия)"
    else:
        until = time.time() + minutes * 60
        label = fmt_left(minutes * 60)

    await db.set_mute(uid, until)
    await db.log_event(
        "mute",
        actor_id=callback.from_user.id,
        target_user_id=uid,
        data={"minutes": minutes, "until": until},
    )
    await journal.mirror_admin(
        callback.bot,
        f"🔇 Мут {label}: {journal.user_link(uid)} "
        f"(админ {callback.from_user.id})",
    )
    await state.clear()
    await callback.message.edit_text(
        f"✅ Мут выдан <code>{uid}</code> на {label}"
    )
    await callback.answer("Готово")


# ─── админ: список / добавить / удалить ───────────────────────────────────────

@router.message(F.text == "👥 Список админов")
async def admin_list(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    await state.clear()
    admins = await db.list_admins()
    lines = []
    for aid in admins:
        mark = " (главный)" if aid == ADMIN_ID else ""
        lines.append(f"• <code>{aid}</code>{mark}")
    text = "👥 <b>Админы:</b>\n" + ("\n".join(lines) if lines else "пусто")
    await message.answer(text, reply_markup=admin_kb())


@router.message(F.text == "➕ Добавить админа")
async def admin_add_start(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await message.answer("Добавлять админов может только владелец.")
        return
    await state.set_state(Flow.admin_add)
    await message.answer(
        "Введи <code>telegram_id</code> нового админа:",
        reply_markup=admin_kb(),
    )


@router.message(Flow.admin_add, F.text)
async def admin_add_do(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear()
        return
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return
    try:
        uid = int(message.text.strip())
    except ValueError:
        await message.answer("Нужен числовой telegram_id.")
        return
    added = await db.add_admin(uid)
    await state.clear()
    if added:
        await db.log_event("admin_add", actor_id=message.from_user.id, target_user_id=uid)
        await message.answer(f"✅ Админ <code>{uid}</code> добавлен", reply_markup=admin_kb())
    else:
        await message.answer(f"ℹ️ <code>{uid}</code> уже админ", reply_markup=admin_kb())


@router.message(F.text == "➖ Удалить админа")
async def admin_remove_start(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await message.answer("Удалять админов может только владелец.")
        return
    await state.set_state(Flow.admin_remove)
    await message.answer(
        "Введи <code>telegram_id</code> админа, которого удалить\n"
        f"(главного <code>{ADMIN_ID}</code> удалить нельзя):",
        reply_markup=admin_kb(),
    )


@router.message(Flow.admin_remove, F.text)
async def admin_remove_do(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear()
        return
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return
    try:
        uid = int(message.text.strip())
    except ValueError:
        await message.answer("Нужен числовой telegram_id.")
        return
    result = await db.remove_admin(uid, protect_id=ADMIN_ID)
    await state.clear()
    if result == "ok":
        await db.log_event(
            "admin_remove", actor_id=message.from_user.id, target_user_id=uid
        )
        await message.answer(f"✅ Админ <code>{uid}</code> удалён", reply_markup=admin_kb())
    elif result == "protected":
        await message.answer("🚫 Главного админа удалить нельзя", reply_markup=admin_kb())
    else:
        await message.answer(
            f"ℹ️ <code>{uid}</code> не найден в списке админов",
            reply_markup=admin_kb(),
        )


@router.message(F.text == "💾 Экспорт БД")
@router.message(Command("export_db"))
async def export_db(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await message.answer("Экспорт базы доступен только владельцу.")
        return
    await state.clear()

    db_path = await db.export_db_path()
    if not db_path.exists():
        await message.answer("База ещё не создана")
        return

    try:
        file = FSInputFile(db_path, filename="gossip.db")
        await message.answer_document(
            file,
            caption=(
                "💾 Актуальная база данных\n\n"
                "Сохрани этот файл.\n"
                "После деплоя отправь его боту через кнопку «📥 Импорт БД»"
            ),
        )
        await db.log_event("export_db", actor_id=message.from_user.id)
    except Exception:
        logger.exception("export_db")
        await message.answer("Не удалось отправить файл")
    finally:
        if db_path != db.DB_FILE:
            try:
                db_path.unlink(missing_ok=True)
            except OSError:
                logger.exception("export_db cleanup")


@router.message(F.text == "📥 Импорт БД")
@router.message(Command("import_db"))
async def import_db_start(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await message.answer("Импорт базы доступен только владельцу.")
        return
    await state.set_state(Flow.admin_import_db)
    await message.answer(
        "📥 Пришли файл <code>gossip.db</code> как документ.\n"
        "Перед заменой бот сделает резервную копию текущей базы.",
        reply_markup=admin_kb(),
    )


@router.message(Flow.admin_import_db, F.document)
async def import_db_do(message: Message, state: FSMContext) -> None:
    if not is_owner(message.from_user.id):
        await state.clear()
        return

    doc = message.document
    if not (doc.file_name and doc.file_name.lower().endswith(".db")):
        await message.answer("Нужен файл с расширением .db")
        return

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".db") as tmp:
            tmp_path = tmp.name
        await message.bot.download(doc, destination=tmp_path)
        ok, reason = await asyncio.to_thread(db.validate_db_file, tmp_path)
        if not ok:
            await message.answer(f"❌ Файл не подходит: {reason}")
            await state.clear()
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return
        backup = await db.backup_db_file("pre-import")
        await state.update_data(
            import_tmp=tmp_path,
            import_backup=str(backup),
        )
        await state.set_state(Flow.admin_import_confirm)
        await message.answer(
            "⚠️ <b>Заменить текущую базу?</b>\n"
            f"Резервная копия: <code>{html.escape(backup.name)}</code>\n"
            "После импорта бот перечитает счётчик постов.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="✅ Да, заменить", callback_data="import:yes"
                        ),
                        InlineKeyboardButton(
                            text="❌ Отмена",
                            callback_data="import:no",
                            style="danger",
                        ),
                    ]
                ]
            ),
        )
    except Exception:
        logger.exception("import_db")
        await message.answer("❌ Ошибка при проверке базы")
        await state.clear()
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


@router.callback_query(F.data.in_({"import:yes", "import:no"}))
async def import_db_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_owner(callback.from_user.id):
        await callback.answer()
        return
    data = await state.get_data()
    tmp_path = data.get("import_tmp")
    backup = data.get("import_backup")
    await state.clear()
    if callback.data == "import:no":
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        try:
            await callback.message.edit_text("Импорт отменён.")
        except Exception:
            pass
        await callback.answer("Отменено")
        return
    if not tmp_path or not os.path.exists(tmp_path):
        await callback.answer("Файл уже удалён", show_alert=True)
        return
    try:
        await db.import_db_from_file(tmp_path)
        await db.ensure_main_admin(ADMIN_ID)
        await load_counter(callback.bot)
        await db.log_event(
            "import_db",
            actor_id=callback.from_user.id,
            data={"backup": backup},
        )
        try:
            await callback.message.edit_text(
                "✅ База импортирована.\n"
                f"Резервная копия: <code>{html.escape(backup or '')}</code>"
            )
        except Exception:
            pass
        await callback.answer("Готово")
    except Exception:
        logger.exception("import_db apply")
        await callback.answer("Ошибка импорта", show_alert=True)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


@router.message(F.text == "↩️ Назад")
async def admin_back(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer("Обычное меню:", reply_markup=menu_kb())


@router.message(F.text.in_(GOSSIP_TEXTS))
async def gossip_hint(message: Message, state: FSMContext) -> None:
    if not await gate(message):
        return
    await state.clear()
    await message.answer("✍️ Пиши текст — уйдёт в канал анонимно.")


@router.message(F.sticker)
async def no_stickers(message: Message) -> None:
    await message.answer("🚫 Стикеры нельзя.")


# ─── публикация ───────────────────────────────────────────────────────────────

def make_report_token() -> str:
    return secrets.token_hex(4)


REPORT_REASONS = {
    "spam": "Спам / флуд",
    "abuse": "Оскорбление / травля",
    "ads": "Реклама / ссылки",
    "scam": "Мошенничество",
    "other": "Другая причина",
}


def report_reason_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Спам / флуд", callback_data=f"rep:{token}:spam"
                ),
                InlineKeyboardButton(
                    text="Оскорбление", callback_data=f"rep:{token}:abuse"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Реклама / ссылки", callback_data=f"rep:{token}:ads"
                ),
                InlineKeyboardButton(
                    text="Мошенничество", callback_data=f"rep:{token}:scam"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✍️ Другая причина", callback_data=f"rep:{token}:other"
                )
            ],
            [
                InlineKeyboardButton(
                    text="Отмена",
                    callback_data=f"rep:{token}:cancel",
                    style="danger",
                )
            ],
        ]
    )


def media_kind(message: Message) -> str:
    if message.photo:
        return "photo"
    if message.video:
        return "video"
    if message.animation:
        return "animation"
    if message.document:
        return "document"
    if message.voice:
        return "voice"
    if message.video_note:
        return "video_note"
    return "media"


def media_file_id(message: Message) -> str | None:
    if message.photo:
        return message.photo[-1].file_id
    for attr in ("video", "animation", "document", "voice", "video_note", "audio"):
        obj = getattr(message, attr, None)
        if obj is not None:
            return getattr(obj, "file_id", None)
    return None


def media_file_name(message: Message) -> str | None:
    doc = message.document
    return doc.file_name if doc else None


def media_file_size(message: Message) -> int | None:
    if message.document and message.document.file_size:
        return message.document.file_size
    for attr in ("video", "animation", "voice", "video_note", "audio"):
        obj = getattr(message, attr, None)
        size = getattr(obj, "file_size", None) if obj is not None else None
        if size:
            return int(size)
    return None


def media_limit_reason(message: Message) -> str | None:
    if message.caption and len(message.caption) > MAX_CAPTION_LEN:
        return f"Подпись длиннее {MAX_CAPTION_LEN} символов."
    name = media_file_name(message) or ""
    ext = Path(name).suffix.lower()
    if ext in BLOCKED_EXTENSIONS:
        return f"Файлы {ext} запрещены."
    size = media_file_size(message)
    if size and size > MAX_FILE_MB * 1024 * 1024:
        return f"Файл больше {MAX_FILE_MB} МБ."
    return None


def incoming_payload(message: Message, kind: str) -> dict:
    return {
        "user_id": message.from_user.id,
        "chat_id": message.chat.id,
        "message_id": message.message_id,
        "kind": kind,
        "text": message.text,
        "caption": message.caption,
        "file_id": media_file_id(message),
        "file_name": media_file_name(message),
        "file_size": media_file_size(message),
    }


async def publish_text(message: Message, reply_to: int | None = None) -> None:
    await db.log_incoming(**incoming_payload(message, "text"))
    if not await gate(message):
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="blocked",
            reason="no_subscription",
        )
        return
    if not await flood_ok(message):
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="blocked",
            reason="rate_limit",
        )
        return
    raw = message.text or message.caption or ""
    link_mid, body = split_post_link(raw)
    if reply_to is None:
        reply_to = link_mid

    # запрет ссылок / @ / доменов / entities (кроме одной ссылки на пост канала)
    allow = bool(link_mid or reply_to)
    if (
        has_forbidden_links(body, allow_post_link=False)
        or (has_forbidden_links(raw, allow_post_link=True) and not link_mid)
        or message_has_forbidden_entities(message, allow_post_link=allow)
    ):
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="rejected",
            reason="links",
        )
        await db.log_event(
            "post_rejected",
            actor_id=message.from_user.id,
            data={"reason": "links", "text": body[:500]},
        )
        await message.answer("Эй ковбой, полегче — ссылки и упоминания запрещены.")
        return

    if not body.strip():
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="rejected",
            reason="empty",
        )
        if link_mid:
            await message.answer("Напиши текст ответа вместе со ссылкой.")
        return
    if len(body.strip()) > MAX_TEXT_LEN:
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="rejected",
            reason="too_long",
        )
        await message.answer(
            f"Слишком длинно: максимум {MAX_TEXT_LEN} символов."
        )
        return
    try:
        n = await next_number(message.bot)
        nick = await db.get_nick(message.from_user.id)
        sent = await message.bot.send_message(
            channel_chat_id(),
            format_post(body, n, nick=nick),
            reply_to_message_id=reply_to,
            disable_web_page_preview=True,
        )
        await db.save_post(
            sent.message_id,
            message.from_user.id,
            post_no=n,
            kind="text",
            text=body.strip(),
            nick=nick,
            reply_to=reply_to,
        )
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="published",
            post_id=sent.message_id,
        )
        post = await db.get_post(sent.message_id)
        await db.log_event(
            "post_published",
            actor_id=message.from_user.id,
            post_id=sent.message_id,
            data={"post_no": n, "kind": "text"},
        )
        if post:
            await journal.mirror_post(message.bot, post)
    except Exception:
        logger.exception("send channel")
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="rejected",
            reason="send_failed",
        )
        await message.answer("⚠️ Не отправилось. Проверь, что бот админ канала.")


@router.message(Flow.reply_wait_text, F.text)
async def reply_text(message: Message, state: FSMContext) -> None:
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return
    data = await state.get_data()
    await state.clear()
    await publish_text(message, reply_to=data.get("reply_to"))


@router.message(_from_our_channel)
async def channel_forward_to_reply(message: Message, state: FSMContext) -> None:
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return
    if not await gate(message):
        return
    cid, mid = _forward_channel_id(message)
    if await db.is_admin(message.from_user.id) and mid:
        uid = await db.get_post_author(mid)
        if uid:
            user = await db.get_user(uid)
            who = journal.user_link(
                uid,
                journal.user_name(user),
                (user or {}).get("username"),
            )
            await db.log_event(
                "author_lookup",
                actor_id=message.from_user.id,
                target_user_id=uid,
                post_id=mid,
            )
            await message.answer(
                f"🤫 Автор {journal.post_link(mid, 'поста')}:\n{who}",
                reply_markup=mute_offer_kb(uid),
            )
        else:
            await message.answer("🤫 Автора нет в базе (пост был до записи).")
        return
    await state.update_data(reply_to=mid)
    await state.set_state(Flow.reply_wait_text)
    await message.answer("✍️ Пиши текст ответа.")


@router.message(F.photo | F.video | F.animation | F.document | F.voice | F.video_note)
async def media_msg(message: Message, state: FSMContext) -> None:
    kind = media_kind(message)
    await db.log_incoming(**incoming_payload(message, kind))
    if not await gate(message):
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="blocked",
            reason="no_subscription",
        )
        return
    if not await flood_ok(message):
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="blocked",
            reason="rate_limit",
        )
        return
    caption = message.caption or ""
    link_mid, body = split_post_link(caption)
    if (
        has_forbidden_links(body, allow_post_link=False)
        or has_forbidden_links(caption, allow_post_link=True)
        or message_has_forbidden_entities(message, allow_post_link=bool(link_mid))
    ):
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="rejected",
            reason="links",
        )
        await db.log_event(
            "post_rejected",
            actor_id=message.from_user.id,
            data={"reason": "links", "kind": kind},
        )
        await message.answer("Эй ковбой, полегче — ссылки и упоминания запрещены.")
        return
    reason = media_limit_reason(message)
    if reason:
        await db.update_incoming_status(
            message.from_user.id,
            message.chat.id,
            message.message_id,
            status="rejected",
            reason=reason,
        )
        await db.log_event(
            "post_rejected",
            actor_id=message.from_user.id,
            data={"reason": reason, "kind": kind},
        )
        await message.answer(f"🚫 {reason}")
        return
    data = await state.get_data()
    reply_to = data.get("reply_to") or link_mid
    await state.clear()
    key = f"{message.from_user.id}:{message.message_id}"
    await db.save_pending_media(
        key,
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        message_id=message.message_id,
        kind=kind,
        caption=body,
        reply_to=reply_to,
        file_id=media_file_id(message),
    )
    await db.update_incoming_status(
        message.from_user.id,
        message.chat.id,
        message.message_id,
        status="pending",
    )
    await db.log_event(
        "media_pending",
        actor_id=message.from_user.id,
        data={"kind": kind, "key": key},
    )
    user = await db.get_user(message.from_user.id)
    author = journal.user_link(
        message.from_user.id,
        journal.user_name(user),
        (user or {}).get("username"),
    )
    preview = html.escape((body or "").strip()[:600])
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Опубликовать",
                    callback_data=f"m:ok:{key}",
                    style="success",
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить",
                    callback_data=f"m:no:{key}",
                    style="danger",
                ),
            ]
        ]
    )
    for admin_id in await db.list_admins():
        try:
            await message.bot.copy_message(
                admin_id, message.chat.id, message.message_id
            )
            await message.bot.send_message(
                admin_id,
                f"🛡 <b>Медиа на проверку</b>\n"
                f"Автор: {author}\n"
                f"Тип: <b>{kind}</b>"
                + (f"\n\n{preview}" if preview else ""),
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("send media to admin %s", admin_id)
    await message.answer("🛡 Медиафайл ушёл на ручную модерацию.")


@router.callback_query(F.data.startswith("m:"))
async def media_mod(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, decision, key = callback.data.split(":", 2)
    item = await db.get_pending_media(key)
    if not item:
        await callback.answer("Уже разобрано")
        return
    await db.delete_pending_media(key)
    if decision == "no":
        await db.update_incoming_status(
            item["user_id"],
            item["chat_id"],
            item["message_id"],
            status="rejected",
            reason="media_moderation",
        )
        await db.log_event(
            "media_rejected",
            actor_id=callback.from_user.id,
            target_user_id=item["user_id"],
            data={"key": key, "kind": item.get("kind")},
        )
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.answer("Отклонено")
        return
    try:
        n = await next_number(callback.bot)
        nick = await db.get_nick(item["user_id"])
        sent = await callback.bot.copy_message(
            chat_id=channel_chat_id(),
            from_chat_id=item["chat_id"],
            message_id=item["message_id"],
            caption=format_post(item.get("caption") or "", n, nick=nick),
            reply_to_message_id=item.get("reply_to"),
        )
        await db.save_post(
            sent.message_id,
            item["user_id"],
            post_no=n,
            kind=item.get("kind") or "media",
            caption=item.get("caption") or "",
            file_id=item.get("file_id"),
            nick=nick,
            reply_to=item.get("reply_to"),
        )
        await db.update_incoming_status(
            item["user_id"],
            item["chat_id"],
            item["message_id"],
            status="published",
            post_id=sent.message_id,
        )
        post = await db.get_post(sent.message_id)
        await db.log_event(
            "media_approved",
            actor_id=callback.from_user.id,
            target_user_id=item["user_id"],
            post_id=sent.message_id,
            data={"kind": item.get("kind"), "post_no": n},
        )
        if post:
            await journal.mirror_post(callback.bot, post)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    except Exception:
        logger.exception("publish media")
        await db.update_incoming_status(
            item["user_id"],
            item["chat_id"],
            item["message_id"],
            status="rejected",
            reason="media_publish_failed",
        )
        await callback.message.answer("Не смог запостить в канал")
    await callback.answer()


# ─── журнал: интерактивные кнопки ─────────────────────────────────────────────

KIND_LABELS = {
    "text": "текст",
    "photo": "фото",
    "video": "видео",
    "animation": "гиф",
    "document": "файл",
    "voice": "голос",
    "video_note": "видеосообщение",
    "media": "медиа",
}
STATUS_LABELS = {
    "published": "опубликован",
    "deleted": "удалён",
    "pending": "на модерации",
    "rejected": "отклонён",
    "blocked": "заблокирован",
}


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _period_row(prefix: str, period: str) -> list[InlineKeyboardButton]:
    return [
        _btn("Сегодня" + (" ✅" if period == "today" else ""), f"j:{prefix}:today:0"),
        _btn("Вчера" + (" ✅" if period == "yesterday" else ""), f"j:{prefix}:yesterday:0"),
        _btn("7 дней" + (" ✅" if period == "7d" else ""), f"j:{prefix}:7d:0"),
        _btn("30 дней" + (" ✅" if period == "30d" else ""), f"j:{prefix}:30d:0"),
    ]


def journal_menu_kb(period: str = "today") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _btn("📝 Посты", f"j:p:{period}:0"),
                _btn("👤 Пользователи", f"j:u:{period}:0"),
            ],
            [
                _btn("🚩 Жалобы", "j:r:open:0"),
                _btn("🛠 Действия", f"j:e:{period}:0"),
            ],
            [
                _btn("⚠️ Ошибки", f"j:x:{period}:0"),
                _btn("🔎 Поиск", "j:s"),
            ],
            [
                _btn("📅 Выбрать дату", "j:date"),
                _btn("📤 CSV за период", f"j:csv:{period}"),
            ],
            [_btn("💾 Бэкап БД", "j:bak")],
            [_btn("⬅️ Назад", "j:back")],
        ]
    )


async def _journal_edit(
    callback: CallbackQuery, text: str, kb: InlineKeyboardMarkup | None = None
) -> None:
    try:
        await callback.message.edit_text(
            text,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            try:
                await callback.message.answer(
                    text, reply_markup=kb, disable_web_page_preview=True
                )
            except Exception:
                logger.exception("journal answer")
    except Exception:
        logger.exception("journal edit")


async def admin_journal(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        "🗂 <b>Журнал</b>\n"
        "Посты, пользователи, жалобы, действия админов и ошибки.\n"
        "Период по умолчанию — сегодня.",
        reply_markup=journal_menu_kb("today"),
    )


async def admin_log_search_start(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        return
    await state.set_state(Flow.admin_log_search)
    await message.answer(
        "🔎 Пришли текст, <code>@username</code> или <code>telegram_id</code>.\n"
        "Поищу по постам, никам и пользователям."
    )


def _post_card_text(post: dict) -> str:
    no = post.get("post_no") or post.get("channel_msg_id")
    kind = KIND_LABELS.get(str(post.get("kind")), str(post.get("kind") or "текст"))
    status = STATUS_LABELS.get(str(post.get("status")), str(post.get("status") or "—"))
    author = journal.user_link(
        post.get("user_id"),
        post.get("first_name") or post.get("username") or str(post.get("user_id")),
        post.get("username"),
    )
    nick = f"\nНик: <b>{html.escape(post.get('nick'))}</b>" if post.get("nick") else ""
    body = (post.get("text") or post.get("caption") or "").strip()
    if len(body) > 3000:
        body = body[:3000] + "…"
    deleted = (
        f"\nУдалён: <b>{html.escape(str(post.get('deleted_at')))}</b>"
        if post.get("deleted_at")
        else ""
    )
    return (
        f"📝 <b>Пост #{no}</b> · {html.escape(str(post.get('created_at') or ''))} · {kind}\n"
        f"Автор: {author}{nick}\n"
        f"Статус: <b>{status}</b>{deleted}\n"
        f"Жалоб: <b>{post.get('report_count') or 0}</b>\n\n"
        f"{html.escape(body) if body else '—'}"
    )


def _post_card_kb(post: dict) -> InlineKeyboardMarkup:
    pid = int(post["channel_msg_id"])
    uid = int(post["user_id"])
    rows = []
    if post.get("status") != "deleted":
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔗 Открыть в канале", url=journal.post_url(pid)
                )
            ]
        )
    rows.append(
        [
            _btn("👤 Автор", f"j:user:{uid}"),
            _btn("🕓 История", f"j:uh:{uid}:0"),
            _btn("🔇 Мут 1 ч", f"ra:mute:{uid}:{pid}:0"),
        ]
    )
    if post.get("report_count"):
        rows.append(
            [
                _btn(
                    f"🚩 Жалобы ({post.get('report_count')})",
                    f"j:rp:{pid}:0",
                )
            ]
        )
    rows.append(
        [
            _btn("🗑 Удалить пост", f"ra:del:{pid}:0"),
            _btn("⬅️ Назад", "j:m"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _user_card_text(user: dict | None, uid: int, stats: dict) -> str:
    if user:
        name = journal.user_name(user)
        username = f"@{html.escape(user['username'])}" if user.get("username") else "—"
        nick = html.escape(user.get("nick") or "—")
        first = html.escape(str(user.get("created_at") or "—"))
        last = html.escape(str(user.get("last_seen_at") or "—"))
        blocked = "да 🚫" if user.get("is_blocked") else "нет"
    else:
        name, username, nick, first, last = str(uid), "—", "—", "—", "—"
        blocked = "нет"
    return (
        f"👤 <b>{html.escape(name)}</b>\n"
        f"ID: <a href=\"tg://user?id={uid}\">{uid}</a>\n"
        f"Username: {username}\n"
        f"Ник: <b>{nick}</b>\n"
        f"Первый визит: {first}\n"
        f"Последний визит: {last}\n"
        f"Постов: <b>{stats.get('posts', 0)}</b> · удалено: <b>{stats.get('deleted', 0)}</b>\n"
        f"Отклонено: <b>{stats.get('rejected', 0)}</b> · жалоб на посты: <b>{stats.get('reports', 0)}</b>\n"
        f"Жалоб сделал: <b>{stats.get('reports_made', 0)}</b>\n"
        f"Заблокирован: <b>{blocked}</b>"
    )


def _user_card_kb(user: dict | None, uid: int) -> InlineKeyboardMarkup:
    rows = [
        [
            _btn("🕓 История", f"j:uh:{uid}:0"),
            _btn("📥 Входящие", f"j:ui:{uid}:0"),
            _btn("🔇 Мут 1 ч", f"ra:mute:{uid}:0:0"),
        ],
        [
            _btn("🔇 Мут 24 ч", f"ra:mute24:{uid}:0:0"),
            _btn(
                "🚫 Разблокировать" if (user or {}).get("is_blocked") else "🚫 Бан",
                f"ra:unban:{uid}" if (user or {}).get("is_blocked") else f"ra:ban:{uid}",
            ),
        ],
        [
            _btn("📋 Скопировать ID", f"j:copy:{uid}"),
            _btn("⬅️ В меню", "j:m"),
        ],
    ]
    if user and user.get("username"):
        rows.insert(
            0,
            [
                InlineKeyboardButton(
                    text="✉️ Написать",
                    url=f"https://t.me/{user['username']}",
                )
            ],
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_posts_list(callback: CallbackQuery, period: str, page: int) -> None:
    start, end, label = timeutil.period_bounds(period)
    total = await db.count_posts(start, end)
    posts = await db.list_posts(start, end, limit=6, offset=page * 6)
    lines = [f"📝 <b>Посты</b> · {html.escape(label)} · всего {total}"]
    rows = []
    for post in posts:
        no = post.get("post_no") or post.get("channel_msg_id")
        author = journal.user_name(post) or str(post.get("user_id"))
        rows.append(
            [
                _btn(
                    f"#{no} · {post.get('kind') or 'текст'} · {author[:24]}",
                    f"j:post:{post['channel_msg_id']}",
                )
            ]
        )
    if not posts:
        lines.append("\nЗа этот период постов нет.")
    rows.append(_period_row("p", period))
    nav = []
    if page > 0:
        nav.append(_btn("⬅️", f"j:p:{period}:{page - 1}"))
    if (page + 1) * 6 < total:
        nav.append(_btn("➡️", f"j:p:{period}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([_btn("🗂 В меню", "j:m")])
    await _journal_edit(callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


async def _show_users_list(callback: CallbackQuery, period: str, page: int) -> None:
    start, end, label = timeutil.period_bounds(period)
    total = await db.count_users(start, end)
    users = await db.list_users(start, end, limit=6, offset=page * 6)
    lines = [f"👤 <b>Пользователи</b> · {html.escape(label)} · всего {total}"]
    rows = []
    for user in users:
        name = journal.user_name(user)
        nick = f" · (c) {user['nick']}" if user.get("nick") else ""
        rows.append(
            [
                _btn(
                    f"{name[:26]}{nick}",
                    f"j:user:{user['telegram_id']}",
                )
            ]
        )
    if not users:
        lines.append("\nЗа этот период активности нет.")
    rows.append(_period_row("u", period))
    nav = []
    if page > 0:
        nav.append(_btn("⬅️", f"j:u:{period}:{page - 1}"))
    if (page + 1) * 6 < total:
        nav.append(_btn("➡️", f"j:u:{period}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([_btn("🗂 В меню", "j:m")])
    await _journal_edit(callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


async def _show_reports(callback: CallbackQuery, page: int) -> None:
    total = await db.count_reports("open")
    reports = await db.list_reports("open", limit=6, offset=page * 6)
    lines = [f"🚩 <b>Открытые жалобы</b> · всего {total}"]
    rows = []
    for report in reports:
        post_id = report.get("post_id")
        no = report.get("post_no") or post_id
        reporter_name = " ".join(
            part
            for part in (
                report.get("reporter_first_name"),
                report.get("reporter_last_name"),
            )
            if part
        ).strip() or report.get("reporter_username") or str(
            report.get("reporter_id")
        )
        reporter = journal.user_link(
            report.get("reporter_id"),
            reporter_name,
            report.get("reporter_username"),
        )
        reason = (report.get("reason") or "—").strip()
        lines.append(
            f"\n#{report['id']} · пост #{no}\n"
            f"Пожаловался: {reporter}\n"
            f"Причина: <b>{html.escape(reason[:300])}</b>"
        )
        rows.append(
            [
                _btn(f"Открыть пост #{no}", f"j:post:{post_id}"),
                _btn("👤 Кто пожаловался", f"j:user:{report['reporter_id']}"),
            ]
        )
        rows.append([_btn("✅ Закрыть жалобу", f"ra:ign:{report['id']}")])
    if not reports:
        lines.append("\nОткрытых жалоб нет.")
    nav = []
    if page > 0:
        nav.append(_btn("⬅️", f"j:r:open:{page - 1}"))
    if (page + 1) * 6 < total:
        nav.append(_btn("➡️", f"j:r:open:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([_btn("🗂 В меню", "j:m")])
    await _journal_edit(callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


async def _show_post_reports(
    callback: CallbackQuery, post_id: int, page: int
) -> None:
    post = await db.get_post(post_id)
    total = await db.count_reports_for_post(post_id)
    reports = await db.list_reports_for_post(post_id, limit=6, offset=page * 6)
    no = (post or {}).get("post_no") or post_id
    lines = [f"🚩 <b>Жалобы на пост #{no}</b> · всего {total}"]
    rows = []
    for report in reports:
        reporter_name = " ".join(
            part
            for part in (
                report.get("reporter_first_name"),
                report.get("reporter_last_name"),
            )
            if part
        ).strip() or report.get("reporter_username") or str(
            report.get("reporter_id")
        )
        reporter = journal.user_link(
            report.get("reporter_id"),
            reporter_name,
            report.get("reporter_username"),
        )
        status = "🟢 открыта" if report.get("status") == "open" else "⚪ закрыта"
        lines.append(
            f"\n#{report['id']} · {status} · {html.escape(str(report.get('created_at') or ''))}\n"
            f"Пожаловался: {reporter}\n"
            f"Причина: <b>{html.escape((report.get('reason') or '—')[:300])}</b>"
        )
        row = [
            _btn(
                f"👤 {reporter_name[:20]}",
                f"j:user:{report['reporter_id']}",
            )
        ]
        if report.get("status") == "open":
            row.append(_btn("✅ Закрыть", f"ra:ign:{report['id']}"))
        rows.append(row)
    if not reports:
        lines.append("\nЖалоб нет.")
    nav = []
    if page > 0:
        nav.append(_btn("⬅️", f"j:rp:{post_id}:{page - 1}"))
    if (page + 1) * 6 < total:
        nav.append(_btn("➡️", f"j:rp:{post_id}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append(
        [
            _btn("📝 К посту", f"j:post:{post_id}"),
            _btn("🗂 В меню", "j:m"),
        ]
    )
    await _journal_edit(
        callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)
    )


async def _show_events(
    callback: CallbackQuery, period: str, page: int, errors_only: bool = False
) -> None:
    start, end, label = timeutil.period_bounds(period)
    severity = "error" if errors_only else None
    total = await db.count_events(start, end, severity=severity)
    events = await db.list_events(
        start, end, severity=severity, limit=6, offset=page * 6
    )
    title = "⚠️ Ошибки" if errors_only else "🛠 Действия"
    lines = [f"{title} · {html.escape(label)} · всего {total}"]
    rows = []
    for event in events:
        label_ev = journal.EVENT_LABELS.get(event.get("type"), event.get("type"))
        actor = journal.user_link(event.get("actor_id")) if event.get("actor_id") else "—"
        target = (
            journal.user_link(event.get("target_user_id"))
            if event.get("target_user_id")
            else ""
        )
        post = (
            journal.post_link(event.get("post_id"), f"#{event['post_id']}")
            if event.get("post_id")
            else ""
        )
        lines.append(
            f"\n{html.escape(str(event.get('ts') or ''))} · {label_ev}"
            + (f" · {actor}" if event.get("actor_id") else "")
            + (f" → {target}" if target else "")
            + (f" · {post}" if post else "")
        )
        if event.get("post_id"):
            rows.append([_btn(f"Открыть #{event['post_id']}", f"j:post:{event['post_id']}")])
        elif event.get("target_user_id"):
            rows.append(
                [_btn(f"Пользователь {event['target_user_id']}", f"j:user:{event['target_user_id']}")]
            )
    if not events:
        lines.append("\nЗаписей нет.")
    prefix = "x" if errors_only else "e"
    rows.append(_period_row(prefix, period))
    nav = []
    if page > 0:
        nav.append(_btn("⬅️", f"j:{prefix}:{period}:{page - 1}"))
    if (page + 1) * 6 < total:
        nav.append(_btn("➡️", f"j:{prefix}:{period}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([_btn("🗂 В меню", "j:m")])
    await _journal_edit(callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


async def _show_post(callback: CallbackQuery, post_id: int) -> None:
    post = await db.get_post(post_id)
    if not post:
        await callback.answer("Пост не найден", show_alert=True)
        return
    await _journal_edit(callback, _post_card_text(post), _post_card_kb(post))


async def _show_user(callback: CallbackQuery, uid: int) -> None:
    user = await db.get_user(uid)
    stats = await db.get_user_stats(uid)
    await _journal_edit(
        callback, _user_card_text(user, uid, stats), _user_card_kb(user, uid)
    )


async def _show_user_posts(callback: CallbackQuery, uid: int, page: int) -> None:
    total = await db.count_user_posts(uid)
    posts = await db.list_user_posts(uid, limit=6, offset=page * 6)
    lines = [f"🕓 <b>История</b> · ID <code>{uid}</code> · постов {total}"]
    rows = []
    for post in posts:
        no = post.get("post_no") or post.get("channel_msg_id")
        lines.append(
            f"\n#{no} · {html.escape(str(post.get('created_at') or ''))} · "
            f"{STATUS_LABELS.get(post.get('status'), post.get('status'))}"
        )
        rows.append([_btn(f"Открыть #{no}", f"j:post:{post['channel_msg_id']}")])
    if not posts:
        lines.append("\nПостов нет.")
    nav = []
    if page > 0:
        nav.append(_btn("⬅️", f"j:uh:{uid}:{page - 1}"))
    if (page + 1) * 6 < total:
        nav.append(_btn("➡️", f"j:uh:{uid}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([_btn("👤 Карточка", f"j:user:{uid}"), _btn("🗂 В меню", "j:m")])
    await _journal_edit(callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


async def _show_incoming(callback: CallbackQuery, uid: int) -> None:
    rows_data = await db.list_incoming(uid, limit=10)
    lines = [f"📥 <b>Входящие</b> · ID <code>{uid}</code>"]
    for item in rows_data:
        body = (item.get("text") or item.get("caption") or "").strip()
        if len(body) > 160:
            body = body[:160] + "…"
        lines.append(
            f"\n{html.escape(str(item.get('created_at') or ''))} · "
            f"{STATUS_LABELS.get(item.get('status'), item.get('status'))}"
            + (f" ({html.escape(item.get('reason'))})" if item.get("reason") else "")
            + (f"\n{html.escape(body)}" if body else "")
        )
    rows = [
        [_btn("👤 Карточка", f"j:user:{uid}"), _btn("🗂 В меню", "j:m")]
    ]
    await _journal_edit(callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


async def _build_csv(period: str) -> tuple[BufferedInputFile, BufferedInputFile | None, str]:
    start, end, label = timeutil.period_bounds(period)
    posts = await db.list_posts(start, end, limit=20000)
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(
        [
            "post_no",
            "channel_msg_id",
            "created_at",
            "user_id",
            "username",
            "nick",
            "kind",
            "status",
            "deleted_at",
            "report_count",
            "text",
        ]
    )
    for post in posts:
        writer.writerow(
            [
                post.get("post_no"),
                post.get("channel_msg_id"),
                post.get("created_at"),
                post.get("user_id"),
                post.get("username"),
                post.get("nick"),
                post.get("kind"),
                post.get("status"),
                post.get("deleted_at"),
                post.get("report_count"),
                (post.get("text") or post.get("caption") or "").replace("\n", " "),
            ]
        )
    posts_file = BufferedInputFile(
        out.getvalue().encode("utf-8-sig"),
        filename=f"posts-{label.replace('..', '_')}.csv",
    )
    events = await db.list_events(start, end, limit=20000)
    events_file = None
    if events:
        eout = io.StringIO()
        ewriter = csv.writer(eout, delimiter=";")
        ewriter.writerow(
            ["ts", "type", "severity", "actor_id", "target_user_id", "post_id", "data"]
        )
        for event in events:
            ewriter.writerow(
                [
                    event.get("ts"),
                    event.get("type"),
                    event.get("severity"),
                    event.get("actor_id"),
                    event.get("target_user_id"),
                    event.get("post_id"),
                    event.get("data"),
                ]
            )
        events_file = BufferedInputFile(
            eout.getvalue().encode("utf-8-sig"),
            filename=f"events-{label.replace('..', '_')}.csv",
        )
    return posts_file, events_file, label


async def _send_csv(callback: CallbackQuery, period: str) -> None:
    posts_file, events_file, label = await _build_csv(period)
    await callback.message.answer_document(
        posts_file, caption=f"📤 CSV по постам · {label}"
    )
    if events_file:
        await callback.message.answer_document(
            events_file, caption=f"📤 CSV по событиям · {label}"
        )


@router.callback_query(F.data == "j:m")
async def journal_menu_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    await _journal_edit(
        callback,
        "🗂 <b>Журнал</b>\n"
        "Посты, пользователи, жалобы, действия админов и ошибки.\n"
        "Период по умолчанию — сегодня.",
        journal_menu_kb("today"),
    )
    await callback.answer()


@router.callback_query(F.data == "j:back")
async def journal_back_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer("🛠 Админ-меню", reply_markup=admin_kb())
    await callback.answer()


@router.callback_query(F.data == "j:s")
async def journal_search_cb(callback: CallbackQuery, state: FSMContext) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(Flow.admin_log_search)
    await callback.message.answer(
        "🔎 Пришли текст, <code>@username</code> или <code>telegram_id</code>."
    )
    await callback.answer()


@router.callback_query(F.data == "j:date")
async def journal_date_cb(callback: CallbackQuery, state: FSMContext) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(Flow.admin_log_date)
    await callback.message.answer(
        "📅 Пришли дату в формате <code>ДД.ММ.ГГГГ</code> или <code>ГГГГ-ММ-ДД</code>."
    )
    await callback.answer()


@router.message(Flow.admin_log_date, F.text)
async def journal_date_do(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        await state.clear()
        return
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return
    parsed = timeutil.parse_date(message.text or "")
    if not parsed:
        await message.answer("Не понял дату. Пример: 24.11.2026")
        return
    await state.clear()
    label = parsed.strftime("%Y-%m-%d")
    await message.answer(
        f"🗂 Журнал за <b>{label}</b>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    _btn("📝 Посты", f"j:p:date:{label}:0"),
                    _btn("👤 Пользователи", f"j:u:date:{label}:0"),
                ],
                [
                    _btn("🛠 Действия", f"j:e:date:{label}:0"),
                    _btn("⚠️ Ошибки", f"j:x:date:{label}:0"),
                ],
                [
                    _btn("📤 CSV", f"j:csv:date:{label}"),
                    _btn("🗂 В меню", "j:m"),
                ],
            ]
        ),
    )


@router.callback_query(F.data == "j:bak")
async def journal_backup_cb(callback: CallbackQuery) -> None:
    if not is_owner(callback.from_user.id):
        await callback.answer("Только владелец", show_alert=True)
        return
    try:
        path = await db.backup_db_file("manual")
        await callback.message.answer_document(
            FSInputFile(path, filename=path.name),
            caption="💾 Резервная копия базы",
        )
        await db.log_event("export_db", actor_id=callback.from_user.id)
        await callback.answer("Бэкап отправлен")
    except Exception:
        logger.exception("journal backup")
        await callback.answer("Ошибка бэкапа", show_alert=True)


@router.callback_query(F.data.startswith("j:csv:"))
async def journal_csv_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    period = callback.data.split(":", 2)[2]
    try:
        await _send_csv(callback, period)
        await callback.answer("CSV отправлен")
    except Exception:
        logger.exception("journal csv")
        await callback.answer("Ошибка CSV", show_alert=True)


@router.callback_query(F.data.startswith("j:copy:"))
async def journal_copy_cb(callback: CallbackQuery) -> None:
    uid = callback.data.split(":", 2)[2]
    await callback.answer(f"ID: {uid}", show_alert=True)


@router.callback_query(F.data.startswith("j:p:"))
async def journal_posts_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    rest = callback.data.split(":", 2)[2]
    period, page_s = rest.rsplit(":", 1)
    await _show_posts_list(callback, period, int(page_s))
    await callback.answer()


@router.callback_query(F.data.startswith("j:u:"))
async def journal_users_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    rest = callback.data.split(":", 2)[2]
    period, page_s = rest.rsplit(":", 1)
    await _show_users_list(callback, period, int(page_s))
    await callback.answer()


@router.callback_query(F.data.startswith("j:r:"))
async def journal_reports_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, _, _status, page_s = callback.data.split(":")
    await _show_reports(callback, int(page_s))
    await callback.answer()


@router.callback_query(F.data.startswith("j:rp:"))
async def journal_post_reports_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, _, post_id, page_s = callback.data.split(":")
    await _show_post_reports(callback, int(post_id), int(page_s))
    await callback.answer()


@router.callback_query(F.data.startswith("j:e:") | F.data.startswith("j:x:"))
async def journal_events_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    prefix, rest = callback.data.split(":", 2)[1:]
    period, page_s = rest.rsplit(":", 1)
    await _show_events(callback, period, int(page_s), errors_only=(prefix == "x"))
    await callback.answer()


@router.callback_query(F.data.startswith("j:post:"))
async def journal_post_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, _, post_id = callback.data.split(":")
    await _show_post(callback, int(post_id))
    await callback.answer()


@router.callback_query(F.data.startswith("j:user:"))
async def journal_user_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, _, uid = callback.data.split(":")
    await _show_user(callback, int(uid))
    await callback.answer()


@router.callback_query(F.data.startswith("j:uh:"))
async def journal_user_history_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, _, uid, page_s = callback.data.split(":")
    await _show_user_posts(callback, int(uid), int(page_s))
    await callback.answer()


@router.callback_query(F.data.startswith("j:ui:"))
async def journal_user_incoming_cb(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, _, uid = callback.data.split(":")
    await _show_incoming(callback, int(uid))
    await callback.answer()


@router.message(Flow.admin_log_search, F.text)
async def journal_search_do(message: Message, state: FSMContext) -> None:
    if not await db.is_admin(message.from_user.id):
        await state.clear()
        return
    if message.text and message.text in ALL_BUTTONS:
        await state.clear()
        await _dispatch_menu(message, state)
        return
    query = (message.text or "").strip().lstrip("@")
    await state.clear()
    if not query:
        await message.answer("Пустой запрос.")
        return
    rows = []
    if query.isdigit():
        uid = int(query)
        user = await db.get_user(uid)
        if user:
            rows.append([_btn(f"👤 {journal.user_name(user)}", f"j:user:{uid}")])
        post = await db.get_post(uid)
        if post:
            rows.append(
                [
                    _btn(
                        f"📝 Пост #{post.get('post_no') or uid}",
                        f"j:post:{uid}",
                    )
                ]
            )
    users = await db.search_users(query, limit=6)
    posts = await db.search_posts(query, limit=6)
    for user in users:
        rows.append(
            [
                _btn(
                    f"👤 {journal.user_name(user)} · {user['telegram_id']}",
                    f"j:user:{user['telegram_id']}",
                )
            ]
        )
    for post in posts:
        no = post.get("post_no") or post.get("channel_msg_id")
        rows.append(
            [
                _btn(
                    f"📝 #{no} · {journal.user_name(post) or post.get('user_id')}",
                    f"j:post:{post['channel_msg_id']}",
                )
            ]
        )
    if not rows:
        await message.answer("🔎 Ничего не найдено.")
        return
    rows.append([_btn("🗂 В меню", "j:m")])
    await message.answer(
        f"🔎 Результаты по запросу <code>{html.escape(query)}</code>:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows[:12]),
    )


async def send_daily_digest(bot: Bot, day: str | None = None) -> None:
    if day is None:
        day = (timeutil.now_local() - timedelta(days=1)).strftime("%Y-%m-%d")
    start, end, label = timeutil.day_bounds(day)
    stats = await db.get_stats(start, end)
    posts = await db.list_posts(start, end, limit=3)
    lines = [
        f"📊 <b>Итоги за {label}</b>",
        f"Постов: <b>{stats['posts_period']}</b> · удалено: <b>{stats['posts_deleted']}</b>",
        f"Новых пользователей: <b>{stats['users_new']}</b> · активных: <b>{stats['users_active']}</b>",
        f"Жалоб открыто: <b>{stats['reports_open']}</b> · медиа на модерации: <b>{stats['media_pending']}</b>",
        f"Ошибок: <b>{stats['errors']}</b> · в муте: <b>{stats['muted']}</b>",
    ]
    if posts:
        lines.append("\n<b>Последние посты:</b>")
        for post in posts:
            no = post.get("post_no") or post.get("channel_msg_id")
            lines.append(
                f"• {journal.post_link(post['channel_msg_id'], f'#{no}')} · "
                f"{journal.user_name(post) or post.get('user_id')}"
            )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _btn("📝 Посты за день", f"j:p:date:{label}:0"),
                _btn("📤 CSV", f"j:csv:date:{label}"),
            ],
            [_btn("🗂 Журнал", "j:m")],
        ]
    )
    try:
        await journal.safe_call(
            lambda: bot.send_message(
                ADMIN_ID,
                "\n".join(lines),
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        )
        posts_file, events_file, _ = await _build_csv(f"date:{label}")
        await bot.send_document(ADMIN_ID, posts_file, caption=f"📤 Посты за {label}")
        if events_file:
            await bot.send_document(
                ADMIN_ID, events_file, caption=f"📤 События за {label}"
            )
    except Exception:
        logger.exception("daily digest")
    await journal.send_log(
        bot,
        "\n".join(lines[:5]) + "\n\n🗂 Журнал доступен в админ-меню.",
    )
    await db.log_event("daily_digest", data=stats)


async def daily_digest_loop(bot: Bot) -> None:
    while True:
        try:
            now = timeutil.now_local()
            target = now.replace(hour=9, minute=0, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            await asyncio.sleep((target - now).total_seconds())
            await send_daily_digest(bot)
            await db.cleanup_old_data()
            await db.cleanup_pending_media()
            await db.cleanup_backups(30)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("daily digest loop")
            await asyncio.sleep(3600)


async def keepalive_loop() -> None:
    """Не даём бесплатному Render усыпить сервис между сообщениями."""
    url = (
        os.getenv("RENDER_EXTERNAL_URL", "")
        or os.getenv("KEEPALIVE_URL", "")
    ).strip()
    if not url:
        return
    while True:
        await asyncio.sleep(10 * 60)
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20)
            ) as session:
                async with session.get(url) as response:
                    await response.read()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("keepalive request failed", exc_info=True)


def _since(seconds: int) -> str:
    return (timeutil.now_local() - timedelta(seconds=seconds)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


async def _notify_report_admins(
    bot: Bot,
    post: dict,
    reporter,
    report_id: int,
    reason: str,
    count: int,
) -> None:
    author = journal.user_link(
        post.get("user_id"),
        post.get("first_name") or post.get("username") or str(post.get("user_id")),
        post.get("username"),
    )
    reporter_link = journal.user_link(
        reporter.id,
        reporter.full_name or reporter.first_name or str(reporter.id),
        reporter.username,
    )
    text = (
        f"🚩 <b>Жалоба #{report_id}</b> на "
        f"{journal.post_link(post.get('channel_msg_id'), 'пост')}\n"
        f"Автор поста: {author}\n"
        f"Пожаловался: {reporter_link}\n"
        f"Причина: <b>{html.escape(reason or '—')}</b>\n"
        f"Жалоб на пост: <b>{count}</b>\n\n"
        f"{journal.post_preview(post)}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑 Удалить пост",
                    callback_data=f"ra:del:{post['channel_msg_id']}:{report_id}",
                ),
                InlineKeyboardButton(
                    text="🔇 Мут 1 ч",
                    callback_data=f"ra:mute:{post['user_id']}:{post['channel_msg_id']}:{report_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✅ Игнорировать",
                    callback_data=f"ra:ign:{report_id}",
                )
            ],
        ]
    )
    await journal.notify_admins(bot, text, reply_markup=kb)
    await journal.mirror_report(
        bot, post, reporter.id, report_id, reason, count
    )


async def _file_report(
    bot: Bot, token: str, reporter, reason: str
) -> tuple[bool, str]:
    session = await db.get_report_session(token)
    if not session:
        return False, "Жалоба устарела. Нажми кнопку под постом заново."
    if int(session["reporter_id"]) != int(reporter.id):
        return False, "Эта жалоба создана другим пользователем."
    post = await db.get_post(int(session["post_id"]))
    if not post or post.get("status") == "deleted":
        await db.delete_report_session(token)
        return False, "Пост уже удалён или не найден."
    await db.touch_user(
        reporter.id,
        username=reporter.username,
        first_name=reporter.first_name,
        last_name=reporter.last_name,
    )
    report_id = await db.add_report(
        int(session["post_id"]), reporter.id, reason[:REPORT_REASON_MAX]
    )
    await db.delete_report_session(token)
    if not report_id:
        return False, "Ты уже жаловался на этот пост."
    post = await db.get_post(int(session["post_id"])) or post
    count = int(post.get("report_count") or 1)
    await db.log_event(
        "report",
        actor_id=reporter.id,
        target_user_id=post.get("user_id"),
        post_id=post["channel_msg_id"],
        data={
            "report_id": report_id,
            "reason": reason[:REPORT_REASON_MAX],
            "report_count": count,
        },
    )
    # One notification per post, then only every fifth report. The journal
    # still keeps every report with its reporter and reason.
    if count == 1 or count % 5 == 0:
        await _notify_report_admins(bot, post, reporter, report_id, reason, count)
    return True, str(report_id)


@router.callback_query(F.data.startswith("report:"))
async def report_post(callback: CallbackQuery) -> None:
    token = callback.data.split(":", 1)[1]
    post = await db.get_post_by_token(token)
    if not post:
        await callback.answer("Пост не найден", show_alert=True)
        return
    if post.get("user_id") == callback.from_user.id:
        await callback.answer("Это твой пост", show_alert=True)
        return
    post_id = int(post["channel_msg_id"])
    if await db.has_report(post_id, callback.from_user.id):
        await callback.answer("Ты уже жаловался на этот пост", show_alert=True)
        return
    since_window = _since(REPORT_CLICK_WINDOW_SEC)
    clicks = await db.count_events_since(
        callback.from_user.id, "report_click", since_window
    )
    if clicks >= REPORT_CLICK_MAX:
        await db.log_event(
            "report_rate_limited",
            actor_id=callback.from_user.id,
            post_id=post_id,
            data={"clicks": clicks},
        )
        await callback.answer(
            "Слишком много жалоб за короткое время. Попробуй позже.",
            show_alert=True,
        )
        return
    since_day = _since(86400)
    reports_day = await db.count_reports_since(callback.from_user.id, since_day)
    if reports_day >= REPORT_MAX_PER_DAY:
        await callback.answer(
            "На сегодня лимит жалоб исчерпан.", show_alert=True
        )
        return
    reports_window = await db.count_reports_since(
        callback.from_user.id, since_window
    )
    if reports_window >= REPORT_MAX_PER_WINDOW:
        await db.log_event(
            "report_rate_limited",
            actor_id=callback.from_user.id,
            post_id=post_id,
            data={"window_reports": reports_window},
        )
        await callback.answer(
            "Слишком много жалоб за короткое время. Попробуй позже.",
            show_alert=True,
        )
        return
    session = await db.get_report_session_for(
        post_id, callback.from_user.id, _since(REPORT_SESSION_TTL_SEC)
    )
    if session:
        session_token = session["token"]
    else:
        # Remove a stale session (token expired or the user abandoned it).
        await db.delete_report_session_for(post_id, callback.from_user.id)
        session_token = make_report_token()
        created = await db.create_report_session(
            session_token, post_id, callback.from_user.id
        )
        if not created:
            session = await db.get_report_session_for(
                post_id, callback.from_user.id, _since(REPORT_SESSION_TTL_SEC)
            )
            if not session:
                await callback.answer("Не удалось создать жалобу", show_alert=True)
                return
            session_token = session["token"]
    await db.log_event(
        "report_click",
        actor_id=callback.from_user.id,
        post_id=post_id,
        data={"token": session_token},
    )
    text = (
        f"🚩 <b>Жалоба на пост "
        f"{journal.post_link(post_id, '#' + str(post.get('post_no') or post_id))}</b>\n\n"
        "Выбери причину жалобы. Админы увидят, кто пожаловался."
    )
    try:
        await callback.bot.send_message(
            callback.from_user.id,
            text,
            reply_markup=report_reason_kb(session_token),
            disable_web_page_preview=True,
        )
        await callback.answer("Выбери причину в личке с ботом")
    except Exception:
        logger.exception("report reason message")
        await callback.answer(
            "Сначала открой @SpletniGubkinabot и нажми /start, "
            "потом повтори жалобу.",
            show_alert=True,
        )


@router.callback_query(F.data.startswith("rep:"))
async def report_reason_cb(callback: CallbackQuery, state: FSMContext) -> None:
    try:
        _, token, reason = callback.data.split(":", 2)
    except ValueError:
        await callback.answer("Ошибка")
        return
    session = await db.get_report_session(token)
    if not session or int(session["reporter_id"]) != int(callback.from_user.id):
        await callback.answer("Жалоба устарела", show_alert=True)
        return
    if reason == "cancel":
        await db.delete_report_session(token)
        try:
            await callback.message.edit_text("Жалоба отменена.")
        except Exception:
            pass
        await callback.answer("Отменено")
        return
    if reason == "other":
        await state.set_state(Flow.report_reason)
        await state.update_data(report_token=token)
        try:
            await callback.message.edit_text(
                "✍️ Напиши причину жалобы одним сообщением "
                f"(до {REPORT_REASON_MAX} символов)."
            )
        except Exception:
            pass
        await callback.answer()
        return
    label = REPORT_REASONS.get(reason, reason)
    ok, result = await _file_report(
        callback.bot, token, callback.from_user, label
    )
    if ok:
        try:
            await callback.message.edit_text(
                f"✅ Жалоба отправлена.\nПричина: <b>{html.escape(label)}</b>"
            )
        except Exception:
            pass
        await callback.answer("Жалоба отправлена")
    else:
        try:
            await callback.message.edit_text(f"❌ {html.escape(result)}")
        except Exception:
            pass
        await callback.answer(result, show_alert=True)


@router.message(Flow.report_reason, F.text)
async def report_reason_text(message: Message, state: FSMContext) -> None:
    if message.chat.type != "private":
        await state.clear()
        return
    data = await state.get_data()
    token = data.get("report_token")
    if not token:
        await state.clear()
        await message.answer("Жалоба устарела. Нажми кнопку под постом заново.")
        return
    reason = (message.text or "").strip()
    if len(reason) < 3:
        await message.answer("Опиши причину подробнее (минимум 3 символа).")
        return
    await state.clear()
    ok, result = await _file_report(
        message.bot, token, message.from_user, reason[:REPORT_REASON_MAX]
    )
    if ok:
        await message.answer(
            "✅ Жалоба отправлена. Админы увидят причину и автора жалобы."
        )
    else:
        await message.answer(f"❌ {result}")


@router.callback_query(F.data.startswith("ra:"))
async def report_action(callback: CallbackQuery) -> None:
    if not await db.is_admin(callback.from_user.id):
        await callback.answer()
        return
    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "ign" and len(parts) >= 3:
        report_id = int(parts[2])
        await db.resolve_report(report_id, callback.from_user.id, "ignored")
        await db.log_event(
            "report_resolved",
            actor_id=callback.from_user.id,
            data={"report_id": report_id, "action": "ignored"},
        )
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.answer("Игнорировано")
        return
    if action == "del" and len(parts) >= 4:
        post_id, report_id = int(parts[2]), int(parts[3])
        try:
            await callback.bot.delete_message(channel_chat_id(), post_id)
        except Exception:
            logger.exception("delete reported post")
        await db.mark_post_deleted(post_id, callback.from_user.id)
        await db.resolve_report(report_id, callback.from_user.id, "resolved")
        await db.log_event(
            "post_deleted",
            actor_id=callback.from_user.id,
            post_id=post_id,
            data={"report_id": report_id},
        )
        await journal.mirror_admin(
            callback.bot,
            f"🗑 Пост {journal.post_link(post_id)} удалён по жалобе "
            f"{callback.from_user.id}",
        )
        try:
            await callback.message.edit_text(
                (callback.message.html_text or "") + "\n\n🗑 <b>Удалён</b>"
            )
        except Exception:
            pass
        await callback.answer("Пост удалён")
        return
    if action in ("mute", "mute24") and len(parts) >= 5:
        uid, post_id, report_id = int(parts[2]), int(parts[3]), int(parts[4])
        minutes = 1440 if action == "mute24" else 60
        await db.set_mute(uid, time.time() + minutes * 60)
        if report_id:
            await db.resolve_report(report_id, callback.from_user.id, "resolved")
        await db.log_event(
            "mute",
            actor_id=callback.from_user.id,
            target_user_id=uid,
            post_id=post_id or None,
            data={"minutes": minutes, "reason": "report"},
        )
        await journal.mirror_admin(
            callback.bot,
            f"🔇 Мут {minutes // 60} ч: {journal.user_link(uid)}"
            + (f" по жалобе на {journal.post_link(post_id)}" if post_id else ""),
        )
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.answer("Мут выдан")
        return
    if action in ("ban", "unban") and len(parts) >= 3:
        uid = int(parts[2])
        blocked = action == "ban"
        await db.set_blocked(uid, blocked)
        await db.log_event(
            "admin_ban" if blocked else "admin_unban",
            actor_id=callback.from_user.id,
            target_user_id=uid,
        )
        await journal.mirror_admin(
            callback.bot,
            ("🚫 Заблокирован " if blocked else "✅ Разблокирован ")
            + journal.user_link(uid),
        )
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.answer("Готово")
        return
    await callback.answer("Не понял действие")


@router.message(F.text)
async def text_msg(message: Message, state: FSMContext) -> None:
    if message.text and message.text in ALL_BUTTONS:
        return
    await state.clear()
    await publish_text(message)


async def handle_health(request):
    return web.Response(text="ok")


async def run_health_server() -> None:
    port_raw = os.getenv("PORT", "").strip()
    if not port_raw:
        logger.info("PORT is not set; health server disabled (polling-only bot)")
        return
    app = web.Application()
    app.router.add_get("/", handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(port_raw))
    await site.start()
    logger.info("Health server listening on 0.0.0.0:%s", port_raw)


async def check_permissions(bot: Bot) -> None:
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(channel_chat_id(), me.id)
        missing: list[str] = []
        if member.status not in ("administrator", "creator"):
            missing.append("бот не админ канала")
        else:
            for attr, label in (
                ("can_post_messages", "публикация сообщений"),
                ("can_delete_messages", "удаление сообщений"),
                ("can_restrict_members", "ограничение участников"),
            ):
                if not getattr(member, attr, False):
                    missing.append(label)
        if missing:
            text = (
                "🔑 <b>Не хватает прав в канале</b>\n"
                + "\n".join(f"• {item}" for item in missing)
                + "\n\nВыдай боту права администратора канала."
            )
            await journal.notify_admins(bot, text)
            await journal.mirror_error(bot, "Не хватает прав: " + ", ".join(missing))
            await db.log_event(
                "permissions_missing",
                severity="error",
                data={"missing": missing},
            )
        if LOG_CHAT_ID:
            try:
                log_member = await bot.get_chat_member(LOG_CHAT_ID, me.id)
                if log_member.status not in (
                    "member",
                    "administrator",
                    "creator",
                ):
                    await journal.notify_admins(
                        bot,
                        "⚠️ Бот не состоит в лог-группе. Добавь его в лог-группу.",
                    )
            except Exception:
                logger.exception("log chat membership check")
    except Exception:
        logger.exception("check_permissions")


async def main() -> None:
    logger.info("Using database: %s", db.DB_PATH)
    await db.init_db()
    await db.ensure_main_admin(ADMIN_ID)
    await db.cleanup_pending_media()
    await run_health_server()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    me = await bot.get_me()
    await load_counter(bot)
    await check_permissions(bot)
    dp = Dispatcher(storage=SQLiteStorage())
    dp.message.middleware(RetryMiddleware())
    dp.callback_query.middleware(RetryMiddleware())
    dp.message.middleware(ErrorLogMiddleware())
    dp.callback_query.middleware(ErrorLogMiddleware())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    digest_task = asyncio.create_task(daily_digest_loop(bot))
    keepalive_task = asyncio.create_task(keepalive_loop())
    await db.log_event(
        "bot_start", actor_id=me.id, data={"username": me.username}
    )
    await journal.send_log(
        bot,
        f"🚀 <b>Бот запущен</b>\n@{html.escape(me.username or '')}\n"
        f"База: <code>{html.escape(str(db.DB_PATH))}</code>",
    )
    try:
        await dp.start_polling(bot)
    finally:
        digest_task.cancel()
        keepalive_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
