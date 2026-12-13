"""Фоновые дела Сасси — то, что он делает не в ответ на сообщение.

  • рефлексия (RSI) — раз в несколько часов перечитать переписки и сделать
    выводы о себе (services/sassy/reflect.py);
  • день — раз в сутки после подъёма собрать «кто я сейчас» и «мой день»;
  • карточки людей — переписать карточку, когда разговор затих;
  • написать первым — изредка и только семье.

Каждое дело проверяется раз в десять минут из общего цикла: дёшево (без
модели, пока не пора) и не спорит с ответами.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

from ...infrastructure.userbot.persona import INITIATIVE_PROMPT, SILENT, style_brief, tics_note
from ...infrastructure.userbot.persona.bonds import reach_factor
from .env import (KV_INIT_TRIED, KV_INITIATED, KV_INITIATIVE, KV_LAST, REASON_FIRST,
                  REASON_REPLY, is_person)
from .life import KV_NEXT_EVENT
from .reflect import FEEDBACK, due
from .transcript import as_line

log = logging.getLogger(__name__)

CHECK_EVERY_S = 600


class Every:
    """«Не чаще, чем раз в N секунд». force — проверить прямо сейчас."""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._at = 0.0

    def due(self, force: bool = False) -> bool:
        now = time.monotonic()
        if not force and self._at and now - self._at < self._seconds:
            return False
        self._at = now
        return True


class Routines:
    def __init__(self, chat) -> None:
        self._chat = chat
        self._env = chat.env
        self._reflect_timer = Every(CHECK_EVERY_S)
        self._day_timer = Every(CHECK_EVERY_S)
        self._cards_timer = Every(CHECK_EVERY_S)
        self._first_timer = Every(CHECK_EVERY_S)
        self._event_timer = Every(CHECK_EVERY_S)
        self._grudge_timer = Every(CHECK_EVERY_S)

    async def run(self) -> None:
        await self.reflect()
        await self.initiative()
        await self.plan_day()
        await self.happenings()
        await self.cards()
        if self._grudge_timer.due():
            await self._chat.grudges.release_expired()

    # ---- рефлексия ------------------------------------------------------- #
    async def reflect(self, force: bool = False) -> None:
        """Не пора ли подумать над собой: давно не думал и было о чём."""
        env = self._env
        if env.reflector is None or not self._reflect_timer.due(force):
            return
        last = await env.reflector.last_run()
        since = last.created_at if last else None
        if due(since, await self._replies_since(since),
               env.s.sassy_reflect_every_h, env.s.sassy_reflect_min_replies):
            env.spawn(self.reflect_now(), "sassy-reflect")

    async def _replies_since(self, since: datetime | None) -> int:
        try:
            items = await self._env.actions.recent(300)
        except Exception:                                          # noqa: BLE001
            return 0
        border = since or datetime.fromtimestamp(0, timezone.utc)
        if border.tzinfo is None:
            border = border.replace(tzinfo=timezone.utc)
        return sum(1 for a in items if a.reason == REASON_REPLY
                   and a.created_at and a.created_at >= border)

    async def reflect_now(self) -> dict | None:
        """Перечитать переписки за полсуток и сделать выводы о себе."""
        env = self._env
        if env.reflector is None:
            return None
        transcripts, feedback = await self._reflection_input()
        if not transcripts:
            return None
        try:
            return await env.reflector.reflect(transcripts, feedback)
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.reflect: run failed: %s", exc, exc_info=True)
            self._chat.state.last_error = f"рефлексия: {exc}"
            return None

    async def _reflection_input(self, hours: float = 12.0,
                                budget: int = 40_000) -> tuple[str, list[str]]:
        """Переписки за последние часы и места, где собеседнику что-то не зашло."""
        env, people = self._env, self._chat.people
        border = datetime.now(timezone.utc).timestamp() - hours * 3600
        chats, feedback = [], []
        async with env.client.connected() as client:
            for d in await client.get_dialogs(limit=env.s.sassy_chat_scan):
                date = getattr(getattr(d, "message", None), "date", None)
                if not is_person(d) or date is None or date.timestamp() < border:
                    continue
                msgs = [m for m in reversed(list(await client.get_messages(d.entity, limit=40)))
                        if m.date and m.date.timestamp() >= border]
                if not any(getattr(m, "out", False) for m in msgs):
                    continue                     # Сасси тут не говорил — учиться не на чем
                name = people.title(d.entity)
                chats.append(f"== {name} ==\n" + "\n".join(as_line(m, name) for m in msgs))
                prev_out = None
                for m in msgs:
                    if getattr(m, "out", False):
                        prev_out = (getattr(m, "message", "") or "")[:120]
                    elif FEEDBACK.search(getattr(m, "message", "") or ""):
                        feedback.append(f"{name} на твоё «{prev_out or '…'}» ответил(а): "
                                        f"«{(m.message or '')[:160]}»")
        text = "\n\n".join(chats)
        if len(text) > budget:
            text = text[-budget:]                # свежее важнее старого
        return text, feedback[:20]

    # ---- день ------------------------------------------------------------ #
    async def plan_day(self, force: bool = False) -> None:
        """Раз в сутки, когда проснулся, собрать «кто я сейчас» и «мой день».

        Во сне не собираем: день начинается с подъёма. Если бот лежал утром —
        соберём при первой проверке, когда он снова жив.
        """
        env, chat = self._env, self._chat
        if env.life is None or not self._day_timer.due(force):
            return
        now = datetime.now(env.tz)
        if chat.presence.asleep(now)[0]:
            return
        today = now.strftime("%Y-%m-%d")
        if await env.life.day_date() == today:
            return
        traits = ([i.body for i in await env.reflector.items() if i.kind == "trait"]
                  if env.reflector else [])
        slept = chat.presence.last_sleep(now)
        wake = slept[1].strftime("%H:%M") if slept else "11:30"
        try:
            mood = await env.life.plan_day(today, now.strftime("%d.%m.%Y, %A"), traits, wake)
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.life: day planning failed: %s", exc)
            chat.state.last_error = f"план дня: {exc}"
            return
        if mood is not None:
            # Настроение с утра — следствие его жизни, а не броска кубика.
            name, why = mood
            await chat.set_mood(name, f"с утра: {why}" if why else "с утра")

    # ---- события дня ----------------------------------------------------- #
    async def happenings(self, force: bool = False) -> None:
        """Раз в час-два с половиной с Сасси что-то случается (services/sassy/life.py).

        Только наяву и только когда день уже собран: событие вытекает из
        расписания и сюжетов. Следующее — через случайный промежуток, чтобы
        жизнь не тикала по часам. Срок хранится в kv и переживает выкатки.
        """
        env, chat = self._env, self._chat
        if env.life is None or not self._event_timer.due(force):
            return
        now = datetime.now(env.tz)
        if chat.presence.asleep(now)[0] or await env.life.day_date() != now.strftime("%Y-%m-%d"):
            return
        raw = await env.kv.get(KV_NEXT_EVENT)
        if raw and time.time() < float(raw):
            return
        lo, hi = env.s.sassy_event_gap_min
        await env.kv.set(KV_NEXT_EVENT, str(time.time() + env.rng.uniform(lo, hi) * 60))
        try:
            mood = await env.life.happen(now)
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.life: event failed: %s", exc)
            return
        if mood is not None:
            name, why = mood
            await chat.set_mood(name, why or "что-то случилось")

    # ---- карточки людей -------------------------------------------------- #
    async def cards(self, force: bool = False, limit: int = 2) -> int:
        """Переписать карточки тех, с кем разговор затих.

        Затих — последнее сообщение старше sassy_card_pause_min минут; было
        что учесть — с прошлой карточки набралось sassy_card_min_msgs
        сообщений. Не больше двух карточек за проверку: каждая — ход модели.
        """
        env, chat = self._env, self._chat
        if env.cards is None or not self._cards_timer.due(force):
            return 0
        border = datetime.now(timezone.utc) - timedelta(minutes=env.s.sassy_card_pause_min)
        done = 0
        for d in env.dialogs:
            msg = getattr(d, "message", None)
            if (done >= limit or msg is None or not chat.eligible(d) or msg.date > border
                    or chat.busy_with(d.entity.id)):
                continue
            card = await env.cards.get(d.entity.id)
            since = card.last_id if card else 0
            if msg.id <= since:
                continue
            try:
                async with env.client.connected() as client:
                    msgs = list(await client.get_messages(d.entity, min_id=since, limit=60))
            except Exception:                                      # noqa: BLE001
                continue
            if (len(msgs) < env.s.sassy_card_min_msgs
                    or not any(getattr(m, "out", False) for m in msgs)):
                continue                     # мало нового или Сасси тут не говорил
            msgs.reverse()
            name = chat.people.name(d.entity)
            try:
                await env.cards.update(d.entity.id, chat.people.title(d.entity),
                                       "\n".join(as_line(m, name) for m in msgs),
                                       max(m.id for m in msgs), chat.people.base_bond(d.entity))
                done += 1
            except Exception as exc:                               # noqa: BLE001
                log.warning("sassy.cards: update failed peer=%s: %s", d.entity.id, exc)
        return done

    # ---- написать первым ------------------------------------------------- #
    async def initiative_enabled(self) -> bool:
        env = self._env
        return env.s.sassy_initiative and (await env.kv.get(KV_INITIATIVE) or "1") == "1"

    async def toggle_initiative(self) -> bool:
        now = not await self.initiative_enabled()
        await self._env.kv.set(KV_INITIATIVE, "1" if now else "0")
        log.info("sassy.chat: initiative toggled enabled=%s", now)
        return now

    async def initiative(self, force: bool = False) -> None:
        """Иногда написать первым — только семье.

        Просьба человека («делай всё» на предложение «пусть иногда пишет
        первым тебе и Мари»). Узко нарочно: только семья, не чаще попытки в
        сутки на человека, только днём и не во сне, только после долгой
        тишины и не второй раз подряд в тишину. Что писать и писать ли
        вообще, решает модель: без живого повода отвечает «[молчу]».
        """
        env, chat = self._env, self._chat
        if not self._first_timer.due(force) or not await self.initiative_enabled():
            return
        now = datetime.now(env.tz)
        lo, hi = env.s.sassy_initiative_hours
        if not (lo <= now.hour < hi) or chat.presence.asleep(now)[0]:
            return
        today = now.strftime("%Y-%m-%d")
        for d in env.dialogs:
            msg = getattr(d, "message", None)
            if not is_person(d) or not chat.people.is_family(d.entity) or msg is None:
                continue
            if chat.busy_with(d.entity.id):
                continue
            silence_h = (datetime.now(timezone.utc) - msg.date).total_seconds() / 3600
            if silence_h < env.s.sassy_initiative_silence_h:
                continue
            if await env.kv.get(f"{KV_INIT_TRIED}{d.entity.id}") == today:
                continue
            if (await env.kv.get(f"{KV_INITIATED}{d.entity.id}") or "") == str(msg.id):
                continue                     # уже писал первым, и ему не ответили
            # К тем, кто нравится, тянет написать чаще (persona/bonds.py).
            chance = env.s.sassy_initiative_chance * reach_factor(await chat.bond(d.entity))
            if env.rng.random() >= chance:
                continue
            await env.kv.set(f"{KV_INIT_TRIED}{d.entity.id}", today)
            chat.running[d.entity.id] = env.spawn(self._write_first(d.entity, silence_h),
                                                  f"sassy-first-{d.entity.id}")

    async def _write_first(self, entity, silence_h: float) -> bool:
        env, chat = self._env, self._chat
        try:
            async with env.client.connected() as client:
                name = chat.people.name(entity)
                tail = [as_line(m, name)
                        for m in reversed(list(await client.get_messages(entity, limit=8)))]
                ago = (f"{round(silence_h)} ч назад" if silence_h < 48
                       else f"{round(silence_h / 24)} дн назад")
                mood = await chat.mood()
                style = "\n\n".join(x for x in (
                    style_brief(mood, env.rng, await chat.knobs(), 1),
                    tics_note(await chat.recent_out(client, entity))) if x)
                text = await chat.think(entity, style, INITIATIVE_PROMPT.format(
                    ago=ago, tail="\n".join(tail) or "ничего"))
                if not text or SILENT.match(text):
                    log.info("sassy.chat: initiative skipped user=%s (no reason to write)", entity.id)
                    return False
                sent = await chat.speak(client, entity, text, REASON_FIRST)
                if not sent:
                    return False
                newest = await client.get_messages(entity, limit=1)
                top = max([*sent, *(m.id for m in newest)])
                await env.kv.set(f"{KV_LAST}{entity.id}", str(top))
                await env.kv.set(f"{KV_INITIATED}{entity.id}", str(top))
                chat.count(entity.id)
                log.info("sassy.chat: initiative sent user=%s parts=%d", entity.id, len(sent))
                return True
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.chat: initiative for %s failed: %s", entity.id, exc)
            return False
