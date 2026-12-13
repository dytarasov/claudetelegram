"""Сабагент — своё живое сообщение; его события не попадают в основной ход.

Поток событий — как его реально шлёт claude 2.1.346 (снят вживую).
"""
from __future__ import annotations

import asyncio

from app.infrastructure.telegram import subagents
from app.infrastructure.telegram.views import TurnView
from app.settings import Settings

from test_streaming import FakeBot, FakeSender

AG = "toolu_AGENT"


def _view(sender) -> TurnView:
    s = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="1",
                 database_dsn="d", turn_show_activity=False, stream_answer=False)
    return TurnView(chat_id=1, sender=sender, settings=s,
                    context_usage=lambda: (1, 2), reply_to=None)


def _events():
    return [
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_use", "name": "Agent", "id": AG,
             "input": {"description": "Разобрать логи", "subagent_type": "general-purpose",
                       "prompt": "…"}}]}},
        {"type": "system", "subtype": "task_started", "tool_use_id": AG,
         "description": "Разобрать логи", "subagent_type": "general-purpose"},
        {"type": "user", "parent_tool_use_id": AG, "message": {"content": [
            {"type": "text", "text": "задание сабагенту"}]}},
        {"type": "system", "subtype": "task_progress", "tool_use_id": AG,
         "description": "Running ls", "last_tool_name": "Bash"},
        {"type": "assistant", "parent_tool_use_id": AG, "message": {"content": [
            {"type": "text", "text": "смотрю журнал"},
            {"type": "tool_use", "name": "Bash", "id": "toolu_B", "input": {"command": "ls /tmp"}}]}},
        {"type": "user", "parent_tool_use_id": AG, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_B", "content": "a\nb"}]}},
        {"type": "system", "subtype": "task_notification", "tool_use_id": AG,
         "status": "completed", "summary": "В журнале две ошибки."},
        {"type": "user", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_result", "tool_use_id": AG, "content": [{"type": "text", "text": "…"}]}]}},
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "text", "text": "Итог: две ошибки."}]}},
    ]


def test_subagent_gets_own_message_and_stays_out_of_answer(monkeypatch):
    monkeypatch.setattr(subagents, "EDIT_EVERY", 0.0)
    bot = FakeBot()
    sender = FakeSender(bot)
    view = _view(sender)

    async def run():
        for e in _events():
            await view.on_event(e)
        await view._board.close()
    asyncio.run(run())

    assert view.answer == "Итог: две ошибки."          # текст сабагента не утёк
    assert view.tools == ["Agent"]                     # его Bash — не в основном ходе
    panel = view._board.panels[AG]
    assert panel.status == "completed" and len(panel.steps) == 1
    assert panel.steps[0].finished is not None
    shown = bot.sent + sender.edits
    assert any("Сабагент" in t and "Разобрать логи" in t for t in shown)
    assert "готово" in shown[-1] and "две ошибки" in shown[-1]
    assert len(bot.sent) == 1                          # одно сообщение, дальше правки


def test_unfinished_subagent_marked_stopped():
    bot = FakeBot()
    view = _view(FakeSender(bot))

    async def run():
        for e in _events()[:4]:
            await view.on_event(e)
        await view._board.close(stopped=True)
    asyncio.run(run())
    assert view._board.panels[AG].status == "stopped"
