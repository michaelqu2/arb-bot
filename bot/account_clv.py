"""
Closing line value (CLV) for every bet bot/account_sync.py syncs - added
2026-10-13 (Michael: "for every bets give clv analysis").

CLV asks: did the market move toward you after you bet? If you bought at
40c and the same contract was worth 45c when the game started, you got a
better price than the final, most-informed market - over many bets that is
the best available predictor of long-run profit, far less noisy than
win/loss.

Where the closing prices come from (checked 2026-10-13):
  - Kalshi: per-minute candlesticks (GET /series/{s}/markets/{t}/candlesticks,
    period_interval=1) - yes bid/ask closes. Kickoff from Kalshi's own
    "milestones" (GET /milestones?related_event_ticker=..., `start_date`),
    which gave BUF@LAR's real 00:15 UTC kickoff. NOT `occurrence_datetime`
    (~3h late - see CLAUDE.md's +EV liveness bug).
  - Polymarket US: its official API has no price history, but the public
    gateway the polymarket.us website itself charts from does:
    gateway.price_history.v1.PriceHistoryService/GetPriceHistory (Connect
    protocol, JSON, no login) returns per-minute `longPrice`/`shortPrice` -
    the BUY price of each side (matched the real fill price on 13 of 15
    sampled fills). Kickoff = the event's `startTime` from
    gateway.events.v1.EventsService/GetEventBySlug.
Both checks: Kalshi's candle ask matched the real fill on 7 of 10 sampled
fills (the others moved within that minute).

For each bet (one market, its main side):
  - pregame bet (bought before kickoff): reference time = kickoff, entry =
    the average price of the pre-kickoff buys.
  - live bet (every buy after kickoff): there is no pregame close, so the
    reference is the price CLV_LIVE_DELAY_S after the first buy ("+5 min").
  - close_fair = the bid/ask MIDPOINT of your side at the reference time
    (the no-vig fair price; the ask alone includes the spread).
  - clv_pts = close_fair - entry  (+0.05 = you beat the close by 5 points)
  - clv_gross = qty * close_fair - cost: what the price edge alone was
    worth; clv_ev = clv_gross - fees: the profit the bet was worth
    if the closing price was the truth. Over many bets, actual P&L minus
    clv_ev is roughly luck.
Bets with no kickoff time, futures, no price data, or a close too thin to
trust (bid/ask gap over MAX_CLOSE_SPREAD) get no CLV and are counted
separately rather than guessed.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

from . import account_sync as acct, config, db, kalshi_auth

log = logging.getLogger("arb_bot.account_clv")

GATEWAY = "https://gateway.polymarket.us"
_CONNECT = {"Content-Type": "application/json", "Connect-Protocol-Version": "1"}
LIVE_DELAY_S = 300
# Price data this far before the reference time still counts as "the close"
# (a quiet market may not have printed in the last minute).
_LOOKBACK_S = 3 * 3600
_KALSHI_PAUSE = 0.06
_PM_PAUSE = 0.15
_ET = ZoneInfo("America/New_York")
# A close whose two buy prices add up to more than $1 + this is too thin to
# trust (seen live: an "exact score: other" market quoted 0.605 at kickoff
# with nothing behind it) - such bets are left out of CLV, not guessed.
MAX_CLOSE_SPREAD = 0.10


# --- kickoff times ------------------------------------------------------------

def kalshi_event(ticker: str) -> str:
    """KXNFLRSHATT-26OCT11DENLAC-LACOHAMPTON8-11 -> KXNFLRSHATT-26OCT11DENLAC."""
    return "-".join(ticker.split("-")[:2])


_TICKER_TIME = re.compile(r"^(\d{2})([A-Z]{3})(\d{2})(\d{4})")


def kickoff_from_ticker(ticker: str) -> float | None:
    """MLB-style tickers carry the ET start time: 26OCT122000 = Oct 12 2026
    20:00 ET. Fallback only - milestones are preferred."""
    parts = ticker.split("-")
    m = _TICKER_TIME.match(parts[1]) if len(parts) > 1 else None
    if not m:
        return None
    yy, mon, dd, hhmm = m.groups()
    try:
        dt = datetime.strptime(f"20{yy}{mon}{dd}{hhmm}", "%Y%b%d%H%M").replace(tzinfo=_ET)
    except ValueError:
        return None
    return dt.timestamp()


def _kalshi_get(path: str, params: dict) -> dict:
    full = "/trade-api/v2" + path
    r = requests.get(config.KALSHI_API_BASE + path, params=params, timeout=30,
                     headers=kalshi_auth.auth_headers("GET", full))
    r.raise_for_status()
    return r.json()


def kalshi_kickoff(event: str) -> float | None:
    data = _kalshi_get("/milestones", {"related_event_ticker": event, "limit": 5})
    starts = [acct._iso_ts(m.get("start_date")) for m in data.get("milestones") or []
              if event in (m.get("related_event_tickers") or []) + (m.get("primary_event_tickers") or [])]
    starts = [s for s in starts if s]
    return min(starts) if starts else kickoff_from_ticker(event)


def _connect(method: str, body: dict) -> dict:
    r = requests.post(f"{GATEWAY}/{method}", json=body, headers=_CONNECT, timeout=30)
    r.raise_for_status()
    return r.json()


MIN_GAME_S = 45 * 60   # nothing we bet on finishes this soon after it starts


def pm_kickoff(event_slug: str, market_slug: str | None = None) -> float | None:
    """The event's real start. Polymarket's listed startTime is usually right
    but sometimes it's really the END (an event "finishing" 19 min after its
    listed start, price already decided - see detect_onset). When the event
    ends within MIN_GAME_S of the listed start, the start is re-derived from
    where the market began swinging; if that can't be found, None (no CLV
    rather than a wrong one)."""
    data = _connect("gateway.events.v1.EventsService/GetEventBySlug", {"slug": event_slug})
    ev = data.get("event", data)
    listed = acct._iso_ts(ev.get("startTime") or ev.get("gameStartTime"))
    if listed is None:
        return None
    # Evidence the listed start is really the END - about THIS game only.
    # (Not "any market in the event ended early": every event has markets
    # that close early by design - 1st quarter, 1st half, first goal.)
    finished = acct._iso_ts(ev.get("finishedTimestamp"))
    suspect = finished is not None and listed - 3600 < finished < listed + MIN_GAME_S
    if not suspect and market_slug:
        m = next((m for m in ev.get("markets") or [] if m.get("slug") == market_slug), None)
        m_end = acct._iso_ts((m or {}).get("endDate"))
        if m_end is not None and listed - 3600 < m_end < listed + MIN_GAME_S:
            # the bet's own market closed right after the "start" - only
            # suspicious if its price was already decided by then
            at, before = pm_price_at(market_slug, listed), pm_price_at(market_slug, listed - 6 * 3600)
            decided = at is not None and not (0.08 < at["a_fair"] < 0.92)
            was_open = before is not None and 0.15 < before["a_fair"] < 0.85
            suspect = decided and was_open
    if not suspect:
        return listed
    slug = market_slug or next((m.get("slug") for m in ev.get("markets") or [] if m.get("slug")), None)
    if not slug:
        return None
    onset = detect_onset(_pm_points(slug, listed - 8 * 3600, listed))
    log.info("Polymarket %s: listed start looks like its end; real start %s", event_slug, onset)
    return onset


# --- prices -------------------------------------------------------------------

def kalshi_price_at(ticker: str, ts: float) -> dict | None:
    """Your-side buy prices and midpoints at `ts` from the last 1-minute
    candle ending at or before it."""
    series = ticker.split("-")[0]
    data = _kalshi_get(f"/series/{series}/markets/{ticker}/candlesticks",
                       {"start_ts": int(ts - _LOOKBACK_S), "end_ts": int(ts), "period_interval": 1})
    for c in reversed(data.get("candlesticks") or []):
        if c.get("end_period_ts", 0) > ts:  # strictly before the reference time
            continue
        ask = (c.get("yes_ask") or {}).get("close_dollars")
        bid = (c.get("yes_bid") or {}).get("close_dollars")
        if ask is None or bid is None:
            continue
        ask, bid = float(ask), float(bid)
        if ask <= 0 or ask > 1 or bid < 0 or bid >= 1:  # empty side of the book
            continue
        return {"ts": c["end_period_ts"], "a_ask": ask, "b_ask": 1 - bid,
                "a_fair": (ask + bid) / 2, "b_fair": 1 - (ask + bid) / 2}
    return None


def pm_price_at(slug: str, ts: float) -> dict | None:
    data = _connect("gateway.price_history.v1.PriceHistoryService/GetPriceHistory",
                    {"symbol": slug, "fidelity": 1,
                     "timestamp": {"startTimestamp": str(int(ts - _LOOKBACK_S)),
                                   "endTimestamp": str(int(ts))}})
    for p in reversed(data.get("history") or []):
        if p.get("timestamp", 0) > ts:
            continue
        long_ask = p.get("longPrice")
        short_ask = p.get("shortPrice")
        if long_ask is None:
            continue
        if short_ask is None:
            short_ask = 1 - long_ask
        long_fair = (long_ask + (1 - short_ask)) / 2
        return {"ts": p["timestamp"], "a_ask": long_ask, "b_ask": short_ask,
                "a_fair": long_fair, "b_fair": 1 - long_fair}
    return None


# --- per-bet CLV ----------------------------------------------------------------

def bet_reference(fills: list[dict], side: str, kickoff: float | None,
                  live_delay_s: float = LIVE_DELAY_S) -> dict | None:
    """Which buys count and what time to read the close at. Pure."""
    buys = [f for f in fills if f["action"] == "buy" and f["contract"] == side]
    if not buys or kickoff is None:
        return None
    pre = [f for f in buys if f["ts"] < kickoff]
    use, kind = (pre, "pregame") if pre else (buys, "live")
    ref_ts = kickoff if kind == "pregame" else min(f["ts"] for f in buys) + live_delay_s
    qty = sum(f["qty"] for f in use)
    cost = sum(f["qty"] * f["price"] for f in use)
    return {"kind": kind, "ref_ts": ref_ts, "qty": qty, "cost": cost,
            "fees": sum(f["fee"] for f in use), "entry": cost / qty if qty else None}


def clv_for_bet(ref: dict, side_is_a: bool, price: dict) -> dict:
    """Combine a bet's reference with the close it saw. Pure."""
    fair = price["a_fair"] if side_is_a else price["b_fair"]
    ask = price["a_ask"] if side_is_a else price["b_ask"]
    return {
        "clv_kind": ref["kind"], "clv_entry": ref["entry"], "close_ask": ask, "close_fair": fair,
        "clv_pts": fair - ref["entry"], "clv_pct": fair / ref["entry"] - 1 if ref["entry"] else None,
        "clv_gross": ref["qty"] * fair - ref["cost"], "clv_fees": ref["fees"],
        "clv_ev": ref["qty"] * fair - ref["cost"] - ref["fees"], "clv_stake": ref["cost"],
    }


