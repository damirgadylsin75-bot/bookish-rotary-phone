"""Рендер ответа модели в сообщения Telegram: HTML, кнопки, разбиение.

Модель отвечает обычным текстом и может добавить служебный JSON-блок с кнопками.
Здесь мы: вырезаем блок, чистим HTML до разрешённого Telegram, валидируем
кнопки и безопасно делим длинный ответ на несколько сообщений.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Any

TELEGRAM_LIMIT = 4096
SAFE_LIMIT = 4000
MAX_BUTTON_TEXT = 64
MAX_CALLBACK_BYTES = 64
MAX_INLINE_ROWS = 8
MAX_INLINE_PER_ROW = 4
MAX_INLINE_TOTAL = 32
MAX_REPLY_ROWS = 6
MAX_REPLY_PER_ROW = 4
MAX_REPLY_TOTAL = 24
MAX_REACTION_LEN = 8

_ALLOWED_TAGS = {
    "b", "i", "u", "s", "code", "pre", "a", "blockquote", "tg-spoiler",
}
_ALIASES = {
    "strong": "b",
    "em": "i",
    "ins": "u",
    "strike": "s",
    "del": "s",
    "span": "tg-spoiler",
}
_NEWLINE_TAGS = {
    "br", "p", "div", "li", "ul", "ol", "tr", "table", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6",
}

_TAG_RE = re.compile(r"<(?P<close>/)?(?P<name>[A-Za-z][A-Za-z0-9-]*)(?P<attrs>[^<>]*)>")
_ATTR_RE = re.compile(r"""([A-Za-z-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_LANG_RE = re.compile(r"^language-[\w+#.-]{1,32}$")
_FENCE_RE = re.compile(r"```(?:tg|telegram|ui)\s*(\{.*?\})\s*```".replace("```", "\x60\x60\x60"), re.DOTALL | re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"```(?:tg|telegram|ui)\s*(\{.*)".replace("```", "\x60\x60\x60"), re.DOTALL | re.IGNORECASE)
_TEXT_IN_JSON_RE = re.compile(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"')


@dataclass(slots=True)
class InlineButton:
    text: str
    data: str | None = None
    url: str | None = None


@dataclass(slots=True)
class ReplyButton:
    text: str


@dataclass(slots=True)
class ParsedReply:
    text: str = ""
    inline_rows: list[list[InlineButton]] = field(default_factory=list)
    reply_rows: list[list[ReplyButton]] = field(default_factory=list)
    remove_reply: bool = False
    reaction: str | None = None
    has_ui: bool = False


# ---------------------------------------------------------------------------
# HTML: санитайзер и разбиение
# ---------------------------------------------------------------------------
def _attr(attrs: str, name: str) -> str:
    for match in _ATTR_RE.finditer(attrs or ""):
        if match.group(1).lower() == name:
            return match.group(2) if match.group(2) is not None else (match.group(3) or "")
    return ""


def _is_url(value: str) -> bool:
    return value.lower().startswith(("http://", "https://", "tg://"))


def _open_tag(name: str, attrs: str) -> str:
    if name == "a":
        href = _attr(attrs, "href").strip()
        return '<a href="' + html.escape(href, quote=True) + '">' if _is_url(href) else ""
    if name == "code":
        language = _attr(attrs, "class").strip()
        if _LANG_RE.match(language):
            return '<code class="' + html.escape(language, quote=True) + '">'
        return "<code>"
    if name == "tg-spoiler":
        return "<tg-spoiler>"
    return "<" + name + ">"


def sanitize_html(raw: str) -> str:
    """Оставляет только теги, которые Telegram точно примет, и балансирует их."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    stack: list[str] = []

    for chunk in re.split(r"(<[^>]*>)", text):
        if not chunk:
            continue
        if chunk.startswith("<") and chunk.endswith(">"):
            match = _TAG_RE.fullmatch(chunk)
            if not match:
                out.append(html.escape(chunk, quote=False))
                continue
            name = (match.group("name") or "").lower()
            name = _ALIASES.get(name, name)
            closing = bool(match.group("close"))

            if name in _NEWLINE_TAGS:
                out.append("\n")
                continue
            if name not in _ALLOWED_TAGS:
                continue
            if closing:
                if name in stack:
                    while stack:
                        top = stack.pop()
                        out.append("</" + top + ">")
                        if top == name:
                            break
                continue
            opening = _open_tag(name, match.group("attrs") or "")
            if opening:
                out.append(opening)
                stack.append(name)
        else:
            out.append(html.escape(chunk, quote=False))

    while stack:
        out.append("</" + stack.pop() + ">")

    result = "".join(out)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


def html_to_plain(text: str) -> str:
    """HTML → обычный текст (для памяти и как fallback отправки)."""
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


def split_html(text: str, limit: int = SAFE_LIMIT) -> list[str]:
    """Делит HTML на куски не длиннее лимита, закрывая/открывая теги по краям."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    parts: list[str] = []
    current: list[str] = []
    current_len = 0
    stack: list[tuple[str, str]] = []  # (имя тега, открывающая строка)
    # Длинный кусок текста делим заранее, чтобы после переоткрытия тегов
    # он гарантированно влез в лимит.
    piece_budget = max(256, limit // 2)

    def close_tags() -> str:
        return "".join("</" + name + ">" for name, _ in reversed(stack))

    def reserve() -> int:
        return sum(len(name) + 3 for name, _ in stack)

    def flush(final: bool = False) -> None:
        nonlocal current, current_len
        if not current:
            return
        chunk = "".join(current) + close_tags()
        if chunk.strip():
            parts.append(chunk)
        if final:
            current = []
            current_len = 0
        else:
            current = [tag for _, tag in stack]
            current_len = sum(len(tag) for tag in current)

    def add(piece: str) -> None:
        nonlocal current, current_len
        if not piece:
            return
        if current_len + len(piece) + reserve() > limit and current:
            flush()
        current.append(piece)
        current_len += len(piece)

    for token in re.split(r"(<[^>]*>)", text):
        if not token:
            continue
        match = _TAG_RE.fullmatch(token) if token.startswith("<") else None
        if match:
            name = (match.group("name") or "").lower()
            name = _ALIASES.get(name, name)
            if match.group("close"):
                add(token)
                if stack and stack[-1][0] == name:
                    stack.pop()
            else:
                add(token)
                if name in _ALLOWED_TAGS and not token.endswith("/>"):
                    stack.append((name, token))
            continue
        for piece in re.split(r"(\n)", token):
            if not piece:
                continue
            if piece == "\n":
                add("\n")
                continue
            while len(piece) > piece_budget:
                cut = piece.rfind(" ", 0, piece_budget)
                if cut <= 0:
                    cut = piece_budget
                add(piece[:cut])
                piece = piece[cut:]
                if piece.startswith(" "):
                    piece = piece[1:]
            add(piece)

    flush(final=True)
    return parts


# ---------------------------------------------------------------------------
# Разбор ответа модели
# ---------------------------------------------------------------------------
def _loads(payload: str) -> dict[str, Any] | None:
    try:
        value = json.loads(payload)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _salvage_text(payload: str) -> str:
    """Достаёт поле text из битого JSON, чтобы не терять ответ."""
    match = _TEXT_IN_JSON_RE.search(payload)
    if not match:
        return ""
    try:
        return str(json.loads('"' + match.group(1) + '"'))
    except ValueError:
        return match.group(1)


def _rows(value: Any) -> list[list[dict[str, Any]]]:
    if not isinstance(value, list) or not value:
        return []
    if all(isinstance(item, dict) for item in value):
        value = [value]
    rows: list[list[dict[str, Any]]] = []
    for row in value:
        if isinstance(row, dict):
            row = [row]
        if not isinstance(row, list):
            continue
        buttons = [item for item in row if isinstance(item, dict)]
        if buttons:
            rows.append(buttons)
    return rows


def _clip(value: str, limit: int) -> str:
    value = (value or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def _callback_payload(value: str) -> str:
    payload = (value or "").strip()
    if not payload:
        return ""
    encoded = payload.encode("utf-8")
    if len(encoded) > MAX_CALLBACK_BYTES:
        payload = encoded[:MAX_CALLBACK_BYTES].decode("utf-8", "ignore").rstrip()
    return payload


def _parse_inline(rows: list[list[dict[str, Any]]]) -> list[list[InlineButton]]:
    result: list[list[InlineButton]] = []
    total = 0
    for row in rows:
        built: list[InlineButton] = []
        for raw in row:
            text = _clip(str(raw.get("text") or ""), MAX_BUTTON_TEXT)
            if not text:
                continue
            url = str(raw.get("url") or "").strip()
            data = raw.get("data", raw.get("callback_data", raw.get("callback")))
            if url and _is_url(url):
                built.append(InlineButton(text=text, url=url[:2000]))
                total += 1
            elif data is not None:
                payload = _callback_payload(str(data))
                if not payload:
                    continue
                built.append(InlineButton(text=text, data=payload))
                total += 1
            if total >= MAX_INLINE_TOTAL or len(built) >= MAX_INLINE_PER_ROW:
                break
        if built:
            result.append(built)
        if len(result) >= MAX_INLINE_ROWS or total >= MAX_INLINE_TOTAL:
            break
    return result


def _parse_reply_keyboard(rows: list[list[dict[str, Any]]]) -> list[list[ReplyButton]]:
    result: list[list[ReplyButton]] = []
    total = 0
    for row in rows:
        built = [
            ReplyButton(text=_clip(str(raw.get("text") or ""), MAX_BUTTON_TEXT))
            for raw in row
            if raw.get("text")
        ]
        built = [button for button in built if button.text][:MAX_REPLY_PER_ROW]
        if built:
            result.append(built)
            total += len(built)
        if len(result) >= MAX_REPLY_ROWS or total >= MAX_REPLY_TOTAL:
            break
    return result


def _parse_reaction(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    emoji = value.strip()
    if not emoji or len(emoji) > MAX_REACTION_LEN or " " in emoji:
        return None
    return emoji


def parse_reply(raw: str) -> ParsedReply:
    """Текст ответа модели → (HTML-текст, инлайн-кнопки, клавиатура, реакция)."""
    source = (raw or "").replace("\r\n", "\n").strip()
    blocks: list[dict[str, Any]] = []
    salvaged: list[str] = []

    pieces: list[str] = []
    last_index = 0
    for match in _FENCE_RE.finditer(source):
        pieces.append(source[last_index:match.start()])
        last_index = match.end()
        block = _loads(match.group(1))
        if block is not None:
            blocks.append(block)
        else:
            text = _salvage_text(match.group(1))
            if text:
                salvaged.append(text)
    pieces.append(source[last_index:])
    cleaned = "\n".join(pieces).strip()

    if not blocks and not salvaged:
        open_match = _FENCE_OPEN_RE.search(source)
        if open_match:
            candidate = open_match.group(1).strip().rstrip("\x60").strip()
            block = _loads(candidate)
            if block is not None:
                blocks.append(block)
                cleaned = source[: open_match.start()].strip()

    if not blocks and not salvaged and cleaned.startswith("{"):
        block = _loads(cleaned)
        if block is not None and ({"buttons", "reply", "text"} & set(block)):
            blocks.append(block)
            cleaned = ""

    block: dict[str, Any] = blocks[-1] if blocks else {}
    cleaned = markdown_to_telegram(cleaned)
    outside = sanitize_html(cleaned)
    inside = sanitize_html(str(block.get("text") or "")) if block.get("text") else ""
    if not inside and salvaged:
        inside = sanitize_html("\n\n".join(salvaged))
    if outside and inside:
        text = outside + "\n\n" + inside
    else:
        text = inside or outside

    inline_rows = _parse_inline(_rows(block.get("buttons")))
    reply_rows = _parse_reply_keyboard(_rows(block.get("reply")))
    remove_reply = bool(block.get("remove_reply"))
    reaction = _parse_reaction(block.get("reaction"))

    if not text and (inline_rows or reply_rows):
        text = "Выбери вариант:"

    return ParsedReply(
        text=text,
        inline_rows=inline_rows,
        reply_rows=reply_rows,
        remove_reply=remove_reply,
        reaction=reaction,
        has_ui=bool(inline_rows or reply_rows or remove_reply),
    )


# ---------------------------------------------------------------------------
# Сборка объектов aiogram (импорт ленивый — модуль тестируется без aiogram)
# ---------------------------------------------------------------------------
def to_inline_markup(rows: list[list[InlineButton]]):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    keyboard: list[list[InlineKeyboardButton]] = []
    for row in rows[:MAX_INLINE_ROWS]:
        line: list[InlineKeyboardButton] = []
        for button in row[:MAX_INLINE_PER_ROW]:
            if button.url:
                line.append(InlineKeyboardButton(text=button.text, url=button.url))
            elif button.data:
                line.append(InlineKeyboardButton(text=button.text, callback_data=button.data))
        if line:
            keyboard.append(line)
    return InlineKeyboardMarkup(inline_keyboard=keyboard) if keyboard else None


def to_reply_keyboard(rows: list[list[ReplyButton]]):
    from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

    keyboard = [
        [KeyboardButton(text=button.text) for button in row]
        for row in rows[:MAX_REPLY_ROWS]
    ]
    keyboard = [row for row in keyboard if row]
    if not keyboard:
        return None
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True, is_persistent=False)


def reply_remove_markup():
    from aiogram.types import ReplyKeyboardRemove

    return ReplyKeyboardRemove()

def reveal_parts(text: str, steps: int = 8) -> list[str]:
    """Куски текста для эффекта печатания: растут до полного, по границам слов."""
    total = len(text)
    if total == 0:
        return []
    steps = max(2, min(steps, 12))
    parts: list[str] = []
    for index in range(1, steps + 1):
        end = max(1, round(total * index / steps))
        if 0 < end < total:
            space = text.rfind(" ", end - 40, end)
            if space > 0:
                end = space
        piece = text[:end]
        if not parts or piece != parts[-1]:
            parts.append(piece)
    if parts and parts[-1] != text:
        parts.append(text)
    return parts or [text]

# Латех в ответах модели: в тетради такого нет, в Telegram он не рендерится.
_LATEX_SYMBOLS = {
    r"\alpha": "α", r"\beta": "β", r"\gamma": "γ", r"\delta": "δ",
    r"\Delta": "Δ", r"\epsilon": "ε", r"\varepsilon": "ε", r"\zeta": "ζ",
    r"\eta": "η", r"\theta": "θ", r"\Theta": "Θ", r"\kappa": "κ",
    r"\lambda": "λ", r"\Lambda": "Λ", r"\mu": "μ", r"\nu": "ν", r"\xi": "ξ",
    r"\pi": "π", r"\rho": "ρ", r"\sigma": "σ", r"\Sigma": "Σ", r"\tau": "τ",
    r"\phi": "φ", r"\varphi": "φ", r"\chi": "χ", r"\psi": "ψ", r"\omega": "ω",
    r"\Omega": "Ω", r"\circ": "°", r"\degree": "°", r"\cdot": "·",
    r"\times": "×", r"\div": "÷", r"\pm": "±", r"\mp": "∓", r"\leq": "≤",
    r"\le": "≤", r"\geq": "≥", r"\ge": "≥", r"\neq": "≠", r"\ne": "≠",
    r"\approx": "≈", r"\infty": "∞", r"\sum": "∑", r"\int": "∫",
    r"\rightarrow": "→", r"\to": "→", r"\Rightarrow": "⇒",
    r"\leftarrow": "←", r"\angle": "∠", r"\perp": "⊥", r"\parallel": "∥",
    r"\triangle": "△", r"\square": "□", r"\percent": "%",
}
_SUPERSCRIPT = str.maketrans("0123456789+-()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁽⁾ⁿ")
_SUBSCRIPT = str.maketrans("0123456789+-()n", "₀₁₂₃₄₅₆₇₈₉₊₋₍₎ₙ")


def latex_to_plain(text: str) -> str:
    """Убирает латех: он не рендерится в Telegram и его нет в тетрадях.

    Правит только оформление, текст не трогает: команды становятся символами,
    \\frac{a}{b} — «a/b», степени — надстрочными знаками, доллары уходят.
    """
    if not text or ("\\" not in text and "$" not in text):
        return text
    out = text
    # Градусы пишутся по-разному: ^\circ, ^{\circ}, \circ, \degree
    for degree in (r"^{\circ}", r"^\circ", r"{\circ}", r"\circ", r"\degree"):
        out = out.replace(degree, "°")
    for command, symbol in sorted(_LATEX_SYMBOLS.items(), key=lambda item: -len(item[0])):
        out = out.replace(command, symbol)

    # Дроби и корни: \frac{a}{b} -> (a)/(b), \sqrt{x} -> √(x)
    while True:
        start = out.find(r"\frac")
        if start < 0:
            break
        head = out.find("{", start)
        middle = out.find("}", head)
        tail = out.find("{", middle)
        end = out.find("}", tail)
        if min(head, middle, tail, end) < 0:
            out = out[:start] + out[start + 5:]
            continue
        numerator = out[head + 1 : middle].strip()
        denominator = out[tail + 1 : end].strip()
        out = out[:start] + "(" + numerator + ")/(" + denominator + ")" + out[end + 1 :]
    while True:
        start = out.find(r"\sqrt")
        head = out.find("{", start) if start >= 0 else -1
        end = out.find("}", head) if head >= 0 else -1
        if start < 0 or head < 0 or end < 0:
            break
        out = out[:start] + "√(" + out[head + 1 : end].strip() + ")" + out[end + 1 :]

    # Степени: ^{2} и ^2 -> ², ^{\circ} уже стал °
    out = re.sub(
        r"\^\{?([0-9n]{1,3})\}?",
        lambda match: match.group(1).translate(_SUPERSCRIPT),
        out,
    )
    # Индексы: A_{1} и A_1 -> A₁
    out = re.sub(
        r"_\{?([0-9n]{1,3})\}?",
        lambda match: match.group(1).translate(_SUBSCRIPT),
        out,
    )
    for junk in (r"\left", r"\right", r"\,", r"\;", r"\!", r"\ ", r"\quad", r"\displaystyle"):
        out = out.replace(junk, " ")
    # Служебные фигурные скобки-группировки, доллары и оставшиеся крышки
    out = out.replace("{", "").replace("}", "")
    out = out.replace("$", "").replace("^", "")
    return re.sub(r"[ \t]{2,}", " ", out)


# --- Markdown от модели → разметка Telegram -------------------------------
_MD_FENCE_RE = re.compile(r"```([A-Za-z0-9+#.-]*)\n(.*?)```", re.DOTALL)
_MD_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_HEADING_RE = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]*(.+?)[ \t]*$")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__", re.DOTALL)
_MD_ITALIC_RE = re.compile(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)")
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_MD_BULLET_RE = re.compile(r"(?m)^[ \t]*[-*+][ \t]+")
_MD_MARKER_RE = re.compile(
    r"\*\*|^#{1,6}[ \t]|```|`[^`\n]+`|^[ \t]*[-*+][ \t]|\[[^\]\n]+\]\(https?://",
    re.MULTILINE,
)


def markdown_to_telegram(text: str) -> str:
    """Переводит markdown модели в теги Telegram. Работает только при явных маркерах."""
    if not text or not _MD_MARKER_RE.search(text):
        return text
    out = text
    out = _MD_FENCE_RE.sub(
        lambda match: "<pre><code>" + html.escape(match.group(2).strip()) + "</code></pre>",
        out,
    )
    out = _MD_CODE_RE.sub(lambda m: "<code>" + html.escape(m.group(1)) + "</code>", out)
    out = _MD_HEADING_RE.sub(lambda m: "<b>" + m.group(1) + "</b>", out)
    out = _MD_BOLD_RE.sub(lambda m: "<b>" + (m.group(1) or m.group(2)) + "</b>", out)
    out = _MD_ITALIC_RE.sub(lambda m: "<i>" + m.group(1) + "</i>", out)
    out = _MD_LINK_RE.sub(
        lambda m: '<a href="' + m.group(2) + '">' + m.group(1) + "</a>", out
    )
    out = _MD_BULLET_RE.sub("• ", out)
    return out
