"""Разбор записи дневника в два шага (просьба хозяина 16.11, вместо курса EQ).

1. После причины к оценке (reply на пинг текстом или голосом) бот задаёт один
   уточняющий вопрос: что именно ты сейчас чувствуешь — по контексту причины,
   с подсказкой-вариантами, чтобы было легко назвать эмоцию.
2. Ответ на этот вопрос (тоже reply) — и тогда подробный совет: как
   реализовать, то есть с пользой прожить, выразить или использовать эту
   эмоцию, с опорой на ситуацию и его собственные слова.

Ответ шага 2 дописывается к записи дневника («Чувство: …») — он нужен и для
отчёта психологу. Что ждёт ответа, лежит в kv по id сообщения-вопроса:
переживает перезапуск и не путается с обычными репликами.

Ходы запертые, как у Сасси и ресёрча НХЛ (OneShotClaude): без инструментов,
без MCP, вне репозитория. Не вышло — шага просто нет, запись не страдает.
"""
from __future__ import annotations

import json
import logging

from ..domain.ports import KeyValueRepository
from ..infrastructure.claude.oneshot import BrainError, OneShotClaude

log = logging.getLogger(__name__)

LIMIT = 1500
KV_PENDING = "emotion_advice:q:"         # + chat_id:message_id вопроса → json записи

ASK = """Ты — бережный помощник по эмоциональному интеллекту.
Человек отметил в дневнике состояние (0–10) и коротко написал причину.
Задай ему ОДИН короткий уточняющий вопрос о том, что именно он сейчас
чувствует в этой ситуации, — чтобы он назвал эмоцию точнее.

Правила:
- по-русски, на «ты», 1–2 предложения, без вступлений;
- опирайся на его слова, а не задавай общий вопрос;
- дай 3–4 варианта-подсказки в скобках или через «или» (например: «это больше
  раздражение, бессилие или обида?»), включая и приятные, если причина приятная;
- если причина телесная (болит, устал), спроси, что он чувствует по поводу этого;
- без советов, без оценок, без морали — только вопрос."""

ADVISE = """Ты — бережный и практичный помощник по эмоциональному интеллекту.
Человек отметил состояние (0–10), написал причину, ты спросил, что он
чувствует, и он ответил. Теперь дай вариант РЕАЛИЗАЦИИ эмоции — как прожить,
выразить или использовать её с пользой, опираясь на его ситуацию и ответ.

Контекст: он из России, с сентября 2026 живёт на Пхукете (Таиланд) — тепло, море,
мотоцикл; близкие в основном далеко.

Правила:
- по-русски, на «ты», 3–6 коротких строк, без заголовков и вступлений;
- сначала одной фразой — о чём эта эмоция у него сейчас (её функция: злость —
  граница, грусть — потеря, тревога — неопределённость, радость — что ценно);
- затем 2–3 конкретных шага именно под его ситуацию: что сделать, сказать,
  написать, как помочь телу — сегодня или прямо сейчас;
- если эмоций несколько — коротко про каждую;
- для приятных эмоций — как продлить и закрепить;
- без диагнозов и без «тебе к специалисту», если нет явной причины;
- без морали, без «ты должен», без жаргона."""


class EmotionAdvisor:
    def __init__(self, brain: OneShotClaude, kv: KeyValueRepository) -> None:
        self._brain = brain
        self._kv = kv

    async def _ask(self, system: str, prompt: str) -> str | None:
        try:
            text, _ = await self._brain.ask(None, system, prompt)
        except BrainError as exc:
            log.warning("emotion.advice: failed: %s", exc)
            return None
        return (text or "").strip()[:LIMIT] or None

    # ---- шаг 1 ------------------------------------------------------------ #
    async def question(self, score: int | None, note: str) -> str | None:
        """Уточняющий вопрос о чувстве по оценке и причине."""
        note = (note or "").strip()
        if not note:
            return None
        return await self._ask(ASK, f"Оценка: {_score(score)}\nПричина: {note[:600]}")

    async def remember(self, chat_id: int, message_id: int, entry_id: int,
                       score: int | None, note: str, question: str) -> None:
        await self._kv.set(f"{KV_PENDING}{chat_id}:{message_id}", json.dumps(
            {"e": entry_id, "s": score, "n": note, "q": question}, ensure_ascii=False))

    async def pending(self, chat_id: int, message_id: int) -> dict | None:
        """Ждёт ли это сообщение-вопрос ответа. Отвеченный вопрос гаснет."""
        raw = await self._kv.get(f"{KV_PENDING}{chat_id}:{message_id}")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) and data.get("e") else None

    async def close(self, chat_id: int, message_id: int) -> None:
        await self._kv.set(f"{KV_PENDING}{chat_id}:{message_id}", "")

    # ---- шаг 2 ------------------------------------------------------------ #
    async def advise(self, item: dict, answer: str) -> str | None:
        """Подробный совет по реализации эмоции: ситуация + его ответ."""
        answer = (answer or "").strip()
        if not answer:
            return None
        return await self._ask(ADVISE, (
            f"Оценка: {_score(item.get('s'))}\nПричина: {str(item.get('n', ''))[:600]}\n"
            f"Твой вопрос: {item.get('q', '')}\nЕго ответ: {answer[:600]}"))


def _score(score: int | None) -> str:
    return f"{score} из 10" if score is not None else "не поставлена"
