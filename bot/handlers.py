"""Обработчики Telegram: команды, текст, кнопки и общение с моделью.

Здесь живёт вся логика: доступ, лимиты, память, вызов DeepSeek, рендер ответа
(HTML + кнопки) и фоновое сжатие истории в резюме.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html as html_lib
import logging
import time
from contextlib import asynccontextmanager, suppress
from io import BytesIO
from pathlib import Path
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
from .config import BASE_DIR, Settings
from .deepseek import AIAuthError, AIClient, AIError
from .keypool import KeyPool, KeyPoolError
from .memory import ChatMemory
from .prompts import (
    DEFAULT_PROMPT_FILE,
    build_summary_prompt,
    load_system_prompt,
    memory_header,
)
from .ratelimit import RateLimiter
from .telegram_ui import (
    ParsedReply,
    html_to_plain,
    latex_to_plain,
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
    """Сбой, при котором стоит попробовать другой ключ.

    Сеть и таймаут: провайдер мог задуматься на конкретном ключе, соседний
    часто отвечает быстрее. Сколько ждать — решает лестница таймаутов в
    _ask_model (60 → 120 → 180 секунд).
    """
    text = str(exc).lower()
    return "сеть:" in text or "не ответила" in text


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
        # coarena — только расшифровка фото, текст идёт через tokenrouter.
        self.ai_coa = ai_coa
        self.coa = coa_keys or KeyPool([])
        self.bot: Bot | None = None
        self.bot_id = 0
        self.bot_username = ""
        # Промпт живёт в файле на сервере: правится без пересборки.
        # Явно заданный путь — единственный источник; иначе ищем по умолчанию.
        if settings.system_prompt_file:
            self._prompt_paths = [Path(settings.system_prompt_file)]
        else:
            self._prompt_paths = [
                settings.data_dir / DEFAULT_PROMPT_FILE,
                BASE_DIR / DEFAULT_PROMPT_FILE,
            ]
        self._prompt_cache: tuple[str, float] = ("", -1.0)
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

    def _prompt_source(self) -> str:
        """Откуда взят промпт — путь к файлу или «встроенный»."""
        _, source = load_system_prompt(
            *self._prompt_paths, fallback_name=self.settings.bot_name
        )
        return source

    def _prompt_info(self) -> tuple[str, int, str, str]:
        """Паспорт промпта: путь, длина, отпечаток и время правки. Без текста."""
        prompt, source = load_system_prompt(
            *self._prompt_paths, fallback_name=self.settings.bot_name
        )
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
        stamp = ""
        if source != "встроенный":
            try:
                stamp = time.strftime(
                    "%d.%m %H:%M UTC", time.gmtime(Path(source).stat().st_mtime)
                )
            except OSError:
                stamp = ""
        return source, len(prompt), digest, stamp

    def _system_prompt(self) -> str:
        """Промпт из systemprompt.txt как есть; правка файла подхватывается сама."""
        for path in self._prompt_paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            stamp = stat.st_mtime
            cached_text, cached_stamp = self._prompt_cache
            if cached_stamp == stamp and cached_text:
                return cached_text
            prompt, source = load_system_prompt(path, fallback_name=self.settings.bot_name)
            if source != "встроенный":
                self._prompt_cache = (prompt, stamp)
                log.info("Системный промпт: %s (%s символов)", source, len(prompt))
                return prompt
        prompt, source = load_system_prompt(
            *self._prompt_paths, fallback_name=self.settings.bot_name
        )
        self._prompt_cache = (prompt, -1.0)
        return prompt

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
            "Привет, " + name + ". Пиши вопрос текстом или присылай фото: "
            "разберу код, перепишу текст, объясню сложное.\n\n"
            + self._memory_line()
            + "\n\n/help — что умею. /memory — что помню. /reset — стереть память."
        )
        is_admin = bool(message.from_user and self._is_admin(message.from_user.id))
        if message.from_user and message.from_user.id in self.settings.exclusive_user_ids:
            greeting, markup = self._exclusive_greeting(name)
            if is_admin:
                markup = self._with_prompt_button(markup)
            await message.answer(greeting, reply_markup=markup)
            return
        if is_admin:
            await message.answer(
                text, reply_markup=self._with_prompt_button(InlineKeyboardMarkup(inline_keyboard=[]))
            )
            return
        await message.answer(text)

    def _prompt_button(self) -> Any:
        """Кнопка 🔓: показать системный промпт из файла. Только для админа."""
        return InlineKeyboardButton(text="🔓", callback_data="sys:prompt")

    def _with_prompt_button(self, markup: Any) -> Any:
        rows = list(getattr(markup, "inline_keyboard", []) or [])
        rows.append([self._prompt_button()])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _memory_line(self) -> str:
        """Честная строка про память: зависит от HISTORY_MESSAGES."""
        if self.settings.history_messages > 0:
            return "Прошлые сообщения этого чата помню."
        return "Прошлые сообщения не храню: отвечаю на то, что сказано сейчас."

    def _help_text(self) -> str:
        """Справка о возможностях — одна и та же для /help и для кнопки."""
        lines = [
            "Отвечаю на вопросы, разбираю код, пишу и правлю тексты. Фото тоже читаю: "
            "пришли картинку, разберу что на ней.",
        ]
        if self.settings.history_messages > 0:
            lines.append("Помню, о чём говорили в этом чате.")
        else:
            lines.append("Каждое сообщение разбираю отдельно, прошлые не подмешиваю.")
        lines.extend(
            [
                "",
                "Команды:",
                "/help — это сообщение",
                "/decode — расшифровать фото тетради",
                "/deep вопрос — подумать дольше, ответ подробнее",
                "/memory — что помню",
                "/reset — стереть память",
                "/ping — проверить связь",
            ]
        )
        return "\n".join(lines)

    async def on_help(self, message: Message) -> None:
        await message.answer(self._help_text())

    async def on_reset(self, message: Message) -> None:
        await self.memory.reset(message.chat.id)
        if self.settings.history_messages > 0:
            await message.answer("Память этого чата стёрта.")
        else:
            await message.answer("Память выключена, стирать нечего.")

    async def on_memory(self, message: Message) -> None:
        overview = await self.memory.chat_overview(message.chat.id)
        summary = str(overview.get("summary") or "").strip()
        if summary:
            text = (
                "Что помню:\n\n"
                + html_lib.escape(summary)
                + "\n\nСообщений в памяти: "
                + str(overview.get("messages", 0))
            )
        else:
            text = "Пока ничего не запомнил."
        await message.answer(text)

    async def on_ping(self, message: Message) -> None:
        started = time.perf_counter()
        sent = await message.answer("pong")
        latency = int((time.perf_counter() - started) * 1000)
        with suppress(TelegramAPIError):
            await sent.edit_text("pong · " + str(latency) + " мс")

    async def on_stats(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self.settings.admin_ids or user_id not in self.settings.admin_ids:
            await message.answer("Команда только для владельца бота.")
            return
        stats = await self.memory.stats()
        text = (
            "Версия " + __version__
            + ", аптайм " + human_uptime(time.time() - self._started_at)
            + ", модель " + html_lib.escape(self.settings.ai_model) + ".\n"
            "Чатов " + str(stats["chats"])
            + ", людей " + str(stats["users"])
            + ", сообщений в памяти " + str(stats["messages"]) + ". Режим " + self.settings.mode + "."
        )
        await message.answer(text)

    # --- админ-панель (только владелец) ------------------------------------
    def _is_admin(self, user_id: int) -> bool:
        return bool(self.settings.admin_ids) and user_id in self.settings.admin_ids

    async def _deny_admin(self, message: Message) -> None:
        await message.answer("Команда только для владельца бота.")

    async def on_admin(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self._is_admin(user_id):
            await self._deny_admin(message)
            return
        stats = await self.memory.stats()
        text = (
            "Панель.\n\n"
            "Модель: <code>" + html_lib.escape(self.settings.ai_model) + "</code>\n"
            "Пул текста: " + html_lib.escape(self.keys.describe()) + "\n"
            "Пул расшифровки: " + html_lib.escape(self.coa.describe()) + "\n"
            "Аптайм: " + human_uptime(time.time() - self._started_at) + "\n"
            "Людей " + str(stats["users"])
            + ", чатов " + str(stats["chats"])
            + ", запросов " + str(stats["requests"]) + ".\n\n"
            "/users — участники\n"
            "/requests [N | @ник | id] — журнал запросов\n"
            "/find текст — поиск по журналу\n"
            "/broadcast текст — рассылка всем\n"
            "/stats — цифры, /ping — задержка"
        )
        await message.answer(text)

    async def on_users(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self._is_admin(user_id):
            await self._deny_admin(message)
            return
        users = await self.memory.all_users()
        if not users:
            await message.answer("Бота ещё никто не запускал.")
            return
        lines = ["Участники (" + str(len(users)) + "):"]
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
            await message.answer("Журнал пуст.")
            return
        await self._send_chunks(message, self._format_requests(rows, "Последние запросы"))

    async def on_find(self, message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if not self._is_admin(user_id):
            await self._deny_admin(message)
            return
        needle = (message.text or "").partition(" ")[2].strip()
        if not needle:
            await message.answer("Формат: /find слово")
            return
        rows = await self.memory.search_requests(needle, 15)
        if not rows:
            await message.answer("По «" + html_lib.escape(needle) + "» ничего нет.")
            return
        await self._send_chunks(
            message, self._format_requests(rows, "Нашёл по «" + needle + "»")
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
            await message.answer("Формат: /broadcast текст")
            return
        users = await self.memory.all_users()
        if not users:
            await message.answer("Рассылать некому: бота ещё никто не запускал.")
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
            "Ушло " + str(sent) + ", не дошло " + str(failed) + " из " + str(len(users)) + "."
        )

    async def _send_chunks(self, message: Message, text: str) -> None:
        for chunk in split_html(text) or ["Сообщение не отправилось."]:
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
            await message.answer("Такой команды нет. Список команд: /help.")
            return
        if not self._is_addressed(message):
            return
        text = self._strip_mention(text)
        if not text:
            await message.answer("Напиши вопрос.")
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
                "/deep вопрос — модель подумает дольше и ответит подробнее. "
                "Ждать минуту или две."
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
                "Бот закрыт. Попроси владельца добавить твой id в ALLOWED_USER_IDS.",
            )
            return

        target = self._pick_media(message)
        if target is None:
            await message.answer(
                "Файл больше 8 МБ. Пришли картинку поменьше."
            )
            return

        try:
            buffer = BytesIO()
            await bot.download(target, destination=buffer)
            raw = buffer.getvalue()
        except (TelegramAPIError, OSError) as exc:
            log.warning("Не удалось скачать картинку: %s", exc)
            await message.answer("Не скачал картинку из Telegram. Отправь ещё раз.")
            return
        if not raw:
            await message.answer("Файл пришёл пустым. Отправь снова.")
            return

        caption = (message.caption or "").strip()
        text = caption or "Опиши, что на картинке. Если есть текст, перепиши его."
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
            "Читаю текст и фото. Голос, стикеры и видео не разбираю."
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
            await self._edit_message(bot, message, "Память этого чата стёрта.", None)
        elif action == "prompt":
            await self._edit_message(
                bot, message, "Спрашиваю coarena / " + self.settings.coa_model + "…", None
            )
            probe = await self._probe_coa()
            source, length, digest, stamp = self._prompt_info()
            lines = [
                probe,
                "",
                "Промпт: " + source,
                str(length) + " символов, sha256 " + digest,
            ]
            if stamp:
                lines.append("изменён " + stamp)
            await self._edit_message(bot, message, "\n".join(lines), None)
        elif action == "noop":
            await self._edit_message(bot, message, "Ничего не менял.", None)

    async def _probe_coa(self) -> str:
        """Пробный запрос в coarena/Gemini: проверяет ключи и модель на ходу."""
        if self.ai_coa is None or self.coa.size == 0:
            return "coarena не настроена: ключей coa нет."
        try:
            lease = await self.coa.acquire()
        except KeyPoolError:
            return "Свободных ключей coa сейчас нет."
        model = str(getattr(self.ai_coa, "model", self.settings.coa_model))
        started = time.perf_counter()
        try:
            answer = await self.ai_coa.chat(
                [{"role": "user", "content": "Ответь одним словом: работает"}],
                temperature=0.0,
                max_tokens=32,
                api_key=lease.key,
                extra={"reasoning_effort": "low"},
                timeout=60.0,
            )
        except AIAuthError as exc:
            self.coa.mark_failed(lease.key, str(exc))
            return "coarena отклонила ключ: " + str(exc)
        except AIError as exc:
            return "coarena не ответила: " + str(exc)
        finally:
            self.coa.release(lease)
        elapsed = time.perf_counter() - started
        text = (answer or "").strip().replace("\n", " ")[:80] or "(пусто)"
        return (
            "coarena OK: "
            + model
            + ", ключ …"
            + lease.key[-4:]
            + ", "
            + str(round(elapsed, 1))
            + " с, ответ: «"
            + text
            + "»"
        )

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
            await self._send(
                bot,
                chat_id,
                "Слишком часто. Подожди " + str(int(wait) + 1) + " с.",
            )
            return

        text = (text or "").strip()[:MAX_INPUT_CHARS]
        if not text:
            await self._send(bot, chat_id, "Сообщение пустое.")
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
            await self._send(bot, chat_id, "Ключей API нет: LLM_API_KEYS пуст.")
            return
        except AIError as exc:
            log.warning("Ошибка модели (chat %s): %s", chat_id, exc)
            await self._send(bot, chat_id, "Модель не ответила. Попробуй через минуту.")
            return
        except Exception:
            log.exception("Неожиданная ошибка при обращении к модели")
            await self._send(bot, chat_id, "Сломалось на моей стороне. Попробуй ещё раз.")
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
                {"role": "system", "content": self._system_prompt()},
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

    async def _ask_race(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        context: list[dict[str, str]],
        reply_to: Message | None,
        deep: bool,
        route: str,
    ) -> str | None:
        """Гонка ключей: несколько запросов сразу, побеждает первый ответивший.

        Каждый ключ получает отдельный запрос, поэтому дневная квота ключей не
        растёт: один ключ — один запрос, как и было. Лишние запросы глушим,
        как только пришёл первый ответ.
        """
        pool = self.keys
        client = self.ai
        race = max(1, min(self.settings.ai_race, pool.size))
        tasks: list[asyncio.Task[Any]] = []
        leases: list[Any] = []
        errors: list[AIError] = []
        last_key = ""
        timeout = float(self.settings.ai_timeout)
        start = time.monotonic()

        if pool.free == 0:
            await self._send(
                bot,
                chat_id,
                "Все ключи заняты, ты "
                + str(pool.position())
                + "-й в очереди. Ждать примерно "
                + str(max(1, int(round(pool.eta_seconds(pool.position())))))
                + " с.",
            )

        try:
            for index in range(race):
                lease = await pool.acquire(avoid=last_key or None)
                last_key = lease.key
                leases.append(lease)
                tasks.append(
                    asyncio.create_task(
                        self._call_model(
                            bot,
                            chat_id,
                            user_id,
                            context,
                            reply_to,
                            lease.key,
                            deep,
                            client=client,
                            timeout=timeout,
                        )
                    )
                )
                if self.settings.ai_race_delay > 0 and index + 1 < race:
                    await asyncio.sleep(self.settings.ai_race_delay)

            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    exc = task.exception()
                    if exc is None:
                        log.info(
                            "Гонка ключей: ответ за %.1f c, глушу остальные",
                            time.monotonic() - start,
                        )
                        return task.result()
                    if isinstance(exc, AIAuthError):
                        for lease in leases:
                            pool.mark_failed(lease.key, str(exc))
                    if isinstance(exc, AIError):
                        errors.append(exc)
                    else:
                        raise exc
            raise errors[-1] if errors else AIError("ни один ключ не ответил")
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for lease in leases:
                pool.release(lease)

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
        """Запрос к модели: основная цепочка провайдеров и запасная."""
        if not self.settings.ai_stream and self.settings.ai_race > 1 and self.keys.size > 1:
            return await self._ask_race(
                bot, chat_id, user_id, context, reply_to, deep, route
            )
        # Текстовые запросы идут только через tokenrouter на sk-ключах.
        # coarena не подменяет текст: она живёт исключительно для фото.
        attempts: list[tuple[str, AIClient, KeyPool, dict[str, Any] | None]] = [
            ("tokenrouter", self.ai, self.keys, None)
        ]
        last_error: AIError | None = None
        # Лестница таймаутов: два быстрых захода (вдруг провайдер просто
        # задумался) и один длинный, чтобы не мучить человека семь минут сразу.
        # Ответ с «думанием» идёт дольше: даём 150, 240 и 300 секунд.
        timeouts = [150.0, 240.0, 300.0]
        async with typing_indicator(bot, chat_id):
            for label, client, pool, extra in attempts:
                async with self._semaphore:
                    if pool.free == 0:
                        position = pool.position()
                        eta = pool.eta_seconds(position)
                        await self._send(
                            bot,
                            chat_id,
                            "Все ключи заняты, ты "
                            + str(position)
                            + "-й в очереди. Ждать примерно "
                            + str(max(1, int(round(eta))))
                            + " с.",
                        )
                    tries = 0
                    last_key = ""
                    while True:
                        tries += 1
                        attempt_timeout = timeouts[min(tries - 1, len(timeouts) - 1)]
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
                                timeout=attempt_timeout,
                            )
                        except AIAuthError as exc:
                            pool.mark_failed(lease.key, str(exc))
                            if pool.size == 0:
                                last_error = AIError(
                                    "все ключи отклонены провайдером"
                                )
                                break
                            if tries >= 3:
                                last_error = exc
                                break
                            continue
                        except AIError as exc:
                            last_error = exc
                            if tries < len(timeouts) and _is_retryable(exc):
                                log.info(
                                    "Повторю запрос другим ключом (%s, попытка %s)",
                                    exc,
                                    tries + 1,
                                )
                                continue
                            log.warning(
                                "Провайдер %s не ответил: %s — пробую следующий",
                                label,
                                exc,
                            )
                            break
                        finally:
                            pool.release(lease)
        raise last_error or AIError("ни один провайдер не ответил")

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
        timeout: float | None = None,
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
            timeout=timeout,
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
        chunks = split_html(reply.text) or ["Пустой ответ от модели."]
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
        messages: list[dict[str, str]] = [
            {"role": "system", "content": self._system_prompt()}
        ]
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
        "пересказывай. Выведи только текст, без пояснений и оценок. "
        "Не используй LaTeX и Markdown: никаких $, \\gamma, ^, _, **, #. "
        "Знаки пиши так, как они стоят в тетради, обычными символами. "
        "Если символ не читается, поставь [?] вместо догадки."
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
                "Пришли фото и подпиши /decode. Можно ответить /decode на уже отправленное фото."
            )
            return

        try:
            buffer = BytesIO()
            await bot.download(target, destination=buffer)
            raw = buffer.getvalue()
        except (TelegramAPIError, OSError) as exc:
            log.warning("Не удалось скачать фото для расшифровки: %s", exc)
            await message.answer("Не скачал фото из Telegram. Попробуй снова.")
            return
        if not raw:
            await message.answer("Фото пустое. Отправь другое.")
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
        status = await message.answer("Читаю тетрадь…")
        user_id = int(getattr(message.from_user, "id", 0) or 0)
        try:
            text = await self._decode_call(image, user_id)
        except Exception:
            log.exception("Расшифровка упала с ошибкой")
            with suppress(TelegramAPIError):
                await bot.delete_message(message.chat.id, status.message_id)
            await message.answer("Расшифровка сломалась. Смотрю логи.")
            return
        with suppress(TelegramAPIError):
            await bot.delete_message(message.chat.id, status.message_id)
        if not text:
            await message.answer(
                "Не получилось прочитать. Нужно фото почётче, без бликов."
            )
            return
        text = latex_to_plain(text)
        parts = [text[i : i + 3500] for i in range(0, len(text), 3500)] or ["(пусто)"]
        await message.answer("Расшифровка:")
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
            "Привет, " + name + ". Что будем делать сегодня?\n\n"
            "Выбери кнопкой, дальше просто пиши."
        )
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Текстовые задачи, сайты, презентации",
                        callback_data="x:sk",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="Расшифровка тетрадей", callback_data="x:coa"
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
                    message.chat.id, "Эти кнопки не для тебя."
                )
            return

        route = "coa" if pool_name == "coa" else "sk"
        await self.memory.set_pref(user_id, "route", route)

        if route == "coa":
            text = "Режим расшифровки. Присылай фото тетради, верну текст."
        else:
            text = "Обычный режим. Пиши запрос."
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
