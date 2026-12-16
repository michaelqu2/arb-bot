"""Real Kalshi spread-combo buyer (2026-12-15, Michael: "i am definitely ok of sending real quotes. 5$ combos is fine
too with some sort of caps").

Why: all-spread combos traded on Kalshi paid buyers +18-22% (bot/combo_watch.py, registered batch 4: +22.5%, range
+1..+44 over 115 games), and single spread legs priced 75-92c were ~2.7% cheap vs Kalshi's own mid, college basketball
+4.4%, small lines +3-4%, NBA / NFL slightly dear (tools/spread_legs.py). Not proven for our own fills - this is a small,
capped real test that also shows what market makers actually quote us.

What it does, one attempt every ATTEMPT_EVERY_S:
  1. builds a 2-leg combo from two different PRE-GAME games (the "core rule", combo_watch REG6 sp_core): each leg a
     full-game spread priced 70-92c at Kalshi's mid, line under 5 points, college basketball / college football / NHL /
     soccer and other leagues - never NBA or NFL;
  2. creates (or looks up) the combo market in Kalshi's cross-category collection, re-reads both legs' order books;
  3. sends a request for quote (RFQ) for STAKE dollars (fees included);
  4. waits up to QUOTE_WAIT_S for quotes and accepts the best YES quote only if it's at most MAX_MARKUP x the legs' mids
     multiplied (and the mode is "live" and every cap allows);
  5. deletes the RFQ, records everything (every quote seen, even unaccepted ones - the price data is the point), and
     later grades the combo from Kalshi's settlement.
Caps: STAKE per combo, MAX_FILLS_PER_DAY, MAX_SPEND_PER_DAY, MAX_OPEN_USD (unsettled cost), MAX_LOSS_PER_DAY (stop for
the day), MAX_RFQS_PER_DAY, each game at most once a day. Mode COMBO_BUY_MODE: off | quotes (RFQs, never accepts) |
live. A file data/combo_buy.STOP stops it. `python -m bot.combo_buy` runs it; `--report` prints the record.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import sqlite3
import time
from datetime import datetime

import requests

from . import combo_watch as cw
from .kalshi_auth import auth_headers

log = logging.getLogger("arb_bot.combo_buy")

DB = os.path.join(os.path.dirname(__file__), "..", "data", "combo_buy.db")
STOP_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "combo_buy.STOP")
COLLECTION = "KXMVECROSSCATEGORY-R"

MODE = (os.getenv("COMBO_BUY_MODE") or "off").lower()
STAKE = float(os.getenv("COMBO_BUY_STAKE") or 5)
MAX_FILLS_PER_DAY = int(os.getenv("COMBO_BUY_MAX_FILLS") or 6)
MAX_SPEND_PER_DAY = float(os.getenv("COMBO_BUY_MAX_SPEND") or 30)
MAX_OPEN_USD = float(os.getenv("COMBO_BUY_MAX_OPEN") or 40)
MAX_LOSS_PER_DAY = float(os.getenv("COMBO_BUY_MAX_LOSS") or 20)
MAX_RFQS_PER_DAY = int(os.getenv("COMBO_BUY_MAX_RFQS") or 60)
MAX_MARKUP = float(os.getenv("COMBO_BUY_MAX_MARKUP") or 1.03)
ATTEMPT_EVERY_S = float(os.getenv("COMBO_BUY_EVERY_S") or 600)
QUOTE_WAIT_S = 30
EXEC_WAIT_S = 20
LEG_MIN, LEG_MAX, MAX_LINE = 0.70, 0.92, 5.0
MAX_GAP = 0.04                   # a leg's bid/ask gap above this: its mid isn't a usable price
LEAD_MIN_S, LEAD_MAX_S = 30 * 60, 24 * 3600
NO_LEAGUES = ("KXNBA", "KXNFL")

S = requests.Session()


# --- Kalshi calls --------------------------------------------------------------------------------------------------

def call(method: str, path: str, body: dict | None = None, **params) -> tuple[int, dict | None]:
    """Signed request; (status code, json or None). Retries 429 / network errors a few times."""
    for attempt in range(4):
        try:
            h = auth_headers(method, cw.API + path)
            r = S.request(method, cw.HOST + cw.API + path, headers=h, json=body, timeout=20,
                          params={k: v for k, v in params.items() if v is not None} or None)
        except requests.RequestException:
            time.sleep(2 + 2 * attempt)
            continue
        if r.status_code == 429 and "open_rfq_limit" not in r.text:
            time.sleep(2 + 3 * attempt)
            continue
        try:
            j = r.json() if r.text else None
        except ValueError:
            j = None
        if r.status_code >= 400:
            log.warning("%s %s -> %s %s", method, path, r.status_code, r.text[:200])
        return r.status_code, j
    return 0, None


def book(ticker: str) -> tuple[float, float] | None:
    code, j = call("GET", f"/markets/{ticker}/orderbook")
    return cw.book_bid_ask((j or {}).get("orderbook_fp") or {}) if code == 200 else None


# --- picking legs --------------------------------------------------------------------------------------------------

def line_of(ticker: str) -> float | None:
    """Kalshi spread rung 'TEAM5' = wins by more than 4.5. Pure."""
    d = "".join(ch for ch in ticker.rsplit("-", 1)[-1] if ch.isdigit())
    return int(d) - 0.5 if d else None


def allowed_event(ev: str) -> bool:
    """Full-game spread events outside the NBA and NFL. Pure."""
    s = ev.split("-")[0]
    return s.endswith("SPREAD") and not any(x in s for x in ("1H", "2H", "1Q", "1P")) and not s.startswith(NO_LEAGUES)


def leg_options(markets: list[dict]) -> list[dict]:
    """Every (rung, side) whose chance at the mid is 70-92c, line under 5, tight book. Pure."""
    out = []
    for m in markets:
        try:
            bid, ask = float(m.get("yes_bid_dollars") or 0), float(m.get("yes_ask_dollars") or 0)
        except (TypeError, ValueError):
            continue
        ln = line_of(m["ticker"])
        if not (0 < bid < ask < 1) or ask - bid > MAX_GAP or ln is None or ln >= MAX_LINE or m.get("status") not in (None, "active", "open"):
            continue
        mid = (bid + ask) / 2
        for side, p in (("yes", mid), ("no", 1 - mid)):
            if LEG_MIN <= p <= LEG_MAX:
                out.append({"market_ticker": m["ticker"], "event_ticker": m["event_ticker"], "side": side, "p": p, "line": ln})
    return out


def candidates(now: float) -> list[dict]:
    """One best leg per allowed pre-game spread event in the collection (closest to the middle of 75-92c)."""
    code, j = call("GET", f"/multivariate_event_collections/{COLLECTION}")
    if code != 200:
        return []
    evs = [e["ticker"] for e in ((j or {}).get("multivariate_contract") or {}).get("associated_events") or [] if allowed_event(e["ticker"])]
    out = []
    for ev in evs:
        st = cw.game_start(ev, now)
        if st is None or not LEAD_MIN_S <= st - now <= LEAD_MAX_S:
            continue
        code, mj = call("GET", "/markets", event_ticker=ev, limit=100)
        opts = leg_options((mj or {}).get("markets") or []) if code == 200 else []
        if opts:
            best = min(opts, key=lambda o: abs(o["p"] - 0.835))
            out.append(best | {"start": st, "game": cw.game_of(ev)})
        time.sleep(0.05)
    return out


def pick_pair(legs: list[dict], used_games: set) -> list[dict] | None:
    """Two legs from different games, neither used today. Random among the fresh ones. Pure-ish (random)."""
    fresh = [x for x in legs if x["game"] not in used_games]
    random.shuffle(fresh)
    for i, a in enumerate(fresh):
        for b in fresh[i + 1:]:
            if a["game"] != b["game"]:
                return [a, b]
    return None


def fee(p: float) -> float:
    """Kalshi's usual taker fee per contract (combo fee not published - assumed). Pure."""
    return 0.07 * p * (1 - p)


