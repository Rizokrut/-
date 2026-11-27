from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import aiosqlite

from timeutil import now_str


def _default_db_path() -> str:
    """DB_PATH env wins; otherwise /data (FadeHost) or the working directory."""
    configured = os.getenv("DB_PATH", "").strip()
    if configured:
        return configured
    data_dir = Path("/data")
    if data_dir.is_dir():
        return str(data_dir / "gossip.db")
    return "gossip.db"


DB_PATH = _default_db_path()
DB_FILE = Path(DB_PATH)
if DB_FILE.parent != Path("."):
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)

DEFAULT_COOLDOWN_MIN = 1
DEFAULT_NIGHT_MODE = 1  # 1 = вкл, 0 = выкл
SCHEMA_VERSION = 2

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id INTEGER PRIMARY KEY,
    nick TEXT,
    nick_changed_at TEXT,
    last_seen_at TEXT,
    last_nick TEXT,
    username TEXT,
    first_name TEXT,
    last_name TEXT,
    created_at TEXT,
    is_blocked INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS rate (
    telegram_id INTEGER PRIMARY KEY,
    last_sent_at REAL,
    streak INTEGER DEFAULT 0,
    muted_until REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS posts (
    channel_msg_id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT,
    post_no INTEGER,
    kind TEXT DEFAULT 'text',
    text TEXT,
    caption TEXT,
    file_id TEXT,
    media_group_id TEXT,
    nick TEXT,
    status TEXT DEFAULT 'published',
    deleted_at TEXT,
    deleted_by INTEGER,
    reply_to INTEGER,
    report_token TEXT,
    report_count INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS admins (
    telegram_id INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incoming (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER,
    message_id INTEGER,
    kind TEXT,
    text TEXT,
    caption TEXT,
    file_id TEXT,
    file_name TEXT,
    file_size INTEGER,
    status TEXT DEFAULT 'received',
    reason TEXT,
    post_id INTEGER,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT,
    type TEXT,
    severity TEXT DEFAULT 'info',
    actor_id INTEGER,
    target_user_id INTEGER,
    post_id INTEGER,
    chat_id INTEGER,
    message_id INTEGER,
    data TEXT
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    reporter_id INTEGER NOT NULL,
    reason TEXT,
    status TEXT DEFAULT 'open',
    created_at TEXT,
    resolved_by INTEGER,
    resolved_at TEXT,
    UNIQUE(post_id, reporter_id)
);

CREATE TABLE IF NOT EXISTS report_sessions (
    token TEXT PRIMARY KEY,
    post_id INTEGER NOT NULL,
    reporter_id INTEGER NOT NULL,
    created_at TEXT,
    UNIQUE(post_id, reporter_id)
);

CREATE TABLE IF NOT EXISTS media_pending (
    key TEXT PRIMARY KEY,
    user_id INTEGER,
    chat_id INTEGER,
    message_id INTEGER,
    kind TEXT,
    caption TEXT,
    reply_to INTEGER,
    file_id TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS fsm_states (
    key TEXT PRIMARY KEY,
    state TEXT,
    data TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS broadcasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER,
    source_chat_id INTEGER,
    source_message_id INTEGER,
    total INTEGER DEFAULT 0,
    sent INTEGER DEFAULT 0,
    failed INTEGER DEFAULT 0,
    status TEXT DEFAULT 'running',
    created_at TEXT,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_posts_created ON posts(created_at);
CREATE INDEX IF NOT EXISTS idx_posts_user ON posts(user_id);
CREATE INDEX IF NOT EXISTS idx_incoming_created ON incoming(created_at);
CREATE INDEX IF NOT EXISTS idx_incoming_user ON incoming(user_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_incoming_msg
    ON incoming(user_id, chat_id, message_id) WHERE message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);
CREATE INDEX IF NOT EXISTS idx_events_severity ON events(severity);
CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status);
CREATE INDEX IF NOT EXISTS idx_reports_post ON reports(post_id);
CREATE INDEX IF NOT EXISTS idx_report_sessions_created ON report_sessions(created_at);
CREATE INDEX IF NOT EXISTS idx_fsm_updated ON fsm_states(updated_at);
"""


@asynccontextmanager
async def connect() -> AsyncIterator[aiosqlite.Connection]:
    db = await aiosqlite.connect(DB_PATH)
    await db.execute("PRAGMA busy_timeout=5000")
    try:
        yield db
    finally:
        await db.close()


async def _columns(db: aiosqlite.Connection, table: str) -> set[str]:
    rows = await (await db.execute(f"PRAGMA table_info({table})")).fetchall()
    return {row[1] for row in rows}


async def _add_column(
    db: aiosqlite.Connection, table: str, name: str, definition: str
) -> None:
    if name not in await _columns(db, table):
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


async def init_db() -> None:
    async with connect() as db:
        try:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            # Some filesystems do not support WAL; the bot still works without it.
            pass
        await db.executescript(SCHEMA_SQL)

        # Old versions of the database were created with fewer columns.
        for name, definition in (
            ("username", "TEXT"),
            ("first_name", "TEXT"),
            ("last_name", "TEXT"),
            ("created_at", "TEXT"),
            ("is_blocked", "INTEGER DEFAULT 0"),
        ):
            await _add_column(db, "users", name, definition)

        for name, definition in (
            ("post_no", "INTEGER"),
            ("kind", "TEXT DEFAULT 'text'"),
            ("text", "TEXT"),
            ("caption", "TEXT"),
            ("file_id", "TEXT"),
            ("media_group_id", "TEXT"),
            ("nick", "TEXT"),
            ("status", "TEXT DEFAULT 'published'"),
            ("deleted_at", "TEXT"),
            ("deleted_by", "INTEGER"),
            ("reply_to", "INTEGER"),
            ("report_token", "TEXT"),
            ("report_count", "INTEGER DEFAULT 0"),
        ):
            await _add_column(db, "posts", name, definition)

        # These indexes depend on columns added by the migration above.
        await db.execute("CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status)")
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_report_token "
            "ON posts(report_token) WHERE report_token IS NOT NULL"
        )

        await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('cooldown_min', ?)",
            (str(DEFAULT_COOLDOWN_MIN),),
        )
        await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('night_mode', ?)",
            (str(DEFAULT_NIGHT_MODE),),
        )
        await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        await db.commit()


# ─── settings ─────────────────────────────────────────────────────────────────


async def get_setting(key: str, default: str = "") -> str:
    try:
        async with connect() as db:
            row = await (
                await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
            ).fetchone()
            return row[0] if row else default
    except Exception:
        return default


async def set_setting(key: str, value: str) -> None:
    async with connect() as db:
        await db.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        await db.commit()


async def get_cooldown_min() -> int:
    raw = await get_setting("cooldown_min", str(DEFAULT_COOLDOWN_MIN))
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_COOLDOWN_MIN


async def set_cooldown_min(minutes: int) -> None:
    await set_setting("cooldown_min", str(max(0, minutes)))


async def get_night_mode() -> bool:
    raw = await get_setting("night_mode", str(DEFAULT_NIGHT_MODE))
    return raw not in ("0", "false", "False", "")


async def set_night_mode(enabled: bool) -> None:
    await set_setting("night_mode", "1" if enabled else "0")


async def get_post_counter() -> int:
    raw = await get_setting("post_counter", "0")
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


async def set_post_counter(value: int) -> None:
    await set_setting("post_counter", str(max(0, int(value))))


async def next_post_number() -> int:
    """Atomically reserve the next channel post number."""
    async with connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (
            await db.execute("SELECT value FROM settings WHERE key = 'post_counter'")
        ).fetchone()
        number = int(row[0]) if row else 0
        number += 1
        await db.execute(
            """
            INSERT INTO settings (key, value) VALUES ('post_counter', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (str(number),),
        )
        await db.commit()
        return number


# ─── admins ───────────────────────────────────────────────────────────────────


async def ensure_main_admin(main_admin_id: int) -> None:
    if not main_admin_id:
        return
    async with connect() as db:
        await db.execute(
            "INSERT OR IGNORE INTO admins (telegram_id) VALUES (?)",
            (main_admin_id,),
        )
        await db.commit()


async def is_admin(telegram_id: int) -> bool:
    async with connect() as db:
        row = await (
            await db.execute(
                "SELECT 1 FROM admins WHERE telegram_id = ?", (telegram_id,)
            )
        ).fetchone()
        return row is not None


async def add_admin(telegram_id: int) -> bool:
    async with connect() as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO admins (telegram_id) VALUES (?)",
            (telegram_id,),
        )
        await db.commit()
        return cur.rowcount > 0


async def remove_admin(telegram_id: int, protect_id: int) -> str:
    if telegram_id == protect_id:
        return "protected"
    async with connect() as db:
        cur = await db.execute(
            "DELETE FROM admins WHERE telegram_id = ?", (telegram_id,)
        )
        await db.commit()
        if cur.rowcount == 0:
            return "not_found"
        return "ok"


async def list_admins() -> list[int]:
    async with connect() as db:
        rows = await (
            await db.execute("SELECT telegram_id FROM admins ORDER BY telegram_id")
        ).fetchall()
        return [int(row[0]) for row in rows]


# ─── users / nicks ────────────────────────────────────────────────────────────


async def get_user(telegram_id: int) -> dict | None:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        row = await (
            await db.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            )
        ).fetchone()
        return dict(row) if row else None


async def touch_user(
    telegram_id: int,
    *,
    username: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
) -> None:
    """Remember that the user talked to the bot, with the latest profile fields."""
    async with connect() as db:
        await db.execute(
            """
            INSERT INTO users
                (telegram_id, nick, nick_changed_at, last_seen_at,
                 username, first_name, last_name, created_at)
            VALUES (?, NULL, NULL, ?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                last_seen_at = excluded.last_seen_at,
                username = COALESCE(excluded.username, users.username),
                first_name = COALESCE(excluded.first_name, users.first_name),
                last_name = COALESCE(excluded.last_name, users.last_name)
            """,
            (
                telegram_id,
                now_str(),
                username,
                first_name,
                last_name,
                now_str(),
            ),
        )
        await db.commit()


async def set_blocked(telegram_id: int, blocked: bool) -> None:
    async with connect() as db:
        await db.execute(
            "UPDATE users SET is_blocked = ? WHERE telegram_id = ?",
            (1 if blocked else 0, telegram_id),
        )
        await db.commit()


async def is_blocked(telegram_id: int) -> bool:
    async with connect() as db:
        row = await (
            await db.execute(
                "SELECT is_blocked FROM users WHERE telegram_id = ?", (telegram_id,)
            )
        ).fetchone()
        return bool(row and row[0])


async def get_nick(telegram_id: int) -> str | None:
    user = await get_user(telegram_id)
    if not user:
        return None
    nick = (user.get("nick") or "").strip()
    return nick or None


async def get_last_nick(telegram_id: int) -> str | None:
    user = await get_user(telegram_id)
    if not user:
        return None
    last = (user.get("last_nick") or "").strip()
    return last or None


async def set_nick(telegram_id: int, nick: str, *, bump_changed: bool = True) -> None:
    async with connect() as db:
        if bump_changed:
            await db.execute(
                """
                INSERT INTO users
                    (telegram_id, nick, last_nick, nick_changed_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    nick = excluded.nick,
                    last_nick = excluded.last_nick,
                    nick_changed_at = excluded.nick_changed_at,
                    last_seen_at = excluded.last_seen_at
                """,
                (telegram_id, nick, nick, now_str(), now_str()),
            )
        else:
            await db.execute(
                """
                INSERT INTO users (telegram_id, nick, last_nick, last_seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    nick = excluded.nick,
                    last_nick = excluded.last_nick,
                    last_seen_at = excluded.last_seen_at
                """,
                (telegram_id, nick, nick, now_str()),
            )
        await db.commit()


async def clear_nick(telegram_id: int) -> None:
    async with connect() as db:
        await db.execute(
            """
            INSERT INTO users (telegram_id, nick, last_seen_at)
            VALUES (?, NULL, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                nick = NULL,
                last_seen_at = excluded.last_seen_at
            """,
            (telegram_id, now_str()),
        )
        await db.commit()


# ─── rate / mute ──────────────────────────────────────────────────────────────


async def get_rate(telegram_id: int) -> dict:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        row = await (
            await db.execute(
                "SELECT last_sent_at, streak, muted_until FROM rate WHERE telegram_id = ?",
                (telegram_id,),
            )
        ).fetchone()
        if not row:
            return {"last_sent_at": None, "streak": 0, "muted_until": 0}
        return dict(row)


async def set_rate(
    telegram_id: int,
    last_sent_at: float,
    streak: int,
    muted_until: float,
) -> None:
    async with connect() as db:
        await db.execute(
            """
            INSERT INTO rate (telegram_id, last_sent_at, streak, muted_until)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                last_sent_at = excluded.last_sent_at,
                streak = excluded.streak,
                muted_until = excluded.muted_until
            """,
            (telegram_id, last_sent_at, streak, muted_until),
        )
        await db.commit()


async def set_mute(telegram_id: int, muted_until: float) -> None:
    rate = await get_rate(telegram_id)
    await set_rate(
        telegram_id,
        rate.get("last_sent_at") or 0,
        rate.get("streak") or 0,
        muted_until,
    )


# ─── posts / incoming ─────────────────────────────────────────────────────────


async def save_post(
    channel_msg_id: int,
    user_id: int,
    *,
    post_no: int | None = None,
    kind: str = "text",
    text: str | None = None,
    caption: str | None = None,
    file_id: str | None = None,
    media_group_id: str | None = None,
    nick: str | None = None,
    status: str = "published",
    reply_to: int | None = None,
    report_token: str | None = None,
) -> None:
    async with connect() as db:
        await db.execute(
            """
            INSERT INTO posts
                (channel_msg_id, user_id, created_at, post_no, kind, text, caption,
                 file_id, media_group_id, nick, status, reply_to, report_token)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_msg_id) DO UPDATE SET
                user_id = excluded.user_id,
                post_no = COALESCE(excluded.post_no, posts.post_no),
                kind = excluded.kind,
                text = COALESCE(excluded.text, posts.text),
                caption = COALESCE(excluded.caption, posts.caption),
                file_id = COALESCE(excluded.file_id, posts.file_id),
                media_group_id = COALESCE(excluded.media_group_id, posts.media_group_id),
                nick = COALESCE(excluded.nick, posts.nick),
                status = excluded.status,
                reply_to = COALESCE(excluded.reply_to, posts.reply_to),
                report_token = COALESCE(excluded.report_token, posts.report_token)
            """,
            (
                channel_msg_id,
                user_id,
                now_str(),
                post_no,
                kind,
                text,
                caption,
                file_id,
                media_group_id,
                nick,
                status,
                reply_to,
                report_token,
            ),
        )
        await db.commit()


async def get_post_author(channel_msg_id: int) -> int | None:
    async with connect() as db:
        row = await (
            await db.execute(
                "SELECT user_id FROM posts WHERE channel_msg_id = ?",
                (channel_msg_id,),
            )
        ).fetchone()
        return int(row[0]) if row else None


async def get_post(channel_msg_id: int) -> dict | None:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        row = await (
            await db.execute(
                """
                SELECT p.*, u.username, u.first_name, u.last_name
                FROM posts p
                LEFT JOIN users u ON u.telegram_id = p.user_id
                WHERE p.channel_msg_id = ?
                """,
                (channel_msg_id,),
            )
        ).fetchone()
        return dict(row) if row else None


async def get_post_by_token(token: str) -> dict | None:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        row = await (
            await db.execute(
                """
                SELECT p.*, u.username, u.first_name, u.last_name
                FROM posts p
                LEFT JOIN users u ON u.telegram_id = p.user_id
                WHERE p.report_token = ?
                """,
                (token,),
            )
        ).fetchone()
        return dict(row) if row else None


async def mark_post_deleted(channel_msg_id: int, deleted_by: int | None) -> None:
    async with connect() as db:
        await db.execute(
            """
            UPDATE posts
            SET status = 'deleted', deleted_at = ?, deleted_by = ?
            WHERE channel_msg_id = ?
            """,
            (now_str(), deleted_by, channel_msg_id),
        )
        await db.commit()


async def list_post_authors(limit: int = 40) -> list[int]:
    async with connect() as db:
        rows = await (
            await db.execute(
                """
                SELECT user_id FROM posts
                GROUP BY user_id
                ORDER BY MAX(created_at) DESC
                LIMIT ?
                """,
                (limit,),
            )
        ).fetchall()
        return [int(row[0]) for row in rows]


async def list_all_post_authors() -> list[int]:
    async with connect() as db:
        rows = await (
            await db.execute(
                """
                SELECT user_id FROM posts
                GROUP BY user_id
                ORDER BY MAX(created_at) DESC
                """
            )
        ).fetchall()
        return [int(row[0]) for row in rows]


async def list_posts(
    start: str,
    end: str,
    *,
    limit: int = 10,
    offset: int = 0,
    user_id: int | None = None,
    search: str | None = None,
) -> list[dict]:
    sql = """
        SELECT p.*, u.username, u.first_name, u.last_name
        FROM posts p
        LEFT JOIN users u ON u.telegram_id = p.user_id
        WHERE p.created_at >= ? AND p.created_at < ?
    """
    params: list[Any] = [start, end]
    if user_id is not None:
        sql += " AND p.user_id = ?"
        params.append(user_id)
    if search:
        sql += " AND (p.text LIKE ? OR p.caption LIKE ? OR p.nick LIKE ?)"
        like = f"%{search}%"
        params.extend([like, like, like])
    sql += " ORDER BY p.created_at DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute(sql, params)).fetchall()
        return [dict(row) for row in rows]


async def count_posts(
    start: str,
    end: str,
    *,
    user_id: int | None = None,
    search: str | None = None,
) -> int:
    sql = "SELECT COUNT(*) FROM posts WHERE created_at >= ? AND created_at < ?"
    params: list[Any] = [start, end]
    if user_id is not None:
        sql += " AND user_id = ?"
        params.append(user_id)
    if search:
        sql += " AND (text LIKE ? OR caption LIKE ? OR nick LIKE ?)"
        like = f"%{search}%"
        params.extend([like, like, like])
    async with connect() as db:
        row = await (await db.execute(sql, params)).fetchone()
        return int(row[0]) if row else 0


async def list_user_posts(user_id: int, limit: int = 10, offset: int = 0) -> list[dict]:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (
            await db.execute(
                """
                SELECT p.*, u.username, u.first_name, u.last_name
                FROM posts p
                LEFT JOIN users u ON u.telegram_id = p.user_id
                WHERE p.user_id = ?
                ORDER BY p.created_at DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, limit, offset),
            )
        ).fetchall()
        return [dict(row) for row in rows]


async def list_users(
    start: str, end: str, *, limit: int = 10, offset: int = 0
) -> list[dict]:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (
            await db.execute(
                """
                SELECT u.*,
                       (SELECT COUNT(*) FROM posts p WHERE p.user_id = u.telegram_id) AS posts_count,
                       (SELECT COUNT(*) FROM reports r WHERE r.reporter_id = u.telegram_id) AS reports_made
                FROM users u
                WHERE u.last_seen_at >= ? AND u.last_seen_at < ?
                ORDER BY u.last_seen_at DESC
                LIMIT ? OFFSET ?
                """,
                (start, end, limit, offset),
            )
        ).fetchall()
        return [dict(row) for row in rows]


async def count_users(start: str, end: str) -> int:
    async with connect() as db:
        row = await (
            await db.execute(
                "SELECT COUNT(*) FROM users WHERE last_seen_at >= ? AND last_seen_at < ?",
                (start, end),
            )
        ).fetchone()
        return int(row[0]) if row else 0


async def search_users(query: str, limit: int = 10) -> list[dict]:
    raw = (query or "").strip().lstrip("@")
    like = f"%{raw}%"
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (
            await db.execute(
                """
                SELECT * FROM users
                WHERE CAST(telegram_id AS TEXT) = ?
                   OR username LIKE ? COLLATE NOCASE
                   OR first_name LIKE ? COLLATE NOCASE
                   OR last_name LIKE ? COLLATE NOCASE
                   OR nick LIKE ? COLLATE NOCASE
                ORDER BY last_seen_at DESC
                LIMIT ?
                """,
                (raw, like, like, like, like, limit),
            )
        ).fetchall()
        return [dict(row) for row in rows]


async def search_posts(query: str, limit: int = 10) -> list[dict]:
    like = f"%{query.strip()}%"
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (
            await db.execute(
                """
                SELECT p.*, u.username, u.first_name, u.last_name
                FROM posts p
                LEFT JOIN users u ON u.telegram_id = p.user_id
                WHERE p.text LIKE ? OR p.caption LIKE ? OR p.nick LIKE ?
                ORDER BY p.created_at DESC
                LIMIT ?
                """,
                (like, like, like, limit),
            )
        ).fetchall()
        return [dict(row) for row in rows]


async def count_user_posts(user_id: int) -> int:
    async with connect() as db:
        row = await (
            await db.execute(
                "SELECT COUNT(*) FROM posts WHERE user_id = ?", (user_id,)
            )
        ).fetchone()
        return int(row[0]) if row else 0


async def get_user_stats(user_id: int) -> dict:
    async with connect() as db:
        async def one(sql: str, params: tuple = ()) -> int:
            row = await (await db.execute(sql, params)).fetchone()
            return int(row[0]) if row else 0

        return {
            "posts": await one(
                "SELECT COUNT(*) FROM posts WHERE user_id = ?", (user_id,)
            ),
            "deleted": await one(
                "SELECT COUNT(*) FROM posts WHERE user_id = ? AND status = 'deleted'",
                (user_id,),
            ),
            "rejected": await one(
                "SELECT COUNT(*) FROM incoming WHERE user_id = ? AND status = 'rejected'",
                (user_id,),
            ),
            "reports": await one(
                "SELECT COUNT(*) FROM reports WHERE post_id IN "
                "(SELECT channel_msg_id FROM posts WHERE user_id = ?)",
                (user_id,),
            ),
            "reports_made": await one(
                "SELECT COUNT(*) FROM reports WHERE reporter_id = ?", (user_id,)
            ),
        }


async def list_incoming(user_id: int, limit: int = 10) -> list[dict]:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (
            await db.execute(
                """
                SELECT * FROM incoming
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, limit),
            )
        ).fetchall()
        return [dict(row) for row in rows]


async def log_incoming(
    *,
    user_id: int,
    chat_id: int | None,
    message_id: int | None,
    kind: str,
    text: str | None = None,
    caption: str | None = None,
    file_id: str | None = None,
    file_name: str | None = None,
    file_size: int | None = None,
    status: str = "received",
    reason: str | None = None,
) -> None:
    async with connect() as db:
        await db.execute(
            """
            INSERT OR IGNORE INTO incoming
                (user_id, chat_id, message_id, kind, text, caption, file_id,
                 file_name, file_size, status, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                chat_id,
                message_id,
                kind,
                text,
                caption,
                file_id,
                file_name,
                file_size,
                status,
                reason,
                now_str(),
            ),
        )
        await db.commit()


async def update_incoming_status(
    user_id: int,
    chat_id: int | None,
    message_id: int | None,
    *,
    status: str,
    reason: str | None = None,
    post_id: int | None = None,
) -> None:
    async with connect() as db:
        await db.execute(
            """
            UPDATE incoming
            SET status = ?, reason = COALESCE(?, reason),
                post_id = COALESCE(?, post_id)
            WHERE user_id = ? AND chat_id = ? AND message_id = ?
            """,
            (status, reason, post_id, user_id, chat_id, message_id),
        )
        await db.commit()


# ─── events / reports ─────────────────────────────────────────────────────────


async def log_event(
    event_type: str,
    *,
    severity: str = "info",
    actor_id: int | None = None,
    target_user_id: int | None = None,
    post_id: int | None = None,
    chat_id: int | None = None,
    message_id: int | None = None,
    data: dict | None = None,
) -> None:
    async with connect() as db:
        await db.execute(
            """
            INSERT INTO events
                (ts, type, severity, actor_id, target_user_id, post_id,
                 chat_id, message_id, data)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_str(),
                event_type,
                severity,
                actor_id,
                target_user_id,
                post_id,
                chat_id,
                message_id,
                json.dumps(data or {}, ensure_ascii=False, default=str),
            ),
        )
        await db.commit()


