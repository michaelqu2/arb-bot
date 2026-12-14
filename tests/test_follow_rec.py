import json

from bot import bet_test as bt
from bot import follow_rec as fr

NOW = 1_000_000.0


def row(ex=0.50, bk=0.50, line=20.5, mo=1.0, mu=1.0, book="underdog_std", quotes=None):
    return {"book": book, "event_id": "e1", "odd_id": "pts-A", "event": "A @ B", "league": "NBA", "player": "Al Player",
            "stat": "points", "start_ts": NOW + 7200, "line": line, "has_over": True, "has_under": True,
            "mult_over": mo, "mult_under": mu, "best_books": {"kalshi_bot": ex, "fanduel": bk, "draftkings": bk},
            "quotes": quotes or {}}


def test_detect_needs_agreement_then_an_exchange_move_with_the_app_unchanged():
    prev = {"ts": NOW - 60, "line": 20.5, "ex": 0.50, "bk": 0.51, "mult_over": 1.0, "mult_under": 1.0}
    rec = fr.detect(prev, row(ex=0.55), NOW)
    assert rec["side"] == "over" and abs(rec["exch_after"] - 0.55) < 1e-9 and abs(rec["books_before"] - 0.51) < 1e-9
    under = fr.detect(prev, row(ex=0.45), NOW)
    assert under["side"] == "under" and abs(under["exch_after"] - 0.55) < 1e-9
    assert fr.detect(prev, row(ex=0.52), NOW) is None                                    # too small
    assert fr.detect({**prev, "ex": 0.56}, row(ex=0.60), NOW) is None                   # didn't agree before
    assert fr.detect(prev, row(ex=0.55, line=21.5), NOW) is None                        # app changed its line
    assert fr.detect(prev, row(ex=0.55, mo=0.95), NOW) is None                          # app changed the payout
    assert fr.detect({**prev, "ts": NOW - 600}, row(ex=0.55), NOW) is None              # previous scan too old


def test_followed():
    rec = {"line": 20.5, "side": "over", "mult": 1.0}
    assert fr.followed(rec, {"line": 21.5, "mult": 1.0}) == "line"
    assert fr.followed(rec, {"line": 19.5, "mult": 1.0}) == "no"
    assert fr.followed(rec, {"line": 20.5, "mult": 0.9}) == "payout"
    assert fr.followed(rec, {"line": 20.5, "mult": 1.0}) == "no"
    assert fr.followed({**rec, "side": "under"}, {"line": 19.5, "mult": 1.0}) == "line"
    assert fr.followed(rec, None) is None


def test_step_records_a_move_and_takes_marks(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "DB", str(tmp_path / "t.db"))
    monkeypatch.setattr(fr, "_schema", set())
    monkeypatch.setattr(fr.threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda self: None})())
    r = fr.FollowRec()
    assert r.step([row(ex=0.50, bk=0.50)], NOW) == 0
    assert r.step([row(ex=0.56, bk=0.50)], NOW + 60) == 1
    assert r.step([row(ex=0.57, bk=0.50)], NOW + 120) == 0                              # same line+side: cooldown
    r.step([row(ex=0.57, bk=0.53, line=21.5, quotes={"fanduel": (20.5, 0.54), "kalshi_bot": (20.5, 0.57)})], NOW + 360, {"underdog_std"})
    with bt._lock:
        x = dict(fr.conn().execute("SELECT * FROM follows").fetchone())
    m = json.loads(x["marks"])
    assert m["300"]["line"] == 21.5 and m["60"]["line"] == 20.5 and abs(m["300"]["books"] - 0.54) < 1e-9
    assert fr.followed(x, m["300"]) == "line" and abs(x["close_p"] - 0.54) < 1e-9
    d = fr.report_data()
    assert d["n"] == 1 and d["apps"]["underdog_std"]["follow"][300]["line"] == 1 and d["apps"]["underdog_std"]["follow"][60]["line"] == 0
