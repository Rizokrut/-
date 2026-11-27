from __future__ import annotations

import json
import time
from typing import Any

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StorageKey

import database as db


class SQLiteStorage(BaseStorage):
    """Small persistent FSM storage for one bot process.

    aiogram's MemoryStorage loses every state on restart. This one keeps the
    same table in the bot's SQLite database, so a redeploy does not cancel an
    admin's nickname/mute/import dialog.
    """

    @staticmethod
    def _key(key: StorageKey) -> str:
        return json.dumps(
            [
                key.bot_id,
                key.chat_id,
                key.user_id,
                key.thread_id,
                key.business_connection_id,
                key.destiny,
            ],
            separators=(",", ":"),
        )

    async def set_state(self, key: StorageKey, state: Any = None) -> None:
        value = state.state if isinstance(state, State) else state
        async with db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO fsm_states (key, state, data, updated_at)
                VALUES (?, ?, '{}', ?)
                ON CONFLICT(key) DO UPDATE SET
                    state = excluded.state,
                    updated_at = excluded.updated_at
                """,
                (self._key(key), value, time.time()),
            )
            await conn.commit()

    async def get_state(self, key: StorageKey) -> str | None:
        async with db.connect() as conn:
            row = await (
                await conn.execute(
                    "SELECT state FROM fsm_states WHERE key = ?", (self._key(key),)
                )
            ).fetchone()
            return row[0] if row else None

    async def set_data(self, key: StorageKey, data: dict[str, Any]) -> None:
        payload = json.dumps(data, ensure_ascii=False, default=str)
        async with db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO fsm_states (key, state, data, updated_at)
                VALUES (?, NULL, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    data = excluded.data,
                    updated_at = excluded.updated_at
                """,
                (self._key(key), payload, time.time()),
            )
            await conn.commit()

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        async with db.connect() as conn:
            row = await (
                await conn.execute(
                    "SELECT data FROM fsm_states WHERE key = ?", (self._key(key),)
                )
            ).fetchone()
            if not row or not row[0]:
                return {}
            try:
                value = json.loads(row[0])
                return value if isinstance(value, dict) else {}
            except json.JSONDecodeError:
                return {}

    async def close(self) -> None:
        return None
