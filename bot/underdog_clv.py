"""
Market-based CLV for Underdog Pick'em legs - added 2026-10-13 (Michael:
"for underdog clv shouldn't be this bad").

The first version judged each leg by Underdog's OWN odds - and Underdog
lists nearly every leg at -112, so every 2-pick slip came out at the same
-12.5% (3.5x) / -37.5% (2.5x) no matter how good the pick was. That measured
Underdog's payout table, not the pick. Real CLV for a Pick'em leg compares
it with a sharp market's price for the SAME player prop at game time.

Kalshi lists player-prop ladders - e.g. KXNBAPTS "LeBron James: 15+ points"
(floor_strike 14.5, strike_type "greater" = Yes if points > 14.5) - so an
Underdog "Higher 14.5 Points" leg IS that Kalshi market. For each leg:

  1. Map Underdog's stat to a Kalshi series (_SERIES; only exact same-stat
     props - NFL fantasy points are left out because Kalshi's scoring is not
     Underdog's, so the same line is a different bet).
  2. Find the player's rungs among that series' markets closing around the
     game (name match on yes_sub_title "LeBron James: 15+").
  3. Read each rung's bid/ask midpoint at the game's start (Underdog's
     scheduled_at) from 1-minute candles; P(Higher) is the rung whose
     floor_strike equals the leg's line, or a linear interpolation between
     the two rungs around it. Lower = 1 - Higher.

Legs with no market (NHL shots, college football, esports, ...) are marked
`no_market` - never guessed. A slip's market EV needs every leg priced.
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata

from . import account_clv, db
from .underdog_sync import UD_OVERROUND

log = logging.getLogger("arb_bot.underdog_clv")

# (Underdog sport_id, Underdog stat) -> Kalshi series
_SERIES = {
    ("NBA", "points"): "KXNBAPTS", ("NBA", "pts_rebs_asts"): "KXNBAPRA",
    ("NBA", "rebounds"): "KXNBAREB", ("NBA", "assists"): "KXNBAAST",
    ("NBA", "three_points_made"): "KXNBA3PT",
    ("WNBA", "points"): "KXWNBAPTS", ("WNBA", "rebounds"): "KXWNBAREB", ("WNBA", "assists"): "KXWNBAAST",
    ("NFL", "passing_yds"): "KXNFLPASSYDS", ("NFL", "rushing_yds"): "KXNFLRSHYDS",
    ("NFL", "receiving_yds"): "KXNFLRECYDS", ("NFL", "receptions"): "KXNFLREC",
    ("NFL", "passing_att"): "KXNFLPASSATT", ("NFL", "rush_rec_tds"): "KXNFLTD",
    ("NHL", "points"): "KXNHLPTS", ("NHL", "assists"): "KXNHLAST", ("NHL", "goals"): "KXNHLGOAL",
    ("MLB", "strikeouts"): "KXMLBKS", ("MLB", "hits"): "KXMLBHIT", ("MLB", "total_bases"): "KXMLBTB",
    ("MLB", "home_runs"): "KXMLBHR", ("MLB", "hits_runs_rbis"): "KXMLBHRR",
}
_PAUSE = 0.06


def _name_key(name: str) -> str:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(jr|sr|ii|iii|iv)\b\.?", "", s)
    return re.sub(r"[^a-z]", "", s)


def interpolate(rungs: list[tuple[float, float]], line: float) -> tuple[float, str] | None:
    """P(stat > line) from [(floor_strike, p_yes)] - exact rung, else linear
    between the rungs around the line. Pure."""
    rungs = sorted(rungs)
    for k, p in rungs:
        if abs(k - line) < 1e-9:
            return p, "exact"
    below = [(k, p) for k, p in rungs if k < line]
    above = [(k, p) for k, p in rungs if k > line]
    if not below or not above:
        return None
    (k0, p0), (k1, p1) = below[-1], above[0]
    return p0 + (p1 - p0) * (line - k0) / (k1 - k0), "interpolated"


_MARKET_CACHE: dict = {}


def _markets_around(series: str, ts: float) -> list[dict]:
    """Every market in `series` closing within ~3 days after `ts` (props close
    after the game). Cached per (series, day)."""
    key = (series, int(ts // 86400))
    if key in _MARKET_CACHE:
        return _MARKET_CACHE[key]
    out, cursor = [], None
    while True:
        q = {"series_ticker": series, "min_close_ts": int(ts - 6 * 3600),
             "max_close_ts": int(ts + 4 * 86400), "limit": 1000}
        if cursor:
            q["cursor"] = cursor
        page = account_clv._kalshi_get("/markets", q)
        out += page.get("markets") or []
        cursor = page.get("cursor")
        time.sleep(_PAUSE)
        if not cursor or not page.get("markets"):
            break
    _MARKET_CACHE[key] = out
    return out


def player_rungs(markets: list[dict], player: str) -> list[dict]:
    """The player's ladder rungs (yes_sub_title "LeBron James: 15+"). Pure."""
    want = _name_key(player)
    out = []
    for m in markets:
        who = (m.get("yes_sub_title") or m.get("title") or "").split(":")[0]
        if want and _name_key(who) == want and m.get("strike_type") == "greater" \
                and m.get("floor_strike") is not None:
            out.append(m)
    return out


