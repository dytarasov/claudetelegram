"""Утренняя сводка НХЛ: разбор API, модель, раскладка по виджетам, сервис.

Сеть не трогаем: API и бот подменены. Проверяется механика — что линия
читается правильно (американские коэффициенты, тотал из квалификатора), что
модель ведёт себя разумно (домашний лёд, второй день подряд, суммы), что
карточки влезают в лимиты виджета, что сводка уходит раз в день и заменяет
вчерашнюю, а живые данные правятся только при изменениях.
"""
from __future__ import annotations

import json
import zlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from zoneinfo import ZoneInfo

from app.infrastructure.nhl.api import (ClubCard, Game, Goalie, Odds, Skater, Standing,
                                        american_to_decimal, parse_odds, parse_standings)
from app.infrastructure.telegram import nhl_widget
from app.infrastructure.telegram.widgets import (CHAT_DATA_LIMIT, WIDGET_ZLIB_LIMIT,
                                                 EditMessageWidgetData, SendWidget)
from app.services import nhl_model as m
from app.services.nhl_digest import KV_SENT, KV_WIDGETS, NhlDigest, _sane

BKK = ZoneInfo("Asia/Bangkok")


# --- разбор API --------------------------------------------------------------- #
def test_american_odds_to_decimal():
    assert american_to_decimal(150) == 2.5
    assert american_to_decimal(-200) == 1.5
    assert american_to_decimal(None) is None


def test_parse_odds_reads_moneyline_total_and_regulation():
    data = {"games": [{"gameId": 7,
        "homeTeam": {"odds": [{"description": "MONEY_LINE_2_WAY", "value": -150, "qualifier": ""},
                              {"description": "OVER_UNDER", "value": -110, "qualifier": "O6.5"},
                              {"description": "MONEY_LINE_3_WAY", "value": 120, "qualifier": ""},
                              {"description": "MONEY_LINE_3_WAY", "value": 300, "qualifier": "Draw"}]},
        "awayTeam": {"odds": [{"description": "MONEY_LINE_2_WAY", "value": 130, "qualifier": ""},
                              {"description": "OVER_UNDER", "value": -110, "qualifier": "U6.5"},
                              {"description": "MONEY_LINE_3_WAY", "value": 200, "qualifier": ""}]}}]}
    o = parse_odds(data)[7]
    assert (o.ml_home, o.ml_away) == (1.667, 2.3)
    assert o.total_line == 6.5 and o.over == o.under == 1.909
    assert (o.reg_home, o.reg_draw, o.reg_away) == (2.2, 4.0, 3.0)


def test_parse_standings_streak_and_splits():
    st = parse_standings({"standings": [{"teamAbbrev": {"default": "TOR"}, "gamesPlayed": 21,
        "wins": 8, "losses": 11, "otLosses": 2, "goalFor": 69, "goalAgainst": 75,
        "streakCode": "L", "streakCount": 5, "l10Wins": 3, "l10Losses": 7, "l10OtLosses": 0,
        "homeWins": 4, "homeLosses": 8, "homeOtLosses": 1, "pointPctg": 0.43}]})["TOR"]
    assert st.streak == "L5" and st.record == "8-11-2" and st.l10 == (3, 7, 0)


# --- модель -------------------------------------------------------------------- #
def _r(**teams):
    return m.ratings({k: m.TeamRates(*v) for k, v in teams.items()})


def test_equal_teams_home_ice_favours_home():
    r = _r(A=(10, 30, 30), B=(10, 30, 30))
    lh, la = m.expected_goals(r, "A", "B")
    assert lh > la and 0.5 < m.home_win_prob(lh, la) < 0.6


def test_back_to_back_lowers_tired_team():
    r = _r(A=(10, 30, 30), B=(10, 30, 30))
    fresh = m.home_win_prob(*m.expected_goals(r, "A", "B"))
    tired = m.home_win_prob(*m.expected_goals(r, "A", "B", b2b_home=True))
    assert tired < fresh


def test_shrink_keeps_early_season_sane():
    r = _r(A=(2, 10, 1), B=(2, 1, 10))
    assert r.attack["A"] < 2.0          # 5 голов за игру после двух матчей — не 5/3
    assert m.home_win_prob(*m.expected_goals(r, "A", "B")) < 0.9


