"""Конфигурация бота: читается из переменных окружения / файла .env.

Понимает как «родные» имена (DEEPSEEK_*), так и универсальные имена PaaS-платформ
вроде RelaxDev (LLM_API_KEY / LLM_BASE_URL / LLM_MODEL). Приоритет — за DEEPSEEK_*.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"
load_dotenv(ENV_FILE)

# Прокси для Telegram: от явного TELEGRAM_PROXY до переменных, которые ставит платформа.
PROXY_ENV_NAMES = ("TELEGRAM_PROXY", "RELAXDEV_PROXY_URL", "HTTPS_PROXY", "HTTP_PROXY")


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_first(*names: str, default: str = "") -> str:
    """Первое непустое значение из списка переменных."""
    for name in names:
        value = _env(name)
        if value:
            return value
    return default


def _env_keys(prefix: str = "LLM_API_KEYS", single: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Все ключи API модели: сначала списком (LLM_API_KEYS), затем одиночный."""
    keys: list[str] = []
    raw = _env_first(
        prefix,
        prefix.replace("_KEYS", "_KEY"),
        "LLM_API_KEYS",
        "DEEPSEEK_API_KEYS",
    )
    # Ключи приходят через запятую, пробел или JSON-массивом: чистим мусор,
    # но сами ключи не режем — в них бывают буквы вроде «s».
    cleaned = raw.replace(",", " ").replace("[", " ").replace("]", " ")
    for quote in ("\"", "'"):
        cleaned = cleaned.replace(quote, " ")
    for chunk in cleaned.split():
        if chunk and chunk not in keys:
            keys.append(chunk)
    fallback = _env_first(*single) if single else ""
    if fallback and fallback not in keys:
        keys.insert(0, fallback)
    return tuple(keys)


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off", "нет"}


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_ids(name: str, *aliases: str, default: set[int] | None = None) -> frozenset[int]:
    """ID из переменной: через запятую, точку с запятой или пробел."""
    ids: set[int] = set()
    raw = _env_first(name, *aliases) if aliases else _env(name)
    for chunk in raw.replace(";", " ").replace(",", " ").split():
        if chunk.isdigit():
            ids.add(int(chunk))
    if not ids and default:
        return frozenset(default)
    return frozenset(ids)


def _port(value: str, default: int) -> int:
    if value.isdigit():
        port = int(value)
        if 1 <= port <= 65535:
            return port
    return default


