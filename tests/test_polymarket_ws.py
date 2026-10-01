"""
Polymarket US WS capture tool — only the offline parts: missing-credential
handling and slug extraction. The raw stream itself needs a live Ed25519
key and is not unit-tested.
"""

import pytest

from bot import polymarket_ws
from bot.polymarket_ws import PolymarketCredentialsError, PolymarketOrderBookStream


def test_markets_ws_without_creds_raises_a_clear_error(monkeypatch):
    monkeypatch.setattr("bot.config.POLYMARKET_US_KEY_ID", "")
    monkeypatch.setattr("bot.config.POLYMARKET_US_SECRET_KEY", "")
    with pytest.raises(PolymarketCredentialsError, match="polymarket.us/developer"):
        polymarket_ws._markets_ws()


def test_slug_extraction_skips_games_with_no_moneyline(monkeypatch):
    fake_games = [
        {"moneyline": {"slug": "aec-mlb-nyy-bos-2026-09-10"}},
        {"moneyline": None},
        {},
        {"moneyline": {"slug": "aec-mlb-lad-sf-2026-09-10"}},
        {"moneyline": {"slug": "aec-mlb-nyy-bos-2026-09-10"}},  # dupe
    ]
    monkeypatch.setattr("bot.polymarket_client.list_mlb_games",
                        lambda *a, **k: fake_games)
    assert polymarket_ws._mlb_moneyline_slugs() == [
        "aec-mlb-lad-sf-2026-09-10", "aec-mlb-nyy-bos-2026-09-10"]


_MARKET_DATA_MSG = {
    "requestId": "x",
    "subscriptionType": "SUBSCRIPTION_TYPE_MARKET_DATA",
    "marketData": {
        "marketSlug": "aec-mlb-bal-tor-2026-09-11",
        "bids": [{"px": {"value": "0.4600"}, "qty": "100.0"}],
        "offers": [{"px": {"value": "0.4650"}, "qty": "50.0"}],
        "state": "MARKET_STATE_OPEN",
    },
}


def test_stream_updates_the_right_books_book():
    s = PolymarketOrderBookStream(["aec-mlb-bal-tor-2026-09-11", "other-slug"])
    s.handle_message(_MARKET_DATA_MSG)
    assert s.books["aec-mlb-bal-tor-2026-09-11"].long_ask() == (0.465, 50.0)
    assert not s.books["other-slug"].is_ready()


def test_stream_ignores_messages_for_unwatched_slugs():
    s = PolymarketOrderBookStream(["aec-mlb-bal-tor-2026-09-11"])
    msg = {"marketData": {**_MARKET_DATA_MSG["marketData"],
                          "marketSlug": "not-subscribed"}}
    s.handle_message(msg)  # should not raise
    assert not s.books["aec-mlb-bal-tor-2026-09-11"].is_ready()


def test_stream_ignores_non_market_data_messages():
    s = PolymarketOrderBookStream(["aec-mlb-bal-tor-2026-09-11"])
    s.handle_message({"heartbeat": {}})
    assert not s.books["aec-mlb-bal-tor-2026-09-11"].is_ready()


def test_on_change_fires_and_survives_a_raising_callback():
    seen = []
    def cb(book):
        seen.append(book.market_slug)
        raise RuntimeError("boom")
    s = PolymarketOrderBookStream(["aec-mlb-bal-tor-2026-09-11"], on_change=cb)
    s.handle_message(_MARKET_DATA_MSG)  # must not raise despite the callback
    assert seen == ["aec-mlb-bal-tor-2026-09-11"]
