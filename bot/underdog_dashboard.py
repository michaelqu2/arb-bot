"""
Underdog-only dashboard - added 2026-11-26 (Michael: "create another tab that
disregard everything except the underdog ... this one actually start tracking
from this point now with all +clv and everything in place. clv is the most
important characteristic").

Only Underdog entries placed at or after TRACK_START count; Kalshi,
Polymarket and older Underdog entries are left out. All CLV math is the SAME
code the All-bets tab uses - nothing is re-derived here:

  - leg kickoff lines: bot/underdog_lines.py (Underdog's own board),
    bot/pinnacle_props.py (Pinnacle), bot/underdog_clv.py (Kalshi props),
    combined by underdog_clv.combine();
  - CLV per leg: account_clv.pikkit_rows() - the kickoff chance (margin
    removed) minus Underdog's own fair price on the pick, Pikkit's
    comparison; a moved line gets bot/line_shift.py's estimate;
  - expected profit per ENTRY: account_clv._slip_ev() - cost x (multiplier x
    product of the legs' kickoff chances - 1).

What this module adds is (1) the start-date cut, (2) a "capture" view of
every open leg - whether its kickoff line is actually being recorded - so a
missed close is visible before the game, not discovered after, and (3) the
Underdog-only summaries the page shows. Pure functions take rows; api_data()
reads the DB.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from collections import defaultdict

from . import account_clv, db, underdog_lines

# 2026-11-26 15:20 PT - the moment Michael asked for tracking to start.
TRACK_START = float(os.getenv("UNDERDOG_TRACK_START") or 1795735206)

SOURCES = ("pinnacle", "kalshi", "underdog")
SOURCE_NAMES = {"pinnacle": "Pinnacle", "kalshi": "Kalshi", "underdog": "Underdog board",
                "pinnacle_line": "Pinnacle (different number)", "line": "Underdog line move"}


def tracked_rows(rows: list[dict], since: float = TRACK_START) -> list[dict]:
    """Every Underdog entry placed at or after `since`. Nothing else is
    removed: this is a public record. ($1 both-sides test entries stay in the
    profit - real money - but CLV leaves them out, as everywhere else.)"""
    return [r for r in rows if r.get("venue") == "underdog" and (r.get("first_ts") or 0) >= since]


def _mean_ci(xs: list[float]) -> dict:
    n = len(xs)
    if not n:
        return {"n": 0, "mean": None, "lo": None, "hi": None}
    m = statistics.fmean(xs)
    if n < 2:
        return {"n": n, "mean": m, "lo": None, "hi": None}
    se = statistics.stdev(xs) / n ** 0.5
    return {"n": n, "mean": m, "lo": m - 1.96 * se, "hi": m + 1.96 * se}


def verdict(ci: dict, min_n: int = 30) -> str:
    """'beating' / 'losing' only when the whole 95% range is past zero."""
    if ci["n"] < min_n or ci["lo"] is None:
        return "too_early"
    if ci["lo"] > 0:
        return "beating"
    if ci["hi"] < 0:
        return "losing"
    return "unclear"


def leg_stats(legs: list[dict], m: str = "novig") -> dict:
    """legs = pikkit_rows() leg rows. Beat rate + average CLV."""
    judged = [x for x in legs if x["beat"][m] is not None]
    priced = [x["clv"][m] for x in legs if x["clv"][m] is not None]
    beat = sum(1 for x in judged if x["beat"][m])
    ci = _mean_ci(priced)
    return {"legs": len(judged), "beat": beat, "beat_pct": beat / len(judged) if judged else None,
            "priced": len(priced), "avg_clv": ci["mean"], "ci": ci, "verdict": verdict(ci),
            "estimated": sum(1 for x in legs if x.get("estimated") and x["clv"][m] is not None),
            "direction_only": len(judged) - sum(1 for x in judged if x["clv"][m] is not None)}


def by_source(legs: list[dict]) -> list[dict]:
    """Every judged leg against every kickoff line it has (margin removed),
    so the three sources can be compared on the same legs."""
    out = []
    for src in SOURCES:
        diffs = [x["refs"][src] - x["your_prob"]["novig"] for x in legs if src in (x.get("refs") or {})]
        ci = _mean_ci(diffs)
        out.append({"source": src, "name": SOURCE_NAMES[src], "legs": len(diffs),
                    "beat_pct": sum(d > 0 for d in diffs) / len(diffs) if diffs else None,
                    "avg_clv": ci["mean"], "ci": ci,
                    "used": sum(1 for x in legs if x.get("source") == src)})
    return out


def group_legs(legs: list[dict], key) -> list[dict]:
    groups = defaultdict(list)
    for x in legs:
        groups[key(x) or "—"].append(x)
    out = []
    for k, xs in groups.items():
        s = leg_stats(xs)
        out.append({"key": k, "legs": s["legs"], "beat_pct": s["beat_pct"], "avg_clv": s["avg_clv"],
                    "won": sum(1 for x in xs if x.get("leg_result") == "won"),
                    "lost": sum(1 for x in xs if x.get("leg_result") == "lost")})
    return sorted(out, key=lambda g: -g["legs"])


def entry_view(r: dict, now: float) -> dict:
    """One entry: its legs' kickoff lines and the entry's value at kickoff."""
    legs = r.get("legs") or []
    kicks = [account_clv._leg_kickoff(leg) for leg in legs]
    ev, filled = account_clv._slip_ev(r["cost"], legs, kicks, "novig")
    started = all((leg.get("scheduled_ts") or 0) <= now for leg in legs) if legs else False
    mult = r.get("eff_multiplier") or r.get("multiplier")
    # chance every leg hits at the kickoff lines (from the entry's value)
    p_all = (ev / r["cost"] + 1) / mult if ev is not None and r["cost"] and mult else None
    return {"market": r["market"], "placed_ts": r["first_ts"], "settled_ts": r.get("close_ts"),
            "p_all": p_all, "test_entry": bool(r.get("test_entry")),
            "breakeven_leg": r.get("breakeven_per_leg"), "label": r["label"], "status": r["status"],
            "result": r.get("result"), "cost": r["cost"], "pnl": r.get("pnl"), "funding": r.get("funding"),
            "multiplier": r.get("multiplier"), "eff_multiplier": mult, "payout": r.get("payout"),
            "ev_kickoff": ev, "ev_final": ev is not None and started, "legs_without_kickoff": filled,
            "ev_pct": None if ev is None or not r["cost"] else ev / r["cost"],
            "legs": [_leg_view(leg, k, now) for leg, k in zip(legs, kicks)]}


def _leg_view(leg: dict, kick: tuple, now: float) -> dict:
    your = leg.get("p_pick") or leg.get("ud_p")
    kick_nv, _bk, est = kick
    start = leg.get("scheduled_ts")
    # Before the start: where the line stands so far (Pinnacle first, then
    # Kalshi, then Underdog's board) - not final.
    so_far_p, so_far_src = None, None
    if start and now < start:
        for src, p in (("pinnacle", leg.get("p_pinnacle")), ("kalshi", leg.get("market_p")),
                       ("underdog", leg.get("p_close"))):
            if p is not None:
                so_far_p, so_far_src = p, src
                break
    return {"label": leg.get("label"), "sport": leg.get("sport"), "game": leg.get("game"),
            "player": leg.get("player"), "stat": leg.get("stat"), "choice": leg.get("choice"),
            "line": leg.get("line"), "start_ts": start, "started": bool(start and now >= start),
            "result": leg.get("result"), "actual": leg.get("actual"),
            "pick_odds": leg.get("american_price"), "your_p": your, "breakeven": leg.get("p_your"),
            "kick_p": kick_nv, "clv": None if kick_nv is None or your is None else kick_nv - your,
            "beat": leg.get("beat"), "source": leg.get("beat_basis") or leg.get("clv_source"),
            "estimated": None if est is None else est[1],
            "so_far_p": so_far_p, "so_far_src": so_far_src,
            "so_far_clv": None if so_far_p is None or your is None else so_far_p - your,
            "refs": {"pinnacle": leg.get("p_close_pinnacle") if leg.get("pin_final") else leg.get("p_pinnacle"),
                     "kalshi": leg.get("market_p"),
                     "underdog": leg.get("p_close")},
            "close_line": leg.get("close_line"), "line_move": leg.get("line_move"),
            "pin_line": leg.get("pin_line"), "pin_status": leg.get("pin_status"),
            "ud_status": leg.get("ud_status"), "kalshi_status": leg.get("market_status")}


def capture(rows: list[dict], ud_snaps: list[dict], pin_snaps: list[dict], now: float) -> list[dict]:
    """Every leg of every OPEN entry, and whether its kickoff line is being
    recorded: Underdog board snapshots since the pick (the close needs one at
    or before the start), and Pinnacle's prop when Pinnacle lists that stat."""
    from . import pinnacle_props as pp
    ud_by = defaultdict(list)
    for s in ud_snaps:
        ud_by[s["ou_id"]].append(s["ts"])
    pin_by = defaultdict(list)
    for s in pin_snaps:
        pin_by[(s["player_key"], s["stat"])].append(s["ts"])
    out = []
    for r in rows:
        if r["status"] != "open":
            continue
        for leg in r.get("legs") or []:
            start = leg.get("scheduled_ts")
            ts = sorted(t for t in ud_by.get(leg.get("ou_id"), []) if t >= r["first_ts"])
            before = [t for t in ts if start and t <= start]
            pin_stat = pp.STATS.get(((leg.get("sport_id") or "").upper(), leg.get("stat")))
            pin_ts = sorted(t for t in pin_by.get((pp._name_key(leg.get("player")), pin_stat), [])
                            if t >= r["first_ts"]) if pin_stat else []
            if not start:
                state = "no_start_time"
            elif now >= start:
                state = "close_captured" if before else "missed"
            elif start - now <= underdog_lines.SOON_S:
                state = "capturing" if ts else "waiting_first_snapshot"
            else:
                state = "scheduled"
            out.append({"entry": r["market"], "label": leg.get("label"), "sport": leg.get("sport"),
                        "game": leg.get("game"), "start_ts": start, "state": state,
                        "ud_snaps": len(ts), "ud_last_ts": ts[-1] if ts else None,
                        "ud_last_before_start_ts": before[-1] if before else None,
                        "pin_listed": bool(pin_stat), "pin_snaps": len(pin_ts),
                        "pin_last_ts": pin_ts[-1] if pin_ts else None,
                        "pin_status": leg.get("pin_status"), "kalshi_status": leg.get("market_status"),
                        "so_far_clv": _leg_view(leg, account_clv._leg_kickoff(leg), now)["so_far_clv"]})
    return sorted(out, key=lambda c: c["start_ts"] or 0)


