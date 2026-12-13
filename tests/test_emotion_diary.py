"""Дневник эмоций: планировщик пингов, разбор ожидания причины, клавиатура.

Логику времени проверяем на чистых функциях (pick_times) и на tick с
подставным «сегодняшним» планом — так тест не зависит от того, в котором часу
его запустили, кроме отключённых тут тихих часов.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from random import Random
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.domain.models import DiaryEntry
from app.services.emotion_diary import EmotionDiary, KV_SCHEDULE, pick_times

TZ = ZoneInfo("Europe/Moscow")


def _settings(**over):
    base = dict(
        allowed_user_ids={123}, tz=TZ, emotion_diary_tick_s=60,
        emotion_diary_window=(11, 23), emotion_diary_count=5,
        # Тихие часы отключены (lo == hi → окно пустое): тест не должен зависеть
        # от времени суток своего запуска.
        quiet_hours_from=0, quiet_hours_to=0,
    )
    base.update(over)
    return SimpleNamespace(**base)


class _FakeKv:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value

    async def all(self):
        return dict(self.data)


class _FakeDiary:
    def __init__(self):
        self.entries: list[DiaryEntry] = []

    async def add(self, entry: DiaryEntry) -> DiaryEntry:
        entry.id = len(self.entries) + 1
        self.entries.append(entry)
        return entry


class _FakeSender:
    def __init__(self):
        self.sent: list[tuple] = []

    async def send(self, chat_id, html, **kw):
        self.sent.append((chat_id, html, kw))
        return SimpleNamespace(message_id=len(self.sent))


# --- чистые функции --------------------------------------------------------- #
def test_pick_times_spread_and_in_window():
    midnight = datetime(2026, 10, 21, tzinfo=TZ)
    times = pick_times(midnight, 11, 23, 5, Random(1))
    assert len(times) == 5
    assert times == sorted(times)
    hours = [datetime.fromtimestamp(t, TZ).hour + datetime.fromtimestamp(t, TZ).minute / 60
             for t in times]
    assert all(11 <= h < 23 for h in hours), hours
    # Разнесены: между соседними пингами есть ощутимый зазор, не кучкуются.
    gaps = [b - a for a, b in zip(hours, hours[1:])]
    assert all(g > 0.3 for g in gaps), gaps


def test_pick_times_is_deterministic_per_seed():
    midnight = datetime(2026, 10, 21, tzinfo=TZ)
    assert pick_times(midnight, 11, 23, 5, Random(7)) == pick_times(midnight, 11, 23, 5, Random(7))


def test_keyboard_covers_0_to_10():
    kb = EmotionDiary.keyboard(7)
    data = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert data == [f"diary:7:{n}" for n in range(11)]
    # Три ряда 4/4/3 — ровнее сплошной строки из одиннадцати.
    assert [len(r) for r in kb.inline_keyboard] == [4, 4, 3]


# --- tick ------------------------------------------------------------------- #
def _service(settings, kv, diary, sender):
    return EmotionDiary(diary, kv, sender, settings, rng=Random(1))


async def test_tick_fires_due_ping():
    kv, diary, sender = _FakeKv(), _FakeDiary(), _FakeSender()
    svc = _service(_settings(), kv, diary, sender)
    # Подставной план на сегодня: один пинг, срок которого уже наступил.
    now = datetime.now(TZ)
    kv.data[KV_SCHEDULE] = json.dumps({
        "day": now.strftime("%Y-%m-%d"),
        "times": [(now - timedelta(minutes=1)).timestamp()],
        "fired": [False],
    })
    assert await svc.tick() is True
    assert len(sender.sent) == 1
    assert len(diary.entries) == 1 and diary.entries[0].score is None
    # Помечен выстрелившим — второй тик уже ничего не шлёт.
    assert json.loads(kv.data[KV_SCHEDULE])["fired"] == [True]
    assert await svc.tick() is False
    assert len(sender.sent) == 1


async def test_tick_skips_future_ping():
    kv, diary, sender = _FakeKv(), _FakeDiary(), _FakeSender()
    svc = _service(_settings(), kv, diary, sender)
    now = datetime.now(TZ)
    kv.data[KV_SCHEDULE] = json.dumps({
        "day": now.strftime("%Y-%m-%d"),
        "times": [(now + timedelta(hours=1)).timestamp()],
        "fired": [False],
    })
    assert await svc.tick() is False
    assert sender.sent == []


async def test_tick_needs_single_owner():
    kv, diary, sender = _FakeKv(), _FakeDiary(), _FakeSender()
    svc = _service(_settings(allowed_user_ids={1, 2}), kv, diary, sender)
    assert await svc.tick() is False
    assert sender.sent == []


async def test_plan_marks_past_slots_fired_on_fresh_day():
    """Старт в середине дня не должен выплюнуть пачку за всё прошедшее утро."""
    kv, diary, sender = _FakeKv(), _FakeDiary(), _FakeSender()
    svc = _service(_settings(), kv, diary, sender)
    # Полдень: часть окна (11:00–12:00) уже позади, часть впереди.
    noon = datetime.now(TZ).replace(hour=12, minute=0, second=0, microsecond=0)
    plan = await svc._plan_for(noon)
    now_ts = noon.timestamp()
    for t, fired in zip(plan["times"], plan["fired"]):
        if t <= now_ts:
            assert fired, "прошедший слот обязан быть помечен выстрелившим"


async def test_diary_two_step_question_then_advice():
    from types import SimpleNamespace
    from app.domain.models import DiaryEntry
    from app.services.emotion_diary import save_feeling, save_note

    class Diary:
        def __init__(self):
            self.notes = {}

        async def set_note(self, entry_id, note):
            self.notes[entry_id] = note

        async def get(self, entry_id):
            return DiaryEntry(chat_id=1, id=entry_id, score=4)

    class Sender:
        def __init__(self):
            self.sent = []

        async def send(self, chat_id, html, **kw):
            self.sent.append(html)
            return SimpleNamespace(message_id=100 + len(self.sent))

    class Advisor:
        def __init__(self):
            self.kv, self.closed = {}, []

        async def question(self, score, note):
            return "Это больше грусть, тоска или усталость?"

        async def remember(self, chat_id, mid, entry_id, score, note, q):
            self.kv[mid] = {"e": entry_id, "s": score, "n": note, "q": q}

        async def pending(self, chat_id, mid):
            return self.kv.get(mid)

        async def close(self, chat_id, mid):
            self.closed.append(mid)

        async def advise(self, item, answer):
            self.got = (item["n"], answer)
            return "Грусть — позвони близкому"

    diary, sender, advisor = Diary(), Sender(), Advisor()
    assert await save_note(diary, sender, 1, 7, "хочется домой", advisor)
    assert "грусть, тоска" in sender.sent[-1] and 102 in advisor.kv       # шаг 1: вопрос
    item = await advisor.pending(1, 102)
    assert await save_feeling(diary, sender, advisor, 1, 102, item, "тоска по своим")
    assert diary.notes[7] == "хочется домой\nЧувство: тоска по своим"
    assert advisor.got == ("хочется домой", "тоска по своим") and advisor.closed == [102]
    assert sender.sent[-1] == "Грусть — позвони близкому"
