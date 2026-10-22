"""bot/account_sync.py - fixtures mirror real Kalshi / Polymarket US records
pulled 2026-10-13 (trimmed to the fields the code reads)."""

import pytest

from bot import account_sync as a, db


# --- Kalshi ------------------------------------------------------------------

def _kfill(fill_id, book_side, count, yes_px, *, action="buy", order_id="o1",
           ticker="KXNFLSPREAD-26OCT12BUFLAR-BUF4", fee="0.01", t="2026-10-12T03:00:00Z"):
    return {"fill_id": fill_id, "book_side": book_side, "action": action,
            "side": "yes" if book_side == "bid" else "no", "count_fp": str(count),
            "yes_price_dollars": f"{yes_px:.4f}", "no_price_dollars": f"{1 - yes_px:.4f}",
            "ticker": ticker, "fee_cost": fee, "order_id": order_id, "created_time": t}


def test_kalshi_bid_fill_buys_yes_at_the_yes_price():
    row = a.normalize_kalshi_fill(_kfill("f1", "bid", 2, 0.13), {}, {})
    assert (row["contract"], row["action"], row["qty"], row["price"]) == ("yes", "buy", 2.0, 0.13)


def test_kalshi_ask_fill_labelled_sell_is_an_acquisition_of_no():
    # Real shape: action "sell", side "no", book_side "ask" - Kalshi's own
    # settlement record showed this as HOLDING one NO at the no price.
    row = a.normalize_kalshi_fill(_kfill("f2", "ask", 1, 0.10, action="sell"), {}, {})
    assert (row["contract"], row["action"]) == ("no", "buy")
    assert row["price"] == pytest.approx(0.90)


@pytest.mark.parametrize("cid,count,expected", [
    ("c8b6a464-729c-444e-9aa6-27165c69c1aa", 1, "bot"),
    ("mk-c8b6a464-729c-444e-9aa6-27165c69c1aa", 1, "bot"),
    ("", 23.67, "manual"),
    ("something-else", 1, "unknown"),
])
def test_kalshi_origin_from_client_order_id(cid, count, expected):
    f = _kfill("f", "bid", count, 0.5, order_id="o9")
    assert a.kalshi_origin(f, {"o9": cid}) == expected


def test_kalshi_origin_without_the_order_falls_back_to_fractional_count():
    assert a.kalshi_origin(_kfill("f", "bid", 94.26, 0.5, order_id="gone"), {}) == "manual"
    assert a.kalshi_origin(_kfill("f", "bid", 3, 0.5, order_id="gone"), {}) == "unknown"


def _row(**kw):
    base = {"venue": "kalshi", "event": "E", "title": "Buffalo wins by over 3.5",
            "fee": 0.0, "origin": "bot", "order_id": None, "market": "M1"}
    base.update(kw)
    return base


def test_kalshi_yes_plus_no_pair_pays_a_dollar_even_unsettled():
    fills = [_row(fill_id="1", ts=1, contract="yes", action="buy", qty=1, price=0.13, fee=0.01),
             _row(fill_id="2", ts=2, contract="no", action="buy", qty=1, price=0.85, fee=0.01)]
    [r] = a.build_ledger(fills, [])
    assert r["status"] == "closed"
    assert r["pnl"] == pytest.approx(1 - 0.13 - 0.85 - 0.02)


def test_kalshi_settlement_pays_only_the_unpaired_contracts():
    # Real KXNFLPASSATT shape: 37.01 YES + 80.99 NO, result yes, revenue 0.
    fills = [_row(fill_id="1", ts=1, contract="yes", action="buy", qty=37.01, price=0.55),
             _row(fill_id="2", ts=2, contract="no", action="buy", qty=80.99, price=0.46)]
    setl = [{"venue": "kalshi", "market": "M1", "ts": 9, "result": "yes", "payout": 0.0}]
    [r] = a.build_ledger(fills, setl)
    assert r["status"] == "settled"
    assert r["proceeds"] == pytest.approx(37.01)          # the pairs
    assert r["pnl"] == pytest.approx(37.01 - 37.01 * 0.55 - 80.99 * 0.46)
    assert r["result"] == "loss" and not r["single_side"]


