"""
Paper simulations next to the screeners - added 2026-11-27.

Michael: "run simulation on the side. sorted by bets likely placed
(seperated by sports book). and then record these bets, track these win and
record how the clv line moves... seperate live with pregame (for live game
uses how the line move after bets are placed instead of clv)", then the same
day: "15 minutes after is very stupid. do it right after... create a new
simulation for pickem too... create a treshold ev value of what is supposed
to bet. add a simulation for arb betting too".

Three simulations, all paper - nothing is ever placed:

1. +EV bets (`sim_bets`, kind 'ev'; single pick'em picks are kind 'pickem').
   Every +EV row gets a 0-100 "likely placed" score (`placeable_score`); a
   bet is recorded when it clears the thresholds in `settings()` (editable on
   the /sim page), once per side per book.
   * Pregame: the same-line sharp no-vig chance is re-read every screener poll
     until the start; the last reading = the close; CLV = the bet's EV at it.
   * Live: there is no meaningful close, so live bets are judged by MARKOUTS -
     the same-line sharp chance 5, 10, 20, 30, 60, 120 and 300 seconds after
     the bet (the standard way trading desks judge a fill: did the price move
     towards you right after, or against you = you were picked off) - plus
     whether the book still offered the price 5-10 s later (could you really
     have got it). A separate fast loop (`live_loop`, every LIVE_POLL_S) reads
     only the in-play games, finds live bets on fresh prices, and takes those
     readings; measured 2026-11-27: SportsGameOdds changes hundreds of live
     prices every ~6 s and returns 10 live games in ~2 s.
     Live edges are only trusted when the sharp quotes behind the fair price
     are fresh (`live_max_sharp_age_s`): on live games many sharp quotes in
     the feed are minutes or hours old, and an "edge" against those is fake.
2. Pick'em entries (`sim_slips`): picks clearing the per-pick threshold are
   combined into entries (distinct games, each pick used once) whose entry EV
   = payout x prod(chance x pick multiplier) - 1 clears the entry threshold.
   Underdog's 2-pick 3.5x is confirmed from 108 of Michael's own entries; the
   other sizes/apps are editable assumptions. Graded like the app: a void
   pick drops the entry to the next size down; fewer than 2 left = refund.
3. Arbs (`sim_arbs`): every arb that clears the profit threshold, with how
   long it stayed on the board (seconds) and the graded result of both legs.

Grading: SportsGameOdds puts each side's final stat in `odds[oddID].score`
once an event is finalized (checked live 2026-11-27 on NBA/NFL/NHL/NCAAF).
A cancelled market or a finalized one with no score is a void.
"""

from __future__ import annotations

import calendar
import json
import logging
import math
import os
import re
import threading
import time

from . import db, devig, ev_screener as es
from .pickem_board import REAL_SOURCES

log = logging.getLogger("arb_bot.screener_sim")

ON = os.getenv("SIM_ON", "1") not in ("0", "false", "")
# 2026-12-01: bot/bet_test.py is the simulation now. The old recorders (main run, every exchange bet, FanDuel+DraftKings, the bots'
# bets, arbs) are off - SIM_OLD=1 turns them back on. Pick'em entries still record here; everything already open is still tracked and graded.
OLD_RECORDERS = os.getenv("SIM_OLD", "0") == "1"
LIVE_POLL_S = float(os.getenv("SIM_LIVE_POLL_S", "3"))
PREGAME_LEAD_S = 5 * 60              # a pregame bet must be placed >= 5 min before the start
UNKNOWN_PAYOUT_FACTOR = 0.7          # PrizePicks/Sleeper: payouts not in the feed
SETTLE_EVERY_S = 600
CLOSE_MAX_AGE_S = 900
SETTLE_GIVE_UP_S = 5 * 86400

US_LEGAL = {"draftkings", "fanduel", "betmgm", "caesars", "williamhill", "espnbet", "fanatics", "betrivers", "sugarhouse",
            "hardrockbet", "bet365", "ballybet", "betparx", "fliff", "thescorebet", "circa", "superbook",
            "sporttrade", "kalshi", "wynnbet", "pointsbet", "tipico", "betway",
            "unibet_us", "borgata", "golden_nugget", "betfred", "novig", "prophetexchange"}
OFFSHORE = {"bovada", "betonline", "mybookie", "betus", "lowvig", "bookmakereu", "betanysports", "everygame", "gtbets",
            "heritage", "betnow"}
# Pinnacle has refused US customers since 2007: a sharp reference only, never a place to bet.
# Michael is in California and under 21 (2026-11-27): Kalshi and Polymarket US
# (Robinhood/Coinbase/Webull route to Kalshi's book, so Kalshi's prices stand
# in for them) and FanDuel Predicts (priced by hand - not in any feed).
# Novig and ProphetX are 21+: still simulated (Michael: "u dont need to remove
# them"), just never counted as California.
# kalshi_bot / polymarket_bot = the +EV bot's own direct reads of the two exchanges (bot/ev_bridge.py)
# Fliff added 2026-11-28: Michael checked it works in California ("i just checked
# fliff is availble in calif"), although review sites say AB 831 geoblocked it.
# "polymarket" = SportsGameOdds' Polymarket, which is polymarket.com (international, blocked in the US):
# its event links go there and its prices sit 1.5-3 pts off Polymarket US's real asks (checked
# 2026-11-29). Polymarket US is "polymarket_bot" (read directly). So "polymarket" is never
# California and never simulated.
CALIFORNIA = {"kalshi", "fanduelpredicts", "dkpredictions", "kalshi_bot", "polymarket_bot", "fliff", "underdogpredict", "cdna"}
NOT_USABLE = {"novig", "prophetexchange", "polymarket"}
NO_BOOK_READER = {"novig", "prophetexchange", "sporttrade", "fanduelpredicts", "dkpredictions"}   # exchanges: depth not read      # label only (21+)


def region(book: str) -> str:
    if book in CALIFORNIA:
        return "california"
    if book in es.PICKEM_BOOKS:
        return "pickem"
    if book in OFFSHORE:
        return "offshore"
    if book in US_LEGAL:
        return "us"
    return "other"


# --- settings (thresholds), editable from the /sim page ------------------------------

DEFAULTS = {
    "ev_min_ev": 0.02,             # record a +EV bet from this edge...
    "ev_max_ev": 0.15,             # ...up to this (bigger is nearly always a broken price)
    "ev_min_score": 60,            # "likely placed" score needed
    "ev_stake": 10.0,
    "ev_books": "all",             # 'all' | 'california' | comma list
    "live_on": True,
    "live_max_sharp_age_s": 120,   # live: every sharp quote behind the fair price at most this old
    "pk_min_edge": 0.02,           # pick'em: per-pick edge (chance x multiplier / break-even - 1)
    "pk_min_entry_ev": 0.05,       # pick'em: entry EV needed to "place" an entry
    "pk_sizes": [2, 3],
    "pk_stake": 10.0,
    # Underdog (since late Nov 2026, Michael's account): each pick pays its own price, an entry multiplies them
    "pk_payouts": {"underdog": {"2": 1, "3": 1, "4": 1, "5": 1, "6": 1}, "underdog_std": {"2": 1, "3": 1, "4": 1, "5": 1, "6": 1},
                   "prizepicks": {"2": 3, "3": 5, "4": 10, "5": 20, "6": 37.5},
                   # Sleeper: an entry pays its picks' payouts multiplied (1.78 = the standard even pick)
                   "sleeper": {"2": 3.17, "3": 5.64, "4": 10.04, "5": 17.87, "6": 31.81},
                   # Pick6 base payouts (DraftKings: at least 6x for 3 picks; the rest third-party)
                   "pick6": {"2": 3, "3": 6, "4": 10, "5": 20, "6": 40}},
    "arb_min_profit": 0.005,
    "arb_max_profit": 0.10,
    "arb_stake": 100.0,
    "arb_books": "all",
    "live_arb_max_leg_age_s": 30,  # live arb: both prices changed at most this long ago (older = probably frozen)
    "liq_min_fill": 1.0,
    "liq_require": True,           # exchange bets/arb legs: skip unless the order book was actually read (2026-11-29)           # exchange bets: skip when less than this many $ can be bought at a +EV price
}
_settings_cache: dict = {"ts": 0.0, "v": None}


def _ensure_settings() -> None:
    with db.get_conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS sim_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")


def settings(fresh: bool = False) -> dict:
    if not fresh and _settings_cache["v"] is not None and time.time() - _settings_cache["ts"] < 5:
        return _settings_cache["v"]
    _ensure_settings()
    out = json.loads(json.dumps(DEFAULTS))
    with db.get_conn() as conn:
        for k, v in conn.execute("SELECT key, value FROM sim_settings"):
            if k in out:
                out[k] = json.loads(v)
    _settings_cache.update(ts=time.time(), v=out)
    return out


def save_settings(new: dict) -> dict:
    """Validate and store a partial settings update. Raises ValueError."""
    clean = {}
    for k, v in new.items():
        if k not in DEFAULTS:
            raise ValueError(f"unknown setting {k}")
        d = DEFAULTS[k]
        if isinstance(d, bool):
            v = bool(v)
        elif isinstance(d, (int, float)):
            v = float(v)
            if not math.isfinite(v) or v < 0:
                raise ValueError(f"{k} must be a number >= 0")
        elif k == "pk_sizes":
            v = sorted({int(x) for x in v if 2 <= int(x) <= 6})
            if not v:
                raise ValueError("pick at least one entry size (2-6)")
        elif k == "pk_payouts":
            v = {app: {str(int(n)): float(m) for n, m in tbl.items() if float(m) > 0} for app, tbl in v.items()}
        elif isinstance(d, str):
            v = str(v)
        clean[k] = v
    _ensure_settings()
    with db.get_conn() as conn:
        for k, v in clean.items():
            conn.execute("INSERT OR REPLACE INTO sim_settings (key, value) VALUES (?, ?)", (k, json.dumps(v)))
    return settings(fresh=True)


