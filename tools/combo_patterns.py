"""Which KINDS of Kalshi combos are mispriced? Buyer's view: actual wins vs wins the price paid expected,
luck counted per game (2026-12-03, Michael: "can we use some patterns ... to make combo"). Read-only, on
data/combo_study/fills.jsonl (settled YES-taker fills with every leg priced at the fill minute).
    .venv/bin/python tools/combo_patterns.py        (add any argument for the implied-leg / decided-leg checks)
"""
import json, math, os, re
from collections import defaultdict

ROOT = os.path.join(os.path.dirname(__file__), "..")
PROPS = ("PTS", "REB", "AST", "3PT", "PRA", "STL", "BLK", "2D", "3D", "REC", "YDS", "TD", "PASS", "RSH", "LONG", "SOG", "GOAL")


def parts(t):
    s = t.split("-")
    return s[0], s[1] if len(s) > 1 else "", s[2] if len(s) > 2 else ""


def kind(series):
    s = series.upper()
    if any(x in s for x in ("SPREAD",)):
        return "spread"
    if "TEAMTOTAL" in s:
        return "team total"
    if "TOTAL" in s:
        return "total"
    if s.endswith("GAME") or s.endswith("MATCH"):
        return "winner"
    if any(x in s for x in PROPS):
        return "player prop"
    return "other"


def main():
    rows = []
    for line in open(os.path.join(ROOT, "data", "combo_study", "fills.jsonl")):
        r = json.loads(line)
        if r.get("result") not in ("yes", "no") or r.get("taker_side") != "yes":
            continue
        ps = []
        for lg in r["legs"]:
            if lg["yes_mid"] is None:
                break
            ps.append(lg["yes_mid"] if lg["side"] == "yes" else 1 - lg["yes_mid"])
        else:
            r["ps"], r["fair"], r["won"] = ps, math.prod(ps), r["result"] == "yes"
            r["g"] = parts(r["legs"][0]["event"])[1]
            rows.append(r)
    print(f"{len(rows)} settled combos")

    def show(lbl, sub):
        if len(sub) < 30:
            print(f"  {lbl:52} n={len(sub)} (too few)")
            return
        exp = sum(r["price"] for r in sub)
        won = sum(r["won"] for r in sub)
        g = defaultdict(float)
        for r in sub:
            g[r["g"]] += (1.0 if r["won"] else 0.0) - r["price"]
        se = math.sqrt(sum(v * v for v in g.values())) or 1e-9
        ratio = sum(r["price"] for r in sub) / sum(r["fair"] for r in sub)
        print(f"  {lbl:52} n={len(sub):5} games={len(g):4}  paid/product {ratio:4.2f}  expected {exp:6.1f} won {won:4}  "
              f"buyer {100 * (won - exp) / exp:+6.1f}%  z {(won - exp) / se:+.2f}")

    def legs_info(r):
        out = []
        for lg in r["legs"]:
            ser, ev, suf = parts(lg["ticker"])
            out.append({"ser": ser, "ev": ev, "suf": suf, "kind": kind(ser), "side": lg["side"],
                        "p": lg["yes_mid"] if lg["side"] == "yes" else 1 - lg["yes_mid"]})
        return out
    for r in rows:
        r["L"] = legs_info(r)
    show("all", rows)
    print("leg prices")
    show("every leg 80c+ (chalk)", [r for r in rows if all(x["p"] >= .80 for x in r["L"])])
    show("every leg 60c+", [r for r in rows if all(x["p"] >= .60 for x in r["L"])])
    show("any leg under 30c (a long shot inside)", [r for r in rows if any(x["p"] < .30 for x in r["L"])])
    print("sides")
    show("every leg YES", [r for r in rows if all(x["side"] == "yes" for x in r["L"])])
    show("at least one NO leg", [r for r in rows if any(x["side"] == "no" for x in r["L"])])
    print("what the legs are")
    for k in ("winner", "spread", "total", "team total", "player prop"):
        show(f"every leg a {k}", [r for r in rows if all(x["kind"] == k for x in r["L"])])
    show("mix of game lines and player props", [r for r in rows if {x["kind"] for x in r["L"]} >= {"player prop"} and len({x["kind"] for x in r["L"]}) > 1])
    print("how the legs relate")
    def same_game_pairs(r):
        by = defaultdict(list)
        for x in r["L"]:
            by[x["ev"]].append(x)
        return [v for v in by.values() if len(v) >= 2]
    sg = [r for r in rows if same_game_pairs(r)]
    show("2+ legs from one game", sg)
    show("  ... one game, every leg in that game YES", [r for r in sg if all(all(x["side"] == "yes" for x in v) for v in same_game_pairs(r))])
    show("  ... one game, winner + its total", [r for r in sg if any({"winner", "total"} <= {x["kind"] for x in v} for v in same_game_pairs(r))])
    show("  ... one game, 2+ player props", [r for r in sg if any(sum(x["kind"] == "player prop" for x in v) >= 2 for v in same_game_pairs(r))])
    def nested(r):
        seen = defaultdict(set)
        for x in r["L"]:
            base = re.sub(r"\d+$", "", x["suf"])
            seen[(x["ser"], x["ev"], base)].add(x["suf"])
        return any(len(v) >= 2 for v in seen.values())
    show("same player/stat at two numbers (nested legs)", [r for r in rows if nested(r)])
    print("price paid vs the legs multiplied")
    for lo, hi in ((0, .9), (.9, 1.0), (1.0, 1.1), (1.1, 1.3), (1.3, 2), (2, 99)):
        show(f"paid {lo}-{hi}x the product", [r for r in rows if lo <= r["price"] / r["fair"] < hi])
    show("one game, paid 1.3x+ the product (seller saw correlation)", [r for r in sg if r["price"] / r["fair"] >= 1.3])
    show("one game, paid under 1.1x the product", [r for r in sg if r["price"] / r["fair"] < 1.1])


