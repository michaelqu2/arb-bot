"""
Line tracker for +EV bets - added 2026-11-26 (Michael: "start the kalshi
polymarket ev bot again. this time I need you to track the clv line (how
lines move right after i bet) very carefully").

For EVERY fill in ev_fills (pregame and live, real and dry-run) this takes
a series of "marks" on a fixed schedule from the moment of the fill until
the game starts, each one recording, for the EXACT contract side we hold:

  * the venue's own price right now - Kalshi's live order book
    (GET /markets/{t}/orderbook: the /markets list endpoint lags in fast
    moves, see CLAUDE.md's all-Kalshi notes) or Polymarket's bbo - as ask,
    bid and mid;
  * the sharp books' no-vig fair chance for the SAME bet at the SAME line
    (SportsGameOdds, one targeted request for every due game at once,
    re-normalised with the same sharp_ingest functions the bot bets on), and
    how many books back it;
  * the sharp books' CURRENT line for that market (spread/total), so a
    line moving off our number (e.g. 3.5 -> 4.5) is recorded as a line move,
    never silently compared against a different bet.

Schedule (seconds after the fill): 5, 15, 30, 60, 120, 300, 600, 900, 1800,
3600, 7200, 14400, then every 30 min, every 10 min inside the last 2 h,
every 2 min inside the last 15 min - stopping at kickoff. The last mark
before kickoff is the closing line. Live bets (source='live'): 5 s .. 30 min.

Every mark is stored as is (ev_line_marks); nothing is overwritten. Moves are
always measured in OUR direction: + means the market now values what we
bought more than we paid / than the sharp books did when we bet.

Read-only: nothing here places or changes an order.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

from . import config, db

log = logging.getLogger("arb_bot.ev_line_tracker")

EARLY_S = (5, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400)
LIVE_S = (5, 10, 20, 30, 60, 120, 300, 600, 1800)
TICK_S = 2.0
LATE_EVERY_S = 1800          # after the early schedule, until 2 h before kickoff
FINAL_2H_EVERY_S = 600
FINAL_15M_EVERY_S = 120
UNKNOWN_START_MAX_S = 2 * 86400   # no kickoff time known: stop after 2 days

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ev_line_track (
    fill_id INTEGER PRIMARY KEY,
    start_ts REAL,                 -- real kickoff (SportsGameOdds status.startsAt)
    done INTEGER NOT NULL DEFAULT 0,
    note TEXT
);
CREATE TABLE IF NOT EXISTS ev_line_marks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fill_id INTEGER NOT NULL,
    due_s REAL NOT NULL,           -- planned seconds after the fill
    ts REAL NOT NULL,              -- when the mark was actually taken
    venue_ask REAL, venue_bid REAL, venue_mid REAL, venue_ask_qty REAL,
    fair_prob REAL, n_books INTEGER,
    sharp_line REAL,               -- sharp books' current line for this market (spread/total)
    error TEXT,
    UNIQUE (fill_id, due_s)
);
CREATE INDEX IF NOT EXISTS idx_ev_line_marks_fill ON ev_line_marks (fill_id, ts);
"""


def ensure() -> None:
    with db.get_conn() as conn:
        conn.executescript(_SCHEMA)


# --- schedule (pure) ------------------------------------------------------------------

def schedule(fill_ts: float, start_ts: float | None, live: bool = False) -> list[float]:
    """Planned mark times as seconds after the fill. Pure."""
    if live:
        return list(LIVE_S)
    horizon = (start_ts - fill_ts) if start_ts else UNKNOWN_START_MAX_S
    if horizon <= 0:
        return []
    out = [s for s in EARLY_S if s < horizon]
    t = (out[-1] if out else 0) + LATE_EVERY_S
    while t < horizon - 2 * 3600:
        out.append(t)
        t += LATE_EVERY_S
    for every, window in ((FINAL_2H_EVERY_S, 2 * 3600), (FINAL_15M_EVERY_S, 15 * 60)):
        t = horizon - window
        while t < horizon:
            if t > (out[-1] if out else 0) + 1:
                out.append(t)
            t += every
    if start_ts:          # one last mark right before the start = the close
        last = horizon - 30
        if last > (out[-1] if out else 0) + 1:
            out.append(last)
    return sorted(set(round(x, 1) for x in out if 0 < x < horizon))