def update_clv(max_seconds: float = 240.0) -> dict:
    """Fetch the close for every bet whose reference time has passed and
    that hasn't been looked up yet. Stores results in acct_clv so each
    market is only fetched once; time-boxed so a first backfill can run
    across several syncs."""
    started = time.time()
    fills = db.list_acct_fills()
    by_market = {}
    for f in fills:
        by_market.setdefault((f["venue"], f["market"]), []).append(f)
    rows = acct.build_ledger(fills, db.list_acct_settlements())
    done = {(c["venue"], c["market"]) for c in db.list_acct_clv() if c["status"] != "pending"}
    kickoffs = {(k["venue"], k["event"]): k["kickoff_ts"] for k in db.list_acct_kickoffs()}
    counts = {"checked": 0, "ok": 0, "no_kickoff": 0, "no_price": 0, "errors": 0, "left": 0}
    now = time.time()
    for r in rows:
        key = (r["venue"], r["market"])
        if key in done:
            continue
        if time.time() - started > max_seconds:
            counts["left"] += 1
            continue
        venue, market = key
        fs = by_market[key]
        if r["type"] == "futures":  # season-long bets have no "close" to compare to
            db.store_acct_clv(venue, market, "futures", None)
            continue
        try:
            event = kalshi_event(market) if venue == acct.KALSHI else fs[0].get("event")
            if (venue, event) not in kickoffs:
                if not event:
                    ko = None
                elif venue == acct.KALSHI:
                    ko = kalshi_kickoff(event)
                    time.sleep(_KALSHI_PAUSE)
                else:
                    ko = pm_kickoff(event, market)
                    time.sleep(_PM_PAUSE)
                kickoffs[(venue, event)] = ko
                db.store_acct_kickoff(venue, event, ko)
            ko = kickoffs[(venue, event)]
            ref = bet_reference(fs, r["side"], ko)
            counts["checked"] += 1
            if ref is None:
                db.store_acct_clv(venue, market, "no_kickoff", ko)
                counts["no_kickoff"] += 1
                continue
            if ref["ref_ts"] > now - 120:  # not there yet - try again next sync
                db.store_acct_clv(venue, market, "pending", ko)
                continue
            price = (kalshi_price_at(market, ref["ref_ts"]) if venue == acct.KALSHI
                     else pm_price_at(market, ref["ref_ts"]))
            time.sleep(_KALSHI_PAUSE if venue == acct.KALSHI else _PM_PAUSE)
            if price is None:
                db.store_acct_clv(venue, market, "no_price", ko, ref_ts=ref["ref_ts"])
                counts["no_price"] += 1
                continue
            db.store_acct_clv(venue, market, "ok", ko, ref_ts=ref["ref_ts"], price_ts=price["ts"],
                              a_ask=price["a_ask"], b_ask=price["b_ask"],
                              a_fair=price["a_fair"], b_fair=price["b_fair"])
            counts["ok"] += 1
        except Exception as e:  # noqa: BLE001 - one bad market never stops the rest
            counts["errors"] += 1
            log.warning("CLV lookup failed for %s %s: %s", venue, market, str(e)[:200])
    return counts