def timeline(entries: list[dict]) -> list[dict]:
    """Settled entries in settle order: cumulative actual profit vs. what the
    entries were worth at their kickoff lines."""
    pts, real, exp = [], 0.0, 0.0
    for e in sorted((e for e in entries if e["status"] == "settled"),
                    key=lambda e: e.get("settled_ts") or e["placed_ts"]):
        real += e["pnl"] or 0
        exp += e["ev_kickoff"] or 0
        pts.append({"ts": e.get("settled_ts") or e["placed_ts"], "actual": real, "expected": exp})
    return pts


def _local_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def daily(entries: list[dict]) -> list[dict]:
    """Settled entries by the day they settled, with the running total."""
    days = defaultdict(lambda: {"entries": 0, "won": 0, "lost": 0, "staked": 0.0, "pnl": 0.0})
    for e in entries:
        if e["status"] != "settled":
            continue
        d = days[_local_day(e.get("settled_ts") or e["placed_ts"])]
        d["entries"] += 1
        d["won"] += e["result"] == "win"
        d["lost"] += e["result"] == "loss"
        d["staked"] += e["cost"]
        d["pnl"] += e["pnl"] or 0
    out, run = [], 0.0
    for day in sorted(days):
        run += days[day]["pnl"]
        out.append({"date": day, **days[day], "cumulative": run})
    return out


