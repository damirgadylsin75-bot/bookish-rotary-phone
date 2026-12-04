"""Сквозной тест логики ответа на заглушках Telegram и модели."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

from bot.config import Settings
from bot.deepseek import AIError
from bot.handlers import BotApp
from bot.keypool import KeyPool
from bot.memory import ChatMemory

TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
FENCE = "\x60" * 3


class FakeBot:
    """Минимальная заглушка Bot: запоминает исходящие вызовы."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.actions: list[Any] = []
        self.reactions: list[dict[str, Any]] = []

    async def send_chat_action(self, chat_id: int, action: Any, **kwargs: Any) -> bool:
        self.actions.append(action)
        return True

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> bool:
        self.sent.append((text, kwargs.get("reply_markup")))
        return True

    async def set_message_reaction(self, **kwargs: Any) -> bool:
        self.reactions.append(kwargs)
        return True


class FakeAI:
    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.calls: list[list[dict[str, str]]] = []

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.calls.append(messages)
        await asyncio.sleep(0.01)  # имитируем сетевой запрос к модели
        return self.answer


def _settings(tmp_path: Path) -> Settings:
    return replace(
        Settings.load(),
        bot_token=TOKEN,
        ai_api_key="test-key",
        data_dir=tmp_path,
        rate_limit_per_min=100,
        history_messages=10,
        ai_stream=False,  # стрим проверяем отдельно, здесь нужен обычный путь
        # тесты не должны подхватывать боевой systemprompt.txt из репозитория
        system_prompt_file=str(tmp_path / "нет-промпта.txt"),
    )


async def _make_app(tmp_path: Path, answer: str) -> tuple[BotApp, FakeBot, FakeAI, ChatMemory]:
    app = BotApp(
        _settings(tmp_path),
        ai=FakeAI(answer),
        memory=ChatMemory(tmp_path / "flow.sqlite3"),
        keys=KeyPool(["test-key"]),
    )
    await app.memory.open()
    bot = FakeBot()
    app.bind(bot)  # type: ignore[arg-type]
    app.configure(123456789, "test_bot")
    return app, bot, app.ai, app.memory  # type: ignore[return-value]


def test_process_sends_plain_answer_and_stores_memory(tmp_path: Path) -> None:
    answer = (
        "Привет!\n"
        + FENCE
        + 'tg\n{"text": "<b>Чем помочь?</b>", '
        + '"buttons": [[{"text": "Код", "data": "код"}, {"text": "Текст", "data": "текст"}]], '
        + '"reaction": "🔥"}\n'
        + FENCE
    )

    async def scenario() -> None:
        app, bot, ai, memory = await _make_app(tmp_path, answer)
        try:
            await app._process(
                chat_id=1, user_id=1, username="user", first_name="Вася",
                text="привет", reply_to=None,
            )
            await asyncio.sleep(0)

            assert bot.sent, "бот должен отправить ответ"
            text, markup = bot.sent[-1]
            assert "<b>Чем помочь?</b>" in text
            assert markup is None, "кнопки под сообщениями отключены"
            assert bot.actions, "должен быть показан статус «печатает»"

            history = await memory.recent(1, 10)
            assert [row["role"] for row in history] == ["user", "assistant"]
            assert history[0]["content"] == "привет"

            sent_messages = ai.calls[0]
            assert sent_messages[0]["role"] == "system"
            assert "HTML" in sent_messages[0]["content"]
            assert "Кнопки" not in sent_messages[0]["content"]
            assert sent_messages[-1] == {"role": "user", "content": "привет"}
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())


def test_process_splits_long_answer(tmp_path: Path) -> None:
    answer = "\n".join("Строка " + str(index) for index in range(500))

    async def scenario() -> None:
        app, bot, _, memory = await _make_app(tmp_path, answer)
        try:
            await app._process(
                chat_id=2, user_id=2, username=None, first_name=None,
                text="дай длинный текст", reply_to=None,
            )
            assert len(bot.sent) >= 2
            assert all(len(text) <= 4096 for text, _ in bot.sent)
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())


