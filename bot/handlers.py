"""Обработчики Telegram: команды, текст, кнопки и общение с моделью.

Здесь живёт вся логика: доступ, лимиты, память, вызов DeepSeek, рендер ответа
(HTML + кнопки) и фоновое сжатие истории в резюме.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import time
from contextlib import asynccontextmanager, suppress
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction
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
from .deepseek import AIClient, AIError
from .memory import ChatMemory
from .prompts import build_summary_prompt, build_system_prompt, memory_header
from .ratelimit import RateLimiter
from .telegram_ui import (
    ParsedReply,
    html_to_plain,
    parse_reply,
    reply_remove_markup,
    split_html,
    to_inline_markup,
    to_reply_keyboard,
)

log = logging.getLogger(__name__)

MAX_INPUT_CHARS = 4000
SUMMARY_BATCH_LIMIT = 48
SUMMARY_DIALOG_CHARS = 12000

# Кнопки с готовым ответом: отвечаем сразу, не тратя запрос к модели.
STATIC_CALLBACKS = {"расскажи, что ты умеешь", "что ты умеешь"}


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

    def __init__(self, settings: Settings, ai: AIClient, memory: ChatMemory) -> None:
        self.settings = settings
        self.ai = ai
        self.memory = memory
        self.bot: Bot | None = None
        self.bot_id = 0
        self.bot_username = ""
        self.system_prompt = build_system_prompt(settings.bot_name)
        self.limiter = RateLimiter(settings.rate_limit_per_min, 60.0)
        self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._summarizing: set[int] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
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

    def _build_router(self) -> Router:
        router = Router(name="main")
        router.message.register(self.on_start, CommandStart())
        router.message.register(self.on_help, Command("help", "info"))
        router.message.register(self.on_reset, Command("reset", "clear"))
        router.message.register(self.on_memory, Command("memory"))
        router.message.register(self.on_stats, Command("stats"))
        router.message.register(self.on_ping, Command("ping"))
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
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Что ты умеешь?", callback_data="расскажи, что ты умеешь"),
                    InlineKeyboardButton(text="Пример кода", callback_data="пример кода на Python"),
                ],
                [InlineKeyboardButton(text="Очистить память", callback_data="sys:reset")],
            ]
        )
        await message.answer(text, reply_markup=markup)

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
            "• делаю кнопки и клавиатуры прямо в чате",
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
                "",
                "Просто напиши вопрос — и поехали 🙂",
            ]
        )
        return "\n".join(lines)

    async def on_help(self, message: Message) -> None:
        text = self._help_text()
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Показать кнопки", callback_data="покажи пример с кнопками"),
                    InlineKeyboardButton(text="Что ты помнишь?", callback_data="что ты обо мне помнишь"),
                ]
            ]
        )
        await message.answer(text, reply_markup=markup)

    async def on_reset(self, message: Message) -> None:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Да, очистить", callback_data="sys:reset"),
                    InlineKeyboardButton(text="Отмена", callback_data="sys:noop"),
                ]
            ]
        )
        await message.answer(
            "🧹 Очистить память этого чата? История и резюме будут удалены.",
            reply_markup=markup,
        )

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
        await self._process(
            chat_id=message.chat.id,
            user_id=message.from_user.id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            text=text,
            reply_to=message,
        )

    async def on_unsupported(self, message: Message) -> None:
        if message.from_user is None or message.from_user.is_bot:
            return
        if not self._is_addressed(message):
            return
        await message.answer("Пока я понимаю только текст 🙂 Напиши сообщение словами.")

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
        if data.lower() in STATIC_CALLBACKS:
            await self._edit_message(bot, message, self._help_text(), None)
            return
        await self._process(
            chat_id=message.chat.id,
            user_id=call.from_user.id,
            username=call.from_user.username,
            first_name=call.from_user.first_name,
            text="Пользователь нажал кнопку: «" + data + "»",
            reply_to=None,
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

        await self.memory.touch_user(user_id, username, first_name)
        await self.memory.add_message(chat_id, user_id, "user", text)
        context = await self._build_context(chat_id)

        try:
            async with typing_indicator(bot, chat_id):
                async with self._semaphore:
                    raw = await self.ai.chat(
                        context,
                        temperature=self.settings.temperature,
                        max_tokens=self.settings.max_output_tokens,
                    )
        except AIError as exc:
            log.warning("Ошибка модели (chat %s): %s", chat_id, exc)
            await self._send(
                bot,
                chat_id,
                "😔 Не удалось получить ответ от модели. Проверь ключ API и лимиты, затем попробуй ещё раз.",
            )
            return
        except Exception:
            log.exception("Неожиданная ошибка при обращении к модели")
            await self._send(bot, chat_id, "😔 Что-то пошло не так. Попробуй ещё раз.")
            return

        reply = parse_reply(raw)
        plain = html_to_plain(reply.text) or "(пустой ответ)"
        await self.memory.add_message(chat_id, user_id, "assistant", plain)
        await self._send_reply(chat_id, reply, reply_to)
        if self.settings.history_messages > 0:
            self._schedule_summary(chat_id)

    async def _build_context(self, chat_id: int) -> list[dict[str, str]]:
        keep = self.settings.history_messages
        history = await self.memory.recent(chat_id, max(1, keep))
        summary = await self.memory.summary(chat_id) if keep > 0 else ""
        messages: list[dict[str, str]] = [{"role": "system", "content": self.system_prompt}]
        if summary:
            messages.append({"role": "system", "content": memory_header(summary)})
        messages.extend(history)
        return messages

    async def _send_reply(self, chat_id: int, reply: ParsedReply, reply_to: Message | None) -> None:
        bot = self.bot
        if bot is None:
            return
        chunks = split_html(reply.text) or ["Готово."]

        if reply.remove_reply:
            markup: Any = reply_remove_markup()
        elif reply.reply_rows:
            markup = to_reply_keyboard(reply.reply_rows)
        elif reply.inline_rows:
            markup = to_inline_markup(reply.inline_rows)
        else:
            markup = None

        for index, chunk in enumerate(chunks):
            is_last = index == len(chunks) - 1
            reply_markup = markup if is_last else None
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
