"""Тесты клиента модели на локальном HTTP-сервере (без внешней сети)."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from bot.deepseek import AIClient, AIError


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        server = self.server
        body: bytes = server.body  # type: ignore[attr-defined]
        status: int = server.status  # type: ignore[attr-defined]
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        return


def _start_server(status: int, payload: dict[str, Any]) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.status = status  # type: ignore[attr-defined]
    server.body = json.dumps(payload).encode("utf-8")  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, "http://127.0.0.1:" + str(server.server_address[1]) + "/v1"


def test_chat_returns_content() -> None:
    server, base_url = _start_server(200, {"choices": [{"message": {"content": "  Привет  "}}]})

    async def scenario() -> str:
        client = AIClient(api_key="k", base_url=base_url, model="deepseek-chat")
        try:
            return await client.chat([{"role": "user", "content": "привет"}])
        finally:
            await client.close()

    try:
        assert asyncio.run(scenario()) == "Привет"
        assert base_url.endswith("/v1")
    finally:
        server.shutdown()


def test_chat_reports_api_error() -> None:
    server, base_url = _start_server(401, {"error": {"message": "Invalid API key"}})

    async def scenario() -> str:
        client = AIClient(api_key="bad", base_url=base_url, model="m", max_retries=0)
        try:
            with pytest.raises(AIError) as caught:
                await client.chat([{"role": "user", "content": "hi"}])
            return str(caught.value)
        finally:
            await client.close()

    try:
        message = asyncio.run(scenario())
        assert "HTTP 401" in message
        assert "Invalid API key" in message
    finally:
        server.shutdown()


class _VersionedHandler(BaseHTTPRequestHandler):
    """Отвечает 200 только на путь с /v1, остальное — 404."""

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        if self.path.endswith("/v1/chat/completions"):
            status = 200
            payload: dict[str, Any] = {"choices": [{"message": {"content": "ok"}}]}
        else:
            status = 404
            payload = {"error": {"message": "Not Found"}}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        return


def test_chat_falls_back_to_v1_path() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _VersionedHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = "http://127.0.0.1:" + str(server.server_address[1]) + "/api"

    async def scenario() -> str:
        client = AIClient(api_key="k", base_url=base_url, model="m")
        try:
            return await client.chat([{"role": "user", "content": "hi"}])
        finally:
            await client.close()

    try:
        assert asyncio.run(scenario()) == "ok"
    finally:
        server.shutdown()


def test_404_error_mentions_base_url() -> None:
    server, base_url = _start_server(404, {"error": {"message": "Not Found"}})

    async def scenario() -> str:
        client = AIClient(api_key="k", base_url=base_url, model="m", max_retries=0)
        try:
            with pytest.raises(AIError) as caught:
                await client.chat([{"role": "user", "content": "hi"}])
            return str(caught.value)
        finally:
            await client.close()

    try:
        assert "LLM_BASE_URL" in asyncio.run(scenario())
    finally:
        server.shutdown()


def test_chat_rejects_empty_answer() -> None:
    server, base_url = _start_server(200, {"choices": [{"message": {"content": ""}}]})

    async def scenario() -> None:
        client = AIClient(api_key="k", base_url=base_url, model="m", max_retries=0)
        try:
            with pytest.raises(AIError):
                await client.chat([{"role": "user", "content": "hi"}])
        finally:
            await client.close()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
