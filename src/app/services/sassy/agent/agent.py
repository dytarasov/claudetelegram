"""Ядро Сасси v2: ReAct-агент поверх OpenRouter.

Один ход:
  1. вход — через InputGuard;
  2. в модель — системный промпт (тот же, что у v1: характер, настроение,
     память, жизнь, правила) плюс пояснение про инструменты, конспект и
     свежая история сессии, новое сообщение с картинками;
  3. модель зовёт инструменты — поиск исполняется сразу и возвращается ей,
     действия копятся пометками — и так до ответа, не больше MAX_STEPS шагов;
  4. выход — через OutputGuard; не прошло — модель переписывает с замечанием
     (без инструментов), дважды не вышло — заглушка;
  5. ответ плюс накопленные пометки уходят обратно в Сасси — дальше их
     исполняет тот же код, что у v1; ход пишется в сессию.

Интерфейс — как у OneShotClaude (ask → текст и id сессии), поэтому всё, что
выше, — настроение, доставка, рефлексия — не знает, какое ядро ответило.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .guards import FALLBACK, InputGuard, OutputGuard
from .llm import AgentLLM, user_message
from .sessions import Sessions
from .tools import OWNER, TOOLS_NOTE, PeerContext, ToolBox

log = logging.getLogger(__name__)

MAX_STEPS = 6
# Что сказать модели, когда поиск пуст. Не «поиск не сработал»: на это
# DeepSeek отвечал собеседнику «у меня поиск что-то пусто выдаёт» — живой
# человек про свой поиск не рассказывает, он просто не в курсе.
NOTHING_FOUND = ("толком ничего не нашлось. Собеседнику про поиск не говори — ответь как "
                 "человек, который просто не в курсе или не помнит")
MAX_REWRITES = 2

SEARCH_SYSTEM = ("Найди в интернете ответ на запрос и перескажи коротко и по делу, "
                 "до 800 знаков, с цифрами и датами, если они есть. Источники — одной "
                 "строкой в конце, адресами. Если найти не удалось — так и скажи.")


@dataclass(slots=True)
class Models:
    chat: str                 # собеседникам
    family: str               # семье
    aux: str                  # служебное: поиск, конспекты


class AgentBrain:
    def __init__(self, llm: AgentLLM, sessions: Sessions, models: Models,
                 reasoning: str = "off") -> None:
        self._llm = llm
        self._reasoning = reasoning
        self._sessions = sessions
        self._models = models
        self._in = InputGuard()
        self._out = OutputGuard()
        self.spent_usd = 0.0          # за время жизни процесса — для экрана и логов

    @property
    def available(self) -> bool:
        return self._llm.available

    async def ask(self, session_id: str | None, system: str, prompt: str,
                  model: str | None = None, images: list[tuple[str, bytes]] | None = None,
                  peer: PeerContext | None = None) -> tuple[str, str]:
        peer = peer or PeerContext(role="")
        model = model or (self._models.family if peer.role != "stranger" else self._models.chat)
        stateful = bool(peer.role)                   # служебные вызовы — без истории
        session = await self._sessions.load(session_id if stateful else None)
        clean, flags = self._in.check(prompt, peer)
        if flags:
            log.info("sassy.agent: input flags=%s role=%s", ",".join(flags), peer.role or "-")
        box = ToolBox(peer.role, search=self._search)
        extra = "" if peer.role != OWNER else ", указания Саши, ответы на вопросы"
        full_system = system + ("\n\n" + TOOLS_NOTE.format(extra=extra) if peer.role else "")
        turn = f"{clean}\n\n[{peer.turn_note}]" if peer.turn_note else clean
        messages = [{"role": "system", "content": full_system},
                    *(self._sessions.context(session) if stateful else []),
                    user_message(turn, images)]
        cost = 0.0
        text = ""
        prompt_tokens = cached_tokens = 0
        for step in range(MAX_STEPS):
            reply = await self._llm.chat(model, messages, tools=box.specs() or None,
                                         reasoning=self._reasoning)
            cost += reply.cost_usd
            prompt_tokens += reply.prompt_tokens
            cached_tokens += reply.cached_tokens
            if not reply.tool_calls:
                text = reply.content
                break
            messages.append(reply.as_message())
            for call in reply.tool_calls:
                result = await box.run(call.name, call.arguments)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
            log.info("sassy.agent: step=%d tools=%s", step + 1,
                     ",".join(c.name for c in reply.tool_calls))
        else:
            # Инструменты по кругу — последний шанс ответить словами.
            reply = await self._llm.chat(model, messages + [
                {"role": "user", "content": "(Служебно: хватит инструментов, ответь текстом.)"}])
            cost += reply.cost_usd
            text = reply.content

        if box.silent:
            text = "[молчу]"          # решил промолчать — текст, если был, не шлём
        text, extra_cost = await self._guard(text, peer, f"{full_system}\n{peer.turn_note}",
                                             messages, model)
        cost += extra_cost
        final = "\n".join([*box.markers, text]).strip()
        self.spent_usd += cost
        if stateful:
            await self._sessions.save_turn(session, clean, final, bool(images), cost)
        log.info("sassy.agent: turn role=%s model=%s cost=%.4f markers=%d searches=%d "
                 "prompt_tokens=%d cached=%d", peer.role or "-", model, cost, len(box.markers),
                 box.searches, prompt_tokens, cached_tokens)
        return final, session.id

    async def _guard(self, text: str, peer: PeerContext, system: str,
                     messages: list[dict], model: str) -> tuple[str, float]:
        """Выход через гард; не прошёл — переписать с замечанием, без инструментов."""
        cost = 0.0
        verdict = self._out.check(text, peer, system)
        for attempt in range(MAX_REWRITES):
            if verdict.ok:
                return verdict.text, cost
            log.warning("sassy.agent: output rejected role=%s attempt=%d: %s",
                        peer.role, attempt + 1, verdict.problem)
            reply = await self._llm.chat(model, messages + [
                {"role": "assistant", "content": verdict.text},
                {"role": "user", "content": f"(Служебно: этот ответ не отправлен — {verdict.problem}. "
                                            f"Перепиши его, собеседник ничего не заметит.)"}])
            cost += reply.cost_usd
            verdict = self._out.check(reply.content, peer, system)
        if verdict.ok:
            return verdict.text, cost
        log.warning("sassy.agent: output fallback role=%s: %s", peer.role, verdict.problem)
        return FALLBACK, cost

    async def _search(self, query: str) -> str:
        """Поиск в интернете — плагином OpenRouter на служебной модели: страницы
        качает OpenRouter, наш сервер никуда не ходит."""
        try:
            reply = await self._llm.chat(self._models.aux, [
                {"role": "system", "content": SEARCH_SYSTEM},
                {"role": "user", "content": query}],
                max_tokens=600, temperature=0.2, plugins=[{"id": "web", "max_results": 5}])
            self.spent_usd += reply.cost_usd
            log.info("sassy.agent: search chars=%d cost=%.4f", len(reply.content), reply.cost_usd)
            return reply.content or NOTHING_FOUND
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.agent: search failed: %s", exc)
            return NOTHING_FOUND