def book_allowed(book: str, which: str) -> bool:
    if which == "all":
        return book in US_LEGAL or book in OFFSHORE or book in es.PICKEM_BOOKS or book in CALIFORNIA
    if which == "california":
        return book in CALIFORNIA or book in es.PICKEM_BOOKS
    return book in {x.strip() for x in which.split(",")}


def pick_breakeven(app: str, st: dict | None = None) -> float:
    """Break-even per pick of a 2-pick entry at `app`."""
    st = st or settings()
    m = (st["pk_payouts"].get(app) or st["pk_payouts"]["prizepicks"]).get("2", 3.0)
    return (1 / m) ** 0.5


# seconds after the bet at which the same-line fair chance is recorded
PREGAME_MARKS = [60, 300, 900, 1800, 3600, 7200, 14400, 28800, 43200, 86400]
LIVE_MARKS = [5, 10, 20, 30, 60, 120, 300]
LIVE_TRACK_S = 330


# --- "likely placed" -------------------------------------------------------------

def placeable_score(ev: float, n_sharp: int, age_s: float | None, held_s: float, odds: float | None,
                    stale: bool, live: bool, max_ev: float = 0.15) -> float:
    """0-100: how likely a person could and would place this bet. Pure."""
    if stale:
        return 0.0
    s = {0: 0.0, 1: 0.45, 2: 0.8}.get(n_sharp, 1.0)
    if age_s is None:
        s *= 0.75
    elif age_s > (180 if live else 600):      # live book prices sit ~60-90 s between changes (measured 2026-11-27)
        s *= 0.4
    elif age_s > (60 if live else 180):
        s *= 0.75
    need = 5 if live else 50           # live: seen on two fast polls in a row; pregame: two screener polls
    s *= 1.0 if held_s >= need else 0.55
    if ev > max_ev:
        s *= 0.15
    elif ev > 0.08:
        s *= 0.65
    if odds is not None and not (-250 <= odds <= 300):
        s *= 0.5
    return round(100 * s, 1)


def pickem_side(row: dict, st: dict | None = None) -> dict | None:
    """The better side of one pick'em row: {side, p, mult, be, ev}."""
    p_over = row.get("p_over_best") if "p_over_best" in row else row.get("p_over")
    if p_over is None:
        return None
    real = row.get("source") in REAL_SOURCES
    # Underdog's own board: at 55%+ fair most picks pay a reduced multiplier
    # (x0.82 at 60%), so PrizePicks/Sleeper "standard" there is unlikely.
    if not real and not (0.45 <= p_over <= 0.55):
        return None
    be = pick_breakeven(row["book"], st)
    best = None
    for side, p, has, mult in (("over", p_over, row.get("has_over"), row.get("mult_over")),
                               ("under", 1 - p_over, row.get("has_under"), row.get("mult_under"))):
        if not has:
            continue
        m = mult if (real and mult) else 1.0
        ev = p * m / be - 1
        if best is None or ev > best["ev"]:
            best = {"side": side, "p": p, "mult": m, "be": be, "ev": ev}
    return best


def candidates(state: dict, now: float, st: dict | None = None, phase: str | None = None) -> list[dict]:
    """Every current +EV / pick'em bet with its placeable score, best first.
    `phase` limits to 'pregame' or 'live'. Pure apart from settings()."""
    st = st or settings()
    out = []
    for b in state.get("bets") or []:
        ph = "live" if b.get("live") else "pregame"
        if (phase and ph != phase) or not book_allowed(b["book"], st["ev_books"]) or b.get("ev", 0) < st["ev_min_ev"]:
            continue
        upd = b.get("updated_ts")
        held = now - (b.get("first_seen_ts") or now)
        n_sh = b.get("n_sharp", 0)
        if ph == "live" and n_sh == 1 and "pinnacle" in (b.get("sharp_books") or {}):
            n_sh = 2      # in play usually only Pinnacle is fresh (measured 2026-11-27); one fresh Pinnacle price is the standard live reference
        score = placeable_score(b["ev"], n_sh, now - upd if upd else None, held, b.get("odds"),
                                b.get("stale"), ph == "live", st["ev_max_ev"])
        if ph == "live" and (b.get("sharp_age_s") is None or b["sharp_age_s"] > st["live_max_sharp_age_s"]):
            score = 0.0             # fair price built on old sharp quotes: not a real live edge
        out.append({"kind": "ev", "phase": ph, "score": score,
                    "side_key": f"{b['event_id']}|{b['odd_id']}|{b['book']}", "key": b["key"],
                    "bet_key": b["bet_key"], "event_id": b["event_id"], "league": b["league"], "event": b["event"],
                    "start_ts": b.get("start_ts"), "market": b["market"], "selection": b["selection"],
                    "odd_id": b["odd_id"], "bet_type": b["bet_type"], "line": b.get("line"), "book": b["book"],
                    "book_name": b["book_name"], "region": region(b["book"]), "odds": b["odds"],
                    "eff_decimal": b["eff_decimal"], "mult": None, "fair_p": b["fair_p"], "ev": b["ev"],
                    "n_sharp": b.get("n_sharp", 0), "kelly": b.get("kelly"), "age_s": now - upd if upd else None,
                    "held_s": held, "sharp_age_s": b.get("sharp_age_s"), "opp": b.get("opp"), "liq": b.get("liq")})
    for r in state.get("pickem") or []:
        ph = "live" if r.get("live") else "pregame"
        if (phase and ph != phase) or not book_allowed(r["book"], st["ev_books"]) or \
                (r["n_best"] < 2 if "n_best" in r else (r.get("estimated") or not r.get("n_sharp"))):
            continue
        ps = pickem_side(r, st)
        if not ps or ps["ev"] < st["pk_min_edge"]:
            continue
        upd = r.get("updated_ts")
        held = now - (r.get("first_seen_ts") or now)
        # 2026-11-30: 2+ books at the app's own number (sharp or not) are the reference for props
        score = placeable_score(ps["ev"], r.get("n_best", r.get("n_sharp", 0)), now - upd if upd else None, held, None,
                                r.get("stale"), ph == "live", st["ev_max_ev"])
        if r.get("source") not in REAL_SOURCES:
            score = round(score * UNKNOWN_PAYOUT_FACTOR, 1)
        odd_id = r["odd_id"] if ps["side"] == "over" else r["odd_id"][:-4] + "under"
        sel = f"{r.get('player') or r['event']} {ps['side'].capitalize()} {r['line']:g} {r.get('stat', '')}".strip()
        if r.get("period"):
            sel += f" ({r['period']})"
        out.append({"kind": "pickem", "phase": ph, "score": score,
                    "side_key": f"{r['event_id']}|{odd_id}|{r['book']}", "key": r["key"],
                    "bet_key": f"{r['event_id']}|{odd_id}|{r['line']}", "event_id": r["event_id"],
                    "league": r["league"], "event": r["event"], "start_ts": r.get("start_ts"), "market": r["market"],
                    "selection": sel, "odd_id": odd_id, "bet_type": "ou", "line": r["line"], "book": r["book"],
                    "book_name": r["book_name"], "region": "pickem", "odds": None,
                    "eff_decimal": ps["mult"] / ps["be"], "mult": ps["mult"], "fair_p": ps["p"], "ev": ps["ev"],
                    "n_sharp": r.get("n_sharp", 0), "kelly": None, "age_s": now - upd if upd else None,
                    "held_s": held, "real_payout": r.get("source") in REAL_SOURCES, "sharp_age_s": None,
                    "opp": {"selection": sel.replace(" Over ", " Under ") if ps["side"] == "over" else sel.replace(" Under ", " Over "),
                            "fair_p": 1 - ps["p"]}})
    out.sort(key=lambda c: (-c["score"], -c["ev"]))
    return out


def select(cands: list[dict], now: float, already: set, st: dict | None = None) -> list[dict]:
    """The candidates to record now. Pure apart from settings()."""
    st = st or settings()
    picked, seen = [], set(already)
    for c in cands:
        hi = st["ev_max_ev"]
        lo = st["pk_min_edge"] if c["kind"] == "pickem" else st["ev_min_ev"]
        if c["score"] < st["ev_min_score"] or not lo <= c["ev"] <= hi or c["side_key"] in seen:
            continue
        if c["phase"] == "pregame" and c.get("start_ts") and c["start_ts"] - now < PREGAME_LEAD_S:
            continue
        seen.add(c["side_key"])
        picked.append(c)
    return picked


