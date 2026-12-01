"""Would an automated Kalshi strategy have made money pre-game? (2026-11-30, Michael: "kalshi and
polymarket are the only two i can completely automate. it also the only 2 without really a limit")

Past games (data/owls_hist/ list), Kalshi's own minute candles + trade prices + results, against a
sportsbook fair price known AT THAT MINUTE:
  game moneylines: Pinnacle (Owls history), power de-vig;
  player props:    FanDuel + DraftKings (+ Pinnacle) at the same number, devigged, averaged.
Strategies (one position per side per market, last 6 h to 5 min before the start):
  TAKE   buy at the ask once it is X% +EV after the taker fee;
  POST   rest a bid M points under fair (below the ask); filled only when Kalshi later TRADES THROUGH it
         (a trade strictly better for us than our price - queue position ignored the safe way).
Each bet: fill price, fee, fair at the last minute before the start (CLV), real result.
    .venv/bin/python tools/kalshi_backtest.py fetch ml|props      (resumable, data/kalshi_hist/)
    .venv/bin/python tools/kalshi_backtest.py report ml|props
"""
from __future__ import annotations

import bisect
import collections as C
import glob
import gzip
import json
import math
import os
import sys
import time
from datetime import datetime

import requests

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))
from bot import devig, kalshi_map, owls_client as ow  # noqa: E402
import prop_backtest as pb  # noqa: E402

OUT = os.path.join(ROOT, "data", "kalshi_hist")
B = "https://api.elections.kalshi.com/trade-api/v2"
S = requests.Session()
LG = {"nba": "NBA", "nfl": "NFL"}
PROP_STAT = {"NBA": {"points": "points", "rebounds": "rebounds", "assists": "assists", "threes_made": "threePointersMade",
                     "pts_rebs_asts": "points+rebounds+assists"},
             "NFL": {"receiving_yards": "receiving_yards", "receptions": "receiving_receptions", "rushing_yards": "rushing_yards",
                     "passing_yards": "passing_yards", "passing_tds": "passing_touchdowns"}}
HOURS = 6


def k(path, **p):
    for i in range(8):
        r = S.get(B + path, params=p, timeout=40)
        if r.status_code == 429:
            time.sleep(1.5 + i)
            continue
        r.raise_for_status()
        time.sleep(0.12)
        return r.json()
    raise RuntimeError("kalshi " + path)


def games():
    out = []
    for fn in sorted(glob.glob(os.path.join(ROOT, "data", "owls_hist", "*.json.gz"))):
        d = json.load(gzip.open(fn))
        sp = d["game"]["sport"]
        if sp in LG:
            body = d["game"]["eventId"].split(":", 1)[1].rsplit("-", 1)[0]
            away, home = body.split("@", 1)
            out.append((d, LG[sp], away, home, pb.ts(d["game"]["commenceTime"])))
    return out


def settled(series: str, since: float) -> list[dict]:
    fn = os.path.join(OUT, f"list_{series}.json.gz")
    if os.path.exists(fn):
        return json.load(gzip.open(fn))
    out, cur = [], None
    while True:
        d = k("/markets", series_ticker=series, status="settled", limit=1000, min_close_ts=int(since), **({"cursor": cur} if cur else {}))
        out += [{x: m.get(x) for x in ("ticker", "event_ticker", "title", "yes_sub_title", "no_sub_title", "rules_primary", "floor_strike",
                                       "cap_strike", "strike_type", "result", "status", "custom_strike", "occurrence_datetime", "expiration_time")} for m in d.get("markets") or []]
        cur = d.get("cursor")
        if not cur or not d.get("markets"):
            break
    with gzip.open(fn, "wt") as f:
        json.dump(out, f)
    return out


def pseudo(g) -> dict:
    d, lg, away, home, st = g
    names = sorted({a[0] for a in d["actual"]})
    from bot.owls_pinnacle import player_id
    return {"eventID": d["game"]["eventId"], "leagueID": lg, "source": "owls",
            "status": {"startsAt": d["game"]["commenceTime"], "live": False, "started": False, "ended": False},
            "teams": {"home": {"names": {"long": home}}, "away": {"names": {"long": away}}},
            "players": {player_id(n, lg): {"name": n} for n in names}, # every prop these players could have (the matcher only maps bets the game lists)
            "odds": {f"{st}-{player_id(n, lg)}-game-ou-{x}": {} for n in names for st in PROP_STAT[lg].values() for x in ("over", "under")}}


def candles(tickers: list[str], a: int, b: int) -> dict:
    out = {}
    for i in range(0, len(tickers), 20):
        chunk = tickers[i:i + 20]
        d = k("/markets/candlesticks", market_tickers=",".join(chunk), start_ts=a, end_ts=b, period_interval=1)
        for m in d.get("markets") or []:
            rows = []
            for c in m.get("candlesticks") or []:
                f = lambda o, key: float((c.get(o) or {}).get(key + "_dollars") or "nan")  # noqa: E731
                rows.append([c["end_period_ts"], f("yes_bid", "close"), f("yes_ask", "close"), f("price", "low"), f("price", "high"),
                             float(c.get("volume_fp") or 0)])
            out[m.get("market_ticker") or m.get("ticker")] = rows
    return out


