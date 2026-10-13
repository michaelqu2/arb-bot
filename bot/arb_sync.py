"""
Arb-bot section of the bet tracker - added 2026-10-13 (Michael: "also add
another section for arb bot").

The exchange history (bot/account_sync.py) already has every real fill the
bot made, but not which Kalshi fill and which Polymarket fill were the two
legs of ONE arb trade, nor the attempts that never filled. Those live on the
AWS server where the bot runs (CLAUDE.md "Bots moved to an AWS server"):

  - data/arb_bot.db `arb_fills`: one row per trade attempt the executor
    committed to (game_key, kalshi_ref, poly_ref, prices, status:
    complete / naked_kalshi / naked_polymarket / unfilled / both_missed ...)
  - data/arb_attempts_<date>.jsonl: one line per real attempt with the leg
    order used (mode), fills, fill prices, retries, seconds.

This mirrors both into the PC's DB over the same SSH key used to deploy
(read-only - one `python -` run on the server that prints JSON), plus any
attempt logs left on the PC from before the move. P&L is NOT taken from the
server: each trade's legs are matched to the exchange ledger's bot rows for
the same markets (the bot trades a market at most once - commit 8b08d9a), so
the money figures are the exchanges' own.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path

from . import config, db

log = logging.getLogger("arb_bot.arb_sync")

SSH_TARGET = os.getenv("ARB_SERVER_SSH", "ubuntu@18.215.248.16")
SSH_KEY = os.path.expanduser(os.getenv("ARB_SERVER_KEY", "~/.ssh/arb-bot-us-east-1.pem"))

_REMOTE = r'''
import glob, json, sqlite3
c = sqlite3.connect("data/arb_bot.db")
c.row_factory = sqlite3.Row
out = {"fills": [dict(r) for r in c.execute("SELECT * FROM arb_fills")], "attempts": []}
for f in sorted(glob.glob("data/arb_attempts_*.jsonl")):
    for line in open(f):
        try:
            out["attempts"].append(json.loads(line))
        except ValueError:
            pass
print(json.dumps(out))
'''


def _fetch_remote() -> dict:
    cmd = ["ssh", "-i", SSH_KEY, "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", SSH_TARGET,
           "cd ~/arb-bot && .venv/bin/python -"]
    res = subprocess.run(cmd, input=_REMOTE, capture_output=True, text=True, timeout=90)
    if res.returncode != 0:
        raise RuntimeError(f"server unreachable: {res.stderr.strip()[:200]}")
    return json.loads(res.stdout)


def _local_attempts() -> list[dict]:
    out = []
    for f in sorted(glob.glob(str(Path(config.DB_PATH).parent / "arb_attempts_*.jsonl"))):
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


def sync_arb() -> dict:
    data = _fetch_remote()
    trades = [{
        "trade_id": f"server:{r['id']}", "ts": r["ts"], "game_key": r["game_key"], "source": r["source"],
        "kalshi_ref": r["kalshi_ref"], "poly_ref": r["poly_ref"], "leg_1_price": r.get("leg_1_price"),
        "leg_2_price": r.get("leg_2_price"), "size_dollars": r.get("trade_size_dollars"),
        "status": r["status"], "resolved_ts": r.get("resolved_ts"),
    } for r in data["fills"]]
    attempts = []
    for a in data["attempts"] + _local_attempts():
        if not a.get("t") or not a.get("kalshi_ref"):
            continue
        attempts.append({"attempt_id": f"{a['t']:.3f}|{a['kalshi_ref']}", "ts": a["t"],
                         "pair": a.get("pair"), "mode": a.get("mode"), "kalshi_ref": a["kalshi_ref"],
                         "poly_ref": a.get("poly_ref"), "raw": json.dumps(a)})
    db.upsert_arb_rows(trades, attempts)
    db.record_acct_sync("arb_bot", None, f"{len(trades)} trades, {len(attempts)} attempts")
    return {"trades": len(trades), "attempts": len(attempts)}


# --- analysis ---------------------------------------------------------------

_STATUS_LABEL = {
    "complete": "both legs filled", "naked_kalshi": "only Kalshi filled (sold back)",
    "naked_polymarket": "only Polymarket filled (sold back)", "unfilled": "nothing filled",
    "both_missed": "nothing filled", "pm_missed": "nothing filled", "leg_unknown": "state unknown (checked by hand)",
    "pending": "in progress",
}


def _sport(game_key: str) -> str:
    k = (game_key or "").split("|")[0]
    for pre, sport in (("tennis", "Tennis"), ("nfl", "NFL"), ("cfb", "CFB"), ("mlb", "MLB")):
        if k.startswith(pre):
            return sport
    return "Other"


def analyze(ledger_rows: list[dict]) -> dict:
    """Join the mirrored trades/attempts with the exchange ledger's bot rows."""
    bot_rows = {(r["venue"], r["market"]): r for r in ledger_rows if r["origin"] in ("bot", "mixed")}
    trades = []
    claimed = set()  # a market's ledger row is credited to ONE trade only (retries share refs)
    # Which legs a trade's status says actually filled.
    filled_legs = {"complete": ("kalshi", "polymarket_us"), "naked_kalshi": ("kalshi",),
                   "naked_polymarket": ("polymarket_us",), "leg_unknown": ("kalshi", "polymarket_us")}
    for t in sorted(db.list_arb_trades(), key=lambda t: t["ts"]):
        picks = {}
        for venue in filled_legs.get(t["status"], ()):
            key = (venue, t["kalshi_ref"] if venue == "kalshi" else t["poly_ref"])
            if key in bot_rows and key not in claimed:
                claimed.add(key)
                picks[venue] = bot_rows[key]
        k, p = picks.get("kalshi"), picks.get("polymarket_us")
        legs = [x for x in (k, p) if x]
        done = all(x["status"] != "open" for x in legs)
        pnl = (sum(x["pnl"] for x in legs) if legs else 0.0) if done else None
        game = (t["game_key"] or "").split("#")[0]
        parts = game.split("|")
        label = " · ".join(parts[2:]) if len(parts) > 2 else game
        trades.append({**t, "label": label,
                       "kind": (game.split("|")[0] if game else ""), "sport": _sport(game),
                       "outcome": _STATUS_LABEL.get(t["status"], t["status"]),
                       "kalshi_leg": k, "poly_leg": p, "pnl": pnl,
                       "open": bool(legs) and not done, "leadlag": "#ll" in (t["game_key"] or "")})
    trades.sort(key=lambda t: t["ts"], reverse=True)

    attempts = [json.loads(a["raw"]) for a in db.list_arb_attempts()]
    by_mode = defaultdict(list)
    for a in attempts:
        by_mode[a.get("mode") or "early (not logged)"].append(a)
    modes = []
    for mode, xs in sorted(by_mode.items()):
        kf = sum((a.get("kalshi_filled") or 0) > 0 for a in xs)
        pf = sum((a.get("poly_filled") or 0) > 0 for a in xs)
        both = sum((a.get("kalshi_filled") or 0) > 0 and (a.get("poly_filled") or 0) > 0 for a in xs)
        secs = [a["seconds"] for a in xs if a.get("seconds") is not None]
        modes.append({"mode": mode, "attempts": len(xs), "kalshi_fill_rate": kf / len(xs),
                      "poly_fill_rate": pf / len(xs), "both_rate": both / len(xs),
                      "avg_seconds": sum(secs) / len(secs) if secs else None})

    status = Counter(t["outcome"] for t in trades)
    finished = [t for t in trades if t["pnl"] is not None]
    bot_ledger = [r for r in ledger_rows if r["origin"] == "bot" and r["status"] != "open"]
    one_leg = [t for t in finished if t["status"] in ("naked_kalshi", "naked_polymarket")]
    return {
        "trades": trades,
        "attempts": len(attempts),
        "by_mode": modes,
        "by_outcome": [{"outcome": k, "trades": v} for k, v in status.most_common()],
        "both_filled": sum(t["status"] == "complete" for t in trades),
        "one_leg": sum(t["status"] in ("naked_kalshi", "naked_polymarket") for t in trades),
        "nothing": sum(t["status"] in ("unfilled", "both_missed", "pm_missed") for t in trades),
        "trade_pnl": sum(t["pnl"] for t in finished),
        "sell_back_cost": sum(t["pnl"] for t in one_leg),
        "avg_sell_back_cost": (sum(t["pnl"] for t in one_leg) / len(one_leg)) if one_leg else None,
        "bot_ledger_pnl": sum(r["pnl"] for r in bot_ledger),
        "bot_ledger_bets": len(bot_ledger),
        "first_ts": min((t["ts"] for t in trades), default=None),
        "last_sync": next((s for s in db.list_acct_sync_state() if s["venue"] == "arb_bot"), None),
    }
