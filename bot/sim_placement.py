"""How the simulation's exchange bets were placed (2026-11-30, Michael: "how are they placed
(including their liquidity, how fast were the sharp book, how accurate are the edge)").

One row per group (run's source group, phase, feed era, exchange): order-book size, how full the
paper bet filled, sharp-price age, the edge at the bet, the edge LEFT at later readings (same bet,
same price paid, the sharp price then), whether the price was still there, and the real results.
"""
from __future__ import annotations

from . import db

EX = ("kalshi_bot", "polymarket_bot", "cdna")
SGO_SINCE = 1796088960.0     # 2026-11-30 17:36 PT: Pinnacle comes from SportsGameOdds (bot/sgo_sharp.py)
LATER = {"live": (30, 60, 120, 300), "pregame": (300, 1800, 7200)}


def _med(v):
    v = sorted(x for x in v if x is not None)
    return v[len(v) // 2] if v else None


def _avg(v):
    v = [x for x in v if x is not None]
    return sum(v) / len(v) if v else None


def stats(run: int) -> list[dict]:
    rows = db._acct_select("SELECT id, phase, source, book, event_id, placed_ts, odds, ev, eff_decimal, fair_p, stake, req_stake,"
                           " liq_usd, liq_status, sharp_age_s, n_sharp, close_fair_p, start_ts, close_ts, result, pnl FROM sim_bets"
                           f" WHERE run_id = ? AND kind = 'ev' AND book IN ({','.join('?' * len(EX))})"
                           " AND COALESCE(result, '') <> 'unresolvable'", (run, *EX))
    marks: dict = {}
    if rows:
        for m in db._acct_select("SELECT m.bet_id, m.offset_s, m.fair_p, m.book_odds FROM sim_marks m JOIN sim_bets b ON b.id = m.bet_id"
                                 " WHERE b.run_id = ?", (run,)):
            marks.setdefault(m["bet_id"], {})[m["offset_s"]] = m
    from .ev_screener import american_to_decimal, eff_decimal
    groups: dict = {}
    for r in rows:
        era = "SportsGameOdds" if r["placed_ts"] >= SGO_SINCE else "Owls"
        for k in ((r["phase"], era, "all", "all"), (r["phase"], era, r["source"] or "main", "all"), (r["phase"], era, "all", r["book"])):
            groups.setdefault(k, []).append(r)
    out = []
    for (phase, era, src, book), v in groups.items():
        later = {}
        for o in LATER[phase]:
            x = [marks[r["id"]][o]["fair_p"] * r["eff_decimal"] - 1 for r in v
                 if o in marks.get(r["id"], {}) and marks[r["id"]][o]["fair_p"] is not None]
            later[o] = {"edge": _avg(x), "n": len(x)}
        o1 = LATER[phase][0]
        there = [eff_decimal(r["book"], american_to_decimal(m["book_odds"]), raw=True) >= r["eff_decimal"] * 0.995
                 for r in v if (m := marks.get(r["id"], {}).get(o1)) and m["book_odds"] is not None and r["odds"] is not None]
        # a real closing price only: the last sharp reading within 10 min of the start
        close = [r["close_fair_p"] * r["eff_decimal"] - 1 for r in v if phase == "pregame" and r["close_fair_p"] is not None
                 and r["start_ts"] and r["close_ts"] and 0 <= r["start_ts"] - r["close_ts"] <= 600]
        done = [r for r in v if r["result"] in ("win", "loss", "push", "void")]
        out.append({"phase": phase, "era": era, "source": src, "book": book, "n": len(v), "games": len({r["event_id"] for r in v}),
                    "full": _avg([1.0 if r["liq_status"] == "full" else 0.0 for r in v]), "stake": _avg([r["stake"] for r in v]),
                    "liq_med": _med([r["liq_usd"] for r in v]),
                    "sharp_age_med": _med([r["sharp_age_s"] for r in v]), "n_sharp": _avg([r["n_sharp"] for r in v]),
                    "edge": _avg([r["ev"] for r in v]), "later": later, "still_there": _avg([float(x) for x in there]), "n_there": len(there),
                    "close_edge": _avg(close), "n_close": len(close),
                    "done": len(done), "wins": sum(r["result"] == "win" for r in done), "pnl": sum(r["pnl"] or 0 for r in done),
                    "exp": sum(r["stake"] * r["ev"] for r in done), "exp_wins": sum(r["fair_p"] for r in done)})
    out.sort(key=lambda g: (g["phase"], g["era"] != "SportsGameOdds", g["source"] != "all", g["book"] != "all", -g["n"]))
    return out