def fetch(kind: str) -> None:
    os.makedirs(OUT, exist_ok=True)
    gs = games()
    since = min(g[4] for g in gs) - 86400
    lists: dict = {}
    for lg in ("NBA", "NFL"):
        ser = [kalshi_map.SERIES[lg]["ml"]] if kind == "ml" else [s for s, v in kalshi_map.PROP_SERIES[lg].items() if v[0] in PROP_STAT[lg].values()]
        for s in ser:
            ms = settled(s, since)
            for m in ms:
                m["status"] = "active"
            lists.setdefault(lg, {})[s] = ms
            print(lg, s, len(ms), flush=True)
    H = {"Authorization": "Bearer " + ow.api_key()}
    n = 0
    for g in gs:
        d, lg, away, home, st = g
        fn = os.path.join(OUT, f"{kind}_{d['game']['eventId'].replace(':', '_').replace('/', '_')}.json.gz")
        if os.path.exists(fn):
            continue
        ev = pseudo(g)
        day = {s: [m for m in ms] for s, ms in lists.get(lg, {}).items()}
        qs = kalshi_map.build_quotes({lg: prefilter(day, st)}, {lg: [ev]})
        res = {m["ticker"]: m["result"] for ms in day.values() for m in ms}
        if kind == "ml":
            qs = [q for q in qs if q["odd_id"] == "points-home-game-ml-home" and q["side"] == "yes"]
        else:
            lines = {(pb.norm(r[0]), PROP_STAT[lg].get(r[1]), r[3]) for r in d["rows"] if r[1] in PROP_STAT[lg]}
            keep = []
            for q in qs:
                parts = q["odd_id"].split("-")
                nm = pb.norm(ev["players"].get("-".join(parts[1:-3]), {}).get("name", ""))
                if q["side"] == "yes" and parts[-1] == "over" and (nm, parts[0], q["line"]) in lines:
                    keep.append({**q, "player": nm, "stat": parts[0]})
            qs = keep
        tk = sorted({q["ref"] for q in qs})
        try:
            cs = candles(tk, int(st - HOURS * 3600), int(st)) if tk else {}
            pin = []
            if kind == "ml" and tk:
                r = requests.get(ow.BASE + "/api/v1/history/odds", headers=H, timeout=60, params={
                    "eventId": d["game"]["eventId"], "book": "pinnacle", "market": "h2h", "limit": 5000,
                    "startTime": datetime.utcfromtimestamp(st - 30 * 3600).strftime("%Y-%m-%dT%H:%M:%SZ"), "endTime": d["game"]["commenceTime"]})
                if r.status_code == 200:
                    pin = [[x["side"], x["price"], x["recordedAtUtc"]] for x in r.json()["data"]["snapshots"] if x.get("recordedAtUtc")]
        except Exception as e:  # noqa: BLE001
            print("skip", d["game"]["eventId"], str(e)[:100], flush=True)
            continue
        with gzip.open(fn, "wt") as f:
            json.dump({"event": d["game"]["eventId"], "start": st, "q": [{x: q.get(x) for x in ("ref", "line", "player", "stat")} for q in qs],
                       "c": cs, "pin": pin, "res": {t: res.get(t) for t in tk}}, f)
        n += 1
        if n % 25 == 0:
            print(n, "games", flush=True)
    print("done", n, flush=True)


_by_day: dict = {}


def prefilter(day: dict, st: float) -> dict:
    """Only the markets whose ticker date is within a day of the game (build_quotes checks the rest)."""
    from datetime import timezone, timedelta
    t0 = datetime.fromtimestamp(st, timezone.utc)
    tags = {(t0 + timedelta(days=x)).strftime("%y%b%d").upper() for x in (-1, 0)}
    out = {}
    for s, ms in day.items():
        idx = _by_day.get(s)
        if idx is None:
            idx = _by_day[s] = C.defaultdict(list)
            for m in ms:
                idx[m["ticker"].split("-")[1][:7]].append(m)
        out[s] = [m for t in tags for m in idx.get(t, [])]
    return out


# --- report -------------------------------------------------------------------------------

def fair_series_ml(x) -> list[tuple[float, float]]:
    last, out = {}, []
    for side, price, t in sorted(x["pin"], key=lambda r: r[2]):
        last[side] = price
        if "home" in last and "away" in last:
            p = pb.two_way(last["home"], last["away"], .10)
            if p:
                out.append((pb.ts(t), p))
    return out


def fair_series_props(x, rows) -> dict:
    """(player, stat, line) -> [(t, fair)] from FanDuel / DraftKings / Pinnacle two-ways at that line."""
    ev: dict = {}
    for p, c, bk, ln, o, u, t in rows:
        ev.setdefault((p, c), []).append((t, bk, ln, o, u))
    return ev


def tfee(p):
    return 0.07 * p * (1 - p)


