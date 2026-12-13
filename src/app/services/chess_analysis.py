"""Разбор шахматной партии движком (просьба хозяина 08.12: «сделай себе
анализатор шахматных партий… делай отчёт по моей партии, не зная, какими я
играл — чтобы независимое получить»).

Вход — PGN текстом или файлом, ссылка на партию lichess или chess.com.
Stockfish оценивает каждую позицию, по оценкам считаются точность ходов
(формула lichess через шанс на победу), неточности/ошибки/зевки, точность по
стадиям, переломные моменты с лучшей линией и расход времени, если в PGN есть
часы. Отчёт — сырьё для меня, а не готовый текст человеку.

Независимость: по умолчанию имена и рейтинги из отчёта убраны — стороны
называются только «белые» и «чёрные», чтобы разбор не подгонялся под того,
кого хочется похвалить. Флаг --names возвращает их.
"""
from __future__ import annotations

import io
import math
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import chess
import chess.engine
import chess.pgn
import httpx

UA = {"User-Agent": "Mozilla/5.0 (chess-analyzer)"}
MATE_CP = 10000

# пороги по падению шанса на победу (в процентных пунктах), как у lichess
INACCURACY, MISTAKE, BLUNDER = 5.0, 10.0, 15.0


class ChessError(Exception):
    pass


# ---------- загрузка партии ----------

_TCN = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!?{~}(^)[_]@#$,./&-*++="


