"""Хранение дневника эмоций — временного ряда оценок состояния."""
from __future__ import annotations

from ...domain.models import DiaryEntry
from .base import BaseRepository

_COLUMNS = ("id, chat_id, score, note, prompt_message_id, coach_topic, "
            "asked_at, answered_at, created_at")


class PgDiaryRepository(BaseRepository):
    @staticmethod
    def _row(row) -> DiaryEntry:
        return DiaryEntry(
            id=row["id"], chat_id=row["chat_id"], score=row["score"], note=row["note"],
            prompt_message_id=row["prompt_message_id"], coach_topic=row["coach_topic"],
            asked_at=row["asked_at"], answered_at=row["answered_at"],
            created_at=row["created_at"],
        )

    async def add(self, entry: DiaryEntry) -> DiaryEntry:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"""INSERT INTO emotion_diary (chat_id, score, note, coach_topic)
                    VALUES ($1,$2,$3,$4)
                    RETURNING {_COLUMNS}""",
                entry.chat_id, entry.score, entry.note, entry.coach_topic,
            )
        return self._row(row)

    async def get(self, entry_id: int) -> DiaryEntry | None:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM emotion_diary WHERE id=$1", entry_id)
        return self._row(row) if row else None

    async def answer(self, entry_id: int, score: int) -> DiaryEntry | None:
        """Проставить оценку только незаполненной записи.

        Условие `score IS NULL` — страховка от двойного нажатия: если человек
        тапнул цифру дважды (или по старому сообщению), второй раз вернётся None,
        и обработчик не станет ни заводить дубль заметки, ни писать «записал».
        """
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"""UPDATE emotion_diary SET score=$2, answered_at=now()
                     WHERE id=$1 AND score IS NULL
                     RETURNING {_COLUMNS}""",
                entry_id, score,
            )
        return self._row(row) if row else None

    async def set_prompt_message(self, entry_id: int, message_id: int) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "UPDATE emotion_diary SET prompt_message_id=$2 WHERE id=$1",
                entry_id, message_id)

    async def set_note(self, entry_id: int, note: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "UPDATE emotion_diary SET note=$2 WHERE id=$1", entry_id, note)

    async def awaiting_note(self, chat_id: int, prompt_message_id: int) -> DiaryEntry | None:
        """Запись этого пинга, уже с оценкой, но ещё без причины.

        score IS NOT NULL — причину принимаем только после оценки; note IS NULL —
        один раз, повторный ответ на тот же пинг уже не перепишет."""
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"""SELECT {_COLUMNS} FROM emotion_diary
                     WHERE chat_id=$1 AND prompt_message_id=$2
                       AND score IS NOT NULL AND note IS NULL
                     ORDER BY asked_at DESC LIMIT 1""",
                chat_id, prompt_message_id,
            )
        return self._row(row) if row else None

    async def recent(self, chat_id: int, limit: int = 30) -> list[DiaryEntry]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                f"""SELECT {_COLUMNS} FROM emotion_diary
                     WHERE chat_id=$1
                     ORDER BY asked_at DESC
                     LIMIT $2""",
                chat_id, limit,
            )
        return [self._row(r) for r in rows]
