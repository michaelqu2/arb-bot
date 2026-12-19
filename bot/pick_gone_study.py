"""Which singles get a "books moved, no edge" update, and do those still pay? (2026-12-18, Michael: "keep recording and
keep testing whether the guard might help prevent the book move no edge cases. record which types of pick usually
causes the update of book moved no edge").

Reads pick_alerts (every alerted single, with n_fresh = books updated in the last 5 min, from GONE_STUDY_SINCE) and
pick_alert_gone (every single the singles channel reported gone, with the reason and the books then / now), joins the
pick test's result, and splits by pick type. The "books updated <5 min" split is the guard Michael declined for now:
if 0-1-fresh singles fade far more often AND pay worse, the guard is worth it. `python -m bot.pick_gone_study`.
Read-only."""
from __future__ import annotations

from datetime import datetime

from . import bet_test as bt
from . import pick_alert as al

GONE_STUDY_SINCE = 1797642236.0      # 2026-12-18 ~16:30 PT: alerted singles carry n_fresh from here


def kind(reason: str | None) -> str | None:
    """'books' (books moved / edge faded / books disagree / exchange dropped), 'app' (Underdog changed the pick) or
    'other'. Pure."""
    if reason is None:
        return None
    if reason.startswith(("books moved", "edge ", "books no longer", "books disagree", "exch")):
        return "books"
    if reason.startswith(("line moved", "pays less", "side removed", "off the board")):
        return "app"
    return "other"


GROUPS = {
    "books updated <5 min": lambda a: "?" if a.get("n_fresh") is None else "0-1" if a["n_fresh"] <= 1 else "2+",
    "rule": lambda a: "wide (○)" if a.get("rule") == "wide" else "main",
    "books at the number": lambda a: str(a["n_books"]) if (a["n_books"] or 0) < 4 else "4+",
    "edge when sent": lambda a: "<3%" if a["edge"] < .03 else "3-5%" if a["edge"] < .05 else "5%+",
    "exchange 2%+": lambda a: "yes" if a.get("p_exch") is not None and a["p_exch"] * a["mult"] / a["be"] - 1 >= .02 else "no",
    "time to start": lambda a: "<1h" if a["start"] - a["ts"] < 3600 else "1-4h" if a["start"] - a["ts"] < 4 * 3600 else "4h+",
    "league": lambda a: a.get("league") or "?",
    "price basis": lambda a: a.get("basis") or "?",
}


def stats(v: list[dict]) -> dict:
    gr = [a for a in v if a["result"] in ("win", "loss")]
    mins = sorted(a["mins"] for a in v if a["kind"] == "books" and a["mins"] is not None)
    return {"n": len(v), "books": sum(a["kind"] == "books" for a in v), "mins_med": mins[len(mins) // 2] if mins else None,
            "graded": len(gr), "won": sum(a["result"] == "win" for a in gr), "said": sum(a["p"] for a in gr),
            "profit": sum((a["mult"] if a["result"] == "win" else 0) - 1 for a in gr)}


def load(since: float = GONE_STUDY_SINCE) -> list[dict]:
    with bt._lock:
        c = al.conn()
        rows = [dict(r) for r in c.execute("SELECT * FROM pick_alerts WHERE app = 'underdog' AND ts >= ? ORDER BY ts", (since,))]
        gone: dict = {}
        for b, ts, reason, ats in c.execute("SELECT bkey, ts, reason, alert_ts FROM pick_alert_gone ORDER BY ts"):
            gone.setdefault(b, (ts, reason, ats))
        res = {b: r for b, r in c.execute(
            "SELECT bkey, result FROM picks WHERE result IS NOT NULL AND bkey IN (SELECT bkey FROM pick_alerts WHERE app = 'underdog')")}
    for a in rows:
        g = gone.get(a["bkey"])
        a["kind"] = kind(g[1]) if g else None
        a["mins"] = (g[0] - (g[2] or a["ts"])) / 60 if g else None
        a["result"] = res.get(a["bkey"])
    return rows


def study(rows: list[dict]) -> dict:
    out = {"n": len(rows), "fate": {}, "groups": {}}
    for k in ("books", "app", "other", None):
        v = [a for a in rows if a["kind"] == k]
        if v:
            out["fate"][k or "stayed"] = stats(v)
    for name, f in GROUPS.items():
        g: dict = {}
        for a in rows:
            g.setdefault(f(a), []).append(a)
        out["groups"][name] = {k: stats(v) for k, v in sorted(g.items())}
    return out


def _row(k: str, s: dict) -> str:
    t = f"  {k:12} {s['n']:4} sent, {s['books']:3} books-moved ({100 * s['books'] / s['n']:3.0f}%)"
    if s["mins_med"] is not None:
        t += f", median {s['mins_med']:.0f} min after"
    if s["graded"]:
        t += f" | graded {s['graded']}: won {s['won']} vs {s['said']:.1f} expected, ${10 * s['profit']:+.0f} at $10"
    return t


def report() -> None:
    d = study(load())
    print(f"Singles alerted since {datetime.fromtimestamp(GONE_STUDY_SINCE):%b %d %H:%M}: {d['n']}")
    print("\nBY WHAT HAPPENED AFTER (books = 'books moved / edge gone'; app = Underdog changed the line or payout)")
    for k, s in d["fate"].items():
        print(_row(k, s))
    for name, g in d["groups"].items():
        print(f"\nBY {name.upper()}")
        for k, s in g.items():
            print(_row(k, s))


if __name__ == "__main__":
    report()
