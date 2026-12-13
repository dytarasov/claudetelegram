import chess

from app.services.chess_analysis import _tcn_moves, move_accuracy, render, Report, win_pct


def test_tcn_decodes_chesscom_moves():
    board = chess.Board()
    sans = []
    for mv in _tcn_moves("lB!TcM0S"):
        sans.append(board.san(mv))
        board.push(mv)
    assert sans == ["d4", "Nf6", "Bg5", "e6"]


def test_win_pct_and_accuracy():
    assert abs(win_pct(0) - 50) < 1e-9
    assert win_pct(300) > 70 and win_pct(-300) < 30
    assert move_accuracy(60, 60) > 99
    assert move_accuracy(80, 30) < 15


def test_render_hides_names_by_default():
    rep = Report(headers={"White": "Alice", "Black": "Bob", "WhiteElo": "1500",
                          "Termination": "Alice won by checkmate", "Result": "1-0"})
    from app.services.chess_analysis import Ply
    rep.plies.append(Ply(n=1, color="белые", san="e4", best_san="e4", pv=["e4"],
                         eval_before="+0.20", eval_after="+0.25", cp_before=20, cp_after=25,
                         win_before=52, win_after=52, loss_cp=0, acc=100, tag="best",
                         phase="дебют"))
    text = render(rep)
    assert "Alice" not in text and "Bob" not in text and "1500" not in text
    assert "победа: checkmate" in text
    assert "Alice" in render(rep, names=True)


def test_images_render(tmp_path):
    from app.services.chess_analysis import Ply
    from app.services.chess_viz import render_images

    rep = Report(headers={})
    fen = chess.Board().fen()
    for n, (san, uci, tag) in enumerate([("e4", "e2e4", "best"), ("f6", "f7f6", "mistake")], 1):
        b = chess.Board(fen)
        rep.plies.append(Ply(n=n, color="белые" if n % 2 else "чёрные", san=san, best_san="e5",
                             pv=["e5"], eval_before="+0.2", eval_after="+1.5", cp_before=20,
                             cp_after=150, win_before=52, win_after=40, loss_cp=130, acc=50,
                             tag=tag, phase="дебют", fen=fen, uci=uci, best_uci="e7e5"))
        b.push_uci(uci)
        fen = b.fen()
    imgs = render_images(rep, tmp_path)
    assert len(imgs) == 2 and all(p.exists() and p.stat().st_size > 1000 for p, _ in imgs)
