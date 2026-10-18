"""All-Kalshi scan (moved in from the scratch scanner 2026-10-18). Finds pairs
of Kalshi contracts that pay >= $1 whatever happens:

1. Ladder: YES(line a) + NO(line b), a < b, on one "greater than" ladder
   (totals; one team's spread / team total).
2. Moneyline + spread: YES(team wins) + NO(team wins by > b).
3. Multi-outcome: YES on every outcome of one 3-way event (logged only).

Every close call (edge > -0.5c, >= 1 contract each side) goes to
data/kalshi_internal_scan.jsonl. Two-leg combos that clear
config.KALSHI_COMBO_MIN_EDGE are handed to bot/kalshi_combo.py, which
re-reads both markets and trades 1 + 1 for real when KALSHI_COMBO_LIVE=1.

Usage: python -m bot.kalshi_internal [loop_seconds]
"""
from __future__ import annotations

import collections
import json
import logging
import re
import sys
import time

from . import config, kalshi_client as k

log = logging.getLogger("arb_bot.kalshi_internal")

FEE = {"KXMLB": 0.035}


def coef(series: str) -> float:
    return next((v for p, v in FEE.items() if series.startswith(p)), 0.07)


def fee(c, p):
    return c * p * (1 - p)


SZ: dict = {}   # ticker -> (yes ask size, no ask size); the NO ask is fed by YES bids