def attach_clv(rows: list[dict], fills: list[dict], clv_rows: list[dict]) -> None:
    """Adds clv_* fields to each ledger row in place (None when unknown)."""
    by_market = {}
    for f in fills:
        by_market.setdefault((f["venue"], f["market"]), []).append(f)
    stored = {(c["venue"], c["market"]): c for c in clv_rows}
    for r in rows:
        c = stored.get((r["venue"], r["market"]))
        r.update({"clv_kind": None, "clv_entry": None, "close_ask": None, "close_fair": None,
                  "clv_pts": None, "clv_pct": None, "clv_ev": None, "clv_stake": None,
                  "clv_gross": None, "clv_fees": None,
                  "clv_status": c["status"] if c else "not_checked"})
        if r["type"] == "futures":
            r["clv_status"] = "futures"
            continue
        if not c or c["status"] != "ok":
            continue
        if c["a_ask"] + c["b_ask"] - 1 > MAX_CLOSE_SPREAD:
            r["clv_status"] = "wide_spread"
            continue
        ref = bet_reference(by_market.get((r["venue"], r["market"]), []), r["side"], c["kickoff_ts"])
        if ref is None or not ref["entry"]:
            continue
        side_is_a = r["side"] in ("yes", "long")
        r.update(clv_for_bet(ref, side_is_a, {"a_ask": c["a_ask"], "b_ask": c["b_ask"],
                                               "a_fair": c["a_fair"], "b_fair": c["b_fair"]}))
        r["kickoff_ts"] = c["kickoff_ts"]


