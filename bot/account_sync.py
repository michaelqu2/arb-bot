"""
Account bet tracker - syncs EVERY real trade on the Kalshi and Polymarket US
accounts (bot and hand-placed alike) and analyzes them, Pikkit-style.
Added 2026-10-13 (Michael: "continue from the bet analysis thing. sync more
bet and have more features").

Why this exists next to bot/ev_bet_analysis.py: that tool only grades bets
the +EV bot itself logged in ev_fills, and the +EV bot has been idle since
the SportsGameOdds key went inactive. Meanwhile the money actually moving is
arb/lead-lag trades (logged on the AWS server, not here) and Michael's own
app trades (logged nowhere). The exchanges themselves keep the full record,
so this reads it straight from them:

    python -m bot.account_sync                 # sync, then print the report
    python -m bot.account_sync --no-sync       # report from what's stored
    python -m bot.account_sync --days 30 --origin manual

How the accounting works - every rule below was checked against the
exchanges' own records on 2026-10-13 before being trusted:

  Kalshi. Every fill is an ACQUISITION: `book_side == "bid"` buys YES at
  yes_price, `"ask"` buys NO at no_price - including fills Kalshi labels
  "sell" (selling YES is recorded as buying NO). Holding one YES and one NO
  of the same market is a pair Kalshi pays out at $1 immediately. With that
  reading, the YES/NO counts and total cost rebuilt from fills matched
  Kalshi's own settlement records on all 616 settled markets (0 mismatches);
  the naive "action/side" reading mismatched 74. Settlement `revenue` (cents)
  is the payout for whatever unpaired contracts were still held.

  Polymarket US. My half of each trade is aggressorExecution when
  trade.isAggressor, else passiveExecution. trade.price is ALWAYS in long
  terms, so a short contract costs 1 - price; commission is the execution's
  commissionNotionalCollected (negative = a maker rebate). That reproduced
  Polymarket's own recorded cost basis on 436 of 437 resolved positions and
  exactly the 6 positions the API reported open. At a resolution, `side` is
  the WINNING side and beforePosition.cashValue is the payout (0 for a loss,
  shares x $1 for a win, a fair-value amount for a neutral/void result) -
  consistent on all 455 resolutions. Polymarket's own "realized" field is
  NOT used: it reads 0 on plenty of winners.

  Who placed it. Polymarket tags each order MANUAL_ORDER_INDICATOR_MANUAL
  (app) vs _AUTOMATIC (API = this bot). Kalshi doesn't, but this bot always
  sets a uuid client_order_id ("mk-" prefix for maker orders) and the app
  sends none; fills whose order isn't findable fall back to "fractional
  count = manual" (the bot only ever trades whole contracts).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import requests

from . import config, db, kalshi_auth

log = logging.getLogger("arb_bot.account_sync")

API_VERSION = 16
KALSHI = "kalshi"
POLY = "polymarket_us"

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# Kalshi re-fetches this far behind the newest fill already stored, so a
# late-arriving fill can never be skipped.
_KALSHI_OVERLAP_S = 2 * 86400
# Polymarket's Cloudflare rejected limit=500 outright (2026-10-13); 100 works.
_PM_PAGE = 100


def _iso_ts(s: str | None) -> float | None:
    """Parse an exchange ISO-8601 time (Polymarket uses nanoseconds, which
    datetime.fromisoformat can't take) to epoch seconds."""
    if not s:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$", s)
    if not m:
        return None
    base, frac, tz = m.groups()
    dt = datetime.fromisoformat(base).replace(tzinfo=timezone.utc)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        hh, mm = int(tz[1:3]), int(tz[4:6])
        dt -= sign * timedelta(hours=hh, minutes=mm)
    return dt.timestamp() + (float("0." + frac) if frac else 0.0)


def _num(x) -> float:
    """Polymarket amounts are {"value": "1.23"} or plain strings/numbers."""
    if isinstance(x, dict):
        x = x.get("value")
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


# --- classification ---------------------------------------------------------

_KALSHI_LEAGUES = [  # checked in order - longest/most specific first
    ("NCAAF", "CFB"), ("WNBA", "WNBA"), ("NBA", "NBA"), ("NFL", "NFL"),
    ("MLB", "MLB"), ("NHL", "NHL"), ("ATPCHALLENGER", "Tennis"), ("ATP", "Tennis"),
    ("WTACHALLENGER", "Tennis"), ("WTA", "Tennis"), ("UFC", "UFC"),
    ("KBO", "KBO"), ("NPB", "NPB"), ("LALIGA", "Soccer"), ("UCL", "Soccer"),
    ("UEL", "Soccer"), ("MLS", "Soccer"), ("LEAGUESCUP", "Soccer"), ("EPL", "Soccer"),
    ("LIGAMX", "Soccer"), ("SERIEA", "Soccer"), ("BUNDESLIGA", "Soccer"), ("LIGUE1", "Soccer"),
]
_PM_LEAGUES = {
    "nfl": "NFL", "cfb": "CFB", "mlb": "MLB", "nba": "NBA", "wnba": "WNBA",
    "nhl": "NHL", "atp": "Tennis", "wta": "Tennis", "ufc": "UFC",
    "fwc": "Soccer", "epl": "Soccer", "lal": "Soccer", "ucl": "Soccer",
    "sea": "Soccer", "mls": "Soccer", "kbo": "KBO", "npb": "NPB",
}
_PM_TYPES = {"aec": "moneyline", "atc": "moneyline", "asc": "spread", "tsc": "total",
             "astatc": "player prop", "aadc": "game prop", "tec": "futures"}
_WINNER_WORDS = ("GAME", "MATCH", "SETWINNER")
_GAME_PROP_WORDS = ("EXTRAS", "RFI", "BTTS", "DISTANCE", "ROUNDS", "OT", "CORNERS", "TEAMSACK")


def classify(venue: str, market: str) -> tuple[str, str]:
    """(sport, bet type) for a Kalshi ticker or Polymarket slug."""
    if venue == KALSHI:
        series = market.split("-")[0]
        series = series[2:] if series.startswith("KX") else series
        for prefix, sport in _KALSHI_LEAGUES:
            if series.startswith(prefix):
                rest = series[len(prefix):]
                break
        else:
            return "Other", "other"
        if "SPREAD" in rest:
            kind = "spread"
        elif "TEAMTOTAL" in rest:
            kind = "team total"
        elif "TOTAL" in rest:
            kind = "total"
        elif rest == "" or any(w in rest for w in _WINNER_WORDS) \
                or re.fullmatch(r"(F5|[1-4]Q|[12]H)", rest):
            kind = "moneyline"
        elif any(w in rest for w in _GAME_PROP_WORDS):
            kind = "game prop"
        else:
            kind = "player prop"
        return sport, kind
    parts = market.split("-")
    kind = _PM_TYPES.get(parts[0], "other")
    league = parts[1] if len(parts) > 1 else ""
    if league == "f" and len(parts) > 2:  # tec-f-wc-...: futures on a competition
        league = {"wc": "fwc"}.get(parts[2], parts[2])
    return _PM_LEAGUES.get(league, "Other"), kind


# --- Kalshi -----------------------------------------------------------------

def _kalshi_cash_total(path: str, key: str) -> float:
    """Sum of applied deposits or withdrawals, dollars."""
    total, cursor = 0.0, None
    for _ in range(50):
        params = {"limit": 200, **({"cursor": cursor} if cursor else {})}
        resp = _kalshi_get(path, params)
        items = resp.get(key) or []
        total += sum(x.get("amount_cents") or 0 for x in items if x.get("status") == "applied") / 100
        cursor = resp.get("cursor")
        if not cursor or not items:
            break
    return total


def _kalshi_get(path: str, params: dict) -> dict:
    full = "/trade-api/v2" + path
    r = requests.get(config.KALSHI_API_BASE + path, params=params, timeout=30,
                     headers=kalshi_auth.auth_headers("GET", full))
    r.raise_for_status()
    return r.json()


def _kalshi_all(path: str, key: str, limit: int, **params) -> list[dict]:
    out, cursor = [], None
    while True:
        q = dict(params, limit=limit)
        if cursor:
            q["cursor"] = cursor
        page = _kalshi_get(path, q)
        rows = page.get(key) or []
        out += rows
        cursor = page.get("cursor")
        if not cursor or not rows:
            return out


def kalshi_origin(fill: dict, client_ids: dict) -> str:
    """'bot' / 'manual' / 'unknown' - see the module docstring."""
    cid = client_ids.get(fill.get("order_id"))
    if cid is not None:
        if cid.startswith("mk-") or _UUID_RE.match(cid):
            return "bot"
        return "manual" if cid == "" else "unknown"
    qty = float(fill.get("count_fp") or fill.get("count") or 0)
    return "manual" if abs(qty - round(qty)) > 1e-9 else "unknown"


def normalize_kalshi_fill(f: dict, client_ids: dict, titles: dict) -> dict:
    qty = float(f.get("count_fp") or f.get("count") or 0)
    yes = f.get("book_side", "bid") == "bid"
    price = float(f["yes_price_dollars"] if yes else f["no_price_dollars"])
    ticker = f.get("ticker") or f["market_ticker"]
    return {
        "venue": KALSHI, "fill_id": f["fill_id"],
        "ts": _iso_ts(f.get("created_time")) or float(f.get("ts") or 0),
        "market": ticker, "event": "-".join(ticker.split("-")[:2]),
        "title": titles.get(ticker), "contract": "yes" if yes else "no",
        "action": "buy", "qty": qty, "price": price,
        "fee": float(f.get("fee_cost") or 0), "origin": kalshi_origin(f, client_ids),
        "order_id": f.get("order_id"),
    }


def normalize_kalshi_settlement(s: dict) -> dict:
    return {"venue": KALSHI, "market": s["ticker"], "ts": _iso_ts(s.get("settled_time")) or 0,
            "result": s.get("market_result"), "payout": (s.get("revenue") or 0) / 100.0}


def _kalshi_titles(tickers: list[str]) -> dict:
    """Human-readable YES outcome per ticker (e.g. "Buffalo wins by over 3.5
    points"), 100 tickers per request. Best effort - a missing title just
    shows the ticker."""
    titles = {}
    for i in range(0, len(tickers), 100):
        chunk = tickers[i:i + 100]
        try:
            page = _kalshi_get("/markets", {"tickers": ",".join(chunk), "limit": 100})
        except Exception as e:  # noqa: BLE001
            log.warning("Kalshi titles lookup failed: %s", e)
            continue
        for m in page.get("markets") or []:
            titles[m["ticker"]] = m.get("yes_sub_title") or m.get("title") or m["ticker"]
    return titles


def sync_kalshi() -> dict:
    stored = db.list_acct_fills()
    have = [f for f in stored if f["venue"] == KALSHI]
    since = max((f["ts"] for f in have), default=0) - _KALSHI_OVERLAP_S
    params = {"min_ts": int(since)} if have else {}
    raw_fills = _kalshi_all("/portfolio/fills", "fills", 1000, **params)
    orders = _kalshi_all("/portfolio/orders", "orders", 200, **params)
    if not have:  # first sync: orders older than Kalshi's cutoff live here
        try:
            orders += _kalshi_all("/historical/orders", "orders", 200)
        except Exception as e:  # noqa: BLE001
            log.warning("Kalshi historical orders unavailable: %s", e)
    client_ids = {o["order_id"]: o.get("client_order_id") or "" for o in orders}
    known_titles = {f["market"]: f["title"] for f in have if f["title"]}
    need = sorted({(f.get("ticker") or f["market_ticker"]) for f in raw_fills} - set(known_titles))
    titles = {**known_titles, **_kalshi_titles(need)}
    fills = [normalize_kalshi_fill(f, client_ids, titles) for f in raw_fills]
    # A fill seen before keeps its origin if this pass can't see its order.
    prev = {f["fill_id"]: f["origin"] for f in have}
    for f in fills:
        if f["origin"] == "unknown" and prev.get(f["fill_id"], "unknown") != "unknown":
            f["origin"] = prev[f["fill_id"]]
    settlements = [normalize_kalshi_settlement(s)
                   for s in _kalshi_all("/portfolio/settlements", "settlements", 1000)]
    balance, note = None, {}
    try:
        b = _kalshi_get("/portfolio/balance", {})
        balance = float(b.get("balance_dollars"))
        note["positions_value"] = (b.get("portfolio_value") or 0) / 100
    except Exception as e:  # noqa: BLE001
        log.warning("Kalshi balance unavailable: %s", e)
    # Money in and out (2026-10-21, Michael: "kalshi total profit is wrong"):
    # lets the page check the bets' P&L against the account itself.
    try:
        note["deposits"] = _kalshi_cash_total("/portfolio/deposits", "deposits")
        note["withdrawals"] = _kalshi_cash_total("/portfolio/withdrawals", "withdrawals")
    except Exception as e:  # noqa: BLE001
        log.warning("Kalshi deposits/withdrawals unavailable: %s", e)
    db.upsert_acct_rows(fills=fills, settlements=settlements)
    db.record_acct_sync(KALSHI, balance, json.dumps(note))
    return {"fills": len(fills), "settlements": len(settlements), "balance": balance}


# --- Polymarket US ----------------------------------------------------------

_CASH_KINDS = {
    "ACTIVITY_TYPE_ACCOUNT_DEPOSIT": "deposit",
    "ACTIVITY_TYPE_ACCOUNT_ADVANCED_DEPOSIT": "deposit",
    "ACTIVITY_TYPE_ACCOUNT_WITHDRAWAL": "withdrawal",
    "ACTIVITY_TYPE_REFERRAL_BONUS": "bonus",
    "ACTIVITY_TYPE_TRANSFER": "transfer",
}


def normalize_pm_activity(a: dict) -> tuple[str, dict] | None:
    """('fill'|'settlement'|'cash', row) for one Polymarket activity, or None."""
    kind = a.get("type")
    if kind == "ACTIVITY_TYPE_TRADE":
        t = a["trade"]
        me = t.get("aggressorExecution") if t.get("isAggressor") else t.get("passiveExecution")
        if not me:
            return None
        o = me.get("order") or {}
        intent = o.get("intent") or ""
        if "LONG" in intent:
            contract = "long"
        elif "SHORT" in intent:
            contract = "short"
        else:
            return None
        action = "buy" if intent.startswith("ORDER_INTENT_BUY") else "sell"
        long_px = _num(t.get("price"))
        md = o.get("marketMetadata") or {}
        title = md.get("outcome") or ""
        if md.get("title"):
            title = f"{title} ({md['title']})" if title else md["title"]
        indicator = o.get("manualOrderIndicator") or ""
        origin = ("manual" if indicator.endswith("_MANUAL")
                  else "bot" if indicator.endswith("_AUTOMATIC") else "unknown")
        return "fill", {
            "venue": POLY, "fill_id": me.get("id") or t["id"],
            "ts": _iso_ts(me.get("transactTime") or t.get("createTime")) or 0,
            "market": t["marketSlug"], "event": md.get("eventSlug"), "title": title or None,
            "contract": contract, "action": action, "qty": _num(me.get("lastShares")),
            "price": long_px if contract == "long" else 1.0 - long_px,
            "fee": _num(me.get("commissionNotionalCollected")), "origin": origin,
            "order_id": o.get("id"),
        }
    if kind == "ACTIVITY_TYPE_POSITION_RESOLUTION":
        r = a["positionResolution"]
        b = r.get("beforePosition") or {}
        side = (r.get("side") or "").replace("POSITION_RESOLUTION_SIDE_", "").lower() or None
        return "settlement", {
            "venue": POLY, "market": r["marketSlug"], "ts": _iso_ts(r.get("updateTime")) or 0,
            "result": side, "payout": _num(b.get("cashValue")),
        }
    if kind in _CASH_KINDS:
        x = a.get("accountBalanceChange") or {}
        return "cash", {
            "venue": POLY, "txn_id": x.get("transactionId"),
            "ts": _iso_ts(x.get("createTime") or x.get("updateTime")) or 0,
            "kind": _CASH_KINDS[kind], "amount": _num(x.get("amount")),
            "status": (x.get("status") or "").replace("ACCOUNT_BALANCE_CHANGE_STATUS_", "").lower(),
        }
    return None


_FINAL_CASH = {"completed", "rejected", "failed", "cancelled", "canceled", "declined", "reversed"}


def sync_polymarket(client=None) -> dict:
    """Pages newest-first and stops at the first page with nothing new, so
    routine re-syncs cost one or two requests."""
    if client is None:
        from . import executor
        client = executor._polymarket_client()
    known_fills = db.known_acct_fill_ids(POLY)
    known_settled = {s["market"] for s in db.list_acct_settlements() if s["venue"] == POLY}
    known_cash = {c["txn_id"] for c in db.list_acct_cash() if c["venue"] == POLY}
    fills, settlements, cash = [], [], []
    cursor, pages = None, 0
    while True:
        q = {"limit": _PM_PAGE}
        if cursor:
            q["cursor"] = cursor
        resp = client.portfolio.activities(q)
        pages += 1
        new_on_page = 0
        for a in resp.get("activities") or []:
            got = normalize_pm_activity(a)
            if got is None:
                continue
            kind, row = got
            if kind == "fill":
                new_on_page += row["fill_id"] not in known_fills
                fills.append(row)
            elif kind == "settlement":
                new_on_page += row["market"] not in known_settled
                settlements.append(row)
            else:
                # a deposit still in progress can change status later; finished
                # ones (completed / rejected / failed / cancelled) never do
                new_on_page += row["txn_id"] not in known_cash or row["status"] not in _FINAL_CASH
                cash.append(row)
        cursor = resp.get("nextCursor")
        if resp.get("eof") or not cursor or not resp.get("activities") or new_on_page == 0:
            break
        time.sleep(0.3)
    balance, margin = None, None
    try:
        bals = client.account.balances().get("balances") or []
        balance = float(bals[0]["currentBalance"]) if bals else None
        margin = float(bals[0].get("marginRequirement") or 0) if bals else None
    except Exception as e:  # noqa: BLE001
        log.warning("Polymarket balance unavailable: %s", e)
    # What the open positions are worth now (Polymarket's own cashValue), so
    # the page can show the whole account: cash + positions - money put in.
    positions_value = None
    try:
        pos = (client.portfolio.positions({}) or {}).get("positions") or {}
        positions_value = sum(_num(v.get("cashValue")) for v in (pos.values() if isinstance(pos, dict) else pos))
    except Exception as e:  # noqa: BLE001
        log.warning("Polymarket positions unavailable: %s", e)
    db.upsert_acct_rows(fills=fills, settlements=settlements, cash=cash)
    # marginRequirement = collateral held against open shorts, a hold INSIDE
    # currentBalance (kept for display only - see reconcile_polymarket).
    db.record_acct_sync(POLY, balance, json.dumps({"margin_requirement": margin, "positions_value": positions_value}))
    return {"fills": len(fills), "settlements": len(settlements), "cash": len(cash),
            "pages": pages, "balance": balance}


def sync_all() -> dict:
    """Sync both venues; one failing never stops the other."""
    db.init_db()
    out = {}
    for venue, fn in ((KALSHI, sync_kalshi), (POLY, sync_polymarket)):
        try:
            out[venue] = fn()
        except Exception as e:  # noqa: BLE001
            log.exception("%s sync failed", venue)
            msg = str(e)
            if "Access denied" in msg or "<html" in msg.lower():
                msg = "blocked by the exchange's Cloudflare (try again later)"
            out[venue] = {"error": msg[:300]}
    from . import underdog_login, underdog_sync
    if underdog_login.load_session():  # only once you've logged in to Underdog
        try:
            out[underdog_sync.UNDERDOG] = underdog_sync.sync_underdog()
            from . import underdog_clv, underdog_lines
            out["underdog_lines"] = underdog_lines.snapshot()
            out["underdog_clv"] = underdog_clv.update_ud_clv()
        except Exception as e:  # noqa: BLE001
            log.exception("underdog sync failed")
            out[underdog_sync.UNDERDOG] = {"error": str(e)[:300]}
    try:
        from . import arb_sync
        out["arb_bot"] = arb_sync.sync_arb()
    except Exception as e:  # noqa: BLE001 - the server being unreachable never blocks the rest
        log.warning("arb-bot sync failed: %s", e)
        out["arb_bot"] = {"error": str(e)[:300]}
    try:
        from . import account_clv
        out["clv"] = account_clv.update_clv()
    except Exception as e:  # noqa: BLE001
        log.exception("CLV update failed")
        out["clv"] = {"error": str(e)[:300]}
    try:  # the other venue's kickoff line for each Kalshi/Polymarket bet
        from . import cross_venue_clv
        out["cross_venue"] = cross_venue_clv.update_cross(max_seconds=180)
        # Pinnacle game lines for OPEN Kalshi/Polymarket bets (no history, so
        # they're recorded before kickoff, like Underdog's board)
        from . import pinnacle_props
        open_bets = [r for r in all_ledger_rows() if r["venue"] in (KALSHI, POLY) and r["status"] == "open"]
        out["pinnacle_targets"] = cross_venue_clv.store_targets(open_bets)
        out["pinnacle_games"] = pinnacle_props.snapshot_games()
    except Exception as e:  # noqa: BLE001
        log.exception("cross-venue CLV failed")
        out["cross_venue"] = {"error": str(e)[:300]}
    return out


# --- ledger -----------------------------------------------------------------

_EPS = 1e-6


def build_ledger(fills: list[dict], settlements: list[dict]) -> list[dict]:
    """One row per (venue, market): what was bought/sold, what it paid out,
    and the P&L. Pure - takes the stored rows, returns plain dicts."""
    by_market = defaultdict(list)
    for f in fills:
        by_market[(f["venue"], f["market"])].append(f)
    settled = {(s["venue"], s["market"]): s for s in settlements}
    rows = []
    for (venue, market), fs in by_market.items():
        fs.sort(key=lambda f: f["ts"])
        side_a, side_b = ("yes", "no") if venue == KALSHI else ("long", "short")
        held = {side_a: 0.0, side_b: 0.0}
        bought_qty = {side_a: 0.0, side_b: 0.0}
        bought_cost = {side_a: 0.0, side_b: 0.0}
        cost = proceeds = fees = 0.0
        for f in fs:
            amt = f["qty"] * f["price"]
            if f["action"] == "buy":
                held[f["contract"]] += f["qty"]
                bought_qty[f["contract"]] += f["qty"]
                bought_cost[f["contract"]] += amt
                cost += amt
            else:
                held[f["contract"]] -= f["qty"]
                proceeds += amt
            fees += f["fee"]
        if venue == KALSHI:
            # a YES+NO pair is paid out at $1 right away
            pairs = min(held["yes"], held["no"])
            proceeds += pairs
            held = {k: v - pairs for k, v in held.items()}
        s = settled.get((venue, market))
        payout = s["payout"] if s else 0.0
        exposure = held[side_a] - held[side_b]
        if s:
            status = "settled"
        elif abs(held[side_a]) < _EPS and abs(held[side_b]) < _EPS:
            status = "closed"
        else:
            status = "open"
        pnl = proceeds + payout - cost - fees
        sides_bought = [k for k in (side_a, side_b) if bought_qty[k] > _EPS]
        main = max((side_a, side_b), key=lambda k: bought_cost[k])
        single = len(sides_bought) == 1 and not any(f["action"] == "sell" for f in fs)
        origins = {f["origin"] for f in fs}
        sport, kind = classify(venue, market)
        # Polymarket's title already names the side bought ("Eagles" on the
        # short side of CAR@PHI) - no "NOT" (found 2026-10-15: every short-side
        # bet read as its opposite). Kalshi's title is the YES outcome, so a
        # NO bet is "NOT <title>".
        title = (next((f["title"] for f in fs if f.get("title") and f["contract"] == main), None)
                 or next((f["title"] for f in fs if f.get("title")), None) or market)
        label = title if (main == side_a or venue == POLY) else f"NOT {title}"
        rows.append({
            "venue": venue, "market": market, "event": fs[0].get("event"),
            "label": label, "sport": sport, "type": kind,
            "origin": origins.pop() if len(origins) == 1 else "mixed",
            "status": status, "first_ts": fs[0]["ts"],
            "close_ts": s["ts"] if s else (fs[-1]["ts"] if status == "closed" else None),
            "n_fills": len(fs), "side": main,
            "qty": bought_qty[main], "avg_price": (bought_cost[main] / bought_qty[main]
                                                   if bought_qty[main] > _EPS else None),
            "single_side": single, "cost": cost, "proceeds": proceeds, "payout": payout,
            "fees": fees, "pnl": pnl if status != "open" else None,
            "open_qty": abs(exposure) if status == "open" else 0.0,
            "at_risk": max(cost + fees - proceeds, 0.0) if status == "open" else 0.0,
            "result": (None if status == "open" else
                       "win" if pnl > 0.005 else "loss" if pnl < -0.005 else "push"),
        })
    rows.sort(key=lambda r: r["close_ts"] or r["first_ts"])
    return rows


# --- analysis ---------------------------------------------------------------

def summarize(rows: list[dict]) -> dict:
    """Totals for a set of FINISHED (settled/closed) bets."""
    done = [r for r in rows if r["status"] != "open"]
    wins = sum(r["result"] == "win" for r in done)
    losses = sum(r["result"] == "loss" for r in done)
    staked = sum(r["cost"] for r in done)
    pnl = sum(r["pnl"] for r in done)
    return {
        "bets": len(done), "wins": wins, "losses": losses,
        "pushes": len(done) - wins - losses,
        "win_rate": wins / (wins + losses) if wins + losses else None,
        "staked": staked, "pnl": pnl, "roi": pnl / staked if staked > _EPS else None,
        "fees": sum(r["fees"] for r in done),
        "avg_pnl": pnl / len(done) if done else None,
    }


def group_by(rows: list[dict], key) -> list[dict]:
    groups = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    out = [{"group": g, **summarize(rs)} for g, rs in groups.items()]
    out = [o for o in out if o["bets"]]
    out.sort(key=lambda o: o["pnl"], reverse=True)
    return out


_PRICE_BUCKETS = [(0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.01)]


def price_buckets(rows: list[dict]) -> list[dict]:
    """Implied odds vs. reality for straight bets (one side bought, held to
    settlement): the average price you paid IS the market's implied win
    chance - winning more often than that is where profit comes from."""
    out = []
    for lo, hi in _PRICE_BUCKETS:
        rs = [r for r in rows if r["status"] == "settled" and r["single_side"]
              and r["avg_price"] is not None and lo <= r["avg_price"] < hi]
        if not rs:
            continue
        wins = sum(r["payout"] > _EPS for r in rs)
        weight = sum(r["qty"] for r in rs)
        out.append({
            "bucket": f"{lo:.0%}-{min(hi, 1):.0%}", "bets": len(rs),
            "implied": sum(r["avg_price"] * r["qty"] for r in rs) / weight if weight else None,
            "actual": wins / len(rs),
            "pnl": sum(r["pnl"] for r in rs),
            "roi": (sum(r["pnl"] for r in rs) / sum(r["cost"] for r in rs)
                    if sum(r["cost"] for r in rs) > _EPS else None),
        })
    return out


def _local_day(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def daily(rows: list[dict]) -> list[dict]:
    """Realized P&L per local calendar day (by settle/close time), with a
    running total - the Pikkit calendar."""
    by_day = defaultdict(list)
    for r in rows:
        if r["status"] != "open" and r["close_ts"]:
            by_day[_local_day(r["close_ts"])].append(r)
    out, cum, cum_clv = [], 0.0, 0.0
    for day in sorted(by_day):
        rs = by_day[day]
        s = summarize(rs)
        cum += s["pnl"]
        # "If the closing line was right": each bet's value at closing prices
        # (Kalshi/Polymarket CLV after fees, Underdog EV at close), falling
        # back to its actual result when it has no closing price - so the two
        # curves are directly comparable. The gap between them is luck.
        clv_day, clv_n = 0.0, 0
        for r in rs:
            v = r.get("clv_ev")
            if v is None:
                v = r.get("close_ev_dollars")
            if v is None:
                v = r["pnl"]
            else:
                clv_n += 1
            clv_day += v
        cum_clv += clv_day
        out.append({"date": day, **s, "cumulative": cum, "clv_implied": clv_day,
                    "clv_n": clv_n, "cumulative_clv_implied": cum_clv})
    return out


def streaks(rows: list[dict]) -> dict:
    seq = [r["result"] for r in sorted((r for r in rows if r["status"] != "open"),
                                        key=lambda r: r["close_ts"] or 0)
           if r["result"] in ("win", "loss")]
    best = {"win": 0, "loss": 0}
    run_kind, run = None, 0
    for x in seq:
        run = run + 1 if x == run_kind else 1
        run_kind = x
        best[x] = max(best[x], run)
    return {"longest_win": best["win"], "longest_loss": best["loss"],
            "current": (f"{run} {'win' if run_kind == 'win' else 'loss'}"
                        f"{'' if run == 1 else 's' if run_kind == 'win' else 'es'}"
                        if run_kind else None)}


def max_drawdown(day_rows: list[dict]) -> float:
    peak = dd = 0.0
    for d in day_rows:
        peak = max(peak, d["cumulative"])
        dd = min(dd, d["cumulative"] - peak)
    return dd


def cash_summary(cash: list[dict]) -> dict:
    done = [c for c in cash if c["status"] == "completed"]
    tot = Counter()
    for c in done:
        tot[c["kind"]] += c["amount"]
    # "transfer" = money Polymarket credits you itself - Michael 2026-10-21:
    # "polymarket sometimes crash and they give some money back". So bonuses
    # and transfers are PROFIT (credits), not money he put in. `net_in` stays
    # the raw cash flow the balance reconciliation needs.
    return {"deposits": tot["deposit"], "withdrawals": tot["withdrawal"],
            "bonuses": tot["bonus"], "transfers": tot["transfer"],
            "credits": tot["bonus"] + tot["transfer"],
            "your_money_in": tot["deposit"] - tot["withdrawal"],
            "net_in": tot["deposit"] - tot["withdrawal"] + tot["bonus"] + tot["transfer"]}


def credits_in_view(cash: list[dict], days: int | None, origin: str | None, venue: str | None,
                    sport: str | None, dates: set[str] | None, bonus: bool = True) -> float:
    """Polymarket credits that fall inside the page's filters - outage
    refunds always, bonuses only when bonus money counts (bonus=True). They
    belong to no bet, so a sport/bot filter drops them."""
    if (venue and venue != POLY) or origin == "bot" or sport:
        return 0.0
    cutoff = time.time() - days * 86400 if days else None
    return sum(c["amount"] for c in cash
               if c["venue"] == POLY and c["status"] == "completed"
               and c["kind"] in (("bonus", "transfer") if bonus else ("transfer",))
               and (not cutoff or c["ts"] >= cutoff) and (not dates or _local_day(c["ts"]) in dates))


def reconcile_polymarket(rows: list[dict], cash: list[dict], reported: float | None,
                         margin: float | None = None) -> dict | None:
    """Sanity check: money in + every trade's cash flow should equal the
    balance Polymarket reports (currentBalance). Corrected 2026-10-21: the
    first version subtracted marginRequirement (collateral held against open
    shorts) and reported a "-$150 gap"; without that subtraction the ledger
    matches currentBalance to 13 cents - the margin is a hold inside that
    balance, not money missing from the ledger. `margin` is kept for display."""
    if reported is None:
        return None
    pm = [r for r in rows if r["venue"] == POLY]
    trading = sum(r["proceeds"] + r["payout"] - r["cost"] - r["fees"] for r in pm)
    implied = cash_summary([c for c in cash if c["venue"] == POLY])["net_in"] + trading
    return {"implied": implied, "reported": reported, "margin": margin or 0.0,
            "gap": reported - implied}


def _kalshi_account(st: dict | None) -> dict | None:
    """Kalshi's whole account: cash + open positions - (deposits - withdrawals)."""
    if not st or st.get("balance") is None:
        return None
    try:
        note = json.loads(st.get("note") or "{}")
    except ValueError:
        return None
    if note.get("deposits") is None:
        return None
    worth = st["balance"] + (note.get("positions_value") or 0)
    money_in = note["deposits"] - note.get("withdrawals", 0)
    return {"cash": st["balance"], "positions_value": note.get("positions_value"), "deposits": note["deposits"],
            "withdrawals": note.get("withdrawals", 0), "worth": worth, "money_in": money_in, "up": worth - money_in}


def placed_counts(rows: list[dict]) -> dict:
    """How many bets were actually PLACED (Michael 2026-10-20): one per
    Kalshi/Polymarket position or Underdog entry - an entry's legs are listed
    separately, never counted as extra bets - open ones included."""
    by_venue, by_origin = defaultdict(int), defaultdict(int)
    legs = fills = 0
    for r in rows:
        by_venue[r["venue"]] += 1
        by_origin[r["origin"]] += 1
        if r["venue"] == "underdog":
            legs += len(r.get("legs") or []) or 1
        fills += r.get("n_fills") or 0
    return {"total": len(rows), "by_venue": dict(by_venue), "by_origin": dict(by_origin),
            "underdog_legs": legs, "fills": fills, "open": sum(r["status"] == "open" for r in rows),
            "staked": sum(r.get("cost") or 0 for r in rows)}


def placed_daily(rows: list[dict]) -> dict:
    """Bets placed per local day (by when the first order went in)."""
    by_day = defaultdict(list)
    for r in rows:
        if r.get("first_ts"):
            by_day[_local_day(r["first_ts"])].append(r)
    return {day: placed_counts(rs) for day, rs in by_day.items()}


def filter_rows(rows: list[dict], days: int | None = None, origin: str | None = None,
                venue: str | None = None, sport: str | None = None,
                dates: set[str] | None = None) -> list[dict]:
    """dates = local days picked on the calendar (Michael 2026-10-20): a bet
    belongs to the day it settled (the calendar's day), or was placed if open."""
    cutoff = time.time() - days * 86400 if days else None
    out = []
    for r in rows:
        if origin and r["origin"] != origin:
            continue
        if venue and r["venue"] != venue:
            continue
        if sport and r["sport"].lower() != sport.lower():
            continue
        if cutoff and (r["close_ts"] or r["first_ts"]) < cutoff:
            continue
        if dates and _local_day(r["close_ts"] or r["first_ts"]) not in dates:
            continue
        out.append(r)
    return out


_EXCLUDED_PATH = __import__("pathlib").Path(__file__).with_name("excluded_bets.json")


def excluded_bets() -> set[tuple[str, str]]:
    """(venue, market) pairs the tracker leaves out of every number - bets
    hedged off-exchange, e.g. the 2026-11-09 day Michael hedged with someone
    else. Listed in bot/excluded_bets.json."""
    try:
        data = json.loads(_EXCLUDED_PATH.read_text())
    except (OSError, ValueError):
        return set()
    return {(e["venue"], e["market"]) for e in data.get("excluded", [])}


def all_ledger_rows() -> list[dict]:
    """Every bet on every venue, with CLV attached - one row shape.
    Bets in bot/excluded_bets.json are dropped."""
    skip = excluded_bets()
    return [r for r in _all_ledger_rows() if (r["venue"], r["market"]) not in skip]


def _all_ledger_rows() -> list[dict]:
    from . import account_clv as clv
    fills = db.list_acct_fills()
    rows = build_ledger(fills, db.list_acct_settlements())
    clv.attach_clv(rows, fills, db.list_acct_clv())
    from . import cross_venue_clv, pinnacle_props
    cross_venue_clv.attach(rows)
    pinnacle_props.attach_games(rows)
    from . import ev_screener
    return rows + underdog_ledger_rows() + ev_screener.ledger_rows()   # + your logged sportsbook bets


def underdog_ledger_rows() -> list[dict]:
    """Underdog entries with every kickoff line attached (Kalshi props,
    Underdog's own board, Pinnacle) and one CLV per leg. Used by the All-bets
    tab and on its own by the Underdog dashboard (bot/underdog_dashboard.py)."""
    from . import pinnacle_props, underdog_clv, underdog_lines, underdog_sync as ud
    ud_rows = ud.ledger_rows(db.list_ud_entries())
    underdog_clv.attach(ud_rows)
    underdog_lines.attach(ud_rows)
    pinnacle_props.attach(ud_rows)
    underdog_clv.combine(ud_rows)
    for r in ud_rows:
        r.update({"clv_kind": None, "clv_pts": None, "clv_status": "pickem"})
    return ud_rows


def bet_detail(venue: str, market: str) -> dict | None:
    """One bet with everything behind it: its fills, settlement, closing
    price and (Underdog) legs, plus any arb trade it was a leg of."""
    row = next((r for r in all_ledger_rows() if r["venue"] == venue and r["market"] == market), None)
    if row is None:
        return None
    fills = [f for f in db.list_acct_fills() if f["venue"] == venue and f["market"] == market]
    settle = next((s for s in db.list_acct_settlements()
                   if s["venue"] == venue and s["market"] == market), None)
    clv = next((c for c in db.list_acct_clv() if c["venue"] == venue and c["market"] == market), None)
    col = "kalshi_ref" if venue == KALSHI else "poly_ref"
    arb = [t for t in db.list_arb_trades() if t.get(col) == market] if venue in (KALSHI, POLY) else []
    return {"bet": row, "fills": fills, "settlement": settle, "close": clv, "arb_trades": arb}


def bonus_as_free(r: dict) -> dict:
    """A bonus-funded Underdog entry when bonus money counts as free
    (Michael 2026-10-21: "add option to include bonus money too"): nothing
    staked, a win counts its whole payout, a loss or refund counts $0."""
    if r.get("venue") != "underdog" or r.get("funding") != "bonus" or r.get("status") == "open":
        return r
    payout = (r.get("payout") or 0) if r.get("result") == "win" else 0.0
    return {**r, "cost": 0.0, "pnl": payout, "bonus_free": True}


def _venue_names(rows: list[dict]) -> dict:
    from . import ev_screener
    return {v: ev_screener.book_name(v) for v in {r["venue"] for r in rows}}


def api_data(days: int | None = None, origin: str | None = None,
             venue: str | None = None, sport: str | None = None,
             dates: set[str] | None = None, bonus: bool = False, since: float | None = None) -> dict:
    """Everything the dashboard's accounts page and the CLI report show.
    bonus=True counts bonus money as free: Underdog bonus entries cost
    nothing (bonus_as_free) and Polymarket's bonuses count as profit."""
    from . import account_clv as clv, arb_sync, underdog_clv, underdog_sync as ud
    raw_rows = all_ledger_rows()
    if since:   # "Count from" (Michael 2026-12-02: track my bets from this point): only bets placed since
        raw_rows = [r for r in raw_rows if (r.get("first_ts") or 0) >= since]
    all_rows = [bonus_as_free(r) for r in raw_rows] if bonus else raw_rows
    rows = filter_rows(all_rows, days, origin, venue, sport, dates)
    clv_rows = filter_rows(raw_rows, days, origin, venue, sport, dates)     # CLV judges prices, not funding
    ud_rows = [r for r in rows if r["venue"] == ud.UNDERDOG]
    ud_ev = [r for r in ud_rows if r.get("close_ev") is not None]
    with_clv = [r for r in rows if r.get("clv_pts") is not None]
    done = [r for r in rows if r["status"] != "open"]
    day_rows = daily(rows)
    cash = db.list_acct_cash()
    state = {s["venue"]: s for s in db.list_acct_sync_state()}
    pm_bal = (state.get(POLY) or {}).get("balance")
    try:
        pm_note = json.loads((state.get(POLY) or {}).get("note") or "{}")
    except ValueError:
        pm_note = {}
    pm_margin = pm_note.get("margin_requirement")
    open_rows = sorted((r for r in all_rows if r["status"] == "open"),
                       key=lambda r: r["at_risk"], reverse=True)
    finished = sorted(done, key=lambda r: r["pnl"])
    return {
        "generated_ts": time.time(),
        # Bumped whenever the page needs new fields; the page checks it so an
        # already-running dashboard on old code says "restart" instead of breaking.
        "api_version": API_VERSION,
        "filters": {"days": days, "origin": origin, "venue": venue, "sport": sport, "since": since,
                    "dates": sorted(dates) if dates else None},
        "sync": state,
        "summary": summarize(rows),
        "by_venue": group_by(rows, lambda r: r["venue"]),
        "by_origin": group_by(rows, lambda r: r["origin"]),
        "by_sport": group_by(rows, lambda r: r["sport"]),
        "by_type": group_by(rows, lambda r: r["type"]),
        "price_buckets": price_buckets(rows),
        "daily": day_rows,
        # every day (other filters still apply) - the calendar always shows the
        # whole history so more days can be picked after a pick is applied
        "daily_all": daily(filter_rows(all_rows, None, origin, venue, sport)),
        # counted by the day each bet was PLACED (the page's day pick and
        # period filter otherwise go by the day a bet settled)
        "placed": placed_counts([r for r in filter_rows(all_rows, None, origin, venue, sport)
                                 if (not dates or _local_day(r["first_ts"]) in dates)
                                 and (not days or r["first_ts"] >= time.time() - days * 86400)]),
        "placed_daily": placed_daily(filter_rows(all_rows, None, origin, venue, sport)),
        "streaks": streaks(rows),
        "max_drawdown": max_drawdown(day_rows),
        "best_day": max(day_rows, key=lambda d: d["pnl"], default=None),
        "worst_day": min(day_rows, key=lambda d: d["pnl"], default=None),
        "biggest_wins": finished[::-1][:8],
        "biggest_losses": finished[:8],
        "recent": sorted(done, key=lambda r: r["close_ts"] or 0, reverse=True)[:40],
        "open": open_rows,
        "open_at_risk": sum(r["at_risk"] for r in open_rows),
        "cash": cash_summary([c for c in cash if c["venue"] == POLY]),
        "credits": credits_in_view([c for c in cash if not since or (c.get("ts") or 0) >= since],
                                   days, origin, venue, sport, dates, bonus),
        "bonus_free": bonus,
        "kalshi_account": _kalshi_account(state.get(KALSHI)),
        "reconcile_polymarket": {**(reconcile_polymarket(all_rows, cash, pm_bal, pm_margin) or {}),
                                 "positions_value": pm_note.get("positions_value")} if pm_bal is not None else None,
        "sports": sorted({r["sport"] for r in all_rows}),
        "venue_names": _venue_names(all_rows),
        # every filtered bet, so the page can drill into a day/sport/bucket
        # without another request (Pikkit-style click-through)
        "bets": rows,
        "arb": arb_sync.analyze(all_rows),
        "underdog": {
            "summary": summarize(ud_rows),
            "ev": ud.ev_summary(ud_rows),
            "market": underdog_clv.leg_summary(ud_rows),
            "legs": ud.leg_rows(ud_rows),
            "legs_by_stat": ud.leg_groups(ud.leg_rows(ud_rows), lambda x: f"{x['sport']} · {(x['stat'] or '').replace('_', ' ')}"),
            "legs_by_side": ud.leg_groups(ud.leg_rows(ud_rows), lambda x: x["choice"] or "?"),
            "by_funding": group_by(ud_rows, lambda r: r["funding"]),
            "by_multiplier": group_by(ud_rows, lambda r: f"{r['multiplier']}x"),
            "by_sport": group_by(ud_rows, lambda r: r["sport"]),
            "best_ev": sorted(ud_ev, key=lambda r: r["close_ev"], reverse=True)[:6],
            "worst_ev": sorted(ud_ev, key=lambda r: r["close_ev"])[:6],
        },
        # The headline (Michael 2026-10-13: "the most important i am looking at
        # is only the clv"): one verdict per kind of bet, with confidence.
        "pikkit_clv": clv.pikkit_rows(clv_rows),
        "clv_excluded_live": sum(1 for r in rows if r.get("clv_kind") == "live"),
        "clv_focus": {
            "mine_pregame": clv.clv_verdict([r for r in rows if r["origin"] == "manual" and r.get("clv_kind") == "pregame"]),
            "mine_live": clv.clv_verdict([r for r in rows if r["origin"] == "manual" and r.get("clv_kind") == "live"]),
            "bot": clv.clv_verdict([r for r in rows if r["origin"] == "bot"]),
            "underdog": underdog_clv.clv_report(rows),
            "by_month": [{"month": m, **clv.clv_verdict([r for r in rows if r["origin"] == "manual"
                                                           and r.get("clv_kind") == "pregame"
                                                           and _local_day(r["first_ts"])[:7] == m])}
                         for m in sorted({_local_day(r["first_ts"])[:7] for r in rows
                                          if r.get("clv_kind") == "pregame" and r["origin"] == "manual"})],
        },
        "clv": {
            "summary": clv.clv_summary(rows),
            "coverage": clv.clv_coverage(rows),
            "by_origin": clv.clv_group_by(rows, lambda r: r["origin"]),
            "by_sport": clv.clv_group_by(rows, lambda r: r["sport"]),
            "by_type": clv.clv_group_by(rows, lambda r: r["type"]),
            "by_kind": clv.clv_group_by(rows, lambda r: r["clv_kind"]),
            "best": sorted(with_clv, key=lambda r: r["clv_pts"], reverse=True)[:8],
            "worst": sorted(with_clv, key=lambda r: r["clv_pts"])[:8],
        },
    }


# --- CLI report ---------------------------------------------------------------

def _money(x) -> str:
    return "      -" if x is None else f"{x:+8.2f}"


def _pct(x) -> str:
    return "   -" if x is None else f"{x:+.1%}" if abs(x) < 10 else f"{x:+.0%}"


def _group_table(title: str, groups: list[dict]) -> None:
    print(f"\n--- {title} ---")
    for g in groups:
        wr = "-" if g["win_rate"] is None else f"{g['win_rate']:.0%}"
        print(f"  {str(g['group']):<14} bets={g['bets']:4d}  W-L={g['wins']}-{g['losses']}"
              f"  win%={wr:>4}  staked=${g['staked']:9.2f}  P&L=${_money(g['pnl'])}"
              f"  ROI={_pct(g['roi'])}")


def _bet_line(r: dict) -> str:
    when = _local_day(r["close_ts"] or r["first_ts"])
    venue = {"kalshi": "K", "polymarket_us": "P"}.get(r["venue"], "U")
    return (f"  {when} {venue} {r['origin']:<6} {r['sport']:<6} ${_money(r['pnl'])}  "
            f"{r['label'][:70]}")


def print_report(data: dict) -> None:
    s = data["summary"]
    f = data["filters"]
    scope = ", ".join(f"{k}={v}" for k, v in f.items() if v) or "all time"
    print(f"=== Account bet tracker ({scope}) ===")
    for venue, st in (data["sync"] or {}).items():
        bal = "" if st.get("balance") is None else f"  balance=${st['balance']:.2f}"
        print(f"  {venue}: last synced {datetime.fromtimestamp(st['last_sync_ts']):%Y-%m-%d %H:%M}{bal}")
    wr = "-" if s["win_rate"] is None else f"{s['win_rate']:.1%}"
    print(f"\nFinished bets: {s['bets']}  W-L-P {s['wins']}-{s['losses']}-{s['pushes']}  "
          f"win%={wr}")
    print(f"Staked ${s['staked']:.2f}   P&L ${s['pnl']:+.2f}   ROI {_pct(s['roi'])}   "
          f"fees ${s['fees']:.2f}")
    st = data["streaks"]
    print(f"Streaks: longest win {st['longest_win']}, longest loss {st['longest_loss']}, "
          f"now {st['current']}.  Max drawdown ${data['max_drawdown']:.2f}")
    if data["best_day"]:
        print(f"Best day {data['best_day']['date']} ${data['best_day']['pnl']:+.2f}   "
              f"worst day {data['worst_day']['date']} ${data['worst_day']['pnl']:+.2f}")

    _group_table("By venue", data["by_venue"])
    _group_table("Who placed it (bot = this codebase, manual = app)", data["by_origin"])
    _group_table("By sport", data["by_sport"])
    _group_table("By bet type", data["by_type"])

    print("\n--- Price paid vs. how often it won (straight bets held to settlement) ---")
    print("  Win more often than the price implies = real edge.")
    for b in data["price_buckets"]:
        print(f"  {b['bucket']:>8}  bets={b['bets']:4d}  implied={b['implied']:.0%}  "
              f"won={b['actual']:.0%}  P&L=${_money(b['pnl'])}  ROI={_pct(b['roi'])}")

    print("\n--- Last 14 days ---")
    for d in data["daily"][-14:]:
        print(f"  {d['date']}  bets={d['bets']:3d}  W-L={d['wins']}-{d['losses']}  "
              f"P&L=${_money(d['pnl'])}  running=${_money(d['cumulative'])}")

    print("\n--- Biggest wins ---")
    for r in data["biggest_wins"][:5]:
        print(_bet_line(r))
    print("\n--- Biggest losses ---")
    for r in data["biggest_losses"][:5]:
        print(_bet_line(r))

    print(f"\n--- Open positions ({len(data['open'])}, ${data['open_at_risk']:.2f} at risk) ---")
    for r in data["open"][:20]:
        venue = {"kalshi": "K", "polymarket_us": "P"}.get(r["venue"], "U")
        print(f"  {venue} {r['origin']:<6} {r['open_qty']:8.2f} @ {r['avg_price'] or 0:.2f}  "
              f"${r['at_risk']:7.2f} at risk  {r['label'][:70]}")

    _print_clv(data["clv"])
    _print_underdog(data["underdog"])

    c = data["cash"]
    print(f"\n--- Polymarket US money in/out ---")
    print(f"  deposits ${c['deposits']:.2f}  withdrawals ${c['withdrawals']:.2f}  "
          f"bonuses ${c['bonuses']:.2f}  transfers ${c['transfers']:.2f}")
    rec = data["reconcile_polymarket"]
    if rec:
        print(f"  check: money in + trading = ${rec['implied']:.2f}, Polymarket reports "
              f"${rec['reported']:.2f} (gap ${rec['gap']:+.2f} - activity the feed doesn't show)")


def _print_underdog(u: dict) -> None:
    s, ev = u["summary"], u["ev"]
    if not s["bets"] and not ev["entries"]:
        return
    print("\n--- Underdog Pick'em ---")
    wr = "-" if s["win_rate"] is None else f"{s['win_rate']:.0%}"
    print(f"  {s['bets']} settled entries  W-L-P {s['wins']}-{s['losses']}-{s['pushes']} ({wr})  "
          f"fees ${s['staked']:.2f}  P&L ${s['pnl']:+.2f}  ROI {_pct(s['roi'])}")
    if ev["legs"]:
        print(f"  legs won {ev['legs_won']}/{ev['legs']} ({ev['leg_win_rate']:.0%}); each leg must win "
              + ", ".join(f"{b['per_leg']:.1%} ({b['legs']} legs @ {b['multiplier']}x)" for b in ev["breakeven"])
              + " to break even")
    if ev["avg_close_ev"] is not None:
        print(f"  EV at closing odds (estimate): {_pct(ev['avg_close_ev'])} per entry = "
              f"${ev['close_ev_dollars']:+.2f}; finished entries said ${ev['finished_close_ev_dollars']:+.2f}, "
              f"actually ${ev['actual_pnl']:+.2f}")
    for title, groups in (("cash vs bonus-funded", u["by_funding"]), ("by multiplier", u["by_multiplier"])):
        print(f"  {title}:")
        for g in groups:
            print(f"    {g['group']:<8} entries={g['bets']:3d}  W-L={g['wins']}-{g['losses']}  "
                  f"fees ${g['staked']:8.2f}  P&L ${g['pnl']:+8.2f}")


def _print_clv(c: dict) -> None:
    s = c["summary"]
    cov = ", ".join(f"{k}={v}" for k, v in sorted(c["coverage"].items()))
    print("\n--- Closing line value (did the price move your way after you bet?) ---")
    print(f"  coverage: {cov}")
    if not s["bets"]:
        print("  no bets with CLV yet")
        return
    print(f"  {s['bets']} bets ({s['pregame']} pregame vs. kickoff, {s['live']} live vs. +5 min): "
          f"beat the close {s['beat_rate']:.0%} of the time, avg {s['avg_clv_pts'] * 100:+.1f} pts "
          f"({_pct(s['avg_clv_pct'])} on price paid), stake-weighted")
    print(f"  at closing prices: price edge ${s['clv_gross']:+.2f} - fees ${s['clv_fees']:.2f} "
          f"= ${s['clv_ev']:+.2f}")
    print(f"  finished bets: CLV said "
          f"${s['finished_clv_ev']:+.2f}, actually made ${s['actual_pnl']:+.2f} "
          f"(difference = luck)")
    for title, groups in (("by who placed it", c["by_origin"]), ("by sport", c["by_sport"]),
                          ("by bet type", c["by_type"]), ("pregame vs live", c["by_kind"])):
        print(f"  {title}:")
        for g in groups:
            print(f"    {str(g['group']):<12} bets={g['bets']:4d}  beat close {g['beat_rate']:.0%}  "
                  f"avg {g['avg_clv_pts'] * 100:+5.1f} pts  edge ${g['clv_gross']:+8.2f}  "
                  f"after fees ${g['clv_ev']:+8.2f}  "
                  f"actual ${g['actual_pnl']:+8.2f}")


def _main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--no-sync", action="store_true", help="report from stored data only")
    p.add_argument("--days", type=int, help="only bets finished in the last N days")
    p.add_argument("--origin", choices=["bot", "manual", "mixed", "unknown"])
    p.add_argument("--venue", choices=[KALSHI, POLY, "underdog"])
    p.add_argument("--sport")
    args = p.parse_args()
    db.init_db()
    if not args.no_sync:
        print("Syncing account history from Kalshi, Polymarket US and Underdog...")
        for venue, res in sync_all().items():
            print(f"  {venue}: {res}")
    print_report(api_data(args.days, args.origin, args.venue, args.sport))


if __name__ == "__main__":
    _main()
