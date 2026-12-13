"""Живой дашборд-виджет: данные, лимиты, отправка и обновление.

Что проверяется:
  • chat_data: только будущие события по времени, средние дневника по дням с
    дырами (-1), счётчики ответов, укладывание в 1024 байта;
  • шаблон влезает в лимиты виджета (32768 байт и 4096 после zlib);
  • прогресс EQ считается по очереди круга;
  • send() запоминает id и удаляет прежний дашборд, refresh() правит данные,
    а удалённое сообщение забывается.
"""
from __future__ import annotations

import json
import zlib
from datetime import datetime, timedelta, timezone
from random import Random
from types import SimpleNamespace

from aiogram.exceptions import TelegramBadRequest

from app.infrastructure.telegram.widgets import (CHAT_DATA_LIMIT, DASHBOARD_HTML,
                                                 WIDGET_HTML_LIMIT, WIDGET_ZLIB_LIMIT,
                                                 EditMessageWidgetData, SendWidget,
                                                 dashboard_data, short_title)
from app.services.dashboard import KV_MESSAGE, DashboardService
from app.services.emotion_coach import KV_QUEUE, LESSONS, EmotionCoach

TZ = timezone(timedelta(hours=3))
NOW = datetime(2026, 11, 11, 20, 0, tzinfo=TZ)


class _Kv:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value


def test_template_fits_widget_limits():
    raw = DASHBOARD_HTML.encode()
    assert len(raw) <= WIDGET_HTML_LIMIT
    assert len(zlib.compress(raw, 9)) <= WIDGET_ZLIB_LIMIT


def test_data_keeps_future_events_in_order_and_diary_by_day():
    events = [("прошлое", NOW - timedelta(hours=1)),
              ("финал Acme", NOW + timedelta(days=8)),
              ("скоро", NOW + timedelta(hours=2))]
    diary = [(NOW - timedelta(hours=2), 8), (NOW - timedelta(hours=1), 6),   # сегодня: 7.0
             (NOW - timedelta(days=2), None),                                # пропуск
             (NOW - timedelta(days=30), 1)]                                  # вне окна
    out = json.loads(dashboard_data(NOW, TZ, events, diary, (5, 24)))
    assert [e[0] for e in out["ev"]] == ["Скоро", "Финал Acme"]
    assert out["d"][-1] == 7.0 and out["d"][-3] == -1 and len(out["d"]) == 7
    assert out["n"] == 2 and out["a"] == 3 and out["eq"] == [5, 24]


def test_data_fits_chat_data_limit():
    events = [("очень длинное название события " * 5, NOW + timedelta(days=i + 1))
              for i in range(10)]
    out = dashboard_data(NOW, TZ, events, [], (0, 24))
    assert len(out.encode()) <= CHAT_DATA_LIMIT and json.loads(out)["ev"]


async def test_coach_progress_counts_current_circle():
    kv = _Kv()
    coach = EmotionCoach(kv, SimpleNamespace(emotion_coach_ratio=1.0), rng=Random(1))
    assert await coach.progress() == (0, len(LESSONS))
    kv.data["emotion_coach:enabled"] = "1"
    await coach._next(); await coach._next()
    assert await coach.progress() == (2, len(LESSONS))
    assert KV_QUEUE in kv.data


class _Bot:
    def __init__(self):
        self.calls: list = []
        self.deleted: list = []
        self.edit_error: str | None = None
        self._mid = 100

    async def __call__(self, method):
        self.calls.append(method)
        if isinstance(method, SendWidget):
            self._mid += 1
            return SimpleNamespace(message_id=self._mid)
        if isinstance(method, EditMessageWidgetData) and self.edit_error:
            raise TelegramBadRequest(method=method, message=self.edit_error)
        return True

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)


class _Repo:
    def __init__(self, items=()):
        self.items = list(items)

    async def between(self, start, end, limit=50):
        return self.items

    async def recent(self, chat_id, limit=30):
        return self.items


def _service(bot, kv):
    s = SimpleNamespace(allowed_user_ids={1}, tz=TZ, dashboard_refresh_s=1)
    coach = EmotionCoach(kv, SimpleNamespace(emotion_coach_ratio=1.0), rng=Random(1))
    ev = _Repo([SimpleNamespace(title="финал", happened_at=datetime.now(TZ) + timedelta(days=3))])
    diary = _Repo([SimpleNamespace(asked_at=datetime.now(TZ), score=7)])
    return DashboardService(bot, ev, diary, coach, kv, s)


async def test_send_remembers_message_and_replaces_previous():
    bot, kv = _Bot(), _Kv()
    svc = _service(bot, kv)
    first = await svc.send()
    second = await svc.send()
    assert kv.data[KV_MESSAGE] == str(second) and bot.deleted == [first]
    sent = bot.calls[-1]
    assert sent.html == DASHBOARD_HTML and "Финал" in sent.chat_data


async def test_refresh_edits_data_and_forgets_deleted_message():
    bot, kv = _Bot(), _Kv()
    svc = _service(bot, kv)
    assert await svc.refresh() is False             # дашборда ещё нет
    await svc.send()
    assert await svc.refresh() is True
    assert isinstance(bot.calls[-1], EditMessageWidgetData)
    bot.edit_error = "Bad Request: message to edit not found"
    assert await svc.refresh() is False
    assert kv.data[KV_MESSAGE] == ""


def test_short_title_drops_date_and_tail():
    assert short_title("19.11.2026 финальный собес в Acme, 13:30 по Лондону") \
        == "Финальный собес в Acme"
    assert short_title("01.09 отдать 36к за дом") == "Отдать 36к за дом"
    assert short_title("Вылет 18.09 19:00 МСК") == "Вылет 18.09 19:00 МСК"   # точка внутри даты не режет
