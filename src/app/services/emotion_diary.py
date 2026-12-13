"""Дневник эмоций: бот сам спрашивает состояние 0–10 несколько раз в день.

Просьба хозяина: пулять случайно 5 раз в день в разное время, шкала 0–10,
после оценки — по желанию причина голосом или текстом. Всё ложится во временной
ряд (таблица emotion_diary), чтобы потом смотреть динамику, а не одну отметку.

Как выбираются времена. Не «каждые N часов» и не честный равномерный рандом по
всему окну (он кучкует пинги). Окно бодрствования делится на `count` равных
отрезков, и в каждом берётся случайная точка с отступом от краёв — так пять
пингов и случайны, и разнесены, и никогда не приходят подряд. План на сутки
лежит в kv: переживает перезапуск, не шлёт повторов и не теряет уже сделанное.

Сам пинг заводит запись со score = None и шлёт кнопки 0–10 с id этой записи.
Нажатие (ui_router) проставляет оценку и просит причину; причина (text/voice)
подшивается к той же записи в input_router / files_router. Здесь — только
планировщик и отправка пинга; ответ и причина живут в роутерах, потому что это
реакция на входящий апдейт, а не фоновая работа.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from datetime import datetime, timedelta

from ..domain.models import DiaryEntry
from ..domain.ports import DiaryRepository, KeyValueRepository
from ..infrastructure.telegram import ui
from ..infrastructure.telegram.formatting import esc
from ..infrastructure.telegram.sender import MessageSender
from ..settings import Settings
from .emotion_advice import EmotionAdvisor
from .emotion_coach import EmotionCoach

log = logging.getLogger(__name__)

KV_ENABLED = "emotion_diary:enabled"
KV_SCHEDULE = "emotion_diary:schedule"

# Префикс callback-кнопок с оценкой: «diary:{entry_id}:{score}». Обработчик —
# в ui_router (прикладывается не экраном, а этим сервисом, поэтому инвариант
# «у кнопки есть обработчик» его не видит — держим обработчик руками).
CB_PREFIX = "diary:"


async def save_note(diary: DiaryRepository, sender: MessageSender, chat_id: int,
                    entry_id: int, note: str, advisor: "EmotionAdvisor | None" = None) -> bool:
    """Подшить причину к записи дневника и подтвердить. Общее для текста и голоса.

    Причину ловим как reply на сам пинг (см. awaiting_note), поэтому сюда уже
    приходит конкретный entry_id. Пустую причину не пишем. С advisor следом
    приходит уточняющий вопрос о чувстве — шаг 1 разбора (emotion_advice)."""
    note = (note or "").strip()
    if not note:
        return False
    await diary.set_note(entry_id, note)
    await sender.send(chat_id, ui.quote(f"<i>причина записана: {esc(note[:300])}</i>"))
    log.info("emotion.diary: note attached entry=%s len=%d", entry_id, len(note))
    if advisor is not None:
        entry = await diary.get(entry_id)
        score = entry.score if entry else None
        question = await advisor.question(score, note)
        if question:
            msg = await sender.send(chat_id, esc(question) + "\n<i>ответь на это сообщение</i>")
            if msg is not None:
                await advisor.remember(chat_id, msg.message_id, entry_id, score, note, question)
    return True


async def save_feeling(diary: DiaryRepository, sender: MessageSender, advisor: "EmotionAdvisor",
                       chat_id: int, question_id: int, item: dict, answer: str) -> bool:
    """Шаг 2 разбора: ответ на уточняющий вопрос о чувстве → дописать к записи
    («Чувство: …») и прислать подробный совет, как эту эмоцию реализовать."""
    answer = (answer or "").strip()
    if not answer:
        return False
    await advisor.close(chat_id, question_id)
    await diary.set_note(item["e"], f"{item.get('n', '')}\nЧувство: {answer}".strip())
    advice = await advisor.advise(item, answer)
    if advice:
        await sender.send(chat_id, esc(advice))
    log.info("emotion.diary: feeling attached entry=%s advice=%s", item["e"], bool(advice))
    return True


def pick_times(day_midnight: datetime, lo_hour: float, hi_hour: float,
               count: int, rng: random.Random) -> list[float]:
    """Времена пингов на сутки — эпохи, разнесённые по окну [lo_hour, hi_hour).

    Окно режется на `count` равных отрезков, в каждом берётся случайная точка с
    отступом от краёв (15% отрезка, но не больше 20 минут). Гарантирует: внутри
    отрезка — рандом, между отрезками — зазор, подряд два пинга не прилетят.
    """
    count = max(1, count)
    window_min = max(0.0, (hi_hour - lo_hour) * 60.0)
    seg = window_min / count
    margin = min(seg * 0.15, 20.0)
    out: list[float] = []
    for i in range(count):
        seg_lo = lo_hour * 60.0 + seg * i
        point = seg_lo + rng.uniform(margin, max(margin, seg - margin))
        out.append((day_midnight + timedelta(minutes=point)).timestamp())
    return sorted(out)


class EmotionDiary:
    """Фоновый планировщик пингов дневника эмоций."""

    def __init__(self, repo: DiaryRepository, kv: KeyValueRepository,
                 sender: MessageSender, settings: Settings,
                 coach: EmotionCoach | None = None,
                 rng: random.Random | None = None) -> None:
        self._repo = repo
        self._kv = kv
        self._sender = sender
        self._s = settings
        self._coach = coach
        self._rng = rng or random.Random()

    # ---- включение ------------------------------------------------------- #
    async def enabled(self) -> bool:
        return (await self._kv.get(KV_ENABLED) or "1") == "1"

    async def toggle(self) -> bool:
        now = not await self.enabled()
        await self._kv.set(KV_ENABLED, "1" if now else "0")
        log.info("emotion.diary: toggled enabled=%s", now)
        return now

    def _owner_chat_id(self) -> int | None:
        """В личном чате chat_id == user_id, а разрешённый пользователь один.

        Тот же приём, что у памяти и самодопила: если белый список не из одного
        человека, кому слать дневник — непонятно, и мы молчим."""
        ids = self._s.allowed_user_ids
        return next(iter(ids)) if len(ids) == 1 else None

    def _in_quiet(self, moment: datetime) -> bool:
        """Тихие часы: ночью не дёргаем. Окно дневника и так дневное, это
        страховка на случай широкого окна в настройках."""
        lo, hi = self._s.quiet_hours_from, self._s.quiet_hours_to
        h = moment.hour
        return (lo <= h or h < hi) if lo > hi else (lo <= h < hi)

    # ---- цикл ------------------------------------------------------------ #
    async def run_loop(self) -> None:
        if self._owner_chat_id() is None:
            log.info("emotion.diary: no single owner chat, loop not started")
            return
        while True:
            try:
                if await self.enabled():
                    await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — фоновая работа не роняет бота
                log.exception("emotion.diary: tick failed")
            await asyncio.sleep(self._s.emotion_diary_tick_s)

    async def tick(self) -> bool:
        """Один проход: при необходимости пересобрать план и отправить один
        созревший пинг. Возвращает True, если пинг ушёл."""
        chat_id = self._owner_chat_id()
        if chat_id is None:
            return False
        now_local = datetime.now(self._s.tz)
        plan = await self._plan_for(now_local)
        due = self._next_due(plan, now_local)
        if due is None:
            return False
        idx = due
        # Помечаем «выстрелившим» ДО отправки: даже если отправка сорвётся, на
        # этот тик мы пинг отметили и не будем слать его снова каждую минуту.
        plan["fired"][idx] = True
        await self._kv.set(KV_SCHEDULE, json.dumps(plan))
        await self._ping(chat_id)
        return True

    async def _plan_for(self, now_local: datetime) -> dict:
        """План на сегодня из kv; на новый день — пересобрать.

        Времена, уже прошедшие к моменту пересборки, сразу помечаются
        выстрелившими — иначе запуск в середине дня выплюнул бы пачку пингов за
        всё утро разом. В итоге в день старта пингов будет меньше, зато без залпа.
        """
        day = now_local.strftime("%Y-%m-%d")
        raw = await self._kv.get(KV_SCHEDULE)
        if raw:
            try:
                plan = json.loads(raw)
                if plan.get("day") == day:
                    return plan
            except (ValueError, TypeError):
                pass
        midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        lo, hi = self._s.emotion_diary_window
        times = pick_times(midnight, lo, hi, self._s.emotion_diary_count, self._rng)
        now_ts = now_local.timestamp()
        plan = {"day": day, "times": times, "fired": [t <= now_ts for t in times]}
        await self._kv.set(KV_SCHEDULE, json.dumps(plan))
        log.info("emotion.diary: planned day=%s times=%d pending=%d", day, len(times),
                 sum(1 for f in plan["fired"] if not f))
        return plan

    def _next_due(self, plan: dict, now_local: datetime) -> int | None:
        """Индекс самого раннего невыстрелившего пинга, которому пришёл срок и
        который не попадает в тихие часы. Один за тик — залпов не бывает."""
        if self._in_quiet(now_local):
            return None
        now_ts = now_local.timestamp()
        for i, (t, fired) in enumerate(zip(plan["times"], plan["fired"])):
            if not fired and t <= now_ts:
                return i
        return None

    async def _ping(self, chat_id: int) -> None:
        """Завести запись и прислать вопрос с кнопками 0–10.

        Примерно к трети пингов курс EQ прикладывает мини-урок про эмоции —
        тогда его тема запоминается на записи (coach_topic), а блок урока
        дописывается под вопросом. Ответ-причина (reply) служит и ответом на
        вопрос урока."""
        lesson = await self._coach.maybe_pick() if self._coach else None
        topic = lesson.key if lesson else None
        entry = await self._repo.add(DiaryEntry(chat_id=chat_id, coach_topic=topic))
        parts = [ui.title("Дневник эмоций"), "Как ты сейчас, 0–10?"]
        if lesson is not None:
            parts.append("")
            parts.append(EmotionCoach.render_ping(lesson))
        await self._sender.send(chat_id, "\n".join(parts),
                                reply_markup=self.keyboard(entry.id))
        log.info("emotion.diary: ping sent entry=%s coach=%s", entry.id, topic)

    @staticmethod
    def keyboard(entry_id: int):
        """Клавиатура 0–10 тремя рядами (0-3 / 4-7 / 8-10): цифры короткие, в
        ряд их влезает много, но по четыре читаются ровнее, чем сплошной строкой."""
        def row(lo: int, hi: int):
            return [ui.button(str(n), f"{CB_PREFIX}{entry_id}:{n}") for n in range(lo, hi + 1)]
        return ui.keyboard(row(0, 3), row(4, 7), row(8, 10))
