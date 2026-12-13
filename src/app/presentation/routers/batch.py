"""Склейка входящих в один ход — для всего, а не только для текста.

Зачем это понадобилось. Раньше склейка жила в text_router и работала только с
текстом. Всё остальное шло мимо: альбом из пяти фото превращался в пять ходов и
пять ответов, а пересланная пачка «видео + сообщение» — в два, причём отвечать
на первую часть бот начинал, не увидев второй. На этом уже погорели: человек
переслал приглашение на мероприятие 6 октября, написав «6 туда иду», и бот,
не дождавшись пересланного текста, прочитал «6» как шесть утра и поставил
напоминание не на ту дату.

Поэтому буфер здесь один и общий, а роутеры складывают в него куски любого
рода: текст, файл, расшифрованное голосовое.

Три вещи, которые делают склейку работающей на практике.

**Окно зависит от того, что пришло.** Обычный текст режется клиентом на куски с
паузой в доли секунды — здесь хватает базовой задержки. Пересылка же летит
пачкой с заметными промежутками, а альбом Telegram вообще отдаёт отдельными
апдейтами. Для них окно шире: лучше подождать лишнюю секунду, чем ответить на
половину мысли.

**Скачивание держит буфер.** Файл попадает в буфер только после загрузки, а
12 мегабайт видео качаются дольше любого разумного окна. Поэтому роутер файлов
объявляет о начале загрузки заранее: пока в чате есть незавершённые загрузки,
таймер не срабатывает, а переводится дальше.

**Порядок — по номеру сообщения, а не по времени прихода.** Части большой
пересылки приходят вперемешку: текст скачивать не надо, а видео надо, и оно
приезжает последним, хотя в переписке было первым.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from aiogram.types import Message

from ...domain.enums import TurnSource
from ...infrastructure.telegram.sender import MessageSender
from ...services.conversation import ConversationService
from .common import enqueue

log = logging.getLogger(__name__)

# Насколько ход получается «весомее» — при склейке разнородных кусков берём
# источник самого весомого: пересылка с видео и подписью это всё-таки файл.
_WEIGHT = {TurnSource.TEXT: 0, TurnSource.VOICE: 1, TurnSource.FILE: 2}


@dataclass(slots=True)
class Part:
    """Один кусок будущего хода."""

    message: Message
    text: str
    source: TurnSource = TurnSource.TEXT
    note: str | None = None

    @property
    def order(self) -> int:
        return getattr(self.message, "message_id", 0) or 0


@dataclass(slots=True)
class _Chat:
    """Состояние склейки по одному чату."""

    parts: list[Part] = field(default_factory=list)
    timer: asyncio.Task | None = None
    downloads: int = 0          # сколько файлов качается прямо сейчас


_CHATS: dict[int, _Chat] = {}

# Потолок ожидания загрузки. Нужен не ради скорости, а чтобы одна зависшая
# закачка не заперла чат навсегда: без него реплика человека просто никогда бы
# не дошла до сессии, причём молча.
MAX_DOWNLOAD_WAIT_S = 120.0


def window(message: Message, base: float) -> float:
    """Сколько ждать продолжения после этого сообщения.

    Числа подобраны по тому, как Telegram отдаёт пачки: альбом приходит почти
    подряд, пересылка нескольких сообщений — с паузами до пары секунд.
    """
    if getattr(message, "media_group_id", None):
        return max(base, 2.0)
    if getattr(message, "forward_origin", None) or getattr(message, "forward_date", None):
        return max(base, 3.0)
    return base


def downloading(chat_id: int) -> "Download":
    """Отметить, что в чате началась загрузка файла.

    Пока счётчик не обнулится, буфер не закрывается: иначе текст, пришедший
    вместе с тяжёлым видео, уехал бы в свой ход раньше, чем видео скачается.
    """
    return Download(chat_id)


class Download:
    """Контекст загрузки. Держит буфер открытым, пока файл едет."""

    __slots__ = ("_chat_id",)

    def __init__(self, chat_id: int) -> None:
        self._chat_id = chat_id

    def __enter__(self) -> "Download":
        _CHATS.setdefault(self._chat_id, _Chat()).downloads += 1
        return self

    def __exit__(self, *exc_info: object) -> None:
        state = _CHATS.get(self._chat_id)
        if state is not None:
            state.downloads = max(0, state.downloads - 1)


async def add(message: Message, conversation: ConversationService, sender: MessageSender,
              text: str, delay: float, *, source: TurnSource = TurnSource.TEXT,
              note: str | None = None) -> None:
    """Положить кусок в буфер и перезавести таймер дозакрытия."""
    chat_id = message.chat.id
    state = _CHATS.setdefault(chat_id, _Chat())
    state.parts.append(Part(message=message, text=text, source=source, note=note))

    if state.timer is not None and not state.timer.done():
        state.timer.cancel()
    state.timer = asyncio.create_task(
        _countdown(chat_id, window(message, delay), conversation, sender))


async def _countdown(chat_id: int, delay: float, conversation: ConversationService,
                     sender: MessageSender) -> None:
    try:
        await asyncio.sleep(delay)
        # Файл ещё качается — ждём его, а не отвечаем на половину пачки.
        # Проверяем в цикле, а не один раз: загрузок может быть несколько.
        waited = 0.0
        while (state := _CHATS.get(chat_id)) is not None and state.downloads > 0:
            if waited >= MAX_DOWNLOAD_WAIT_S:
                log.warning("batch: download still running after %.0fs, flushing anyway "
                            "chat=%s", waited, chat_id)
                break
            await asyncio.sleep(0.3)
            waited += 0.3
    except asyncio.CancelledError:
        return  # пришёл ещё кусок — этот таймер отменили, закроет следующий
    await flush(chat_id, conversation, sender)


async def flush(chat_id: int, conversation: ConversationService,
                sender: MessageSender) -> None:
    """Собрать накопленные куски в один ход."""
    state = _CHATS.get(chat_id)
    if state is None:
        return
    parts, state.parts = state.parts, []
    state.timer = None
    if not state.downloads and not parts:
        _CHATS.pop(chat_id, None)
    if not parts:
        return

    parts.sort(key=lambda p: p.order)
    text = "\n\n".join(p.text for p in parts if p.text.strip()).strip()
    if not text:
        return

    source = max((p.source for p in parts), key=lambda s: _WEIGHT.get(s, 0))
    notes = [p.note for p in parts if p.note]
    if len(parts) > 1:
        log.info("batch: merged %d parts into one turn chat=%s source=%s",
                 len(parts), chat_id, source)
    # Отвечаем на первый кусок — с него человек начал мысль.
    await enqueue(parts[0].message, conversation, sender, text,
                  source=source, note="\n".join(notes) if notes else None)


def pending(chat_id: int) -> int:
    """Сколько кусков ждёт склейки. Нужно тестам и диагностике."""
    state = _CHATS.get(chat_id)
    return len(state.parts) if state else 0


def reset() -> None:
    """Забыть всё. Только для тестов."""
    for state in _CHATS.values():
        if state.timer is not None and not state.timer.done():
            state.timer.cancel()
    _CHATS.clear()
