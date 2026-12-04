"""Долговременная память диалогов: SQLite + скользящее резюме.

Схема простая и быстрая:
* messages  — последние сообщения чата (для контекста модели);
* summaries — одна накапливающаяся заметка на чат (для длинной памяти);
* users     — имя/username, чтобы ассистент знал, как обращаться.

Старые сообщения периодически сворачиваются в заметку (см. handlers) и
удаляются по TTL, поэтому база не растёт бесконечно.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

import aiosqlite

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY,
    username   TEXT,
    first_name TEXT,
    last_seen  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL,
    user_id    INTEGER NOT NULL DEFAULT 0,
    role       TEXT    NOT NULL,
    content    TEXT    NOT NULL,
    summarized INTEGER NOT NULL DEFAULT 0,
    created_at REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_pending ON messages(chat_id, summarized, id);

CREATE TABLE IF NOT EXISTS summaries (
    chat_id    INTEGER PRIMARY KEY,
    summary    TEXT    NOT NULL,
    updated_at REAL    NOT NULL
);

-- Журнал запросов пользователей: нужен админу, чтобы видеть, что просят.
CREATE TABLE IF NOT EXISTS requests (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    username   TEXT,
    chat_id    INTEGER NOT NULL,
    text       TEXT    NOT NULL,
    created_at REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_requests_user ON requests(user_id, id);

-- Настройки пользователя (какой пул ключей обслуживает его запросы).
CREATE TABLE IF NOT EXISTS prefs (
    user_id INTEGER NOT NULL,
    name    TEXT    NOT NULL,
    value   TEXT    NOT NULL,
    PRIMARY KEY (user_id, name)
);

-- Ключи, навсегда закреплённые за конкретным аккаунтом.
CREATE TABLE IF NOT EXISTS pinned (
    user_id    INTEGER NOT NULL,
    pool       TEXT    NOT NULL,
    api_key    TEXT    NOT NULL,
    created_at REAL    NOT NULL,
    PRIMARY KEY (user_id, pool)
);
"""


