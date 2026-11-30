"""The +EV bot on every line the screener can see (2026-11-29).

Michael: "so there are more lines for the bot to scan". bot/ev_main.py / ev_live.py
only read NFL/CFB/tennis markets themselves. The screener (bot/ev_screener.py) sees
every league SportsGameOdds has, and bot/kalshi_map.py finds the real Kalshi market
(order book) for full-game moneyline/total/spread in NBA, NHL, NCAAB, NFL and NCAAF.
This takes the screener's Kalshi +EV rows that the bot does NOT already read itself
(feed_copy rows), applies the bot's own rules, re-reads the order book right before
deciding, and records the bet the same way the bot does (ev_bot_placed, so the
simulation follows it as source="bot", book Kalshi).

Since 2026-11-30 (Michael: "+ev bot should be able to bet pregame bets too"): every pregame and
live row on all three exchanges - Kalshi, Polymarket US and Crypto.com (pregame only) - not just
the Kalshi lines the bots don't read themselves. One bet per line, at whichever exchange has the
best EV; a line ev_main / ev_live already bet is skipped.

PAPER ONLY: with config.EV_DRY_RUN off it does nothing (real orders from this path
aren't built - they need the ticker/side plumbing ev_executor has). Never raises.
"""
from __future__ import annotations

import logging
import time

from . import config, db, exchange_depth

log = logging.getLogger("arb_bot.ev_wide")
BOOKS = ("kalshi_bot", "polymarket_bot", "cdna")
ID_BASE = 1_000_000_000          # fill ids for this path (ev_fills ids never get near)
MAX_PER_SCAN = 10
LIVE_MAX_SHARP_AGE_S = config.EV_PAPER_LIVE_MAX_SHARP_AGE_S   # in play the feed's prop prices go stale fast (checked 2026-11-29)
_warned = False


