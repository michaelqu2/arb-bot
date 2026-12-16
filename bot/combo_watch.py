"""Kalshi combo requests, watched live - paper only, read-only (2026-12-02).

Michael: "can i be seller" -> "watch it. i feel like then buyer is easier". No orders, no
quotes, nothing sent to Kalshi but reads.

What Kalshi shows (checked live 2026-12-02):
  - GET /communications/rfqs: every combo request from every account (legs, size), ~15 a
    second, NOT in time order. Sellers' quotes on them are hidden (403).
  - GET /markets/trades?ticker=<combo>: the price a request actually traded at - i.e. the
    winning seller's quote - and whether the buyer took it.
  - GET /markets?tickers=a,b,..: each leg's current bid/ask (REST listing; in play it can lag
    the live book by a few cents - pre-game it's fine).
  - the combo market's result once every leg has settled.

So for a sample of live requests (every POLL_S, up to PER_POLL new ones with <= MAX_LEGS legs)
this records: the legs and their prices at the request, "independent fair" (legs' mids
multiplied, each side taken into account), whether and at what price it traded within
FILL_WINDOW_S, and the combo's result. Kalshi reuses one ticker for the same leg mix, so a
trade is matched to the request first by exact contract count, else the first buyer trade in
the window (`fill_match` says which).

Report (`python -m bot.combo_watch --report`):
  - buyer: wins the traded prices expected vs actual wins, luck counted per game (all a
    game's combos ride on one result), by same-game / legs / price vs independent fair.
  - seller (paper): had we quoted independent fair x M (M = 1.00 .. 1.30), we'd have made the
    sale when our price was at or under the price that traded (buyers take the cheapest);
    profit = our price - payout. Assumes our quote would have won at our own price - an
    optimistic shortcut, since the real auction can't be seen.
Kalshi's combo fee isn't known yet (not counted).

Sharp prices (added 2026-12-02, Michael: "yes do add"): the tracker's screener saves, every scan,
the sharp books' no-vig chance for every Kalshi market it has matched to a game
(data/kalshi_leg_fair.json, bot/ev_screener.kalshi_leg_fairs). Each leg gets that chance when the
file is under LEG_FAIR_MAX_AGE_S old; "sharp fair" = every leg's sharp chance multiplied (only
when EVERY leg has one). The report then asks: when sharp fair is above the price that traded,
do those combos win more often than the price said? Player props / leagues the screener doesn't
match have no sharp price, so those combos get none.

    python -m bot.combo_watch            # run (kept up by tools/keep_ev_running.sh)
    python -m bot.combo_watch --report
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

import requests

from bot import config
from bot.kalshi_auth import auth_headers

log = logging.getLogger("combo_watch")
HOST = config.KALSHI_API_BASE.rsplit("/trade-api", 1)[0]
API = "/trade-api/v2"
DB = os.path.join(os.path.dirname(__file__), "..", "data", "combo_watch.db")

POLL_S = 3.0
PER_POLL = 2
MAX_LEGS = 12
FILL_WINDOW_S = 180
SETTLE_EVERY_S = 600
MARGINS = (1.00, 1.05, 1.10, 1.20, 1.30)
# Registered test (2026-12-04, Michael: "yes register that pattern"), fixed BEFORE any of its data: combos with every
# leg from a different game AND fairly priced - the price paid within 0.95-1.10x the legs' mids multiplied, and every
# leg's own gap 4c or less (so its mid means something). Judged ONLY on combos requested from REG_TS on, by the buyer's
# return with luck counted per game. Decision at REG_GAMES games: range clear of 0 = real; otherwise no.
REG_TS = 1796375000.0        # 2026-12-04 01:03 PT
REG_GAMES = 100


# Second registered test (2026-12-04, Michael: "we have to find something good for them like if its +ev"), also fixed
# before any of its data: every leg from a different game, every leg's gap 4c or less, and the combo priced at least
# REG2_EDGE below the legs' own Kalshi mids multiplied (legs from different games are independent, so the product IS
# the fair price). Same judging as the first: only combos from REG2_TS on, buyer return per game, decision at REG_GAMES.
REG2_TS = 1796378400.0       # 2026-12-04 02:00 PT
REG2_EDGE = 0.03


def registered_ev(r: dict) -> bool:
    legs = json.loads(r["legs"])
    return (r["ts"] >= REG2_TS and not r["same_game"] and r["indep_mid"] and r["indep_mid"] / r["fill_price"] - 1 >= REG2_EDGE
            and all(lg["yes_ask"] - lg["yes_bid"] <= .04 + 1e-9 for lg in legs))


# Third registered test (2026-12-04, Michael: "register the leg-edge method"), fixed before any of its data: build
# combos only from legs the sharp books say are each underpriced on Kalshi, so the small per-leg edges multiply.
# Rule: every leg from a different game, every leg has a sharp price (bot/ev_screener.kalshi_leg_fairs), every leg's
# sharp chance (its side) is above its Kalshi mid, and the combo's price + fee is below the sharp chances multiplied.
REG3_TS = 1796380200.0       # 2026-12-04 02:30 PT


def registered_leg_edge(r: dict) -> bool:
    if r["ts"] < REG3_TS or r["same_game"] or not r.get("indep_sharp") or r.get("sharp_legs") != r["n_legs"]:
        return False
    for lg in json.loads(r["legs"]):
        if lg.get("sharp_p_yes") is None:
            return False
        sharp = lg["sharp_p_yes"] if lg["side"] == "yes" else 1 - lg["sharp_p_yes"]
        if sharp <= leg_p(lg):
            return False
    return r["fill_price"] + combo_fee(r["fill_price"]) < r["indep_sharp"]


# Registered batch 4 (2026-12-08, Michael: "register the profitable category as tests ... align all the winning ones to
# some sort of patterns"). Fixed at REG4_TS, judged ONLY on combos requested from then on, decision at REG_GAMES games.
# Where they came from: tools-style search of 52,028 settled combos (1,027 rules, data split in time; a rule was kept
# only if it was positive in BOTH halves). Buyer-side ones are all inside their luck range today - hypotheses. The
# seller one was the only clearly-positive result: selling NFL same-game combos at Kalshi's legs multiplied made
# +4.1% per $ held (+-2.5%), +3.4% / +4.7% in the two halves, 7,600 sales / 114 games (a sale = the buyer really paid
# at least our quote; profit = quote - payout - estimated fee, per $ of collateral).
REG4_TS = 1796726460.0
_LEAGUE_KEYS = (("NBA", "KXNBA"), ("NFL", "KXNFL"), ("NHL", "KXNHL"), ("NCAAB", "KXNCAAMB"), ("NCAAB", "KXNCAAB"),
                ("NCAAF", "KXNCAAF"), ("TENNIS", "KXATP"), ("TENNIS", "KXWTA"))


def leg_league(ticker: str) -> str:
    s = ticker.split("-")[0]
    return next((n for n, k in _LEAGUE_KEYS if k in s), "OTHER")


def _reg4_facts(r: dict) -> dict:
    L = json.loads(r["legs"])
    return {"kinds": {_kind(lg["ticker"]) for lg in L}, "leagues": {leg_league(lg["ticker"]) for lg in L}}


# (key, label, side, rule): side "buyer" = buy at the price paid; "seller" = quote the legs multiplied x 1.0 / 1.1
REG4 = [
    ("b_spreads", "Buy: every leg a spread", "buyer", lambda r, f: f["kinds"] == {"spread"}),
    ("b_totals", "Buy: every leg a total", "buyer", lambda r, f: f["kinds"] == {"total"}),
    ("b_sharp2", "Buy: cheaper than sharp fair, 2+ sharp books on every leg", "buyer",
     lambda r, f: bool(r.get("indep_sharp")) and r["indep_sharp"] > r["fill_price"] and (r.get("sharp_min_books") or 0) >= 2),
    ("b_nhl_win", "Buy: NHL winners only", "buyer", lambda r, f: f["kinds"] == {"winner"} and f["leagues"] == {"NHL"}),
    ("b_tennis", "Buy: tennis match winners only", "buyer", lambda r, f: f["leagues"] == {"TENNIS"}),
    ("b_ncaaf_spread", "Buy: college football with a spread leg", "buyer",
     lambda r, f: "NCAAF" in f["leagues"] and "spread" in f["kinds"]),
    ("s_nfl_sg", "Sell: NFL same-game combos at the legs multiplied", "seller",
     lambda r, f: bool(r["same_game"]) and f["leagues"] == {"NFL"}),
]
REG4_GAMES = {"s_nfl_sg": 40}       # ~16 NFL games a week: decide at 40 games, not 100


# Registered batch 5 - LIVE combos (2026-12-13, Michael: "we can start testing all of these"). Fixed at REG5_TS before
# any of its data; judged only on combos requested from then on, decision at REG_GAMES games. Sports legs only (no
# crypto). In-play legs priced from the order book; break = Kalshi's live data says halftime / end of a period /
# timeout for every in-play leg's game (bot.combo_watch.is_break - its wording is checked against data/kalshi_game_status.jsonl).
REG5_TS = 1797234686
def _sports(f): return "OTHER" not in f["leagues"]
def _mids(r): return [leg_p(lg) for lg in json.loads(r["legs"])]
REG5 = [
    ("l_locked", "Live: near-locked legs (every leg 85-97c, different games, a leg in play)", "buyer",
     lambda r, f: _sports(f) and not r["same_game"] and (r.get("n_live") or 0) >= 1 and all(.85 <= p <= .97 for p in _mids(r))),
    ("l_break_buy", "Live: buy during a break (every in-play game stopped)", "buyer",
     lambda r, f: _sports(f) and (r.get("n_live") or 0) >= 1 and r.get("live_break") == 1),
    ("l_play_buy", "Live: buy during play (control)", "buyer",
     lambda r, f: _sports(f) and (r.get("n_live") or 0) >= 1 and r.get("live_break") == 0),
    ("l_spreads", "Live: every leg a spread, a leg in play", "buyer",
     lambda r, f: f["kinds"] == {"spread"} and (r.get("n_live") or 0) >= 1),
    ("l_break_sell", "Live: sell during a break at the legs multiplied x1.1 / x1.2", "seller12",
     lambda r, f: _sports(f) and (r.get("n_live") or 0) >= 1 and r.get("live_break") == 1),
    ("l_play_sell", "Live: sell during play (control)", "seller12",
     lambda r, f: _sports(f) and (r.get("n_live") or 0) >= 1 and r.get("live_break") == 0),
]



# Registered batch 6 - SPREAD combos (2026-12-15, Michael: "keep multiple rules"). From the spread-leg study the same
# day (tools/spread_legs.py, pre-game legs): legs priced 75-92c were ~2.7% cheap vs Kalshi's mid, college basketball +4.4%,
# small lines (under 5 pts) +3-4%, NBA -2.4% and NFL -4.7%; legs under 65c none. Chosen AFTER looking, so judged only on
# combos requested from REG6_TS on, buyer return after the estimated fee, luck per game, decision at REG_GAMES games.
# Every rule: every leg a spread, no leg in play, legs from different games.
REG6_TS = 1797388563


def _spl(t: str) -> str:
    s = t.split("-")[0]
    return next((k for k in ("NCAAMB", "NCAAWB", "NCAAF", "NBA", "NFL", "NHL") if k in s), "soccer/other")


def _sp_line(t: str) -> float | None:
    """Kalshi spread rung 'TEAM5' = wins by more than 4.5. Pure."""
    d = "".join(ch for ch in t.rsplit("-", 1)[-1] if ch.isdigit())
    return int(d) - 0.5 if d else None


def _sp_base(r: dict, f: dict) -> bool:
    return f["kinds"] == {"spread"} and not (r.get("n_live") or 0) and not r["same_game"]


def _sp_legs(r: dict) -> list:
    return [(lg["ticker"], leg_p(lg)) for lg in json.loads(r["legs"])]


COLLEGE = {"NCAAMB", "NCAAWB", "NCAAF"}
REG6 = [
    ("sp_all", "Spread combos, every one (2-3 legs) - the base line", "buyer", lambda r, f: _sp_base(r, f) and r["n_legs"] <= 3),
    ("sp_core", "Core rule: 2-3 legs, every leg 70-92c, line under 5, college / soccer / NHL", "buyer",
     lambda r, f: _sp_base(r, f) and r["n_legs"] <= 3 and all(.70 <= p <= .92 and (_sp_line(t) or 99) < 5 and _spl(t) not in ("NBA", "NFL")
                                                             for t, p in _sp_legs(r))),
    ("sp_7092", "Every leg 70-92c (2-4 legs, any league)", "buyer",
     lambda r, f: _sp_base(r, f) and r["n_legs"] <= 4 and all(.70 <= p <= .92 for _, p in _sp_legs(r))),
    ("sp_65", "Every leg 65c+ (any count, any league)", "buyer", lambda r, f: _sp_base(r, f) and all(p >= .65 for _, p in _sp_legs(r))),
    ("sp_college", "College only, every leg 60c+", "buyer",
     lambda r, f: _sp_base(r, f) and all(_spl(t) in COLLEGE and p >= .60 for t, p in _sp_legs(r))),
    ("sp_small", "Every line under 5 pts (2-3 legs)", "buyer",
     lambda r, f: _sp_base(r, f) and r["n_legs"] <= 3 and all((_sp_line(t) or 99) < 5 for t, _ in _sp_legs(r))),
    ("sp_35c", "Combo priced 35c+ (2-3 legs)", "buyer", lambda r, f: _sp_base(r, f) and r["n_legs"] <= 3 and (r.get("fill_price") or 0) >= .35),
    ("sp_pro", "Control: NBA / NFL spreads only", "buyer", lambda r, f: _sp_base(r, f) and all(_spl(t) in ("NBA", "NFL") for t, _ in _sp_legs(r))),
    ("sp_cheap", "Control: a leg under 60c", "buyer", lambda r, f: _sp_base(r, f) and any(p < .60 for _, p in _sp_legs(r))),
]


def reg6_rows(rows: list[dict]) -> dict:
    out = {k: [] for k, _, _, _ in REG6}
    for r in rows:
        if r["ts"] < REG6_TS or not r.get("indep_mid"):
            continue
        f = _reg4_facts(r)
        for k, _, _, rule in REG6:
            if rule(r, f):
                out[k].append(r)
    return out

def reg5_rows(rows: list[dict]) -> dict:
    out = {k: [] for k, _, _, _ in REG5}
    for r in rows:
        if r["ts"] < REG5_TS or not r.get("indep_mid"):
            continue
        f = _reg4_facts(r)
        for k, _, _, rule in REG5:
            if rule(r, f):
                out[k].append(r)
    return out


def reg4_rows(rows: list[dict]) -> dict:
    """{key: [rows]} for the batch-4 tests, combos requested from REG4_TS only."""
    out = {k: [] for k, _, _, _ in REG4}
    for r in rows:
        if r["ts"] < REG4_TS or not r.get("indep_mid"):
            continue
        f = _reg4_facts(r)
        for k, _, _, rule in REG4:
            if rule(r, f):
                out[k].append(r)
    return out


def seller_items(rows, m=1.0) -> list[tuple]:
    """Paper seller sales as (t, game, profit, collateral) after the estimated fee. Pure."""
    out = []
    for r in rows:
        q = min(0.99, r["indep_mid"] * m)
        if r.get("result") in ("yes", "no") and q <= r["fill_price"]:
            out.append(((r.get("settled_ts") or r["ts"]), r["first_game"],
                        q - (1.0 if r["result"] == "yes" else 0.0) - combo_fee(q), 1 - q))
    return out


def _seller_line(rows, label, m=1.0):
    """Paper seller: quote = legs multiplied x m; a sale when the buyer paid at least that; profit per $ of collateral
    after the estimated fee, luck counted per game."""
    by = defaultdict(lambda: [0.0, 0.0])
    n = 0
    for r in rows:
        q = min(0.99, r["indep_mid"] * m)
        if q > r["fill_price"]:
            continue
        n += 1
        by[r["first_game"]][0] += q - (1.0 if r["won"] else 0.0) - combo_fee(q)
        by[r["first_game"]][1] += 1 - q
    if not by:
        print(f"  {label:<30} no sales yet")
        return
    tot, held = sum(v[0] for v in by.values()), sum(v[1] for v in by.values())
    mm = tot / held
    se = math.sqrt(sum((v[0] - mm * v[1]) ** 2 for v in by.values())) / held
    print(f"  {label:<30} sales={n:>5} games={len(by):>4}  seller per $ held {mm:+6.1%}  (range {mm - 1.96 * se:+.1%} to {mm + 1.96 * se:+.1%})")


# Combo fee (2026-12-04): Kalshi's combo fee isn't published; the registered tests are SCORED after this estimate
# (Kalshi's usual 0.07 x P x (1-P) per contract). Scoring only - it doesn't change which combos a test counts.
COMBO_FEE_COEF = 0.07


def combo_fee(p: float) -> float:
    return COMBO_FEE_COEF * p * (1 - p)


def _clustered_fee(rows, label):
    """Buyer's return per $1 AFTER the estimated fee, luck counted per game."""
    if not rows:
        print(f"  {label:<30} n=0")
        return
    by = defaultdict(lambda: [0.0, 0.0])
    for r in rows:
        cost = r["fill_price"] + combo_fee(r["fill_price"])
        by[r["first_game"]][0] += (1.0 if r["won"] else 0.0) - cost
        by[r["first_game"]][1] += cost
    tot, stake = sum(v[0] for v in by.values()), sum(v[1] for v in by.values())
    m = tot / stake
    se = math.sqrt(sum((v[0] - m * v[1]) ** 2 for v in by.values())) / stake
    print(f"  {label:<30} n={len(rows):>5} games={len(by):>4}  buyer after fee {m:+6.1%}  (range {m - 1.96 * se:+.1%} to {m + 1.96 * se:+.1%})")


