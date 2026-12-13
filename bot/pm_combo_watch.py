"""Polymarket US combo recorder (2026-12-08, Michael: "i want to build it for polymarket too"). The Polymarket US twin of
bot/combo_watch.py: paper only, reads public data, sends nothing.

Polymarket US sells combos (parlays) the same way Kalshi does: a buyer asks for a price (RFQ), market makers quote, the
buyer takes one. Its Retail API shows everyone's open requests and the trades that filled them:
  GET /v1/rfqs          open requests: symbol (the combo, "crossd-..."), cashOrderQty, comboLegs [{symbol, side}]
  GET /v1/rfqs/trades   filled combo trades: symbol, price, qtyDecimal, aggressorSide, executedTime
  GET /v1/market/slug/{slug}   a leg: bestBidQuote / bestAskQuote (long side), closed, outcomePrices (settlement)
Measured 2026-12-08: ~1,700 requests and ~160 trades a minute. A leg's side SIDE_BUY = the long outcome, SIDE_SELL =
the short one (its price = 1 - long).

Per sampled request (<= MAX_LEGS legs, every leg two-sided): each leg's mid -> legs multiplied ("indep_mid"); the first
combo trade on the same symbol within FILL_WINDOW_S of the request is the fill; once every leg market has settled, the
combo won if every leg's side won. `--report`: buyer return (before fees - Polymarket's combo taker fee curve isn't
published here) and the same paper seller test as Kalshi (quote = legs multiplied x M, a sale when the buyer paid at
least that; makers get no rebate). Polymarket's own combo pricing is unknown, so nothing here is assumed about it.
"""
from __future__ import annotations

import json
import logging
import math
import os
import random
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime

from . import config

log = logging.getLogger("pm_combo_watch")
DB = os.path.join(os.path.dirname(__file__), "..", "data", "pm_combo_watch.db")
POLL_S = 3.0
PER_POLL = 2
MAX_LEGS = 8
FILL_WINDOW_S = 180
SETTLE_EVERY_S = 900
MARKET_CACHE_S = 30
MAKER_FEE = 0.03                 # Polymarket US combo maker fee 0.03 x P x (1-P), no maker rebate (docs 2026-12-08)
MARGINS = (1.00, 1.05, 1.10, 1.20, 1.30)
_client = None
_mcache: dict = {}


def client():
    global _client
    if _client is None:
        from polymarket_us import PolymarketUS
        _client = PolymarketUS(key_id=config.POLYMARKET_US_KEY_ID, secret_key=config.POLYMARKET_US_SECRET_KEY)
    return _client


