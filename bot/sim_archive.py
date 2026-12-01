"""Past simulation runs side by side, one column each (2026-12-01, Michael: "the old test should be put into like some
sort of column organizer"). Read-only: the sums of sim_bets / sim_slips / sim_arbs per run."""
from __future__ import annotations

import threading
import time

from . import db
from . import ev_screener as es

_cache: dict = {"ts": 0.0, "v": None}
_lock = threading.Lock()
CACHE_S = 600
_SEL = ("COUNT(*) AS n, SUM(result IS NULL) AS open, SUM(result='win') AS won, SUM(result='loss') AS lost, SUM(CASE WHEN result IN ('win','loss') THEN pnl END) AS profit,"
        " SUM(CASE WHEN result IN ('win','loss') THEN stake END) AS staked, SUM(CASE WHEN result IN ('win','loss') THEN ev*stake END) AS expected, AVG(ev) AS ev")


def _cell(r: dict) -> dict:
    r = dict(r)
    r["roi"] = r["profit"] / r["staked"] if r["staked"] and r["profit"] is not None else None
    r["exp_roi"] = r["expected"] / r["staked"] if r["staked"] and r["expected"] is not None else None
    return {k: r[k] for k in ("n", "open", "won", "lost", "profit", "roi", "exp_roi", "ev")}


def api(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    with _lock:
        if _cache["v"] is not None and now - _cache["ts"] < CACHE_S:
            return _cache["v"]
        from . import screener_sim as ss
        runs = [r for r in ss.list_runs() if r["bets"] or r["entries"] or r["arbs"]]
        by: dict = {r["id"]: {} for r in runs}

        def add(sql_group: str, label, where: str = "kind='ev'"):
            for r in db._acct_select(f"SELECT run_id, {sql_group} AS g, {_SEL} FROM sim_bets WHERE {where} GROUP BY 1, 2"):
                if r["run_id"] in by:
                    by[r["run_id"]][label(r["g"])] = _cell(r)
        add("'all'", lambda g: ("All +EV bets", "All"))
        add("phase", lambda g: ("Pregame or live", "Pregame" if g == "pregame" else "Live"))
        ex = "CASE book WHEN 'kalshi' THEN 'Kalshi' WHEN 'kalshi_bot' THEN 'Kalshi' WHEN 'polymarket_bot' THEN 'Polymarket US' WHEN 'cdna' THEN 'Crypto.com' ELSE 'Sportsbooks' END"
        add(f"{ex} || ' ' || phase", lambda g: ("Where", g))
        add("CASE WHEN ev<0.02 THEN '0-2%' WHEN ev<0.04 THEN '2-4%' WHEN ev<0.08 THEN '4-8%' ELSE '8%+' END", lambda g: ("Edge when bet", g))
        add("book", lambda g: ("Sportsbook (live + pregame)", es.book_name(g)), "kind='ev' AND book NOT IN ('kalshi','kalshi_bot','polymarket_bot','cdna')")
        for r in db._acct_select("SELECT run_id, COUNT(*) AS n, SUM(result IS NULL) AS open, SUM(result='win') AS won, SUM(result='loss') AS lost, SUM(pnl) AS profit,"
                                 " SUM(CASE WHEN result IS NOT NULL THEN stake END) AS staked, NULL AS expected, AVG(ev) AS ev FROM sim_slips GROUP BY 1"):
            if r["run_id"] in by:
                by[r["run_id"]][("Other", "Pick'em entries")] = _cell(r)
        for r in db._acct_select("SELECT run_id, COUNT(*) AS n, SUM(result IS NULL) AS open, SUM(pnl>0) AS won, SUM(pnl<0) AS lost, SUM(pnl) AS profit,"
                                 " SUM(CASE WHEN result IS NOT NULL THEN stake END) AS staked, NULL AS expected, AVG(profit) AS ev FROM sim_arbs GROUP BY 1"):
            if r["run_id"] in by:
                by[r["run_id"]][("Other", "Arbs")] = _cell(r)
        order = ["All +EV bets", "Pregame or live", "Where", "Edge when bet", "Other", "Sportsbook (live + pregame)"]
        keys = sorted({k for v in by.values() for k in v}, key=lambda k: (order.index(k[0]), 0 if k[1] in ("Pregame",) else 1,
                                                                          -sum((v.get(k) or {}).get("n", 0) for v in by.values()) if k[0].startswith("Sport") else 0, k[1]))
        out = {"now": now, "runs": [{"id": r["id"], "name": r["name"], "started": r["started_ts"], "ended": r["ended_ts"], "side": r["side"]} for r in runs],
               "rows": [{"group": g, "label": lb, "cells": {str(r["id"]): by[r["id"]].get((g, lb)) for r in runs}} for g, lb in keys]}
        _cache.update(ts=now, v=out)
        return out