@dataclass(frozen=True, slots=True)
class Settings:
    """Все настройки в одном неизменяемом объекте."""

    bot_token: str
    bot_name: str
    # Первый ключ (совместимость) и полный список для ротатора.
    ai_api_key: str
    ai_api_keys: tuple[str, ...]
    # Эксклюзивный пул для расшифровки тетрадей (Gemini 3.8 на coarena.ai).
    coa_api_keys: tuple[str, ...]
    coa_base_url: str
    coa_model: str
    exclusive_user_ids: frozenset[int]
    ai_base_url: str
    ai_model: str
    data_dir: Path
    history_messages: int
    summary_keep: int
    summary_trigger: int
    max_output_tokens: int
    temperature: float
    ai_timeout: float
    max_concurrency: int
    rate_limit_per_min: int
    admin_ids: frozenset[int]
    allowed_user_ids: frozenset[int]
    mode: str
    host: str
    port: int
    webhook_base_url: str
    webhook_path: str
    webhook_secret: str
    log_level: str
    ai_max_retries: int = 2
    web_server: str = "auto"
    web_port: int = 0
    port_from_env: bool = False
    telegram_proxy: str = ""
    telegram_api_url: str = ""
    # Путь к файлу с системным промптом (если задан в SYSTEM_PROMPT_FILE).
    system_prompt_file: str = ""
    # Сколько ключей одновременно спрашивают модель: кто ответил первым — того и ответ.
    ai_race: int = 3
    # Пауза между запусками (0 — все сразу).
    ai_race_delay: float = 0.0
    # Показывать ответ по мере генерации (SSE) вместо ожидания целиком.
    ai_stream: bool = False
    # Показывать готовый текст «по кусочкам» — эффект печатания без риска обрыва.
    ai_typing: bool = True

    @property
    def proxy_candidates(self) -> list[tuple[str, str]]:
        """Все прокси из окружения по приоритету: [(имя переменной, значение)].

        На RelaxDev платформа сама проставляет HTTP_PROXY/HTTPS_PROXY, а
        RELAXDEV_PROXY_URL может оказаться чужим (недоступным из контейнера)
        адресом — поэтому проверяем каждый кандидат, а не только первый.
        """
        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()
        for name in PROXY_ENV_NAMES:
            value = _env(name)
            if value and value not in seen:
                seen.add(value)
                candidates.append((name, value))
        return candidates

    # --- производные пути -------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / "bot.sqlite3"

    @property
    def heartbeat_path(self) -> Path:
        return self.data_dir / "heartbeat"

    @property
    def http_port(self) -> int:
        """Порт HTTP-сервера здоровья (0 — не поднимать).

        * WEB_SERVER=off — выключен;
        * WEB_PORT задан — слушаем его (так работает RelaxDev);
        * WEB_SERVER=on — слушаем PORT;
        * auto — слушаем PORT, только если платформа его задала.
        """
        if self.web_server == "off":
            return 0
        if self.web_port:
            return self.web_port
        if self.web_server == "on" or self.port_from_env:
            return self.port
        return 0

    # --- загрузка и проверка ---------------------------------------------
    @classmethod
    def load(cls) -> Settings:
        data_dir = Path(_env("DATA_DIR", "data"))
        if not data_dir.is_absolute():
            data_dir = (BASE_DIR / data_dir).resolve()

        port_raw = _env_first("PORT", "WEB_PORT")
        web_port_raw = _env("WEB_PORT")

        return cls(
            bot_token=_env_first("BOT_TOKEN", "TELEGRAM_BOT_TOKEN"),
            bot_name=_env("BOT_NAME", "Ассистент"),
            ai_api_key=(
                _env_keys("LLM_API_KEYS", ("DEEPSEEK_API_KEY", "LLM_API_KEY"))
                or ("",)
            )[0],
            ai_api_keys=_env_keys(
                "LLM_API_KEYS", ("DEEPSEEK_API_KEY", "LLM_API_KEY")
            ),
            ai_base_url=_env_first(
                "DEEPSEEK_BASE_URL",
                "LLM_BASE_URL",
                "AI_BASE_URL",
                "OPENAI_BASE_URL",
                default="https://api.deepseek.com/v1",
            ).rstrip("/"),
            ai_model=_env_first(
                "DEEPSEEK_MODEL", "LLM_MODEL", "AI_MODEL", "OPENAI_MODEL",
                default="deepseek-chat",
            ),
            data_dir=data_dir,
            # 0 — без истории: в контекст идёт только текущее сообщение.
            history_messages=max(0, _env_int("HISTORY_MESSAGES", 16)),
            summary_keep=max(2, _env_int("SUMMARY_KEEP", 8)),
            summary_trigger=max(6, _env_int("SUMMARY_TRIGGER", 20)),
            # 0 — без ограничения длины ответа (провайдер сам решает).
            max_output_tokens=max(0, _env_int("MAX_OUTPUT_TOKENS", 2000)),
            temperature=min(1.5, max(0.0, _env_float("TEMPERATURE", 0.7))),
            ai_timeout=max(5.0, _env_float("AI_TIMEOUT", 150.0)),
            max_concurrency=max(1, _env_int("MAX_CONCURRENCY", 8)),
            rate_limit_per_min=max(1, _env_int("RATE_LIMIT_PER_MIN", 20)),
            admin_ids=_env_ids("ADMIN_IDS"),
            allowed_user_ids=_env_ids("ALLOWED_USER_IDS"),
            mode=_env("MODE", "polling").lower(),
            host=_env("HOST", "0.0.0.0"),
            port=_port(port_raw, 8080),
            webhook_base_url=_env("WEBHOOK_BASE_URL").rstrip("/"),
            webhook_path="/" + _env("WEBHOOK_PATH", "/webhook").strip("/"),
            webhook_secret=_env("WEBHOOK_SECRET"),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
            ai_max_retries=max(0, _env_int("AI_MAX_RETRIES", 3)),
            web_server=_env("WEB_SERVER", "auto").lower(),
            web_port=_port(web_port_raw, 0),
            port_from_env=bool(port_raw),
            telegram_proxy=_env_first(*PROXY_ENV_NAMES),
            telegram_api_url=_env_first("TELEGRAM_API_URL", "BOT_API_URL"),
            system_prompt_file=_env("SYSTEM_PROMPT_FILE"),
            # Стрим у роутера нестабилен и не быстрее: по умолчанию выключен.
            ai_race=max(1, _env_int("AI_RACE", 3)),
            ai_race_delay=max(0.0, _env_float("AI_RACE_DELAY", 0.0)),
            ai_stream=_env_bool("AI_STREAM", False),
            ai_typing=_env_bool("AI_TYPING", True),
            coa_api_keys=_env_keys("COA_API_KEYS"),
            coa_base_url=_env(
                "COA_BASE_URL", "https://coarena.ai/api/v1"
            ).rstrip("/"),
            coa_model=_env("COA_MODEL", "gemini-3-8-flash"),
            exclusive_user_ids=_env_ids(
                "EXCLUSIVE_USER_IDS", "EXCLUSIVE_USER_ID", default={5284716772}
            ),
        )

    def validate(self) -> list[str]:
        """Возвращает список проблем конфигурации (пустой = всё хорошо)."""
        problems: list[str] = []
        if not self.bot_token:
            problems.append(
                "BOT_TOKEN не задан (можно также TELEGRAM_BOT_TOKEN; токен из @BotFather)."
            )
        elif ":" not in self.bot_token or len(self.bot_token) < 20:
            problems.append("BOT_TOKEN выглядит неверно: ожидается формат 123456:AA...")
        if not self.ai_api_keys:
            problems.append(
                "Ключ API модели не задан: LLM_API_KEY или LLM_API_KEYS "
                "(несколько ключей через запятую)."
            )
        if not self.ai_base_url.startswith(("http://", "https://")):
            problems.append("DEEPSEEK_BASE_URL/LLM_BASE_URL должен начинаться с http:// или https://")
        if self.mode not in {"polling", "webhook"}:
            problems.append("MODE должен быть polling или webhook.")
        if self.mode == "webhook" and not self.webhook_base_url.startswith("https://"):
            problems.append("Для webhook нужен публичный адрес: WEBHOOK_BASE_URL=https://...")
        if self.web_server not in {"auto", "on", "off"}:
            problems.append("WEB_SERVER должен быть auto, on или off.")
        if self.telegram_proxy and not self.telegram_proxy.startswith(
            ("http://", "https://")
        ):
            problems.append(
                "TELEGRAM_PROXY/RELAXDEV_PROXY_URL должен быть http:// или https:// прокси."
            )
        return problems