def registered(r: dict) -> bool:
    legs = json.loads(r["legs"])
    return (r["ts"] >= REG_TS and not r["same_game"] and r["indep_mid"] and .95 <= r["fill_price"] / r["indep_mid"] <= 1.10
            and all(lg["yes_ask"] - lg["yes_bid"] <= .04 + 1e-9 for lg in legs))
LEG_FAIR_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "kalshi_leg_fair.json")
LEG_FAIR_MAX_AGE_S = 600
_leg_fair = {"mtime": 0.0, "legs": {}, "ts": 0.0}


def leg_fairs() -> dict:
    """{ticker: {"p_yes", "n_sharp", ...}} from the screener, or {} if missing / too old."""
    try:
        mt = os.path.getmtime(LEG_FAIR_FILE)
        if mt != _leg_fair["mtime"]:
            with open(LEG_FAIR_FILE) as f:
                j = json.load(f)
            _leg_fair.update(mtime=mt, legs=j.get("legs") or {}, ts=j.get("ts") or mt)
    except (OSError, ValueError):
        return {}
    return _leg_fair["legs"] if time.time() - _leg_fair["ts"] < LEG_FAIR_MAX_AGE_S else {}

S = requests.Session()


def get(path, auth=False, **params):
    params = {k: v for k, v in params.items() if v is not None}
    for attempt in range(4):
        try:
            h = auth_headers("GET", API + path) if auth else None
            r = S.get(HOST + API + path, headers=h, params=params, timeout=20)
        except requests.RequestException:
            time.sleep(2 + 2 * attempt)
            continue
        if r.status_code == 429:
            time.sleep(2 + 3 * attempt)
            continue
        if r.status_code >= 400:
            log.warning("GET %s -> %s %s", path, r.status_code, r.text[:200])
            return None
        return r.json()
    return None


