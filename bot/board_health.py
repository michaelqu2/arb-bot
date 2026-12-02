"""Is each book on the boards working? (2026-12-01, Michael: "make sure all the +ev as well as pick em' on the board is
working and reliable for all sportsbook"). Per book: how many two-sided pre-game prices, how old, and how far its
devigged chance sits from the middle of every other book at the same number. Read-only."""
from __future__ import annotations

import collections
import statistics as S
import time

from . import devig
from . import ev_screener as es

STATE: dict = {"ts": 0.0, "books": [], "ms": None}
EVERY_S = 100
MIN_PRICES = 20


def measure(events: list[dict], now: float) -> list[dict]:
    """Pure."""
    age, gap, games, leagues, live = collections.defaultdict(list), collections.defaultdict(list), collections.defaultdict(set), collections.defaultdict(set), collections.Counter()
    wide: collections.Counter = collections.Counter()
    for ev in events:
        info = es._event_info(ev)
        odds = ev.get("odds") or {}
        done = set()
        for odd_id, en in odds.items():
            opp_id = es.opposing_id(odd_id, en)
            if not opp_id or opp_id not in odds or (opp_id, odd_id) in done:
                continue
            done.add((odd_id, opp_id))
            parts = odd_id.split("-")
            bt = parts[-2] if len(parts) >= 5 else ""
            if bt not in ("ml", "sp", "ou", "yn"):
                continue
            qa, qb = es._quotes(en, bt), es._quotes(odds[opp_id], bt)
            by: dict = collections.defaultdict(dict)
            for k in qa:
                if k not in qb:
                    continue
                la, lb = qa[k][2], qb[k][2]
                if bt in ("ou",) and la != lb or bt == "sp" and (la is None or lb is None or abs(la + lb) > 1e-9):
                    continue
                if info["live"]:
                    live[k] += 1
                    continue
                games[k].add(info["event_id"])
                leagues[k].add(info["league"])
                u = min(qa[k][3] or 0, qb[k][3] or 0)
                if u:
                    age[k].append(now - u)
                h = 1 / qa[k][1] + 1 / qb[k][1] - 1
                if es.bad_two_way(k, h):          # too wide to mean anything: never used as a fair price
                    wide[k] += 1
                    continue
                p = devig.power_two_way(1 / qa[k][1], 1 / qb[k][1])
                if p is not None:
                    by[la][k] = p
            for ps in by.values():
                if len(ps) < 4:
                    continue
                for k, p in ps.items():
                    gap[k].append(abs(p - S.median([x for j, x in ps.items() if j != k])))
    out = []
    for k in sorted(set(games) | set(live)):
        a, g = sorted(age[k]), sorted(gap[k])
        r = {"book": k, "name": es.book_name(k), "prices": len(a), "games": len(games[k]), "leagues": sorted(leagues[k]), "live": live[k], "wide": wide[k],
             "age": S.median(a) if a else None, "age90": a[int(.9 * len(a))] if a else None, "compared": len(g), "gap": S.median(g) if g else None,
             "off": sum(x > .05 for x in g) / len(g) if g else None}
        r["status"], r["why"] = status(r)
        out.append(r)
    return sorted(out, key=lambda r: -r["prices"])


def status(r: dict) -> tuple[str, str]:
    """('ok' | 'old' | 'off' | 'few', plain reason). Pure."""
    if r["prices"] < MIN_PRICES:
        return "few", "only a few prices"
    if r["age"] is not None and r["age"] > 900:
        return "old", "half its prices are over 15 minutes old"
    if r["compared"] >= MIN_PRICES and (r["gap"] > .025 or r["off"] > .10):
        return "off", "often far from the other books"
    return "ok", ""


def update(events: list[dict], now: float | None = None) -> None:
    now = time.time() if now is None else now
    if now - STATE["ts"] < EVERY_S:
        return
    STATE["ts"] = now
    t0 = time.time()
    STATE["books"] = measure(events, now)
    STATE["ms"] = round(1000 * (time.time() - t0))


def pickem(rows: list[dict], sources: dict, now: float) -> list[dict]:
    """Same idea per pick'em app, from the board's rows. Pure."""
    out = []
    for app, name in (("underdog_std", "Underdog entry (2+ picks)"), ("underdog", "Underdog single pick"), ("prizepicks", "PrizePicks"), ("sleeper", "Sleeper"), ("pick6", "DraftKings Pick6")):
        v = [r for r in rows if r.get("book") == app]
        two = [r for r in v if (r.get("n_best") or 0) >= 2]
        fresh = [r for r in v if sum(1 for k in (r.get("best_books") or {}) if (r.get("best_upd") or {}).get(k) and now - r["best_upd"][k] <= 300) >= 2]
        sub = (sources.get("more") or {}).get(app) or {}
        err = sources.get("underdog_error") if app == "underdog" else sub.get("error")
        pay = {"underdog": "Real payout per pick", "underdog_std": "Real payout per pick", "sleeper": "Real payout per pick", "pick6": "Real multiplier per pick", "prizepicks": "Payout not in any feed"}[app]
        st = "bad" if err or not v else "warn" if app == "prizepicks" else "ok"
        out.append({"app": app, "name": name, "lines": len(v), "two": len(two), "sharp": sum((r.get("n_sharp") or 0) > 0 for r in v), "fresh": len(fresh),
                    "leagues": sorted({r["league"] for r in v}), "payout": pay, "status": st,
                    "why": str(err) if err else "no lines" if not v else "can be read, but not trusted for entries: payouts unknown" if app == "prizepicks" else "",
                    "board_ts": sources.get("underdog_ts") if app == "underdog" else None})
    return out


def api(state: dict) -> dict:
    now = time.time()
    return {"now": now, "ts": STATE["ts"], "ms": STATE["ms"], "books": STATE["books"], "pickem": pickem(state.get("pickem") or [], state.get("pickem_sources") or {}, now),
            "sgo": state.get("sgo_sharp"), "realtime": state.get("realtime"), "kalshi": state.get("kalshi_live"), "polymarket": state.get("pm_live"),
            "updated": state.get("updated_ts"), "events": state.get("events")}
