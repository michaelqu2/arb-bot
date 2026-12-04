"""Open questions page (/questions): one card per decision we're waiting on, with its running result over time,
how far it is from enough data, and a plain status (2026-12-03, Michael: "build the open questions page").
Read-only: it reads what the recorders already store (pick test, resting-order paper test) and changes nothing.

Each running line is the result of every pick/fill up to that time, with its 95% range counted over GAMES (props of
one game win or lose together). Status: too early (under the minimum), holding up (range above 0), failing (range
below 0), unclear otherwise. The decision sizes were set before looking at these charts and stay fixed.
"""
from __future__ import annotations

import collections
import json
import os
import sqlite3
import time

from . import bet_test as bt
from . import pick_test as pt
from . import rest_paper as rp
from .move_lab import cluster

MAX_POINTS = 60


def running(items: list[tuple]) -> list[dict]:
    """items = (t, game, profit, cost). Running result per $1 with its range over games, at up to MAX_POINTS
    evenly spaced points. Pure."""
    items = sorted(items, key=lambda x: x[0])
    if not items:
        return []
    step = max(1, -(-len(items) // MAX_POINTS))
    out = []
    for i in range(step - 1, len(items), step):
        c = cluster([(g, p, w) for _, g, p, w in items[:i + 1]])
        out.append({"t": items[i][0], "n": i + 1, "games": len({g for _, g, _, _ in items[:i + 1]}), "m": c[0], "lo": c[1], "hi": c[2]})
    if out[-1]["n"] != len(items):
        c = cluster([(g, p, w) for _, g, p, w in items])
        out.append({"t": items[-1][0], "n": len(items), "games": len({g for _, g, _, _ in items}), "m": c[0], "lo": c[1], "hi": c[2]})
    return out


def status(last: dict | None, n: int, need_min: int) -> str:
    if not last or n < need_min or last["lo"] is None:
        return "early"
    if last["lo"] > 0:
        return "holding"
    if last["hi"] < 0:
        return "failing"
    return "unclear"


def _picks() -> list[dict]:
    with bt._lock:
        rows = [dict(r) for r in pt.conn().execute("SELECT * FROM picks WHERE run=? ORDER BY ts", (bt.current_run(),))]
    for r in rows:
        r["mk"] = json.loads(r.pop("marks") or "{}")
        try:
            r["d"] = {"books": (json.loads(r.pop("detail") or "{}") or {}).get("books") or {}}
        except ValueError:
            r["d"] = {}
    return rows


def _pick_series(ps: list[dict]) -> tuple[list, list, int, int, int]:
    """(kickoff-price series, result series, judged, graded, games) for one pick group. Pure."""
    b = [p for p in ps if not pt.gone(p)]
    clv = [(p["start"], p["event_id"], p["close_p"] * p["mult"] / p["be"] - 1, 1.0) for p in b if pt._close_ok(p)]
    res = [(p["start"], p["event_id"], (p["mult"] / p["be"] if p["result"] == "win" else 0) - 1, 1.0) for p in b if p["result"] in ("win", "loss")]
    return running(clv), running(res), len(clv), len(res), len({p["event_id"] for p in b if p["result"] in ("win", "loss")})


def underdog_exchange(rows: list[dict]) -> dict:
    S = {s[0]: s[3] for s in pt.STRATEGIES}
    A = [r for r in rows if r["app"] == "underdog_std"]
    clv, res, judged, graded, games = _pick_series(bt.pick(A, S["exch"]))
    base_clv, _, _, _, _ = _pick_series(bt.pick(A, S["all"]))
    moved_clv, _, _, _, _ = _pick_series(bt.pick(A, S["moved"]))
    target = 200
    return {"key": "ud_exch", "title": "Underdog entries: a betting exchange agrees",
            "question": "When Novig / ProphetX / Kalshi / Polymarket / Crypto.com at Underdog's exact number also say 2%+, does the pick keep its value to kickoff?",
            "status": status(clv[-1] if clv else None, graded, 100), "progress": {"have": graded, "need": target, "unit": "graded picks"},
            "facts": [("Price moved your way by kickoff", clv[-1] if clv else None, "pct"), ("Result per $1", res[-1] if res else None, "pct")],
            "counts": f"{judged} judged at kickoff, {graded} graded, {games} games",
            "chart": {"label": "Price moved your way by kickoff (running, with 95% range)", "lines": [
                {"name": "Exchange agrees 2%+", "pts": clv, "band": True, "main": True},
                {"name": "Every +EV pick (no filter)", "pts": base_clv},
                {"name": "Books moved, Underdog didn't", "pts": moved_clv}]},
            "chart2": {"label": "Result per $1 (running) - noisier, for reference", "lines": [{"name": "Exchange agrees 2%+", "pts": res, "band": True, "main": True}]},
            "decide": f"At {target} graded: if the range is still above 0, it's a method worth betting small. If it slides into the range of the no-filter line, it was luck."}


def nearby_estimates(rows: list[dict]) -> dict:
    first = {}
    for r in rows:
        if r["app"] in ("underdog", "underdog_std") and r["n_best"] == 0 and r["edge"] is not None and r["result"] in ("win", "loss"):
            first.setdefault((r["app"], r["event_id"], r["odd_id"], r["line"], r["side"]), r)
    R = list(first.values())
    act = running([(p["start"], p["event_id"], (p["mult"] / p["be"] if p["result"] == "win" else 0) - 1, 1.0) for p in R])
    shown = running([(p["start"], p["event_id"], p["edge"], 1.0) for p in R])
    buckets = []
    for lo, hi, name in ((0, .02, "0-2%"), (.02, .05, "2-5%"), (.05, .10, "5-10%"), (.10, 9, "10%+")):
        v = [p for p in R if lo <= p["edge"] < hi]
        if not v:
            continue
        c = cluster([(p["event_id"], (p["mult"] / p["be"] if p["result"] == "win" else 0) - 1, 1.0) for p in v])
        buckets.append({"name": name, "n": len(v), "games": len({p["event_id"] for p in v}), "shown": sum(p["edge"] for p in v) / len(v),
                        "won": sum(p["result"] == "win" for p in v) / len(v), "needed": sum(p["be"] / p["mult"] for p in v) / len(v),
                        "actual": c[0], "lo": c[1], "hi": c[2]})
    small = [p for p in R if p["line"] < 2]
    games = len({p["event_id"] for p in R})
    target = 80
    return {"key": "nearby", "title": "Underdog picks priced from a nearby line",
            "question": "When no book quotes Underdog's exact number and the price is converted from a nearby one, is the +EV % shown real?",
            "status": status(act[-1] if act else None, games, 40), "progress": {"have": games, "need": target, "unit": "games"},
            "facts": [("Actual result per $1", act[-1] if act else None, "pct"), ("+EV shown (average)", shown[-1] if shown else None, "pct")],
            "counts": f"{len(R)} graded picks, {games} games · lines under 2: {len(small)} picks, won {sum(p['result'] == 'win' for p in small)}",
            "chart": {"label": "Actual result vs the +EV shown (running)", "lines": [
                {"name": "Actual result", "pts": act, "band": True, "main": True},
                {"name": "+EV the board showed", "pts": shown}]},
            "table": {"cols": ["Edge shown", "Picks", "Games", "Won / needed", "Shown", "Actual"],
                      "rows": [[b["name"], b["n"], b["games"], f"{100 * b['won']:.0f}% / {100 * b['needed']:.0f}%", b["shown"], (b["actual"], b["lo"], b["hi"])] for b in buckets]},
            "decide": f"At {target} games: if the actual line stays near the shown line (inside its range), the estimates can be trusted for 5-10% edges on lines 2+. "
                      "No kickoff grade is possible here (no book at the number), so results are the only judge."}


def _rest_rows() -> list[dict]:
    if not os.path.exists(rp.DB):
        return []
    c = sqlite3.connect(f"file:{rp.DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM orders WHERE filled > 0")]
    c.close()
    return rows


def _rest_items(rows: list[dict]) -> list[tuple]:
    out = []
    for r in rows:
        if r["result"] not in ("yes", "no"):
            continue
        won = r["result"] == r["side"]
        fee = rp.taker_fee(r["price"]) if (r["strat"] or "").endswith("_take") else rp.maker_fee(r["price"], r["kind"])
        out.append((r["fill_ts"] or r["placed"], r["game"], ((1.0 if won else 0.0) - r["price"] / 100 - fee) * r["filled"], r["price"] / 100 * r["filled"]))
    return out


REST_NAMES = {"fav": "Favourites 90-98c, at the bid", "fav_front": "Favourites 90-98c, 1c above the bid", "fav80": "Favourites 80-89c",
              "coin": "Coin flips 40-60c", "dog": "Long shots 15-35c"}


def resting(rows: list[dict]) -> dict:
    lines, table = [], []
    for s, name in REST_NAMES.items():
        v = [r for r in rows if (r["strat"] or "fav") == s]
        items = _rest_items(v)
        pts = running(items)
        start = [(r["mid_start"] or 0) - r["price"] for r in v if r["phase"] == "pre-game" and r["mid_start"] is not None]
        if pts:
            lines.append({"name": name, "pts": pts, "band": s == "fav", "main": s == "fav"})
        last = pts[-1] if pts else None
        table.append([name, len(v), len({r["game"] for r in v}), len(items), (sum(start) / len(start) / 100) if start else None,
                      (last["m"], last["lo"], last["hi"]) if last else None])
    fav = next((ln for ln in lines if ln.get("main")), None)
    games = fav["pts"][-1]["games"] if fav else 0
    target = 150
    return {"key": "rest", "title": "Resting bids on Kalshi (paper)",
            "question": "Buying at the bid (no fee on props) instead of the ask: do the fills win, or do we only get filled right before the price drops?",
            "status": status(fav["pts"][-1] if fav else None, games, 50), "progress": {"have": games, "need": target, "unit": "games with a settled favourite fill"},
            "facts": [("Favourites at the bid: return per $1", fav["pts"][-1] if fav else None, "pct")],
            "counts": f"{sum(t[3] for t in table)} settled fills across the 5 versions",
            "chart": {"label": "Return per $1 on settled fills (running)", "lines": lines},
            "table": {"cols": ["Version", "Fills", "Games", "Settled", "Price at start vs ours", "Return"], "rows": table, "fmt": ["", "", "", "", "c", "range"]},
            "decide": f"At {target} games: a version whose range is above 0 can be tried with real small resting orders; the rest are dropped. "
                      "Fill counts are optimistic (queue position is estimated), so a real test would still be needed."}


def follow(rows: list[dict]) -> dict:
    allv = []
    if os.path.exists(rp.DB):
        c = sqlite3.connect(f"file:{rp.DB}?mode=ro", uri=True, timeout=30)
        c.row_factory = sqlite3.Row
        allv = [dict(r) for r in c.execute("SELECT * FROM orders WHERE strat LIKE 'follow%'")]
        c.close()
    lines, table = [], []
    for s, name in (("follow_bid", "Join the best bid"), ("follow_front", "1c above the best bid")):
        v = [r for r in allv if r["strat"] == s]
        items = _rest_items([r for r in v if r["filled"] > 0])
        pts = running(items)
        if pts:
            lines.append({"name": name, "pts": pts, "band": s == "follow_bid", "main": s == "follow_bid"})
        after = [json.loads(r["marks"] or "{}").get("300") for r in v if r["filled"] > 0]
        after = [(a - r["price"]) for a, r in zip(after, [r for r in v if r["filled"] > 0]) if a is not None]
        last = pts[-1] if pts else None
        table.append([name, len(v), sum(r["filled"] > 0 for r in v), len(items), (sum(after) / len(after) / 100) if after else None,
                      (last["m"], last["lo"], last["hi"]) if last else None])
    fills = sum(t[2] for t in table)
    target = 60
    return {"key": "follow", "title": "Follow FanDuel's move with a resting Kalshi bid (paper)",
            "question": "FanDuel moved 3+ pts and Kalshi didn't follow: does a resting bid (no fee) catch the move, or only fill when FanDuel was wrong?",
            "status": status(lines[0]["pts"][-1] if lines else None, fills, 30), "progress": {"have": fills, "need": target, "unit": "filled bids"},
            "facts": [("Join the best bid: return per $1", lines[0]["pts"][-1] if lines else None, "pct")],
            "counts": f"{sum(t[1] for t in table)} bids placed, {fills} filled",
            "chart": {"label": "Return per $1 on settled fills (running)", "lines": lines},
            "table": {"cols": ["Version", "Bids", "Filled", "Settled", "Price 5 min after fill vs ours", "Return"], "rows": table, "fmt": ["", "", "", "", "c", "range"]},
            "decide": f"At {target} fills. Context: on 414 past games, buying at the ask was about break-even (+1.2%), and a crude resting-bid check lost (-12%) because fills "
                      "came when FanDuel was wrong. This tests that with real queue position."}


def api() -> dict:
    out, errs = [], []
    rows = _picks()
    rest = _rest_rows()
    for fn, arg in ((underdog_exchange, rows), (nearby_estimates, rows), (resting, rest), (follow, None)):
        try:
            out.append(fn(arg))
        except Exception as e:  # noqa: BLE001 - one broken card shouldn't hide the others
            errs.append(f"{fn.__name__}: {str(e)[:160]}")
    return {"now": time.time(), "questions": out, "errors": errs}
