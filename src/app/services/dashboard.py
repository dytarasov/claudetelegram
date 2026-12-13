"""Живой дашборд хозяина — HTML-виджет в личке, который обновляется сам.

Одно сообщение, а не поток: send() присылает виджет и запоминает его id в kv,
а цикл раз в dashboard_refresh_s правит у него только данные
(editMessageWidgetData). Виджет получает chatDataChanged и перерисовывается —
новых сообщений в чате не появляется. Новый send() заменяет старый дашборд
(старое сообщение удаляется), так что живой всегда ровно один.

Что внутри: ближайшие события из памяти (отсчёт считает сам виджет), дневник
эмоций за неделю и прогресс курса EQ.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest

from ..domain.ports import DiaryRepository, EventRepository, KeyValueRepository
from ..infrastructure.telegram.widgets import (DASHBOARD_HTML, EditMessageWidgetData,
                                               SendWidget, dashboard_data)
from ..settings import Settings
from .emotion_coach import EmotionCoach

log = logging.getLogger(__name__)

KV_MESSAGE = "dashboard:message_id"
EVENTS_AHEAD_DAYS = 60


class DashboardService:
    def __init__(self, bot: Bot, events: EventRepository, diary: DiaryRepository,
                 coach: EmotionCoach, kv: KeyValueRepository, settings: Settings) -> None:
        self._bot = bot
        self._events = events
        self._diary = diary
        self._coach = coach
        self._kv = kv
        self._s = settings

    def _owner(self) -> int | None:
        ids = self._s.allowed_user_ids
        return next(iter(ids)) if len(ids) == 1 else None

    async def _data(self, chat_id: int) -> str:
        now = datetime.now(self._s.tz)
        events = await self._events.between(now, now + timedelta(days=EVENTS_AHEAD_DAYS), limit=20)
        entries = await self._diary.recent(chat_id, limit=80)
        diary = [(e.asked_at, e.score) for e in entries if e.asked_at is not None]
        return dashboard_data(now, self._s.tz, [(e.title, e.happened_at) for e in events],
                              diary, await self._coach.progress())

    async def _message_id(self) -> int | None:
        raw = await self._kv.get(KV_MESSAGE)
        return int(raw) if raw and raw.isdigit() else None

    async def send(self) -> int | None:
        """Прислать свежий дашборд; прежний удалить. Возвращает id сообщения."""
        chat_id = self._owner()
        if chat_id is None:
            return None
        old = await self._message_id()
        msg = await self._bot(SendWidget(chat_id=chat_id, html=DASHBOARD_HTML,
                                         chat_data=await self._data(chat_id)))
        await self._kv.set(KV_MESSAGE, str(msg.message_id))
        if old and old != msg.message_id:
            with contextlib.suppress(Exception):
                await self._bot.delete_message(chat_id, old)
        return msg.message_id

    async def refresh(self) -> bool:
        """Обновить данные живого дашборда. False — дашборда нет или он удалён."""
        chat_id, message_id = self._owner(), await self._message_id()
        if chat_id is None or message_id is None:
            return False
        try:
            await self._bot(EditMessageWidgetData(chat_id=chat_id, message_id=message_id,
                                                  chat_data=await self._data(chat_id)))
            return True
        except TelegramBadRequest as exc:
            if "not modified" in str(exc):
                return True
            # Сообщение удалили руками — больше его не трогаем.
            log.info("dashboard: refresh failed (%s), forgetting message %s", exc, message_id)
            await self._kv.set(KV_MESSAGE, "")
            return False

    async def run_loop(self) -> None:
        while True:
            await asyncio.sleep(self._s.dashboard_refresh_s)
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — фоновая работа не роняет бота
                log.exception("dashboard: refresh failed")
