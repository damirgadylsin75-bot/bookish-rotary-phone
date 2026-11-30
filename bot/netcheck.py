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
        # Текст исключения нужен целиком: ECONNREFUSED, EHOSTUNREACH и таймаут
        # означают разные причины и лечатся по-разному.
        return False, f"ошибка {type(exc).__name__}: {exc}"
    elapsed = time.monotonic() - started
    writer.close()
    with suppress(Exception):
        await writer.wait_closed()
    return True, f"ok ({elapsed:.1f} c)"


# Порты, на которых платформа может держать прокси: если в адресе порт не
# отвечает, соседние проверяем сами, чтобы не гадать.
PROXY_PORTS = (3128, 8080, 8888, 443, 1080, 8118, 3129)


def proxy_parts(proxy: str) -> tuple[str, int, str]:
    """host, port и схема из адреса прокси; пустые значения при ошибке."""
    raw = proxy if "://" in proxy else "http://" + proxy
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "", 0, ""
    return parts.hostname or "", parts.port or 0, parts.scheme or "http"


async def find_proxy_port(proxy: str, timeout: float = 3.0) -> tuple[bool, str, int]:
    """Ищет живой порт прокси: сначала из адреса, затем типовые."""
    host, port, _scheme = proxy_parts(proxy)
    if not host:
        return False, "неверный адрес", 0
    ports = ([port] if port else []) + [p for p in PROXY_PORTS if p != port]
    seen: list[str] = []
    for candidate_port in ports:
        ok, detail = await probe_tcp(host, candidate_port, timeout=timeout)
        seen.append(f"{candidate_port}: {detail}")
        if ok:
            note = "" if candidate_port == port else " (порт из адреса не отвечает)"
            return True, f"ok на порту {candidate_port}{note}", candidate_port
    return False, "не отвечает ни один порт — " + "; ".join(seen[:3]), 0


async def probe_proxy(proxy: str, timeout: float = 3.0) -> tuple[bool, str]:
    """Проверяет, доступен ли TCP-порт прокси из контейнера."""
    ok, detail, _port = await find_proxy_port(proxy, timeout=timeout)
    return ok, detail


async def probe_connect(
    host: str, port: int, target: str = "api.telegram.org:443", timeout: float = 8.0
) -> tuple[bool, str]:
    """Проверяет, туннелирует ли HTTP-прокси HTTPS до Telegram (CONNECT)."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
    except (TimeoutError, OSError) as exc:
        return False, f"нет TCP: {type(exc).__name__}"
    try:
        writer.write(
            (
                f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
                "Proxy-Connection: keep-alive\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
    except (TimeoutError, OSError) as exc:
        return False, f"нет ответа: {type(exc).__name__}"
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()
    status = line.decode("latin-1", "replace").strip()
    return " 200 " in f" {status} ", status[:90] or "пустой ответ"


async def egress_ip(timeout: float = 6.0) -> str:
    """Внешний IP контейнера: его просят в поддержке, когда прокси не пускает."""
    def _fetch() -> str:
        from urllib.request import urlopen

        with urlopen("https://api.ipify.org", timeout=timeout) as resp:
            return resp.read(64).decode("ascii", "replace").strip()

    try:
        return await asyncio.wait_for(asyncio.to_thread(_fetch), timeout=timeout + 2)
    except (TimeoutError, OSError, ValueError):
        return ""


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



    chosen = ""
    if candidates:
        results = await asyncio.gather(*(find_proxy_port(value) for _name, value in candidates))
        alive: list[tuple[str, str, int]] = []
        for (name, value), (ok, detail, port) in zip(candidates, results, strict=False):
            log.info("Прокси %s (%s): %s", proxy_display(value), name, detail)
            if ok:
                alive.append((name, value, port))
        for name, value, port in alive:
            host, _port, scheme = proxy_parts(value)
            tunnel_ok, status = await probe_connect(host, port)
            log.info(
                "Прокси %s: CONNECT api.telegram.org:443 -> %s",
                proxy_display(value), status,
            )
            if tunnel_ok:
                chosen = f"{scheme}://{host}:{port}"
                log.info("Telegram пойдёт через прокси %s (%s)", proxy_display(chosen), name)
                break
        if not alive:
            log.warning(
                "Ни один прокси из окружения не доступен из контейнера: %s",
                ", ".join(proxy_display(value) for _name, value in candidates),
            )
        elif not chosen:
            log.warning(
                "Прокси отвечает, но api.telegram.org через него не открывается: "
                "похоже, он принимает только адреса платформы."
            )

    if not chosen and not direct_ok and settings.mode == "polling":
        ip = await egress_ip()
        if ip:
            log.warning(
                "Внешний IP контейнера: %s — приложите его к заявке в поддержку, "
                "если прокси платформы не пускает.", ip,
            )
        _warn_no_route(tg_option, container_ipv6, ai_ok)
    return chosen