def price_leg(leg: dict) -> dict:
    """Look one leg up on Kalshi. Returns a stored-row dict (status + price)."""
    series = _SERIES.get(((leg.get("sport_id") or "").upper(), leg.get("stat")))
    if not series:
        return {"status": "no_market", "note": f"no Kalshi market for {leg.get('sport_id')} {leg.get('stat')}"}
    ts, line = leg.get("scheduled_ts"), leg.get("line")
    if not ts or line is None or leg.get("choice") not in ("higher", "lower"):
        return {"status": "no_market", "note": "leg missing time/line/side"}
    rungs = player_rungs(_markets_around(series, ts), leg.get("player"))
    if not rungs:
        return {"status": "no_market", "note": f"{leg.get('player')} not listed in {series}"}
    priced = []
    for m in rungs:
        p = account_clv.kalshi_price_at(m["ticker"], ts)
        time.sleep(_PAUSE)
        if p and p["a_ask"] + p["b_ask"] - 1 <= account_clv.MAX_CLOSE_SPREAD:
            priced.append((float(m["floor_strike"]), p["a_fair"], m["ticker"]))
    got = interpolate([(k, p) for k, p, _ in priced], line)
    if got is None:
        return {"status": "no_price", "note": f"no usable {series} rung around {line} at kickoff"}
    p_higher, method = got
    p = p_higher if leg["choice"] == "higher" else 1 - p_higher
    return {"status": "ok", "p": p, "method": method, "series": series,
            "tickers": json.dumps([t for k, _, t in priced])}


def update_ud_clv(max_seconds: float = 180.0) -> dict:
    started = time.time()
    done = {(r["entry_id"], r["leg_idx"]) for r in db.list_ud_leg_clv()}
    counts = {"ok": 0, "no_market": 0, "no_price": 0, "errors": 0, "pending": 0, "left": 0}
    for e in db.list_ud_entries():
        for i, leg in enumerate(json.loads(e["legs_json"] or "[]")):
            if (e["entry_id"], i) in done:
                continue
            if not leg.get("scheduled_ts") or leg["scheduled_ts"] > time.time() - 120:
                counts["pending"] += 1
                continue
            if time.time() - started > max_seconds:
                counts["left"] += 1
                continue
            try:
                row = price_leg(leg)
            except Exception as ex:  # noqa: BLE001 - one bad leg never stops the rest
                counts["errors"] += 1
                log.warning("Underdog leg CLV failed: %s", str(ex)[:200])
                continue
            db.store_ud_leg_clv(e["entry_id"], i, row)
            counts[row["status"]] += 1
    return counts


def attach(rows: list[dict]) -> None:
    """Adds each leg's market probability and the slip's market EV to
    Underdog ledger rows in place."""
    stored = {(r["entry_id"], r["leg_idx"]): r for r in db.list_ud_leg_clv()}
    for r in rows:
        if r.get("venue") != "underdog":
            continue
        probs = []
        for i, leg in enumerate(r.get("legs") or []):
            s = stored.get((r["market"], i))
            leg["market_status"] = s["status"] if s else "not_checked"
            leg["market_p"] = s["p"] if s and s["status"] == "ok" else None
            leg["market_method"] = s["method"] if s else None
            leg["market_note"] = s["note"] if s else None
            probs.append(leg["market_p"])
        n = len(probs)
        mult = r.get("eff_multiplier") or r.get("multiplier")
        r["legs_priced"] = sum(p is not None for p in probs)
        r["breakeven_per_leg"] = (1 / mult) ** (1 / n) if mult and n else None
        full = n and all(p is not None for p in probs)
        ev = mult * _prod(probs) - 1 if full and mult else None
        r["market_ev"] = ev
        r["market_ev_dollars"] = None if ev is None else ev * r["cost"]
        for leg in r.get("legs") or []:
            # Leg CLV: the market's chance vs. the chance Underdog's own price
            # for this leg implied (margin removed the same way as close_ev).
            dec = leg.get("decimal_price")
            leg["ud_p"] = (1 / dec) / UD_OVERROUND if dec else None
            leg["leg_clv"] = (leg["market_p"] - leg["ud_p"]) if leg.get("market_p") is not None and leg["ud_p"] else None