def test_probabilities_sum_and_totals():
    h, d, a = m.outcome_probs(3.2, 2.8)
    assert abs(h + d + a - 1) < 1e-9
    assert m.over_prob(6.0, 5.5) > m.over_prob(6.0, 6.5) > m.over_prob(6.0, 7.5)


def test_devig_and_blend():
    p = m.devig(1.8, 2.1)
    assert abs(sum(p) - 1) < 1e-9 and p[0] > p[1]
    assert m.devig(1.8, None) is None
    assert m.blend(0.6, 0.5) == 0.75 * 0.5 + 0.25 * 0.6
    assert m.blend(0.6, None) == 0.6


def test_analysis_mentions_streaks_and_back_to_back():
    text = m.analysis(m.Side("Торонто", "L5", 3, False), m.Side("Бостон", "W4", 8, True), 0.42, 6.1)
    assert "серия из 5 поражений" in text and "серия из 4 побед" in text
    assert "Бостон играет второй день подряд" in text and "~6.1" in text


# --- виджет --------------------------------------------------------------------- #
def _card(i: int) -> dict:
    teams = list(nhl_widget.TEAMS)
    h, a = teams[(2 * i) % 32], teams[(2 * i + 1) % 32]
    return {"id": 2026020300 + i, "t": f"{7 + i % 4:02d}:00",
            "h": [h, *nhl_widget.team(h)], "a": [a, *nhl_widget.team(a)],
            "m": 40 + i, "x": 6.1, "r": [33, 22, 45]}


def test_pack_fits_big_slate_within_limits():
    packed = nhl_widget.pack("сб, 14 ноября", [_card(i) for i in range(16)], 0.75)
    assert sum(len(idx) for _, idx in packed) == 16
    for html, idx in packed:
        assert len(idx) <= nhl_widget.MAX_PER_WIDGET
        assert len(zlib.compress(html.encode(), 9)) <= WIDGET_ZLIB_LIMIT


DETAILS = nhl_widget.details(
    n=[31, 28, 27, 30, 285, 262, 254, 291, 28, 27, 77, 89, 51, 51], form=("WWLOW", "LLW"),
    streak=("W4", "W6"), record=("13-5-2", "10-4-5"), l10=("5-3-2", "7-1-2"),
    split=("7-3-0", "4-1-3"), goalie=("Hart .896 · 2.53", "Saros .918 · 2.42"),
    leaders=("Eichel 9+17", "Josi 2+20"), scratches="", h2h="Вегас 1-0 (5:2)",
    analysis="Небольшой перевес: Вегас (58%).", expected=(3.3, 2.8))


def _widget(games: list[dict], live: dict, answer: str | None = DETAILS):
    """Скрипт виджета в QuickJS — том же движке, что у Telegram, — на заглушке
    DOM и TelegramWidget; request отвечает answer (как бот на тап)."""
    quickjs = pytest.importorskip("quickjs")
    html = nhl_widget.render("сб, 14 ноября", "время Пхукета", games, 0.75)
    js = html.split("<script>")[1].split("</script>")[0]
    reply = ("Promise.resolve({result:%s})" % json.dumps(answer)) if answer is not None \
        else "Promise.reject({code:'FAILED'})"
    stub = ("var __e={},__q=[];var document={getElementById:function(i){if(!__e[i])__e[i]={innerHTML:''};"
            "return __e[i];}};var window={TelegramWidget:{chatData:%s,onEvent:function(){},"
            "request:function(d){__q.push(d);return %s;}}};" % (json.dumps(json.dumps(live)), reply))
    ctx = quickjs.Context()
    ctx.eval(stub + js)
    return ctx


def _body(ctx) -> str:
    while ctx.execute_pending_job():
        pass
    return ctx.eval("__e['L'].innerHTML")


def test_widget_js_renders_odds_live_score_and_no_bet():
    games = [dict(_card(0), r=[50, 22, 28]), _card(1)]  # рынок и модель согласны
    body = _body(_widget(games, {"u": 1, "g": [[0, 0, 0, 1.6, 2.45, 6.5, 2.05, 1.8],
                                               [1, 2, 1, 2.9, 1.45, 6.5, 1.9, 1.9]]}))
    assert "П1 <b>1.60</b>" in body and "LIVE" in body and ">2<" in body
    assert "Я бы взял" not in body and "пропуск" in body
    assert "Все 2" in body and "Идут и итоги 1" in body


