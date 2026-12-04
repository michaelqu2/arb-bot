"""Backtest of "follow a sportsbook's move on Kalshi" over every past game we have (2026-12-03, Michael: "give more
nights as well with other sportsbook too. lets see if we can have a profitable method here"). Read-only.

The live recorder (bot/move_lab.py rule A) has only ~2 nights of results. This replays the same rule over the
history already downloaded: Kalshi player-prop minute bid/ask + result (tools/kalshi_backtest.py -> data/kalshi_hist,
~455 NBA/NFL games) and FanDuel / DraftKings / Pinnacle prop price history (Owls -> data/owls_hist). Owls' history
has only those three books; other books (Caesars, Circa, Novig...) are recorded live from now on.

Rule (same as live rule A): at Kalshi's own line, the book's no-vig chance moves `--move` (3) pts or more vs its
previous reading; before the move the book and Kalshi's mid agreed within 1.5 pts; Kalshi hasn't moved a third of the
way since; 10 min - 6 h before the start; Kalshi gap <= 4c, mid 5-95c. We buy Kalshi on the side the book moved
toward at the NEXT full minute's ask + taker fee (what you could really have done). One bet per market and side.
Controls: the same move when the book was BEHIND Kalshi (only catching up) - should not make money.

Every result is counted per game (props of one game win or lose together), and split into the earlier and the later
half of the games: a real effect shows in both halves. Also: same with a resting bid at the next minute's bid (no
fee on props) - a BEST case, since a resting bid doesn't always fill.
    .venv/bin/python tools/follow_backtest.py [--move 0.03] [--exact]
"""
from __future__ import annotations

import argparse
import bisect
import collections as C
import math
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
import kalshi_backtest as K  # noqa: E402
import kalshi_move_signals as M  # noqa: E402
import prop_backtest as pb  # noqa: E402

from bot import line_shift  # noqa: E402

INV = {v: k for lg in K.PROP_STAT.values() for k, v in lg.items()}


def at_line(bk_line, p, L, stat, exact):
    if bk_line == L:
        return p
    if exact or abs(bk_line - L) > max(1.0, .2 * L):
        return None
    return line_shift.prob_at_line(p, bk_line, L, "higher", pb.LS.get(INV.get(stat)))


def run(move: float, exact: bool):
    bets = C.defaultdict(list)          # (book, kind) -> [bet]
    for lg, x, q, cs, se in M.load():
        T = [c[0] for c in cs]
        L, won_yes = q["line"], x["res"][q["ref"]] == "yes"
        close = (cs[-1][1] + cs[-1][2]) / 2
        prev: dict = {}
        done = set()
        for t, bk, ln, p in se:
            if not p:
                continue
            v = at_line(ln, p, L, q["stat"], exact)
            if v is None:
                continue
            last, prev[bk] = prev.get(bk), (t, v)
            if not last or t - last[0] > 24 * 3600 or not 600 <= x["start"] - t <= 6 * 3600:
                continue
            d = v - last[1]
            if abs(d) < move - 1e-9:
                continue
            j = bisect.bisect_right(T, last[0]) - 1          # Kalshi when the book's OLD price was up
            i = bisect.bisect_left(T, t + 60)                # the first full minute after the move
            if j < 0 or i >= len(cs) or T[i] - t > 180 or last[0] - T[j] > 1200:
                continue
            k0, kn = (cs[j][1] + cs[j][2]) / 2, (cs[i][1] + cs[i][2]) / 2
            b, a = cs[i][1], cs[i][2]
            if not .05 < kn < .95 or a - b > .04:
                continue
            s = 1 if d > 0 else -1
            g0 = (last[1] - k0) * s
            if (kn - k0) * s >= abs(d) / 3:
                continue                                     # Kalshi already followed
            kind = "agreed" if abs(g0) <= .015 else "behind (control)" if g0 <= -.02 else "ahead" if g0 >= .02 else None
            if not kind or (bk, kind, s) in done:
                continue
            done.add((bk, kind, s))
            ask, bid = (a, b) if s > 0 else (1 - b, 1 - a)
            # a resting bid at that bid fills (realistic, worst-case for us) only if within 30 min Kalshi's ask on our
            # side comes down to it - i.e. someone sells to us, usually because the price moved AGAINST us
            hit = None
            for c in cs[i + 1:]:
                if c[0] - T[i] > 1800 or c[0] > x["start"] - 60:
                    break
                if (c[2] if s > 0 else 1 - c[1]) <= bid + 1e-9:
                    hit = c[0]
                    break
            mid, cl = (kn, close) if s > 0 else (1 - kn, 1 - close)
            won = won_yes if s > 0 else not won_yes
            bets[(bk, kind)].append({"game": x["event"], "start": x["start"], "lg": lg, "cost": ask + K.tfee(ask), "bid": bid,
                                     "won": won, "move": cl - mid, "filled": hit is not None, "fair": (v if s > 0 else 1 - v), "d": abs(d)})
    return bets


