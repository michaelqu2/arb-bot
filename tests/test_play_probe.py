from bot import play_probe as pp


def test_ticker_match_uses_aliases_and_both_teams():
    tickers = ["KXNBAGAME-26OCT21UTAMEM-MEM", "KXNBAGAME-26OCT21UTAMEM-UTA",
               "KXNBAGAME-26OCT21ATLORL-ORL", "KXNBAGAME-26OCT21ATLORL-ATL"]
    rec = {"sport": "nba", "away": "UTAH", "home": "MEM"}
    assert pp.kalshi_ticker_for(rec, tickers) == "KXNBAGAME-26OCT21UTAMEM-MEM"
    assert pp.kalshi_ticker_for({"sport": "nba", "away": "BOS", "home": "MEM"}, tickers) is None


def _ticks(tk, rows):
    return [{"ticker": tk, "ts": int(t * 1000), "ask": a, "bid": b} for t, a, b in rows]


def test_lead_positive_when_feed_is_first_and_negative_when_kalshi_is():
    tk = "KXMLBGAME-26OCT232000TBMIL-MIL"
    ticks = _ticks(tk, [(900, 51, 49), (1003, 61, 59)])          # moves 3s after t=1000
    score = {"t": 1000.0, "sport": "mlb", "away": "TB", "home": "MIL", "old": [0, 0], "new": [0, 1]}
    (r,) = pp.lead_times([score], ticks)
    assert r["lead_s"] == 3.0                                     # feed was 3s ahead
    ticks2 = _ticks(tk, [(900, 51, 49), (996, 61, 59)])          # Kalshi moved 4s before
    (r2,) = pp.lead_times([score], ticks2)
    assert r2["lead_s"] == -4.0


def test_small_moves_and_missing_markets_are_reported_not_guessed():
    tk = "KXMLBGAME-26OCT232000TBMIL-MIL"
    score = {"t": 1000.0, "sport": "mlb", "away": "TB", "home": "MIL", "old": [0, 0], "new": [0, 1]}
    (r,) = pp.lead_times([score], _ticks(tk, [(900, 51, 49), (1002, 52, 50)]))
    assert r["lead_s"] is None and r["why"] == "price didn't move"
    (r2,) = pp.lead_times([dict(score, home="NYY")], _ticks(tk, [(900, 51, 49)]))
    assert r2["why"] == "no matching Kalshi market"


def test_observe_logs_only_changes(monkeypatch):
    logged = []
    monkeypatch.setattr(pp, "_append", lambda kind, rec: logged.append(rec))
    p = pp.ScorePoller(session=object(), now=lambda: 1000.0)
    row = ("nba", "ATL", "ORL")
    assert p.observe([(*row, (0, 0), "12:00", 1)]) == []          # first sight: baseline only
    assert p.observe([(*row, (0, 0), "11:40", 1)]) == []          # no change
    (rec,) = p.observe([(*row, (2, 0), "11:20", 1)])
    assert rec["old"] == [0, 0] and rec["new"] == [2, 0] and logged == [rec]


def test_same_teams_on_two_days_picks_the_plays_date():
    # World Series games 1 and 2 were both TB@MIL; a run at 00:30 UTC Oct 24
    # is 8:30pm ET Oct 23 -> game 1's ticker
    tickers = ["KXMLBGAME-26OCT232000TBMIL-MIL", "KXMLBGAME-26OCT242000TBMIL-MIL"]
    rec = {"sport": "mlb", "away": "TB", "home": "MIL", "t": 1792801847.0}
    assert pp.kalshi_ticker_for(rec, tickers) == "KXMLBGAME-26OCT232000TBMIL-MIL"
