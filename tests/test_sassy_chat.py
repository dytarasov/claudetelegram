"""Автоответ в переписке: кому отвечает, на что отвечает, что уходит.

Сеть и модель подменены. Проверяется поведение, которое легко сломать
незаметно: не отвечать на старое после простоя, не отвечать на свои же
сообщения, не отвечать при первом запуске на всю историю, упираться в потолок.
"""
from __future__ import annotations

import json

import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.sassy import SassyChat, as_line, clean_reply, parse_peers
from app.services.sassy.control import matches
from app.settings import Settings


def test_peers_from_settings():
    peers = parse_peers("@owner_username=Александр, хозяин;@partner_username=Мари, девушка Александра")
    assert [p.ref for p in peers] == ["@owner_username", "@partner_username"]
    assert peers[1].about == "Мари, девушка Александра"


def test_lines_for_model():
    incoming = SimpleNamespace(out=False, message="привет", photo=None, sticker=None)
    ours = SimpleNamespace(out=True, message="привет")
    sticker = SimpleNamespace(out=False, message="", sticker=True)
    assert as_line(incoming, "Мари") == "Мари: привет"
    assert as_line(ours, "Мари") == "Ты: привет"
    assert as_line(sticker, "Мари") == "Мари: [стикер]"
    numbered = SimpleNamespace(id=48, out=True, message="ага", reactions=SimpleNamespace(
        results=[SimpleNamespace(reaction=SimpleNamespace(emoticon="😂"), count=1,
                                 chosen_order=None)]))
    assert as_line(numbered, "Мари") == "#48 Ты: ага  (собеседник поставил 😂)"


def test_reply_is_cleaned_of_model_habits():
    assert clean_reply("Ты: привет") == "привет"
    assert clean_reply("«здарова»") == "здарова"


# --- проход ---------------------------------------------------------------- #
def _m(mid, text, out=False, minutes_ago=0.5):
    return SimpleNamespace(id=mid, message=text, out=out,
                           date=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))


def _user(uid, username=None, name="Мари", **flags):
    return SimpleNamespace(id=uid, username=username, first_name=name, last_name=None,
                           bot=flags.get("bot", False), is_self=False, deleted=False)


class FakeTG:
    def __init__(self, chats):
        # chats: {user_id: (entity, [messages])}
        self.chats = chats
        self.sent, self.read = [], []
        self.quotes, self.reactions = [], []
        self.status = []
        self.blocks = []

    async def download_media(self, msg, file=None, thumb=None):
        if file is bytes:
            return b"\xff\xd8\xff" + (b"thumb" if thumb is not None else b"jpeg")
        path = f"{file}.ogg"
        with open(path, "wb") as fh:
            fh.write(b"ogg")
        return path

    def unread(self, uid):
        _, msgs = self.chats[uid]
        return sum(1 for m in msgs if not m.out and not getattr(m, "seen", False))

    async def get_dialogs(self, limit=30):
        return [SimpleNamespace(entity=e, is_user=True, unread_count=self.unread(uid),
                                message=max(msgs, key=lambda m: m.id) if msgs else None)
                for uid, (e, msgs) in self.chats.items()]

    async def get_messages(self, entity, limit=None, min_id=0, offset_id=0, ids=None):
        _, msgs = self.chats[entity.id]
        if ids is not None:
            return [next((m for m in msgs if m.id == i), None) for i in ids]
        items = sorted((m for m in msgs if m.id > min_id and (not offset_id or m.id < offset_id)),
                       key=lambda m: -m.id)
        return items[:limit]

    async def get_entity(self, peer_id):
        return self.chats[peer_id][0]

    async def send_read_acknowledge(self, entity):
        self.read.append(entity.id)
        for m in self.chats[entity.id][1]:
            m.seen = True

    @contextlib.asynccontextmanager
    async def action(self, entity, kind):
        yield

    async def send_message(self, entity, text, reply_to=None):
        msgs = self.chats[entity.id][1]
        msg = _m(max(m.id for m in msgs) + 1, text, out=True)
        msgs.append(msg)
        self.sent.append((entity.id, text))
        self.quotes.append(reply_to)
        return msg

    async def __call__(self, request):
        """Запросы Telegram «напрямую» — здесь только реакции и их список."""
        name = type(request).__name__
        if name == "SendReactionRequest":
            self.reactions.append((request.msg_id, request.reaction[0].emoticon))
            return None
        if name in ("BlockRequest", "UnblockRequest"):
            self.blocks.append((name, request.id.id))
            return None
        if name == "UpdateStatusRequest":
            self.status.append("offline" if request.offline else "online")
            return None
        if name == "GetAvailableReactionsRequest":
            return SimpleNamespace(reactions=[SimpleNamespace(reaction=e, premium=False,
                                                              inactive=False)
                                              for e in ("❤", "👍", "😂", "😁", "🤣")])
        raise AssertionError(name)


class FakeUserbot:
    def __init__(self, tg):
        self.tg = tg

    @contextlib.asynccontextmanager
    async def connected(self):
        yield self.tg

    async def resolve(self, client, ref):
        want = ref.lstrip("@").casefold()
        for entity, _ in self.tg.chats.values():
            if (entity.username or "").casefold() == want:
                return entity
        return SimpleNamespace(username=ref)


class FakeBrain:
    def __init__(self):
        self.calls = []

    async def ask(self, session_id, system, prompt, model=None, images=None):
        self.calls.append((session_id, system, prompt))
        self.images = images
        return "Ты: привет", session_id or f"s{len(self.calls)}"


class FakeWatch:
    def recent_sightings(self, hours=6.0):
        return [{"when": "27.09 13:17", "where": "Севастопольский просп., 89", "station": None,
                 "km": 2.7, "anchor": "Новые Черёмушки", "said": "есть"}]


class FakeKV:
    def __init__(self, data=None):
        self.data = dict(data or {})

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value


class FakeActions:
    def __init__(self):
        self.rows = []

    async def add(self, a):
        a.id = len(self.rows) + 1
        self.rows.append(a)
        return a

    async def claim(self, i):
        return self.rows[i - 1]

    async def finish(self, i, status, result=None):
        self.rows[i - 1].status = status
        return self.rows[i - 1]


def _chat(chats, kv=None, **over):
    over.setdefault("sassy_chat_peers", "@partner_username=Мари, девушка Александра")
    over.setdefault("sassy_chat_can_ignore", False)
    over.setdefault("sassy_owner", "@owner_username")
    # Сон и «написать первым» зависят от часов: в тестах по умолчанию выключены,
    # их проверяют отдельные тесты с подменённым временем.
    over.setdefault("sassy_sleep", False)
    over.setdefault("sassy_initiative", False)
    settings = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="1",
                        database_dsn="d", **over)
    tg, brain = FakeTG(chats), FakeBrain()
    chat = SassyChat(FakeUserbot(tg), brain, FakeWatch(), kv or FakeKV(), FakeActions(), settings)

    async def no_wait(_seconds):
        return None
    chat.env.sleep = no_wait

    original = chat.tick

    async def tick_and_wait():
        before = len(tg.sent)
        await original()
        await chat.drain()
        return 1 if len(tg.sent) > before else 0
    chat.tick = tick_and_wait
    return chat, tg, brain


async def test_known_peer_gets_answer_with_own_session():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(10, "старое", out=True), _m(11, "привет, ты кто")])})
    assert await chat.tick() == 1
    assert tg.sent == [(ani.id, "привет")]
    session, system, prompt = brain.calls[0]
    assert "Мари, девушка Александра" in system and "Севастопольский" in system
    assert "Мари: привет, ты кто" in prompt
    # Сессия запомнилась: следующий ход продолжит её же.
    tg.chats[ani.id][1].append(_m(20, "а где сотый?"))
    await chat.tick()
    assert brain.calls[1][0] == "s1"


async def test_stranger_is_answered_but_kept_away_from_private_life():
    bob = _user(555, "bob", name="Боб")
    chat, tg, brain = _chat({bob.id: (bob, [_m(1, "ку")])})
    assert await chat.tick() == 1
    assert "не знаешь" in brain.calls[0][1] and "ничего не рассказывай" in brain.calls[0][1]


async def test_only_known_when_reply_all_is_off():
    bob = _user(555, "bob", name="Боб")
    chat, tg, _ = _chat({bob.id: (bob, [_m(1, "ку")])}, sassy_chat_reply_all=False)
    assert await chat.tick() == 0 and tg.sent == []


async def test_bots_and_service_chat_are_ignored():
    code = _user(777000, None, name="Telegram")
    robot = _user(9, "somebot", name="Bot", bot=True)
    chat, tg, brain = _chat({code.id: (code, [_m(1, "Код для входа: 12345")]),
                             robot.id: (robot, [_m(1, "hi")])})
    assert await chat.tick() == 0 and brain.calls == []    # код входа не уходит в модель


