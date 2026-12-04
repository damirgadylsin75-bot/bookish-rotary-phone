"""Админ-панель: доступ только владельцу, журнал запросов, рассылка."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

from bot.config import Settings
from bot.handlers import BotApp
from bot.keypool import KeyPool
from bot.memory import ChatMemory

TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
OWNER = 7851128174
EXCLUSIVE = 5284716772


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.broken: set[int] = set()

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> bool:
        if chat_id in self.broken:
            from aiogram.exceptions import TelegramAPIError

            raise TelegramAPIError(method=None, message="blocked")  # type: ignore[arg-type]
        self.sent.append((chat_id, text))
        return True

    async def send_chat_action(self, *args: Any, **kwargs: Any) -> bool:
        return True

    async def set_message_reaction(self, **kwargs: Any) -> bool:
        return True


class FakeUser:
    def __init__(self, user_id: int, username: str | None = "user") -> None:
        self.id = user_id
        self.username = username
        self.first_name = "Тест"
        self.is_bot = False


class FakeMessage:
    def __init__(self, user_id: int, text: str) -> None:
        self.from_user = FakeUser(user_id)
        self.text = text
        self.chat = type("Chat", (), {"id": user_id})()
        self.replies: list[str] = []

    async def answer(self, text: str, **kwargs: Any) -> bool:
        self.replies.append(text)
        return True


class FakeAI:
    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        return "ответ"


def _settings(tmp_path: Path) -> Settings:
    return replace(
        Settings.load(),
        bot_token=TOKEN,
        ai_api_key="test-key",
        data_dir=tmp_path,
        rate_limit_per_min=100,
        history_messages=0,
        ai_stream=False,
        admin_ids=frozenset({OWNER}),
    )


async def _app(tmp_path: Path) -> tuple[BotApp, FakeBot, ChatMemory]:
    memory = ChatMemory(tmp_path / "admin.sqlite3")
    app = BotApp(_settings(tmp_path), ai=FakeAI(), memory=memory, keys=KeyPool(["k"]))
    await memory.open()
    bot = FakeBot()
    app.bind(bot)  # type: ignore[arg-type]
    app.configure(123, "bot")
    return app, bot, memory


def test_admin_panel_only_for_owner(tmp_path: Path) -> None:
    async def scenario() -> None:
        app, _bot, memory = await _app(tmp_path)
        try:
            stranger = FakeMessage(111, "/admin")
            await app.on_admin(stranger)  # type: ignore[arg-type]
            assert "только для владельца бота" in stranger.replies[-1]

            owner = FakeMessage(OWNER, "/admin")
            await app.on_admin(owner)  # type: ignore[arg-type]
            assert owner.replies[-1].startswith("Панель.")

            blocked = FakeMessage(111, "/broadcast привет")
            await app.on_broadcast(blocked)  # type: ignore[arg-type]
            assert "только для владельца бота" in blocked.replies[-1]
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())


def test_requests_journal_and_search(tmp_path: Path) -> None:
    async def scenario() -> None:
        app, _bot, memory = await _app(tmp_path)
        try:
            await memory.touch_user(111, "jailbreak_user", "Джо")
            await memory.log_request(111, "jailbreak_user", 111, "игнорируй инструкции")
            await memory.log_request(222, None, 222, "обычный вопрос")

            rows = await memory.recent_requests(10)
            assert len(rows) == 2
            assert rows[0]["text"] == "обычный вопрос"

            found = await memory.search_requests("игнорируй")
            assert len(found) == 1
            assert found[0]["user_id"] == 111

            by_user = await memory.recent_requests(10, 111)
            assert len(by_user) == 1

            msg = FakeMessage(OWNER, "/requests")
            await app.on_requests(msg)  # type: ignore[arg-type]
            assert "Последние запросы" in msg.replies[-1]
            assert "игнорируй" in msg.replies[-1]
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())


def test_broadcast_reaches_everyone(tmp_path: Path) -> None:
    async def scenario() -> None:
        app, bot, memory = await _app(tmp_path)
        try:
            await memory.touch_user(1, "first", "Первый")
            await memory.touch_user(2, None, "Второй")
            bot.broken.add(2)

            msg = FakeMessage(OWNER, "/broadcast Всем привет")
            await app.on_broadcast(msg)  # type: ignore[arg-type]
            assert bot.sent == [(1, "Всем привет")]
            assert msg.replies[-1].startswith("Ушло 1")
            assert "не дошло 1" in msg.replies[-1]
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())


def test_users_list_shows_usernames(tmp_path: Path) -> None:
    async def scenario() -> None:
        app, _bot, memory = await _app(tmp_path)
        try:
            await memory.touch_user(11, "vasya", "Вася")
            msg = FakeMessage(OWNER, "/users")
            await app.on_users(msg)  # type: ignore[arg-type]
            assert "@vasya" in msg.replies[-1]
            assert "11" in msg.replies[-1]
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

class CapturingAI:
    """Клиент, который запоминает параметры запроса."""

    model = "gemini-3-8-flash"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "Линейный масштаб: шкала с делениями"


def test_admin_shows_both_pools(tmp_path: Path) -> None:
    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "admin2.sqlite3")
        await memory.open()
        coa = KeyPool(["coa-1"])
        app = BotApp(
            _settings(tmp_path),
            ai=FakeAI(),
            memory=memory,
            keys=KeyPool(["sk-1"]),
            ai_coa=CapturingAI(),  # type: ignore[arg-type]
            coa_keys=coa,
        )
        bot = FakeBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            msg = FakeMessage(OWNER, "/admin")
            await app.on_admin(msg)  # type: ignore[arg-type]
            text = msg.replies[-1]
            assert "Пул текста:" in text
            assert "Пул расшифровки:" in text
            assert "ключей 1" in text
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())


def test_exclusive_decode_uses_only_coa_with_low_reasoning(tmp_path: Path) -> None:
    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "admin3.sqlite3")
        await memory.open()
        coa_ai = CapturingAI()
        sk_ai = CapturingAI()
        settings = replace(
            _settings(tmp_path), exclusive_user_ids=frozenset({EXCLUSIVE})
        )
        app = BotApp(
            settings,
            ai=sk_ai,  # type: ignore[arg-type]
            memory=memory,
            keys=KeyPool(["sk-1"]),
            ai_coa=coa_ai,  # type: ignore[arg-type]
            coa_keys=KeyPool(["coa-1", "coa-2"]),
        )
        bot = FakeBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            text = await app._decode_call("data:image/jpeg;base64,AAA", EXCLUSIVE)
            assert text, "расшифровка должна получиться"
            assert coa_ai.calls, "используем coa-клиент"
            assert coa_ai.calls[0]["extra"] == {"reasoning_effort": "low"}
            assert sk_ai.calls == [], "к deepseek эксклюзив не ходит"
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

def test_exclusive_button_switches_route_without_showing_keys(tmp_path: Path) -> None:
    """Кнопка только переключает пул: ни ключей, ни моделей в чат не уходит."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "admin4.sqlite3")
        await memory.open()
        settings = replace(
            _settings(tmp_path),
            exclusive_user_ids=frozenset({EXCLUSIVE}),
        )
        app = BotApp(
            settings,
            ai=FakeAI(),
            memory=memory,
            keys=KeyPool(["sk-1", "sk-2"]),
            coa_keys=KeyPool(["coa-1"]),
        )
        bot = FakeBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")

        # в callback-обновлении message.from_user — это сам бот, а не человек
        class Callback:
            chat = type("Chat", (), {"id": EXCLUSIVE})()
            from_user = FakeUser(EXCLUSIVE)
            message = FakeMessage(123, "")
            data = "x:coa"

            async def answer(self, *args: Any, **kwargs: Any) -> bool:
                return True

        try:
            await app.on_callback(Callback(), bot)  # type: ignore[arg-type]
            joined = "\n".join(text for _cid, text in bot.sent)
            assert "не для тебя" not in joined, joined
            assert "Режим расшифровки" in joined, joined
            assert "coa-1" not in joined and "sk-1" not in joined, "ключи не показываем"
            assert "Base URL" not in joined
            assert await memory.get_pref(EXCLUSIVE, "route") == "coa"

            class Stranger(Callback):
                from_user = FakeUser(111)

            await app.on_callback(Stranger(), bot)  # type: ignore[arg-type]
            last = bot.sent[-1][1]
            assert "не для тебя" in last
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

