"""Банк манеры: SQL хранения, индексации и выдачи образцов стиля хозяина.

Банк один (таблица sassy_style, миграция 0009), но выдача фильтруется по
собеседнику: незнакомцу идут только обезличенные образцы (safe=true), семье —
любые. Так правило видимости (knowledge.py::world) остаётся в силе и на уровне
«примеров стиля»: чужим про семью, деньги и личное — ни слова.

Вектор считается по reply (сами слова хозяина — это и есть единица манеры),
а не по склейке ctx+reply: усреднять вопрос и ответ в один вектор нельзя
(урок миграции 0008). ctx хранится только чтобы показать модели, на что он так
отвечал, в усреднение он не идёт.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from .base import BaseRepository, vector_literal


@dataclass(slots=True)
class StyleSample:
    """Один образец манеры: как хозяин ответил (reply) на что-то (ctx)."""
    id: int
    ctx: str
    reply: str
    tone: dict


class PgStyleRepository(BaseRepository):
    @staticmethod
    def _tone(raw) -> dict:
        # jsonb приезжает строкой — asyncpg его сам не декодирует.
        if isinstance(raw, dict):
            return raw
        try:
            value = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    async def insert_many(self, rows: Sequence[dict]) -> int:
        """Залить пачку образцов. Дубли (один и тот же нормализованный reply —
        «ок», «еду») отбрасываются по уникальному dedup, а не копятся: короткие
        реплики повторяются тысячами и забили бы банк одним и тем же."""
        if not rows:
            return 0
        async with self._db.connection() as conn:
            await conn.executemany(
                """INSERT INTO sassy_style
                       (ctx, reply, peer_kind, year, len, tone, safe, dedup)
                   VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7,$8)
                   ON CONFLICT (dedup) DO NOTHING""",
                [(r.get("ctx", ""), r["reply"], r["peer_kind"], r.get("year"),
                  r["len"], json.dumps(r.get("tone", {}), ensure_ascii=False),
                  bool(r.get("safe", True)), r["dedup"]) for r in rows])
        return len(rows)

    async def pending_embeddings(self, model: str, limit: int = 200) -> list[tuple[int, str]]:
        """Образцы без актуального вектора — порциями, как в chunks."""
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                """SELECT id, reply FROM sassy_style
                    WHERE embedding IS NULL OR embedding_model IS DISTINCT FROM $1
                    ORDER BY id LIMIT $2""",
                model, limit)
        return [(r["id"], r["reply"]) for r in rows]

    async def set_embedding(self, sample_id: int, vector: list[float], model: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "UPDATE sassy_style SET embedding = $2::vector, embedding_model = $3 WHERE id = $1",
                sample_id, vector_literal(vector), model)

    async def search(self, vector: list[float], model: str, *, include_private: bool,
                     limit: int = 16) -> list[StyleSample]:
        """Ближайшие по смыслу образцы. include_private=True (семья) снимает
        фильтр safe; незнакомцу (False) видны только обезличенные."""
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                """SELECT id, ctx, reply, tone
                     FROM sassy_style
                    WHERE embedding IS NOT NULL AND embedding_model = $2
                      AND (safe = true OR $3)
                    ORDER BY embedding <=> $1::vector
                    LIMIT $4""",
                vector_literal(vector), model, include_private, limit)
        return [StyleSample(r["id"], r["ctx"], r["reply"], self._tone(r["tone"])) for r in rows]

    async def count(self) -> int:
        async with self._db.connection() as conn:
            return await conn.fetchval("SELECT count(*) FROM sassy_style")

    async def stats(self, model: str) -> dict[str, int]:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                """SELECT count(*) AS total,
                          count(*) FILTER (WHERE embedding IS NOT NULL
                                             AND embedding_model = $1) AS indexed,
                          count(*) FILTER (WHERE safe) AS safe
                     FROM sassy_style""",
                model)
        return {"total": row["total"], "indexed": row["indexed"], "safe": row["safe"]}
