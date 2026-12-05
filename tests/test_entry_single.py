"""Single Underdog picks (2026-12-04): one pick, app "underdog", saved and graded like an entry; entries still need 2+."""
import pytest

from bot import entry as en


def _leg(**k):
    return {"key": "e1|points-X_1_NBA-game-ou-over", "player": "X", "stat": "Points", "game": "A @ B", "line": 20.5,
            "side": "over", "mult": 1.9, "p": 0.56, "live": False, "start": 1.9e9, **k}


def test_single_underdog_pick_saves_and_grades():
    i = en.save({"app": "underdog", "stake": 10, "payout": 1.9, "product": 1.9, "legs": [_leg(start=1.0)]})["id"]
    ev = {"eventID": "e1", "odds": {"points-X_1_NBA-game-ou-over": {"score": 23}}}
    assert en.settle(now=1e6, fetch=lambda ids: [ev]) == 1
    r = next(e for e in en.placed()["entries"] if e["id"] == i)
    assert r["result"] == "won" and abs(r["won"] - 19.0) < 1e-9


def test_one_pick_entry_is_refused_for_other_apps():
    with pytest.raises(ValueError):
        en.save({"app": "underdog_std", "stake": 10, "payout": 3.5, "legs": [_leg()]})
