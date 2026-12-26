import aiosqlite
from pathlib import Path

DB_PATH = Path(__file__).parent / "stats.db"


async def _ensure_column(db, table: str, column: str, definition: str):
    async with db.execute(f"PRAGMA table_info({table})") as cur:
        cols = [row[1] for row in await cur.fetchall()]
    if column not in cols:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                format_with_name INTEGER DEFAULT 0,
                skip_bad_ru INTEGER DEFAULT 1,
                filter_type TEXT DEFAULT 'all',
                total_phones INTEGER DEFAULT 0,
                total_messages INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_active TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await _ensure_column(db, "users", "skip_bad_ru", "INTEGER DEFAULT 1")
        await _ensure_column(db, "users", "filter_type", "TEXT DEFAULT 'all'")
        await db.commit()


async def get_user_pref(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT format_with_name FROM users WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return bool(row[0]) if row else False


async def set_user_pref(user_id: int, with_name: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, format_with_name) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET format_with_name = excluded.format_with_name
        """, (user_id, int(with_name)))
        await db.commit()


async def get_skip_bad_ru(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT skip_bad_ru FROM users WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            if not row or row[0] is None:
                return True
            return bool(row[0])


async def set_skip_bad_ru(user_id: int, skip: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, skip_bad_ru) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET skip_bad_ru = excluded.skip_bad_ru
        """, (user_id, int(skip)))
        await db.commit()


async def get_filter_type(user_id: int) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT filter_type FROM users WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            if not row or not row[0]:
                return "all"
            return row[0]


async def set_filter_type(user_id: int, filter_type: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, filter_type) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET filter_type = excluded.filter_type
        """, (user_id, filter_type))
        await db.commit()


async def increment_user_stats(user_id: int, phones: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, total_phones, total_messages, last_active)
            VALUES (?, ?, 1, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                total_phones = total_phones + ?,
                total_messages = total_messages + 1,
                last_active = CURRENT_TIMESTAMP
        """, (user_id, phones, phones))
        await db.commit()


async def get_user_stats(user_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT total_phones, total_messages FROM users WHERE user_id = ?",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
            return {"phones": row[0], "messages": row[1]} if row else {"phones": 0, "messages": 0}


async def get_global_stats() -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""
            SELECT COUNT(*), COALESCE(SUM(total_phones), 0), COALESCE(SUM(total_messages), 0)
            FROM users
        """) as cur:
            row = await cur.fetchone()
            return {"users": row[0], "phones": row[1], "messages": row[2]}