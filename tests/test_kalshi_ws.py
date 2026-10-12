"""
Stream message routing and desync detection — the parts that run without a
network connection. The socket/reconnect loop itself is not unit-tested.
"""

import pytest

from bot.kalshi_ws import (
    KalshiOrderBookStream, _cents, _convert_level, _qty, _translate_book,
    _translate_delta,
)
from bot.kalshi_orderbook import SequenceGap


# --- wire-format translation ------------------------------------------

def test_cents_parses_a_dollar_string():
    assert _cents("0.4600") == 46
    assert _cents("0.0600") == 6


def test_cents_tolerates_an_already_cents_int():
    assert _cents(46) == 46  # legacy shape, if it ever appears


def test_qty_keeps_fractional_contracts_exact():
    assert _qty("5.00") == 5
    assert _qty("100446.8800") == 100446.88


def test_translate_delta_maps_the_real_field_names():
    raw = {"market_ticker": "T", "side": "yes",
          "price_dollars": "0.4650", "delta_fp": "12.00"}
    assert _translate_delta(raw) == {"side": "yes", "price": 46, "delta": 12}


def test_convert_level_handles_a_price_dollars_object():
    assert _convert_level({"price_dollars": "0.4600", "quantity_fp": "10.00"}) == [46, 10]


def test_convert_level_handles_a_legacy_pair():
    assert _convert_level([40, 100]) == [40, 100]


def test_translate_book_converts_both_sides():
    body = {"market_ticker": "T",
           "yes": [{"price_dollars": "0.40", "quantity_fp": "10.00"}],
           "no": [[58, 30]]}
    assert _translate_book(body) == {
        "market_ticker": "T", "yes": [[40, 10]], "no": [[58, 30]]}


def test_translate_book_matches_the_real_wire_shape():
    """
    Trimmed from the real first-snapshot message pasted live 2026-09-10
    (KXMLBGAME-26SEP101905COLNYY-COL): the real keys are yes_dollars_fp /
    no_dollars_fp with [price_string, qty_string] levels, not yes/no. Under
    the old (wrong) key names this silently produced an empty book instead
    of crashing - the dangerous kind of bug. Regression test for the fix.
    """
    real_snapshot_body = {
        "market_ticker": "KXMLBGAME-26SEP101905COLNYY-COL",
        "market_id": "33097b53-428d-41b7-af79-5aa324d3cfd4",
        "no_dollars_fp": [["0.0100", "44924.44"], ["0.0200", "1569.99"],
                         ["0.9900", "220404.76"]],
    }
    out = _translate_book(real_snapshot_body)
    assert out["yes"] == []  # no yes_dollars_fp key in this real message
    assert out["no"] == [[1, 44924.44], [2, 1569.99], [99, 220404.76]]


class _FakeKey:
    """Stand-in so the stream doesn't try to read a real private key file."""


def _stream(tickers, on_change=None):
    return KalshiOrderBookStream(tickers, on_change=on_change,
                                 private_key=_FakeKey())


def _snapshot(ticker, seq, sid=1, yes=None, no=None):
    return {"type": "orderbook_snapshot", "sid": sid, "seq": seq,
            "msg": {"market_ticker": ticker,
                    "yes": yes or [[40, 100]], "no": no or [[58, 30]]}}


def _delta(ticker, seq, sid=1, side="no", price=58, delta=5):
    """
    Builds the REAL wire shape confirmed live 2026-09-10 (price_dollars /
    delta_fp, not the price / delta the docs implied) — see
    test_delta_matches_the_real_wire_shape below for the exact captured
    message. `price` / `delta` here are still in convenient cents/contracts
    for test readability; they get dollar/fp-string-encoded like the wire.
    """
    return {"type": "orderbook_delta", "sid": sid, "seq": seq,
            "msg": {"market_ticker": ticker, "market_id": "mkt-1",
                    "side": side,
                    "price_dollars": f"{price / 100:.4f}",
                    "delta_fp": f"{delta:.2f}",
                    "ts": "2026-09-10T00:00:00Z", "ts_ms": 0}}