async def add_report(post_id: int, reporter_id: int, reason: str = "") -> int | None:
    async with connect() as db:
        cur = await db.execute(
            """
            INSERT OR IGNORE INTO reports
                (post_id, reporter_id, reason, status, created_at)
            VALUES (?, ?, ?, 'open', ?)
            """,
            (post_id, reporter_id, reason, now_str()),
        )
        if cur.rowcount == 0:
            await db.commit()
            return None
        await db.execute(
            "UPDATE posts SET report_count = report_count + 1 WHERE channel_msg_id = ?",
            (post_id,),
        )
        await db.commit()
        return int(cur.lastrowid or 0)


async def resolve_report(
    report_id: int, admin_id: int, status: str = "resolved"
) -> None:
    async with connect() as db:
        await db.execute(
            """
            UPDATE reports
            SET status = ?, resolved_by = ?, resolved_at = ?
            WHERE id = ? AND status = 'open'
            """,
            (status, admin_id, now_str(), report_id),
        )
        await db.commit()


async def list_reports(
    status: str = "open", *, limit: int = 10, offset: int = 0
) -> list[dict]:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (
            await db.execute(
                """
                SELECT r.*, p.post_no, p.text, p.caption, p.kind, p.user_id,
                       u.username AS reporter_username,
                       u.first_name AS reporter_first_name,
                       u.last_name AS reporter_last_name
                FROM reports r
                LEFT JOIN posts p ON p.channel_msg_id = r.post_id
                LEFT JOIN users u ON u.telegram_id = r.reporter_id
                WHERE r.status = ?
                ORDER BY r.created_at DESC
                LIMIT ? OFFSET ?
                """,
                (status, limit, offset),
            )
        ).fetchall()
        return [dict(row) for row in rows]


