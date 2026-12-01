"""What comes BEFORE a Kalshi prop price moves? (2026-11-30, Michael: "test when does kalshi move my way")

Every 5 min, 6 h to 15 min before the start, for each past prop market (tools/kalshi_backtest.py data):
signals known then -> Kalshi's own mid at the start. Rules are ranked on the EARLIER half of the games and
re-measured on the LATER half. Cost: buying pays the ask + taker fee; posting pays our price, no fee on props.
Own CLV = Kalshi's closing mid on our side / cost - 1. One entry per market and side per rule.
"""
import bisect, collections as C, glob, gzip, json, math, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..")); sys.path.insert(0, os.path.dirname(__file__))
import kalshi_backtest as K, prop_backtest as pb

def load():
    for fn in sorted(glob.glob(os.path.join(K.OUT, "props_*"))):
        x = json.load(gzip.open(fn)); lg = K.LG[x["event"].split(":")[0]]
        hr = json.load(gzip.open(os.path.join(K.ROOT, "data", "owls_hist", x["event"].replace("/", "_").replace(":", "_") + ".json.gz")))["rows"]
        by = {}
        for p, c, bk, ln, o, u, t in hr:
            st = K.PROP_STAT[lg].get(c)
            if st and bk in ("fanduel", "draftkings", "pinnacle"):
                by.setdefault((pb.norm(p), st), []).append((pb.ts(t), bk, ln, pb.two_way(o, u)))
        for q in x["q"]:
            cs = [c for c in x["c"].get(q["ref"]) or [] if c[0] <= x["start"] and c[1] == c[1] and c[2] == c[2] and 0 < c[2] - c[1] <= .10]
            if len(cs) < 60 or x["start"] - cs[-1][0] > 900 or x["res"].get(q["ref"]) not in ("yes", "no"):
                continue
            yield lg, x, q, cs, sorted(by.get((q["player"], q["stat"]), []))

def book_at(series, ts, t, line):
    """{book: chance} at t for books at this line."""
    cur = {}
    for tt, bk, ln, p in series[:bisect.bisect_right(ts, t)]:
        cur[bk] = (ln, p, tt)
    return cur

def samples():
    out = []
    for lg, x, q, cs, se in load():
        T = [c[0] for c in cs]; mid = [(c[1] + c[2]) / 2 for c in cs]
        ts = [a[0] for a in se]; close = mid[-1]; L = q["line"]
        def m(t):
            i = bisect.bisect_right(T, t) - 1
            return mid[i] if i >= 0 and t - T[i] <= 600 else None
        for k in range(72):
            t = x["start"] - 6 * 3600 + 300 * k
            if t > x["start"] - 900: break
            i = bisect.bisect_right(T, t) - 1
            if i < 0 or t - T[i] > 300 or not .06 < mid[i] < .94: continue
            now, b, a = mid[i], cs[i][1], cs[i][2]
            cur = book_at(se, ts, t, L)
            at = {bk: p for bk, (ln, p, _) in cur.items() if ln == L and p}
            soft = [p for bk, p in at.items() if bk != "pinnacle"]
            o30 = book_at(se, ts, t - 1800, L); o10 = book_at(se, ts, t - 600, L)
            def chg(old, keys):
                v = [at[k2] - old[k2][1] for k2 in keys if k2 in at and k2 in old and old[k2][0] == L and old[k2][1]]
                return pb.mean(v) if v else None
            mainmv = [cur[bk][0] - o30[bk][0] for bk in cur if bk in o30]
            r = {"lg": lg, "ev": x["event"], "start": x["start"], "ref": q["ref"], "t": t, "h": (x["start"] - t) / 3600, "mid": now, "bid": b, "ask": a,
                 "close": close, "won": x["res"][q["ref"]] == "yes", "stat": q["stat"], "vol30": sum(c[5] for c in cs[max(0, i - 30):i + 1]),
                 "k10": now - m(t - 600) if m(t - 600) else None, "k60": now - m(t - 3600) if m(t - 3600) else None, "k30": now - m(t - 1800) if m(t - 1800) else None,
                 "gap": pb.mean(soft) - now if len(soft) >= 2 else None, "pgap": at["pinnacle"] - now if "pinnacle" in at else None,
                 "b10": chg(o10, ("fanduel", "draftkings")), "b30": chg(o30, ("fanduel", "draftkings")), "p30": chg(o30, ("pinnacle",)),
                 "line30": pb.mean(mainmv) if mainmv else 0.0, "nextlo": None}
            # trade-through in the next 5 min, for posting
            nx = cs[i + 1:i + 6]
            r["lo"] = min([c[3] for c in nx if c[3] == c[3] and c[5] > 0] or [9]); r["hi"] = max([c[4] for c in nx if c[4] == c[4] and c[5] > 0] or [-9])
            out.append(r)
    return out

def reg(S, names, y="close"):
    print("How far Kalshi then moves to its closing price, per point of each signal (clustered by game):")
    for n in names:
        v = [r for r in S if r[n] is not None and r["h"] <= 6]
        sxx = sum(r[n] ** 2 for r in v)
        if not sxx: continue
        b = sum(r[n] * (r["close"] - r["mid"]) for r in v) / sxx
        g = C.defaultdict(float)
        for r in v: g[r["ev"]] += r[n] * (r["close"] - r["mid"] - b * r[n])
        se = math.sqrt(sum(a * a for a in g.values())) / sxx
        print(f"   {n:7s} n={len(v):7d}  {b:+.3f} per point (z {b/se:+.1f})")

