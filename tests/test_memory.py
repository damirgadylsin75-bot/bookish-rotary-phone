"""Тесты слоя памяти: SQLite, резюме, статистика."""

from __future__ import annotations

import asyncio
from pathlib import Path

from bot.memory import ChatMemory


def test_memory_roundtrip(tmp_path: Path) -> None:
    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "test.sqlite3")
        await memory.open()
        try:
            await memory.touch_user(42, "user", "Вася")
            for index in range(30):
                await memory.add_message(
                    chat_id=42, user_id=42, role="user", content="msg " + str(index)
                )

            recent = await memory.recent(42, 5)
            assert [row["content"] for row in recent] == ["msg 25", "msg 26", "msg 27", "msg 28", "msg 29"]

            pending = await memory.pending_for_summary(42, keep_last=8)
            assert len(pending) == 22
            assert pending[0]["content"] == "msg 0"

            await memory.save_summary(42, "резюме", [row["id"] for row in pending])
            assert await memory.summary(42) == "резюме"
            assert await memory.pending_for_summary(42, keep_last=8) == []

            stats = await memory.stats()
            assert stats == {"messages": 30, "chats": 1, "users": 1, "requests": 0}

            overview = await memory.chat_overview(42)
            assert overview["messages"] == 30
            assert overview["summary"] == "резюме"

            await memory.reset(42)
            assert await memory.recent(42, 5) == []
            assert await memory.summary(42) == ""
        finally:
            await memory.close()

    asyncio.run(scenario())
