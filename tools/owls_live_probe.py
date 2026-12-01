"""How fast is Owls during LIVE games? (2026-11-30, Michael: "lets see if tomorrow owls can be
faster. if not we might need to pair this up with something else")

Waits until NBA / NHL / NFL / NCAAB games are in progress, then for --minutes reads every
--every seconds:
  - Owls' merged board for each sport with live games: each live game's moneyline from
    pinnacle / circa / betonline / fanduel / draftkings, with Owls' per-book timestamp;
  - Kalshi's real order book for the same game (direct from Kalshi, ~0.1 s), as the clock.
Writes data/owls_live_probe_<date>.jsonl. `--report` then gives, per book:
  - how often Owls' copy of it changed (collection interval during games),
  - how old it was when read,
  - LAG: for every Kalshi move of >= 4c in a game's home-win price, how many seconds later
    that book's no-vig home chance moved the same way by at least half as much.
Read-only. Run: nohup caffeinate -i .venv/bin/python tools/owls_live_probe.py &
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import statistics
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import devig, exchange_depth, kalshi_map, owls_client, owls_feed, owls_realtime, sgo_sharp  # noqa: E402

SPORTS = {"NBA": "nba", "NHL": "nhl", "NFL": "nfl", "NCAAB": "ncaab"}
BOOKS = ("pinnacle_rt", "pinnacle_sgo", "pinnacle", "circa", "betonline", "fanduel", "draftkings")
OUT = os.path.join(os.path.dirname(__file__), "..", "data", f"owls_live_probe_{datetime.now():%Y%m%d}.jsonl")


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _home_p(prices: dict) -> float | None:
    """{side: american} for one book's h2h -> no-vig home chance."""
    from bot.ev_screener import american_to_decimal
    h, a = american_to_decimal(prices.get("home")), american_to_decimal(prices.get("away"))
    return devig.power_two_way(1 / h, 1 / a) if h and a else None


def live_board() -> dict:
    """sport -> raw board (only sports with a live game)."""
    out = {}
    for lg, sport in SPORTS.items():
        try:
            b = owls_client.get(f"/api/v1/{sport}/odds").get("data") or {}
        except Exception as e:  # noqa: BLE001
            print("board", sport, e, flush=True)
            continue
        if any(e.get("status") == "live" for evs in b.values() for e in evs):
            out[lg] = b
    return out