def test_widget_js_picks_value_best_of_day_and_filter():
    games = [dict(_card(0), r=[68, 20, 12]), _card(1)]  # у первого модель сильно выше рынка
    ctx = _widget(games, {"u": 1, "g": [[0, 0, 0, 2.2, 1.7, 0, 0, 0], [0] * 8]})
    body = _body(ctx)
    assert "Я бы взял: П1 Анахайм (с ОТ), 2.20 у DraftKings" in body
    assert "Я бы взял сегодня: П1" in body and "Взял бы 1" in body
    ctx.eval("F=1;rn()")                               # вкладка «Ставки»
    body = _body(ctx)
    assert body.count('class="g"') == 1


def test_widget_js_tap_loads_details_from_bot():
    games = [_card(0)]
    ctx = _widget(games, {"u": 1, "g": [[0, 0, 0, 1.9, 1.95, 6.5, 1.9, 1.9]]})
    ctx.eval("tg(0)")
    body = _body(ctx)
    asked = ctx.eval("__q.join(',')").split(",")
    assert asked == ["n:2026020300w", "n:2026020300"]     # ресёрч при открытии, подробности на тап
    assert "Броски за" in body and "Hart .896" in body and "Очные: Вегас 1-0" in body
    assert "в Winline брать от" in body and "Счёт ~3.3:2.8" in body


def test_widget_js_tap_survives_failed_request():
    ctx = _widget([_card(0)], {"u": 1, "g": [[0] * 8]}, answer=None)
    ctx.eval("tg(0)")
    assert "подробности недоступны" in _body(ctx)


def test_details_fit_answer_limit():
    long = nhl_widget.details(
        n=[1] * 14, form=("W" * 10, "L" * 10), streak=("W9", "L9"), record=("1-1-1", "1-1-1"),
        l10=("5-5-0", "5-5-0"), split=("1-1-1", "1-1-1"), goalie=("Длинноефамилие .900", "X .900"),
        leaders=(", ".join(["Фамилияоченьдлинная 10+10"] * 3),) * 2, scratches="Кто-то; ещё",
        h2h="Вегас 2-1 (5:2, 1:3, 4:3 OT)", analysis="Очень длинный разбор матча. " * 60,
        expected=(3.1, 2.9))
    assert len(long.encode()) <= nhl_widget.DETAILS_LIMIT
    assert json.loads(long)["q"]


def test_live_data_fits_chat_data():
    o = Odds(1.85, 2.05, 6.5, 1.91, 1.91)
    rows = [nhl_widget.live_row("LIVE", 3, 2, o) for _ in range(8)]
    out = nhl_widget.live_data(rows, datetime.now(timezone.utc))
    assert len(out.encode()) <= CHAT_DATA_LIMIT
    assert json.loads(out)["g"][0][:3] == [1, 3, 2]


def test_sane_rejects_frozen_live_line():
    assert _sane(Odds(1.85, 2.05))
    assert not _sane(Odds(19.0, 1.015))


# --- сервис --------------------------------------------------------------------- #
class _Kv:
    def __init__(self):
        self.data = {}

    async def get(self, k):
        return self.data.get(k)

    async def set(self, k, v):
        self.data[k] = v


class _Bot:
    def __init__(self):
        self.sent, self.edits, self.deleted, self._mid = [], [], [], 500
        self.reports = []

    async def __call__(self, method):
        if isinstance(method, SendWidget):
            self._mid += 1
            self.sent.append(method)
            return SimpleNamespace(message_id=self._mid)
        if isinstance(method, EditMessageWidgetData):
            self.edits.append(method)
        return True

    async def delete_message(self, chat_id, mid):
        self.deleted.append(mid)

    async def send_rich_message(self, chat_id, rich_message, **kw):
        self._mid += 1
        self.reports.append(rich_message.markdown)
        return SimpleNamespace(message_id=self._mid)