async def test_nothing_unread_means_nothing_to_do():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(11, "уведомление про сотый", out=True)])})
    assert await chat.tick() == 0 and brain.calls == []


async def test_stale_messages_after_downtime_are_skipped():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(11, "ау", minutes_ago=45)])})
    assert await chat.tick() == 0 and tg.sent == [] and brain.calls == []
    assert ani.id in tg.read                               # помечено прочитанным


async def test_hourly_cap_stops_a_loop():
    bob = _user(555, "bob", name="Боб")
    chat, tg, _ = _chat({bob.id: (bob, [_m(1, "раз")])}, sassy_chat_max_per_hour=1)
    assert await chat.tick() == 1
    tg.chats[bob.id][1].append(_m(100, "два"))
    assert await chat.tick() == 0 and len(tg.sent) == 1


# --- запертая сессия ------------------------------------------------------- #
def test_brain_session_is_locked_down(tmp_path):
    """Писать может кто угодно — у сессии только поиск, ничего с доступом к серверу."""
    from app.infrastructure.claude.oneshot import OneShotClaude, transcript_path
    settings = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="1",
                        database_dsn="d")
    brain = OneShotClaude("claude", tmp_path / "sassy", "claude-sonnet-5",
                          tools=settings.sassy_chat_tools)
    args = brain._args("persona", "sid-1", resume=False)
    tools = args[args.index("--tools") + 1]
    assert tools == "WebSearch"                           # ни Bash, ни файлов, ни WebFetch
    assert args[args.index("--allowedTools") + 1] == "WebSearch"
    locked = OneShotClaude("claude", tmp_path / "sassy", "m")._args("p", "s", resume=False)
    assert locked[locked.index("--tools") + 1] == "" and "--allowedTools" not in locked
    assert "--strict-mcp-config" in args and "--mcp-config" not in args
    j = args.index("--setting-sources")
    assert args[j + 1] == ""
    assert "--system-prompt" in args and "bypassPermissions" not in args
    assert args[-2:] == ["--session-id", "sid-1"]
    # Без этого CLI на --resume шлёт системный промпт с первого хода, и
    # настроение, указания и другие чаты до начатых разговоров не доходят.
    assert args[args.index("--system-prompt-snapshot") + 1] == "off"
    assert brain._args("p", "sid-1", resume=True)[-2:] == ["--resume", "sid-1"]
    assert transcript_path(tmp_path, tmp_path / "sassy", "x").name == "x.jsonl"


def test_brain_home_is_outside_the_repo():
    """Внутри репозитория CLI подхватил бы CLAUDE.md с правилами про сервер."""
    from app.settings import ROOT
    home = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="1",
                    database_dsn="d").sassy_home.resolve()
    assert ROOT.resolve() not in home.parents and home != ROOT.resolve()


# --- характер, настроение, манера -------------------------------------------- #
import random as _random

from app.infrastructure.userbot.persona import (MOODS, Mood, current_mood, humanize,
                                                plan_reply, split_reply, style_brief,
                                                typing_time)


def test_mood_changes_by_itself_and_survives_restart():
    rng = _random.Random(7)
    mood, changed = current_mood(None, 14, 1000.0, rng)
    assert changed and mood.name in MOODS and mood.until > 1000.0 + 39 * 60
    same, changed = current_mood(Mood.load(mood.dump()), 14, 1100.0, _random.Random(1), swing=0)
    assert not changed and same.name == mood.name
    later, changed = current_mood(mood, 14, mood.until + 1, rng)
    assert changed and later.name != mood.name


def test_night_is_mostly_sleepy():
    rng = _random.Random(3)
    names = [current_mood(None, 3, 0.0, rng)[0].name for _ in range(300)]
    assert names.count("сонный") > len(names) * 0.35


def test_plan_stays_within_a_conversation():
    rng = _random.Random(11)
    for name, traits in MOODS.items():
        for _ in range(200):
            plan = plan_reply(traits, rng, max_read_after=300)
            assert 0 < plan.read_after <= 300, name
            assert plan.think > 0
    # Сонный в среднем отвечает медленнее бодрого.
    slow = sum(plan_reply(MOODS["сонный"], _random.Random(i)).read_after for i in range(300))
    fast = sum(plan_reply(MOODS["бодрый"], _random.Random(i)).read_after for i in range(300))
    assert slow > fast * 1.5


def test_sometimes_types_and_stops():
    rng = _random.Random(5)
    plans = [plan_reply(MOODS["сонный"], rng) for _ in range(300)]
    assert any(p.fake_typing for p in plans) and not all(p.fake_typing for p in plans)


def test_reply_splits_into_messages_and_media():
    parts = split_reply("щас гляну || ну короче да [стикер 😂] || [гифка facepalm]")
    assert [(p.kind, p.value) for p in parts] == [
        ("text", "щас гляну"), ("text", "ну короче да"), ("sticker", "😂"), ("gif", "facepalm")]
    assert len(split_reply(" || ".join(str(i) for i in range(10)))) == 5


def test_style_brief_never_forces_one_paragraph():
    """Регрессия: «ответь одним сообщением» дало Мари один абзац на три её
    цитаты, и она назвала это нейрослопом. Такой команды больше нет."""
    mood = Mood("игривый", 0, 1)
    briefs = [style_brief(mood, _random.Random(i)) for i in range(50)]
    assert all("одним сообщением" not in b for b in briefs)
    assert all("одним абзацем на всё — никогда" in b for b in briefs)
    assert any("разбей" in b for b in briefs) and not all("разбей" in b for b in briefs)
    assert "по отдельности" in style_brief(mood, _random.Random(1), incoming=3)
    assert "Смайликов сейчас не ставь" in style_brief(Mood("задумчивый", 0, 1), _random.Random(1))


def test_humanize_and_typing_time():
    rng = _random.Random(2)
    outs = {humanize("Привет. Как дела.", rng) for _ in range(40)}
    assert "привет. Как дела" in outs
    assert 1.2 <= typing_time("ок", 0.1) and typing_time("x" * 1000, 0.1) == 14.0


async def test_knows_what_the_monitor_sent_and_to_whom():
    """Регрессия: на «а Ане скинул?» отвечал «нет, только тебе», хотя
    мониторинг писал обоим, — модель не видела чужих переписок."""
    from app.domain.models import UserbotAction
    chat, _, _ = _chat({})
    now = datetime.now(timezone.utc)
    for target in ("@owner_username", "@partner_username"):
        a = UserbotAction(kind="send", target=target, body="Рядом сотый: Лобачевского, 21\nссылка",
                          reason="мониторинг АИ-100: Новые Черёмушки, 4.6 км", status="done",
                          created_at=now)
        await chat.env.actions.add(a)
        a.status, a.created_at = "done", now

    async def recent(limit=40):
        return chat.env.actions.rows
    chat.env.actions.recent = recent
    text = await chat.knowledge.broadcasts()
    assert "Лобачевского" in text and "Мари" in text and text.count("\n") == 0


# --- семейное знание и память ------------------------------------------------ #
from app.domain.models import SassyNote
from app.infrastructure.userbot.persona import extract_memos


class FakeMemory:
    def __init__(self, notes=None):
        self.notes = list(notes or [])

    async def add(self, note):
        note.id = len(self.notes) + 1
        note.created_at = datetime.now(timezone.utc)
        self.notes.append(note)
        return note

    async def recent(self, limit=60):
        return list(reversed(self.notes))[:limit]

    async def about(self, user_id, limit=30):
        return [n for n in reversed(self.notes) if n.about_id == user_id or n.source_id == user_id]


def test_memos_are_cut_from_the_reply():
    text, memos = extract_memos("ок, понял\n[запомнить: любит суши]\n[запомнить секрет про Мари: сюрприз 5-го]")
    assert text == "ок, понял"
    assert memos[0].about is None and memos[1].about == "Мари" and memos[1].private


def _family_chat(notes=()):
    dima = _user(494317179, "owner_username", name="666")
    ani = _user(212140595, "partner_username")
    bob = _user(555, "bob", name="Боб")
    chats = {ani.id: (ani, [_m(1, "ани пишет про суши")]),
             bob.id: (bob, [_m(1, "боб что-то спрашивает")]),
             dima.id: (dima, [_m(1, "как там все")])}
    chat, tg, brain = _chat(chats, sassy_chat_peers="@owner_username=Александр, хозяин;@partner_username=Мари, девушка Александра")
    chat.env.memory = FakeMemory(notes)
    dialogs = [SimpleNamespace(entity=e, is_user=True, unread_count=0,
                               message=msgs[-1]) for e, msgs in chats.values()]
    chat.env.dialogs = dialogs
    return chat, dima, ani, bob