# --- storage ------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sim_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    placed_ts REAL NOT NULL,
    kind TEXT NOT NULL,                -- 'ev' | 'pickem' (single pick)
    phase TEXT NOT NULL,               -- 'pregame' | 'live'
    side_key TEXT NOT NULL UNIQUE,     -- event|oddID|book: each side recorded once per book
    bet_key TEXT NOT NULL,             -- event|oddID|line
    event_id TEXT, league TEXT, event TEXT, start_ts REAL,
    market TEXT, selection TEXT, odd_id TEXT, bet_type TEXT, line REAL,
    book TEXT, region TEXT,
    odds REAL,                         -- American odds (NULL for pick'em)
    eff_decimal REAL,                  -- after exchange fees; pick'em = payout multiplier / break-even
    mult REAL,                         -- pick'em payout multiplier
    fair_p REAL, ev REAL, n_sharp INTEGER, score REAL, stake REAL,
    close_fair_p REAL, close_ts REAL,  -- pregame: last same-line sharp chance before the start
    close_odds REAL,                   -- the book's own price at the close, same line (NULL if moved/pulled)
    result TEXT,                       -- win | loss | push | void | unresolvable | NULL (open)
    pnl REAL, settled_ts REAL, final_score TEXT,
    sharp_age_s REAL, opp_json TEXT
);
CREATE TABLE IF NOT EXISTS sim_marks (
    bet_id INTEGER NOT NULL,
    offset_s INTEGER NOT NULL,         -- seconds after the bet (target slot)
    ts REAL NOT NULL,
    fair_p REAL,                       -- sharp no-vig chance, same side, same line
    book_odds REAL,                    -- the book's price now (same line), NULL if gone
    book_line REAL,                    -- the book's line now (may have moved)
    PRIMARY KEY (bet_id, offset_s)
);
CREATE TABLE IF NOT EXISTS sim_slips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    placed_ts REAL NOT NULL,
    slip_key TEXT NOT NULL UNIQUE,
    app TEXT NOT NULL, n INTEGER NOT NULL,
    payout REAL NOT NULL,              -- the app's payout for n picks (before pick multipliers)
    mult REAL NOT NULL,                -- product of the picks' own multipliers
    prob REAL NOT NULL, ev REAL NOT NULL, stake REAL NOT NULL,
    first_start_ts REAL,
    legs_json TEXT NOT NULL,           -- [{event_id, odd_id, line, side, p, mult, selection, league, event, start_ts, close_p, result}]
    close_ev REAL,
    result TEXT, pnl REAL, settled_ts REAL
);
CREATE TABLE IF NOT EXISTS sim_arbs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    placed_ts REAL NOT NULL,
    first_seen_ts REAL,
    arb_key TEXT NOT NULL UNIQUE,
    phase TEXT NOT NULL,
    event_id TEXT, league TEXT, event TEXT, start_ts REAL, market TEXT, bet_type TEXT, line REAL,
    profit REAL NOT NULL, stake REAL NOT NULL,
    legs_json TEXT NOT NULL,           -- [{book, odds, eff_decimal, share, selection, odd_id, line}]
    last_seen_ts REAL, last_profit REAL, gone_ts REAL,
    result TEXT, pnl REAL, settled_ts REAL
);
CREATE TABLE IF NOT EXISTS sim_runs (  -- one tab per run; the one with ended_ts NULL is recording (2026-11-30)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    started_ts REAL NOT NULL,
    ended_ts REAL,
    settings_json TEXT                 -- the thresholds when the run ended
);
"""


def ensure() -> None:
    with db.get_conn() as conn:
        conn.executescript(_SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sim_bets)")}
        # liq_*: exchange order-book depth when recorded (2026-11-28); source: 'bot' = the +EV bot's own paper bet
        for c, t in (("sharp_age_s", "REAL"), ("opp_json", "TEXT"), ("liq_status", "TEXT"), ("req_stake", "REAL"),
                     ("liq_usd", "REAL"), ("source", "TEXT"), ("fill_ref", "TEXT"), ("close_opp_odds", "REAL")):
            if c not in cols:
                conn.execute(f"ALTER TABLE sim_bets ADD COLUMN {c} {t}")
        # book_opp_odds: the same book's price on the OTHER side at that reading, so its
        # own move can be shown with its margin removed (2026-11-28)
        mcols = {r[1] for r in conn.execute("PRAGMA table_info(sim_marks)")}
        if "book_opp_odds" not in mcols:
            conn.execute("ALTER TABLE sim_marks ADD COLUMN book_opp_odds REAL")
        acols = {r[1] for r in conn.execute("PRAGMA table_info(sim_arbs)")}
        for c, t in (("liq_status", "TEXT"), ("req_stake", "REAL")):
            if c not in acols:
                conn.execute(f"ALTER TABLE sim_arbs ADD COLUMN {c} {t}")
        for tbl in _RUN_KEYS:     # everything recorded before runs existed belongs to run 1
            if "run_id" not in {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})")}:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN run_id INTEGER NOT NULL DEFAULT 1")
        conn.execute("INSERT OR IGNORE INTO sim_runs (id, name, started_ts) VALUES (1, 'Run 1', 0)")
        # side = 1: an experiment recorded alongside the main run, in its own tab
        if "side" not in {r[1] for r in conn.execute("PRAGMA table_info(sim_runs)")}:
            conn.execute("ALTER TABLE sim_runs ADD COLUMN side INTEGER NOT NULL DEFAULT 0")
    _ensure_settings()


# --- runs (tabs): start a fresh simulation, keep the old one ------------------------

_RUN_KEYS = {"sim_bets": "side_key", "sim_slips": "slip_key", "sim_arbs": "arb_key"}
_RUN_OF = "COALESCE((SELECT id FROM sim_runs WHERE started_ts <= ? AND side = 0 ORDER BY id DESC LIMIT 1), 1)"
_KEY_PREFIX = re.compile(r"^(?:run\d+~)?(?:(?:all|fd)~)?")


def current_run() -> int:
    return db._acct_select("SELECT MAX(id) AS id FROM sim_runs WHERE side = 0")[0]["id"]


def bare_key(key: str) -> str:
    """A finished run's keys carry 'run<id>~' so the new run can record the same bet again."""
    return _KEY_PREFIX.sub("", key)


def new_run(name: str = "", now: float | None = None) -> dict:
    """Finish the current run (kept whole in its own tab; its open bets are still
    tracked and graded) and start an empty one. Nothing is deleted. One transaction."""
    now = time.time() if now is None else now
    ensure()
    st = settings(fresh=True)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT MAX(id) FROM sim_runs WHERE side = 0").fetchone()[0]
        if not any(conn.execute(f"SELECT 1 FROM {t} WHERE run_id = ? LIMIT 1", (old,)).fetchone() for t in _RUN_KEYS):
            raise ValueError("the current run is still empty")
        for t, k in _RUN_KEYS.items():
            conn.execute(f"UPDATE {t} SET {k} = ? || {k} WHERE run_id = ?", (f"run{old}~", old))
        conn.execute("UPDATE sim_runs SET ended_ts = ?, settings_json = ? WHERE id = ?", (now, json.dumps(st), old))
        rid = conn.execute("INSERT INTO sim_runs (name, started_ts) VALUES (?, ?)",
                           (name.strip()[:60] or f"Run {old + 1}", now)).lastrowid
    SIM.recent_arb_markets = {}
    return {"id": rid, "ended": old}


def rename_run(run_id: int, name: str) -> None:
    name = name.strip()[:60]
    if not name:
        raise ValueError("a run needs a name")
    with db.get_conn() as conn:
        if not conn.execute("UPDATE sim_runs SET name = ? WHERE id = ?", (name, run_id)).rowcount:
            raise ValueError("no such run")


def list_runs() -> list[dict]:
    """Every run, newest first, with how much it holds."""
    runs = db._acct_select("SELECT id, name, started_ts, ended_ts, side FROM sim_runs ORDER BY id DESC")
    for t, f in (("sim_bets", "bets"), ("sim_slips", "entries"), ("sim_arbs", "arbs")):
        c = {r["run_id"]: r for r in db._acct_select(
            f"SELECT run_id, COUNT(*) AS n, MIN(placed_ts) AS first, SUM(result IS NULL) AS open FROM {t} GROUP BY run_id")}
        for r in runs:
            x = c.get(r["id"]) or {"n": 0, "first": None, "open": 0}
            r[f], r["open_" + f] = x["n"], x["open"]
            if x["first"] and r["id"] == 1 and not r["started_ts"]:
                r["started_ts"] = x["first"]
    return runs


def _existing_side_keys() -> set:
    with db.get_conn() as conn:
        return {r[0] for r in conn.execute("SELECT side_key FROM sim_bets WHERE run_id = (SELECT MAX(id) FROM sim_runs WHERE side = 0)")}


def size_for_liquidity(c: dict, stake: float, min_fill: float = 1.0, require: bool = False) -> dict | None:
    """How much of `stake` an exchange bet could really get, from the order
    book read when it was on the board (c["liq"], bot/exchange_depth.py).
    Returns the fields to record, or None = can't be placed (no asks, price
    already gone, or less than `min_fill` $ at a +EV price). Books with no
    order book (sportsbooks, pick'em) pass through unchanged. require=True: an exchange
    price whose order book couldn't be read is skipped instead of recorded as "unknown". Pure."""
    L = c.get("liq")
    if require and ((L is None and c.get("book") in NO_BOOK_READER - es.MANUAL_BOOKS) or (L is not None and not L.get("ok"))):
        return None
    if L is None and c.get("book") in NO_BOOK_READER:   # exchanges whose order book isn't read
        return {"stake": stake, "odds": c.get("odds"), "eff_decimal": c["eff_decimal"], "ev": c["ev"],
                "liq_status": "unknown", "req_stake": stake, "liq_usd": None}
    if L is None:
        return {"stake": stake, "odds": c.get("odds"), "eff_decimal": c["eff_decimal"], "ev": c["ev"],
                "liq_status": None, "req_stake": stake, "liq_usd": None}
    if not L.get("ok"):           # an exchange price with no market to look up: recorded, marked unknown
        return {"stake": stake, "odds": c.get("odds"), "eff_decimal": c["eff_decimal"], "ev": c["ev"],
                "liq_status": "unknown", "req_stake": stake, "liq_usd": None}
    if L.get("empty") or L.get("moved") or (L.get("ev_usd") or 0) < min_fill:
        return None
    f = es_fill = None
    from . import exchange_depth
    es_fill = exchange_depth.fill(L.get("levels") or [], min(stake, L["ev_usd"]), L.get("ev_worst"))
    if not es_fill or es_fill["usd"] < min_fill:
        return None
    avg = es_fill["avg"]
    odds = es.price_to_american(avg)
    edec = es.eff_decimal(c["book"], es.american_to_decimal(odds), raw=True)   # an order-book fill price
    f = {"stake": round(es_fill["usd"], 2), "odds": odds, "eff_decimal": edec, "ev": c["fair_p"] * edec - 1,
         "liq_status": "full" if es_fill["usd"] >= stake - 0.01 else "partial", "req_stake": stake,
         "liq_usd": L.get("ev_usd")}
    return f