def next_due(planned: list[float], taken: set, elapsed: float) -> float | None:
    """The most recent planned mark that is due and not taken (older missed
    ones are skipped - a late mark is never back-filled with a later price)."""
    last = max(taken) if taken else -1
    due = [s for s in planned if last < s <= elapsed]
    return max(due) if due else None


# --- prices ---------------------------------------------------------------------------

def side_quote_from_kalshi_book(book: dict, side: str) -> dict:
    """Our side's ask/bid from a Kalshi orderbook (bids only on both sides):
    YES ask = 1 - best NO bid, YES bid = best YES bid; NO is the mirror. Pure."""
    def levels(key):
        out = []
        for p, q in (book.get(key) or []):
            try:
                if float(q) > 0:
                    out.append((float(p), float(q)))
            except (TypeError, ValueError):
                continue
        return out
    mine, other = (levels("yes_dollars"), levels("no_dollars")) if side == "yes" else (levels("no_dollars"), levels("yes_dollars"))
    ask = round(1 - max(other)[0], 4) if other else None
    ask_qty = max(other)[1] if other else None
    bid = max(mine)[0] if mine else None
    return _quote(ask, bid, ask_qty)


def side_quote_from_pm_bbo(bbo: dict, side: str) -> dict:
    """Our side's ask/bid from a Polymarket US bbo: long ask = longQuote,
    long bid = bestBid; short ask = shortQuote, short bid = 1 - long ask. Pure."""
    def money(v):
        if isinstance(v, dict):
            v = v.get("value")
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    long_ask, long_bid, short_ask = money(bbo.get("longQuote")), money(bbo.get("bestBid")), money(bbo.get("shortQuote"))
    if side == "long":
        return _quote(long_ask, long_bid, None)
    return _quote(short_ask, round(1 - long_ask, 4) if long_ask is not None else None, None)


def _quote(ask, bid, qty) -> dict:
    mid = round((ask + bid) / 2, 4) if ask is not None and bid is not None else (ask if bid is None else bid)
    return {"venue_ask": ask, "venue_bid": bid, "venue_mid": mid, "venue_ask_qty": qty}


def _kalshi_quote(ticker: str, side: str) -> dict:
    from . import executor, kalshi_auth
    path = f"/trade-api/v2/markets/{ticker}/orderbook"
    r = executor._http().get(f"{config.KALSHI_API_BASE}/markets/{ticker}/orderbook",
                             headers=kalshi_auth.auth_headers("GET", path), timeout=8)
    r.raise_for_status()
    return side_quote_from_kalshi_book(r.json().get("orderbook_fp") or {}, side)


def _pm_quote(slug: str, side: str) -> dict:
    from . import polymarket_client
    return side_quote_from_pm_bbo(polymarket_client.get_moneyline_bbo(slug), side)


def venue_quote(fill: dict) -> dict:
    if fill["venue"] == "kalshi":
        return _kalshi_quote(fill["ref"], fill["side"])
    return _pm_quote(fill["ref"], fill["side"])


def sharp_reading(fill: dict, event: dict) -> dict:
    """Fair chance for exactly this fill's bet (same match_key = same line) and
    the sharp books' current line for the market."""
    from .ev_live import _refresh_one_event_family
    family = fill["family"]
    if family == "match":
        from . import sharp_ingest
        rec, _ = sharp_ingest.normalize_sharp_tennis_match(event, fill["sport"], sharp_ingest.SHARP_BOOKS)
        records = {rec.match_key: rec} if rec else {}
    else:
        records = _refresh_one_event_family(event, fill["sport"], family)
    out = {"fair_prob": None, "n_books": None, "sharp_line": None}
    rec = records.get(fill["match_key"])
    if rec is not None:
        q = rec.sides.get(fill["outcome"])
        if q is not None:
            out["fair_prob"], out["n_books"] = q.fair_prob, q.n_books
    # the sharp books' current line for this market - same team for spreads
    lines = [getattr(r, "line", None) for r in records.values()
             if fill["family"] != "spread" or getattr(r, "team", None) == fill.get("team")]
    lines = [x for x in lines if x is not None]
    if lines:
        out["sharp_line"] = lines[0]
    elif rec is not None:
        out["sharp_line"] = getattr(rec, "line", None)
    return out


def start_from_event(event: dict) -> float | None:
    s = ((event.get("status") or {}).get("startsAt"))
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# --- the tracker ----------------------------------------------------------------------

