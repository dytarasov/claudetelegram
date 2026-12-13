"""Присутствие Сасси: когда он спит и когда он «в сети».

Сасси, который отвечает в четыре утра через десять секунд и круглые сутки
висит «в сети», — это бот. Поэтому он спит (окно — persona.rhythm), утром
отвечает на ночное вразброс, а после разговора выходит из сети.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from ...infrastructure.userbot.persona import (MORNING_NOTE, SLEEPY_NOTE, WAKE_WORDS, last_sleep,
                                               morning_delay_min)
from .env import Env, People

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Wake:
    """Что сон значит для этого ответа."""
    later: bool = False     # спит или ещё не дошла очередь утром — пусть подождёт непрочитанным
    note: str = ""          # подсказка модели: «разбудили», «только проснулся»
    night: bool = False     # сообщение пришло ночью — не считать «старым после простоя»


class Presence:
    def __init__(self, env: Env, people: People) -> None:
        self._env = env
        self._people = people
        # До какого момента Сасси «в сети» после разговора и когда последний
        # раз сказали Telegram «вышел».
        self.online_until = 0.0
        self._offline_at = 0.0

    # ---- сон ------------------------------------------------------------ #
    def last_sleep(self, now: datetime) -> tuple[datetime, datetime] | None:
        s = self._env.s
        if not s.sassy_sleep:
            return None
        return last_sleep(now, s.sassy_sleep_from, s.sassy_sleep_to, s.sassy_sleep_jitter_min)

    def asleep(self, now: datetime | None = None) -> tuple[bool, datetime | None]:
        """Спит ли сейчас и до скольки — для экрана и для «написать первым»."""
        now = now or datetime.now(self._env.tz)
        slept = self.last_sleep(now)
        if slept is None or not (slept[0] <= now < slept[1]):
            return False, None
        return True, slept[1]

    def wake(self, entity, incoming: list) -> Wake:
        """Спит — не читает: сообщение ждёт утра непрочитанным, как у живого
        человека. Разбудить может хозяин (его указания важнее сна) и семья —
        настойчивостью. Утром отвечает на ночное вразброс, и ночное не
        считается «старым после простоя»."""
        now = datetime.now(self._env.tz)
        slept = self.last_sleep(now)
        if slept is None:
            return Wake()
        start, end = slept
        if start <= now < end:
            return Wake(note=SLEEPY_NOTE) if self._wakes(entity, incoming) else Wake(later=True)
        at_night = any(start <= m.date.astimezone(self._env.tz) < end for m in incoming)
        if at_night and now < end + timedelta(hours=3):
            turn = end + timedelta(minutes=morning_delay_min(entity.id, end.date()))
            return Wake(later=now < turn, note=MORNING_NOTE, night=True)
        return Wake()

    def _wakes(self, entity, incoming: list) -> bool:
        """Разбудят ли его эти сообщения. Хозяина слышит всегда: указание,
        потерянное до утра, — поломка, а не характер. Семья будит
        настойчивостью. Незнакомцы ждут утра."""
        if self._people.is_owner(entity):
            return True
        if not self._people.is_family(entity):
            return False
        return len(incoming) >= 3 or any(WAKE_WORDS.search(getattr(m, "message", "") or "")
                                         for m in incoming)

    # ---- в сети --------------------------------------------------------- #
    async def online(self, client) -> None:
        """«В сети» — когда взял телефон и читает."""
        await self._status(client, offline=False)

    def touched(self) -> None:
        """Только что был разговор: побудет в сети ещё немного."""
        lo, hi = self._env.s.sassy_offline_after_s
        self.online_until = time.monotonic() + self._env.rng.uniform(lo, hi)
        self._offline_at = 0.0

    async def settle(self, client, busy: bool) -> None:
        """Выйти из сети, когда разговоры закончились.

        Без этого аккаунт висел «в сети» круглые сутки: клиент подключён и раз
        в несколько секунд читает список диалогов. Живой человек убирает
        телефон — у него «был(а) только что». Раз в пять минут повторяем:
        опрос диалогов мог снова сделать аккаунт «в сети».
        """
        now = time.monotonic()
        if busy or now < self.online_until:
            return
        if self._offline_at and now - self._offline_at < 300:
            return
        await self._status(client, offline=True)
        self._offline_at = now

    @staticmethod
    async def _status(client, offline: bool) -> None:
        try:
            from telethon import functions
            await client(functions.account.UpdateStatusRequest(offline=offline))
        except Exception:                                          # noqa: BLE001
            log.debug("sassy.presence: status update failed offline=%s", offline, exc_info=True)
