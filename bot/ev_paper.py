"""
+EV PAPER test, pre-game only (added 2026-10-21). NEVER places orders - it
doesn't import bot/ev_executor.py or bot/executor.py at all, so it stays
paper no matter what config.EV_DRY_RUN says (which is False).

Michael, 2026-10-21: "lets just build the pregame version first. but i am
likely going to buy sportsgameodds api soon". The question it answers:
does buying Kalshi/Polymarket when they're cheaper than the sharp line
actually beat the kickoff line, after fees? Settle that before paying.

Each cycle (config.EV_PAPER_POLL_SECONDS), per sport:
  1. sharp lines from config.EV_PAPER_SOURCE - "pinnacle" (bot/
     pinnacle_sharp.py, free) or "sgo" (bot/sharp_ingest.py, needs an
     active SportsGameOdds key) - the switch for when it's bought;
  2. Kalshi/Polymarket via the SAME bot/ev_registry.py ingest the real +EV
     loop uses, matched with bot/ev_matcher.py, scored with bot/
     ev_scanner.py (same fees);
  3. any side whose edge after fees clears config.EV_PAPER_MIN_EDGE, on a
     game that hasn't started, becomes a paper bet (once per side);
  4. every open paper bet's sharp fair price is refreshed while its game
     hasn't started - the last refresh before the start is its KICKOFF
     LINE, the number it's graded against.
Grading: CLV = kickoff fair price - price paid (and after fees); Kalshi bets
also get their real settlement (win/loss) from Kalshi.

Caveats worth keeping in mind when reading the report:
  - Pinnacle's free feed is 5-15 min old, so "kickoff line" means the last
    copy we saw, which can be up to ~15 min before the real start.
  - The entry price is the REST ask at that moment, with its quoted size;
    a real order might not have filled.
  - With Pinnacle as both the entry fair price and the kickoff line, CLV
    measures whether Pinnacle stays put while Kalshi/Polymarket catch up -
    exactly the mechanism the strategy depends on.

python -m bot.ev_paper            # run the loop
python -m bot.ev_paper --once     # one cycle
python -m bot.ev_paper --report   # grade + report
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import statistics
import time
from datetime import datetime, timezone

import requests

from . import config, ev_liveness, ev_matcher, ev_scanner
from .ev_registry import SHARP_INGEST, VENUE_INGEST

log = logging.getLogger("arb_bot.ev_paper")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ev_paper_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    first_ts REAL NOT NULL,
    source TEXT NOT NULL,
    sport TEXT NOT NULL,
    family TEXT NOT NULL,
    venue TEXT NOT NULL,
    match_key TEXT NOT NULL,
    outcome TEXT NOT NULL,
    ref TEXT,
    kalshi_side TEXT,
    start_ts REAL,
    entry_ask REAL NOT NULL,
    entry_fair REAL NOT NULL,
    entry_fee REAL NOT NULL,
    entry_edge REAL NOT NULL,
    ask_size REAL,
    flags TEXT,
    max_edge REAL,
    last_fair REAL,
    last_fair_ts REAL,
    last_ask REAL,
    last_ask_ts REAL,
    n_seen INTEGER DEFAULT 1,
    result TEXT,
    settled_ts REAL,
    contract TEXT,
    game TEXT,
    UNIQUE (source, venue, match_key, outcome)
)
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or config.EV_PAPER_DB_PATH
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(_SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ev_paper_bets)")}
    for col in ("contract", "game"):
        if col not in cols:
            conn.execute(f"ALTER TABLE ev_paper_bets ADD COLUMN {col} TEXT")
    return conn


def contract_id(venue: str, side) -> str | None:
    """The real thing you'd buy. One contract can carry two names after
    spread sign conversion (Kalshi: "ravens -2.5 cover" and "bengals +2.5
    no_cover" are both NO on the same ticker), so paper bets dedupe on this,
    not on the name."""
    if side is None or not getattr(side, "ref", None):
        return None
    how = getattr(side, "kalshi_side", None) if venue == "kalshi" else getattr(side, "price_source", None)
    return f"{side.ref}:{how}"


# ---------------------------------------------------------------- sources

def _sharp_for_sport(source: str, sport: str) -> dict:
    """{family: SharpIngestResult} for the families the venue side covers."""
    families = [f for (s, f) in VENUE_INGEST if s == sport]
    if source == "pinnacle":
        from . import pinnacle_sharp
        got = pinnacle_sharp.fetch(sport)
        return {f: got[f] for f in families if f in got}
    if source == "sgo":
        return {f: SHARP_INGEST[f](sport) for f in families if f in SHARP_INGEST}
    raise ValueError(f"unknown EV_PAPER_SOURCE {source!r}")


def _start_ts(sharp_record) -> float | None:
    status = ((sharp_record.raw or {}).get("event") or {}).get("status") or {}
    try:
        return datetime.fromisoformat(str(status.get("startsAt")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------- one cycle

def _refresh_kickoff_lines(conn, source, sport, family, sharp_by_key, now) -> int:
    """Update the sharp fair price of every open paper bet on a game that
    hasn't started; the last update before the start is the kickoff line."""
    n = 0
    rows = conn.execute(
        "SELECT id, match_key, outcome, start_ts FROM ev_paper_bets "
        "WHERE source=? AND sport=? AND family=? AND (start_ts IS NULL OR start_ts > ?)",
        (source, sport, family, now)).fetchall()
    for r in rows:
        s = sharp_by_key.get(r["match_key"])
        q = s.sides.get(r["outcome"]) if s else None
        if q is None:
            continue
        conn.execute("UPDATE ev_paper_bets SET last_fair=?, last_fair_ts=? WHERE id=?",
                     (q.fair_prob, now, r["id"]))
        n += 1
    return n


def record_combo(conn, source, matched, combo, start_ts, now, min_edge) -> bool:
    """Insert a new paper bet, or update an existing one's latest ask/max
    edge. Returns True when a NEW paper bet was logged."""
    existing = conn.execute(
        "SELECT id, max_edge FROM ev_paper_bets WHERE source=? AND venue=? AND match_key=? AND outcome=?",
        (source, matched.venue, matched.match_key, combo["outcome"])).fetchone()
    if existing:
        conn.execute(
            "UPDATE ev_paper_bets SET last_ask=?, last_ask_ts=?, n_seen=n_seen+1, "
            "max_edge=MAX(COALESCE(max_edge, -1), ?) WHERE id=?",
            (combo["ask"], now, combo["net_edge"], existing["id"]))
        return False
    if combo["net_edge"] <= min_edge:
        return False
    side = matched.venue_record.sides.get(combo["outcome"])
    contract = contract_id(matched.venue, side)
    if contract and conn.execute("SELECT 1 FROM ev_paper_bets WHERE source=? AND contract=?",
                                 (source, contract)).fetchone():
        return False  # same contract already logged under its other name
    conn.execute(
        "INSERT INTO ev_paper_bets (first_ts, source, sport, family, venue, match_key, outcome, ref, "
        "kalshi_side, start_ts, entry_ask, entry_fair, entry_fee, entry_edge, ask_size, flags, max_edge, "
        "last_fair, last_fair_ts, last_ask, last_ask_ts, contract, game) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (now, source, matched.sport, matched.family, matched.venue, matched.match_key, combo["outcome"],
         combo.get("ref"), getattr(side, "kalshi_side", None) if matched.venue == "kalshi" else None,
         start_ts, combo["ask"], combo["fair_prob"], combo["fee"], combo["net_edge"],
         getattr(side, "ask_size", None), json.dumps(matched.flags), combo["net_edge"],
         combo["fair_prob"], now, combo["ask"], now, contract,
         getattr(matched.sharp_record, "event_ref", None)))
    return True


