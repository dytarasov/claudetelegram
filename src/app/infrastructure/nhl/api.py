"""Официальный открытый API НХЛ (api-web.nhle.com) — всё, что нужно сводке.

Ключа не нужно, разметку не парсим: расписание, таблица, статистика клубов и
даже линия букмекера-партнёра лиги отдаются JSON-ом. Линию Winline с сервера
не достать (проверено ещё во времена старого хоккейного модуля), а партнёрская
линия НХЛ (для США это DraftKings) — честная предматчевая цена крупной
конторы: победа с овертаймом, тотал, исход основного времени.

Две тонкости:
  • коэффициенты приходят американскими (+150 / -130) — переводим в
    десятичные сразу при разборе;
  • после стартового вбрасывания партнёрская линия становится лайвовой и к
    концу матча уходит в 1.01 / 50.0 — снимать её имеет смысл только до игры,
    это решает сервис по времени начала.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime

import httpx

log = logging.getLogger(__name__)

BASE = "https://api-web.nhle.com/v1"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


class NhlApiError(RuntimeError):
    """API не ответил или ответил не тем."""


@dataclass(slots=True)
class Game:
    id: int
    starts_at: datetime                 # UTC
    home: str                           # аббревиатура клуба
    away: str
    state: str                          # FUT PRE LIVE CRIT FINAL OFF
    home_score: int | None = None
    away_score: int | None = None
    period: int | None = None
    last_period: str | None = None      # REG OT SO
    game_type: int = 2                  # 1 предсезонка, 2 регулярка, 3 плей-офф

    @property
    def live(self) -> bool:
        return self.state in ("LIVE", "CRIT")

    @property
    def final(self) -> bool:
        return self.state in ("FINAL", "OFF")


@dataclass(slots=True)
class Standing:
    abbrev: str
    gp: int
    w: int
    l: int
    otl: int
    gf: int
    ga: int
    streak: str                         # «W3», «L2», «OT1», «» — нет данных
    l10: tuple[int, int, int]           # победы, поражения, поражения в ОТ
    home: tuple[int, int, int]
    road: tuple[int, int, int]
    point_pct: float
    full_name: str = ""

    @property
    def record(self) -> str:
        return f"{self.w}-{self.l}-{self.otl}"


@dataclass(slots=True)
class Odds:
    """Десятичные коэффициенты. None — такого рынка в линии нет."""

    ml_home: float | None = None        # победа с учётом ОТ и буллитов
    ml_away: float | None = None
    total_line: float | None = None
    over: float | None = None
    under: float | None = None
    reg_home: float | None = None       # исход основного времени
    reg_draw: float | None = None
    reg_away: float | None = None


@dataclass(slots=True)
class Skater:
    name: str
    goals: int
    assists: int

    @property
    def points(self) -> int:
        return self.goals + self.assists


@dataclass(slots=True)
class Goalie:
    name: str
    starts: int
    save_pct: float
    gaa: float


@dataclass(slots=True)
class ClubCard:
    leaders: list[Skater] = field(default_factory=list)
    goalies: list[Goalie] = field(default_factory=list)


@dataclass(slots=True)
class TeamStats:
    """Командная статистика сезона: спецбригады, броски, вбрасывания."""

    pp: float                           # реализация большинства, доля
    pk: float                           # меньшинство отбито, доля
    sf: float                           # бросков за игру
    sa: float                           # пропущено бросков за игру
    fo: float                           # выиграно вбрасываний, доля


@dataclass(slots=True)
class Rail:
    """Предматчевое со страницы игры: очные в сезоне, форма, не заявлены."""

    h2h: list[tuple[str, str, int, int, str]] = field(default_factory=list)  # хоз, гост, счёт, OT/SO
    form_home: str = ""                 # «WWLWL…» — последние 10, от старого к свежему
    form_away: str = ""
    scratches_home: list[str] = field(default_factory=list)
    scratches_away: list[str] = field(default_factory=list)


def american_to_decimal(value: float | None) -> float | None:
    if value is None or value == 0:
        return None
    return round(1 + value / 100, 3) if value > 0 else round(1 + 100 / abs(value), 3)


def _name(obj: dict | None) -> str:
    return (obj or {}).get("default", "") if isinstance(obj, dict) else str(obj or "")


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def parse_schedule(data: dict) -> list[Game]:
    games: list[Game] = []
    for day in data.get("gameWeek", []):
        for g in day.get("games", []):
            period = g.get("periodDescriptor") or {}
            outcome = g.get("gameOutcome") or {}
            games.append(Game(
                id=int(g["id"]), starts_at=_ts(g["startTimeUTC"]),
                home=g["homeTeam"]["abbrev"], away=g["awayTeam"]["abbrev"],
                state=g.get("gameState", "FUT"),
                home_score=g["homeTeam"].get("score"), away_score=g["awayTeam"].get("score"),
                period=period.get("number"),
                last_period=outcome.get("lastPeriodType") or period.get("periodType"),
                game_type=int(g.get("gameType", 2)),
            ))
    return games


def parse_standings(data: dict) -> dict[str, Standing]:
    out: dict[str, Standing] = {}
    for t in data.get("standings", []):
        abbrev = _name(t.get("teamAbbrev"))
        code, count = t.get("streakCode") or "", t.get("streakCount") or 0
        out[abbrev] = Standing(
            abbrev=abbrev, gp=t.get("gamesPlayed", 0), w=t.get("wins", 0),
            l=t.get("losses", 0), otl=t.get("otLosses", 0),
            gf=t.get("goalFor", 0), ga=t.get("goalAgainst", 0),
            streak=f"{code}{count}" if code and count else "",
            l10=(t.get("l10Wins", 0), t.get("l10Losses", 0), t.get("l10OtLosses", 0)),
            home=(t.get("homeWins", 0), t.get("homeLosses", 0), t.get("homeOtLosses", 0)),
            road=(t.get("roadWins", 0), t.get("roadLosses", 0), t.get("roadOtLosses", 0)),
            point_pct=float(t.get("pointPctg") or 0.0),
            full_name=_name(t.get("teamName")),
        )
    return out


def parse_club(data: dict, leaders: int = 5) -> ClubCard:
    skaters = [Skater(_name(s.get("lastName")), s.get("goals", 0), s.get("assists", 0))
               for s in data.get("skaters", [])]
    skaters.sort(key=lambda s: (s.points, s.goals), reverse=True)
    goalies = [Goalie(_name(g.get("lastName")), g.get("gamesStarted", g.get("gamesPlayed", 0)),
                      float(g.get("savePercentage") or 0), float(g.get("goalsAgainstAverage") or 0))
               for g in data.get("goalies", [])]
    goalies.sort(key=lambda g: g.starts, reverse=True)
    return ClubCard(leaders=skaters[:leaders], goalies=goalies[:2])


def parse_team_summary(data: dict, standings: dict[str, Standing]) -> dict[str, TeamStats]:
    """team/summary отдаёт полное название клуба без аббревиатуры — сводим по
    названию из таблицы (оно совпадает дословно)."""
    by_name = {st.full_name: abbr for abbr, st in standings.items() if st.full_name}
    out: dict[str, TeamStats] = {}
    for t in data.get("data", []):
        abbr = by_name.get(t.get("teamFullName", ""))
        if not abbr:
            continue
        out[abbr] = TeamStats(
            pp=float(t.get("powerPlayPct") or 0), pk=float(t.get("penaltyKillPct") or 0),
            sf=float(t.get("shotsForPerGame") or 0), sa=float(t.get("shotsAgainstPerGame") or 0),
            fo=float(t.get("faceoffWinPct") or 0))
    return out


def _form(team: dict) -> str:
    results = [r.get("gameResult", "") for r in team.get("pastGameResults", [])]
    # API отдаёт от свежего к старому; в полоске — слева старые, справа свежие.
    return "".join("W" if r == "W" else "O" if r == "OTL" else "L" for r in reversed(results) if r)


def _scratch(team: dict) -> list[str]:
    return [_name(p.get("lastName")) or _name(p.get("name")) for p in team.get("scratches", [])]


def parse_rail(data: dict) -> Rail:
    h2h = []
    for g in data.get("seasonSeries", []):
        if g.get("gameState") not in ("OFF", "FINAL"):
            continue
        h2h.append((g["homeTeam"]["abbrev"], g["awayTeam"]["abbrev"],
                    g["homeTeam"].get("score", 0), g["awayTeam"].get("score", 0),
                    (g.get("gameOutcome") or {}).get("lastPeriodType", "REG")))
    last10 = data.get("last10Record") or {}
    info = data.get("gameInfo") or {}
    return Rail(h2h=h2h, form_home=_form(last10.get("homeTeam", {})),
                form_away=_form(last10.get("awayTeam", {})),
                scratches_home=_scratch(info.get("homeTeam", {})),
                scratches_away=_scratch(info.get("awayTeam", {})))


def _side_odds(items: list[dict], odds: Odds, side: str) -> None:
    for o in items:
        desc, q, val = o.get("description"), o.get("qualifier") or "", o.get("value")
        dec = american_to_decimal(val)
        if desc == "MONEY_LINE_2_WAY":
            setattr(odds, f"ml_{side}", dec)
        elif desc == "MONEY_LINE_3_WAY":
            if q == "Draw":
                odds.reg_draw = dec
            else:
                setattr(odds, f"reg_{side}", dec)
        elif desc == "OVER_UNDER" and len(q) > 1 and q[0] in "OU":
            try:
                odds.total_line = float(q[1:])
            except ValueError:
                continue
            if q[0] == "O":
                odds.over = dec
            else:
                odds.under = dec


def parse_odds(data: dict) -> dict[int, Odds]:
    out: dict[int, Odds] = {}
    for g in data.get("games", []):
        odds = Odds()
        _side_odds(g.get("homeTeam", {}).get("odds", []), odds, "home")
        _side_odds(g.get("awayTeam", {}).get("odds", []), odds, "away")
        out[int(g["gameId"])] = odds
    return out


class NhlApi:
    def __init__(self, timeout: float = 20.0) -> None:
        self._timeout = timeout

    async def _get(self, path: str) -> dict:
        try:
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True,
                                         headers={"User-Agent": UA}) as c:
                r = await c.get(f"{BASE}{path}")
        except httpx.HTTPError as exc:
            raise NhlApiError(f"NHL API {path}: {exc}") from exc
        if r.status_code != 200:
            raise NhlApiError(f"NHL API {path}: HTTP {r.status_code}")
        return r.json()

    async def schedule(self, start: date) -> list[Game]:
        """Матчи недели, начиная с даты start (дата по Восточному времени)."""
        return parse_schedule(await self._get(f"/schedule/{start.isoformat()}"))

    async def standings(self) -> dict[str, Standing]:
        return parse_standings(await self._get("/standings/now"))

    async def club(self, abbrev: str) -> ClubCard:
        return parse_club(await self._get(f"/club-stats/{abbrev}/now"))

    async def clubs(self, abbrevs: list[str], parallel: int = 6) -> dict[str, ClubCard]:
        """Карточки нескольких клубов; упавший клуб — пустая карточка, а не сбой."""
        sem = asyncio.Semaphore(parallel)

        async def one(a: str) -> tuple[str, ClubCard]:
            async with sem:
                try:
                    return a, await self.club(a)
                except NhlApiError as exc:
                    log.warning("nhl: club %s failed: %s", a, exc)
                    return a, ClubCard()

        return dict(await asyncio.gather(*(one(a) for a in abbrevs)))

    async def team_stats(self, standings: dict[str, Standing], season: int) -> dict[str, TeamStats]:
        url = ("https://api.nhle.com/stats/rest/en/team/summary"
               f"?cayenneExp=seasonId={season}%20and%20gameTypeId=2")
        try:
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True,
                                         headers={"User-Agent": UA}) as c:
                r = await c.get(url)
            r.raise_for_status()
        except httpx.HTTPError as exc:
            raise NhlApiError(f"NHL stats team/summary: {exc}") from exc
        return parse_team_summary(r.json(), standings)

    async def rail(self, game_id: int) -> Rail:
        return parse_rail(await self._get(f"/gamecenter/{game_id}/right-rail"))

    async def rails(self, game_ids: list[int], parallel: int = 6) -> dict[int, Rail]:
        sem = asyncio.Semaphore(parallel)

        async def one(gid: int) -> tuple[int, Rail]:
            async with sem:
                try:
                    return gid, await self.rail(gid)
                except NhlApiError as exc:
                    log.warning("nhl: rail %s failed: %s", gid, exc)
                    return gid, Rail()

        return dict(await asyncio.gather(*(one(g) for g in game_ids)))

    async def odds(self, country: str) -> dict[int, Odds]:
        """Линия партнёра лиги в стране country (US — DraftKings)."""
        return parse_odds(await self._get(f"/partner-game/{country}/now"))