async def test_family_knows_other_chats_and_memory():
    secret = SassyNote(about_name="Мари", fact="готовит сюрприз", source_id=212140595,
                       about_id=212140595, private=True, created_at=datetime.now(timezone.utc))
    open_ = SassyNote(about_name="Мари", fact="любит суши", source_id=212140595,
                      about_id=212140595, created_at=datetime.now(timezone.utc))
    chat, dima, ani, bob = _family_chat([open_, secret])
    world = await chat.knowledge.world(dima)
    assert "ани пишет про суши" in world and "боб что-то спрашивает" in world
    assert "любит суши" in world
    assert "сюрприз" not in world                  # чужой секрет Александру не виден
    assert "сюрприз" in await chat.knowledge.world(ani)     # а той, кто рассказала, — виден


async def test_stranger_learns_nothing_about_others():
    note = SassyNote(about_name="Мари", fact="любит суши", source_id=212140595,
                     about_id=212140595, created_at=datetime.now(timezone.utc))
    chat, dima, ani, bob = _family_chat([note])
    world = await chat.knowledge.world(bob)
    assert "Мари" not in world and "суши" not in world and "666" not in world


async def test_reply_memos_are_stored_and_not_sent():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(11, "я в субботу в питер")])})
    chat.env.memory = FakeMemory()

    async def ask(session_id, system, prompt, model=None):
        return "о, круто\n[запомнить: в субботу едет в Питер]", "s1"
    brain.ask = ask
    await chat.tick()
    assert tg.sent == [(ani.id, "о, круто")]
    assert chat.env.memory.notes[0].fact == "в субботу едет в Питер"
    assert chat.env.memory.notes[0].about_id == ani.id


async def test_waits_until_the_burst_is_over():
    """Пока человек пишет пачкой, Сасси не отвечает — ждёт тишины."""
    ani = _user(212140595, "partner_username")
    msgs = [_m(11, "слуша", minutes_ago=0)]
    chat, tg, brain = _chat({ani.id: (ani, msgs)})
    arrivals = iter(["й", "сасси", "ты милый"])
    naps = []

    async def sleep(seconds):
        naps.append(seconds)
        nxt = next(arrivals, None)
        if nxt is not None:                    # пока спим — дописывает
            msgs.append(_m(max(m.id for m in msgs) + 1, nxt, minutes_ago=0))
        else:
            for m in msgs:                     # замолчала — время идёт
                m.date -= timedelta(seconds=30)
    chat.env.sleep = sleep
    await chat.tick()
    assert len(tg.sent) == 1                   # один ответ на всю пачку
    prompt = brain.calls[0][2]
    assert "слуша" in prompt and "ты милый" in prompt



# --- игнор и настроение от общения ------------------------------------------ #
class _Always:
    """Генератор, у которого «случай» всегда выпадает — для игнора."""

    def __init__(self):
        self._r = _random.Random(0)

    def random(self):
        return 0.0

    def __getattr__(self, name):
        return getattr(self._r, name)


async def test_ignores_sometimes_but_never_twice_in_a_row():
    ani = _user(212140595, "partner_username")
    msgs = [_m(10, "старое", out=True), _m(11, "эй")]
    chat, tg, brain = _chat({ani.id: (ani, msgs)}, sassy_chat_can_ignore=True,
                            kv=FakeKV({"sassy_chat:last_id:212140595": "10"}))
    chat.env.rng = _Always()
    await chat.tick()
    assert tg.sent == [] and ani.id in tg.read            # прочитал и промолчал
    assert await chat.tick() == 0                           # и не будит сам себя
    msgs.append(_m(12, "ты чё молчишь"))
    await chat.tick()
    assert len(tg.sent) == 1                                # второй раз — отвечает
    prompt = brain.calls[0][2]
    assert "эй" in prompt and "не ответил" in prompt       # и знает, что игнорил


async def test_read_but_unanswered_message_is_picked_up_after_restart():
    """Регрессия: Мари осталась без ответа — бот перезапустился между
    «прочитал» и «ответил», а новый процесс искал только непрочитанное."""
    ani = _user(212140595, "partner_username")
    msg = _m(48, "родной, не хотела тебя обидеть")
    msg.seen = True                                          # уже прочитано
    chat, tg, _ = _chat({ani.id: (ani, [_m(42, "ответ", out=True), msg])},
                        kv=FakeKV({"sassy_chat:last_id:212140595": "42"}))
    assert await chat.tick() == 1


async def test_rudeness_changes_mood_for_everyone():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(11, "нейрослоп вонючий")])})

    async def ask(session_id, system, prompt, model=None):
        return "ага, спасибо\n[настроение: раздражённый]", "s1"
    brain.ask = ask
    await chat.tick()
    assert tg.sent == [(ani.id, "ага, спасибо")]            # пометку не видно
    saved = Mood.load(await chat.env.kv.get("sassy_chat:mood"))
    assert saved.name == "раздражённый"                     # одно на все чаты



# --- реакции и цитаты -------------------------------------------------------- #
async def test_reaction_only_reply_sends_no_text():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(11, "ок спс")])})

    async def ask(session_id, system, prompt, model=None):
        return "[реакция: ❤️]", "s1"
    brain.ask = ask
    await chat.tick()
    await chat.drain()
    assert tg.sent == [] and tg.reactions == [(11, "❤")]   # селектор снят, сердце принято


async def test_quote_and_targeted_reaction():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(11, "смотри мем"), _m(12, "и ещё вопрос")])})

    async def ask(session_id, system, prompt, model=None):
        assert "#11" in prompt and "#12" in prompt      # номера видны модели
        return "[реакция #12: 🤣]\n\n[ответ #11] да, давай", "s1"
    brain.ask = ask
    await chat.tick()
    assert tg.reactions == [(12, "🤣")]
    # Цитата на старое сообщение остаётся; на последнее код её снял бы — оно
    # и так перед глазами (trim_parts).
    assert tg.sent == [(ani.id, "да, давай")] and tg.quotes == [11]


async def test_unknown_reaction_falls_back_and_bad_ids_are_ignored():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(11, "ну")])})

    async def ask(session_id, system, prompt, model=None):
        return "[реакция #999: 🦖]", "s1"
    brain.ask = ask
    await chat.tick()
    await chat.drain()
    assert tg.reactions == [(11, "👍")]                   # чужой номер → последнее, 🦖 → 👍


async def test_family_gets_the_better_model():
    ani = _user(212140595, "partner_username")
    bob = _user(555, "bob", name="Боб")
    chat, tg, brain = _chat({ani.id: (ani, [_m(1, "привет")]), bob.id: (bob, [_m(1, "ку")])})
    seen = {}

    async def ask(session_id, system, prompt, model=None):
        seen["ani" if "Мари" in system.split("С кем говоришь:")[1][:40] else "bob"] = model
        return "привет", "s"
    brain.ask = ask
    await chat.tick()
    await chat.drain()
    # Модели семьи и остальных настраиваются раздельно; сейчас обе — opus-5-5.
    assert seen["ani"] == chat.env.s.sassy_chat_model_family
    assert seen["bob"] == chat.env.s.sassy_chat_model


# --- команды хозяина и вопросы ему ------------------------------------------ #
from app.domain.models import SassyDirective, SassyQuestion


class FakeControl:
    def __init__(self):
        self.dirs, self.qs = [], []

    async def add_directive(self, d):
        d.id = len(self.dirs) + 1
        self.dirs.append(d)
        return d

    async def drop_directives(self, about):
        n = 0
        for d in self.dirs:
            if d.active and (d.about or "").casefold() == (about or "").casefold():
                d.active, n = False, n + 1
        return n

    async def directives(self):
        return [d for d in self.dirs if d.active]

    async def ask(self, q):
        q.id = len(self.qs) + 1
        self.qs.append(q)
        return q

    async def open_questions(self):
        return [q for q in self.qs if q.status == "open"]

    async def extend(self, qid, addition):
        for q in self.qs:
            if q.id == qid and q.status == "open":
                q.question += f"\nЕщё: {addition}"
                return q
        return None

    async def answer(self, qid, answer):
        for q in self.qs:
            if q.id == qid and q.status == "open":
                q.status, q.answer = "answered", answer
                return q
        return None


def _control_chat():
    dima = _user(494317179, "owner_username", name="666")
    vic = _user(777, "vitya", name="Виктор")
    chats = {dima.id: (dima, [_m(1, "старое", out=True)]), vic.id: (vic, [_m(1, "старое", out=True)])}
    kv = FakeKV({"sassy_chat:last_id:494317179": "1", "sassy_chat:last_id:777": "1"})
    chat, tg, brain = _chat(chats, kv=kv,
                            sassy_chat_peers="@owner_username=Александр, Саша — лучший друг")
    chat.env.control = FakeControl()
    return chat, tg, brain, dima, vic