def clv_summary(rows: list[dict]) -> dict:
    """Stake-weighted CLV for a set of bets that have it."""
    have = [r for r in rows if r.get("clv_pts") is not None]
    stake = sum(r["clv_stake"] for r in have)
    finished = [r for r in have if r["status"] != "open"]
    return {
        "bets": len(have),
        "beat_close": sum(r["clv_pts"] > 0 for r in have),
        "beat_rate": sum(r["clv_pts"] > 0 for r in have) / len(have) if have else None,
        "avg_clv_pts": sum(r["clv_pts"] * r["clv_stake"] for r in have) / stake if stake else None,
        "avg_clv_pct": (sum(r["clv_pct"] * r["clv_stake"] for r in have if r["clv_pct"] is not None)
                        / stake if stake else None),
        "clv_gross": sum(r["clv_gross"] for r in have),
        "clv_fees": sum(r["clv_fees"] for r in have),
        "clv_ev": sum(r["clv_ev"] for r in have),
        "actual_pnl": sum(r["pnl"] for r in finished),
        "finished_clv_ev": sum(r["clv_ev"] for r in finished),
        "pregame": sum(r["clv_kind"] == "pregame" for r in have),
        "live": sum(r["clv_kind"] == "live" for r in have),
    }


def clv_group_by(rows: list[dict], key) -> list[dict]:
    groups = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    out = [{"group": g, **clv_summary(rs)} for g, rs in groups.items()]
    out = [o for o in out if o["bets"]]
    out.sort(key=lambda o: o["clv_ev"], reverse=True)
    return out


