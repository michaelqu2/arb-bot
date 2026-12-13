import importlib

import pytest

from bot import bet_test as bt
from bot import pick_alert as al
from bot import pick_test as pt


def pick(**k):
    p = {"app": "underdog_std", "bkey": "e1|pts-A|underdog_std|20.5|over", "event_id": "e1", "league": "NBA", "game": "A @ B",
         "start": 10_000.0, "player": "Al Player", "stat": "points", "odd_id": "pts-A", "line": 20.5, "side": "over",
         "mult": 1.871, "be": pt.breakeven("underdog_std"), "p_best": 0.56, "p_exch": 0.56, "n_best": 3, "edge": 0.04,
         "flags": 0, "seen_s": 60, "detail": {"basis": None}}
    p.update(k)
    return p


NOW = 9_000.0


def test_rule_passes_a_clean_pick():
    assert al.qualifies(pick(), NOW)


@pytest.mark.parametrize("change", [
    {"app": "sleeper"},                       # Underdog only
    {"flags": 1},                             # a sharp-check flag
    {"start": NOW + 300},                     # starts within 10 min
    {"seen_s": 10},                           # flickering on the board
    {"mult": 2.3},                            # long shot (x2.2+ per pick vs the 3.5x 2-pick break-even)
    {"p_exch": None},                         # no exchange price
    {"p_exch": 0.53},                         # exchanges don't agree
    {"edge": 0.015},                          # under the 3+ books bar (2%)
    {"n_best": 1, "edge": 0.03},              # one book: bar is 4%
])
def test_rule_rejects(change):
    assert not al.qualifies(pick(**change), NOW)


def test_message_pairs_an_entry_pick_with_another_game():
    a, b = pick(), pick(bkey="e2|x", event_id="e2", player="Bo Other", edge=0.05)
    same = pick(bkey="e1|y", player="Same Game")
    txt = al.message([a], [a, b, same])
    assert "pair with: Bo Other" in txt and "Same Game" not in txt
    assert "no partner" in al.message([a], [a, same])


def test_step_alerts_once_and_saves(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "DB", str(tmp_path / "t.db"))
    monkeypatch.setattr(al, "_schema", set())
    monkeypatch.setattr(pt, "_ready_schema", set())
    monkeypatch.setitem(al.RULE, "since", 0.0)
    sent = []
    monkeypatch.setattr(al.Alerts, "_send", staticmethod(lambda new, std: sent.append([p["bkey"] for p in new])))
    monkeypatch.setattr(al.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    monkeypatch.setattr(pt.T, "now_picks", [pick(), pick(bkey="e3|z", event_id="e3", app="sleeper")])
    monkeypatch.setattr(pt.T, "scan_ts", NOW)
    a = al.Alerts()
    assert [p["bkey"] for p in a.step(NOW)] == ["e1|pts-A|underdog_std|20.5|over"]
    assert a.step(NOW + 5) == []                                      # never twice
    assert sent == [["e1|pts-A|underdog_std|20.5|over"]]
    assert al.Alerts().step(NOW + 10) == []                           # survives a restart (read back from the table)
    with bt._lock:
        n = al.conn().execute("SELECT COUNT(*) FROM pick_alerts").fetchone()[0]
    assert n == 1


def test_no_alerts_when_book_prices_are_old(monkeypatch):
    monkeypatch.setitem(al.RULE, "since", 0.0)
    monkeypatch.setattr(pt.T, "now_picks", [pick()])
    monkeypatch.setattr(pt.T, "scan_ts", NOW - 3600)                   # the Mac slept
    assert al.Alerts().step(NOW) == []


def test_switch_off(monkeypatch):
    monkeypatch.setenv("PICK_ALERTS", "0")
    assert not importlib.reload(al).enabled()
    monkeypatch.delenv("PICK_ALERTS")
    importlib.reload(al)


def test_no_alerts_while_underdog_board_silent(monkeypatch):
    from bot import pick_alert as pa, pickem_board as pb
    monkeypatch.setattr(pb.BOARD, "ok_ts", 1000.0)
    monkeypatch.setattr(pb.BOARD_STD, "ok_ts", 1000.0)
    assert not pa._board_down(1100.0)
    assert pa._board_down(1000.0 + pa.BOARD_MAX_SILENCE_S + 1)
    monkeypatch.setattr(pb.BOARD, "ok_ts", 0.0)
    monkeypatch.setattr(pb.BOARD_STD, "ok_ts", 0.0)
    assert not pa._board_down(5000.0)      # never loaded: other checks handle it
