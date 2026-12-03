"""Разбор списка ключей: запятые, пробелы, JSON-массив, буквы внутри ключа."""

from __future__ import annotations

from dataclasses import replace

from bot.config import Settings

TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
KEY_A = "sk-test-aaaa-1111"
KEY_B = "sk-test-bbbb-2222"


def _keys(monkeypatch, value: str) -> tuple[str, ...]:
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEYS", value)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    return Settings.load().ai_api_keys


def test_comma_separated_keys_keep_their_letters(monkeypatch) -> None:
    keys = _keys(monkeypatch, KEY_A + "," + KEY_B)
    assert keys == (KEY_A, KEY_B), "ключи с буквой s не должны резаться на куски"


def test_json_array_keys(monkeypatch) -> None:
    keys = _keys(monkeypatch, '["' + KEY_A + '", "' + KEY_B + '"]')
    assert keys == (KEY_A, KEY_B)


def test_space_and_newline_separated_keys(monkeypatch) -> None:
    keys = _keys(monkeypatch, KEY_A + " " + KEY_B + "\n" + KEY_A)
    assert keys == (KEY_A, KEY_B), "дубликаты убираются"


def test_single_key_is_first(monkeypatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", KEY_B)
    monkeypatch.setenv("LLM_API_KEYS", KEY_A)
    keys = Settings.load().ai_api_keys
    assert keys[0] == KEY_B
    assert set(keys) == {KEY_A, KEY_B}


def test_coa_keys_have_own_list(monkeypatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", KEY_A)
    monkeypatch.setenv("COA_API_KEYS", "coa-one,coa-two")
    settings = Settings.load()
    assert settings.coa_api_keys == ("coa-one", "coa-two")
    assert settings.ai_api_keys == (KEY_A,), "пулы не смешиваются"


def test_settings_are_replaceable() -> None:
    base = Settings.load()
    assert replace(base, history_messages=0).history_messages == 0
