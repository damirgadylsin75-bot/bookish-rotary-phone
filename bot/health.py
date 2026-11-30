"""Healthcheck для Docker: проверяет, что бот жив (файл-heartbeat свежий)."""

from __future__ import annotations

import sys
import time

from .config import Settings


def main() -> int:
    settings = Settings.load()
    path = settings.heartbeat_path
    if not path.exists():
        print("heartbeat: файл не найден")
        return 1
    age = time.time() - path.stat().st_mtime
    print("heartbeat: " + str(int(age)) + " c назад")
    return 0 if age < 90 else 1


if __name__ == "__main__":
    sys.exit(main())
