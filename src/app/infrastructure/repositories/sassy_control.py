"""Указания хозяина Сасси и вопросы к нему. Кто вправе — решает сервис."""
from __future__ import annotations

from ...domain.models import SassyDirective, SassyQuestion
from .base import BaseRepository


class PgSassyControlRepository(BaseRepository):
    @staticmethod
    def _directive(r) -> SassyDirective:
        return SassyDirective(id=r["id"], about=r["about"], body=r["body"],
                              active=r["active"], created_at=r["created_at"])

    @staticmethod
    def _question(r) -> SassyQuestion:
        return SassyQuestion(id=r["id"], peer_id=r["peer_id"], peer_name=r["peer_name"],
                             question=r["question"], status=r["status"], answer=r["answer"],
                             created_at=r["created_at"])

    async def add_directive(self, directive: SassyDirective) -> SassyDirective:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                """INSERT INTO sassy_directives (about, body) VALUES ($1, $2)
                   RETURNING id, about, body, active, created_at""",
                directive.about, directive.body)
        return self._directive(row)

    async def drop_directives(self, about: str | None) -> int:
        async with self._db.connection() as conn:
            if about is None:
                status = await conn.execute(
                    "UPDATE sassy_directives SET active=false WHERE active AND about IS NULL")
            else:
                status = await conn.execute(
                    """UPDATE sassy_directives SET active=false
                       WHERE active AND lower(about) = lower($1)""", about)
        return int(status.split()[-1]) if status else 0

    async def directives(self) -> list[SassyDirective]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                """SELECT id, about, body, active, created_at FROM sassy_directives
                   WHERE active ORDER BY id""")
        return [self._directive(r) for r in rows]

    async def ask(self, question: SassyQuestion) -> SassyQuestion:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                """INSERT INTO sassy_questions (peer_id, peer_name, question)
                   VALUES ($1, $2, $3)
                   RETURNING id, peer_id, peer_name, question, status, answer, created_at""",
                question.peer_id, question.peer_name, question.question)
        return self._question(row)

    async def extend(self, question_id: int, addition: str) -> SassyQuestion | None:
        """Дописать к открытому вопросу: собеседник успел добавить нового."""
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                """UPDATE sassy_questions SET question = question || E'\nЕщё: ' || $2
                   WHERE id=$1 AND status='open'
                   RETURNING id, peer_id, peer_name, question, status, answer, created_at""",
                question_id, addition)
        return self._question(row) if row else None

    async def open_questions(self) -> list[SassyQuestion]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                """SELECT id, peer_id, peer_name, question, status, answer, created_at
                   FROM sassy_questions WHERE status='open' ORDER BY id""")
        return [self._question(r) for r in rows]

    async def answer(self, question_id: int, answer: str) -> SassyQuestion | None:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                """UPDATE sassy_questions SET status='answered', answer=$2, answered_at=now()
                   WHERE id=$1 AND status='open'
                   RETURNING id, peer_id, peer_name, question, status, answer, created_at""",
                question_id, answer)
        return self._question(row) if row else None