def _prod(xs):
    out = 1.0
    for x in xs:
        out *= x
    return out


def leg_summary(rows: list[dict]) -> dict:
    legs = [leg for r in rows if r.get("venue") == "underdog" for leg in r.get("legs") or []]
    priced = [leg for leg in legs if leg.get("market_p") is not None]
    full = [r for r in rows if r.get("venue") == "underdog" and r.get("market_ev") is not None]
    fee = sum(r["cost"] for r in full)
    reasons = {}
    for leg in legs:
        if leg.get("market_p") is None:
            reasons[leg.get("market_status") or "not_checked"] = reasons.get(leg.get("market_status") or "not_checked", 0) + 1
    return {
        "legs": len(legs), "legs_priced": len(priced),
        "avg_market_p": sum(leg["market_p"] for leg in priced) / len(priced) if priced else None,
        "avg_leg_clv": (sum(leg["leg_clv"] for leg in priced if leg.get("leg_clv") is not None)
                        / max(1, sum(leg.get("leg_clv") is not None for leg in priced))) if priced else None,
        "legs_beating_underdog": sum((leg.get("leg_clv") or 0) > 0 for leg in priced),
        "priced_won": sum(leg.get("result") == "won" for leg in priced),
        "priced_graded": sum(leg.get("result") in ("won", "lost") for leg in priced),
        "entries_fully_priced": len(full),
        "avg_market_ev": sum(r["market_ev"] * r["cost"] for r in full) / fee if fee else None,
        "market_ev_dollars": sum(r["market_ev_dollars"] for r in full),
        "unpriced_reasons": reasons,
    }


def leg_payout_odds(mult: float | None, decs: list) -> list:
    """Split a slip's payout into per-leg decimal odds - Michael (2026-10-13):
    "seperate the two slip and each slip is 50% or sqrt of x3.5 with odds".
    The legs' odds must multiply back to the slip multiplier, and are split in
    proportion to each leg's own Underdog odds: o_i = dec_i * (M / prod dec)^(1/n).
    Two equal legs at 3.5x -> sqrt(3.5) = 1.871 each (-115, 53.5%); a 2.3 +
    13.9 slip at 34.54x -> ~2.39 + ~14.45. A leg with no odds counts as equal."""
    n = len(decs)
    if not mult or not n:
        return [None] * n
    known = [d for d in decs if d]
    if len(known) < n:  # missing odds on a leg: split the payout evenly
        return [mult ** (1 / n)] * n
    k = (mult / _prod(decs)) ** (1 / n)
    return [d * k for d in decs]


def leg_verdict(leg: dict) -> tuple[bool | None, str | None]:
    """Did this leg beat its kickoff line? (True / False / None = can't tell.)
    A price CLV decides it when there is one. When Underdog MOVED the line
    itself before the start (e.g. 235.5 -> 252.5) there's no price at the
    picked number, but the direction alone answers it: a line that moved your
    way (higher pick, line went up; lower pick, line went down) means you got
    the better number - Pikkit counts this the same way. Final only after the
    game started. Pure."""
    if leg.get("clv") is not None:
        return leg["clv"] > 0, leg.get("clv_source")
    # Pinnacle (sharp) sat at a different number than your pick: getting a
    # better number than the sharp book is the sharp-book verdict.
    if leg.get("pin_status") == "different_line" and leg.get("pin_final") and leg.get("pin_line_diff"):
        return leg["pin_line_diff"] > 0, "pinnacle_line"
    if leg.get("ud_status") == "line_moved" and leg.get("close_final") and leg.get("line_move"):
        return leg["line_move"] > 0, "line"
    return None, None


