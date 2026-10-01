"""
Report: episode detection, venue-disagreement window classification
(converged vs persisted, cheap quote live vs frozen), and a smoke test.
"""

import sqlite3
from datetime import date

from bot import arb_scanner, config, db, report
from bot.mlb_ingest import GameSide, NormalizedGame
from bot.mlb_matcher import MatchedGame


# --- episode detection (net_edge runs) -------------------------------------

def _erows(*edges, size=None, tradeable=1):
    return [(i, {"ts": 1000.0 + i * 15, "net_edge": e,
                 "kalshi_ask_size": size, "tradeable": tradeable})
            for i, e in enumerate(edges)]


def test_episode_is_a_maximal_run_of_consecutive_cycles():
    eps = report._episodes({"g": _erows(-0.05, 0.01, 0.02, -0.01, 0.04)}, 0.0)
    assert [e["cycles"] for e in eps] == [2, 1]
    assert eps[0]["duration_s"] == 15.0


def test_a_gap_in_cycles_breaks_the_run():
    by_game = {"g": [(1, {"ts": 1015.0, "net_edge": 0.05, "kalshi_ask_size": None,
                          "tradeable": 1}),
                     (3, {"ts": 1045.0, "net_edge": 0.05, "kalshi_ask_size": None,
                          "tradeable": 1})]}
    eps = report._episodes(by_game, 0.0)
    assert len(eps) == 2 and all(e["cycles"] == 1 for e in eps)


# --- venue-disagreement windows ------------------------------------------

def _drow(ts, ka, kh, pa, ph, *, net=None, cost=None, size=None, period=""):
    return {"ts": ts, "game_key": "g", "game_period": period, "net_edge": net,
            "combined_cost": cost, "kalshi_ask_size": size,
            "kalshi_away_ask": ka, "kalshi_home_ask": kh,
            "pmus_away_ask": pa, "pmus_home_ask": ph}


def test_window_that_reagrees_is_marked_converged_and_live():
    rows = {"g": [
        _drow(0, 0.50, 0.52, 0.50, 0.52),                       # agree
        _drow(5, 0.40, 0.62, 0.50, 0.52, net=0.03, period="Top 3rd"),  # gap opens, PM lags
        _drow(10, 0.42, 0.60, 0.48, 0.54, net=0.02, period="Mid 3rd"), # cheap side moved
        _drow(15, 0.50, 0.52, 0.50, 0.52),                      # re-agree -> converged
    ]}
    w = report._disagreement_windows(rows, 0.05)
    assert len(w) == 1
    assert w[0]["converged"] is True
    assert w[0]["cheap_side_moved"] is True
    assert w[0]["in_game"] is True
    assert w[0]["peak_edge"] == 0.03


def test_window_that_never_reagrees_is_not_converged():
    rows = {"g": [
        _drow(0, 0.30, 0.72, 0.50, 0.52, net=0.01),
        _drow(5, 0.30, 0.72, 0.50, 0.52, net=0.01),   # frozen, still open at last cycle
    ]}
    w = report._disagreement_windows(rows, 0.05)
    assert len(w) == 1
    assert w[0]["converged"] is False
    assert w[0]["cheap_side_moved"] is False


def test_small_gaps_produce_no_window():
    rows = {"g": [_drow(0, 0.50, 0.52, 0.52, 0.50), _drow(5, 0.51, 0.51, 0.53, 0.49)]}
    assert report._disagreement_windows(rows, 0.05) == []


# --- smoke test over a real DB -----------------------------------------------

def _matched(k_ask, p_ask, flags=(), period=""):
    def ng(venue, away_ask, home_ask):
        sides = {"SD": GameSide("SD", f"{venue}-SD", None, away_ask, "t"),
                 "SF": GameSide("SF", f"{venue}-SF", None, home_ask, "t")}
        g = NormalizedGame(venue=venue, sport="mlb", game_date=date(2026, 9, 11),
                           away="SD", home="SF", event_ref=venue, sides=sides,
                           match_key="mlb|2026-09-11|SD-SF",
                           game_key="mlb|2026-09-11|SD@SF")
        g.live_state = period
        return g
    return MatchedGame(match_key="mlb|2026-09-11|SD-SF",
                       game_date=date(2026, 9, 11), away="SD", home="SF",
                       kalshi=ng("kalshi", *k_ask),
                       polymarket=ng("polymarket_us", *p_ask), flags=list(flags))


def test_report_runs_over_a_temp_db(tmp_path, capsys, monkeypatch):
    db_path = tmp_path / "t.db"
    monkeypatch.setattr("bot.config.DB_PATH", str(db_path))
    db.init_db()
    m = _matched((0.45, 0.58), (0.44, 0.57))
    for i in range(3):
        db.log_game_eval(1000.0 + i * 15, m, arb_scanner.best_combo(m))

    report.report(str(db_path))
    out = capsys.readouterr().out
    assert "arb-bot dry-run report" in out
    assert "cycles        3" in out
    assert "venue-disagreement windows" in out


def test_report_handles_missing_table_and_empty_table(tmp_path, capsys):
    report.report(str(tmp_path / "nope.db"))
    assert "game_evals table" in capsys.readouterr().out

    empty = tmp_path / "e.db"
    con = sqlite3.connect(empty)
    con.executescript(db.SCHEMA)
    con.close()
    report.report(str(empty))
    assert "empty" in capsys.readouterr().out
