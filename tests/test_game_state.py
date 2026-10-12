"""bot.game_state + maker's break/game-calm guards (2026-10-11)."""
from types import SimpleNamespace

import pytest

from bot import arb_scanner, config, game_state, maker

FEE = arb_scanner.compute_mlb_fees


@pytest.mark.parametrize("period,expected", [
    ("HT", True), ("Halftime", True), ("End Q1", True), ("End 3rd", True),
    ("Mid 5th", True), ("End 7th", True), ("Break", True), ("SUS", True), ("S1", False),
    ("Q2", False), ("Top 5th", False), ("Bot 9th", False), ("S2", False),
    ("", False), (None, False), ("NS", False), ("Final", False),
])
def test_is_break_only_on_explicit_break_wording(period, expected):
    assert game_state.is_break(period) is expected


def test_poller_maps_market_slugs_and_goes_stale(tmp_path):
    now = [1000.0]
    g = game_state.GameStatePoller(str(tmp_path / "p.jsonl"), clock=lambda: now[0])
    g.ingest_events("nfl", [{"slug": "ev", "period": "HT", "live": True,
                             "markets": [{"slug": "m1"}, {"slug": "m2"}]}], now[0])
    assert g.in_break("m1") and g.in_break("m2") and not g.in_break("other")
    now[0] += game_state.STALE_S + 1
    assert not g.in_break("m1")                      # stale -> unknown -> no quote
    assert "HT" in (tmp_path / "p.jsonl").read_text()


def _side(ask, ref="x"):
    return SimpleNamespace(ask=ask, ask_size=50, ref=ref)


def _live(key="mlb|2026-10-11|SD@SF", k_away=0.42, p_home=0.53, slug="P-1"):
    matched = SimpleNamespace(
        game_key=key, flags=[],
        kalshi=SimpleNamespace(sides={"SD": _side(k_away, "K-SD"), "SF": _side(0.62, "K-SF")}),
        polymarket=SimpleNamespace(sides={"SD": _side(0.62, slug), "SF": _side(p_home, slug)}))
    live = SimpleNamespace(matched=matched, pm_slug=slug)
    live.exec_map = {"kalshi": {"SD": ("K-SD", "yes"), "SF": ("K-SF", "yes")},
                     "pm": {"SD": (slug, "long"), "SF": (slug, "short")}}
    return live


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(config, "MIN_ARB_EDGE", 0.03)
    monkeypatch.setattr(config, "ARB_MAX_SLIPPAGE_CENTS", 0)
    monkeypatch.setattr(config, "MAKER_MAX_GAP_CENTS", 2)
    monkeypatch.setattr(config, "MAKER_CONTRACTS", 5)
    monkeypatch.setattr(config, "MAX_TRADE_SIZE_DOLLARS", 10.0)
    monkeypatch.setattr(config, "MAKER_GAME_JUMP_CENTS", 2)
    monkeypatch.setattr(config, "MAKER_GAME_CALM_S", 10)


def test_group_of_ties_every_market_of_a_real_game_together():
    g = maker.MoveTracker.group_of
    assert g("nfltotal|2026-10-11|a@b|44.5") == g("nflspread|2026-10-11|a@b|b+3.5") == "2026-10-11|a@b"
    assert g("nfltotal|2026-10-11|a@b|44.5") != g("nfltotal|2026-10-11|c@d|44.5")


def test_game_calm_blocks_after_a_jump_in_a_sibling_market():
    tr = maker.MoveTracker()
    ml = _live(key="nfl|2026-10-11|a@b")
    total = _live(key="nfltotal|2026-10-11|a@b|44.5")
    for t in (100.0, 106.0):
        tr.observe(ml, t); tr.observe(total, t)
    assert maker.best_quote(ml, FEE, now=106, guard=tr.guard("game_calm", ml, 106, 5))
    total.matched.polymarket.sides["SF"].ask = 0.60           # sibling market jumps 7c
    tr.observe(total, 107.0)
    assert maker.best_quote(ml, FEE, now=108, guard=tr.guard("game_calm", ml, 108, 5)) is None
    assert maker.best_quote(ml, FEE, now=118, guard=tr.guard("game_calm", ml, 118, 5))


def test_break_only_quotes_only_during_a_known_break():
    now = [100.0]
    gs = game_state.GameStatePoller(None, clock=lambda: now[0])
    tr = maker.MoveTracker(game_state=gs)
    live = _live()
    tr.observe(live, 100.0); tr.observe(live, 106.0)
    now[0] = 106.0
    assert maker.best_quote(live, FEE, now=106, guard=tr.guard("break_only", live, 106, 5)) is None
    gs.ingest_events("mlb", [{"period": "Top 5th", "markets": [{"slug": "P-1"}]}], 106.0)
    assert maker.best_quote(live, FEE, now=106, guard=tr.guard("break_only", live, 106, 5)) is None
    gs.ingest_events("mlb", [{"period": "Mid 5th", "markets": [{"slug": "P-1"}]}], 106.0)
    assert maker.best_quote(live, FEE, now=106, guard=tr.guard("break_only", live, 106, 5))


def test_break_only_without_a_poller_never_quotes():
    tr, live = maker.MoveTracker(), _live()
    tr.observe(live, 100.0); tr.observe(live, 106.0)
    assert maker.best_quote(live, FEE, now=106, guard=tr.guard("break_only", live, 106, 5)) is None
