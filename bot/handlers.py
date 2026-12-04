"""Обработчики Telegram: команды, текст, кнопки и общение с моделью.

Здесь живёт вся логика: доступ, лимиты, память, вызов DeepSeek, рендер ответа
(HTML + кнопки) и фоновое сжатие истории в резюме.
"""

from __future__ import annotations

import asyncio
import base64
import html as html_lib
import logging
import time
from contextlib import asynccontextmanager, suppress
from io import BytesIO
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReactionTypeEmoji,
)

from . import __version__
from .config import Settings
from .deepseek import AIAuthError, AIClient, AIError
from .keypool import KeyPool, KeyPoolError
from .memory import ChatMemory
from .prompts import build_summary_prompt, build_system_prompt, memory_header
from .ratelimit import RateLimiter
from .telegram_ui import (
    ParsedReply,
    html_to_plain,
    parse_reply,
    reveal_parts,
    split_html,
)

log = logging.getLogger(__name__)

MAX_INPUT_CHARS = 4000
SUMMARY_BATCH_LIMIT = 48
SUMMARY_DIALOG_CHARS = 12000

# Кнопки с готовым ответом: отвечаем сразу, не тратя запрос к модели.
STATIC_CALLBACKS = {"расскажи, что ты умеешь", "что ты умеешь"}


def _guess_mime(raw: bytes) -> str:
    """Определяет тип картинки по первым байтам (Telegram присылает JPEG/PNG)."""
    if raw.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG"):
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"



def _is_retryable(exc: AIError) -> bool:
    """Сбой, при котором стоит попробовать другой ключ."""
    text = str(exc).lower()
    return "не ответила" in text or "сеть:" in text or "таймаут" in text


