"""
Tests for bot/polymarket_price_filter.py, added 2026-09-21 (Michael:
"lets fix this completely" - only fetch a Polymarket price for a market
that could plausibly match something on Kalshi or sharp data). Pure
logic tests: normalize_fn and the Polymarket client are both faked, no
real network/SDK calls.
"""

from dataclasses import dataclass

import pytest

from bot import polymarket_price_filter as ppf


@dataclass
class _FakeRecord:
    match_key: str
    ref: str


@dataclass
class _FakeReject:
    reason: str


class _FakeMarketsClient:
    def __init__(self):
        self.bbo_calls = []

    def bbo(self, slug):
        self.bbo_calls.append(slug)
        return {"marketData": {"longQuote": 0.42}}


@pytest.fixture(autouse=True)
def _fake_polymarket_client(monkeypatch, tmp_path):
    # bot/polymarket_client.py's _bbo() (called via fetch_bbo_batch())
    # checks module-level circuit-breaker state before every call - must
    # be isolated here the same way test_polymarket_client.py isolates
    # it, or a circuit tripped by an EARLIER test file in the same pytest
    # session silently makes every fetch in THIS file return {} without
    # ever calling the fake client at all.
    monkeypatch.setattr(ppf.polymarket_client, "_circuit_open_until", 0.0)
    monkeypatch.setattr(ppf.polymarket_client, "_CIRCUIT_FILE", str(tmp_path / "circuit.json"))
    monkeypatch.setattr(ppf.polymarket_client, "_last_request_ts", 0.0)
    # Cross-process pacing file (added 2026-09-21) - same isolation need
    # as _CIRCUIT_FILE above, see test_polymarket_client.py's identical
    # fixture comment for the real hang this caused once already.
    monkeypatch.setattr(ppf.polymarket_client, "_PACING_FILE", str(tmp_path / "pacing.json"))

    client = _FakeMarketsClient()
    fake_sdk_client = type("FakeClient", (), {"markets": client})()
    monkeypatch.setattr(ppf.polymarket_client, "_require_client", lambda: fake_sdk_client)
    return client


def _entry(slug, match_key):
    return {"event": {}, "market": {"slug": slug}, "bbo": {}, "_match_key": match_key}


def _normalize_fn(entry):
    """Fake normalize_polymarket_*(): the entry's own bbo dict determines
    whether this looks like a 'priced' or 'unpriced' call - mirrors how a
    real normalize function reads price data from entry['bbo']."""
    mk = entry["_match_key"]
    if mk == "reject-me":
        return None, _FakeReject("always rejects")
    return _FakeRecord(match_key=mk, ref=entry["market"]["slug"]), None


def test_only_fetches_prices_for_entries_matching_a_kalshi_record(_fake_polymarket_client):
    entries = [_entry("s1", "k1"), _entry("s2", "k2"), _entry("s3", "k3")]
    kalshi_records = [_FakeRecord(match_key="k1", ref="kalshi-1")]

    records, rejects = ppf.filter_and_price(entries, _normalize_fn, kalshi_records)

    assert len(records) == 1
    assert records[0].match_key == "k1"
    assert _fake_polymarket_client.bbo_calls == ["s1"]  # only the matching slug fetched
    assert rejects == []


def test_relevant_match_keys_also_keeps_polymarket_only_matches(_fake_polymarket_client):
    """The +EV case: a Polymarket market with real sharp coverage but NO
    Kalshi counterpart must still get priced - this is the whole point of
    threading sharp match_keys through, not just Kalshi's."""
    entries = [_entry("s1", "k1"), _entry("s2", "sharp-only")]
    kalshi_records = [_FakeRecord(match_key="k1", ref="kalshi-1")]

    records, rejects = ppf.filter_and_price(
        entries, _normalize_fn, kalshi_records, relevant_match_keys={"sharp-only"})

    assert {r.match_key for r in records} == {"k1", "sharp-only"}
    assert sorted(_fake_polymarket_client.bbo_calls) == ["s1", "s2"]


def test_a_market_matching_nothing_is_silently_skipped_not_rejected(_fake_polymarket_client):
    entries = [_entry("s1", "no-match-anywhere")]
    kalshi_records = [_FakeRecord(match_key="k1", ref="kalshi-1")]

    records, rejects = ppf.filter_and_price(entries, _normalize_fn, kalshi_records)

    assert records == []
    assert rejects == []  # not an error - just never priced
    assert _fake_polymarket_client.bbo_calls == []


def test_identity_only_rejects_are_still_reported(_fake_polymarket_client):
    """An entry that fails to normalize even at the METADATA-only stage
    (bad slug shape, unresolved team, etc) is a real reject, unrelated to
    pricing - must still surface."""
    entries = [_entry("s1", "reject-me")]
    kalshi_records = []

    records, rejects = ppf.filter_and_price(entries, _normalize_fn, kalshi_records)

    assert records == []
    assert len(rejects) == 1
    assert rejects[0].reason == "always rejects"
    assert _fake_polymarket_client.bbo_calls == []  # never even considered for pricing


def test_no_entries_no_kalshi_records_is_a_clean_no_op(_fake_polymarket_client):
    records, rejects = ppf.filter_and_price([], _normalize_fn, [])
    assert records == []
    assert rejects == []
    assert _fake_polymarket_client.bbo_calls == []


def test_market_key_parameter_supports_the_moneyline_shape(_fake_polymarket_client):
    """bot/cfb_ingest.py's normalize_polymarket_game() (and the NFL/MLB
    analogues) key the market object as 'moneyline', not 'market' - the
    one real shape inconsistency in this codebase's Polymarket entries."""
    entry = {"event": {}, "moneyline": {"slug": "s1"}, "bbo": {}, "_match_key": "k1"}
    kalshi_records = [_FakeRecord(match_key="k1", ref="kalshi-1")]

    def normalize_moneyline_fn(e):
        return _FakeRecord(match_key=e["_match_key"], ref=e["moneyline"]["slug"]), None

    records, rejects = ppf.filter_and_price(
        [entry], normalize_moneyline_fn, kalshi_records, market_key="moneyline")

    assert len(records) == 1
    assert _fake_polymarket_client.bbo_calls == ["s1"]


def test_final_records_reflect_the_real_fetched_price_not_the_placeholder(_fake_polymarket_client):
    """The re-normalize pass after fetching bbo must actually see the
    fetched price, not silently reuse the empty placeholder - verified
    here via a normalize_fn that reports whether bbo was populated."""
    calls = []

    def tracking_normalize_fn(entry):
        calls.append(bool(entry["bbo"]))
        return _FakeRecord(match_key="k1", ref=entry["market"]["slug"]), None

    entries = [_entry("s1", "k1")]
    kalshi_records = [_FakeRecord(match_key="k1", ref="kalshi-1")]

    ppf.filter_and_price(entries, tracking_normalize_fn, kalshi_records)

    # Called twice: once metadata-only (bbo empty), once with the real
    # fetched bbo attached (bbo populated).
    assert calls == [False, True]
