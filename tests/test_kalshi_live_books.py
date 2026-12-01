"""bot/kalshi_live_books.py: the arb bots' Kalshi stream feeding the +EV side."""
import pytest

from bot import kalshi_live_books as klb
from bot import owls_feed as of
from bot.kalshi_orderbook import OrderBook


def _book(yes_bids, no_bids):
    b = OrderBook("T")
    b.apply_snapshot({"yes": [[p, q] for p, q in yes_bids], "no": [[p, q] for p, q in no_bids]}, seq=1)
    return b


def test_ladders_match_the_rest_shape_and_invert_correctly():
    # YES bids 40c x10, 38c x5; NO bids 58c x7 -> buy YES at 0.42, buy NO at 0.60
    lad = klb.ladders_from_book(_book([(40, 10), (38, 5)], [(58, 7)]))
    assert lad == {"yes": [(0.42, 7.0)], "no": [(0.6, 10.0), (0.62, 5.0)]}
    assert klb.ladders_from_book(OrderBook("T")) is None            # no snapshot yet: not trusted


class _FakeLive:
    def __init__(self, lad): self.lad, self.wanted = lad, set()
    def want(self, tickers, now=None, starts=None): self.wanted |= set(tickers)
    def ladders(self, t): return self.lad.get(t)


def test_screener_uses_the_live_book_over_the_listing(monkeypatch):
    from bot import ev_screener as es
    from bot import kalshi_map
    ev = {"home_team": "Tampa Bay Buccaneers", "away_team": "Carolina Panthers", "commence_time": "2026-12-01T01:15:00Z",
          "eventId": "nfl:Carolina Panthers@Tampa Bay Buccaneers-20261201", "status": "scheduled",
          "bookmakers": [{"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [
              {"name": "Tampa Bay Buccaneers", "price": -180}, {"name": "Carolina Panthers", "price": 155}]}]}]}
    [e] = of.build_events("NFL", {"pinnacle": [ev]}, now=0)
    q = [{"event_id": e["eventID"], "odd_id": "points-home-game-ml-home", "line": None, "ref": "G", "side": "yes"}]
    monkeypatch.setattr(kalshi_map.KMAP, "quotes", lambda evs, now=None: q)
    monkeypatch.setattr(kalshi_map.KMAP, "markets", {"NFL": {"x": [{"ticker": "G", "yes_ask_dollars": "0.70"}]}})
    fake = _FakeLive({"G": {"yes": [(0.63, 50.0)], "no": [(0.38, 9.0)]}})
    monkeypatch.setattr(klb, "LIVE", fake)
    assert of.add_kalshi([e], now=1000) == 1
    k = e["odds"]["points-home-game-ml-home"]["byBookmaker"]["kalshi_bot"]
    assert 1 / es.american_to_decimal(k["odds"]) == pytest.approx(0.63, abs=1e-3)   # live, not the 0.70 listing
    assert k["lastUpdatedAt"].startswith("1970-01-01T00:16:40")                      # stamped now
    assert fake.wanted == {"G"}
    fake.lad = {}                                                                     # no live book -> listing
    [e2] = of.build_events("NFL", {"pinnacle": [ev]}, now=0)
    of.add_kalshi([e2], now=1000)
    assert 1 / es.american_to_decimal(e2["odds"]["points-home-game-ml-home"]["byBookmaker"]["kalshi_bot"]["odds"]) == \
        pytest.approx(0.70, abs=1e-3)


def test_depth_reads_prefer_the_live_book(monkeypatch):
    from bot import exchange_depth as xd
    monkeypatch.setattr(klb, "LIVE", _FakeLive({"T": {"yes": [(0.5, 3.0)], "no": []}}))
    monkeypatch.setattr(xd.requests, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("REST used")))
    assert xd._kalshi_fetch("T") == {"yes": [(0.5, 3.0)], "no": []}


class _FakeRun:
    made = []
    def __init__(self, tickers):
        self.tickers, self.started = set(tickers), 0.0
        _FakeRun.made.append(self)
    def stop(self): pass


def test_over_the_limit_the_latest_games_are_left_out_not_the_alphabet(monkeypatch):
    monkeypatch.setattr(klb, "ON", True)
    monkeypatch.setattr(klb, "_Run", _FakeRun)
    monkeypatch.setattr(klb, "MAX_TICKERS", 3)
    _FakeRun.made = []
    lb = klb.LiveBooks()
    lb.want(["A1", "A2", "A3"], 1000, {"A1": 9e9, "A2": 9e9, "A3": 9e9})          # one league: games next week
    lb.want(["Z1", "Z2"], 1200, {"Z1": 5000, "Z2": 5000})                          # another: tonight
    assert lb.cur.tickers == {"Z1", "Z2", "A1"} and lb.left_out == 2
    for t in range(1300, 2400, 60):                                                # the same asks again: no restarts
        lb.want(["A1", "A2", "A3"], t, {"A1": 9e9, "A2": 9e9, "A3": 9e9})
        lb.want(["Z1", "Z2"], t, {"Z1": 5000, "Z2": 5000})
    assert len(_FakeRun.made) == 2
    lb.want(["Z1", "Z2"], 2400 + klb.KEEP_S + 100, {"Z1": 5000, "Z2": 5000})       # nobody asks for A any more
    assert set(lb.asked) == {"Z1", "Z2"}