class _Repo:
    def __init__(self):
        self.odds, self.results, self.games = {}, {}, {}
        self.picks_ = []

    async def upsert_game(self, gid, *a):
        self.games[gid] = a

    async def set_result(self, gid, h, a, lp):
        self.results[gid] = (h, a, lp)

    async def add_odds(self, gid, src, o):
        if self.odds.get((gid, src)) == o:
            return False
        self.odds[(gid, src)] = o
        return True

    async def starts(self, ids):
        return {i: self.games[i][0] for i in ids if i in self.games}

    async def latest_odds(self, ids, src="dk"):
        return {i: self.odds[(i, src)] for i in ids if (i, src) in self.odds}

    # пики на сверку
    async def add_pick(self, day, kind, legs, price, prob):
        if not any(p["day"] == day and p["kind"] == kind and p["legs"] == legs for p in self.picks_):
            self.picks_.append({"id": len(self.picks_) + 1, "day": day, "kind": kind,
                                "legs": [dict(x) for x in legs], "price": price, "prob": prob,
                                "result": None})

    async def picks(self, *, open_only=False, day=None):
        return [dict(p, legs=[dict(x) for x in p["legs"]]) for p in self.picks_
                if (not open_only or p["result"] is None) and (day is None or p["day"] == day)]

    async def settle_pick(self, pid, result):
        for p in self.picks_:
            if p["id"] == pid and p["result"] is None:
                p["result"] = result

    async def game_results(self, ids):
        out = {}
        for i in ids:
            if i in self.games:
                h, a, lp = self.results.get(i, (None, None, None))
                out[i] = {"starts_at": self.games[i][0], "home_goals": h, "away_goals": a,
                          "last_period": lp}
        return out

    async def pick_totals(self):
        done = [p for p in self.picks_ if p["result"] in ("win", "loss")]
        return {"since": min((p["day"] for p in done), default=None), "n": len(done),
                "won": sum(p["result"] == "win" for p in done),
                "profit": sum(p["price"] - 1 if p["result"] == "win" else -1 for p in done)}


class _Api:
    def __init__(self, games):
        self.games = games
        self.line = {}

    async def schedule(self, start):
        return self.games

    async def standings(self):
        st = lambda a: Standing(a, 10, 5, 4, 1, 30, 28, "W3", (6, 3, 1), (3, 2, 0), (2, 2, 1), 0.55)
        return {"TOR": st("TOR"), "BOS": st("BOS")}

    async def clubs(self, abbrs):
        return {a: ClubCard([Skater("X", 3, 4)], [Goalie("G", 8, 0.91, 2.5)]) for a in abbrs}

    async def odds(self, country):
        return self.line

    async def team_stats(self, standings, season):
        from app.infrastructure.nhl.api import TeamStats
        return {a: TeamStats(0.22, 0.8, 30, 28, 0.5) for a in standings}

    async def rails(self, ids):
        from app.infrastructure.nhl.api import Rail
        return {i: Rail(form_home="WWL", form_away="LLW") for i in ids}


def _digest(games, now):
    s = SimpleNamespace(allowed_user_ids={1}, nhl_timezone="Asia/Bangkok", nhl_digest_hour=6,
                        nhl_odds_country="US", nhl_tick_s=1, nhl_market_weight=0.75)
    api, bot, repo, kv = _Api(games), _Bot(), _Repo(), _Kv()
    return NhlDigest(bot, api, repo, kv, s), api, bot, repo, kv


def test_window_is_digest_hour_to_next_day_in_phuket():
    d, *_ = _digest([], None)
    start, end = d.window(datetime(2026, 11, 14, 3, 0, tzinfo=BKK))   # до 06:00 — ещё вчера
    assert start == datetime(2026, 11, 13, 6, 0, tzinfo=BKK) and end - start == timedelta(days=1)


async def test_tick_sends_once_per_day_and_replaces_old_widgets():
    now = datetime(2026, 11, 14, 6, 5, tzinfo=BKK)
    g = Game(1, now + timedelta(hours=2), "TOR", "BOS", "FUT")
    d, api, bot, repo, kv = _digest([g], now)
    api.line = {1: Odds(1.9, 1.95, 6.5, 1.9, 1.9)}
    kv.data[KV_WIDGETS] = json.dumps([{"m": 42, "g": [0], "d": ""}])
    await d.tick(now)
    assert len(bot.sent) == 1 and bot.deleted == [42]
    assert kv.data[KV_SENT] == "2026-11-14" and 1 in repo.games and (1, "dk") in repo.odds
    assert '"Торонто"' in bot.sent[0].html and bot.sent[0].allow_queries
    answer = json.loads(await d.answer_query("1", 1))      # тап по матчу 1
    assert ["f", "Форма", "WWL", answer["R"][7][3], "LLW", answer["R"][7][5]] == answer["R"][7]
    assert answer["q"] and await d.answer_query("1w", 1) == "{}"   # ресёрча нет — пусто
    assert await d.answer_query("999", 1) is None
    await d.tick(now + timedelta(minutes=10))           # второй раз за день не шлёт
    assert len(bot.sent) == 1