def clv_coverage(rows: list[dict]) -> dict:
    """Why bets have no CLV, so a thin sample is visible, not hidden."""
    out = {}
    for r in rows:
        k = "ok" if r.get("clv_pts") is not None else r.get("clv_status", "not_checked")
        out[k] = out.get(k, 0) + 1
    return out


def clv_verdict(rows: list[dict]) -> dict:
    """Is a set of bets beating the closing line, and is that more than
    noise? Uses each bet's CLV value per dollar staked (after fees, and
    before fees), averaged with equal weight, with a normal-approximation
    95% confidence range. CLV settles far faster than win/loss because it
    doesn't depend on who won - but a handful of bets still proves nothing,
    so the verdict only calls it when the whole range is on one side."""
    have = [r for r in rows if r.get("clv_pts") is not None and r.get("clv_stake")]
    n = len(have)
    if n == 0:
        return {"bets": 0}
    after = [r["clv_ev"] / r["clv_stake"] for r in have]
    before = [r["clv_gross"] / r["clv_stake"] for r in have]

    def ci(xs):
        m = sum(xs) / len(xs)
        if len(xs) < 2:
            return m, None, None
        var = sum((x - m) ** 2 for x in xs) / (len(xs) - 1)
        se = (var / len(xs)) ** 0.5
        return m, m - 1.96 * se, m + 1.96 * se

    m_after, lo_after, hi_after = ci(after)
    m_before, lo_before, hi_before = ci(before)
    if n < 30 or lo_after is None:
        verdict, label = "too_early", f"Too early to tell - {n} bets; CLV needs ~30+ to say much."
    elif lo_after > 0:
        verdict, label = "beating", "Beating the closing line after fees - the range is clearly above zero."
    elif hi_after < 0:
        verdict, label = "losing", "Losing to the closing line after fees - the range is clearly below zero."
    else:
        verdict, label = "unclear", "Not clearly different from break-even yet - the range still includes zero."
    return {
        "bets": n, "verdict": verdict, "label": label,
        "avg_return_after_fees": m_after, "ci_low": lo_after, "ci_high": hi_after,
        "avg_return_before_fees": m_before, "ci_low_before": lo_before, "ci_high_before": hi_before,
        "beat_rate": sum(r["clv_pts"] > 0 for r in have) / n,
        "avg_pts": sum(r["clv_pts"] for r in have) / n,
        "staked": sum(r["clv_stake"] for r in have),
        "ev_dollars": sum(r["clv_ev"] for r in have),
        "gross_dollars": sum(r["clv_gross"] for r in have),
        "fees": sum(r["clv_fees"] for r in have),
    }


# --- Pikkit-style CLV rows ------------------------------------------------------
# Michael (2026-10-13): "make it as close to the pikkit app as possible".
# Pikkit (pikkit.com/closing-line-value): the benchmark is "the final line
# before the game starts"; per-bet CLV = the kickoff line's implied
# probability minus your odds' implied probability (a -110 bet at 52.4% vs a
# 54.1% kickoff line = +1.7%); methods "No-Vig Fair Odds" (margin removed) and
# "Respective Sportsbook" (the book you bet at, with its margin); parlays get
# ONE overall CLV; headline stats are % of bets beating CLV and expected value.
# Live bets have no pregame line to beat, so they're left out (as Pikkit
# does for markets without a pre-start line).

def _prod(xs):
    out = 1.0
    for x in xs:
        out *= x
    return out


