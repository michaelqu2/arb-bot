"""
Underdog line-movement CLV - added 2026-10-13 (Michael: "i want to have
really good clv analysis for every underdog ones").

Found while checking Underdog's API (2026-10-13): when Underdog changes a
pick's odds it CLOSES that line instance and opens a new one, and an entry
keeps the line it was picked on - so each leg's stored price is the price AT
PICK TIME (e.g. Martin Necas Lower 2.5 Shots picked at -121 while the board
showed Lower -139 a few hours later). The full board, GET /v1/over_under_lines
(~6,000 lines, both sides' prices on each), shows where the same player/stat
(over_under_id) stands now.

So this module snapshots, for every leg of every OPEN entry, the board line
for its over_under_id: every sync, and every few minutes as the game's start
approaches (bot/dashboard.py's loop calls `snapshot_if_due`). The last
snapshot before the game starts is that leg's close:

  same line value at close -> price CLV:
      p_pick  = (1/your pick decimal) / close overround
      p_close = (1/your side's close decimal) / close overround
      clv     = p_close - p_pick   (+ = the market moved toward your pick)
    The margin is removed with the close's REAL two-sided overround (both
    sides are on the board) - the pick-time other side isn't stored, so the
    same overround is used for the pick price.
  line moved (e.g. 22.5 -> 23.5) -> `line_move`, signed in your favour
      (Higher: close line - your line; Lower: your line - close line).

Legs settled before snapshotting began have no close here (bot/underdog_clv.py's
Kalshi check is all they can get) - reported as such, never guessed.
"""

from __future__ import annotations

import json
import logging
import time

from . import devig, db, underdog_sync as ud

log = logging.getLogger("arb_bot.underdog_lines")

# Snapshot every FAST_S while any open leg starts within SOON_S; the regular
# sync covers everything else. Also keeps snapshotting a few minutes past the
# start in case the clock or the schedule is slightly off (only snapshots at
# or before the start count as the close).
SOON_S = 75 * 60
FAST_S = 4 * 60
# In the last FINAL_S before a start, snapshot every FINAL_EVERY_S so the
# kickoff line is at most a minute old (2026-11-26: lines move late).
FINAL_S = 15 * 60
FINAL_EVERY_S = 60
_last_snapshot = 0.0
_seen_entries: set[str] = set()


def _open_legs() -> list[dict]:
    legs = []
    for e in db.list_ud_entries():
        if e["state"] != "active":
            continue
        for i, leg in enumerate(json.loads(e["legs_json"] or "[]")):
            if leg.get("ou_id"):
                legs.append({**leg, "entry_id": e["entry_id"], "leg_idx": i})
    return legs