async def test_refresh_edits_only_when_live_data_changes():
    now = datetime(2026, 11, 14, 6, 5, tzinfo=BKK)
    g = Game(1, now + timedelta(hours=2), "TOR", "BOS", "FUT")
    d, api, bot, repo, kv = _digest([g], now)
    await d.tick(now)
    await d.refresh(now + timedelta(minutes=10))
    assert bot.edits == []                               # ничего не поменялось
    g.state, g.home_score, g.away_score = "LIVE", 1, 0
    await d.refresh(now + timedelta(hours=2, minutes=20))
    assert len(bot.edits) == 1 and json.loads(bot.edits[0].chat_data)["g"][0][:3] == [1, 1, 0]
    g.state, g.home_score, g.away_score, g.last_period = "OFF", 3, 2, "OT"
    await d.refresh(now + timedelta(hours=5))
    assert repo.results[1] == (3, 2, "OT")


def test_back_to_back_detection():
    at = datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc)
    games = [Game(9, at - timedelta(hours=24), "TOR", "MTL", "OFF")]
    assert NhlDigest._played_before(games, "TOR", at)
    assert not NhlDigest._played_before(games, "BOS", at)


def test_special_teams_edge_is_capped_and_signed():
    r = m.ratings({"A": m.TeamRates(10, 30, 30, 30, 28, 0.35, 0.85),
                   "B": m.TeamRates(10, 30, 30, 28, 30, 0.15, 0.70)})
    assert 0 < m.special_teams_edge(r, "A", "B") <= m.ST_CAP
    assert m.special_teams_edge(r, "B", "A") < 0




async def test_widget_query_middleware_answers_and_stops_update():
    from app.infrastructure.telegram.widgets import AnswerWidgetQuery
    from app.presentation.middlewares.widget_query import WidgetQueries, WidgetQueryMiddleware

    queries = WidgetQueries()

    async def nhl(data, uid):
        return f"details:{data}"

    queries.register("n:", nhl)
    calls = []

    async def bot(method):
        calls.append(method)
        return True

    async def handler(event, data):
        calls.append("passed")

    mw = WidgetQueryMiddleware(queries, {1})
    upd = SimpleNamespace(model_extra={"widget_query": {"id": "77", "from": {"id": 1}, "data": "n:5"}})
    await mw(handler, upd, {"bot": bot})
    assert isinstance(calls[0], AnswerWidgetQuery) and calls[0].data == "details:5" and len(calls) == 1
    stranger = SimpleNamespace(model_extra={"widget_query": {"id": "78", "from": {"id": 9}, "data": "n:5"}})
    await mw(handler, stranger, {"bot": bot})
    assert calls[-1].data is None                          # чужому — пустой ответ
    await mw(handler, SimpleNamespace(model_extra={}), {"bot": bot})
    assert calls[-1] == "passed"                           # обычный апдейт идёт дальше


def test_widget_js_picks_by_winline_three_way():
    # модель: хозяева 60% в основное время, Winline даёт на них 2.30 — это плюс
    games = [dict(_card(0), r=[60, 20, 20])]
    news = nhl_widget.news("У Нэшвилла нет Форсберга", "")
    body = _body(_widget(games, {"u": 1, "g": [[0, 0, 0, 1.9, 1.95, 6.5, 1.9, 1.9, 2.3, 4.2, 2.65]]},
                         answer=news))
    assert "Я бы взял: П1 Анахайм, 2.30 у Winline" in body
    assert '<span class="bk">W</span>' in body and "X <b>4.20</b>" in body
    assert "У Нэшвилла нет Форсберга" in body


def test_news_fits_and_shows_on_tile_and_in_details():
    out = nhl_widget.news("Нет Форсберга", "Форсберг пропустит матч, в воротах Сарос. " * 30)
    assert len(out.encode()) <= nhl_widget.DETAILS_LIMIT and json.loads(out)["k"] == "Нет Форсберга"
    ctx = _widget([_card(0)], {"u": 1, "g": [[0] * 11]}, answer=None)
    _body(ctx)                                          # отказ запроса при открытии
    ctx.eval("N[0]=%s;C[0]=%s;O[0]=1;rn()" % (out, DETAILS))
    body = _body(ctx)
    assert "Нет Форсберга" in body and 'class="wn">Форсберг' in body and "Голы за" in body


