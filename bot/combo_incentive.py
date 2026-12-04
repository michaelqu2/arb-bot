"""Watcher for Kalshi's Sports Prop Combo Component Legs Liquidity Incentive Program - read-only, paper
(2026-12-04, Michael: "build the combo incentive program watcher too").

The program (CFTC filing of 2026-09-02, in effect from ~2026-09-16 until 2027-01-01 unless changed):
  - every combo ("Sports Prop Combo Market") with at least one prop leg funds a pool = 25% (CLIFF) of the fees
    Kalshi collected on that combo, scaled by the fraction of its legs that are eligible (props and part-of-game
    lines; NOT a full-game winner / spread / total);
  - the pool is shared among makers on the eligible legs by score S = prod(1 + F_i) - 1, F_i = your share of the
    leg's maker volume (only volume after the scheduled start counts once the game is live); score under 0.01 = 0;
  - paid monthly as bonus credit; one leg's maker volume is scored separately in every combo it appears in.

What this estimates, from the combos bot/combo_watch.py records (a SAMPLE of all combo requests):
  - each traded combo's fee: count x 0.07 x P x (1 - P). ASSUMPTION - Kalshi's combo fee schedule isn't
    confirmed; if combos carry a different fee every number here scales with it;
  - the sample is scaled up by combo_watch's own count of how many requests it saw vs recorded (table seen_rate);
  - each eligible leg's slice = pool / eligible legs (the score formula is multiplicative, so this is an
    approximation for a maker active on one leg);
  - each leg's total traded volume from Kalshi (every trade has one maker, so volume = maker volume), and
    the reward per maker contract = the leg's scaled slice / its volume. A leg with ~0 volume: the first maker
    volume there takes most of that slice - shown separately, not as a number.
Nothing is sent to Kalshi but reads. `python -m bot.combo_incentive [--refresh]`.
"""
from __future__ import annotations

import collections
import json
import os
import re
import sqlite3
import sys
import time

import requests

DB = os.path.join(os.path.dirname(__file__), "..", "data", "combo_watch.db")
OUT = os.path.join(os.path.dirname(__file__), "..", "data", "combo_incentive.json")
BASE = "https://api.elections.kalshi.com/trade-api/v2"
CLIFF = 0.25
FEE_COEF = 0.07            # assumed combo fee: 0.07 x P x (1-P) per contract (not confirmed for combos)
DAYS = 7
PERIOD_RE = re.compile(r"(1H|2H|1Q|2Q|3Q|4Q|F5|F3|F7|1P|2P|3P|TEAMTOTAL|TT$|1HTOTAL|1HSPREAD)")


def eligible(ticker: str) -> bool:
    """A prop / part-of-game leg counts; a full-game winner, spread or total doesn't (filing, section 2). Pure."""
    s = ticker.split("-")[0].upper()
    if PERIOD_RE.search(s):
        return True
    if s.endswith(("GAME", "MATCH")) or re.fullmatch(r"KX[A-Z]+(SPREAD|TOTAL)", s):
        return False
    return True


def kind(ticker: str) -> str:
    from .combo_watch import _kind
    k = _kind(ticker)
    return "part of game" if k in ("winner", "spread", "total", "other") and eligible(ticker) and PERIOD_RE.search(ticker.split("-")[0].upper()) else k


def est_fee(price: float, count: float) -> float:
    return count * FEE_COEF * price * (1 - price)