async def list_reports_for_post(
    post_id: int, *, limit: int = 10, offset: int = 0
) -> list[dict]:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (
            await db.execute(
                """
                SELECT r.*, p.post_no, p.text, p.caption, p.kind, p.user_id,
                       u.username AS reporter_username,
                       u.first_name AS reporter_first_name,
                       u.last_name AS reporter_last_name
                FROM reports r
                LEFT JOIN posts p ON p.channel_msg_id = r.post_id
                LEFT JOIN users u ON u.telegram_id = r.reporter_id
                WHERE r.post_id = ?
                ORDER BY r.created_at DESC
                LIMIT ? OFFSET ?
                """,
                (post_id, limit, offset),
            )
        ).fetchall()
        return [dict(row) for row in rows]


async def count_reports_for_post(post_id: int) -> int:
    async with connect() as db:
        row = await (
            await db.execute(
                "SELECT COUNT(*) FROM reports WHERE post_id = ?", (post_id,)
            )
        ).fetchone()
        return int(row[0]) if row else 0


async def count_reports(status: str = "open") -> int:
    async with connect() as db:
        row = await (
            await db.execute(
                "SELECT COUNT(*) FROM reports WHERE status = ?", (status,)
            )
        ).fetchone()
        return int(row[0]) if row else 0


