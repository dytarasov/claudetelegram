"""HTML-виджеты Bot API 10.4: методы и шаблоны.

Наш aiogram 3.31 знает Bot API 10.3, а sendWidget и editMessageWidgetData
появились в 10.4. Сервер их уже понимает, поэтому методы описаны здесь так же,
как aiogram описывает свои (TelegramMethod): вызов `await bot(SendWidget(...))`
идёт через ту же сессию, с теми же исключениями TelegramBadRequest и
RetryAfter. После перехода на 3.32 эти классы заменяются штатными один к одному.

Виджет — самодостаточный HTML с инлайн CSS и JS. JS крутится в QuickJS, а не в
браузере: сети нет, картинки только data:/SVG, из форм только <button>. Лимит —
32768 байт HTML и 4096 после zlib. Шаблон здесь статичный, а данные приходят
отдельно в chat_data (до 1024 байт): так виджет обновляется правкой одних
данных, без нового сообщения и без пересборки HTML.
"""
from __future__ import annotations

from aiogram.methods.base import TelegramMethod
from aiogram.types import Message

WIDGET_HTML_LIMIT = 32768
WIDGET_ZLIB_LIMIT = 4096
CHAT_DATA_LIMIT = 1024


class SendWidget(TelegramMethod[Message]):
    """sendWidget: сообщение с HTML-виджетом. В проде — только личка."""

    __returning__ = Message
    __api_method__ = "sendWidget"

    chat_id: int
    html: str
    chat_data: str | None = None
    public_data: str | None = None
    width: int | None = None
    height: int | None = None
    allow_queries: bool | None = None
    disable_notification: bool | None = None


class EditMessageWidgetData(TelegramMethod[bool]):
    """editMessageWidgetData: новые данные виджета; запущенный виджет получает
    событие chatDataChanged и перерисовывается сам."""

    __returning__ = bool
    __api_method__ = "editMessageWidgetData"

    chat_id: int
    message_id: int
    chat_data: str | None = None
    public_data: str | None = None


class AnswerWidgetQuery(TelegramMethod[bool]):
    """answerWidgetQuery: ответ на TelegramWidget.request() — до 1024 байт,
    получает только спросивший виджет. Ответить надо за 15 секунд."""

    __returning__ = bool
    __api_method__ = "answerWidgetQuery"

    widget_query_id: str
    data: str | None = None