def run(minutes: float, every: float) -> None:
    while True:                                     # wait for live games
        boards = live_board()
        if boards:
            break
        print(f"{datetime.now():%H:%M} no live games yet", flush=True)
        time.sleep(300)
    print(f"{datetime.now():%H:%M} live in {sorted(boards)} - sampling {minutes} min", flush=True)
    end = time.time() + minutes * 60
    tickers: dict = {}
    mapped: dict = {}
    with open(OUT, "a") as f:
        while time.time() < end:
            t0 = time.time()
            boards = live_board()
            for lg, board in boards.items():
                evs = [e for e in owls_feed.build_events(lg, board, t0) if e["status"]["live"]]
                try:                        # Owls' real-time Pinnacle, when it is up (bot/owls_realtime.py)
                    rt_body = owls_realtime.read(owls_feed.SPORTS[lg], True)
                    rt_evs = copy.deepcopy(evs)
                    if rt_body:
                        owls_realtime.apply(lg, rt_evs, rt_body, time.time())
                except Exception as e:  # noqa: BLE001
                    rt_body, rt_evs = None, []
                    print("realtime", e, flush=True)
                rt_by = {e["eventID"]: e for e in rt_evs} if rt_body else {}
                have = {k[0] for k in tickers.get(lg) or {}}
                if any(e["eventID"] not in have for e in evs) and t0 - mapped.get(lg, 0) > 300:  # games start later too
                    mapped[lg] = t0
                    try:
                        q = kalshi_map.KMAP.quotes(evs, t0, wait=True)
                        tickers.setdefault(lg, {}).update({(x["event_id"], x["odd_id"]): x["ref"] for x in q if "-ml-" in x["odd_id"]})
                    except Exception as e:  # noqa: BLE001
                        print("kalshi map", e, flush=True)
                sg_by = {e["eventID"]: e for e in sgo_sharp.overlay(lg, copy.deepcopy(evs))}
                for ev in evs:
                    eid = ev["eventID"]
                    row = {"t": round(time.time(), 2), "league": lg, "event": eid, "books": {}}
                    h, a = ev["odds"].get("points-home-game-ml-home"), ev["odds"].get("points-away-game-ml-away")
                    r = rt_by.get(eid)
                    if r:
                        rh, ra = ((r["odds"].get(f"points-{x}-game-ml-{x}") or {}).get("byBookmaker", {}).get("pinnacle") for x in ("home", "away"))
                        if rh and ra and rh.get("realtime"):
                            row["books"]["pinnacle_rt"] = {"p": _home_p({"home": rh["odds"], "away": ra["odds"]}),
                                                           "upd": _ts(rh.get("lastUpdatedAt"))}
                    g = sg_by.get(eid)
                    if g:
                        rh, ra = ((g["odds"].get(f"points-{x}-game-ml-{x}") or {}).get("byBookmaker", {}).get("pinnacle") for x in ("home", "away"))
                        if rh and ra and rh.get("sgo"):
                            row["books"]["pinnacle_sgo"] = {"p": _home_p({"home": rh["odds"], "away": ra["odds"]}),
                                                            "upd": _ts(rh.get("lastUpdatedAt"))}
                    for bk in BOOKS[2:]:
                        bh, ba = ((h or {}).get("byBookmaker") or {}).get(bk), ((a or {}).get("byBookmaker") or {}).get(bk)
                        if bh and ba:
                            row["books"][bk] = {"p": _home_p({"home": bh["odds"], "away": ba["odds"]}),
                                                "upd": _ts(bh.get("lastUpdatedAt"))}
                    tk = (tickers.get(lg) or {}).get((eid, "points-home-game-ml-home"))
                    if tk:
                        lad = exchange_depth._kalshi_fetch(tk) or {}
                        y, n = (lad.get("yes") or [[None]])[0][0], (lad.get("no") or [[None]])[0][0]
                        if y and n:
                            row["kalshi"] = {"mid": (y + (1 - n)) / 2, "ticker": tk, "t": round(time.time(), 2)}
                    f.write(json.dumps(row) + "\n")
            f.flush()
            time.sleep(max(0.0, every - (time.time() - t0)))
    print(f"{datetime.now():%H:%M} done -> {OUT}", flush=True)


def report(path: str) -> None:
    rows = [json.loads(x) for x in open(path)]
    by_ev: dict = {}
    for r in rows:
        by_ev.setdefault(r["event"], []).append(r)
    print(f"{len(rows)} readings, {len(by_ev)} live games, {path}")
    for bk in BOOKS:
        gaps, ages, lags, missed = [], [], [], 0
        for ev, rs in by_ev.items():
            ups = sorted({r["books"][bk]["upd"] for r in rs if bk in r["books"] and r["books"][bk]["upd"]})
            gaps += [b - a for a, b in zip(ups, ups[1:]) if b - a > 0.5]
            ages += [r["t"] - r["books"][bk]["upd"] for r in rs if bk in r["books"] and r["books"][bk]["upd"]]
            ks = [(r["kalshi"]["t"], r["kalshi"]["mid"]) for r in rs if r.get("kalshi")]
            bs = [(r["t"], r["books"][bk]["p"]) for r in rs if bk in r["books"] and r["books"][bk]["p"] is not None]
            for (t1, m1), (t2, m2) in zip(ks, ks[1:]):
                jump = m2 - m1
                if abs(jump) < 0.04:
                    continue
                base = next((p for t, p in reversed(bs) if t <= t1), None)
                if base is None:
                    continue
                hit = next((t for t, p in bs if t >= t1 and (p - base) * (1 if jump > 0 else -1) >= abs(jump) / 2), None)
                if hit is None or hit - t2 > 180:
                    missed += 1
                else:
                    lags.append(max(0.0, hit - t2))
        med = lambda v: f"{statistics.median(v):5.0f}s" if v else "   - "  # noqa: E731
        print(f"{bk:11s} Owls changes every {med(gaps)} | age when read {med(ages)} | "
              f"follows a Kalshi move after {med(lags)} (n={len(lags)}, never within 3 min: {missed})")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=45)
    ap.add_argument("--every", type=float, default=8)
    ap.add_argument("--report", nargs="?", const=OUT)
    a = ap.parse_args()
    if a.report:
        report(a.report)
    else:
        run(a.minutes, a.every)
