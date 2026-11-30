"""Liquidity for the exchange bets on the +EV board (Kalshi, Polymarket).

Added 2026-11-28 (Michael: "for the ev bet screen. display the liquidity for
exchange market too").

SportsGameOdds gives each exchange's PRICE only - no size (checked live
2026-11-28: its kalshi/polymarket entries carry odds/available/lastUpdatedAt
and nothing else). So the order book is read directly, for the market the +EV
bot already matched to that same bet (bot/ev_bridge.py stores the ticker /
slug and which side):

  Kalshi      public GET /markets/{ticker}/orderbook (no login; bids on both
              sides, so the YES ask ladder = 1 - each NO bid, and vice versa).
  Polymarket  one short WebSocket read of every slug at once. Its REST API is
              shared with the +EV bot's own price reads and gets rate-limited
              from this machine; the WebSocket has its own allowance.

For each bet: the best ask and its size, and how many contracts / dollars you
can buy, walking up the book, while every contract is still +EV after the
exchange's fee against the sharp fair chance. A row whose book price is far
from the board's price (likely a stale board price or a side mix-up) is
marked "moved" instead of showing sizes as if they belonged to that price.

A feed price (book "kalshi"/"polymarket") gets the same depth when the bot
has the same bet (same event, oddID, line); otherwise there is no market ID to
look up and the row says so. Read-only: never places anything.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from . import config

log = logging.getLogger("arb_bot.exchange_depth")

CACHE_S = 30.0
MAX_KALSHI = 80
MAX_POLY = 120
PM_WAIT_S = 6.0
MOVED_CENTS = 0.03              # book best ask this far from the board price -> "moved"
VENUE_OF = {"kalshi": "kalshi_bot", "kalshi_bot": "kalshi_bot",
            "polymarket": "polymarket_bot", "polymarket_bot": "polymarket_bot",
            "cdna": "cdna"}        # Crypto.com (bot/cdna_map.py; books already in memory)
_cache: dict = {}               # (venue, ref) -> (ts, payload)
_lock = threading.Lock()
_pm_backoff_until = 0.0


def line_key(line) -> str:
    if line is None or line == "":
        return ""
    try:
        return f"{float(line):g}"
    except (TypeError, ValueError):
        return str(line)


def index_quotes(quotes: list[dict]) -> dict:
    """(venue, event_id, odd_id, line_key) -> quote, from ev_bridge.load()."""
    return {(q["venue"], str(q["event_id"]), q["odd_id"], line_key(q["line"])): q
            for q in quotes if q.get("ref") and q.get("side")}


def _min_qty() -> float:
    return float(getattr(config, "MIN_QUOTE_QTY", 0) or 0)


def kalshi_ladders(book: dict) -> dict:
    """{'yes': [(ask, qty), ...], 'no': [...]} cheapest first, from Kalshi's
    `orderbook_fp`. Dust levels (< MIN_QUOTE_QTY) dropped. Pure."""
    m = _min_qty()
    out = {}
    for side, other in (("yes", "no_dollars"), ("no", "yes_dollars")):
        lv = [(round(1 - float(p), 4), float(q)) for p, q in (book.get(other) or []) if float(q) >= m]
        out[side] = sorted(lv)
    return out


def pm_ladders(pm_book) -> dict:
    """{'long': [...], 'short': [...]} cheapest first from a
    polymarket_orderbook.OrderBook. Pure."""
    m = _min_qty()
    return {"long": sorted((p, q) for p, q in pm_book.offers if q >= m),
            "short": sorted((round(1 - p, 4), q) for p, q in pm_book.bids if q >= m)}


def summarize(ladder: list, fair_p: float | None, fee_coef: float, quoted: float | None = None,
              min_ev: float = 0.0) -> dict:
    """Best ask + size, and how much can be bought while each contract still
    has EV > min_ev after the fee. Pure."""
    if not ladder:
        return {"ok": True, "empty": True}
    best, best_q = ladder[0]
    out = {"ok": True, "best": best, "top_qty": best_q, "top_usd": round(best * best_q, 2),
           "ev_qty": 0.0, "ev_usd": 0.0, "ev_worst": None, "levels": [[p, q] for p, q in ladder[:15]],
           "total_qty": sum(q for _, q in ladder)}
    if quoted is not None:          # how much is buyable at the quoted price or better (arbs use this)
        at = [(p, q) for p, q in ladder if p <= quoted + 1e-9]
        out["at_qty"] = sum(q for _, q in at)
        out["at_usd"] = round(sum(p * q for p, q in at), 2)
    if quoted is not None and abs(best - quoted) >= MOVED_CENTS - 1e-9:
        out["moved"] = True
    if fair_p is not None:
        c0 = best + fee_coef * best * (1 - best)
        out["ev_now"] = round(fair_p / c0 - 1, 5) if c0 > 0 else None
        for p, q in ladder:
            cost = p + fee_coef * p * (1 - p)
            if cost <= 0 or fair_p / cost - 1 <= min_ev:
                break
            out["ev_qty"] += q
            out["ev_usd"] += p * q
            out["ev_worst"] = p
        out["ev_usd"] = round(out["ev_usd"], 2)
    return out


def fill(levels: list, usd: float, max_price: float | None = None) -> dict | None:
    """Walk an order book (cheapest first) buying up to `usd` dollars, never
    above `max_price`. {usd, qty, avg} or None when nothing fills. Pure."""
    got_usd = got_qty = 0.0
    for p, q in levels:
        if max_price is not None and p > max_price + 1e-9:
            break
        take = min(q, (usd - got_usd) / p) if p > 0 else 0
        if take <= 0:
            break
        got_usd += take * p
        got_qty += take
        if got_usd >= usd - 1e-9:
            break
    if got_qty <= 0:
        return None
    return {"usd": round(got_usd, 4), "qty": got_qty, "avg": got_usd / got_qty}


def _fresh(key, now, cache_s=None):
    with _lock:
        hit = _cache.get(key)
    return hit[1] if hit and now - hit[0] < (CACHE_S if cache_s is None else cache_s) else None


def _store(key, now, payload):
    with _lock:
        _cache[key] = (now, payload)
        if len(_cache) > 4000:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:1000]:
                _cache.pop(k, None)


def _kalshi_fetch(ticker: str) -> dict | None:
    """Ladders for one Kalshi market: the live streamed book when there is one
    (bot/kalshi_live_books.py), else one REST /orderbook read."""
    try:
        from .kalshi_live_books import LIVE
        lad = LIVE.ladders(ticker)
        if lad is not None:
            return lad
    except Exception:  # noqa: BLE001 - the stream is a bonus; REST still works
        pass
    try:
        r = requests.get(f"{config.KALSHI_API_BASE}/markets/{ticker}/orderbook", timeout=5)
        r.raise_for_status()
        return kalshi_ladders(r.json().get("orderbook_fp") or {})
    except Exception as e:  # noqa: BLE001 - liquidity is best-effort
        log.debug("kalshi orderbook %s failed: %s", ticker, e)
        return None


async def _pm_read(slugs: list[str], wait_s: float) -> dict:
    from .polymarket_orderbook import OrderBook
    from .polymarket_ws import _markets_ws
    books = {s: OrderBook(s) for s in slugs}
    got: set = set()
    done = asyncio.Event()

    def on_msg(m):
        md = (m or {}).get("marketData")
        if not md or md.get("marketSlug") not in books:
            return
        books[md["marketSlug"]].apply(md, ts=time.time())
        got.add(md["marketSlug"])
        if len(got) >= len(books):
            done.set()

    ws = _markets_ws()
    ws.on("message", on_msg)
    try:
        await ws.connect()
        await ws.subscribe_market_data("ev-depth", slugs)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(done.wait(), timeout=wait_s)
    finally:
        with contextlib.suppress(Exception):
            await ws.close()
    return {s: pm_ladders(books[s]) for s in got}


def _pm_fetch(slugs: list[str]) -> dict:
    """Ladders per slug: the live streamed book when there is one (bot/pm_live_books.py),
    else one short WebSocket read for the rest."""
    global _pm_backoff_until
    out = {}
    try:
        from .pm_live_books import LIVE
        for s in slugs:
            lad = LIVE.ladders(s)
            if lad is not None:
                out[s] = lad
    except Exception:  # noqa: BLE001
        pass
    slugs = [s for s in slugs if s not in out]
    if not slugs or time.time() < _pm_backoff_until:
        return out
    try:
        return {**out, **asyncio.run(_pm_read(slugs, PM_WAIT_S))}
    except Exception as e:  # noqa: BLE001
        _pm_backoff_until = time.time() + 120
        log.warning("Polymarket depth read failed (%s) - retry in 2 min", type(e).__name__)
        return out


def attach(bets: list[dict], quotes: list[dict], fee_of, now: float | None = None, cache_s: float | None = None) -> dict:
    """Add `liq` to every Kalshi/Polymarket bet in `bets` (in place).
    `fee_of(book)` -> fee coefficient. Returns counts for the status line."""
    now = time.time() if now is None else now
    idx = index_quotes(quotes)
    want = []                                         # (bet, venue, ref, side, quote)
    for b in bets:
        venue = VENUE_OF.get(b.get("book"))
        if not venue:
            continue
        q = idx.get((venue, str(b.get("event_id")), b.get("odd_id"), line_key(b.get("line"))))
        if not q:
            b["liq"] = {"ok": False, "reason": "no_market_id"}
            continue
        want.append((b, venue, q["ref"], q["side"], q))
    order = sorted(want, key=lambda w: -(w[0].get("ev") or 0))
    k_refs = list(dict.fromkeys(w[2] for w in order if w[1] == "kalshi_bot"))[:MAX_KALSHI]
    p_refs = list(dict.fromkeys(w[2] for w in order if w[1] == "polymarket_bot"))[:MAX_POLY]
    try:                                              # streamed books are always current: skip the cache
        from .kalshi_live_books import LIVE
        for r in k_refs:
            lad = LIVE.ladders(r)
            if lad is not None:
                _store(("kalshi_bot", r), now, lad)
    except Exception:  # noqa: BLE001
        pass
    try:
        from .pm_live_books import LIVE as PM_LIVE
        for r in p_refs:
            lad = PM_LIVE.ladders(r)
            if lad is not None:
                _store(("polymarket_bot", r), now, lad)
    except Exception:  # noqa: BLE001
        pass
    try:
        from .cdna_map import CDNA
        for r in {w[2] for w in order if w[1] == "cdna"}:
            lad = CDNA.ladders(r, now)
            if lad is not None:
                _store(("cdna", r), now, lad)
    except Exception:  # noqa: BLE001
        pass
    k_need = [r for r in k_refs if _fresh(("kalshi_bot", r), now, cache_s) is None]
    p_need = [r for r in p_refs if _fresh(("polymarket_bot", r), now, cache_s) is None]
    if k_need:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for ref, lad in zip(k_need, pool.map(_kalshi_fetch, k_need)):
                if lad is not None:
                    _store(("kalshi_bot", ref), now, lad)
    if p_need:
        for ref, lad in _pm_fetch(p_need).items():
            _store(("polymarket_bot", ref), now, lad)
    n = {"kalshi": 0, "polymarket": 0, "cdna": 0, "missing": 0}
    for b, venue, ref, side, q in want:
        lad = _fresh((venue, ref), now, cache_s)
        if lad is None:
            b["liq"] = {"ok": False, "reason": "not_read"}
            n["missing"] += 1
            continue
        s = summarize(lad.get(side) or [], b.get("fair_p"), fee_of(b.get("book")),
                      quoted=_price(b))
        s.update({"ref": ref, "side": side, "read_ts": now, "venue": venue})
        b["liq"] = s
        n[{"kalshi_bot": "kalshi", "cdna": "cdna"}.get(venue, "polymarket")] += 1
    return n


def attach_arbs(arbs: list[dict], quotes: list[dict], fee_of, now: float | None = None, cache_s: float | None = None) -> dict:
    """Same, for every exchange leg of every arb (leg["liq"]). A leg has no
    fair price, so its depth is what's buyable at the leg's price or better
    (`at_qty` / `at_usd`)."""
    legs = []
    for a in arbs:
        for lg in a.get("legs") or []:
            lg.setdefault("event_id", a.get("event_id"))
            lg.setdefault("ev", a.get("profit", 0))
            legs.append(lg)
    return attach(legs, quotes, fee_of, now, cache_s)


def _price(b: dict) -> float | None:
    """The board's price for this bet as a 0-1 cost (from its decimal odds)."""
    d = b.get("decimal")
    try:
        return round(1 / float(d), 4) if d else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None
