"""Промпт Сасси по персоне v2: наши данные → «сейчас» → сегменты компилятора.

Компилятор (infrastructure/userbot/persona/compiler.py) знает спек и умеет
раскладывать его по сегментам. Здесь — откуда берутся данные для «сейчас»:
жизнь (life.py), настроение, карточка и отношение (cards.py), правила и
указания (control.py), память и чужие чаты (knowledge.py).

Куда что кладём — от того, как часто меняется:
  A (день)     — спек и наши постоянные правила: безопасность, память,
                 реакции, настроение, обида; уроки и детали из рефлексии
                 (меняются раз в несколько часов);
  B (час)      — мир, жизнь, настроение, примеры голоса;
  C (контакт)  — отношение, карточка, что он знает о Сасси, незакрытое,
                 указания хозяина для этого разговора, правила блока;
  D (ход)      — ручки ответа, проба, подсказки хода (тики, занят, обижен,
                 «вы давно не говорили»), время, память и чужие чаты, бензин.
Память и лента чужих чатов — в D, хотя по смыслу это знание: они меняются от
каждого чужого сообщения и в C сбивали бы кэш всем разговорам семьи.
"""
from __future__ import annotations

import logging
from datetime import datetime

from ...infrastructure.userbot import sassy
from ...infrastructure.userbot.persona import (BLOCK_RULES, GRUDGE_RULES, MEMORY_RULES,
                                               MOOD_RULES, REACTION_RULES)
from ...infrastructure.userbot.persona.compiler import (ENERGY, compile_segments, detect_probe,
                                                        load_spec, relation_role)
from .cards import open_thread, told_facts

log = logging.getLogger(__name__)

WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


def daypart(hour: int) -> str:
    return ("ночь" if hour < 5 else "утро" if hour < 12 else "день" if hour < 18
            else "вечер" if hour < 23 else "ночь")


class PersonaV2:
    def __init__(self, chat) -> None:
        self._chat = chat

    async def build(self, entity, notes: list[str], incoming: str = "",
                    knobs: dict | None = None) -> tuple[str, str]:
        """→ (системный промпт A+B+C, приписка хода D)."""
        chat, env = self._chat, self._chat.env
        now = await self._now(entity, (knobs or {}).get("gap_h", 0.0))
        extra = {
            "A": [sassy.PERSONA, REACTION_RULES, MEMORY_RULES, MOOD_RULES, GRUDGE_RULES,
                  await env.reflector.self_block() if env.reflector else ""],
            "C": [await chat.control.block(entity),
                  "" if chat.people.is_family(entity) else BLOCK_RULES],
            "D": [*notes, await self._context(entity)],
        }
        seg = compile_segments(load_spec(), now, knobs, detect_probe(incoming), extra)
        system = "\n\n".join(s for s in (seg["A"], seg["B"], seg["C"]) if s)
        return system, seg["D"]

    async def _now(self, entity, gap_h: float) -> dict:
        chat, env = self._chat, self._chat.env
        ts = datetime.now(env.tz)
        mood = chat.state.mood or await chat.mood()
        life = env.life
        who_now, today = (await life.day()) if life else ("", "")
        weather, digest = (await life.world()) if life else ("", [])
        current, _ = (await life.doing(ts)) if life else (None, None)
        events = (await life.events()) if life else []
        card = await env.cards.get(entity.id) if env.cards else None
        bond = await chat.bond(entity)
        role = relation_role(chat.people.role(entity), bond.warmth)
        return {
            "ts": ts,
            "world": {"weekday": WEEKDAYS[ts.weekday()], "weather": weather, "digest": digest},
            "life": {"who_now": who_now, "today": today,
                     "arcs": (await life.arcs()) if life else [],
                     "events_today": [f"{e['at']} {e['what']}" for e in events[-5:]]},
            "state": {"mood": mood.name, "mood_reason": mood.cause or "само",
                      "energy": ENERGY.get(mood.name, 0.5),
                      "doing": current.get("what", "") if current else "",
                      "daypart": daypart(ts.hour)},
            "relation": {"name": chat.people.name(entity), "role": role,
                         "game": await chat.in_game(entity),
                         "new": await chat.is_new(entity),
                         "liking": bond.warmth, "trust": bond.trust,
                         "about": chat.people.about(entity),
                         "card": _card_body(card.card) if card and card.card else "",
                         "card_version": (card.updated_at.isoformat()
                                          if card and card.updated_at else 0)},
            "thread": {"told_facts": told_facts(card.card) if card and card.card else [],
                       "open_loops": [x for x in [open_thread(card.card)] if x]
                       if card and card.card else [],
                       "last_gap_h": gap_h},
        }

    async def _context(self, entity) -> str:
        """Что меняется каждый ход: память, чужие чаты, рассылки, бензин."""
        chat = self._chat
        world = await chat.knowledge.world(entity, with_card=False)
        facts = sassy.sightings_text(chat.watch.recent_sightings(6.0))
        sent = await chat.knowledge.broadcasts()
        return "\n\n".join(x for x in (
            world,
            "что видел мониторинг АИ-100 за последние часы:\n" + (facts or "ничего рядом не попадалось"),
            "что аккаунт сам разослал за последние часы (уведомления о сотом) и кому:\n"
            + (sent or "ничего")) if x)


def _card_body(card: str) -> str:
    """Карточка без строки «Знает о Сасси» — она идёт отдельным пунктом."""
    return "\n".join(line for line in card.splitlines()
                     if not line.strip().lower().startswith("знает о сасси"))