RULES = {}
for x in (.02, .03, .05, .08):
    RULES[f"Kalshi rose {100*x:.0f}c in 10 min, follow"] = lambda r, x=x: 1 if (r["k10"] or 0) >= x else -1 if (r["k10"] or 0) <= -x else 0
    RULES[f"Kalshi rose {100*x:.0f}c in 10 min, fade"] = lambda r, x=x: -1 if (r["k10"] or 0) >= x else 1 if (r["k10"] or 0) <= -x else 0
    RULES[f"Kalshi rose {100*x:.0f}c in 60 min, follow"] = lambda r, x=x: 1 if (r["k60"] or 0) >= x else -1 if (r["k60"] or 0) <= -x else 0
    RULES[f"Kalshi rose {100*x:.0f}c in 60 min, fade"] = lambda r, x=x: -1 if (r["k60"] or 0) >= x else 1 if (r["k60"] or 0) <= -x else 0
for x in (.01, .02, .03, .04):
    RULES[f"books {100*x:.0f}pts above Kalshi, follow"] = lambda r, x=x: 0 if r["gap"] is None else 1 if r["gap"] >= x else -1 if r["gap"] <= -x else 0
    RULES[f"books {100*x:.0f}pts above Kalshi, fade"] = lambda r, x=x: 0 if r["gap"] is None else -1 if r["gap"] >= x else 1 if r["gap"] <= -x else 0
    RULES[f"Pinnacle {100*x:.0f}pts above Kalshi, follow"] = lambda r, x=x: 0 if r["pgap"] is None else 1 if r["pgap"] >= x else -1 if r["pgap"] <= -x else 0
    RULES[f"books rose {100*x:.0f}pts in 10 min, Kalshi didn't"] = lambda r, x=x: 0 if r["b10"] is None or r["k10"] is None else 1 if r["b10"] >= x and r["k10"] < x / 2 else -1 if r["b10"] <= -x and r["k10"] > -x / 2 else 0
    RULES[f"books rose {100*x:.0f}pts in 30 min, Kalshi didn't"] = lambda r, x=x: 0 if r["b30"] is None or r["k30"] is None else 1 if r["b30"] >= x and r["k30"] < x / 2 else -1 if r["b30"] <= -x and r["k30"] > -x / 2 else 0
    RULES[f"Pinnacle rose {100*x:.0f}pts in 30 min, Kalshi didn't"] = lambda r, x=x: 0 if r["p30"] is None or r["k30"] is None else 1 if r["p30"] >= x and r["k30"] < x / 2 else -1 if r["p30"] <= -x and r["k30"] > -x / 2 else 0
RULES["a book raised its main line in 30 min, Kalshi <1c"] = lambda r: 0 if r["k30"] is None else 1 if r["line30"] >= .5 and r["k30"] < .01 else -1 if r["line30"] <= -.5 and r["k30"] > -.01 else 0
RULES["always buy NO (under)"] = lambda r: -1
RULES["always buy YES (over)"] = lambda r: 1

def run(S, rule, how):
    seen, out = set(), []
    for r in S:
        s = rule(r)
        if not s or (r["ref"], s) in seen: continue
        ask = r["ask"] if s > 0 else 1 - r["bid"]; mid = r["mid"] if s > 0 else 1 - r["mid"]; cl = r["close"] if s > 0 else 1 - r["close"]
        if how == "take": cost = ask + K.tfee(ask)
        else:
            q = round(mid - .005 - 1e-9, 2) if how == "post" else round(mid - .03, 2)
            if q >= ask: q = round(ask - .01, 2)
            if q < .03 or not (r["lo"] < q - 1e-9 if s > 0 else 1 - r["hi"] < q - 1e-9): continue
            cost = q
        if not .04 < cost < .96: continue
        seen.add((r["ref"], s))
        out.append((r["ev"], cost, cl, (r["won"] if s > 0 else not r["won"]), cl - mid))
    return out

def stat(o):
    if len(o) < 30: return None
    def z(v):
        g = C.defaultdict(float)
        for (e, *_), x in zip(o, v): g[e] += x
        return sum(g.values()) / (math.sqrt(sum(a * a for a in g.values())) or 1)
    clv = [cl / c - 1 for _, c, cl, _, _ in o]; roi = [(1 if w else 0) / c - 1 for _, c, _, w, _ in o]
    return len(o), 100 * pb.mean([m for *_, m in o]), 100 * pb.mean([m > .0049 for *_, m in o]), 100 * pb.mean(clv), z(clv), 100 * pb.mean(roi), z(roi)

if __name__ == "__main__":
    S = samples()
    evs = sorted({(r["start"], r["ev"]) for r in S}); cut = evs[len(evs) // 2][0]
    A, Bt = [r for r in S if r["start"] < cut], [r for r in S if r["start"] >= cut]
    print(len(S), "5-minute readings,", len({r["ref"] for r in S}), "markets,", len(evs), "games; first half / second half:", len(A), len(Bt))
    reg(S, ["k10", "k30", "k60", "gap", "pgap", "b10", "b30", "p30", "line30"])
    for how in ("take", "post", "deep"):
        R = []
        for n, f in RULES.items():
            a, b = stat(run(A, f, how)), stat(run(Bt, f, how))
            if a and b: R.append((a[3], n, a, b))
        R.sort(reverse=True)
        print(f"\n{ {'take': 'BUY at the ask (fee)', 'post': 'POST at about the mid (no fee), filled only if traded through', 'deep': 'POST 3c under the mid'}[how] } - best 12 on the first half, then the second half")
        for _, n, a, b in R[:12]:
            print(f"  {n:48s} | 1st {a[0]:5d} moved {a[1]:+.2f}c CLV {a[3]:+5.1f}% (z {a[4]:+.1f}) result {a[5]:+6.1f}% | 2nd {b[0]:5d} moved {b[1]:+.2f}c CLV {b[3]:+5.1f}% (z {b[4]:+.1f}) result {b[5]:+6.1f}% (z {b[6]:+.1f})")