def test_allowed_users_restriction(tmp_path: Path) -> None:
    async def scenario() -> None:
        app = BotApp(
            replace(_settings(tmp_path), allowed_user_ids=frozenset({999})),
            ai=FakeAI("не должно дойти"),
            memory=ChatMemory(tmp_path / "flow2.sqlite3"),
            keys=KeyPool(["test-key"]),
        )
        await app.memory.open()
        bot = FakeBot()
        app.bind(bot)  # type: ignore[arg-type]
        try:
            await app._process(
                chat_id=3, user_id=3, username=None, first_name=None,
                text="привет", reply_to=None,
            )
            assert bot.sent and "закрытом режиме" in bot.sent[0][0]
            assert app.ai.calls == []  # type: ignore[union-attr]
        finally:
            await app.aclose()
            await app.memory.close()

    asyncio.run(scenario())

def test_queue_notice_when_all_keys_busy(tmp_path: Path) -> None:
    """Пока ключ занят, пользователь видит очередь и оценку ожидания."""

    async def scenario() -> None:
        app, bot, _ai, memory = await _make_app(tmp_path, "готовый ответ")
        try:
            lease = await app.keys.acquire()  # единственный ключ занят
            task = asyncio.create_task(
                app._process(
                    chat_id=7,
                    user_id=7,
                    username=None,
                    first_name=None,
                    text="привет",
                    reply_to=None,
                )
            )
            for _ in range(100):
                await asyncio.sleep(0.01)
                if bot.sent:
                    break
            assert bot.sent, "должно прийти сообщение об очереди"
            assert "очереди" in bot.sent[0][0]
            assert not task.done(), "ответ ждёт освобождения ключа"

            app.keys.release(lease)
            await asyncio.wait_for(task, timeout=3)
            assert any("готовый ответ" in text for text, _ in bot.sent)
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())



class FakeMessage:
    """Минимальное сообщение для проверки команд."""

    def __init__(self, user_id: int, text: str) -> None:
        self.from_user = type(
            "User",
            (),
            {"id": user_id, "username": "u", "first_name": "Имя", "is_bot": False},
        )()
        self.text = text
        self.chat = type("Chat", (), {"id": user_id, "type": "private"})()
        self.replies: list[str] = []

    async def answer(self, text: str, **kwargs: Any) -> bool:
        self.replies.append(text)
        return True

class StreamingBot:
    """Заглушка бота с редактированием сообщений (для стрима)."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.edits: list[str] = []
        self.deleted: list[int] = []
        self.actions: list[Any] = []
        self.reactions: list[dict[str, Any]] = []
        self._next_id = 100

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self.sent.append((text, kwargs.get("reply_markup")))
        self._next_id += 1
        return type("Msg", (), {"message_id": self._next_id, "chat": None})()

    async def edit_message_text(self, **kwargs: Any) -> bool:
        self.edits.append(kwargs.get("text", ""))
        return True

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        self.deleted.append(message_id)
        return True

    async def send_chat_action(self, *args: Any, **kwargs: Any) -> bool:
        self.actions.append(args)
        return True

    async def set_message_reaction(self, **kwargs: Any) -> bool:
        self.reactions.append(kwargs)
        return True


class BrokenStreamAI:
    """Стрим обрывается посередине, обычный запрос отвечает целиком."""

    def __init__(self) -> None:
        self.stream_calls = 0
        self.chat_calls = 0

    async def stream(self, messages: list[dict[str, str]], **kwargs: Any):
        self.stream_calls += 1
        yield "Начало ответа"
        raise AIError("сеть: ReadTimeout")

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.chat_calls += 1
        return "Полный ответ после обрыва"


def test_stream_break_falls_back_to_full_answer(tmp_path: Path) -> None:
    """Если стрим оборвался, черновик переписывается полным ответом."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "stream.sqlite3")
        await memory.open()
        settings = replace(_settings(tmp_path), ai_stream=True)
        ai = BrokenStreamAI()
        app = BotApp(settings, ai=ai, memory=memory, keys=KeyPool(["k"]))  # type: ignore[arg-type]
        bot = StreamingBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            await app._process(
                chat_id=5,
                user_id=5,
                username="u",
                first_name="Имя",
                text="привет",
                reply_to=None,
            )
            assert ai.stream_calls == 1
            assert ai.chat_calls == 1, "после обрыва должен быть обычный запрос"
            assert any("Полный ответ после обрыва" in edit for edit in bot.edits), bot.edits
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