def buy_yes_prices(quotes: list[dict]) -> list[tuple[float, dict]]:
    """(price WE pay per YES contract, quote) for every open quote. A quote's yes_bid is the maker BUYING YES; to buy YES
    we take its NO bid, paying 1 - no_bid (live probe 2026-12-15: accepting "yes" on yes_bid 0.69 filled us NO at 0.31).
    Pure."""
    out = []
    for q in quotes:
        try:
            nb = float(q.get("no_bid_dollars") or 0)
        except (TypeError, ValueError):
            continue
        if q.get("status") == "open" and 0 < nb < 1:
            out.append((round(1 - nb, 4), q))
    return out


def accept_ok(q_yes: float, legs_mid: float, markup: float = MAX_MARKUP) -> bool:
    """Take a YES quote only up to markup x the legs' mids multiplied. Pure."""
    return 0 < q_yes <= legs_mid * markup


# --- record --------------------------------------------------------------------------------------------------------

SCHEMA = """CREATE TABLE IF NOT EXISTS buys (id INTEGER PRIMARY KEY, ts REAL, mode TEXT, combo TEXT, legs TEXT, legs_mid REAL,
 cap REAL, rfq_id TEXT, quotes TEXT, best_yes REAL, n_quotes INTEGER, accepted INTEGER DEFAULT 0, quote_id TEXT,
 status TEXT, contracts REAL, cost REAL, fee REAL, fill_price REAL, games TEXT, start REAL, result TEXT, pnl REAL, settled_ts REAL, note TEXT)"""


