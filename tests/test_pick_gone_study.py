from bot import pick_gone_study as gs


def test_kind():
    assert gs.kind("books moved, no edge now: edge +4% → -1%") == "books"
    assert gs.kind("edge +4.0% → +1.0% (bar 2%)") == "books"
    assert gs.kind("line moved 20.5 → 21.5") == "app" and gs.kind("pays less 1.9x → 1.8x") == "app"
    assert gs.kind(None) is None


def test_study_groups():
    base = dict(app="underdog", n_books=3, edge=0.04, p_exch=0.56, mult=1.9, be=1.0, ts=0.0, start=7200.0, league="NBA",
                basis="3+", rule="main", p=0.55)
    rows = [{**base, "bkey": "a", "n_fresh": 0, "kind": "books", "mins": 3.0, "result": "loss"},
            {**base, "bkey": "b", "n_fresh": 3, "kind": None, "mins": None, "result": "win"},
            {**base, "bkey": "c", "n_fresh": 1, "kind": "app", "mins": 9.0, "result": None}]
    d = gs.study(rows)
    f = d["groups"]["books updated <5 min"]
    assert f["0-1"]["n"] == 2 and f["0-1"]["books"] == 1 and f["0-1"]["mins_med"] == 3.0
    assert f["2+"]["won"] == 1 and abs(f["2+"]["profit"] - 0.9) < 1e-9
    assert d["fate"]["books"]["n"] == 1 and d["fate"]["stayed"]["n"] == 1 and d["fate"]["app"]["n"] == 1