def _tcn_moves(tcn: str) -> list[chess.Move]:
    """Ходы chess.com из их сжатой записи (два символа на ход)."""
    out = []
    for i in range(0, len(tcn) - 1, 2):
        a, b = _TCN.index(tcn[i]), _TCN.index(tcn[i + 1])
        promo = None
        if b > 63:
            promo = "qnrbkp"[(b - 64) // 3]
            b = a + (-8 if a < 16 else 8) + (b - 1) % 3 - 1
        out.append(chess.Move(a, b, chess.Piece.from_symbol(promo).piece_type if promo else None))
    return out


def _chesscom(url: str) -> str:
    m = re.search(r"chess\.com/(?:[a-z]{2}/)?(?:analysis/)?game/(live|daily)/(\d+)", url)
    if not m:
        m2 = re.search(r"chess\.com/.*?(\d{8,})", url)
        if not m2:
            raise ChessError("не понял ссылку chess.com")
        kind, gid = "live", m2.group(1)
    else:
        kind, gid = m.group(1), m.group(2)
    r = httpx.get(f"https://www.chess.com/callback/{kind}/game/{gid}", headers=UA, timeout=20)
    if r.status_code != 200:
        raise ChessError(f"chess.com ответил {r.status_code}")
    g = r.json()["game"]
    h = g.get("pgnHeaders") or {}
    board = chess.Board(h["FEN"]) if h.get("FEN") else chess.Board()
    game = chess.pgn.Game()
    for k, v in h.items():
        game.headers[k] = str(v)
    game.setup(board)
    node = game
    stamps = [int(x) for x in str(g.get("moveTimestamps") or "").split(",") if x.strip()]
    for i, mv in enumerate(_tcn_moves(g.get("moveList", ""))):
        node = node.add_variation(mv)
        if i < len(stamps):
            node.set_clock(stamps[i] / 10)
    if g.get("timeIncrement1") is not None and "TimeControl" not in game.headers:
        game.headers["TimeControl"] = f"{g.get('baseTime1', 0) // 10}+{g['timeIncrement1'] // 10}"
    return str(game)


def _lichess(url: str) -> str:
    m = re.search(r"lichess\.org/(?:game/export/|game/)?([A-Za-z0-9]{8})", url)
    if not m:
        raise ChessError("не понял ссылку lichess")
    r = httpx.get(f"https://lichess.org/game/export/{m.group(1)}",
                  params={"clocks": "true", "evals": "false"}, headers=UA, timeout=20)
    if r.status_code != 200:
        raise ChessError(f"lichess ответил {r.status_code}")
    return r.text


def load(source: str) -> chess.pgn.Game:
    s = source.strip()
    if s.startswith("http"):
        if "lichess.org" in s:
            s = _lichess(s)
        elif "chess.com" in s:
            s = _chesscom(s)
        else:
            raise ChessError("знаю только ссылки lichess и chess.com, иначе дай PGN")
    elif len(s) < 400 and Path(s).expanduser().is_file():
        s = Path(s).expanduser().read_text(encoding="utf-8", errors="replace")
    game = chess.pgn.read_game(io.StringIO(s))
    if game is None or not list(game.mainline_moves()):
        raise ChessError("в PGN нет ходов")
    if game.errors:
        raise ChessError(f"PGN разобрался с ошибками: {game.errors[0]}")
    return game


# ---------- оценки ----------

def win_pct(cp: int) -> float:
    """Шанс на победу (0..100) с точки зрения того, за кого cp."""
    cp = max(-1000, min(1000, cp))
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def move_accuracy(before: float, after: float) -> float:
    drop = max(0.0, before - after)
    return max(0.0, min(100.0, 103.1668 * math.exp(-0.04354 * drop) - 3.1669))


def _clip(cp: int) -> int:
    return max(-1000, min(1000, cp))


def _cp(score: chess.engine.PovScore) -> int:
    return score.white().score(mate_score=MATE_CP)


def _fmt_eval(score: chess.engine.PovScore) -> str:
    w = score.white()
    if w.is_mate():
        return f"#{w.mate()}"
    return f"{w.score() / 100:+.2f}"


@dataclass
class Ply:
    n: int                 # номер полухода с 1
    color: str             # "белые"/"чёрные"
    san: str
    best_san: str
    pv: list[str]
    eval_before: str
    eval_after: str
    cp_before: int         # за белых
    cp_after: int
    win_before: float      # за ходящего
    win_after: float
    loss_cp: int           # потеря в сантипешках (за ходящего, ≥0, с потолком)
    acc: float
    tag: str               # best / good / inaccuracy / mistake / blunder / book
    phase: str
    clock: float | None = None
    spent: float | None = None
    only_move: bool = False
    missed_mate: bool = False
    fen: str = ""          # позиция до хода
    uci: str = ""
    best_uci: str = ""


@dataclass
class Report:
    headers: dict
    plies: list[Ply] = field(default_factory=list)
    depth: int = 0


def _phase(board: chess.Board, ply: int) -> str:
    minors_majors = sum(len(board.pieces(pt, c)) * v for c in chess.COLORS
                        for pt, v in ((chess.KNIGHT, 3), (chess.BISHOP, 3),
                                      (chess.ROOK, 5), (chess.QUEEN, 9)))
    if minors_majors <= 26:
        return "эндшпиль"
    if ply <= 20:
        return "дебют"
    return "миттельшпиль"


def analyse(game: chess.pgn.Game, *, depth: int = 20, threads: int = 6,
            hash_mb: int = 512, multipv: int = 2, per_move: float = 1.5) -> Report:
    exe = shutil.which("stockfish") or str(Path.home() / ".local/bin/stockfish")
    if not Path(exe).exists():
        raise ChessError("нет stockfish")
    rep = Report(headers=dict(game.headers), depth=depth)
    limit = chess.engine.Limit(depth=depth, time=per_move)  # что раньше
    engine = chess.engine.SimpleEngine.popen_uci(exe)
    try:
        engine.configure({"Threads": threads, "Hash": hash_mb})
        board = game.board()
        nodes = list(game.mainline())
        infos = [engine.analyse(board, limit, multipv=multipv)]
        for node in nodes:
            board.push(node.move)
            if board.is_game_over():
                infos.append(None)
            else:
                infos.append(engine.analyse(board, limit, multipv=multipv))
        board = game.board()
        prev_clock = {chess.WHITE: None, chess.BLACK: None}
        tc = str(game.headers.get("TimeControl", ""))
        inc = float(tc.split("+")[1]) if "+" in tc and tc.split("+")[1].isdigit() else 0.0
        for i, node in enumerate(nodes):
            mover = board.turn
            top = infos[i]
            best = top[0]
            sb = best["score"]
            san = board.san(node.move)
            best_mv = best["pv"][0]
            pv_board = board.copy()
            pv = []
            for mv in best["pv"][:8]:
                pv.append(pv_board.san(mv))
                pv_board.push(mv)
            phase = _phase(board, i + 1)
            fen = board.fen()
            board.push(node.move)
            after = infos[i + 1]
            if after is None:
                if board.is_checkmate():
                    sa = chess.engine.PovScore(chess.engine.Mate(0), board.turn)
                else:
                    sa = chess.engine.PovScore(chess.engine.Cp(0), chess.WHITE)
            else:
                sa = after[0]["score"]
            cpb, cpa = _cp(sb), _cp(sa)
            sign = 1 if mover == chess.WHITE else -1
            wb, wa = win_pct(sign * cpb), win_pct(sign * cpa)
            if node.move == best_mv:
                wa = max(wa, wb)  # свой лучший ход — без штрафа за шум глубины
            drop = max(0.0, wb - wa)
            loss = max(0, _clip(sign * cpb) - _clip(sign * cpa)) if node.move != best_mv else 0
            if node.move == best_mv:
                tag = "best"
            elif drop >= BLUNDER:
                tag = "blunder"
            elif drop >= MISTAKE:
                tag = "mistake"
            elif drop >= INACCURACY:
                tag = "inaccuracy"
            else:
                tag = "good"
            only = False
            if len(top) > 1:
                s2 = top[1]["score"]
                only = win_pct(sign * cpb) - win_pct(sign * _cp(s2)) >= 20
            missed_mate = sb.pov(mover).is_mate() and sb.pov(mover).mate() > 0 \
                and not (sa.pov(mover).is_mate() and sa.pov(mover).mate() >= 0)
            clk = node.clock()
            spent = None
            if clk is not None and prev_clock[mover] is not None:
                spent = round(max(0.0, prev_clock[mover] - clk + inc), 1)
            prev_clock[mover] = clk
            rep.plies.append(Ply(
                n=i + 1, color="белые" if mover == chess.WHITE else "чёрные",
                san=san, best_san=pv[0] if pv else "", pv=pv,
                eval_before=_fmt_eval(sb), eval_after=_fmt_eval(sa),
                cp_before=cpb, cp_after=cpa, win_before=wb, win_after=wa,
                loss_cp=loss, acc=move_accuracy(wb, wa), tag=tag, phase=phase,
                clock=clk, spent=spent, only_move=only, missed_mate=missed_mate,
                fen=fen, uci=node.move.uci(), best_uci=best_mv.uci()))
    finally:
        engine.quit()
    return rep


# ---------- сводка ----------

def _game_accuracy(plies: list[Ply]) -> float | None:
    """Точность за партию: среднее арифметического с весом по волатильности
    и гармонического — так у lichess, упрощённо."""
    if not plies:
        return None
    accs = [max(p.acc, 0.5) for p in plies]
    harmonic = len(accs) / sum(1 / a for a in accs)
    weights = [max(0.5, min(12.0, abs(p.win_before - 50) / 10 + 1)) for p in plies]
    weighted = sum(a * w for a, w in zip(accs, weights)) / sum(weights)
    return (harmonic + weighted) / 2


def _side_stats(plies: list[Ply]) -> dict:
    tags = {t: sum(1 for p in plies if p.tag == t)
            for t in ("best", "good", "inaccuracy", "mistake", "blunder")}
    acpl = round(sum(p.loss_cp for p in plies) / len(plies)) if plies else 0
    phases = {}
    for ph in ("дебют", "миттельшпиль", "эндшпиль"):
        pp = [p for p in plies if p.phase == ph]
        if pp:
            phases[ph] = (len(pp), round(_game_accuracy(pp) or 0, 1))
    spent = [p.spent for p in plies if p.spent is not None]
    return {"acc": round(_game_accuracy(plies) or 0, 1), "acpl": acpl, "tags": tags,
            "phases": phases, "moves": len(plies),
            "avg_time": round(sum(spent) / len(spent), 1) if spent else None,
            "max_time": max(spent) if spent else None}


def key_moments(rep: Report) -> list[Ply]:
    """Ошибки по убыванию падения шанса — тот же порядок, что в отчёте и на досках."""
    bad = [p for p in rep.plies if p.tag in ("blunder", "mistake", "inaccuracy") or p.missed_mate]
    bad.sort(key=lambda p: p.win_before - p.win_after, reverse=True)
    return bad


def _move_no(p: Ply) -> str:
    return f"{(p.n + 1) // 2}." + ("" if p.color == "белые" else "..")


def render(rep: Report, *, names: bool = False, top: int = 8) -> str:
    h = rep.headers
    keep = ["Event", "Date", "TimeControl", "ECO", "Opening", "Variant",
            "Result", "Termination"]
    if names:
        keep += ["White", "Black", "WhiteElo", "BlackElo"]
    lines = ["# Разбор партии", ""]
    for k in keep:
        v = h.get(k)
        if v and v not in ("?", "-"):
            if k == "Termination" and not names:
                v = re.sub(r"^.*? won (?:by|on) ", "победа: ", v)
            lines.append(f"{k}: {v}")
    eco_url = h.get("ECOUrl")
    if eco_url and "Opening" not in h:
        lines.append("Opening: " + eco_url.rsplit("/", 1)[-1].replace("-", " "))
    lines.append(f"Полуходов: {len(rep.plies)} · Stockfish 19, глубина {rep.depth}")
    lines.append("")

    lines.append("## Стороны")
    for side in ("белые", "чёрные"):
        st = _side_stats([p for p in rep.plies if p.color == side])
        t = st["tags"]
        lines.append(f"- {side}: точность {st['acc']}%, ACPL {st['acpl']}, ходов {st['moves']}; "
                     f"лучших {t['best']}, хороших {t['good']}, неточностей {t['inaccuracy']}, "
                     f"ошибок {t['mistake']}, зевков {t['blunder']}")
        ph = "; ".join(f"{k} {n} ход. — {a}%" for k, (n, a) in st["phases"].items())
        lines.append(f"  по стадиям: {ph}")
        if st["avg_time"] is not None:
            lines.append(f"  время: в среднем {st['avg_time']} с на ход, максимум {st['max_time']} с")
    lines.append("")

    lines.append("## Ход оценки (за белых, после хода)")
    row = []
    for p in rep.plies:
        if p.color == "белые":
            row.append(f"{(p.n + 1) // 2}. {p.san} {p.eval_after}")
        else:
            row.append(f"{p.san} {p.eval_after}")
    lines.append(" | ".join(row))
    lines.append("")

    bad = key_moments(rep)
    lines.append(f"## Переломные моменты (до {top}, по падению шанса)")
    for k, p in enumerate(bad[:top], 1):
        extra = []
        if p.missed_mate:
            extra.append("упущен мат")
        if p.only_move:
            extra.append("был единственный ход")
        if p.spent is not None:
            extra.append(f"думал {p.spent} с")
        if p.clock is not None:
            extra.append(f"на часах {p.clock:.0f} с")
        lines.append(
            f"- #{k} {_move_no(p)} {p.san} [{p.color}, {p.tag}, {p.phase}] "
            f"оценка {p.eval_before} → {p.eval_after}, шанс {p.win_before:.0f}% → {p.win_after:.0f}%. "
            f"Лучше: {p.best_san}; линия: {' '.join(p.pv)}"
            + (f" ({', '.join(extra)})" if extra else ""))
    if not bad:
        lines.append("- явных ошибок нет")
    lines.append("")

    goods = [p for p in rep.plies if p.only_move and p.tag == "best"]
    if goods:
        lines.append("## Найденные единственные ходы")
        for p in goods[:6]:
            lines.append(f"- {_move_no(p)} {p.san} [{p.color}] оценка {p.eval_before}")
        lines.append("")

    final = rep.plies[-1]
    lines.append(f"## Финал\nПоследний ход {_move_no(final)} {final.san}, оценка {final.eval_after}")
    return "\n".join(lines)


# ---------- интерактив: размеченный PGN на lichess ----------

NAG = {"blunder": chess.pgn.NAG_BLUNDER, "mistake": chess.pgn.NAG_MISTAKE,
       "inaccuracy": chess.pgn.NAG_DUBIOUS_MOVE}
TAG_RU = {"blunder": "Зевок", "mistake": "Ошибка", "inaccuracy": "Неточность"}


def annotated_pgn(rep: Report, start_fen: str | None = None) -> str:
    """PGN с оценками ([%eval]), значками ?? ? ?!, стрелкой лучшего хода и
    лучшей линией вариантом — в просмотрщике lichess её можно прокликать."""
    game = chess.pgn.Game()
    for k in ("Event", "Date", "TimeControl", "ECO", "Opening", "Result", "Termination"):
        v = rep.headers.get(k)
        if v and k != "Termination":
            game.headers[k] = v
    game.headers["White"], game.headers["Black"] = "Белые", "Чёрные"
    game.headers["Annotator"] = f"Stockfish 19, глубина {rep.depth}"
    board = chess.Board(rep.plies[0].fen) if rep.plies and rep.plies[0].fen else chess.Board()
    if board.fen() != chess.STARTING_FEN:
        game.setup(board)
    node = game
    for p in rep.plies:
        pos = board.copy()
        move = chess.Move.from_uci(p.uci)
        nxt = node.add_main_variation(move)
        w = p.eval_after
        ev = f"#{w[1:]}" if w.startswith("#") else f"{float(w):.2f}"
        comment = f"[%eval {ev}]"
        if p.tag in NAG:
            nxt.nags.add(NAG[p.tag])
            comment += (f" {TAG_RU[p.tag]}: шанс {p.win_before:.0f}% → {p.win_after:.0f}%. "
                        f"Лучше {p.best_san}.")
            if p.best_uci and p.best_uci != p.uci:
                best = chess.Move.from_uci(p.best_uci)
                var = node.add_variation(best)
                var.comments = ["[%cal G" + p.best_uci[:4] + "] лучшая линия"]
                vb = pos.copy()
                vb.push(best)
                for san in p.pv[1:]:
                    try:
                        mv = vb.parse_san(san)
                    except ValueError:
                        break
                    var = var.add_variation(mv)
                    vb.push(mv)
        elif p.only_move and p.tag == "best":
            nxt.nags.add(chess.pgn.NAG_GOOD_MOVE)
            comment += " Единственный ход."
        nxt.comments = [comment]
        node = nxt
        board.push(move)
    game.headers["Result"] = rep.headers.get("Result", "*")
    return str(game)


def lichess_study_import(pgn: str, token: str, study: str, name: str) -> str:
    """Глава в исследовании lichess: там сохраняются комментарии, варианты,
    стрелки и оценки, всё прокликивается (обычный /api/import их выбрасывает)."""
    r = httpx.post(f"https://lichess.org/api/study/{study}/import-pgn",
                   data={"pgn": pgn, "name": name[:80], "orientation": "white"},
                   headers={**UA, "Authorization": f"Bearer {token}",
                            "Accept": "application/json"}, timeout=30)
    if r.status_code != 200:
        raise ChessError(f"lichess study: {r.status_code} {r.text[:200]}")
    chapters = r.json().get("chapters") or []
    cid = chapters[-1]["id"] if chapters else ""
    return f"https://lichess.org/study/{study}/{cid}".rstrip("/")
