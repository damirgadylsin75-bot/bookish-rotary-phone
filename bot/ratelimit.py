"""Простой ограничитель частоты запросов (in-memory, на процесс)."""

from __future__ import annotations

import time
from collections import deque


class RateLimiter:
    """Не больше limit событий за window секунд на ключ (например user_id)."""

    def __init__(self, limit: int, window: float = 60.0) -> None:
        self._limit = max(1, limit)
        self._window = max(1.0, window)
        self._events: dict[int, deque[float]] = {}

    def hit(self, key: int) -> float:
        """Регистрирует попытку. Возвращает 0, если можно, иначе секунды до слота."""
        now = time.monotonic()
        events = self._events.setdefault(key, deque())
        while events and now - events[0] > self._window:
            events.popleft()
        if len(events) >= self._limit:
            return max(0.0, self._window - (now - events[0]))
        events.append(now)
        if len(self._events) > 5000:  # защита от роста словаря
            self._prune(now)
        return 0.0

    def _prune(self, now: float) -> None:
        stale = [
            key for key, events in self._events.items()
            if not events or now - events[-1] > self._window
        ]
        for key in stale:
            self._events.pop(key, None)
