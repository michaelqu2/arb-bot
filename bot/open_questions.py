"""Open questions page (/questions): one card per decision we're waiting on, with its running result over time,
how far it is from enough data, and a plain status (2026-12-03, Michael: "build the open questions page").
Read-only: it reads what the recorders already store (pick test, resting-order paper test) and changes nothing.

Each running line is the result of every pick/fill up to that time, with its 95% range counted over GAMES (props of
one game win or lose together). Status: too early (under the minimum), holding up (range above 0), failing (range
below 0), unclear otherwise. The decision sizes were set before looking at these charts and stay fixed.

2026-12-04 (Michael: "give more visualization, more option to view and more stuff too"): a time window, a league
filter and Underdog entries vs single picks as options; day-by-day results, every pick'em method side by side, said
vs happened for the nearby-line estimates, the price after a resting fill, and breakdowns by league / before vs
during the game. The status and the decision size always use ALL the data (a filter only changes what is shown).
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


def total(items: list[tuple]) -> dict | None:
    """The whole group as one number with its range. Pure."""
    if not items:
        return None
    c = cluster([(g, p, w) for _, g, p, w in items])
    return {"n": len(items), "games": len({g for _, g, _, _ in items}), "m": c[0], "lo": c[1], "hi": c[2]}


def daily(items: list[tuple]) -> list[dict]:
    """One result per local calendar day (the day of the game). Pure apart from the local time zone."""
    by = collections.defaultdict(list)
    for it in items:
        by[time.strftime("%Y-%m-%d", time.localtime(it[0]))].append(it)
    return [{"day": d, **total(v)} for d, v in sorted(by.items())]


def split(items_of, groups: dict) -> list[dict]:
    """{label: rows} -> [{label, ...total}] for groups with data. Pure."""
    out = []
    for lab, rows in groups.items():
        t = total(items_of(rows))
        if t:
            out.append({"label": lab, **t})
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


def _clv_items(ps):
    return [(p["start"], p["event_id"], p["close_p"] * p["mult"] / p["be"] - 1, 1.0) for p in ps if not pt.gone(p) and pt._close_ok(p)]


def _res_items(ps):
    return [(p["start"], p["event_id"], (p["mult"] / p["be"] if p["result"] == "win" else 0) - 1, 1.0)
            for p in ps if not pt.gone(p) and p["result"] in ("win", "loss")]


def _keep(rows, view, tkey="start", lkey="league"):
    """The rows the page's window / league options show. Pure."""
    now = view.get("now") or time.time()
    out = rows
    if view.get("days"):
        out = [r for r in out if (r[tkey] or 0) >= now - view["days"] * 86400]
    if view.get("league"):
        out = [r for r in out if r[lkey] == view["league"]]
    return out