def sample_scale(c, since: float) -> float | None:
    """All requests seen / requests recorded, from combo_watch's own counts. None before it has any."""
    try:
        r = c.execute("SELECT SUM(seen), SUM(recorded) FROM seen_rate WHERE ts >= ?", (since,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return r[0] / r[1] if r and r[0] and r[1] else None


def volumes(tickers: list[str]) -> dict:
    out = {}
    s = requests.Session()
    for i in range(0, len(tickers), 100):
        try:
            j = s.get(f"{BASE}/markets", params={"tickers": ",".join(tickers[i:i + 100]), "limit": 100}, timeout=20).json()
        except Exception:  # noqa: BLE001 - a bad page is skipped, the rest still count
            continue
        for m in j.get("markets") or []:
            try:
                out[m["ticker"]] = float(m.get("volume_fp") or 0)
            except (TypeError, ValueError):
                pass
        time.sleep(0.2)
    return out


def estimate(rows: list[dict], vol: dict, scale: float | None, days: float) -> dict:
    """rows = traded combos (legs json, fill_price, fill_count, ts). Pure."""
    legs_pool = collections.defaultdict(float)
    legs_combos = collections.Counter()
    pool_sampled = fees_sampled = 0.0
    n_combo = n_prop = 0
    by_kind = collections.defaultdict(float)
    for r in rows:
        legs = json.loads(r["legs"])
        el = [lg for lg in legs if eligible(lg["ticker"])]
        if not el or not r["fill_count"]:
            continue
        n_combo += 1
        fee = est_fee(r["fill_price"], r["fill_count"])
        pool = fee * CLIFF * len(el) / len(legs)
        fees_sampled += fee
        pool_sampled += pool
        n_prop += 1
        for lg in el:
            legs_pool[lg["ticker"]] += pool / len(el)
            legs_combos[lg["ticker"]] += 1
            by_kind[kind(lg["ticker"])] += pool / len(el)
    k = scale or 1.0
    per_leg = []
    for t, p in legs_pool.items():
        v = vol.get(t)
        per_leg.append({"ticker": t, "kind": kind(t), "combos": legs_combos[t], "pool": p * k, "volume": v,
                        "per_contract": (p * k / v) if v and v >= 1 else None})
    priced = [x for x in per_leg if x["per_contract"] is not None]
    vol_tot = sum(x["volume"] for x in priced) or 0
    weighted = sum(x["pool"] for x in priced) / vol_tot if vol_tot else None
    quiet = [x for x in per_leg if x["volume"] is not None and x["volume"] < 1]
    priced.sort(key=lambda x: -x["per_contract"])
    med = sorted(x["per_contract"] for x in priced)[len(priced) // 2] if priced else None
    return {"days": days, "scale": scale, "combos_traded_sampled": n_combo, "fees_sampled": fees_sampled,
            "pool_sampled": pool_sampled, "pool_per_day": pool_sampled * k / days,
            "pool_month": pool_sampled * k / days * 30, "legs": len(per_leg), "legs_priced": len(priced),
            "per_contract_weighted": weighted, "per_contract_median": med,
            "quiet_legs": len(quiet), "quiet_pool_per_day": sum(x["pool"] for x in quiet) / days,
            "by_kind": sorted(({"kind": kk, "pool_per_day": v * k / days} for kk, v in by_kind.items()), key=lambda x: -x["pool_per_day"]),
            "top": priced[:20], "top_quiet": sorted(quiet, key=lambda x: -x["pool"])[:15]}


def refresh(days: float = DAYS) -> dict:
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    since = time.time() - days * 86400
    rows = [dict(r) for r in c.execute("SELECT legs, fill_price, fill_count, ts FROM rfq WHERE fill_price IS NOT NULL AND ts >= ?", (since,))]
    scale = sample_scale(c, since)
    c.close()
    tick = sorted({lg["ticker"] for r in rows for lg in json.loads(r["legs"]) if eligible(lg["ticker"])})
    est = estimate(rows, volumes(tick), scale, days)
    est["ts"] = time.time()
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(est, f)
    os.replace(tmp, OUT)
    return est


def load() -> dict | None:
    try:
        with open(OUT) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def report(e: dict):
    c = lambda x: "—" if x is None else f"{100 * x:.2f}c"  # noqa: E731
    print(f"Combo-leg incentive, last {e['days']:.0f} days. Sample scale: {'not measured yet (numbers are the sample only)' if not e['scale'] else f'x{e[chr(115)+chr(99)+chr(97)+chr(108)+chr(101)]:.1f}'}")
    print(f"  traded combos in sample with an eligible leg: {e['combos_traded_sampled']:,}; est. fees ${e['fees_sampled']:,.2f}, pool ${e['pool_sampled']:,.2f} (sample)")
    print(f"  est. pool for everyone: ${e['pool_per_day']:,.2f}/day, ${e['pool_month']:,.0f}/month (fee assumed 0.07 x P x (1-P))")
    print(f"  eligible legs: {e['legs']:,}; with traded volume: {e['legs_priced']:,}; reward per maker contract: "
          f"overall {c(e['per_contract_weighted'])}, median leg {c(e['per_contract_median'])}")
    print(f"  legs with NO trades: {e['quiet_legs']:,}, their slice ${e['quiet_pool_per_day']:,.2f}/day (sample) - the first maker volume there takes most of it")
    for k in e["by_kind"]:
        print(f"    {k['kind']:<14} ${k['pool_per_day']:,.2f}/day")
    print("  top legs by reward per maker contract:")
    for x in e["top"][:12]:
        print(f"    {x['ticker']:<46} {x['kind']:<12} combos {x['combos']:4}  vol {x['volume']:>10,.0f}  {c(x['per_contract'])}/contract")


if __name__ == "__main__":
    report(refresh() if "--refresh" in sys.argv or not load() else load())
