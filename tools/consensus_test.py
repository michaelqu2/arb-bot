"""Does it help when SEVERAL books say Kalshi is off? (2026-12-01, Michael)
Part 1: past props (pregame), FanDuel / DraftKings / Pinnacle at Kalshi's exact number. Part 2: recorded simulation bets on
exchanges, pregame + live, by how many books (opposite-side prices stored at the bet) say the price is +EV. Own CLV = the
exchange's own price later. z over games."""
import bisect, collections as C, json, math, os, sqlite3, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..")); sys.path.insert(0, os.path.dirname(__file__))


def zed(pairs):
    by = C.defaultdict(float)
    for e, x in pairs: by[e] += x
    return sum(by.values()) / (math.sqrt(sum(a * a for a in by.values())) or 1)


mean = lambda v: sum(v) / len(v) if v else float("nan")


def part1():
    import kalshi_backtest as K, kalshi_move_signals as M
    G, starts = C.defaultdict(list), []
    for lg, x, q, cs, se in M.load():
        T = [c[0] for c in cs]; ts = [a[0] for a in se]; L = q["line"]; close = (cs[-1][1] + cs[-1][2]) / 2; won = x["res"][q["ref"]] == "yes"
        starts.append(x["start"]); done = set()
        for k in range(72):
            t = x["start"] - 6 * 3600 + 300 * k
            if t > x["start"] - 900: break
            i = bisect.bisect_right(T, t) - 1
            if i < 0 or t - T[i] > 300 or cs[i][2] - cs[i][1] > .04: continue
            b, a = cs[i][1], cs[i][2]; mid = (a + b) / 2
            if not .05 < mid < .95: continue
            at = {bk: p for bk, (ln, p, tt) in M.book_at(se, ts, t, L).items() if ln == L and p and t - tt < 6 * 3600}
            for s in (1, -1):
                ask = a if s > 0 else 1 - b; cost = ask + K.tfee(ask)
                ev = {bk: (p if s > 0 else 1 - p) / cost - 1 for bk, p in at.items()}
                for nm, need in (("FanDuel alone", ("fanduel",)), ("DraftKings alone", ("draftkings",)), ("Pinnacle alone", ("pinnacle",)),
                                 ("FD + DK both", ("fanduel", "draftkings")), ("all three", ("fanduel", "draftkings", "pinnacle"))):
                    for m in (.01, .03):
                        if all(z in ev and ev[z] >= m for z in need) and (nm, m, s) not in done and max(ev.values()) < .25:
                            done.add((nm, m, s))
                            G[(nm, m)].append((x["event"], x["start"], cost, (close if s > 0 else 1 - close), mid if s > 0 else 1 - mid, won if s > 0 else not won, mean([ev[z] for z in need])))
    cut = sorted(set(starts))[len(set(starts)) // 2]
    print("PART 1 past props, pregame (each book in the group says +EV by this much)")
    for (nm, m), v in sorted(G.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        for tag, w in (("1st half", [r for r in v if r[1] < cut]), ("2nd half", [r for r in v if r[1] >= cut])):
            if len(w) >= 15:
                print(f"{nm:17s} {100*m:.0f}%+ {tag} n={len(w):5d} | books' EV {100*mean([r[6] for r in w]):+.1f}% | Kalshi moved our way {100*mean([r[3]-r[4] for r in w]):+.2f}c"
                      f" | own CLV {100*mean([r[3]/r[2]-1 for r in w]):+.1f}% | result {100*mean([r[5]/r[2]-1 for r in w]):+.1f}% (z {zed([(r[0], r[5]/r[2]-1) for r in w]):+.1f})")


def imp(o): return 100 / (o + 100) if o > 0 else -o / (-o + 100)


SKIP = {"kalshi", "kalshi_bot", "polymarket", "polymarket_bot", "cdna", "underdogpredict", "fliff", "prizepicks", "underdog", "sleeper", "sugarhouse"}


def part2():
    c = sqlite3.connect("file:data/arb_bot.db?mode=ro", uri=True); c.row_factory = sqlite3.Row
    mk = C.defaultdict(dict)
    for r in c.execute("SELECT m.* FROM sim_marks m JOIN sim_bets b ON b.id=m.bet_id WHERE b.book IN ('kalshi','kalshi_bot','polymarket_bot','cdna')"):
        mk[r["bet_id"]][r["offset_s"]] = r
    seen, G = set(), C.defaultdict(list)
    for r in c.execute("SELECT * FROM sim_bets WHERE kind='ev' AND book IN ('kalshi','kalshi_bot','polymarket_bot','cdna') AND (result IS NULL OR result!='unresolvable') ORDER BY placed_ts"):
        k = (r["phase"], r["bet_key"].split("~")[-1], r["book"].replace("kalshi_bot", "kalshi"))
        if k in seen: continue
        seen.add(k)
        pr = (json.loads(r["opp_json"]) or {}).get("prices") if r["opp_json"] else None
        cost = 1 / r["eff_decimal"]
        ch = {b: 1 - imp(o) + .0225 for b, o in (pr or {}).items() if b not in SKIP}        # opposite price with ~half of a 4.5% margin
        n, yes = len(ch), sum(p > cost for p in ch.values())
        grp = "no other books" if n < 3 else "under half agree" if yes / n < .5 else "half to 90% agree" if yes / n < .9 else f"90%+ of {'3-7' if n < 8 else '8+'} books agree"
        m = mk.get(r["id"], {}); mv = {}
        for off in (30, 60, 300):
            x = m.get(off)
            if x is not None and x["book_odds"] and x["book_opp_odds"] and (x["book_line"] is None or r["line"] is None or abs(x["book_line"] - r["line"]) < 1e-9):
                mv[off] = (imp(x["book_odds"]) + 1 - imp(x["book_opp_odds"])) / 2
        cl = None
        if r["phase"] == "pregame" and r["close_odds"] and r["close_opp_odds"] and r["close_ts"] and r["start_ts"] and abs(r["start_ts"] - r["close_ts"]) < 900:
            cl = (imp(r["close_odds"]) + 1 - imp(r["close_opp_odds"])) / 2
        res = {"win": 1 / cost - 1, "loss": -1.0}.get(r["result"])
        G[(r["phase"], grp)].append((r["event_id"], cost, mv, cl, res, r["ev"]))
        G[(r["phase"], "ALL")].append((r["event_id"], cost, mv, cl, res, r["ev"]))
    print("\nPART 2 recorded simulation bets on Kalshi / Polymarket / Crypto.com (each line once per exchange)")
    for (ph, g), v in sorted(G.items()):
        s = f"{ph:8s} {g:24s} n={len(v):4d} games {len({x[0] for x in v}):3d} EV at bet {100*mean([x[5] for x in v]):+.1f}%"
        if ph == "live":
            for off in (60, 300):
                w = [x for x in v if off in x[2]]
                if len(w) >= 10: s += f" | exchange's own price {off}s later vs cost {100*mean([x[2][off]/x[1]-1 for x in w]):+.1f}% (n {len(w)})"
        else:
            w = [x for x in v if x[3] is not None]
            if len(w) >= 5: s += f" | own CLV {100*mean([x[3]/x[1]-1 for x in w]):+.1f}% (n {len(w)})"
        w = [x for x in v if x[4] is not None]
        if len(w) >= 5:
            s += f" | result {100*mean([x[4] for x in w]):+.1f}% (n {len(w)}, z vs 0 {zed([(x[0], x[4]) for x in w]):+.1f}, vs expected {zed([(x[0], x[4]-x[5]) for x in w]):+.1f})"
        print(s)


part2()
part1()