def underdog_exchange(rows: list[dict], view: dict) -> dict:
    app = view.get("ud") or "underdog_std"
    S = {s[0]: s for s in pt.STRATEGIES}
    A_all = [r for r in rows if r["app"] == app]
    A = _keep(A_all, view)
    full = bt.pick(A_all, S["exch"][3])
    ex = bt.pick(A, S["exch"][3])
    clv, res = _clv_items(ex), _res_items(ex)
    graded_all = len(_res_items(full))
    target = 200
    forest = []
    for k, name, _text, fn in S.values():
        ps = bt.pick(A, fn)
        t, r = total(_clv_items(ps)), total(_res_items(ps))
        if t or r:
            forest.append({"key": k, "label": name, "clv": t, "res": r, "main": k == "exch"})
    forest.sort(key=lambda x: -(x["clv"]["m"] if x["clv"] else -9))
    lg = collections.defaultdict(list)
    for p in ex:
        lg[p["league"]].append(p)
    by_league = [{"label": k, "clv": total(_clv_items(v)), "res": total(_res_items(v))} for k, v in sorted(lg.items())]
    ent = app == "underdog_std"
    return {"key": "ud_exch", "title": f"Underdog {'entries' if ent else 'single picks'}: a betting exchange agrees",
            "question": "When Novig / ProphetX / Kalshi / Polymarket / Crypto.com at Underdog's exact number also say 2%+, does the pick keep its value to kickoff?",
            "status": status(running(_clv_items(full))[-1] if _clv_items(full) else None, graded_all, 100),
            "progress": {"have": graded_all, "need": target, "unit": "graded picks"},
            "facts": [("Price moved your way by kickoff", running(clv)[-1] if clv else None), ("Result per $1", running(res)[-1] if res else None)],
            "counts": f"{len(clv)} judged at kickoff, {len(res)} graded, {len({g for _, g, _, _ in res})} games in this view",
            "chart": {"label": "Price moved your way by kickoff (running, with 95% range)", "lines": [
                {"name": "Exchange agrees 2%+", "pts": running(clv), "band": True, "main": True},
                {"name": "Every +EV pick (no filter)", "pts": running(_clv_items(bt.pick(A, S["all"][3])))},
                {"name": "Books moved, Underdog didn't", "pts": running(_clv_items(bt.pick(A, S["moved"][3])))}]},
            "chart2": {"label": "Result per $1 (running) - noisier, for reference", "lines": [{"name": "Exchange agrees 2%+", "pts": running(res), "band": True, "main": True}]},
            "daily": {"label": "Day by day (games played that day)", "series": [
                {"name": "Price moved by kickoff", "pts": daily(clv)}, {"name": "Result", "pts": daily(res)}]},
            "forest": {"label": f"Every method side by side - price moved by kickoff ({'entries' if ent else 'single picks'})",
                       "note": "Ranked by the middle number. With this many methods one will look best by chance; trust only a range clear of 0 at the decision size.",
                       "rows": forest},
            "breakdowns": [{"label": "By league (exchange agrees)", "cols": ["Price moved", "Judged", "Result", "Graded"],
                            "rows": [[b["label"], b["clv"], b["clv"]["n"] if b["clv"] else 0, b["res"], b["res"]["n"] if b["res"] else 0] for b in by_league]}],
            "decide": f"At {target} graded: if the range is still above 0, it's a method worth betting small. If it slides into the range of the no-filter line, it was luck."}