def moved_line_estimate(leg: dict) -> tuple[float, dict] | None:
    """A leg whose kickoff line is at a DIFFERENT number than the pick: the
    estimated no-vig kickoff chance at YOUR number (bot/line_shift.py) from
    the kickoff price at the new number - Pinnacle's if it has one, else
    Underdog's own board. Returns (prob, how) or None."""
    from . import line_shift
    for book, p, line in (("Pinnacle", leg.get("p_pinnacle_at_line"), leg.get("pin_line")),
                          ("Underdog", leg.get("p_close_at_line"), leg.get("close_line"))):
        if p is None or line is None:
            continue
        q = line_shift.prob_at_line(p, line, leg.get("line"), leg.get("choice"), leg.get("stat"))
        if q is not None:
            kind, par, basis = line_shift.model_for(leg.get("stat"), line, leg.get("line"))
            return q, {"book": book, "line": line, "p_at_line": p, "model": kind, "param": par, "basis": basis}
    return None


def _leg_kickoff(leg: dict) -> tuple[float | None, float | None, tuple | None]:
    """(no-vig kickoff chance, same-book kickoff chance, estimate info) for
    one Underdog leg; a moved line gets bot/line_shift.py's estimate."""
    kick_nv, est = leg.get("p_close_best"), None
    if kick_nv is None:
        est = moved_line_estimate(leg)
        if est:
            kick_nv = est[0]
    if kick_nv is None:
        return None, None, None      # no price at your number: beat/not verdict only
    kick_bk = (1 / leg["close_dec"] if leg.get("clv_source") == "underdog" and leg.get("close_dec") else kick_nv)
    return kick_nv, kick_bk, est


def _slip_ev(cost: float, legs: list[dict], kicks: list, method: str) -> tuple[float | None, int]:
    """Entry value at kickoff: cost x (product of leg odds x leg chances - 1).
    A leg with no kickoff price counts at its fair price when picked (no
    movement assumed). Returns (value, number of legs that needed that)."""
    if not legs or any(not leg.get("payout_odds") for leg in legs):
        return None, 0
    prod, filled = 1.0, 0
    for leg, k in zip(legs, kicks):
        p = k[0] if method == "novig" else k[1]
        if p is None:
            p = leg.get("ud_p") or 1 / leg["payout_odds"]
            filled += 1
        prod *= p * leg["payout_odds"]
    if filled == len(legs):
        return None, filled      # no leg has a kickoff price: unknown, not $0
    return cost * (prod - 1), filled


