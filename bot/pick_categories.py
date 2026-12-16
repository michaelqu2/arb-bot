"""Pick categories lab (2026-12-14, Michael: "design multiple categories to group picks based on different rules that
can be profitable (goal is to find more categories of picks that actually can be used)").

Every pick the pick test recorded (bot/pick_test.py) at 0%+ edge, near-even (paying under x2.2 a pick), counted ONCE
per category at the FIRST moment it fits it (bot/pick_accuracy.first_passing). ~70 categories in groups (edge, which
books agree, several apps at once, movement, timing, how it was priced, payout, side and number, league, stat, the
player / game it belongs to, and some combinations), each judged for every app together and each app on its own, in
TWO periods:
  - "past"  = before REG_TS. Every category was chosen AFTER looking at some of this data, so past numbers are for
              orientation only - with ~70 categories x 5 apps some will look good by luck;
  - "test"  = from REG_TS on. This is the real test. The verdict is read only from here.
Three measures per category, each with a 95% range counted per game:
  - kickoff edge, exact: the books' price at the pick's exact number at the start (bot/pick_accuracy.judge);
  - kickoff edge, all: also picks where the books had moved off the number, their kickoff price moved back to it
    (pick_test.kickoff_estimate). On picks like that the estimate said 50.0% and they won 47.4% (1,278 picks, Dec 14),
    so it's a little generous - shown separately, never mixed in silently;
  - result per $1: the pick as its own bet at its per-pick payout.
Verdict (test period): "Usable" = 60+ games, kickoff edge (all) range above 0 and results not below 0; "Promising" =
kickoff edge and results both above 0 so far; "Not working" = kickoff edge range below 0, or results range below 0;
"Too early" = fewer than 20 games; else "Unclear". Read-only. `python -m bot.pick_categories [--app sleeper]`.
"""
from __future__ import annotations

import argparse
import threading
import time

from . import pick_accuracy as pa

REG_TS = 1797310800.0           # 2026-12-14 21:00 PT: every category below is judged from here
APPS = ("all",) + pa.APPS
_cache = {"t": 0.0, "v": None}
_lock = threading.Lock()


def _e(p, k):
    v = p.get(k)
    return None if v is None else v * p["mult"] / p["be"] - 1


def _ge(p, k, x):
    v = _e(p, k)
    return v is not None and v >= x


def _book(p, b, x=.02):
    c = (p.get("books") or {}).get(b)
    return c is not None and c * p["mult"] / p["be"] - 1 >= x


def _exch(p, x=.02):
    return _ge(p, "p_exch", x)


def _pay(p):
    if p["app"] == "underdog":
        return "own"
    m = p["mult"] / (3.5 ** 0.5) if p["app"] == "underdog_std" else p["mult"]
    return "std" if abs(m - 1) < .005 else "reduced" if m < 1 else "boosted"


def _fam(p):
    s = (p.get("stat") or "").lower()
    for k, words in (("pra", ("pts+reb", "points + rebounds", "pra", "pts + reb", "points+rebounds", "+ ast")),
                     ("threes", ("three", "3pt", "3-pt")), ("tds", ("touchdown", " td")), ("saves", ("save",)),
                     ("shots", ("shot",)), ("rec", ("reception",)), ("yards", ("yard", "yds")), ("rebounds", ("rebound",)),
                     ("assists", ("assist",)), ("points", ("point",))):
        if any(w in s for w in words):
            return k
    return "other"


def _hours(p):
    return ((p["start"] or p["ts"]) - p["ts"]) / 3600