def nearby_estimates(rows: list[dict], view: dict) -> dict:
    def firsts(rs):
        first = {}
        for r in rs:
            if r["app"] in ("underdog", "underdog_std") and r["n_best"] == 0 and r["edge"] is not None and r["result"] in ("win", "loss"):
                first.setdefault((r["app"], r["event_id"], r["odd_id"], r["line"], r["side"]), r)
        return list(first.values())
    res_of = lambda v: [(p["start"], p["event_id"], (p["mult"] / p["be"] if p["result"] == "win" else 0) - 1, 1.0) for p in v]  # noqa: E731
    R_all, R = firsts(rows), firsts(_keep(rows, view))
    act = res_of(R)
    shown = [(p["start"], p["event_id"], p["edge"], 1.0) for p in R]
    buckets = []
    for lo, hi, name in ((0, .02, "0-2%"), (.02, .05, "2-5%"), (.05, .10, "5-10%"), (.10, 9, "10%+")):
        v = [p for p in R if lo <= p["edge"] < hi]
        if v:
            t = total(res_of(v))
            buckets.append({"name": name, "n": len(v), "games": t["games"], "shown": sum(p["edge"] for p in v) / len(v),
                            "won": sum(p["result"] == "win" for p in v) / len(v), "needed": sum(p["be"] / p["mult"] for p in v) / len(v),
                            "actual": t["m"], "lo": t["lo"], "hi": t["hi"]})
    games_all = len({p["event_id"] for p in R_all})
    target = 80
    groups_line = {"Line under 2": [p for p in R if p["line"] < 2], "Line 2 to 6": [p for p in R if 2 <= p["line"] < 6], "Line 6+": [p for p in R if p["line"] >= 6]}
    groups_app = {"Entries (standard)": [p for p in R if p["app"] == "underdog_std"], "Single picks": [p for p in R if p["app"] == "underdog"]}
    lg = collections.defaultdict(list)
    for p in R:
        lg[p["league"]].append(p)
    bd = lambda d: [[b["label"], b, b["n"], b["games"]] for b in split(res_of, d)]  # noqa: E731
    all_last = running(res_of(R_all))
    return {"key": "nearby", "title": "Underdog picks priced from a nearby line",
            "question": "When no book quotes Underdog's exact number and the price is converted from a nearby one, is the +EV % shown real?",
            "status": status(all_last[-1] if all_last else None, games_all, 40), "progress": {"have": games_all, "need": target, "unit": "games"},
            "facts": [("Actual result per $1", running(act)[-1] if act else None), ("+EV shown (average)", running(shown)[-1] if shown else None)],
            "counts": f"{len(R)} graded picks, {len({p['event_id'] for p in R})} games in this view",
            "chart": {"label": "Actual result vs the +EV shown (running)", "lines": [
                {"name": "Actual result", "pts": running(act), "band": True, "main": True},
                {"name": "+EV the board showed", "pts": running(shown)}]},
            "daily": {"label": "Day by day: actual result", "series": [{"name": "Actual result", "pts": daily(act)}]},
            "calib": {"label": "Said vs happened, by the edge shown", "note": "Each dot = one edge group: the +EV shown (across) vs the real return (up), with its range. On the diagonal = the shown number was right.",
                      "pts": buckets},
            "table": {"cols": ["Edge shown", "Picks", "Games", "Won / needed", "Shown", "Actual"],
                      "rows": [[b["name"], b["n"], b["games"], f"{100 * b['won']:.0f}% / {100 * b['needed']:.0f}%", b["shown"], (b["actual"], b["lo"], b["hi"])] for b in buckets]},
            "breakdowns": [{"label": "By line size", "cols": ["Result", "Picks", "Games"], "rows": bd(groups_line)},
                           {"label": "Entries vs single picks", "cols": ["Result", "Picks", "Games"], "rows": bd(groups_app)},
                           {"label": "By league", "cols": ["Result", "Picks", "Games"], "rows": bd(dict(sorted(lg.items())))}],
            "decide": f"At {target} games: if the actual line stays near the shown line (inside its range), the estimates can be trusted for 5-10% edges on lines 2+. "
                      "No kickoff grade is possible here (no book at the number), so results are the only judge."}


