"""Модель матча НХЛ для утренней сводки — простая и объяснимая.

Что считаем. Голы каждой команды в матче — пуассоновские с интенсивностью
  λ_хозяев = лига · атака_хозяев · оборона_гостей · дом
  λ_гостей = лига · атака_гостей · оборона_хозяев / дом,
где атака и оборона — голы забитые и пропущенные за игру относительно
среднего по лиге. Из двух λ выходит вся сводка: исходы основного времени,
победа с учётом ОТ (ничья основного времени делится почти поровну, у хозяев
чуть больше), ожидаемый тотал и вероятность «больше» для любой линии.

Атака и оборона — смесь голов (60%) и бросков (40%): броски стабильнее голов
и меньше зависят от везения вратаря, на дистанции в 15–20 игр это заметно.
Спецбригады — отдельной поправкой: в среднем ~3 большинства за игру, поэтому
сильное большинство против слабого меньшинства соперника добавляет хозяевам
3 · ½ · (лишняя реализация + лишние пропуски соперника) гола.

Поправки, без которых модель врёт в начале сезона и на календаре:
  • сжатие к среднему: к реальным играм добавляем SHRINK «средних» матчей —
    после пяти игр 5:1 ещё ничего не значит;
  • второй матч подряд (back-to-back): уставшей команде −5% к атаке и +3%
    сопернику — устойчивый эффект в НХЛ;
  • домашний лёд: ×1.04 / ÷1.04.

Чего модель не умеет и почему смешиваем с рынком. Она не знает ни травм, ни
стартового вратаря, ни мотивации. Прогон старой, более сложной модели по
прошлому сезону (1144 матча, 25.09.2026) показал: одна модель хуже цены
закрытия, смесь с рынком весом 0.75 — чуть лучше, но не значимо. Поэтому
итоговая вероятность — 0.75·рынок + 0.25·модель, и это честный ориентир, а
не «перевес над букмекером».
"""
from __future__ import annotations

import math
from dataclasses import dataclass

HOME_EDGE = 1.04
B2B_ATTACK = 0.95
B2B_OPPONENT = 1.03
SHRINK = 10
OT_HOME_SHARE = 0.52
MAX_GOALS = 15
MARKET_WEIGHT = 0.75


GOALS_SHARE = 0.6                       # доля голов в атаке/обороне, остальное — броски
PP_CHANCES = 3.0                        # большинств за игру в среднем
ST_CAP = 0.4                            # потолок поправки спецбригад, голов


@dataclass(slots=True, frozen=True)
class TeamRates:
    gp: int
    gf: int
    ga: int
    sf: float = 0.0                      # бросков за игру
    sa: float = 0.0
    pp: float = 0.0                      # реализация большинства
    pk: float = 0.0                      # отбито меньшинств


@dataclass(slots=True, frozen=True)
class Ratings:
    league: float                        # средние голы одной команды за игру
    attack: dict[str, float]
    defence: dict[str, float]            # >1 — пропускает больше среднего
    pp: dict[str, float] = None          # type: ignore[assignment]
    pk: dict[str, float] = None          # type: ignore[assignment]
    league_pp: float = 0.0
    league_pk: float = 0.0


def ratings(teams: dict[str, TeamRates]) -> Ratings:
    games = sum(t.gp for t in teams.values())
    league = (sum(t.gf for t in teams.values()) / games) if games else 3.0
    with_shots = [t for t in teams.values() if t.sf and t.sa]
    league_shots = (sum(t.sf for t in with_shots) / len(with_shots)) if with_shots else 0.0
    attack, defence = {}, {}
    for abbr, t in teams.items():
        att = (t.gf + SHRINK * league) / (t.gp + SHRINK) / league
        dfn = (t.ga + SHRINK * league) / (t.gp + SHRINK) / league
        if league_shots and t.sf and t.sa:
            att = GOALS_SHARE * att + (1 - GOALS_SHARE) * t.sf / league_shots
            dfn = GOALS_SHARE * dfn + (1 - GOALS_SHARE) * t.sa / league_shots
        attack[abbr], defence[abbr] = att, dfn
    st = [t for t in teams.values() if t.pp and t.pk]
    league_pp = sum(t.pp for t in st) / len(st) if st else 0.0
    league_pk = sum(t.pk for t in st) / len(st) if st else 0.0
    return Ratings(league, attack, defence,
                   {a: t.pp for a, t in teams.items() if t.pp},
                   {a: t.pk for a, t in teams.items() if t.pk}, league_pp, league_pk)