def poll_sport(conn, source: str, sport: str, now: float | None = None,
               min_edge: float | None = None) -> dict:
    now = now or time.time()
    min_edge = config.EV_PAPER_MIN_EDGE if min_edge is None else min_edge
    stats = {"sharp": 0, "matched": 0, "new_bets": 0, "kickoff_refresh": 0}
    for family, sharp in _sharp_for_sport(source, sport).items():
        sharp_by_key = {r.match_key: r for r in sharp.records}
        stats["sharp"] += len(sharp_by_key)
        stats["kickoff_refresh"] += _refresh_kickoff_lines(conn, source, sport, family, sharp_by_key, now)
        if not sharp_by_key:
            continue
        try:
            catalog = VENUE_INGEST[(sport, family)](relevant_match_keys=set(sharp_by_key))
        except Exception as e:  # noqa: BLE001 - one family failing shouldn't stop the rest
            log.error("%s %s venue ingest failed: %s", sport, family, e)
            continue
        for venue, records in (("kalshi", catalog.kalshi), ("polymarket_us", catalog.polymarket)):
            matched, _rejects = ev_matcher.match_against_sharp(records, sharp.records, venue, sport, family)
            for m in matched:
                start = _start_ts(m.sharp_record)
                if start is None or start <= now or ev_liveness.is_live(m):
                    continue  # pre-game only
                stats["matched"] += 1
                for combo in ev_scanner._combos(m):
                    if record_combo(conn, source, m, combo, start, now, min_edge):
                        stats["new_bets"] += 1
                        log.info("PAPER BET %s %s %s %s %s @ %.3f fair=%.3f edge=%+.1f%%",
                                 venue, sport, family, m.match_key, combo["outcome"],
                                 combo["ask"], combo["fair_prob"], 100 * combo["net_edge"])
        conn.commit()
    return stats


