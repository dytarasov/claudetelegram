"""Жизнь Сасси: кто он сейчас, чем занят, что у него случилось и что тянется.

Одна жизнь на все чаты — чтобы у Мари он сегодня «доделывал заставку», а у
Никиты не «весь день валялся». Человек попросил: «он же типа живёт — у него
разные события должны быть, работа, и это должно в фоне обновляться и
доезжать». Поэтому жизнь не собирается раз в сутки и не застывает, а идёт:

  • утром, после подъёма, собирается день: «кто я сейчас», сюжеты на
    несколько дней («взял задачу → релиз в четверг → откатили → починили»),
    расписание по часам (когда работает, ест, едет по делам, смотрит хоккей)
    и настроение с утра — следствие жизни, а не бросок кубика;
  • днём, раз в час-два с половиной, с ним что-то случается: упал прод,
    ревью завернули, продакт принёс «маленькую доработку», кот что-то уронил.
    Из чего состоят его будни — character.LIFE_HINTS: легенда меняется в
    одном месте, а не в промптах жизни.
    Событие может двинуть сюжет, завести новый и сдвинуть настроение;
  • в каждый разговор идёт «сейчас»: что он делает в эту минуту по
    расписанию, что уже случилось сегодня и что дальше. Занятость меняет и
    поведение (services/sassy/chat.py): занятой отвечает позже и короче.

Модель зовётся утром и на каждое событие — несколько раз в сутки; всё
остальное (что сейчас по расписанию, насколько занят) считает код.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

from ...infrastructure.claude.oneshot import OneShotClaude
from ...infrastructure.userbot.persona import CHARACTER, CHARACTER_SHORT, LIFE_HINTS, MOODS
from .reflect import clean_lines, parse_json

log = logging.getLogger(__name__)

KV_NOW = "sassy_self:now"
KV_DAY = "sassy_self:day"
KV_ARCS = "sassy_self:arcs"
KV_EVENTS = "sassy_self:events"
KV_NEXT_EVENT = "sassy_self:next_event"
MAX_ARCS = 3
MAX_EVENTS = 12
# Версия формата дня. День, собранный в старом формате (без расписания),
# считается несобранным и пересобирается при первой проверке — иначе после
# выкатки новая жизнь началась бы только завтра утром.
DAY_FORMAT = 4            # 3 — легенда бэкендера в X5 (28.09); 4 — он же, но на удалёнке на Пхукете (01.10)

DAY_SYSTEM = """Ты — внутренний голос Сасси. Сейчас утро, {date}; он только что \
проснулся (около {wake}). Нужно собрать его жизнь на сегодня, чтобы во всех \
переписках он жил одной жизнью.

Характер Сасси:
{character}

Детали, которые уже сложились в его разговорах:
{traits}

Кем он был вчера:
{now}

Его вчерашний день и что случилось:
{yesterday}

Истории, которые тянутся в его жизни (сюжеты):
{arcs}

Ответь ТОЛЬКО JSON-объектом:
{{
  "arcs": [{{"title": "о чём история, 3–6 слов", "state": "где она сейчас, одна фраза",
            "next": "что дальше, коротко"}}],
  "weather": "погода там, где он сейчас, одной фразой — настоящая, если нашёл",
  "digest": ["2–3 настоящие новости по его интересам ({digest}), найденные поиском, \
одной строкой каждая; не нашёл — пустой список"],
  "now": "кто он сейчас: где живёт, чем занят по работе, что было в последние дни, \
что его занимает — 3–5 фраз, до 500 знаков",
  "today": "что у него сегодня в целом — 2–3 фразы, до 300 знаков",
  "schedule": [{{"from": "12:00", "to": "14:30", "what": "что делает, 3–8 слов", "busy": 1}}],
  "mood": "одно из: {moods}",
  "why": "почему с утра такое настроение — из его жизни, одна короткая фраза"
}}

