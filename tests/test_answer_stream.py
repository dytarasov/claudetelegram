"""Стрим ответа при выключенном живом ходе (этап 2 rich-обвязки).

Хозяин не хочет видеть пузырь «работает» и перечень инструментов, но хочет
видеть, как растёт ответ, и останавливать его кнопкой «Стоп». Проверяется:
  • по ходу летит только текст ответа rich-драфтом, сообщений в чат нет;
  • одинаковое содержимое повторно не шлётся, незакрытый ``` закрывается;
  • отказ драфта гасит стрим до конца хода, финал от этого не страдает;
  • после «Стоп» недописанный хвост попадает в финал;
  • событие остановки проходит авторизацию только из лички хозяина.
"""
from __future__ import annotations

from types import SimpleNamespace

from app.infrastructure.telegram.views import Segment, TurnView
from app.presentation.middlewares.auth import AuthMiddleware
from app.settings import Settings

from test_streaming import FakeBot, FakeSender


def _view(sender, **kw) -> TurnView:
    s = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="1",
                 database_dsn="d", turn_show_activity=False, **kw)
    return TurnView(chat_id=1, sender=sender, settings=s,
                    context_usage=lambda: (0, 200000), reply_to=None)


def _delta(text: str) -> dict:
    return {"type": "stream_event", "event": {"type": "content_block_delta",
            "delta": {"type": "text_delta", "text": text}}}


async def test_only_answer_text_is_streamed():
    bot = FakeBot(); sender = FakeSender(bot)
    view = _view(sender)
    await view.start()
    view.segments.append(Segment("tool", name="Bash", inp={"command": "ls"}))
    await view.on_event(_delta("Привет, **мир**"))
    assert bot.sent == [] and sender.edits == []
    assert sender.answer_drafts == [(view.draft_id, "Привет, **мир**")]


async def test_same_content_not_resent_and_open_fence_closed():
    sender = FakeSender(FakeBot())
    view = _view(sender, draft_interval=0)
    view.live_text = "код:\n```python\nprint(1)"
    await view.refresh(force=True)
    await view.refresh(force=True)
    assert len(sender.answer_drafts) == 1
    assert sender.answer_drafts[0][1].endswith("print(1)\n```")


async def test_silence_and_tools_send_nothing():
    sender = FakeSender(FakeBot())
    view = _view(sender)
    view.thinking = True
    await view.refresh(force=True)
    assert sender.answer_drafts == []


async def test_draft_failure_stops_stream_but_not_final():
    bot = FakeBot(); bot.draft_should_fail = True
    sender = FakeSender(bot)
    view = _view(sender, draft_interval=0)
    view.live_text = "раз"
    await view.refresh(force=True)
    view.live_text = "раз два"
    bot.draft_should_fail = False
    await view.refresh(force=True)
    assert sender.answer_drafts == []           # погас до конца хода
    view.segments.append(Segment("text", text="раз два"))
    view.live_text = ""
    await view.finish({})
    assert any("раз два" in m for m in bot.sent)


async def test_stream_can_be_switched_off():
    sender = FakeSender(FakeBot())
    view = _view(sender, stream_answer=False)
    view.live_text = "текст"
    await view.refresh(force=True)
    assert sender.answer_drafts == []


async def test_interrupted_tail_reaches_final():
    sender = FakeSender(FakeBot()); sender.rich_ok = True
    view = _view(sender)
    view.segments.append(Segment("text", text="первая часть"))
    view.live_text = "недописанн"
    await view.finish({"subtype": "error_during_execution"})
    md = sender.rich[0]
    assert "первая часть" in md and "недописанн" in md and "ход прерван" in md


async def _passes(update, chat) -> bool:
    called = []

    async def handler(event, data):
        called.append(True)

    await AuthMiddleware({1})(handler, update, {"event_from_user": None, "event_chat": chat})
    return bool(called)


async def test_stop_update_passes_auth_only_from_owner_private_chat():
    stop = SimpleNamespace(stopped_message_generation=object())
    other = SimpleNamespace(stopped_message_generation=None)
    owner = SimpleNamespace(id=1, type="private")
    assert await _passes(stop, owner)
    assert not await _passes(stop, SimpleNamespace(id=2, type="private"))
    assert not await _passes(stop, SimpleNamespace(id=1, type="group"))
    assert not await _passes(other, owner)