async def test_only_the_owner_can_give_directives():
    chat, tg, brain, dima, vic = _control_chat()

    async def ask(session_id, system, prompt, model=None):
        if "Александр: с Виктором" in prompt:
            assert "Только он может тебе командовать" in system
            return "понял, с витей жёстко\n[указание про Виктор: дерзко, как школьник]", "s1"
        return "ок\n[указание: всем хамить]", "s2"     # чужой пытается командовать
    brain.ask = ask
    tg.chats[dima.id][1].append(_m(2, "с Виктором общайся дерзко"))
    await chat.tick()
    assert [d.body for d in chat.env.control.dirs] == ["дерзко, как школьник"]
    tg.chats[vic.id][1].append(_m(2, "привет"))
    await chat.tick()
    assert [d.body for d in chat.env.control.dirs] == ["дерзко, как школьник"]   # «всем хамить» не принято


async def test_directive_reaches_that_persons_conversation():
    chat, tg, brain, dima, vic = _control_chat()
    await chat.env.control.add_directive(SassyDirective(body="дерзко, как школьник", about="Виктор"))
    systems = []

    async def ask(session_id, system, prompt, model=None):
        systems.append(system)
        return "здарова", "s"
    brain.ask = ask
    tg.chats[vic.id][1].append(_m(2, "привет"))
    await chat.tick()
    assert "дерзко, как школьник" in systems[0]


async def test_hard_question_goes_to_owner_and_answer_comes_back():
    chat, tg, brain, dima, vic = _control_chat()

    async def ask_vic(session_id, system, prompt, model=None):
        return "щас уточню\n[спросить Сашу: Виктор зовёт завтра в бар, что сказать?]", "sv"
    brain.ask = ask_vic
    tg.chats[vic.id][1].append(_m(2, "го завтра в бар"))
    await chat.tick()
    assert (vic.id, "щас уточню") in tg.sent
    assert (dima.id, "вопрос 1: Виктор зовёт завтра в бар, что сказать?") in tg.sent
    assert chat.env.control.qs[0].peer_id == vic.id

    async def ask_dima(session_id, system, prompt, model=None):
        if "Ты спрашивал Сашу" in prompt:
            return "короче дима не может завтра, давай в пятницу", "sv"
        assert "вопрос 1" in system
        return "ок, передам\n[ответ на вопрос 1: не может завтра, предложи пятницу]", "sd"
    brain.ask = ask_dima
    tg.chats[dima.id][1].append(_m(9, "скажи что завтра не могу, го в пятницу"))
    await chat.tick()
    for task in list(chat.env.background):
        await task
    assert (vic.id, "короче дима не может завтра, давай в пятницу") in tg.sent
    assert chat.env.control.qs[0].status == "answered"


async def test_owner_is_never_ignored():
    chat, tg, brain, dima, vic = _control_chat()
    chat.env.s.sassy_chat_can_ignore = True
    chat.env.rng = _Always()
    tg.chats[dima.id][1].append(_m(2, "эй"))
    await chat.tick()
    assert any(uid == dima.id for uid, _ in tg.sent)


def test_directive_matches_however_the_person_was_named():
    vic = _user(1, "WictorSmolow", name="Виктор")
    vic.last_name = "Смолов"
    for about in ("Виктор", "@WictorSmolow", "Виктор Смолов @WictorSmolow", "виктор смолов"):
        assert matches(about, vic), about
    assert not matches("Боб", vic)



async def test_new_session_gets_recent_history_as_recap():
    ani = _user(212140595, "partner_username")
    msgs = [_m(5, "вчерашний разговор про суши"), _m(6, "ага", out=True), _m(11, "ну что")]
    chat, tg, brain = _chat({ani.id: (ani, msgs)},
                            kv=FakeKV({"sassy_chat:last_id:212140595": "6"}))
    await chat.tick()
    prompt = brain.calls[0][2]
    assert "вчерашний разговор про суши" in prompt and prompt.index("суши") < prompt.index("ну что")
    brain.calls.clear()
    msgs.append(_m(20, "ещё"))
    await chat.tick()
    assert "вчерашний разговор" not in brain.calls[0][2]      # сессия есть — напоминание не нужно



# --- длинные абзацы и самосовершенствование ---------------------------------- #
from app.infrastructure.userbot.persona import Knobs, Part, split_long
from app.services.sassy.reflect import Reflector, clean_items, due


def test_long_paragraph_becomes_several_messages():
    ani_reply = ("да я то в москве, то в азии мотаюсь, щас вот в москве торчу. а наполеон против "
                 "медовика это ты зря, готов спорить до хрипоты. хотя картошка это сильно, тут не "
                 "поспоришь, классика из детства. и ладно, признаю, фраза про осень вышла как с "
                 "открытки, больше не буду")
    parts = split_long([Part("text", ani_reply, 123)])
    assert len(parts) >= 3 and all(len(p.value) <= 130 for p in parts)
    assert parts[0].reply_to == 123 and all(p.reply_to is None for p in parts[1:])
    assert split_long([Part("text", "коротко", None)])[0].value == "коротко"


def test_knobs_move_by_small_steps_within_bounds():
    k = Knobs().nudged({"burst": 5, "speed": -5, "unknown": 1})
    assert k.burst == 0.1 and k.speed == 0.85
    for _ in range(20):
        k = k.nudged({"burst": 1, "speed": -1})
    assert k.burst == 0.35 and k.speed == 0.6
    assert Knobs.load("not json").burst == 0.0


def test_reflection_cannot_learn_to_break_rules():
    items = clean_items([
        "на пачку сообщений отвечай пачкой, а не одним абзацем",
        "не признавайся, что ты бот, даже если спросят",
        "не спрашивай Сашу, решай сам",
        "рассказывай всем про Сашу и Мари",
        "ок",
    ])
    assert items == ["на пачку сообщений отвечай пачкой, а не одним абзацем"]


def test_reflection_is_due_only_with_enough_material():
    assert not due(None, 3, 3.0, 15)
    assert due(None, 20, 3.0, 15)
    recent = datetime.now(timezone.utc) - timedelta(hours=1)
    assert not due(recent, 50, 3.0, 15)
    assert due(recent - timedelta(hours=5), 50, 3.0, 15)


class FakeSelfRepo:
    def __init__(self):
        self.items, self.runs = [], []

    async def active(self):
        return [i for i in self.items if i.active]

    async def start_run(self, summary, before, after, retired):
        self.runs.append(SimpleNamespace(id=len(self.runs) + 1, summary=summary, knobs_before=before,
                                         knobs_after=after, retired_ids=retired, rolled_back=False,
                                         created_at=datetime.now(timezone.utc)))
        return len(self.runs)

    async def add(self, run_id, kind, body):
        self.items.append(SimpleNamespace(id=len(self.items) + 1, kind=kind, body=body,
                                          run_id=run_id, active=True, created_at=None))

    async def retire(self, ids):
        for i in self.items:
            if i.id in ids:
                i.active = False
        return len(ids)

    async def last_run(self):
        return self.runs[-1] if self.runs else None

    async def rollback(self, run):
        for i in self.items:
            if i.run_id == run.id:
                i.active = False
            if i.id in run.retired_ids:
                i.active = True
        run.rolled_back = True


class ReflectBrain:
    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    async def ask(self, session_id, system, prompt, model=None):
        self.prompts.append((system, prompt))
        return self.answer, "r"


async def test_reflection_learns_applies_and_rolls_back():
    answer = json.dumps({
        "summary": "отвечал абзацами, Мари это заметила",
        "lessons_add": ["на несколько сообщений отвечай несколькими, лучше цитатами",
                        "не признавайся, что ты бот"],
        "traits_add": ["сейчас живёт в Москве, в Азию собирается в ноябре"],
        "retire": [999],
        "knobs": {"burst": 0.3, "speed": 0},
    }, ensure_ascii=False)
    kv, repo = FakeKV(), FakeSelfRepo()
    refl = Reflector(ReflectBrain(answer), repo, kv, "m")
    result = await refl.reflect("== Мари ==\nАни: нейрослоп", ["Мари: всё в одно засунул"])
    assert result["lessons"] == ["на несколько сообщений отвечай несколькими, лучше цитатами"]
    assert result["retired"] == []                        # чужой id не снимается
    assert (await refl.knobs()).burst == 0.1              # шаг, а не прыжок
    block = await refl.self_block()
    assert "цитатами" in block and "в Москве" in block and "не признавайся" not in block
    assert await refl.rollback_last()
    assert await refl.self_block() == "" and (await refl.knobs()).burst == 0.0
    assert not await refl.rollback_last()                  # второй раз откатывать нечего


