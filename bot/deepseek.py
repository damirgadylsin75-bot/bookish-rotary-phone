"""Асинхронный клиент к OpenAI-совместимому API (DeepSeek и аналоги)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx

log = logging.getLogger(__name__)

_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
# Потолок, до которого поднимаем max_tokens, если модель вернула пустой ответ.
_MAX_TOKENS_CEILING = 8000
# Сколько ждём очередной кусок стрима: дольше — считаем поток мёртвым.
_STREAM_IDLE = 45.0
_VERSION_SUFFIX_RE = re.compile(r"/v\d+[A-Za-z0-9.-]*$")
_404_HINT = (
    " Проверьте LLM_BASE_URL/DEEPSEEK_BASE_URL: нужен OpenAI-совместимый адрес "
    "(обычно вида https://.../v1)."
)


def _load_extra_params() -> dict[str, Any]:
    """AI_EXTRA_PARAMS — JSON-объект с полями, которые надо добавить в запрос."""
    raw = os.getenv("AI_EXTRA_PARAMS", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        log.warning("AI_EXTRA_PARAMS — не JSON, игнорирую: %s", raw[:80])
        return {}
    if not isinstance(parsed, dict):
        log.warning("AI_EXTRA_PARAMS должен быть JSON-объектом, игнорирую")
        return {}
    log.info("Дополнительные поля запроса к модели: %s", sorted(parsed))
    return parsed


def _delta_text(data: dict[str, Any]) -> str:
    """Текст из SSE-чанка (choices[0].delta.content)."""
    choices = data.get("choices") or []
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    delta = first.get("delta") or {}
    content = delta.get("content") if isinstance(delta, dict) else None
    if isinstance(content, list):
        return "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return str(content or "")


def _error_from_body(status: int, body: bytes) -> str:
    """Понятный текст ошибки из тела неуспешного потокового ответа."""
    text = body.decode("utf-8", "replace").strip()
    detail = ""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or "")
        elif isinstance(error, str):
            detail = error
        else:
            detail = str(data.get("message") or "")
    detail = (detail or text)[:300].replace("\n", " ")
    return "HTTP " + str(status) + (": " + detail if detail else "")


class AIError(RuntimeError):
    """Ошибка обращения к модели (сеть, авторизация, лимиты, пустой ответ)."""


class AIAuthError(AIError):
    """Ключ отклонён провайдером: его надо вывести из пула и взять другой."""


class AIClient:
    """Тонкая обёртка над /chat/completions с повторами и общим пулом соединений."""

    def __init__(
        self,
        *,
        api_key: str = "",
        base_url: str = "",
        model: str,
        timeout: float = 90.0,
        max_retries: int = 2,
        use_env_extra: bool = True,
    ) -> None:
        self._model = model
        self._max_retries = max_retries
        self._timeout = timeout
        # Ключ по умолчанию; на каждый запрос можно передать свой (ротатор).
        self._api_key = api_key
        # У второго провайдера (coarena) свои параметры: env не подмешиваем.
        self._extra = _load_extra_params() if use_env_extra else {}

        base = base_url.rstrip("/")
        # Частая ошибка настройки: в базовый адрес вставляют полный эндпоинт.
        for _tail in ("/chat/completions", "/completions", "/models"):
            if base.endswith(_tail):
                base = base[: -len(_tail)]
                break
        # Большинство роутеров ждут .../v1/chat/completions. Пробуем оба варианта:
        # и как есть, и с добавленным /v1, — чтобы не гадать по настройкам.
        candidates = [base + "/chat/completions"]
        if not _VERSION_SUFFIX_RE.search(base):
            candidates.append(base + "/v1/chat/completions")
        self._urls = list(dict.fromkeys(candidates))

        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=15.0, read=timeout),
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=10),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "pops-bot/1.0",
            },
            follow_redirects=True,
        )

    @property
    def model(self) -> str:
        """Имя модели — для логов и сообщений об ошибках."""
        return self._model

    async def close(self) -> None:
        await self._client.aclose()

    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 1200,
        api_key: str | None = None,
        deep: bool = False,
        extra: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> str:
        """Возвращает текст ответа модели. Бросает AIError при неудаче."""
        payload: dict[str, Any] = {
            "model": model or self._model,
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }
        # 0 или меньше — не ограничиваем длину ответа: пусть решает провайдер.
        if max_tokens and max_tokens > 0:
            payload["max_tokens"] = max_tokens
        # Дополнительные поля запроса (например отключение «думания») — из env.
        payload.update(self._extra)
        if deep:
            # «Глубокий» режим на один запрос: возвращаем модели рассуждения.
            payload.pop("thinking", None)
            payload["reasoning_effort"] = "low"
        if extra:
            payload.update(extra)
        # Ключ приходит из пула: на каждый запрос свой, чтобы один ключ
        # не обслуживал двух пользователей одновременно.
        request_key = api_key or self._api_key
        headers = (
            {"Authorization": "Bearer " + request_key} if request_key else {}
        )

        last_error = "неизвестная ошибка"
        attempt = 0
        url_index = 0

        while attempt <= self._max_retries:
            url = self._urls[url_index]
            try:
                response = await self._client.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=httpx.Timeout(
                        timeout or self._timeout, connect=15.0, read=timeout or self._timeout
                    ),
                )
            except httpx.TimeoutException:
                # Повтор только удвоит ожидание: сообщаем сразу и понятно.
                raise AIError(
                    "модель не ответила за "
                    + str(int(timeout or self._timeout))
                    + " с. Попробуй ещё раз или сформулируй короче"
                ) from None
            except httpx.TransportError as exc:
                last_error = "сетевая ошибка: " + exc.__class__.__name__
            else:
                if response.status_code == 404 and url_index + 1 < len(self._urls):
                    # Адрес без /v1 не подошёл — пробуем второй вариант.
                    url_index += 1
                    continue
                if response.status_code in (401, 403):
                    raise AIAuthError(
                        "ключ отклонён: " + self._format_error(response)
                    )
                if response.status_code >= 400:
                    last_error = self._format_error(response) + " (" + url + ")"
                    if (
                        response.status_code in _RETRY_STATUSES
                        and attempt < self._max_retries
                    ):
                        await self._sleep(attempt, response.headers.get("Retry-After"))
                        attempt += 1
                        continue
                    raise AIError(self._with_hint(last_error))
                try:
                    data = response.json()
                except ValueError:
                    raise AIError("провайдер вернул не-JSON ответ") from None
                content = self._extract_content(data)
                if content:
                    self._urls = [url]  # закрепляем рабочий адрес
                    return content
                # Думающая модель может потратить весь лимит на размышления и
                # вернуть пустой content: тогда поднимаем max_tokens и пробуем
                # ещё раз, вместо того чтобы показывать пользователю ошибку.
                finish = self._finish_reason(data)
                budget = int(payload.get("max_tokens") or 0)
                if finish == "length" and 0 < budget < _MAX_TOKENS_CEILING:
                    budget = min(budget * 2, _MAX_TOKENS_CEILING)
                    payload["max_tokens"] = budget
                    log.info(
                        "Пустой ответ: израсходован лимит (%s). Пробую max_tokens=%s",
                        finish,
                        budget,
                    )
                    continue
                last_error = "модель вернула пустой ответ"
                if finish:
                    last_error += " (finish_reason=" + str(finish) + ")"

            attempt += 1
            if attempt <= self._max_retries:
                await self._sleep(attempt - 1)

        raise AIError(self._with_hint(last_error))

    async def stream(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 0,
        api_key: str | None = None,
        deep: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """Отдаёт куски ответа по мере генерации (SSE).

        Нужен для «живого» ответа: пользователь видит текст через секунду,
        а не ждёт целиком. При любой ошибке бросает AIError — вызывающий
        код может откатиться к обычному запросу.
        """
        payload: dict[str, Any] = {
            "model": model or self._model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        if max_tokens and max_tokens > 0:
            payload["max_tokens"] = max_tokens
        payload.update(self._extra)
        if deep:
            payload.pop("thinking", None)
            payload["reasoning_effort"] = "low"
        if extra:
            payload.update(extra)
        request_key = api_key or self._api_key
        headers = (
            {"Authorization": "Bearer " + request_key} if request_key else {}
        )
        url = self._urls[0]
        try:
            async with self._client.stream(
                "POST",
                url,
                json=payload,
                headers=headers,
                timeout=httpx.Timeout(self._timeout, connect=15.0, read=_STREAM_IDLE),
            ) as response:
                if response.status_code in (401, 403):
                    body = await response.aread()
                    raise AIAuthError(
                        "ключ отклонён: "
                        + _error_from_body(response.status_code, body)
                    )
                if response.status_code >= 400:
                    body = await response.aread()
                    raise AIError(_error_from_body(response.status_code, body))
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    chunk = line[5:].strip()
                    if not chunk:
                        continue
                    if chunk == "[DONE]":
                        break
                    try:
                        data = json.loads(chunk)
                    except ValueError:
                        continue
                    piece = _delta_text(data)
                    if piece:
                        yield piece
        except httpx.HTTPError as exc:
            raise AIError("сеть: " + exc.__class__.__name__) from None

    # --- вспомогательное --------------------------------------------------
    @staticmethod
    def _with_hint(message: str) -> str:
        return message + _404_HINT if "HTTP 404" in message else message

    @staticmethod
    async def _sleep(attempt: int, retry_after: str | None = None) -> None:
        # 429 у tokenrouter — это перегрузка («cache-only admission»), нужна
        # пауза в несколько секунд, а не мгновенный повтор.
        delay = min(20.0, 2.5 * (2**attempt)) + random.uniform(0.0, 0.5)
        if retry_after:
            try:
                delay = max(delay, min(float(retry_after), 10.0))
            except ValueError:
                pass
        await asyncio.sleep(delay)

    @staticmethod
    def _finish_reason(data: dict[str, Any]) -> str:
        """finish_reason первого варианта ответа: length — упёрлись в лимит."""
        choices = data.get("choices") or []
        if not isinstance(choices, list) or not choices:
            return ""
        first = choices[0] if isinstance(choices[0], dict) else {}
        return str(first.get("finish_reason") or "")

    @staticmethod
    def _extract_content(data: dict[str, Any]) -> str:
        choices = data.get("choices") or []
        if not isinstance(choices, list) or not choices:
            return ""
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):  # некоторые провайдеры отдают части
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        return (content or "").strip()

    @staticmethod
    def _format_error(response: httpx.Response) -> str:
        detail = ""
        try:
            body = response.json()
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict):
                detail = str(error.get("message") or "")
            elif isinstance(error, str):
                detail = error
            elif isinstance(body, dict):
                detail = str(body.get("message") or "")
        except ValueError:
            detail = response.text[:300]
        detail = detail.strip().replace("\n", " ")
        suffix = (": " + detail[:300]) if detail else ""
        return "HTTP " + str(response.status_code) + suffix