def combine(rows: list[dict]) -> None:
    """Per leg, ONE CLV figure. Your price for a leg = 1 / its share of the
    payout (leg_payout_odds); the kickoff line = the Kalshi market's fair
    price when Kalshi lists that prop (sharp, external), else Underdog's own
    margin-free price in the last board snapshot before the start
    (bot/underdog_lines.py). leg CLV = kickoff chance - your chance."""
    for r in rows:
        if r.get("venue") != "underdog":
            continue
        mult = r.get("eff_multiplier") or r.get("multiplier")
        legs = r.get("legs") or []
        odds = leg_payout_odds(mult, [leg.get("decimal_price") for leg in legs])
        closes = []
        for leg, o in zip(legs, odds):
            leg["payout_odds"] = o
            leg["p_your"] = 1 / o if o else None
            leg["p_pick_best"] = leg["p_your"]
            pin_final = leg.get("p_pinnacle") if leg.get("pin_final") else None
            if pin_final is not None:                         # Pinnacle, the sharp book, same line
                leg["p_close_best"], leg["clv_source"] = pin_final, "pinnacle"
            elif leg.get("market_p") is not None:              # Kalshi player-prop market
                leg["p_close_best"], leg["clv_source"] = leg["market_p"], "kalshi"
            elif leg.get("p_close") is not None and leg.get("close_final"):   # Underdog's own kickoff line
                leg["p_close_best"], leg["clv_source"] = leg["p_close"], "underdog"
            else:
                leg["p_close_best"] = leg["clv_source"] = None
            leg["clv"] = (leg["p_close_best"] - leg["p_your"]
                          if leg["p_close_best"] is not None and leg["p_your"] is not None else None)
            # Game not started yet: where the line stands SO FAR (not final).
            leg["clv_so_far"] = (leg["p_close"] - leg["p_your"]
                                 if leg.get("p_close") is not None and not leg.get("close_final")
                                 and leg["p_your"] is not None else None)
            if leg.get("p_pinnacle") is not None and not leg.get("pin_final") and leg["p_your"] is not None:
                leg["clv_so_far"] = leg["p_pinnacle"] - leg["p_your"]    # sharp book's current view first
            # Both kickoff lines side by side (Michael 2026-10-15: "do you use
            # sharpbook kickoff line or underdog. examine which one is better").
            ud_final = leg.get("p_close") if leg.get("close_final") else None
            leg["p_close_underdog"] = ud_final
            leg["p_close_pinnacle"] = pin_final
            leg["clv_pinnacle"] = (pin_final - leg["p_your"]
                                   if pin_final is not None and leg["p_your"] is not None else None)
            leg["clv_kalshi"] = (leg["market_p"] - leg["p_your"]
                                 if leg.get("market_p") is not None and leg["p_your"] is not None else None)
            leg["clv_underdog"] = (ud_final - leg["p_your"]
                                   if ud_final is not None and leg["p_your"] is not None else None)
            leg["beat"], leg["beat_basis"] = leg_verdict(leg)
            closes.append(leg["p_close_best"])
        have_close = bool(closes) and all(p is not None for p in closes)
        r["ev_at_close"] = mult * _prod(closes) - 1 if mult and have_close else None
        r["ev_at_pick"] = 0.0 if mult and legs else None   # by construction the payout IS your price
        r["slip_clv"] = r["ev_at_close"]
        r["legs_with_clv"] = sum((leg.get("clv") is not None) for leg in legs)


