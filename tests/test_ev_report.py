"""
Smoke tests for bot/ev_report.py, matching test_report.py's pattern:
init a real temp DB, log real eval rows through bot/ev_db.py, run the
report, and check the captured stdout.
"""

from datetime import date

from bot import config, db, ev_db
from bot.ev_matcher import MatchedVsSharp
from bot.nfl_ingest import GameSide, NormalizedGame
from bot.sharp_ingest import NormalizedSharpGame, SharpQuote

import bot.ev_report as ev_report


def _matched(venue="kalshi", away_ask=0.40, home_ask=0.60, flags=()):
    venue_sides = {
        "bears": GameSide(team="bears", ref="v-bears", bid=None, ask=away_ask,
                          price_source="test"),
        "panthers": GameSide(team="panthers", ref="v-panthers", bid=None,
                             ask=home_ask, price_source="test"),
    }
    venue_record = NormalizedGame(
        venue=venue, sport="nfl", game_date=date(2026, 9, 13), away="bears",
        home="panthers", event_ref="v-g", sides=venue_sides,
        match_key="nflgame|2026-09-13|bears-panthers", game_key="k",
    )
    sharp_sides = {
        "bears": SharpQuote(outcome="bears", fair_prob=0.50, n_books=3),
        "panthers": SharpQuote(outcome="panthers", fair_prob=0.50, n_books=3),
    }
    sharp_record = NormalizedSharpGame(
        sport="nfl", game_date=date(2026, 9, 13), away="bears", home="panthers",
        event_ref="s-g", sides=sharp_sides, match_key="nflgame|2026-09-13|bears-panthers",
        game_key="k",
    )
    return MatchedVsSharp(
        match_key="nflgame|2026-09-13|bears-panthers", game_date=date(2026, 9, 13),
        away="bears", home="panthers", venue=venue, sport="nfl", family="game",
        venue_record=venue_record, sharp_record=sharp_record, flags=list(flags),
    )


def test_report_runs_over_a_real_temp_db(tmp_path, capsys, monkeypatch):
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    db.init_db()

    m = _matched()
    combo = {"outcome": "bears", "ref": "v-bears", "ask": 0.40, "fair_prob": 0.50,
            "n_books": 3, "fee": 0.008, "net_edge": 0.092}
    for i in range(3):
        ev_db.log_nfl_game_ev_eval(1000.0 + i * 15, m, combo)
    ev_db.log_ev_opportunity("nfl", "game", m.match_key, "kalshi", combo)

    ev_report.report(str(db_path))
    out = capsys.readouterr().out
    assert "+EV sharp-book comparison report" in out
    assert "cycles        3" in out
    assert "opportunities logged" in out
    assert "UNHEDGED" in out  # the risk-shape warning must always print


def test_report_handles_no_data_at_all(tmp_path, capsys):
    empty = tmp_path / "e.db"
    import sqlite3
    conn = sqlite3.connect(empty)
    conn.executescript(db.SCHEMA)
    conn.close()

    ev_report.report(str(empty))
    assert "No +EV eval tables have data yet" in capsys.readouterr().out


def test_report_handles_a_db_with_no_schema_at_all(tmp_path, capsys):
    ev_report.report(str(tmp_path / "nope.db"))
    assert "No +EV eval tables have data yet" in capsys.readouterr().out


def test_report_breaks_down_by_sport_family_venue(tmp_path, capsys, monkeypatch):
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    db.init_db()

    m_kalshi = _matched(venue="kalshi")
    m_poly = _matched(venue="polymarket_us")
    combo = {"outcome": "bears", "ask": 0.40, "fair_prob": 0.50,
            "n_books": 3, "fee": 0.008, "net_edge": 0.092}
    ev_db.log_nfl_game_ev_eval(1000.0, m_kalshi, combo)
    ev_db.log_nfl_game_ev_eval(1000.0, m_poly, combo)

    ev_report.report(str(db_path))
    out = capsys.readouterr().out
    assert "kalshi" in out
    assert "polymarket_us" in out


def _tennis_matched(venue="kalshi", sport="tennis_atp"):
    venue_sides = {
        "djokovic": GameSide(team="djokovic", ref="v-djokovic", bid=None,
                             ask=0.40, price_source="test"),
        "alcaraz": GameSide(team="alcaraz", ref="v-alcaraz", bid=None,
                            ask=0.60, price_source="test"),
    }
    venue_record = NormalizedGame(
        venue=venue, sport=sport, game_date=date(2026, 9, 13), away="alcaraz",
        home="djokovic", event_ref="v-t", sides=venue_sides,
        match_key="tennisatpmatch|2026-09-13|alcaraz-djokovic", game_key="k",
    )
    sharp_sides = {
        "djokovic": SharpQuote(outcome="djokovic", fair_prob=0.50, n_books=3),
        "alcaraz": SharpQuote(outcome="alcaraz", fair_prob=0.50, n_books=3),
    }
    sharp_record = NormalizedSharpGame(
        sport=sport, game_date=date(2026, 9, 13), away="alcaraz", home="djokovic",
        event_ref="s-t", sides=sharp_sides,
        match_key="tennisatpmatch|2026-09-13|alcaraz-djokovic", game_key="k",
    )
    return MatchedVsSharp(
        match_key="tennisatpmatch|2026-09-13|alcaraz-djokovic",
        game_date=date(2026, 9, 13), away="alcaraz", home="djokovic", venue=venue,
        sport=sport, family="match", venue_record=venue_record,
        sharp_record=sharp_record, flags=[],
    )


def test_report_includes_the_shared_tennis_match_table(tmp_path, capsys, monkeypatch):
    # tennis_match_ev_evals is ONE shared table for both tours (see
    # bot/db.py's schema comment) - _FAMILIES' <sport>_<family>_ev_evals
    # naming convention can't find it on its own; this is the regression
    # test for _read_tennis_evals() actually being wired into report().
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    db.init_db()

    m = _tennis_matched()
    combo = {"outcome": "alcaraz", "ask": 0.40, "fair_prob": 0.50,
            "n_books": 3, "fee": 0.008, "net_edge": 0.092}
    ev_db.log_tennis_match_ev_eval(1000.0, m, combo)

    ev_report.report(str(db_path))
    out = capsys.readouterr().out
    assert "cycles        1" in out
    assert "tennis_atp" in out
