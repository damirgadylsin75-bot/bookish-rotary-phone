"""Конфиги под RelaxDev и других PaaS: алиасы LLM_*, порты, прокси."""

from __future__ import annotations

from dataclasses import replace

from bot.config import Settings

TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"

_CLEAR = [
    "BOT_TOKEN", "TELEGRAM_BOT_TOKEN",
    "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL",
    "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
    "AI_API_KEY", "AI_BASE_URL", "AI_MODEL",
    "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL",
    "PORT", "WEB_PORT", "WEB_SERVER", "TELEGRAM_PROXY", "RELAXDEV_PROXY_URL",
    "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY",
    "MODE", "WEBHOOK_BASE_URL", "ALLOWED_USER_IDS",
]


def _clean(monkeypatch) -> None:
    for name in _CLEAR:
        monkeypatch.delenv(name, raising=False)


def test_llm_alias_env_names(monkeypatch) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", "router-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://router.example.com/v1")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v3")
    monkeypatch.setenv("ALLOWED_USER_IDS", "12345")

    settings = Settings.load()
    assert settings.ai_api_key == "router-key"
    assert settings.ai_base_url == "https://router.example.com/v1"
    assert settings.ai_model == "deepseek-v3"
    assert settings.bot_token == TOKEN
    assert settings.allowed_user_ids == frozenset({12345})
    assert settings.validate() == []


def test_native_names_have_priority(monkeypatch) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", "router-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://router.example.com/v1")
    monkeypatch.setenv("LLM_MODEL", "router-model")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "official-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-chat")

    settings = Settings.load()
    assert settings.ai_api_key == "official-key"
    assert settings.ai_base_url == "https://api.deepseek.com/v1"
    assert settings.ai_model == "deepseek-chat"


def test_relaxdev_web_port_starts_health_server(monkeypatch) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("PORT", "8080")
    monkeypatch.setenv("WEB_PORT", "8080")

    settings = Settings.load()
    assert settings.port == 8080
    assert settings.web_port == 8080
    assert settings.http_port == 8080


def test_http_port_defaults_and_switches(monkeypatch) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", "k")

    plain = Settings.load()
    assert plain.port == 8080
    assert plain.http_port == 0  # платформа порт не задавала — сервер не нужен

    assert replace(plain, web_server="on").http_port == 8080
    assert replace(plain, web_server="off", web_port=8080).http_port == 0
    assert replace(plain, web_port=9090).http_port == 9090


def test_telegram_proxy_fallback(monkeypatch) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("RELAXDEV_PROXY_URL", "http://proxy.relaxdev:3128")

    assert Settings.load().telegram_proxy == "http://proxy.relaxdev:3128"

    monkeypatch.setenv("TELEGRAM_PROXY", "http://telegram-proxy:3129")
    assert Settings.load().telegram_proxy == "http://telegram-proxy:3129"

    monkeypatch.delenv("TELEGRAM_PROXY")
    monkeypatch.delenv("RELAXDEV_PROXY_URL")
    monkeypatch.setenv("HTTPS_PROXY", "http://platform-proxy:8080")
    assert Settings.load().telegram_proxy == "http://platform-proxy:8080"


def test_proxy_candidates_priority_and_dedup(monkeypatch) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("RELAXDEV_PROXY_URL", "http://dead:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://platform:8080")

    assert Settings.load().proxy_candidates == [
        ("RELAXDEV_PROXY_URL", "http://dead:3128"),
        ("HTTPS_PROXY", "http://platform:8080"),
    ]

    # Тот же адрес под другим именем не дублируется.
    monkeypatch.setenv("HTTP_PROXY", "http://platform:8080")
    assert len(Settings.load().proxy_candidates) == 2


def test_validation_mentions_llm_alias(monkeypatch) -> None:
    _clean(monkeypatch)
    settings = Settings.load()
    problems = settings.validate()
    assert any("LLM_API_KEY" in problem for problem in problems)
    assert any("BOT_TOKEN" in problem for problem in problems)

    bad_proxy = replace(settings, telegram_proxy="socks5://proxy:1080")
    assert any("TELEGRAM_PROXY" in problem for problem in bad_proxy.validate())


def test_webhook_requires_https(monkeypatch) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("MODE", "webhook")
    monkeypatch.setenv("WEBHOOK_BASE_URL", "http://insecure.example.com")
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", "k")
    problems = Settings.load().validate()
    assert any("webhook" in problem.lower() for problem in problems)