def _fills_to_track() -> list[dict]:
    ensure()
    return db._acct_select(
        "SELECT f.*, t.start_ts AS track_start, t.done AS track_done FROM ev_fills f "
        "LEFT JOIN ev_line_track t ON t.fill_id = f.id "
        "WHERE COALESCE(t.done, 0) = 0 AND f.ts > ?", (time.time() - 14 * 86400,))


def _taken(fill_id: int) -> set:
    return {r["due_s"] for r in db._acct_select("SELECT due_s FROM ev_line_marks WHERE fill_id = ?", (fill_id,))}


def _save_track(fill_id: int, start_ts=None, done=None, note=None) -> None:
    with db.get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO ev_line_track (fill_id) VALUES (?)", (fill_id,))
        if start_ts is not None:
            conn.execute("UPDATE ev_line_track SET start_ts = ? WHERE fill_id = ?", (start_ts, fill_id))
        if done is not None:
            conn.execute("UPDATE ev_line_track SET done = ?, note = COALESCE(?, note) WHERE fill_id = ?", (int(done), note, fill_id))


def _save_mark(fill_id: int, due_s: float, mark: dict) -> None:
    with db.get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO ev_line_marks (fill_id, due_s, ts, venue_ask, venue_bid, venue_mid, venue_ask_qty,"
            " fair_prob, n_books, sharp_line, error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (fill_id, due_s, mark["ts"], mark.get("venue_ask"), mark.get("venue_bid"), mark.get("venue_mid"),
             mark.get("venue_ask_qty"), mark.get("fair_prob"), mark.get("n_books"), mark.get("sharp_line"),
             mark.get("error")))


def tick(now: float | None = None, fetch_events=None, quote_fn=None) -> int:
    """Take every mark that is due right now. Returns how many were taken.
    SportsGameOdds is called only when some mark is due (or a kickoff time is
    still unknown) - one request for every such game at once."""
    from . import sharp_odds_client
    now = time.time() if now is None else now
    fetch_events = fetch_events or sharp_odds_client.get_events_by_ids
    quote_fn = quote_fn or venue_quote
    work = []
    for f in _fills_to_track():
        live = f.get("source") == "live"
        start = f["track_start"]
        if start and not live and now >= start:
            _save_track(f["id"], done=True, note="past kickoff")
            continue
        planned = schedule(f["ts"], start, live)
        elapsed = now - f["ts"]
        if not planned or elapsed > planned[-1] + 600:
            _save_track(f["id"], done=True, note="schedule done")
            continue
        slot = next_due(planned, _taken(f["id"]), elapsed)
        if slot is not None or (start is None and not live):
            work.append((f, slot))
    if not work:
        return 0
    events = {}
    ids = sorted({f["event_ref"] for f, _ in work if f["event_ref"]})
    if ids:
        try:
            events = {e.get("eventID"): e for e in fetch_events(ids)}
        except Exception as e:  # noqa: BLE001 - venue marks still go in, sharp marked missing
            log.warning("line tracker: sharp fetch failed: %s", e)
    taken_n = 0
    for f, slot in work:
        ev = events.get(f["event_ref"])
        live = f.get("source") == "live"
        if f["track_start"] is None and ev is not None:
            start = start_from_event(ev)
            if start is not None:
                _save_track(f["id"], start_ts=start)
                if not live and now >= start:
                    _save_track(f["id"], done=True, note="past kickoff")
                    continue
                slot = next_due(schedule(f["ts"], start, live), _taken(f["id"]), now - f["ts"])
        if slot is None:
            continue
        mark = {"ts": now}
        errs = []
        try:
            mark.update(quote_fn(f))
        except Exception as e:  # noqa: BLE001
            errs.append(f"venue: {str(e)[:120]}")
        if ev is not None:
            try:
                mark.update(sharp_reading(f, ev))
            except Exception as e:  # noqa: BLE001
                errs.append(f"sharp: {str(e)[:120]}")
        else:
            errs.append("sharp: event not returned")
        mark["error"] = "; ".join(errs) or None
        _save_mark(f["id"], slot, mark)
        taken_n += 1
    return taken_n


def loop() -> None:
    ensure()
    log.info("+EV line tracker running (every %.0fs)", TICK_S)
    while True:
        try:
            tick()
        except Exception:  # noqa: BLE001 - never let tracking kill the bot
            log.exception("line tracker tick failed")
        time.sleep(TICK_S)


