"""Pick'em results page data (2026-12-06, Michael: "how about the profit and loss. in addition to more comprehensive
data. add these to a dashboard where i can easily observe and understand and visualize").

Every pick the pick test recorded (bot/pick_test.py) at 0%+ shown edge, at the FIRST moment it passed each page filter
(the same picks bot/pick_accuracy.py judges), tagged with the filters whose first moment that is. The page
(dashboard_static/pkresults.html, /pickem/results) does the adding up in the browser so filters, apps, leagues and the
stake can be changed instantly. Paper only: a pick's profit is what it would have made as its own bet at its per-pick
price (Underdog entry picks at the 2-pick 3.5x share, x1.871 per standard pick). Read-only.
"""
from __future__ import annotations

import threading
import time

from . import pick_accuracy as pa

_cache = {"t": 0.0, "v": None}
_lock = threading.Lock()


def row(p: dict) -> dict:
    """One compact row for the page. Pure."""
    pay = p["mult"] / p["be"]
    kick_ok = p["close_done"] and p["close_p"] is not None and not (p["n_best"] == 0 and p["ts"] < pa.CLOSE_FIX_TS)
    res = p["result"]
    return {
        "t": round(p["ts"]), "s": round(p["start"] or p["ts"]), "g": p["event_id"], "gm": p.get("game") or "",
        "lg": p["league"] or "?", "app": p["app"], "pl": p.get("player") or "", "st": p.get("stat") or "",
        "ln": p["line"], "sd": p["side"], "pay": round(pay, 4), "p": round(p["p_best"], 4), "e": round(p["edge"], 4),
        "k": round(p["close_p"] * pay - 1, 4) if kick_ok else None,
        "pk": round(p["close_p"], 4) if kick_ok else None,
        "r": 1 if res == "win" else 0 if res == "loss" else None, "x": res if res not in ("win", "loss") else None,
        "act": p.get("actual"), "n": p["n_best"], "b": pa.basis(p),
        "f": [k for k, _, f in pa.FILTERS if f(p)],
    }


def rows(by_key: dict) -> list[dict]:
    """One row per pick per moment it FIRST passed some filter: a row is tagged only with the filters whose first
    passing moment it is, so each filter still sees each pick once (2026-12-07). Pure."""
    out = []
    for rs in by_key.values():
        tags: dict[int, list[str]] = {}
        for k, _, f in pa.FILTERS:
            i = next((i for i, r in enumerate(rs) if f(r)), None)
            if i is not None:
                tags.setdefault(i, []).append(k)
        for i, ks in sorted(tags.items()):
            out.append({**row(rs[i]), "f": ks})
    return out


def compute(db: str | None = None) -> dict:
    return {"ts": time.time(), "filters": [{"key": k, "name": n} for k, n, _ in pa.FILTERS],
            "apps": pa.APP_NAME, "picks": rows(pa.load_all(db))}


def cached(max_age: float = 300) -> dict:
    with _lock:
        if not _cache["v"] or time.time() - _cache["t"] > max_age:
            _cache["v"], _cache["t"] = compute(), time.time()
        return _cache["v"]