def test_stream_is_disabled_after_two_breaks(tmp_path: Path) -> None:
    """Два обрыва подряд — стрим выключается на время, ответы идут обычным путём."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "breaker.sqlite3")
        await memory.open()
        settings = replace(_settings(tmp_path), ai_stream=True)
        ai = BrokenStreamAI()
        app = BotApp(settings, ai=ai, memory=memory, keys=KeyPool(["k"]))  # type: ignore[arg-type]
        bot = StreamingBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            for _ in range(3):
                await app._process(
                    chat_id=6,
                    user_id=6,
                    username="u",
                    first_name="Имя",
                    text="привет",
                    reply_to=None,
                )
            assert ai.stream_calls == 2, "третий запрос не должен пробовать стрим"
            assert ai.chat_calls == 3, "каждый раз ответ догоняется обычным запросом"
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

class FlakyAI:
    """Первый ключ «зависает», второй отвечает."""

    def __init__(self) -> None:
        self.keys: list[str] = []

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.keys.append(str(kwargs.get("api_key")))
        if len(self.keys) == 1:
            raise AIError("сеть: ReadTimeout")
        return "ответ со второго ключа"


def test_network_error_retries_with_another_key(tmp_path: Path) -> None:
    """Сетевой сбой повторяется другим ключом; таймаут — нет."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "retry.sqlite3")
        await memory.open()
        settings = replace(_settings(tmp_path), ai_stream=False)
        ai = FlakyAI()
        app = BotApp(
            settings,
            ai=ai,  # type: ignore[arg-type]
            memory=memory,
            keys=KeyPool(["k1", "k2"]),
        )
        bot = StreamingBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            await app._process(
                chat_id=9,
                user_id=9,
                username="u",
                first_name="Имя",
                text="привет",
                reply_to=None,
            )
            assert len(ai.keys) == 2, "должно быть две попытки"
            assert ai.keys[0] != ai.keys[1], "вторая попытка другим ключом"
            assert any("ответ со второго ключа" in text for text, _ in bot.sent)
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

def test_typing_reveal_edits_message_to_full_html(tmp_path: Path) -> None:
    """Эффект печатания: один и тот же сообщение догоняется до полного HTML."""

    class LongAI:
        async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
            return "<b>Заголовок</b>\n" + "Очень длинный ответ. " * 30

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "reveal.sqlite3")
        await memory.open()
        settings = replace(_settings(tmp_path), ai_stream=False, ai_typing=True)
        app = BotApp(settings, ai=LongAI(), memory=memory, keys=KeyPool(["k"]))  # type: ignore[arg-type]
        bot = StreamingBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            await app._process(
                chat_id=8,
                user_id=8,
                username="u",
                first_name="Имя",
                text="дай длинный ответ",
                reply_to=None,
            )
            assert len(bot.sent) == 1, "сообщение должно быть одно"
            assert bot.edits, "должны быть правки с нарастающим текстом"
            assert "<b>Заголовок</b>" in bot.edits[-1], "финал — с HTML"
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

class DeepAI:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "глубокий ответ"


