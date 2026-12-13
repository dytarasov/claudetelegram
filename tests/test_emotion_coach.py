"""Прокачка EQ: гейт подмешивания, ротация без повторов, повтор вопроса.

Содержание уроков не проверяем (это текст), проверяем механику: доля срабатывает
по броску, круг проходит без повторов и перемешивается заново, устаревший ключ в
очереди не роняет выбор.
"""
from __future__ import annotations

from random import Random
from types import SimpleNamespace

import pytest

from app.services.emotion_coach import (
    KV_QUEUE, LESSONS, EmotionCoach, lesson_by_key,
)


class _FakeKv:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value


def _coach(ratio=1.0, seed=1):
    return EmotionCoach(_FakeKv(), SimpleNamespace(emotion_coach_ratio=ratio),
                        rng=Random(seed))


async def _picks(coach, n):
    return [await coach.maybe_pick() for _ in range(n)]


async def test_disabled_never_picks():
    c = _coach(ratio=1.0)
    await c.toggle()  # 1 -> 0
    assert await c.enabled() is False
    assert all(p is None for p in await _picks(c, 20))


async def test_ratio_zero_never_picks():
    c = _coach(ratio=0.0)
    assert all(p is None for p in await _picks(c, 20))


async def test_ratio_one_always_picks():
    c = _coach(ratio=1.0)
    assert all(p is not None for p in await _picks(c, 10))


async def test_full_cycle_no_repeats_then_reshuffles():
    c = _coach(ratio=1.0)
    n = len(LESSONS)
    first = [(await c.maybe_pick()).key for _ in range(n)]
    # Первый круг покрывает все уроки ровно по разу — без повторов.
    assert sorted(first) == sorted(lesson.key for lesson in LESSONS)
    assert len(set(first)) == n
    # Следующий круг снова покрывает всё (перемешался заново), не застревает.
    second = [(await c.maybe_pick()).key for _ in range(n)]
    assert sorted(second) == sorted(lesson.key for lesson in LESSONS)


async def test_stale_queue_key_is_skipped():
    c = _coach(ratio=1.0)
    # В очереди один несуществующий ключ — выбор не падает, а мешает круг заново.
    c._kv.data[KV_QUEUE] = '["no_such_lesson"]'
    lesson = await c.maybe_pick()
    assert lesson is not None and lesson.key in {l.key for l in LESSONS}


async def test_lesson_by_key_roundtrip():
    key = LESSONS[0].key
    assert lesson_by_key(key) is LESSONS[0]
    assert lesson_by_key(None) is None
    assert lesson_by_key("missing") is None


def test_render_contains_question():
    lesson = LESSONS[0]
    assert lesson.question in EmotionCoach.render_ping(lesson)
    assert lesson.question in EmotionCoach.render_question(lesson)
    assert lesson.label in EmotionCoach.render_ping(lesson)