def conn():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS rfq (
        id TEXT PRIMARY KEY, ts REAL, symbol TEXT, n_legs INT, legs TEXT, qty REAL, indep_mid REAL, indep_bid REAL,
        indep_ask REAL, same_game INT, first_game TEXT, leagues TEXT,
        fill_checked INT DEFAULT 0, fill_price REAL, fill_qty REAL, fill_ts REAL, result TEXT, settled_ts REAL)""")
    c.execute("CREATE INDEX IF NOT EXISTS rfq_sym ON rfq(symbol)")
    if "payout" not in {r[1] for r in c.execute("PRAGMA table_info(rfq)")}:
        c.execute("ALTER TABLE rfq ADD COLUMN payout REAL")       # what a $1 combo paid (fair-price legs < 1)
    if "n_live" not in {r[1] for r in c.execute("PRAGMA table_info(rfq)")}:
        c.execute("ALTER TABLE rfq ADD COLUMN n_live INT")        # legs whose game had started at the request (2026-12-13)
    c.execute("""CREATE TABLE IF NOT EXISTS trade (id TEXT PRIMARY KEY, symbol TEXT, ts REAL, price REAL, qty REAL,
        aggressor TEXT)""")
    c.execute("CREATE INDEX IF NOT EXISTS trade_sym ON trade(symbol, ts)")
    return c


def parse_ts(s: str) -> float:
    s = s.replace("Z", "+00:00")
    if "." in s:                                   # nanoseconds -> microseconds
        head, tail = s.split(".", 1)
        frac, tz = tail[:-6], tail[-6:]
        s = f"{head}.{frac[:6]}{tz}"
    return datetime.fromisoformat(s).timestamp()


def game_of(slug: str) -> str:
    """'atc-lal-atm-val-2026-12-13-atm' -> 'lal-atm-val-2026-12-13' (league, teams, date). Pure."""
    parts = slug.split("-")
    for i in range(len(parts) - 2):
        if len(parts[i]) == 4 and parts[i].isdigit() and parts[i + 1].isdigit() and parts[i + 2].isdigit():
            return "-".join(parts[1:i + 3])
    return "-".join(parts[1:])


def league_of(slug: str) -> str:
    p = slug.split("-")
    return p[1].upper() if len(p) > 1 else "?"


def _f(x) -> float | None:
    try:
        return float((x or {}).get("value") if isinstance(x, dict) else x)
    except (TypeError, ValueError):
        return None


def market(slug: str, now: float, max_age: float = MARKET_CACHE_S) -> dict | None:
    hit = _mcache.get(slug)
    if hit and now - hit[0] < max_age:
        return hit[1]
    m = (client().get(f"/v1/market/slug/{slug}") or {}).get("market")
    _mcache[slug] = (now, m)
    if len(_mcache) > 20000:
        _mcache.clear()
    return m


LEG_FAIR_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "pm_leg_fair.json")
LEG_FAIR_MAX_AGE_S = 600
_fair = {"mtime": 0.0, "legs": {}, "ts": 0.0}


def leg_fairs(now: float) -> dict:
    """The tracker's sharp no-vig chance per Polymarket US market slug ({slug: {"p_yes" = LONG side's chance, ...}},
    bot/ev_screener.save_kalshi_leg_fairs, 2026-12-13), when the file is fresh."""
    try:
        mt = os.path.getmtime(LEG_FAIR_FILE)
        if mt != _fair["mtime"]:
            with open(LEG_FAIR_FILE) as f:
                d = json.load(f)
            _fair.update(mtime=mt, legs=d.get("legs") or {}, ts=d.get("ts") or 0.0)
    except (OSError, ValueError):
        return {}
    return _fair["legs"] if now - _fair["ts"] <= LEG_FAIR_MAX_AGE_S else {}


def leg_prices(legs: list[dict], now: float) -> list[dict] | None:
    """Each leg's chance as taken from its long bid/ask; None if any leg isn't open and two-sided."""
    out = []
    fairs = leg_fairs(now)
    for lg in legs:
        m = market(lg["symbol"], now)
        if not m or m.get("closed") or not m.get("active"):
            return None
        bid, ask = _f(m.get("bestBidQuote")), _f(m.get("bestAskQuote"))
        if bid is None or ask is None or not 0 < bid <= ask < 1:
            return None
        long = lg.get("side") == "SIDE_BUY"
        out.append({"slug": lg["symbol"], "side": "long" if long else "short", "bid": bid if long else 1 - ask,
                    "ask": ask if long else 1 - bid, "type": m.get("sportsMarketType") or m.get("marketType"),
                    "start": _start(m)})
        f = fairs.get(lg["symbol"])
        if f:                                # sharp fair for the side taken (2026-12-13)
            out[-1].update(sharp_p=f["p_yes"] if long else 1 - f["p_yes"], sharp_n=f.get("n_sharp"), sharp_alt=f.get("alt"))
    return out


# In-game combos (2026-12-13, Michael: "start testing the combo at live games too"): each leg's market carries its
# game's `gameStartTime`; `n_live` = legs whose game had started at the request. Polymarket's per-market quote is read
# fresh (not a lagging listing), so in-play legs need no re-pricing. Report splits pre-game / mixed / in play.
def _start(m: dict) -> float | None:
    try:
        return parse_ts(m["gameStartTime"]) if m.get("gameStartTime") else None
    except ValueError:
        return None


def n_live_of(legs: list[dict], ts: float) -> int:
    """Legs whose game had started by ts. Pure."""
    return sum(1 for p in legs if p.get("start") and p["start"] <= ts)


def backfill_live(pace_s: float = 0.25) -> int:
    """n_live for rows recorded before 2026-12-13, from each leg market's gameStartTime (one read per game)."""
    c = conn()
    rows = c.execute("SELECT id, ts, legs FROM rfq WHERE n_live IS NULL ORDER BY ts DESC").fetchall()
    starts: dict = {}
    done = 0
    for rid, ts, legs_s in rows:
        legs = json.loads(legs_s)
        for p in legs:
            g = game_of(p["slug"])
            if g not in starts:
                try:
                    starts[g] = _start(market(p["slug"], time.time(), max_age=1e12) or {})
                except Exception as e:   # noqa: BLE001 - one bad read leaves that game unknown
                    log.warning("backfill %s: %s", p["slug"], e)
                    starts[g] = None
                time.sleep(pace_s)
            p["start"] = starts[g]
        unknown = any(p["start"] is None for p in legs)
        c.execute("UPDATE rfq SET n_live=?, legs=? WHERE id=?", (None if unknown and not n_live_of(legs, ts) else n_live_of(legs, ts),
                                                               json.dumps(legs), rid))
        done += 1
        if done % 500 == 0:
            c.commit()
            log.info("backfill in-play: %d of %d rows, %d games", done, len(rows), len(starts))
    c.commit()
    return done