def conn():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    c.execute("""CREATE TABLE IF NOT EXISTS rfq (
        id TEXT PRIMARY KEY, ts REAL, ticker TEXT, collection TEXT, n_legs INT, legs TEXT,
        contracts REAL, target_cost REAL, indep_mid REAL, indep_bid REAL, indep_ask REAL,
        same_game INT, first_game TEXT,
        fill_checked INT DEFAULT 0, fill_price REAL, fill_count REAL, fill_ts REAL, fill_match TEXT,
        result TEXT, settled_ts REAL)""")
    c.execute("CREATE INDEX IF NOT EXISTS rfq_open ON rfq(fill_checked, result)")
    # how much of the request stream is recorded (bot/combo_incentive.py scales its sample by seen / recorded)
    c.execute("CREATE TABLE IF NOT EXISTS seen_rate (ts REAL, seen INT, recorded INT)")
    cols = {r[1] for r in c.execute("PRAGMA table_info(rfq)")}
    for col, typ in (("sharp_legs", "INT"), ("indep_sharp", "REAL"), ("sharp_min_books", "INT"),
                     ("any_live", "INT"), ("fill_legs", "TEXT"), ("fill_mid", "REAL"), ("fill_mid_after", "REAL"),
                     ("n_live", "INT"), ("live_px", "INT"), ("live_break", "INT")):
        if col not in cols:
            c.execute(f"ALTER TABLE rfq ADD COLUMN {col} {typ}")
    return c


