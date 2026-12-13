"""Картинки к разбору партии (08.12: «без визуализации будет сложно отчёты
читать»): график оценки по ходам и доски в переломных моментах.

Доска — всегда белыми снизу (разбор независимый, ничью сторону не выделяем).
Красная стрелка — сыгранный ход, зелёная — лучший по движку; подпись под
доской повторяет номер момента из текста отчёта.
"""
from __future__ import annotations

from pathlib import Path

import chess
import chess.pgn
import chess.svg

from .chess_analysis import Ply, Report, key_moments, win_pct

PLAYED, BEST = "#d6453d", "#3a9a4b"
TAG_RU = {"blunder": "зевок", "mistake": "ошибка", "inaccuracy": "неточность"}
TAG_MARK = {"blunder": "??", "mistake": "?", "inaccuracy": "?!"}


def _move_label(p: Ply) -> str:
    no = (p.n + 1) // 2
    return f"{no}." + ("" if p.color == "белые" else "..") + f" {p.san}{TAG_MARK.get(p.tag, '')}"


def board_png(p: Ply, path: Path, k: int) -> Path:
    import cairosvg

    board = chess.Board(p.fen)
    arrows = [chess.pgn.Arrow(chess.parse_square(p.uci[:2]), chess.parse_square(p.uci[2:4]), color="red")]
    if p.best_uci and p.best_uci != p.uci:
        arrows.append(chess.pgn.Arrow(chess.parse_square(p.best_uci[:2]),
                                      chess.parse_square(p.best_uci[2:4]), color="green"))
    check = board.king(board.turn) if board.is_check() else None
    svg = chess.svg.board(board, arrows=arrows, size=640, check=check, coordinates=True,
                          colors={"arrow red": PLAYED + "d9", "arrow green": BEST + "d9"})
    raw = path.with_suffix(".board.png")
    cairosvg.svg2png(bytestring=svg.encode(), write_to=str(raw), output_width=720, output_height=720)
    _caption(raw, path, [
        f"#{k}  {_move_label(p)}  ({p.color}, {TAG_RU.get(p.tag, p.tag)})",
        f"лучше {p.best_san}: {' '.join(p.pv[:6])}",
        f"оценка {p.eval_before} → {p.eval_after}   шанс {p.win_before:.0f}% → {p.win_after:.0f}%",
    ])
    raw.unlink(missing_ok=True)
    return path


def _caption(src: Path, dst: Path, lines: list[str]) -> None:
    from PIL import Image, ImageDraw, ImageFont

    img = Image.open(src).convert("RGB")
    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 26)
    bold = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
    pad, lh = 18, 38
    out = Image.new("RGB", (img.width, img.height + pad * 2 + lh * len(lines)), "white")
    out.paste(img, (0, 0))
    d = ImageDraw.Draw(out)
    y = img.height + pad
    for i, line in enumerate(lines):
        d.text((pad, y), line, fill="black", font=bold if i == 0 else font)
        y += lh
    out.save(dst)


def eval_graph_png(rep: Report, path: Path, moments: list[Ply]) -> Path:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    xs = [0] + [p.n / 2 for p in rep.plies]
    ys = [win_pct(rep.plies[0].cp_before)] + [win_pct(p.cp_after) for p in rep.plies]
    fig, ax = plt.subplots(figsize=(10, 4.2), dpi=110)
    ax.fill_between(xs, 50, ys, where=[y >= 50 for y in ys], color="#e9e9e9", interpolate=True)
    ax.fill_between(xs, 50, ys, where=[y < 50 for y in ys], color="#555555", interpolate=True)
    ax.plot(xs, ys, color="#222222", lw=1.6)
    ax.axhline(50, color="#999999", lw=0.8, ls="--")
    for k, p in enumerate(moments, 1):
        x, y = p.n / 2, win_pct(p.cp_after)
        ax.scatter([x], [y], s=60, zorder=3,
                   color={"blunder": PLAYED, "mistake": "#e8912d"}.get(p.tag, "#d8c13a"))
        ax.annotate(f"#{k}", (x, y), textcoords="offset points", xytext=(4, 6), fontsize=9)
    ax.set_ylim(0, 100)
    ax.set_xlim(0, max(xs))
    ax.set_yticks([0, 25, 50, 75, 100])
    ax.set_yticklabels(["чёрные", "", "равно", "", "белые"])
    ax.set_xlabel("ход")
    ax.set_title("Шанс на победу белых по ходу партии (Stockfish)")
    ax.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return path


def render_images(rep: Report, folder: Path, top: int = 6) -> list[tuple[Path, str]]:
    """[(файл, подпись)] — график и доски моментов #1..#top."""
    folder.mkdir(parents=True, exist_ok=True)
    moments = key_moments(rep)[:top]
    out = [(eval_graph_png(rep, folder / "00_graph.png", moments),
            "График: светлое — перевес белых, тёмное — чёрных; точки — моменты из отчёта")]
    for k, p in enumerate(moments, 1):
        out.append((board_png(p, folder / f"{k:02d}_board.png", k),
                    f"#{k} {_move_label(p)} — красная стрелка сыграно, зелёная лучше: {p.best_san}"))
    return out
