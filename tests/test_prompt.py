"""Системный промпт: разметка Telegram есть, кнопок нет, текст статичен."""

from __future__ import annotations

from bot.prompts import build_summary_prompt, build_system_prompt


def test_system_prompt_teaches_html_formatting() -> None:
    prompt = build_system_prompt("Тест")
    assert "«Тест»" in prompt
    assert "<tg-spoiler>" in prompt
    assert "<code>" in prompt
    assert "HTML" in prompt
    assert "Markdown" in prompt


def test_system_prompt_has_no_buttons() -> None:
    prompt = build_system_prompt("Тест")
    assert "Кнопки" not in prompt
    assert "callback_data" not in prompt
    assert "buttons" not in prompt
    assert "inline" not in prompt.lower()


def test_system_prompt_has_no_runtime_values() -> None:
    """Промпт статичен: одинаковый текст кэшируется провайдером."""
    first = build_system_prompt("Тест")
    assert first == build_system_prompt("Тест")
    assert "2024" not in first and "2025" not in first


def test_summary_prompt_contains_previous_and_dialog() -> None:
    messages = build_summary_prompt("старая заметка", "Пользователь: привет")
    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert "старая заметка" in messages[1]["content"]
    assert "Пользователь: привет" in messages[1]["content"]
