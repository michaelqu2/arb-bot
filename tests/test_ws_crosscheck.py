"""
Cross-venue tick-level join. The parts worth pinning down: matching a
Kalshi ticker and a Polymarket ticker to the SAME real game despite
completely different naming conventions, the as-of (step-function) lookup,
the net-edge math reusing the same fee formula as the live scanner, and the
window/REST-visibility classification — get any of these backwards and the
"cross-venue arb" conclusion is fiction.
"""

from bot import config
from bot.ws_crosscheck import (
    _Game, _Series, _parse_kalshi_ticker, _parse_pm_ticker, analyze_game,
    build_games, edge_timeline, find_windows, grid_points_in,
)


# --- ticker parsing -----------------------------------------------------

def test_parse_kalshi_ticker_away_leg():
    date, away, home, is_away = _parse_kalshi_ticker(
        "KXMLBGAME-26SEP101940PITCWS-PIT")
    assert (date, away, home, is_away) == ("2026-09-10", "PIT", "CWS", True)


def test_parse_kalshi_ticker_home_leg():
    date, away, home, is_away = _parse_kalshi_ticker(
        "KXMLBGAME-26SEP101940PITCWS-CWS")
    assert (date, away, home, is_away) == ("2026-09-10", "PIT", "CWS", False)


def test_parse_kalshi_ticker_rejects_garbage():
    assert _parse_kalshi_ticker("not-a-kalshi-ticker") is None
    assert _parse_kalshi_ticker("KXMLBGAME-26SEP101940ZZZZZZ-ZZZ") is None  # unknown teams


def test_parse_kalshi_ticker_same_teams_different_days_are_different_dates():
    # MLB plays 3-4 game series - the SAME team-pair blob repeats across
    # days with unrelated markets. The date must distinguish them.
    d1, *_ = _parse_kalshi_ticker("KXMLBGAME-26SEP111845LAAWSH-LAA")
    d2, *_ = _parse_kalshi_ticker("KXMLBGAME-26SEP121605LAAWSH-LAA")
    d3, *_ = _parse_kalshi_ticker("KXMLBGAME-26SEP131335LAAWSH-LAA")
    assert (d1, d2, d3) == ("2026-09-11", "2026-09-12", "2026-09-13")


def test_parse_pm_ticker_both_sides():
    assert _parse_pm_ticker("aec-mlb-pit-cws-2026-09-10:away") == \
        ("2026-09-10", "PIT", "CWS", "away")
    assert _parse_pm_ticker("aec-mlb-pit-cws-2026-09-10:home") == \
        ("2026-09-10", "PIT", "CWS", "home")


def test_parse_pm_ticker_rejects_garbage():
    assert _parse_pm_ticker("aec-mlb-pit-cws-2026-09-10") is None  # no :side
    assert _parse_pm_ticker("aec-mlb-zz-yy-2026-09-10:away") is None  # unknown teams


def test_kalshi_and_pm_tickers_for_the_same_game_resolve_to_the_same_key():
    k = _parse_kalshi_ticker("KXMLBGAME-26SEP101940PITCWS-PIT")
    p = _parse_pm_ticker("aec-mlb-pit-cws-2026-09-10:away")
    assert (k[0], k[1], k[2]) == (p[0], p[1], p[2]) == ("2026-09-10", "PIT", "CWS")


# --- as-of lookup ---------------------------------------------------------

def test_series_asof_before_any_point_is_none():
    s = _Series([(10.0, 50, 100)])
    assert s.asof(5.0) == (None, None)


def test_series_asof_returns_the_last_point_at_or_before_t():
    s = _Series([(10.0, 50, 100), (20.0, 45, 200)])
    assert s.asof(10.0) == (50, 100)   # exact match
    assert s.asof(15.0) == (50, 100)   # holds until the next change
    assert s.asof(25.0) == (45, 200)


def test_series_handles_out_of_order_input():
    s = _Series([(20.0, 45, 200), (10.0, 50, 100)])
    assert s.asof(15.0) == (50, 100)


# --- edge_timeline: reuses the live fee formula --------------------------

def test_edge_timeline_matches_arb_scanner_fee_math():
    from bot.arb_scanner import compute_mlb_fees
    g = _Game("2026-09-10", "PIT", "CWS",
             kalshi_away=[(0.0, 40, 100)], kalshi_home=[(0.0, 55, 100)],
             pm_away=[(0.0, 42, 100)], pm_home=[(0.0, 50, 100)])
    rows = edge_timeline(g)
    assert len(rows) == 1
    expected1 = 1.0 - (0.40 + 0.50) - compute_mlb_fees(0.40, 0.50)
    expected2 = 1.0 - (0.42 + 0.55) - compute_mlb_fees(0.55, 0.42)
    assert rows[0]["net_edge"] == round(max(expected1, expected2), 4)


def test_edge_timeline_skips_rows_until_all_four_legs_have_priced():
    g = _Game("2026-09-10", "PIT", "CWS",
             kalshi_away=[(0.0, 40, 100)], kalshi_home=[(5.0, 55, 100)],
             pm_away=[(10.0, 42, 100)], pm_home=[(15.0, 50, 100)])
    rows = edge_timeline(g)
    assert len(rows) == 1
    assert rows[0]["t"] == 15.0  # the moment the last leg finally priced


