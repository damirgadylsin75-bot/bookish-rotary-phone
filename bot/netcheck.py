"""Диагностика сети до Telegram: помогает на PaaS (RelaxDev) понять причину таймаутов."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import ssl
import time
from contextlib import suppress

from .config import Settings

log = logging.getLogger(__name__)


async def _probe(host: str, family: int, timeout: float = 5.0) -> str:
    """Проверяет TCP+TLS до конкретного адреса Telegram."""
    context = ssl.create_default_context()
    started = time.monotonic()
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                host,
                443,
                family=family,
                ssl=context,
                server_hostname="api.telegram.org",
            ),
            timeout=timeout,
        )
    except (TimeoutError, OSError, ssl.SSLError) as exc:
        return "ошибка " + type(exc).__name__
    elapsed = time.monotonic() - started
    writer.close()
    with suppress(Exception):
        await writer.wait_closed()
    return f"ok ({elapsed:.1f} c)"


async def log_telegram_network(settings: Settings) -> None:
    """Пишет в лог, какие адреса и прокси видит контейнер. Ничего не ломает."""
    has_proxy = bool(settings.telegram_proxy)
    has_env_proxy = bool(os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY"))
    tg_option = os.getenv("TG_OPTION", "")

    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(
                socket.getaddrinfo, "api.telegram.org", 443, 0, socket.SOCK_STREAM
            ),
            timeout=5.0,
        )
    except (TimeoutError, OSError) as exc:
        log.warning("DNS api.telegram.org не ответил: %s", exc)
        return

    ipv4 = sorted({info[4][0] for info in infos if info[0] == socket.AF_INET})
    ipv6 = sorted({info[4][0] for info in infos if info[0] == socket.AF_INET6})
    log.info(
        "Сеть Telegram: IPv4-адресов=%s, IPv6-адресов=%s, прокси для Telegram=%s, "
        "HTTP_PROXY=%s, TG_OPTION=%s",
        len(ipv4),
        len(ipv6),
        "да" if has_proxy else "нет",
        "да" if has_env_proxy else "нет",
        tg_option or "не задан",
    )

    probes = []
    if ipv6:
        probes.append(_probe(ipv6[0], socket.AF_INET6))
    if ipv4:
        probes.append(_probe(ipv4[0], socket.AF_INET))
    if probes:
        results = await asyncio.gather(*probes)
        log.info("TCP-проба api.telegram.org: " + "; ".join(results))

    if not has_proxy and settings.mode == "polling":
        log.warning(
            "Если TCP-проба ниже с ошибкой — прямой сети до Telegram нет. "
            "Включите исходящий прокси в RelaxDev («Переменные» → «Webhook / Proxy» → "
            "«Получить адрес прокси») и пересоберите проект."
        )