def pikkit_rows(rows: list[dict]) -> list[dict]:
    """One CLV row per bet - Kalshi/Polymarket bets and Underdog slips alike -
    with both methods. Expected profit = what the bet was worth at the
    kickoff line (fees shown separately: sportsbooks have none, the
    exchanges do)."""
    out = []
    for r in rows:
        base = {"venue": r["venue"], "market": r["market"], "label": r["label"], "sport": r["sport"],
                "type": r["type"], "origin": r["origin"], "status": r["status"], "result": r.get("result"),
                "placed_ts": r["first_ts"], "pnl": r.get("pnl")}
        if r["venue"] == "underdog" and r.get("test_entry"):
            continue    # $1 both-sides test entries: not real picks (underdog_sync.is_test_entry)
        if r["venue"] == "underdog":
            # Each leg is its own bet (Michael 2026-10-13): stake split evenly,
            # odds = its share of the payout (underdog_clv.leg_payout_odds),
            # actual P&L = the slip's real P&L split evenly (keeps totals real).
            legs = r.get("legs") or []
            n = len(legs)
            kicks = [_leg_kickoff(leg) for leg in legs]
            slip_ev = {m: _slip_ev(r["cost"], legs, kicks, m) for m in ("novig", "book")}
            mine = []
            for i, leg in enumerate(legs):
                if leg.get("beat") is None or not leg.get("payout_odds"):
                    continue
                stake, o = r["cost"] / n, leg["payout_odds"]
                breakeven = 1 / o
                # CLV (2026-10-20, Michael: "no way my clv is this bad"): your
                # odds = Underdog's OWN odds on the pick, margin removed - the
                # same comparison Pikkit makes (your odds vs the kickoff line).
                # The first version used the leg's share of the payout, which
                # needs ~53.6% per leg at 3.5x vs Underdog's ~50% fair lines, so
                # every leg started ~3.6 pts behind before the line even moved:
                # that's the payout table's cost, not line movement. It stays
                # in expected profit (below), which uses the real payout.
                your = leg.get("p_pick") or leg.get("ud_p") or breakeven
                your_bk = 1 / leg["decimal_price"] if leg.get("decimal_price") else breakeven
                kick_nv, kick_bk, est = kicks[i]
                pct = lambda k, y=your: None if k is None else k - y
                ev = lambda k: None if k is None else stake * (k * o - 1)
                mine.append({**base, "label": f'{leg["label"]} ({i + 1} of {n} · {r.get("eff_multiplier") or r.get("multiplier")}x slip)',
                            "sport": leg.get("sport") or r["sport"], "kind": "leg", "legs": 1, "stake": stake,
                            "leg_idx": i, "stat": leg.get("stat"), "player": leg.get("player"),
                            "choice": leg.get("choice"), "line": leg.get("line"),
                            "fees": 0.0, "kickoff_ts": leg.get("scheduled_ts"), "leg_result": leg.get("result"),
                            "pnl": None if r.get("pnl") is None else r["pnl"] / n,
                            "your_prob": {"novig": your, "book": your_bk},
                            "breakeven": breakeven,
                            "kick_prob": {"novig": kick_nv, "book": kick_bk},
                            "clv": {"novig": pct(kick_nv), "book": pct(kick_bk, your_bk)},
                            "beat": {"novig": leg["beat"] if kick_nv is None else kick_nv > your,
                                     "book": leg["beat"] if kick_bk is None else kick_bk > your_bk},
                            "estimated": None if est is None else est[1],
                            "ev": {"novig": ev(kick_nv), "book": ev(kick_bk)},
                            "source": leg.get("beat_basis"),
                            "line_move": leg.get("pin_line_diff") if leg.get("beat_basis") == "pinnacle_line" else leg.get("line_move"),
                            "close_line": leg.get("pin_line") if leg.get("beat_basis") == "pinnacle_line" else leg.get("close_line"),
                            "refs": {k: v for k, v in (("pinnacle", leg.get("p_close_pinnacle")),
                                                       ("kalshi", leg.get("market_p")),
                                                       ("underdog", leg.get("p_close_underdog"))) if v is not None},
                            # Underdog's own board, always shown beside the bet
                            # (Michael 2026-10-20): the pick vs. the board at
                            # kickoff - line number and price, margin removed.
                            "ud_line": {"status": leg.get("ud_status"), "pick_line": leg.get("line"),
                                        "close_line": leg.get("close_line"), "line_move": leg.get("line_move"),
                                        "pick_odds": leg.get("american_price"), "pick_p": leg.get("ud_p"),
                                        "close_p": leg.get("p_close_underdog"), "final": leg.get("close_final")}})
            # Expected profit at SLIP level (2026-10-20): an entry pays only if
            # every leg hits, so its value is cost x (multiplier x product of
            # the legs' kickoff chances - 1), not the sum of per-leg values
            # (which understates it - roughly halves it on a 2-pick). Split
            # evenly over the slip's rows, like its P&L, so totals are right.
            for m in ("novig", "book"):
                v, filled = slip_ev[m]
                for row in mine:
                    if v is not None:
                        row["ev"][m] = v / len(mine)
                    row.setdefault("ev_slip", {})[m] = None if v is None else {"value": v, "legs_without_kickoff": filled}
            out.extend(mine)
            continue
        if r.get("clv_kind") != "pregame" or r.get("clv_pts") is None:
            continue
        entry, stake = r["clv_entry"], r["clv_stake"]
        qty = stake / entry if entry else 0
        out.append({**base, "kind": "straight", "legs": 1, "stake": stake, "fees": r["clv_fees"],
                    "kickoff_ts": r.get("kickoff_ts"),
                    "your_prob": {"novig": entry, "book": entry},
                    "kick_prob": {"novig": r["close_fair"], "book": r["close_ask"]},
                    "clv": {"novig": r["close_fair"] - entry, "book": r["close_ask"] - entry},
                    "beat": {"novig": r["close_fair"] > entry, "book": r["close_ask"] > entry},
                    "refs": dict(r.get("refs") or {r["venue"]: r["close_fair"]}),
                    "ev": {"novig": qty * r["close_fair"] - stake, "book": qty * r["close_ask"] - stake}})
    out.sort(key=lambda x: x["placed_ts"], reverse=True)
    return out


