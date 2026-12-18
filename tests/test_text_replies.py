import json

from bot import bet_test as bt
from bot import entry
from bot import pick_alert as al
from bot import text_replies as tr

NOW = 1_000.0


def pk(i, app="underdog_std", ev=None, mult=1.871, start=5_000.0):
    return {"app": app, "bkey": f"k{i}", "event_id": ev or f"e{i}", "odd_id": f"pts-P{i}", "league": "NBA", "game": f"G{i}",
            "start": start, "player": f"Player {i}", "stat": "Points", "line": 20.5, "side": "over", "mult": mult,
            "be": 1.0, "p_best": 0.56, "edge": 0.04, "partner": None}


def test_parse():
    assert tr.parse("Used 1 2") == {"cmd": "used", "nums": [1, 2], "stake": None, "pay": None}
    assert tr.parse("used 1, 3 $20 x6") == {"cmd": "used", "nums": [1, 3], "stake": 20.0, "pay": 6.0}
    assert tr.parse("u 4")["nums"] == [4]
    assert tr.parse("undo") == {"cmd": "undo"} and tr.parse("SYNC") == {"cmd": "sync"} and tr.parse("?") == {"cmd": "help"}
    assert tr.parse("used")["cmd"] == "bad"
    assert tr.parse("lol nice") is None and tr.parse("") is None


def test_build_entry_and_singles():
    picks = [pk(1), pk(2), pk(3, app="underdog", mult=1.92)]
    ents, err = tr.build({"nums": [1, 2], "stake": None, "pay": None}, picks, NOW)
    assert err is None and len(ents) == 1 and ents[0]["app"] == "underdog_std" and abs(ents[0]["payout"] - 3.5) < 0.01
    assert ents[0]["legs"][0]["key"] == "e1|pts-P1" and ents[0]["stake"] == al.UNIT
    ents, err = tr.build({"nums": [3], "stake": 20.0, "pay": None}, picks, NOW)
    assert err is None and ents == [{"app": "underdog", "stake": 20.0, "payout": 1.92, "legs": ents[0]["legs"]}]
    ents, _ = tr.build({"nums": [1, 2, 3], "stake": None, "pay": 3.6}, picks, NOW)
    assert [e["app"] for e in ents] == ["underdog_std", "underdog"] and ents[0]["payout"] == 3.6


def test_build_refuses_bad_replies():
    picks = [pk(1), pk(2, ev="e1"), pk(3, start=NOW - 1)]
    assert "1-3" in tr.build({"nums": [7], "stake": None, "pay": None}, picks, NOW)[1]
    assert "needs at least one more" in tr.build({"nums": [1], "stake": None, "pay": None}, picks, NOW)[1]
    assert "same game" in tr.build({"nums": [1, 2], "stake": None, "pay": None}, picks, NOW)[1]
    assert "Already started" in tr.build({"nums": [1, 3], "stake": None, "pay": None}, picks, NOW)[1]


def test_body_text_reads_attributed_body():
    blob = b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+\x08used 1 2\x86"
    assert tr.body_text(None, blob) == "used 1 2"
    assert tr.body_text("hi", blob) == "hi" and tr.body_text(None, None) is None


def test_handle_logs_and_undoes(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "DB", str(tmp_path / "t.db"))
    monkeypatch.setattr(al, "_schema", set())
    monkeypatch.setattr(tr, "STATE", str(tmp_path / "s.json"))
    sent = []
    monkeypatch.setattr(al, "_imessage", lambda text, to=None: sent.append(text) or to)
    with bt._lock:
        c = al.conn()
        c.execute("INSERT INTO pick_alert_msgs (ts, picks) VALUES (?, ?)", (NOW - 60, json.dumps([pk(1), pk(2)])))
        c.commit()
    r = tr.Replies()
    r.handle("+15550001111", "used 1 2", NOW)
    assert sent[-1].startswith("Logged 2-pick entry $10")
    with bt._lock:
        assert entry.conn().execute("SELECT COUNT(*) FROM entries").fetchone()[0] == 1
    r.handle("+15550001111", "sync", NOW)
    assert "Logged by text today: 1" in sent[-1] and "1. Player 1" in sent[-1]
    r.handle("+15550001111", "undo", NOW)
    assert sent[-1].startswith("Removed")
    with bt._lock:
        assert entry.conn().execute("SELECT COUNT(*) FROM entries").fetchone()[0] == 0
    n = len(sent)
    r.handle("+15550001111", "thanks!", NOW)
    assert len(sent) == n                                   # ordinary texts are ignored


