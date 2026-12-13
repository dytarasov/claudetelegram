"""Обида и блок: исполнение пометок [обида], [простил], [заблокировать].

Что это и зачем — в persona/grudge.py. Здесь — права и последствия.

Права. Обидеться Сасси может на кого угодно, даже на хозяина: это чувство, и
оно меняет только тон. Блок — действие аккаунта, и оно узкое, как всё, что
аккаунт делает сам (CLAUDE.md, «исключения из кнопки»):
  • только незнакомцев — семью и хозяина никогда;
  • только если есть за что: уже обижен или человек давно неприятен
    (симпатия не выше -0.6); на первую грубость — обида, а не блок;
  • только на время (BLOCK_DAYS), потом разблокирует сам, как остывший
    человек; хозяин разблокирует кнопкой на /sassy раньше;
  • каждый блок — в журнал userbot_actions и сообщением хозяину.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from ...infrastructure.userbot.persona import Feelings, sulk_hours
from ...infrastructure.userbot.persona.grudge import BLOCK_DAYS
from .delivery import Delivery
from .env import Env, People

log = logging.getLogger(__name__)

BLOCK_WARMTH = -0.6


class Grudges:
    def __init__(self, env: Env, people: People, delivery: Delivery) -> None:
        self._env = env
        self._people = people
        self._delivery = delivery

    @property
    def _repo(self):
        cards = self._env.cards
        return getattr(cards, "repo", None) if cards is not None else None

    async def sulk(self, entity) -> str | None:
        """За что Сасси сейчас обижен на человека — или None."""
        card = await self._env.cards.get(entity.id) if self._env.cards else None
        if card is None or card.sulk_until is None:
            return None
        return (card.sulk_reason or "задел") if card.sulk_until > _now() else None

    async def may_block(self, entity) -> bool:
        if self._people.is_family(entity) or self._people.is_owner(entity):
            return False
        if await self.sulk(entity):
            return True
        if self._env.cards is None:
            return False
        bond = await self._env.cards.bond(entity.id, self._people.base_bond(entity))
        return bond.warmth <= BLOCK_WARMTH

    async def apply(self, entity, feelings: Feelings) -> str | None:
        """Исполнить пометки. Вернёт причину блока, если блок разрешён: сам
        блок — после того как ушло последнее слово (block())."""
        repo = self._repo
        if repo is None or feelings.empty:
            return None
        name = self._people.title(entity)
        if feelings.forgive:
            await repo.set_sulk(entity.id, name, None, None)
            log.info("sassy.grudges: forgave user=%s", entity.id)
        if feelings.block is not None:
            if await self.may_block(entity):
                return feelings.block
            # Блок не положен (семья, первая грубость) — остаётся обидой.
            log.info("sassy.grudges: block not allowed user=%s, sulking instead", entity.id)
            feelings.sulk = feelings.sulk or feelings.block
        if feelings.sulk is not None and not feelings.forgive:
            await self._offend(entity, name, feelings.sulk)
        return None

    async def _offend(self, entity, name: str, reason: str) -> None:
        """Обида: на несколько часов, и симпатия падает на шаг сразу, не
        дожидаясь разбора разговора."""
        env, repo = self._env, self._repo
        card = await env.cards.get(entity.id)
        until = _now() + timedelta(hours=sulk_hours(env.rng))
        if card is not None and card.sulk_until is not None and card.sulk_until > until:
            until = card.sulk_until
        await repo.set_sulk(entity.id, name, until, reason[:200])
        bond = (await env.cards.bond(entity.id, self._people.base_bond(entity))).nudged(-1, 0)
        await repo.set_bond(entity.id, name, bond.warmth, bond.trust)
        log.info("sassy.grudges: sulking user=%s until=%s warmth=%+.2f",
                 entity.id, until.astimezone(env.tz).strftime("%d.%m %H:%M"), bond.warmth)

    async def block(self, client, entity, reason: str) -> bool:
        """Заблокировать на BLOCK_DAYS: Telegram, база, журнал, хозяину."""
        from telethon import functions
        repo = self._repo
        name = self._people.title(entity)
        try:
            await client(functions.contacts.BlockRequest(id=entity))
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.grudges: block failed user=%s: %s", entity.id, exc)
            return False
        until = _now() + timedelta(days=BLOCK_DAYS)
        await repo.set_block(entity.id, name, until, reason[:200])
        await self._delivery.record(entity, "block", reason, "Сасси заблокировал")
        log.info("sassy.grudges: blocked user=%s until=%s", entity.id, until.date())
        await self._tell_owner(client, f"заблокировал {name} на {BLOCK_DAYS} дня: {reason}. "
                                       f"Разблокировать можно на экране Сасси в боте")
        return True

    async def unblock(self, peer_id: int, by: str) -> bool:
        """Снять блок — сам по сроку или кнопкой хозяина."""
        from telethon import functions
        env, repo = self._env, self._repo
        if repo is None:
            return False
        try:
            async with env.client.connected() as client:
                entity = await client.get_entity(peer_id)
                await client(functions.contacts.UnblockRequest(id=entity))
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.grudges: unblock failed user=%s: %s", peer_id, exc)
            return False
        await repo.set_block(peer_id, self._people.title(entity), None, None)
        await repo.set_sulk(peer_id, self._people.title(entity), None, None)
        await self._delivery.record(entity, "unblock", by, "Сасси разблокировал")
        log.info("sassy.grudges: unblocked user=%s by=%s", peer_id, by)
        return True

    async def forgive(self, peer_id: int) -> None:
        """Снять обиду кнопкой хозяина."""
        if self._repo is not None:
            card = await self._env.cards.get(peer_id)
            await self._repo.set_sulk(peer_id, card.name if card else str(peer_id), None, None)

    async def release_expired(self) -> int:
        """Разблокировать тех, у кого вышел срок: остыл."""
        if self._repo is None:
            return 0
        done = 0
        for card in await self._repo.grudges():
            if card.blocked_until is not None and card.blocked_until <= _now():
                done += await self.unblock(card.peer_id, "вышел срок")
        return done

    async def list(self) -> list:
        return await self._repo.grudges() if self._repo is not None else []

    async def _tell_owner(self, client, text: str) -> None:
        env = self._env
        try:
            owner = await env.client.resolve(client, env.s.sassy_owner)
            await client.send_message(owner, text)
        except Exception:                                          # noqa: BLE001
            log.warning("sassy.grudges: owner notice failed", exc_info=True)


def _now() -> datetime:
    return datetime.now(timezone.utc)
