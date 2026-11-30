"""HTTP-сервер здоровья: отвечает на /healthz и не мешает боту."""

from __future__ import annotations

import asyncio
import socket
from dataclasses import replace

import httpx

from bot.config import Settings
from bot.webserver import run_health_server


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_health_server_responds() -> None:
    port = _free_port()
    settings = replace(
        Settings.load(),
        host="127.0.0.1",
        port=port,
        web_port=port,
        web_server="on",
    )

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(run_health_server(settings, stop))
        try:
            async with httpx.AsyncClient() as client:
                response = None
                for _ in range(100):
                    try:
                        response = await client.get(f"http://127.0.0.1:{port}/healthz")
                        break
                    except httpx.TransportError:
                        await asyncio.sleep(0.02)
                assert response is not None, "health-сервер не поднялся"
            assert response.status_code == 200
            payload = response.json()
            assert payload["status"] == "ok"
            assert payload["version"]
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())


def test_health_server_disabled_returns_immediately() -> None:
    settings = replace(Settings.load(), web_server="off", web_port=8080)

    async def scenario() -> None:
        stop = asyncio.Event()
        await asyncio.wait_for(run_health_server(settings, stop), timeout=2)

    asyncio.run(scenario())


def test_health_server_survives_busy_port() -> None:
    """Если порт занят, health-сервер логирует ошибку, но не роняет бота."""
    port = _free_port()
    settings = replace(Settings.load(), host="127.0.0.1", web_port=port, web_server="on")

    async def scenario() -> None:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", port))
        blocker.listen(1)
        try:
            stop = asyncio.Event()
            await asyncio.wait_for(run_health_server(settings, stop), timeout=5)
        finally:
            blocker.close()

    asyncio.run(scenario())