def conn():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute(SCHEMA)
    c.commit()
    return c


def _day_start(now: float) -> float:
    d = datetime.fromtimestamp(now)
    return datetime(d.year, d.month, d.day).timestamp()


def caps(c, now: float) -> str | None:
    """Why no new real buy may happen now, or None."""
    if os.path.exists(STOP_FILE):
        return "stop file"
    d0 = _day_start(now)
    fills, spend = c.execute("SELECT COUNT(*), COALESCE(SUM(cost + COALESCE(fee,0)),0) FROM buys WHERE accepted=1 AND contracts>0 AND ts>=?", (d0,)).fetchone()
    if fills >= MAX_FILLS_PER_DAY:
        return f"{fills} buys today (cap {MAX_FILLS_PER_DAY})"
    if spend + STAKE > MAX_SPEND_PER_DAY:
        return f"${spend:.2f} spent today (cap ${MAX_SPEND_PER_DAY:g})"
    open_usd = c.execute("SELECT COALESCE(SUM(cost + COALESCE(fee,0)),0) FROM buys WHERE accepted=1 AND contracts>0 AND result IS NULL").fetchone()[0]
    if open_usd + STAKE > MAX_OPEN_USD:
        return f"${open_usd:.2f} still open (cap ${MAX_OPEN_USD:g})"
    lost = c.execute("SELECT COALESCE(SUM(pnl),0) FROM buys WHERE settled_ts>=?", (d0,)).fetchone()[0]
    if lost <= -MAX_LOSS_PER_DAY:
        return f"lost ${-lost:.2f} today (cap ${MAX_LOSS_PER_DAY:g})"
    return None


# --- one attempt ---------------------------------------------------------------------------------------------------