def drawdown(entries: list[dict]) -> dict:
    """Largest drop from a running-profit high, in settle order."""
    peak = run = 0.0
    worst = 0.0
    for e in sorted((e for e in entries if e["status"] == "settled"),
                    key=lambda e: e.get("settled_ts") or e["placed_ts"]):
        run += e["pnl"] or 0
        peak = max(peak, run)
        worst = min(worst, run - peak)
    return {"max": worst, "current": run - peak}


def streaks(entries: list[dict]) -> dict:
    seq = [e["result"] for e in sorted((e for e in entries if e["status"] == "settled" and e["result"] in ("win", "loss")),
                                        key=lambda e: e.get("settled_ts") or e["placed_ts"])]
    best = {"win": 0, "loss": 0}
    cur, n = None, 0
    for r in seq:
        n = n + 1 if r == cur else 1
        cur = r
        best[r] = max(best[r], n)
    return {"longest_win": best["win"], "longest_loss": best["loss"],
            "current": {"kind": cur, "length": n} if cur else None}


def leg_hits(rows: list[dict]) -> dict:
    """Legs won vs. the hit rate the payouts need to break even."""
    won = lost = 0
    need = []
    for r in rows:
        if r.get("test_entry"):
            continue
        for leg in r.get("legs") or []:
            won += leg.get("result") == "won"
            lost += leg.get("result") == "lost"
        if r.get("status") == "settled" and r.get("breakeven_per_leg"):
            need.append(r["breakeven_per_leg"])
    return {"won": won, "lost": lost, "rate": won / (won + lost) if won + lost else None,
            "needed": statistics.fmean(need) if need else None}