class ChatMemory:
    """Асинхронное хранилище памяти (одно соединение, WAL, без ORM)."""

    def __init__(self, db_path: Path) -> None:
        self._path = db_path
        self._db: aiosqlite.Connection | None = None
        self._writes = 0
        self._write_lock = asyncio.Lock()

    async def open(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(str(self._path))
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._db.execute("PRAGMA busy_timeout=5000")
        await self._db.execute("PRAGMA temp_store=MEMORY")
        await self._db.executescript(_SCHEMA)
        await self._db.commit()
        log.info("Память открыта: %s", self._path)

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Память не открыта: вызовите ChatMemory.open()")
        return self._db

    # --- пользователи -----------------------------------------------------
    async def touch_user(self, user_id: int, username: str | None, first_name: str | None) -> None:
        await self.db.execute(
            """
            INSERT INTO users(user_id, username, first_name, last_seen)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username   = excluded.username,
                first_name = excluded.first_name,
                last_seen  = excluded.last_seen
            """,
            (user_id, username, first_name, time.time()),
        )
        await self.db.commit()

    # --- сообщения --------------------------------------------------------
    async def add_message(self, chat_id: int, user_id: int, role: str, content: str) -> None:
        async with self._write_lock:
            await self.db.execute(
                "INSERT INTO messages(chat_id, user_id, role, content, created_at) VALUES(?, ?, ?, ?, ?)",
                (chat_id, user_id, role, content, time.time()),
            )
            await self.db.commit()
            self._writes += 1
            if self._writes % 200 == 0:
                await self._cleanup()

    async def _cleanup(self) -> None:
        """Удаляем сообщения старше 30 дней: их смысл уже в резюме."""
        cutoff = time.time() - 30 * 86400
        cursor = await self.db.execute("DELETE FROM messages WHERE created_at < ?", (cutoff,))
        await self.db.commit()
        if cursor.rowcount:
            log.info("Очистка памяти: удалено %s старых сообщений", cursor.rowcount)

    async def recent(self, chat_id: int, limit: int) -> list[dict[str, Any]]:
        async with self.db.execute(
            "SELECT role, content FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (chat_id, max(1, limit)),
        ) as cursor:
            rows = await cursor.fetchall()
        return [{"role": row["role"], "content": row["content"]} for row in reversed(rows)]

    async def summary(self, chat_id: int) -> str:
        async with self.db.execute(
            "SELECT summary FROM summaries WHERE chat_id = ?", (chat_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return (row["summary"] if row else "") or ""

    async def pending_for_summary(self, chat_id: int, keep_last: int) -> list[dict[str, Any]]:
        """Сообщения, ещё не попавшие в резюме, кроме последних keep_last."""
        async with self.db.execute(
            "SELECT id, role, content FROM messages "
            "WHERE chat_id = ? AND summarized = 0 ORDER BY id ASC",
            (chat_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        if len(rows) <= keep_last:
            return []
        chunk = rows[:-keep_last]
        return [{"id": row["id"], "role": row["role"], "content": row["content"]} for row in chunk]

    async def save_summary(self, chat_id: int, summary: str, message_ids: list[int]) -> None:
        if not message_ids:
            return
        placeholders = ",".join("?" for _ in message_ids)
        async with self._write_lock:
            await self.db.execute(
                """
                INSERT INTO summaries(chat_id, summary, updated_at) VALUES(?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    summary = excluded.summary,
                    updated_at = excluded.updated_at
                """,
                (chat_id, summary, time.time()),
            )
            await self.db.execute(
                "UPDATE messages SET summarized = 1 WHERE id IN (" + placeholders + ")",
                tuple(message_ids),
            )
            await self.db.commit()

    async def reset(self, chat_id: int) -> None:
        async with self._write_lock:
            await self.db.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
            await self.db.execute("DELETE FROM summaries WHERE chat_id = ?", (chat_id,))
            await self.db.commit()

    # --- журнал запросов (админ-панель) -----------------------------------
    async def log_request(
        self, user_id: int, username: str | None, chat_id: int, text: str
    ) -> None:
        async with self._write_lock:
            await self.db.execute(
                "INSERT INTO requests(user_id, username, chat_id, text, created_at)"
                " VALUES(?, ?, ?, ?, ?)",
                (user_id, username, chat_id, text[:1000], time.time()),
            )
            await self.db.commit()

    async def recent_requests(
        self, limit: int = 20, user_id: int | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT user_id, username, chat_id, text, created_at FROM requests"
        params: tuple[Any, ...] = ()
        if user_id is not None:
            query += " WHERE user_id = ?"
            params = (user_id,)
        query += " ORDER BY id DESC LIMIT ?"
        async with self.db.execute(query, params + (max(1, min(limit, 200)),)) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def search_requests(self, needle: str, limit: int = 20) -> list[dict[str, Any]]:
        """Поиск по журналу — удобно искать попытки «джейлбрейка»."""
        pattern = "%" + needle.replace("%", "").replace("_", "") + "%"
        async with self.db.execute(
            "SELECT user_id, username, chat_id, text, created_at FROM requests"
            " WHERE text LIKE ? ORDER BY id DESC LIMIT ?",
            (pattern, max(1, min(limit, 200))),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def all_users(self) -> list[dict[str, Any]]:
        async with self.db.execute(
            "SELECT user_id, username, first_name, last_seen FROM users"
            " ORDER BY last_seen DESC"
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def prune_requests(self, keep: int = 5000) -> None:
        """Держим журнал ограниченным: старые записи удаляем."""
        await self.db.execute(
            "DELETE FROM requests WHERE id <= (SELECT MAX(id) - ? FROM requests)",
            (keep,),
        )
        await self.db.commit()

    # --- настройки пользователя -------------------------------------------
    async def get_pref(self, user_id: int, name: str) -> str:
        async with self.db.execute(
            "SELECT value FROM prefs WHERE user_id = ? AND name = ?",
            (user_id, name),
        ) as cursor:
            row = await cursor.fetchone()
        return (row["value"] if row else "") or ""

    async def set_pref(self, user_id: int, name: str, value: str) -> None:
        async with self._write_lock:
            await self.db.execute(
                "INSERT INTO prefs(user_id, name, value) VALUES(?, ?, ?)"
                " ON CONFLICT(user_id, name) DO UPDATE SET value = excluded.value",
                (user_id, name, value),
            )
            await self.db.commit()

    # --- закреплённые ключи ----------------------------------------------
    async def pinned_key(self, user_id: int, pool: str) -> str:
        async with self.db.execute(
            "SELECT api_key FROM pinned WHERE user_id = ? AND pool = ?",
            (user_id, pool),
        ) as cursor:
            row = await cursor.fetchone()
        return (row["api_key"] if row else "") or ""

    async def pin_key(self, user_id: int, pool: str, api_key: str) -> None:
        async with self._write_lock:
            await self.db.execute(
                "INSERT INTO pinned(user_id, pool, api_key, created_at)"
                " VALUES(?, ?, ?, ?)"
                " ON CONFLICT(user_id, pool) DO UPDATE SET api_key = excluded.api_key",
                (user_id, pool, api_key, time.time()),
            )
            await self.db.commit()

    # --- статистика -------------------------------------------------------
    async def stats(self) -> dict[str, int]:
        async with self.db.execute("SELECT COUNT(*) AS c FROM messages") as cursor:
            messages = (await cursor.fetchone())["c"]
        async with self.db.execute("SELECT COUNT(DISTINCT chat_id) AS c FROM messages") as cursor:
            chats = (await cursor.fetchone())["c"]
        async with self.db.execute("SELECT COUNT(*) AS c FROM users") as cursor:
            users = (await cursor.fetchone())["c"]
        async with self.db.execute("SELECT COUNT(*) AS c FROM requests") as cursor:
            requests = (await cursor.fetchone())["c"]
        return {"messages": messages, "chats": chats, "users": users, "requests": requests}

    async def chat_overview(self, chat_id: int) -> dict[str, Any]:
        async with self.db.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE chat_id = ?", (chat_id,)
        ) as cursor:
            count = (await cursor.fetchone())["c"]
        return {"messages": count, "summary": await self.summary(chat_id)}
