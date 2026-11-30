"""The +EV bot's own Kalshi / Polymarket prices -> the tracker's screener.

Added 2026-11-27 (Michael: "try to incorporate the ev kalshi polymarket bot
with this. right now just start with simulation and testing").

The +EV bots (bot/ev_main.py pre-game, bot/ev_live.py in play) read Kalshi
and Polymarket US DIRECTLY - REST for pre-game, the WebSocket order books
in play - and match every market to a SportsGameOdds event. That's more
markets and fresher prices than SportsGameOdds' own copy of the two
exchanges (2026-11-27: ~6k Kalshi prices in the feed vs ~13.6k markets read
directly). This module:

  publish(matched)   - called by the bots for every matched market: writes
                       each side's ask, mapped to the SportsGameOdds oddID +
                       line of the SAME bet, into `ev_venue_quotes`.
  overlay(events)    - called by the tracker's screener: adds those prices
                       to the events as two extra books, "kalshi_bot" and
                       "polymarket_bot". From there they go through the same
                       sharp check, +EV board and paper simulation (CLV,
                       markouts, grading) as every other book - nothing is
                       re-derived, and the names keep them apart from the
                       feed's "kalshi"/"polymarket" so the two can be
                       compared side by side.

Never places anything. The mapping from a bot record to an oddID uses only
the sharp record the bot already matched (same event, same team/side, same
line), never a name guess.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone

from . import db

log = logging.getLogger("arb_bot.ev_bridge")

BOOK = {"kalshi": "kalshi_bot", "polymarket_us": "polymarket_bot"}
BOOKS = set(BOOK.values())
PREGAME_MAX_AGE_S = 15 * 60      # ev_main re-reads every market every few minutes
LIVE_MAX_AGE_S = 90              # in play a price is only good while the stream keeps it fresh
_LIVE_THROTTLE_S = 2.0
_last_pub: dict = {}
_lock = threading.Lock()


def ensure() -> None:
    with db.get_conn() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ev_venue_quotes (
            venue TEXT NOT NULL, event_id TEXT NOT NULL, odd_id TEXT NOT NULL, line_key TEXT NOT NULL,
            line REAL, ask REAL NOT NULL, ref TEXT, ts REAL NOT NULL, live INTEGER NOT NULL DEFAULT 0,
            sport TEXT, family TEXT, match_key TEXT, side TEXT, size REAL,
            PRIMARY KEY (venue, event_id, odd_id, line_key))""")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(ev_venue_quotes)")}
        for col, typ in (("side", "TEXT"), ("size", "REAL")):     # added 2026-11-28
            if col not in cols:
                conn.execute(f"ALTER TABLE ev_venue_quotes ADD COLUMN {col} {typ}")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_ev_venue_quotes_ts ON ev_venue_quotes (ts)")


def _side_of(team, sharp) -> str | None:
    if team == getattr(sharp, "home", None):
        return "home"
    if team == getattr(sharp, "away", None):
        return "away"
    return None


def odd_map(matched) -> dict:
    """{outcome: (oddID, line)} for every outcome of this matched market, in
    SportsGameOdds terms. Empty when it can't be mapped for sure. Pure."""
    sh, fam = matched.sharp_record, matched.family
    if fam in ("game", "match"):
        keys = list(sh.sides)
        if len(keys) != 2:
            return {}
        # tennis keeps the sides in (away, home) order; its .away/.home are sorted names
        away = keys[0] if fam == "match" else sh.away
        home = keys[1] if fam == "match" else sh.home
        if {away, home} != set(keys):
            return {}
        return {away: ("points-away-game-ml-away", None), home: ("points-home-game-ml-home", None)}
    if fam == "total":
        return {"over": ("points-all-game-ou-over", sh.line), "under": ("points-all-game-ou-under", sh.line)}
    if fam == "spread":
        s = _side_of(sh.team, sh)
        if s is None:
            return {}
        o = "away" if s == "home" else "home"
        return {"cover": (f"points-{s}-game-sp-{s}", sh.line), "no_cover": (f"points-{o}-game-sp-{o}", -sh.line)}
    if fam == "team_total":
        s = _side_of(sh.team, sh)
        if s is None:
            return {}
        return {"yes": (f"points-{s}-game-ou-over", sh.line), "no": (f"points-{s}-game-ou-under", sh.line)}
    return {}


NO_OUTCOMES = ("no", "under", "no_cover")


def kalshi_contract_side(record, outcome: str, side) -> str:
    """Which real Kalshi contract ('yes'/'no') this outcome buys. Uses the side's kalshi_side, but
    when BOTH sides of the record point at the same ticker (one two-sided market: total, team total,
    overtime ...) the no/under/no_cover side is always NO. Guards against a normalizer that forgot
    to set kalshi_side="no" - found 2026-11-29 on NFL/CFB team totals, where the Under side said
    "yes" and a real order would have bought the Over. Pure."""
    ks = getattr(side, "kalshi_side", None) or "yes"
    if ks == "yes" and outcome in NO_OUTCOMES:
        sides = getattr(record, "sides", None) or {}
        if any(k != outcome and getattr(v, "ref", None) == getattr(side, "ref", None) for k, v in sides.items()):
            return "no"
    return ks


