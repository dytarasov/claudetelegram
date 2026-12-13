"""Чистые функции отрисовки: данные → HTML для Telegram.

Ни одной сетевой операции, ни одного глобального объекта — поэтому всё это
проверяется обычными юнит-тестами и переиспользуется где угодно.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .formatting import TG_HARD_LIMIT, TG_LIMIT, esc

# Сколько последних инструментов показывать в «живом» сообщении: больше —
# и сообщение начинает прыгать, а Telegram ругается на частые правки.
MAX_LIVE_TOOLS = 6
LIVE_TEXT_TAIL = 1200
PACK_LIMIT = TG_LIMIT
# Как часто править живое сообщение ради одного таймера в строке статуса,
# когда содержимое не изменилось. Правка стоит запроса к Telegram и приближает
# флуд-контроль, а секундная точность таймера никому не нужна.
STATUS_INTERVAL = 15.0
# В финальном разборе подряд идущие вызовы инструментов сворачиваются в одну
# раскрываемую цитату, начиная с этого числа. Одну-две строки прятать незачем,
# а десять подряд перед ответом — это стена, за которой ответа не видно.
COLLAPSE_TOOLS_FROM = 3
# Сколько строк инструментов класть в одну цитату: цитата — один HTML-кусок, и
# pack() её не режет (а перерост рубит по символам, рискуя порвать тег), поэтому
# она обязана влезать в сообщение сама. Строка — до ~190 символов после
# экранирования (метка + 120 символов детали + теги), 12 строк — ~2300, запас
# от лимита куска в 3900 достаточный даже при пачке амперсандов.
TOOLS_PER_QUOTE = 12

# Подписи инструментов вместо иконок: строка «bash» читается однозначно, а
# набор картинок приходится расшифровывать каждый раз заново.
TOOL_LABELS = {
    "Bash": "bash", "Read": "read", "Write": "write", "Edit": "edit",
    "NotebookEdit": "notebook", "Glob": "glob", "Grep": "grep",
    "WebFetch": "fetch", "WebSearch": "search", "Task": "agent",
    "TodoWrite": "todo", "Skill": "skill", "Monitor": "monitor",
}
# Маркер строки инструмента. Треугольник, а не стрелка: читается как пункт
# списка действий, а не как «переход куда-то».
TOOL_MARK = "▸"
# Кадры живого индикатора в строке статуса: точки Брайля, по кадру на правку.
# Видно, что сообщение живое и обновляется, даже когда текст не меняется.
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def shorten(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def short_path(path: str) -> str:
    """Схлопнуть длинный путь до «…/родитель/файл».

    Абсолютные пути в репозитории тянутся на полстроки и читать в них нечего,
    кроме хвоста. Короткие (два сегмента и меньше) оставляем как есть — там
    обрезать нечего, а начальный слэш иногда важен.
    """
    parts = [p for p in str(path).split("/") if p]
    if len(parts) > 2:
        return "…/" + "/".join(parts[-2:])
    return path


def short_url(url: str) -> str:
    """Домен плюс усечённый хвост — без схемы и мусора запроса."""
    u = str(url).split("://", 1)[-1]
    u = u.split("?", 1)[0].rstrip("/")
    return u


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def fmt_duration(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec}с"
    if sec < 3600:
        return f"{sec // 60}м {sec % 60:02d}с"
    return f"{sec // 3600}ч {(sec % 3600) // 60:02d}м"


def _lines(text: str) -> int:
    return text.count("\n") + 1 if text else 0


def tool_detail(name: str, inp: dict) -> str:
    """Самое важное об одном вызове — одной строкой.

    Показываем то, что человек хочет увидеть: для Bash — команду, для Read —
    путь. Для правок — размер изменения (строки), для записи — объём: по ним
    видно масштаб действия, не раскрывая содержимого. Полный json был бы
    нечитаем и раздул бы сообщение.
    """
    if name == "Bash":
        return inp.get("command", "")
    if name == "Read":
        path = short_path(inp.get("file_path", ""))
        if inp.get("offset") or inp.get("limit"):
            start = int(inp.get("offset") or 1)
            end = start + int(inp.get("limit") or 0) - 1
            path += f":{start}–{end}" if inp.get("limit") else f":{start}…"
        return path
    if name == "Edit":
        delta = (f"  +{_lines(inp.get('new_string', ''))} −{_lines(inp.get('old_string', ''))}"
                 if inp.get("old_string") is not None else "")
        return short_path(inp.get("file_path", "")) + delta
    if name == "Write":
        size = len(inp.get("content", "") or "")
        return short_path(inp.get("file_path", "")) + (f"  {fmt_tokens(size)}" if size else "")
    if name == "NotebookEdit":
        return short_path(inp.get("notebook_path", inp.get("file_path", "")))
    if name in ("Glob", "Grep"):
        detail = inp.get("pattern", "")
        if inp.get("path"):
            detail += f"  ·  {short_path(inp['path'])}"
        return detail
    if name == "WebFetch":
        return short_url(inp.get("url", ""))
    if name == "WebSearch":
        return inp.get("query", "")
    if name == "Task":
        return inp.get("description", "")
    if name == "TodoWrite":
        return f"{len(inp.get('todos', []))} пунктов"
    if name == "Skill":
        return inp.get("skill", "")
    return json.dumps(inp, ensure_ascii=False)


def fmt_short(sec: float) -> str:
    """Длительность одного действия, компактно: 0.3с · 41с · 1м05с."""
    if sec < 10:
        return f"{sec:.1f}с"
    if sec < 60:
        return f"{int(sec)}с"
    return f"{int(sec) // 60}м{int(sec) % 60:02d}с"


def tool_html(name: str, inp: dict) -> str:
    """Строка инструмента без исхода — метка и деталь."""
    return tool_line(name, inp)


def tool_line(name: str, inp: dict, elapsed: float | None = None,
              running: bool = False, error: bool = False) -> str:
    """Строка живого сообщения: «▸ bash  cmd  12с…» — с исходом и временем.

    Бегущее действие помечено многоточием у таймера, упавшее — словом «ошибка».
    Так по живому сообщению видно не только что делается, но и что застряло.
    """
    label = TOOL_LABELS.get(name, name.lower())
    detail = shorten(tool_detail(name, inp), 120)
    body = f" <code>{esc(detail)}</code>" if detail else ""
    tail_bits = []
    if elapsed is not None and (running or elapsed >= 1):
        tail_bits.append(fmt_short(elapsed) + ("…" if running else ""))
    if error:
        tail_bits.append("ошибка")
    tail = f"  <i>{' · '.join(tail_bits)}</i>" if tail_bits else ""
    return f"{TOOL_MARK} <b>{esc(label)}</b>{body}{tail}"


@dataclass(slots=True)
class ToolRow:
    """Один вызов инструмента для финального разбора."""
    name: str
    inp: dict
    elapsed: float | None = None
    error: bool = False


def tools_header(rows: list[ToolRow]) -> str:
    """«12 действий · 48с · bash 5, read 4, edit 3 · 1 ошибка» — сводка, по
    которой свёрнутая цитата уже информативна, без раскрытия."""
    counts: dict[str, int] = {}
    for r in rows:
        label = TOOL_LABELS.get(r.name, r.name.lower())
        counts[label] = counts.get(label, 0) + 1
    total = sum(r.elapsed or 0 for r in rows)
    errors = sum(1 for r in rows if r.error)
    head = f"<b>{len(rows)} действий"
    if total >= 1:
        head += f" · {fmt_short(total)}"
    head += "</b>"
    by_kind = ", ".join(f"{k} {n}" for k, n in
                        sorted(counts.items(), key=lambda kv: -kv[1]))
    head += f"  <i>{esc(by_kind)}</i>"
    if errors:
        head += f"  <b>· {errors} {'ошибка' if errors == 1 else 'ошибок'}</b>"
    return head


def tools_table(rows: list[ToolRow]) -> str:
    """Таблица действий моноширинно, как трейс в терминале:

        bash     0.3с  ls -la src/
        edit           …/views.py  +3 −1
      ! bash      41с  pytest -q

    Колонки: флаг ошибки, метка, длительность, деталь. Деталь укорочена сильнее,
    чем в живой строке, — pre на телефоне переносит, и длинная команда
    размазала бы колонки.
    """
    out = []
    for r in rows:
        flag = "!" if r.error else " "
        label = TOOL_LABELS.get(r.name, r.name.lower())[:8]
        dur = fmt_short(r.elapsed) if r.elapsed is not None and r.elapsed >= 0.05 else ""
        detail = shorten(tool_detail(r.name, r.inp), 70)
        out.append(f"{flag} {label:<8}{dur:>6}  {detail}".rstrip())
    return "<pre>" + esc("\n".join(out)) + "</pre>"


def tools_block(rows: list[ToolRow]) -> list[str]:
    """Группа подряд идущих вызовов инструментов → HTML-куски для финала.

    Мало вызовов — строками как в живом сообщении. Много — сворачиваемая
    цитата: заголовок-сводка (число, время, по видам, ошибки) и таблица-трейс
    внутри. Свёрнутая занимает одну строку, ответ сразу под ней; кто хочет —
    раскроет касанием. Цитату pack() не режет, поэтому длинные серии рвём на
    несколько цитат сами.
    """
    if len(rows) < COLLAPSE_TOOLS_FROM:
        return [tool_line(r.name, r.inp, r.elapsed, error=r.error) for r in rows]
    out: list[str] = []
    for i in range(0, len(rows), TOOLS_PER_QUOTE):
        part = rows[i:i + TOOLS_PER_QUOTE]
        head = tools_header(rows) if i == 0 else "<b>… продолжение</b>"
        out.append(f"<blockquote expandable>{head}\n{tools_table(part)}</blockquote>")
    return out


def pack(pieces: list[str], limit: int = PACK_LIMIT) -> list[str]:
    """Склеить готовые HTML-куски в сообщения, не превышая лимит Telegram."""
    out: list[str] = []
    cur = ""
    for piece in pieces:
        if not piece:
            continue
        if len(piece) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.append(piece[:TG_HARD_LIMIT])
            continue
        candidate = f"{cur}\n\n{piece}" if cur else piece
        if len(candidate) > limit:
            out.append(cur)
            cur = piece
        else:
            cur = candidate
    if cur:
        out.append(cur)
    return out
