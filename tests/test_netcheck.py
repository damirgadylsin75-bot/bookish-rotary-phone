"""Диагностика сети: маскирование прокси и проверка доступности."""

from __future__ import annotations

import asyncio
import socket

from bot.netcheck import probe_proxy, proxy_display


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