def game_of(event_ticker: str) -> str:
    return event_ticker.split("-", 1)[1] if "-" in event_ticker else event_ticker


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def price_legs(legs):
    """Each leg's yes bid/ask now; None if any leg has no two-sided price."""
    tick = [lg["market_ticker"] for lg in legs]
    j = get("/markets", tickers=",".join(tick))
    by = {m["ticker"]: m for m in (j or {}).get("markets", [])}
    out = []
    for lg in legs:
        m = by.get(lg["market_ticker"])
        if not m:
            return None
        bid, ask = _num(m.get("yes_bid_dollars")), _num(m.get("yes_ask_dollars"))
        if bid is None or ask is None or ask <= 0 or ask < bid or ask >= 1:
            return None
        out.append({"ticker": lg["market_ticker"], "event": lg["event_ticker"], "side": lg["side"],
                    "yes_bid": bid, "yes_ask": ask, "status": m.get("status")})
    return out


# In-game combos (2026-12-13, Michael: "start testing the combo at live games too"). Requests were always recorded
# whatever the game state, but never split, and an in-play leg was priced from the REST listing, which lags the live
# book by a few cents. Now each leg's game start comes from Kalshi's /milestones (cached per game), and a leg whose
# game has started is re-priced from its own order book (/markets/{t}/orderbook - current). Stored: `n_live` (legs in
# play at the request) and `live_px` (1 = in-play legs priced from the order book; 0 / NULL = listing, i.e. rows
# back-filled from before this change). The report splits pre-game / mixed / every leg in play.
_START: dict = {}          # game key -> (start ts or None, looked up at)
START_RETRY_S = 3600


def game_start(event: str, now: float | None = None, fetch=None) -> float | None:
    """The game's scheduled start (Kalshi milestone), cached; None if Kalshi has none."""
    now = now or time.time()
    g = game_of(event)
    hit = _START.get(g)
    if hit and (hit[0] is not None or now - hit[1] < START_RETRY_S):
        return hit[0]
    j = (fetch or get)("/milestones", related_event_ticker=event, limit=5) or {}
    ts = []
    for m in j.get("milestones") or []:
        if event in (m.get("related_event_tickers") or []) + (m.get("primary_event_tickers") or []) and m.get("start_date"):
            try:
                ts.append(parse_ts(m["start_date"]))
            except ValueError:
                pass
    s = min(ts) if ts else None
    _START[g] = (s, now)
    return s


def book_bid_ask(book: dict):
    """(yes bid, yes ask) from Kalshi's `orderbook_fp`, or None if one side is empty. Pure."""
    yes_bids = [float(p) for p, q in (book.get("yes_dollars") or []) if float(q) > 0]
    no_bids = [float(p) for p, q in (book.get("no_dollars") or []) if float(q) > 0]
    if not yes_bids or not no_bids:
        return None
    bid, ask = max(yes_bids), round(1 - max(no_bids), 4)
    return (bid, ask) if 0 < ask < 1 and bid <= ask else None


_MS: dict = {}            # game -> ((milestone type, id) or None, looked-up ts)
_GS: dict = {}            # game -> (state, read ts)
GS_TTL_S = 15
_GS_SEEN: set = set()
GS_LOG = os.path.join(os.path.dirname(__file__), "..", "data", "kalshi_game_status.jsonl")


def is_break(d: dict) -> bool | None:
    """Is a game in a stoppage right now - halftime / end of a period / timeout? From Kalshi's live data (2026-12-13).
    Basketball/hockey report `period_remaining_time` + `last_event_is_timeout`, football `clock` + `quarter`; tennis has
    no clock (status 'live', `match_status` '2nd_set') - left unknown. None = not a game in progress, or unknown. Pure."""
    st = (d.get("status") or "").lower()
    if not st or st in ("scheduled", "closed", "final", "finished") or d.get("widget_status") == "finished":
        return None
    if any(w in st for w in ("half", "intermission", "break", "end_of", "timeout")):
        return True
    clock = d.get("period_remaining_time", d.get("clock"))
    if clock is None:
        return None
    return bool(d.get("last_event_is_timeout")) or str(clock).strip() in ("0:00", "00:00", "0:00.0", "0")


