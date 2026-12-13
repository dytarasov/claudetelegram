"""Доставка: как готовый ответ уходит в переписку и в журнал.

Одна на все случаи — ответ, возврат с ответом хозяина, «написать первым».
Раньше у каждого был свой цикл отправки, и они расходились: у одного были
паузы между сообщениями и стикеры, у другого нет.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ...domain.models import UserbotAction
from ...infrastructure.userbot.media import StickerBox
from ...infrastructure.userbot.persona import (BASIC_REACTIONS, FALLBACK_REACTION, Part, Plan,
                                               humanize, normalize_reaction, typing_time)
from .env import REASON_REPLY, Env
from .transcript import display

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Sent:
    ids: list[int] = field(default_factory=list)       # id ушедших текстовых сообщений
    journal: list[str] = field(default_factory=list)   # что ушло — для userbot_actions

    @property
    def body(self) -> str:
        return "\n".join(j for j in self.journal if j)


class Delivery:
    def __init__(self, env: Env) -> None:
        self._env = env
        self._media = StickerBox()
        self._reactions: set[str] | None = None

    async def send(self, client, entity, parts: list[Part], plan: Plan,
                   known_ids: set[int] | None = None, react_to: int | None = None,
                   warmed_up: bool = False) -> Sent:
        """Отправить пачку: каждое сообщение «печатается» пропорционально длине.

        known_ids — сообщения, на которые можно ответить цитатой или реакцией
        (остальные номера модель могла выдумать); react_to — куда ставить
        реакцию без номера. warmed_up — «печатает» уже шло, пока думала
        модель, поэтому первое сообщение уходит быстрее.
        """
        env, known = self._env, known_ids or set()
        out = Sent()
        for i, part in enumerate(parts):
            if part.kind == "reaction":
                # Реакция — без «печатает»: её ставят одним касанием.
                target = part.reply_to if part.reply_to in known else react_to
                if target is not None:
                    out.journal.append(await self.react(client, entity, target, part.value))
            elif part.kind == "text":
                text = humanize(part.value, env.rng)
                wait = typing_time(text, plan.per_char)
                if i == 0 and warmed_up:
                    wait = min(wait, 3.0)
                async with client.action(entity, "typing"):
                    await env.sleep(wait)
                quote = part.reply_to if part.reply_to in known else None
                msg = await client.send_message(entity, text, reply_to=quote)
                out.ids.append(msg.id)
                out.journal.append(f"[ответ #{quote}] {text}" if quote else text)
            elif part.kind == "sticker":
                async with client.action(entity, "typing"):
                    await env.sleep(env.rng.uniform(0.8, 2.0))
                out.journal.append(await self._media.send_sticker(client, entity, part.value, env.rng))
            else:
                async with client.action(entity, "typing"):
                    await env.sleep(env.rng.uniform(1.5, 3.5))
                out.journal.append(await self._media.send_gif(client, entity, part.value, env.rng))
            if i < len(parts) - 1:
                await env.sleep(env.rng.uniform(*plan.gap))
        return out

    async def react(self, client, entity, message_id: int, emoji: str) -> str:
        """Поставить реакцию. Незнакомую Telegram эмодзи меняем на «нравится»: модель
        иногда выбирает то, что обычному аккаунту недоступно."""
        from telethon import functions, types
        reaction = (normalize_reaction(emoji, await self._allowed(client)) or FALLBACK_REACTION)
        try:
            await client(functions.messages.SendReactionRequest(
                peer=entity, msg_id=message_id,
                reaction=[types.ReactionEmoji(emoticon=reaction)]))
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.delivery: reaction failed msg=%s: %s", message_id, exc)
            return ""
        return f"[реакция {reaction} на #{message_id}]"

    async def _allowed(self, client) -> set[str]:
        """Реакции, доступные обычному аккаунту. Спрашиваем Telegram один раз."""
        if self._reactions is None:
            try:
                from telethon import functions
                res = await client(functions.messages.GetAvailableReactionsRequest(hash=0))
                self._reactions = {r.reaction for r in res.reactions
                                   if not getattr(r, "premium", False)
                                   and not getattr(r, "inactive", False)}
            except Exception:                                      # noqa: BLE001
                log.warning("sassy.delivery: reactions list unavailable", exc_info=True)
                self._reactions = set(BASIC_REACTIONS)
        return self._reactions

    async def audit(self, entity, body: str, message_id: int, reason: str = REASON_REPLY) -> None:
        """Каждое сообщение от имени аккаунта — в userbot_actions."""
        if body:
            await self.record(entity, "send", body, reason, f"сообщение {message_id}")

    async def record(self, entity, kind: str, body: str, reason: str, result: str = "") -> None:
        """Любое действие аккаунта — отправка, блок, разблок — в журнал."""
        target = f"@{entity.username}" if getattr(entity, "username", None) else str(entity.id)
        try:
            action = await self._env.actions.add(UserbotAction(
                kind=kind, target=target, target_title=display(entity), body=body,
                reason=reason))
            await self._env.actions.claim(action.id)
            await self._env.actions.finish(action.id, "done", result or kind)
        except Exception:                                          # noqa: BLE001
            log.warning("sassy.delivery: journal failed kind=%s", kind, exc_info=True)
