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


def test_placeable_needs_a_partner_from_another_game():
    a, same = pick(), pick(bkey="e1|y", player="Same Game")
    assert al.placeable([a, same]) == []                               # two entry picks, one game: can't build an entry
    b = pick(bkey="e2|x", event_id="e2", player="Bo Other", edge=0.05)
    assert len(al.placeable([a, same, b])) == 3
    s1 = pick(bkey="e3|s", event_id="e3", app="underdog", mult=1.9, be=pt.breakeven("underdog"))
    assert al.placeable([a, s1]) == [s1]                               # a lone entry pick doesn't count, a single does
    assert al.ready([s1]) and al.ready(al.placeable([a, b]))          # a lone single can go out on its own
    assert not al.ready(al.placeable([a]))


def test_message_lists_all_picks_and_the_best_entry():
    a, b = pick(), pick(bkey="e2|x", event_id="e2", player="Bo Other", edge=0.05)
    s1 = pick(bkey="e3|s", event_id="e3", app="underdog", player="Cy Single", mult=1.9, be=pt.breakeven("underdog"))
    txt = al.message([b, s1], [a, b, s1])
    assert txt.startswith("Underdog alert · 3 picks · $10 each")
    assert "2-PICK ENTRY\n• Bo Other" in txt and "• Al Player" in txt and "SINGLE\n• Cy Single" in txt and "pays 1.90x" in txt
    assert txt.count("NEW") == 2 and "MORE ENTRY PICKS" not in txt


def _setup(tmp_path, monkeypatch, picks):
    monkeypatch.setattr(bt, "DB", str(tmp_path / "t.db"))
    monkeypatch.setattr(al, "_schema", set())
    monkeypatch.setattr(pt, "_ready_schema", set())
    monkeypatch.setitem(al.RULE, "since", 0.0)
    sent = []
    monkeypatch.setattr(al.Alerts, "_send", staticmethod(lambda new, avail: sent.append(sorted(p["bkey"] for p in new))))
    monkeypatch.setattr(al.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    monkeypatch.setattr(pt.T, "now_picks", picks)
    monkeypatch.setattr(pt.T, "scan_ts", NOW)
    return sent


def test_lone_pick_waits_for_a_partner(tmp_path, monkeypatch):
    sent = _setup(tmp_path, monkeypatch, [pick(), pick(bkey="e3|z", event_id="e3", app="sleeper")])
    a = al.Alerts()
    assert a.step(NOW) == [] and sent == []                            # only one placeable pick: no alert yet
    pt.T.now_picks = [pick(), pick(bkey="e2|x", event_id="e2", player="Bo")]
    assert sorted(p["bkey"] for p in a.step(NOW + 5)) == ["e1|pts-A|underdog_std|20.5|over", "e2|x"]
    assert a.step(NOW + 10) == []                                     # never twice
    assert al.Alerts().step(NOW + 20) == []                           # survives a restart (read back from the table)
    with bt._lock:
        assert al.conn().execute("SELECT COUNT(*) FROM pick_alerts").fetchone()[0] == 2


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