def game_state(event: str, now: float | None = None, fetch=None) -> dict | None:
    """Kalshi's live game state for a leg's game (period, clock, score, timeout), cached GS_TTL_S; None for markets
    with no live sports data (crypto, etc.)."""
    now = now or time.time()
    fetch = fetch or get
    g = game_of(event)
    hit = _GS.get(g)
    if hit and now - hit[1] < GS_TTL_S:
        return hit[0]
    ms = _MS.get(g)
    if ms is None or (ms[0] is None and now - ms[1] > 3600):
        j = fetch("/milestones", related_event_ticker=event, limit=5) or {}
        m = next((m for m in j.get("milestones") or [] if m.get("category") == "Sports"), None)
        ms = _MS[g] = ((m["type"], m["id"]) if m else None, now)
    if ms[0] is None:
        _GS[g] = (None, now)
        return None
    d = ((fetch(f"/live_data/{ms[0][0]}/milestone/{ms[0][1]}") or {}).get("live_data") or {}).get("details") or {}
    st = {"status": d.get("status"), "period": d.get("period", d.get("quarter")), "clock": d.get("period_remaining_time", d.get("clock")),
          "timeout": d.get("last_event_is_timeout"), "score": [d.get("away_points"), d.get("home_points")],
          "brk": is_break(d)}
    key = (d.get("status"), d.get("widget_status"), d.get("period_type"))
    if key not in _GS_SEEN:                  # every distinct status wording, to check the break rule against
        _GS_SEEN.add(key)
        try:
            with open(GS_LOG, "a") as f:
                f.write(json.dumps({"ts": now, "event": event, "details": d}) + "\n")
        except OSError:
            pass
    _GS[g] = (st, now)
    return st


def mark_live(legs: list[dict], req_ts: float, starts=None, book=None, state=None) -> int:
    """Tag each leg with its game start and whether it was in play at req_ts; re-price in-play legs from the order
    book (when `book` is given and answers). Returns how many legs were in play."""
    starts = starts or game_start
    n = 0
    for lg in legs:
        s = starts(lg["event"])
        lg["start"] = s
        lg["live"] = bool(s and s <= req_ts)
        if lg["live"]:
            n += 1
            if state:
                try:
                    lg["gs"] = state(lg["event"])
                except Exception:  # noqa: BLE001 - game state is a bonus
                    lg["gs"] = None
            if book:
                ba = book(lg["ticker"])
                if ba:
                    lg["yes_bid"], lg["yes_ask"], lg["px"] = ba[0], ba[1], "book"
    return n


def _book_now(ticker: str):
    j = get(f"/markets/{ticker}/orderbook")
    return book_bid_ask((j or {}).get("orderbook_fp") or {})


def leg_p(lg, which="mid"):
    """Chance of the leg as taken (its side), from the yes bid/ask."""
    if which == "mid":
        y = (lg["yes_bid"] + lg["yes_ask"]) / 2
        return y if lg["side"] == "yes" else 1 - y
    # 'bid' = what the legs could be sold for (low), 'ask' = bought for (high)
    if lg["side"] == "yes":
        return lg["yes_bid"] if which == "bid" else lg["yes_ask"]
    return 1 - lg["yes_ask"] if which == "bid" else 1 - lg["yes_bid"]