def record(c, r: dict, now: float) -> bool:
    legs = r.get("comboLegs") or []
    if not 2 <= len(legs) <= MAX_LEGS:
        return False
    px = leg_prices(legs, now)
    if not px:
        return False
    games = [game_of(p["slug"]) for p in px]
    ts = parse_ts(r["createdTime"])
    c.execute("""INSERT OR IGNORE INTO rfq (id, ts, symbol, n_legs, legs, qty, indep_mid, indep_bid, indep_ask, same_game,
        first_game, leagues, n_live) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (r["id"], ts, r["symbol"], len(px), json.dumps(px), _f(r.get("cashOrderQty")),
               math.prod((p["bid"] + p["ask"]) / 2 for p in px), math.prod(p["bid"] for p in px),
               math.prod(p["ask"] for p in px), int(len(set(games)) < len(games)), games[0],
               ",".join(sorted({league_of(p["slug"]) for p in px})),
               None if any(p["start"] is None for p in px) and not n_live_of(px, ts) else n_live_of(px, ts)))
    c.commit()
    return True


def store_trades(c, trades: list[dict]) -> None:
    for t in trades:
        c.execute("INSERT OR IGNORE INTO trade VALUES (?,?,?,?,?,?)",
                  (t["tradeId"], t["symbol"], parse_ts(t["executedTime"]), _f(t.get("price")), _f(t.get("qtyDecimal")),
                   t.get("aggressorSide")))
    c.commit()


def check_fills(c, now: float) -> None:
    for rid, ts, sym in c.execute("SELECT id, ts, symbol FROM rfq WHERE fill_checked = 0 AND ts < ?",
                                  (now - FILL_WINDOW_S - 10,)).fetchall():
        t = c.execute("SELECT price, qty, ts FROM trade WHERE symbol = ? AND ts >= ? AND ts <= ? ORDER BY ts LIMIT 1",
                      (sym, ts - 1, ts + FILL_WINDOW_S)).fetchone()
        if t:
            c.execute("UPDATE rfq SET fill_checked = 1, fill_price = ?, fill_qty = ?, fill_ts = ? WHERE id = ?", (*t, rid))
        else:
            c.execute("UPDATE rfq SET fill_checked = 1 WHERE id = ?", (rid,))
    c.commit()


def leg_value(slug: str, side: str, now: float) -> float | None:
    """What one leg of our side is worth once settled: 1 / 0, or Polymarket's fair price when the game couldn't be
    settled normally (combos pay full payout x each leg's value). None while still open / not yet resolved."""
    m = market(slug, now, max_age=600)
    if not m or not m.get("closed"):
        return None
    try:
        p_long = float(json.loads(m.get("outcomePrices") or "[]")[0])
    except (ValueError, IndexError, TypeError):
        return None
    if p_long >= 0.99:
        p_long = 1.0
    elif p_long <= 0.01:
        p_long = 0.0
    elif m.get("status") != "MARKET_STATUS_RESOLVED":
        return None                      # closed but not resolved yet: an in-between price may still be the last trade
    return p_long if side == "long" else 1.0 - p_long


def settle(c, now: float) -> None:
    rows = c.execute("SELECT id, legs, ts FROM rfq WHERE fill_price IS NOT NULL AND result IS NULL AND ts < ?",
                     (now - 2 * 3600,)).fetchall()
    for rid, legs, ts in rows[:300]:
        vals = [leg_value(lg["slug"], lg["side"], now) for lg in json.loads(legs)]
        if any(v == 0.0 for v in vals):
            c.execute("UPDATE rfq SET result = 'no', payout = 0, settled_ts = ? WHERE id = ?", (now, rid))
        elif all(v is not None for v in vals):
            pay = math.prod(vals)
            res = "yes" if pay == 1.0 else "fair"
            c.execute("UPDATE rfq SET result = ?, payout = ?, settled_ts = ? WHERE id = ?", (res, pay, now, rid))
        elif now - ts > 10 * 86400:
            c.execute("UPDATE rfq SET result = 'void', settled_ts = ? WHERE id = ?", (now, rid))
    c.commit()


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    c = conn()
    seen = {r[0] for r in c.execute("SELECT id FROM rfq")}
    last_fill = last_settle = last_log = 0.0
    n_new = 0
    log.info("Polymarket US combo recorder started (paper, read-only): %d requests on file", len(seen))
    while True:
        t0 = time.time()
        try:
            rq = client().get("/v1/rfqs", query={"limit": 100}, authenticated=True) or {}
            fresh = [r for r in rq.get("rfqs") or [] if r["id"] not in seen]
            for r in rq.get("rfqs") or []:
                seen.add(r["id"])
            random.shuffle(fresh)
            for r in fresh[:PER_POLL]:
                try:
                    n_new += record(c, r, t0)
                except Exception as e:  # noqa: BLE001 - one odd request must not stop the recorder
                    log.warning("record %s: %s", r.get("id"), str(e)[:200])
            store_trades(c, (client().get("/v1/rfqs/trades", query={"limit": 100}, authenticated=True) or {}).get("trades") or [])
        except Exception as e:  # noqa: BLE001 - network / rate limit: wait and go on
            log.warning("poll: %s", str(e)[:200])
            time.sleep(20)
        now = time.time()
        if now - last_fill > 30:
            check_fills(c, now)
            last_fill = now
        if now - last_settle > SETTLE_EVERY_S:
            try:
                settle(c, now)
            except Exception as e:  # noqa: BLE001
                log.warning("settle: %s", str(e)[:200])
            last_settle = now
        if now - last_log > 600:
            tot, filled, settled = c.execute("SELECT COUNT(*), SUM(fill_price IS NOT NULL), SUM(result IN ('yes','no','fair')) FROM rfq").fetchone()
            log.info("recorded %d new; on file %d requests, %d traded, %d settled", n_new, tot, filled or 0, settled or 0)
            n_new, last_log = 0, now
            c.execute("DELETE FROM trade WHERE ts < ?", (now - 2 * 86400,))
            c.commit()
        if len(seen) > 300000:
            seen = {r[0] for r in c.execute("SELECT id FROM rfq")}
        time.sleep(max(0.2, POLL_S - (time.time() - t0)))


# --- report ------------------------------------------------------------------------------------------------------

def _buyer(rows, label):
    if not rows:
        print(f"  {label:<34} n=0")
        return
    by = defaultdict(float)
    for r in rows:
        by[r["first_game"]] += r["pay"] - r["fill_price"]
    exp = sum(r["fill_price"] for r in rows)
    won = sum(r["pay"] for r in rows)
    se = math.sqrt(sum(v * v for v in by.values())) or 1e-9
    ratio = exp / max(1e-9, sum(r["indep_mid"] for r in rows))
    print(f"  {label:<34} n={len(rows):>5} games={len(by):>4}  paid/legs {ratio:4.2f}  expected {exp:7.1f}  won {won:7.1f}  "
          f"buyer {(won - exp) / max(1e-9, exp):+6.1%} (before fee)  z {(won - exp) / se:+.2f}")


def _seller(rows, m):
    by = defaultdict(lambda: [0.0, 0.0])
    n = 0
    for r in rows:
        q = min(0.99, r["indep_mid"] * m)
        if q > r["fill_price"]:
            continue
        n += 1
        by[r["first_game"]][0] += q - r["pay"] - MAKER_FEE * q * (1 - q)
        by[r["first_game"]][1] += 1 - q
    if not by:
        return f"x{m:.2f}: no sales"
    tot, held = sum(v[0] for v in by.values()), sum(v[1] for v in by.values())
    mm = tot / held
    se = math.sqrt(sum((v[0] - mm * v[1]) ** 2 for v in by.values())) / held
    return f"x{m:.2f}: sales {n:>5} games {len(by):>4}  per $ held {mm:+6.1%} ({mm - 1.96 * se:+.1%} to {mm + 1.96 * se:+.1%})"


def report():
    c = conn()
    c.row_factory = sqlite3.Row
    tot, filled = c.execute("SELECT COUNT(*), SUM(fill_price IS NOT NULL) FROM rfq").fetchone()
    rows = [dict(r) for r in c.execute("SELECT * FROM rfq WHERE fill_price IS NOT NULL AND result IN ('yes','no','fair')")]
    for r in rows:
        r["pay"] = r["payout"] if r["payout"] is not None else float(r["result"] == "yes")
    print(f"Polymarket US combos: {tot} requests recorded, {filled or 0} traded, {len(rows)} traded and settled")
    groups = [("all", lambda r: True), ("same game", lambda r: r["same_game"]), ("different games", lambda r: not r["same_game"]),
              ("2-3 legs", lambda r: r["n_legs"] <= 3), ("4+ legs", lambda r: r["n_legs"] >= 4),
              ("price < 15c", lambda r: r["fill_price"] < .15), ("price 15c+", lambda r: r["fill_price"] >= .15),
              ("pre-game", lambda r: r["n_live"] == 0), ("some legs in play", lambda r: (r["n_live"] or 0) > 0 and r["n_live"] < r["n_legs"]),
              ("every leg in play", lambda r: r["n_live"] is not None and r["n_live"] >= r["n_legs"])]
    for lg in sorted({x for r in rows for x in (r["leagues"] or "").split(",") if x}):
        groups.append((f"only {lg}", lambda r, lg=lg: (r["leagues"] or "") == lg))
    print("BUYER (luck counted per game):")
    for name, g in groups:
        v = [r for r in rows if g(r)]
        if len(v) >= 30 or name == "all":
            _buyer(v, name)
    print("SELLER (paper): quote = legs multiplied x M; a sale when the buyer paid at least that; after the 0.03 x P x (1-P) quoting fee")
    for name, g in groups[:3] + groups[7:10]:
        v = [r for r in rows if g(r)]
        for m in MARGINS:
            print(f"  {name:<16} {_seller(v, m)}")


if __name__ == "__main__":
    if "--report" in sys.argv:
        report()
    elif "--backfill-live" in sys.argv:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        print(backfill_live(), "rows updated")
    else:
        run()
