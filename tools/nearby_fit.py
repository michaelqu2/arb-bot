"""How accurate is a pick'em fair price built from books at a NEARBY number, and what's the best way to build it?
(2026-12-04, Michael: "more accurate for estimate line"). Read-only.

Data: the pick'em lab (bot/pickem_lab.py, table pk_lab in data/arb_bot.db): every Underdog/Sleeper/Pick6 line with every
book's own number and devigged over chance in the last 30 min before the start, and the real stat. For each graded line
where some book quotes a DIFFERENT number (within max(1, 20% of the line)) we build an estimate at the app's number from
those books only, and score it two ways:
  - vs the books AT the app's number (their average) when 2+ are there: low-noise "what the market says";
  - vs what happened (log loss), counted per game for the range.
Methods are fitted on the earlier half of games and scored on the later half.
    .venv/bin/python tools/nearby_fit.py
"""
from __future__ import annotations

import collections as C
import json
import math
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import line_shift  # noqa: E402

DB = os.path.join(os.path.dirname(__file__), "..", "data", "arb_bot.db")
lg = lambda p: math.log(p / (1 - p))  # noqa: E731
ex = lambda z: 1 / (1 + math.exp(-z))  # noqa: E731


def load():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=60)
    out = []
    for key, app, league, ev, start, stat, ls, line, fj, lj, res in c.execute(
            "SELECT key, app, league, event_id, start_ts, stat, ls_stat, line, first_json, last_json, result FROM pk_lab WHERE result IN ('over','under')"):
        j = json.loads(lj or fj or "{}")
        q = j.get("q") or {}
        at = [v[1] for v in q.values() if abs(v[0] - line) < 1e-9]
        near = [(b, v[0], v[1]) for b, v in q.items() if abs(v[0] - line) > 1e-9 and abs(v[0] - line) <= max(1.0, .2 * line)]
        if not near or not ls:
            continue
        out.append({"g": ev, "t": start, "lg": league, "stat": ls, "line": line, "at": at, "near": near, "y": res == "over",
                    "prop": key.rsplit("|", 2)[0]})
    # one row per prop (several apps share it)
    seen, uniq = set(), []
    for r in out:
        k = (r["prop"], r["line"])
        if k not in seen:
            seen.add(k)
            uniq.append(r)
    return uniq


def moved(r, which=None):
    vals = []
    for b, l2, p2 in r["near"]:
        if which and b not in which:
            continue
        q = line_shift.prob_at_line(p2, l2, r["line"], "higher", r["stat"])
        if q is not None and .03 <= q <= .97:
            vals.append((abs(l2 - r["line"]), q, p2, l2))
    return vals


def interp(r):
    """Books on BOTH sides of the app's number: straight line between them in log-odds."""
    lo = [(l2, p2) for _, l2, p2 in r["near"] if l2 < r["line"]]
    hi = [(l2, p2) for _, l2, p2 in r["near"] if l2 > r["line"]]
    if not lo or not hi:
        return None
    a = max(lo)
    b = min(hi)
    pa = sum(p for l, p in lo if l == a[0]) / sum(1 for l, p in lo if l == a[0])
    pb = sum(p for l, p in hi if l == b[0]) / sum(1 for l, p in hi if l == b[0])
    if not (.01 < pa < .99 and .01 < pb < .99):
        return None
    w = (r["line"] - a[0]) / (b[0] - a[0])
    return ex((1 - w) * lg(pa) + w * lg(pb))


def nearby_trust(jump, line):
    from bot.ev_screener import nearby_trust as nt
    return nt(jump, line)


def methods(r):
    mv = moved(r)
    if not mv:
        return {}
    raw = sum(q for _, q, _, _ in mv) / len(mv)
    jump = sum(abs(q - p2) for _, q, p2, _ in mv) / len(mv)
    out = {"raw": raw}
    t = nearby_trust(jump, r["line"])
    if t:
        out["current"] = .5 + t[0] * (raw - .5)
    dmin = min(d for d, *_ in mv)
    nn = [q for d, q, _, _ in mv if d == dmin]
    out["nearest"] = sum(nn) / len(nn)
    out["logit_mean"] = ex(sum(lg(q) for _, q, _, _ in mv) / len(mv))
    ip = interp(r)
    out["interp_else_raw"] = ip if ip is not None else raw
    out["jump"] = jump
    out["dist"] = dmin
    return out


def ll(p, y):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return -(math.log(p) if y else math.log(1 - p))


def fit_slope(rows, key, group):
    """Logistic slope on logit(estimate) per group, by a small grid search (no extra packages)."""
    out = {}
    for gk, rs in group(rows).items():
        best = None
        for k in [x / 100 for x in range(30, 131, 5)]:
            s = sum(ll(ex(k * lg(min(max(r["m"][key], .02), .98))), r["y"]) for r in rs)
            if best is None or s < best[0]:
                best = (s, k)
        out[gk] = (best[1], len(rs))
    return out


def score(rows, f):
    """(log loss, its 95% range by game, mean abs gap to the books at the number (2+ there), n, games)."""
    g = C.defaultdict(list)
    gaps = []
    for r in rows:
        p = f(r)
        if p is None:
            continue
        g[r["g"]].append(ll(p, r["y"]))
        if len(r["at"]) >= 2:
            gaps.append(abs(p - sum(r["at"]) / len(r["at"])))
    vals = [v for vs in g.values() for v in vs]
    if not vals:
        return None
    return sum(vals) / len(vals), len(vals), len(g), (sum(gaps) / len(gaps) if gaps else None), len(gaps)


