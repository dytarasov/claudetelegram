"""Журнал действий от имени аккаунта: предложено → одобрено → исполнено.

Смысл двухшагового исполнения (claim → finish) описан в порте
UserbotActionRepository. Здесь только SQL, и главное в нём — условия в WHERE:
именно они, а не проверка в коде сервиса, делают двойное нажатие безопасным.
Проверка в коде между SELECT и UPDATE оставила бы окно, в которое пролезет
второй тап; условие в самом UPDATE такого окна не оставляет.
"""
from __future__ import annotations

from ...domain.models import UserbotAction
from .base import BaseRepository

_COLUMNS = """id, kind, target, target_title, body, reply_to, reason, status, result,
              confirm_chat, confirm_message, created_at, decided_at"""


class PgUserbotActionRepository(BaseRepository):
    @staticmethod
    def _row(row) -> UserbotAction:
        return UserbotAction(
            id=row["id"], kind=row["kind"], target=row["target"],
            target_title=row["target_title"], body=row["body"], reply_to=row["reply_to"],
            reason=row["reason"], status=row["status"], result=row["result"],
            confirm_chat=row["confirm_chat"], confirm_message=row["confirm_message"],
            created_at=row["created_at"], decided_at=row["decided_at"],
        )

    async def add(self, action: UserbotAction) -> UserbotAction:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"""INSERT INTO userbot_actions (kind, target, target_title, body,
                                                 reply_to, reason)
                    VALUES ($1,$2,$3,$4,$5,$6) RETURNING {_COLUMNS}""",
                action.kind, action.target, action.target_title, action.body,
                action.reply_to, action.reason)
        return self._row(row)

    async def get(self, action_id: int) -> UserbotAction | None:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM userbot_actions WHERE id=$1", action_id)
        return self._row(row) if row else None

    async def claim(self, action_id: int) -> UserbotAction | None:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"""UPDATE userbot_actions SET status='running'
                    WHERE id=$1 AND status='pending' RETURNING {_COLUMNS}""", action_id)
        return self._row(row) if row else None

    async def finish(self, action_id: int, status: str,
                     result: str | None = None) -> UserbotAction | None:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"""UPDATE userbot_actions SET status=$2, result=$3, decided_at=now()
                    WHERE id=$1 AND status='running' RETURNING {_COLUMNS}""",
                action_id, status, result)
        return self._row(row) if row else None

    async def cancel(self, action_id: int) -> UserbotAction | None:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                f"""UPDATE userbot_actions SET status='cancelled', decided_at=now()
                    WHERE id=$1 AND status='pending' RETURNING {_COLUMNS}""", action_id)
        return self._row(row) if row else None

    async def set_confirm_message(self, action_id: int, chat_id: int,
                                  message_id: int) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                """UPDATE userbot_actions SET confirm_chat=$2, confirm_message=$3
                   WHERE id=$1""", action_id, chat_id, message_id)

    async def recent(self, limit: int = 10) -> list[UserbotAction]:
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                f"SELECT {_COLUMNS} FROM userbot_actions ORDER BY id DESC LIMIT $1", limit)
        return [self._row(r) for r in rows]

    async def pending_count(self) -> int:
        async with self._db.connection() as conn:
            return int(await conn.fetchval(
                "SELECT count(*) FROM userbot_actions WHERE status='pending'") or 0)