async def has_report(post_id: int, reporter_id: int) -> bool:
    async with connect() as db:
        row = await (
            await db.execute(
                "SELECT 1 FROM reports WHERE post_id = ? AND reporter_id = ?",
                (post_id, reporter_id),
            )
        ).fetchone()
        return row is not None


async def count_reports_since(reporter_id: int, since: str) -> int:
    async with connect() as db:
        row = await (
            await db.execute(
                """
                SELECT COUNT(*) FROM reports
                WHERE reporter_id = ? AND created_at >= ?
                """,
                (reporter_id, since),
            )
        ).fetchone()
        return int(row[0]) if row else 0


async def count_events_since(actor_id: int, event_type: str, since: str) -> int:
    async with connect() as db:
        row = await (
            await db.execute(
                """
                SELECT COUNT(*) FROM events
                WHERE actor_id = ? AND type = ? AND ts >= ?
                """,
                (actor_id, event_type, since),
            )
        ).fetchone()
        return int(row[0]) if row else 0


async def create_report_session(
    token: str, post_id: int, reporter_id: int
) -> bool:
    async with connect() as db:
        cur = await db.execute(
            """
            INSERT OR IGNORE INTO report_sessions
                (token, post_id, reporter_id, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (token, post_id, reporter_id, now_str()),
        )
        await db.commit()
        return cur.rowcount > 0


async def get_report_session(token: str) -> dict | None:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        row = await (
            await db.execute(
                "SELECT * FROM report_sessions WHERE token = ?", (token,)
            )
        ).fetchone()
        return dict(row) if row else None


async def get_report_session_for(
    post_id: int, reporter_id: int, since: str
) -> dict | None:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        row = await (
            await db.execute(
                """
                SELECT * FROM report_sessions
                WHERE post_id = ? AND reporter_id = ? AND created_at >= ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (post_id, reporter_id, since),
            )
        ).fetchone()
        return dict(row) if row else None