def test_kalshi_open_position():
    fills = [_row(fill_id="1", ts=1, contract="no", action="buy", qty=61.54, price=0.47, fee=0.5)]
    [r] = a.build_ledger(fills, [])
    assert r["status"] == "open" and r["pnl"] is None and r["result"] is None
    assert r["open_qty"] == pytest.approx(61.54)
    assert r["at_risk"] == pytest.approx(61.54 * 0.47 + 0.5)
    assert r["label"].startswith("NOT ")


def test_kalshi_settlement_normalizes_revenue_cents():
    s = a.normalize_kalshi_settlement({"ticker": "T", "settled_time": "2026-10-13T03:15:54.59801Z",
                                       "market_result": "yes", "revenue": 7197})
    assert s["payout"] == pytest.approx(71.97)


# --- Polymarket US -----------------------------------------------------------

def _pm_trade(intent, price, shares, *, aggressor=True, indicator="MANUAL", fee="0.10",
              slug="aec-wta-liszaa-matjor-2026-10-12"):
    me = {"id": "EX1", "lastShares": str(shares), "transactTime": "2026-10-13T09:35:25.297629639Z",
          "commissionNotionalCollected": {"value": fee},
          "order": {"id": "O1", "intent": intent, "manualOrderIndicator": f"MANUAL_ORDER_INDICATOR_{indicator}",
                    "marketMetadata": {"title": "Lisa Zaar vs. Matilde Jorge", "outcome": "Lisa Zaar",
                                       "eventSlug": "wta-liszaa-matjor-2026-10-12"}}}
    other = {"id": "EX2", "lastShares": str(shares), "commissionNotionalCollected": {"value": "-0.17"},
             "order": {"id": "O2", "intent": "ORDER_INTENT_UNDEFINED"}}
    t = {"id": "T1", "marketSlug": slug, "price": {"value": str(price)}, "isAggressor": aggressor,
         "aggressorExecution": me if aggressor else other,
         "passiveExecution": other if aggressor else me}
    return {"type": "ACTIVITY_TYPE_TRADE", "trade": t}


def test_pm_buy_long_uses_the_trade_price():
    kind, row = a.normalize_pm_activity(_pm_trade("ORDER_INTENT_BUY_LONG", 0.64, 59.59))
    assert kind == "fill"
    assert (row["contract"], row["action"], row["price"], row["origin"]) == ("long", "buy", 0.64, "manual")
    assert row["fee"] == pytest.approx(0.10)
    assert row["title"] == "Lisa Zaar (Lisa Zaar vs. Matilde Jorge)"


def test_pm_short_price_is_one_minus_the_long_price():
    _, row = a.normalize_pm_activity(_pm_trade("ORDER_INTENT_BUY_SHORT", 0.53, 1, indicator="AUTOMATIC"))
    assert row["contract"] == "short" and row["price"] == pytest.approx(0.47)
    assert row["origin"] == "bot"


def test_pm_passive_fill_reads_my_execution_not_the_counterparty():
    _, row = a.normalize_pm_activity(_pm_trade("ORDER_INTENT_SELL_LONG", 0.60, 5, aggressor=False))
    assert row["fill_id"] == "EX1" and row["action"] == "sell"


def test_pm_resolution_payout_is_cash_value():
    act = {"type": "ACTIVITY_TYPE_POSITION_RESOLUTION", "positionResolution": {
        "marketSlug": "asc-nfl-ind-was-2026-10-04-neg-3pt5", "side": "POSITION_RESOLUTION_SIDE_LONG",
        "updateTime": "2026-10-05T01:00:00Z",
        "beforePosition": {"netPositionDecimal": "31.43", "cashValue": {"value": "31.43"},
                           "realized": {"value": "0.0000"}},  # realized is wrong - ignored
        "afterPosition": {"realized": {"value": "0.0000"}}}}
    kind, row = a.normalize_pm_activity(act)
    assert kind == "settlement" and row["payout"] == pytest.approx(31.43) and row["result"] == "long"


