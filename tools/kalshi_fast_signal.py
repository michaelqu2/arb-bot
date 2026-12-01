"""React to a sportsbook move within a minute: enter Kalshi at the NEXT minute's ask (take) when FanDuel /
DraftKings / Pinnacle just moved and Kalshi hasn't. Split halves; own CLV (Kalshi's closing mid)."""
import bisect, collections as C, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..")); sys.path.insert(0, os.path.dirname(__file__))
import kalshi_backtest as K, kalshi_move_signals as M, prop_backtest as pb
from bot import line_shift

INV = {v: k for lg in K.PROP_STAT.values() for k, v in lg.items()}
G = C.defaultdict(list)
def at_line(bk_line, p, L, stat):
    if bk_line == L: return p
    if abs(bk_line - L) > max(1.0, .2 * L): return None
    return line_shift.prob_at_line(p, bk_line, L, "higher", pb.LS.get(INV.get(stat)))
starts = []
for lg, x, q, cs, se in M.load():
    T = [c[0] for c in cs]; L = q["line"]; close = (cs[-1][1] + cs[-1][2]) / 2; won = x["res"][q["ref"]] == "yes"
    starts.append((x["start"], x["event"]))
    hist = C.defaultdict(list); done = set()
    for t, bk, ln, p in se:
        if not p: continue
        v = at_line(ln, p, L, q["stat"])
        if v is None: continue
        h = hist[bk]; prev = [a for a in h if t - a[0] <= 24 * 3600]
        h.append((t, v))
        if not prev or t > x["start"] - 600 or t < x["start"] - 6 * 3600: continue
        d = v - prev[-1][1]
        i = bisect.bisect_left(T, t + 60)                   # the first full minute after the move
        if i >= len(cs) or T[i] - t > 180: continue
        j = bisect.bisect_right(T, t - 300) - 1
        if j < 0 or t - T[j] > 1200: continue
        now, b, a = (cs[i][1] + cs[i][2]) / 2, cs[i][1], cs[i][2]
        k = now - (cs[j][1] + cs[j][2]) / 2
        if not .05 < now < .95 or a - b > .04: continue
        others = [hh[-1][1] for o, hh in hist.items() if o != bk and hh and t - hh[-1][0] < 6 * 3600]
        s = 1 if d > 0 else -1
        kb = (cs[j][1] + cs[j][2]) / 2
        still = k * s < abs(d) / 3
        g0 = (prev[-1][1] - kb) * s              # book minus Kalshi BEFORE the move, in the move's direction
        fresh = t - prev[-1][0] <= 1800
        agree = [o for o in others if (o - now) * s > 0]
        for m in (.015, .03, .05, .08):
            if abs(d) < m: continue
            for tag, ok in (("any book moved", True), ("moved, Kalshi didn't", k * s < abs(d) / 3), ("moved, Kalshi didn't, other books agree", k * s < abs(d) / 3 and others and len(agree) == len(others)),
                            ("moved, Kalshi didn't, new price past Kalshi", k * s < abs(d) / 3 and (v - now) * s >= .01),
                            ("AGREED before (1.5pt), moved, Kalshi didn't", still and abs(g0) <= .015),
                            ("AGREED before, moved within 30m, Kalshi didn't", still and abs(g0) <= .015 and fresh),
                            ("book was BEHIND (2pt+ the other way)", still and g0 <= -.02),
                            ("book was already AHEAD (2pt+)", still and g0 >= .02)):
                key = (tag, m, s)
                if not ok or key in done: continue
                done.add(key)
                ask = a if s > 0 else 1 - b; mid = now if s > 0 else 1 - now; cl = close if s > 0 else 1 - close
                G[(bk, tag, m)].append((x["event"], ask + K.tfee(ask), cl, won if s > 0 else not won, cl - mid, x["start"]))
                G[("all", tag, m)].append((x["event"], ask + K.tfee(ask), cl, won if s > 0 else not won, cl - mid, x["start"]))
cut = sorted(set(starts))[len(set(starts)) // 2][0]
for key, v in sorted(G.items(), key=lambda kv: (kv[0][0] != "all", kv[0])):
    a, b = M.stat([r[:5] for r in v if r[5] < cut]), M.stat([r[:5] for r in v if r[5] >= cut])
    if a and b and (key[0] == "all" or key[1] == "moved, Kalshi didn't" or key[1][:2] in ("AG", "bo") and key[0] in ("fanduel", "pinnacle")):
        print(f"{key[0]:10s} {100*key[2]:3.1f}pt {key[1]:46s} | 1st {a[0]:5d} moved {a[1]:+.2f}c CLV {a[3]:+5.1f}% | 2nd {b[0]:5d} moved {b[1]:+.2f}c CLV {b[3]:+5.1f}% (z {b[4]:+.1f}) result {b[5]:+6.1f}%")
