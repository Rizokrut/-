"""Send a consistent snapshot of gossip.db to the main admin in Telegram.

Used as a scheduled command on the host, for example once a day:
    python backup_db.py

The database is written next to the code by default, or under /data on
FadeHost. Both BOT_TOKEN and ADMIN_ID must be set in the environment.
"""

import asyncio

from aiogram import Bot
from aiogram.types import FSInputFile

import database as db
from config import ADMIN_ID, BOT_TOKEN


async def main() -> None:
    path = await db.export_db_path()
    if not path.exists():
        raise SystemExit(f"Database not found: {db.DB_PATH}")

    bot = Bot(token=BOT_TOKEN)
    try:
        await bot.send_document(
            ADMIN_ID,
            FSInputFile(path, filename="gossip.db"),
            caption="💾 Резервная копия gossip.db",
        )
    finally:
        await bot.session.close()
        if path != db.DB_FILE:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main())