# (key, group, name, what it means, test). Each test sees one recorded moment of a pick (see pick_accuracy.load_all
# and tag_groups for the fields).
CATEGORIES = [
    # --- edge
    ("e0", "Edge", "0-1% edge", "Books at the number say 0-1%", lambda p: p["edge"] < .01),
    ("e1", "Edge", "1-2% edge", "Books at the number say 1-2%", lambda p: .01 <= p["edge"] < .02),
    ("e2", "Edge", "2-4% edge", "Books at the number say 2-4%", lambda p: .02 <= p["edge"] < .04),
    ("e4", "Edge", "4%+ edge", "Books at the number say 4%+", lambda p: p["edge"] >= .04),
    ("bar", "Edge", "Clears its bar", "The page's safety bar (2% with 3+ books, 4% with 1-2, 5% nearby)", lambda p: p["edge"] >= pa.bar(p)),
    # --- which books agree
    ("b3", "Books agree", "3+ books at the number, 2%+", "", lambda p: p["n_best"] >= 3 and p["edge"] >= .02),
    ("b5", "Books agree", "5+ books at the number, 1%+", "", lambda p: p["n_best"] >= 5 and p["edge"] >= .01),
    ("all_agree", "Books agree", "Every book says +EV (3+ books)", "Each book on its own says the pick beats its payout",
     lambda p: p["n_best"] >= 3 and (p.get("n_agree") or 0) >= p["n_best"]),
    ("tight", "Books agree", "Books within 2 pts of each other, 3+ books, 1%+", "",
     lambda p: p["n_best"] >= 3 and (p.get("spread") if p.get("spread") is not None else 1) <= .02 and p["edge"] >= .01),
    ("exch", "Books agree", "An exchange says 2%+", "Novig / ProphetX / Kalshi / Polymarket / Crypto.com at the number", lambda p: _exch(p)),
    ("exch0", "Books agree", "An exchange says 0%+ and books 1%+", "", lambda p: _exch(p, 0) and p["edge"] >= .01),
    ("pin", "Books agree", "Pinnacle 2%+", "", lambda p: _book(p, "pinnacle")),
    ("dk", "Books agree", "DraftKings 2%+", "", lambda p: _book(p, "draftkings")),
    ("fd", "Books agree", "FanDuel 2%+", "", lambda p: _book(p, "fanduel")),
    ("fddk", "Books agree", "FanDuel and DraftKings both 2%+", "", lambda p: _book(p, "fanduel") and _book(p, "draftkings")),
    ("sharp", "Books agree", "Sharp books 2%+", "Pinnacle and other sharps at the number", lambda p: _ge(p, "p_sharp", .02)),
    ("broad", "Books agree", "Broader agreement", "The page's Broader rule", lambda p: pa.broad(p)),
    # --- several apps at once
    ("apps2", "Apps agree", "Same prop +EV on 2+ apps", "Same game, stat, number and side at 0%+ on 2+ apps within 30 min",
     lambda p: p.get("g_apps", 1) >= 2),
    ("apps3", "Apps agree", "Same prop +EV on 3+ apps", "", lambda p: p.get("g_apps", 1) >= 3),
    ("apps2_b3", "Apps agree", "2+ apps, 3+ books at the number", "", lambda p: p.get("g_apps", 1) >= 2 and p["n_best"] >= 3),
    ("apps2_e1", "Apps agree", "2+ apps, 1%+ edge", "", lambda p: p.get("g_apps", 1) >= 2 and p["edge"] >= .01),
    # --- movement while on the board
    ("rose1", "Movement", "Edge grew 1+ pt since first shown", "Books moved toward the pick, the app kept its price",
     lambda p: p.get("rise", 0) >= .01),
    ("rose2", "Movement", "Edge grew 2+ pts, 2+ books", "", lambda p: p.get("rise", 0) >= .02 and p["n_best"] >= 2),
    ("prise", "Movement", "Books' chance rose 1+ pt", "The books' own chance moved toward the pick", lambda p: p.get("prise", 0) >= .01),
    ("held30", "Movement", "On the board 30+ min at 0%+", "The pick has stayed +EV for half an hour", lambda p: p.get("since", 0) >= 1800),
    ("fresh", "Movement", "3+ books updated in the last 5 min", "", lambda p: (p.get("n_fresh") or 0) >= 3),
    # --- timing
    ("late", "Timing", "Under 1 h before the start", "", lambda p: _hours(p) < 1),
    ("mid", "Timing", "1-6 h before the start", "", lambda p: 1 <= _hours(p) < 6),
    ("early", "Timing", "6+ h before the start", "", lambda p: _hours(p) >= 6),
    # --- how the price was built
    ("basis3", "Price built from", "3+ books at the number", "", lambda p: pa.basis(p) == "3+ books"),
    ("basis12", "Price built from", "1-2 books at the number", "", lambda p: pa.basis(p) == "1-2 books"),
    ("basis1s", "Price built from", "One-sided book prices", "", lambda p: pa.basis(p) == "one-sided prices"),
    ("basisnear", "Price built from", "Nearby number only", "", lambda p: pa.basis(p) == "nearby number"),
    # --- payout
    ("pay_std", "Payout", "Standard payout", "", lambda p: _pay(p) == "std"),
    ("pay_red", "Payout", "Reduced payout (favourite)", "", lambda p: _pay(p) == "reduced"),
    ("pay_boost", "Payout", "Boosted payout (underdog)", "", lambda p: _pay(p) == "boosted"),
    # --- side and number
    ("over", "Side & number", "Overs", "", lambda p: p["side"] == "over"),
    ("under", "Side & number", "Unders", "", lambda p: p["side"] == "under"),
    ("low", "Side & number", "Number under 2 (0.5 / 1.5)", "", lambda p: p["line"] < 2),
    ("midline", "Side & number", "Number 2-10", "", lambda p: 2 <= p["line"] < 10),
    ("high", "Side & number", "Number 10+", "", lambda p: p["line"] >= 10),
    # --- league
    ("nba", "League", "NBA", "", lambda p: p.get("league") == "NBA"),
    ("nfl", "League", "NFL", "", lambda p: p.get("league") == "NFL"),
    ("nhl", "League", "NHL", "", lambda p: p.get("league") == "NHL"),
    ("ncaab", "League", "College basketball", "", lambda p: p.get("league") == "NCAAB"),
    ("ncaaf", "League", "College football", "", lambda p: p.get("league") == "NCAAF"),
    # --- stat
    ("st_points", "Stat", "Points", "", lambda p: _fam(p) == "points"),
    ("st_reb", "Stat", "Rebounds", "", lambda p: _fam(p) == "rebounds"),
    ("st_ast", "Stat", "Assists", "", lambda p: _fam(p) == "assists"),
    ("st_pra", "Stat", "Combined stats (pts+reb+ast ...)", "", lambda p: _fam(p) == "pra"),
    ("st_3", "Stat", "Threes", "", lambda p: _fam(p) == "threes"),
    ("st_shots", "Stat", "Shots", "", lambda p: _fam(p) == "shots"),
    ("st_saves", "Stat", "Goalie saves", "", lambda p: _fam(p) == "saves"),
    ("st_yards", "Stat", "Yards", "", lambda p: _fam(p) == "yards"),
    ("st_rec", "Stat", "Receptions", "", lambda p: _fam(p) == "rec"),
    ("st_td", "Stat", "Touchdowns", "", lambda p: _fam(p) == "tds"),
    # --- the player / game it belongs to
    ("stack2", "Grouped", "Player: 2+ of his stats point the same way", "Within 30 min", lambda p: p.get("g_stats", 1) >= 2),
    ("stack3", "Grouped", "Player: 3+ of his stats point the same way", "", lambda p: p.get("g_stats", 1) >= 3),
    ("solo", "Grouped", "Player: only this stat", "No other stat of his is +EV the same way", lambda p: p.get("g_stats", 1) == 1),
    ("lean4", "Grouped", "Game: 4+ players' picks point the same way", "", lambda p: p.get("g_players", 1) >= 4),
    ("lone", "Grouped", "Game: only 1-2 picks that way", "", lambda p: p.get("g_players", 1) <= 2),
    # --- combinations
    ("c_under_b3", "Combined", "Unders, 3+ books, 1%+", "", lambda p: p["side"] == "under" and p["n_best"] >= 3 and p["edge"] >= .01),
    ("c_nhl_b4", "Combined", "NHL, 4+ books", "", lambda p: p.get("league") == "NHL" and p["n_best"] >= 4),
    ("c_nba_under", "Combined", "NBA unders, 2+ books", "", lambda p: p.get("league") == "NBA" and p["side"] == "under" and p["n_best"] >= 2),
    ("c_apps2_rose", "Combined", "2+ apps or edge grew 1+ pt", "", lambda p: p.get("g_apps", 1) >= 2 or p.get("rise", 0) >= .01),
    ("c_apps2_exch", "Combined", "2+ apps, exchange 0%+", "", lambda p: p.get("g_apps", 1) >= 2 and _exch(p, 0)),
    ("c_late_b3", "Combined", "Under 1 h, 3+ books, 1%+", "", lambda p: _hours(p) < 1 and p["n_best"] >= 3 and p["edge"] >= .01),
    ("c_held_bar", "Combined", "On the board 30+ min and clears its bar", "", lambda p: p.get("since", 0) >= 1800 and p["edge"] >= pa.bar(p)),
    ("c_exch_dk", "Combined", "Exchange or DraftKings 2%+, 2+ books", "", lambda p: p["n_best"] >= 2 and (_exch(p) or _book(p, "draftkings"))),
    ("c_solo_bar", "Combined", "Only this stat for the player, clears its bar", "", lambda p: p.get("g_stats", 1) == 1 and p["edge"] >= pa.bar(p)),
]