@asynccontextmanager
async def typing_indicator(bot: Bot, chat_id: int):
    """Показывает «печатает…», пока модель думает (обновляется каждые 4.5 с)."""
    stop = asyncio.Event()

    async def loop() -> None:
        while not stop.is_set():
            with suppress(TelegramAPIError):
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            try:
                await asyncio.wait_for(stop.wait(), timeout=4.5)
            except TimeoutError:
                pass

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def human_uptime(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts: list[str] = []
    if days:
        parts.append(str(days) + " д")
    if hours:
        parts.append(str(hours) + " ч")
    parts.append(str(minutes) + " мин")
    return " ".join(parts)


class BotApp:
    """Собирает зависимости и регистрирует обработчики."""

    def __init__(
        self,
        settings: Settings,
        ai: AIClient,
        memory: ChatMemory,
        keys: KeyPool,
        ai_coa: AIClient | None = None,
        coa_keys: KeyPool | None = None,
    ) -> None:
        self.settings = settings
        self.ai = ai
        self.memory = memory
        self.keys = keys
        self.ai_coa = ai_coa
        self.coa = coa_keys or KeyPool([])
        self.bot: Bot | None = None
        self.bot_id = 0
        self.bot_username = ""
        self.system_prompt = build_system_prompt(settings.bot_name)
        self.limiter = RateLimiter(settings.rate_limit_per_min, 60.0)
        self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._summarizing: set[int] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._touched: dict[int, float] = {}
        self._stream_breaks = 0
        self._stream_off_until = 0.0
        self._started_at = time.time()
        self.router = self._build_router()

    # --- настройка --------------------------------------------------------
    def bind(self, bot: Bot) -> None:
        self.bot = bot

    def configure(self, bot_id: int, username: str) -> None:
        self.bot_id = bot_id
        self.bot_username = (username or "").lstrip("@")

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def _spawn(self, coro: Any) -> None:
        """Запускает обработку в отдельной задаче (конкурентные пользователи)."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def _done(finished: asyncio.Task[Any]) -> None:
            self._tasks.discard(finished)
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:
                log.error("Фоновая задача упала: %s", error)

        task.add_done_callback(_done)

    def _build_router(self) -> Router:
        router = Router(name="main")
        router.message.register(self.on_start, CommandStart())
        router.message.register(self.on_help, Command("help", "info"))
        router.message.register(self.on_reset, Command("reset", "clear"))
        router.message.register(self.on_memory, Command("memory"))
        router.message.register(self.on_stats, Command("stats"))
        router.message.register(self.on_ping, Command("ping"))
        router.message.register(self.on_deep, Command("deep", "think"))
        router.message.register(self.on_decode, Command("decode", "de-enigma", "tetrad"))
        router.message.register(self.on_admin, Command("admin", "panel"))
        router.message.register(self.on_users, Command("users", "participants"))
        router.message.register(self.on_requests, Command("requests", "logs"))
        router.message.register(self.on_find, Command("find", "search"))
        router.message.register(self.on_broadcast, Command("broadcast", "say"))
        router.message.register(self.on_photo, F.photo | F.document)
        router.message.register(self.on_text, F.text)
        router.message.register(self.on_unsupported)
        router.callback_query.register(self.on_callback)
        return router

    # --- команды ----------------------------------------------------------
    async def on_start(self, message: Message) -> None:
        name = html_lib.escape((message.from_user.first_name if message.from_user else "") or "друг")
        text = (
            "Привет, <b>" + name + "</b>! Я ИИ-ассистент на модели <b>DeepSeek</b>.\n\n"
            "Отвечаю на вопросы, пишу и объясняю код, помогаю с текстами и идеями.\n"
            "Умею <b>кнопки</b>, цитаты, спойлеры и аккуратное форматирование — "
            "попробуй кнопки ниже или просто напиши сообщение.\n\n"
            + self._memory_line()
            + "\n\n/help — что я умею\n"
            "/memory — что я помню\n"
            "/reset — очистить память"
        )
        if message.from_user and message.from_user.id in self.settings.exclusive_user_ids:
            greeting, markup = self._exclusive_greeting(name)
            await message.answer(greeting, reply_markup=markup)
            return
        await message.answer(text)

    def _memory_line(self) -> str:
        """Честная строка про память: зависит от HISTORY_MESSAGES."""
        if self.settings.history_messages > 0:
            return "Память включена: я помню контекст беседы и важные детали."
        return (
            "Память выключена: отвечаю только на текущее сообщение, "
            "прошлые реплики не учитываю."
        )

    def _help_text(self) -> str:
        """Справка о возможностях — одна и та же для /help и для кнопки."""
        lines = [
            "<b>Что я умею</b>",
            "• отвечаю на вопросы и объясняю сложное простыми словами",
            "• пишу и разбираю код — от скрипта до архитектуры",
            "• сочиняю тексты, письма, посты и идеи",
            "• понимаю фотографии: пришли картинку и подпись к ней",
            "• оформляю ответы: жирный, код, цитаты, спойлеры, ссылки",
        ]
        if self.settings.history_messages > 0:
            lines.append("• помню контекст беседы и детали о тебе")
        else:
            lines.append("• память выключена: каждое сообщение разбираю отдельно")
        lines.extend(
            [
                "",
                "<b>Команды</b>",
                "/start — приветствие",
                "/help — эта справка",
                "/memory — что я помню об этом чате",
                "/reset — очистить память",
                "/ping — проверка связи",
            "/deep вопрос — подумать подольше (1–2 минуты)",
            "/decode — расшифровать фото тетради (ответом на фото)",
                "",
                "Просто напиши вопрос — и поехали 🙂",
            ]
        )
        return "\n".join(lines)

    async def on_help(self, message: Message) -> None:
        await message.answer(self._help_text())

    async def on_reset(self, message: Message) -> None:
        await message.answer("🧹 Очистить память этого чата? Напиши /reset ещё раз или /memory.")

    async def on_memory(self, message: Message) -> None:
        overview = await self.memory.chat_overview(message.chat.id)
        summary = str(overview.get("summary") or "").strip()
        if summary:
            text = (
                "🧠 <b>Что я помню об этом чате</b>\n\n"
                + html_lib.escape(summary)
                + "\n\nСообщений в истории: "
                + str(overview.get("messages", 0))
            )
        else:
            text = (
                "🧠 Память пока пуста — мы только начинаем.\n"
                "Пообщаемся немного, и я начну запоминать важное."
            )
        await message.answer(text)

    async def on_ping(self, message: Message) -> None:
        started = time.perf_counter()
        sent = await message.answer("🏓")
        latency = int((time.perf_counter() - started) * 1000)
        with suppress(TelegramAPIError):
            await sent.edit_text("🏓 pong · " + str(latency) + " мс")

    async def on_stats(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self.settings.admin_ids or user_id not in self.settings.admin_ids:
            await message.answer("Команда доступна только администратору бота.")
            return
        stats = await self.memory.stats()
        text = (
            "<b>Статистика</b>\n"
            "Версия: " + __version__ + "\n"
            "Аптайм: " + human_uptime(time.time() - self._started_at) + "\n"
            "Модель: <code>" + html_lib.escape(self.settings.ai_model) + "</code>\n"
            "Чатов: " + str(stats["chats"]) + "\n"
            "Пользователей: " + str(stats["users"]) + "\n"
            "Сообщений в памяти: " + str(stats["messages"]) + "\n"
            "Режим: " + self.settings.mode
        )
        await message.answer(text)

    # --- админ-панель (только владелец) ------------------------------------
    def _is_admin(self, user_id: int) -> bool:
        return bool(self.settings.admin_ids) and user_id in self.settings.admin_ids

    async def _deny_admin(self, message: Message) -> None:
        await message.answer("Команда доступна только администратору бота.")

    async def on_admin(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self._is_admin(user_id):
            await self._deny_admin(message)
            return
        stats = await self.memory.stats()
        text = (
            "<b>🛠 Админ-панель</b>\n\n"
            "Модель: <code>" + html_lib.escape(self.settings.ai_model) + "</code>\n"
            "Пул текста (sk): " + html_lib.escape(self.keys.describe()) + "\n"
            "Пул расшифровки (coa): "
            + html_lib.escape(self.coa.describe())
            + "\n"
            "Аптайм: " + human_uptime(time.time() - self._started_at) + "\n"
            "Пользователей: " + str(stats["users"])
            + " · чатов: " + str(stats["chats"])
            + " · запросов: " + str(stats["requests"]) + "\n\n"
            "<b>Что можно</b>\n"
            "/users — кто запускал бота (юзернеймы и id)\n"
            "/requests — последние запросы\n"
            "/requests 40 — больше строк\n"
            "/requests @ник — запросы конкретного человека\n"
            "/requests 7851128174 — то же по id\n"
            "/find текст — поиск по журналу\n"
            "/broadcast текст — сообщение всем участникам\n"
            "/stats — цифры\n"
            "/ping — задержка"
        )
        await message.answer(text)

    async def on_users(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self._is_admin(user_id):
            await self._deny_admin(message)
            return
        users = await self.memory.all_users()
        if not users:
            await message.answer("Пока никто не запускал бота.")
            return
        lines = ["<b>👥 Участники</b> — " + str(len(users))]
        for row in users[:60]:
            nick = (
                ("@" + row["username"])
                if row["username"]
                else (row["first_name"] or "без ника")
            )
            lines.append(
                html_lib.escape(str(nick))
                + " · <code>"
                + str(row["user_id"])
                + "</code> · "
                + time.strftime("%d.%m %H:%M", time.localtime(row["last_seen"]))
            )
        if len(users) > 60:
            lines.append("…и ещё " + str(len(users) - 60))
        await self._send_chunks(message, "\n".join(lines))

    async def on_requests(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self._is_admin(user_id):
            await self._deny_admin(message)
            return
        arg = (message.text or "").partition(" ")[2].strip()
        limit = 12
        target: int | None = None
        if arg.isdigit():
            if len(arg) >= 5:
                target = int(arg)
            else:
                limit = max(1, min(int(arg), 60))
        elif arg.startswith("@") and len(arg) > 1:
            nick = arg[1:].lower()
            users = await self.memory.all_users()
            found = next(
                (row["user_id"] for row in users if (row["username"] or "").lower() == nick),
                None,
            )
            if found is None:
                await message.answer("Такого юзернейма среди участников нет.")
                return
            target = int(found)
        rows = await self.memory.recent_requests(limit, target)
        if not rows:
            await message.answer("Журнал запросов пуст.")
            return
        await self._send_chunks(message, self._format_requests(rows, "🗒 Последние запросы"))

    async def on_find(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self._is_admin(user_id):
            await self._deny_admin(message)
            return
        needle = (message.text or "").partition(" ")[2].strip()
        if not needle:
            await message.answer("Как пользоваться: /find слово или фраза")
            return
        rows = await self.memory.search_requests(needle, 15)
        if not rows:
            await message.answer("Ничего не нашёл по запросу «" + html_lib.escape(needle) + "».")
            return
        await self._send_chunks(
            message, self._format_requests(rows, "🔍 Найдено по «" + needle + "»")
        )

    async def on_broadcast(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self._is_admin(user_id):
            await self._deny_admin(message)
            return
        bot = self.bot
        if bot is None:
            return
        payload = (message.text or "").partition(" ")[2].strip()
        if not payload:
            await message.answer("Как пользоваться: /broadcast текст сообщения")
            return
        users = await self.memory.all_users()
        if not users:
            await message.answer("Некому отправлять: бота ещё никто не запускал.")
            return
        sent = 0
        failed = 0
        for row in users:
            try:
                await bot.send_message(int(row["user_id"]), payload, parse_mode=None)
                sent += 1
            except TelegramAPIError:
                failed += 1
            await asyncio.sleep(0.05)
        await message.answer(
            "📣 Отправлено: "
            + str(sent)
            + ", не дошло: "
            + str(failed)
            + " из "
            + str(len(users))
        )

    async def _send_chunks(self, message: Message, text: str) -> None:
        for chunk in split_html(text) or ["…"]:
            await message.answer(chunk)

    @staticmethod
    def _format_requests(rows: list[dict[str, Any]], title: str) -> str:
        lines = ["<b>" + title + "</b> — " + str(len(rows))]
        for row in rows:
            nick = ("@" + row["username"]) if row["username"] else "без ника"
            lines.append(
                "\n<b>"
                + html_lib.escape(str(nick))
                + "</b> <code>"
                + str(row["user_id"])
                + "</code> "
                + time.strftime("%d.%m %H:%M", time.localtime(row["created_at"]))
                + "\n<blockquote>"
                + html_lib.escape(str(row["text"])[:220])
                + "</blockquote>"
            )
        return "\n".join(lines)

    # --- обычный текст ----------------------------------------------------
    async def on_text(self, message: Message) -> None:
        if message.from_user is None or message.from_user.is_bot:
            return
        text = (message.text or "").strip()
        if text.startswith("/"):
            await message.answer("Неизвестная команда. Посмотри /help 🙂")
            return
        if not self._is_addressed(message):
            return
        text = self._strip_mention(text)
        if not text:
            await message.answer("Я здесь — напиши, чем помочь 🙂")
            return
        # Каждый запрос живёт отдельной задачей: один медленный ответ не
        # задерживает остальных пользователей.
        self._spawn(
            self._process(
                chat_id=message.chat.id,
                user_id=message.from_user.id,
                username=message.from_user.username,
                first_name=message.from_user.first_name,
                text=text,
                reply_to=message,
            )
        )


    async def on_deep(self, message: Message) -> None:
        """Глубокий режим на один вопрос: модель сначала думает."""
        if message.from_user is None or message.from_user.is_bot:
            return
        question = (message.text or "").partition(" ")[2].strip()
        if not question:
            await message.answer(
                "🧠 <b>Глубокий режим</b>\n"
                "Модель сначала подумает над задачей (1–2 минуты), зато ответ глубже.\n\n"
                "Как пользоваться: <code>/deep твой вопрос</code>"
            )
            return
        self._spawn(
            self._process(
                chat_id=message.chat.id,
                user_id=message.from_user.id,
                username=message.from_user.username,
                first_name=message.from_user.first_name,
                text=question,
                reply_to=message,
                deep=True,
            )
        )


    async def on_photo(self, message: Message, bot: Bot) -> None:
        """Фото или картинка-файл: отправляем модель картинку вместе с подписью."""
        if message.from_user is None or message.from_user.is_bot:
            return
        if not self._is_addressed(message):
            return
        if self.settings.allowed_user_ids and (
            message.from_user.id not in self.settings.allowed_user_ids
        ):
            await self._send(
                bot,
                message.chat.id,
                "🔒 Бот работает в закрытом режиме. Попроси владельца добавить тебя в ALLOWED_USER_IDS.",
            )
            return

        target = self._pick_media(message)
        if target is None:
            await message.answer(
                "Файл слишком большой для обработки. Пришли картинку до 8 МБ 🙂"
            )
            return

        try:
            buffer = BytesIO()
            await bot.download(target, destination=buffer)
            raw = buffer.getvalue()
        except (TelegramAPIError, OSError) as exc:
            log.warning("Не удалось скачать картинку: %s", exc)
            await message.answer("Не смог скачать картинку из Telegram. Попробуй ещё раз.")
            return
        if not raw:
            await message.answer("Файл пришёл пустым — попробуй отправить ещё раз.")
            return

        caption = (message.caption or "").strip()
        text = caption or "Опиши, что на изображении. Если есть текст — перепиши его."
        image = "data:" + _guess_mime(raw) + ";base64," + base64.b64encode(raw).decode()
        await self._process(
            chat_id=message.chat.id,
            user_id=message.from_user.id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            text=text,
            reply_to=message,
            image=image,
        )

    def _pick_media(self, message: Message) -> Any:
        """Выбирает картинку: фото покрупнее (но не гигантское) или image-файл."""
        limit = 8 * 1024 * 1024
        photos = [p for p in (message.photo or []) if (p.file_size or 0) <= limit]
        if photos:
            return photos[-1]
        document = message.document
        if document is not None and (document.mime_type or "").startswith("image/"):
            if (document.file_size or 0) <= limit:
                return document
        return None

    async def on_unsupported(self, message: Message) -> None:
        if message.from_user is None or message.from_user.is_bot:
            return
        if not self._is_addressed(message):
            return
        await message.answer(
            "Понимаю текст и фотографии 🙂 Пришли картинку или напиши словами."
        )

    async def on_callback(self, call: CallbackQuery, bot: Bot) -> None:
        with suppress(TelegramAPIError):
            await call.answer()
        message = call.message
        if message is None:
            return
        data = (call.data or "").strip()
        if data.startswith("sys:"):
            await self._handle_system(bot, message, data[4:])
            return
        if call.from_user is None or call.from_user.is_bot:
            return
        # Навигационные кнопки — мгновенный текст, без запроса к модели.
        if data.startswith("x:"):
            await self._switch_route(bot, message, call.from_user.id, data[2:])
            return
        if data.lower() in STATIC_CALLBACKS:
            await self._edit_message(bot, message, self._help_text(), None)
            return
        self._spawn(
            self._process(
                chat_id=message.chat.id,
                user_id=call.from_user.id,
                username=call.from_user.username,
                first_name=call.from_user.first_name,
                text="Пользователь нажал кнопку: «" + data + "»",
                reply_to=None,
            )
        )

    async def _handle_system(self, bot: Bot, message: Any, action: str) -> None:
        chat_id = message.chat.id
        if action == "reset":
            await self.memory.reset(chat_id)
            await self._edit_message(bot, message, "🧹 Готово: память этого чата очищена.", None)
        elif action == "noop":
            await self._edit_message(bot, message, "Ок, оставил всё как было.", None)

    async def _edit_message(self, bot: Bot, message: Any, text: str, markup: Any) -> None:
        if isinstance(message, Message):
            with suppress(TelegramAPIError):
                await message.edit_text(text, reply_markup=markup)
                return
        with suppress(TelegramAPIError):
            await bot.send_message(message.chat.id, text, reply_markup=markup)

    # --- основной цикл ответа --------------------------------------------
    async def _process(
        self,
        *,
        chat_id: int,
        user_id: int,
        username: str | None,
        first_name: str | None,
        text: str,
        reply_to: Message | None,
        deep: bool = False,
        image: str = "",
    ) -> None:
        bot = self.bot
        if bot is None:
            return
        if self.settings.allowed_user_ids and user_id not in self.settings.allowed_user_ids:
            await self._send(bot, chat_id, "🔒 Бот работает в закрытом режиме. Попроси владельца добавить тебя в ALLOWED_USER_IDS.")
            return

        wait = self.limiter.hit(user_id)
        if wait > 0:
            await self._send(bot, chat_id, "⏳ Слишком часто. Подожди " + str(int(wait) + 1) + " с и повтори.")
            return

        text = (text or "").strip()[:MAX_INPUT_CHARS]
        if not text:
            await self._send(bot, chat_id, "Напиши сообщение текстом 🙂")
            return

        await self._remember_user(user_id, username, first_name)
        await self.memory.log_request(
            user_id, username, chat_id, ("[фото] " + text) if image else text
        )
        context = await self._context_for(chat_id, user_id, text, image)
        # Эксклюзивный аккаунт сам выбирает пул кнопкой; остальным — sk.
        route = await self.memory.get_pref(user_id, "route") or "sk"
        if user_id not in self.settings.exclusive_user_ids:
            route = "sk"

        try:
            raw = await self._ask_model(
                bot, chat_id, user_id, context, reply_to, deep, route
            )
        except KeyPoolError as exc:
            log.error("Пул ключей пуст: %s", exc)
            await self._send(bot, chat_id, "😔 Ключи API не настроены: LLM_API_KEYS пуст.")
            return
        except AIError as exc:
            log.warning("Ошибка модели (chat %s): %s", chat_id, exc)
            await self._send(bot, chat_id, "😔 Модель не ответила. Попробуй ещё раз через минуту.")
            return
        except Exception:
            log.exception("Неожиданная ошибка при обращении к модели")
            await self._send(bot, chat_id, "😔 Что-то пошло не так. Попробуй ещё раз.")
            return

        if raw is None:
            return  # ответ уже показан стримом

        reply = parse_reply(raw)
        if self.settings.history_messages > 0:
            plain = html_to_plain(reply.text) or "(пустой ответ)"
            await self.memory.add_message(chat_id, user_id, "assistant", plain)
        if self.settings.ai_typing:
            await self._send_typing_reveal(chat_id, reply, reply_to)
        else:
            await self._send_reply(chat_id, reply, reply_to)
        if self.settings.history_messages > 0:
            self._schedule_summary(chat_id)

    async def _remember_user(
        self, user_id: int, username: str | None, first_name: str | None
    ) -> None:
        """Регистрируем участника, но не чаще раза в 5 минут: база не пухнет."""
        now = time.monotonic()
        if now - self._touched.get(user_id, 0.0) < 300:
            return
        self._touched[user_id] = now
        await self.memory.touch_user(user_id, username, first_name)

    async def _context_for(
        self, chat_id: int, user_id: int, text: str, image: str = ""
    ) -> list[dict[str, Any]]:
        """Контекст запроса: без памяти — только промпт и текущее сообщение."""
        if self.settings.history_messages <= 0:
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": self.system_prompt},
            ]
            if image:
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": text},
                            {"type": "image_url", "image_url": {"url": image}},
                        ],
                    }
                )
            else:
                messages.append({"role": "user", "content": text})
            return messages
        await self.memory.add_message(chat_id, user_id, "user", text)
        messages = await self._build_context(chat_id)
        if image and messages and messages[-1].get("role") == "user":
            # Картинка приклеивается к последнему сообщению пользователя.
            messages[-1] = {
                "role": "user",
                "content": [
                    {"type": "text", "text": text},
                    {"type": "image_url", "image_url": {"url": image}},
                ],
            }
        return messages

    async def _ask_model(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        context: list[dict[str, str]],
        reply_to: Message | None,
        deep: bool = False,
        route: str = "sk",
    ) -> str | None:
        """Запрос к модели: стрим в сообщение или обычный ответ (None = уже показан)."""
        use_coa = route == "coa" and self.ai_coa is not None and self.coa.size > 0
        client = self.ai_coa if use_coa else self.ai
        pool = self.coa if use_coa else self.keys
        extra = {"reasoning_effort": "low"} if use_coa else None
        async with typing_indicator(bot, chat_id):
            async with self._semaphore:
                if pool.free == 0:
                    position = pool.position()
                    eta = pool.eta_seconds(position)
                    await self._send(
                        bot,
                        chat_id,
                        "⏳ Все ключи заняты — ты "
                        + str(position)
                        + "-й в очереди, ожидание ≈ "
                        + str(max(1, int(round(eta))))
                        + " с.",
                    )
                tries = 0
                last_key = ""
                while True:
                    tries += 1
                    lease = await pool.acquire(avoid=last_key or None)
                    last_key = lease.key
                    if lease.waited > 2:
                        log.info(
                            "Ключ выдан после ожидания %.0f c (chat %s)",
                            lease.waited,
                            chat_id,
                        )
                    try:
                        return await self._call_model(
                            bot,
                            chat_id,
                            user_id,
                            context,
                            reply_to,
                            lease.key,
                            deep,
                            client=client,
                            extra=extra,
                        )
                    except AIAuthError as exc:
                        # Провайдер не принял ключ: убираем его и берём следующий.
                        pool.mark_failed(lease.key, str(exc))
                        if pool.size == 0:
                            raise AIError(
                                "все ключи отклонены провайдером"
                            ) from None
                        if tries >= 3:
                            raise
                        continue
                    except AIError as exc:
                        # Таймаут или сетевой сбой: другой ключ часто помогает.
                        if tries < 2 and _is_retryable(exc):
                            log.info(
                                "Повторю запрос другим ключом (%s, попытка %s)",
                                exc,
                                tries + 1,
                            )
                            continue
                        raise
                    finally:
                        pool.release(lease)

    async def _call_model(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        context: list[dict[str, str]],
        reply_to: Message | None,
        api_key: str,
        deep: bool = False,
        client: AIClient | None = None,
        extra: dict[str, Any] | None = None,
    ) -> str | None:
        """Один вызов модели конкретным ключом: стрим, при сбое — обычный ответ."""
        client = client or self.ai
        draft: Any = None
        streaming = (
            self.settings.ai_stream
            and hasattr(client, "stream")
            and time.monotonic() >= self._stream_off_until
        )
        if streaming:
            done, draft = await self._stream_answer(
                bot, chat_id, user_id, context, reply_to, api_key, deep,
                client=client, extra=extra,
            )
            if done:
                return None
            # Стрим оборвался: доделываем обычным запросом и переписываем черновик.
            log.info("Стрим прервался, догоняю ответ обычным запросом (chat %s)", chat_id)
        raw = await client.chat(
            context,
            temperature=self.settings.temperature,
            max_tokens=self.settings.max_output_tokens,
            api_key=api_key,
            deep=deep,
            extra=extra,
        )
        if draft is not None:
            reply = parse_reply(raw)
            await self._remember_reply(chat_id, user_id, reply)
            await self._render_into_draft(
                bot, chat_id, user_id, draft, reply, reply_to
            )
            return None
        return raw

    async def _stream_answer(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        context: list[dict[str, str]],
        reply_to: Message | None,
        api_key: str,
        deep: bool = False,
        client: AIClient | None = None,
        extra: dict[str, Any] | None = None,
    ) -> tuple[bool, Any]:
        """Показывает ответ по мере генерации.

        Возвращает (готово, черновик): готово=False — нужно доделать обычным
        запросом, а черновик (если есть) надо переписать итоговым текстом.
        """
        streamer = client or self.ai
        placeholder: Any = None
        pieces: list[str] = []
        last_edit = 0.0
        try:
            async for piece in streamer.stream(
                context,
                temperature=self.settings.temperature,
                max_tokens=self.settings.max_output_tokens,
                api_key=api_key,
                deep=deep,
                extra=extra,
            ):
                pieces.append(piece)
                now = time.monotonic()
                if now - last_edit < 1.2:
                    continue
                draft = "".join(pieces).strip()
                if not draft:
                    continue
                last_edit = now
                if placeholder is None:
                    with suppress(TelegramAPIError):
                        placeholder = await bot.send_message(
                            chat_id, draft[:4000], parse_mode=None
                        )
                else:
                    with suppress(TelegramAPIError):
                        await bot.edit_message_text(
                            chat_id=chat_id,
                            message_id=placeholder.message_id,
                            text=draft[:4000],
                            parse_mode=None,
                        )
        except AIError as exc:
            self._stream_breaks += 1
            if self._stream_breaks >= 2:
                # Два обрыва подряд: стрим у провайдера нестабилен.
                self._stream_off_until = time.monotonic() + 600
                log.warning(
                    "Стрим отключён на 10 минут после %s обрывов (%s)",
                    self._stream_breaks,
                    exc,
                )
            else:
                log.warning("Стрим оборвался (%s); чиню обычным запросом", exc)
            return False, placeholder

        full = "".join(pieces).strip()
        if not full:
            return False, placeholder
        self._stream_breaks = 0  # поток снова живой
        reply = parse_reply(full)
        await self._remember_reply(chat_id, user_id, reply)
        if placeholder is None:
            await self._send_reply(chat_id, reply, reply_to)
            return True, None
        await self._render_into_draft(bot, chat_id, user_id, placeholder, reply, reply_to)
        return True, placeholder

    async def _remember_reply(self, chat_id: int, user_id: int, reply: ParsedReply) -> None:
        """Сохраняет ответ в историю (только когда память включена)."""
        if self.settings.history_messages <= 0:
            return
        await self.memory.add_message(
            chat_id, user_id, "assistant", html_to_plain(reply.text) or "(пустой ответ)"
        )
        self._schedule_summary(chat_id)

    async def _render_into_draft(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        draft: Any,
        reply: ParsedReply,
        reply_to: Message | None,
    ) -> None:
        """Переписывает черновик итоговым текстом (с HTML, а при сбое — простым)."""
        chunks = split_html(reply.text) or ["Готово."]
        if len(chunks) > 1:
            with suppress(TelegramAPIError):
                await bot.delete_message(chat_id, int(draft.message_id))
            await self._send_reply(chat_id, reply, reply_to)
            return
        text = chunks[0]
        done = False
        with suppress(TelegramAPIError):
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=draft.message_id,
                text=text,
                parse_mode=ParseMode.HTML,
            )
            done = True
        if not done:
            with suppress(TelegramAPIError):
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=draft.message_id,
                    text=(html_to_plain(text) or "Готово.")[:4000],
                    parse_mode=None,
                )
        if reply.reaction and reply_to is not None and reply_to.message_id:
            with suppress(TelegramAPIError):
                await bot.set_message_reaction(
                    chat_id=chat_id,
                    message_id=reply_to.message_id,
                    reaction=[ReactionTypeEmoji(emoji=reply.reaction)],
                )

    async def _build_context(self, chat_id: int) -> list[dict[str, str]]:
        keep = self.settings.history_messages
        history = await self.memory.recent(chat_id, max(1, keep))
        summary = await self.memory.summary(chat_id) if keep > 0 else ""
        messages: list[dict[str, str]] = [{"role": "system", "content": self.system_prompt}]
        if summary:
            messages.append({"role": "system", "content": memory_header(summary)})
        messages.extend(history)
        return messages


    async def _send_typing_reveal(
        self,
        chat_id: int,
        reply: ParsedReply,
        reply_to: Message | None,
    ) -> None:
        """Досылает готовый ответ «по кусочкам» — видно, как бот печатает.

        Сначала идёт простым текстом (частичный HTML невалиден), в конце
        сообщение переписывается с разметкой. Обрывов тут быть не может:
        текст уже получен целиком.
        """
        bot = self.bot
        chunks = split_html(reply.text) or ["Готово."]
        plain = html_to_plain(reply.text)
        if bot is None or len(chunks) > 1 or len(plain) < 160:
            await self._send_reply(chat_id, reply, reply_to)
            return

        parts = reveal_parts(plain, steps=8)
        sent: Any = None
        if reply_to is not None:
            with suppress(TelegramAPIError):
                sent = await reply_to.answer(parts[0], parse_mode=None)
        if sent is None:
            with suppress(TelegramAPIError):
                sent = await bot.send_message(chat_id, parts[0], parse_mode=None)
        if sent is None or getattr(sent, "message_id", None) is None:
            await self._send_reply(chat_id, reply, reply_to)
            return

        failed = False
        for part in parts[1:]:
            await asyncio.sleep(0.5)
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=sent.message_id,
                    text=part[:4000],
                    parse_mode=None,
                )
            except TelegramAPIError:
                failed = True
                break
        if failed:
            await self._send_reply(chat_id, reply, reply_to)
            return

        done = False
        with suppress(TelegramAPIError):
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=sent.message_id,
                text=chunks[0],
                parse_mode=ParseMode.HTML,
            )
            done = True
        if not done:
            with suppress(TelegramAPIError):
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=sent.message_id,
                    text=plain[:4000],
                    parse_mode=None,
                )
        if reply.reaction and reply_to is not None and reply_to.message_id:
            with suppress(TelegramAPIError):
                await bot.set_message_reaction(
                    chat_id=chat_id,
                    message_id=reply_to.message_id,
                    reaction=[ReactionTypeEmoji(emoji=reply.reaction)],
                )



    # --- расшифровка тетрадей и эксклюзивный доступ -----------------------
    DECODE_PROMPT = (
        "Перепиши весь рукописный текст с фотографии дословно: сохраняй структуру "
        "абзацев, нумерацию, переносы и даже описки автора. Ничего не сокращай и не "
        "пересказывай. Выведи только текст, без пояснений и оценок."
    )

    def _decode_messages(self, image: str) -> list[dict[str, Any]]:
        return [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": self.DECODE_PROMPT},
                    {"type": "image_url", "image_url": {"url": image}},
                ],
            }
        ]

    async def on_decode(self, message: Message, bot: Bot) -> None:
        """Расшифровка фото тетради: /decode под фото или в ответ на фото."""
        if message.from_user is None or message.from_user.is_bot:
            return
        if (
            self.settings.allowed_user_ids
            and message.from_user.id not in self.settings.allowed_user_ids
        ):
            await self._send(
                bot,
                message.chat.id,
                "🔒 Бот работает в закрытом режиме. Попроси владельца добавить тебя в ALLOWED_USER_IDS.",
            )
            return

        target = self._pick_media(message)
        if target is None and message.reply_to_message is not None:
            target = self._pick_media(message.reply_to_message)
        if target is None:
            await message.answer(
                "Пришли фото тетради и подпиши его <code>/decode</code> "
                "или ответь командой на уже отправленное фото."
            )
            return

        try:
            buffer = BytesIO()
            await bot.download(target, destination=buffer)
            raw = buffer.getvalue()
        except (TelegramAPIError, OSError) as exc:
            log.warning("Не удалось скачать фото для расшифровки: %s", exc)
            await message.answer("Не смог скачать фото из Telegram. Попробуй ещё раз.")
            return
        if not raw:
            await message.answer("Фото пришло пустым — отправь ещё раз.")
            return

        image = "data:" + _guess_mime(raw) + ";base64," + base64.b64encode(raw).decode()
        if message.from_user is not None:
            await self.memory.log_request(
                message.from_user.id,
                message.from_user.username,
                message.chat.id,
                "[расшифровка] фото",
            )
        self._spawn(self._decode_job(message, bot, image))

    async def _decode_job(self, message: Message, bot: Bot, image: str) -> None:
        status = await message.answer("🔍 Расшифровываю тетрадь…")
        user_id = int(getattr(message.from_user, "id", 0) or 0)
        try:
            text = await self._decode_call(image, user_id)
        except Exception:
            log.exception("Расшифровка упала с ошибкой")
            with suppress(TelegramAPIError):
                await bot.delete_message(message.chat.id, status.message_id)
            await message.answer(
                "😔 Расшифровка сорвалась из-за внутренней ошибки — уже смотрю логи."
            )
            return
        with suppress(TelegramAPIError):
            await bot.delete_message(message.chat.id, status.message_id)
        if not text:
            await message.answer(
                "Не получилось расшифровать. Попробуй фото почётче, без бликов и с ровным светом."
            )
            return
        parts = [text[i : i + 3500] for i in range(0, len(text), 3500)] or ["(пусто)"]
        await message.answer("📄 <b>Расшифровка</b>", parse_mode=ParseMode.HTML)
        for part in parts:
            await message.answer(part, parse_mode=None)

    async def _decode_call(self, image: str, user_id: int = 0) -> str:
        """Пробует coarena/Gemini, при сбое — deepseek. Пустая строка = не вышло."""
        exclusive = bool(user_id) and user_id in self.settings.exclusive_user_ids
        attempts: list[tuple[str, AIClient | None, KeyPool]] = []
        if self.ai_coa is not None:
            label = "coa/gemini low" if exclusive else "coa/gemini"
            attempts.append((label, self.ai_coa, self.coa))
        if not exclusive:
            # Эксклюзивному аккаунту расшифровываем только coa-ключами.
            attempts.append(("sk/deepseek", self.ai, self.keys))

        for label, client, pool in attempts:
            if client is None or pool.size == 0:
                continue
            try:
                lease = await pool.acquire()
            except KeyPoolError:
                continue
            try:
                log.info("Расшифровка через %s (модель %s)", label, client.model)
                # max_tokens=0: лимит не ставим — иначе провайдер режет расшифровку.
                extra = {"reasoning_effort": "low"} if exclusive else None
                text = await client.chat(
                    self._decode_messages(image),
                    temperature=0.0,
                    max_tokens=0,
                    api_key=lease.key,
                    extra=extra,
                )
                if len(text.strip()) >= 150:
                    return text
                log.warning(
                    "Расшифровка через %s слишком короткая (%s симв), пробую ещё раз",
                    label,
                    len(text.strip()),
                )
                second = await client.chat(
                    self._decode_messages(image),
                    temperature=0.3,
                    max_tokens=0,
                    api_key=lease.key,
                    extra=extra,
                )
                return second if len(second) > len(text) else text
            except AIAuthError as exc:
                pool.mark_failed(lease.key, str(exc))
                log.warning("Расшифровка через %s: ключ отклонён (%s)", label, exc)
            except AIError as exc:
                log.warning("Расшифровка через %s не вышла: %s", label, exc)
            finally:
                pool.release(lease)
        return ""

    def _exclusive_greeting(self, name: str) -> tuple[str, Any]:
        text = (
            "Привет, <b>" + name + "</b>! У тебя личный доступ 🙂\n\n"
            "<b>Что будем делать сегодня?</b>\n"
            "Выбери вариант — выдам ключ под задачу."
        )
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="1. Текстовые задачи, сайты, презентации",
                        callback_data="x:sk",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="2. Расшифровка тетрадей", callback_data="x:coa"
                    )
                ],
            ]
        )
        return text, markup

    async def _switch_route(
        self, bot: Bot, message: Any, user_id: int, pool_name: str
    ) -> None:
        """Кнопка выбора: какой пул ключей обслуживает запросы этого человека.

        user_id передаём из callback_query.from_user: у message.from_user в
        callback-обновлении лежит сам бот, а не нажавший человек.
        """
        user_id = int(user_id or 0)
        if not (user_id in self.settings.exclusive_user_ids or self._is_admin(user_id)):
            with suppress(TelegramAPIError):
                await bot.send_message(
                    message.chat.id, "Эта панель только для владельца доступа."
                )
            return

        route = "coa" if pool_name == "coa" else "sk"
        await self.memory.set_pref(user_id, "route", route)

        if route == "coa":
            text = (
                "📄 <b>Режим: расшифровка и картинки</b>\n"
                "Запросы идут через Gemini 3.8: присылай фото тетради "
                "(можно с подписью <code>/decode</code>) — верну текст.\n\n"
                "Ключ выдаётся на один запрос и никому не показывается."
            )
        else:
            text = (
                "💬 <b>Режим: текстовые задачи, сайты, презентации</b>\n"
                "Пиши запрос — отвечу. Картинки тоже пойму.\n\n"
                "Ключ выдаётся на один запрос и никому не показывается."
            )
        log.info("Аккаунт %s переключён на пул %s", user_id, route)
        await bot.send_message(message.chat.id, text, parse_mode=ParseMode.HTML)


    async def _send_reply(self, chat_id: int, reply: ParsedReply, reply_to: Message | None) -> None:
        bot = self.bot
        if bot is None:
            return
        chunks = split_html(reply.text) or ["Готово."]

        # Кнопки отключены: к сообщениям ничего не прикрепляем.
        for index, chunk in enumerate(chunks):
            reply_markup = None
            try:
                if index == 0 and reply_to is not None:
                    await reply_to.answer(chunk, reply_markup=reply_markup)
                else:
                    await bot.send_message(chat_id, chunk, reply_markup=reply_markup)
            except TelegramBadRequest:
                log.warning("Telegram отклонил HTML, отправляю простой текст")
                fallback = html_lib.escape(html_to_plain(chunk)) or "…"
                with suppress(TelegramAPIError):
                    if index == 0 and reply_to is not None:
                        await reply_to.answer(fallback, reply_markup=reply_markup)
                    else:
                        await bot.send_message(chat_id, fallback, reply_markup=reply_markup)

        if reply.reaction and reply_to is not None and reply_to.message_id:
            with suppress(TelegramAPIError):
                await bot.set_message_reaction(
                    chat_id=chat_id,
                    message_id=reply_to.message_id,
                    reaction=[ReactionTypeEmoji(emoji=reply.reaction)],
                )

    # --- фоновая память ---------------------------------------------------
    def _schedule_summary(self, chat_id: int) -> None:
        if chat_id in self._summarizing:
            return
        self._summarizing.add(chat_id)
        task = asyncio.create_task(self._summarize(chat_id))
        self._tasks.add(task)
        task.add_done_callback(lambda done, cid=chat_id: self._summary_done(cid, done))

    def _summary_done(self, chat_id: int, task: asyncio.Task[Any]) -> None:
        self._summarizing.discard(chat_id)
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.warning("Не удалось обновить память чата %s: %s", chat_id, error)

    async def _summarize(self, chat_id: int) -> None:
        threshold = max(4, self.settings.summary_trigger - self.settings.summary_keep)
        pending = await self.memory.pending_for_summary(chat_id, self.settings.summary_keep)
        if len(pending) < threshold:
            return
        previous = await self.memory.summary(chat_id)
        rows = pending[-SUMMARY_BATCH_LIMIT:]
        dialog = "\n".join(
            ("Пользователь: " if row["role"] == "user" else "Ассистент: ") + str(row["content"])
            for row in rows
        )[-SUMMARY_DIALOG_CHARS:]
        async with self._semaphore:
            summary = await self.ai.chat(
                build_summary_prompt(previous, dialog),
                temperature=0.2,
                max_tokens=500,
            )
        summary = summary.strip()[:2000]
        if not summary:
            return
        await self.memory.save_summary(chat_id, summary, [row["id"] for row in pending])
        log.info("Память чата %s обновлена (%s сообщений)", chat_id, len(pending))

    # --- вспомогательное --------------------------------------------------
    async def _send(self, bot: Bot, chat_id: int, text: str) -> None:
        with suppress(TelegramAPIError):
            await bot.send_message(chat_id, text)

    def _is_addressed(self, message: Message) -> bool:
        if message.chat.type == "private":
            return True
        replied = message.reply_to_message
        if replied and replied.from_user and replied.from_user.id == self.bot_id:
            return True
        if not self.bot_username:
            return False
        return ("@" + self.bot_username.lower()) in (message.text or "").lower()

    def _strip_mention(self, text: str) -> str:
        if not self.bot_username:
            return text.strip()
        mention = "@" + self.bot_username
        cleaned = text.replace(mention, "").replace(mention.lower(), "").strip()
        return cleaned or text.strip()
