"""Who moves first in play: Kalshi or (our copy of) Pinnacle? (2026-11-30, Michael: "you dont think
its the opposite. that pinnacle moved than kalshi and polymarket catched up")

Reads live moneylines from SportsGameOdds (Pinnacle, FanDuel, DraftKings) and Kalshi's order book
every ~2 s for --minutes, then finds each >= 3-point move of either one and times how long the other
takes to go half as far. Also reports whether the first mover's move STAYED (a move that comes back
was noise). Read-only. data/lead_lag_<date>.jsonl; --report re-reads it.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as S
import sys
import time
from datetime import datetime

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import devig, exchange_depth, kalshi_map, sgo_sharp as sg  # noqa: E402
from bot.ev_screener import american_to_decimal  # noqa: E402

OUT = os.path.join(os.path.dirname(__file__), "..", "data", f"lead_lag_{datetime.now():%Y%m%d}.jsonl")
IDS = "points-home-game-ml-home,points-away-game-ml-away"
MOVE = 0.03


def run(minutes: float) -> None:
    sess, tick, mapped = requests.Session(), {}, 0.0
    end = time.time() + 60 * minutes
    with open(OUT, "a") as f:
        while time.time() < end:
            t0 = time.time()
            try:
                evs = [e for e in sg._get_all(sess, live="true", oddID=IDS) if (e.get("status") or {}).get("live")]
            except Exception as e:  # noqa: BLE001
                print(str(e)[:100], flush=True)
                time.sleep(3)
                continue
            t_sgo = time.time()
            if t0 - mapped > 240:
                mapped = t0
                try:
                    tick.update({q["event_id"]: q["ref"] for q in kalshi_map.KMAP.quotes(evs, t0, wait=True)
                                 if q["odd_id"] == "points-home-game-ml-home"})
                except Exception as e:  # noqa: BLE001
                    print("map", str(e)[:100], flush=True)
            for e in evs:
                tk = tick.get(e["eventID"])
                if not tk:
                    continue
                row = {"g": e["eventID"], "n": f"{e['teams']['away']['names']['short']}@{e['teams']['home']['names']['short']}", "ts": t_sgo, "p": {}}
                h, a = (e["odds"].get(f"points-{s}-game-ml-{s}") or {} for s in ("home", "away"))
                for b in ("pinnacle", "fanduel", "draftkings"):
                    x, y = (h.get("byBookmaker") or {}).get(b), (a.get("byBookmaker") or {}).get(b)
                    if x and y and x.get("available") and y.get("available"):
                        dh, da = american_to_decimal(x["odds"]), american_to_decimal(y["odds"])
                        p = devig.power_two_way(1 / dh, 1 / da) if dh and da else None
                        if p:
                            row["p"][b] = [round(p, 4), x.get("lastUpdatedAt")]
                lad = exchange_depth._kalshi_fetch(tk) or {}
                y, n = (lad.get("yes") or [[None]])[0][0], (lad.get("no") or [[None]])[0][0]
                if y and n and y + n < 1.10:
                    row["k"], row["tk"] = round((y + 1 - n) / 2, 4), time.time()
                f.write(json.dumps(row) + "\n")
            f.flush()
            time.sleep(max(0.0, 2.0 - (time.time() - t0)))


def moves(v: list[tuple[float, float]], w: float = 20.0) -> list[tuple[float, float, float]]:
    """(time the move is complete, size, level before) for each >= MOVE change within `w` seconds."""
    out, i, last = [], 0, -1e9
    for j in range(len(v)):
        while v[j][0] - v[i][0] > w:
            i += 1
        d = v[j][1] - v[i][1]
        if abs(d) >= MOVE and v[j][0] - last > 60:
            out.append((v[j][0], d, v[i][1]))
            last = v[j][0]
    return out


def report(path: str) -> None:
    g: dict = {}
    for x in open(path):
        r = json.loads(x)
        s = g.setdefault(r["g"], {"kalshi": [], "pinnacle": [], "fanduel": [], "draftkings": []})
        for b, (p, _) in r["p"].items():
            s[b].append((r["ts"], p))
        if r.get("k"):
            s["kalshi"].append((r["tk"], r["k"]))
    print(len(g), "games;", sum(len(s["kalshi"]) for s in g.values()), "readings")
    for lead, follow in (("kalshi", "pinnacle"), ("pinnacle", "kalshi"), ("kalshi", "fanduel"), ("fanduel", "kalshi"), ("pinnacle", "fanduel"), ("fanduel", "pinnacle")):
        lags, already, never, stayed, n = [], 0, 0, 0, 0
        for s in g.values():
            a, b = s[lead], s[follow]
            if len(a) < 30 or len(b) < 30:
                continue
            for t, d, base in moves(a):
                sg_ = 1 if d > 0 else -1
                # where the other one was ~25 s before, and how far it has come by now
                prev = [p for tt, p in b if t - 45 <= tt <= t - 22]
                now_ = [p for tt, p in b if t - 6 <= tt <= t]
                later = [(tt, p) for tt, p in b if t < tt <= t + 120]
                if not prev or not now_ or not later:
                    continue
                n += 1
                end = [p for tt, p in a if t + 60 <= tt <= t + 90]
                stayed += bool(end) and (end[-1] - base) * sg_ >= abs(d) / 2
                if (now_[-1] - prev[-1]) * sg_ >= abs(d) / 2:
                    already += 1                    # it had already moved: the other led (or a tie)
                    continue
                hit = next((tt for tt, p in later if (p - prev[-1]) * sg_ >= abs(d) / 2), None)
                if hit is None:
                    never += 1
                else:
                    lags.append(hit - t)
        if n:
            print(f"{lead:10s} moves 3+ pts: {n:3d} | {follow} had ALREADY moved {already:3d} | followed later {len(lags):3d}"
                  + (f" (median {S.median(lags):.0f} s)" if lags else "") + f" | not within 2 min {never:3d} | the move stayed {100 * stayed / n:.0f}%")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=8)
    ap.add_argument("--report", nargs="?", const=OUT)
    a = ap.parse_args()
    if a.report:
        report(a.report)
    else:
        run(a.minutes)
        report(OUT)