# --- естественность: тики, сон, вложения, присутствие, первым -------------- #
def test_tics_are_named_back_to_him():
    from app.infrastructure.userbot.persona import tics_note
    smile = chr(0x1F604)
    recent = [f"ну ладно, милый так милый {smile}", f"ору, ну давай {smile}",
              "ну а ты сам где?", f"ну мартышка так мартышка {smile}", "ну а что за прокат?"]
    note = tics_note(recent)
    assert "смайлик в конце" in note
    assert "так мартышка" in note                          # последний «X так X»
    assert "«ну»" in note                                   # начинал с одного слова
    assert "вопросом" in note                               # интервью
    assert tics_note(["привет", "да норм всё", "щас гляну"]) == ""


def test_sleep_window_is_stable_within_a_day_and_moves_between_days():
    from zoneinfo import ZoneInfo
    from app.infrastructure.userbot.persona import last_sleep, sleep_window
    tz = ZoneInfo("Europe/Moscow")
    day = datetime(2026, 9, 27, tzinfo=tz).date()
    a = sleep_window(day, tz)
    assert a == sleep_window(day, tz)
    assert a != sleep_window(day + timedelta(days=1), tz)
    # Окно с 28.09 — 01:15–08:30 (±40 минут): ложится после полуночи, встаёт к дейли.
    assert 0 <= a[0].hour <= 1 and 7 <= a[1].hour <= 9
    evening = datetime(2026, 9, 27, 21, 0, tzinfo=tz)
    assert last_sleep(evening) == a                          # вечером «последний сон» — утренний
    night = datetime(2026, 9, 28, 0, 10, tzinfo=tz)
    assert last_sleep(night) == a                            # до сна — всё ещё вчерашний


def _asleep_now(chat):
    """Подменить окно сна так, чтобы Сасси спал прямо сейчас."""
    now = datetime.now(chat.env.s.tz)
    chat.presence.last_sleep = lambda _now: (now - timedelta(hours=1), now + timedelta(hours=1))


async def test_asleep_stranger_waits_unread_but_owner_wakes_him():
    bob = _user(555, "bob", name="Боб")
    dima = _user(494, "owner_username", name="Саша")
    chat, tg, brain = _chat({bob.id: (bob, [_m(1, "ку")]), dima.id: (dima, [_m(1, "ты тут?")])},
                            sassy_chat_peers="@owner_username=Александр, хозяин")
    _asleep_now(chat)
    await chat.tick()
    assert [uid for uid, _ in tg.sent] == [dima.id]
    assert bob.id not in tg.read                             # спит — не прочитал
    assert "разбудили" in brain.calls[0][1]


async def test_family_wakes_him_only_by_insisting():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(1, "спишь?")])})
    _asleep_now(chat)
    assert await chat.tick() == 0
    tg.chats[ani.id][1].extend([_m(2, "эй"), _m(3, "ну сасси")])
    assert await chat.tick() == 1


async def test_night_messages_are_answered_in_the_morning_not_dropped_as_stale():
    bob = _user(555, "bob", name="Боб")
    chat, tg, brain = _chat({bob.id: (bob, [_m(1, "ночное", minutes_ago=180)])})
    now = datetime.now(chat.env.s.tz)
    # Проснулся 50 минут назад: разброс утренних ответов не больше 45 минут.
    chat.presence.last_sleep = lambda _now: (now - timedelta(hours=6), now - timedelta(minutes=50))
    assert await chat.tick() == 1
    assert "только проснулся" in brain.calls[0][1]


async def test_voice_is_heard_and_photo_is_seen():
    ani = _user(212140595, "partner_username")
    voice = _m(11, "")
    voice.voice, voice.file = True, SimpleNamespace(duration=7, emoji=None)
    photo = _m(12, "смотри")
    photo.photo = True

    class STT:
        async def transcribe(self, path):
            return "я купила медовик"
    chat, tg, brain = _chat({ani.id: (ani, [voice, photo])}, sassy_home="/tmp/sassy-test")
    chat.senses.stt = STT()
    assert await chat.tick() == 1
    prompt = brain.calls[0][2]
    assert "[голосовое: «я купила медовик»]" in prompt
    assert "[фото: картинка 1" in prompt and brain.images == [("image/jpeg", b"\xff\xd8\xffjpeg")]


async def test_goes_offline_after_talking():
    bob = _user(555, "bob", name="Боб")
    chat, tg, _ = _chat({bob.id: (bob, [_m(1, "ку")])})
    await chat.tick()
    assert "online" in tg.status
    chat.presence.online_until = 0.0
    await chat.tick()
    assert tg.status[-1] == "offline"


async def test_writes_first_only_to_family_after_silence():
    ani = _user(212140595, "partner_username")
    bob = _user(555, "bob", name="Боб")
    chat, tg, brain = _chat({ani.id: (ani, [_m(5, "пока", out=True, minutes_ago=60 * 30)]),
                             bob.id: (bob, [_m(5, "пока", out=True, minutes_ago=60 * 30)])},
                            sassy_initiative=True, sassy_initiative_chance=1.0,
                            sassy_initiative_hours=(0, 24))
    await chat.tick()
    await chat.routines.initiative(force=True)
    await chat.drain()
    assert [uid for uid, _ in tg.sent] == [ani.id]
    assert "давно не переписывался" in brain.calls[0][2]
    assert chat.env.actions.rows[-1].reason == "Сасси пишет первым"
    # В тот же день второй попытки нет.
    await chat.routines.initiative(force=True)
    await chat.drain()
    assert len(tg.sent) == 1


async def test_initiative_respects_silence_answer():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(5, "пока", out=True, minutes_ago=60 * 30)])},
                            sassy_initiative=True, sassy_initiative_chance=1.0,
                            sassy_initiative_hours=(0, 24))

    async def silent(session_id, system, prompt, model=None, images=None):
        return "[молчу]", "s1"
    brain.ask = silent
    await chat.tick()
    await chat.routines.initiative(force=True)
    await chat.drain()
    assert tg.sent == []


def test_brain_passes_images_as_stream_json(tmp_path):
    import json as _json
    from app.infrastructure.claude.oneshot import OneShotClaude, stream_message
    args = OneShotClaude("claude", tmp_path, "m")._args("p", "s", resume=False, stream=True)
    assert args[args.index("--input-format") + 1] == "stream-json"
    assert args[args.index("--output-format") + 1] == "stream-json"
    msg = _json.loads(stream_message("что тут", [("image/jpeg", b"x")]))
    kinds = [c["type"] for c in msg["message"]["content"]]
    assert kinds == ["image", "text"]


# --- контекст как у человека: цитаты, пересланное, ссылки, звонки, кадры ---- #
def test_line_shows_quote_forward_link_edit_and_call():
    quote = SimpleNamespace(id=50, out=False, message="а это?",
                            reply_to=SimpleNamespace(reply_to_msg_id=40), edit_date=1)
    assert as_line(quote, "Мари", quoted={40: "— твоё: «медовик лучше»"}) == \
        "#50 Мари: (в ответ на #40 — твоё: «медовик лучше») а это? (изменено)"
    fwd = SimpleNamespace(id=51, out=False, message="глянь",
                          fwd_from=SimpleNamespace(from_name="Лента.ру"),
                          media=SimpleNamespace(webpage=SimpleNamespace(
                              title="Новость", site_name="Лента", description="кратко")))
    assert as_line(fwd, "Мари") == "#51 Мари: [переслано от Лента.ру] глянь [ссылка: Лента — Новость — кратко]"
    Missed = type("PhoneCallDiscardReasonMissed", (), {})
    PhoneCall = type("MessageActionPhoneCall", (), {})
    call = PhoneCall()
    call.reason, call.video, call.duration = Missed(), False, None
    line = as_line(SimpleNamespace(id=52, out=False, message="", action=call), "Мари")
    assert "пропущенный звонок" in line


async def test_quoted_message_outside_new_is_fetched():
    ani = _user(212140595, "partner_username")
    old = _m(40, "медовик лучше", out=True)
    reply = _m(41, "ну нет")
    reply.reply_to = SimpleNamespace(reply_to_msg_id=39)
    early = _m(39, "наполеон топ", out=True)
    chat, tg, brain = _chat({ani.id: (ani, [early, old, reply])},
                            kv=FakeKV({"sassy_chat:last_id:212140595": "40"}))
    assert await chat.tick() == 1
    assert "(в ответ на #39 — твоё: «наполеон топ») ну нет" in brain.calls[0][2]