def poll_once(conn=None, source: str | None = None) -> dict:
    conn = conn or connect()
    source = source or config.EV_PAPER_SOURCE
    out = {}
    for sport in config.EV_PAPER_SPORTS:
        try:
            out[sport] = poll_sport(conn, source, sport)
        except Exception as e:  # noqa: BLE001
            log.error("%s paper cycle failed: %s", sport, e)
    return out


# ---------------------------------------------------------------- grading

def _kalshi_result(ticker: str) -> str | None:
    """'yes' / 'no' once Kalshi has settled the market, else None."""
    r = requests.get(f"{config.KALSHI_API_BASE}/markets/{ticker}", timeout=10)
    r.raise_for_status()
    m = r.json().get("market") or {}
    res = (m.get("result") or "").lower()
    return res if res in ("yes", "no") and m.get("status") in ("settled", "finalized", "determined") else None


def settle_kalshi(conn, now: float | None = None) -> int:
    """Fill in win/loss for finished Kalshi paper bets."""
    now = now or time.time()
    n = 0
    rows = conn.execute(
        "SELECT id, ref, kalshi_side FROM ev_paper_bets WHERE venue='kalshi' AND result IS NULL "
        "AND start_ts IS NOT NULL AND start_ts < ?", (now - 3 * 3600,)).fetchall()
    for r in rows:
        try:
            res = _kalshi_result(r["ref"])
        except Exception as e:  # noqa: BLE001
            log.warning("Kalshi settle lookup %s failed: %s", r["ref"], e)
            continue
        if res is None:
            continue
        won = res == (r["kalshi_side"] or "yes")
        conn.execute("UPDATE ev_paper_bets SET result=?, settled_ts=? WHERE id=?",
                     ("win" if won else "loss", now, r["id"]))
        n += 1
    conn.commit()
    return n


def grade_row(r, now: float) -> dict:
    """Per-bet numbers, per $1 staked. Pure. 'kickoff' fields only once the
    game has started (before that the last fair price is still moving)."""
    ask, fee = r["entry_ask"], r["entry_fee"]
    g = {"entry_edge": r["entry_edge"], "entry_roi": r["entry_edge"] / ask}
    if r["start_ts"] and r["start_ts"] <= now and r["last_fair"] is not None:
        clv = r["last_fair"] - ask
        g.update(clv_points=clv, beat=clv > 0, clv_after_fees=clv - fee,
                 roi_at_kickoff=(clv - fee) / ask)
    if r["result"] in ("win", "loss"):
        g["pnl_per_dollar"] = ((1.0 if r["result"] == "win" else 0.0) - ask - fee) / ask
    return g


def _ci(vals):
    if len(vals) < 2:
        return None
    m, sd = statistics.mean(vals), statistics.stdev(vals)
    half = 1.96 * sd / len(vals) ** 0.5
    return m - half, m + half