def _rest_rows(where: str = "filled > 0") -> list[dict]:
    if not os.path.exists(rp.DB):
        return []
    c = sqlite3.connect(f"file:{rp.DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute(f"SELECT * FROM orders WHERE {where}")]
    c.close()
    return rows


def _rest_items(rows: list[dict]) -> list[tuple]:
    out = []
    for r in rows:
        if r["result"] not in ("yes", "no") or not r["filled"]:
            continue
        won = r["result"] == r["side"]
        fee = rp.taker_fee(r["price"]) if (r["strat"] or "").endswith("_take") else rp.maker_fee(r["price"], r["kind"])
        out.append((r["fill_ts"] or r["placed"], r["game"], ((1.0 if won else 0.0) - r["price"] / 100 - fee) * r["filled"], r["price"] / 100 * r["filled"]))
    return out


def _markouts(v: list[dict]) -> dict:
    """Average price after the fill minus our price, cents, at +10 s / +60 s / +5 min / the start. Pure."""
    out = {}
    for k in ("10", "60", "300", "start"):
        xs = []
        for r in v:
            m = (json.loads(r["marks"] or "{}") or {}).get(k) if k != "start" else r["mid_start"]
            if m is not None:
                xs.append(m - r["price"])
        out[k] = sum(xs) / len(xs) / 100 if xs else None
    return out


REST_NAMES = {"fav": "Favourites 90-98c, at the bid", "fav_front": "Favourites 90-98c, 1c above the bid", "fav80": "Favourites 80-89c",
              "coin": "Coin flips 40-60c", "dog": "Long shots 15-35c"}


def resting(rows: list[dict], view: dict) -> dict:
    vrows = _keep(rows, view, "start", "lg")
    lines, table, marks, phase_rows, league_rows = [], [], [], [], []
    for s, name in REST_NAMES.items():
        v = [r for r in vrows if (r["strat"] or "fav") == s]
        items = _rest_items(v)
        pts = running(items)
        if pts:
            lines.append({"name": name, "pts": pts, "band": s == "fav", "main": s == "fav"})
        mk = _markouts(v)
        marks.append({"name": name, **mk})
        last = pts[-1] if pts else None
        table.append([name, len(v), len({r["game"] for r in v}), len(items), mk["start"], (last["m"], last["lo"], last["hi"]) if last else None])
        for ph in ("pre-game", "in-game"):
            t = total(_rest_items([r for r in v if r["phase"] == ph]))
            phase_rows.append([f"{name} · {ph}", t, t["n"] if t else 0, t["games"] if t else 0])
        if s == "fav":
            lg = collections.defaultdict(list)
            for r in v:
                lg[r["lg"]].append(r)
            for k, vv in sorted(lg.items()):
                t = total(_rest_items(vv))
                if t:
                    league_rows.append([k, t, t["n"], t["games"]])
    fav_all = running(_rest_items([r for r in rows if (r["strat"] or "fav") == "fav"]))
    fav = next((ln for ln in lines if ln.get("main")), None)
    games_all = fav_all[-1]["games"] if fav_all else 0
    target = 150
    fav_items = _rest_items([r for r in vrows if (r["strat"] or "fav") == "fav"])
    return {"key": "rest", "title": "Resting bids on Kalshi (paper)",
            "question": "Buying at the bid (no fee on props) instead of the ask: do the fills win, or do we only get filled right before the price drops?",
            "status": status(fav_all[-1] if fav_all else None, games_all, 50), "progress": {"have": games_all, "need": target, "unit": "games with a settled favourite fill"},
            "facts": [("Favourites at the bid: return per $1", fav["pts"][-1] if fav else None)],
            "counts": f"{sum(t[3] for t in table):,} settled fills across the 5 versions in this view",
            "chart": {"label": "Return per $1 on settled fills (running)", "lines": lines},
            "daily": {"label": "Day by day: favourites at the bid", "series": [{"name": "Return", "pts": daily(fav_items)}]},
            "markouts": {"label": "Price after the fill vs what we paid (cents; + = it went up, good for us)",
                         "note": "Getting filled just before the price drops shows here as a line going below 0.", "rows": marks},
            "table": {"cols": ["Version", "Fills", "Games", "Settled", "Price at start vs ours", "Return"], "rows": table, "fmt": ["", "", "", "", "c", "range"]},
            "breakdowns": [{"label": "Before vs during the game", "cols": ["Return", "Settled", "Games"], "rows": phase_rows},
                           {"label": "Favourites at the bid, by league", "cols": ["Return", "Settled", "Games"], "rows": league_rows}],
            "decide": f"At {target} games: a version whose range is above 0 can be tried with real small resting orders; the rest are dropped. "
                      "Fill counts are optimistic (queue position is estimated), so a real test would still be needed."}


def follow(_rows, view: dict) -> dict:
    allv = _rest_rows("strat LIKE 'follow%'")
    vv = _keep(allv, view, "start", "lg")
    lines, table, marks = [], [], []
    for s, name in (("follow_bid", "Join the best bid"), ("follow_front", "1c above the best bid")):
        v = [r for r in vv if r["strat"] == s]
        f = [r for r in v if r["filled"] > 0]
        items = _rest_items(f)
        pts = running(items)
        if pts:
            lines.append({"name": name, "pts": pts, "band": s == "follow_bid", "main": s == "follow_bid"})
        mk = _markouts(f)
        marks.append({"name": name, **mk})
        last = pts[-1] if pts else None
        table.append([name, len(v), len(f), len(items), mk["300"], (last["m"], last["lo"], last["hi"]) if last else None])
    fills_all = sum(1 for r in allv if r["filled"] > 0)
    reasons = collections.Counter((r["reason"] or r["status"]) for r in vv)
    target = 60
    first = running(_rest_items([r for r in allv if r["strat"] == "follow_bid" and r["filled"] > 0]))
    return {"key": "follow", "title": "Follow FanDuel's move with a resting Kalshi bid (paper)",
            "question": "FanDuel moved 3+ pts and Kalshi didn't follow: does a resting bid (no fee) catch the move, or only fill when FanDuel was wrong?",
            "status": status(first[-1] if first else None, fills_all, 30), "progress": {"have": fills_all, "need": target, "unit": "filled bids"},
            "facts": [("Join the best bid: return per $1", lines[0]["pts"][-1] if lines else None)],
            "counts": f"{len(vv)} bids placed, {sum(r['filled'] > 0 for r in vv)} filled in this view · how they ended: "
                      + ", ".join(f"{k} {n}" for k, n in reasons.most_common()),
            "chart": {"label": "Return per $1 on settled fills (running)", "lines": lines},
            "markouts": {"label": "Price after the fill vs what we paid (cents)", "rows": marks},
            "table": {"cols": ["Version", "Bids", "Filled", "Settled", "Price 5 min after fill vs ours", "Return"], "rows": table, "fmt": ["", "", "", "", "c", "range"]},
            "decide": f"At {target} fills. Context: on 414 past games, buying at the ask was about break-even (+1.2%), and a crude resting-bid check lost (-12%) because fills "
                      "came when FanDuel was wrong. This tests that with real queue position."}


def _combo_items(rows: list[dict]) -> list[tuple]:
    """Settled combos as (t, game, profit, cost) AFTER the estimated combo fee (bot/combo_watch.combo_fee). Pure."""
    from . import combo_watch as cw
    out = []
    for r in rows:
        if r["result"] not in ("yes", "no"):
            continue
        cost = r["fill_price"] + cw.combo_fee(r["fill_price"])
        out.append(((r["settled_ts"] or r["ts"]), r["first_game"], (1.0 if r["result"] == "yes" else 0.0) - cost, cost))
    return out


def combo_registered(_rows, view: dict) -> dict:
    """The registered combo pattern (bot/combo_watch.registered), judged only on combos from REG_TS on."""
    from . import combo_watch as cw
    c = sqlite3.connect(f"file:{cw.DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM rfq WHERE fill_price IS NOT NULL AND ts >= ?", (cw.REG_TS,))]
    c.close()
    reg = [r for r in rows if cw.registered(r)]
    done = [r for r in reg if r["result"] in ("yes", "no")]
    items = _combo_items(done)
    base = _combo_items([r for r in rows if r["result"] in ("yes", "no")])
    games = len({r["first_game"] for r in done})
    pts = running(items)
    return {"key": "combo_reg", "title": "Combos: legs from different games, fairly priced (registered test)",
            "question": "Registered Dec 4 before any of its data: buying combos whose legs are all from different games, priced within 0.95-1.10x the legs' "
                        "prices multiplied, every leg's own gap 4c or less. Does the buyer come out ahead?",
            "status": status(pts[-1] if pts else None, games, 50), "progress": {"have": games, "need": cw.REG_GAMES, "unit": "games"},
            "facts": [("Buyer's return per $1, after fee", pts[-1] if pts else None)],
            "counts": f"{len(reg)} matching combos traded since registration, {len(done)} settled",
            "chart": {"label": "Buyer's return per $1 after the estimated fee (running)", "lines": [
                {"name": "Registered pattern", "pts": pts, "band": True, "main": True},
                {"name": "Every combo since registration", "pts": running(base)}]},
            "daily": {"label": "Day by day: buyer's return", "series": [{"name": "Registered pattern", "pts": daily(items)}]},
            "decide": f"At {cw.REG_GAMES} games: a range clear of 0 means the pattern is real. Anything else, combos are dropped as a buying strategy. "
                      "Judged on new combos only, so it can't be fished out of old data."}


