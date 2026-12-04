"""Тесты чистых функций рендера: HTML, разбиение, разбор кнопок."""

from __future__ import annotations

import re

from bot.telegram_ui import (
    MAX_CALLBACK_BYTES,
    html_to_plain,
    parse_reply,
    sanitize_html,
    split_html,
)

FENCE = "\x60" * 3


def _tags_balanced(text: str) -> bool:
    stack: list[str] = []
    for match in re.finditer(r"</?([A-Za-z][A-Za-z0-9-]*)[^<>]*>", text):
        closing = match.group(0).startswith("</")
        name = match.group(1).lower()
        if closing:
            if not stack or stack[-1] != name:
                return False
            stack.pop()
        else:
            stack.append(name)
    return not stack


def test_sanitize_keeps_allowed_html() -> None:
    raw = "<b>жирный</b> и <i>курсив</i>, <code>x = 1</code>"
    assert sanitize_html(raw) == raw


def test_sanitize_maps_aliases_and_drops_unknown() -> None:
    assert sanitize_html("<strong>x</strong>") == "<b>x</b>"
    assert sanitize_html("<div>текст</div>") == "текст"
    assert sanitize_html('<a href="https://ya.ru">ссылка</a>') == '<a href="https://ya.ru">ссылка</a>'
    assert sanitize_html('<a href="javascript:alert(1)">x</a>') == "x"
    assert sanitize_html("<script>alert(1)</script>") == "alert(1)"


def test_sanitize_balances_tags() -> None:
    assert sanitize_html("<b>без закрытия") == "<b>без закрытия</b>"
    assert sanitize_html("</b>лишний закрывающий") == "лишний закрывающий"
    assert sanitize_html("<b><i>оба</b></i>") == "<b><i>оба</i></b>"


def test_sanitize_escapes_stray_brackets() -> None:
    assert sanitize_html("если x < 5 и y > 3") == "если x &lt; 5 и y &gt; 3"


def test_sanitize_code_block() -> None:
    raw = '<pre><code class="language-python">print("hi")</code></pre>'
    assert sanitize_html(raw) == raw


def test_html_to_plain() -> None:
    assert html_to_plain("<b>привет</b> &amp; пока") == "привет & пока"


def test_split_short_text_is_single_chunk() -> None:
    assert split_html("<b>коротко</b>") == ["<b>коротко</b>"]


def test_split_long_text_limits_and_balance() -> None:
    block = "\n".join("<b>строка " + str(index) + "</b> и немного текста" for index in range(600))
    chunks = split_html(block, limit=4000)
    assert len(chunks) > 1
    assert all(len(chunk) <= 4000 for chunk in chunks)
    assert all(_tags_balanced(chunk) for chunk in chunks)
    assert html_to_plain("".join(chunks)) == html_to_plain(block)


def test_split_long_pre_block() -> None:
    block = "<pre>" + ("print(1)\n" * 900) + "</pre>"
    chunks = split_html(block, limit=4000)
    assert all(len(chunk) <= 4000 for chunk in chunks)
    assert all(chunk.startswith("<pre>") and chunk.endswith("</pre>") for chunk in chunks)


def test_parse_plain_text() -> None:
    parsed = parse_reply("Просто ответ")
    assert parsed.text == "Просто ответ"
    assert parsed.inline_rows == []
    assert parsed.reaction is None


def test_parse_fence_with_buttons() -> None:
    raw = (
        "Держи варианты:\n\n"
        + FENCE
        + 'tg\n{"text": "<b>Куда дальше?</b>", "buttons": '
        + '[[{"text": "Цены", "data": "цены"}, {"text": "Помощь", "data": "помощь"}]], '
        + '"reaction": "🔥"}\n'
        + FENCE
    )
    parsed = parse_reply(raw)
    assert parsed.text == "Держи варианты:\n\n<b>Куда дальше?</b>"
    assert len(parsed.inline_rows) == 1
    assert [button.text for button in parsed.inline_rows[0]] == ["Цены", "Помощь"]
    assert parsed.inline_rows[0][0].data == "цены"
    assert parsed.reaction == "🔥"
    assert parsed.has_ui is True


def test_parse_json_without_fence() -> None:
    raw = '{"text": "Только JSON", "buttons": [[{"text": "OK", "data": "ok"}]]}'
    parsed = parse_reply(raw)
    assert parsed.text == "Только JSON"
    assert len(parsed.inline_rows) == 1


def test_parse_broken_json_salvages_text() -> None:
    raw = "Ответ\n" + FENCE + 'tg\n{"text": "Сломанный JSON", "buttons": [}\n' + FENCE
    parsed = parse_reply(raw)
    assert "Сломанный JSON" in parsed.text
    assert "{\"text\"" not in parsed.text