def test_winline_parse_and_url():
    from app.infrastructure.nhl import winline
    cell = ('<div class="text-blue-500">%s</div><div class="ml-2.5 mr-2 m-lg:mx-3">%s</div>'
            '<div><img src="https://x.storage.yandexcloud.net/%s_Small_48e79682f0.svg"/></div>')
    html = cell % ("1", "1.90", "Winline") + cell % ("X", "4.40", "Winline") + cell % ("2", "3.35", "Winline")
    assert winline.parse(html) == (1.9, 4.4, 3.35)
    assert winline.parse(html.replace("Winline", "Fonbet", 1)) is None
    at = datetime(2026, 11, 14, 3, 0, tzinfo=timezone.utc)
    assert winline.url("VAN", "NYR", at).endswith("/vancouver-canucks-new-york-rangers-14-11-2026/")


def test_research_parse_keeps_only_known_games():
    from app.services.nhl_research import parse
    raw = 'вот: {"1": {"k": "Нет Форсберга", "t": "Форсберг травмирован."}, "9": {"k": "x"}, "2": "мусор"}'
    assert parse(raw, {1, 2}) == {1: ("Нет Форсберга", "Форсберг травмирован.")}
    assert parse("не json", {1}) == {}


async def test_send_keep_adds_widgets_without_deleting():
    now = datetime(2026, 11, 14, 6, 5, tzinfo=BKK)
    g = Game(1, now + timedelta(hours=2), "TOR", "BOS", "FUT")
    d, api, bot, repo, kv = _digest([g], now)
    kv.data[KV_WIDGETS] = json.dumps([{"m": 42, "g": [7], "d": ""}])
    kv.data["nhl:details"] = json.dumps({"7": "{}"})
    await d.send(now, start=now, end=now + timedelta(days=1), keep=True)
    assert bot.deleted == [] and [w["m"] for w in json.loads(kv.data[KV_WIDGETS])][0] == 42
    assert set(json.loads(kv.data["nhl:details"])) >= {"7", "1"}


async def test_morning_send_keeps_widgets_for_later_days():
    now = datetime(2026, 11, 14, 6, 5, tzinfo=BKK)
    g = Game(1, now + timedelta(hours=2), "TOR", "BOS", "FUT")
    d, api, bot, repo, kv = _digest([g], now)
    repo.games[9] = (now + timedelta(days=1, hours=3), "VGK", "NSH")     # прислан заранее, на послезавтра
    kv.data[KV_WIDGETS] = json.dumps([{"m": 42, "g": [0], "d": ""}, {"m": 43, "g": [9], "d": ""}])
    kv.data["nhl:details"] = json.dumps({"9": "{}", "9w": "{}", "0": "{}"})
    await d.send(now)
    assert bot.deleted == [42]
    assert [w["m"] for w in json.loads(kv.data[KV_WIDGETS])][0] == 43
    assert set(json.loads(kv.data["nhl:details"])) == {"9", "9w", "1"}


def _express(games, live):
    quickjs = pytest.importorskip("quickjs")
    html = nhl_widget.render_express("вс, 15 ноября", games, 0.75)
    js = html.split("<script>")[1].split("</script>")[0]
    stub = ("var __e={};var document={getElementById:function(i){if(!__e[i])__e[i]={innerHTML:''};"
            "return __e[i];}};var window={TelegramWidget:{chatData:%s,onEvent:function(){}}};"
            % json.dumps(json.dumps(live)))
    ctx = quickjs.Context()
    ctx.eval(stub + js)
    return ctx


def test_express_widget_builds_safe_and_lucky():
    games = [dict(_card(i), r=[50, 20, 30]) for i in range(5)]
    row = [0, 0, 0, 0, 0, 0, 0, 0, 1.9, 4.2, 3.4]
    ctx = _express(games, {"u": 1, "g": [row, row, row, [1, 2, 1] + row[3:], row]})
    body = ctx.eval("__e['L'].innerHTML")
    assert body.count('class="lg"') >= 3 and "Кэф 6.86" in body and "ничья" not in body
    ctx.eval("F=1;rn()")
    body = ctx.eval("__e['L'].innerHTML")
    assert "Кэф" in body and "Одиночные" in body
    assert "Колорадо" not in body and "Коламбус" not in body   # идущий матч не берём