def combo_batch4(_rows, view: dict) -> dict:
    """Registered batch 4 (bot/combo_watch.REG4, 2026-12-08): six buying categories and one selling one, judged only
    on combos from REG4_TS on."""
    from . import combo_watch as cw
    c = sqlite3.connect(f"file:{cw.DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM rfq WHERE fill_price IS NOT NULL AND ts >= ?", (cw.REG4_TS,))]
    c.close()
    by = cw.reg4_rows(rows)
    trs, lines, worst = [], [], 0.0
    for k, label, side, _ in cw.REG4:
        v = [r for r in by[k] if r["result"] in ("yes", "no")]
        items = _combo_items(v) if side == "buyer" else cw.seller_items(v, 1.0)
        pts = running(items)
        last = pts[-1] if pts else None
        need = cw.REG4_GAMES.get(k, cw.REG_GAMES)
        games = len({r["first_game"] for r in v})
        worst = max(worst, games / need)
        trs.append([label, len(by[k]), len(v), f"{games} of {need}", last])
        lines.append({"name": label, "pts": pts})
    return {"key": "combo_batch4", "title": "Combo categories registered Dec 8 (7 tests)",
            "question": "From a search of 52,000 settled combos (rules kept only if positive in both halves of the data): six kinds of "
                        "combos to BUY, and selling NFL same-game combos at Kalshi's leg prices multiplied (the only clearly positive "
                        "result: +4.1% per $ held, +-2.5%). Do they hold on new combos?",
            "status": "early" if worst < 1 else "check", "progress": {"have": round(worst * 100), "need": 100, "unit": "% of games needed (furthest test)"},
            "facts": [], "counts": f"{len(rows)} traded combos since registration",
            "table": {"cols": ["Test", "Traded", "Settled", "Games", "Return (95% range)"], "rows": trs},
            "chart": {"label": "Return per $1 (buyer) or per $ held (seller), running", "lines": lines},
            "decide": "Each at its own game count (100; NFL selling 40): a range clear of 0 means real. Judged on new combos only."}


