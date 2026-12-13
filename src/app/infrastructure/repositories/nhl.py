"""Хранение сводки НХЛ: прогнозы модели, итоги матчей, снимки линии."""
from __future__ import annotations

import json
from datetime import date, datetime

from ..nhl.api import Odds
from .base import BaseRepository

_ODDS_FIELDS = ("ml_home", "ml_away", "total_line", "over_price", "under_price",
                "reg_home", "reg_draw", "reg_away")


def _odds_row(o: Odds) -> tuple:
    return (o.ml_home, o.ml_away, o.total_line, o.over, o.under,
            o.reg_home, o.reg_draw, o.reg_away)


class PgNhlRepository(BaseRepository):
    async def upsert_game(self, game_id: int, starts_at: datetime, home: str, away: str,
                          p_model_home: float, exp_home: float, exp_away: float) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                """INSERT INTO nhl_games (game_id, starts_at, home, away,
                                          p_model_home, exp_home, exp_away)
                   VALUES ($1,$2,$3,$4,$5,$6,$7)
                   ON CONFLICT (game_id) DO UPDATE SET
                       starts_at=EXCLUDED.starts_at, p_model_home=EXCLUDED.p_model_home,
                       exp_home=EXCLUDED.exp_home, exp_away=EXCLUDED.exp_away,
                       updated_at=now()""",
                game_id, starts_at, home, away, p_model_home, exp_home, exp_away)

    async def starts(self, game_ids: list[int]) -> dict[int, datetime]:
        """Время начала известных матчей."""
        if not game_ids:
            return {}
        async with self._db.connection() as conn:
            rows = await conn.fetch("SELECT game_id, starts_at FROM nhl_games "
                                    "WHERE game_id = ANY($1::bigint[])", game_ids)
        return {r["game_id"]: r["starts_at"] for r in rows}

    async def set_result(self, game_id: int, home_goals: int, away_goals: int,
                         last_period: str | None) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                """UPDATE nhl_games SET home_goals=$2, away_goals=$3, last_period=$4,
                       updated_at=now()
                   WHERE game_id=$1 AND home_goals IS NULL""",
                game_id, home_goals, away_goals, last_period)

    async def add_odds(self, game_id: int, source: str, odds: Odds) -> bool:
        """Записать снимок, если цена изменилась с прошлого. True — записан."""
        values = _odds_row(odds)
        if all(v is None for v in values):
            return False
        async with self._db.connection() as conn:
            last = await conn.fetchrow(
                f"SELECT {', '.join(_ODDS_FIELDS)} FROM nhl_odds WHERE game_id=$1 AND source=$2 "
                "ORDER BY taken_at DESC LIMIT 1", game_id, source)
            if last is not None and tuple(last.values()) == tuple(
                    None if v is None else float(_f32(v)) for v in values):
                return False
            await conn.execute(
                f"INSERT INTO nhl_odds (game_id, source, {', '.join(_ODDS_FIELDS)}) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)", game_id, source, *values)
        return True

    async def latest_odds(self, game_ids: list[int], source: str = "dk") -> dict[int, Odds]:
        """Последний снимок конторы по каждому матчу (до старта — линия закрытия).
        source: dk — DraftKings (партнёр НХЛ), wl — Winline (только П1/X/П2)."""
        if not game_ids:
            return {}
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                f"""SELECT DISTINCT ON (game_id) game_id, {', '.join(_ODDS_FIELDS)}
                    FROM nhl_odds WHERE game_id = ANY($1::bigint[]) AND source = $2
                    ORDER BY game_id, taken_at DESC""", game_ids, source)
        return {r["game_id"]: Odds(r["ml_home"], r["ml_away"], r["total_line"],
                                   r["over_price"], r["under_price"], r["reg_home"],
                                   r["reg_draw"], r["reg_away"]) for r in rows}


    # ---- пики на сверку ---------------------------------------------------- #
    async def add_pick(self, day: date, kind: str, legs: list[dict], price: float,
                       prob: float) -> None:
        """Запомнить пик сводки; тот же пик за те же сутки второй раз не пишется."""
        async with self._db.connection() as conn:
            await conn.execute(
                """INSERT INTO nhl_picks (day, kind, legs, price, prob)
                   VALUES ($1,$2,$3::jsonb,$4,$5) ON CONFLICT DO NOTHING""",
                day, kind, legs, price, prob)    # jsonb кодирует кодек пула

    async def picks(self, *, open_only: bool = False, day: date | None = None) -> list[dict]:
        where, args = [], []
        if open_only:
            where.append("result IS NULL")
        if day is not None:
            args.append(day)
            where.append(f"day = ${len(args)}")
        sql = ("SELECT id, day, kind, legs, price, prob, result FROM nhl_picks"
               + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY day, id")
        async with self._db.connection() as conn:
            rows = await conn.fetch(sql, *args)
        return [dict(r, legs=json.loads(r["legs"]) if isinstance(r["legs"], str) else r["legs"])
                for r in rows]

    async def settle_pick(self, pick_id: int, result: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute("UPDATE nhl_picks SET result=$2, settled_at=now() "
                               "WHERE id=$1 AND result IS NULL", pick_id, result)

    async def game_results(self, game_ids: list[int]) -> dict[int, dict]:
        """Матчи с началом и итогом (итог None — не сыгран или не записан)."""
        if not game_ids:
            return {}
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                "SELECT game_id, starts_at, home_goals, away_goals, last_period "
                "FROM nhl_games WHERE game_id = ANY($1::bigint[])", game_ids)
        return {r["game_id"]: dict(r) for r in rows}

    async def pick_totals(self) -> dict:
        """Счёт за всё время по рассчитанным пикам: ставка 1 на каждый."""
        async with self._db.connection() as conn:
            r = await conn.fetchrow(
                """SELECT min(day) AS since, count(*) AS n,
                          count(*) FILTER (WHERE result = 'win') AS won,
                          coalesce(sum(CASE WHEN result = 'win' THEN price - 1
                                            WHEN result = 'loss' THEN -1 ELSE 0 END), 0) AS profit
                   FROM nhl_picks WHERE result IN ('win', 'loss')""")
        return dict(r)


def _f32(v: float) -> float:
    """real в Postgres — float4: сравниваем снимки с той же точностью."""
    import struct
    return struct.unpack("f", struct.pack("f", v))[0]