# --- real start detection -------------------------------------------------------
# Found 2026-10-13 checking CLV (Michael: "make sure the clv is correct because
# it doesnt look right"): Polymarket's listed event start is sometimes WRONG -
# e.g. Rice vs East Carolina listed 20:00 UTC "start", 20:18 finish, while
# its total markets were already swinging 15-50 pts from ~17:00; a UFC fight's
# listed start was when its result came in. Then the "kickoff line" was an
# in-game or post-result price (one bet showed +53% CLV). 14 of 333 Polymarket
# pregame bets (4%, mostly tennis/soccer/CFB) had >10-pt swings in the 2h
# before their listed start; 0 of 60 Kalshi bets (milestone times are right).
# A game in play moves CONSTANTLY; a pregame line sits still apart from the
# odd one-off news jump. So: the real start is the first point where the
# price starts swinging and KEEPS swinging; the kickoff line is the last
# price before that.

ONSET_SWING = 0.08      # a 15-min price range this big counts as a swing
ONSET_REPEAT = 3        # ...and at least this many of the next 6 windows must swing
_WIN = 15 * 60


def detect_onset(points: list[tuple[float, float]]) -> float | None:
    """First time the price starts swinging AND keeps swinging (in-game), or
    None if it never does. points = [(ts, price)] sorted, ~1 per minute. Pure."""
    if len(points) < 10:
        return None
    ts = [p[0] for p in points]
    px = [p[1] for p in points]

    def swing(t0):
        vals = [p for t, p in zip(ts, px) if t0 <= t < t0 + _WIN]
        return (max(vals) - min(vals)) if len(vals) >= 2 else 0.0

    t = ts[0]
    while t < ts[-1] - _WIN:
        if swing(t) > ONSET_SWING:
            later = [swing(t + k * _WIN) for k in range(1, 7) if t + k * _WIN < ts[-1]]
            if sum(s > ONSET_SWING / 2 for s in later) >= min(ONSET_REPEAT, len(later)) and later:
                # back up to the first minute of this window that left the prior level
                start_px = [p for tt, p in zip(ts, px) if tt <= t]
                base = start_px[-1] if start_px else px[0]
                for tt, p in zip(ts, px):
                    if tt >= t and abs(p - base) > 0.02:
                        return tt
                return t
        t += 60
    return None


def _pm_points(slug: str, start: float, end: float) -> list[tuple[float, float]]:
    data = _connect("gateway.price_history.v1.PriceHistoryService/GetPriceHistory",
                    {"symbol": slug, "fidelity": 1,
                     "timestamp": {"startTimestamp": str(int(start)), "endTimestamp": str(int(end))}})
    return [(p["timestamp"], p["longPrice"]) for p in data.get("history") or [] if p.get("longPrice") is not None]


def recheck_polymarket_kickoffs(max_seconds: float = 900.0) -> dict:
    """One-off repair: re-derive every stored Polymarket event start with the
    end-too-soon check, and re-queue the CLV of any event whose start moved."""
    started = time.time()
    fills = db.list_acct_fills()
    market_of = {}
    for f in fills:
        if f["venue"] == acct.POLY and f.get("event"):
            market_of.setdefault(f["event"], f["market"])
    changed, checked = [], 0
    for k in db.list_acct_kickoffs():
        if k["venue"] != acct.POLY or time.time() - started > max_seconds:
            continue
        try:
            ko = pm_kickoff(k["event"], market_of.get(k["event"]))
        except Exception as e:  # noqa: BLE001
            log.warning("recheck failed for %s: %s", k["event"], e)
            continue
        checked += 1
        time.sleep(_PM_PAUSE)
        if (ko is None) != (k["kickoff_ts"] is None) or (ko and abs(ko - k["kickoff_ts"]) > 60):
            db.store_acct_kickoff(acct.POLY, k["event"], ko)
            changed.append((k["event"], k["kickoff_ts"], ko))
    redo = {e for e, _, _ in changed}
    markets = {f["market"] for f in fills if f["venue"] == acct.POLY and f.get("event") in redo}
    db.delete_acct_clv(acct.POLY, markets)
    return {"checked": checked, "changed": changed, "clv_requeued": len(markets)}
