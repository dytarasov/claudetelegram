"""Автоответ аккаунта @assistant_account в личных переписках — живой собеседник Сасси.

Личность, настроение и манера — в infrastructure/userbot/persona. Здесь —
ядро: цикл, который замечает, кому Сасси должен ответить, и конвейер одного
ответа. Остальное разложено по механикам рядом:

  env        — общие зависимости, ключи kv, «кто есть кто»;
  transcript — как сообщение выглядит для модели;
  senses     — голосовые, картинки, цитаты;
  presence   — сон и «в сети»;
  delivery   — отправка пачки и журнал;
  knowledge  — память и что кому можно знать (правила видимости);
  control    — указания хозяина и вопросы к нему;
  routines   — фоновые дела: рефлексия, день, карточки, «написать первым»;
  dashboard  — экран хозяина.

Две просьбы человека, из которых это собрано.

«Пускай всем отвечает». Отвечаем в любой личной переписке с живым человеком.
Группы и каналы — нет: там «всем» означало бы влезать в чужие разговоры.
Ботов, служебный чат Telegram (777000) и самого себя пропускаем.

«С каждым челом своя сессия через ядро наше». Мозг — наш claude CLI, по
отдельной запертой сессии на собеседника (infrastructure/claude/oneshot.py):
сессия продолжается через --resume, и Сасси помнит, о чём говорили.

Почему каждый разговор — своя задача. Ответ растянут во времени: Сасси может
«не заметить» сообщение пару минут, начать печатать и замолчать, прислать
пачку с паузами. Если вести это в общем цикле, один задумчивый ответ держал бы
всех остальных. Поэтому цикл только замечает, кому должен, и запускает на
каждого собеседника свою задачу — не больше одной на человека одновременно.

Про бензин Сасси говорит только из находок мониторинга АИ-100: они приходят в
системный промпт на каждый ход вместе с текущим временем. Каждое сообщение
от имени аккаунта пишется в userbot_actions.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ...domain.models import SassyQuestion
from ...domain.ports import (KeyValueRepository, SassyControlRepository, SassyMemoryRepository,
                             UserbotActionRepository)
from ...infrastructure.claude.oneshot import OneShotClaude
from ...infrastructure.userbot import Userbot, UserbotNotReady
from ...infrastructure.userbot import sassy
from ...infrastructure.userbot.client import media_kind
from ...infrastructure.userbot.persona import (Knobs, Mood, Plan, closer_action,
                                               current_mood, extract_control, extract_memos,
                                               extract_mood, pick_mood, plan_reply, set_mood,
                                               split_long, split_reply, style_brief, tics_note,
                                               trim_parts)
from ...settings import Settings
from ..fuel_watch import FuelWatch
from ...infrastructure.userbot.persona.bonds import Bond, ignore_factor, pace_factor
from .cards import open_thread
from ...infrastructure.userbot.persona.compiler import ENERGY, NEW_ACQUAINTANCE
from ...infrastructure.userbot.persona import (BLOCK_RULES, GRUDGE_RULES, extract_feelings,
                                               identity_rule, sulk_note)
from .agent.tools import PeerContext
from .control import OwnerControl
from .grudges import Grudges
from .groups import Groups
from .persona_v2 import PersonaV2
from .delivery import Delivery
from .env import (LEGEND_SINCE, KV_ENABLED, KV_GAME, KV_IGNORED, KV_LAST, KV_MOOD, KV_SESSION, REASON_REPLY, Env,
                  People, is_person)
from .knowledge import Knowledge
from .presence import Presence, Wake
from .routines import Routines
from .senses import Perceived, Senses
from .transcript import as_line, clean_reply, display

log = logging.getLogger(__name__)

OPEN_THREAD_CHANCE = 0.6
# Сколько своих сообщений человеку — и он уже не «только начали».
NEW_REPLIES = 6
# Шанс смайлика в ходе персоны v2 — от того, как настроение относится к смайликам.
EMOJI_CHANCE = {"никогда": 0.0, "редко": 0.15, "иногда": 0.35}
SLEEP_RECHECK_S = 300
FAILURE_PAUSE_S = (60, 180, 600, 1800)
FOLLOW_UP_PROMPT = """Ты спрашивал Сашу, как быть с этим человеком, и он ответил:
{answers}

Что было в вашей переписке с тех пор, как ты спросил (свежее снизу):
{since}