async def delete_report_session(token: str) -> None:
    async with connect() as db:
        await db.execute("DELETE FROM report_sessions WHERE token = ?", (token,))
        await db.commit()


async def delete_report_session_for(post_id: int, reporter_id: int) -> None:
    async with connect() as db:
        await db.execute(
            "DELETE FROM report_sessions WHERE post_id = ? AND reporter_id = ?",
            (post_id, reporter_id),
        )
        await db.commit()


async def list_events(
    start: str,
    end: str,
    *,
    severity: str | None = None,
    event_type: str | None = None,
    limit: int = 10,
    offset: int = 0,
) -> list[dict]:
    sql = "SELECT * FROM events WHERE ts >= ? AND ts < ?"
    params: list[Any] = [start, end]
    if severity:
        sql += " AND severity = ?"
        params.append(severity)
    if event_type:
        sql += " AND type = ?"
        params.append(event_type)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute(sql, params)).fetchall()
        return [dict(row) for row in rows]


async def count_events(
    start: str,
    end: str,
    *,
    severity: str | None = None,
    event_type: str | None = None,
) -> int:
    sql = "SELECT COUNT(*) FROM events WHERE ts >= ? AND ts < ?"
    params: list[Any] = [start, end]
    if severity:
        sql += " AND severity = ?"
        params.append(severity)
    if event_type:
        sql += " AND type = ?"
        params.append(event_type)
    async with connect() as db:
        row = await (await db.execute(sql, params)).fetchone()
        return int(row[0]) if row else 0