@pytest.mark.parametrize("typ,kind", [("ACTIVITY_TYPE_ACCOUNT_DEPOSIT", "deposit"),
                                      ("ACTIVITY_TYPE_ACCOUNT_WITHDRAWAL", "withdrawal"),
                                      ("ACTIVITY_TYPE_REFERRAL_BONUS", "bonus")])
def test_pm_cash_activities(typ, kind):
    act = {"type": typ, "accountBalanceChange": {
        "transactionId": "X1", "status": "ACCOUNT_BALANCE_CHANGE_STATUS_COMPLETED",
        "amount": {"value": "50"}, "createTime": "2026-10-12T21:33:42Z"}}
    got, row = a.normalize_pm_activity(act)
    assert got == "cash" and row["kind"] == kind and row["amount"] == 50 and row["status"] == "completed"


def _pmrow(**kw):
    base = {"venue": "polymarket_us", "event": None, "title": "Spurs", "fee": 0.0,
            "origin": "manual", "order_id": None, "market": "aec-nba-ny-sa-2026-06-03"}
    base.update(kw)
    return base


def test_pm_sold_back_position_is_closed_with_realized_pnl():
    fills = [_pmrow(fill_id="1", ts=1, contract="short", action="buy", qty=1, price=0.47, fee=0.01),
             _pmrow(fill_id="2", ts=2, contract="short", action="sell", qty=1, price=0.45, fee=0.02)]
    [r] = a.build_ledger(fills, [])
    assert r["status"] == "closed" and r["pnl"] == pytest.approx(-0.05)


def test_pm_resolved_win_and_loss():
    win = [_pmrow(fill_id="1", ts=1, contract="long", action="buy", qty=10, price=0.4, market="A")]
    loss = [_pmrow(fill_id="2", ts=1, contract="short", action="buy", qty=10, price=0.6, market="B")]
    setl = [{"venue": "polymarket_us", "market": "A", "ts": 5, "result": "long", "payout": 10.0},
            {"venue": "polymarket_us", "market": "B", "ts": 6, "result": "long", "payout": 0.0}]
    rows = {r["market"]: r for r in a.build_ledger(win + loss, setl)}
    assert rows["A"]["pnl"] == pytest.approx(6.0) and rows["A"]["result"] == "win"
    assert rows["B"]["pnl"] == pytest.approx(-6.0) and rows["B"]["label"] == "Spurs"   # Polymarket names the side bought


# --- classification ----------------------------------------------------------

@pytest.mark.parametrize("venue,market,expected", [
    ("kalshi", "KXNCAAFSPREAD-26OCT17PSUMICH-MICH10", ("CFB", "spread")),
    ("kalshi", "KXNFLTEAMTOTAL-26OCT12BUFLAR-LAR36", ("NFL", "team total")),
    ("kalshi", "KXNFLTOTAL-26OCT12BUFLAR-45", ("NFL", "total")),
    ("kalshi", "KXMLBGAME-26OCT122000CLETB-CLE", ("MLB", "moneyline")),
    ("kalshi", "KXNFL1H-26SEP14DENKC-KC", ("NFL", "moneyline")),
    ("kalshi", "KXATPCHALLENGERMATCH-26OCT13GIUSEA-SEA", ("Tennis", "moneyline")),
    ("kalshi", "KXNFLTD-26OCT11X-Y", ("NFL", "player prop")),
    ("kalshi", "KXMLBEXTRAS-26OCT12X-Y", ("MLB", "game prop")),
    ("kalshi", "KXWNBASPREAD-26SEP01X-Y", ("WNBA", "spread")),
    ("kalshi", "KXLIGAMXSPREAD-26AUG28NCXCRA-CRA2", ("Soccer", "spread")),
    ("polymarket_us", "aec-nfl-car-phi-2026-10-18", ("NFL", "moneyline")),
    ("polymarket_us", "asc-wta-marsak-markos-2026-10-13-gs-pos-4pt5", ("Tennis", "spread")),
    ("polymarket_us", "astatc-mlb-cle-tb-2026-10-12-er-dreras-gte2", ("MLB", "player prop")),
    ("polymarket_us", "tec-f-wc-2026-07-19-winner-bra", ("Soccer", "futures")),
])
def test_classify(venue, market, expected):
    assert a.classify(venue, market) == expected