def simulate(x, tick, fairs, maker_fee, take=(.01, .02, .03, .05), post=(.01, .02, .03, .04)):
    """Yield (strategy, param, side, cost incl. fee, fair at entry, closing fair, won)."""
    cs = [c for c in x["c"].get(tick) or [] if c[0] <= x["start"] - 300]
    res = x["res"].get(tick)
    if len(cs) < 30 or not fairs or res not in ("yes", "no"):
        return
    ft = [a[0] for a in fairs]
    close = fairs[-1][1]
    done = set()
    for i, (t, bid, ask, lo, hi, vol) in enumerate(cs):
        j = bisect.bisect_right(ft, t) - 1
        if j < 0 or bid != bid or ask != ask or ask - bid > .10 or not 0.03 < fairs[j][1] < .97:
            continue
        f = fairs[j][1]
        for side, a, fp, cl, won in (("yes", ask, f, close, res == "yes"), ("no", 1 - bid, 1 - f, 1 - close, res == "no")):
            for m in take:
                if ("T", m, side) not in done:
                    cost = a + tfee(a)
                    if .03 < a < .97 and fp / cost - 1 >= m and fp / cost - 1 <= .20:
                        done.add(("T", m, side))
                        yield ("TAKE", m, side, cost, fp, cl, won)
            for m in post:
                if ("P", m, side) in done:
                    continue
                q = math.floor((fp - m - maker_fee(fp)) * 100) / 100       # our bid for this side
                if q >= a or q < .03 or q > .96 or i + 1 >= len(cs):
                    continue
                # the next minute only: we re-quote every minute
                nlo, nhi, nv = cs[i + 1][3], cs[i + 1][4], cs[i + 1][5]
                hit = nv > 0 and ((side == "yes" and nlo == nlo and nlo < q - 1e-9) or (side == "no" and nhi == nhi and 1 - nhi < q - 1e-9))
                if hit:
                    done.add(("P", m, side))
                    yield ("POST", m, side, q + maker_fee(q), fp, cl, won)


def summary(R, title):
    print("\n" + title)
    g: dict = {}
    for r in R:
        g.setdefault(r[0][:2], []).append(r)
    for (s, m), v in sorted(g.items()):
        pnl = [((1.0 if r[0][6] else 0.0) - r[0][3]) / r[0][3] for r in v]
        by: dict = {}
        for r, x in zip(v, pnl):
            by[r[1]] = by.get(r[1], 0) + x
        z = sum(by.values()) / (math.sqrt(sum(a * a for a in by.values())) or 1)
        clv = [r[0][5] / r[0][3] - 1 for r in v]
        print(f"  {s} {100 * m:.0f}{'%' if s == 'TAKE' else ' pts under'}: {len(v):5d} bets {len(by):4d} games  edge at bet {100 * pb.mean([r[0][4] / r[0][3] - 1 for r in v]):+5.1f}%"
              f"  at close {100 * pb.mean(clv):+5.1f}%  beat close {100 * pb.mean([c > 0 for c in clv]):3.0f}%  ROI {100 * pb.mean(pnl):+6.1f}%  z {z:+.1f}")


def report(kind: str) -> None:
    R: dict = {}
    hist = {}
    for fn in sorted(glob.glob(os.path.join(OUT, f"{kind}_*.json.gz"))):
        x = json.load(gzip.open(fn))
        lg = LG[x["event"].split(":")[0]]
        if kind == "ml":
            f = fair_series_ml(x)
            for q in x["q"]:
                for r in simulate(x, q["ref"], f, lambda p: .0175 * p * (1 - p)):
                    R.setdefault(lg + " moneylines (Pinnacle fair, maker fee 25% of taker)", []).append((r, x["event"]))
        else:
            hf = os.path.join(ROOT, "data", "owls_hist", x["event"].replace("/", "_").replace(":", "_") + ".json.gz")
            rows = json.load(gzip.open(hf))["rows"]
            by: dict = {}
            for p, c, bk, ln, o, u, t in rows:
                st = PROP_STAT[lg].get(c)
                if st and bk in ("fanduel", "draftkings", "pinnacle"):
                    by.setdefault((pb.norm(p), st), []).append((pb.ts(t), bk, ln, o, u))
            for q in x["q"]:
                cur, series = {}, []
                for t, bk, ln, o, u in sorted(by.get((q["player"], q["stat"]), [])):
                    cur[bk] = (ln, pb.two_way(o, u))
                    v = [p for ln2, p in cur.values() if ln2 == q["line"] and p]
                    if len(v) >= 2 and max(v) - min(v) <= .04:
                        series.append((t, pb.mean(v)))
                    elif series and len(v) < 2:
                        series.append((t, float("nan")))
                series = [(t, p) for t, p in series if p == p]
                for r in simulate(x, q["ref"], series, lambda p: 0.0):
                    R.setdefault(lg + " player props (2+ books agreeing, no maker fee)", []).append((r, x["event"]))
    for t, v in R.items():
        summary(v, t)


if __name__ == "__main__":
    (fetch if sys.argv[1] == "fetch" else report)(sys.argv[2])
