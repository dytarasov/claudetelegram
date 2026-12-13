"""Утренняя сводка НХЛ виджетом — по просьбе хозяина 13.11.2026.

Каждое утро в nhl_digest_hour по Пхукету в личку приходит виджет с матчами
ближайших суток: кто играет и во сколько по его часам, баланс, серии, форма,
лидеры и вратари, оценка модели и короткий разбор (раскрывается по тапу).
Ставок бот не делает и не советует размер — это просто сводка и сбор цифр.

Дальше виджет живой: цикл раз в nhl_tick_s
  • снимает линию партнёра НХЛ по матчам, которые ещё не начались, и пишет
    снимок в базу, если цена изменилась (последний до старта — закрытие);
  • правит виджету живые данные: линию, счёт, «live» — без новых сообщений;
  • записывает итоги сыгранных матчей рядом с прогнозом модели — чтобы потом
    сравнить модель с рынком на фактах.

Новая сводка заменяет вчерашнюю: прежние виджеты удаляются.
Выключатель — kv nhl:enabled (по умолчанию вкл); другой час сводки — kv nhl:hour.

Кого брать. Хозяин ставит в Winline, поэтому пик считается по его линии:
П1 / X / П2 основного времени с агрегатора (infrastructure/nhl/winline.py).
Итоговая вероятность — смесь модели и рынка Winline без маржи; если ожидание
по коэффициенту Winline ≥ 3% — «Я бы взял», иначе «пропуск». Нет линии
Winline — пик по DraftKings (победа с ОТ). Доказанного перевеса у модели нет.

Ресёрч. Утром, перед сводкой, один ход claude с поиском (nhl_research.py)
собирает по матчам травмы, вратарей и контекст: строка на плитке и 2–3
предложения в подробностях. Не вышло — сводка уходит без него.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InputRichMessage

from ..domain.ports import KeyValueRepository
from ..infrastructure.nhl.api import (ClubCard, Game, NhlApi, NhlApiError, Odds, Rail,
                                      Standing, TeamStats)
from ..infrastructure.nhl.winline import SLUGS, WinlineLine
from ..infrastructure.repositories.nhl import PgNhlRepository
from ..infrastructure.telegram import nhl_widget
from ..infrastructure.telegram.widgets import EditMessageWidgetData, SendWidget
from ..settings import Settings
from . import nhl_model as model
from .nhl_research import NhlResearch

log = logging.getLogger(__name__)

KV_ENABLED = "nhl:enabled"
KV_SENT = "nhl:sent_day"          # дата (по Пхукету) последней утренней сводки
KV_WIDGETS = "nhl:widgets"        # [{"m": message_id, "g": [game_id, ...], "d": chat_data}]
KV_REPORT = "nhl:report"          # id старых rich-разборов (до v3) — только подчистить
KV_DETAILS = "nhl:details"        # {game_id: json подробностей} — ответы виджету на тап
KV_HOUR = "nhl:hour"              # час утренней сводки по Пхукету, если хозяин попросил другой
ODDS_SOURCE = "dk"
WINLINE_SOURCE = "wl"
B2B_WINDOW = (timedelta(hours=12), timedelta(hours=36))


@dataclass(slots=True)
class Card:
    game: Game
    data: dict                    # статичная часть карточки для виджета-табло
    details: str                  # подробности матча — ответ виджету на тап (≤1024 байт)
    news: str = ""                # ресёрч к матчу — ответ на запрос «<id>w» (≤1024 байт)


class NhlDigest:
    def __init__(self, bot: Bot, api: NhlApi, repo: PgNhlRepository,
                 kv: KeyValueRepository, settings: Settings,
                 winline: WinlineLine | None = None, research: NhlResearch | None = None) -> None:
        self._bot = bot
        self._winline = winline
        self._research = research
        self._api = api
        self._repo = repo
        self._kv = kv
        self._s = settings
        self._tz = ZoneInfo(settings.nhl_timezone)

    # ---- служебное ------------------------------------------------------- #
    @property
    def tz(self) -> ZoneInfo:
        return self._tz

    def _owner(self) -> int | None:
        ids = self._s.allowed_user_ids
        return next(iter(ids)) if len(ids) == 1 else None

    async def enabled(self) -> bool:
        return (await self._kv.get(KV_ENABLED)) != "0"

    async def _widgets(self) -> list[dict]:
        try:
            data = json.loads(await self._kv.get(KV_WIDGETS) or "[]")
            return data if isinstance(data, list) else []
        except ValueError:
            return []

    async def hour(self) -> int:
        raw = await self._kv.get(KV_HOUR)
        return int(raw) if raw and raw.isdigit() and 0 <= int(raw) <= 23 else self._s.nhl_digest_hour

    def window(self, now: datetime, hour: int | None = None) -> tuple[datetime, datetime]:
        """Сутки сводки: с часа сводки сегодня до того же часа завтра (Пхукет)."""
        local = now.astimezone(self._tz)
        hour = self._s.nhl_digest_hour if hour is None else hour
        start = datetime.combine(local.date(), time(hour), self._tz)
        if local < start:
            start -= timedelta(days=1)
        return start, start + timedelta(days=1)

    async def _games_around(self, start: datetime) -> list[Game]:
        """Матчи недели с запасом в день назад — он нужен для «второго дня подряд»."""
        eastern = (start.astimezone(timezone.utc) - timedelta(days=1)).date()
        return await self._api.schedule(eastern)

    # ---- сборка ---------------------------------------------------------- #
    @staticmethod
    def _played_before(games: list[Game], abbr: str, at: datetime) -> bool:
        lo, hi = B2B_WINDOW
        return any(g.starts_at < at - lo and g.starts_at > at - hi and abbr in (g.home, g.away)
                   for g in games)

    def _card(self, g: Game, standings: dict[str, Standing], stats: dict[str, TeamStats],
              ranks: dict[str, tuple[int, int]], clubs: dict[str, ClubCard], rail: Rail,
              r: model.Ratings, games: list[Game]) -> tuple[dict, str, float, float, float]:
        b2b = {t: self._played_before(games, t, g.starts_at) for t in (g.home, g.away)}
        lh, la = model.expected_goals(r, g.home, g.away, b2b[g.home], b2b[g.away])
        p = model.home_win_prob(lh, la)
        reg = model.outcome_probs(lh, la)

        def side_model(abbr: str) -> model.Side:
            st, ts, c = standings.get(abbr), stats.get(abbr), clubs.get(abbr, ClubCard())
            gk = c.goalies[0] if c.goalies else None
            gp = max(st.gp, 1) if st else 1
            return model.Side(
                name=nhl_widget.team(abbr)[0], streak=st.streak if st else "",
                l10_wins=st.l10[0] if st else 5, b2b=b2b[abbr],
                gf_pg=st.gf / gp if st else 0.0, ga_pg=st.ga / gp if st else 0.0,
                sf=ts.sf if ts else 0.0, sa=ts.sa if ts else 0.0,
                pp=ts.pp if ts else 0.0, pp_rank=ranks.get(abbr, (0, 0))[0],
                pk=ts.pk if ts else 0.0, pk_rank=ranks.get(abbr, (0, 0))[1],
                goalie=gk.name if gk else "", save_pct=gk.save_pct if gk else 0.0)

        h2h = _h2h_text(rail, g.home)
        text = model.analysis(side_model(g.home), side_model(g.away), p, lh + la,
                              league=r.league, league_pp=r.league_pp, league_pk=r.league_pk)

        def nums(abbr: str) -> list[int]:
            st, ts = standings.get(abbr), stats.get(abbr)
            gp = max(st.gp, 1) if st else 1
            return [round(10 * st.gf / gp) if st else 0, round(10 * st.ga / gp) if st else 0,
                    round(10 * ts.sf) if ts else 0, round(10 * ts.sa) if ts else 0,
                    round(100 * ts.pp) if ts else 0, round(100 * ts.pk) if ts else 0,
                    round(100 * ts.fo) if ts else 0]

        def text_of(abbr: str, venue: str) -> dict:
            st, c = standings.get(abbr), clubs.get(abbr, ClubCard())
            split = (st.home if venue == "home" else st.road) if st else None
            gk = c.goalies[0] if c.goalies else None
            return {
                "record": st.record if st else "-", "streak": st.streak if st else "",
                "l10": nhl_widget.rec(st.l10) if st else "-",
                "split": nhl_widget.rec(split) if split else "-",
                "goalie": (f"{gk.name} " + f"{gk.save_pct:.3f}".replace("0.", ".", 1)
                           + f" · {gk.gaa:.2f}") if gk else "-",
                "leaders": ", ".join(f"{sk.name} {sk.goals}+{sk.assists}" for sk in c.leaders[:3]) or "-",
            }

        nh_, na_ = nums(g.home), nums(g.away)
        th, ta = text_of(g.home, "home"), text_of(g.away, "road")
        scratches = "; ".join(x for x in (
            f"{nhl_widget.team(g.home)[0]}: {', '.join(rail.scratches_home[:4])}" if rail.scratches_home else "",
            f"{nhl_widget.team(g.away)[0]}: {', '.join(rail.scratches_away[:4])}" if rail.scratches_away else "",
        ) if x)
        details = nhl_widget.details(
            n=[v for pair in zip(nh_, na_) for v in pair],
            form=(rail.form_home, rail.form_away), streak=(th["streak"], ta["streak"]),
            record=(th["record"], ta["record"]), l10=(th["l10"], ta["l10"]),
            split=(th["split"], ta["split"]), goalie=(th["goalie"], ta["goalie"]),
            leaders=(th["leaders"], ta["leaders"]), scratches=scratches, h2h=h2h,
            analysis=text, expected=(lh, la))

        (nh, colh), (na, cola) = nhl_widget.team(g.home), nhl_widget.team(g.away)
        data = {
            "id": g.id, "t": g.starts_at.astimezone(self._tz).strftime("%H:%M"),
            "h": [g.home, nh, colh], "a": [g.away, na, cola],
            "x": round(lh + la, 1),
            # исходы основного времени, %; победа с ОТ = П1 + 0.52·X — считает JS
            "r": [round(v * 100) for v in reg],
        }
        return data, details, p, lh, la

    async def build(self, start: datetime, end: datetime, research: bool = True) -> list[Card]:
        games = await self._games_around(start)
        slate = sorted((g for g in games if start <= g.starts_at < end and g.game_type in (2, 3)),
                       key=lambda g: g.starts_at)
        if not slate:
            return []
        standings = await self._api.standings()
        try:
            stats = await self._api.team_stats(standings, _season(slate[0].starts_at))
        except NhlApiError as exc:
            log.warning("nhl: team stats unavailable: %s", exc)
            stats = {}
        r = model.ratings({a: model.TeamRates(s.gp, s.gf, s.ga,
                                              stats[a].sf if a in stats else 0.0,
                                              stats[a].sa if a in stats else 0.0,
                                              stats[a].pp if a in stats else 0.0,
                                              stats[a].pk if a in stats else 0.0)
                           for a, s in standings.items()})
        ranks = _ranks(stats)
        clubs = await self._api.clubs(sorted({t for g in slate for t in (g.home, g.away)}))
        rails = await self._api.rails([g.id for g in slate])
        news = await self._news(slate) if research else {}
        cards: list[Card] = []
        for g in slate:
            data, det, p, lh, la = self._card(g, standings, stats, ranks, clubs,
                                              rails.get(g.id, Rail()), r, games)
            k, t = news.get(g.id, ("", ""))
            await self._repo.upsert_game(g.id, g.starts_at, g.home, g.away, p, lh, la)
            cards.append(Card(g, data, det, nhl_widget.news(k, t) if k or t else ""))
        return cards

    async def _news(self, slate: list[Game]) -> dict[int, tuple[str, str]]:
        """Ресёрч к ещё не начавшимся матчам: {id: (главное, текст)}."""
        if self._research is None:
            return {}
        todo = [(g.id, _full(g.home), _full(g.away), g.starts_at)
                for g in slate if g.state in ("FUT", "PRE")]
        try:
            return await self._research.run(todo)
        except Exception:  # noqa: BLE001 — без новостей сводка всё равно уходит
            log.exception("nhl: research failed")
            return {}

    # ---- отправка -------------------------------------------------------- #
    async def send(self, now: datetime | None = None, *, start: datetime | None = None,
                   end: datetime | None = None, keep: bool = False) -> int:
        """Собрать и прислать сводку; прежние виджеты удалить. Число виджетов.
        keep — прислать вдобавок (сводка на другой день по просьбе), прежние
        виджеты остаются живыми и дальше обновляются вместе с новыми."""
        chat_id = self._owner()
        if chat_id is None:
            return 0
        now = now or datetime.now(timezone.utc)
        if start is None or end is None:
            start, end = self.window(now, await self.hour())
        cards = await self.build(start, end)
        old = await self._widgets()
        if not cards:
            return 0
        await self.snapshot_odds(cards, now)
        ids = [c.game.id for c in cards]
        odds = await self._repo.latest_odds(ids)
        wl = await self._repo.latest_odds(ids, WINLINE_SOURCE)
        await self._store_picks(start.astimezone(self._tz).date(), cards, wl)
        title = nhl_widget.day_title(cards[0].game.starts_at.astimezone(self._tz))
        packed = nhl_widget.pack(title, [c.data for c in cards], self._s.nhl_market_weight)
        sent: list[dict] = []
        for n, (html, idx) in enumerate(packed):
            chunk = [cards[i] for i in idx]
            live = nhl_widget.live_data(
                [nhl_widget.live_row(c.game.state, c.game.home_score, c.game.away_score,
                                     odds.get(c.game.id), wl.get(c.game.id)) for c in chunk], now)
            try:
                msg = await self._bot(SendWidget(chat_id=chat_id, html=html, chat_data=live,
                                                 allow_queries=True, disable_notification=n > 0))
            except TelegramBadRequest as exc:
                if n or "WIDGET_NOT_ALLOWED" not in str(exc):
                    raise
                await self._send_rich(chat_id, title, cards, odds, wl)
                return 0
            sent.append({"m": msg.message_id, "g": [c.game.id for c in chunk], "d": live})
        express = await self._express(chat_id, title, cards, odds, wl, now)
        if express:
            sent.append(express)
        if not keep:
            # Виджеты на дни позже этой сводки (присланные заранее, --day)
            # остаются: их заменит утренняя сводка их собственного дня.
            later = await self._repo.starts([gid for w in old for gid in w["g"]])
            ahead = [w for w in old if w["g"] and all(
                gid in later and later[gid] >= end for gid in w["g"])]
            old = [w for w in old if w not in ahead]
        else:
            ahead, old = old, []
        try:
            prev = json.loads(await self._kv.get(KV_DETAILS) or "{}")
        except ValueError:
            prev = {}
        keep_ids = {str(gid) for w in ahead for gid in w["g"]}
        prev = {k: v for k, v in prev.items() if k.rstrip("w") in keep_ids}
        sent = ahead + sent
        await self._kv.set(KV_WIDGETS, json.dumps(sent))
        store = dict(prev)
        store.update({str(c.game.id): c.details for c in cards})
        store.update({f"{c.game.id}w": c.news for c in cards if c.news})
        await self._kv.set(KV_DETAILS, json.dumps(store))
        old_reports = json.loads(await self._kv.get(KV_REPORT) or "[]")
        await self._kv.set(KV_REPORT, "[]")
        for mid in [w["m"] for w in old] + old_reports:
            with contextlib.suppress(Exception):
                await self._bot.delete_message(chat_id, mid)
        return len(sent)

    async def _send_rich(self, chat_id: int, title: str, cards: list[Card],
                         odds: dict, wl: dict) -> None:
        """Сводка текстом, если Telegram не принимает новые виджеты
        (INPUT_MEDIA_WIDGET_NOT_ALLOWED — так было утром 14.11, хотя правку уже
        присланных он пропускал)."""
        md = nhl_widget.rich_digest(
            title, [{"data": c.data, "news": c.news, "wl": wl.get(c.game.id),
                     "dk": odds.get(c.game.id), "state": c.game.state} for c in cards],
            self._s.nhl_market_weight)
        await self._bot.send_rich_message(chat_id, InputRichMessage(markdown=md))
        log.warning("nhl: widgets not allowed, digest sent as rich message")

    async def _express(self, chat_id: int, title: str, cards: list[Card],
                       odds: dict, wl: dict, now: datetime) -> dict | None:
        """Финальный виджет дня — экспресс и лучшие одиночные (см. render_express).
        Живые строки те же, что у карточек, — refresh() правит его вместе с ними."""
        if len(cards) < 2:
            return None
        live = nhl_widget.live_data(
            [nhl_widget.live_row(c.game.state, c.game.home_score, c.game.away_score,
                                 odds.get(c.game.id), wl.get(c.game.id)) for c in cards], now)
        html = nhl_widget.render_express(title, [c.data for c in cards], self._s.nhl_market_weight)
        msg = await self._bot(SendWidget(chat_id=chat_id, html=html, chat_data=live,
                                         disable_notification=True))
        return {"m": msg.message_id, "g": [c.game.id for c in cards], "d": live}

    async def send_express(self, start: datetime, end: datetime,
                           now: datetime | None = None) -> bool:
        """Только экспресс на сутки сводки — вдобавок к уже присланным карточкам
        (без ресёрча: экспрессу нужны исходы модели и линия)."""
        chat_id = self._owner()
        if chat_id is None:
            return False
        now = now or datetime.now(timezone.utc)
        cards = await self.build(start, end, research=False)
        if len(cards) < 2:
            return False
        await self.snapshot_odds(cards, now)
        ids = [c.game.id for c in cards]
        odds = await self._repo.latest_odds(ids)
        wl = await self._repo.latest_odds(ids, WINLINE_SOURCE)
        title = nhl_widget.day_title(cards[0].game.starts_at.astimezone(self._tz))
        entry = await self._express(chat_id, title, cards, odds, wl, now)
        if entry is None:
            return False
        await self._kv.set(KV_WIDGETS, json.dumps(await self._widgets() + [entry]))
        return True

    async def answer_query(self, data: str, user_id: int) -> str | None:
        """Ответ виджету: «<id>» — подробности матча (на тап), «<id>w» — ресёрч
        (виджет спрашивает при открытии). Нет ресёрча — пустой объект."""
        try:
            store = json.loads(await self._kv.get(KV_DETAILS) or "{}")
        except ValueError:
            return None
        key = data.strip()
        return store.get(key) or ("{}" if key.endswith("w") else None)

    # ---- пики на сверку ------------------------------------------------- #
    async def _store_picks(self, day, cards: list[Card], wl: dict) -> None:
        """Записать то, что сводка советует: одиночные «Я бы взял» и экспрессы.
        После игр settle() их рассчитает и пришлёт итоги (просьба 02.12)."""
        rows = [{"data": c.data, "wl": wl.get(c.game.id), "state": c.game.state} for c in cards]
        best, express = nhl_widget.picks(rows, self._s.nhl_market_weight)
        try:
            for b in best.values():
                if b["ev"] >= nhl_widget.EV_TAKE:
                    await self._repo.add_pick(day, "single", [_leg(b)], b["o"], b["p"])
            for e in express:
                await self._repo.add_pick(day, e["name"], [_leg(x) for x in e["legs"]], e["o"], e["p"])
        except Exception:  # noqa: BLE001 — без записи пиков сводка всё равно уходит
            log.exception("nhl: storing picks failed")

    async def settle(self, now: datetime) -> None:
        """Рассчитать пики по сыгранным матчам и прислать итоги суток, когда
        рассчитано всё. Итоги матчей берутся из nhl_games, а чего там нет —
        из расписания API (виджеты сейчас не живут, refresh их не пишет)."""
        open_ = await self._repo.picks(open_only=True)
        if not open_:
            return
        ids = sorted({leg["g"] for p in open_ for leg in p["legs"]})
        res = await self._repo.game_results(ids)
        missing = [gid for gid in ids if res.get(gid, {}).get("home_goals") is None
                   and (gid not in res or res[gid]["starts_at"] < now - timedelta(hours=2))]
        if missing:
            first = min((res[g]["starts_at"] for g in missing if g in res), default=now)
            try:
                games = await self._api.schedule((first.astimezone(timezone.utc) - timedelta(days=1)).date())
            except NhlApiError as exc:
                log.info("nhl: settle: schedule unavailable: %s", exc)
                games = []
            for g in games:
                if g.id in missing and g.final and g.home_score is not None and g.away_score is not None:
                    await self._repo.set_result(g.id, g.home_score, g.away_score, g.last_period)
            res = await self._repo.game_results(ids)
        days = set()
        for p in open_:
            outcome = _settle(p["legs"], res, now)
            if outcome:
                await self._repo.settle_pick(p["id"], outcome)
                days.add(p["day"])
        for day in sorted(days):
            await self._report(day, res)

    async def _report(self, day, res: dict) -> None:
        """Итоги суток — одним сообщением, когда рассчитан последний пик дня."""
        picks = await self._repo.picks(day=day)
        if not picks or any(p["result"] is None for p in picks):
            return
        chat_id = self._owner()
        if chat_id is None:
            return
        for p in picks:
            for leg in p["legs"]:
                r = res.get(leg["g"]) or {}
                leg["hit"] = _hit(leg["s"], r) if r.get("home_goals") is not None else None
                leg["score"] = _score(r)
        title = nhl_widget.day_title(datetime.combine(day, time(12), self._tz))
        md = nhl_widget.picks_report(title, picks, await self._repo.pick_totals())
        await self._bot.send_rich_message(chat_id, InputRichMessage(markdown=md))
        log.info("nhl: picks report %s sent (%d picks)", day, len(picks))

    # ---- живая часть ----------------------------------------------------- #
    async def snapshot_odds(self, cards_or_games, now: datetime) -> int:
        """Снимок линии по ещё не начавшимся матчам. Число записанных снимков."""
        games = [c.game if isinstance(c, Card) else c for c in cards_or_games]
        upcoming = [g for g in games if g.starts_at > now and g.state in ("FUT", "PRE")]
        if not upcoming:
            return 0
        written = 0
        try:
            line = await self._api.odds(self._s.nhl_odds_country)
        except NhlApiError as exc:
            log.info("nhl: odds unavailable: %s", exc)
            line = {}
        for g in upcoming:
            o = line.get(g.id)
            if o is not None and _sane(o) and await self._repo.add_odds(g.id, ODDS_SOURCE, o):
                written += 1
        if self._winline is not None:
            try:
                wl = await self._winline.fetch([(g.id, g.home, g.away, g.starts_at) for g in upcoming])
            except Exception:  # noqa: BLE001 — чужая вёрстка: нет Winline — остаётся DK
                log.exception("nhl: winline fetch failed")
                wl = {}
            if upcoming and not wl:
                log.info("nhl: winline: no lines for %d upcoming games", len(upcoming))
            for gid, (h, d, a) in wl.items():
                if await self._repo.add_odds(gid, WINLINE_SOURCE,
                                             Odds(reg_home=h, reg_draw=d, reg_away=a)):
                    written += 1
        return written

    async def refresh(self, now: datetime) -> None:
        """Линия, счёт и итоги для матчей в живых виджетах."""
        widgets = await self._widgets()
        if not widgets:
            return
        ids = {gid for w in widgets for gid in w["g"]}
        start, _ = self.window(now)
        games = {g.id: g for g in await self._games_around(start - timedelta(days=1)) if g.id in ids}
        if not games:
            return
        await self.snapshot_odds(list(games.values()), now)
        for g in games.values():
            if g.final and g.home_score is not None and g.away_score is not None:
                await self._repo.set_result(g.id, g.home_score, g.away_score, g.last_period)
        odds = await self._repo.latest_odds(list(games))
        wl = await self._repo.latest_odds(list(games), WINLINE_SOURCE)
        chat_id = self._owner()
        changed = False
        for w in widgets:
            rows = []
            for gid in w["g"]:
                g = games.get(gid)
                rows.append(nhl_widget.live_row(g.state, g.home_score, g.away_score,
                                                odds.get(gid), wl.get(gid))
                            if g else [0] * nhl_widget.ROW)
            live = nhl_widget.live_data(rows, now)
            if json.loads(live)["g"] == json.loads(w.get("d") or '{"g":null}')["g"]:
                continue
            try:
                await self._bot(EditMessageWidgetData(chat_id=chat_id, message_id=w["m"],
                                                      chat_data=live))
                w["d"] = live
                changed = True
            except TelegramBadRequest as exc:
                if "not modified" not in str(exc):
                    log.info("nhl: widget %s edit failed: %s", w["m"], exc)
        if changed:
            await self._kv.set(KV_WIDGETS, json.dumps(widgets))

    async def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        if not await self.enabled() or self._owner() is None:
            return
        start, _ = self.window(now, await self.hour())
        day = start.date().isoformat()
        if await self._kv.get(KV_SENT) != day:
            await self._kv.set(KV_SENT, day)      # день без матчей — тоже «отработан»
            n = await self.send(now)
            log.info("nhl: morning digest %s: %d widget(s)", day, n)
        else:
            await self.refresh(now)
        try:
            await self.settle(now)
        except Exception:  # noqa: BLE001 — сверка пиков не мешает сводке
            log.exception("nhl: settle failed")

    async def run_loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — фоновая работа не роняет бота
                log.exception("nhl: tick failed")
            await asyncio.sleep(self._s.nhl_tick_s)


def _sane(o: Odds) -> bool:
    """Предматчевая линия, а не застывший лайв: обе цены на победу в разумном
    коридоре. 1.01 / 50.0 бывает только у уже идущего матча."""
    return bool(o.ml_home and o.ml_away and 1.05 < o.ml_home < 12 and 1.05 < o.ml_away < 12)


def _full(abbr: str) -> str:
    """«Vegas Golden Knights» — полное название для поиска новостей."""
    return SLUGS.get(abbr, abbr).replace("-", " ").title()


def _season(moment: datetime) -> int:
    """Сезон НХЛ (20262027) по дате: с сентября — новый."""
    y = moment.year
    return y * 10000 + y + 1 if moment.month >= 9 else (y - 1) * 10000 + y


def _ranks(stats: dict[str, TeamStats]) -> dict[str, tuple[int, int]]:
    """Место в лиге по большинству и меньшинству (1 — лучшее)."""
    pp = sorted(stats, key=lambda a: stats[a].pp, reverse=True)
    pk = sorted(stats, key=lambda a: stats[a].pk, reverse=True)
    return {a: (pp.index(a) + 1, pk.index(a) + 1) for a in stats}


def _h2h_text(rail: Rail, home: str) -> str:
    """«Вегас 1-0: 5:2» — очные в сезоне глазами хозяев сегодняшнего матча."""
    if not rail.h2h:
        return ""
    wins = sum(1 for h, a, hs, as_, _ in rail.h2h if (hs > as_) == (h == home))
    scores = []
    for h, a, hs, as_, lp in rail.h2h:
        ours, theirs = (hs, as_) if h == home else (as_, hs)
        scores.append(f"{ours}:{theirs}" + ("" if lp == "REG" else f" {lp}"))
    name = nhl_widget.team(home)[0]
    return f"{name} {wins}-{len(rail.h2h) - wins} ({', '.join(scores)})"


def _leg(x: dict) -> dict:
    """Нога пика для базы: матч, исход, подпись, кэф."""
    return {"g": x["g"], "s": x["s"], "l": x["l"], "o": round(x["o"], 2)}


def _hit(sel: str, r: dict) -> bool:
    """Сыграл ли исход основного времени: ОТ и буллиты — это ничья."""
    if r.get("last_period") in ("OT", "SO"):
        return sel == "draw"
    hg, ag = r["home_goals"], r["away_goals"]
    return sel == ("home" if hg > ag else "away" if ag > hg else "draw")


def _settle(legs: list[dict], res: dict, now: datetime) -> str | None:
    """win/loss по ногам; void — матч так и не сыгран за трое суток (перенос);
    None — ещё ждём."""
    hits = []
    for leg in legs:
        r = res.get(leg["g"])
        if r is None or r.get("home_goals") is None:
            if r is not None and r["starts_at"] < now - timedelta(days=3):
                return "void"
            if r is None or r["starts_at"] > now - timedelta(days=3):
                return None
        hits.append(_hit(leg["s"], r))
    return "win" if all(hits) else "loss"


def _score(r: dict) -> str:
    if r.get("home_goals") is None:
        return ""
    lp = r.get("last_period")
    return f"{r['home_goals']}:{r['away_goals']}" + (f" {'ОТ' if lp == 'OT' else 'Б'}" if lp in ("OT", "SO") else "")