def test_parse_buttons_normalized_to_rows() -> None:
    raw = (
        FENCE
        + 'tg\n{"text": "Ок", "buttons": [{"text": "Один", "data": "1"}]}\n'
        + FENCE
    )
    parsed = parse_reply(raw)
    assert len(parsed.inline_rows) == 1
    assert parsed.inline_rows[0][0].text == "Один"


def test_parse_long_callback_data_truncated() -> None:
    long_data = "о" * 100
    raw = (
        FENCE
        + 'tg\n{"text": "Ок", "buttons": [[{"text": "Длинная", "data": "'
        + long_data
        + '"}]]}\n'
        + FENCE
    )
    parsed = parse_reply(raw)
    payload = parsed.inline_rows[0][0].data or ""
    assert 0 < len(payload.encode("utf-8")) <= MAX_CALLBACK_BYTES


def test_parse_reply_keyboard_and_remove() -> None:
    raw = (
        FENCE
        + 'tg\n{"reply": [[{"text": "Меню"}, {"text": "Помощь"}]]}\n'
        + FENCE
    )
    parsed = parse_reply(raw)
    assert parsed.reply_rows[0][0].text == "Меню"
    assert parsed.remove_reply is False

    raw_remove = FENCE + 'tg\n{"text": "Убрал", "remove_reply": true}\n' + FENCE
    assert parse_reply(raw_remove).remove_reply is True


def test_parse_buttons_without_text() -> None:
    raw = (
        FENCE
        + 'tg\n{"buttons": [[{"text": "Да", "data": "да"}]]}\n'
        + FENCE
    )
    parsed = parse_reply(raw)
    assert parsed.text == "Выбери вариант:"
    assert parsed.inline_rows


def test_parse_url_button() -> None:
    raw = (
        FENCE
        + 'tg\n{"text": "Ссылка", "buttons": [[{"text": "Сайт", "url": "https://example.com"}]]}\n'
        + FENCE
    )
    parsed = parse_reply(raw)
    assert parsed.inline_rows[0][0].url == "https://example.com"
    assert parsed.inline_rows[0][0].data is None
def test_reveal_parts_grow_to_full_text() -> None:
    from bot.telegram_ui import reveal_parts

    text = "Один два три четыре пять шесть семь восемь девять десять"
    parts = reveal_parts(text, steps=4)
    assert parts[-1] == text
    assert len(parts) >= 2
    lengths = [len(part) for part in parts]
    assert lengths == sorted(lengths), "куски только растут"
    assert all(part == text[: len(part)] for part in parts), "куски — префиксы текста"

def test_latex_is_removed_from_transcription() -> None:
    from bot.telegram_ui import latex_to_plain

    example = r"MN (рисунок 1): $A_1 - A + 180^\circ + \gamma$"
    assert latex_to_plain(example) == "MN (рисунок 1): A₁ - A + 180° + γ"


def test_latex_fractions_and_roots() -> None:
    from bot.telegram_ui import latex_to_plain

    assert latex_to_plain(r"\frac{a}{b}") == "(a)/(b)"
    assert latex_to_plain(r"\sqrt{x^2+1}") == "√(x²+1)"
    assert latex_to_plain(r"30^\circ и \alpha") == "30° и α"


def test_plain_text_is_untouched() -> None:
    from bot.telegram_ui import latex_to_plain

    plain = "Конспект: линейный масштаб, 0,1 мм. Всё как в тетради."
    assert latex_to_plain(plain) == plain
    assert latex_to_plain("") == ""


def test_decode_prompt_forbids_latex() -> None:
    from bot.handlers import BotApp

    prompt = BotApp.DECODE_PROMPT
    assert "LaTeX" in prompt
    assert "дословно" in prompt
    assert "[?]" in prompt

def test_markdown_from_model_becomes_telegram_html() -> None:
    from bot.telegram_ui import markdown_to_telegram

    assert markdown_to_telegram("# Итог") == "<b>Итог</b>"
    assert markdown_to_telegram("**важно** и *курсив*") == "<b>важно</b> и <i>курсив</i>"
    assert markdown_to_telegram("- пункт") == "• пункт"
    assert markdown_to_telegram("код `print(1)`") == "код <code>print(1)</code>"
    assert (
        markdown_to_telegram("[сайт](https://example.com)")
        == '<a href="https://example.com">сайт</a>'
    )


def test_plain_text_is_not_touched_by_markdown_rule() -> None:
    from bot.telegram_ui import markdown_to_telegram

    plain = "обычный абзац без разметки, со словами и знаками препинания."
    assert markdown_to_telegram(plain) == plain