def record(picked: list[dict], now: float, st: dict | None = None, run_id: int | None = None) -> int:
    """run_id: an experiment's own run; None = the run that was recording at `now`."""
    st = st or settings()
    run_sql, run_arg = ("?", run_id) if run_id else (_RUN_OF, now)
    n = 0
    with db.get_conn() as conn:
        for c in picked:
            stake = c.get("stake_override") or (st["pk_stake"] if c["kind"] == "pickem" else st["ev_stake"])
            z = size_for_liquidity(c, stake, st.get("liq_min_fill", 1.0), st.get("liq_require", True)) if c["kind"] == "ev" else \
                {"stake": stake, "odds": c.get("odds"), "eff_decimal": c["eff_decimal"], "ev": c["ev"],
                 "liq_status": None, "req_stake": stake, "liq_usd": None}
            if z is None:
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO sim_bets (placed_ts, kind, phase, side_key, bet_key, event_id, league, event,"
                " start_ts, market, selection, odd_id, bet_type, line, book, region, odds, eff_decimal, mult, fair_p,"
                " ev, n_sharp, score, stake, sharp_age_s, opp_json, liq_status, req_stake, liq_usd, source, fill_ref, run_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?," + run_sql + ")",
                (now, c["kind"], c["phase"], c["side_key"], c["bet_key"], c["event_id"], c["league"], c["event"],
                 c.get("start_ts"), c["market"], c["selection"], c["odd_id"], c["bet_type"], c.get("line"), c["book"],
                 c["region"], z["odds"], z["eff_decimal"], c.get("mult"), c["fair_p"], z["ev"], c["n_sharp"],
                 c["score"], z["stake"], c.get("sharp_age_s"), json.dumps(c.get("opp")) if c.get("opp") else None,
                 z["liq_status"], z["req_stake"], z["liq_usd"], c.get("source"), c.get("fill_ref"), run_arg))
            n += cur.rowcount
    return n


# --- experiment: bet every exchange price on the board -------------------------------
# 2026-11-30, Michael: "there still so many polymarket and kalshi bets available. i feel like
# all of them can be bet". The main simulation skips most of them (one sharp book, under 2%,
# failed the sharp check). This records every one the board shows as +EV on an exchange Michael
# can use, at the order book's real fill, so the groups (source = 'check ok' / 'check failed',
# number of sharp books, EV) can be compared on real results.

ALL_EXCHANGES = ("kalshi_bot", "polymarket_bot", "cdna")
ALL_MAX_EV = 0.20           # the board's own default ceiling
ALL_NAME = "Every exchange bet"
ALL_MAX_SHARP_AGE_S = float(os.getenv("SIM_ALL_MAX_SHARP_AGE_S", "15"))   # live (2026-11-30: "30 seconds is way too slow")


FD_NAME = "FanDuel + DraftKings"     # 2026-11-30, Michael: "test fanduel and draftkings too"


def all_run(name: str = ALL_NAME) -> int:
    ensure()
    with db.get_conn() as conn:
        r = conn.execute("SELECT MAX(id) FROM sim_runs WHERE side = 1 AND ended_ts IS NULL AND name = ?", (name,)).fetchone()[0]
        return r or conn.execute("INSERT INTO sim_runs (name, started_ts, side) VALUES (?, ?, 1)",
                                 (name, time.time())).lastrowid


def fd_dk_bets(events: list[dict], now: float, phase: str) -> list[dict]:
    """Exchange bets priced off FanDuel + DraftKings alone (both at the line, within 4 pts of each
    other, in play both under 60 s old), up to ALL_MAX_EV. Pure."""
    out = []
    for ev in events:
        if es._event_info(ev)["live"] != (phase == "live"):
            continue
        for b in es.scan_event(ev, sharp_books=FD_DK, now=now)[0]:
            if b["book"] not in ALL_EXCHANGES or b.get("n_sharp") != 2:
                continue
            v = list((b.get("sharp_books") or {}).values())
            if max(v) - min(v) > 0.04 or (phase == "live" and (b.get("sharp_age_s") is None or b["sharp_age_s"] > 60)):
                continue
            out.append({**b, "bet_key": b["bet_key"]})
    return out


FD_DK = ("fanduel", "draftkings")


def record_fd_dk(events: list[dict], now: float, phase: str, st: dict | None = None, cache_s: float | None = None) -> int:
    bets = fd_dk_bets(events, now, phase)
    if not bets:
        return 0
    from . import exchange_depth
    exchange_depth.attach(bets, es.depth_quotes(events, now), lambda bk: es.FEE_COEF.get(bk, 0.0), now,
                          **({"cache_s": cache_s} if cache_s else {}))
    return record_all(bets, now, phase, st, FD_NAME, "fd~")


def restart_side_run(name: str, now: float | None = None) -> int:
    """Finish an experiment's tab (kept whole, still graded) and start an empty one with the same name."""
    now = time.time() if now is None else now
    old = all_run(name)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE sim_bets SET side_key = ? || side_key WHERE run_id = ?", (f"run{old}~", old))
        conn.execute("UPDATE sim_runs SET ended_ts = ?, name = ? WHERE id = ?", (now, f"{name} (old)", old))
    return all_run(name)


def all_candidates(bets: list[dict], now: float, phase: str) -> list[dict]:
    """Every exchange bet on the board above zero after fees (up to ALL_MAX_EV). Pure."""
    out = []
    for b in bets:
        if b.get("book") not in ALL_EXCHANGES or ("live" if b.get("live") else "pregame") != phase:
            continue
        if not 0 < b.get("ev", 0) <= ALL_MAX_EV or not (b.get("liq") or {}).get("ok"):
            continue
        if phase == "live" and (b.get("sharp_age_s") is None or b["sharp_age_s"] > ALL_MAX_SHARP_AGE_S):
            continue
        if phase == "pregame" and b.get("start_ts") and b["start_ts"] - now < PREGAME_LEAD_S:
            continue
        ok = (b.get("check") or {}).get("ok", True)
        out.append({"kind": "ev", "phase": phase, "score": 100.0 if ok else 0.0,
                    "side_key": f"all~{b['event_id']}|{b['odd_id']}|{b['book']}", "bet_key": b["bet_key"],
                    "event_id": b["event_id"], "league": b["league"], "event": b["event"], "start_ts": b.get("start_ts"),
                    "market": b["market"], "selection": b["selection"], "odd_id": b["odd_id"], "bet_type": b["bet_type"],
                    "line": b.get("line"), "book": b["book"], "region": region(b["book"]), "odds": b["odds"],
                    "eff_decimal": b["eff_decimal"], "fair_p": b["fair_p"], "ev": b["ev"], "n_sharp": b.get("n_sharp", 0),
                    "sharp_age_s": b.get("sharp_age_s"), "opp": b.get("opp"), "liq": b.get("liq"),
                    "source": "check ok" if ok else "check failed"})
    return out


def record_all(bets: list[dict], now: float, phase: str, st: dict | None = None, name: str = ALL_NAME,
               prefix: str = "all~") -> int:
    c = all_candidates(bets, now, phase)
    if not c:
        return 0
    for x in c:
        x["side_key"] = prefix + x["side_key"][len("all~"):]
        if name == FD_NAME:
            x["source"] = "fd+dk"
    run = all_run(name)
    with db.get_conn() as conn:
        have = {r[0] for r in conn.execute("SELECT side_key FROM sim_bets WHERE run_id = ?", (run,))}
    return record([x for x in c if x["side_key"] not in have], now, st, run)


def record_manual(line: dict, side: str, price: float, book: str = "fanduelpredicts",
                  now: float | None = None, st: dict | None = None) -> dict:
    """Record a paper bet at a price typed in by hand (a book that isn't in
    any feed, e.g. FanDuel Predicts). `line` = an ev_screener.fair_lines row,
    `side` = 'a' | 'b', `price` = the contract price (0-1) before the fee.
    The fair chance is the one on the screener now; marks, the close and the
    result are then tracked like any other paper bet. Raises ValueError."""
    st = st or settings()
    now = time.time() if now is None else now
    if side not in ("a", "b"):
        raise ValueError("side must be a or b")
    me, other = line[side], line["b" if side == "a" else "a"]
    odds = es.price_to_american(price)
    edec = es.eff_decimal(book, es.american_to_decimal(odds))
    ev = me["fair_p"] * edec - 1
    phase = "live" if line.get("live") else "pregame"
    side_key = f"{line['event_id']}|{me['odd_id']}|{book}|{me['line']}|{round(price, 4)}"
    c = {"kind": "ev", "phase": phase, "score": 100.0, "side_key": side_key, "bet_key": me["bet_key"],
         "event_id": line["event_id"], "league": line["league"], "event": line["event"],
         "start_ts": line.get("start_ts"), "market": line["market"], "selection": me["selection"],
         "odd_id": me["odd_id"], "bet_type": line["bet_type"], "line": me["line"], "book": book,
         "region": region(book), "odds": odds, "eff_decimal": edec, "fair_p": me["fair_p"], "ev": ev,
         "n_sharp": line.get("n_sharp", 0), "sharp_age_s": None,
         "opp": {"selection": other["selection"], "line": other["line"], "fair_p": other["fair_p"], "prices": {}}}
    ensure()
    n = record([c], now, st)
    return {"recorded": bool(n), "ev": ev, "odds": odds, "eff_decimal": edec, "phase": phase,
            "message": None if n else "already recorded at this price"}


def import_bot_bets(fair_rows: list[dict], now: float, st: dict | None = None) -> int:
    """Record the +EV bot's own placed bets (bot/ev_bridge.py `ev_bot_placed`,
    paper or real) as simulation bets, source='bot', at the bot's price and
    stake, matched to the screener's fair line for the same event / oddID /
    line. A bet whose line isn't on the screener yet is retried next scan
    (for up to a day). Returns how many were added."""
    from . import ev_bridge, exchange_depth
    st = st or settings()
    with db.get_conn() as conn:
        done = {r[0] for r in conn.execute("SELECT fill_ref FROM sim_bets WHERE source = 'bot'")}
    idx = {}
    for r in fair_rows:
        for k in ("a", "b"):
            idx[(r["event_id"], r[k]["odd_id"], exchange_depth.line_key(r[k]["line"]))] = (r, k)
    n = 0
    for p in ev_bridge.placed_since(0):
        if str(p["fill_id"]) in done or now - p["ts"] > 86400:
            continue
        hit = idx.get((p["event_id"], p["odd_id"], exchange_depth.line_key(p["line"])))
        if not hit:
            continue
        line, k = hit
        me, other = line[k], line["b" if k == "a" else "a"]
        odds = es.price_to_american(p["ask"])
        edec = es.eff_decimal(p["book"], es.american_to_decimal(odds))
        c = {"kind": "ev", "phase": "live" if p.get("source") == "live" or line.get("live") else "pregame",
             "score": 100.0, "side_key": f"bot|{p['fill_id']}", "bet_key": me["bet_key"], "event_id": line["event_id"],
             "league": line["league"], "event": line["event"], "start_ts": line.get("start_ts"), "market": line["market"],
             "selection": me["selection"], "odd_id": me["odd_id"], "bet_type": line["bet_type"], "line": me["line"],
             "book": p["book"], "region": region(p["book"]), "odds": odds, "eff_decimal": edec, "fair_p": me["fair_p"],
             "ev": me["fair_p"] * edec - 1, "n_sharp": line.get("n_sharp", 0), "sharp_age_s": None,
             "stake_override": p.get("size_dollars") or st["ev_stake"], "source": "bot", "fill_ref": str(p["fill_id"]),
             "opp": {"selection": other["selection"], "line": other["line"], "fair_p": other["fair_p"], "prices": {}}}
        n += record([c], p["ts"], st)
    return n


