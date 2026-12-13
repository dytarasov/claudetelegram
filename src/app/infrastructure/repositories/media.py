"""Картинки в памяти: SQL таблицы media (см. миграцию 0025)."""
from __future__ import annotations

from datetime import datetime

from .base import BaseRepository, vector_literal


class PgMediaRepository(BaseRepository):
    async def known_paths(self) -> set[str]:
        async with self._db.connection() as conn:
            return {r["path"] for r in await conn.fetch("SELECT path FROM media")}

    async def add(self, *, kind: str, path: str, created_at: datetime, turn_id: int | None,
                  t_sec: float | None, caption: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "INSERT INTO media (kind, path, created_at, turn_id, t_sec, caption) "
                "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (path) DO NOTHING",
                kind, path, created_at, turn_id, t_sec, caption)

    async def turn_mentioning(self, needle: str) -> int | None:
        """Ход, в чьей реплике упомянут файл или папка (так фото узнаёт свой разговор)."""
        async with self._db.connection() as conn:
            return await conn.fetchval(
                "SELECT id FROM turns WHERE strpos(prompt, $1) > 0 ORDER BY id LIMIT 1", needle)

    async def turn_prompt(self, turn_id: int) -> str:
        async with self._db.connection() as conn:
            return await conn.fetchval("SELECT prompt FROM turns WHERE id = $1", turn_id) or ""

    async def pending(self, limit: int) -> list[tuple[int, str]]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                "SELECT id, path FROM media WHERE embedding IS NULL AND embedding_model IS NULL ORDER BY id LIMIT $1", limit)
        return [(r["id"], r["path"]) for r in rows]

    async def set_embedding(self, media_id: int, vector: list[float] | None, model: str) -> None:
        async with self._db.connection() as conn:
            if vector is None:   # битый файл: помечаем, чтобы не крутить его вечно
                await conn.execute("UPDATE media SET embedding_model = $2 WHERE id = $1",
                                   media_id, f"broken:{model}")
                return
            await conn.execute(
                "UPDATE media SET embedding = $2::vector, embedding_model = $3 WHERE id = $1",
                media_id, vector_literal(vector), model)

    async def search(self, vector: list[float], limit: int, kind: str | None = None,
                     since: datetime | None = None, until: datetime | None = None) -> list[dict]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                """SELECT m.id, m.kind, m.path, m.t_sec, m.caption, m.created_at, m.turn_id,
                          1 - (m.embedding <=> $1::vector) AS score,
                          left(t.prompt, 400) AS said, left(t.answer, 300) AS answered
                   FROM media m LEFT JOIN turns t ON t.id = m.turn_id
                   WHERE m.embedding IS NOT NULL
                     AND ($3::text IS NULL OR m.kind = $3)
                     AND ($4::timestamptz IS NULL OR m.created_at >= $4)
                     AND ($5::timestamptz IS NULL OR m.created_at < $5)
                   ORDER BY m.embedding <=> $1::vector LIMIT $2""",
                vector_literal(vector), limit, kind, since, until)
        return [dict(r) for r in rows]

    async def vector_of(self, path: str) -> list[float] | None:
        async with self._db.connection() as conn:
            raw = await conn.fetchval("SELECT embedding::text FROM media WHERE path = $1", path)
        return [float(x) for x in raw.strip("[]").split(",")] if raw else None

    async def stats(self) -> dict:
        async with self._db.connection() as conn:
            r = await conn.fetchrow(
                "SELECT count(*) total, count(embedding) indexed, "
                "count(*) FILTER (WHERE kind='photo') photos, "
                "count(*) FILTER (WHERE kind='frame') frames FROM media")
        return dict(r)
