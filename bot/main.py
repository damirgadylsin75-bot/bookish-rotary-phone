"""Точка входа: конфигурация, запуск polling или webhook, корректное завершение."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramUnauthorizedError,
)
from aiogram.types import BotCommand, BotFullInfo
from aiohttp_socks import ProxyConnectionError

from . import __version__
from .config import Settings
from .deepseek import AIClient
from .handlers import BotApp
from .keypool import KeyPool
from .memory import ChatMemory
from .netcheck import log_telegram_network, proxy_display
from .webserver import run_health_server

# Совместимость с эмулятором Bot Lab (RelaxNet), возвращающим Bot API 7.x
for _field in (
    "supports_guest_queries",
    "needs_inline_query_location",
    "has_topics_enabled",
    "allows_users_to_create_topics",
    "has_topic_sidebar",
    "can_manage_bots",
    "supports_join_request_queries",
):
    if _field in getattr(BotFullInfo, "model_fields", {}):
        BotFullInfo.model_fields[_field].default = False
with contextlib.suppress(Exception):
    BotFullInfo.model_rebuild(force=True)

log = logging.getLogger("bot")

HEARTBEAT_INTERVAL = 15.0

TELEGRAM_NETWORK_HINT = (
    " api.telegram.org с серверов RelaxDev доступен только по IPv6, а этот контейнер"
    " в сеть tg-net не попал (TG_OPTION=1 её не выдал). Рабочий путь — исходящий прокси"
    " платформы: «Переменные» → «Webhook / Proxy» → «Получить адрес прокси»;"
    " платформа сама проставит HTTP_PROXY/HTTPS_PROXY, после этого нужен редеплой."
)

COMMANDS = [
    BotCommand(command="start", description="Начать / приветствие"),
    BotCommand(command="help", description="Что я умею"),
    BotCommand(command="memory", description="Что я помню"),
    BotCommand(command="reset", description="Очистить память"),
    BotCommand(command="ping", description="Проверка связи"),
]


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def heartbeat_loop(path: Path, stop: asyncio.Event) -> None:
    """Пишет время в data/heartbeat — по нему Docker понимает, что бот жив."""
    path.parent.mkdir(parents=True, exist_ok=True)
    while not stop.is_set():
        try:
            path.write_text(str(time.time()), encoding="utf-8")
        except OSError:
            log.debug("Не удалось записать heartbeat")
        try:
            await asyncio.wait_for(stop.wait(), timeout=HEARTBEAT_INTERVAL)
        except TimeoutError:
            pass


_REASONING_VARIANTS: list[tuple[str, dict[str, Any]]] = [
    ("thinking off", {"thinking": {"type": "disabled"}}),
    (
        "thinking off + effort low",
        {"thinking": {"type": "disabled"}, "reasoning_effort": "low"},
    ),
    ("effort=low", {"reasoning_effort": "low"}),
    ("effort=minimal", {"reasoning_effort": "minimal"}),
    ("effort=none", {"reasoning_effort": "none"}),
    ("effort=off", {"reasoning_effort": "off"}),
]


async def log_ai_endpoint(settings: Settings) -> None:
    """Логирует настройки модели и проверяет ключ, адрес и варианты thinking."""
    base = settings.ai_base_url.rstrip("/")
    key = settings.ai_api_key
    if key == "auto-generated-stub-for-build":
        key_note = "заглушка платформы вместо значения"
    elif key:
        key_note = "задан, длина " + str(len(key))
    else:
        key_note = "не задан"
    log.info(
        "Модель: %s | адрес: %s | ключ: %s | ключей в пуле: %s",
        settings.ai_model or "(не задан)",
        base or "(не задан)",
        key_note,
        len(settings.ai_api_keys),
    )
    if not base.startswith("http") or not key:
        log.warning(
            "Модель не настроена: нужны LLM_BASE_URL (вид https://.../v1) и LLM_API_KEY."
        )
        return

    headers = {"Authorization": "Bearer " + key}
    try:
        async with httpx.AsyncClient(
            timeout=120.0, follow_redirects=True, headers=headers
        ) as client:
            # Пробы идут первыми: список моделей у роутера иногда отвечает долго,
            # и тогда мы хотя бы увидим, какой параметр отключает «думание».
            if os.getenv("AI_SELFTEST") == "1":
                # Диагностика только по требованию: /models у роутера иногда
                # висит до таймаута, а бот не должен ждать этого при старте.
                for label, extra in _REASONING_VARIANTS:
                    await _probe_chat(client, base, settings.ai_model, extra, label)
                await _check_models(client, base, settings.ai_model)
    except httpx.HTTPError as exc:
        log.warning("Проверка модели: %s", exc.__class__.__name__)


async def _check_models(client: httpx.AsyncClient, base: str, model: str) -> list[str]:
    """GET /models: подтверждает ключ и показывает доступные deepseek/free модели."""
    try:
        resp = await client.get(base + "/models")
    except httpx.HTTPError as exc:
        log.warning("Проверка %s/models: %s", base, exc.__class__.__name__)
        return []
    log.info("Проверка %s/models -> HTTP %s", base, resp.status_code)
    if resp.status_code == 404:
        log.warning(
            "По этому адресу нет OpenAI-совместимого API: обычно нужен .../v1."
        )
        return []
    if resp.status_code in (401, 403):
        log.warning("Ключ модели не принят (HTTP %s).", resp.status_code)
        return []
    if resp.status_code != 200:
        return []
    ids = _model_ids(resp)
    highlights = [m for m in ids if "deepseek" in m.lower() or "free" in m.lower()]
    log.info(
        "Моделей доступно: %s. deepseek/free: %s",
        len(ids),
        ", ".join(highlights)[:600] or "(нет)",
    )
    if ids and model not in ids:
        log.warning("Модели %s нет в списке — задайте LLM_MODEL из списка выше.", model)
    return ids


def _model_ids(resp: httpx.Response) -> list[str]:
    """Идентификаторы моделей из ответа /models."""
    try:
        data = resp.json()
    except ValueError:
        return []
    items = data.get("data") if isinstance(data, dict) else None
    return [
        str(item.get("id"))
        for item in (items or [])
        if isinstance(item, dict) and item.get("id")
    ]


async def _probe_chat(
    client: httpx.AsyncClient,
    base: str,
    model: str,
    extra: dict[str, Any],
    label: str,
) -> None:
    """Пробный запрос: видно, отключается ли «думание» и сколько это длится."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "user", "content": "Напиши четверостишие про осень"},
        ],
        "stream": False,
    }
    payload.update(extra)
    started = time.monotonic()
    try:
        probe = await client.post(base + "/chat/completions", json=payload)
    except httpx.HTTPError as exc:
        log.warning("Проба «%s»: %s", label, exc.__class__.__name__)
        return
    elapsed = time.monotonic() - started
    if probe.status_code != 200:
        log.warning(
            "Проба «%s»: HTTP %s за %.1f c %s",
            label,
            probe.status_code,
            elapsed,
            (probe.text or "")[:140],
        )
        return
    try:
        data = probe.json()
    except ValueError:
        log.warning("Проба «%s»: не-JSON ответ", label)
        return
    choices = data.get("choices") or []
    first = choices[0] if choices else {}
    message = first.get("message") or {}
    content = message.get("content") or ""
    thinking = message.get("reasoning_content") or ""
    log.info(
        "Проба «%s»: %.1f c, символов=%s, думал=%s, finish=%s",
        label,
        elapsed,
        len(content),
        bool(thinking),
        first.get("finish_reason"),
    )