def _fill_facts(reg: list, cw) -> list:
    """Test 2 diagnostic (2026-12-04): each leg's price at the FILL, not just at the request. Same rule, same rows."""
    f = [r for r in reg if r.get("fill_mid")]
    if not f:
        return []
    st = [r for r in f if r["fill_mid"] / r["fill_price"] - 1 >= cw.REG2_EDGE]
    pts = running(_combo_items(st))
    n = len(f)
    gap = sum(r["indep_mid"] / r["fill_price"] - 1 for r in f) / n, sum(r["fill_mid"] / r["fill_price"] - 1 for r in f) / n
    return [("Below fair at the request (avg)", {"m": gap[0], "lo": None, "hi": None, "n": n}),
            ("Below fair at the fill, legs re-priced (avg)", {"m": gap[1], "lo": None, "hi": None, "n": n}),
            (f"Still {100 * cw.REG2_EDGE:.0f}%+ below at the fill ({len(st)} of {n}): buyer's return", pts[-1] if pts else None)]


def combo_registered_ev(_rows, view: dict) -> dict:
    """Registered test 2: combos priced 3%+ below the legs' Kalshi prices multiplied, legs from different games."""
    from . import combo_watch as cw
    c = sqlite3.connect(f"file:{cw.DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM rfq WHERE fill_price IS NOT NULL AND ts >= ?", (cw.REG2_TS,))]
    c.close()
    it = _combo_items
    reg = [r for r in rows if cw.registered_ev(r)]
    items = it(reg)
    games = len({g for _, g, _, _ in items})
    pts = running(items)
    over = [r for r in rows if not r["same_game"] and r["indep_mid"] and r["indep_mid"] / r["fill_price"] - 1 <= -0.10]
    return {"key": "combo_ev", "title": "Combos priced below fair: legs from different games (registered test)",
            "question": f"Registered Dec 4 before any of its data: buying combos priced {100 * cw.REG2_EDGE:.0f}%+ below their legs' own Kalshi prices multiplied "
                        "(legs from different games, so that product is the fair price; every leg's gap 4c or less). Does the buyer come out ahead?",
            "status": status(pts[-1] if pts else None, games, 50), "progress": {"have": games, "need": cw.REG_GAMES, "unit": "games"},
            "facts": [("Buyer's return per $1, after fee", pts[-1] if pts else None)] + _fill_facts(reg, cw),
            "counts": f"{len(reg)} matching combos traded since registration, {len(items)} settled",
            "chart": {"label": "Buyer's return per $1 after the estimated fee (running)", "lines": [
                {"name": "Priced 3%+ below fair (registered)", "pts": pts, "band": True, "main": True},
                {"name": "Overpriced 10%+ (comparison)", "pts": running(it(over))}]},
            "daily": {"label": "Day by day: buyer's return", "series": [{"name": "Registered pattern", "pts": daily(items)}]},
            "decide": f"At {cw.REG_GAMES} games: a range clear of 0 means underpriced combos really pay - then it's worth a small real test of buying them. "
                      "Before registering, 1.5 days of older data showed +9% to +18% for this kind of combo (z under 1) - not counted here."}