def test_edge_timeline_ignores_null_asks():
    g = _Game("2026-09-10", "PIT", "CWS",
             kalshi_away=[(0.0, None, None), (5.0, 40, 100)],
             kalshi_home=[(0.0, 55, 100)],
             pm_away=[(0.0, 42, 100)], pm_home=[(0.0, 50, 100)])
    rows = edge_timeline(g)
    assert all(r["t"] >= 5.0 for r in rows)


# --- find_windows ---------------------------------------------------------

def _row(t, edge, size=None):
    return {"t": t, "net_edge": edge, "size": size}


def test_find_windows_end_t_is_when_it_actually_dropped_not_the_last_high_row():
    rows = [_row(0, -0.01), _row(1, 0.05), _row(2, 0.04), _row(3, -0.01)]
    windows = find_windows(rows, 0.0)
    assert len(windows) == 1
    w = windows[0]
    assert w["start_t"] == 1 and w["end_t"] == 3  # dropped at t=3, not t=2
    assert w["duration_s"] == 2
    assert w["peak_edge"] == 0.05
    assert not w["still_open"]


def test_find_windows_still_open_at_capture_end():
    rows = [_row(0, -0.01), _row(1, 0.05), _row(2, 0.06)]
    windows = find_windows(rows, 0.0)
    assert windows[0]["still_open"] is True
    assert windows[0]["end_t"] == 2  # best we know, not a real end


def test_find_windows_finds_no_window_below_threshold():
    rows = [_row(0, -0.01), _row(1, -0.02)]
    assert find_windows(rows, 0.0) == []


def test_find_windows_multiple_separate_windows():
    rows = [_row(0, 0.05), _row(1, -0.01), _row(2, 0.03), _row(3, -0.01)]
    windows = find_windows(rows, 0.0)
    assert len(windows) == 2


# --- grid_points_in: would a fixed-interval REST poller land inside it ---

def test_grid_points_zero_when_window_is_short_and_misaligned():
    # poll grid at t0=0, every 6s -> grid points at 0,6,12,18...
    # window [1, 4] contains none of them
    w = {"start_t": 1.0, "end_t": 4.0}
    assert grid_points_in(w, poll_s=6.0, t0=0.0) == 0


def test_grid_points_counts_every_grid_point_inside_a_long_window():
    # window [1, 20] contains grid points 6, 12, 18 -> 3
    w = {"start_t": 1.0, "end_t": 20.0}
    assert grid_points_in(w, poll_s=6.0, t0=0.0) == 3


def test_grid_points_counts_an_exact_boundary_hit():
    w = {"start_t": 6.0, "end_t": 6.0}
    assert grid_points_in(w, poll_s=6.0, t0=0.0) == 1


# --- build_games: groups by (date, away, home) across venue formats -----

def test_build_games_groups_kalshi_and_pm_records_for_the_same_game():
    records = [
        {"t": 1.0, "ticker": "KXMLBGAME-26SEP101940PITCWS-PIT",
         "yes_ask_c": 40, "yes_ask_qty": 100},
        {"t": 1.0, "ticker": "aec-mlb-pit-cws-2026-09-10:home",
         "yes_ask_c": 50, "yes_ask_qty": 200},
        {"t": 1.0, "ticker": "KXMLBGAME-26SEP111234SFSD-SF",  # a different game
         "yes_ask_c": 30, "yes_ask_qty": 10},
    ]
    games = build_games(records)
    assert set(games.keys()) == {("2026-09-10", "PIT", "CWS"),
                                 ("2026-09-11", "SF", "SD")}
    g = games[("2026-09-10", "PIT", "CWS")]
    assert g.kalshi_away == [(1.0, 40, 100)]
    assert g.pm_home == [(1.0, 50, 200)]


def test_build_games_keeps_a_team_pairs_repeat_series_separate():
    # same two teams, three different days -> three different games, not one
    records = [
        {"t": 1.0, "ticker": "KXMLBGAME-26SEP111845LAAWSH-LAA",
         "yes_ask_c": 42, "yes_ask_qty": 10},
        {"t": 2.0, "ticker": "KXMLBGAME-26SEP121605LAAWSH-LAA",
         "yes_ask_c": 93, "yes_ask_qty": 10},
    ]
    games = build_games(records)
    assert set(games.keys()) == {("2026-09-11", "LAA", "WSH"),
                                 ("2026-09-12", "LAA", "WSH")}


# --- analyze_game: end-to-end on one game -------------------------------

def test_analyze_game_reports_priced_rows_and_windows(monkeypatch):
    monkeypatch.setattr(config, "MIN_ARB_EDGE", 0.03)
    g = _Game("2026-09-10", "PIT", "CWS",
             kalshi_away=[(0.0, 40, 5000)], kalshi_home=[(0.0, 55, 5000)],
             pm_away=[(0.0, 42, 5000)], pm_home=[(0.0, 40, 5000)])
    # combo1: 0.40 (kalshi away) + 0.40 (pm home) = 0.80 cost, big raw edge
    out = analyze_game(g)
    assert out["priced_rows"] == 1
    assert out["best_edge_ever"] > 0.03
    assert len(out["windows"]) == 1
    assert out["windows"][0]["still_open"] is True


def test_analyze_game_with_no_joint_pricing_reports_zero_rows():
    g = _Game("2026-09-10", "PIT", "CWS", kalshi_away=[(0.0, 40, 100)])  # only one leg ever priced
    out = analyze_game(g)
    assert out["priced_rows"] == 0
    assert out["windows"] == []
