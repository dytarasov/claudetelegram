"""Напоминания в айфон: формат VTODO и склейка «/remind» → CalDAV.

Сеть не трогаем: проверяем, что VTODO собран так, как его понимает iOS
(DUE в поясе человека, VALARM на момент срока, RRULE при повторе), и что
действие remind переводит фразу во время и зовёт создание — либо честно
возвращает «ещё раз», если время не разобрано или повтор не выразим.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.infrastructure.apple.caldav import CalDAVError, vtodo
from app.presentation.routers import actions
from app.services.when import Schedule
from app.settings import Settings

MSK = ZoneInfo("Europe/Moscow")


def _settings() -> Settings:
    return Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="1",
                    database_dsn="d")


def _buttons(screen):
    return [b.callback_data for row in screen[1].inline_keyboard for b in row]


def test_vtodo_carries_due_in_user_timezone_and_alarm():
    due = datetime(2026, 9, 17, 10, 0, tzinfo=MSK)
    body = vtodo("UID-1", "позвонить, бате", due, "Europe/Moscow")
    assert "DUE;TZID=Europe/Moscow:20260917T100000" in body
    assert "TRIGGER:PT0S" in body
    assert "SUMMARY:позвонить\\, бате" in body    # запятая экранирована по RFC 5545
    assert "RRULE" not in body
    assert body.endswith("END:VCALENDAR\r\n")


def test_vtodo_with_rrule_and_without_alarm():
    body = vtodo("UID-2", "отчёт", datetime(2026, 9, 17, 9, 0, tzinfo=MSK),
                 "Europe/Moscow", alarm=False, rrule="FREQ=DAILY")
    assert "RRULE:FREQ=DAILY" in body and "VALARM" not in body


class FakeParser:
    def __init__(self, schedule):
        self._s = schedule

    async def parse(self, text):
        return self._s


class FakeApple:
    def __init__(self, fail=False):
        self.created = []
        self.fail = fail

    async def create(self, text, due, alarm=True, rrule=None):
        if self.fail:
            raise CalDAVError("нет сети")
        self.created.append((text, due, rrule))
        return SimpleNamespace(text=text, due=due.astimezone(MSK), uid="U", url="u")


async def test_remind_pushes_to_iphone_and_confirms():
    at = datetime(2026, 9, 17, 7, 0, tzinfo=timezone.utc)   # 10:00 МСК
    apple = FakeApple()
    screen = await actions.remind("завтра в 10 позвонить", apple,
                                  FakeParser(Schedule(at=at, text="позвонить")), _settings())
    assert apple.created == [("позвонить", at, None)]
    text, _ = screen
    assert "Повесил на айфон" in text and "17.09 в 10:00" in text
    assert "ask:remind" in _buttons(screen)


async def test_remind_daily_becomes_rrule():
    at = datetime(2026, 9, 17, 6, 0, tzinfo=timezone.utc)
    apple = FakeApple()
    await actions.remind("каждый день в 9 отчёт", apple,
                         FakeParser(Schedule(at=at, repeat="daily", text="отчёт")), _settings())
    assert apple.created[0][2] == "FREQ=DAILY"


async def test_remind_unparsed_time_offers_retry_without_creating():
    apple = FakeApple()
    screen = await actions.remind("когда-нибудь", apple, FakeParser(None), _settings())
    assert apple.created == [] and "ask:remind" in _buttons(screen)


async def test_remind_unsupported_repeat_is_refused_honestly():
    at = datetime(2026, 9, 17, 6, 0, tzinfo=timezone.utc)
    apple = FakeApple()
    screen = await actions.remind("x", apple,
                                  FakeParser(Schedule(at=at, repeat="times:9,18", text="x")),
                                  _settings())
    assert apple.created == [] and "ask:remind" in _buttons(screen)


async def test_remind_reports_icloud_failure():
    at = datetime(2026, 9, 17, 6, 0, tzinfo=timezone.utc)
    screen = await actions.remind("x", FakeApple(fail=True),
                                  FakeParser(Schedule(at=at, text="x")), _settings())
    assert "Айфон не принял" in screen[0]


def test_bar_is_monospaced_blocks():
    from app.infrastructure.telegram.ui import bar
    assert bar(0.0) == "▱" * 10
    assert bar(0.25) == "▰▰▱▱▱▱▱▱▱▱"
    assert bar(1.0) == "▰" * 10
    assert bar(7.0) == "▰" * 10   # за границы не выходит
