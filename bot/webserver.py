"""HTTP-сервер здоровья: нужен PaaS-площадкам (RelaxDev и др.) и режиму WEB_PORT.

Бот работает на long polling и ему не нужен входящий HTTP, но платформы
публикуют домен и проверяют, что контейнер слушает порт. Этот сервер отдаёт
/healthz и не раскрывает ничего секретного.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress

from aiohttp import web

from . import __version__
from .config import Settings

log = logging.getLogger(__name__)
STARTED_AT = time.time()


def create_health_app(settings: Settings) -> web.Application:
    app = web.Application()

    async def index(_request: web.Request) -> web.Response:
        return web.Response(
            text="POPS bot is running. Health check: /healthz\n",
            content_type="text/plain",
        )

    async def health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "version": __version__,
                "mode": settings.mode,
                "uptime": int(time.time() - STARTED_AT),
            }
        )

    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/healthz", health)
    return app


async def run_health_server(settings: Settings, stop: asyncio.Event) -> None:
    """Поднимает HTTP-сервер на http_port; ошибка порта не роняет бота."""
    port = settings.http_port
    if not port:
        return

    runner = web.AppRunner(create_health_app(settings), access_log=None)
    try:
        await runner.setup()
        site = web.TCPSite(runner, settings.host, port)
        await site.start()
    except OSError as exc:
        log.warning(
            "HTTP health-сервер не поднялся на %s:%s (%s) — бот продолжит работу",
            settings.host, port, exc,
        )
        with suppress(Exception):
            await runner.cleanup()
        return

    log.info("HTTP health-сервер слушает %s:%s (проверка: /healthz)", settings.host, port)
    try:
        await stop.wait()
    finally:
        with suppress(Exception):
            await runner.cleanup()