def combo_leg_edge(_rows, view: dict) -> dict:
    """Registered test 3: combos built from legs the sharp books each say are underpriced, +EV after the fee."""
    from . import combo_watch as cw
    c = sqlite3.connect(f"file:{cw.DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM rfq WHERE fill_price IS NOT NULL AND ts >= ?", (cw.REG3_TS,))]
    c.close()
    reg = [r for r in rows if cw.registered_leg_edge(r)]
    sharp_all = [r for r in rows if not r["same_game"] and r.get("indep_sharp") and r.get("sharp_legs") == r["n_legs"]]
    items = _combo_items(reg)
    games = len({g for _, g, _, _ in items})
    pts = running(items)
    return {"key": "combo_leg", "title": "Combos built from underpriced legs (registered test)",
            "question": "Registered Dec 4 before any of its data: combos whose legs (all from different games) are EACH priced below the sharp books' chance "
                        "on Kalshi, and whose price + fee is below the sharp chances multiplied. Small per-leg edges multiply in a combo - do these win?",
            "status": status(pts[-1] if pts else None, games, 50), "progress": {"have": games, "need": cw.REG_GAMES, "unit": "games"},
            "facts": [("Buyer's return per $1, after fee", pts[-1] if pts else None)],
            "counts": f"{len(reg)} matching combos traded since registration, {len(items)} settled · {len(sharp_all)} different-game combos had a sharp price on every leg",
            "chart": {"label": "Buyer's return per $1 after the estimated fee (running)", "lines": [
                {"name": "Every leg underpriced (registered)", "pts": pts, "band": True, "main": True},
                {"name": "Any combo with sharp prices on every leg", "pts": running(_combo_items(sharp_all))}]},
            "daily": {"label": "Day by day: buyer's return after fee", "series": [{"name": "Registered pattern", "pts": daily(items)}]},
            "decide": f"At {cw.REG_GAMES} games. Only legs the screener can price with sharp books qualify (mostly NBA/NFL/NHL/college game lines and "
                      "props it matched), so this fills slowly. Fee is an estimate (0.07 x P x (1-P))."}