def test_rich_digest_fallback_has_pick_and_express():
    from app.infrastructure.nhl.api import Odds as O
    games = [{"data": dict(_card(i), r=[60, 20, 20]), "news": nhl_widget.news("Нет Форсберга", "") if i == 0 else "",
              "wl": O(reg_home=2.3, reg_draw=4.2, reg_away=2.65), "dk": None, "state": "FUT"} for i in range(3)]
    md = nhl_widget.rich_digest("вс, 15 ноября", games, 0.75)
    assert "Нет Форсберга" in md and "Я бы взял: **П1 Анахайм, 2.30**" in md and "Экспресс" in md



# --- пики на сверку после игр -------------------------------------------------- #
def test_picks_take_best_outcome_and_build_express():
    from app.infrastructure.nhl.api import Odds as O
    games = [{"data": dict(_card(i), r=[60, 20, 20]), "wl": O(reg_home=2.3, reg_draw=4.2, reg_away=2.65),
              "state": "FUT"} for i in range(3)]
    games.append({"data": dict(_card(9), r=[60, 20, 20]), "wl": O(reg_home=2.3, reg_draw=4.2, reg_away=2.65),
                  "state": "LIVE"})                                  # идущий матч не берём
    best, express = nhl_widget.picks(games, 0.75)
    assert set(best) == {_card(i)["id"] for i in range(3)}
    b = best[_card(0)["id"]]
    assert b["s"] == "home" and b["o"] == 2.3 and b["ev"] >= nhl_widget.EV_TAKE
    assert express and all(len(e["legs"]) >= 2 for e in express)


def test_regulation_hit_counts_overtime_as_draw():
    from app.services.nhl_digest import _hit, _settle
    reg = {"home_goals": 4, "away_goals": 2, "last_period": "REG"}
    ot = {"home_goals": 3, "away_goals": 2, "last_period": "OT"}
    assert _hit("home", reg) and not _hit("draw", reg)
    assert _hit("draw", ot) and not _hit("home", ot)
    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    legs = [{"g": 1, "s": "home"}, {"g": 2, "s": "draw"}]
    started = now - timedelta(hours=5)
    assert _settle(legs, {1: dict(reg, starts_at=started), 2: dict(ot, starts_at=started)}, now) == "win"
    assert _settle(legs, {1: dict(reg, starts_at=started),
                          2: {"home_goals": None, "starts_at": started}}, now) is None   # ждём
    old = now - timedelta(days=4)
    assert _settle(legs[:1], {1: {"home_goals": None, "starts_at": old}}, now) == "void"


async def test_digest_stores_picks_and_reports_after_games():
    from app.infrastructure.nhl.api import Odds as O
    now = datetime(2026, 12, 2, 22, 5, tzinfo=BKK)
    g1 = Game(1, now + timedelta(hours=10), "TOR", "BOS", "FUT")
    g2 = Game(2, now + timedelta(hours=11), "BOS", "TOR", "FUT")
    d, api, bot, repo, kv = _digest([g1, g2], now)
    d._s.nhl_digest_hour = 22
    repo.odds[(1, "wl")] = O(reg_home=2.6, reg_draw=4.2, reg_away=2.5)
    repo.odds[(2, "wl")] = O(reg_home=2.6, reg_draw=4.2, reg_away=2.5)
    await d.send(now)
    assert repo.picks_, "сводка записала пики"
    assert all(p["day"].isoformat() == "2026-12-02" for p in repo.picks_)
    # матчи сыграны: оба выиграли хозяева в основное время
    api.games = [Game(1, g1.starts_at, "TOR", "BOS", "OFF", 4, 1, last_period="REG"),
                 Game(2, g2.starts_at, "BOS", "TOR", "OFF", 2, 1, last_period="REG")]
    later = now + timedelta(hours=16)
    bot.reports.clear()
    await d.settle(later)
    assert all(p["result"] in ("win", "loss") for p in repo.picks_)
    assert len(bot.reports) == 1 and "итоги пиков" in bot.reports[0] and "Всего с" in bot.reports[0]
    await d.settle(later + timedelta(minutes=5))                  # второй раз не шлёт
    assert len(bot.reports) == 1
