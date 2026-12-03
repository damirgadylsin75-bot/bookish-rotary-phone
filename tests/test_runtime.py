"""Проверки совместимости с установленной версией aiogram и сборки клавиатур."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import replace
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup

from bot.config import Settings
from bot.handlers import BotApp
from bot.telegram_ui import (
    parse_reply,
    reply_remove_markup,
    to_inline_markup,
    to_reply_keyboard,
)

FENCE = "\x60" * 3
TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"


def _settings() -> Settings:
    return replace(
        Settings.load(),
        bot_token=TOKEN,
        ai_api_key="test-key",
        data_dir=Path("data"),
    )


def test_settings_validation_collects_problems() -> None:
    settings = replace(
        Settings.load(),
        bot_token="",
        ai_api_key="",
        ai_base_url="ftp://nope",
        mode="weird",
    )
    assert len(settings.validate()) >= 4


def test_bot_construction_and_api_surface() -> None:
    async def scenario() -> None:
        bot = Bot(
            TOKEN,
            default=DefaultBotProperties(
                parse_mode=ParseMode.HTML,
                link_preview_is_disabled=True,
            ),
        )
        try:
            assert bot.id == 123456789
            assert hasattr(bot, "set_message_reaction")
            assert hasattr(bot, "send_chat_action")
        finally:
            await bot.session.close()

    asyncio.run(scenario())


def test_bot_accepts_proxy_session() -> None:
    async def scenario() -> None:
        session = AiohttpSession(proxy="http://127.0.0.1:3128")
        bot = Bot(TOKEN, session=session)
        try:
            assert bot.session is session
        finally:
            await bot.session.close()

    asyncio.run(scenario())


def test_polling_and_webhook_signatures() -> None:
    polling = inspect.signature(Dispatcher.start_polling)
    assert "allowed_updates" in polling.parameters
    assert "handle_signals" in polling.parameters

    webhook = inspect.signature(Bot.set_webhook)
    assert "secret_token" in webhook.parameters
    assert "drop_pending_updates" in inspect.signature(Bot.delete_webhook).parameters

    from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
    from aiohttp import web  # noqa: F401

    assert callable(SimpleRequestHandler)
    assert callable(setup_application)


def test_dispatcher_accepts_router() -> None:
    from bot.keypool import KeyPool

    app = BotApp(
        _settings(),
        ai=None,  # type: ignore[arg-type]
        memory=None,  # type: ignore[arg-type]
        keys=KeyPool(["k1"]),
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(app.router)
    update_types = dispatcher.resolve_used_update_types()
    assert "message" in update_types
    assert "callback_query" in update_types


def test_markup_builders() -> None:
    raw = (
        FENCE
        + 'tg\n{"text": "Ок", "buttons": [[{"text": "A", "data": "a"}], '
        + '[{"text": "Сайт", "url": "https://example.com"}]], '
        + '"reply": [[{"text": "Меню"}]]}\n'
        + FENCE
    )
    parsed = parse_reply(raw)

    inline = to_inline_markup(parsed.inline_rows)
    assert isinstance(inline, InlineKeyboardMarkup)
    assert inline.inline_keyboard[0][0].text == "A"
    assert inline.inline_keyboard[0][0].callback_data == "a"
    assert inline.inline_keyboard[1][0].url == "https://example.com"

    keyboard = to_reply_keyboard(parsed.reply_rows)
    assert isinstance(keyboard, ReplyKeyboardMarkup)
    assert keyboard.keyboard[0][0].text == "Меню"
    assert keyboard.resize_keyboard is True

    assert reply_remove_markup() is not None