Как думать. Сюжеты двигаются: каждое утро какой-то продвигается, какой-то \
заканчивается, иногда появляется новый; одновременно не больше {max_arcs}. Сюжеты — \
обычная жизнь: {arcs_hint}; без драмы и трагедий. Расписание — от подъёма до сна \
({sleep}; {routine}), 5–9 кусков подряд без дыр; busy: {busy}. Настроение — \
следствие: что случилось вчера, что сегодня, погода. Можно найти в интернете \
одно-два реальных события на сегодня (погода там, где он, новости по его интересам), \
если это правда вписывается. Не придумывай встреч с \
людьми из его переписок — они знакомые по телеграму. Пиши от третьего лица, \
коротко, без пафоса."""

EVENT_SYSTEM = """Ты — внутренний голос Сасси, и сейчас {time}. Реши, что с ним только \
что случилось — мелочь из обычной жизни, которая двигает его день.

Кто он: {character}

Кто он сейчас: {now}

Сюжеты его жизни:
{arcs}

Его расписание на сегодня:
{schedule}

Что уже случилось сегодня:
{events}

Ответь ТОЛЬКО JSON-объектом:
{{
  "event": "что случилось только что — одна-две фразы от третьего лица; или пусто, \
если ничего заметного",
  "arc": "название сюжета из списка, если событие его двигает, иначе пусто",
  "arc_state": "новое состояние этого сюжета, одна фраза",
  "new_arc": {{"title": "новая история, 3–6 слов", "state": "с чего началась"}} или null,
  "mood": "одно из: {moods} — только если событие правда меняет настроение, иначе пусто",
  "why": "почему, коротко"
}}