def start_thread() -> threading.Thread:
    t = threading.Thread(target=loop, daemon=True, name="ev-line-tracker")
    t.start()
    return t


# --- analysis (pure) ----------------------------------------------------------------------

def moves(fill: dict, marks: list[dict]) -> list[dict]:
    """Each mark as moves in OUR direction (+ = good for us), in chance points:
      venue_move  = venue mid now - the price we paid
      ask_move    = venue ask now - the price we paid (what it would cost now)
      sharp_move  = sharp fair now - sharp fair when we bet
      clv         = sharp fair now - the price we paid (+ = we beat this line)
    A spread/total whose sharp line moved off our number has no fair at our
    line (fair_prob None) - its line move is reported instead."""
    paid = fill["fill_price"]
    out = []
    for m in sorted(marks, key=lambda m: m["ts"]):
        mid, ask, fair = m.get("venue_mid"), m.get("venue_ask"), m.get("fair_prob")
        line_move = None
        if fill.get("line") is not None and m.get("sharp_line") is not None:
            line_move = _line_move_for_us(fill, m["sharp_line"])
        out.append({"due_s": m["due_s"], "ts": m["ts"], "after_s": m["ts"] - fill["ts"],
                    "venue_mid": mid, "venue_ask": ask, "fair_prob": fair, "n_books": m.get("n_books"),
                    "sharp_line": m.get("sharp_line"), "line_move": line_move,
                    "venue_move": None if mid is None else mid - paid,
                    "ask_move": None if ask is None else ask - paid,
                    "sharp_move": None if fair is None else fair - fill["fair_prob"],
                    "clv": None if fair is None else fair - paid,
                    "error": m.get("error")})
    return out


def _line_move_for_us(fill: dict, now_line: float) -> float:
    """Points the sharp line moved, + = toward us (our number is now better
    than the market's). Over: total rises -> + . Under: total falls -> + .
    Spread lines are signed points GIVEN to the team (favourite -6.5,
    underdog +6.5): 'cover' bought at -6.5 and the line now -7.5 -> + (we
    lay fewer points than the market); 'no_cover' is the mirror. Pure."""
    diff = now_line - fill["line"]
    return {"over": diff, "under": -diff, "cover": -diff, "no_cover": diff}.get(fill["outcome"], 0.0)


def close_of(mv: list[dict], start_ts: float | None) -> dict | None:
    """The closing mark: last one taken before kickoff with a sharp price."""
    pre = [m for m in mv if (start_ts is None or m["ts"] < start_ts)]
    with_fair = [m for m in pre if m["fair_prob"] is not None]
    return (with_fair or pre or [None])[-1]


CHECKPOINTS = ((60, "1m"), (300, "5m"), (900, "15m"), (3600, "1h"), (14400, "4h"))


def at(mv: list[dict], seconds: float) -> dict | None:
    """The mark planned at exactly `seconds` - None until it has been taken
    (never a stand-in from an earlier mark)."""
    return next((m for m in mv if abs(m["due_s"] - seconds) < 0.5), None)


def summary(rows: list[tuple[dict, list[dict], float | None]], now: float | None = None) -> dict:
    """Averages by checkpoint across fills: mean move and share moving our way."""
    def agg(vals):
        vals = [v for v in vals if v is not None]
        if not vals:
            return {"n": 0, "mean": None, "our_way": None}
        return {"n": len(vals), "mean": sum(vals) / len(vals), "our_way": sum(v > 1e-9 for v in vals) / len(vals),
                "against": sum(v < -1e-9 for v in vals) / len(vals)}
    out = {}
    for sec, label in CHECKPOINTS:
        pts = [p for p in (at(mv, sec) for _f, mv, _s in rows) if p is not None]
        out[label] = {k: agg([p[k] for p in pts]) for k in ("venue_move", "sharp_move", "clv")}
    # the close only counts once the game has started; until then "latest"
    now = time.time() if now is None else now
    closes = [close_of(mv, s) for _f, mv, s in rows if s is not None and s <= now]
    closes = [c for c in closes if c is not None]
    out["close"] = {k: agg([c[k] for c in closes]) for k in ("venue_move", "sharp_move", "clv")}
    latest = [mv[-1] for _f, mv, s in rows if mv and not (s is not None and s <= now)]
    out["latest"] = {k: agg([c[k] for c in latest]) for k in ("venue_move", "sharp_move", "clv")}
    return out


