"""Race: Owls real-time Pinnacle vs SportsGameOdds Pinnacle, same game, same market, same number.
  python tools/rt_race.py [minutes] [--live]
For every price change: which feed showed it to US first, and by how much. Also: do they agree (wrong side / wrong
game would show as a big gap)? Writes data/rt_race_<date>.jsonl. Owls requests are budgeted by owls_client."""
import collections as C, json, os, statistics as S, sys, threading, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import requests
from bot import owls_client, owls_realtime as ort, sgo_sharp as sg
from bot.owls_books import find_game
from bot.ev_screener import american_to_decimal

MIN = float(next((a for a in sys.argv[1:] if not a.startswith("-")), 10))
SP = {"NBA": "nba", "NHL": "nhl", "NCAAB": "ncaab", "NFL": "nfl", "NCAAF": "ncaaf"}
seen = {"owls": {}, "sgo": {}}       # key -> list of (t_receipt, value, stamp)
L = threading.Lock()
IDS = ",".join(f"points-{s}-game-{b}-{s}" for s in ("home", "away") for b in ("ml", "sp")) + ",points-all-game-ou-over,points-all-game-ou-under"
games = {}                           # (league, sgo id) -> sgo event
ages = C.defaultdict(list)


def put(feed, key, val, stamp, now):
    with L:
        h = seen[feed].setdefault(key, [])
        if not h or h[-1][1] != val:
            h.append((now, val, stamp))


def sgo():
    sess = requests.Session()
    while time.time() < END:
        t0 = time.time()
        try:
            for lg in SP:
                f = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
                p = dict(leagueID=lg, bookmakerID="pinnacle", oddID=IDS, startsAfter=f(t0 - 4 * 3600), startsBefore=f(t0 + (30 if lg in ("NBA", "NHL", "NCAAB") else 150) * 3600))
                evs = sg._get_all(sess, **p)
                now = time.time()
                for e in evs:
                    if (e.get("status") or {}).get("ended"):
                        continue
                    games[(lg, e["eventID"])] = e
                    for oid, o in (e.get("odds") or {}).items():
                        x = (o.get("byBookmaker") or {}).get("pinnacle")
                        if not x or not x.get("available"):
                            continue
                        u = sg._ts(x.get("lastUpdatedAt"))
                        ages["sgo", bool(e["status"].get("live"))].append(now - u)
                        put("sgo", (lg, e["eventID"], oid), (int(float(x["odds"])), x.get("spread") or x.get("overUnder")), u, now)
        except Exception as ex:
            print("sgo", str(ex)[:120])
        time.sleep(max(.3, 3 - (time.time() - t0)))


def owls():
    while time.time() < END:
        t0 = time.time()
        for lg, sp in SP.items():
            try:
                b = owls_client.get(f"/api/v1/{sp}/realtime", cache_s=1.0)
            except Exception as ex:
                print("owls", sp, str(ex)[:120]); continue
            now = time.time()
            fd = (b.get("meta") or {}).get("feed") or {}
            ages["owls feed", sp].append(fd.get("lastDataAgeSeconds"))
            evs = [e for (l, _), e in list(games.items()) if l == lg]
            for g in b.get("data") or []:
                st = sg._ts(g.get("commence_time"))
                e = find_game(g["away_team"], g["home_team"], st, evs)
                if not e:
                    ages["unjoined", sp].append(1); continue
                bk = next((k for k in g.get("bookmakers") or [] if k["key"] == "pinnacle"), None)
                if not bk or bk.get("suspended"):
                    continue
                for m in bk.get("markets") or []:
                    u = sg._ts(m.get("last_update"))
                    for o in m.get("outcomes") or []:
                        side = "home" if o["name"] == g["home_team"] else "away" if o["name"] == g["away_team"] else None
                        if m["key"] == "h2h" and side:
                            oid, ln = f"points-{side}-game-ml-{side}", None
                        elif m["key"] == "spreads" and side:
                            oid, ln = f"points-{side}-game-sp-{side}", o.get("point")
                        elif m["key"] == "totals" and o["name"] in ("Over", "Under"):
                            oid, ln = f"points-all-game-ou-{o['name'].lower()}", o.get("point")
                        else:
                            continue
                        put("owls", (lg, e["eventID"], oid), (int(round(o["price"])), None if ln is None else str(float(ln))), u, now)
        time.sleep(max(.3, 4 - (time.time() - t0)))


norm = lambda v: (v[0], None if v[1] in (None, "") else float(v[1]))
END = time.time() + 60 * MIN
T0 = time.time()
th = [threading.Thread(target=f, daemon=True) for f in (sgo, owls)]
for t in th: t.start()
for t in th: t.join()
both = set(seen["sgo"]) & set(seen["owls"])
gap, same, off = [], 0, 0
for k in both:
    a, b = norm(seen["sgo"][k][-1][1]), norm(seen["owls"][k][-1][1])
    if a[1] != b[1]:
        off += 1; continue
    d = abs(1 / american_to_decimal(a[0]) - 1 / american_to_decimal(b[0]))
    gap.append(d); same += a == b
print("markets in both", len(both), "same number", len(gap), "identical price", same, "| gap median %.2f p95 %.2f max %.2f pts" % tuple(100 * x for x in (S.median(gap), sorted(gap)[int(.95 * len(gap))], max(gap))) if gap else "", "| different number", off)
lead = []
for k in both:
    A = {norm(v): t for t, v, _ in reversed(seen["sgo"][k][1:])}
    B = {norm(v): t for t, v, _ in reversed(seen["owls"][k][1:])}
    for v in set(A) & set(B):
        lead.append(A[v] - B[v])
    for feed, h in (("sgo", seen["sgo"][k]), ("owls", seen["owls"][k])):
        for t, v, u in h[1:]:
            ages["changes", feed].append(1); ages["delay from its own timestamp", feed].append(t - u if u else None)
print("price changes seen by both", len(lead), "| Owls first", sum(x > 1 for x in lead), "SGO first", sum(x < -1 for x in lead), "| Owls earlier by median", round(S.median(lead), 1) if lead else None, "s")
for k, v in ages.items():
    w = [x for x in v if x is not None]
    if k[0] in ("changes", "unjoined"): print(k, len(v))
    elif w: print(k, "median", round(S.median(w), 1), "p90", round(sorted(w)[int(.9 * len(w))], 1), "n", len(w))
print("only one feed changed to it: sgo", sum(len(h) - 1 for h in seen["sgo"].values()), "owls", sum(len(h) - 1 for h in seen["owls"].values()))
print("live games", sum(bool(e["status"].get("live")) for e in games.values()))