# --- analysis ----------------------------------------------------------------

def _done(pnl, cost=10.0, ts=1_000_000.0, origin="manual", venue="kalshi", sport="NFL",
          price=0.5, payout=None, single=True):
    return {"venue": venue, "market": f"m{ts}", "origin": origin, "sport": sport, "type": "moneyline",
            "status": "settled", "close_ts": ts, "first_ts": ts - 10, "cost": cost, "pnl": pnl,
            "fees": 0.1, "qty": cost / price, "avg_price": price, "single_side": single,
            "payout": cost + pnl if payout is None else payout,
            "result": "win" if pnl > 0 else "loss" if pnl < 0 else "push"}


def test_summarize_counts_and_roi():
    s = a.summarize([_done(5), _done(-10), _done(0)])
    assert (s["bets"], s["wins"], s["losses"], s["pushes"]) == (3, 1, 1, 1)
    assert s["pnl"] == -5 and s["roi"] == pytest.approx(-5 / 30) and s["win_rate"] == 0.5


def test_open_rows_are_excluded_from_summary():
    open_row = dict(_done(0), status="open", pnl=None, result=None)
    assert a.summarize([open_row, _done(2)])["bets"] == 1


def test_price_buckets_compare_implied_to_actual():
    rows = [_done(10, cost=10, price=0.5, payout=20), _done(-10, cost=10, price=0.5, payout=0),
            _done(-10, cost=10, price=0.5, payout=0, single=False)]  # hedged: excluded
    [b] = a.price_buckets(rows)
    assert b["bucket"] == "40%-60%" and b["bets"] == 2
    assert b["implied"] == pytest.approx(0.5) and b["actual"] == pytest.approx(0.5)


def test_daily_running_total_drawdown_and_streaks():
    day = 86400
    rows = [_done(5, ts=1_800_000_000), _done(-8, ts=1_800_000_000 + day),
            _done(-1, ts=1_800_000_000 + 2 * day), _done(4, ts=1_800_000_000 + 3 * day)]
    days = a.daily(rows)
    assert [d["cumulative"] for d in days] == [5, -3, -4, 0]
    assert a.max_drawdown(days) == -9
    st = a.streaks(rows)
    assert st == {"longest_win": 1, "longest_loss": 2, "current": "1 win"}


def test_filter_rows():
    rows = [_done(1, origin="bot"), _done(1, origin="manual", venue="polymarket_us", sport="MLB")]
    assert len(a.filter_rows(rows, origin="bot")) == 1
    assert len(a.filter_rows(rows, venue="polymarket_us", sport="mlb")) == 1
    assert a.filter_rows(rows, days=1) == []  # both closed long ago


def test_filter_rows_by_picked_calendar_days():
    day1, day2 = 1_790_000_000.0, 1_790_000_000.0 + 86400
    rows = [_done(1, ts=day1), _done(2, ts=day2), dict(_done(3, ts=day2), status="open", close_ts=None, first_ts=day1)]
    picked = {a._local_day(day1)}
    out = a.filter_rows(rows, dates=picked)
    assert [r["pnl"] for r in out] == [1, 3]       # settled that day, or open and placed that day
    assert a.filter_rows(rows, dates=None) == rows


def test_reconcile_polymarket():
    rows = [dict(_done(5, cost=10, venue="polymarket_us"), proceeds=0.0, payout=15.0, fees=0.0)]
    cash = [{"venue": "polymarket_us", "kind": "deposit", "amount": 100, "status": "completed"},
            {"venue": "polymarket_us", "kind": "deposit", "amount": 50, "status": "rejected"}]
    rec = a.reconcile_polymarket(rows, cash, 104.0)
    assert rec["implied"] == pytest.approx(105.0) and rec["gap"] == pytest.approx(-1.0)
    # the collateral held against open shorts is part of the reported balance,
    # not missing money (the first version subtracted it: a false -$150 gap)
    assert a.reconcile_polymarket(rows, cash, 104.0, margin=150.0)["gap"] == pytest.approx(-1.0)