# ─── broadcast recipients ─────────────────────────────────────────────────────


async def list_broadcast_recipients() -> list[int]:
    async with connect() as db:
        rows = await (
            await db.execute(
                """
                SELECT telegram_id AS uid FROM users
                UNION
                SELECT user_id AS uid FROM posts
                UNION
                SELECT telegram_id AS uid FROM rate
                ORDER BY uid
                """
            )
        ).fetchall()
        return [int(row[0]) for row in rows]


async def list_muted(now: float) -> list[tuple[int, float]]:
    async with connect() as db:
        rows = await (
            await db.execute(
                "SELECT telegram_id, muted_until FROM rate WHERE muted_until > ?",
                (now,),
            )
        ).fetchall()
        return [(int(row[0]), float(row[1])) for row in rows]


# ─── media moderation queue ───────────────────────────────────────────────────


async def save_pending_media(
    key: str,
    *,
    user_id: int,
    chat_id: int,
    message_id: int,
    kind: str,
    caption: str = "",
    reply_to: int | None = None,
    file_id: str | None = None,
) -> None:
    async with connect() as db:
        await db.execute(
            """
            INSERT INTO media_pending
                (key, user_id, chat_id, message_id, kind, caption,
                 reply_to, file_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                caption = excluded.caption,
                reply_to = excluded.reply_to,
                file_id = excluded.file_id
            """,
            (
                key,
                user_id,
                chat_id,
                message_id,
                kind,
                caption,
                reply_to,
                file_id,
                now_str(),
            ),
        )
        await db.commit()


