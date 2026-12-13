"""Отрисовка одного хода разговора в Telegram.

Задача вьюхи: пока claude работает — держать одно «живое» сообщение, которое
обновляется не чаще раза в EDIT_INTERVAL секунд (иначе Telegram начнёт
отбиваться 429); когда ход закончен — заменить его аккуратным разбором:
серии действий инструментов свёрнуты в раскрываемые цитаты, текст ответа —
на виду, футер со временем, числом действий и заполненностью контекста.

Почему это инфраструктура, а не сервис: вьюха ничего не решает. Она получает
поток событий и превращает его в сообщения. Решение «делать ход, писать в
журнал, поднимать упавший процесс» принимает ConversationService.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Message

from ...settings import Settings
from . import answer_widgets, ui
from .formatting import TG_HARD_LIMIT, esc, hold_open_table, tail, to_rich_markdown, to_telegram_chunks
from .render import (LIVE_TEXT_TAIL, MAX_LIVE_TOOLS, PACK_LIMIT, SPINNER,
                     STATUS_INTERVAL, ToolRow, fmt_duration, pack, tool_line,
                     tools_block)
from .sender import MessageSender
from .subagents import AGENT_TOOLS, SubagentBoard

log = logging.getLogger(__name__)


@dataclass
class Segment:
    """Кусок хода: либо текст ответа, либо вызов инструмента.

    У инструмента помним id вызова и время старта: по tool_result из потока
    находим сегмент, ставим время конца и флаг ошибки — так в живом сообщении
    видно, что бежит и что упало, а в финале — сколько заняло каждое действие.
    """

    kind: str  # "text" | "tool"
    text: str = ""
    name: str = ""
    inp: dict = field(default_factory=dict)
    tool_id: str = ""
    started: float = 0.0
    finished: float | None = None
    error: bool = False

    def elapsed(self, now: float) -> float | None:
        if not self.started:
            return None
        return (self.finished if self.finished is not None else now) - self.started

    @property
    def running(self) -> bool:
        return self.kind == "tool" and self.finished is None


class TurnView:
    def __init__(
        self,
        chat_id: int,
        sender: MessageSender,
        settings: Settings,
        context_usage: Callable[[], tuple[int, int]],
        reply_to: int | None = None,
    ) -> None:
        self.chat_id = chat_id
        self.reply_to = reply_to
        self._sender = sender
        self._s = settings
        self._context_usage = context_usage

        self.segments: list[Segment] = []
        self.live_text = ""
        self.thinking = False
        self.tool_count = 0
        self.msg: Message | None = None
        self.started = time.monotonic()
        self._last_edit = 0.0
        # Снимок содержимого (без строки статуса) и время последней правки,
        # вызванной только статусом. Нужно, чтобы не слать правку ради одного
        # изменившегося числа в таймере — см. refresh().
        self._last_content = ""
        self._last_status_edit = 0.0
        self._frame = 0
        self._closed = False
        # Режим стрима: "edit" | "draft" | "rich". draft_id должен быть
        # ненулевым и постоянным на весь ход — тогда Telegram анимирует
        # обновления драфта как одно живое сообщение. При первом же отказе
        # метода режим падает в "edit".
        self._mode = settings.stream_mode
        self.draft_id = int(self.started * 1000) % 2_000_000_000 or 1
        # Показывать ли живой ход и список инструментов (см. settings). Когда
        # выключено, хозяин видит только финальный ответ — без пузыря «работает»
        # и без перечня вызванных инструментов.
        self._show_activity = settings.turn_show_activity
        # Стрим одного текста ответа при выключенном живом ходе. Гаснет до
        # конца хода, если драфты не проходят.
        self._stream_answer = settings.stream_answer
        # У каждого сабагента своё живое сообщение (subagents.py).
        self._board = (SubagentBoard(sender, chat_id, reply_to)
                       if getattr(settings, "subagent_messages", True) else None)

    # ---- то, что видит сервис (порт TurnPresenter) ----------------------- #
    @property
    def tools(self) -> list[str]:
        return [s.name for s in self.segments if s.kind == "tool"]

    @property
    def answer(self) -> str:
        return "\n\n".join(s.text for s in self.segments if s.kind == "text").strip()

    async def start(self) -> None:
        """Показать «работаю» сразу, не дожидаясь первого события от модели.

        Если живой ход выключен (turn_show_activity) — ничего не шлём: хозяин
        увидит только финальный ответ из finish()."""
        if not self._show_activity:
            return
        await self.refresh(force=True)

    def close(self) -> None:
        """Прекратить трогать живое сообщение (ход оборвался с ошибкой)."""
        self._closed = True
        if self._board is not None and self._board.panels:
            # сабагенты оборванного хода не должны вечно «работать»
            asyncio.ensure_future(self._board.close(stopped=True))

    # ---- живая часть ----------------------------------------------------- #
    def _live_keyboard(self):
        """Кнопка «Прервать» висит на живом сообщении весь ход: отменить
        генерацию можно одним касанием, не набирая /stop. Тот же колбэк ui:stop,
        что и в меню, — мягкое прерывание с откатом на перезапуск процесса.
        Финальная правка сообщения в finish() уходит без клавиатуры и снимает её."""
        return ui.keyboard([ui.button("Прервать", "ui:stop", ui.DANGER)])

    def _live_content(self, timers: bool = True) -> str:
        """Содержимое живого сообщения без строки статуса: хвост действий и текста.

        timers=False — вариант для ключа сравнения: без таймера у бегущего
        действия. Иначе тикающие секунды делали бы содержимое «новым» на каждой
        правке и обходили дедуп — тот же флуд, что был у строки статуса.
        Таймер бегущего обновляется вместе со статусом, раз в STATUS_INTERVAL.
        """
        lines: list[str] = []
        now = time.monotonic()
        tools = [s for s in self.segments if s.kind == "tool"]
        for seg in tools[-MAX_LIVE_TOOLS:]:
            elapsed = seg.elapsed(now) if (timers or not seg.running) else None
            lines.append(tool_line(seg.name, seg.inp, elapsed,
                                   running=seg.running, error=seg.error))
        if len(tools) > MAX_LIVE_TOOLS:
            lines.insert(0, f"<i>… ещё {len(tools) - MAX_LIVE_TOOLS} действий выше</i>")

        texts = [s.text for s in self.segments if s.kind == "text"]
        if self.live_text:
            texts.append(self.live_text)
        body = "\n".join(t for t in texts if t.strip())
        if body:
            chunks = to_telegram_chunks(tail(body, LIVE_TEXT_TAIL))
            if lines:
                lines.append("")
            lines.append(chunks[-1] if chunks else "")
        return "\n".join(lines).strip()

    def _live_status(self) -> str:
        # Кадр меняется на каждую правку — сообщение заметно «дышит».
        self._frame += 1
        spin = SPINNER[self._frame % len(SPINNER)]
        word = "думает" if self.thinking else "работает"
        status = f"<i>{spin} {word}</i>"
        elapsed = time.monotonic() - self.started
        if elapsed > 10:
            status += f"  <i>{fmt_duration(elapsed)}</i>"
        return status

    def _live_html(self) -> str:
        content = self._live_content()
        status = self._live_status()
        return (f"{content}\n\n{status}" if content else status)[:TG_HARD_LIMIT]

    async def refresh(self, force: bool = False) -> None:
        # Живой ход выключен — не трогаем чат по ходу вовсе (ни пузыря, ни
        # стрима). Все вызовы refresh из обработчика событий становятся no-op.
        if self._closed:
            return
        if not self._show_activity:
            if self._stream_answer:
                await self._refresh_answer(force)
            return
        now = time.monotonic()
        draftish = self._mode in ("draft", "rich")
        # Драфты не бьются об лимит правок, поэтому их можно слать чаще.
        interval = self._s.draft_interval if draftish else self._s.edit_interval
        if not force and now - self._last_edit < interval:
            return

        # Правим только когда изменилось содержимое. Строка статуса с таймером
        # меняется каждую секунду, и если сравнивать всё сообщение целиком, то
        # во время долгого thinking каждая пауза edit_interval рождала правку
        # ради одного числа — это и есть тот флуд, на который Telegram отвечает
        # RetryAfter. Таймер обновляем отдельно и редко: раз в STATUS_INTERVAL.
        # Флаг thinking — часть ключа: смена «думает…» на «работает…» должна
        # уйти сразу, а не ждать планового обновления таймера.
        content = f"{int(self.thinking)}|{self._live_content(timers=False)}"
        content_changed = content != self._last_content
        status_stale = now - self._last_status_edit >= STATUS_INTERVAL
        if not force and not content_changed and not (status_stale and self.msg):
            return
        self._last_edit = now
        self._last_content = content
        self._last_status_edit = now
        payload = self._live_html()

        if draftish:
            send = (self._sender.draft_rich if self._mode == "rich"
                    else self._sender.draft)
            if await send(self.chat_id, self.draft_id, payload):
                return
            # Сервер драфт не принял — дальше живём правками. Сбрасываем снимок,
            # чтобы ближайшая правка точно ушла, а не отсеклась как «то же самое».
            self._mode = "edit"
            self._last_content = ""

        try:
            if self.msg is None:
                await self._send_live(payload)
            else:
                await self._sender.edit(self.chat_id, self.msg.message_id, payload,
                                        reply_markup=self._live_keyboard())
        except TelegramRetryAfter as exc:
            # Не спим в обработчике потока: просто отодвигаем следующую правку.
            # (sender.send здесь не годится именно поэтому — он на RetryAfter
            # спит, а мы стоим в обработчике событий claude и задерживать его
            # нельзя.)
            self._last_edit = now + exc.retry_after

    def _answer_markdown(self) -> str:
        """Текст ответа на сейчас: готовые куски и живой хвост, как markdown
        для rich-драфта. Незакрытый блок кода закрываем — иначе весь хвост
        партиала рисовался бы кодом до следующей дельты. Недописанную таблицу
        не показываем вовсе (hold_open_table)."""
        texts = [s.text for s in self.segments if s.kind == "text"]
        if self.live_text.strip():
            texts.append(self.live_text)
        md = to_rich_markdown(answer_widgets.strip_partial(
            "\n\n".join(t for t in texts if t.strip())))
        if md.count("```") % 2:
            md += "\n```"
        else:
            md = hold_open_table(md)
        return md

    async def _refresh_answer(self, force: bool) -> None:
        """Стрим только текста ответа (живой ход выключен): без статуса и
        инструментов. Пока модель молчит или работает инструментами — ничего не
        шлём: пузырь «работает» хозяин просил убрать."""
        now = time.monotonic()
        if not force and now - self._last_edit < self._s.draft_interval:
            return
        md = self._answer_markdown()
        if not md.strip() or md == self._last_content or len(md) > self._s.rich_answer_limit:
            return
        self._last_edit = now
        self._last_content = md
        if not await self._sender.draft_answer(self.chat_id, self.draft_id, md):
            self._stream_answer = False

    async def _send_live(self, payload: str) -> None:
        """Первое живое сообщение. Кривой HTML не должен ронять ход: партиал —
        самый вероятный кандидат на незакрытый тег, поэтому на BadRequest шлём
        то же без разметки. RetryAfter пробрасываем — его откладывает refresh()."""
        kw = dict(reply_to_message_id=self.reply_to, reply_markup=self._live_keyboard())
        try:
            self.msg = await self._sender.bot.send_message(self.chat_id, payload, **kw)
        except TelegramBadRequest as exc:
            log.warning("turn: live message rejected (%s), sending as plain text", exc)
            plain = re.sub(r"<[^>]+>", "", payload)[:TG_HARD_LIMIT]
            self.msg = await self._sender.bot.send_message(self.chat_id, plain,
                                                           parse_mode=None, **kw)

    # ---- события потока -------------------------------------------------- #
    async def on_event(self, event: dict) -> None:
        etype = event.get("type")

        # События сабагента — не часть основного хода: его действия не в общий
        # список, его текст не в ответ человеку. Показываем их отдельно.
        if event.get("parent_tool_use_id") or (self._board and self._board.owns(event)):
            if self._board is not None:
                try:
                    await self._board.on_event(event)
                except Exception:  # noqa: BLE001
                    log.warning("subagent: событие не разобрано", exc_info=True)
            return

        if etype == "stream_event":
            inner = event.get("event", {})
            itype = inner.get("type")
            if itype == "content_block_start":
                if inner.get("content_block", {}).get("type") == "thinking":
                    self.thinking = True
            elif itype == "content_block_delta":
                delta = inner.get("delta", {})
                if delta.get("type") == "text_delta":
                    self.thinking = False
                    self.live_text += delta.get("text", "")
                    await self.refresh()
                elif delta.get("type") == "thinking_delta":
                    self.thinking = True
                    await self.refresh()
            return

        if etype == "assistant":
            # Авторитетный снимок блока: живой хвост больше не нужен.
            self.live_text = ""
            self.thinking = False
            for block in event.get("message", {}).get("content", []):
                if block.get("type") == "text" and block.get("text", "").strip():
                    self.segments.append(Segment("text", text=block["text"]))
                elif block.get("type") == "tool_use":
                    self.tool_count += 1
                    if self._board is not None and block.get("name") in AGENT_TOOLS:
                        self._board.note_agent_call(str(block.get("id") or ""),
                                                    block.get("input") or {})
                    self.segments.append(
                        Segment("tool", name=block.get("name", "?"), inp=block.get("input") or {},
                                tool_id=str(block.get("id") or ""), started=time.monotonic())
                    )
            await self.refresh(force=True)
            return

        if etype == "user":
            # Результаты инструментов приходят «от пользователя» — так устроен
            # протокол. Нам из них нужны только id вызова и флаг ошибки.
            content = event.get("message", {}).get("content")
            if isinstance(content, list):
                touched = False
                for block in content:
                    if block.get("type") != "tool_result":
                        continue
                    seg = self._tool_by_id(str(block.get("tool_use_id") or ""))
                    if seg is not None:
                        seg.finished = time.monotonic()
                        seg.error = bool(block.get("is_error"))
                        touched = True
                        if self._board is not None and seg.name in AGENT_TOOLS:
                            await self._board.on_main_result(block)
                if touched:
                    await self.refresh()
            return

        if etype == "system" and event.get("subtype") == "compact_boundary":
            self.segments.append(Segment("text", text="\n_контекст свёрнут (compact)_\n"))

    def _tool_by_id(self, tool_id: str) -> Segment | None:
        if not tool_id:
            return None
        for seg in reversed(self.segments):
            if seg.kind == "tool" and seg.tool_id == tool_id:
                return seg
        return None

    # ---- финал ------------------------------------------------------------ #
    def _final_pieces(self, with_text: bool = True) -> list[str]:
        """Ход в HTML-кусках: серии инструментов свёрнуты, текст — как есть.

        Порядок хронологический: «текст, [12 действий], текст». Так видно, что
        модель сказала до и после работы, но сама работа не заслоняет ответ.
        """
        pieces: list[str] = []
        run: list[ToolRow] = []   # текущая серия подряд идущих инструментов
        now = time.monotonic()

        def flush_run() -> None:
            if run:
                pieces.extend(tools_block(run))
                run.clear()

        for seg in self.segments:
            if seg.kind == "tool":
                # Живой ход выключен — перечень инструментов в финал не идёт.
                if not self._show_activity:
                    continue
                # Незакрытый к финалу вызов — время до конца хода, честнее нуля.
                run.append(ToolRow(seg.name, seg.inp, seg.elapsed(now), seg.error))
            elif seg.text.strip():
                flush_run()
                if with_text:
                    pieces.extend(to_telegram_chunks(seg.text))
        flush_run()
        return pieces

    def _footer_lines(self, result: dict) -> list[str]:
        """Итог хода строками без разметки: время, число действий,
        заполненность контекста и пометка о прерывании или ошибке.

        Стоимости здесь нет намеренно: работа идёт по подписке, и цифра в
        долларах под каждым ответом — шум, а не информация. Она остаётся на
        экране сессии для тех редких случаев, когда её всё же хочется увидеть.
        """
        used, window = self._context_usage()
        bits = [fmt_duration(time.monotonic() - self.started)]
        if self.tool_count and self._show_activity:
            bits.append(f"действий {self.tool_count}")
        if window:
            bits.append(f"{ui.bar(used / window, 8)} {used / window * 100:.0f}%")
        lines = ["  ·  ".join(bits)]

        if window and used / window > 0.8:
            lines.append("контекст почти полон — пора свернуть")
        if result.get("subtype") == "error_during_execution":
            lines.insert(0, "ход прерван")
        elif result.get("is_error"):
            lines.insert(0, "ход завершился ошибкой")
        return lines

    def footer(self, result: dict) -> str:
        """Футер для HTML-финала: каждая строка курсивом."""
        return "\n".join(f"<i>{esc(line)}</i>" for line in self._footer_lines(result))

    def footer_md(self, result: dict) -> str:
        """Тот же футер для rich-финала: под разделителем, курсивом."""
        return "---\n\n" + "\n\n".join(f"_{line}_" for line in self._footer_lines(result))

    def _rich_final(self, answer: str) -> bool:
        """Уходит ли финал rich-сообщением.

        Только когда живой ход выключен: при включённом в финал идёт ещё и
        HTML-трейс инструментов и правится живое сообщение — это прежний путь.
        Слишком длинный ответ тоже идёт прежним путём (кусками и файлом).
        """
        return (self._s.rich_answers and not self._show_activity
                and bool(answer) and len(answer) <= self._s.rich_answer_limit)

    def _take_widgets(self) -> list[answer_widgets.WidgetSpec]:
        """Вырезать блоки виджетов из текста хода. При выключенных виджетах
        их данные остаются в ответе запасной таблицей — не теряются."""
        specs: list[answer_widgets.WidgetSpec] = []
        for seg in self.segments:
            if seg.kind == "text" and "```" in seg.text:
                seg.text, found = answer_widgets.extract(seg.text)
                specs += found
        if specs and not self._s.answer_widgets:
            extra = "\n\n".join(answer_widgets.fallback_markdown(w) for w in specs)
            self.segments.append(Segment("text", text=extra))
            return []
        return specs

    async def _send_widgets(self, specs: list[answer_widgets.WidgetSpec]) -> None:
        """Виджеты — следом за ответом. Не прошёл — те же данные таблицей."""
        for spec in specs:
            html = answer_widgets.build_html(spec)
            if html is not None and await self._sender.send_widget(self.chat_id, html):
                continue
            if spec.kind == "chart" and await self._send_chart_png(spec):
                continue
            md = answer_widgets.fallback_markdown(spec)
            if await self._sender.send_rich(self.chat_id, md) is None:
                await self._sender.send(self.chat_id, "\n".join(to_telegram_chunks(md)))

    async def _send_chart_png(self, spec: answer_widgets.WidgetSpec) -> bool:
        import os
        import tempfile
        from pathlib import Path
        fd, name = tempfile.mkstemp(suffix=".png", prefix="chart-")
        os.close(fd)
        path = Path(name)
        try:
            if not await asyncio.to_thread(answer_widgets.chart_png, spec, path):
                return False
            return await self._sender.send_photo(self.chat_id, path) is not None
        except Exception:  # noqa: BLE001
            log.warning("график картинкой не ушёл", exc_info=True)
            return False
        finally:
            path.unlink(missing_ok=True)

    async def finish(self, result: dict) -> None:
        self._closed = True
        if self._board is not None:
            await self._board.close(stopped=bool(result.get("is_error")))
        # Ход прервали посреди текста («Стоп»): недописанный хвост ещё не стал
        # куском — без этого он пропал бы из финала, хотя человек его видел.
        if self.live_text.strip():
            self.segments.append(Segment("text", text=self.live_text))
            self.live_text = ""
        specs = self._take_widgets()
        await self._deliver(result, has_widgets=bool(specs))
        await self._send_widgets(specs)

    async def _deliver(self, result: dict, has_widgets: bool = False) -> None:
        answer = self.answer

        if self._rich_final(answer):
            md = to_rich_markdown(answer) + "\n\n" + self.footer_md(result)
            if await self._sender.send_rich(self.chat_id, md) is not None:
                return
            # Rich не прошёл — тот же ответ уходит HTML-ом ниже, не теряем ход.

        # Совсем длинный ответ читать в чате мучительно — отдаём файлом,
        # а в чате оставляем только цепочку действий.
        as_file = len(answer) > self._s.file_fallback_chars
        pieces = self._final_pieces(with_text=not as_file)
        if as_file:
            pieces.append("<i>ответ длинный — целиком в файле ниже</i>")
        if not pieces and not has_widgets:
            pieces = ["<i>(ответа нет)</i>"]

        messages = pack(pieces)
        messages.append(self.footer(result))
        merged: list[str] = []
        for m in messages:  # футер лепим к последнему куску, если влезает
            if merged and len(merged[-1]) + len(m) + 2 <= PACK_LIMIT:
                merged[-1] += "\n\n" + m
            else:
                merged.append(m)

        first = True
        for text in merged:
            if first and self.msg is not None:
                # Правка живого сообщения может упереться во флуд-контроль
                # (TelegramRetryAfter) — особенно если стрим уже часто правил его.
                # Долбить правкой и уж тем более ронять из-за этого весь ход нельзя:
                # под флуд-контролем просто уходим обычным сообщением, а send()
                # сам переждёт retry_after. Иначе финал терялся как «Ошибка хода».
                edited = False
                try:
                    edited = await self._sender.edit(self.chat_id, self.msg.message_id, text)
                except TelegramRetryAfter:
                    edited = False
                if edited:
                    first = False
                    continue
            await self._sender.send(self.chat_id, text)
            first = False

        if as_file:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            await self._sender.send_text_file(self.chat_id, answer, f"answer-{stamp}.md")


class TurnViewFactory:
    """Создатель вьюх — реализация порта TurnPresenterFactory.

    Существует ради одного: ConversationService не должен ничего знать про
    Telegram. Он просит презентера на ход, а кто это будет — решает контейнер.
    """

    def __init__(self, sender: MessageSender, settings: Settings,
                 context_usage: Callable[[], tuple[int, int]]) -> None:
        self._sender = sender
        self._settings = settings
        self._context_usage = context_usage

    def create(self, chat_id: int, reply_to: int | None = None) -> TurnView:
        return TurnView(chat_id, self._sender, self._settings,
                        self._context_usage, reply_to)