def test_deep_command_asks_model_to_think(tmp_path: Path) -> None:
    """/deep question — запрос уходит с включёнными рассуждениями."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "deep.sqlite3")
        await memory.open()
        settings = replace(_settings(tmp_path), ai_stream=False)
        ai = DeepAI()
        app = BotApp(settings, ai=ai, memory=memory, keys=KeyPool(["k"]))  # type: ignore[arg-type]
        bot = StreamingBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            message = FakeMessage(42, "/deep объясни корутины")
            await app.on_deep(message)  # type: ignore[arg-type]
            for _ in range(200):
                await asyncio.sleep(0.01)
                if message.replies:
                    break
            assert ai.calls, "модель должна получить запрос"
            assert ai.calls[0].get("deep") is True
            # ответ уходит в reply_to, а не отдельным сообщением
            assert any("глубокий ответ" in text for text in message.replies)

            hint = FakeMessage(42, "/deep")
            await app.on_deep(hint)  # type: ignore[arg-type]
            assert hint.replies[-1].startswith("/deep вопрос")
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

class PhotoBot(StreamingBot):
    """Заглушка бота, умеющая отдавать «скачанный» файл."""

    def __init__(self, payload: bytes) -> None:
        super().__init__()
        self.payload = payload

    async def download(self, file_id: Any, destination: Any = None) -> Any:
        destination.write(self.payload)
        return destination


class ImageAI:
    def __init__(self) -> None:
        self.messages: list[list[dict[str, Any]]] = []

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        self.messages.append(messages)
        return "на картинке написано HELLO 42"


def test_photo_goes_to_model_as_image(tmp_path: Path) -> None:
    """Фото уходит в модель как image_url вместе с подписью."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "photo.sqlite3")
        await memory.open()
        settings = replace(_settings(tmp_path), ai_stream=False)
        ai = ImageAI()
        app = BotApp(settings, ai=ai, memory=memory, keys=KeyPool(["k"]))  # type: ignore[arg-type]
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 64
        bot = PhotoBot(jpeg)
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")

        message = FakeMessage(77, "")
        message.caption = "что тут написано?"
        message.photo = [type("Photo", (), {"file_id": "f1", "file_size": 1024})()]
        message.document = None
        try:
            await app.on_photo(message, bot)  # type: ignore[arg-type]
            for _ in range(200):
                await asyncio.sleep(0.01)
                if ai.messages:
                    break
            assert ai.messages, "модель должна получить запрос"
            content = ai.messages[0][-1]["content"]
            assert isinstance(content, list), content
            kinds = [part["type"] for part in content]
            assert kinds == ["text", "image_url"]
            assert content[0]["text"] == "что тут написано?"
            assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            assert any("HELLO 42" in text for text in message.replies)
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

class BrokenAI:
    model = "deepseek/deepseek-v4.1-flash-1017-free"

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        raise AIError("HTTP 429: cache-only admission rejected")


class GoodBodyAI:
    model = "deepseek-v4-1-flash-1017"

    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.calls += 1
        return "ответ от coarena"


def test_text_never_goes_to_coarena(tmp_path: Path) -> None:
    """coarena — только для фото: при сбое tokenrouter текст не уходит в неё."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "nochain.sqlite3")
        await memory.open()
        coa_ai = GoodBodyAI()
        app = BotApp(
            _settings(tmp_path),
            ai=BrokenAI(),  # type: ignore[arg-type]
            memory=memory,
            keys=KeyPool(["sk-1"]),
            ai_coa=coa_ai,  # type: ignore[arg-type]
            coa_keys=KeyPool(["coa-1"]),
        )
        bot = StreamingBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            await app._process(
                chat_id=11,
                user_id=11,
                username="u",
                first_name="Имя",
                text="привет",
                reply_to=None,
            )
            assert coa_ai.calls == 0, "текст не должен уходить на coarena"
            assert any("Модель не ответила" in text for text, _ in bot.sent)
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())


def test_tokenrouter_is_primary_when_it_works(tmp_path: Path) -> None:
    """Основной провайдер — tokenrouter на sk-ключах, coarena только запас."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "primary.sqlite3")
        await memory.open()
        main_ai = GoodBodyAI()
        app = BotApp(
            _settings(tmp_path),
            ai=main_ai,  # type: ignore[arg-type]
            memory=memory,
            keys=KeyPool(["sk-1"]),
            coa_keys=KeyPool(["coa-1"]),
        )
        bot = StreamingBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            await app._process(
                chat_id=12,
                user_id=12,
                username="u",
                first_name="Имя",
                text="привет",
                reply_to=None,
            )
            assert main_ai.calls == 1, "отвечает tokenrouter"
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