def note_size(m):
    def f(key):
        try:
            return float(m.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0
    SZ[m["ticker"]] = (f("yes_ask_size_fp"), f("yes_bid_size_fp"))


def px(m, key):
    note_size(m)
    v = m.get(key + "_dollars")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if 0 < v < 1 else None


LADDERS = ["KXMLBTOTAL", "KXMLBSPREAD", "KXMLBF5TOTAL", "KXMLBF5SPREAD", "KXMLBTEAMTOTAL",
           "KXNFLTOTAL", "KXNFLSPREAD", "KXNFLTEAMTOTAL", "KXNFL1HTOTAL", "KXNFL1HSPREAD",
           "KXNCAAFTOTAL", "KXNCAAFSPREAD", "KXNCAAFTEAMTOTAL", "KXNCAAFOT"]
MULTI = ["KXMLBF5", "KXNFL1H", "KXNFL1Q", "KXNFL2Q", "KXNFL3Q", "KXNFL4Q", "KXNFL2H"]
# spread series -> the game-winner series it pairs with. Keyed by SERIES:
# KXMLBGAME and KXMLBF5 share the event suffix, and full-game "wins" is NOT the
# same bet as a first-5 spread (a real false positive, 2026-10-13).
GAMES = {"KXMLBSPREAD": "KXMLBGAME", "KXNFLSPREAD": "KXNFLGAME", "KXNCAAFSPREAD": "KXNCAAFGAME",
         "KXMLBF5SPREAD": "KXMLBF5"}


def ladder_key(m):
    """Markets that form one 'greater than' ladder: same event + same subject.
    Spread/team-total tickers end in <TEAM><n>; totals end in <n>."""
    suf = m["ticker"].rsplit("-", 1)[-1]
    return (m["event_ticker"], re.sub(r"\d+$", "", suf))


def scan(list_markets=None):
    """Returns (found, best): records (edge, kind, a, a_side, a_px, b, b_side, b_px)."""
    lm = list_markets or k.list_markets
    found, best = [], []
    game_yes = {}
    for g in set(GAMES.values()):
        for m in lm(series_ticker=g):
            team = m["ticker"].rsplit("-", 1)[-1]
            game_yes[(g, m["event_ticker"].split("-", 1)[1], team)] = (m["ticker"], px(m, "yes_ask"))
    for s in LADDERS:
        c = coef(s)
        groups = collections.defaultdict(list)
        for m in lm(series_ticker=s):
            if m.get("strike_type") != "greater" or m.get("floor_strike") is None:
                continue
            groups[ladder_key(m)].append(m)
        for (ev, team), ms in groups.items():
            ms.sort(key=lambda m: m["floor_strike"])
            for i, a in enumerate(ms):
                ya = px(a, "yes_ask")
                if ya is None:
                    continue
                for b in ms[i + 1:]:
                    if b["floor_strike"] <= a["floor_strike"]:
                        continue
                    nb = px(b, "no_ask")
                    if nb is None:
                        continue
                    cost = ya + nb + fee(c, ya) + fee(c, nb)
                    rec = (round(1 - cost, 4), s, a["ticker"], "YES", ya, b["ticker"], "NO", nb)
                    best.append(rec)
                    if cost < 1:
                        found.append(rec)
            if s in GAMES and team:
                g = game_yes.get((GAMES[s], ev.split("-", 1)[1], team))
                if g and g[1] is not None:
                    for b in ms:
                        nb = px(b, "no_ask")
                        if nb is None:
                            continue
                        cost = g[1] + nb + fee(c, g[1]) + fee(c, nb)
                        rec = (round(1 - cost, 4), s + "+ML", g[0], "YES", g[1], b["ticker"], "NO", nb)
                        best.append(rec)
                        if cost < 1:
                            found.append(rec)
    for s in MULTI:
        c = coef(s)
        groups = collections.defaultdict(list)
        for m in lm(series_ticker=s):
            groups[m["event_ticker"]].append(m)
        for ev, ms in groups.items():
            if len(ms) != 3:
                continue
            asks = [px(m, "yes_ask") for m in ms]
            if None in asks:
                continue
            cost = sum(asks) + sum(fee(c, a) for a in asks)
            rec = (round(1 - cost, 4), s + " 3-way", ev, "YESx3", tuple(asks), "", "", "")
            best.append(rec)
            if cost < 1:
                found.append(rec)
    return found, best


def series_of(kind: str) -> str:
    return kind.replace("+ML", "").replace(" 3-way", "")


def tradeable(found):
    """Two-leg combos (not 3-way) that clear KALSHI_COMBO_MIN_EDGE with at
    least 1 contract showing on each leg, best first."""
    out = []
    for r in found:
        if r[3] != "YES" or r[6] != "NO" or r[0] < config.KALSHI_COMBO_MIN_EDGE:
            continue
        if SZ.get(r[2], (0, 0))[0] < 1 or SZ.get(r[5], (0, 0))[1] < 1:
            continue
        out.append(r)
    return sorted(out, reverse=True)


def _write_close_calls(t, best):
    with open("data/kalshi_internal_scan.jsonl", "a") as f:
        for r in best:
            a_sz = SZ.get(r[2], (0, 0))[0 if r[3] == "YES" else 1]
            b_sz = SZ.get(r[5], (0, 0))[1] if r[5] else 1
            if r[0] > -0.005 and (a_sz or 0) >= 1 and (b_sz or 0) >= 1:
                f.write(json.dumps({"t": t, "edge": r[0], "kind": r[1], "a": r[2], "a_side": r[3],
                                    "a_px": r[4], "b": r[5], "b_side": r[6], "b_px": r[7],
                                    "a_size": SZ.get(r[2], (None, None))[0 if r[3] == "YES" else 1],
                                    "b_size": SZ.get(r[5], (None, None))[1] if r[5] else None}) + "\n")


def main(loop: float) -> None:
    from .kalshi_combo import KalshiComboTrader
    trader = KalshiComboTrader()
    log.warning("all-Kalshi scan started: real orders %s (min edge %.3f, 1 contract/leg)",
                "ON" if config.KALSHI_COMBO_LIVE and not config.DRY_RUN else "OFF",
                config.KALSHI_COMBO_MIN_EDGE)
    end = time.time() + loop
    while True:
        t = time.time()
        try:
            found, best = scan()
        except Exception as e:  # noqa: BLE001 - a dropped connection must not end the scan
            log.warning("scan failed, retrying: %r", e)
            time.sleep(10)
            continue
        best.sort(reverse=True)
        log.info("combos checked %d, under $1: %d (%.0fs)", len(best), len(found), time.time() - t)
        for r in (found or best[:3]):
            log.info("   %s", r)
        try:
            _write_close_calls(t, best)
        except OSError as e:
            log.warning("could not write scan log: %s", e)
        for r in tradeable(found):
            try:
                trader.try_pair(r[1], r[2], r[3], r[5], r[6], coef(series_of(r[1])))
            except SystemExit:
                raise   # kill switch
            except Exception as e:  # noqa: BLE001
                log.exception("combo trade on %s / %s crashed: %s", r[2], r[5], e)
        if time.time() > end:
            break
        time.sleep(8)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    main(float(sys.argv[1]) if len(sys.argv) > 1 else 0)
