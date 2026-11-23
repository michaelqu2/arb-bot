"""bot/ev_paper.py - the +EV paper test's bookkeeping and grading."""

import ast
from datetime import date
from pathlib import Path

from bot import ev_paper
from bot.ev_matcher import MatchedVsSharp
from bot.nfl_ingest import NormalizedSpread, SpreadSide
from bot.sharp_ingest import NormalizedSharpSpread, SharpQuote

NOW = 1_000_000.0
START = NOW + 3600


def _matched(ask=0.45, fair=0.50, kalshi_side="no"):
    d = date(2026, 10, 25)
    side = SpreadSide("cover", "KX-TICKER", None, ask, "kalshi_top_of_book", ask_size=40, kalshi_side=kalshi_side)
    venue = NormalizedSpread("kalshi", "nfl", d, "a", "b", "a", 2.5, "e", {"cover": side}, "nflspread|k", "g")
    sharp = NormalizedSharpSpread("nfl", d, "a", "b", "a", 2.5, "pinnacle:1",
                                  {"cover": SharpQuote("cover", fair, 1, {"pinnacle": fair})}, "nflspread|k", "g")
    return MatchedVsSharp("nflspread|k", d, "a", "b", "kalshi", "nfl", "spread", venue, sharp,
                          flags=["single book"])


def _combo(ask=0.45, fair=0.50, edge=0.03):
    return {"outcome": "cover", "ref": "KX-TICKER", "ask": ask, "fair_prob": fair, "fee": 0.017,
            "net_edge": edge}


def test_logs_a_paper_bet_only_above_the_threshold(tmp_path):
    conn = ev_paper.connect(str(tmp_path / "p.db"))
    m = _matched()
    assert not ev_paper.record_combo(conn, "pinnacle", m, _combo(edge=0.005), START, NOW, 0.01)
    assert ev_paper.record_combo(conn, "pinnacle", m, _combo(edge=0.03), START, NOW, 0.01)
    (r,) = conn.execute("SELECT * FROM ev_paper_bets").fetchall()
    assert r["kalshi_side"] == "no" and r["ask_size"] == 40 and r["entry_ask"] == 0.45


def test_same_side_logged_once_then_tracked(tmp_path):
    conn = ev_paper.connect(str(tmp_path / "p.db"))
    m = _matched()
    ev_paper.record_combo(conn, "pinnacle", m, _combo(edge=0.03), START, NOW, 0.01)
    assert not ev_paper.record_combo(conn, "pinnacle", m, _combo(ask=0.43, edge=0.05), START, NOW + 60, 0.01)
    (r,) = conn.execute("SELECT * FROM ev_paper_bets").fetchall()
    assert r["entry_ask"] == 0.45 and r["last_ask"] == 0.43 and r["max_edge"] == 0.05 and r["n_seen"] == 2


def test_kickoff_line_only_moves_before_the_start(tmp_path):
    conn = ev_paper.connect(str(tmp_path / "p.db"))
    m = _matched()
    ev_paper.record_combo(conn, "pinnacle", m, _combo(), START, NOW, 0.01)
    by_key = {"nflspread|k": _matched(fair=0.53).sharp_record}
    assert ev_paper._refresh_kickoff_lines(conn, "pinnacle", "nfl", "spread", by_key, NOW + 60) == 1
    by_key = {"nflspread|k": _matched(fair=0.70).sharp_record}
    assert ev_paper._refresh_kickoff_lines(conn, "pinnacle", "nfl", "spread", by_key, START + 1) == 0
    assert conn.execute("SELECT last_fair FROM ev_paper_bets").fetchone()[0] == 0.53


def test_grading_math():
    row = {"entry_ask": 0.45, "entry_fee": 0.017, "entry_edge": 0.033, "start_ts": START,
           "last_fair": 0.52, "result": "win"}
    g = ev_paper.grade_row(row, START + 10)
    assert abs(g["clv_points"] - 0.07) < 1e-9 and g["beat"]
    assert abs(g["roi_at_kickoff"] - (0.07 - 0.017) / 0.45) < 1e-9
    assert abs(g["pnl_per_dollar"] - (1 - 0.45 - 0.017) / 0.45) < 1e-9
    assert "clv_points" not in ev_paper.grade_row(row, START - 10)   # not started yet


def test_summarize_counts():
    rows = [{"entry_ask": 0.5, "entry_fee": 0.0, "entry_edge": 0.02, "start_ts": START,
             "last_fair": f, "result": None} for f in (0.55, 0.48, 0.51)]
    s = ev_paper.summarize(rows, START + 1)
    assert s["with_kickoff_line"] == 3 and abs(s["beat_pct"] - 2 / 3) < 1e-9


def test_paper_module_cannot_place_orders():
    """Must never reach order code: config.EV_DRY_RUN is False."""
    tree = ast.parse(Path(ev_paper.__file__).read_text())
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not {"ev_executor", "executor", "kalshi_combo"} & imported