def special_teams_edge(r: Ratings, team: str, opponent: str) -> float:
    """Лишние голы команды от спецбригад: её большинство против меньшинства
    соперника относительно среднего по лиге. Нет данных — 0."""
    if not (r.pp and r.pk and team in r.pp and opponent in r.pk):
        return 0.0
    edge = PP_CHANCES * 0.5 * ((r.pp[team] - r.league_pp) + (r.league_pk - r.pk[opponent]))
    return max(-ST_CAP, min(ST_CAP, edge))


def expected_goals(r: Ratings, home: str, away: str,
                   b2b_home: bool = False, b2b_away: bool = False) -> tuple[float, float]:
    lh = r.league * r.attack.get(home, 1.0) * r.defence.get(away, 1.0) * HOME_EDGE
    la = r.league * r.attack.get(away, 1.0) * r.defence.get(home, 1.0) / HOME_EDGE
    lh = max(0.5, lh + special_teams_edge(r, home, away))
    la = max(0.5, la + special_teams_edge(r, away, home))
    if b2b_home:
        lh, la = lh * B2B_ATTACK, la * B2B_OPPONENT
    if b2b_away:
        la, lh = la * B2B_ATTACK, lh * B2B_OPPONENT
    return lh, la


def _pmf(lam: float) -> list[float]:
    p = [math.exp(-lam)]
    for k in range(1, MAX_GOALS + 1):
        p.append(p[-1] * lam / k)
    return p


def outcome_probs(lh: float, la: float) -> tuple[float, float, float]:
    """Исходы основного времени: (хозяева, ничья, гости)."""
    ph, pa = _pmf(lh), _pmf(la)
    home = draw = away = 0.0
    for i, x in enumerate(ph):
        for j, y in enumerate(pa):
            if i > j:
                home += x * y
            elif i == j:
                draw += x * y
            else:
                away += x * y
    s = home + draw + away
    return home / s, draw / s, away / s


def home_win_prob(lh: float, la: float) -> float:
    """Победа хозяев с учётом овертайма и буллитов."""
    home, draw, _ = outcome_probs(lh, la)
    return home + draw * OT_HOME_SHARE


def over_prob(total: float, line: float) -> float:
    """P(голов больше линии) при суммарной интенсивности total (линия x.5)."""
    p = _pmf(total)
    return max(0.0, 1.0 - sum(p[:math.floor(line) + 1]))


def devig(*decimals: float | None) -> list[float] | None:
    """Вероятности из коэффициентов без маржи (простая нормировка)."""
    if not decimals or any(d is None or d <= 1.0 for d in decimals):
        return None
    raw = [1 / d for d in decimals]          # type: ignore[operator]
    s = sum(raw)
    return [x / s for x in raw]


def blend(model: float, market: float | None, weight: float = MARKET_WEIGHT) -> float:
    return model if market is None else weight * market + (1 - weight) * model


# --------------------------------------------------------------------------- #
# Разбор словами — без рынка: рынок меняется в течение дня и показывается рядом
# живыми цифрами, а текст пишется один раз утром. Из всех заметных факторов
# берём самые сильные, чтобы разбор читался, а не был простынёй.
# --------------------------------------------------------------------------- #
@dataclass(slots=True, frozen=True)
class Side:
    name: str
    streak: str = ""                     # «W3» / «L2» / «OT1» / ""
    l10_wins: int = 5
    b2b: bool = False
    gf_pg: float = 0.0                   # голов за игру
    ga_pg: float = 0.0
    sf: float = 0.0                      # бросков за игру
    sa: float = 0.0
    pp: float = 0.0
    pp_rank: int = 0
    pk: float = 0.0
    pk_rank: int = 0
    goalie: str = ""
    save_pct: float = 0.0


