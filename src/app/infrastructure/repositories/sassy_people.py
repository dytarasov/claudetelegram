"""Карточки людей у Сасси и его отношение к ним."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .base import BaseRepository

_COLS = ("peer_id, name, card, last_id, updated_at, warmth, trust, "
         "sulk_until, sulk_reason, blocked_until, block_reason")


@dataclass(slots=True)
class PersonCard:
    peer_id: int
    name: str
    card: str
    last_id: int
    updated_at: datetime | None
    warmth: float | None = None     # None — ещё не оценивал
    trust: float | None = None
    sulk_until: datetime | None = None      # обижен до
    sulk_reason: str | None = None
    blocked_until: datetime | None = None   # в блоке до
    block_reason: str | None = None


class PgSassyPeopleRepository(BaseRepository):
    async def get(self, peer_id: int) -> PersonCard | None:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(f"SELECT {_COLS} FROM sassy_people WHERE peer_id=$1", peer_id)
        return PersonCard(**dict(row)) if row else None

    async def put(self, card: PersonCard) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                """INSERT INTO sassy_people (peer_id, name, card, last_id, warmth, trust)
                   VALUES ($1,$2,$3,$4,$5,$6)
                   ON CONFLICT (peer_id) DO UPDATE SET name=EXCLUDED.name, card=EXCLUDED.card,
                   last_id=EXCLUDED.last_id, warmth=EXCLUDED.warmth, trust=EXCLUDED.trust,
                   updated_at=now()""",
                card.peer_id, card.name, card.card, card.last_id, card.warmth, card.trust)

    async def recent(self, limit: int = 10) -> list[PersonCard]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                f"SELECT {_COLS} FROM sassy_people ORDER BY updated_at DESC LIMIT $1", limit)
        return [PersonCard(**dict(r)) for r in rows]

    # ---- обида, блок, отношение ------------------------------------------ #
    # Каждое — своим UPDATE после «вставить, если нет»: переписанная карточка
    # не должна снимать обиду, а обида — стирать карточку.
    async def _ensure(self, conn, peer_id: int, name: str) -> None:
        await conn.execute(
            """INSERT INTO sassy_people (peer_id, name, card) VALUES ($1,$2,'')
               ON CONFLICT (peer_id) DO NOTHING""", peer_id, name)

    async def set_bond(self, peer_id: int, name: str, warmth: float, trust: float) -> None:
        async with self._db.connection() as conn:
            await self._ensure(conn, peer_id, name)
            await conn.execute("UPDATE sassy_people SET warmth=$2, trust=$3 WHERE peer_id=$1",
                               peer_id, warmth, trust)

    async def set_sulk(self, peer_id: int, name: str, until: datetime | None,
                       reason: str | None) -> None:
        async with self._db.connection() as conn:
            await self._ensure(conn, peer_id, name)
            await conn.execute(
                "UPDATE sassy_people SET sulk_until=$2, sulk_reason=$3 WHERE peer_id=$1",
                peer_id, until, reason)

    async def set_block(self, peer_id: int, name: str, until: datetime | None,
                        reason: str | None) -> None:
        async with self._db.connection() as conn:
            await self._ensure(conn, peer_id, name)
            await conn.execute(
                "UPDATE sassy_people SET blocked_until=$2, block_reason=$3 WHERE peer_id=$1",
                peer_id, until, reason)

    async def grudges(self) -> list[PersonCard]:
        """Все, на кого сейчас обида или кто в блоке."""
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                f"""SELECT {_COLS} FROM sassy_people
                    WHERE blocked_until IS NOT NULL OR sulk_until > now()
                    ORDER BY peer_id""")
        return [PersonCard(**dict(r)) for r in rows]