def _price(opts: list[dict], choice: str) -> float | None:
    for o in opts or []:
        if o.get("choice") == choice:
            try:
                return float(o["decimal_price"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def snapshot() -> dict:
    """Record the board line for every open leg's over_under_id."""
    global _last_snapshot
    legs = _open_legs()
    if not legs:
        return {"legs": 0, "stored": 0}
    pin = None
    try:  # Pinnacle (sharp book) props for the same legs, on the same schedule
        from . import pinnacle_props
        pin = pinnacle_props.snapshot(legs)
    except Exception as e:  # noqa: BLE001 - never blocks the Underdog snapshot
        log.warning("Pinnacle snapshot failed: %s", str(e)[:200])
    board = _board()
    want = {leg["ou_id"] for leg in legs}
    now = time.time()
    rows = []
    for line in board.get("over_under_lines") or []:
        if line.get("over_under_id") not in want:
            continue
        rows.append({"ts": now, "ou_id": line["over_under_id"], "line_id": line.get("id"),
                     "line_type": line.get("line_type"), "stat_value": ud._float(line.get("stat_value")),
                     "status": line.get("status"),
                     "higher_dec": _price(line.get("options"), "higher"),
                     "lower_dec": _price(line.get("options"), "lower")})
    db.store_ud_line_snaps(rows)
    _last_snapshot = now
    return {"legs": len(legs), "stored": len(rows),
            "not_on_board": len(want - {r["ou_id"] for r in rows}), "pinnacle": pin}


def _board() -> dict:
    """The board, with the login when there is one; without it (2026-12-05: the login lasts ~10 min and renewing it is
    refused, so this failed every 30 s and the round's Pinnacle game snapshots were skipped too) the same public board the
    pick'em screener reads (bot/pickem_board.py: your account's own-price board + the standard board, no login)."""
    try:
        session = ud._session()
        params = {**ud._DEFAULT_PARAMS, **(session.get("params") or {})}
        return ud._get("/v1/over_under_lines", params, session)
    except ud.UnderdogAuthError:
        from . import pickem_board
        lines: list = []
        for params in (None, pickem_board.std_params):
            board, _ = pickem_board.fetch_board(None, params)
            lines += (board or {}).get("over_under_lines") or []
        return {"over_under_lines": lines}


def due(legs: list[dict], now: float, last: float, seen: set[str]) -> bool:
    """Pure: snapshot now? Yes for a newly seen open entry (records the board
    right after the pick), every FINAL_EVERY_S when a leg starts within
    FINAL_S, every FAST_S when one starts within SOON_S."""
    if any(leg["entry_id"] not in seen for leg in legs):
        return True
    gaps = [leg["scheduled_ts"] - now for leg in legs if leg.get("scheduled_ts")]
    if any(-10 * 60 < g < FINAL_S for g in gaps):
        return now - last >= FINAL_EVERY_S
    if any(-10 * 60 < g < SOON_S for g in gaps):
        return now - last >= FAST_S
    return False


def snapshot_if_due() -> dict | None:
    """Called every ~30s by the dashboard."""
    legs = _open_legs()
    if not legs or not due(legs, time.time(), _last_snapshot, _seen_entries):
        return None
    out = snapshot()
    _seen_entries.update(leg["entry_id"] for leg in legs)
    return out


def leg_close(leg: dict, snaps: list[dict], created_ts: float) -> dict:
    """Pure: this leg's Underdog close and CLV from its board snapshots."""
    start = leg.get("scheduled_ts")
    mine = [s for s in snaps if s["ou_id"] == leg.get("ou_id")]
    if not start or not mine:
        return {"ud_status": "no_snapshots"}
    before = [s for s in mine if created_ts <= s["ts"] <= start]
    if not before:
        return {"ud_status": "no_close_snapshot"}
    last_ts = max(s["ts"] for s in before)
    at_close = [s for s in before if s["ts"] == last_ts]
    # Prefer the board line at the SAME value as the pick, then the balanced one.
    same = [s for s in at_close if s["stat_value"] is not None and leg.get("line") is not None
            and abs(s["stat_value"] - leg["line"]) < 1e-9]
    close = (same or [s for s in at_close if s["line_type"] == "balanced"] or at_close)[0]
    # Final only once the game has started; before that the latest snapshot
    # is "CLV so far", not a close.
    out = {"ud_status": "ok", "close_ts": close["ts"], "close_min_before": (start - close["ts"]) / 60,
           "close_line": close["stat_value"], "close_final": time.time() >= start}
    side, other = ("higher_dec", "lower_dec") if leg.get("choice") == "higher" else ("lower_dec", "higher_dec")
    if not same:
        if close["stat_value"] is None or leg.get("line") is None:
            return {**out, "ud_status": "line_missing"}
        move = close["stat_value"] - leg["line"]
        out.update({"ud_status": "line_moved", "line_move": move if leg.get("choice") == "higher" else -move})
        # Your side's devigged price at the NEW number (bot/line_shift.py
        # estimates the price at yours from it).
        d_side, d_other = close.get(side), close.get(other)
        if d_side:
            out["p_close_at_line"] = (devig.power_two_way(1 / d_side, 1 / d_other) if d_other
                                      else (1 / d_side) / ud.UD_OVERROUND)
        return out
    dec_side, dec_other, dec_pick = close.get(side), close.get(other), leg.get("decimal_price")
    if not dec_side or not dec_pick:
        return {**out, "ud_status": "no_price"}
    # The close's real two-sided margin; a one-sided board line falls back
    # to Underdog's standard -112/-112 margin.
    overround = (1 / dec_side + 1 / dec_other) if dec_other else ud.UD_OVERROUND
    # Power method (bot/devig.py): the exponent that clears the close's
    # two-sided margin is applied to the pick's price too. One-sided board
    # lines fall back to Underdog's standard margin, scaled.
    k = devig.power_exponent(1 / dec_side, 1 / dec_other) if dec_other else None
    if k and 1 / dec_pick < 1:
        p_close, p_pick = (1 / dec_side) ** k, (1 / dec_pick) ** k
    else:
        p_close, p_pick = (1 / dec_side) / overround, (1 / dec_pick) / overround
    out.update({"p_close": p_close, "p_pick": p_pick, "ud_clv": p_close - p_pick,
                "close_dec": dec_side, "line_move": 0.0, "overround": overround})
    return out


def attach(rows: list[dict]) -> None:
    """Adds Underdog line CLV to every leg of the Underdog ledger rows."""
    snaps = db.list_ud_line_snaps()
    for r in rows:
        if r.get("venue") != ud.UNDERDOG:
            continue
        for leg in r.get("legs") or []:
            leg.update(leg_close(leg, snaps, r["first_ts"]))