async def get_pending_media(key: str) -> dict | None:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        row = await (
            await db.execute("SELECT * FROM media_pending WHERE key = ?", (key,))
        ).fetchone()
        return dict(row) if row else None


async def delete_pending_media(key: str) -> None:
    async with connect() as db:
        await db.execute("DELETE FROM media_pending WHERE key = ?", (key,))
        await db.commit()


async def cleanup_pending_media(days: int = 7) -> None:
    cutoff = time.time() - days * 86400
    async with connect() as db:
        await db.execute(
            "DELETE FROM media_pending WHERE created_at < datetime('now', ?)",
            (f"-{days} days",),
        )
        await db.execute(
            "DELETE FROM fsm_states WHERE updated_at < ?",
            (cutoff,),
        )
        await db.commit()


# ─── stats ────────────────────────────────────────────────────────────────────


async def get_stats(start: str, end: str) -> dict:
    async with connect() as db:
        async def one(sql: str, params: tuple = ()) -> int:
            row = await (await db.execute(sql, params)).fetchone()
            return int(row[0]) if row else 0

        return {
            "posts_total": await one("SELECT COUNT(*) FROM posts"),
            "posts_period": await one(
                "SELECT COUNT(*) FROM posts WHERE created_at >= ? AND created_at < ?",
                (start, end),
            ),
            "posts_deleted": await one(
                "SELECT COUNT(*) FROM posts WHERE deleted_at >= ? AND deleted_at < ?",
                (start, end),
            ),
            "users_total": await one("SELECT COUNT(*) FROM users"),
            "users_new": await one(
                "SELECT COUNT(*) FROM users WHERE created_at >= ? AND created_at < ?",
                (start, end),
            ),
            "users_active": await one(
                """
                SELECT COUNT(DISTINCT user_id) FROM incoming
                WHERE created_at >= ? AND created_at < ?
                """,
                (start, end),
            ),
            "nicks": await one(
                "SELECT COUNT(*) FROM users WHERE nick IS NOT NULL AND nick != ''"
            ),
            "muted": await one(
                "SELECT COUNT(*) FROM rate WHERE muted_until > ?",
                (time.time(),),
            ),
            "reports_open": await one(
                "SELECT COUNT(*) FROM reports WHERE status = 'open'"
            ),
            "media_pending": await one("SELECT COUNT(*) FROM media_pending"),
            "errors": await one(
                """
                SELECT COUNT(*) FROM events
                WHERE severity = 'error' AND ts >= ? AND ts < ?
                """,
                (start, end),
            ),
            "incoming": await one(
                """
                SELECT COUNT(*) FROM incoming
                WHERE created_at >= ? AND created_at < ?
                """,
                (start, end),
            ),
            "db_size": DB_FILE.stat().st_size if DB_FILE.exists() else 0,
        }


