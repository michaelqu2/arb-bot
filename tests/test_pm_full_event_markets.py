"""polymarket_client's full-event fetch (2026-10-24): events.list() now
returns only a game's winner market; spreads/totals come from the full event."""
from datetime import datetime, timedelta, timezone

import pytest

from bot import polymarket_client as pc


def _event(slug="cfb-a-b-2026-10-24", hours=3, types=("football_team_full_game_winner",)):
    start = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    return {"slug": slug, "startTime": start,
            "markets": [{"slug": f"{slug}-m{i}", "sportsMarketType": t} for i, t in enumerate(types)]}


class _Client:
    def __init__(self, full=None, fail=False):
        self.calls, self.full, self.fail = 0, full, fail
        self.events = self

    def retrieve_by_slug(self, slug):
        self.calls += 1
        if self.fail:
            raise RuntimeError("boom")
        return {"event": {"slug": slug, "markets": self.full}}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    pc._event_detail_cache.clear()
    monkeypatch.setattr(pc, "_pace", lambda: None)
    monkeypatch.setattr(pc, "_shared_circuit_until", lambda: 0.0)
    monkeypatch.setattr(pc, "_circuit_open_until", 0.0)


def test_game_event_gets_its_spreads_and_is_cached():
    ev = _event()
    full = ev["markets"] + [{"slug": "sp", "sportsMarketType": "football_team_full_game_spread"}]
    c = _Client(full=full)
    out = pc._with_all_markets(c, ev)
    assert [m["slug"] for m in out["markets"]] == [ev["markets"][0]["slug"], "sp"]
    pc._with_all_markets(c, ev)
    assert c.calls == 1


def test_futures_and_far_off_events_are_left_alone():
    c = _Client(full=[])
    fut = _event(types=("futures",))
    far = _event(hours=24 * 5)
    assert pc._with_all_markets(c, fut) is fut
    assert pc._with_all_markets(c, far) is far
    assert c.calls == 0


def test_a_failed_fetch_keeps_the_winner_market():
    ev = _event()
    assert pc._with_all_markets(_Client(fail=True), ev)["markets"] == ev["markets"]


def test_a_full_event_missing_the_listed_market_is_not_trusted():
    ev = _event()
    c = _Client(full=[{"slug": "other", "sportsMarketType": "football_team_full_game_spread"}])
    assert pc._with_all_markets(c, ev)["markets"] == ev["markets"]
    assert pc._event_detail_cache == {}


def test_off_by_default(monkeypatch):
    ev = _event()

    class _L(_Client):
        def list(self, params):
            return {"events": [ev]}
    monkeypatch.setattr(pc, "_full_event_markets_enabled", False)
    c = _L(full=ev["markets"] + [{"slug": "sp", "sportsMarketType": "x_spread"}])
    pc._events_cache.pop("t-off", None)
    assert pc._events_list(c, {}, cache_key="t-off") == [ev]
    assert c.calls == 0