Вернись к собеседнику с ответом Саши — сам, как будто уточнил и возвращаешься, \
своими словами, одним заходом. Не повторяй того, что ты ему уже сказал после \
вопроса. Если всё нужное уже сказано или разговор ушёл и возвращаться незачем — \
ответь ровно [молчу]."""
# Обиженный молчит хотя бы через раз.
SULK_IGNORE = 0.5
# Занятость по расписанию его дня (0 — свободен, 1 — занят, 2 — очень занят).
BUSY_PACE = (1.0, 1.8, 3.0)
BUSY_NOTES = ("",
              "Ты сейчас занят ({doing}): отвечаешь короче обычного; что занят, говоришь, "
              "только если спросят или если из-за этого не можешь ответить нормально.",
              "Ты сейчас очень занят ({doing}): совсем коротко, можешь сказать, что сейчас "
              "не можешь и напишешь позже.")
IGNORED_NOTE = ("\n(Часть этих сообщений ты уже читал раньше и тогда не ответил — "
                "был не в настроении. Можешь это обыграть или нет — как хочешь.)")


@dataclass(slots=True)
class ChatState:
    replies: dict[int, list[float]] = field(default_factory=dict)
    replied_today: int = 0
    people_today: set[int] = field(default_factory=set)
    day: str = ""
    last_error: str | None = None
    mood: Mood | None = None


@dataclass(slots=True)
class Turn:
    """Один ответ одному собеседнику — что известно на входе конвейера."""
    entity: object
    last: int | None            # на чём Сасси остановился в прошлый раз
    unread: int
    new: list                   # новое с прошлого ответа, от старых к новым
    wake: Wake

    @property
    def incoming(self) -> list:
        return [m for m in self.new if not getattr(m, "out", False)]

    @property
    def newest_id(self) -> int:
        return max((m.id for m in self.new), default=self.last or 0)


class SassyChat:
    def __init__(self, client: Userbot, brain: OneShotClaude, watch: FuelWatch,
                 kv: KeyValueRepository, actions: UserbotActionRepository,
                 settings: Settings, memory: SassyMemoryRepository | None = None,
                 control: SassyControlRepository | None = None,
                 reflector=None, stt=None, cards=None, life=None, style=None) -> None:
        self.env = Env(client, brain, kv, actions, settings, memory, control, reflector,
                       cards=cards, life=life)
        # Банк манеры (services/sassy/style.py) — может быть None, если эмбеддер
        # не настроен; тогда ход идёт без образцов стиля.
        self.style = style
        self.people = People(settings)
        self.state = ChatState()
        self._watch = watch
        self.senses = Senses(self.env, stt)
        self.presence = Presence(self.env, self.people)
        self.delivery = Delivery(self.env)
        self.knowledge = Knowledge(self.env, self.people)
        self.control = OwnerControl(self.env, self.people)
        self.grudges = Grudges(self.env, self.people, self.delivery)
        # Блок, который модель решила в ответе: исполняется после того, как
        # ушло последнее слово, — иначе оно не дошло бы.
        self._pending_block: dict[int, str] = {}
        self.routines = Routines(self)
        self.persona_v2 = PersonaV2(self)
        self.groups = Groups(self)
        self.running: dict[int, asyncio.Task] = {}
        self._snooze: dict[int, tuple[float, int | None]] = {}
        self._failures: dict[int, int] = {}

    @property
    def tz(self):
        return self.env.tz

    @property
    def watch(self) -> FuelWatch:
        return self._watch

    @property
    def scope(self) -> str:
        return self.people.scope

    async def enabled(self) -> bool:
        return (await self.env.kv.get(KV_ENABLED) or "1") == "1"

    async def toggle(self) -> bool:
        now = not await self.enabled()
        await self.env.kv.set(KV_ENABLED, "1" if now else "0")
        log.info("sassy.chat: toggled enabled=%s", now)
        return now

    def busy_with(self, entity_id: int) -> bool:
        task = self.running.get(entity_id)
        return task is not None and not task.done()

    def _snoozed(self, dialog) -> bool:
        until, msg_id = self._snooze.get(dialog.entity.id, (0.0, None))
        if time.monotonic() >= until:
            return False
        # Пауза «до нового сообщения» снимается, как только человек что-то
        # дописал: семья будит Сасси настойчивостью, и её третье сообщение
        # не должно ждать конца паузы.
        return msg_id is None or getattr(dialog.message, "id", None) == msg_id

    def snooze(self, entity_id: int, seconds: float, until_message: int | None = None) -> None:
        """Не возвращаться к человеку столько-то секунд.

        Нужно в двух случаях. Сасси спит: без паузы цикл каждые 10 секунд
        заново открывал бы каждую непрочитанную личку до утра, и два десятка
        ночных незнакомцев — это пара запросов в секунду к Telegram. И ход не
        удался (модель упала, лимит): без паузы тот же ход повторялся бы
        каждые 10 секунд, пока не починится.
        """
        self._snooze[entity_id] = (time.monotonic() + seconds, until_message)

    # ---- цикл ------------------------------------------------------------ #
    async def run_loop(self) -> None:
        while True:
            try:
                if await self.enabled():
                    await self.tick()
                    await self.routines.run()
            except asyncio.CancelledError:
                raise
            except UserbotNotReady as exc:
                self.state.last_error = str(exc)
            except Exception as exc:                               # noqa: BLE001
                self.state.last_error = str(exc)
                log.exception("sassy.chat: tick failed")
            await asyncio.sleep(self.env.s.sassy_chat_tick_s)

    async def tick(self) -> int:
        """Заметить, кому Сасси должен ответить, и запустить разговор. Сам ответ — в задаче."""
        env = self.env
        async with env.client.connected() as client:
            dialogs = await client.get_dialogs(limit=env.s.sassy_chat_scan)
            await self.presence.settle(client, busy=any(not t.done() for t in self.running.values()))
        env.dialogs = dialogs
        started = 0
        for d in dialogs:
            self.people.note(d)
            if not self.eligible(d) or not await self._owes_reply(d):
                continue
            if self.busy_with(d.entity.id) or self._snoozed(d):
                continue            # уже идёт ответ, или ждём (спит, отдыхаем после сбоя)
            self.running[d.entity.id] = asyncio.create_task(
                self._converse(d.entity, d.unread_count), name=f"sassy-{d.entity.id}")
            started += 1
        # Группы — отдельным путём и только там, где хозяин включил (groups.py).
        started += await self.groups.tick(dialogs)
        return started

    async def drain(self) -> None:
        """Дождаться всех идущих разговоров. Нужно тестам и остановке."""
        tasks = [t for t in [*self.running.values(), *self.groups.running.values()] if not t.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def eligible(self, dialog) -> bool:
        """Личка с живым человеком — остальное не наше дело."""
        return is_person(dialog) and (self.env.s.sassy_chat_reply_all
                                      or self.people.is_family(dialog.entity))

    async def _owes_reply(self, dialog) -> bool:
        """Должен ли Сасси ответить: последнее сообщение — от собеседника, и
        оно новее того, на чём Сасси остановился (или проигнорировал).

        Раньше поводом было «есть непрочитанное». Но если бот перезапускался
        между «прочитал» и «ответил», сообщение оставалось прочитанным без
        ответа — и новый процесс его уже никогда не видел. Так Мари осталась
        без ответа на «родной, не хотела тебя обидеть». Позиция в kv
        переживает перезапуск, непрочитанность — нет.
        """
        msg = getattr(dialog, "message", None)
        if msg is None or getattr(msg, "out", False):
            return False
        uid = dialog.entity.id
        raw = await self.env.kv.get(f"{KV_LAST}{uid}")
        if raw is None or not raw.isdigit():
            # Этому человеку ещё не отвечали: тогда повод — непрочитанное.
            return bool(getattr(dialog, "unread_count", 0))
        ignored = await self.env.kv.get(f"{KV_IGNORED}{uid}")
        done = max(int(raw), int(ignored) if ignored and ignored.isdigit() else 0)
        return msg.id > done

    async def _converse(self, entity, unread: int) -> None:
        try:
            async with self.env.client.connected() as client:
                await self._answer(client, entity, unread)
            self._failures.pop(entity.id, None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:                                   # noqa: BLE001
            # Пауза растёт со сбоями подряд: 1, 3, 10, 30 минут.
            n = self._failures[entity.id] = self._failures.get(entity.id, 0) + 1
            self.snooze(entity.id, FAILURE_PAUSE_S[min(n, len(FAILURE_PAUSE_S)) - 1])
            self.state.last_error = f"{display(entity)}: {exc}"
            log.warning("sassy.chat: reply to %s failed n=%d: %s", entity.id, n, exc)

    # ---- настроение ------------------------------------------------------ #
    async def mood(self) -> Mood:
        """Настроение на сейчас. Меняется само по сроку и изредка — вдруг."""
        env = self.env
        saved = Mood.load(await env.kv.get(KV_MOOD))
        mood, changed = current_mood(saved, datetime.now(env.tz).hour, time.time(), env.rng)
        if changed:
            await env.kv.set(KV_MOOD, mood.dump())
            log.info("sassy.chat: mood changed to %s until=%s", mood.name,
                     datetime.fromtimestamp(mood.until, env.tz).strftime("%H:%M"))
        self.state.mood = mood
        return mood

    async def _feel(self, name: str, entity) -> None:
        """Настроение сменилось от разговора — сохранить для всех чатов."""
        current = self.state.mood
        if current is not None and current.name == name:
            return
        await self.set_mood(name, f"разговор с {self.people.title(entity)}")

    async def set_mood(self, name: str, cause: str) -> Mood:
        """Сменить настроение по причине — разговор, утро, кнопка хозяина."""
        mood = set_mood(name, time.time(), self.env.rng, cause=cause)
        await self.env.kv.set(KV_MOOD, mood.dump())
        self.state.mood = mood
        log.info("sassy.chat: mood set to %s cause=%s", name, cause[:60])
        return mood

    async def shake_mood(self) -> Mood:
        """Сменить настроение на случайное прямо сейчас — кнопкой с экрана."""
        env = self.env
        current = self.state.mood or Mood.load(await env.kv.get(KV_MOOD))
        mood = pick_mood(datetime.now(env.tz).hour, time.time(), env.rng,
                         avoid=current.name if current else None)
        mood.cause = "встряхнул хозяин"
        await env.kv.set(KV_MOOD, mood.dump())
        self.state.mood = mood
        log.info("sassy.chat: mood shaken by owner to %s", mood.name)
        return mood

    async def knobs(self) -> Knobs:
        return await self.env.reflector.knobs() if self.env.reflector else Knobs()

    async def bond(self, entity) -> Bond:
        """Как Сасси сейчас относится к человеку (persona/bonds.py)."""
        base = self.people.base_bond(entity)
        return await self.env.cards.bond(entity.id, base) if self.env.cards else base

    # ---- конвейер ответа ------------------------------------------------- #
    async def _answer(self, client, entity, unread: int) -> int:
        """Один ответ: вход → план → дождаться тишины → прочитать → подумать →
        написать → доставить → запомнить позицию. Вернёт 1, если ответил."""
        turn = await self._begin(client, entity, unread)
        if turn is None:
            return 0
        env = self.env
        mood = await self.mood()
        knobs = await self.knobs()
        bond = await self.bond(entity)
        busy, doing = await env.life.busy(datetime.now(env.tz)) if env.life else (0, "")
        grudge = await self.grudges.sulk(entity)
        plan = self._plan(turn, mood, knobs, bond)
        # Занятой отвечает позже: работает, едет, на созвоне (life.py).
        plan.read_after *= BUSY_PACE[busy]
        chance = mood.traits.ignore * ignore_factor(bond)
        if grudge:
            # Обиженный не торопится и через раз молчит (persona/grudge.py).
            plan.read_after *= 2.0
            chance = max(chance, SULK_IGNORE)
        # Замедления перемножаются (неприязнь × занят × обижен — до ×8); выше
        # двух обычных потолков — это уже не характер, а пропажа на час.
        plan.read_after = min(plan.read_after, 2 * env.s.sassy_max_read_after_s)

        ignored_before = await self._ignored_before(turn)
        if await self._maybe_ignore(client, turn, mood, plan, ignored_before, chance):
            return 0

        # Дать дописать. Люди пишут пачкой («слуша / й / сасси / …»), и
        # отвечать на первое сообщение, пока человек ещё печатает, — значит
        # потом ответить второй раз на хвост. Ждём, пока он помолчит.
        waited = await self._wait_quiet(client, turn)
        # «ок», «спс», одинокий смайлик — на такое не отвечают.
        if await self._close_quietly(client, turn, plan, waited):
            return 0

        # Не сразу увидел → прочитал → подумал. Ожидание тишины уже было
        # частью «не сразу увидел» — вычитаем, чтобы не копить паузы.
        await env.sleep(max(0.0, plan.read_after - waited))
        await self.presence.online(client)
        await client.send_read_acknowledge(entity)
        await env.sleep(plan.think)
        # Иногда — начал печатать и бросил, потом вернулся.
        if plan.fake_typing is not None:
            typing, idle = plan.fake_typing
            async with client.action(entity, "typing"):
                await env.sleep(typing)
            await env.sleep(idle)

        # Печатает, пока модель думает. Всё дописанное за паузы — в ответ.
        async with client.action(entity, "typing"):
            turn.new = await self._since(client, entity, turn.last, unread)
            their = await self._their_length(client, entity)
            recent = await self.recent_out(client, entity)
            # Подсказки хода — общие для обеих персон; v1 получает их вместе со
            # style_brief, v2 — в сегменте D рядом с ручками (turn_knobs).
            notes = [x for x in (
                turn.wake.note, tics_note(recent), await self._open_thread_hint(client, turn),
                BUSY_NOTES[busy].format(doing=doing) if busy else "",
                sulk_note(grudge) if grudge else "") if x]
            style = "\n\n".join([style_brief(mood, env.rng, knobs, len(turn.incoming), their),
                                  *notes])
            turn_knobs = self._turn_knobs(turn, mood, their, recent, bool(grudge),
                                          await self._gap_hours(client, turn))
            seen = await self.senses.perceive(client, entity, turn.new, self.people.name(entity))
            reply = await self._compose(entity, turn.new, style, ignored_before, seen,
                                        notes, turn_knobs)
        composed_up_to = turn.newest_id
        last_incoming = max((m.id for m in turn.incoming), default=composed_up_to)
        # На одно сообщение — до трёх в ответ, на пачку — до четырёх.
        parts = trim_parts(split_long(split_reply(reply)),
                           3 if len(turn.incoming) <= 2 else 4, last_incoming)
        if not parts:
            # Молча — но решённое моделью (блок) всё равно исполняется: иначе
            # он висел бы до следующего ответа этому человеку.
            await env.kv.set(f"{KV_LAST}{entity.id}", str(composed_up_to))
            await self._carry_out_block(client, entity)
            return 0

        sent = await self.delivery.send(client, entity, parts, plan,
                                        known_ids={m.id for m in turn.new},
                                        react_to=last_incoming, warmed_up=True)
        await client.send_read_acknowledge(entity)
        self.presence.touched()
        await self._settle_position(client, entity, composed_up_to, sent.ids)
        await self._carry_out_block(client, entity)
        await env.kv.set(f"{KV_IGNORED}{entity.id}", "0")
        await self.delivery.audit(entity, sent.body, sent.ids[-1] if sent.ids else 0)
        self.count(entity.id)
        log.info("sassy.chat: replied to user=%s parts=%d mood=%s", entity.id, len(parts), mood.name)
        return 1

    async def _begin(self, client, entity, unread: int) -> Turn | None:
        """Вход конвейера: что нового, не спит ли, не старьё ли, не потолок ли."""
        env = self.env
        key_last = f"{KV_LAST}{entity.id}"
        raw = await env.kv.get(key_last)
        last = int(raw) if raw and raw.isdigit() else None
        new = await self._since(client, entity, last, unread)
        turn = Turn(entity, last, unread, new, Wake())
        if not turn.incoming:
            await client.send_read_acknowledge(entity)
            await env.kv.set(key_last, str(turn.newest_id))
            return None
        turn.wake = self.presence.wake(entity, turn.incoming)
        if turn.wake.later:
            # Спит — сообщение подождёт непрочитанным. Заглянем через пять
            # минут: разбудить может только новое сообщение семьи.
            self.snooze(entity.id, SLEEP_RECHECK_S, until_message=turn.newest_id)
            return None
        age_min = self._age_min(turn)
        stale = age_min > env.s.sassy_chat_stale_min and not turn.wake.note
        if stale or not self._may_reply(entity.id):
            # Старое после простоя или упёрлись в потолок: помечаем прочитанным,
            # чтобы не возвращаться к этому каждый тик.
            await client.send_read_acknowledge(entity)
            await env.kv.set(key_last, str(turn.newest_id))
            return None
        return turn

    @staticmethod
    def _age_min(turn: Turn) -> float:
        newest = max(m.date for m in turn.incoming)
        return (datetime.now(timezone.utc) - newest).total_seconds() / 60

    def _plan(self, turn: Turn, mood: Mood, knobs: Knobs, bond: Bond) -> Plan:
        env = self.env
        plan = plan_reply(mood.traits, env.rng, env.s.sassy_max_read_after_s, knobs)
        # К тем, кто нравится, подходит быстрее; к неприятным — не торопится.
        plan.read_after *= pace_factor(bond)
        if (self._age_min(turn) > 1.0 or turn.wake.night) and plan.read_after > 10:
            # Сообщение уже висит без ответа — скорее всего, бот перезапускался
            # посреди прошлой попытки (или это ночное). Второй раз «не сразу
            # увидел» — это уже не характер, а человек, который ждёт дважды.
            plan.read_after = env.rng.uniform(1, 5)
            plan.notes = [n for n in plan.notes if n != "не сразу увидел"]
        if plan.notes:
            log.info("sassy.chat: user=%s mood=%s plan=%s", turn.entity.id, mood.name,
                     ", ".join(plan.notes))
        return plan

    async def _ignored_before(self, turn: Turn) -> bool:
        raw = await self.env.kv.get(f"{KV_IGNORED}{turn.entity.id}")
        return bool(raw and raw.isdigit() and int(raw) > (turn.last or 0))

    async def _maybe_ignore(self, client, turn: Turn, mood: Mood, plan: Plan,
                            ignored_before: bool, chance: float) -> bool:
        """Иногда — прочитать и не ответить: такое настроение. Двух игноров
        подряд одному человеку не бывает, иначе это выглядит как поломка.
        Хозяина не игнорируем никогда: он даёт указания и отвечает на
        вопросы, и потерянная команда — это уже не характер, а поломка."""
        env, entity = self.env, turn.entity
        if (not env.s.sassy_chat_can_ignore or ignored_before
                or self.people.is_owner(entity) or env.rng.random() >= chance):
            return False
        await env.sleep(plan.read_after)
        await client.send_read_acknowledge(entity)
        await env.kv.set(f"{KV_IGNORED}{entity.id}", str(turn.newest_id))
        log.info("sassy.chat: ignored user=%s mood=%s", entity.id, mood.name)
        return True

    async def _open_thread_hint(self, client, turn: Turn) -> str:
        """Новый разговор после перерыва — повод вернуться к открытому.

        Знакомого делает знакомым то, что он помнит незаконченное: «ну чё,
        сдала экзамен?». Открытое лежит в карточке человека; подсказываем его
        только в начале разговора (до этого тишина хотя бы 3 часа) и не
        всегда — иначе каждое «привет» превратится в допрос.
        """
        env, entity = self.env, turn.entity
        if env.cards is None or not turn.new or env.rng.random() >= OPEN_THREAD_CHANCE:
            return ""
        card = await env.cards.get(entity.id)
        thread = open_thread(card.card) if card is not None else None
        if not thread:
            return ""
        first = turn.new[0]
        before = await client.get_messages(entity, limit=1, offset_id=first.id)
        if before and (first.date - before[0].date).total_seconds() < 3 * 3600:
            return ""
        return (f"Вы давно не говорили. Между вами осталось открытое: «{thread}». Если к месту — "
                f"вспомни или спроси об этом сам, между делом, а не с порога.")

    async def _close_quietly(self, client, turn: Turn, plan: Plan, waited: float) -> bool:
        """«ок», «спс», одинокий смайлик — прочитать и, может быть, поставить
        реакцию; модель не зовём (правило — persona.manner.closer_action)."""
        env, entity = self.env, turn.entity
        new = await self._since(client, entity, turn.last, turn.unread)
        incoming = [m for m in new if not getattr(m, "out", False)]
        if not incoming or any(media_kind(m) or getattr(m, "action", None) for m in incoming):
            return False
        # «ага» хозяина, пока у Сасси к нему открытый вопрос, — это ответ на
        # вопрос, а не конец разговора: его разбирает модель.
        if (self.people.is_owner(entity) and env.control is not None
                and await env.control.open_questions()):
            return False
        mine = await self.recent_out(client, entity, limit=10)
        action = closer_action([getattr(m, "message", "") or "" for m in incoming],
                               mine[-1] if mine else None, env.rng)
        if action is None:
            return False
        await env.sleep(max(0.0, plan.read_after - waited))
        await self.presence.online(client)
        await client.send_read_acknowledge(entity)
        journal = ""
        if action != "read":
            await env.sleep(env.rng.uniform(1.0, 4.0))
            journal = await self.delivery.react(client, entity, incoming[-1].id, action)
        self.presence.touched()
        await env.kv.set(f"{KV_LAST}{entity.id}", str(max(m.id for m in new)))
        await self.delivery.audit(entity, journal, incoming[-1].id)
        log.info("sassy.chat: no reply needed user=%s action=%s", entity.id,
                 "read" if action == "read" else "reaction")
        return True

    async def _wait_quiet(self, client, turn: Turn) -> float:
        """Подождать, пока собеседник перестанет писать. Вернёт, сколько ждали.

        Тишина — случайные 8–15 секунд с последнего его сообщения: так делает
        человек, который видит, что ему пишут, и дожидается конца мысли.
        Каждое новое сообщение отодвигает ответ, но не дальше потолка —
        иначе тот, кто пишет без остановки, не получил бы ответа вовсе.
        """
        env = self.env
        quiet = env.rng.uniform(env.s.sassy_quiet_min_s, env.s.sassy_quiet_max_s)
        started = time.monotonic()
        while True:
            msgs = await self._since(client, turn.entity, turn.last, turn.unread)
            incoming = [m for m in msgs if not getattr(m, "out", False)]
            if not incoming:
                break
            silent = (datetime.now(timezone.utc) - max(m.date for m in incoming)).total_seconds()
            if silent >= quiet or time.monotonic() - started >= env.s.sassy_quiet_cap_s:
                break
            await env.sleep(min(quiet - silent, 5.0) + 0.5)
        return time.monotonic() - started

    async def _settle_position(self, client, entity, composed_up_to: int, sent_ids: list[int]) -> None:
        """Позиция в переписке. Если, пока Сасси писал, собеседник дописал ещё,
        останавливаемся на том, что ушло в модель: дописанное подхватит
        следующий проход. Иначе — за нашими сообщениями, чтобы они не
        вернулись к модели как «новое»."""
        after = [m for m in await client.get_messages(entity, min_id=composed_up_to, limit=20)
                 if not getattr(m, "out", False)]
        if after:
            top = composed_up_to
        else:
            newest = await client.get_messages(entity, limit=1)
            top = max([composed_up_to, *sent_ids, *(m.id for m in newest)])
        await self.env.kv.set(f"{KV_LAST}{entity.id}", str(top))

    @staticmethod
    async def _since(client, entity, last: int | None, unread: int) -> list:
        """Новое с прошлого ответа, от старых к новым.

        Если этому человеку ещё не отвечали, «новое» — это его непрочитанные
        сообщения плюс немного перед ними для контекста, но не вся история.
        """
        if last is not None:
            msgs = list(await client.get_messages(entity, min_id=last, limit=50))
        else:
            msgs = list(await client.get_messages(entity, limit=max(unread, 1) + 4))
        msgs.reverse()
        return msgs

    def _turn_knobs(self, turn: Turn, mood: Mood, their: float, recent: list[str],
                    dry: bool, gap_h: float) -> dict:
        """Ручки хода для персоны v2 (сегмент D): сколько сообщений, какой длины,
        можно ли вопрос и смайлик. Считает код — модель в цифрах не держится."""
        rng = self.env.rng
        asked = sum(1 for t in recent[-2:] if t.rstrip().rstrip(")").rstrip().endswith("?"))
        n = len(turn.incoming)
        return {
            "n_msgs": 1 if their < 30 and n <= 2 else min(3, max(1, n)),
            "target_len": int(min(220, max(12, their * rng.uniform(0.7, 1.3)))),
            "question_ok": asked < 2 and rng.random() < 0.35,
            "emoji_ok": rng.random() < EMOJI_CHANCE.get(mood.traits.emoji, 0.2),
            "dry": dry,
            "gap_h": gap_h,
        }

    @staticmethod
    async def _gap_hours(client, turn: Turn) -> float:
        """Сколько часов молчали до этих сообщений."""
        if not turn.new:
            return 0.0
        first = turn.new[0]
        try:
            before = await client.get_messages(turn.entity, limit=1, offset_id=first.id)
        except Exception:                                          # noqa: BLE001
            return 0.0
        if not before or not getattr(before[0], "date", None):
            return 0.0
        return max(0.0, (first.date - before[0].date).total_seconds() / 3600)

    @staticmethod
    async def _their_length(client, entity) -> float:
        """Средняя длина последних сообщений собеседника — чтобы отвечать в
        том же темпе: на «ну да» не присылать рассказ."""
        try:
            msgs = list(await client.get_messages(entity, limit=20))
        except Exception:                                          # noqa: BLE001
            return 60.0
        texts = [len(m.message) for m in msgs
                 if not getattr(m, "out", False) and getattr(m, "message", None)][:10]
        return sum(texts) / len(texts) if texts else 60.0

    @staticmethod
    async def recent_out(client, entity, limit: int = 30) -> list[str]:
        """Последние собственные сообщения Сасси в этом чате — для счёта тиков."""
        try:
            msgs = list(await client.get_messages(entity, limit=limit))
        except Exception:                                          # noqa: BLE001
            return []
        return [m.message for m in reversed(msgs)
                if getattr(m, "out", False) and getattr(m, "message", None)]

    # ---- ход модели ------------------------------------------------------ #
    async def system(self, entity, style: str) -> str:
        """Системный промпт на ход — один для ответа, возврата и «написать первым»."""
        env = self.env
        facts = sassy.sightings_text(self._watch.recent_sightings(6.0))
        now = datetime.now(env.tz).strftime("%d.%m %H:%M, %A")
        self_notes = "\n\n".join(x for x in (
            await env.life.block(datetime.now(env.tz)) if env.life else "",
            await env.reflector.self_block() if env.reflector else "") if x)
        # Правила обиды — всем; правила блока — только тем, кого блокировать
        # можно: семье о блоке и знать незачем.
        rules = "\n\n".join(x for x in (
            NEW_ACQUAINTANCE if await self.is_new(entity) else "",
            await self.control.block(entity), GRUDGE_RULES,
            "" if self.people.is_family(entity) else BLOCK_RULES,
            identity_rule(await self.in_game(entity))) if x)
        return sassy.dialog_system(self.people.about(entity), facts, now, style,
                                   await self.knowledge.broadcasts(),
                                   await self.knowledge.world(entity), rules, self_notes)

    async def _session_key(self, entity) -> str:
        """Сессии у ядер свои: переписка, начатая v1, не продолжается в v2."""
        engine = await self.env.brain.engine() if hasattr(self.env.brain, "engine") else "claude"
        return (f"{KV_SESSION}{entity.id}" if engine == "claude"
                else f"sassy_chat:session:{engine}:v3:{entity.id}")

    async def think(self, entity, style: str, prompt: str,
                    images: list[tuple[str, bytes]] | None = None, incoming: str = "",
                    notes: list[str] | None = None, turn_knobs: dict | None = None) -> str:
        """Ход модели в сессии этого собеседника. Вернёт ответ без пометок —
        пометки (указания, память, настроение) к этому моменту исполнены.

        Ядро v2 с персоной v2 собирает промпт компилятором сегментов
        (persona_v2.py): A+B+C — системный, D — припиской к сообщению."""
        env = self.env
        key = await self._session_key(entity)
        session = await env.kv.get(key)
        turn_note = ""
        # Банк манеры: образцы того, как хозяин сам отвечает в похожих
        # ситуациях. Собираются кодом по входящему сообщению (incoming — то, на
        # что Сасси сейчас отвечает; при «написать первым» его нет, тогда по
        # prompt). Незнакомцу — только обезличенные образцы. Пустая строка, если
        # банк выключен или пуст: ход идёт как раньше.
        style_refs = ""
        if self.style is not None:
            style_refs = await self.style.refs(
                incoming or prompt,
                include_private=self.people.is_family(entity),
                energy=ENERGY.get((self.state.mood.name if self.state.mood else ""), 0.5))
        if await self.engine() == "agent" and env.s.sassy_persona_v2:
            # v2: образцы идут отдельной припиской в сегмент D (меняются от хода
            # к ходу — в системный префикс нельзя, сбили бы кэш).
            base_notes = notes if notes is not None else [x for x in [style] if x]
            if style_refs:
                base_notes = [*base_notes, style_refs]
            system, turn_note = await self.persona_v2.build(
                entity, base_notes, incoming, turn_knobs)
        else:
            # v1 (claude CLI): единый системный промпт — дописываем образцы в
            # конец, это и есть «переменная» часть хода.
            system = await self.system(entity, style)
            if style_refs:
                system = system + "\n\n" + style_refs
        kwargs: dict = {"model": self.people.model_for(entity)}
        if images:
            kwargs["images"] = images
        if getattr(env.brain, "accepts_peer", False):
            kwargs["peer"] = PeerContext(role=self.people.role(entity),
                                         name=self.people.name(entity),
                                         family_marks=self.people.family_marks,
                                         incoming=incoming, turn_note=turn_note)
        text, used = await env.brain.ask(session, system, prompt, **kwargs)
        if used != session:
            await env.kv.set(key, used)
        return await self._digest(entity, text)

    async def _compose(self, entity, new: list, style: str, ignored_before: bool,
                       seen: Perceived, notes: list[str] | None = None,
                       turn_knobs: dict | None = None) -> str:
        name = self.people.name(entity)
        lines = [as_line(m, name, seen.extra, seen.quoted) for m in new]
        session = await self.env.kv.get(await self._session_key(entity))
        recap = await self._recap(entity, new, name) if not session else ""
        prompt = (recap + "Новое в переписке с твоего прошлого ответа (строки «Ты:» — это ушло "
                  "от аккаунта, в том числе автоматом, например уведомление о бензине):\n"
                  + "\n".join(lines)
                  + (IGNORED_NOTE if ignored_before else "")
                  + ("\n(Фото из этих сообщений приложены к этому ходу — ты их видишь.)"
                     if seen.images else "")
                  + "\n\nОтветь как Сасси, в манере, описанной выше.")
        incoming = "\n".join(getattr(m, "message", "") or "" for m in new
                              if not getattr(m, "out", False))
        return await self.think(entity, style, prompt, seen.images, incoming, notes, turn_knobs)

    async def _digest(self, entity, text: str) -> str:
        """Снять с ответа модели служебные пометки и исполнить их."""
        text, control = extract_control(text)
        await self.control.apply(entity, control, self._follow_up)
        text, memos = extract_memos(text)
        await self.knowledge.remember(entity, memos)
        text, felt = extract_mood(text)
        if felt:
            await self._feel(felt, entity)
        text, feelings = extract_feelings(text)
        block = await self.grudges.apply(entity, feelings)
        if block:
            self._pending_block[entity.id] = block
        return clean_reply(text, limit=3000)

    async def _carry_out_block(self, client, entity) -> None:
        reason = self._pending_block.pop(entity.id, None)
        if reason:
            await self.grudges.block(client, entity, reason)

    async def _recap(self, entity, new: list, name: str) -> str:
        """Начало новой сессии: что было в переписке до этого, из Telegram.

        Сессия — память модели, но история у Telegram полнее: там и то, что
        ушло мимо модели (уведомления, прошлые версии Сасси). Новой сессии
        отдаём последние сообщения перед новыми, чтобы она продолжила разговор,
        а не начала знакомство заново.
        """
        first = min((m.id for m in new), default=None)
        try:
            async with self.env.client.connected() as client:
                kwargs = {"limit": 20}
                if first is not None:
                    kwargs["offset_id"] = first
                older = list(await client.get_messages(entity, **kwargs))
        except Exception:                                          # noqa: BLE001
            return ""
        older = [m for m in reversed(older)
                 if getattr(m, "date", None) is None or m.date >= LEGEND_SINCE]
        if not older:
            return ""
        return ("Что было в этой переписке раньше (ты это уже знаешь, просто напоминание):\n"
                + "\n".join(as_line(m, name) for m in older) + "\n\n")

    async def speak(self, client, entity, text: str, reason: str) -> list[int]:
        """Сказать готовое самому, не в ответ на сообщение: возврат с ответом
        хозяина, «написать первым». Реакций и цитат тут нет — отвечать не на что."""
        parts = [p for p in split_long(split_reply(text)) if p.kind in ("text", "sticker", "gif")]
        if not parts:
            return []
        mood = self.state.mood or await self.mood()
        plan = plan_reply(mood.traits, self.env.rng, self.env.s.sassy_max_read_after_s,
                          await self.knobs())
        await self.presence.online(client)
        sent = await self.delivery.send(client, entity, parts, plan)
        self.presence.touched()
        await self.delivery.audit(entity, sent.body, sent.ids[-1] if sent.ids else 0, reason)
        await self._carry_out_block(client, entity)
        return sent.ids

    async def _follow_up(self, questions: list[SassyQuestion]) -> None:
        """Хозяин ответил — вернуться к собеседнику с ответом, в его же сессии.

        Один возврат на человека, сколько бы вопросов про него ни закрылось
        разом. В очереди с обычными ответами: пока Сасси отвечает этому
        человеку, возврат ждёт, а пока идёт возврат, обычный ответ не
        начнётся, — иначе два захода шли бы параллельно и повторяли друг
        друга. И модель видит, что уже было сказано с момента вопроса: если
        всё сказано или разговор ушёл — промолчит.
        """
        env, peer_id = self.env, questions[0].peer_id
        running = self.running.get(peer_id)
        if running is not None and not running.done():
            await asyncio.wait([running])
        self.running[peer_id] = asyncio.current_task()
        ids = ", ".join(str(q.id) for q in questions)
        try:
            async with env.client.connected() as client:
                entity = await client.get_entity(peer_id)
                since = min((q.created_at for q in questions if q.created_at), default=None)
                recent = [m for m in reversed(list(await client.get_messages(entity, limit=30)))
                          if since is None or (m.date and m.date >= since)]
                name = self.people.name(entity)
                prompt = FOLLOW_UP_PROMPT.format(
                    answers="\n".join(f"- ты спросил: «{q.question}» — Саша: «{q.answer}»"
                                       for q in questions),
                    since="\n".join(as_line(m, name) for m in recent) or "ничего")
                async with client.action(entity, "typing"):
                    await env.sleep(env.rng.uniform(2, 6))
                    text = await self.think(entity, "", prompt)
                sent = await self.speak(client, entity, text, REASON_REPLY)
                newest = await client.get_messages(entity, limit=1)
                top = max([*sent, *(m.id for m in newest)], default=0)
                if top:
                    # Всё, что человек успел написать, возврат уже учёл.
                    await env.kv.set(f"{KV_LAST}{peer_id}", str(top))
                if sent:
                    self.count(peer_id)
            log.info("sassy.chat: follow-up q=%s user=%s sent=%d", ids, peer_id, len(sent))
        except Exception:                                          # noqa: BLE001
            log.warning("sassy.chat: follow-up failed q=%s", ids, exc_info=True)

    # ---- потолки --------------------------------------------------------- #
    def _may_reply(self, user_id: int) -> bool:
        """Потолки ответов в час — на собеседника и на всех разом: защита от
        петли с чужим ботом и от того, чтобы толпа не выела подписку."""
        now = time.monotonic()
        replies = self.state.replies
        for uid in list(replies):
            replies[uid] = [t for t in replies[uid] if now - t < 3600]
        mine = len(replies.get(user_id, []))
        total = sum(len(v) for v in replies.values())
        s = self.env.s
        if mine >= s.sassy_chat_max_per_hour or total >= s.sassy_chat_max_per_hour_total:
            log.warning("sassy.chat: hourly cap reached user=%s mine=%d total=%d",
                        user_id, mine, total)
            return False
        return True

    def count(self, user_id: int) -> None:
        """Учесть ответ: для потолков в час и счётчика за день."""
        self.state.replies.setdefault(user_id, []).append(time.monotonic())
        today = datetime.now(self.env.tz).strftime("%Y-%m-%d")
        if self.state.day != today:
            self.state.day, self.state.replied_today = today, 0
            self.state.people_today = set()
        self.state.replied_today += 1
        self.state.people_today.add(user_id)
        self.state.last_error = None

    # ---- для экрана хозяина --------------------------------------------- #
    async def dashboard(self) -> dict:
        from .dashboard import collect
        return await collect(self)

    async def reflect_now(self) -> dict | None:
        return await self.routines.reflect_now()

    async def rollback_reflection(self) -> bool:
        reflector = self.env.reflector
        return await reflector.rollback_last() if reflector else False

    async def drop_all_directives(self) -> int:
        return await self.control.drop_all()

    async def game_enabled(self) -> bool:
        raw = await self.env.kv.get(KV_GAME)
        return self.env.s.sassy_game_family if raw is None else raw == "1"

    async def toggle_game(self) -> bool:
        now = not await self.game_enabled()
        await self.env.kv.set(KV_GAME, "1" if now else "0")
        log.info("sassy.chat: family game toggled enabled=%s", now)
        return now

    async def is_new(self, entity) -> bool:
        """Только начали переписываться: не семья, карточки ещё нет и сам Сасси
        написал этому человеку меньше NEW_REPLIES сообщений (после смены легенды)."""
        if self.people.is_family(entity):
            return False
        card = await self.env.cards.get(entity.id) if self.env.cards else None
        if card is not None and card.card:
            return False
        try:
            async with self.env.client.connected() as client:
                msgs = list(await client.get_messages(entity, limit=20))
        except Exception:                                          # noqa: BLE001
            return False
        mine = [m for m in msgs if getattr(m, "out", False)
                and (getattr(m, "date", None) is None or m.date >= LEGEND_SINCE)]
        return len(mine) < NEW_REPLIES

    async def in_game(self, entity) -> bool:
        """Игра «человек или бот» — только с семьёй, которая знает правила.
        Незнакомцу — никогда: он не знает, что говорит с ботом."""
        return self.people.is_family(entity) and await self.game_enabled()

    async def engine(self) -> str:
        return await self.env.brain.engine() if hasattr(self.env.brain, "engine") else "claude"

    async def set_engine(self, name: str) -> str:
        return await self.env.brain.set_engine(name)

    async def initiative_enabled(self) -> bool:
        return await self.routines.initiative_enabled()

    async def toggle_initiative(self) -> bool:
        return await self.routines.toggle_initiative()

    async def unblock(self, peer_id: int) -> bool:
        return await self.grudges.unblock(peer_id, "хозяин")

    async def forgive(self, peer_id: int) -> None:
        await self.grudges.forgive(peer_id)

    def asleep(self, now: datetime | None = None):
        return self.presence.asleep(now)

