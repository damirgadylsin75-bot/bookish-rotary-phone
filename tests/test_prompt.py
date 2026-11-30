"""Проверяем, что пример DSL в системном промпте валиден и парсится ботом."""

from __future__ import annotations

import json

from bot.prompts import build_summary_prompt, build_system_prompt
from bot.telegram_ui import parse_reply


def test_system_prompt_teaches_buttons_and_html() -> None:
    prompt = build_system_prompt("Тест")
    assert "Кнопки и интерактив" in prompt
    assert "buttons" in prompt
    assert "<tg-spoiler>" in prompt
    assert "HTML" in prompt


def test_system_prompt_example_is_valid_json_and_parsable() -> None:
    prompt = build_system_prompt("Тест")
    fence = "```tg"
    start = prompt.find(fence)
    assert start != -1, "в промпте должен быть пример блока tg"
    end = prompt.find("```", start + len(fence))
    assert end != -1, "пример блока tg должен быть закрыт"
    block = prompt[start : end + 3]

    payload = json.loads(block[len(fence) : -3].strip())
    assert "text" in payload
    assert isinstance(payload.get("buttons"), list)

    parsed = parse_reply(block)
    assert parsed.text
    assert parsed.inline_rows
    assert parsed.inline_rows[0][0].data


def test_summary_prompt_contains_previous_and_dialog() -> None:
    messages = build_summary_prompt("старая заметка", "Пользователь: привет")
    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert "старая заметка" in messages[1]["content"]
    assert "Пользователь: привет" in messages[1]["content"]