def stat(bs, key):
    """(return per $1, low, high, games) counted per game."""
    if not bs:
        return None
    g = C.defaultdict(lambda: [0.0, 0.0])
    for b in bs:
        c = b[key] if key == "cost" else b["bid"]
        g[b["game"]][0] += float(b["won"]) - c
        g[b["game"]][1] += c
    tot, stake = sum(v[0] for v in g.values()), sum(v[1] for v in g.values())
    m = tot / stake
    se = math.sqrt(sum((v[0] - m * v[1]) ** 2 for v in g.values()) * len(g) / max(1, len(g) - 1)) / stake
    return m, m - 1.96 * se, m + 1.96 * se, len(g)


def line(lbl, bs):
    if not bs:
        return
    t, mk = stat(bs, "cost"), stat(bs, "bid")
    f = [b for b in bs if b["filled"]]
    rf = stat(f, "bid")
    wr = sum(b["won"] for b in bs) / len(bs)
    need = sum(b["cost"] for b in bs) / len(bs)
    mv = sum(b["move"] for b in bs) / len(bs)
    print(f"  {lbl:34} {len(bs):5} bets {t[3]:4} games | won {100 * wr:4.1f}% vs {100 * need:4.1f}% needed | "
          f"BUY {100 * t[0]:+6.1f}% ({100 * t[1]:+.0f}..{100 * t[2]:+.0f}) | REST if always filled {100 * mk[0]:+5.1f}% | "
          f"REST real fills {len(f) * 100 // len(bs):3}% filled, {'-' if not rf else f'{100 * rf[0]:+5.1f}% ({100 * rf[1]:+.0f}..{100 * rf[2]:+.0f})'} | Kalshi moved {100 * mv:+.1f}c")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--move", type=float, default=0.03)
    ap.add_argument("--exact", action="store_true", help="only the book's price at exactly Kalshi's line")
    a = ap.parse_args()
    t0 = time.time()
    bets = run(a.move, a.exact)
    allg = sorted({(b["start"], b["game"]) for v in bets.values() for b in v})
    cut = allg[len(allg) // 2][0]
    print(f"{len(allg)} games ({time.strftime('%b %d', time.localtime(allg[0][0]))} - {time.strftime('%b %d', time.localtime(allg[-1][0]))}), "
          f"move {100 * a.move:.0f}+ pts{' at the exact line only' if a.exact else ''}, {time.time() - t0:.0f}s\n"
          f"BUY = take Kalshi's ask + fee a minute after the move. REST = a bid at Kalshi's bid instead (no fee): 'if always filled' is the dream; 'real fills' counts it only when Kalshi's ask later came down to our bid within 30 min.")
    for bk in ("fanduel", "draftkings", "pinnacle"):
        for kind in ("agreed", "ahead", "behind (control)"):
            bs = bets.get((bk, kind)) or []
            if not bs:
                continue
            print(f"\n{bk.upper()} moved, it had {kind}:")
            line("all", bs)
            line("earlier half of games", [b for b in bs if b["start"] < cut])
            line("later half of games", [b for b in bs if b["start"] >= cut])
            for lg in sorted({b["lg"] for b in bs}):
                line(lg, [b for b in bs if b["lg"] == lg])
            if kind == "agreed":
                for lo, hi in ((0, .04), (.04, .06), (.06, 1)):
                    line(f"move {int(100 * lo)}-{int(100 * hi) if hi < 1 else ''} pts", [b for b in bs if lo <= b["d"] < hi])
    ag = [b for bk in ("fanduel", "draftkings", "pinnacle") for b in bets.get((bk, "agreed")) or []]
    seen, one = set(), []
    for b in sorted(ag, key=lambda b: b["start"]):
        k = (b["game"], b["cost"], b["won"])
        if k not in seen:
            seen.add(k)
            one.append(b)
    print("\nANY of the three books (agreed, then moved):")
    line("all", ag)


if __name__ == "__main__":
    main()