Как думать. Чаще всего это {events_hint}; иногда мир — настоящая новость по его \
интересам, если она правда вписывается. Событие должно вытекать из того, что он сейчас делает \
и что тянется в сюжетах, и не противоречить уже случившемуся. Без драмы: не \
больницы, не катастрофы. Не каждый раз что-то двигает сюжет или настроение. Не \
придумывай встреч с людьми из его переписок."""


def _at(day: datetime, clock: str) -> datetime | None:
    """«14:30» в этот день. Сасси ложится после полуночи, поэтому время
    раньше подъёма (до 06:00) — это уже следующие сутки."""
    try:
        h, m = (int(x) for x in clock.strip().split(":", 1))
    except (ValueError, AttributeError):
        return None
    at = day.replace(hour=h % 24, minute=m % 60, second=0, microsecond=0)
    return at + timedelta(days=1) if h < 6 else at


class Life:
    def __init__(self, brain: OneShotClaude, kv, model: str) -> None:
        self._brain = brain
        self._kv = kv
        self._model = model

    # ---- чтение ---------------------------------------------------------- #
    async def day(self) -> tuple[str, str]:
        """(кто я сейчас, мой день) — что уже собрано."""
        return await self._kv.get(KV_NOW) or "", (await self._load(KV_DAY, {})).get("text", "")

    async def day_date(self) -> str | None:
        data = await self._load(KV_DAY, {})
        return data.get("date") if data.get("v") == DAY_FORMAT else None

    async def world(self) -> tuple[str, list[str]]:
        """(погода, что видел в ленте) — собираются утром вместе с днём."""
        data = await self._load(KV_DAY, {})
        return str(data.get("weather") or ""), [str(x) for x in data.get("digest") or []][:3]

    async def arcs(self) -> list[dict]:
        data = await self._load(KV_ARCS, [])
        return [a for a in data if isinstance(a, dict) and a.get("title")][:MAX_ARCS]

    async def events(self) -> list[dict]:
        """Что случилось сегодня — с утра собранного дня."""
        data = await self._load(KV_EVENTS, {})
        if data.get("date") != await self.day_date():
            return []
        return data.get("items", [])

    async def schedule(self) -> list[dict]:
        return (await self._load(KV_DAY, {})).get("schedule", [])

    async def doing(self, now: datetime) -> tuple[dict | None, dict | None]:
        """(что он делает сейчас по расписанию, что дальше)."""
        base = now.replace(hour=0, minute=0, second=0, microsecond=0)
        # Если на часах ночь до подъёма, расписание — вчерашнее.
        if now.hour < 6:
            base -= timedelta(days=1)
        current = upcoming = None
        for item in await self.schedule():
            start, end = _at(base, item.get("from", "")), _at(base, item.get("to", ""))
            if start is None or end is None:
                continue
            if end <= start:
                end += timedelta(days=1)
            if start <= now < end:
                current = item
            elif now < start and upcoming is None:
                upcoming = item
        return current, upcoming

    async def busy(self, now: datetime) -> tuple[int, str]:
        """Насколько занят прямо сейчас (0–2) и чем."""
        current, _ = await self.doing(now)
        if current is None:
            return 0, ""
        try:
            level = max(0, min(2, int(current.get("busy", 0))))
        except (TypeError, ValueError):
            level = 0
        return level, str(current.get("what", ""))

    async def block(self, now: datetime | None = None) -> str:
        """Что уходит в системный промпт каждого разговора."""
        now_text, today = await self.day()
        arcs = await self.arcs()
        out = []
        out.append("Твоя жизнь ниже — фон, а не тема разговора. на «привет» отвечаешь приветом, а не отчётом о своём дне; про свои дела говоришь, только когда спросили («чем занят», «как дела») или правда к слову.")
        if now_text:
            out.append("Кто ты сейчас (держись этого во всех разговорах):\n" + now_text)
        if arcs:
            out.append("Что у тебя сейчас происходит — можешь рассказать сам, если к "
                       "месту:\n" + "\n".join(f"- {a['title']}: {a.get('state', '')}" for a in arcs))
        if today:
            out.append("Твой сегодняшний день — один на все чаты; рассказывай из него, "
                       "а не придумывай заново:\n" + today)
        if now is not None:
            current, upcoming = await self.doing(now)
            lines = []
            if current:
                lines.append(f"Сейчас ({now:%H:%M}) ты: {current.get('what', '')} — это фон: "
                             "говоришь об этом, только если спросят, чем занят, или к слову.")
            if upcoming:
                lines.append(f"Дальше, с {upcoming.get('from')}: {upcoming.get('what', '')}.")
            events = await self.events()
            if events:
                lines.append("Что уже случилось сегодня (свежее снизу):\n"
                             + "\n".join(f"- {e['at']} {e['what']}" for e in events[-6:]))
            if lines:
                out.append("\n".join(lines))
        return "\n\n".join(out)

    # ---- утро ------------------------------------------------------------ #
    async def plan_day(self, date: str, label: str, traits: list[str],
                       wake: str = "11:30") -> tuple[str, str] | None:
        """Утро: двинуть сюжеты, собрать «кто я», день и расписание. Вернёт
        (настроение, почему) или None, если модель не назвала годного."""
        now, yesterday = await self.day()
        happened = "\n".join(f"- {e['at']} {e['what']}" for e in await self.events())
        arcs = await self.arcs()
        if (await self._load(KV_DAY, {})).get("v") != DAY_FORMAT:
            # Формат дня сменился вместе с легендой — вчерашний день, «кем был»
            # и сюжеты принадлежат другому человеку. Начинаем с чистого листа.
            now, yesterday, happened, arcs = "", "", "", []
        system = DAY_SYSTEM.format(
            date=label, wake=wake, character=CHARACTER,
            traits="\n".join(f"- {t}" for t in traits) or "пока ничего",
            now=now or "ещё не собрано",
            yesterday=(yesterday or "не известен") + (f"\n{happened}" if happened else ""),
            arcs=self._arcs_text(arcs),
            moods=", ".join(MOODS), max_arcs=MAX_ARCS, digest=LIFE_HINTS["digest"],
            arcs_hint=LIFE_HINTS["arcs"], sleep=LIFE_HINTS["sleep"],
            routine=LIFE_HINTS["routine"], busy=LIFE_HINTS["busy"])
        text, _ = await self._brain.ask(None, system, "Собери его сегодня. Ответь JSON.",
                                        model=self._model)
        data = parse_json(text)
        arcs = [a for a in (_arc(x) for x in (data.get("arcs") or [])[:MAX_ARCS]) if a]
        schedule = [s for s in (_slot(x) for x in (data.get("schedule") or [])[:12]) if s]
        new_now = clean_lines(str(data.get("now") or ""), 600)
        if new_now:
            await self._kv.set(KV_NOW, new_now)
        await self._save(KV_ARCS, arcs)
        digest = [clean_lines(str(x), 200) for x in (data.get("digest") or [])[:3]]
        await self._save(KV_DAY, {"v": DAY_FORMAT, "date": date, "schedule": schedule,
                                  "text": clean_lines(str(data.get("today") or ""), 400),
                                  "weather": clean_lines(str(data.get("weather") or ""), 160),
                                  "digest": [d for d in digest if d]})
        await self._save(KV_EVENTS, {"date": date, "items": []})
        log.info("sassy.life: day planned date=%s arcs=%d slots=%d", date, len(arcs), len(schedule))
        return _mood(data)

    # ---- события --------------------------------------------------------- #
    async def happen(self, now: datetime) -> tuple[str, str] | None:
        """С ним что-то случилось — записать, двинуть сюжеты. Вернёт сдвиг
        настроения (название, почему), если событие его меняет."""
        arcs = await self.arcs()
        events = await self.events()
        system = EVENT_SYSTEM.format(
            time=f"{now:%H:%M}", character=CHARACTER_SHORT, now=(await self.day())[0] or "—",
            arcs=self._arcs_text(arcs),
            schedule="\n".join(f"- {s['from']}–{s['to']} {s['what']}" for s in await self.schedule())
            or "не собрано",
            events="\n".join(f"- {e['at']} {e['what']}" for e in events) or "пока ничего",
            moods=", ".join(MOODS), events_hint=LIFE_HINTS["events"])
        text, _ = await self._brain.ask(None, system, "Что случилось? Ответь JSON.",
                                        model=self._model)
        data = parse_json(text)
        what = clean_lines(str(data.get("event") or ""), 240)
        if not what:
            log.info("sassy.life: nothing happened at %s", f"{now:%H:%M}")
            return None
        title = str(data.get("arc") or "").strip()
        state = clean_lines(str(data.get("arc_state") or ""), 200)
        for a in arcs:
            if title and state and a["title"].casefold() == title.casefold():
                a["state"] = state
        if (fresh := _arc(data.get("new_arc"))) is not None:
            arcs = (arcs + [fresh])[-MAX_ARCS:]      # старейший сюжет уступает место
        await self._save(KV_ARCS, arcs)
        events.append({"at": f"{now:%H:%M}", "what": what})
        await self._save(KV_EVENTS, {"date": await self.day_date(), "items": events[-MAX_EVENTS:]})
        log.info("sassy.life: event at %s arc=%s new_arc=%s", f"{now:%H:%M}",
                 bool(title and state), fresh is not None)
        return _mood(data)

    # ---- служебное ------------------------------------------------------- #
    @staticmethod
    def _arcs_text(arcs: list[dict]) -> str:
        return "\n".join(f"- {a['title']}: {a.get('state', '')}" for a in arcs) or "пока нет"

    async def _load(self, key: str, default):
        try:
            value = json.loads(await self._kv.get(key) or "null")
        except ValueError:
            return default
        return value if isinstance(value, type(default)) else default

    async def _save(self, key: str, value) -> None:
        await self._kv.set(key, json.dumps(value, ensure_ascii=False))


def _arc(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    title = clean_lines(str(raw.get("title") or ""), 60)
    if not title:
        return None
    arc = {"title": title, "state": clean_lines(str(raw.get("state") or ""), 200)}
    if raw.get("next"):
        arc["next"] = clean_lines(str(raw["next"]), 120)
    return arc


def _slot(raw) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("from") or not raw.get("to"):
        return None
    what = clean_lines(str(raw.get("what") or ""), 80)
    try:
        busy = max(0, min(2, int(raw.get("busy", 0))))
    except (TypeError, ValueError):
        busy = 0
    return {"from": str(raw["from"])[:5], "to": str(raw["to"])[:5], "what": what, "busy": busy} \
        if what else None


def _mood(data: dict) -> tuple[str, str] | None:
    mood = str(data.get("mood") or "").strip().lower()
    return (mood, clean_lines(str(data.get("why") or ""), 120)) if mood in MOODS else None