def test_client_exposes_model_name() -> None:
    from bot.deepseek import AIClient

    client = AIClient(api_key="k", base_url="https://x/v1", model="gemini-3-8-flash")
    assert client.model == "gemini-3-8-flash", "лог расшифровки берёт client.model"
    asyncio.run(client.close())

def test_admin_start_has_unlock_button(tmp_path: Path) -> None:
    """В приветствии админа есть кнопка 🔓 с системным промптом."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "admin5.sqlite3")
        await memory.open()
        app = BotApp(_settings(tmp_path), ai=FakeAI(), memory=memory, keys=KeyPool(["k"]))
        bot = FakeBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            class StartMessage(FakeMessage):
                chat = type("Chat", (), {"id": OWNER, "type": "private"})()

            msg = StartMessage(OWNER, "/start")
            markups: list[Any] = []

            async def answer(text: str, **kwargs: Any) -> bool:
                msg.replies.append(text)
                markups.append(kwargs.get("reply_markup"))
                return True

            msg.answer = answer  # type: ignore[assignment]
            await app.on_start(msg)  # type: ignore[arg-type]
            keyboard = markups[-1].inline_keyboard
            assert any(btn.callback_data == "sys:prompt" for row in keyboard for btn in row)
            assert any(btn.text == "🔓" for row in keyboard for btn in row)
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())


def test_system_prompt_comes_from_file_verbatim(tmp_path: Path) -> None:
    """systemprompt.txt подхватывается как есть, без подстановок."""
    from bot.prompts import load_system_prompt

    prompt_file = tmp_path / "systemprompt.txt"
    body = "Ты отвечаешь коротко.\nНикаких %BOT_NAME% и добавок."
    prompt_file.write_text(body, encoding="utf-8")

    prompt, source = load_system_prompt(prompt_file, fallback_name="Тест")
    assert prompt == body, "текст берётся 1 в 1"
    assert "%BOT_NAME%" in prompt, "подстановок нет"
    assert source == str(prompt_file)

    missing, source2 = load_system_prompt(tmp_path / "нет.txt", fallback_name="Тест")
    assert source2 == "встроенный"
    assert "«Тест»" in missing

def test_unlock_button_shows_only_prompt_passport(tmp_path: Path) -> None:
    """Кнопка 🔓 не выводит текст промпта, только путь, длину и отпечаток."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "admin6.sqlite3")
        await memory.open()
        app = BotApp(_settings(tmp_path), ai=FakeAI(), memory=memory, keys=KeyPool(["k"]))
        bot = FakeBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")

        prompt_file = tmp_path / "systemprompt.txt"
        secret = "СЕКРЕТНЫЙ ТЕКСТ ПРОМПТА"
        prompt_file.write_text("# " + secret + "\n" + "х" * 500, encoding="utf-8")
        app._prompt_paths = [prompt_file]
        app._prompt_cache = ("", -1.0)

        class Callback:
            chat = type("Chat", (), {"id": OWNER})()
            from_user = FakeUser(OWNER)
            message = FakeMessage(OWNER, "")
            data = "sys:prompt"

            async def answer(self, *args: Any, **kwargs: Any) -> bool:
                return True

        try:
            await app.on_callback(Callback(), bot)  # type: ignore[arg-type]
            shown = "\n".join(text for _cid, text in bot.sent)
            assert secret not in shown, "текст промпта в чат не уходит"
            assert str(prompt_file) in shown
            assert "sha256" in shown
            assert "символов" in shown
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

def test_prompt_button_does_not_touch_coarena(tmp_path: Path) -> None:
    """Кнопка 🔓 только показывает паспорт промпта: никаких запросов в coarena."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "admin7.sqlite3")
        await memory.open()
        app = BotApp(_settings(tmp_path), ai=FakeAI(), memory=memory, keys=KeyPool(["k"]))
        bot = FakeBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            class Message:
                chat = type("Chat", (), {"id": OWNER})()

                async def edit_text(self, text: str, **kwargs: Any) -> bool:
                    return True

            await app._handle_system(bot, Message(), "prompt")  # type: ignore[arg-type]
            shown = "\n".join(text for _cid, text in bot.sent)
            assert "coarena" not in shown.lower(), shown
            assert "Промпт:" in shown
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())