def combo_incentive_card(_rows, view: dict) -> dict:
    from . import combo_incentive as ci
    e = ci.load()
    if not e:
        return {"key": "combo_inc", "title": "Combo-leg maker reward (Kalshi program)", "question": "Estimate not made yet - the combo recorder makes it hourly.",
                "status": "early", "progress": {"have": 0, "need": 1, "unit": "estimates"}, "facts": [], "counts": "", "chart": {"label": "", "lines": []},
                "decide": ""}
    top = e.get("top") or []
    return {"key": "combo_inc", "title": "Combo-leg maker reward (Kalshi program, ends Jan 1)",
            "question": "Kalshi pays 25% of combo fees to makers whose resting orders fill on the prop legs those combos use. How big is the pool, and how much "
                        "per filled contract would a maker earn on top of the normal maker result?",
            "status": "early", "progress": {"have": round(e["days"]), "need": 7, "unit": "days of combos sampled"},
            "facts": [("Est. pool, everyone, per month", {"m": None, "lo": None, "hi": None, "usd": e["pool_month"]}),
                      ("Reward per maker contract, overall", {"m": e["per_contract_weighted"], "lo": None, "hi": None, "cents": True})],
            "counts": (f"{e['combos_traded_sampled']:,} traded combos in the sample · {e['legs']:,} eligible legs · {e['quiet_legs']:,} with no trades at all "
                       f"· sample {'scaled x' + format(e['scale'], '.1f') if e['scale'] else 'NOT yet scaled (measuring how much of the stream is sampled)'} "
                       f"· combo fee ASSUMED 0.07 x P x (1-P)"),
            "chart": {"label": "", "lines": []},
            "table": {"cols": ["Leg", "Type", "Combos", "Leg volume", "Pool share", "Per maker contract"],
                      "rows": [[x["ticker"], x["kind"], x["combos"], x["volume"], x["pool"], x["per_contract"]] for x in top[:12]],
                      "fmt": ["", "", "", "", "usd", "c"]},
            "breakdowns": [{"label": "Pool by leg type, per day", "cols": ["$ per day"], "rows": [[k["kind"], k["pool_per_day"]] for k in e["by_kind"]], "fmt": ["", "usd"]}],
            "decide": "Read-only estimate. Worth acting on only if the reward per filled contract is large on legs a maker could actually trade, and the program "
                      "is renewed past Jan 1. Big numbers on legs with 1-2 contracts of volume are noise."}


def api(days: float | None = None, league: str | None = None, ud: str | None = None) -> dict:
    view = {"days": days, "league": league or None, "ud": ud if ud in ("underdog", "underdog_std") else "underdog_std", "now": time.time()}
    out, errs = [], []
    rows = _picks()
    rest = _rest_rows()
    leagues = sorted({r["league"] for r in rows if r["league"]} | {r["lg"] for r in rest if r["lg"]})
    for fn, arg in ((underdog_exchange, rows), (nearby_estimates, rows), (resting, rest), (follow, None), (combo_registered, None), (combo_registered_ev, None), (combo_leg_edge, None), (combo_batch4, None), (combo_incentive_card, None)):
        try:
            out.append(fn(arg, view))
        except Exception as e:  # noqa: BLE001 - one broken card shouldn't hide the others
            errs.append(f"{fn.__name__}: {str(e)[:160]}")
    day0 = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
    today = {"picks": sum(r["ts"] >= day0 for r in rows), "graded_picks": sum(r["result"] in ("win", "loss") and (r["start"] or 0) >= day0 - 86400 for r in rows),
             "fills": sum((r["fill_ts"] or 0) >= day0 for r in rest)}
    return {"now": view["now"], "view": {k: v for k, v in view.items() if k != "now"}, "leagues": leagues, "today": today, "questions": out, "errors": errs}