def summarize(rows, now: float | None = None) -> dict:
    now = now or time.time()
    graded = [(r, grade_row(r, now)) for r in rows]
    kick = [g for _, g in graded if "clv_points" in g]
    settled = [g for _, g in graded if "pnl_per_dollar" in g]
    out = {"bets": len(rows), "open": len(rows) - len(kick), "with_kickoff_line": len(kick),
           "avg_entry_edge": statistics.mean(g["entry_edge"] for _, g in graded) if graded else None}
    if kick:
        roi = [g["roi_at_kickoff"] for g in kick]
        out.update(beat_pct=sum(g["beat"] for g in kick) / len(kick),
                   avg_clv_points=statistics.mean(g["clv_points"] for g in kick),
                   avg_roi_at_kickoff=statistics.mean(roi), roi_at_kickoff_ci=_ci(roi))
    if settled:
        pnl = [g["pnl_per_dollar"] for g in settled]
        out.update(settled=len(settled), wins=sum(p > 0 for p in pnl),
                   realized_roi=statistics.mean(pnl), realized_roi_ci=_ci(pnl))
    return out


def _edge_band(e: float) -> str:
    return "1-3%" if e < 0.03 else "3-5%" if e < 0.05 else "5-10%" if e < 0.10 else "10%+"


def report(conn=None, source: str | None = None) -> None:
    conn = conn or connect()
    source = source or config.EV_PAPER_SOURCE
    settled_now = settle_kalshi(conn)
    rows = conn.execute("SELECT * FROM ev_paper_bets WHERE source=? ORDER BY first_ts", (source,)).fetchall()
    now = time.time()

    def line(label, rs):
        s = summarize(rs, now)
        txt = f"{label:<34} {s['bets']:>5} bets  entry edge {100 * (s['avg_entry_edge'] or 0):+5.1f}%"
        if s.get("with_kickoff_line"):
            txt += (f"  | {s['with_kickoff_line']:>4} at kickoff: beat {100 * s['beat_pct']:4.0f}%"
                    f"  CLV {100 * s['avg_clv_points']:+5.1f} pts  ROI after fees {100 * s['avg_roi_at_kickoff']:+5.1f}%")
            if s.get("roi_at_kickoff_ci"):
                lo, hi = s["roi_at_kickoff_ci"]
                txt += f" ({100 * lo:+.1f}..{100 * hi:+.1f})"
        if s.get("settled"):
            txt += f"  | {s['wins']}-{s['settled'] - s['wins']} real ROI {100 * s['realized_roi']:+.1f}%"
        print(txt)

    print(f"+EV PAPER TEST - source: {source}  (no orders; Kalshi results settled this run: {settled_now})")
    print("CLV = kickoff fair price - price paid. ROI after fees = what that's worth per $1 at the kickoff line.")
    if not rows:
        print("No paper bets yet.")
        return
    games = {r["game"] or r["match_key"] for r in rows}
    line("ALL", rows)
    print(f"{'':34} on {len(games)} distinct games - bets on one game move together, "
          "so this is closer to the real sample size")
    print("\nBy venue / sport / family:")
    groups = {}
    for r in rows:
        groups.setdefault(f"{r['venue']} {r['sport']} {r['family']}", []).append(r)
    for k in sorted(groups):
        line("  " + k, groups[k])
    print("\nBy edge when logged:")
    bands = {}
    for r in rows:
        bands.setdefault(_edge_band(r["entry_edge"]), []).append(r)
    for k in ("1-3%", "3-5%", "5-10%", "10%+"):
        if k in bands:
            line("  " + k, bands[k])
    print("\nFewer than ~30 bets with a kickoff line = too early to call either way.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--source", default=None)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    conn = connect()
    if args.report:
        report(conn, args.source)
        return
    source = args.source or config.EV_PAPER_SOURCE
    log.info("+EV paper test starting: source=%s sports=%s every %ss, min edge %.1f%% (NO orders)",
             source, ",".join(config.EV_PAPER_SPORTS), config.EV_PAPER_POLL_SECONDS,
             100 * config.EV_PAPER_MIN_EDGE)
    next_settle = 0.0
    while True:
        t = time.time()
        log.info("cycle: %s (%.0fs)", poll_once(conn, source), time.time() - t)
        if time.time() >= next_settle:
            try:
                log.info("Kalshi paper bets settled: %d", settle_kalshi(conn))
            except Exception as e:  # noqa: BLE001
                log.error("settle pass failed: %s", e)
            next_settle = time.time() + 3600
        if args.once:
            return
        time.sleep(max(0, config.EV_PAPER_POLL_SECONDS - (time.time() - t)))


if __name__ == "__main__":
    main()