def report_rows(days: float = 14) -> list[tuple[dict, list[dict], float | None]]:
    ensure()
    fills = db._acct_select("SELECT f.*, t.start_ts FROM ev_fills f LEFT JOIN ev_line_track t ON t.fill_id = f.id "
                            "WHERE f.ts > ? ORDER BY f.ts DESC", (time.time() - days * 86400,))
    marks = db._acct_select("SELECT * FROM ev_line_marks WHERE fill_id IN (SELECT id FROM ev_fills WHERE ts > ?)",
                            (time.time() - days * 86400,))
    by = {}
    for m in marks:
        by.setdefault(m["fill_id"], []).append(m)
    return [(f, moves(f, by.get(f["id"], [])), f.get("start_ts")) for f in fills]


def _p(x, d=1):
    return "   —  " if x is None else f"{x * 100:+.{d}f}"


def print_report(days: float = 14) -> None:
    rows = report_rows(days)
    print(f"+EV line movement after each bet - last {days:g} days, {len(rows)} bets")
    print("All numbers in chance points, + = moved our way. venue = the exchange's mid vs what we paid;")
    print("sharp = sharp fair now vs when we bet; CLV = sharp fair now vs what we paid.\n")
    s = summary(rows)
    print(f"{'when':6} {'n':>4} {'venue':>7} {'our way':>8} {'sharp':>7} {'our way':>8} {'CLV':>7} {'beat':>6}")
    for label, v in s.items():
        vm, sm, c = v["venue_move"], v["sharp_move"], v["clv"]
        ow = lambda a: "   — " if a["our_way"] is None else f"{a['our_way'] * 100:5.0f}%"
        print(f"{label:6} {max(vm['n'], sm['n'], c['n']):>4} {_p(vm['mean']):>7} {ow(vm):>8} {_p(sm['mean']):>7} {ow(sm):>8} {_p(c['mean']):>7} {ow(c):>6}")
    print("\nEach bet:  paid -> venue mid / sharp fair at 1m, 5m, 15m, 1h, close")
    for f, mv, start in rows[:40]:
        cells = []
        for sec, label in CHECKPOINTS[:4]:
            m = at(mv, sec)
            cells.append(f"{label}:{_p(m['venue_move']) if m else '   —  '}/{_p(m['sharp_move']) if m else '   —  '}")
        c = close_of(mv, start)
        cells.append(f"close:{_p(c['venue_move']) if c else '   —  '}/{_p(c['clv']) if c else '   —  '}")
        print(f"#{f['id']:<4} {f['venue'][:5]:5} {f['match_key'][:34]:34} {f['outcome'][:10]:10} paid {f['fill_price']:.3f} fair {f['fair_prob']:.3f}  "
              + "  ".join(cells) + f"  ({len(mv)} marks)")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="+EV line movement after each bet")
    ap.add_argument("--days", type=float, default=14)
    ap.add_argument("--tick", action="store_true", help="take whatever marks are due once, then report")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.tick:
        print("marks taken:", tick())
    print_report(args.days)


def api_data(days: float = 14, limit: int = 100) -> dict:
    """Everything the +EV tab's line-movement section shows."""
    rows = report_rows(days)
    bets = []
    for f, mv, start in rows[:limit]:
        c = close_of(mv, start)
        bets.append({
            "id": f["id"], "ts": f["ts"], "venue": f["venue"], "sport": f["sport"], "family": f["family"],
            "match_key": f["match_key"], "outcome": f["outcome"], "team": f.get("team"), "line": f.get("line"),
            "away": f["away"], "home": f["home"], "source": f.get("source"), "dry_run": f["dry_run"],
            "paid": f["fill_price"], "fair_at_bet": f["fair_prob"], "size": f["size_dollars"],
            "status": f["status"], "result": f.get("result"), "pnl": f.get("realized_pnl"), "start_ts": start,
            "marks": mv, "close": c, "close_final": bool(start and start <= time.time()),
            "spread_at_bet": None if not mv or mv[0]["venue_ask"] is None or mv[0]["venue_mid"] is None
            else mv[0]["venue_ask"] - mv[0]["venue_mid"],
            "at": {label: at(mv, sec) for sec, label in CHECKPOINTS},
        })
    return {"days": days, "summary": summary(rows), "bets": bets, "tracked": len(rows),
            "checkpoints": [label for _s, label in CHECKPOINTS] + ["latest", "close"]}