def test_bare_numbers_mean_used():
    assert tr.parse("1 3") == {"cmd": "used", "nums": [1, 3], "stake": None, "pay": None}
    assert tr.parse("1 3 $20")["stake"] == 20.0 and tr.parse("1,3")["nums"] == [1, 3]
    assert tr.parse("$20") is None and tr.parse("ok 1") is None and tr.parse("thanks") is None


def test_picks_command():
    from bot import text_replies as tr
    for t in ("picks", "List", " now "):
        assert tr.parse(t) == {"cmd": "picks"}


def test_old_texts_resynced_after_sleep_are_ignored():
    from bot import text_replies as tr
    now = 1797441227.0
    ns = lambda t: (t - tr._APPLE_EPOCH) * 1e9               # noqa: E731
    assert not tr.is_old(ns(now - 30), now)                  # a fresh reply
    assert tr.is_old(ns(now - 86400 * 3), now)               # an old "1 2" re-synced by iCloud
    assert tr.is_old(None, now)
    assert not tr.is_old(now - 30 - tr._APPLE_EPOCH, now)     # older macOS: seconds, not nanoseconds


def test_view_only_number_cannot_log(monkeypatch):
    monkeypatch.setattr(tr.al, "IMESSAGE_TO", ["+15550001111"])
    monkeypatch.setattr(tr.al, "VIEW_TO", ["+15550002222"])
    monkeypatch.setitem(tr.al.A.v, "long", "X\nPlaced? Reply \"1 2\"\n\"more\" details")
    r = tr.Replies.__new__(tr.Replies)
    r.state, sent = {}, []
    r._reply = lambda who, t: sent.append(t)
    r.handle("+15550002222", "1 2", 0.0)
    assert sent == [tr.VIEW_HELP] and "entries" not in r.state
    r.handle("+15550002222", "more", 0.0)
    assert "Placed" not in sent[-1] and sent[-1].startswith("X")


def test_reply_only_number_gets_picks(monkeypatch):
    monkeypatch.setattr(tr.al, "IMESSAGE_TO", ["+15550001111"])
    monkeypatch.setattr(tr.al, "VIEW_TO", [])
    monkeypatch.setattr(tr.al, "REPLY_TO", ["+15550003333"])
    monkeypatch.setattr(tr.al.A, "fresh_view", lambda now: "PICKS NOW\n1 X")
    r = tr.Replies.__new__(tr.Replies)
    r.state, sent = {}, []
    r._reply = lambda who, t: sent.append(t)
    r.handle("+15550003333", "picks", 0.0)
    r.handle("+15550003333", "1 2", 0.0)
    assert sent == ["PICKS NOW\n1 X", tr.VIEW_HELP] and "entries" not in r.state


def test_fillers_command(monkeypatch):
    assert tr.parse("fillers") == {"cmd": "fillers"} and tr.parse("F") == {"cmd": "fillers"}
    import time
    now = time.time()
    base = dict(app="underdog_std", stat="points", line=20.5, side="over", mult=1.0, be=1.0, p_best=0.55, p_exch=0.56,
                start=now + 4 * 3600, game="A@B", league="NBA", flags=[], seen_s=100)
    f1 = {**base, "bkey": "1", "event_id": "e1", "player": "Bo One", "odd_id": "a", "edge": 0.02}
    f2 = {**base, "bkey": "2", "event_id": "e1", "player": "Al Two", "odd_id": "b", "edge": 0.01}
    f3 = {**base, "bkey": "3", "event_id": "e2", "player": "Cy Three", "odd_id": "c", "edge": 0.005}
    monkeypatch.setattr(tr.al.A, "_why_skip", lambda now: "")
    monkeypatch.setattr(tr.al.A, "current", lambda now: setattr(tr.al.A, "fill_cur", [f1, f2, f3]))
    t = tr.al.A.fillers(now)
    assert "One O20.5" in t and "Three O20.5" in t and "Two O20.5" not in t   # best per game
    assert "exch 56%" in t