if __name__ == "__main__":
    main()


def extra():
    import sys
    rows = []
    for line in open(os.path.join(ROOT, "data", "combo_study", "fills.jsonl")):
        r = json.loads(line)
        if r.get("result") not in ("yes", "no") or r.get("taker_side") != "yes" or any(lg["yes_mid"] is None for lg in r["legs"]):
            continue
        r["won"] = r["result"] == "yes"
        r["g"] = parts(r["legs"][0]["event"])[1]
        rows.append(r)
    imp, dec = [], []
    for r in rows:
        by = defaultdict(dict)
        for lg in r["legs"]:
            ser, ev, suf = parts(lg["ticker"])
            k = kind(ser)
            team = re.sub(r"\d+$", "", suf)
            if lg["side"] == "yes" and k in ("winner", "spread"):
                by[(ev, team)][k] = True
        if any(v.get("winner") and v.get("spread") for v in by.values()):
            imp.append(r)
        if any((lg["yes_mid"] >= .985 and lg["side"] == "yes") or (lg["yes_mid"] <= .015 and lg["side"] == "no") for lg in r["legs"]):
            dec.append(r)
    for lbl, sub in (("team wins + same team covers (implied legs)", imp), ("a leg already ~decided (99c+) at the trade", dec)):
        if not sub:
            print(f"  {lbl}: none"); continue
        exp = sum(r["price"] for r in sub); won = sum(r["won"] for r in sub)
        prod = sum(math.prod((lg["yes_mid"] if lg["side"] == "yes" else 1 - lg["yes_mid"]) for lg in r["legs"]) for r in sub)
        print(f"  {lbl:46} n={len(sub)}  paid {exp / len(sub):.3f} avg vs product {prod / len(sub):.3f}  expected {exp:.1f} won {won}")


if __name__ == "__main__" and len(__import__("sys").argv) > 1:
    extra()
