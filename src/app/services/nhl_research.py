"""Утренний ресёрч к матчам НХЛ — поиском в интернете (просьба хозяина 13.11).

Статистика из API не знает того, что решает матч: кто травмирован, кто
вернулся, кто стартует в воротах, кому важнее очки. Раз в утро, перед
сводкой, ходами нашего claude с поиском (группами по 4 матча, параллельно)
собираем по каждому матчу:
  k — главное одной строкой (на плитку виджета, ≤70 символов);
  t — 2–3 предложения по делу (в подробности по тапу).

Ход запертый так же, как у Сасси (OneShotClaude): из инструментов только
WebSearch, без MCP, без настроек, вне репозитория. Не получилось или не
уложился — сводка уходит со статистическим разбором, без новостей.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from ..infrastructure.claude.oneshot import BrainError, OneShotClaude

log = logging.getLogger(__name__)

HEADLINE = 70
TEXT = 320
EASTERN = ZoneInfo("America/New_York")

SYSTEM = """Ты хоккейный аналитик. Тебе дают список матчей НХЛ на ближайшие сутки.
По каждому матчу найди поиском свежие новости (за последние 2–3 дня):
травмы и кто пропускает, кто вернулся в состав, кто стартует в воротах
(подтверждён или ожидается), серии, мотивация и контекст (дерби, место в
таблице, второй матч подряд, долгий выезд).

Ищи по каждому матчу отдельно, минимум 2–3 запроса на матч: превью матча
(«<гости> vs <хозяева> preview», «projected lineup», «starting goalie»), травмы
каждой команды («<команда> injury update»). Лучшие источники: NHL.com
(preview, injury report), DailyFaceoff (starting goalies, line combinations),
клубные репортёры, ESPN, The Athletic.

Ответь ТОЛЬКО JSON-объектом, без пояснений и markdown:
{"<id>": {"k": "главное одной строкой", "t": "2–3 коротких предложения"}, ...}

Правила:
- по-русски, названия клубов по-русски (Вегас, Рейнджерс), фамилии игроков — кириллицей;
- k — до 70 символов, самое важное для исхода (например «У Нэшвилла нет Форсберга, в воротах Сарос»);
- t — до 300 символов, только факты из новостей, без воды и общих слов о форме;
- ставок и коэффициентов не упоминай, «на кого ставить» не пиши;
- не выдумывай: чего не нашёл — того не пиши; совсем пусто по матчу — пропусти его;
- не пиши, что «не удалось подтвердить» — просто не упоминай."""


def prompt(games: list[tuple[int, str, str, datetime]]) -> str:
    lines = [f"{gid}: {away} at {home}, {at.astimezone(EASTERN):%Y-%m-%d %H:%M} ET"
             for gid, home, away, at in games]
    return "Матчи (id: гости at хозяева, время начала):\n" + "\n".join(lines)


def parse(raw: str, ids: set[int]) -> dict[int, tuple[str, str]]:
    """{id: (главное, текст)} из ответа модели; мусор и чужие id — мимо."""
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(raw[start:end + 1])
    except ValueError:
        return {}
    out: dict[int, tuple[str, str]] = {}
    for key, item in (data.items() if isinstance(data, dict) else []):
        if not (str(key).isdigit() and int(key) in ids and isinstance(item, dict)):
            continue
        k = " ".join(str(item.get("k") or "").split())[:HEADLINE]
        t = " ".join(str(item.get("t") or "").split())[:TEXT]
        if k or t:
            out[int(key)] = (k, t)
    return out


class NhlResearch:
    """Матчи делим на группы по GROUP и ищем параллельно (у OneShotClaude
    своя очередь): на матч уходит ~30 с поиска, большой день одним ходом не
    уложился бы во время."""

    GROUP = 4

    def __init__(self, brain: OneShotClaude) -> None:
        self._brain = brain

    async def _one(self, games: list[tuple[int, str, str, datetime]]) -> dict[int, tuple[str, str]]:
        try:
            raw, _ = await self._brain.ask(None, SYSTEM, prompt(games))
        except BrainError as exc:
            log.warning("nhl.research: group of %d failed: %s", len(games), exc)
            return {}
        return parse(raw, {g[0] for g in games})

    async def run(self, games: list[tuple[int, str, str, datetime]]) -> dict[int, tuple[str, str]]:
        """games — [(id, хозяева, гости, начало)], названия клубов полные английские."""
        if not games:
            return {}
        groups = [games[i:i + self.GROUP] for i in range(0, len(games), self.GROUP)]
        got: dict[int, tuple[str, str]] = {}
        for part in await asyncio.gather(*(self._one(g) for g in groups)):
            got.update(part)
        log.info("nhl.research: %d of %d games", len(got), len(games))
        return got
