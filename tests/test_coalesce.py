"""Склейка входящих: куски одной мысли собираются в один ход.

Без Телеграма: кормим модуль поддельными сообщениями и проверяем поведение.

Отдельно проверяется то, на чём уже обожглись в бою. Человек переслал
приглашение на мероприятие («видео» плюс текстом), а перед этим написал
короткое «6 туда иду». Склейка умела работать только с текстом, файлы шли
мимо неё — бот ответил на первую часть, не увидев второй, и прочитал «6» как
шесть утра вместо шестого числа. Тесты ниже закрывают ровно эти случаи:
разнородные куски, альбом, пересылка и ожидание скачивания.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.domain.enums import TurnSource
from app.presentation.routers import batch


class FakeConv:
    def __init__(self):
        self.busy = False
        self.enqueued = []

    async def enqueue(self, request):
        self.enqueued.append(request)
        return len(self.enqueued)


class FakeSender:
    async def send(self, *a, **kw):
        pass


def _msg(chat, mid=1, *, text=None, media_group=None, forwarded=False):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat), from_user=SimpleNamespace(id=42),
        message_id=mid, text=text, media_group_id=media_group,
        forward_origin=SimpleNamespace(type="user") if forwarded else None,
        forward_date=1 if forwarded else None,
    )


@pytest.fixture(autouse=True)
def _clean():
    batch.reset()
    yield
    batch.reset()


async def test_two_pieces_coalesce_into_one_turn():
    conv, sender = FakeConv(), FakeSender()
    await batch.add(_msg(101, 1, text="Привет,"), conv, sender, "Привет,", 0.05)
    await asyncio.sleep(0.02)
    await batch.add(_msg(101, 2, text="как дела?"), conv, sender, "как дела?", 0.05)
    await asyncio.sleep(0.2)
    assert len(conv.enqueued) == 1
    assert conv.enqueued[0].text == "Привет,\n\nкак дела?"
    assert conv.enqueued[0].reply_to == 1   # ответ на первый кусок


async def test_single_message_still_goes():
    conv, sender = FakeConv(), FakeSender()
    await batch.add(_msg(102, 5, text="один"), conv, sender, "один", 0.05)
    await asyncio.sleep(0.15)
    assert [r.text for r in conv.enqueued] == ["один"]


async def test_gap_separates_into_two_turns():
    conv, sender = FakeConv(), FakeSender()
    await batch.add(_msg(103, 1, text="первый"), conv, sender, "первый", 0.05)
    await asyncio.sleep(0.15)   # пауза прошла — первый закрылся
    await batch.add(_msg(103, 2, text="второй"), conv, sender, "второй", 0.05)
    await asyncio.sleep(0.15)
    assert [r.text for r in conv.enqueued] == ["первый", "второй"]


async def test_file_and_text_become_one_turn():
    """Главная регрессия: файл и сопроводительный текст — одна мысль."""
    conv, sender = FakeConv(), FakeSender()
    await batch.add(_msg(104, 2, text=None), conv, sender, "Я прислал файл: /tmp/a.mp4",
                    0.05, source=TurnSource.FILE, note="<code>/tmp/a.mp4</code>")
    await batch.add(_msg(104, 3, text="6 туда иду"), conv, sender, "6 туда иду", 0.05)
    await asyncio.sleep(0.2)
    assert len(conv.enqueued) == 1
    request = conv.enqueued[0]
    assert "a.mp4" in request.text and "6 туда иду" in request.text
    # Источник берётся самый весомый: ход с файлом остаётся файловым.
    assert request.source is TurnSource.FILE


async def test_parts_are_ordered_by_message_id_not_arrival():
    """Видео качается дольше текста и приходит в буфер последним, хотя в
    переписке было первым. Порядок обязан восстановиться."""
    conv, sender = FakeConv(), FakeSender()
    await batch.add(_msg(105, 9, text="вторым"), conv, sender, "вторым", 0.05)
    await batch.add(_msg(105, 4, text=None), conv, sender, "первым",
                    0.05, source=TurnSource.FILE)
    await asyncio.sleep(0.2)
    assert conv.enqueued[0].text == "первым\n\nвторым"
    assert conv.enqueued[0].reply_to == 4


async def test_album_waits_longer_than_plain_text():
    """Альбом Telegram отдаёт отдельными апдейтами — окно должно расшириться."""
    assert batch.window(_msg(1, 1, media_group="g1"), 0.05) >= 2.0
    assert batch.window(_msg(1, 1, text="просто"), 0.05) == 0.05


async def test_forwarded_batch_waits_longer():
    assert batch.window(_msg(1, 1, forwarded=True), 0.05) >= 3.0


async def test_download_holds_the_buffer_open():
    """Пока файл качается, буфер не закрывается.

    Это тот самый случай: текст пришёл и его окно истекло, но видео ещё едет.
    Закрыться сейчас означало бы ответить на половину пересылки.
    """
    conv, sender = FakeConv(), FakeSender()
    with batch.downloading(106):
        await batch.add(_msg(106, 1, text="текст"), conv, sender, "текст", 0.05)
        await asyncio.sleep(0.2)
        assert conv.enqueued == []            # окно вышло, но загрузка держит
        await batch.add(_msg(106, 2, text=None), conv, sender, "файл",
                        0.05, source=TurnSource.FILE)
    await asyncio.sleep(0.5)
    assert len(conv.enqueued) == 1
    assert conv.enqueued[0].text == "текст\n\nфайл"


async def test_notes_from_all_parts_survive():
    conv, sender = FakeConv(), FakeSender()
    await batch.add(_msg(107, 1, text=None), conv, sender, "файл один",
                    0.05, source=TurnSource.FILE, note="путь-1")
    await batch.add(_msg(107, 2, text=None), conv, sender, "файл два",
                    0.05, source=TurnSource.FILE, note="путь-2")
    await asyncio.sleep(0.2)
    assert conv.enqueued[0].note == "путь-1\nпуть-2"


async def test_empty_parts_do_not_make_a_turn():
    conv, sender = FakeConv(), FakeSender()
    await batch.add(_msg(108, 1, text=""), conv, sender, "   ", 0.05)
    await asyncio.sleep(0.15)
    assert conv.enqueued == []


async def test_chats_do_not_mix():
    conv, sender = FakeConv(), FakeSender()
    await batch.add(_msg(201, 1, text="из первого"), conv, sender, "из первого", 0.05)
    await batch.add(_msg(202, 1, text="из второго"), conv, sender, "из второго", 0.05)
    await asyncio.sleep(0.2)
    assert {r.text for r in conv.enqueued} == {"из первого", "из второго"}
    assert {r.chat_id for r in conv.enqueued} == {201, 202}


async def test_stuck_download_cannot_wedge_the_chat(monkeypatch):
    """Зависшая загрузка не должна запирать чат навсегда.

    Без потолка ожидания реплика человека просто не дошла бы до сессии, и
    притом молча — худший вид поломки.
    """
    monkeypatch.setattr(batch, "MAX_DOWNLOAD_WAIT_S", 0.2)
    conv, sender = FakeConv(), FakeSender()
    hold = batch.downloading(109)
    hold.__enter__()                     # загрузка началась и не кончится
    try:
        await batch.add(_msg(109, 1, text="текст"), conv, sender, "текст", 0.05)
        await asyncio.sleep(0.9)
        assert [r.text for r in conv.enqueued] == ["текст"]
    finally:
        hold.__exit__()