def attempt(c, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    d0 = _day_start(now)
    if c.execute("SELECT COUNT(*) FROM buys WHERE ts>=? AND rfq_id IS NOT NULL", (d0,)).fetchone()[0] >= MAX_RFQS_PER_DAY:
        return None
    used = set()
    for (g,) in c.execute("SELECT games FROM buys WHERE ts>=?", (d0,)):
        used |= set(json.loads(g or "[]"))
    pair = pick_pair(candidates(now), used)
    if not pair:
        log.info("combo buy: no pair of qualifying spread legs right now")
        return None
    # fresh order books for both legs
    mids = []
    for lg in pair:
        ba = book(lg["market_ticker"])
        if not ba or ba[1] - ba[0] > MAX_GAP:
            return _save(c, now, pair, None, note="leg book gone or wide")
        m = (ba[0] + ba[1]) / 2
        m = m if lg["side"] == "yes" else 1 - m
        if not LEG_MIN <= m <= LEG_MAX:
            return _save(c, now, pair, None, note=f"leg moved to {m:.3f}")
        mids.append(m)
    legs_mid = math.prod(mids)
    code, mk = call("POST", f"/multivariate_event_collections/{COLLECTION}",
                    {"selected_markets": [{k: lg[k] for k in ("market_ticker", "event_ticker", "side")} for lg in pair]})
    if code != 200 or not (mk or {}).get("market_ticker"):
        return _save(c, now, pair, None, legs_mid=legs_mid, note=f"combo market not made ({code})")
    combo = mk["market_ticker"]
    code, rj = call("POST", "/communications/rfqs", {"market_ticker": combo, "rest_remainder": False,
                                                     "target_cost_dollars": f"{STAKE:.2f}"})
    if code not in (200, 201) or not (rj or {}).get("id"):
        return _save(c, now, pair, combo, legs_mid=legs_mid, note=f"RFQ not created ({code} {(rj or {}).get('code', '')})")
    rfq = rj["id"]
    cap = legs_mid * MAX_MARKUP
    seen: dict = {}
    best = None
    accepted = None
    t_end = time.time() + QUOTE_WAIT_S
    while time.time() < t_end:
        time.sleep(1.5)
        code, qj = call("GET", "/communications/quotes", rfq_id=rfq, rfq_user_filter="self", limit=100)
        for q in (qj or {}).get("quotes") or []:
            seen[q["id"]] = {k: q.get(k) for k in ("id", "creator_id", "yes_bid_dollars", "no_bid_dollars", "contracts_fp", "status", "created_ts")}
        yes = buy_yes_prices((qj or {}).get("quotes") or [])
        if yes:
            best = min(yes, key=lambda x: x[0])
            if MODE == "live" and accept_ok(best[0], legs_mid) and caps(c, now) is None:
                # Accepting the maker's NO bid = we buy YES at 1 - no_bid (accepting "yes" SELLS us YES - checked live 12-15).
                code, _ = call("PUT", f"/communications/rfqs/{rfq}/quotes/{best[1]['id']}/accept", {"accepted_side": "no"})
                if code in (200, 204):
                    accepted = best[1]
                break
    status, contracts, cost, fee_paid, fill_px, note = None, 0.0, 0.0, 0.0, None, None
    if accepted:
        status = "accepted"
        order_id = None
        t_end = time.time() + EXEC_WAIT_S
        while time.time() < t_end:
            time.sleep(1.0)
            code, qj = call("GET", "/communications/quotes", rfq_id=rfq, rfq_user_filter="self", limit=100)
            q = next((x for x in (qj or {}).get("quotes") or [] if x.get("status") in ("executed", "cancelled") or x["id"] == accepted["id"]), None)
            if q and q.get("rfq_creator_order_id"):
                order_id = q["rfq_creator_order_id"]
            if q and q.get("status") in ("executed", "cancelled"):
                status = q["status"]
                break
        time.sleep(1.0)
        contracts, cost, fee_paid, fill_px, wrong = fills_for(combo, order_id)
        if contracts > 0:
            status = "filled"
        pos = position(combo)
        if contracts > 0 and (pos is None or pos < contracts - 1e-6):
            wrong = wrong or contracts
            log.error("combo buy: position %s after buying %g YES", pos, contracts)
        if wrong:
            note = f"{wrong:g} contracts not on the YES side / position check failed - STOPPED"
            open(STOP_FILE, "w").write(note + "\n")
            log.error("combo buy: %s", note)
    call("DELETE", f"/communications/rfqs/{rfq}")
    if contracts and fill_px is not None and best and fill_px > best[0] + 0.02:
        note = f"filled at {fill_px:.3f}, above the accepted {best[0]:.3f} - STOPPED"
        open(STOP_FILE, "w").write(note + "\n")
        log.error("combo buy: %s", note)
    if contracts and cost + fee_paid > STAKE * 1.5:
        note = f"cost ${cost + fee_paid:.2f} > 1.5x stake - STOPPED"
        open(STOP_FILE, "w").write(note + "\n")
        log.error("combo buy: %s", note)
    return _save(c, now, pair, combo, legs_mid=legs_mid, cap=cap, rfq=rfq, quotes=list(seen.values()), best=best[0] if best else None,
                 accepted=accepted, status=status or ("no quotes" if not seen else "not taken"), contracts=contracts, cost=cost, fee_paid=fee_paid,
                 fill_px=fill_px, note=note)


def fills_for(ticker: str, order_id: str | None = None) -> tuple[float, float, float, float | None, float]:
    """(YES contracts, cost $, fees $, average YES price, contracts filled on the NO side) of our fills in a combo
    market - only the fills of `order_id` when given (the same leg pair can map to a combo we traded before)."""
    code, j = call("GET", "/portfolio/fills", ticker=ticker, limit=100)
    return sum_fills((j or {}).get("fills") or [], order_id)


def position(ticker: str) -> float | None:
    """Our net position in a market (+ = YES), or None."""
    code, j = call("GET", "/portfolio/positions", ticker=ticker)
    for m in (j or {}).get("market_positions") or []:
        if m.get("ticker") == ticker:
            return float(m.get("position_fp") or 0)
    return 0.0 if code == 200 else None


def sum_fills(fills: list[dict], order_id: str | None = None) -> tuple[float, float, float, float | None, float]:
    """Pure part of fills_for."""
    n = cost = fees = wrong = 0.0
    for f in fills:
        if order_id and f.get("order_id") != order_id:
            continue
        q = float(f.get("count_fp") or f.get("count") or 0)
        fees += float(f.get("fee_cost") or f.get("fee_cost_dollars") or 0)
        # `side` = the contract received and its price is on that side; `action` can read "sell" when the fill nets
        # against an opposite holding (live 12-15: a YES buy closing a NO showed side yes / action sell), so it's ignored.
        if (f.get("side") or f.get("outcome_side")) != "yes":
            wrong += q
            continue
        n += q
        cost += q * float(f.get("yes_price_dollars") or 0)
    return n, cost, fees, (cost / n if n else None), wrong


def _save(c, now, pair, combo, legs_mid=None, cap=None, rfq=None, quotes=None, best=None, accepted=None, status=None,
          contracts=0.0, cost=0.0, fee_paid=0.0, fill_px=None, note=None) -> dict:
    rec = {"ts": now, "mode": MODE, "combo": combo, "legs": json.dumps(pair), "legs_mid": legs_mid, "cap": cap, "rfq_id": rfq,
           "quotes": json.dumps(quotes or []), "best_yes": best, "n_quotes": len(quotes or []), "accepted": int(bool(accepted)),
           "quote_id": (accepted or {}).get("id"), "status": status or note, "contracts": contracts, "cost": cost, "fee": fee_paid,
           "fill_price": fill_px, "games": json.dumps([lg["game"] for lg in pair]), "start": min(lg["start"] for lg in pair), "note": note}
    c.execute(f"INSERT INTO buys ({','.join(rec)}) VALUES ({','.join('?' * len(rec))})", list(rec.values()))
    c.commit()
    log.info("combo buy: %s | legs %s | mid %.3f best %s | %s", combo, " + ".join(f"{lg['market_ticker']} {lg['side']}" for lg in pair),
             legs_mid or 0, best, rec["status"])
    return rec


def settle(c, now: float | None = None) -> int:
    now = time.time() if now is None else now
    n = 0
    for r in c.execute("SELECT id, combo, cost, fee, contracts FROM buys WHERE accepted=1 AND contracts>0 AND result IS NULL AND start<?",
                       (now - 3 * 3600,)).fetchall():
        code, j = call("GET", f"/markets/{r['combo']}")
        res = ((j or {}).get("market") or {}).get("result")
        if res in ("yes", "no"):
            pnl = (r["contracts"] if res == "yes" else 0) - r["cost"] - (r["fee"] or 0)
            c.execute("UPDATE buys SET result=?, pnl=?, settled_ts=? WHERE id=?", (res, pnl, now, r["id"]))
            n += 1
    c.commit()
    return n


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    c = conn()
    log.info("combo buy started: mode=%s stake=$%g caps: %d buys/$%g a day, $%g open, $%g loss/day, markup <= %.2f",
             MODE, STAKE, MAX_FILLS_PER_DAY, MAX_SPEND_PER_DAY, MAX_OPEN_USD, MAX_LOSS_PER_DAY, MAX_MARKUP)
    while True:
        now = time.time()
        try:
            settle(c, now)
            if MODE in ("quotes", "live") and not os.path.exists(STOP_FILE):
                attempt(c, now)
        except Exception:  # noqa: BLE001 - one bad attempt must not stop the loop
            log.exception("combo buy attempt")
        time.sleep(ATTEMPT_EVERY_S * random.uniform(0.8, 1.2))


def report():
    c = conn()
    rows = [dict(r) for r in c.execute("SELECT * FROM buys ORDER BY ts")]
    print(f"{len(rows)} attempts; RFQs {sum(1 for r in rows if r['rfq_id'])}; with quotes {sum(1 for r in rows if r['n_quotes'])}; "
          f"bought {sum(1 for r in rows if r['contracts'])}")
    q = [r for r in rows if r["best_yes"] and r["legs_mid"]]
    if q:
        mk = sorted(r["best_yes"] / r["legs_mid"] for r in q)
        print(f"best quote vs legs multiplied: median x{mk[len(mk) // 2]:.3f}, best x{mk[0]:.3f}, worst x{mk[-1]:.3f} ({len(mk)} RFQs)")
    b = [r for r in rows if r["contracts"]]
    s = [r for r in b if r["result"]]
    if b:
        print(f"spent ${sum(r['cost'] + (r['fee'] or 0) for r in b):.2f} on {len(b)} combos; settled {len(s)}: "
              f"won {sum(r['result'] == 'yes' for r in s)}, P&L ${sum(r['pnl'] for r in s):+.2f}")
    for r in rows[-15:]:
        legs = " + ".join(f"{x['market_ticker'].split('-', 1)[1]} {x['side']} {x['p']:.2f}" for x in json.loads(r["legs"]))
        print(f"  {datetime.fromtimestamp(r['ts']):%m-%d %H:%M} {legs} | mid {r['legs_mid'] or 0:.3f} best {r['best_yes']} | {r['status']}"
              + (f" | {r['contracts']:g} @ {r['fill_price']:.3f} {r['result'] or ''} {'' if r['pnl'] is None else f'{r[chr(112)+chr(110)+chr(108)]:+.2f}'}" if r["contracts"] else ""))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--once", action="store_true", help="one attempt now, then exit")
    a = ap.parse_args()
    if a.report:
        report()
    elif a.once:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        print(attempt(conn()))
    else:
        run()
