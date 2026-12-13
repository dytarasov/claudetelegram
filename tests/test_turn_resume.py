"""Ход, оборванный рестартом, продолжается после подъёма.

Выкатка рестартует сервис посреди хода, который её запустил, — ответ человеку
не уходил, и он видел тишину. Метка хода лежит в kv; при старте недоделанный
ход ставится в очередь заново, но не старый и не по кругу.
"""
from __future__ import annotations

import asyncio
import json
import time

from app.domain.enums import TurnSource
from app.services.conversation import IN_FLIGHT_KEY, RESUME_MAX, ConversationService


class Kv:
    def __init__(self, data=None):
        self.data = dict(data or {})

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value


def _service(kv: Kv) -> ConversationService:
    return ConversationService(process=None, notifier=None, presenters=None,
                               turns=None, kv=kv, terms=None, settings=None)


def _mark(**over) -> str:
    data = {"chat_id": 7, "text": "ну и че там", "resumes": 0, "at": time.time()}
    data.update(over)
    return json.dumps(data, ensure_ascii=False)


def test_interrupted_turn_is_resumed_once():
    kv = Kv({IN_FLIGHT_KEY: _mark()})
    svc = _service(kv)
    assert asyncio.run(svc.resume_interrupted())
    assert kv.data[IN_FLIGHT_KEY] == ""
    req = svc._queue.get_nowait()
    assert req.chat_id == 7 and req.source is TurnSource.AGENT and req.resumes == 1
    assert "ну и че там" in req.text
    # Второй старт без нового хода ничего не продолжает.
    assert not asyncio.run(svc.resume_interrupted())


def test_stale_or_looping_turn_is_dropped():
    for mark in (_mark(at=time.time() - 3 * 3600), _mark(resumes=RESUME_MAX)):
        kv = Kv({IN_FLIGHT_KEY: mark})
        svc = _service(kv)
        assert not asyncio.run(svc.resume_interrupted())
        assert svc.queued == 0


def test_nothing_in_flight():
    assert not asyncio.run(_service(Kv()).resume_interrupted())
