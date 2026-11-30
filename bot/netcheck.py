"""Диагностика сети до Telegram: помогает на PaaS (RelaxDev) понять причину таймаутов."""

from __future__ import annotations

import asyncio
import logging
import os
import socket

from .config import Settings

log = logging.getLogger(__name__)


async def log_telegram_network(settings: Settings) -> None:
    """Пишет в лог, какие адреса и прокси видит контейнер. Ничего не ломает."""
    has_proxy = bool(settings.telegram_proxy)
    has_env_proxy = bool(os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY"))

    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(
                socket.getaddrinfo, "api.telegram.org", 443, 0, socket.SOCK_STREAM
            ),
            timeout=5.0,
        )
    except (OSError, asyncio.TimeoutError) as exc:
        log.warning("DNS api.telegram.org не ответил: %s", exc)
        return

    ipv4 = sum(1 for info in infos if info[0] == socket.AF_INET)
    ipv6 = sum(1 for info in infos if info[0] == socket.AF_INET6)
    log.info(
        "Сеть Telegram: IPv4-адресов=%s, IPv6-адресов=%s, прокси для Telegram=%s, HTTP_PROXY=%s",
        ipv4,
        ipv6,
        "да" if has_proxy else "нет",
        "да" if has_env_proxy else "нет",
    )
    if ipv6 == 0 and settings.mode == "polling":
        log.warning(
            "Для api.telegram.org не видно IPv6 — на RelaxDev включите TG_OPTION=1 "
            "и именно ПЕРЕСОБЕРИТЕ проект (сеть подключается при создании контейнера), "
            "либо включите исходящий прокси (RELAXDEV_PROXY_URL)."
        )