def test_snapshot_then_delta_updates_the_right_book():
    s = _stream(["A", "B"])
    s._handle(_snapshot("A", seq=1))
    s._handle(_delta("A", seq=2, delta=10))
    assert s.books["A"].no[58] == 40
    assert not s.books["B"].is_ready()


def test_two_markets_on_separate_sids_are_tracked_independently():
    s = _stream(["A", "B"])
    s._handle(_snapshot("A", seq=1, sid=1))
    s._handle(_snapshot("B", seq=1, sid=2))
    s._handle(_delta("A", seq=2, sid=1))
    s._handle(_delta("B", seq=2, sid=2))
    assert s.books["A"].no[58] == 35
    assert s.books["B"].no[58] == 35


def test_sequence_gap_on_a_sid_raises():
    s = _stream(["A"])
    s._handle(_snapshot("A", seq=1, sid=1))
    with pytest.raises(SequenceGap):
        s._handle(_delta("A", seq=3, sid=1))


def test_delta_routes_by_sid_when_the_body_omits_the_ticker():
    s = _stream(["A"])
    s._handle(_snapshot("A", seq=1, sid=7))
    m = _delta("A", seq=2, sid=7)
    del m["msg"]["market_ticker"]
    s._handle(m)
    assert s.books["A"].no[58] == 35


def test_delta_for_an_unwatched_ticker_is_ignored():
    s = _stream(["A"])
    s._handle(_snapshot("A", seq=1))
    s._handle(_delta("ZZZ", seq=2, sid=99))  # never subscribed


# --- trade channel, added 2026-09-14 ------------------------------------
# Real fills, not quote/book updates - the signal that tells a genuinely
# traded market apart from a resting quote nobody has touched (see
# bot/live_detector.py's _trade_freshness_notes docstring for the concrete
# 11-hour-stale case that motivated this).

def _trade(ticker, sid=5, seq=1, ts=1789378943.688):
    """Real shape confirmed live 2026-09-14 against wss://.../ws/v2."""
    return {"type": "trade", "sid": sid, "seq": seq,
            "msg": {"trade_id": "x", "market_ticker": ticker,
                    "yes_price_dollars": "0.1900", "no_price_dollars": "0.8100",
                    "count_fp": "2.00", "taker_side": "yes",
                    "taker_outcome_side": "yes", "taker_book_side": "bid",
                    "is_block_trade": False, "ts": int(ts), "ts_ms": int(ts * 1000)}}


def test_trade_message_sets_last_trade_ts_on_the_right_book(monkeypatch):
    s = _stream(["A", "B"])
    monkeypatch.setattr("time.time", lambda: 999.5)
    s._handle(_trade("A"))
    assert s.books["A"].last_trade_ts == 999.5
    assert s.books["B"].last_trade_ts is None


def test_trade_message_parses_yes_price_dollars_as_the_traded_price():
    """Added same day as the recency check: yes_price_dollars is this
    ticker's own yes-side traded price, directly comparable to a side's
    `.ask` - the field that lets a caller tell "traded recently" apart
    from "traded recently AT THIS PRICE"."""
    s = _stream(["A"])
    s._handle(_trade("A"))
    assert s.books["A"].last_trade_price == 0.19


def test_trade_message_fires_on_change_with_event_trade():
    seen = []
    s = _stream(["A"], on_change=lambda book, event: seen.append((book.market_ticker, event)))
    s._handle(_trade("A"))
    assert ("A", "trade") in seen


def test_trade_for_an_unwatched_ticker_is_ignored():
    s = _stream(["A"])
    s._handle(_trade("ZZZ"))  # never subscribed - must not raise or KeyError