# ─── export / import / backups ───────────────────────────────────────────────


def _snapshot_sync(dest: Path) -> None:
    src = sqlite3.connect(DB_PATH)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _restore_sync(source: Path) -> None:
    src = sqlite3.connect(source)
    try:
        dst = sqlite3.connect(DB_PATH)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


async def export_db_path() -> Path:
    """Return a consistent snapshot of the live database."""
    if not DB_FILE.exists():
        return DB_FILE
    fd, name = tempfile.mkstemp(prefix="gossip-", suffix=".db")
    os.close(fd)
    dest = Path(name)
    try:
        await asyncio.to_thread(_snapshot_sync, dest)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return dest


async def backup_db_file(prefix: str = "backup") -> Path:
    backup_dir = DB_FILE.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"{prefix}-{now_str().replace(':', '').replace(' ', '-')}.db"
    await asyncio.to_thread(_snapshot_sync, dest)
    await cleanup_backups(keep=30)
    return dest


async def cleanup_backups(keep: int = 30) -> None:
    backup_dir = DB_FILE.parent / "backups"
    if not backup_dir.exists():
        return
    files = sorted(
        (p for p in backup_dir.glob("*.db") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def validate_db_file(source_path: str | Path, max_mb: int = 100) -> tuple[bool, str]:
    path = Path(source_path)
    if not path.exists():
        return False, "Файл не найден"
    if path.stat().st_size > max_mb * 1024 * 1024:
        return False, f"Файл больше {max_mb} МБ"
    try:
        conn = sqlite3.connect(path)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                return False, "Файл повреждён (integrity_check)"
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            required = {"users", "rate", "posts", "admins", "settings"}
            missing = required - tables
            if missing:
                return False, "В базе нет таблиц: " + ", ".join(sorted(missing))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return False, f"Это не база SQLite: {exc}"
    return True, "ok"


async def import_db_from_file(source_path: str | Path) -> None:
    source = Path(source_path)
    if not source.exists():
        raise FileNotFoundError("Файл не найден")
    await asyncio.to_thread(_restore_sync, source)
    await init_db()


# ─── retention ────────────────────────────────────────────────────────────────


async def cleanup_old_data(
    *, incoming_days: int = 180, events_days: int = 365, pending_days: int = 7
) -> None:
    async with connect() as db:
        await db.execute(
            "DELETE FROM incoming WHERE created_at < datetime('now', ?)",
            (f"-{incoming_days} days",),
        )
        await db.execute(
            "DELETE FROM events WHERE ts < datetime('now', ?)",
            (f"-{events_days} days",),
        )
        await db.execute(
            "DELETE FROM media_pending WHERE created_at < datetime('now', ?)",
            (f"-{pending_days} days",),
        )
        await db.execute(
            "DELETE FROM report_sessions WHERE created_at < datetime('now', '-1 day')"
        )
        await db.commit()
