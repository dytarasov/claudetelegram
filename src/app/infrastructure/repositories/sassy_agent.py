"""Сессии Сасси v2 — история разговора на собеседника."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from .base import BaseRepository


@dataclass(slots=True)
class AgentSession:
    id: str
    summary: str = ""
    messages: list[dict] = field(default_factory=list)
    cost_usd: float = 0.0


class PgSassyAgentRepository(BaseRepository):
    async def get(self, session_id: str) -> AgentSession | None:
        async with self._db.connection() as conn:
            row = await conn.fetchrow(
                "SELECT id, summary, messages, cost_usd FROM sassy_agent_sessions WHERE id=$1",
                session_id)
        if row is None:
            return None
        messages = row["messages"]
        if isinstance(messages, str):
            messages = json.loads(messages)
        return AgentSession(row["id"], row["summary"], list(messages or []), row["cost_usd"])

    async def put(self, session: AgentSession) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                """INSERT INTO sassy_agent_sessions (id, summary, messages, cost_usd)
                   VALUES ($1, $2, $3::jsonb, $4)
                   ON CONFLICT (id) DO UPDATE SET summary=EXCLUDED.summary,
                   messages=EXCLUDED.messages, cost_usd=EXCLUDED.cost_usd, updated_at=now()""",
                session.id, session.summary, json.dumps(session.messages, ensure_ascii=False),
                session.cost_usd)

    async def spent_since(self, hours: float = 24.0) -> float:
        """Сколько стоили сессии, тронутые за последние часы, — для экрана."""
        async with self._db.connection() as conn:
            value = await conn.fetchval(
                """SELECT coalesce(sum(cost_usd), 0) FROM sassy_agent_sessions
                   WHERE updated_at > now() - make_interval(secs => $1)""", hours * 3600)
        return float(value or 0.0)