def compare_sources(legs: list[dict]) -> dict:
    """Kalshi vs. Underdog's own kickoff line, side by side: how many legs
    each covers, how often each says you beat it, the average CLV, and how
    well each predicted the real results (Brier score, lower = better; the
    'your price' Brier is the yardstick both have to beat). Pure."""
    out = {}
    probs = {"pinnacle": "p_close_pinnacle", "kalshi": "market_p", "underdog": "p_close_underdog"}
    for name, key in (("pinnacle", "clv_pinnacle"), ("kalshi", "clv_kalshi"), ("underdog", "clv_underdog")):
        have = [leg for leg in legs if leg.get(key) is not None]
        prob = (lambda l, k=probs[name]: l[k])
        graded = [leg for leg in have if leg.get("result") in ("won", "lost")]
        out[name] = {
            "legs": len(have), "beat": sum(leg[key] > 0 for leg in have),
            "avg_clv": sum(leg[key] for leg in have) / len(have) if have else None,
            "graded": len(graded), "won": sum(leg["result"] == "won" for leg in graded),
            "brier": (sum((prob(leg) - (leg["result"] == "won")) ** 2 for leg in graded) / len(graded)
                      if graded else None),
            "brier_your_price": (sum((leg["p_your"] - (leg["result"] == "won")) ** 2 for leg in graded) / len(graded)
                                 if graded else None),
        }
    both = [leg for leg in legs if leg.get("clv_kalshi") is not None and leg.get("clv_underdog") is not None]
    out["both"] = {"legs": len(both),
                   "avg_gap": (sum(abs(leg["market_p"] - leg["p_close_underdog"]) for leg in both) / len(both)
                               if both else None)}
    pairs = {}
    for a, b in (("pinnacle", "underdog"), ("pinnacle", "kalshi"), ("kalshi", "underdog")):
        shared = [leg for leg in legs if leg.get(probs[a]) is not None and leg.get(probs[b]) is not None
                  and leg.get(f"clv_{a}") is not None and leg.get(f"clv_{b}") is not None]
        pairs[f"{a}_vs_{b}"] = {"legs": len(shared),
                                "avg_gap": (sum(abs(leg[probs[a]] - leg[probs[b]]) for leg in shared) / len(shared)
                                            if shared else None)}
    out["pairs"] = pairs
    pin_lines = [leg for leg in legs if leg.get("pin_status") == "different_line" and leg.get("pin_final")]
    out["pinnacle_other_line"] = {"legs": len(pin_lines), "your_way": sum((leg.get("pin_line_diff") or 0) > 0
                                                                         for leg in pin_lines)}
    moved = [leg for leg in legs if leg.get("beat_basis") == "line"]
    out["line_moved"] = {"legs": len(moved), "your_way": sum(leg["beat"] for leg in moved)}
    return out


def clv_report(rows: list[dict]) -> dict:
    """Underdog CLV summary - legs and slips."""
    ud_rows = [r for r in rows if r.get("venue") == "underdog" and not r.get("test_entry")]
    legs = [leg for r in ud_rows for leg in r.get("legs") or []]
    with_clv = [leg for leg in legs if leg.get("clv") is not None]
    moved = [leg for leg in legs if leg.get("ud_status") == "line_moved"]
    slips = [r for r in ud_rows if r.get("ev_at_close") is not None]
    fee = sum(r["cost"] for r in slips)
    reasons = {}
    for leg in legs:
        if leg.get("clv") is None and leg.get("ud_status") != "line_moved":
            k = leg.get("ud_status") or "no_snapshots"
            if leg.get("clv_so_far") is not None or (leg.get("result") == "pending" and k in ("no_close_snapshot", "no_snapshots")):
                k = "game not started"
            elif k == "no_snapshots":
                k = "settled before tracking began"
            reasons[k] = reasons.get(k, 0) + 1
    return {
        "legs": len(legs), "legs_with_clv": len(with_clv),
        "by_source": {s: sum(leg.get("clv_source") == s for leg in with_clv) for s in ("kalshi", "underdog")},
        "judged": sum(leg.get("beat") is not None for leg in legs),
        "judged_beat": sum(leg.get("beat") is True for leg in legs),
        "compare": compare_sources(legs),
        "avg_leg_clv": sum(leg["clv"] for leg in with_clv) / len(with_clv) if with_clv else None,
        "beat_close": sum(leg["clv"] > 0 for leg in with_clv),
        "lines_moved": len(moved),
        "lines_moved_your_way": sum((leg.get("line_move") or 0) > 0 for leg in moved),
        "slips_with_close": len(slips),
        "avg_ev_at_close": sum(r["ev_at_close"] * r["cost"] for r in slips) / fee if fee else None,
        "avg_ev_at_pick": (sum(r["ev_at_pick"] * r["cost"] for r in slips if r["ev_at_pick"] is not None) / fee) if fee else None,
        "ev_at_close_dollars": sum(r["ev_at_close"] * r["cost"] for r in slips),
        "missing": reasons,
        "open_legs_tracked": sum(leg.get("clv_so_far") is not None for leg in legs),
        "avg_clv_so_far": (sum(leg["clv_so_far"] for leg in legs if leg.get("clv_so_far") is not None)
                           / max(1, sum(leg.get("clv_so_far") is not None for leg in legs))),
        "so_far_beating": sum((leg.get("clv_so_far") or 0) > 0 for leg in legs),
    }
