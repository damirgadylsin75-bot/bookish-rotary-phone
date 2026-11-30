"""Диагностика сети до Telegram: помогает на PaaS (RelaxDev) понять причину таймаутов."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import ssl
import time
from contextlib import suppress
from urllib.parse import urlsplit

from .config import Settings

log = logging.getLogger(__name__)


def proxy_display(proxy: str) -> str:
    """host:port прокси без логина/пароля — безопасно писать в лог."""
    if not proxy:
        return "нет"
    raw = proxy if "://" in proxy else "http://" + proxy
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "задан"
    if not parts.hostname:
        return "задан"
    return parts.hostname + (":" + str(parts.port) if parts.port else "")


async def probe_tcp(host: str, port: int, timeout: float = 4.0) -> tuple[bool, str]:
    """Проверяет TCP-доступность произвольного host:port из контейнера."""
    started = time.monotonic()
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
    except (TimeoutError, OSError) as exc:
        return False, "ошибка " + type(exc).__name__
    elapsed = time.monotonic() - started
    writer.close()
    with suppress(Exception):
        await writer.wait_closed()
    return True, f"ok ({elapsed:.1f} c)"


async def probe_proxy(proxy: str, timeout: float = 4.0) -> tuple[bool, str]:
    """Проверяет, доступен ли TCP-порт прокси из контейнера."""
    raw = proxy if "://" in proxy else "http://" + proxy
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False, "неверный адрес"
    if not parts.hostname or not parts.port:
        return False, "нет host:port в адресе"
    return await probe_tcp(parts.hostname, parts.port, timeout=timeout)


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


async def log_telegram_network(settings: Settings) -> str:
    """Логирует состояние сети и возвращает прокси, который реально доступен."""
    has_env_proxy = bool(os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY"))
    tg_option = os.getenv("TG_OPTION", "")
    chosen_proxy = settings.telegram_proxy

    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(
                socket.getaddrinfo, "api.telegram.org", 443, 0, socket.SOCK_STREAM
            ),
            timeout=5.0,
        )
    except (TimeoutError, OSError) as exc:
        log.warning("DNS api.telegram.org не ответил: %s", exc)
        infos = []

    ipv4 = sorted({info[4][0] for info in infos if info[0] == socket.AF_INET})
    ipv6 = sorted({info[4][0] for info in infos if info[0] == socket.AF_INET6})
    log.info(
        "Сеть Telegram: IPv4-адресов=%s, IPv6-адресов=%s, прокси=%s, "
        "HTTP_PROXY=%s, TG_OPTION=%s",
        len(ipv4),
        len(ipv6),
        proxy_display(settings.telegram_proxy),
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

    # Проверяем, есть ли вообще внешняя сеть: пробуем хост API модели.
    try:
        ai_parts = urlsplit(settings.ai_base_url)
    except ValueError:
        ai_parts = None
    if ai_parts and ai_parts.hostname:
        ai_port = ai_parts.port or (443 if ai_parts.scheme == "https" else 80)
        ai_ok, ai_detail = await probe_tcp(ai_parts.hostname, ai_port)
        log.info(
            "Внешняя сеть (API модели %s:%s): %s",
            ai_parts.hostname, ai_port, ai_detail,
        )
        if not ai_ok:
            log.warning(
                "Хост модели тоже недоступен — у контейнера, похоже, нет исходящей "
                "сети вообще (вопрос к платформе, не к коду)."
            )

    if settings.telegram_proxy:
        reachable, detail = await probe_proxy(settings.telegram_proxy)
        log.info("Прокси %s: %s", proxy_display(settings.telegram_proxy), detail)
        if not reachable:
            log.warning(
                "Прокси недоступен из контейнера — работаю без него. "
                "Похоже, у контейнера нет внешней сети: на RelaxDev включите "
                "TG_OPTION=1 (именно 1) и ПЕРЕСОБЕРИТЕ проект."
            )
            chosen_proxy = ""

    if not chosen_proxy and settings.mode == "polling":
        log.warning(
            "Прямой сети до Telegram может не быть. На RelaxDev включите TG_OPTION=1 "
            "и пересоберите проект либо включите исходящий прокси."
        )
    return chosen_proxy