# --- sync (stored in the per-test temp DB, see conftest.py) -------------------

class _FakePM:
    def __init__(self, pages):
        self.pages, self.calls = pages, 0
        self.portfolio = self
        self.account = self

    def activities(self, q):
        page = self.pages[self.calls]
        self.calls += 1
        return page

    def balances(self):
        return {"balances": [{"currentBalance": 600.74}]}


def test_sync_polymarket_stores_rows_and_stops_at_a_page_with_nothing_new(monkeypatch):
    monkeypatch.setattr(a.time, "sleep", lambda s: None)
    db.init_db()
    page1 = {"activities": [_pm_trade("ORDER_INTENT_BUY_LONG", 0.64, 5)], "nextCursor": "c1", "eof": False}
    page2 = {"activities": [], "nextCursor": None, "eof": True}
    res = a.sync_polymarket(_FakePM([page1, page2]))
    assert res["fills"] == 1 and db.known_acct_fill_ids("polymarket_us") == {"EX1"}

    # Second sync: page 1 has only known rows -> stops without reading page 2.
    fake = _FakePM([page1, page2])
    a.sync_polymarket(fake)
    assert fake.calls == 1
    assert [s["balance"] for s in db.list_acct_sync_state()] == [600.74]


def test_placed_counts_count_entries_once_and_include_open_bets():
    rows = [dict(_done(1), n_fills=3), dict(_done(-1), status="open", n_fills=1),
            dict(_done(5, venue="underdog"), legs=[{}, {}, {}], n_fills=1)]
    c = a.placed_counts(rows)
    assert c["total"] == 3 and c["by_venue"] == {"kalshi": 2, "underdog": 1}
    assert c["underdog_legs"] == 3 and c["fills"] == 5 and c["open"] == 1
    days = a.placed_daily(rows)
    assert sum(d["total"] for d in days.values()) == 3


def test_polymarket_credits_are_profit_not_money_in():
    cash = [{"venue": "polymarket_us", "kind": "deposit", "amount": 100, "status": "completed", "ts": 1.0},
            {"venue": "polymarket_us", "kind": "transfer", "amount": 25, "status": "completed", "ts": 1.0},
            {"venue": "polymarket_us", "kind": "bonus", "amount": 20, "status": "completed", "ts": 1.0},
            {"venue": "polymarket_us", "kind": "transfer", "amount": 99, "status": "rejected", "ts": 1.0}]
    c = a.cash_summary(cash)
    assert c["credits"] == 45 and c["your_money_in"] == 100 and c["net_in"] == 145
    assert a.credits_in_view(cash, None, None, None, None, None) == 45
    assert a.credits_in_view(cash, None, None, "kalshi", None, None) == 0      # not a Kalshi credit
    assert a.credits_in_view(cash, None, "bot", None, None, None) == 0


def test_bonus_money_as_free():
    base = {"venue": "underdog", "funding": "bonus", "status": "settled", "cost": 25.0}
    win = a.bonus_as_free({**base, "result": "win", "payout": 62.5, "pnl": 37.5})
    loss = a.bonus_as_free({**base, "result": "loss", "payout": 0.0, "pnl": -25.0})
    push = a.bonus_as_free({**base, "result": "push", "payout": 25.0, "pnl": 0.0})   # bonus handed back
    assert (win["pnl"], win["cost"]) == (62.5, 0.0)
    assert loss["pnl"] == 0.0 and push["pnl"] == 0.0
    cash_entry = {**base, "funding": "cash", "result": "loss", "pnl": -25.0}
    assert a.bonus_as_free(cash_entry) is cash_entry
    cash = [{"venue": "polymarket_us", "kind": "bonus", "amount": 20, "status": "completed", "ts": 1.0},
            {"venue": "polymarket_us", "kind": "transfer", "amount": 25, "status": "completed", "ts": 1.0}]
    assert a.credits_in_view(cash, None, None, None, None, None, bonus=False) == 25    # refunds always count
    assert a.credits_in_view(cash, None, None, None, None, None, bonus=True) == 45
