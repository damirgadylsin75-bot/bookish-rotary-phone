"""Пул API-ключей: один ключ обслуживает ровно один запрос за раз.

Задача: ключей несколько, а пользователей в Telegram больше. Поэтому ключ
выдаётся «в аренду» на один запрос, а остальные запросы ждут в очереди FIFO.
Так один и тот же ключ никогда не используется двумя людьми одновременно,
а свободный ключ достаётся тому, кто ждёт дольше всех.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


def next_utc_midnight(now: float | None = None) -> float:
    """Момент ближайшего 00:00 UTC — когда у coa-ключей сбрасывается лимит."""
    current = time.time() if now is None else now
    day = 86400.0
    return (math.floor(current / day) + 1) * day


class KeyPoolError(RuntimeError):
    """Пул не может выдать ключ (например, ни одного ключа не задано)."""


@dataclass(slots=True)
class Lease:
    """Аренда ключа на один запрос."""

    key: str
    issued_at: float
    waited: float = 0.0
    meta: dict[str, object] = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return time.monotonic() - self.issued_at


class KeyPool:
    """Ключи по одному на запрос; освободившийся уходит первому в очереди."""

    def __init__(
        self,
        keys: list[str] | tuple[str, ...],
        avg_seconds: float = 15.0,
    ) -> None:
        unique: list[str] = []
        for raw in keys:
            key = (raw or "").strip()
            if key and key not in unique:
                unique.append(key)
        self._keys = unique
        self._busy: dict[str, float] = {}
        self._waiters: deque[asyncio.Future[str]] = deque()
        self._avg = max(1.0, float(avg_seconds))
        self.requests = 0
        self.waited_total = 0.0
        self.max_queue = 0
        self.bad_keys: list[str] = []
        self.exhausted: dict[str, float] = {}
        self.reserved: list[str] = []

    # --- состояние --------------------------------------------------------
    @property
    def size(self) -> int:
        return len(self._keys)

    @property
    def busy(self) -> int:
        return len(self._busy)

    @property
    def free(self) -> int:
        return max(0, len(self._keys) - len(self._busy))

    @property
    def queued(self) -> int:
        """Сколько запросов реально ждут ключ прямо сейчас."""
        return sum(1 for fut in self._waiters if not fut.done())

    @property
    def avg_seconds(self) -> float:
        return self._avg

    def position(self) -> int:
        """Место следующего запроса в очереди (1 — сразу получит ключ)."""
        return self.queued + 1

    def eta_seconds(self, position: int = 1) -> float:
        """Примерное ожидание для позиции в очереди: волны по числу ключей."""
        if not self._keys:
            return 0.0
        waves = max(1, math.ceil(max(1, position) / len(self._keys)))
        return waves * self._avg

    def _free_key(self, avoid: str | None = None) -> str | None:
        for key in self._keys:
            if key not in self._busy and key != avoid:
                return key
        return None

    # --- аренда -----------------------------------------------------------
    async def acquire(self, avoid: str | None = None) -> Lease:
        """Берёт свободный ключ или ждёт, пока один освободится.

        avoid — ключ, который только что подвёл: по возможности берём другой.
        """
        self._revive()
        if not self._keys:
            raise KeyPoolError("не задано ни одного API-ключа")
        key = self._free_key(avoid)
        if key is None and avoid is not None:
            key = self._free_key()  # кроме проблемного ничего нет — берём его
        if key is not None and not self.queued:
            self._busy[key] = time.monotonic()
            self.requests += 1
            return Lease(key=key, issued_at=time.monotonic())

        started = time.monotonic()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._waiters.append(fut)
        self.max_queue = max(self.max_queue, self.queued)
        try:
            key = await fut
        except asyncio.CancelledError:
            self._forget(fut)
            raise
        waited = time.monotonic() - started
        self.waited_total += waited
        return Lease(key=key, issued_at=time.monotonic(), waited=waited)

    def _forget(self, fut: asyncio.Future[str]) -> None:
        try:
            self._waiters.remove(fut)
        except ValueError:
            pass

    def peek(self) -> str:
        """Первый ключ пула (для закрепления за аккаунтом)."""
        self._revive()
        if not self._keys:
            raise KeyPoolError("не задано ни одного API-ключа")
        return self._keys[0]

    def reserve(self, key: str) -> bool:
        """Выводит ключ из ротации: он закреплён за конкретным аккаунтом."""
        if key not in self._keys:
            return False
        self._keys.remove(key)
        self._busy.pop(key, None)
        self.reserved.append(key)
        log.info("Ключ %s… закреплён за аккаунтом и выведен из ротации", key[-4:])
        return True

    def mark_exhausted(self, key: str, reason: str = "", reset_at: float | None = None) -> bool:
        """Ключ упёрся в суточный лимит: вернём его в пул после 00:00 UTC."""
        if key not in self._keys:
            return False
        self._keys.remove(key)
        self._busy.pop(key, None)
        until = next_utc_midnight() if reset_at is None else reset_at
        self.exhausted[key] = until
        log.warning(
            "Ключ %s… до лимита (%s), вернётся после сброса в %s UTC",
            key[-4:],
            reason or "quota",
            time.strftime("%d.%m %H:%M", time.gmtime(until)),
        )
        return True

    def _revive(self) -> None:
        """Возвращает ключи, у которых прошёл суточный сброс."""
        if not self.exhausted:
            return
        now = time.time()
        for key, until in list(self.exhausted.items()):
            if now < until:
                continue
            self.exhausted.pop(key, None)
            if key not in self._keys:
                self._keys.append(key)
            log.info("Ключ %s… снова в работе после сброса лимита", key[-4:])

    def mark_failed(self, key: str, reason: str = "") -> None:
        """Мягкая отбраковка: лимит — до сброса, отзыв ключа — навсегда."""
        text = reason.lower()
        quota = ("quota" in text) or ("429" in text) or ("402" in text) or (
            "credit" in text
        ) or ("billing" in text) or ("limit" in text) or ("insufficient" in text)
        if quota:
            self.mark_exhausted(key, reason)
        else:
            self.mark_bad(key, reason)

    def mark_bad(self, key: str, reason: str = "") -> bool:
        """Убирает ключ из пула навсегда (провайдер его не принимает)."""
        if key not in self._keys:
            return False
        self._keys.remove(key)
        self._busy.pop(key, None)
        self.bad_keys.append(key)
        log.warning(
            "Ключ %s… выведен из пула%s. Осталось: %s",
            key[-4:],
            (": " + reason) if reason else "",
            len(self._keys),
        )
        return True

    def release(self, lease: Lease, duration: float | None = None) -> None:
        """Возвращает ключ в пул и передаёт его первому в очереди."""
        if lease.key not in self._busy:
            return
        spent = lease.duration if duration is None else duration
        del self._busy[lease.key]
        if spent > 0:
            # Экспоненциальное сглаживание: свежие запросы весят больше.
            self._avg = 0.7 * self._avg + 0.3 * spent
        while self._waiters:
            fut = self._waiters.popleft()
            if fut.done():
                continue
            self._busy[lease.key] = time.monotonic()
            self.requests += 1
            fut.set_result(lease.key)
            return

    def describe(self) -> str:
        """Короткая сводка для логов и /stats."""
        return (
            "ключей "
            + str(self.size)
            + (" (отбраковано " + str(len(self.bad_keys)) + ")" if self.bad_keys else "")
            + (" (на лимите " + str(len(self.exhausted)) + ")" if self.exhausted else "")
            + ": свободно "
            + str(self.free)
            + ", занято "
            + str(self.busy)
            + ", в очереди "
            + str(self.queued)
            + ", средний ответ "
            + str(int(self._avg))
            + " с"
        )
