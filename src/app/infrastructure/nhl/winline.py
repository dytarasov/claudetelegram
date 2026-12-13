"""Линия Winline на матчи НХЛ — через агрегатор «Рейтинг Букмекеров».

Сам Winline с сервера не достать (Angular + вебсокет за антиботом), а
bookmaker-ratings.ru кладёт его линию прямо в HTML страницы матча: исход
основного времени П1 / X / П2 с логотипом Winline под каждым коэффициентом.
Тоталов и форы Winline там нет — их по-прежнему даёт DraftKings.

Адрес страницы собирается из полных английских названий клубов и даты начала
по Москве: /match/hockey/nhl/<хозяева>-<гости>-ДД-ММ-ГГГГ/. Берём цифры,
только если под всеми тремя стоит логотип Winline: агрегатор умеет показывать
и «лучший кэф» других контор — такие нам не нужны.

Вёрстка чужая и может поменяться — тогда fetch() вернёт пусто, и сводка тихо
останется на DraftKings.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from .api import UA

log = logging.getLogger(__name__)

BASE = "https://bookmaker-ratings.ru/match/hockey/nhl"
MSK = ZoneInfo("Europe/Moscow")

SLUGS: dict[str, str] = {
    "ANA": "anaheim-ducks", "BOS": "boston-bruins", "BUF": "buffalo-sabres",
    "CGY": "calgary-flames", "CAR": "carolina-hurricanes", "CHI": "chicago-blackhawks",
    "COL": "colorado-avalanche", "CBJ": "columbus-blue-jackets", "DAL": "dallas-stars",
    "DET": "detroit-red-wings", "EDM": "edmonton-oilers", "FLA": "florida-panthers",
    "LAK": "los-angeles-kings", "MIN": "minnesota-wild", "MTL": "montreal-canadiens",
    "NSH": "nashville-predators", "NJD": "new-jersey-devils", "NYI": "new-york-islanders",
    "NYR": "new-york-rangers", "OTT": "ottawa-senators", "PHI": "philadelphia-flyers",
    "PIT": "pittsburgh-penguins", "SJS": "san-jose-sharks", "SEA": "seattle-kraken",
    "STL": "st-louis-blues", "TBL": "tampa-bay-lightning", "TOR": "toronto-maple-leafs",
    "UTA": "utah", "VAN": "vancouver-canucks", "VGK": "vegas-golden-knights",
    "WSH": "washington-capitals", "WPG": "winnipeg-jets",
}

# Плашка исхода: «1» / «X» / «2», коэффициент, а следом — логотип конторы.
_ODD = re.compile(
    r'<div class="text-blue-500">([12X])</div><div class="ml-2\.5 mr-2 m-lg:mx-3">(\d+\.\d+)</div>'
    r'.{0,400}?yandexcloud\.net/([A-Za-z]+)_Small', re.S)


def url(home: str, away: str, starts_at: datetime) -> str | None:
    h, a = SLUGS.get(home), SLUGS.get(away)
    if not (h and a):
        return None
    return f"{BASE}/{h}-{a}-{starts_at.astimezone(MSK):%d-%m-%Y}/"


def parse(html: str) -> tuple[float, float, float] | None:
    """(П1, X, П2) основного времени, если все три — Winline."""
    found: dict[str, float] = {}
    for mark, odd, book in _ODD.findall(html):
        if book.lower() != "winline" or mark in found:
            continue
        found[mark] = float(odd)
    if set(found) != {"1", "X", "2"} or not all(1.0 < v < 60 for v in found.values()):
        return None
    return found["1"], found["X"], found["2"]


class WinlineLine:
    def __init__(self, timeout: float = 20.0, parallel: int = 3) -> None:
        self._timeout = timeout
        self._gate = asyncio.Semaphore(parallel)

    async def one(self, client: httpx.AsyncClient, home: str, away: str,
                  starts_at: datetime) -> tuple[float, float, float] | None:
        link = url(home, away, starts_at)
        if link is None:
            return None
        async with self._gate:
            try:
                r = await client.get(link)
            except httpx.HTTPError as exc:
                log.info("winline: %s: %s", link, exc)
                return None
        return parse(r.text) if r.status_code == 200 else None

    async def fetch(self, games: list[tuple[int, str, str, datetime]]
                    ) -> dict[int, tuple[float, float, float]]:
        """{game_id: (П1, X, П2)} — только найденные матчи."""
        if not games:
            return {}
        async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True,
                                     headers={"User-Agent": UA}) as client:
            got = await asyncio.gather(*(self.one(client, h, a, at) for _, h, a, at in games))
        return {gid: odds for (gid, *_), odds in zip(games, got) if odds}