def near_even(p: dict) -> bool:
    return p["mult"] / p["be"] < pa.LONG_PAY


def verdict(j: dict | None) -> str:
    if not j or not j.get("games") or j["games"] < 20:
        return "Too early"
    k, r = j.get("kick_all"), j.get("result")
    if (k and k["hi"] is not None and k["hi"] < 0) or (r and r["hi"] is not None and r["hi"] < 0):
        return "Not working"
    if k and r and j["games"] >= 60 and k["lo"] is not None and k["lo"] > 0 and r["m"] >= 0:
        return "Usable"
    if k and r and k["m"] > 0 and r["m"] > 0:
        return "Promising"
    return "Unclear"


def _slim(j: dict | None, days: float) -> dict | None:
    if not j:
        return None
    out = {k: j.get(k) for k in ("n", "games", "shown", "kick", "kick_all", "result", "said", "hit", "moved")}
    out["per_day"] = j["n"] / days if days > 0 else None
    out["verdict"] = verdict(j)
    return out


def compute(db: str | None = None, reg_ts: float = REG_TS) -> dict:
    by_key = pa.load_all(db)
    for rs in by_key.values():                      # near-even picks only
        rs[:] = [r for r in rs if near_even(r)]
    by_key = {k: v for k, v in by_key.items() if v}
    ts = [r["ts"] for rs in by_key.values() for r in rs]
    t0, t1 = (min(ts), max(ts)) if ts else (reg_ts, reg_ts)
    past_days, test_days = max(0.0, min(reg_ts, t1) - t0) / 86400, max(0.0, t1 - reg_ts) / 86400
    rows = []
    for key, grp, name, text, f in CATEGORIES:
        v = pa.first_passing(by_key, f)
        per = {}
        for app in APPS:
            va = v if app == "all" else [p for p in v if p["app"] == app]
            per[app] = {"past": _slim(pa.judge([p for p in va if p["ts"] < reg_ts]), past_days),
                        "test": _slim(pa.judge([p for p in va if p["ts"] >= reg_ts]), test_days)}
        rows.append({"key": key, "group": grp, "name": name, "text": text, "v": per})
    # how good is the moved-line estimate itself (picks with no exact kickoff price)
    est = [r for rs in by_key.values() for r in rs[:1] if r.get("close_est") is not None and r["close_p"] is None and r["result"] in ("win", "loss")]
    return {"ts": time.time(), "reg_ts": reg_ts, "past_days": past_days, "test_days": test_days, "apps": {"all": "All apps", **pa.APP_NAME},
            "categories": rows,
            "estimate_check": None if not est else {"n": len(est), "said": sum(r["close_est"] for r in est) / len(est),
                                                    "won": sum(r["result"] == "win" for r in est) / len(est)}}