def test_trade_channel_seq_is_independent_of_orderbook_delta_seq():
    """The trade channel's sid/seq is a SEPARATE counter from
    orderbook_delta's - confirmed live (both start at sid=1, seq=1
    independently). A trade message must never be checked against the
    orderbook's seq-gap tracking, or a perfectly normal trade stream would
    spuriously raise SequenceGap and kill the whole connection."""
    s = _stream(["A"])
    s._handle(_snapshot("A", seq=1, sid=1))
    s._handle(_delta("A", seq=2, sid=1))
    # trade channel restarts its own seq at 1 on a DIFFERENT sid - must not
    # be treated as a gap against the orderbook_delta sid's seq=2
    s._handle(_trade("A", sid=2, seq=1))
    s._handle(_trade("A", sid=2, seq=2))
    assert s.books["A"].last_trade_ts is not None
    assert s.books["A"].seq == 2  # orderbook seq untouched by trades
    assert s.books["A"].is_ready()


def test_on_change_fires_with_event_type_and_survives_a_raising_callback():
    seen = []
    def cb(book, event):
        seen.append((book.market_ticker, event))
        raise RuntimeError("callback blew up")
    s = _stream(["A"], on_change=cb)
    s._handle(_snapshot("A", seq=1))
    s._handle(_delta("A", seq=2))
    assert seen == [("A", "snapshot"), ("A", "delta")]


def test_fresh_snapshot_after_reconnect_clears_stale_sid_seq():
    s = _stream(["A"])
    s._handle(_snapshot("A", seq=5, sid=1))
    # simulate reconnect: stream clears its sid maps, server restarts seq
    s._seq_by_sid.clear()
    s._ticker_by_sid.clear()
    s._handle(_snapshot("A", seq=1, sid=1))
    s._handle(_delta("A", seq=2, sid=1))
    assert s.books["A"].seq == 2


def test_error_message_does_not_raise():
    s = _stream(["A"])
    s._handle({"type": "error", "msg": "unknown market_ticker"})


def test_delta_matches_the_real_wire_shape():
    """
    Exact message pasted from a live run (2026-09-10, PIT@CWS) that first
    revealed the docs were wrong: real deltas use price_dollars/delta_fp,
    not price/delta. Regression test for that fix.
    """
    real_delta = {
        "type": "orderbook_delta", "sid": 1, "seq": 971,
        "msg": {
            "market_ticker": "KXMLBGAME-26SEP101940PITCWS-CWS",
            "market_id": "dafda3d4-e7fb-42a6-8a92-bfa13984f589",
            "price_dollars": "0.0600", "delta_fp": "5.00", "side": "yes",
            "ts": "2026-09-11T01:50:17.872138Z", "ts_ms": 1789091417872,
        },
    }
    s = _stream(["KXMLBGAME-26SEP101940PITCWS-CWS"])
    s._handle(_snapshot("KXMLBGAME-26SEP101940PITCWS-CWS", seq=970,
                        yes=[[6, 10]], no=[[94, 5]]))
    s._handle(real_delta)
    book = s.books["KXMLBGAME-26SEP101940PITCWS-CWS"]
    assert book.yes[6] == 15   # 10 + 5 contracts at 6c, not a KeyError
    assert book.seq == 971


def test_unhandled_message_shape_is_logged_and_skipped_not_fatal(caplog):
    s = _stream(["A"])
    s._handle(_snapshot("A", seq=1))
    # a delta missing the fields _translate_delta needs
    bad = {"type": "orderbook_delta", "sid": 1, "seq": 2,
          "msg": {"market_ticker": "A", "side": "yes"}}
    s._handle(bad)  # must not raise
    assert s.books["A"].seq == 1  # untouched by the bad message
    assert "failed to handle message" in caplog.text



def test_fractional_deltas_leave_no_ghost_level():
    # 2026-10-11 live: rounding each delta to an int left phantom 1-lot top
    # levels (REST had none), making the opposite ask look cheaper than real.
    from bot.kalshi_orderbook import OrderBook
    b = OrderBook("T")
    b.apply_snapshot({"yes": [], "no": [[60, 3.0]]}, seq=1)
    for i, d in enumerate(["1.5", "-0.5", "-1.0"], start=2):
        b.apply_delta(_translate_delta({"side": "no", "price_dollars": "0.6800", "delta_fp": d}), seq=i)
    assert 68 not in b.no                      # old int rounding left {68: 1}
    assert b.yes_ask_cents() == 40             # from the real 60c NO bid, not a ghost at 68