def parse_ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def record(c, r) -> bool:
    legs = price_legs(r["mve_selected_legs"])
    if not legs:
        return False
    req_ts = parse_ts(r["created_ts"])
    n_live = mark_live(legs, req_ts, book=_book_now, state=game_state)
    games = [game_of(lg["event"]) for lg in legs]
    fairs = leg_fairs()
    sharp = []
    for lg in legs:
        f = fairs.get(lg["ticker"])
        if f:
            lg["sharp_p_yes"], lg["sharp_n"], lg["sharp_live"] = f["p_yes"], f["n_sharp"], f.get("live")
            sharp.append((f["p_yes"] if lg["side"] == "yes" else 1 - f["p_yes"], f["n_sharp"]))
    whole = len(sharp) == len(legs)
    c.execute("""INSERT OR IGNORE INTO rfq (id, ts, ticker, collection, n_legs, legs, contracts,
        target_cost, indep_mid, indep_bid, indep_ask, same_game, first_game, sharp_legs, indep_sharp,
        sharp_min_books, any_live, n_live, live_px)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (r["id"], req_ts, r["market_ticker"], r.get("mve_collection_ticker"),
               len(legs), json.dumps(legs), _num(r.get("contracts_fp")), _num(r.get("target_cost_dollars")),
               math.prod(leg_p(lg) for lg in legs), math.prod(leg_p(lg, "bid") for lg in legs),
               math.prod(leg_p(lg, "ask") for lg in legs), int(len(set(games)) < len(games)), games[0],
               len(sharp), math.prod(p for p, _ in sharp) if whole else None,
               min(n for _, n in sharp) if whole else None,
               int(any(lg.get("sharp_live") for lg in legs)) if sharp else None,
               n_live, int(any(lg.get("px") == "book" for lg in legs)) if n_live else 0))
    c.execute("UPDATE rfq SET live_break=? WHERE id=?", (live_break(legs), r["id"]))
    c.commit()
    return True


def live_break(legs: list[dict]) -> int | None:
    """1 = every in-play leg's game is in a stoppage, 0 = some in-play leg's game is in play, None = no in-play legs
    or a state is unknown. Pure."""
    live = [lg for lg in legs if lg.get("live")]
    if not live:
        return None
    b = [(lg.get("gs") or {}).get("brk") for lg in live]
    if any(x is False for x in b):
        return 0
    return 1 if all(x is True for x in b) else None


def backfill_live(limit: int | None = None, pace_s: float = 0.2) -> int:
    """Set n_live on rows recorded before 2026-12-13 from each leg's game start (prices stay the listing's:
    live_px = 0). Returns rows updated."""
    c = conn()
    rows = c.execute("SELECT id, ts, legs FROM rfq WHERE n_live IS NULL ORDER BY ts DESC" + (f" LIMIT {int(limit)}" if limit else "")).fetchall()
    done = 0
    for rid, ts, legs_s in rows:
        legs = json.loads(legs_s)
        before = len(_START)
        n = mark_live(legs, ts)
        if len(_START) > before:
            time.sleep(pace_s)
        c.execute("UPDATE rfq SET n_live=?, live_px=0, legs=? WHERE id=?", (n, json.dumps(legs), rid))
        done += 1
        if done % 500 == 0:
            c.commit()
            log.info("backfill in-play: %d of %d rows, %d games looked up", done, len(rows), len(_START))
    c.commit()
    return done


# Leg prices at the FILL, not just at the request (2026-12-04, Michael: "do this too" - the fill comes ~27 s (up to 3 min)
# after the request; if a maker prices a combo low because a leg moved since, the "fair" from request-time leg prices is
# out of date). From Kalshi's 1-minute candles: "before" = the last minute closed at or before the fill (what the maker
# saw), "after" = the minute the fill happened in. A minute with no candle had no change, so the price carries forward;
# no candle since the request = the request-time price still stood.
def fill_leg_prices(legs: list[dict], req_ts: float, fill_ts: float, candles: dict | None = None) -> list[dict] | None:
    if candles is None:
        d = get("/markets/candlesticks", market_tickers=",".join(lg["ticker"] for lg in legs),
                start_ts=int(req_ts) - 3600, end_ts=int(fill_ts) + 120, period_interval=1)
        if d is None:
            return None
        candles = {(m.get("market_ticker") or m.get("ticker")): m.get("candlesticks") or [] for m in d.get("markets") or []}
    out = []
    for lg in legs:
        rows = []
        for cd in candles.get(lg["ticker"]) or []:
            b, a = _num((cd.get("yes_bid") or {}).get("close_dollars")), _num((cd.get("yes_ask") or {}).get("close_dollars"))
            if b is not None and a is not None and 0 < a < 1 and a >= b:
                rows.append((cd["end_period_ts"], b, a))
        rows.sort()
        before = [x for x in rows if x[0] <= fill_ts]
        if before and before[-1][0] >= req_ts - 60:
            b0 = before[-1]
        elif before:
            b0 = before[-1]                                   # last change was before the request: still the price
        else:
            b0 = (req_ts, lg["yes_bid"], lg["yes_ask"])
        after = [x for x in rows if fill_ts < x[0] <= fill_ts + 120]
        a0 = after[0] if after else b0
        out.append({"b": b0[1], "a": b0[2], "b2": a0[1], "a2": a0[2]})
    return out


def _fill_mids(legs, fl):
    pre = math.prod(leg_p({**lg, "yes_bid": f["b"], "yes_ask": f["a"]}) for lg, f in zip(legs, fl))
    post = math.prod(leg_p({**lg, "yes_bid": f["b2"], "yes_ask": f["a2"]}) for lg, f in zip(legs, fl))
    return pre, post


def store_fill_prices(c, rid, legs, req_ts, fill_ts) -> bool:
    fl = fill_leg_prices(legs, req_ts, fill_ts)
    if not fl:
        return False
    pre, post = _fill_mids(legs, fl)
    c.execute("UPDATE rfq SET fill_legs=?, fill_mid=?, fill_mid_after=? WHERE id=?", (json.dumps(fl), pre, post, rid))
    return True


def backfill_fill_prices(since: float, pace_s: float = 0.25, limit: int | None = None) -> int:
    """Fill-time leg prices for fills already on file (one candle request per combo, paced)."""
    c = conn()
    rows = c.execute("SELECT id, ts, legs, fill_ts FROM rfq WHERE fill_ts IS NOT NULL AND fill_legs IS NULL AND ts >= ? ORDER BY ts",
                     (since,)).fetchall()
    n = 0
    for rid, ts, legs, fts in rows[:limit]:
        try:
            n += store_fill_prices(c, rid, json.loads(legs), ts, fts)
            c.commit()                   # every row: never hold the write lock the live recorder needs
        except Exception as e:  # noqa: BLE001
            log.warning("backfill %s: %s", rid, e)
        time.sleep(pace_s)
    c.commit()
    return n


def check_fills(c, now):
    rows = c.execute("SELECT id, ts, ticker, contracts FROM rfq WHERE fill_checked=0 AND ts < ?",
                     (now - FILL_WINDOW_S - 10,)).fetchall()
    for rid, ts, ticker, contracts in rows:
        j = get("/markets/trades", ticker=ticker, min_ts=int(ts) - 2, max_ts=int(ts) + FILL_WINDOW_S, limit=100)
        if j is None:
            continue
        buys = sorted((t for t in j.get("trades", []) if t.get("taker_side") == "yes"
                       and parse_ts(t["created_time"]) >= ts),   # earlier trades were someone else's
                      key=lambda t: t["created_time"])
        pick, how = None, None
        if contracts:
            exact = [t for t in buys if abs((_num(t.get("count_fp")) or 0) - contracts) < 0.01]
            if exact:
                pick, how = exact[0], "count"
        if pick is None and buys:
            pick, how = buys[0], "first"
        if pick:
            c.execute("UPDATE rfq SET fill_checked=1, fill_price=?, fill_count=?, fill_ts=?, fill_match=? WHERE id=?",
                      (_num(pick["yes_price_dollars"]), _num(pick.get("count_fp")),
                       parse_ts(pick["created_time"]), how, rid))
            try:
                lg = c.execute("SELECT legs FROM rfq WHERE id=?", (rid,)).fetchone()
                store_fill_prices(c, rid, json.loads(lg[0]), ts, parse_ts(pick["created_time"]))
            except Exception as e:  # noqa: BLE001 - the fill itself is already saved
                log.warning("fill prices %s: %s", rid, e)
        else:
            c.execute("UPDATE rfq SET fill_checked=1 WHERE id=?", (rid,))
    c.commit()
    return len(rows)


def settle(c, now):
    rows = c.execute("""SELECT DISTINCT ticker FROM rfq WHERE fill_price IS NOT NULL AND result IS NULL
                        AND ts < ?""", (now - 3 * 3600,)).fetchall()
    tickers = [r[0] for r in rows]
    done = 0
    for i in range(0, len(tickers), 50):
        j = get("/markets", tickers=",".join(tickers[i:i + 50]))
        for m in (j or {}).get("markets", []):
            res = m.get("result")
            if res in ("yes", "no"):
                c.execute("UPDATE rfq SET result=?, settled_ts=? WHERE ticker=? AND result IS NULL",
                          (res, now, m["ticker"]))
                done += 1
            elif res:   # scalar / void: left out of every number
                c.execute("UPDATE rfq SET result='void', settled_ts=? WHERE ticker=? AND result IS NULL",
                          (now, m["ticker"]))
    c.commit()
    return done


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    c = conn()
    seen: set = set(r[0] for r in c.execute("SELECT id FROM rfq"))
    last_fill = last_settle = last_log = 0.0
    n_new = 0
    seen_n = rec_n = 0
    last_rate = last_inc = time.time()
    log.info("combo watch started (paper, read-only): %d requests on file", len(seen))
    while True:
        t0 = time.time()
        j = get("/communications/rfqs", auth=True, limit=100, status="open")
        fresh = [r for r in (j or {}).get("rfqs", []) if r["id"] not in seen
                 and 0 < len(r.get("mve_selected_legs") or []) <= MAX_LEGS]
        for r in (j or {}).get("rfqs", []):
            seen.add(r["id"])
        random.shuffle(fresh)
        seen_n += len(fresh)
        for r in fresh[:PER_POLL]:
            try:
                ok = record(c, r)
                n_new += ok
                rec_n += ok
            except Exception as e:   # one odd request must not stop the watch
                log.warning("record %s: %s", r.get("id"), e)
        now = time.time()
        if now - last_fill > 30:
            check_fills(c, now)
            last_fill = now
        if now - last_settle > SETTLE_EVERY_S:
            settle(c, now)
            last_settle = now
        if now - last_log > 600:
            tot, filled, settled = c.execute("""SELECT COUNT(*), SUM(fill_price IS NOT NULL),
                SUM(result IN ('yes','no')) FROM rfq""").fetchone()
            log.info("recorded %d new; on file %d requests, %d traded, %d settled", n_new, tot, filled or 0,
                     settled or 0)
            n_new, last_log = 0, now
        if now - last_rate > 600:
            c.execute("INSERT INTO seen_rate VALUES (?,?,?)", (now, seen_n, rec_n))
            c.commit()
            seen_n = rec_n = 0
            last_rate = now
        if now - last_inc > 3600:              # combo-leg incentive estimate, hourly (bot/combo_incentive.py)
            last_inc = now
            try:
                from bot import combo_incentive
                combo_incentive.refresh()
            except Exception as e:   # noqa: BLE001 - an estimate failing must not stop the watch
                log.warning("combo incentive estimate: %s", e)
        if len(seen) > 200000:
            seen = set(r[0] for r in c.execute("SELECT id FROM rfq"))
        time.sleep(max(0.2, POLL_S - (time.time() - t0)))


# --- report ------------------------------------------------------------------------------

def _clustered(rows, label):
    if not rows:
        print(f"  {label:<30} n=0")
        return
    by = defaultdict(float)
    for r in rows:
        by[r["first_game"]] += (1.0 if r["won"] else 0.0) - r["fill_price"]
    exp = sum(r["fill_price"] for r in rows)
    won = sum(r["won"] for r in rows)
    se = math.sqrt(sum(v * v for v in by.values())) or 1e-9
    ratio = sum(r["fill_price"] for r in rows) / max(1e-9, sum(r["indep_mid"] for r in rows))
    print(f"  {label:<30} n={len(rows):>5} games={len(by):>4}  paid/indep {ratio:4.2f}  "
          f"expected {exp:7.1f}  won {won:5d}  buyer {(won - exp) / max(1e-9, exp):+6.1%}  z {(won - exp) / se:+.2f}")


def _kind(ticker: str) -> str:
    """winner / spread / total / team total / player prop / other, from the leg's series (tools/combo_patterns.kind)."""
    s = ticker.split("-")[0].upper()
    if "SPREAD" in s:
        return "spread"
    if "TEAMTOTAL" in s:
        return "team total"
    if "TOTAL" in s:
        return "total"
    if s.endswith("GAME") or s.endswith("MATCH"):
        return "winner"
    if any(x in s for x in ("PTS", "REB", "AST", "3PT", "PRA", "STL", "BLK", "2D", "3D", "REC", "YDS", "TD",
                            "PASS", "RSH", "LONG", "SOG", "GOAL")):
        return "player prop"
    return "other"


