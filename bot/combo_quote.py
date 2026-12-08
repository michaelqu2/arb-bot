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
    cols = {r[1] for r in c.execute("PRAGMA table_info(combo_quote)")}
    for col, typ in (("books_fair", "REAL"), ("books_n", "INT")):
        if col not in cols:
            c.execute(f"ALTER TABLE combo_quote ADD COLUMN {col} {typ}")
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
    try:
        bf, nb = books_fair((j.get("combo") or {}).get("legs") or [], j.get("eventId"))
    except Exception:  # noqa: BLE001 - the books' own fair is extra; never lose the row over it
        bf, nb = None, 0
    return {"books_fair": bf, "books_n": nb, "status": "priced" if books else "no book priced", "fair_p": ((fair.get("price") or {}).get("probability")),
            "fair_why": fair.get("why"), "corr": (fair.get("basis") or {}).get("correlationFactor"),
            "best_book": best.get("book"), "best_dec": best.get("decimal"), "books": json.dumps(books),
            "venue_price": (j.get("venuePrice") or {}).get("price") if isinstance(j.get("venuePrice"), dict) else j.get("venuePrice")}


LEG_BOOKS_SKIP = {"kalshi", "polymarket", "polymarketus"}      # the venue itself never prices its own leg
MAX_HOLD = 0.15                                                  # a two-way quote with more margin than this is skipped


def _two_way(over_am, under_am) -> float | None:
    """No-vig chance of the first side (power method), None if the pair is broken / too wide. Pure."""
    from .devig import american_to_implied_prob, power_two_way
    a, b = american_to_implied_prob(over_am), american_to_implied_prob(under_am)
    if a is None or b is None or not 0.995 <= a + b <= 1 + MAX_HOLD:
        return None
    return power_two_way(a, b)


# Owls' prop categories -> bot/line_shift.py stat names (the shapes fitted on Kalshi ladders)
LS_STAT = {"receiving_yards": "receiving_yds", "rushing_yards": "rushing_yds", "passing_yards": "passing_yds",
           "threes_made": "three_points_made", "shots_on_goal": "shots", "hockey_points": "points",
           "hockey_assists": "assists", "passing_tds": "passing_tds", "touchdowns": "rush_rec_tds"}


def _nearby(t: dict, game: dict, league: str) -> tuple[list, list]:
    """No book at the leg's number (alternate lines like "35+"): the books' two-way consensus at the number most of them
    quote, converted to the leg's number with the same shapes / trust rules as the Pick'em page (bot/line_shift.py,
    ev_screener.nearby_estimate). Needs 2+ books at that main number. ([chance], [books]) or ([], [])."""
    from . import ev_screener as es
    from . import line_shift
    from .pickem_board import norm_name
    want, by_line = norm_name(t.get("player") or ""), {}
    for bk in game.get("books") or []:
        if bk.get("key") in LEG_BOOKS_SKIP:
            continue
        for x in bk.get("props") or []:
            if x.get("category") == t.get("category") and norm_name(x.get("playerName") or "") == want \
                    and x.get("underPrice") is not None:
                q = _two_way(x.get("overPrice"), x.get("underPrice"))
                if q is not None:
                    by_line.setdefault(x["line"], []).append((q, bk["key"]))
    if not by_line or t.get("line") is None:
        return [], []
    ln, qs = max(by_line.items(), key=lambda kv: (len(kv[1]), -abs(kv[0] - t["line"])))
    stat = LS_STAT.get(t.get("category"), t.get("category"))
    if len(qs) < 2 or not es.nearby_ok(stat, float(t["line"])):
        return [], []
    p_main = sum(q for q, _ in qs) / len(qs)
    raw = line_shift.prob_at_line(p_main, float(ln), float(t["line"]), "higher", stat)
    if raw is None:
        return [], []
    est = es.nearby_estimate(raw, abs(raw - p_main), float(t["line"]), league)
    if not est:
        return [], []
    p_over = est[0]
    return [p_over if t.get("side") == "over" else 1 - p_over], [f"{k} @ {ln} (nearby)" for _, k in qs]