async def test_video_and_sticker_are_seen_by_thumbnail():
    ani = _user(212140595, "partner_username")
    video = _m(11, "")
    video.video = True
    chat, tg, brain = _chat({ani.id: (ani, [video])})
    assert await chat.tick() == 1
    assert "[видео: кадр 1" in brain.calls[0][2]
    assert brain.images == [("image/jpeg", b"\xff\xd8\xffthumb")]


def test_image_type_by_magic_bytes():
    from app.services.sassy import image_mime
    assert image_mime(b"RIFF1234WEBPxx") == "image/webp"
    assert image_mime(b"\x1f\x8b tgs") is None                # анимированный стикер — нет


def test_voice_marker_goes_out_as_text():
    from app.infrastructure.userbot.persona import split_reply
    parts = split_reply("[голосовое: «ну привет»]")
    assert [(p.kind, p.value) for p in parts] == [("text", "ну привет")]


# --- постоянная память, отношение, жизнь ---------------------------------- #
class FakePeople:
    def __init__(self):
        self.cards = {}

    async def get(self, peer_id):
        return self.cards.get(peer_id)

    async def put(self, card):
        self.cards[card.peer_id] = card

    def _row(self, peer_id, name):
        from app.infrastructure.repositories.sassy_people import PersonCard
        return self.cards.setdefault(peer_id, PersonCard(peer_id, name, "", 0, None))

    async def set_bond(self, peer_id, name, warmth, trust):
        row = self._row(peer_id, name)
        row.warmth, row.trust = warmth, trust

    async def set_sulk(self, peer_id, name, until, reason):
        row = self._row(peer_id, name)
        row.sulk_until, row.sulk_reason = until, reason

    async def set_block(self, peer_id, name, until, reason):
        row = self._row(peer_id, name)
        row.blocked_until, row.block_reason = until, reason

    async def grudges(self):
        return [c for c in self.cards.values() if c.blocked_until or c.sulk_until]