# --- pick'em entries ------------------------------------------------------------------

def build_slips(cands: list[dict], used: set, st: dict, now: float) -> list[dict]:
    """Pick'em entries to place now from the current pick candidates. Each
    pick at most once (`used` = side keys already in an entry), one pick per
    game, best picks first. Pure apart from settings()."""
    out = []
    by_app: dict = {}
    for c in cands:
        if (c["kind"] != "pickem" or c["phase"] != "pregame" or c["ev"] < st["pk_min_edge"] or c["ev"] > st["ev_max_ev"]
                or c["score"] < st["ev_min_score"] or c["side_key"] in used
                or (c.get("start_ts") and c["start_ts"] - now < PREGAME_LEAD_S)):
            continue
        by_app.setdefault(c["book"], []).append(c)
    for app, picks in by_app.items():
        table = st["pk_payouts"].get(app) or st["pk_payouts"]["prizepicks"]
        picks.sort(key=lambda c: -c["fair_p"] * (c["mult"] or 1))       # most likely to hit (incl. multiplier) first
        taken = set()
        for n in sorted(st["pk_sizes"], reverse=True):                    # biggest entries first, from the best picks
            payout = float(table.get(str(n)) or 0)
            if payout <= 0:
                continue
            while True:
                legs, games = [], set()
                for c in picks:
                    if c["side_key"] in taken or c["event_id"] in games:
                        continue
                    legs.append(c)
                    games.add(c["event_id"])
                    if len(legs) == n:
                        break
                if len(legs) < n:
                    break
                prob = math.prod(c["fair_p"] for c in legs)
                mult = math.prod(c["mult"] or 1 for c in legs)
                ev = payout * mult * prob - 1
                if ev < st["pk_min_entry_ev"]:
                    break
                taken.update(c["side_key"] for c in legs)
                out.append({"app": app, "n": n, "payout": payout, "mult": mult, "prob": prob, "ev": ev,
                            "slip_key": app + "|" + "|".join(sorted(c["side_key"] for c in legs)),
                            "first_start_ts": min((c["start_ts"] or 0) for c in legs) or None,
                            "legs": [{"side_key": c["side_key"], "event_id": c["event_id"], "odd_id": c["odd_id"],
                                      "line": c["line"], "bet_type": "ou", "p": c["fair_p"], "mult": c["mult"] or 1,
                                      "selection": c["selection"], "league": c["league"], "event": c["event"],
                                      "start_ts": c["start_ts"], "close_p": None, "result": None} for c in legs]})
    return out


def _used_pick_keys() -> set:
    used = set()
    for r in db._acct_select("SELECT legs_json FROM sim_slips WHERE run_id = (SELECT MAX(id) FROM sim_runs WHERE side = 0)"):
        used.update(lg["side_key"] for lg in json.loads(r["legs_json"]))
    return used


def record_slips(slips: list[dict], now: float, st: dict) -> int:
    n = 0
    with db.get_conn() as conn:
        for s in slips:
            cur = conn.execute(
                "INSERT OR IGNORE INTO sim_slips (placed_ts, slip_key, app, n, payout, mult, prob, ev, stake,"
                " first_start_ts, legs_json, run_id) VALUES (?,?,?,?,?,?,?,?,?,?,?," + _RUN_OF + ")",
                (now, s["slip_key"], s["app"], s["n"], s["payout"], s["mult"], s["prob"], s["ev"], st["pk_stake"],
                 s["first_start_ts"], json.dumps(s["legs"]), now))
            n += cur.rowcount
    return n


def slip_result(slip: dict, leg_results: list[str | None], table: dict) -> tuple[str | None, float | None]:
    """(result, pnl) of an entry from its legs' results (None = not graded
    yet). A lost pick loses the entry; void/push picks drop out and the entry
    pays the next size down; fewer than 2 left = refund. Pure."""
    if "loss" in leg_results:
        return "loss", -slip["stake"]
    if None in leg_results:
        return None, None
    live = [i for i, r in enumerate(leg_results) if r == "win"]
    if len(live) < 2:
        return "refund", 0.0
    legs = json.loads(slip["legs_json"]) if isinstance(slip.get("legs_json"), str) else slip["legs"]
    payout = slip["payout"] if len(live) == slip["n"] else float(table.get(str(len(live))) or 0)
    if payout <= 1:
        return "refund", 0.0
    mult = math.prod(legs[i]["mult"] for i in live)
    return "win", slip["stake"] * (payout * mult - 1)


# --- arbs --------------------------------------------------------------------------

def arb_candidates(arbs: list[dict], now: float, st: dict, phase: str | None = None) -> list[dict]:
    out = []
    for a in arbs:
        ph = "live" if a.get("live") else "pregame"
        if phase and ph != phase:
            continue
        if not (st["arb_min_profit"] <= a["profit"] <= st["arb_max_profit"]) or a.get("stale"):
            continue
        if not all(book_allowed(b, st["arb_books"]) for b in a["books"]) or a["books"][0] == a["books"][1]:
            continue
        if ph == "live" and any(not lg.get("updated_ts") or now - lg["updated_ts"] > st["live_arb_max_leg_age_s"] for lg in a["legs"]):
            continue
        held = now - (a.get("first_seen_ts") or now)
        if held < (5 if ph == "live" else 50):         # must survive one more poll: not a one-tick flicker
            continue
        if ph == "pregame" and a.get("start_ts") and a["start_ts"] - now < PREGAME_LEAD_S:
            continue
        canon = a["event_id"] + "|" + "|".join(sorted(f"{lg['odd_id']}@{lg['line']}@{lg['book']}" for lg in a["legs"]))
        out.append({**a, "phase": ph, "canon_key": canon})
    return out


ARB_MARKET_GAP_S = 120


def throttle_arbs(cands: list[dict], recent: dict, now: float, gap: float = ARB_MARKET_GAP_S) -> list[dict]:
    """One arb per game market (both sides, any line or book pair) every
    `gap` seconds - one person works one arb per market at a time, and the
    same market re-pricing a few cents shouldn't count as ten arbs. `recent`
    ({market key: last recorded ts}) is updated in place."""
    out = []
    for a in sorted(cands, key=lambda a: -a["profit"]):
        mk = a["event_id"] + "|" + "|".join(sorted(lg["odd_id"].rsplit("-", 1)[0] for lg in a["legs"]))
        if now - recent.get(mk, -1e18) < gap:
            continue
        recent[mk] = now
        out.append(a)
    return out


def arb_stake_for_liquidity(a: dict, stake: float, min_fill: float = 1.0, require: bool = False) -> tuple | None:
    """(stake, status) an arb could really get: each exchange leg is capped by
    what its book sells at the leg's price or better (leg["liq"]["at_usd"]),
    divided by that leg's share of the total. None = a leg's price is gone or
    too thin. Legs at books with no order book pass through. Pure."""
    cap, status = stake, None
    for lg in a.get("legs") or []:
        L = lg.get("liq")
        if L is None:
            continue
        if not L.get("ok"):
            if require:
                return None
            status = status or "unknown"
            continue
        if L.get("empty") or L.get("moved"):
            return None
        cap = min(cap, (L.get("at_usd") or 0) / max(lg.get("share") or 1, 1e-9))
    if cap < min_fill:
        return None
    if status is None and any(lg.get("liq") is not None for lg in a.get("legs") or []):
        status = "full" if cap >= stake - 0.01 else "partial"
    return round(cap, 2), status


def record_arbs(cands: list[dict], now: float, st: dict) -> int:
    n = 0
    with db.get_conn() as conn:
        for a in cands:
            z = arb_stake_for_liquidity(a, st["arb_stake"], st.get("liq_min_fill", 1.0), st.get("liq_require", True))
            if z is None:
                continue
            legs = [{"book": lg["book"], "book_name": lg["book_name"], "odds": lg["odds"], "eff_decimal": lg["eff_decimal"],
                     "share": lg["share"], "selection": lg["selection"], "odd_id": lg["odd_id"], "line": lg["line"],
                     "liq_usd": (lg.get("liq") or {}).get("at_usd")}
                    for lg in a["legs"]]
            cur = conn.execute(
                "INSERT OR IGNORE INTO sim_arbs (placed_ts, first_seen_ts, arb_key, phase, event_id, league, event,"
                " start_ts, market, bet_type, line, profit, stake, legs_json, last_seen_ts, last_profit, liq_status, req_stake, run_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?," + _RUN_OF + ")",
                (now, a.get("first_seen_ts"), a.get("canon_key") or a["key"], a["phase"], a["event_id"], a["league"], a["event"],
                 a.get("start_ts"), a["market"], a["bet_type"], a.get("line"), a["profit"], z[0],
                 json.dumps(legs), now, a["profit"], z[1], st["arb_stake"], now))
            n += cur.rowcount
    return n


