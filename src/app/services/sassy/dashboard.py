"""Экран хозяина: всё о Сасси одним словарём для /sassy.

Ни одного вызова модели — только состояние, база и последний список
диалогов. Каждая часть читается отдельно: сломанная память не должна гасить
экран целиком.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from ...infrastructure.userbot.persona import CHARACTER_SHORT
from ...infrastructure.userbot.persona.bonds import word
from .env import REASON_REPLY, is_person

log = logging.getLogger(__name__)


async def collect(chat) -> dict:
    env, s = chat.env, chat.env.s
    mood = await chat.mood()
    out: dict = {
        "enabled": await chat.enabled(),
        "mood": mood.name, "mood_hint": mood.traits.hint,
        "mood_since": datetime.fromtimestamp(mood.since, env.tz).strftime("%H:%M"),
        "mood_until": datetime.fromtimestamp(mood.until, env.tz).strftime("%H:%M"),
        "mood_cause": mood.cause or "само",
        "character": CHARACTER_SHORT,
        "scope": chat.scope,
        "model_family": s.sassy_chat_model_family,
        "model_other": s.sassy_chat_model,
        "can_ignore": s.sassy_chat_can_ignore,
        "ignore_now": round(mood.traits.ignore * 100),
        "quiet": f"{s.sassy_quiet_min_s:g}–{s.sassy_quiet_max_s:g} с",
        "caps": f"{s.sassy_chat_max_per_hour} в час на человека, "
                f"{s.sassy_chat_max_per_hour_total} на всех",
        "replied_today": chat.state.replied_today,
        "people_today": len(chat.state.people_today),
        "last_error": chat.state.last_error,
        "initiative": await chat.initiative_enabled(),
        "engine": await chat.engine(),
        "game": await chat.game_enabled(),
        "style": await chat.style.enabled() if chat.style else False,
        "groups_on": await chat.groups.enabled(),
        "groups_all": chat.groups.candidates(env.dialogs),
        "engine_spent": getattr(getattr(chat.env.brain, "v2", None), "spent_usd", 0.0),
        "sleep": (f"примерно {s.sassy_sleep_from}–{s.sassy_sleep_to} по Пхукету"
                  if s.sassy_sleep else "выключен"),
        "asleep_until": None,
        "directives": [], "questions": [], "memory": [], "secrets": 0,
        "people": await _people(chat),
    }
    sleeping, until = chat.presence.asleep()
    if sleeping and until is not None:
        out["asleep_until"] = until.strftime("%H:%M")
    if env.control is not None:
        try:
            out["directives"] = [(d.about, d.body) for d in await env.control.directives()]
            out["questions"] = [(q.id, q.peer_name, q.question)
                                for q in await env.control.open_questions()]
        except Exception:                                          # noqa: BLE001
            log.warning("sassy.dashboard: control read failed", exc_info=True)
    # Счётчик за день — по журналу отправок, а не по памяти процесса: та
    # обнуляется на каждой выкатке, и «ответов 0» вечером было бы враньём.
    try:
        today = datetime.now(env.tz).date()
        sent = [a for a in await env.actions.recent(300)
                if a.reason == REASON_REPLY and a.status == "done"
                and a.created_at and a.created_at.astimezone(env.tz).date() == today]
        out["replied_today"] = len(sent)
        out["people_today"] = len({a.target for a in sent})
    except Exception:                                              # noqa: BLE001
        pass
    if env.memory is not None:
        try:
            notes = await env.memory.recent(30)
            # Чужие секреты хозяину не показываем — только их число: «не
            # говори Саше» не должно всплывать у Саши на экране.
            out["secrets"] = sum(1 for n in notes if n.private)
            out["memory"] = [(n.about_name, n.fact) for n in notes if not n.private][:8]
        except Exception:                                          # noqa: BLE001
            log.warning("sassy.dashboard: memory read failed", exc_info=True)
    out.update(await _self(chat))
    out["grudges"] = await _grudges(chat)
    return out


async def _grudges(chat) -> list[tuple[int, str, str, bool]]:
    """Обиды и блоки: (id, кто, что и до когда, в блоке ли) — для кнопок."""
    out = []
    try:
        for c in await chat.grudges.list():
            if c.blocked_until is not None:
                when = c.blocked_until.astimezone(chat.env.tz).strftime("%d.%m %H:%M")
                out.append((c.peer_id, c.name, f"в блоке до {when}: {c.block_reason or ''}", True))
            elif c.sulk_until is not None:
                when = c.sulk_until.astimezone(chat.env.tz).strftime("%H:%M")
                out.append((c.peer_id, c.name, f"обижен до {when}: {c.sulk_reason or ''}", False))
    except Exception:                                              # noqa: BLE001
        log.warning("sassy.dashboard: grudges read failed", exc_info=True)
    return out


async def _self(chat) -> dict:
    """Что Сасси понял о себе: день, уроки, черты, ручки, последняя рефлексия."""
    reflector, life = chat.env.reflector, chat.env.life
    out = {"now": "", "today": "", "arcs": [], "doing": "", "events": [], "lessons": [],
           "traits": [], "reflection": None, "knobs": await chat.knobs()}
    if life is not None:
        out["now"], out["today"] = await life.day()
        out["arcs"] = [(a["title"], a.get("state", "")) for a in await life.arcs()]
        current, _ = await life.doing(datetime.now(chat.env.tz))
        out["doing"] = current.get("what", "") if current else ""
        out["events"] = [(e["at"], e["what"]) for e in await life.events()][-5:]
    if reflector is None:
        return out
    items = await reflector.items()
    out["lessons"] = [i.body for i in items if i.kind == "lesson"]
    out["traits"] = [i.body for i in items if i.kind == "trait"]
    run = await reflector.last_run()
    if run is not None:
        out["reflection"] = {
            "when": run.created_at.astimezone(chat.env.tz).strftime("%d.%m %H:%M")
            if run.created_at else "?",
            "summary": run.summary or "", "rolled_back": run.rolled_back}
    return out


async def _people(chat) -> list[tuple[str, str, str]]:
    """С кем говорил за сутки и как к нему относится — из последнего списка диалогов."""
    border = datetime.now(timezone.utc).timestamp() - 24 * 3600
    out = []
    for d in chat.env.dialogs:
        date = getattr(getattr(d, "message", None), "date", None)
        if not is_person(d) or date is None or date.timestamp() < border:
            continue
        kind = "семья" if chat.people.is_family(d.entity) else "незнакомый"
        out.append((chat.people.title(d.entity), f"{kind}, {word(await chat.bond(d.entity))}",
                    date.astimezone(chat.env.tz).strftime("%H:%M")))
        if len(out) >= 8:
            break
    return out