def luck(entries: list[dict]) -> dict:
    """Actual vs. expected profit in standard deviations. Each settled entry
    with a kickoff value pays stake x payout with chance p_all, so its profit
    varies by (stake x payout)^2 x p(1-p). |z| under ~2 = normal variance."""
    act = exp = var = 0.0
    n = 0
    for e in entries:
        if e["status"] != "settled" or e.get("p_all") is None or not e["ev_final"]:
            continue
        p, win = e["p_all"], e["cost"] * (e["eff_multiplier"] or 0)
        act += e["pnl"] or 0
        exp += e["ev_kickoff"]
        var += win * win * p * (1 - p)
        n += 1
    return {"entries": n, "actual": act, "expected": exp, "sd": var ** 0.5 if n else None,
            "z": (act - exp) / var ** 0.5 if var > 0 else None}


def attach_proof(entries: list[dict], log: list[dict]) -> dict:
    """Each entry's proof record: when it was first logged, whether that was
    before its first game started, and its hash. Returns completeness."""
    placed = {r["entry_id"]: r for r in log if r["kind"] == "placed"}
    settled = {r["entry_id"] for r in log if r["kind"] == "settled"}
    before = 0
    for e in entries:
        rec = placed.get(e["market"])
        first_start = min((leg["start_ts"] for leg in e["legs"] if leg.get("start_ts")), default=None)
        e["proof"] = None if rec is None else {
            "seq": rec["seq"], "hash": rec["hash"], "logged_ts": rec["logged_ts"],
            "before_start": bool(first_start and rec["logged_ts"] < first_start),
            "settle_logged": e["market"] in settled}
        before += bool(e["proof"] and e["proof"]["before_start"])
    return {"entries": len(entries), "logged": sum(1 for e in entries if e["proof"]),
            "logged_before_start": before}


def summarize(rows: list[dict], now: float) -> dict:
    entries = [entry_view(r, now) for r in sorted(rows, key=lambda r: r["first_ts"], reverse=True)]
    legs = [x for x in account_clv.pikkit_rows(rows) if x.get("kind") == "leg"]
    settled = [e for e in entries if e["status"] == "settled"]
    with_ev = [e for e in entries if e["ev_final"]]
    staked = sum(e["cost"] for e in entries)
    pnl = sum(e["pnl"] or 0 for e in settled)
    stat_of = lambda x: (x.get("stat") or "").replace("_", " ")
    mult = defaultdict(list)
    for e in entries:
        mult[f'{e["eff_multiplier"] or "?"}x'].append(e)
    return {
        "since": TRACK_START, "generated_ts": now,
        "entries": {"n": len(entries), "open": len(entries) - len(settled), "settled": len(settled),
                    "won": sum(1 for e in settled if e["result"] == "win"),
                    "lost": sum(1 for e in settled if e["result"] == "loss"),
                    "staked": staked, "pnl": pnl,
                    "roi": pnl / sum(e["cost"] for e in settled) if settled and sum(e["cost"] for e in settled) else None,
                    "at_risk": sum(e["cost"] for e in entries if e["status"] == "open")},
        "clv": {**leg_stats(legs, "novig"), "book": leg_stats(legs, "book")},
        "expected": {"entries": len(with_ev), "value": sum(e["ev_kickoff"] for e in with_ev),
                     "stake": sum(e["cost"] for e in with_ev),
                     "actual": sum(e["pnl"] or 0 for e in with_ev if e["status"] == "settled"),
                     "settled_value": sum(e["ev_kickoff"] for e in with_ev if e["status"] == "settled"),
                     "entry_ev": _mean_ci([e["ev_pct"] for e in with_ev if e["ev_pct"] is not None])},
        "by_source": by_source(legs),
        "by_sport": group_legs(legs, lambda x: x.get("sport")),
        "by_stat": group_legs(legs, stat_of),
        "by_side": group_legs(legs, lambda x: {"higher": "Higher", "lower": "Lower"}.get(x.get("choice"))),
        "by_multiplier": [{"key": k, "entries": len(es), "staked": sum(e["cost"] for e in es),
                           "pnl": sum(e["pnl"] or 0 for e in es if e["status"] == "settled"),
                           "ev": sum(e["ev_kickoff"] or 0 for e in es if e["ev_final"])}
                          for k, es in sorted(mult.items())],
        "timeline": timeline(entries),
        "daily": daily(entries),
        "drawdown": drawdown(entries),
        "streaks": streaks(entries),
        "leg_hits": leg_hits(rows),
        "luck": luck(entries),
        "entries_list": entries,
    }


