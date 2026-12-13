"""Хранение того, что Сасси понял о себе, и журнала его рефлексий."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .base import BaseRepository


@dataclass(slots=True)
class SelfItem:
    id: int
    kind: str
    body: str
    run_id: int | None
    created_at: datetime | None


@dataclass(slots=True)
class Reflection:
    id: int
    summary: str | None
    knobs_before: str | None
    knobs_after: str | None
    retired_ids: list[int]
    rolled_back: bool
    created_at: datetime | None


class PgSassySelfRepository(BaseRepository):
    async def active(self) -> list[SelfItem]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                """SELECT id, kind, body, run_id, created_at FROM sassy_self
                   WHERE active ORDER BY id""")
        return [SelfItem(**dict(r)) for r in rows]

    async def start_run(self, summary: str, knobs_before: str, knobs_after: str,
                        retired: list[int]) -> int:
        async with self._db.connection() as conn:
            return await conn.fetchval(
                """INSERT INTO sassy_reflections (summary, knobs_before, knobs_after, retired_ids)
                   VALUES ($1,$2,$3,$4) RETURNING id""",
                summary, knobs_before, knobs_after, retired)

    async def add(self, run_id: int, kind: str, body: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "INSERT INTO sassy_self (kind, body, run_id) VALUES ($1,$2,$3)", kind, body, run_id)

    async def retire(self, ids: list[int]) -> int:
        if not ids:
            return 0
        async with self._db.connection() as conn:
            status = await conn.execute(
                "UPDATE sassy_self SET active=false WHERE active AND id = ANY($1)", ids)
        return int(status.split()[-1]) if status else 0

    async def last_run(self) -> Reflection | None:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                """SELECT id, summary, knobs_before, knobs_after, retired_ids, rolled_back,
                          created_at FROM sassy_reflections ORDER BY id DESC LIMIT 1""")
        if row is None:
            return None
        data = dict(row)
        data["retired_ids"] = list(data["retired_ids"] or [])
        return Reflection(**data)

    async def rollback(self, run: Reflection) -> None:
        """Откатить прогон: снять его добавления и вернуть снятое им."""
        async with self._db.connection() as conn:
            async with conn.transaction():
                await conn.execute("UPDATE sassy_self SET active=false WHERE run_id=$1", run.id)
                if run.retired_ids:
                    await conn.execute("UPDATE sassy_self SET active=true WHERE id = ANY($1)",
                                       run.retired_ids)
                await conn.execute("UPDATE sassy_reflections SET rolled_back=true WHERE id=$1",
                                   run.id)
