"""Paper quoting test for Kalshi combos (2026-12-08, Michael: "ook do that").

Kalshi combos are sold by market makers answering a buyer's request (RFQ). bot/combo_watch.py records requests and
what the buyer finally paid; as a group buyers overpay (won 433 vs 487 expected by Dec 4), so the quoting side is the
one that can win. This asks whether WE could quote profitably, with nothing sent to Kalshi:

  1. Within seconds of a single-game sports request (all legs one game), ask Owls Insight's combo pricer
     (POST /api/v1/sgp/combo-compare, fair: true) for the sportsbooks' own same-game parlay prices on the same legs
     and Owls' fair estimate (Pinnacle no-vig legs x the books' correlation factor).
  2. Later (python -m bot.combo_quote --report), with the real fill and the real result from combo_watch: a pretend
     quote of fair x (1 + margin) "wins" the trade when it is no higher than what the buyer actually paid (we'd have
     undercut the maker who sold it); we'd have sold the combo at our quote. Profit per contract = quote - (1 if the
     combo won) - Kalshi's fee (assumed like combo_watch.combo_fee).

Caveats, also printed by the report: a real maker answers every request it wants and is chosen only when its quote is
best, so "won" here is optimistic about being chosen first and ignores how much size we'd be given; Owls' fair leans
optimistic (a book's parlay carries more margin than its singles, and the factor counts that as correlation).
Read-only: Owls pricing calls and the local combo_watch database only.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import sys
import time

import requests

from . import combo_watch as cw
from . import owls_client
from .move_lab import cluster

log = logging.getLogger("arb_bot.combo_quote")
PER_MIN = float(os.getenv("COMBO_QUOTE_PER_MIN", "12"))       # Owls pricing calls a minute (each asks every book)
MAX_AGE_S = 30                                                 # price a request only while it's this fresh
MARGINS = (0.0, 0.03, 0.05, 0.10, 0.20)
NOT_SPORTS = ("15M", "GOLD", "SILVER", "BTC", "ETH", "SOL", "XRP", "DOGE")
_bad_series: set[str] = set()                                  # series Owls said the books don't price


def conn():
    c = sqlite3.connect(cw.DB, timeout=30)
    c.execute("""CREATE TABLE IF NOT EXISTS combo_quote (
        rfq_id TEXT PRIMARY KEY, ts REAL, status TEXT, fair_p REAL, fair_why TEXT, corr REAL,
        best_book TEXT, best_dec REAL, books TEXT, venue_price REAL, n_legs INT)""")
    return c


def single_game_sports(legs: list[dict]) -> bool:
    """All legs from one game, a sports series the books might price. Pure."""
    if len(legs) < 2 or len({cw.game_of(lg["event"]) for lg in legs}) != 1:
        return False
    series = {lg["ticker"].split("-")[0] for lg in legs}
    return not any(any(x in s for x in NOT_SPORTS) for s in series) and not (series & _bad_series)


def price(legs: list[dict]) -> dict:
    """One Owls combo-compare call -> a row for combo_quote (never raises on a refusal)."""
    r = requests.post(owls_client.BASE + "/api/v1/sgp/combo-compare", timeout=30,
                      headers={"Authorization": f"Bearer {owls_client.api_key()}"},
                      json={"venue": "kalshi", "fair": True,
                            "legs": [{"marketTicker": lg["ticker"], "side": lg["side"]} for lg in legs]})
    if r.status_code == 429:
        raise RuntimeError(f"rate limited, retry after {r.headers.get('Retry-After')}")
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not j.get("success"):
        for lg in ((j.get("combo") or {}).get("legs") or []):
            if lg.get("why") and "not a market the sportsbooks price" in lg["why"]:
                _bad_series.add(lg["marketTicker"].split("-")[0])
        return {"status": j.get("code") or f"http {r.status_code}"}
    cmp = j.get("compare") or j                    # the books' prices sit under "compare" (checked live 2026-12-08)
    fair = cmp.get("fair") or j.get("fair") or {}
    books = {b["book"]: ((b.get("result") or {}).get("sgp") or {}).get("decimal")
             for b in cmp.get("books") or [] if b.get("status") == "priced"}
    best = cmp.get("best") or {}
    return {"status": "priced" if books else "no book priced", "fair_p": ((fair.get("price") or {}).get("probability")),
            "fair_why": fair.get("why"), "corr": (fair.get("basis") or {}).get("correlationFactor"),
            "best_book": best.get("book"), "best_dec": best.get("decimal"), "books": json.dumps(books),
            "venue_price": (j.get("venuePrice") or {}).get("price") if isinstance(j.get("venuePrice"), dict) else j.get("venuePrice")}


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    c = conn()
    gap = 60.0 / PER_MIN
    last_log, n_ok, n_try = time.time(), 0, 0
    log.info("combo quote test started (paper, read-only), %.0f pricing calls a minute", PER_MIN)
    while True:
        t0 = time.time()
        row = None
        for rid, ts, legs in c.execute("""SELECT id, ts, legs FROM rfq WHERE ts > ? AND id NOT IN (SELECT rfq_id FROM combo_quote)
                                          ORDER BY ts DESC LIMIT 200""", (t0 - MAX_AGE_S,)):
            L = json.loads(legs)
            if single_game_sports(L):
                row = (rid, L)
                break
        if row is None:
            time.sleep(1.0)
            continue
        rid, L = row
        try:
            out = price(L)
        except Exception as e:  # noqa: BLE001 - network / rate limit: wait and go on
            log.warning("pricing %s: %s", rid, e)
            time.sleep(30)
            continue
        n_try += 1
        n_ok += out.get("status") == "priced"
        c.execute("""INSERT OR REPLACE INTO combo_quote (rfq_id, ts, status, fair_p, fair_why, corr, best_book, best_dec,
                     books, venue_price, n_legs) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                  (rid, time.time(), out.get("status"), out.get("fair_p"), out.get("fair_why"), out.get("corr"),
                   out.get("best_book"), out.get("best_dec"), out.get("books"), out.get("venue_price"), len(L)))
        c.commit()
        if time.time() - last_log > 600:
            log.info("priced %d of %d requests in the last 10 min; skipping series %s", n_ok, n_try, sorted(_bad_series)[:30])
            last_log, n_ok, n_try = time.time(), 0, 0
        time.sleep(max(0.0, gap - (time.time() - t0)))