def cached(max_age: float = 600) -> dict:
    with _lock:
        if not _cache["v"] or time.time() - _cache["t"] > max_age:
            _cache["v"], _cache["t"] = compute(), time.time()
        return _cache["v"]


def _p(x, d=1):
    return "    -" if x is None else f"{100 * x:+.{d}f}%"


def _rng(j):
    return "-" if not j else f"{_p(j['m'])} ({_p(j['lo'], 0).strip()}..{_p(j['hi'], 0).strip()})"


def report(o: dict, app: str = "all", period: str = "past"):
    print(f"Pick categories, {o['apps'][app]}, {period} ({o['past_days' if period == 'past' else 'test_days']:.1f} days), near-even picks only")
    e = o.get("estimate_check")
    if e:
        print(f"Moved-line kickoff estimate check: said {100 * e['said']:.1f}%, won {100 * e['won']:.1f}% ({e['n']} picks)")
    grp = None
    for c in o["categories"]:
        j = c["v"][app][period]
        if c["group"] != grp:
            grp = c["group"]
            print(f"\n{grp.upper()}")
        if not j or not j["n"]:
            print(f"  {c['name'][:46]:46}     0")
            continue
        mv = j.get("moved")
        print(f"  {c['name'][:46]:46} {j['per_day'] or 0:5.0f}/day {j['games']:4}g  kick {_rng(j['kick']):20} all {_rng(j['kick_all']):20} "
              f"result {_rng(j['result']):22} {'' if not mv else f'moved +{100 * mv[chr(119)+chr(105)+chr(116)+chr(104)]:.0f}%'}  {j['verdict']}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", default="all", choices=APPS)
    ap.add_argument("--period", default="past", choices=("past", "test"))
    a = ap.parse_args()
    report(compute(), a.app, a.period)