def track_arbs(arbs: list[dict], scanned_events: set, now: float) -> None:
    """How long each recorded, still-open arb stays on the board."""
    cur = {}
    for a in arbs:
        cur[a["key"]] = a
        cur[a["event_id"] + "|" + "|".join(sorted(f"{lg['odd_id']}@{lg['line']}@{lg['book']}" for lg in a["legs"]))] = a
    with db.get_conn() as conn:
        for aid, key, ev_id in conn.execute(
                "SELECT id, arb_key, event_id FROM sim_arbs WHERE result IS NULL AND gone_ts IS NULL").fetchall():
            key = bare_key(key)
            if key in cur:
                conn.execute("UPDATE sim_arbs SET last_seen_ts = ?, last_profit = ? WHERE id = ?", (now, cur[key]["profit"], aid))
            elif ev_id in scanned_events:
                conn.execute("UPDATE sim_arbs SET gone_ts = ? WHERE id = ?", (now, aid))


def arb_pnl(arb: dict, leg_results: list[str | None]) -> float | None:
    """Total back minus stake. Win pays stake x eff_decimal; push/void refunds. Pure."""
    if None in leg_results:
        return None
    legs = json.loads(arb["legs_json"])
    back = 0.0
    for lg, r in zip(legs, leg_results):
        s = arb["stake"] * lg["share"]
        back += s * lg["eff_decimal"] if r == "win" else s if r in ("push", "void") else 0.0
    return back - arb["stake"]


# --- line tracking ------------------------------------------------------------------

def book_prices(events: list[dict]) -> dict:
    """{event|oddID: {book: (american, line)}} for every side in these events. Pure."""
    out = {}
    for ev in events:
        for odd_id, entry in (ev.get("odds") or {}).items():
            bt = odd_id.split("-")[-2] if odd_id.count("-") >= 4 else ""
            q = es._quotes(entry, bt)
            if q:
                out[f"{ev.get('eventID')}|{odd_id}"] = {b: (v[0], v[2]) for b, v in q.items()}
    return out


def pickem_fair_now(events_by_id: dict, bet: dict) -> float | None:
    """Same-line sharp chance of a pick'em pick's side (exact line only). Pure."""
    ev = events_by_id.get(bet["event_id"])
    if not ev:
        return None
    odds = ev.get("odds") or {}
    side = bet["odd_id"].rsplit("-", 1)[-1]
    base = bet["odd_id"][: -len(side)]
    if base + "over" not in odds or base + "under" not in odds:
        return None
    f = es.pickem_fair(odds[base + "over"], odds[base + "under"], bet["line"], None, True)
    if f["p_over_best"] is None:
        return None
    return f["p_over_best"] if side == "over" else 1 - f["p_over_best"]


def due_slot(bet: dict, marks_done: set, now: float) -> int | None:
    """The mark slot to record now, if any. A slot already well past is
    skipped, never filled with a later price. Pure."""
    elapsed = now - bet["placed_ts"]
    live = bet["phase"] == "live"
    for s in (LIVE_MARKS if live else PREGAME_MARKS):
        if s in marks_done or elapsed < s:
            continue
        if elapsed <= s + (max(6, 0.3 * s) if live else max(90, 0.25 * s)):
            return s
    return None


def other_side_odds(by_id: dict, prices: dict, event_id, odd_id: str, book: str, line) -> float | None:
    """The same book's price on the other side of this bet, at the matching line
    (spread: the negated number; total/moneyline: the same). None if it doesn't
    quote it. Pure."""
    entry = ((by_id.get(event_id) or {}).get("odds") or {}).get(odd_id) or {}
    opp_id = es.opposing_id(odd_id, entry)
    q = (prices.get(f"{event_id}|{opp_id}") or {}).get(book) if opp_id else None
    if not q:
        return None
    if line is None or q[1] is None:
        return q[0] if line is None and q[1] is None else None
    return q[0] if abs(abs(q[1]) - abs(line)) < 1e-9 else None


def no_vig(odds, opp_odds) -> float | None:
    """A book's own no-vig chance of a side from its two posted prices (power
    method, same as the sharp books). None without both. Pure."""
    if odds is None or opp_odds is None:
        return None
    try:
        return devig.power_two_way(1 / es.american_to_decimal(odds), 1 / es.american_to_decimal(opp_odds))
    except (ZeroDivisionError, TypeError, ValueError):
        return None


def track(events: list[dict], now: float, phase: str) -> int:
    """Record marks (and pregame closes) for open sim bets of `phase` from
    this poll's events. Bets whose game isn't in `events` are left alone."""
    fair = es.fair_by_bet_key(events)
    prices = book_prices(events)
    by_id = {e.get("eventID"): e for e in events}
    if phase == "pregame":
        rows = db._acct_select("SELECT * FROM sim_bets WHERE result IS NULL AND phase = 'pregame'"
                               " AND (start_ts IS NULL OR start_ts > ?)", (now,))
    else:
        rows = db._acct_select("SELECT * FROM sim_bets WHERE result IS NULL AND phase = 'live' AND placed_ts > ?",
                               (now - LIVE_TRACK_S,))
    rows = [r for r in rows if r["event_id"] in by_id]
    n = 0
    with db.get_conn() as conn:
        done: dict = {}
        if rows:
            for bid, off in conn.execute("SELECT bet_id, offset_s FROM sim_marks WHERE bet_id IN (%s)"
                                         % ",".join(str(r["id"]) for r in rows)):
                done.setdefault(bid, set()).add(off)
        for b in rows:
            p = pickem_fair_now(by_id, b) if b["kind"] == "pickem" else fair.get(b["bet_key"])
            bp = (prices.get(f"{b['event_id']}|{b['odd_id']}") or {}).get(b["book"])
            same_line_odds = bp[0] if bp and (b["line"] is None or bp[1] == b["line"]) else None
            opp_odds = (other_side_odds(by_id, prices, b["event_id"], b["odd_id"], b["book"], b["line"])
                        if same_line_odds is not None else None)
            if phase == "pregame" and p is not None:
                conn.execute("UPDATE sim_bets SET close_fair_p = ?, close_ts = ?, close_odds = ?, close_opp_odds = ?"
                             " WHERE id = ?", (p, now, same_line_odds, opp_odds, b["id"]))
            slot = due_slot(b, done.get(b["id"], set()), now)
            if slot is not None:
                conn.execute("INSERT OR IGNORE INTO sim_marks (bet_id, offset_s, ts, fair_p, book_odds, book_line,"
                             " book_opp_odds) VALUES (?,?,?,?,?,?,?)",
                             (b["id"], slot, now, p, same_line_odds, bp[1] if bp else None, opp_odds))
                n += 1
        if phase == "pregame":       # pick'em entries: each pick's close
            for s in db._acct_select("SELECT id, legs_json FROM sim_slips WHERE result IS NULL"):
                legs, changed = json.loads(s["legs_json"]), False
                for lg in legs:
                    if lg["event_id"] in by_id and (lg.get("start_ts") or 0) > now:
                        p = pickem_fair_now(by_id, lg)
                        if p is not None:
                            lg["close_p"], changed = p, True
                if changed:
                    conn.execute("UPDATE sim_slips SET legs_json = ? WHERE id = ?", (json.dumps(legs), s["id"]))
    return n


# --- grading ---------------------------------------------------------------------

def grade(bet: dict, event: dict) -> tuple[str | None, str | None]:
    """(result, final score text) for one bet against a SportsGameOdds event,
    or (None, None) while it isn't decided. Pure."""
    status = event.get("status") or {}
    odds = event.get("odds") or {}
    e = odds.get(bet["odd_id"])
    if status.get("cancelled") or (e and e.get("cancelled")):
        return "void", "cancelled"
    if not status.get("finalized") and not status.get("ended"):
        return None, None
    if not e or e.get("score") is None:
        return ("void", "no score") if status.get("finalized") else (None, None)
    score = float(e["score"])
    side = bet["odd_id"].rsplit("-", 1)[-1]
    bt, line = bet["bet_type"], bet.get("line")
    opp = odds.get(es.opposing_id(bet["odd_id"], e) or "") or {}
    if bt == "ou":
        if line is None:
            return None, None
        d = score - line if side == "over" else line - score
    elif bt in ("ml", "sp"):
        if opp.get("score") is None:
            return ("void", "no score") if status.get("finalized") else (None, None)
        d = score + ((line or 0) if bt == "sp" else 0) - float(opp["score"])
        return ("win" if d > 0 else "loss" if d < 0 else "push"), f"{score:g}-{float(opp['score']):g}"
    elif bt == "eo":
        d = 1 if (score % 2 == 0) == (side == "even") else -1
    elif bt == "yn":
        if e.get("bookOverUnder") is not None or e.get("bookSpread") is not None:
            return "unresolvable", "yes/no with a line"
        d = 1 if (score > 0) == (side == "yes") else -1
    else:
        return "unresolvable", "unknown bet type"
    return ("win" if d > 0 else "loss" if d < 0 else "push"), f"{score:g}"


def pnl(bet: dict, result: str) -> float:
    if result == "win":
        return bet["stake"] * (bet["eff_decimal"] - 1)
    return -bet["stake"] if result == "loss" else 0.0


def _leg(event_id: str, odd_id: str, line, bet_type: str) -> dict:
    return {"event_id": event_id, "odd_id": odd_id, "line": line, "bet_type": bet_type}


def fetch_results(ids: list[str]) -> list[dict]:
    """Finished games: Owls ids -> Owls game history, the rest -> SportsGameOdds."""
    from . import owls_feed
    from . import sharp_odds_client as sgo
    ow = [i for i in ids if owls_feed.is_owls_id(i)]
    rest = [i for i in ids if not owls_feed.is_owls_id(i)]
    got = owls_feed.fetch_finished(ow) if ow else []
    if rest:
        try:
            got += sgo.get_events_by_ids(rest)
        except Exception:  # noqa: BLE001 - one source down never blocks the other
            log.exception("SportsGameOdds settle fetch failed")
    return got


