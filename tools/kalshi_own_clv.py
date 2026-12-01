"""Kalshi bets judged by KALSHI'S OWN price at the start (2026-11-30, Michael: "clv would be kalshi's
own book and how much it moved"): CLV = Kalshi's mid in the last minutes before the start, on our
side, vs what we paid (fee included). Same bets as tools/kalshi_backtest.py. Grouped by own-CLV too."""
import collections as C, glob, gzip, json, math, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..")); sys.path.insert(0, os.path.dirname(__file__))
import kalshi_backtest as K, prop_backtest as pb

def rows(kind):
    for fn in sorted(glob.glob(os.path.join(K.OUT, kind + "_*"))):
        x = json.load(gzip.open(fn)); lg = K.LG[x["event"].split(":")[0]]
        by = {}
        if kind == "props":
            hr = json.load(gzip.open(os.path.join(K.ROOT, "data", "owls_hist", x["event"].replace("/", "_").replace(":", "_") + ".json.gz")))["rows"]
            for p, c, bk, ln, o, u, t in hr:
                st = K.PROP_STAT[lg].get(c)
                if st and bk in ("fanduel", "draftkings", "pinnacle"):
                    by.setdefault((pb.norm(p), st), []).append((pb.ts(t), bk, ln, o, u))
        for q in x["q"]:
            cs = [c for c in x["c"].get(q["ref"]) or [] if c[0] <= x["start"] and c[1] == c[1] and c[2] == c[2] and c[2] - c[1] <= .10]
            if not cs or x["start"] - cs[-1][0] > 900:
                continue
            close = (cs[-1][1] + cs[-1][2]) / 2
            if kind == "ml":
                fairs, mf = K.fair_series_ml(x), lambda p: .0175 * p * (1 - p)
            else:
                cur, fairs, mf = {}, [], lambda p: 0.0
                for t, bk, ln, o, u in sorted(by.get((q["player"], q["stat"]), [])):
                    cur[bk] = (ln, pb.two_way(o, u))
                    v = [p for ln2, p in cur.values() if ln2 == q["line"] and p]
                    if len(v) >= 2 and max(v) - min(v) <= .04:
                        fairs.append((t, pb.mean(v)))
            for r in K.simulate(x, q["ref"], fairs, mf):
                raw = r[3] - (K.tfee(r[3]) * .97 if r[0] == "TAKE" else 0)
                yield lg, kind, x["event"], r, close if r[2] == "yes" else 1 - close, raw

def show(name, v):
    pnl = [((1 if r[6] else 0) - r[3]) / r[3] for _, r, _, _ in v]
    by = {}
    for (e, *_), p in zip(v, pnl): by[e] = by.get(e, 0) + p
    z = sum(by.values()) / (math.sqrt(sum(a * a for a in by.values())) or 1)
    mv = [cl - raw for _, r, cl, raw in v]; net = [cl / r[3] - 1 for _, r, cl, _ in v]
    print(f"  {name:26s} {len(v):5d} bets | Kalshi moved our way {100*pb.mean([m > .0049 for m in mv]):3.0f}%, against {100*pb.mean([m < -.0049 for m in mv]):3.0f}%, avg {100*pb.mean(mv):+.2f}c vs price paid"
          f" | own CLV after fee {100*pb.mean(net):+5.1f}% | result {100*pb.mean(pnl):+5.1f}% (z {z:+.1f})")

G = C.defaultdict(list)
for lg, kind, e, r, cl, raw in list(rows("props")) + list(rows("ml")):
    G[(lg, kind, r[0], r[1])].append((e, r, cl, raw))
for k, v in sorted(G.items()):
    if len(v) >= 40 and k[3] in (.01, .02, .03, .05):
        show(f"{k[0]} {k[1]} {k[2]} {100*k[3]:.0f}", v)
print("\nDoes Kalshi's own CLV predict the result? (all TAKE 1% + POST 1 props)")
A = G[("NBA", "props", "TAKE", .01)] + G[("NBA", "props", "POST", .01)] + G[("NFL", "props", "TAKE", .01)] + G[("NFL", "props", "POST", .01)]
for nm, f in (("moved 2c+ our way", lambda m: m >= .0199), ("moved 0.5-2c our way", lambda m: .0049 < m < .0199), ("flat", lambda m: abs(m) <= .0049), ("moved against", lambda m: m < -.0049)):
    show(nm, [a for a in A if f(a[2] - a[3])])