def fill_view(rows):
    """Test 2 diagnostic (not a new test - the registered rule is unchanged): was the combo still below fair at the
    FILL, with each leg's price at that moment? Tells a stale request-time "fair" apart from bad luck."""
    f = [r for r in rows if r.get("fill_mid")]
    if not f:
        print("    fill-time leg prices: none yet")
        return
    n = len(f)
    print(f"    fill-time leg prices for {n} of {len(rows)}: fair at request {sum(r['indep_mid'] for r in f) / n:.3f}, "
          f"at the fill {sum(r['fill_mid'] for r in f) / n:.3f}, paid {sum(r['fill_price'] for r in f) / n:.3f} (averages)")
    st = [r for r in f if r["fill_mid"] / r["fill_price"] - 1 >= REG2_EDGE]
    gone = [r for r in f if r["fill_mid"] / r["fill_price"] - 1 < REG2_EDGE]
    print(f"    still {REG2_EDGE:.0%}+ below fair at the fill: {len(st)}; no longer: {len(gone)}")
    for lbl, v in (("still below fair at the fill", st), ("no longer below fair at the fill", gone)):
        if v and all(r.get("won") is not None for r in v):
            e, w = sum(r["fill_mid"] for r in v), sum(r["won"] for r in v)
            sd = math.sqrt(sum(r["fill_mid"] * (1 - r["fill_mid"]) for r in v)) or 1
            print(f"      {lbl}: won {w} vs {e:.1f} expected at fill-time prices (z {(w - e) / sd:+.2f})")
            _clustered_fee(v, "  " + lbl)


LIVE_TS = 1797193200.0     # 2026-12-13 12:20 PT: in-play legs priced from the order book from here on


def live_state(r: dict) -> str | None:
    """'pre-game' / 'mixed' / 'in play' from n_live; None when not known yet. Pure."""
    n = r.get("n_live")
    if n is None:
        return None
    return "pre-game" if n == 0 else "in play" if n >= r["n_legs"] else "mixed"


def live_view(rows):
    print("IN-GAME vs PRE-GAME (game state of each leg at the request; before Dec 13 in-play legs used the lagging listing price)")
    for st in ("pre-game", "mixed", "in play"):
        v = [r for r in rows if live_state(r) == st]
        _clustered_fee(v, f"{st}, buyer")
        _seller_line(v, f"{st}, seller x1.0", 1.0)
        _seller_line(v, f"{st}, seller x1.1", 1.1)
    new = [r for r in rows if r["ts"] >= LIVE_TS and live_state(r) in ("mixed", "in play")]
    print(f" from Dec 13 on (in-play legs priced from the order book): {len(new)} settled in-game combos")
    _clustered_fee(new, "in-game, buyer")
    _seller_line(new, "in-game, seller x1.0", 1.0)
    _seller_line(new, "in-game, seller x1.1", 1.1)
    _seller_line(new, "in-game, seller x1.2", 1.2)