def main():
    rows = load()
    for r in rows:
        r["m"] = methods(r)
    rows = [r for r in rows if r["m"]]
    games = sorted({(r["t"], r["g"]) for r in rows})
    cut = games[len(games) // 2][0]
    E, L = [r for r in rows if r["t"] < cut], [r for r in rows if r["t"] >= cut]
    noat = [r for r in rows if not r["at"]]
    print(f"{len(rows)} graded lines with a book at a nearby number ({len(games)} games); {len(noat)} of them have NO book at the app's number "
          f"(the only case the estimate is used). Earlier half {len(E)}, later half {len(L)}.\n")
    band = lambda r: "line<2" if r["line"] < 2 else "line 2-6" if r["line"] < 6 else "line 6+"  # noqa: E731
    fam = lambda r: r["stat"].split("_")[0] if "_" in r["stat"] else r["stat"]  # noqa: E731

    def grp(by):
        def f(rs):
            d = C.defaultdict(list)
            for r in rs:
                d[by(r)].append(r)
            return d
        return f
    slopes_b = fit_slope(E, "raw", grp(band))
    slopes_bs = fit_slope(E, "raw", grp(lambda r: (band(r), fam(r))))
    slopes_bj = fit_slope(E, "raw", grp(lambda r: (band(r), "jump<.1" if r["m"]["jump"] < .1 else "jump<.2" if r["m"]["jump"] < .2 else "jump.2+")))
    slopes_ib = fit_slope(E, "interp_else_raw", grp(lambda r: (band(r), "interp" if interp(r) is not None else "shape")))
    print("fitted slopes (1 = trust the raw estimate, <1 = pull toward 50%):")
    for k, (s, n) in sorted(slopes_bj.items()):
        print(f"   {str(k):34} x{s:.2f}  ({n} lines)")
    for k, (s, n) in sorted(slopes_ib.items()):
        print(f"   {str(k):34} x{s:.2f}  ({n} lines)")

    def sl(table, key, kf):
        def f(r):
            k = kf(r)
            s = table.get(k, (1.0, 0))[0] if table.get(k, (1, 0))[1] >= 40 else 1.0
            return ex(s * lg(min(max(r["m"][key], .02), .98)))
        return f
    M = {
        "50/50 (no information)": lambda r: .5,
        "raw shape estimate": lambda r: r["m"]["raw"],
        "CURRENT (shape + trust table)": lambda r: r["m"].get("current"),
        "nearest number only": lambda r: r["m"]["nearest"],
        "log-odds average": lambda r: r["m"]["logit_mean"],
        "between two numbers, else shape": lambda r: r["m"]["interp_else_raw"],
        "shape, fitted pull by line size": sl(slopes_b, "raw", band),
        "shape, fitted pull by line size + jump": sl(slopes_bj, "raw", lambda r: (band(r), "jump<.1" if r["m"]["jump"] < .1 else "jump<.2" if r["m"]["jump"] < .2 else "jump.2+")),
        "shape, fitted pull by line size + stat": sl(slopes_bs, "raw", lambda r: (band(r), fam(r))),
        "between/shape, fitted pull": sl(slopes_ib, "interp_else_raw", lambda r: (band(r), "interp" if interp(r) is not None else "shape")),
    }
    for name, part in (("LATER HALF, every line", L), ("LATER HALF, no book at the app's number", [r for r in L if not r["at"]])):
        print(f"\n{name}: log loss (lower = better) | avg gap to the books AT the number")
        for k, f in M.items():
            s = score(part, f)
            if s:
                print(f"   {k:42} {s[0]:.4f}  ({s[1]} lines, {s[2]} games) | gap {'-' if s[3] is None else f'{100 * s[3]:.1f} pts'} ({s[4]})")
    # calibration of the best candidates on the later half, no-book-at-number lines
    print("\ncalibration, later half (said -> happened), lines with NO book at the number:")
    part = [r for r in L if not r["at"]]
    for k in ("CURRENT (shape + trust table)", "between/shape, fitted pull", "shape, fitted pull by line size + jump"):
        b = C.defaultdict(lambda: [0, 0, 0.0])
        for r in part:
            p = M[k](r)
            if p is None:
                continue
            side = max(p, 1 - p)
            hit = r["y"] if p >= .5 else not r["y"]
            key = min(int(side * 20) / 20, .85)
            b[key][0] += 1
            b[key][1] += hit
            b[key][2] += side
        print("   " + k)
        for key in sorted(b):
            n, h, s = b[key]
            print(f"      {100 * key:3.0f}%+  {n:5}  said {100 * s / n:5.1f}%  hit {100 * h / n:5.1f}%")
    json.dump({"band_jump": {str(k): v for k, v in slopes_bj.items()}, "interp": {str(k): v for k, v in slopes_ib.items()},
               "band": slopes_b}, open("/private/tmp/claude-501/s/566347459395/scratchpad/nearby_slopes.json", "w"), default=str)


if __name__ == "__main__":
    main()
