"""Своё живое сообщение на каждого сабагента.

Сабагент (инструмент Agent) работает внутри хода, и его события приходят в
том же потоке, помеченные parent_tool_use_id = id вызова Agent. Раньше они
мешались с основным ходом: его действия попадали в общий список, а его текст —
в ответ человеку. Теперь у каждого сабагента одно сообщение, которое правится
по ходу: что поручено, какие действия он делает, хвост его мыслей вслух и,
в конце, итог — «готово за 1м 20с» и короткая выжимка его отчёта.

Источники событий (проверено на claude 2.1.346):
- system/task_started   — tool_use_id, description, subagent_type;
- system/task_progress  — description текущего шага, usage;
- assistant/user с parent_tool_use_id — его вызовы и результаты;
- system/task_notification — status и summary, когда закончил;
- tool_result основного потока с id вызова Agent — запасной сигнал конца.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Message

from .formatting import TG_HARD_LIMIT, esc, tail
from .render import SPINNER, fmt_duration, tool_line
from .sender import MessageSender

log = logging.getLogger(__name__)

AGENT_TOOLS = {"Agent", "Task"}
MAX_TOOLS = 8
TEXT_TAIL = 600
SUMMARY_TAIL = 900
EDIT_EVERY = 3.0      # сек между правками одного сообщения: их может быть несколько разом


@dataclass
class _Step:
    name: str
    inp: dict
    tool_id: str
    started: float
    finished: float | None = None
    error: bool = False


@dataclass
class Panel:
    tool_id: str
    title: str = "сабагент"
    kind: str = ""
    now_doing: str = ""
    started: float = field(default_factory=time.monotonic)
    steps: list[_Step] = field(default_factory=list)
    text: str = ""
    status: str = "running"      # running | completed | failed | stopped
    summary: str = ""
    finished: float | None = None
    msg: Message | None = None
    last_edit: float = 0.0
    last_html: str = ""
    frame: int = 0

    def html(self) -> str:
        now = time.monotonic()
        head = f"<b>Сабагент</b> · {esc(self.title)}"
        if self.kind and self.kind != "general-purpose":
            head += f" <i>({esc(self.kind)})</i>"
        lines = [head]
        if self.steps:
            lines.append("")
            if len(self.steps) > MAX_TOOLS:
                lines.append(f"<i>… ещё {len(self.steps) - MAX_TOOLS} действий выше</i>")
            for s in self.steps[-MAX_TOOLS:]:
                end = s.finished if s.finished is not None else now
                lines.append(tool_line(s.name, s.inp, end - s.started,
                                       running=s.finished is None, error=s.error))
        if self.status == "running":
            if self.text.strip():
                lines += ["", f"<i>{esc(tail(self.text.strip(), TEXT_TAIL))}</i>"]
            self.frame += 1
            doing = f" · {esc(self.now_doing)}" if self.now_doing else ""
            lines += ["", f"<i>{SPINNER[self.frame % len(SPINNER)]} работает "
                          f"{fmt_duration(now - self.started)}{doing}</i>"]
        else:
            took = fmt_duration((self.finished or now) - self.started)
            word = {"completed": "готово", "failed": "ошибка",
                    "stopped": "остановлен"}.get(self.status, self.status)
            lines += ["", f"<b>{word}</b> за {took} · действий: {len(self.steps)}"]
            if self.summary.strip():
                lines.append(f"<blockquote expandable>{esc(tail(self.summary.strip(), SUMMARY_TAIL))}"
                             "</blockquote>")
        return "\n".join(lines)[:TG_HARD_LIMIT]


class SubagentBoard:
    """Все сабагенты одного хода. Живёт внутри TurnView."""

    def __init__(self, sender: MessageSender, chat_id: int, reply_to: int | None = None) -> None:
        self._sender = sender
        self._chat = chat_id
        self._reply_to = reply_to
        self.panels: dict[str, Panel] = {}
        self._agent_calls: set[str] = set()

    # ---- маршрутизация -------------------------------------------------- #
    def note_agent_call(self, tool_id: str, inp: dict) -> None:
        """Основной ход вызвал Agent: панель заводим сразу, не ждём task_started."""
        if not tool_id:
            return
        self._agent_calls.add(tool_id)
        p = self.panels.setdefault(tool_id, Panel(tool_id))
        p.title = str(inp.get("description") or p.title)
        p.kind = str(inp.get("subagent_type") or p.kind)

    def owns(self, event: dict) -> bool:
        """Событие — сабагентское: его нельзя показывать как часть основного хода."""
        if event.get("parent_tool_use_id"):
            return True
        return (event.get("type") == "system"
                and event.get("subtype") in ("task_started", "task_progress",
                                             "task_notification", "task_updated"))

    async def on_event(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "system":
            tid = str(event.get("tool_use_id") or "")
            if not tid:
                return
            p = self.panels.setdefault(tid, Panel(tid))
            sub = event.get("subtype")
            if sub == "task_started":
                p.title = str(event.get("description") or p.title)
                p.kind = str(event.get("subagent_type") or p.kind)
            elif sub == "task_progress":
                p.now_doing = str(event.get("description") or "")[:80]
            elif sub == "task_notification":
                p.status = {"completed": "completed", "failed": "failed",
                            "killed": "stopped", "stopped": "stopped"}.get(
                    str(event.get("status") or "completed"), "completed")
                p.summary = str(event.get("summary") or p.summary)
                p.finished = time.monotonic()
                await self._push(p, force=True)
                return
            await self._push(p)
            return

        tid = str(event.get("parent_tool_use_id") or "")
        if not tid or etype == "stream_event":
            return
        p = self.panels.setdefault(tid, Panel(tid))
        content = (event.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        if etype == "assistant":
            for b in content:
                if b.get("type") == "tool_use":
                    p.steps.append(_Step(b.get("name", "?"), b.get("input") or {},
                                         str(b.get("id") or ""), time.monotonic()))
                elif b.get("type") == "text" and b.get("text", "").strip():
                    p.text = b["text"]
        elif etype == "user":
            for b in content:
                if b.get("type") != "tool_result":
                    continue
                for s in reversed(p.steps):
                    if s.tool_id == str(b.get("tool_use_id") or ""):
                        s.finished, s.error = time.monotonic(), bool(b.get("is_error"))
                        break
        await self._push(p)

    async def on_main_result(self, block: dict) -> None:
        """tool_result вызова Agent в основном потоке — сабагент точно закончил."""
        tid = str(block.get("tool_use_id") or "")
        p = self.panels.get(tid)
        if p is None or p.status != "running":
            return
        p.status = "failed" if block.get("is_error") else "completed"
        p.finished = time.monotonic()
        if not p.summary:
            p.summary = _result_text(block.get("content"))
        await self._push(p, force=True)

    async def close(self, stopped: bool = False) -> None:
        """Конец хода: недоделанные помечаем и дорисовываем всех."""
        for p in self.panels.values():
            if p.status == "running":
                p.status = "stopped" if stopped else "completed"
                p.finished = time.monotonic()
            await self._push(p, force=True)

    # ---- отрисовка ------------------------------------------------------ #
    async def _push(self, p: Panel, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - p.last_edit < EDIT_EVERY:
            return
        html = p.html()
        if html == p.last_html:
            return
        p.last_edit = now
        try:
            if p.msg is None:
                p.msg = await self._send(html)
            else:
                await self._sender.edit(self._chat, p.msg.message_id, html)
            p.last_html = html
        except TelegramRetryAfter as exc:
            p.last_edit = now + exc.retry_after
        except Exception:  # noqa: BLE001 — панель не должна ронять ход
            log.warning("subagent: правка сообщения не удалась", exc_info=True)

    async def _send(self, html: str) -> Message | None:
        try:
            return await self._sender.bot.send_message(
                self._chat, html, reply_to_message_id=self._reply_to,
                disable_notification=True)
        except TelegramBadRequest:
            return await self._sender.bot.send_message(
                self._chat, html, parse_mode=None, disable_notification=True)


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text") or "") for c in content
                         if isinstance(c, dict) and c.get("type") == "text")
    return ""