def settle(now: float | None = None, fetch=None, st: dict | None = None) -> int:
    """Grade open bets, entries and arbs whose game should be over. `fetch(ids)`
    returns SportsGameOdds events (default: one targeted request per 25)."""
    now = time.time() if now is None else now
    st = st or settings()
    if fetch is None:
        fetch = fetch_results
    cut = now - 2 * 3600
    bets = db._acct_select("SELECT * FROM sim_bets WHERE result IS NULL AND COALESCE(start_ts, placed_ts) < ?", (cut,))
    slips = db._acct_select("SELECT * FROM sim_slips WHERE result IS NULL AND COALESCE(first_start_ts, placed_ts) < ?", (cut,))
    arbs = db._acct_select("SELECT * FROM sim_arbs WHERE result IS NULL AND COALESCE(start_ts, placed_ts) < ?", (cut,))
    ids = {r["event_id"] for r in bets + arbs if r["event_id"]}
    for s in slips:
        ids.update(lg["event_id"] for lg in json.loads(s["legs_json"]))
    ids = sorted(i for i in ids if i)
    events = {}
    for i in range(0, len(ids), 25):
        try:
            for e in fetch(ids[i:i + 25]):
                events[e.get("eventID")] = e
        except Exception:  # noqa: BLE001 - try again next round
            log.exception("sim settle fetch failed")

    def res_of(leg: dict, started: float | None) -> str | None:
        ev = events.get(leg["event_id"])
        r = grade(leg, ev)[0] if ev else None
        if r is None and now - (started or now) > SETTLE_GIVE_UP_S:
            r = "unresolvable"
        return r

    n = 0
    with db.get_conn() as conn:
        for b in bets:
            ev = events.get(b["event_id"])
            res, txt = grade(b, ev) if ev else (None, None)
            if res is None and now - (b["start_ts"] or b["placed_ts"]) > SETTLE_GIVE_UP_S:
                res, txt = "unresolvable", "no final result after 5 days"
            if res:
                conn.execute("UPDATE sim_bets SET result = ?, pnl = ?, settled_ts = ?, final_score = ? WHERE id = ?",
                             (res, pnl(b, res), now, txt, b["id"]))
                n += 1
        for s in slips:
            legs = json.loads(s["legs_json"])
            for lg in legs:
                if lg.get("result") is None:
                    r = res_of(lg, lg.get("start_ts") or s["placed_ts"])
                    lg["result"] = {"push": "void", "unresolvable": "void"}.get(r, r)
            table = st["pk_payouts"].get(s["app"]) or st["pk_payouts"]["prizepicks"]
            res, p = slip_result(s, [lg["result"] for lg in legs], table)
            conn.execute("UPDATE sim_slips SET legs_json = ?, result = ?, pnl = ?, settled_ts = ? WHERE id = ?",
                         (json.dumps(legs), res, p, now if res else None, s["id"]))
            n += bool(res)
        for a in arbs:
            legs = json.loads(a["legs_json"])
            rs = [res_of(_leg(a["event_id"], lg["odd_id"], lg["line"], a["bet_type"]), a["start_ts"] or a["placed_ts"]) for lg in legs]
            if None in rs:
                continue
            if "unresolvable" in rs:
                conn.execute("UPDATE sim_arbs SET result = 'unresolvable', pnl = 0, settled_ts = ? WHERE id = ?", (now, a["id"]))
            else:
                conn.execute("UPDATE sim_arbs SET result = ?, pnl = ?, settled_ts = ? WHERE id = ?",
                             ("/".join(rs), arb_pnl(a, rs), now, a["id"]))
            n += 1
    return n


# --- drivers ----------------------------------------------------------------------

def fetch_live_events() -> list[dict]:
    if es.source() == "owls":       # Owls: games in progress from the (cached, ~1 min) board
        from . import owls_feed
        out = []
        for lg in owls_feed.SPORTS:
            try:
                out += [e for e in owls_feed.fetch_league(lg, live_only=True) if (e.get("status") or {}).get("live")]
            except Exception:  # noqa: BLE001
                log.exception("owls live fetch %s failed", lg)
        try:
            owls_feed.add_kalshi(out)
            owls_feed.add_polymarket(out)
        except Exception:  # noqa: BLE001
            log.exception("owls live exchange prices failed")
        return out
    from . import sharp_odds_client as sgo
    out, cursor = [], None
    for _ in range(5):
        page = sgo._get("/events/", {"live": "true", "oddsAvailable": "true", "limit": 100, "cursor": cursor})
        out += page.get("data") or []
        cursor = page.get("nextCursor")
        if not cursor:
            break
    return out


class Sim:
    def __init__(self):
        self.candidates: list[dict] = []
        self.live_candidates: list[dict] = []
        self.arb_candidates: list[dict] = []
        self.last_settle = 0.0
        self.last: dict = {}
        self.live_last: dict = {}
        self.live_seen: dict[str, float] = {}
        self.live_running = False
        self.recent_arb_markets: dict[str, float] = {}

    def step(self, state: dict, events: list[dict], now: float) -> None:
        """Screener poll (~60 s): pregame bets, entries and arbs; settling. Live
        bets are left to `live_step` while the fast loop runs."""
        if not ON:
            return
        ensure()
        st = settings(fresh=True)
        phase = "pregame" if self.live_running else None
        cands = candidates(state, now, st)
        self.candidates = [c for c in cands if c["phase"] == "pregame"] + self.live_candidates
        new = record(select([c for c in cands if phase is None or c["phase"] == phase], now, _existing_side_keys(), st), now, st) if OLD_RECORDERS else 0
        try:
            from . import bet_test
            for ph in ("pregame",) if self.live_running else ("pregame", "live"):
                new += bet_test.T.step(state.get("bets") or [], now, ph)
            bet_test.T.fair_marks(events, now, "pregame")
        except Exception:  # noqa: BLE001
            log.exception("bet test failed")
        slips = record_slips(build_slips(cands, _used_pick_keys(), st, now), now, st)
        try:
            if OLD_RECORDERS:
                new += import_bot_bets((getattr(es.SCREENER, "fair", None) or {}).get("rows") or [], now, st)
        except Exception:  # noqa: BLE001
            log.exception("sim: importing the +EV bot's bets failed")
        for ph in ("pregame",) if self.live_running else ("pregame", "live"):
            try:
                if OLD_RECORDERS:
                    record_all(state.get("bets") or [], now, ph, st)
                    record_fd_dk(events, now, ph, st)
            except Exception:  # noqa: BLE001
                log.exception("sim: every-exchange experiment failed")
        arbc = arb_candidates(state.get("arbs") or [], now, st, phase)
        self.arb_candidates = arbc
        new_arbs = record_arbs(throttle_arbs(arbc, self.recent_arb_markets, now), now, st) if OLD_RECORDERS else 0
        # while the fast loop runs, it owns in-play games (their arbs come and go in seconds)
        own = [e for e in events if not (self.live_running and es._event_info(e)["live"])]
        track_arbs([a for a in state.get("arbs") or [] if not (self.live_running and a.get("live"))],
                   {e.get("eventID") for e in own}, now)
        marks = track(events, now, "pregame")
        settled = 0
        if now - self.last_settle >= SETTLE_EVERY_S:
            self.last_settle = now
            settled = settle(now, st=st)
        self.last = {"ts": now, "recorded": new, "slips": slips, "arbs": new_arbs, "marks": marks, "settled": settled,
                     "candidates": len(cands)}
        if new or slips or new_arbs or settled:
            log.info("sim: +%d bets, +%d entries, +%d arbs, %d settled", new, slips, new_arbs, settled)

    def live_step(self, now: float | None = None, events: list[dict] | None = None) -> None:
        """Fast loop: only in-play games. Finds live bets on fresh prices,
        records them, and takes the 5 s..5 min markouts."""
        now = time.time() if now is None else now
        st = settings()
        if not ON or not st["live_on"]:
            return
        ensure()
        if events is None:
            events = fetch_live_events()
            try:
                from . import ev_bridge
                ev_bridge.overlay(events, [q for q in ev_bridge.load(now) if q["live"]])
            except Exception:  # noqa: BLE001
                log.exception("ev_bridge live overlay failed")
        bets, arbs = [], []
        for ev in events:
            b, _ = es.scan_event(ev, now=now)
            bets += [x for x in b if x.get("live")]
            if OLD_RECORDERS:
                arbs += [a for a in es.scan_arbs(ev, now=now) if a.get("live")]
        for x in bets + arbs:
            x["first_seen_ts"] = self.live_seen.setdefault(x["key"], now)
        keep = {x["key"] for x in bets + arbs}
        self.live_seen = {k: v for k, v in self.live_seen.items() if k in keep}
        try:        # live order-book depth for exchange bets/arb legs (fresh: 3 s cache)
            from . import ev_bridge, exchange_depth
            q = es.depth_quotes(events, now)      # incl. bot/kalshi_map.py's direct Kalshi matches
            fee_of = lambda bk: es.FEE_COEF.get(bk, 0.0)  # noqa: E731
            exchange_depth.attach([b for b in bets if b.get("ev", 0) >= st["ev_min_ev"]
                                    or (b.get("ev", 0) > 0 and b["book"] in ALL_EXCHANGES)], q, fee_of, now, cache_s=3)
            exchange_depth.attach_arbs(arbs, q, fee_of, now, cache_s=3)
        except Exception:  # noqa: BLE001
            log.exception("live exchange depth failed")
        cands = candidates({"bets": bets}, now, st, "live")
        self.live_candidates = cands
        new = record(select(cands, now, _existing_side_keys(), st), now, st) if OLD_RECORDERS else 0
        try:
            from . import bet_test
            new += bet_test.T.step(bets, now, "live")
            bet_test.T.fair_marks(events, now, "live")
            if OLD_RECORDERS:
                record_all(bets, now, "live", st)
                record_fd_dk(events, now, "live", st, 3)
        except Exception:  # noqa: BLE001
            log.exception("sim: every-exchange experiment failed")
        new_arbs = record_arbs(throttle_arbs(arb_candidates(arbs, now, st, "live"), self.recent_arb_markets, now), now, st)
        track_arbs(arbs, {e.get("eventID") for e in events}, now)
        marks = track(events, now, "live")
        self.live_last = {"ts": now, "events": len(events), "bets": len(bets), "recorded": new, "arbs": new_arbs, "marks": marks,
                          "fresh": sum(c["score"] > 0 for c in cands)}

    def live_loop(self) -> None:
        self.live_running = True
        while True:
            t0 = time.time()
            try:
                self.live_step()
            except Exception:  # noqa: BLE001
                log.exception("sim live step failed")
            time.sleep(max(0.5, LIVE_POLL_S - (time.time() - t0)))


