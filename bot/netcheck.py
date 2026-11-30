"""Диагностика сети до Telegram: помогает на PaaS (RelaxDev) понять причину таймаутов."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import ssl
import time
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from .config import Settings

log = logging.getLogger(__name__)

# /proc/net/if_inet6 есть только в Linux-контейнере — на других ОС проверка просто пустая.
IF_INET6 = Path("/proc/net/if_inet6")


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


def _parse_if_inet6(text: str) -> list[str]:
    """Глобальные IPv6-адреса из /proc/net/if_inet6 (scope 00; 20 — link-local, 10 — loopback)."""
    addresses: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[3] != "00" or len(parts[0]) != 32:
            continue
        try:
            address = socket.inet_ntop(socket.AF_INET6, bytes.fromhex(parts[0]))
        except (OSError, ValueError):
            continue
        addresses.append(address)
    return addresses


def container_global_ipv6() -> list[str]:
    """IPv6-адреса, выданные контейнеру: пусто = сеть с IPv6 (TG_OPTION) не подключена."""
    try:
        return _parse_if_inet6(IF_INET6.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return []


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


def _warn_no_route(tg_option: str, container_ipv6: list[str], ai_ok: bool | None) -> None:
    """Объясняет в логе, чего именно не хватает: IPv6, сети или прокси."""
    if tg_option.strip() == "1" and not container_ipv6:
        log.warning(
            "TG_OPTION=1 задан, но контейнеру не выдан глобальный IPv6 — сеть "
            "платформы к нему не подключена. «Перезапуск» сеть не меняет: нажмите "
            "«Пересобрать»/«Задеплоить», чтобы контейнер создался заново. Если IPv6 "
            "так и нет — включите прокси платформы: «Переменные» → «Webhook / Proxy» "
            "→ «Получить адрес прокси»."
        )
    elif tg_option.strip() != "1":
        log.warning(
            "Прямого выхода в Telegram нет: api.telegram.org с серверов RelaxDev "
            "доступен только по IPv6. Добавьте переменную TG_OPTION=1 и пересоберите проект."
        )
    else:
        log.warning(
            "IPv6 контейнеру выдан, но api.telegram.org по нему молчит — сеть "
            "фильтруется на стороне платформы, вопрос к поддержке RelaxDev."
        )
    if ai_ok is False:
        log.warning(
            "Хост модели тоже недоступен: похоже, у контейнера нет исходящей сети "
            "вообще — это настройка платформы, а не код бота."
        )


async def log_telegram_network(settings: Settings) -> str:
    """Логирует состояние сети и возвращает прокси, который реально доступен."""
    tg_option = os.getenv("TG_OPTION", "")
    candidates = settings.proxy_candidates
    container_ipv6 = container_global_ipv6()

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
        "Сеть Telegram: IPv4-адресов=%s, IPv6-адресов=%s, IPv6 у контейнера=%s, TG_OPTION=%s",
        len(ipv4),
        len(ipv6),
        (str(len(container_ipv6)) + " глоб.") if container_ipv6 else "нет",
        tg_option or "не задан",
    )
    if candidates:
        log.info(
            "Прокси в окружении: "
            + ", ".join(f"{name}={proxy_display(value)}" for name, value in candidates)
        )
    else:
        log.info("Прокси в окружении: нет (TELEGRAM_PROXY/HTTP(S)_PROXY не заданы)")

    direct_ok = False
    probes = []
    if ipv6:
        probes.append(("IPv6", _probe(ipv6[0], socket.AF_INET6)))
    if ipv4:
        probes.append(("IPv4", _probe(ipv4[0], socket.AF_INET)))
    if probes:
        results = await asyncio.gather(*(probe for _name, probe in probes))
        log.info(
            "TCP-проба api.telegram.org: "
            + "; ".join(
                f"{name}: {result}" for (name, _), result in zip(probes, results, strict=False)
            )
        )
        direct_ok = any(result.startswith("ok") for result in results)

    # Проверяем, есть ли вообще внешняя сеть: пробуем хост API модели.
    ai_ok: bool | None = None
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

    # Проверяем доступность хостов RelaxWeb relay / proxy с площадки
    for host, port in [("hook.relaxweb.ru", 443), ("proxy.relaxdev.ru", 443), ("tgproxy.relaxdev.ru", 443)]:
        _ok, _detail = await probe_tcp(host, port)
        log.info("Проба %s:%s: %s", host, port, _detail)

    # Пробуем HTTP-запрос к tgproxy.relaxdev.ru:443
    try:
        import httpx
        for test_url in [
            "https://tgproxy.relaxdev.ru",
            "https://proxy.relaxdev.ru",
            f"https://tgproxy.relaxdev.ru/bot{settings.bot_token}/getMe",
            f"https://proxy.relaxdev.ru/bot{settings.bot_token}/getMe",
        ]:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(test_url)
                clean_url = test_url.replace(settings.bot_token, "BOT_TOKEN") if settings.bot_token else test_url
                log.info("GET %s -> %s %s", clean_url, resp.status_code, resp.text[:60])
    except Exception as exc:
        log.info("Ошибка HTTP-пробы прокси: %s", exc)

    chosen = ""
    if candidates:
        results = await asyncio.gather(*(probe_proxy(value) for _name, value in candidates))
        reachable: list[tuple[str, str]] = []
        for (name, value), (ok, detail) in zip(candidates, results, strict=False):
            log.info("Прокси %s (%s): %s", proxy_display(value), name, detail)
            if ok:
                reachable.append((name, value))
        if reachable:
            name, chosen = reachable[0]
            log.info("Telegram пойдёт через прокси %s (%s)", proxy_display(chosen), name)
        else:
            log.warning(
                "Ни один прокси из окружения не доступен из контейнера: %s",
                ", ".join(proxy_display(value) for _name, value in candidates),
            )

    if not chosen and not direct_ok and settings.mode == "polling":
        _warn_no_route(tg_option, container_ipv6, ai_ok)
    return chosen