def ensure() -> None:
    with db.get_conn() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ev_bot_placed (
            fill_id INTEGER PRIMARY KEY, ts REAL NOT NULL, book TEXT NOT NULL, event_id TEXT NOT NULL,
            odd_id TEXT NOT NULL, line REAL, ask REAL NOT NULL, fair_prob REAL, net_edge REAL,
            size_dollars REAL, dry_run INTEGER, source TEXT, sport TEXT, family TEXT, match_key TEXT, outcome TEXT)""")


def passes(r: dict, now: float) -> str | None:
    """Why the bot would NOT take this screener row, or None. Same bars the bot uses. Pure."""
    if r.get("book") not in BOOKS:
        return "not an exchange the bot can bet"
    if not (r.get("check") or {}).get("ok"):
        return "sharp check failed"
    if r.get("stale"):
        return "stale price"
    ev, n = r.get("ev") or 0.0, r.get("n_sharp") or 0
    if n < config.MIN_SHARP_BOOKS_FOR_CONFIDENCE and ev < config.EV_PAPER_SINGLE_BOOK_MIN_EDGE:
        return "one sharp book"
    if ev < config.MIN_EV_EDGE:
        return "edge too small"
    cap = config.EV_TOTAL_MAX_EDGE if r.get("bet_type") == "ou" else 0.20
    if ev > cap:
        return "edge too big to trust"
    ask = 1 / r["decimal"] if r.get("decimal") else None
    if ask is None or abs((r.get("fair_p") or 0) - ask) > config.EV_MAX_ASK_FAIR_GAP:
        return "price far from fair"
    if r.get("live") and (r.get("sharp_age_s") is None or r["sharp_age_s"] > LIVE_MAX_SHARP_AGE_S):
        return "sharp price too old for an in-play bet"
    if r.get("start_ts") and not r.get("live") and r["start_ts"] < now:
        return "already started"
    L = r.get("liq") or {}
    if not L.get("ok") or L.get("empty") or not L.get("ref"):
        return "order book not read"
    return None


def _placed(now: float) -> tuple[set, dict]:
    with db.get_conn() as conn:
        rows = conn.execute("SELECT event_id, odd_id, line FROM ev_bot_placed WHERE ts > ?",
                            (now - 4 * 86400,)).fetchall()
    keys = {(e, o, exchange_depth.line_key(l)) for e, o, l in rows}
    per_game: dict = {}
    for e, _, _ in rows:
        per_game[e] = per_game.get(e, 0) + 1
    return keys, per_game


def _next_id(conn) -> int:
    m = conn.execute("SELECT MAX(fill_id) FROM ev_bot_placed WHERE fill_id >= ?", (ID_BASE,)).fetchone()[0]
    return (m or ID_BASE) + 1


def step(rows: list[dict], now: float | None = None, fetch=None) -> list[dict]:
    """Record a paper bet for every row that passes and still passes on a fresh order-book read.
    `fetch(ref)` -> ladders (default: the exchange's own live book). Returns what was placed."""
    global _warned
    now = time.time() if now is None else now
    if not config.EV_DRY_RUN:
        if not _warned:
            log.warning("ev_wide: EV_DRY_RUN is off - wide-scan real orders aren't built, skipping")
            _warned = True
        return []
    try:
        ensure()
        done, per_game = _placed(now)
    except Exception:  # noqa: BLE001
        log.exception("ev_wide: db read failed")
        return []
    out = []
    for r in sorted(rows, key=lambda x: -(x.get("ev") or 0)):
        if len(out) >= MAX_PER_SCAN:
            break
        key = (r.get("event_id"), r.get("odd_id"), exchange_depth.line_key(r.get("line")))
        if key in done or per_game.get(r.get("event_id"), 0) >= config.EV_PAPER_MAX_BETS_PER_GAME or passes(r, now):
            continue
        L = r["liq"]
        lad = fetch(L["ref"]) if fetch else _fetch(r["book"], L["ref"], now)    # fresh read, right before deciding
        fee = config_fee(r["book"])
        s = exchange_depth.summarize((lad or {}).get(L["side"]) or [], r["fair_p"], fee)
        if not lad or s.get("empty") or (s.get("ev_now") or 0) < config.MIN_EV_EDGE \
                or s.get("ev_usd", 0) < config.EV_TRADE_SIZE_MIN_DOLLARS:
            continue
        f = exchange_depth.fill(s["levels"], min(config.EV_TRADE_SIZE_DOLLARS, s["ev_usd"]), s["ev_worst"])
        if not f or f["usd"] < config.EV_TRADE_SIZE_MIN_DOLLARS:
            continue
        ask = f["avg"]
        edge = r["fair_p"] / (ask + fee * ask * (1 - ask)) - 1
        try:
            with db.get_conn() as conn:
                fid = _next_id(conn)
                conn.execute("INSERT INTO ev_bot_placed VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (fid, now, r["book"], str(r["event_id"]), r["odd_id"],
                              None if r.get("line") is None else float(r["line"]), float(ask), r["fair_p"],
                              edge, round(f["usd"], 2), 1, "live" if r.get("live") else "wide",
                              (r.get("league") or "").lower(), r.get("bet_type"), L["ref"], L["side"]))
        except Exception:  # noqa: BLE001
            log.exception("ev_wide: could not record")
            continue
        done.add(key)
        per_game[r["event_id"]] = per_game.get(r["event_id"], 0) + 1
        log.info("ev_wide PAPER bet (%s): %s %s %s @ %.3f ($%.2f, edge %+.1f%%, %s %s)", r["book"], r.get("event"), r.get("market"),
                 r.get("selection"), ask, f["usd"], edge * 100, L["ref"], L["side"])
        out.append({"fill_id": fid, "event": r.get("event"), "selection": r.get("selection"), "ask": ask,
                    "usd": f["usd"], "edge": edge, "ref": L["ref"], "side": L["side"]})
    return out


def _fetch(book: str, ref: str, now: float) -> dict | None:
    if book == "kalshi_bot":
        return exchange_depth._kalshi_fetch(ref)
    if book == "polymarket_bot":
        return exchange_depth._pm_fetch([ref]).get(ref)
    from .cdna_map import CDNA                   # its book comes through Owls (up to 4 min old)
    return CDNA.ladders(ref, now)


def config_fee(book: str = "kalshi_bot") -> float:
    from .ev_screener import FEE_COEF
    return FEE_COEF.get(book, 0.07)