def leg_fair_from_books(leg: dict, game: dict | None, odds: dict | None, league: str = "") -> tuple[float | None, list[str]]:
    """One translated combo leg (Owls' translation: moneyline / spread / total / player_prop) priced from EVERY book on
    our Owls feed at exactly that number, margins removed, plain average (2026-12-08, Michael: "do we always need
    pinnacle's price. can we use lot of other books?"; on props the books' average was as accurate as Pinnacle,
    tools/pickem_accuracy.py). A player-prop leg with no two-way book at the number falls back to 2+ one-sided overs
    (ev_screener.one_sided_fair). Returns (chance of the leg as taken, books used). Pure."""
    from . import ev_screener as es
    from .pickem_board import norm_name
    t = leg.get("translated") or {}
    ps, used = [], []
    if t.get("type") == "player_prop" and game:
        want, one = norm_name(t.get("player") or ""), []
        for bk in game.get("books") or []:
            if bk.get("key") in LEG_BOOKS_SKIP:
                continue
            for x in bk.get("props") or []:
                if x.get("category") != t.get("category") or norm_name(x.get("playerName") or "") != want:
                    continue
                ln, tl = x.get("line"), t.get("line")
                one_sided = x.get("underPrice") is None and x.get("overPrice") is not None
                if ln == tl and not one_sided:
                    q = _two_way(x.get("overPrice"), x.get("underPrice"))
                    if q is not None:
                        ps.append(q if t.get("side") == "over" else 1 - q)
                        used.append(bk["key"])
                elif one_sided and t.get("side") == "over" and tl is not None and ln is not None \
                        and float(ln) % 1 == 0 and abs(float(ln) - 0.5 - float(tl)) < 1e-9:
                    # one-sided alternates are "N or more" listed as N = over N - 0.5 (bot/owls_books.py)
                    from .devig import american_to_implied_prob
                    f = es.one_sided_fair(bk["key"], american_to_implied_prob(x["overPrice"]) or 0)
                    if f is not None:
                        one.append((f, bk["key"]))
        if not ps and len(one) >= 2:
            ps, used = [f for f, _ in one], [k + " (1-sided)" for _, k in one]
        if not ps:
            ps, used = _nearby(t, game, league)
    elif t.get("type") in ("moneyline", "spread", "total") and odds:
        mk = {"moneyline": "h2h", "spread": "spreads", "total": "totals"}[t["type"]]
        for book, events in odds.items():
            if book in LEG_BOOKS_SKIP:
                continue
            for e in events or []:
                if game is None or e.get("home_team") != game.get("homeTeam") or e.get("away_team") != game.get("awayTeam"):
                    continue
                for bm in e.get("bookmakers") or []:
                    for m in bm.get("markets") or []:
                        if m.get("key") != mk:
                            continue
                        oc = m.get("outcomes") or []
                        if len(oc) != 2:
                            continue
                        sel = str(t.get("selection") or "").lower()
                        mine = [o for o in oc if str(o.get("name", "")).lower() == sel]
                        if len(mine) != 1:
                            continue
                        other = [o for o in oc if o is not mine[0]][0]
                        if t["type"] != "moneyline" and mine[0].get("point") != t.get("point"):
                            continue
                        q = _two_way(mine[0].get("price"), other.get("price"))
                        if q is not None:
                            ps.append(q)
                            used.append(bm.get("key") or book)
    return (sum(ps) / len(ps) if ps else None), used


def books_fair(legs_translated: list[dict], event_id: str | None) -> tuple[float | None, int]:
    """Every leg priced from the books, multiplied as if independent, and the fewest books behind any one leg; None
    if any leg has no book price."""
    if not event_id or ":" not in event_id:
        return None, 0
    sport = event_id.split(":", 1)[0]
    props = owls_client.get(f"/api/v1/{sport}/props", cache_s=90, low=True) or {}
    game = next((g for g in props.get("data") or [] if g.get("gameId") == event_id), None)
    odds = (owls_client.get(f"/api/v1/{sport}/odds", cache_s=90, low=True) or {}).get("data") \
        if any((lg.get("translated") or {}).get("type") != "player_prop" for lg in legs_translated) else None
    if game is None and odds:
        away, home = event_id.split(":", 1)[1].rsplit("-", 1)[0].split("@", 1)
        game = {"awayTeam": away, "homeTeam": home, "books": []}
    prod, fewest = 1.0, 99
    for lg in legs_translated:
        p, used = leg_fair_from_books(lg, game, odds, sport.upper())
        if p is None:
            return None, 0
        prod *= p
        fewest = min(fewest, len(used))
    return prod, fewest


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
                     books, venue_price, n_legs, books_fair, books_n) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (rid, time.time(), out.get("status"), out.get("fair_p"), out.get("fair_why"), out.get("corr"),
                   out.get("best_book"), out.get("best_dec"), out.get("books"), out.get("venue_price"), len(L),
                   out.get("books_fair"), out.get("books_n")))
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
    if r.get("books_fair") and r.get("corr"):
        return min(.99, r["books_fair"] * r["corr"]), "every book's legs x book correlation"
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
    both = [r for r in rs if r.get("books_fair") and r.get("indep_mid")]
    if both:
        d = sorted(r["books_fair"] / r["indep_mid"] - 1 for r in both)
        print(f"  books' legs multiplied vs Kalshi's leg prices multiplied: median {d[len(d) // 2]:+.1%} over {len(both)} combos"
              f" (books' fair found for {sum(1 for r in rs if r.get('books_fair'))} of {len(rs)})")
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