def book_side(matched, outcome: str, side) -> str | None:
    """Which side of the market's order book this outcome buys: Kalshi
    'yes'/'no' (the same field orders use), Polymarket 'long'/'short'.
    None when it can't be told for sure. Pure."""
    if matched.venue == "kalshi":
        ks = kalshi_contract_side(matched.venue_record, outcome, side)
        return ks if ks in ("yes", "no") else None
    src = getattr(side, "price_source", None)
    if src == "pmus_long_quote":
        return "long"
    if src == "pmus_short_quote":
        return "short"
    if src == "pmus_decoded_quote" and outcome in ("cover", "no_cover"):
        cil = getattr(matched.venue_record, "cover_is_long", None)
        if cil is None:
            return None
        return "long" if (outcome == "cover") == bool(cil) else "short"
    return None


def log_placed(fill_id, matched, outcome: str, ask: float, fair_prob: float, net_edge: float,
               size_dollars: float, dry_run: bool, source: str, now: float | None = None) -> bool:
    """The +EV bot placed (paper or real) a bet: save which SportsGameOdds bet
    it is (event, oddID, line) so the tracker's simulation can record and
    follow it like its own paper bets. Never raises."""
    try:
        m = odd_map(matched).get(outcome)
        event_id = getattr(matched.sharp_record, "event_ref", None)
        if not m or not event_id or matched.venue not in BOOK:
            return False
        odd_id, line = m
        with db.get_conn() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS ev_bot_placed (
                fill_id INTEGER PRIMARY KEY, ts REAL NOT NULL, book TEXT NOT NULL, event_id TEXT NOT NULL,
                odd_id TEXT NOT NULL, line REAL, ask REAL NOT NULL, fair_prob REAL, net_edge REAL,
                size_dollars REAL, dry_run INTEGER, source TEXT, sport TEXT, family TEXT, match_key TEXT, outcome TEXT)""")
            conn.execute("INSERT OR IGNORE INTO ev_bot_placed VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (fill_id, time.time() if now is None else now, BOOK[matched.venue], str(event_id), odd_id,
                          None if line is None else float(line), float(ask), fair_prob, net_edge, size_dollars,
                          int(bool(dry_run)), source, matched.sport, matched.family, matched.match_key, outcome))
        return True
    except Exception:  # noqa: BLE001
        log.exception("ev_bridge: could not log placed bet")
        return False


def placed_since(after_fill_id: int = 0) -> list[dict]:
    try:
        with db.get_conn() as conn:
            cur = conn.execute("SELECT * FROM ev_bot_placed WHERE fill_id > ? ORDER BY fill_id", (after_fill_id,))
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception:  # noqa: BLE001 - table not created yet
        return []


def rows_for(matched, now: float, live: bool = False) -> list[tuple]:
    """DB rows (one per priced side) for one matched market. Pure."""
    venue = BOOK.get(matched.venue)
    event_id = getattr(matched.sharp_record, "event_ref", None)
    m = odd_map(matched)
    if not venue or not event_id or not m:
        return []
    out = []
    for outcome, side in matched.venue_record.sides.items():
        if outcome not in m or side.ask is None or not 0 < side.ask < 1:
            continue
        odd_id, line = m[outcome]
        out.append((venue, str(event_id), odd_id, "" if line is None else f"{float(line):g}",
                    None if line is None else float(line), float(side.ask), getattr(side, "ref", None),
                    now, int(live), matched.sport, matched.family, matched.match_key,
                    book_side(matched, outcome, side), getattr(side, "ask_size", None)))
    return out


def publish(matched_list, now: float | None = None, live: bool = False) -> int:
    """Write the current asks of these matched markets. In play, at most one
    write per market every couple of seconds. Never raises."""
    now = time.time() if now is None else now
    rows = []
    for m in matched_list:
        if live:
            k = (m.venue, m.match_key)
            with _lock:
                if now - _last_pub.get(k, 0) < _LIVE_THROTTLE_S:
                    continue
                _last_pub[k] = now
        try:
            rows += rows_for(m, now, live)
        except Exception:  # noqa: BLE001 - a bad record never stops the bot
            log.exception("ev_bridge: could not map %s", getattr(m, "match_key", "?"))
    if not rows:
        return 0
    try:
        ensure()
        with db.get_conn() as conn:
            conn.executemany("INSERT OR REPLACE INTO ev_venue_quotes (venue, event_id, odd_id, line_key, line, ask, "
                             "ref, ts, live, sport, family, match_key, side, size) "
                             "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    except Exception:  # noqa: BLE001
        log.exception("ev_bridge: publish failed")
        return 0
    return len(rows)


def load(now: float | None = None) -> list[dict]:
    """Every quote still fresh enough to use (pre-game 15 min, in play 90 s)."""
    now = time.time() if now is None else now
    try:
        ensure()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM ev_venue_quotes WHERE ts < ?", (now - 24 * 3600,))
            cur = conn.execute("SELECT venue, event_id, odd_id, line, ask, ref, ts, live, side, size FROM ev_venue_quotes "
                               "WHERE ts >= ?", (now - PREGAME_MAX_AGE_S,))
            rows = cur.fetchall()
    except Exception:  # noqa: BLE001
        log.exception("ev_bridge: load failed")
        return []
    out = []
    for venue, event_id, odd_id, line, ask, ref, ts, live, side, size in rows:
        if live and now - ts > LIVE_MAX_AGE_S:
            continue
        out.append({"venue": venue, "event_id": event_id, "odd_id": odd_id, "line": line, "ask": ask,
                    "ref": ref, "ts": ts, "live": bool(live), "side": side, "size": size})
    return out


def _american(p: float) -> float:
    return -100 * p / (1 - p) if p >= 0.5 else 100 * (1 - p) / p


def overlay(events: list[dict], quotes: list[dict]) -> int:
    """Add the bot's prices to these SportsGameOdds events (in place) as books
    kalshi_bot / polymarket_bot. Only on an oddID the event already has. Pure
    apart from mutating `events`. Returns how many prices were added."""
    by_ev: dict = {}
    for q in quotes:
        by_ev.setdefault(q["event_id"], []).append(q)
    n = 0
    for ev in events:
        qs = by_ev.get(ev.get("eventID"))
        if not qs:
            continue
        odds = ev.get("odds") or {}
        for q in qs:
            entry = odds.get(q["odd_id"])
            if not isinstance(entry, dict):
                continue
            bb = {"odds": f"{_american(q['ask']):+.2f}", "available": True,
                  "lastUpdatedAt": datetime.fromtimestamp(q["ts"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                  "botRef": q["ref"]}
            if q["line"] is not None:
                bb["spread" if "-sp-" in q["odd_id"] else "overUnder"] = f"{q['line']:g}"
            have = (entry.get("byBookmaker") or {}).get(q["venue"]) or {}
            if have.get("liveBook"):
                continue        # a live order-book price (kalshi/pm_live_books) beats the bot's older read
            entry.setdefault("byBookmaker", {})[q["venue"]] = bb
            n += 1
    merge_kalshi(events)
    return n


# SportsGameOdds' "kalshi" price already includes Kalshi's taker fee (checked against 50 real
# order books, 2026-11-29); the bot's "kalshi_bot" price is the raw ask (fee charged later).
KALSHI_FEE_COEF = 0.07


def strip_kalshi_fee(p_eff: float, c: float = KALSHI_FEE_COEF) -> float:
    """Raw Kalshi ask from a fee-included price: solves p + c*p*(1-p) = p_eff. Pure."""
    if not c:
        return p_eff
    b = 1 + c
    return (b - (b * b - 4 * c * p_eff) ** 0.5) / (2 * c)


# Lines whose SportsGameOdds Kalshi price does NOT include Kalshi's fee: NHL team totals read
# 1.6-1.8c BELOW order-book ask + fee on all 48 checked (2026-11-29) - exactly the fee -
# while every other checked line type matched ask + fee to the tenth of a cent.
def _feed_price_has_fee(league: str, odd_id: str) -> bool:
    return not (league == "NHL" and re.match(r"^points-(home|away)-[^-]+-ou-(over|under)$", odd_id or ""))


def merge_kalshi(events: list[dict]) -> int:
    """One Kalshi book per line (Michael 2026-11-29: "include the bots to combine with the
    sportsgameodds feed"). The bot's direct read ("kalshi_bot") wins where it has the line;
    otherwise SportsGameOdds' copy ("kalshi") becomes the kalshi_bot price, with its built-in fee
    taken back out so the fee is charged exactly once, and marked feedCopy. The separate "kalshi"
    book is then removed. In place; returns how many feed prices were folded in."""
    from .ev_screener import american_to_decimal   # lazy: ev_screener imports this module
    n = 0
    for ev in events:
        links = (ev.get("links") or {}).get("bookmakers")
        if isinstance(links, dict) and links.get("kalshi") and not links.get("kalshi_bot"):
            links["kalshi_bot"] = links["kalshi"]
        for odd_id, entry in (ev.get("odds") or {}).items():
            bb = entry.get("byBookmaker") if isinstance(entry, dict) else None
            if not isinstance(bb, dict) or "kalshi" not in bb:
                continue
            feed = bb.pop("kalshi")
            if "kalshi_bot" in bb or not isinstance(feed, dict) or feed.get("available") is False:
                continue
            dec = american_to_decimal(feed.get("odds"))
            if dec is None:
                continue
            raw = strip_kalshi_fee(1 / dec) if _feed_price_has_fee(ev.get("leagueID"), odd_id) else 1 / dec
            if not 0.005 < raw < 0.995:
                continue
            bb["kalshi_bot"] = {**feed, "odds": f"{_american(raw):+.2f}", "feedCopy": True}
            n += 1
    return n
