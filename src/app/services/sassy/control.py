"""Управление Сасси: указания хозяина и вопросы к нему.

Командует Сасси только хозяин (sassy_owner): в его чате пометка «[указание
про Виктор: …]» становится указанием, из любого другого чата такие пометки
отбрасываются — писать аккаунту может кто угодно. В спорных ситуациях Сасси
сам пишет хозяину вопрос и по его ответу возвращается к собеседнику.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable

from ...domain.models import SassyDirective, SassyQuestion
from ...infrastructure.userbot.persona import ASK_RULES, OWNER_RULES, Control
from .env import Env, People
from .transcript import display

log = logging.getLogger(__name__)


def matches(about: str | None, entity) -> bool:
    """Про этого ли человека указание: по нику, имени или полному имени.

    Модель пишет «Виктор», «@WictorSmolow» или «Виктор Смолов @WictorSmolow» —
    как в списке «кто тебе пишет». Хватает совпадения любой части с ником
    или именем; полное имя собеседника внутри указания — тоже совпадение.
    """
    if about is None:
        return True
    want = about.casefold()
    username = (getattr(entity, "username", None) or "").casefold()
    first = (getattr(entity, "first_name", None) or "").casefold()
    full = display(entity).casefold()
    tokens = {t.lstrip("@") for t in re.findall(r"@?[\w-]+", want)}
    return bool((username and username in tokens) or (first and first in tokens)
                or (full and full in want) or (want.lstrip("@") in (username, first, full)))


class OwnerControl:
    def __init__(self, env: Env, people: People) -> None:
        self._env = env
        self._people = people

    async def block(self, entity) -> str:
        """Правила управления и то, что из них сейчас действует.

        Хозяину — как отдавать указания, все действующие указания и открытые
        вопросы к нему. Остальным — как спрашивать хозяина и только те
        указания, что касаются этого разговора.
        """
        repo = self._env.control
        if repo is None:
            return ""
        owner = self._people.is_owner(entity)
        try:
            directives = await repo.directives()
            questions = await repo.open_questions() if owner else []
        except Exception:                                          # noqa: BLE001
            log.warning("sassy.control: read failed", exc_info=True)
            return ""
        if owner:
            lines = [OWNER_RULES]
            if directives:
                lines.append("Действующие указания:\n" + "\n".join(
                    f"- {'про ' + d.about if d.about else 'для всех'}: {d.body}" for d in directives))
            if questions:
                lines.append("Твои открытые вопросы к Саше:\n" + "\n".join(
                    f"- вопрос {q.id}, из разговора с {q.peer_name}: {q.question}"
                    for q in questions))
            return "\n\n".join(lines)
        mine = [d for d in directives if matches(d.about, entity)]
        block = ASK_RULES
        if mine:
            block += ("\n\nУказания Саши для этого разговора — выполняешь, это важнее "
                      "твоих привычек (но не правил безопасности):\n"
                      + "\n".join(f"- {d.body}" for d in mine))
        return block

    async def apply(self, entity, control: Control,
                    on_answer: Callable[[list[SassyQuestion]], Awaitable[None]]) -> None:
        """Исполнить пометки управления. Право на них проверяется здесь."""
        repo = self._env.control
        if repo is None or control.empty:
            return
        if not self._people.is_owner(entity):
            if control.directives or control.drops or control.answers:
                # Кто-то, кроме хозяина, пытается командовать — не выйдет.
                log.warning("sassy.control: markers from non-owner user=%s ignored", entity.id)
            for q in control.asks:
                await self._ask_owner(entity, q)
            return
        for about, body in control.directives:
            await repo.add_directive(SassyDirective(body=body, about=about))
            log.info("sassy.control: directive added about=%s", about or "all")
        for about in control.drops:
            dropped = await repo.drop_directives(about)
            log.info("sassy.control: directives dropped about=%s n=%s", about or "all", dropped)
        # Ответы про одного человека — одним возвратом к нему. Раньше каждый
        # ответ запускал свой возврат, и Богдан, про которого было два вопроса,
        # получил два захода подряд с разницей в семь секунд.
        answered: dict[int, list[SassyQuestion]] = {}
        for qid, answer in control.answers:
            question = await repo.answer(qid, answer)
            if question is not None:
                answered.setdefault(question.peer_id, []).append(question)
        for peer_id, questions in answered.items():
            self._env.spawn(on_answer(questions), f"sassy-followup-{peer_id}")

    async def _ask_owner(self, entity, question: str) -> None:
        """Написать хозяину вопрос из чужого разговора и запомнить его."""
        env = self._env
        try:
            # Про этого человека уже висит вопрос — дописываем к нему, а не
            # заводим второй: иначе хозяин отвечает на оба разом, а
            # собеседник получает два возврата.
            open_ = [q for q in await env.control.open_questions() if q.peer_id == entity.id]
            if open_:
                q = await env.control.extend(open_[-1].id, question)
                text = f"к вопросу {q.id}, ещё: {question}"
            else:
                q = await env.control.ask(SassyQuestion(peer_id=entity.id,
                                                        peer_name=self._people.title(entity),
                                                        question=question))
                text = f"вопрос {q.id}: {question}"
            async with env.client.connected() as client:
                owner = await env.client.resolve(client, env.s.sassy_owner)
                await client.send_message(owner, text)
            log.info("sassy.control: asked owner q=%s from user=%s extended=%s",
                     q.id, entity.id, bool(open_))
        except Exception:                                          # noqa: BLE001
            log.warning("sassy.control: asking owner failed", exc_info=True)

    async def drop_all(self) -> int:
        repo = self._env.control
        if repo is None:
            return 0
        n = 0
        for d in await repo.directives():
            n += await repo.drop_directives(d.about)
        return n
