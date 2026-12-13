"""Колбэки из виджетов (widget_query, Bot API 10.4) — до перехода на aiogram 3.32.

Виджет зовёт TelegramWidget.request("данные") — бот получает апдейт
widget_query и обязан ответить answerWidgetQuery за 15 секунд. Наш aiogram 3.31
этот тип апдейта не знает: разбирает его в Update с полем в model_extra, а в
_listen_update бросает «unknown update type». Outer-middleware на update
срабатывает раньше этого места — здесь мы и перехватываем запрос, отвечаем и
дальше его не пускаем.

Кто отвечает — решает реестр WidgetQueries: префикс данных → обработчик
(например «n:» → свой обработчик). Отвечаем только разрешённым пользователям; на
чужой запрос уходит пустой ответ, чтобы виджет не ждал 15 секунд.

После перехода на aiogram 3.32 это заменяется обычным хэндлером
router.widget_query() один к одному.
"""
from __future__ import annotations

import logging
from typing import Awaitable, Callable

from aiogram import BaseMiddleware

from ...infrastructure.telegram.widgets import AnswerWidgetQuery

log = logging.getLogger(__name__)

Handler = Callable[[str, int], Awaitable[str | None]]


class WidgetQueries:
    """Реестр ответчиков на запросы виджетов по префиксу данных."""

    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def register(self, prefix: str, handler: Handler) -> None:
        self._handlers[prefix] = handler

    async def resolve(self, data: str, user_id: int) -> str | None:
        for prefix, handler in self._handlers.items():
            if data.startswith(prefix):
                return await handler(data[len(prefix):], user_id)
        return None


class WidgetQueryMiddleware(BaseMiddleware):
    def __init__(self, queries: WidgetQueries, allowed: set[int]) -> None:
        self._queries = queries
        self._allowed = allowed

    async def __call__(self, handler, event, data: dict):
        extra = getattr(event, "model_extra", None) or {}
        query = extra.get("widget_query")
        if not isinstance(query, dict):
            return await handler(event, data)
        user_id = (query.get("from") or {}).get("id")
        answer = None
        if user_id in self._allowed:
            try:
                answer = await self._queries.resolve(str(query.get("data") or ""), user_id)
            except Exception:  # noqa: BLE001 — сбой ответчика не должен вешать виджет
                log.exception("widget query failed")
        try:
            await data["bot"](AnswerWidgetQuery(widget_query_id=str(query["id"]), data=answer))
        except Exception as exc:  # noqa: BLE001
            log.warning("answerWidgetQuery failed: %s", exc)
        return None
