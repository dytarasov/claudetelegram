"""История разговора Сасси v2 и окно контекста.

В v1 историю держал claude CLI и сам решал, когда её сжимать. Здесь это наша
работа. Правило простое: в модель уходят конспект старого и свежие реплики
целиком; когда свежих набирается больше бюджета (в знаках — точнее не надо),
старшая половина сжимается дешёвой моделью в конспект. Картинки в историю не
пишутся — только пометка, что фото было: пересылать их каждый ход дорого, а
модель своё мнение о них уже высказала.
"""
from __future__ import annotations

import logging
import uuid

from ....infrastructure.repositories.sassy_agent import AgentSession, PgSassyAgentRepository
from .llm import AgentLLM

log = logging.getLogger(__name__)

SUMMARY_SYSTEM = """Ты сжимаешь переписку в конспект для памяти собеседника по имени \
Сасси. Сохрани: кто что рассказал о себе, договорённости и обещания, открытые \
вопросы, тон отношений, шутки, к которым возвращались. Выкинь приветствия и \
пустую болтовню. Пиши сжато, от третьего лица, до 1200 знаков. Ответь только \
конспектом."""


def _chars(messages: list[dict]) -> int:
    return sum(len(str(m.get("content") or "")) for m in messages)


class Sessions:
    def __init__(self, repo: PgSassyAgentRepository, llm: AgentLLM, aux_model: str,
                 budget_chars: int = 24_000) -> None:
        self._repo = repo
        self._llm = llm
        self._aux = aux_model
        self._budget = budget_chars

    async def load(self, session_id: str | None) -> AgentSession:
        if session_id:
            found = await self._repo.get(session_id)
            if found is not None:
                return found
        return AgentSession(session_id or f"agent-{uuid.uuid4()}")

    def context(self, session: AgentSession) -> list[dict]:
        """Что из истории идёт в модель: конспект и свежие реплики."""
        out = []
        if session.summary:
            out.append({"role": "user", "content": "(Конспект вашей переписки раньше — ты это "
                                                   f"помнишь:)\n{session.summary}"})
            out.append({"role": "assistant", "content": "помню"})
        return out + session.messages

    async def save_turn(self, session: AgentSession, prompt: str, reply: str,
                        had_images: bool, cost: float) -> None:
        note = "\n(К сообщениям были приложены фото.)" if had_images else ""
        session.messages += [{"role": "user", "content": prompt + note},
                             {"role": "assistant", "content": reply or "[молчу]"}]
        session.cost_usd += cost
        if _chars(session.messages) > self._budget:
            await self._compact(session)
        await self._repo.put(session)

    async def _compact(self, session: AgentSession) -> None:
        """Старшую половину — в конспект. Сорвалось — просто отрезаем: лучше
        забыть давнее, чем упереться в окно модели."""
        cut = max(2, len(session.messages) // 2)
        cut -= cut % 2                      # пары «собеседник — Сасси» не рвём
        old, keep = session.messages[:cut], session.messages[cut:]
        text = "\n".join(f"{'Сасси' if m['role'] == 'assistant' else 'Собеседник'}: {m['content']}"
                         for m in old)
        try:
            reply = await self._llm.chat(self._aux, [
                {"role": "system", "content": SUMMARY_SYSTEM},
                {"role": "user", "content": f"Старый конспект:\n{session.summary or 'нет'}\n\n"
                                            f"Новая часть переписки:\n{text}"}],
                max_tokens=700, temperature=0.2)
            session.summary = reply.content[:2000] or session.summary
            session.cost_usd += reply.cost_usd
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.agent: compaction failed session=%s: %s", session.id, exc)
        session.messages = keep
        log.info("sassy.agent: compacted session=%s kept=%d", session.id, len(keep))