# --- report ------------------------------------------------------------------------------------------------------

def rows(db: str | None = None) -> list[dict]:
    c = sqlite3.connect(f"file:{db or cw.DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    out = [dict(r) for r in c.execute("""SELECT q.*, r.ts AS req_ts, r.fill_price, r.fill_count, r.result, r.legs,
        r.indep_mid, r.first_game FROM combo_quote q JOIN rfq r ON r.id = q.rfq_id""")]
    c.close()
    return out


def fair_of(r: dict) -> tuple[float | None, str]:
    """Owls' fair chance when it has one; else Kalshi's own leg mids multiplied x the books' correlation factor (Owls
    has no fair when Pinnacle doesn't price a leg - most props / alternate lines; Kalshi prop mids are well
    calibrated, bot/kalshi_backtest). Pure."""
    if r.get("fair_p"):
        return r["fair_p"], "owls"
    if r.get("indep_mid") and r.get("corr"):
        return min(.99, r["indep_mid"] * r["corr"]), "kalshi legs x book correlation"
    return None, "none"


def evaluate(rs: list[dict], margin: float) -> dict:
    """Paper quoting at fair x (1 + margin) on traded, settled requests. Pure."""
    won = [r for r in rs if r["fair"] and r["fill_price"] is not None and r["result"] in ("yes", "no")
           and min(.99, r["fair"] * (1 + margin)) <= r["fill_price"]]
    pnl = []
    for r in won:
        q = min(.99, r["fair"] * (1 + margin))
        pnl.append((r["first_game"], q - (r["result"] == "yes") - cw.combo_fee(q), q))
    ci = cluster([(g, p, 1.0) for g, p, _ in pnl]) if pnl else None
    return {"n": len(won), "games": len({g for g, _, _ in pnl}), "per_contract": ci,
            "staked": sum(1 - q for _, _, q in pnl), "profit": sum(p for _, p, _ in pnl),
            "said": sum(r["fair"] for r in won), "hit": sum(r["result"] == "yes" for r in won)}


def report():
    rs = rows()
    st = {}
    for r in rs:
        st[r["status"]] = st.get(r["status"], 0) + 1
    print(f"combo quote test: {len(rs)} single-game requests sent to Owls; {st}")
    for r in rs:
        r["fair"], r["fair_src"] = fair_of(r)
    pr = [r for r in rs if r["status"] == "priced" and r["fair"]]
    src = {}
    for r in pr:
        src[r["fair_src"]] = src.get(r["fair_src"], 0) + 1
    print(f"  fair price from: {src}")
    tr = [r for r in pr if r["fill_price"] is not None]
    se = [r for r in tr if r["result"] in ("yes", "no")]
    print(f"  priced with a fair price {len(pr)}, traded on Kalshi {len(tr)}, settled {len(se)}")
    if tr:
        over = [r["fill_price"] / r["fair"] - 1 for r in tr]
        over.sort()
        print(f"  buyer paid vs Owls fair: median {over[len(over) // 2]:+.1%}")
        bk = [r for r in tr if r["best_dec"]]
        if bk:
            d = sorted(r["fill_price"] * r["best_dec"] - 1 for r in bk)
            print(f"  Kalshi fill vs best sportsbook parlay (same legs): median {d[len(d) // 2]:+.1%} (+ = Kalshi dearer)")
    if se:
        said, hit = sum(r["fair"] for r in se), sum(r["result"] == "yes" for r in se)
        print(f"  Owls fair said {said:.1f} of {len(se)} would win, {hit} did")
        print("  paper quotes at fair x (1 + margin): trades won, profit per $1 contract (95% range by game)")
        for m in MARGINS:
            e = evaluate(se, m)
            pc = e["per_contract"]
            rng = "" if not pc or pc[1] is None else f" ({pc[1]:+.3f}..{pc[2]:+.3f})"
            print(f"    +{m:.0%}: won {e['n']:4} ({e['games']} games)  said {e['said']:.1f} hit {e['hit']}  "
                  f"profit {e['profit']:+.2f} per 1-contract trade avg {pc[0] if pc else 0:+.3f}{rng}")
    print("  Caveats: 'won' assumes our lower quote would have been chosen and filled at full size; Owls' fair leans"
          " optimistic (book parlay margin counted as correlation); fee assumed 0.07 x P x (1-P).")


if __name__ == "__main__":
    report() if "--report" in sys.argv else run()