class AlwaysTimeoutAI:
    model = "deepseek/deepseek-v4.1-flash-1017-free"

    def __init__(self) -> None:
        self.timeouts: list[float | None] = []

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.timeouts.append(kwargs.get("timeout"))
        raise AIError("модель не ответила за N с. Попробуй ещё раз")


def test_timeout_ladder_makes_three_attempts(tmp_path: Path) -> None:
    """Таймаут повторяется другим ключом по лестнице 60 → 120 → 180 с."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "ladder.sqlite3")
        await memory.open()
        ai = AlwaysTimeoutAI()
        app = BotApp(
            replace(_settings(tmp_path), ai_race=1),  # проверяем последовательную лестницу
            ai=ai,  # type: ignore[arg-type]
            memory=memory,
            keys=KeyPool(["k1", "k2", "k3", "k4"]),
        )
        bot = StreamingBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            await app._process(
                chat_id=13,
                user_id=13,
                username="u",
                first_name="Имя",
                text="привет",
                reply_to=None,
            )
            assert ai.timeouts == [150.0, 240.0, 300.0], ai.timeouts
            assert any("Модель не ответила" in text for text, _ in bot.sent)
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())

class SlowAI:
    """Отвечает с задержкой; побеждает тот, кто быстрее."""

    model = "deepseek/deepseek-v4.1-flash-1017-free"

    def __init__(self, delays: dict[str, float]) -> None:
        self.delays = delays
        self.answered: list[str] = []
        self.cancelled = 0

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        key = str(kwargs.get("api_key"))
        wake = self.delays.get(key, 5.0)
        try:
            await asyncio.sleep(wake)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.answered.append(key)
        return "быстрый ответ от " + key


def test_race_returns_first_answer_and_cancels_others(tmp_path: Path) -> None:
    """Гонка ключей: побеждает первый ответивший, остальные запросы глушатся."""

    async def scenario() -> None:
        memory = ChatMemory(tmp_path / "race.sqlite3")
        await memory.open()
        settings = replace(
            _settings(tmp_path),
            ai_race=3,
            ai_race_delay=0.0,
        )
        ai = SlowAI({"k1": 0.05, "k2": 3.0, "k3": 3.0})
        app = BotApp(
            settings,
            ai=ai,  # type: ignore[arg-type]
            memory=memory,
            keys=KeyPool(["k1", "k2", "k3"]),
        )
        bot = StreamingBot()
        app.bind(bot)  # type: ignore[arg-type]
        app.configure(123, "bot")
        try:
            started = asyncio.get_running_loop().time()
            await app._process(
                chat_id=21,
                user_id=21,
                username="u",
                first_name="Имя",
                text="привет",
                reply_to=None,
            )
            elapsed = asyncio.get_running_loop().time() - started
            assert elapsed < 2.0, "не ждём медленные ключи"
            assert ai.answered == ["k1"]
            assert ai.cancelled >= 1, "лишние запросы отменяются"
            assert any("быстрый ответ" in text for text, _ in bot.sent)
            assert app.keys.free == 3, "все ключи вернулись в пул"
        finally:
            await app.aclose()
            await memory.close()

    asyncio.run(scenario())
