"""Диагностика сети: маскирование прокси, проверка доступности, выбор живого прокси."""

from __future__ import annotations

import asyncio
import socket

from bot import netcheck
from bot.config import Settings
from bot.netcheck import probe_proxy, proxy_display

TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_proxy_display_hides_credentials() -> None:
    assert proxy_display("http://user:secret@45.15.253.109:3128") == "45.15.253.109:3128"
    assert proxy_display("socks5://proxy.example:1080") == "proxy.example:1080"
    assert proxy_display("127.0.0.1:3128") == "127.0.0.1:3128"
    assert proxy_display("") == "нет"


def test_probe_proxy_reports_unreachable() -> None:
    port = _closed_port()

    async def scenario() -> tuple[bool, str]:
        return await probe_proxy("http://127.0.0.1:" + str(port), timeout=1.0)

    reachable, detail = asyncio.run(scenario())
    assert reachable is False
    assert "ошибка" in detail


def test_probe_proxy_rejects_bad_address() -> None:
    async def scenario() -> tuple[bool, str]:
        return await probe_proxy("not a url", timeout=1.0)

    reachable, _detail = asyncio.run(scenario())
    assert reachable is False


def test_parse_if_inet6_keeps_only_global_addresses() -> None:
    text = (
        "20010db8000000000000000000000001 02 40 00 80 eth0\n"
        "fe800000000000000000000000000001 02 40 20 80 eth0\n"
        "00000000000000000000000000000001 01 80 10 80 lo\n"
    )
    assert netcheck._parse_if_inet6(text) == ["2001:db8::1"]


def test_dead_relaxdev_proxy_does_not_mask_platform_proxy(monkeypatch) -> None:
    """Мёртвый RELAXDEV_PROXY_URL не должен отменять рабочий прокси платформы."""
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("RELAXDEV_PROXY_URL", "http://dead-proxy:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://platform-proxy:8080")
    monkeypatch.delenv("TELEGRAM_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)

    settings = Settings.load()
    assert settings.telegram_proxy == "http://dead-proxy:3128"

    def fake_getaddrinfo(*_args, **_kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("149.154.166.110", 443)),
            (
                socket.AF_INET6,
                socket.SOCK_STREAM,
                6,
                "",
                ("2001:67c:4e8:f004::9", 443, 0, 0),
            ),
        ]

    async def fake_probe(_host, _family, timeout=5.0):
        return "ok (0.1 c)"

    async def fake_probe_tcp(_host, _port, timeout=4.0):
        return True, "ok (0.1 c)"

    async def fake_find_proxy_port(proxy, timeout=3.0):
        if "dead" in proxy:
            return False, "не отвечает ни один порт", 0
        return True, "ok на порту 8080", 8080

    async def fake_probe_connect(host, port, target="api.telegram.org:443", timeout=8.0):
        if "platform" in host:
            return True, "HTTP/1.1 200 Connection established"
        return False, "HTTP/1.1 404 Not Found"

    monkeypatch.setattr(netcheck.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(netcheck, "_probe", fake_probe)
    monkeypatch.setattr(netcheck, "probe_tcp", fake_probe_tcp)
    monkeypatch.setattr(netcheck, "find_proxy_port", fake_find_proxy_port)
    monkeypatch.setattr(netcheck, "probe_connect", fake_probe_connect)
    monkeypatch.setattr(netcheck, "container_global_ipv6", lambda: ["2001:db8::1"])

    chosen = asyncio.run(netcheck.log_telegram_network(settings))
    assert chosen == "http://platform-proxy:8080"


def test_no_reachable_proxy_returns_empty(monkeypatch) -> None:
    """Если все прокси мертвы, бот идёт напрямую (proxy=None), а не падает."""
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("RELAXDEV_PROXY_URL", "http://dead-proxy:3128")
    monkeypatch.delenv("TELEGRAM_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)

    settings = Settings.load()

    def fake_getaddrinfo(*_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("149.154.166.110", 443))]

    async def fake_probe(_host, _family, timeout=5.0):
        return "ошибка TimeoutError"

    async def fake_probe_tcp(_host, _port, timeout=4.0):
        return False, "ошибка TimeoutError"

    async def fake_find_proxy_port(_proxy, timeout=3.0):
        return False, "не отвечает ни один порт", 0

    async def fake_probe_connect(host, port, target="api.telegram.org:443", timeout=8.0):
        return False, "нет TCP: OSError"

    monkeypatch.setattr(netcheck.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(netcheck, "_probe", fake_probe)
    monkeypatch.setattr(netcheck, "probe_tcp", fake_probe_tcp)
    monkeypatch.setattr(netcheck, "find_proxy_port", fake_find_proxy_port)
    monkeypatch.setattr(netcheck, "probe_connect", fake_probe_connect)
    monkeypatch.setenv("TG_OPTION", "1")
    monkeypatch.setattr(netcheck, "container_global_ipv6", lambda: [])

    assert asyncio.run(netcheck.log_telegram_network(settings)) == ""