SIM = Sim()


def start_live_thread() -> threading.Thread | None:
    if not ON:
        return None
    t = threading.Thread(target=SIM.live_loop, name="sim-live", daemon=True)
    t.start()
    return t


# --- reporting -----------------------------------------------------------------------

def _day_ranges(dates, tz_offset_min: int) -> list[tuple[float, float]]:
    """'YYYY-MM-DD' local calendar days -> [start, end) epoch ranges. tz_offset_min is the
    browser's getTimezoneOffset() (UTC minus local, minutes; California = 480 / 420)."""
    out = []
    for d in dates:
        try:
            y, m, dd = (int(x) for x in d.split("-"))
        except ValueError:
            continue
        start = calendar.timegm((y, m, dd, 0, 0, 0)) + tz_offset_min * 60
        out.append((start, start + 86400))
    return out


def _local_day(ts: float, tz_offset_min: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts - tz_offset_min * 60))


FULL_DETAIL = 2000   # newest bets sent with every reading; older ones slimmed (detail fetched on click)


def bet_detail(bet_id: int, now: float | None = None) -> dict | None:
    """One paper bet with all its readings (the page asks for this when you open an older bet)."""
    now = time.time() if now is None else now
    ensure()
    rows = db._acct_select("SELECT * FROM sim_bets WHERE id = ?", (bet_id,))
    if not rows:
        return None
    _enrich_bets(rows, now)
    return rows[0]


def daily_counts(tz_offset_min: int = 0, run: int | None = None) -> list[list]:
    """Bets placed per local day, split by the page's filter fields, for the day picker."""
    agg: dict = {}
    for r in db._acct_select("SELECT placed_ts, phase, kind, region, book, league, result, pnl FROM sim_bets"
                             " WHERE run_id = ?", (run or current_run(),)):
        k = (_local_day(r["placed_ts"], tz_offset_min), r["phase"], r["kind"], r["region"], r["book"], r["league"])
        x = agg.setdefault(k, [0, 0, 0.0])
        x[0] += 1
        if r["result"]:
            x[1] += 1
            x[2] += r["pnl"] or 0
    return [[*k, n, done, round(pnl, 2)] for k, (n, done, pnl) in agg.items()]


def api_data(days: float = 30.0, now: float | None = None, dates=None, tz_offset_min: int = 0,
             run: int | None = None) -> dict:
    """run: which run (tab); None = the one recording. A finished run is always sent whole (`days` ignored).
    dates: local 'YYYY-MM-DD' days to show instead of the last `days` (2026-11-28: the page used to
    get only the newest 2,000 bets whatever period was picked)."""
    now = time.time() if now is None else now
    ensure()
    st = settings()
    cur = current_run()
    run = run or cur
    ranges = _day_ranges(dates or [], tz_offset_min)
    if ranges:
        where = " OR ".join("(placed_ts >= ? AND placed_ts < ?)" for _ in ranges)
        args = tuple(x for r in ranges for x in r)
    else:
        where, args = "placed_ts > ?", (now - days * 86400 if run == cur else -1.0,)
    where, args = f"run_id = ? AND ({where})", (run, *args)
    rows = db._acct_select(f"SELECT * FROM sim_bets WHERE {where} ORDER BY placed_ts DESC", args)
    _enrich_bets(rows[:FULL_DETAIL], now)
    _enrich_bets(rows[FULL_DETAIL:], now, slim=True)
    slips = db._acct_select(f"SELECT * FROM sim_slips WHERE {where} ORDER BY placed_ts DESC", args)
    for s in slips:
        s["legs"] = json.loads(s.pop("legs_json"))
        closes = [lg.get("close_p") for lg in s["legs"]]
        s["close_ev"] = (s["payout"] * s["mult"] * math.prod(closes) - 1) if None not in closes else None
        s["close_final"] = s["first_start_ts"] is not None and now >= s["first_start_ts"]
    arbs = db._acct_select(f"SELECT * FROM sim_arbs WHERE {where} ORDER BY placed_ts DESC", args)
    for a in arbs:
        a["legs"] = json.loads(a.pop("legs_json"))
        end = a["gone_ts"] or a["last_seen_ts"]
        a["lasted_s"] = (end - (a["first_seen_ts"] or a["placed_ts"])) if end else None
        a["locked"] = a["stake"] * a["profit"]
    return _api_rest(now, st, rows, slips, arbs, tz_offset_min, run, cur)


def _enrich_bets(rows: list, now: float, slim: bool = False) -> None:
    marks: dict = {}
    if rows:
        for m in db._acct_select("SELECT * FROM sim_marks WHERE bet_id IN (%s) ORDER BY offset_s"
                                 % ",".join(str(r["id"]) for r in rows)):
            marks.setdefault(m["bet_id"], []).append(m)
    for r in rows:
        r["side_key"] = bare_key(r["side_key"])
        r["marks"] = marks.get(r["id"], [])
        r["opp"] = json.loads(r.pop("opp_json") or "null")
        r["closed"] = (r["phase"] == "pregame" and r["close_fair_p"] is not None and r["start_ts"] is not None
                       and now >= r["start_ts"]
                       # a real closing price only: the last sharp reading within 15 min of the start (2026-11-30:
                       # the Mac slept through starts and hours-old readings counted as "the close")
                       and r["start_ts"] - (r.get("close_ts") or 0) <= CLOSE_MAX_AGE_S)
        r["clv_ev"] = r["close_fair_p"] * r["eff_decimal"] - 1 if r["closed"] else None
        r["clv_pts"] = r["close_fair_p"] - r["fair_p"] if r["closed"] else None
        r["beat"] = (r["close_fair_p"] > 1 / r["eff_decimal"]) if r["closed"] else None
        mk = {m["offset_s"]: m for m in r["marks"]}
        # markout = same-line fair chance N seconds later - at the bet
        r["m60"] = 60 in mk           # a 60 s reading was taken (its fair price is missing when the line moved away)
        r["markouts"] = {o: (mk[o]["fair_p"] - r["fair_p"]) for o in mk if mk[o]["fair_p"] is not None}
        r["ev_after"] = {o: mk[o]["fair_p"] * r["eff_decimal"] - 1 for o in mk if mk[o]["fair_p"] is not None}
        # your OWN book's price after the bet, in implied-chance points: positive = the book shortened
        # your side (you got the better price), negative = it now pays more than you got.
        r["book_moves"], r["book_close_pts"] = {}, None
        if r["odds"] is not None:
            p0 = 1 / es.american_to_decimal(r["odds"])
            r["book_moves"] = {o: 1 / es.american_to_decimal(mk[o]["book_odds"]) - p0
                               for o in mk if mk[o]["book_odds"] is not None}
            if r["phase"] == "pregame" and r["closed"] and r.get("close_odds") is not None:
                r["book_close_pts"] = 1 / es.american_to_decimal(r["close_odds"]) - p0
            elif r["phase"] == "pregame" and r["closed"]:
                pre = [m for m in r["marks"] if m["book_odds"] is not None
                       and r["placed_ts"] + m["offset_s"] <= (r["start_ts"] or 0)]
                if pre:
                    r["book_close_pts"] = 1 / es.american_to_decimal(pre[-1]["book_odds"]) - p0
        # the same move with the book's margin removed: its own no-vig chance (both of its
        # posted sides, power method) later minus at the bet. Needs both sides both times.
        r["book_moves_nv"], r["book_close_nv"] = {}, None
        nv0 = no_vig(r["odds"], ((r["opp"] or {}).get("prices") or {}).get(r["book"]))
        if nv0 is not None:
            for o, m in mk.items():
                v = no_vig(m["book_odds"], m.get("book_opp_odds"))
                if v is not None:
                    r["book_moves_nv"][o] = v - nv0
            if r["phase"] == "pregame" and r["closed"]:
                v = no_vig(r.get("close_odds"), r.get("close_opp_odds"))
                if v is not None:
                    r["book_close_nv"] = v - nv0
        # could you still get it? the book's same-line price 5-10 s later, at least as good
        if r["phase"] == "live" and r["odds"] is not None:
            later = [mk[o] for o in (5, 10) if o in mk]
            r["still_there"] = (any(m["book_odds"] is not None
                                    and es.american_to_decimal(m["book_odds"]) >= es.american_to_decimal(r["odds"]) - 1e-9
                                    for m in later) if later else None)
        else:
            r["still_there"] = None
        if slim:   # older bets: drop the raw readings + other side (derived numbers above stay)
            r["n_marks"], r["marks"], r["opp"], r["slim"] = len(r["marks"]), [], None, True


def _api_rest(now, st, rows, slips, arbs, tz_offset_min, run, cur) -> dict:
    cands = [{k: c.get(k) for k in ("kind", "phase", "score", "event", "league", "market", "selection", "book", "book_name",
                                    "region", "odds", "mult", "fair_p", "ev", "n_sharp", "age_s", "held_s", "start_ts",
                                    "side_key", "sharp_age_s", "opp")}
             for c in sorted(SIM.candidates, key=lambda c: (-c["score"], -c["ev"]))[:800]]
    arb_c = [{k: a.get(k) for k in ("key", "phase", "event", "league", "market", "profit", "books", "start_ts", "first_seen_ts")}
             for a in SIM.arb_candidates[:200]]
    return {"now": now, "on": ON, "settings": st, "defaults": DEFAULTS, "live_marks": LIVE_MARKS, "pregame_marks": PREGAME_MARKS,
            "last": SIM.last, "live_last": SIM.live_last, "live_running": SIM.live_running,
            "candidates": cands, "arb_candidates": arb_c, "bets": rows, "n_bets": len(rows), "daily": daily_counts(tz_offset_min, run),
            "slips": slips, "arbs": arbs, "n_arbs": len(arbs), "runs": list_runs(), "run": run, "current_run": cur, "book_names": es.BOOK_NAMES,
            "regions": {"california": sorted(CALIFORNIA), "not_usable": sorted(NOT_USABLE)}}
