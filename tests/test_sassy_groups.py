"""Сасси в группах: только где включено, отвечает, когда позвали, встревает
сам, молчит, когда нечего сказать, не флудит, про семью ни слова."""
from __future__ import annotations

from types import SimpleNamespace

from app.services.sassy.groups import HOURLY_CAP, REASON_GROUP

from test_sassy_chat import FakeTG, _chat, _m

GID = -100500


class GroupTG(FakeTG):
    """Группа среди диалогов: не личка, а is_group."""

    async def get_dialogs(self, limit=30):
        out = await super().get_dialogs(limit)
        for d in out:
            if d.entity.id == GID:
                d.is_user, d.is_group, d.name = False, True, "Мото чат"
        return out


def _group(msgs):
    entity = SimpleNamespace(id=GID, username="moto", title="Мото чат", first_name=None,
                             last_name=None, bot=False, is_self=False, deleted=False)
    return {GID: (entity, msgs)}


def _said(mid, text, who="Леонид", out=False, reply_to=None, mentioned=False):
    m = _m(mid, text, out=out)
    m.sender = SimpleNamespace(first_name=who, last_name=None, username=who.lower())
    m.mentioned = mentioned
    m.reply_to = SimpleNamespace(reply_to_msg_id=reply_to) if reply_to else None
    return m


def _setup(msgs, answer="ну да, я на туареге", kv=None):
    chat, tg, brain = _chat({})
    group_tg = GroupTG(_group(msgs))
    chat.env.client.tg = group_tg

    async def ask(session_id, system, prompt, model=None, images=None, peer=None):
        brain.calls.append((session_id, system, prompt))
        return answer, session_id or "g1"
    brain.ask = ask
    chat.env.rng.random = lambda: 0.0             # случай всегда «за»: проверяем правила
    return chat, group_tg, brain


async def _enable(chat, tg):
    await chat.groups.toggle(GID, "Мото чат")
    await chat.tick()              # первый проход только запоминает позицию


async def test_silent_where_not_enabled():
    chat, tg, brain = _setup([_said(1, "сасси, ты тут?")])
    await chat.tick()
    assert tg.sent == [] and brain.calls == []


async def test_no_announcement_just_talks_when_called():
    chat, tg, brain = _setup([_said(1, "привет всем")])
    await _enable(chat, tg)
    tg.chats[GID][1].append(_said(2, "сасси, ты на чём катаешь?"))
    await chat.tick()
    assert tg.sent == [(GID, "ну да, я на туареге")]
    assert chat.env.actions.rows[-1].reason == REASON_GROUP


async def test_answers_when_called_and_keeps_family_out():
    chat, tg, brain = _setup([_said(1, "привет всем")])
    await _enable(chat, tg)
    tg.chats[GID][1].append(_said(2, "сасси, где катаешь?"))
    await chat.tick()
    assert tg.sent[-1][1] == "ну да, я на туареге"
    system, prompt = brain.calls[-1][1], brain.calls[-1][2]
    assert "Мари" not in system.split("Как вести себя в группе")[0]
    assert "стоп игра" in system                  # группа предупреждена: игра с выходом
    assert "Тебя позвал" in prompt


async def test_not_called_means_mostly_silence_and_model_may_pass():
    chat, tg, brain = _setup([_said(1, "привет")], answer="[молчу]")
    await _enable(chat, tg)
    for i in range(2, 6):
        tg.chats[GID][1].append(_said(i, f"обсуждаем резину {i}", who="Павел"))
    await chat.tick()
    assert brain.calls and tg.sent == []          # модель сказала [молчу]


async def test_markers_of_private_chats_do_nothing_in_groups():
    chat, tg, brain = _setup([_said(1, "привет")],
                             answer="[запомнить: Леонид продаёт ерша] [настроение: злой] норм",
                             )
    await _enable(chat, tg)
    tg.chats[GID][1].append(_said(2, "сасси, глянь", mentioned=True))
    await chat.tick()
    assert tg.sent[-1][1] == "норм"


async def test_hourly_cap():
    chat, tg, brain = _setup([_said(1, "привет")])
    await _enable(chat, tg)
    for i in range(20):
        tg.chats[GID][1].append(_said(100 + i * 2, "сасси!"))
        chat.groups._last_spoke.clear()
        await chat.tick()
    assert len(tg.sent) == HOURLY_CAP


async def test_chimes_in_when_talk_goes_one_message_at_a_time():
    """Ход запускается почти на каждое сообщение — разговор считаем с его
    последней реплики, а не «новое с прошлого хода» (иначе молчал вечно)."""
    chat, tg, brain = _setup([_said(1, "привет")], answer="я бы в воскресенье поехал")
    await _enable(chat, tg)
    for i in range(2, 7):
        tg.chats[GID][1].append(_said(i, f"кто в выходные катать {i}", who="Павел"))
        await chat.tick()
    assert tg.sent and tg.sent[0][1] == "я бы в воскресенье поехал"