async def set_commands(bot: Bot) -> None:
    with contextlib.suppress(Exception):
        await bot.set_my_commands(COMMANDS)


async def run_webhook(settings: Settings, dp: Dispatcher, bot: Bot) -> None:
    from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
    from aiohttp import web

    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "version": __version__})

    app.router.add_get("/health", health)
    app.router.add_get("/healthz", health)
    SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=settings.webhook_secret or None,
    ).register(app, path=settings.webhook_path)
    setup_application(app, dp, bot=bot)

    listen_port = settings.web_port or settings.port
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, settings.host, listen_port)
    await site.start()
    url = settings.webhook_base_url + settings.webhook_path
    await bot.set_webhook(
        url=url,
        secret_token=settings.webhook_secret or None,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=True,
    )
    log.info("Webhook запущен: %s (слушаю %s:%s)", url, settings.host, listen_port)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop.set)
    try:
        await stop.wait()
    finally:
        with contextlib.suppress(Exception):
            await bot.delete_webhook()
        with contextlib.suppress(Exception):
            await runner.cleanup()


async def run() -> None:
    settings = Settings.load()
    setup_logging(settings.log_level)

    problems = settings.validate()
    if problems:
        raise SystemExit("Ошибка конфигурации:\n  - " + "\n  - ".join(problems))

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    log.info(
        "Запуск pops-bot %s: модель %s, режим %s",
        __version__, settings.ai_model, settings.mode,
    )

    stop = asyncio.Event()

    # HTTP-сервер здоровья (RelaxDev: WEB_PORT=8080). Ошибка порта не критична.
    health_task: asyncio.Task[Any] | None = None
    if settings.mode == "polling" and settings.http_port:
        health_task = asyncio.create_task(run_health_server(settings, stop))
        await asyncio.sleep(0)

    # Диагностика сети уже после того, как порт занят: платформа видит живой сервис.
    # Возвращает прокси, только если он реально доступен из контейнера.
    await log_ai_endpoint(settings)
    telegram_proxy = await log_telegram_network(settings)

    api_server = (
        TelegramAPIServer.from_base(settings.telegram_api_url)
        if settings.telegram_api_url
        else None
    )
    if api_server:
        log.info("Используется эмулятор / кастомный Bot API сервер: %s", settings.telegram_api_url)

    route_proxy = telegram_proxy
    session = AiohttpSession(
        api=api_server or TelegramAPIServer.from_base("https://api.telegram.org"),
        timeout=30.0,
        proxy=route_proxy or None,
    )
    bot = Bot(
        settings.bot_token,
        session=session,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML,
            link_preview_is_disabled=True,
        ),
    )
    memory = ChatMemory(settings.db_path)
    ai = AIClient(
        api_key=settings.ai_api_key,
        base_url=settings.ai_base_url,
        model=settings.ai_model,
        timeout=settings.ai_timeout,
        max_retries=settings.ai_max_retries,
    )
    log.info(
        "Эксклюзивные аккаунты: %s | админы: %s",
        sorted(settings.exclusive_user_ids) or "нет",
        sorted(settings.admin_ids) or "нет",
    )
    keys = KeyPool(list(settings.ai_api_keys) or [settings.ai_api_key])
    log.info("Пул ключей модели: %s", keys.describe())

    # Отдельный пул для расшифровки тетрадей: Gemini 3.8 на coarena.ai.
    coa_keys = KeyPool(list(settings.coa_api_keys), avg_seconds=20.0)
    ai_coa = AIClient(
        api_key=settings.coa_api_keys[0] if settings.coa_api_keys else "",
        base_url=settings.coa_base_url,
        model=settings.coa_model,
        timeout=settings.ai_timeout,
        max_retries=1,
        use_env_extra=False,
    )
    log.info(
        "Пул расшифровки (coa): %s, модель %s на %s",
        coa_keys.describe(),
        settings.coa_model,
        settings.coa_base_url,
    )

    ai_text_coa = AIClient(
        api_key=settings.coa_api_keys[0] if settings.coa_api_keys else "",
        base_url=settings.coa_base_url,
        model=settings.coa_text_model,
        timeout=settings.ai_timeout,
        max_retries=1,
        use_env_extra=False,
    )
    app = BotApp(
        settings,
        ai,
        memory,
        keys,
        ai_coa=ai_coa,
        coa_keys=coa_keys,
        ai_text=ai_text_coa,
    )
    log.info("Системный промпт при старте: %s символов (%s)", len(app._system_prompt()), app._prompt_source())
    app.bind(bot)

    try:
        await memory.open()

        # На PaaS сеть до Telegram может подниматься с задержкой — несколько
        # попыток вместо мгновенного падения контейнера.
        me = None
        attempt = 0
        while me is None:
            try:
                me = await bot.get_me()
            except TelegramUnauthorizedError:
                raise SystemExit(
                    "Telegram отклонил BOT_TOKEN. Проверьте токен из @BotFather."
                ) from None
            except (TelegramNetworkError, ProxyConnectionError) as exc:
                attempt += 1
                if attempt == 1 or attempt % 10 == 0:
                    log.warning(
                        "Нет связи с Telegram (%s). %s",
                        exc, TELEGRAM_NETWORK_HINT.strip(),
                    )
                # Контейнер живёт и ждёт: сеть до Telegram может появиться позже
                # (IPv6, прокси платформы). Падение контейнера только мешает.
                # Прокси/сеть платформы могут включить позже: перепроверяем
                # маршрут и переключаем сессию без перезапуска контейнера.
                if attempt % 6 == 0:
                    found = await log_telegram_network(settings)
                    if found and found != route_proxy:
                        route_proxy = found
                        session.proxy = found
                        log.warning(
                            "Маршрут до Telegram изменился: работаю через прокси %s",
                            proxy_display(found),
                        )
                delay = min(3 * attempt, 60)
                log.warning(
                    "Повтор подключения через %s c (попытка %s)", delay, attempt + 1
                )
                await asyncio.sleep(delay)

        app.configure(me.id, me.username or "")
        log.info("Подключён как @%s (id %s)", me.username, me.id)
        await set_commands(bot)

        dp = Dispatcher()
        dp.include_router(app.router)

        heartbeat = asyncio.create_task(heartbeat_loop(settings.heartbeat_path, stop))
        try:
            if settings.mode == "webhook":
                await run_webhook(settings, dp, bot)
            else:
                # Сбрасываем апдейты, накопившиеся пока бот лежал: иначе он ответит
                # на старые сообщения. Так работает во всех версиях aiogram 3.x.
                with contextlib.suppress(TelegramAPIError):
                    await bot.delete_webhook(drop_pending_updates=True)
                await dp.start_polling(
                    bot,
                    allowed_updates=dp.resolve_used_update_types(),
                )
        finally:
            stop.set()
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            await app.aclose()
            await ai.close()
            await memory.close()
            log.info("Бот остановлен")
    finally:
        stop.set()
        if health_task is not None:
            health_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await health_task
        with contextlib.suppress(Exception):
            await ai.close()
        with contextlib.suppress(Exception):
            await memory.close()
        with contextlib.suppress(Exception):
            await bot.session.close()


def main() -> None:
    try:
        asyncio.run(run())
    except SystemExit:
        raise
    except KeyboardInterrupt:
        log.info("Остановлено пользователем")
    except Exception:
        log.exception("Фатальная ошибка")
        sys.exit(1)


if __name__ == "__main__":
    main()