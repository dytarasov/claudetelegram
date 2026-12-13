"""Хранение памяти Сасси. Кто что видит — решает сервис (services/sassy/knowledge.py)."""
from __future__ import annotations

from ...domain.models import SassyNote
from .base import BaseRepository

_COLUMNS = "id, about_id, about_name, fact, source_id, private, created_at"


class PgSassyMemoryRepository(BaseRepository):
    @staticmethod
    def _row(r) -> SassyNote:
        return SassyNote(id=r["id"], about_id=r["about_id"], about_name=r["about_name"],
                         fact=r["fact"], source_id=r["source_id"], private=r["private"],
                         created_at=r["created_at"])

    async def add(self, note: SassyNote) -> SassyNote:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"""INSERT INTO sassy_memory (about_id, about_name, fact, source_id, private)
                    VALUES ($1,$2,$3,$4,$5) RETURNING {_COLUMNS}""",
                note.about_id, note.about_name, note.fact, note.source_id, note.private)
        return self._row(row)

    async def recent(self, limit: int = 60) -> list[SassyNote]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                f"SELECT {_COLUMNS} FROM sassy_memory ORDER BY id DESC LIMIT $1", limit)
        return [self._row(r) for r in rows]

    async def about(self, user_id: int, limit: int = 30) -> list[SassyNote]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                f"""SELECT {_COLUMNS} FROM sassy_memory
                    WHERE about_id = $1 OR source_id = $1 ORDER BY id DESC LIMIT $2""",
                user_id, limit)
        return [self._row(r) for r in rows]