def api_data(heartbeat: dict | None = None) -> dict:
    from . import account_sync
    now = time.time()
    rows = tracked_rows(account_sync.underdog_ledger_rows())
    from . import underdog_proof
    try:
        underdog_proof.record(TRACK_START)
    except Exception:  # noqa: BLE001 - a log write never takes the page down
        pass
    out = summarize(rows, now)
    log = underdog_proof.list_log()
    out["proof"] = {**attach_proof(out["entries_list"], log), "chain": underdog_proof.verify_chain(log)}
    out["capture"] = capture(rows, db.list_ud_line_snaps(), db.list_pin_prop_snaps(), now)
    state = {s["venue"]: s for s in db.list_acct_sync_state()}.get("underdog") or {}
    out["health"] = {"underdog_sync_ts": state.get("last_sync_ts"), "underdog_note": state.get("note"),
                     **(heartbeat or {})}
    return json.loads(json.dumps(out, default=str))


CSV_COLUMNS = ["entry_id", "placed", "settled", "status", "result", "stake", "funding", "payout_multiplier",
               "payout", "profit", "value_at_kickoff_lines", "leg", "player", "stat", "line", "pick", "odds",
               "game_start", "leg_result", "leg_clv_pts", "kickoff_line_from", "logged", "logged_before_start", "hash"]


def export_csv(entries: list[dict]) -> str:
    """One row per leg; entry columns repeat on each of its legs."""
    import csv
    import io
    fmt = lambda ts: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else ""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for e in sorted(entries, key=lambda e: e["placed_ts"]):
        pr = e.get("proof") or {}
        for i, leg in enumerate(e["legs"]):
            w.writerow([e["market"], fmt(e["placed_ts"]), fmt(e.get("settled_ts")), e["status"], e.get("result") or "",
                        e["cost"], e.get("funding") or "", e.get("eff_multiplier") or "", e.get("payout") or 0,
                        "" if e.get("pnl") is None else round(e["pnl"], 2),
                        "" if e.get("ev_kickoff") is None else round(e["ev_kickoff"], 2),
                        i + 1, leg.get("player") or "", leg.get("stat") or "", leg.get("line"), leg.get("choice") or "",
                        leg.get("pick_odds") or "", fmt(leg.get("start_ts")), leg.get("result") or "",
                        "" if leg.get("clv") is None else round(leg["clv"] * 100, 2), leg.get("source") or "",
                        fmt(pr.get("logged_ts")), pr.get("before_start", ""), pr.get("hash", "")])
    return buf.getvalue()


def export_data() -> tuple[str, dict]:
    """(CSV of every entry/leg, the proof log) for the download buttons."""
    from . import account_sync, underdog_proof
    now = time.time()
    rows = tracked_rows(account_sync.underdog_ledger_rows())
    entries = [entry_view(r, now) for r in rows]
    log = underdog_proof.list_log()
    attach_proof(entries, log)
    return export_csv(entries), underdog_proof.export(log)