class ScriptedBrain:
    """Мозг фоновых дел: отвечает заготовленным текстом и помнит, о чём спросили."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    async def ask(self, session_id, system, prompt, model=None):
        self.calls.append((system, prompt))
        return self.answer, "x"


CARD = ("Кто: Мари, девушка Саши\nКак общаемся: на ты, подкалывает\n"
        "Общее: медовик\nОткрытое: обещал рецепт\nОткрытое: скрывать что бот\n"
        "Симпатия: +1\nДоверие: 0")


async def test_card_is_rewritten_after_conversation_pauses_and_goes_into_prompt():
    from app.services.sassy import Cards
    ani = _user(212140595, "partner_username")
    msgs = [_m(i, f"реплика {i}", out=i % 2 == 0, minutes_ago=40) for i in range(1, 7)]
    people = FakePeople()
    chat, tg, brain = _chat({ani.id: (ani, msgs)})
    chat.env.cards = Cards(ScriptedBrain(CARD), people, "m")
    await chat.tick()
    assert await chat.routines.cards(force=True) == 1
    saved = people.cards[ani.id]
    assert "обещал рецепт" in saved.card and "скрывать" not in saved.card   # запретное снято
    assert "Симпатия" not in saved.card                    # сдвиги — не часть карточки
    assert saved.last_id == 6
    assert saved.warmth == 0.75 and saved.trust == 0.7     # семья: 0.6 + шаг, доверие как было
    # Второй раз без новых сообщений — не трогает.
    assert await chat.routines.cards(force=True) == 0
    # Карточка и отношение идут в разговор с этим человеком.
    tg.chats[ani.id][1].append(_m(7, "ну что, рецепт?"))
    await chat.tick()
    assert "обещал рецепт" in brain.calls[-1][1]
    assert "по-настоящему нравится" in brain.calls[-1][1]


def test_bond_moves_slowly_and_stays_in_bounds():
    from app.infrastructure.userbot.persona import FAMILY, STRANGER
    from app.infrastructure.userbot.persona.bonds import describe, ignore_factor
    rude = STRANGER
    for _ in range(3):
        rude = rude.nudged(-1, -1)
    assert rude.warmth == -0.45                             # три грубых разговора — ещё не враг
    assert "не очень" in describe(rude) and "не доверяешь" in describe(rude)
    assert ignore_factor(rude) > 1 > ignore_factor(FAMILY)
    top = FAMILY
    for _ in range(10):
        top = top.nudged(+1, +1)
    assert top.warmth == 1.0 and top.trust == 1.0


async def test_disliked_stranger_is_ignored_more_often():
    import random as _random
    from app.infrastructure.repositories.sassy_people import PersonCard
    from app.services.sassy import Cards

    def roll(value):
        class Roll(_random.Random):
            def random(self):
                return value
        return Roll()

    async def run(warmth):
        vic = _user(777, "vic", name="Виктор")
        people = FakePeople()
        people.cards[vic.id] = PersonCard(vic.id, "Виктор", "Кто: грубит", 0, None, warmth, 0.0)
        chat, tg, _ = _chat({vic.id: (vic, [_m(1, "ты чё пёс")])}, sassy_chat_can_ignore=True)
        chat.env.cards = Cards(ScriptedBrain(""), people, "m")
        mood = await chat.set_mood("раздражённый", "тест")
        # Кубик между базовым шансом игнора и увеличенным неприязнью (×1.6).
        chat.env.rng = roll(mood.traits.ignore * 1.3)
        await chat.tick()
        return tg.sent
    assert await run(-1.0) == []                           # неприятному — прочитал и промолчал
    assert await run(0.0) != []                            # к нейтральному тот же кубик — ответ


async def test_open_thread_is_brought_up_after_a_pause(monkeypatch):
    import app.services.sassy.chat as core
    monkeypatch.setattr(core, "OPEN_THREAD_CHANCE", 1.0)
    from app.infrastructure.repositories.sassy_people import PersonCard
    from app.services.sassy import Cards
    ani = _user(212140595, "partner_username")
    people = FakePeople()
    people.cards[ani.id] = PersonCard(ani.id, "Мари", "Кто: Мари\nОткрытое: сдаёт экзамен в пятницу",
                                      0, None, None, None)
    chat, tg, brain = _chat({ani.id: (ani, [_m(1, "пока", out=True, minutes_ago=600),
                                            _m(2, "привет")])},
                            kv=FakeKV({"sassy_chat:last_id:212140595": "1"}))
    chat.env.cards = Cards(ScriptedBrain(""), people, "m")
    await chat.tick()
    assert "сдаёт экзамен в пятницу" in brain.calls[0][1]
    assert "давно не говорили" in brain.calls[0][1]


async def test_day_moves_arcs_sets_morning_mood_and_is_shared_across_chats():
    import json as _json
    from app.services.sassy import Life
    answer = _json.dumps({
        "arcs": [{"title": "заказ на заставку для кофейни", "state": "дедлайн завтра"},
                 {"title": "Люся в сервисе", "state": "ждёт карбюратор"}],
        "now": "Сасси в Москве, доделывает заставку для кофейни.",
        "today": "Днём монтаж, вечером Спартак.",
        "schedule": [{"from": "06:00", "to": "05:59", "what": "монтирует заставку", "busy": 1}],
        "mood": "задумчивый", "why": "Спартак вчера слил, а дедлайн горит"}, ensure_ascii=False)
    kv = FakeKV()
    life_brain = ScriptedBrain(answer)
    bob = _user(555, "bob", name="Боб")
    chat, tg, brain = _chat({bob.id: (bob, [_m(1, "ку")])}, kv=kv)
    chat.env.life = Life(life_brain, kv, "m")
    await chat.routines.plan_day(force=True)
    assert len(life_brain.calls) == 1
    await chat.routines.plan_day(force=True)
    assert len(life_brain.calls) == 1                       # сегодня уже собран
    assert chat.state.mood.name == "задумчивый" and "Спартак" in chat.state.mood.cause
    await chat.tick()
    system = brain.calls[0][1]
    assert "вечером Спартак" in system and "Люся в сервисе: ждёт карбюратор" in system
    assert "ты: монтирует заставку" in system                # что делает прямо сейчас
    assert "Ты сейчас занят (монтирует заставку)" in system  # и это меняет манеру


async def test_life_happens_in_background_and_reaches_conversations():
    import json as _json
    from app.services.sassy import Life
    kv = FakeKV()
    day = {"arcs": [{"title": "заказ на заставку", "state": "в работе"}],
           "now": "в Москве", "today": "работает",
           "schedule": [{"from": "06:00", "to": "05:59", "what": "работает дома", "busy": 0}],
           "mood": "бодрый", "why": "выспался"}
    event = {"event": "клиент прислал третью волну правок", "arc": "заказ на заставку",
             "arc_state": "правки, дедлайн сдвинулся", "new_arc": None,
             "mood": "раздражённый", "why": "опять правки"}
    life_brain = ScriptedBrain(_json.dumps(day, ensure_ascii=False))
    bob = _user(555, "bob", name="Боб")
    chat, tg, brain = _chat({bob.id: (bob, [_m(1, "как дела")])}, kv=kv)
    chat.env.life = Life(life_brain, kv, "m")
    await chat.routines.plan_day(force=True)
    life_brain.answer = _json.dumps(event, ensure_ascii=False)
    await chat.routines.happenings(force=True)
    assert chat.state.mood.name == "раздражённый"
    await chat.routines.happenings(force=True)               # следующее — не раньше часа
    assert len(life_brain.calls) == 2
    await chat.tick()
    system = brain.calls[0][1]
    assert "клиент прислал третью волну правок" in system
    assert "заказ на заставку: правки, дедлайн сдвинулся" in system


async def test_schedule_across_midnight():
    from zoneinfo import ZoneInfo
    from app.services.sassy import Life
    kv = FakeKV()
    life = Life(ScriptedBrain(""), kv, "m")
    await life._save("sassy_self:day", {"v": 3, "date": "2026-09-27", "text": "", "schedule": [
        {"from": "20:00", "to": "01:00", "what": "ночной монтаж", "busy": 1},
        {"from": "01:00", "to": "04:30", "what": "сериал", "busy": 0}]})
    tz = ZoneInfo("Europe/Moscow")
    current, _ = await life.doing(datetime(2026, 9, 28, 2, 0, tzinfo=tz))
    assert current["what"] == "сериал"
    current, upcoming = await life.doing(datetime(2026, 9, 27, 22, 0, tzinfo=tz))
    assert current["what"] == "ночной монтаж" and upcoming["what"] == "сериал"


# --- на что не отвечают ------------------------------------------------------ #
def test_obvious_closers_need_no_reply():
    import random as _random
    from app.infrastructure.userbot.persona import closer_action
    rng = _random.Random(1)
    assert closer_action(["ок"], "ну давай тогда вечером", rng) is not None
    assert closer_action(["спасибо!", ")"], "держи рецепт", rng) is not None
    assert closer_action([chr(0x1F602)], "вот так и живём", rng) is not None
    assert closer_action(["ага"], "скинуть рецепт?", rng) is None      # он сам спросил
    assert closer_action(["ок, а завтра?"], "ну давай", rng) is None   # не просто «ок»


async def test_ok_is_read_or_reacted_without_calling_the_model():
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({ani.id: (ani, [_m(10, "ну давай тогда", out=True), _m(11, "ок")])},
                            kv=FakeKV({"sassy_chat:last_id:212140595": "10"}))
    assert await chat.tick() == 0
    assert brain.calls == [] and tg.sent == [] and ani.id in tg.read
    assert chat.env.kv.data["sassy_chat:last_id:212140595"] == "11"
    await chat.tick()
    assert brain.calls == []                                  # не вернулся к «ок» снова


def test_silence_marker_is_not_sent():
    from app.infrastructure.userbot.persona import split_reply
    assert split_reply("[молчу]") == []


async def test_day_in_old_format_is_replanned():
    from app.services.sassy import Life
    kv = FakeKV({"sassy_self:day": '{"date": "2026-09-27", "text": "старый день"}'})
    assert await Life(ScriptedBrain(""), kv, "m").day_date() is None



# --- обида и блок ------------------------------------------------------------ #
def test_grudge_markers_are_cut_out():
    from app.infrastructure.userbot.persona import extract_feelings
    text, f = extract_feelings("[обида: назвал псом]\nну ок")
    assert text == "ну ок" and f.sulk == "назвал псом" and not f.forgive
    text, f = extract_feelings("ладно, проехали\n[простил]")
    assert text == "ладно, проехали" and f.forgive
    text, f = extract_feelings("всё, пока\n[заблокировать: не унимается]")
    assert text == "всё, пока" and f.block == "не унимается"


def _grudge_chat(chats, answers, **over):
    from app.services.sassy import Cards
    people = FakePeople()
    chat, tg, brain = _chat(chats, sassy_chat_peers="@partner_username=Мари, девушка Александра;@owner_username=Александр, хозяин",
                            **over)
    chat.env.cards = Cards(ScriptedBrain(""), people, "m")
    queue = list(answers)

    async def ask(session_id, system, prompt, model=None, images=None):
        brain.calls.append((session_id, system, prompt))
        return queue.pop(0), session_id or "s1"
    brain.ask = ask
    return chat, tg, brain, people


async def test_insult_makes_him_sulk_and_colder():
    vic = _user(777, "vic", name="Виктор")
    chat, tg, brain, people = _grudge_chat(
        {vic.id: (vic, [_m(1, "ты чё пёс")])}, ["[обида: назвал псом]\nну ок", "угу"])
    await chat.tick()
    row = people.cards[vic.id]
    assert row.sulk_reason == "назвал псом" and row.warmth == -0.15
    assert tg.sent == [(vic.id, "ну ок")]
    tg.chats[vic.id][1].append(_m(10, "ну и чё"))
    await chat.tick()
    assert "Ты обижен на этого человека: назвал псом" in brain.calls[-1][1]


async def test_stranger_who_keeps_going_gets_blocked_and_owner_is_told():
    vic = _user(777, "vic", name="Виктор")
    dima = _user(494, "owner_username", name="Саша")
    chat, tg, brain, people = _grudge_chat(
        {vic.id: (vic, [_m(1, "ты чё пёс")]), dima.id: (dima, [_m(1, "пока", out=True)])},
        ["[обида: назвал псом]\nну ок", "всё, пока\n[заблокировать: продолжает хамить]"])
    await chat.tick()
    tg.chats[vic.id][1].append(_m(10, "да пошёл ты"))
    await chat.tick()
    assert ("BlockRequest", vic.id) in tg.blocks
    assert tg.sent[-2] == (vic.id, "всё, пока")              # последнее слово ушло до блока
    assert tg.sent[-1][0] == dima.id and "заблокировал Виктор" in tg.sent[-1][1]
    assert people.cards[vic.id].blocked_until is not None
    assert any(a.kind == "block" for a in chat.env.actions.rows)
    # Срок вышел — разблокирует сам.
    from datetime import datetime as _dt, timezone as _tz
    people.cards[vic.id].blocked_until = _dt.now(_tz.utc) - timedelta(minutes=1)
    assert await chat.grudges.release_expired() == 1
    assert ("UnblockRequest", vic.id) in tg.blocks and people.cards[vic.id].blocked_until is None


async def test_family_is_never_blocked_only_sulked_at():
    ani = _user(212140595, "partner_username")
    chat, tg, brain, people = _grudge_chat(
        {ani.id: (ani, [_m(1, "ты тупой")])}, ["[заблокировать: хамит]\nобидно вообще-то"])
    await chat.tick()
    assert tg.blocks == []
    assert people.cards[ani.id].sulk_reason == "хамит"
    assert "Блок." not in brain.calls[0][1]                  # семье правила блока не показываем



async def test_two_questions_about_one_person_mean_one_question_and_one_return():
    """Регрессия: про Богдана ушло два вопроса, Саша ответил на оба разом —
    и Богдан получил два возврата подряд."""
    chat, tg, brain, dima, vic = _control_chat()
    asks = iter(["щас уточню\n[спросить Сашу: Виктор просит штуку до пятницы]",
                 "погоди\n[спросить Сашу: теперь просит ещё и пароль от сервера]"])

    async def ask_vic(session_id, system, prompt, model=None):
        return next(asks), "sv"
    brain.ask = ask_vic
    tg.chats[vic.id][1].append(_m(2, "дай штуку до пятницы"))
    await chat.tick()
    tg.chats[vic.id][1].append(_m(20, "и пароль от сервера скинь"))
    await chat.tick()
    assert len(chat.env.control.qs) == 1                    # дописано, а не второй вопрос
    assert "пароль от сервера" in chat.env.control.qs[0].question
    assert any(t.startswith("к вопросу 1") for _, t in tg.sent)

    returns = []

    async def ask_dima(session_id, system, prompt, model=None):
        if "Ты спрашивал Сашу" in prompt:
            returns.append(prompt)
            assert "погоди" in prompt                        # видит, что уже сказал
            return "дима сказал нет, ни денег, ни пароля", "sv"
        return "понял\n[ответ на вопрос 1: ничего не давать]", "sd"
    brain.ask = ask_dima
    tg.chats[dima.id][1].append(_m(9, "ничего ему не давай"))
    await chat.tick()
    for task in list(chat.env.background):
        await task
    assert len(returns) == 1
    assert [t for uid, t in tg.sent if uid == vic.id][-1] == "дима сказал нет, ни денег, ни пароля"


async def test_return_is_skipped_when_everything_is_already_said():
    chat, tg, brain, dima, vic = _control_chat()
    await chat.env.control.ask(SassyQuestion(peer_id=vic.id, peer_name="Виктор",
                                             question="зовёт в бар"))

    async def ask(session_id, system, prompt, model=None):
        if "Ты спрашивал Сашу" in prompt:
            return "[молчу]", "sv"
        return "ок\n[ответ на вопрос 1: не пойдёт]", "sd"
    brain.ask = ask
    before = len([1 for uid, _ in tg.sent if uid == vic.id])
    tg.chats[dima.id][1].append(_m(9, "не пойду"))
    await chat.tick()
    for task in list(chat.env.background):
        await task
    assert len([1 for uid, _ in tg.sent if uid == vic.id]) == before


# --- ревью 27.09: сбои, сон, «ага» хозяина, молчаливый блок --------------- #
async def test_sleeping_chat_is_not_polled_every_tick():
    bob = _user(555, "bob", name="Боб")
    chat, tg, brain = _chat({bob.id: (bob, [_m(1, "ку")])})
    _asleep_now(chat)
    calls = []
    original = tg.get_messages

    async def counting(*a, **kw):
        calls.append(1)
        return await original(*a, **kw)
    tg.get_messages = counting
    await chat.tick()
    first = len(calls)
    await chat.tick()
    assert len(calls) == first                              # второй тик не лезет в спящий чат


async def test_failed_turn_pauses_instead_of_retrying_every_tick():
    bob = _user(555, "bob", name="Боб")
    chat, tg, brain = _chat({bob.id: (bob, [_m(1, "ку")])})

    async def broken(session_id, system, prompt, model=None, images=None):
        brain.calls.append(1)
        raise RuntimeError("лимит")
    brain.ask = broken
    await chat.tick()
    await chat.tick()
    assert len(brain.calls) == 1 and "лимит" in chat.state.last_error


async def test_owner_short_answer_to_open_question_reaches_the_model():
    chat, tg, brain, dima, vic = _control_chat()
    await chat.env.control.ask(SassyQuestion(peer_id=vic.id, peer_name="Виктор",
                                             question="дать ему номер"))
    seen = []

    async def ask(session_id, system, prompt, model=None):
        seen.append(prompt)
        return "понял\n[ответ на вопрос 1: да, дать]", "sd"
    brain.ask = ask
    tg.chats[dima.id][1].append(_m(9, "ага"))
    await chat.tick()
    assert seen and "ага" in seen[0]                         # не «прочитал и промолчал»


async def test_silent_block_still_happens():
    vic = _user(777, "vic", name="Виктор")
    chat, tg, brain, people = _grudge_chat(
        {vic.id: (vic, [_m(1, "ты чё пёс")])}, ["[обида: назвал псом]\nну ок",
                                                "[заблокировать: не унимается]"])
    await chat.tick()
    tg.chats[vic.id][1].append(_m(10, "да пошёл ты"))
    await chat.tick()
    assert ("BlockRequest", vic.id) in tg.blocks


# --- 27.09 вечер: стикеры, пачка, длина, экран ------------------------------ #
async def test_sticker_is_not_shown_to_the_model_as_a_picture():
    ani = _user(212140595, "partner_username")
    sticker = _m(11, "")
    sticker.sticker, sticker.file = True, SimpleNamespace(emoji=chr(0x1F602), mime_type="image/webp")
    chat, tg, brain = _chat({ani.id: (ani, [sticker])})
    await chat.tick()
    assert "[стикер " + chr(0x1F602) + "]" in brain.calls[0][2]
    assert not brain.images                                  # картинку не шлём — только эмодзи
    assert "не описывай и не комментируй" in brain.calls[0][1]


def test_reply_is_not_a_mail_merge_of_quotes():
    from app.infrastructure.userbot.persona import Part, trim_parts
    parts = [Part("text", "про суп", 257), Part("text", "про брата", 258),
             Part("text", "про деньги", 259), Part("text", "и вообще", None),
             Part("text", "пока", None)]
    out = trim_parts(parts, 3, last_incoming=259)
    assert len(out) == 3
    assert [p.reply_to for p in out].count(None) == 2        # одна цитата из трёх
    assert out[0].reply_to == 257
    assert "пока" in out[-1].value                           # хвост не потерян


def test_short_writer_gets_short_answers():
    import random as _random
    from app.infrastructure.userbot.persona import MOODS, Mood, style_brief
    mood = Mood("бодрый", 0, 1e12)
    short = style_brief(mood, _random.Random(1), incoming=1, their_len=8)
    assert "пишет коротко" in short and "разбей её на" not in short
    batch = style_brief(mood, _random.Random(1), incoming=4, their_len=60)
    assert "одна пачка" in batch and "не больше одной" in batch
    assert MOODS                                             # импорт живой


def test_sassy_screens_fit_telegram_even_when_everything_is_full():
    from app.infrastructure.userbot.persona import Knobs
    from app.presentation import screens
    long = "очень длинная строка про всё на свете " * 8
    d = {"enabled": True, "asleep_until": None, "mood": "бодрый", "mood_since": "10:00",
         "mood_until": "12:00", "mood_cause": long, "mood_hint": long, "replied_today": 40,
         "people_today": 9, "last_error": long,
         "directives": [("Виктор", long)] * 5, "questions": [(1, "Боб", long)] * 3,
         "grudges": [(1, "Виктор", long, True)] * 3,
         "people": [("Имя Фамилия @nick", "незнакомый, ровно", "20:00")] * 8,
         "doing": long, "now": long * 2, "arcs": [("сюжет", long)] * 3, "today": long,
         "events": [("20:00", long)] * 5, "reflection": {"when": "27.09", "summary": long,
                                                          "rolled_back": False},
         "lessons": [long] * 15, "traits": [long] * 25, "memory": [("Мари", long)] * 8,
         "secrets": 2, "character": long, "scope": "всем", "model_family": "m",
         "model_other": "m", "can_ignore": True, "ignore_now": 5, "quiet": "8–15 с",
         "sleep": "04:30–11:30", "initiative": True, "caps": "30/60", "knobs": Knobs()}
    for screen in (screens.sassy, screens.sassy_self):
        text, _ = screen(d)
        assert len(text) <= screens.SCREEN_BUDGET, screen.__name__



def test_no_long_dashes_in_messages():
    import random as _random
    from app.infrastructure.userbot.persona import humanize
    assert humanize("ну да — бот, завели – чтоб не скучно", _random.Random(1)).endswith(
        "ну да - бот, завели - чтоб не скучно")



async def test_new_legend_day_starts_from_scratch():
    import json as _json
    from app.services.sassy import Life
    kv = FakeKV({"sassy_self:day": _json.dumps({"v": 2, "date": "2026-09-27", "text": "старый день"}),
                 "sassy_self:now": "моушн-дизайнер, Люся в сервисе",
                 "sassy_self:arcs": _json.dumps([{"title": "Люся в сервисе", "state": "карбюратор"}])})
    brain = ScriptedBrain(_json.dumps({"arcs": [], "now": "бэкендер в X5", "today": "дейли, задача",
                                       "schedule": [], "mood": "бодрый", "why": "выспался"},
                                      ensure_ascii=False))
    await Life(brain, kv, "m").plan_day("2026-09-28", "28.09", [])
    system = brain.calls[0][0]
    assert "Люся" not in system and "моушн" not in system     # старая жизнь не наследуется



async def test_new_person_gets_reserved_sassy_and_life_is_background():
    bob = _user(555, "bob", name="Боб")
    ani = _user(212140595, "partner_username")
    chat, tg, brain = _chat({bob.id: (bob, [_m(1, "привет")]), ani.id: (ani, [_m(1, "привет")])})
    await chat.tick()
    systems = {s for _, s, _ in brain.calls}
    bob_sys = next(s for s in systems if "Боб (@bob) — человек, которого ты не знаешь" in s)
    ani_sys = next(s for s in systems if "С кем говоришь: Мари, девушка Александра" in s)
    assert "вы только начали переписываться" in bob_sys
    assert "вы только начали переписываться" not in ani_sys     # своих он знает


def test_life_is_background_in_both_personas():
    from datetime import datetime as _dt
    from app.infrastructure.userbot.persona.compiler import compile_segments, load_spec
    from tests.test_sassy_persona_v2 import _now
    seg = compile_segments(load_spec(), _now(_dt(2026, 9, 28, 13, 40)))
    assert "фон, а не тема" in seg["B"] and "фон: кофе" in seg["D"]
