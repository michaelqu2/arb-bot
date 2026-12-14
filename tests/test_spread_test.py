import json

from bot import bet_test as bt
from bot import spread_test as st

NOW = 1_000_000.0


def entry(books, line=-3.5, alts=None):
    return {"byBookmaker": {b: {"odds": o, "spread": line} for b, o in books.items()}, "alts": alts or {}}


def test_book_chances_exact_number_main_and_alternates():
    a = entry({"fanduel": "-110", "draftkings": "-120", "kalshi_bot": "-200", "betmgm": "-110"}, -3.5)
    b = entry({"fanduel": "-110", "draftkings": "+100", "kalshi_bot": "+150"}, 3.5)
    a["byBookmaker"]["betmgm"]["spread"] = -4.5                                  # a different number: left out
    ch = st.book_chances(a, b, -3.5)
    assert set(ch) == {"fanduel", "draftkings"} and abs(ch["fanduel"] - 0.5) < 1e-9 and ch["draftkings"] > 0.5
    alt = entry({}, -3.5, {"pinnacle": [[-6.5, "+150", "-180"], [-3.5, "-105", "-105"]]})
    assert set(st.book_chances(alt, entry({}, 3.5), -6.5)) == {"pinnacle"}


def test_mid_of_live_then_listing():
    lad = {"yes": [(0.72, 10)], "no": [(0.30, 5)]}
    mid, ask = st.mid_of(lad, None, "yes")
    assert abs(mid - 0.71) < 1e-9 and ask == 0.72
    mid, ask = st.mid_of(None, {"yes_ask_dollars": "0.72", "no_ask_dollars": "0.30"}, "no")
    assert abs(mid - 0.29) < 1e-9 and ask == 0.30
    assert st.mid_of({"yes": [], "no": [(0.3, 1)]}, None, "yes")[0] is None


def leg(**k):
    x = {"edge": 0.03, "n_books": 3, "p_exch": 0.74, "mid": 0.70, "books": {"draftkings": 0.70}, "spread": 0.05}
    x.update(k)
    return x


def test_passes_like_pickem():
    assert st.passes(leg()) == ["all", "bar", "bar_exch", "b3", "broad"]
    assert "bar" not in st.passes(leg(n_books=2))                               # 1-2 books need 4%
    assert "broad" in st.passes(leg(n_books=2, p_exch=None, books={"draftkings": 0.72}))
    assert "broad" not in st.passes(leg(n_books=2, p_exch=None, books={"draftkings": 0.70}))
    assert st.passes(leg(edge=0.01)) == ["all"]


def row(t, ev, side="yes", edge=0.03, mid=0.7):
    return {"ticker": t, "side": side, "event_id": ev, "odd_id": "points-home-game-sp-home", "league": "NBA", "game": "A @ B",
            "team": "B", "line": -3.5, "start": NOW + 7200, "mid": mid, "ask": mid + 0.01, "p": mid * (1 + edge), "n_books": 3,
            "n_sharp": 1, "p_exch": None, "n_exch": 0, "spread": 0.02, "edge": edge, "books": {"fanduel": mid * (1 + edge)}}


def test_record_follow_and_settle(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "DB", str(tmp_path / "t.db"))
    monkeypatch.setattr(st, "_schema", set())
    monkeypatch.setattr(st.threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda self: None})())
    t = st.SpreadTest()
    assert t.record([row("K1", "e1", edge=0.01), row("K2", "e2", edge=-0.02)], NOW) == 1      # only 0%+ legs
    assert t.record([row("K1", "e1", edge=0.03), row("K2", "e2", edge=0.05)], NOW + 60) == 1
    t.record([row("K1", "e1", edge=0.03, mid=0.74)], NOW + 120)
    t.record([], NOW + 7300)                                                     # started: closed
    with bt._lock:
        r = {x["ticker"]: dict(x) for x in st.conn().execute("SELECT * FROM spread_legs")}
    p = json.loads(r["K1"]["passes"])
    assert set(p) == {"all", "bar", "b3", "broad"} and p["all"]["ts"] == NOW and p["bar"]["ts"] == NOW + 60
    assert r["K1"]["close_mid"] == 0.74 and r["K1"]["close_done"] == 1
    n = st.settle(NOW + 20000, get=lambda tk: {"result": "yes" if tk == "K1" else "no"})
    assert n == 2
    with bt._lock:
        res = dict(st.conn().execute("SELECT ticker, result FROM spread_legs").fetchall())
    assert res == {"K1": "win", "K2": "loss"}
    d = st.report_data()
    assert d["filters"]["bar"]["n"] == 2 and d["filters"]["bar"]["graded"] == 2


def test_combos_use_different_games():
    legs = [{"event_id": f"e{i}", "start": NOW, "result": "win", "mid0": 0.7, "p0": 0.75, "close_p": 0.75} for i in range(4)]
    c = st.combos(legs, 3, n=200)
    assert c["n"] == 200 and c["actual"] > 0 and abs(c["ev"] - (0.75 ** 3 / (0.343 * 1.03 * (1 + 0.07 * (1 - 0.343 * 1.03))) - 1)) < 0.01
    assert st.combos(legs, 6) is None