def report():
    c = conn()
    c.row_factory = sqlite3.Row
    tot, filled = c.execute("SELECT COUNT(*), SUM(fill_price IS NOT NULL) FROM rfq").fetchone()
    rows = [dict(r) for r in c.execute("SELECT * FROM rfq WHERE fill_price IS NOT NULL AND result IN ('yes','no')")]
    for r in rows:
        r["won"] = r["result"] == "yes"
    print(f"{tot} requests recorded, {filled or 0} traded, {len(rows)} traded and settled")
    reg = [r for r in rows if registered(r)]
    print(f"REGISTERED TEST (from {datetime.fromtimestamp(REG_TS):%b %d %H:%M}): different games, fairly priced legs - "
          f"{len({r['first_game'] for r in reg})} of {REG_GAMES} games")
    _clustered_fee(reg, "registered pattern")
    reg2 = [r for r in rows if registered_ev(r)]
    print(f"REGISTERED TEST 2 (from {datetime.fromtimestamp(REG2_TS):%b %d %H:%M}): different games, priced {REG2_EDGE:.0%}+ below the legs - "
          f"{len({r['first_game'] for r in reg2})} of {REG_GAMES} games")
    _clustered_fee(reg2, "registered +EV pattern")
    fill_view(reg2)
    reg3 = [r for r in rows if registered_leg_edge(r)]
    print(f"REGISTERED TEST 3 (from {datetime.fromtimestamp(REG3_TS):%b %d %H:%M}): every leg underpriced per the sharp books, +EV after fee - "
          f"{len({r['first_game'] for r in reg3})} of {REG_GAMES} games")
    _clustered_fee(reg3, "registered leg-edge pattern")
    r4 = reg4_rows(rows)
    print(f"REGISTERED BATCH 4 (from {datetime.fromtimestamp(REG4_TS):%b %d %H:%M}):")
    for k, label, side, _ in REG4:
        v = r4[k]
        print(f" {label} - {len({r['first_game'] for r in v})} of {REG4_GAMES.get(k, REG_GAMES)} games")
        if side == "buyer":
            _clustered_fee(v, "buyer")
        else:
            _seller_line(v, "seller, quote x1.0", 1.0)
            _seller_line(v, "seller, quote x1.1", 1.1)
    r5 = reg5_rows(rows)
    print(f"REGISTERED BATCH 5 - LIVE (from {datetime.fromtimestamp(REG5_TS):%b %d %H:%M}):")
    for k, label, side, _ in REG5:
        v = r5[k]
        print(f" {label} - {len({r['first_game'] for r in v})} of {REG_GAMES} games")
        if side == "buyer":
            _clustered_fee(v, "buyer")
        else:
            _seller_line(v, "seller, quote x1.1", 1.1)
            _seller_line(v, "seller, quote x1.2", 1.2)
    r6 = reg6_rows(rows)
    print(f"REGISTERED BATCH 6 - SPREAD COMBOS (from {datetime.fromtimestamp(REG6_TS):%b %d %H:%M}; pre-game, different games, every leg a spread):")
    for k, label, side, _ in REG6:
        v = r6[k]
        print(f" {label} - {len({r['first_game'] for r in v})} of {REG_GAMES} games")
        _clustered_fee(v, "buyer")
    print("BUYER: wins the traded prices expected vs actual (luck counted per game)")
    _clustered(rows, "all")
    _clustered([r for r in rows if r["same_game"]], "some legs share a game")
    _clustered([r for r in rows if not r["same_game"]], "all legs different games")
    for lo, hi in ((2, 3), (4, 6), (7, 12)):
        _clustered([r for r in rows if lo <= r["n_legs"] <= hi], f"{lo}-{hi} legs")
    for lo, hi in ((0, .95), (.95, 1.1), (1.1, 1.3), (1.3, 99)):
        _clustered([r for r in rows if lo <= r["fill_price"] / max(1e-9, r["indep_mid"]) < hi],
                   f"paid/indep {lo}-{hi}")
    live_view(rows)
    sh = [r for r in rows if r.get("indep_sharp")]
    print(f"BUYER vs SHARP: {len(sh)} traded+settled combos with a sharp price on every leg "
          f"(edge = sharp fair / price paid - 1)")
    _clustered(sh, "all with sharp legs")
    for lo, hi in ((-9, -0.05), (-0.05, 0.0), (0.0, 0.05), (0.05, 0.10), (0.10, 9)):
        _clustered([r for r in sh if lo <= r["indep_sharp"] / max(1e-9, r["fill_price"]) - 1 < hi],
                   f"edge {lo:+.0%} to {hi:+.0%}")
    _clustered([r for r in sh if r["indep_sharp"] > r["fill_price"] and r["sharp_min_books"] >= 2],
               "edge > 0, 2+ sharp books/leg")
    _clustered([r for r in sh if r["indep_sharp"] > r["fill_price"] and not r["any_live"]],
               "edge > 0, every game pre-game")
    _clustered([r for r in sh if r["indep_sharp"] > r["fill_price"] and not r["same_game"]],
               "edge > 0, legs different games")
    print("PATTERNS (2026-12-03, from tools/combo_patterns.py on past fills; leg chance = its mid at the request)")
    for r in rows:
        r["L"] = [{"p": leg_p(lg), "kind": _kind(lg["ticker"]), "side": lg["side"]} for lg in json.loads(r["legs"])]
    _clustered([r for r in rows if all(x["p"] >= .80 for x in r["L"])], "every leg 80c+ (chalk)")
    _clustered([r for r in rows if all(x["p"] >= .60 for x in r["L"])], "every leg 60c+")
    _clustered([r for r in rows if any(x["p"] < .30 for x in r["L"])], "a leg under 30c")
    for k in ("winner", "total", "spread", "player prop"):
        _clustered([r for r in rows if all(x["kind"] == k for x in r["L"])], f"every leg a {k}")
    _clustered([r for r in rows if r["fill_price"] / max(1e-9, r["indep_mid"]) < .9], "paid under 0.9x the product")
    print("SELLER (paper): quote = independent fair x M; sale made when at/under the traded price")
    for m in MARGINS:
        sold = [r for r in rows if min(0.99, r["indep_mid"] * m) <= r["fill_price"]]
        if not sold:
            print(f"  M {m:.2f}: no sales")
            continue
        q = [min(0.99, r["indep_mid"] * m) for r in sold]
        pnl = sum(qi - (1.0 if r["won"] else 0.0) for qi, r in zip(q, sold))
        risk = sum(1 - qi for qi in q)
        by = defaultdict(float)
        for qi, r in zip(q, sold):
            by[r["first_game"]] += qi - (1.0 if r["won"] else 0.0)
        se = math.sqrt(sum(v * v for v in by.values())) or 1e-9
        print(f"  M {m:.2f}: sales {len(sold):>5} of {len(rows)}  profit per contract {pnl / len(sold):+.4f}  "
              f"per $ held {pnl / max(1e-9, risk):+6.1%}  z {pnl / se:+.2f}")


if __name__ == "__main__":
    if "--report" in sys.argv:
        report()
    elif "--backfill-live" in sys.argv:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        print(backfill_live(), "rows updated")
    else:
        run()