def _streak_phrase(side: Side) -> str | None:
    if len(side.streak) < 2:
        return None
    code, count = side.streak.rstrip("0123456789"), int(side.streak.lstrip("WLOT") or 0)
    if count < 3:
        return None
    what = {"W": "побед", "L": "поражений", "OT": "поражений в ОТ"}.get(code)
    return f"{side.name}: серия из {count} {what}" if what else None


def _factors(a: Side, b: Side, league: float, league_pp: float, league_pk: float) -> list[tuple[float, str]]:
    """Факторы в пользу или против команды a — (вес, фраза)."""
    out: list[tuple[float, str]] = []
    if a.sf and a.sa and b.sf and b.sa:
        share = a.sf / (a.sf + a.sa)
        if share >= 0.53 and b.sf / (b.sf + b.sa) <= 0.5:
            out.append((share - 0.5, f"{a.name} владеет игрой: {a.sf:.0f} бросков за игру "
                                     f"против {a.sa:.0f} у соперников"))
    if a.pp and b.pk and league_pp and league_pk:
        if a.pp - league_pp >= 0.04 and league_pk - b.pk >= 0.03:
            out.append((a.pp - league_pp + league_pk - b.pk,
                        f"большинство {a.name} ({a.pp:.0%}, {a.pp_rank}-е) против слабого "
                        f"меньшинства {b.name} ({b.pk:.0%}, {b.pk_rank}-е)"))
    if a.save_pct and b.save_pct and a.save_pct - b.save_pct >= 0.012:
        out.append(((a.save_pct - b.save_pct) * 5,
                    f"вратари: {a.goalie} " + f"{a.save_pct:.3f}".replace("0.", ".", 1)
                    + f" ({a.name}) против {b.goalie} "
                    + f"{b.save_pct:.3f}".replace("0.", ".", 1) + f" ({b.name})"))
    if league and a.gf_pg - league >= 0.4:
        out.append(((a.gf_pg - league) / 4, f"{a.name} забивает {a.gf_pg:.1f} за игру"))
    if league and b.ga_pg - league >= 0.4:
        out.append(((b.ga_pg - league) / 4, f"{b.name} пропускает {b.ga_pg:.1f} за игру"))
    return out


def analysis(home: Side, away: Side, p_home: float, total: float, *,
             league: float = 0.0, league_pp: float = 0.0, league_pk: float = 0.0,
             h2h: str = "", max_factors: int = 2) -> str:
    parts: list[str] = []
    fav, p = (home, p_home) if p_home >= 0.5 else (away, 1 - p_home)
    if p >= 0.6:
        parts.append(f"Явный фаворит по модели — {fav.name} ({p:.0%})")
    elif p >= 0.54:
        parts.append(f"Небольшой перевес: {fav.name} ({p:.0%})")
    else:
        parts.append(f"Почти равные: {home.name} {p_home:.0%}, {away.name} {1 - p_home:.0%}")

    factors = (_factors(home, away, league, league_pp, league_pk)
               + _factors(away, home, league, league_pp, league_pk))
    for _, phrase in sorted(factors, key=lambda f: f[0], reverse=True)[:max_factors]:
        parts.append(phrase[:1].upper() + phrase[1:])

    for side in (home, away):
        phrase = _streak_phrase(side)
        if phrase is None and side.l10_wins >= 7:
            phrase = f"{side.name} в форме: {side.l10_wins} из 10"
        elif phrase is None and side.l10_wins <= 3:
            phrase = f"{side.name} буксует: {side.l10_wins} из 10"
        if phrase:
            parts.append(phrase)
        if side.b2b:
            parts.append(f"{side.name} играет второй день подряд")
    if h2h:
        parts.append(f"Очные в сезоне: {h2h}")
    tail = f"Модель ждёт ~{total:.1f} гола"
    if league and total >= 2 * league + 0.5:
        tail += " — обе атаки выше среднего"
    elif league and total <= 2 * league - 0.5:
        tail += " — ставка на оборону"
    parts.append(tail)
    return ". ".join(parts) + "."
