"""
Maker mode (2026-10-11, Michael: "build it but dont completely replace the
current. just build one on top so if doesnt work just go back to the
current one").

WHY: every real fill-or-cancel (IOC) order the fast path sent during live
games missed (10/10), while an identical IOC on a quiet market filled
instantly. A side-by-side 10-minute measurement on 10 live tennis matches
showed Kalshi's best ask FLICKERS - leaves a price and returns within 2s -
~7.9x per side per minute (55% of all its price moves), vs ~2.7x on
Polymarket US. An IOC that takes ~300ms to land regularly arrives in a gap.

WHAT: instead of chasing the flickering Kalshi ask, REST a Kalshi limit bid
at the highest price that still locks >= MIN_ARB_EDGE against Polymarket's
current (steadier) ask - placed only when that bid sits just below Kalshi's
current ask (<= MAKER_MAX_GAP_CENTS), where the flicker plausibly fills it.
When it fills (pushed instantly by bot/kalshi_fills.py), hedge exactly that
many contracts on Polymarket with an IOC; if Polymarket has moved too far,
or fills short, sell the unhedged Kalshi contracts back.

SAFETY:
  - Off switch: config.MAKER_MODE. Off = the fast path behaves exactly as
    before this module existed. The IOC path keeps running alongside; a
    game with a resting maker order is skipped by it (no double-trading).
  - Every resting order auto-expires ON KALSHI (expiration_time, verified
    live) MAKER_ORDER_TTL_S after placement, and is canceled + re-quoted
    whenever the desired price changes - an order can't outlive a crash.
    Leftover "mk-" orders are canceled at startup.
  - Small: MAKER_CONTRACTS per order, MAKER_MAX_ACTIVE resting orders, and
    resting orders count toward MAX_CONCURRENT_POSITIONS. $10/trade and
    the $30/day kill switch still apply (a kill-switch trip in the worker
    thread is re-raised on the event loop on the next tick).
  - One game, one fill: after any fill on a game, it is never quoted again
    this run.
  - Hedge price is bounded: never pay more on Polymarket than a loss of
    MAKER_MAX_HEDGE_LOSS_CENTS per contract pair; beyond that, sell Kalshi
    back instead. Unknown Polymarket state -> alert, no sell-back (same rule
    as bot/executor.py).
Every network call runs on a worker thread so the WebSocket event loop is
never blocked; on_tick()/on_fill() only read state and enqueue work.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import config, db, executor

log = logging.getLogger("maker")

CLIENT_PREFIX = "mk-"


@dataclass
class Quote:
    game_key: str
    kalshi_name: str
    kalshi_ref: str
    kalshi_side: str        # "yes" | "no"
    poly_name: str
    poly_ref: str
    poly_side: str          # "long" | "short"
    price: float            # Kalshi bid, dollars, 1c ticks
    count: int
    poly_ask: float         # Polymarket ask the quote was built against


@dataclass
class MakerOrder:
    quote: Quote
    order_id: str | None
    placed_at: float
    filled_resp: float = 0.0     # cumulative fill reported by the create response
    filled_ws: float = 0.0       # sum of fill-feed messages for this order
    hedged: float = 0.0          # contracts already handled (hedged or sold back)
    closing: bool = False        # cancel requested
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def filled(self) -> float:
        return max(self.filled_resp, self.filled_ws)


def _blocking_flags(flags) -> list:
    """Flags that block MAKER quoting. Kalshi-side staleness/thin-book and
    DISAGREEMENT do NOT block: those exist to stop us HITTING a stale
    Kalshi quote, and a maker POSTS a price instead. Anything about the
    Polymarket leg (the hedge we must take immediately) or the rules does."""
    out = []
    for f in flags:
        if f.startswith("DISAGREEMENT"):
            continue
        if f.startswith(("STALE QUOTE", "STALE PRICE", "THIN BOOK")) and "kalshi:" in f:
            continue
        if f.startswith("kalshi:"):      # Kalshi ingest notes (e.g. no ask quoted)
            continue
        out.append(f)
    return out


class MoveTracker:
    """Short per-side ask history for every allow-listed live object
    (2026-10-11 fix). The first live day showed every maker fill was ADVERSE:
    Kalshi's ask dropped onto the resting bid and Polymarket followed a
    moment later, so the hedge was already gone. The guard therefore only
    quotes while the book is NOT moving against the bid: Kalshi's ask on the
    side we bid hasn't dropped, and (level "both_quiet") Polymarket's ask on
    the hedge side hasn't risen, for config.MAKER_QUIET_S."""

    def __init__(self, keep_s: float = 60.0, game_state=None):
        self.keep_s = keep_s
        self.hist: dict[tuple, list] = {}          # (game, venue, side) -> [(t, ask)]
        self.first_seen: dict[str, float] = {}
        self.group_jump: dict[str, float] = {}     # real game -> last >= 2c move, any market
        self.game_state = game_state               # bot.game_state.GameStatePoller or None

    @staticmethod
    def group_of(game_key: str) -> str:
        """The REAL game a market belongs to: 'nfltotal|2026-10-11|a@b|44.5'
        and 'nflspread|2026-10-11|a@b|b+3.5' -> '2026-10-11|a@b'."""
        parts = game_key.split("|")
        return "|".join(parts[1:3]) if len(parts) >= 3 else game_key

    def observe(self, live, now: float) -> None:
        gk = live.matched.game_key
        grp = self.group_of(gk)
        self.first_seen.setdefault(gk, now)
        for venue, rec in (("k", live.matched.kalshi), ("p", live.matched.polymarket)):
            for name, side in rec.sides.items():
                h = self.hist.setdefault((gk, venue, name), [])
                if not h or h[-1][1] != side.ask:
                    prev = h[-1][1] if h else None
                    if (prev is not None and side.ask is not None
                            and abs(side.ask - prev) >= config.MAKER_GAME_JUMP_CENTS / 100.0 - 1e-9):
                        self.group_jump[grp] = now
                    h.append((now, side.ask))
                while len(h) > 1 and h[1][0] < now - self.keep_s:
                    h.pop(0)

    def _window(self, key, now, secs):
        h = self.hist.get(key) or []
        start = None
        for t, a in h:              # price in force at (now - secs), then every change since
            if t <= now - secs:
                start = a
        vals = [start] if start is not None else []
        vals += [a for t, a in h if t > now - secs]
        return vals

    def moved(self, gk, venue, name, now, secs, direction) -> bool:
        """True if that ask went `direction` ('down'|'up') within `secs`, or
        if the history can't tell (missing prices) - fail closed."""
        vals = self._window((gk, venue, name), now, secs)
        if not vals or any(v is None for v in vals):
            return True
        cur = vals[-1]
        if direction == "down":
            return max(vals) > cur + 1e-9
        return min(vals) < cur - 1e-9

    def guard(self, level, live, now: float, secs: float):
        """A (k_name, p_name) -> allowed predicate for best_quote, or None.
        Levels, each including the ones before it:
          kalshi_quiet - Kalshi ask on our side hasn't dropped for `secs`
          both_quiet   - + Polymarket hedge ask hasn't risen for `secs`
          game_calm    - + no market of the same REAL game moved >=
                         MAKER_GAME_JUMP_CENTS for MAKER_GAME_CALM_S
          break_only   - both_quiet + the game is in a break in play
                         (bot.game_state); unknown state = not a break"""
        if level in (None, "", "none"):
            return None
        gk = live.matched.game_key
        grp = self.group_of(gk)
        if level == "break_only":
            gs = self.game_state
            if gs is None or not gs.in_break(getattr(live, "pm_slug", None)):
                return lambda k_name, p_name: False
        if level == "game_calm" and \
                now - self.group_jump.get(grp, -1e18) < config.MAKER_GAME_CALM_S:
            return lambda k_name, p_name: False

        def ok(k_name, p_name):
            if now - self.first_seen.get(gk, now) < secs:
                return False                      # not watched long enough yet
            if self.moved(gk, "k", k_name, now, secs, "down"):
                return False
            if level != "kalshi_quiet" and self.moved(gk, "p", p_name, now, secs, "up"):
                return False
            return True
        return ok


def best_quote(live, fee_fn, *, now: float, guard=None) -> Quote | None:
    """The best resting Kalshi bid for this live object right now, or None.
    Pure - reads the live object's WebSocket-fed sides and exec_map only.
    `guard(k_name, p_name)`, if given, must return True for a side to be
    quoted (see MoveTracker)."""
    exec_map = getattr(live, "exec_map", None)
    if not exec_map or _blocking_flags(live.matched.flags):
        return None
    k_sides, p_sides = live.matched.kalshi.sides, live.matched.polymarket.sides
    if set(exec_map["kalshi"]) != set(exec_map["pm"]) or len(exec_map["pm"]) != 2:
        return None
    slip = max(0, config.ARB_MAX_SLIPPAGE_CENTS) / 100.0
    best = None
    for k_name, (k_ref, k_kind) in exec_map["kalshi"].items():
        p_name = next(n for n in exec_map["pm"] if n != k_name)
        p_ref, p_kind = exec_map["pm"][p_name]
        p_ask, p_size = p_sides[p_name].ask, p_sides[p_name].ask_size
        k_ask = k_sides[k_name].ask
        if p_ask is None or not p_size or k_ask is None:
            continue
        if guard is not None and not guard(k_name, p_name):
            continue
        p_limit = min(0.99, p_ask + slip)
        bid = None
        for cents in range(98, 0, -1):          # highest bid that still locks the edge
            k = cents / 100.0
            if 1.0 - k - p_limit - fee_fn(k, p_limit) > config.MIN_ARB_EDGE:
                bid = k
                break
        if bid is None or bid >= k_ask - 1e-9:   # would cross: the IOC path's job
            continue
        gap = k_ask - bid
        if gap > config.MAKER_MAX_GAP_CENTS / 100.0 + 1e-9:
            continue
        count = min(config.MAKER_CONTRACTS,
                    int(config.MAX_TRADE_SIZE_DOLLARS // (bid + p_limit)),
                    int(p_size))
        if count < 1:
            continue
        q = Quote(live.matched.game_key, k_name, k_ref, k_kind, p_name, p_ref, p_kind,
                  round(bid, 2), count, p_ask)
        if best is None or gap < best[0]:
            best = (gap, q)
    return best[1] if best else None


class MakerManager:
    def __init__(self, risk_manager, *, pool: ThreadPoolExecutor | None = None,
                 clock=time.time):
        # NOTE: self.orders keeps every placed order (needed so late fills
        # and reconcile() still find them); old ones are pruned by
        # prune() once well past their Kalshi-side expiry.
        self.risk_manager = risk_manager
        self.pool = pool or ThreadPoolExecutor(max_workers=2, thread_name_prefix="maker")
        self.clock = clock
        self.lock = threading.Lock()
        self.orders: dict[str, MakerOrder] = {}      # order_id -> order (incl. recently closed)
        self.by_game: dict[str, MakerOrder] = {}     # game_key -> live (or pending) order
        self.done_games: set[str] = set()            # filled once -> never quoted again
        self.last_place: dict[str, float] = {}
        self.pending_fills: dict[str, list] = {}     # fills for not-yet-known order ids
        self.live_by_game: dict[str, object] = {}
        self.fatal: BaseException | None = None
        self.tracker = MoveTracker()

    # ---------- event-loop side (must stay cheap / non-blocking) ----------

    def has_order(self, game_key: str) -> bool:
        with self.lock:
            return game_key in self.by_game or game_key in self.done_games

    def active_count(self) -> int:
        with self.lock:
            return sum(1 for o in self.by_game.values() if not o.closing)

    def on_tick(self, live, fee_fn, now: float) -> None:
        if self.fatal is not None:
            err, self.fatal = self.fatal, None
            raise err                      # kill switch tripped in a worker thread
        gk = live.matched.game_key
        with self.lock:
            if gk in self.done_games:
                return
            self.live_by_game[gk] = live
            existing = self.by_game.get(gk)
        self.tracker.observe(live, now)
        q = best_quote(live, fee_fn, now=now,
                       guard=self.tracker.guard(config.MAKER_GUARD, live, now, config.MAKER_QUIET_S))
        if existing is not None:
            if (existing.closing and existing.order_id is not None and existing.filled == 0
                    and now - existing.placed_at > config.MAKER_ORDER_TTL_S + 15):
                # a cancel that failed / removed nothing: the order is past its
                # Kalshi-side expiration_time (TTL + 5s) with no fill seen ->
                # it is gone; free the game.
                with self.lock:
                    if self.by_game.get(gk) is existing:
                        del self.by_game[gk]
                return
            if existing.closing or existing.order_id is None:
                return                     # placement/cancel in flight
            stale = (q is None or q.price != existing.quote.price
                     or q.kalshi_ref != existing.quote.kalshi_ref
                     or now - existing.placed_at > config.MAKER_ORDER_TTL_S)
            if stale:
                existing.closing = True
                self.pool.submit(self._cancel, existing)
            return
        if q is None:
            return
        if now - self.last_place.get(gk, 0.0) < config.MAKER_REQUOTE_MIN_S:
            return
        rm = self.risk_manager
        if rm.has_executed(gk):
            return
        if rm.open_position_count + self.active_count() >= rm.max_concurrent_positions:
            return
        if self.active_count() >= config.MAKER_MAX_ACTIVE:
            return
        ok, _ = rm.can_trade(q.count * (q.price + q.poly_ask))
        if not ok:
            return
        order = MakerOrder(quote=q, order_id=None, placed_at=now)
        with self.lock:
            self.by_game[gk] = order
            self.last_place[gk] = now
        self.pool.submit(self._place, order)

    def on_fill(self, msg: dict) -> None:
        # Matched by ORDER ID first: the docs list client_order_id as optional
        # on fill messages, so a maker fill must never be dropped for lacking
        # the "mk-" tag. A fill for an id we don't know yet is parked - it is
        # consumed only if one of OUR placements later returns that id (a
        # fast fill can beat the create() response); otherwise it's someone
        # else's fill (IOC path, manual trades) and is simply never used.
        oid = msg.get("order_id")
        if not oid:
            return
        try:
            count = float(msg.get("count_fp") or 0)
        except (TypeError, ValueError):
            count = 0.0
        with self.lock:
            order = self.orders.get(oid)
            if order is None:
                tag = str(msg.get("client_order_id") or "")
                if tag and not tag.startswith(CLIENT_PREFIX):
                    return                  # tagged, and not ours
                self.pending_fills.setdefault(oid, []).append(count)
                return
            order.filled_ws += count
        self.pool.submit(self._process_fills, order)

    # ---------- worker-thread side ----------

    def _place(self, order: MakerOrder) -> None:
        q = order.quote
        try:
            if db.has_arb_fill_attempt(q.game_key):   # IOC path already traded it
                raise RuntimeError("game already attempted by the IOC path")
            res = executor._place_kalshi_order(
                q.kalshi_ref, q.kalshi_side, q.price, q.count * q.price, count=q.count,
                resting_until=int(self.clock() + config.MAKER_ORDER_TTL_S + 5),
                client_order_id_prefix=CLIENT_PREFIX)
        except Exception as e:  # noqa: BLE001 - nothing rests if placement failed
            log.warning("maker place failed for %s: %s", q.game_key, e)
            with self.lock:
                if self.by_game.get(q.game_key) is order:
                    del self.by_game[q.game_key]
            return
        order.order_id = res.get("order_id")
        try:
            order.filled_resp = float(res.get("fill_count") or 0)
        except (TypeError, ValueError):
            order.filled_resp = 0.0
        with self.lock:
            if order.order_id:
                self.orders[order.order_id] = order
                for c in self.pending_fills.pop(order.order_id, []):
                    order.filled_ws += c
        log.warning("MAKER RESTING %s: buy %s %s x%d @ %.2f on Kalshi (hedge vs "
                    "Polymarket %s %s @ ~%.3f)", q.game_key, q.kalshi_name, q.kalshi_side,
                    q.count, q.price, q.poly_name, q.poly_side, q.poly_ask)
        if order.filled > 0:
            self._process_fills(order)

    def _cancel(self, order: MakerOrder) -> None:
        q = order.quote
        try:
            removed = executor._cancel_kalshi_order(order.order_id, q.kalshi_ref)
        except Exception as e:  # noqa: BLE001 - it still expires on Kalshi's side
            log.warning("maker cancel failed for %s (%s) - keeping the game locked until "
                        "the order's Kalshi-side expiry passes", q.game_key, e)
            return
        # Free the game ONLY when the cancel provably removed the whole order.
        # reduced_by == 0 means it had already filled or expired - a fill
        # notice may still be on its way, so stay locked (on_tick frees it
        # after the expiry window if no fill ever shows up).
        with self.lock:
            if (self.by_game.get(q.game_key) is order and order.filled == 0
                    and removed >= q.count - 1e-9):
                del self.by_game[q.game_key]
        # stays in self.orders so a fill that raced the cancel is still hedged

    def _process_fills(self, order: MakerOrder) -> None:
        with order.lock:
            todo = int(order.filled - order.hedged + 1e-9)
            if todo < 1:
                return
            order.hedged += todo
            q = order.quote
            with self.lock:
                self.done_games.add(q.game_key)
            self.risk_manager.mark_executed(q.game_key)
            if not order.closing and order.order_id:
                order.closing = True       # one fill per game: pull the remainder
                try:
                    executor._cancel_kalshi_order(order.order_id, q.kalshi_ref)
                except Exception as e:  # noqa: BLE001 - expires on Kalshi anyway
                    log.warning("maker post-fill cancel failed for %s: %s", q.game_key, e)
            try:
                self._hedge(q, todo)
            except SystemExit as e:        # kill switch: surface on the event loop
                self.fatal = e
            except Exception:  # noqa: BLE001
                log.exception("MAKER HEDGE CRASHED for %s - CHECK POSITIONS MANUALLY", q.game_key)

    def _hedge(self, q: Quote, count: int) -> None:
        k_price = q.price                 # limit = worst case (a resting buy fills at <= it)
        fee_fn = None
        live = self.live_by_game.get(q.game_key)
        from . import live_detector
        fee_fn = live_detector._EXECUTION_FEE_FN.get(type(live)) if live is not None else None
        fee_fn = fee_fn or (lambda a, b: 0.07 * a * (1 - a) + config.POLYMARKET_FEE_COEF * b * (1 - b))
        p_now = live.matched.polymarket.sides[q.poly_name].ask if live is not None else None
        max_loss = config.MAKER_MAX_HEDGE_LOSS_CENTS / 100.0
        p_max = None
        for tenths in range(990, 0, -1):  # highest PM price within the allowed loss
            p = tenths / 1000.0
            if 1.0 - k_price - p - fee_fn(k_price, p) >= -max_loss:
                p_max = p
                break
        row = db.record_arb_fill_attempt(q.game_key, "maker", q.kalshi_ref, q.poly_ref,
                                         k_price, p_now, round(count * (k_price + (p_now or 0)), 2))
        if p_now is None or p_max is None or p_now > p_max:
            log.error("MAKER FILL %s x%d but Polymarket %s is at %s (max %.3f) - selling the "
                      "Kalshi side back instead of hedging at a loss.",
                      q.game_key, count, q.poly_name, p_now, p_max or 0)
            self._sell_back(q, count, k_price, row)
            return
        p_limit = round(min(p_max, p_now + config.ARB_MAX_SLIPPAGE_CENTS / 100.0), 4)
        log.warning("MAKER FILL %s: %d %s filled @ <=%.2f on Kalshi - hedging %s %s x%d "
                    "@ <=%.3f on Polymarket", q.game_key, count, q.kalshi_name, k_price,
                    q.poly_name, q.poly_side, count, p_limit)
        try:
            res = executor._place_polymarket_order(q.poly_ref, q.poly_side, p_limit,
                                                   count * p_limit, count=count)
            got = res.get("fill_count")
            got = None if got is None or res.get("status") == "unknown" else int(float(got) + 1e-9)
        except Exception as e:  # noqa: BLE001 - outcome unknown
            log.error("MAKER HEDGE SEND FAILED for %s: %s", q.game_key, e)
            got = None
        if got is None:
            log.error("MAKER HEDGE STATE UNKNOWN for %s - NOT selling Kalshi back. CHECK BOTH "
                      "POSITIONS MANUALLY (`python -m bot.naked_positions`).", q.game_key)
            executor._record_naked_position(
                q.game_key, filled_platform="kalshi", filled_ref=q.kalshi_ref,
                filled_side=q.kalshi_side, filled_price=k_price, size_per_leg=count * k_price,
                other_platform="polymarket_us", other_ref=q.poly_ref, other_side=q.poly_side,
                other_price_attempted=p_limit)
            self.risk_manager.record_fill_result(0.0, position_closed=False)
            executor._resolve_arb_fill(row, "polymarket_unknown")
            return
        got = min(got, count)
        p_fill = res.get("fill_price") or p_limit
        if got == count:
            pnl = count * (1.0 - k_price - p_fill - fee_fn(k_price, p_fill))
            log.warning("MAKER ARB COMPLETE %s: %d pairs, est PnL $%.2f", q.game_key, count, pnl)
            self.risk_manager.record_pnl(pnl)
            executor._resolve_arb_fill(row, "complete", pnl)
            return
        log.error("MAKER HEDGE SHORT %s: Polymarket filled %d of %d - selling %d Kalshi back",
                  q.game_key, got, count, count - got)
        self._sell_back(q, count - got, k_price, row)

    def _sell_back(self, q: Quote, count: int, k_price: float, row) -> None:
        nid = executor._record_naked_position(
            q.game_key, filled_platform="kalshi", filled_ref=q.kalshi_ref,
            filled_side=q.kalshi_side, filled_price=k_price, size_per_leg=count * k_price,
            other_platform="polymarket_us", other_ref=q.poly_ref, other_side=q.poly_side,
            other_price_attempted=None)
        self.risk_manager.record_fill_result(0.0, position_closed=False)
        executor._resolve_arb_fill(row, "naked_kalshi")
        executor._resolve_via_unwind(nid, platform="kalshi", ref=q.kalshi_ref, held_count=count,
                                     entry_price=k_price, risk_manager=self.risk_manager,
                                     pair=q.game_key, held_side=q.kalshi_side)

    # ---------- backstop for a missed fill notification ----------

    def reconcile(self) -> int:
        """Worker-thread backstop (2026-10-11): the fill feed can drop for a
        moment (seen live: a keepalive-ping timeout at startup), and a fill
        during that gap would never be hedged. For every maker order placed
        within the last few minutes that isn't fully handled, read Kalshi's
        own record; any fill beyond what was already handled is hedged now.
        Returns how many orders turned up an unhandled fill."""
        cutoff = self.clock() - (config.MAKER_ORDER_TTL_S + 180)
        with self.lock:
            recent = [o for o in self.orders.values() if o.placed_at >= cutoff]
        found = 0
        for order in recent:
            try:
                rec = executor._get_kalshi_order(order.order_id)
            except Exception as e:  # noqa: BLE001 - try again next round
                log.warning("maker reconcile read failed for %s: %s", order.quote.game_key, e)
                continue
            if not rec:
                continue
            try:
                filled = float(rec.get("fill_count_fp") or 0)
            except (TypeError, ValueError):
                continue
            if filled > order.filled + 1e-9:
                log.error("MAKER RECONCILE %s: Kalshi shows %.0f filled, feed reported %.0f - "
                          "hedging the difference now", order.quote.game_key, filled, order.filled)
                order.filled_resp = filled
                found += 1
            if order.filled > order.hedged + 1e-9:
                self._process_fills(order)
        return found

    # ---------- startup ----------

    def prune(self) -> None:
        """Drop fully-handled orders long past their Kalshi expiry."""
        cutoff = self.clock() - (config.MAKER_ORDER_TTL_S + 600)
        with self.lock:
            for oid in [k for k, o in self.orders.items()
                        if o.placed_at < cutoff and o.hedged >= o.filled - 1e-9]:
                del self.orders[oid]

    def cancel_leftovers(self) -> int:
        """Cancel any resting "mk-" orders left by a previous run."""
        n = 0
        try:
            for o in executor._list_resting_kalshi_orders():
                if str(o.get("client_order_id") or "").startswith(CLIENT_PREFIX):
                    executor._cancel_kalshi_order(o["order_id"], o["ticker"])
                    n += 1
        except Exception as e:  # noqa: BLE001 - they expire on Kalshi anyway
            log.warning("maker leftover cleanup failed: %s", e)
        if n:
            log.warning("canceled %d leftover maker order(s) from a previous run", n)
        return n


def _p_max(bid: float, fee_fn) -> float | None:
    """Highest Polymarket hedge price whose locked result is no worse than
    -MAKER_MAX_HEDGE_LOSS_CENTS per pair (same bound as the real hedge)."""
    for c in range(99, 0, -1):
        pp = c / 100.0
        if 1.0 - bid - pp - fee_fn(bid, pp) >= -config.MAKER_MAX_HEDGE_LOSS_CENTS / 100.0 - 1e-9:
            return pp
    return None


class PaperMaker:
    """Maker mode with NO real orders (2026-10-11): runs several guard
    variants side by side on the live feed and records what WOULD have
    happened, so a guard can be judged on live games before risking money.

    Fill model, per variant per game: a virtual bid becomes live
    MAKER_PAPER_LATENCY_S after it is "placed" (an order takes ~300ms to
    land), and stays fillable for the same latency after a cancel. It fills
    on the first tick where Kalshi's ask on that side is at or below the
    bid (with a real resting bid there, the ask could not go lower without
    hitting it). Queue position is ignored, so fills are OPTIMISTIC in
    number - the point is the adverse rate. MAKER_PAPER_LATENCY_S after a
    fill, the hedge is checked against Polymarket's ask then: within
    MAKER_MAX_HEDGE_LOSS_CENTS -> "hedged" (pnl = locked edge), else
    "adverse" with a mark-to-market estimate: (1 - Polymarket hedge ask)
    is Polymarket's price for the side we hold, minus 2c to get out.
    """

    VARIANTS = ("none", "kalshi_quiet", "both_quiet", "game_calm", "break_only")

    def __init__(self, out_path: str | None, *, variants=VARIANTS, game_state=None):
        self.out = open(out_path, "a", buffering=1) if out_path else None
        self.variants = variants
        self.tracker = MoveTracker(game_state=game_state)
        self.state: dict[tuple, dict] = {}       # (variant, game) -> state
        self.stats = {v: {"quotes": 0, "fills": 0, "hedged": 0, "adverse": 0, "pnl": 0.0}
                      for v in variants}
        self.records: list[dict] = []

    def _write(self, rec: dict) -> None:
        import json
        self.records.append(rec)
        if self.out is not None:
            self.out.write(json.dumps(rec) + "\n")

    def _settle(self, v, st, live, fee_fn, now):
        f = st["fill"]
        q = f["q"]
        p_now = live.matched.polymarket.sides[q.poly_name].ask
        p_max = _p_max(q.price, fee_fn)
        rec = {"t": now, "variant": v, "game_key": live.matched.game_key,
               "kalshi_side": q.kalshi_name, "bid": q.price, "count": q.count,
               "poly_ask_at_quote": q.poly_ask, "poly_ask_at_hedge": p_now, "p_max": p_max,
               "fill_after_place_s": round(f["at"] - f["placed_at"], 3)}
        if p_now is not None and p_max is not None and p_now <= p_max + 1e-9:
            pnl = q.count * (1.0 - q.price - p_now - fee_fn(q.price, p_now))
            rec.update(outcome="hedged", pnl=round(pnl, 4))
            self.stats[v]["hedged"] += 1
        else:
            held = (1.0 - p_now) if p_now is not None else q.price
            pnl = q.count * (held - 0.02 - q.price)
            rec.update(outcome="adverse", pnl=round(pnl, 4))
            self.stats[v]["adverse"] += 1
        self.stats[v]["pnl"] += pnl
        self._write(rec)
        st["fill"] = None
        st["cool"] = now + 30.0

    def on_tick(self, live, fee_fn, now: float) -> None:
        self.tracker.observe(live, now)
        lat = config.MAKER_PAPER_LATENCY_S
        gk = live.matched.game_key
        k_sides = live.matched.kalshi.sides
        for v in self.variants:
            st = self.state.setdefault((v, gk), {"order": None, "fill": None,
                                                 "cool": 0.0, "last": -1e18})
            if st["fill"] is not None:
                if now >= st["fill"]["at"] + lat:
                    self._settle(v, st, live, fee_fn, now)
                continue
            guard = self.tracker.guard(v, live, now, config.MAKER_QUIET_S)
            o = st["order"]
            if o is not None:
                q = o["q"]
                k_ask = k_sides[q.kalshi_name].ask
                # The ask seen at the previous tick was in force until now:
                # if that span overlaps the order's live window and that ask
                # was at/below the bid, it filled when it landed (or at the
                # previous tick) - not only at tick instants.
                prev_t, prev_ask = o["seen"]
                fill_at = None
                if (prev_ask is not None and prev_ask <= q.price + 1e-9
                        and max(prev_t, o["live_from"]) <= min(now, o["dead_after"])):
                    fill_at = max(prev_t, o["live_from"])
                elif (o["live_from"] <= now <= o["dead_after"] and k_ask is not None
                        and k_ask <= q.price + 1e-9):
                    fill_at = now
                o["seen"] = (now, k_ask)
                if fill_at is not None:
                    st["fill"] = {"at": fill_at, "q": q, "placed_at": o["placed_at"]}
                    st["order"] = None
                    self.stats[v]["fills"] += 1
                    if now >= fill_at + lat:
                        self._settle(v, st, live, fee_fn, now)
                    continue
                if now > o["dead_after"]:
                    st["order"] = None
                elif o["dead_after"] == float("inf"):
                    want = best_quote(live, fee_fn, now=now, guard=guard)
                    if (want is None or want.price != q.price or want.kalshi_name != q.kalshi_name
                            or now - o["placed_at"] > config.MAKER_ORDER_TTL_S):
                        o["dead_after"] = now + lat          # cancel in flight
                continue
            if now < st["cool"] or now - st["last"] < config.MAKER_REQUOTE_MIN_S:
                continue
            q = best_quote(live, fee_fn, now=now, guard=guard)
            if q is None:
                continue
            st["order"] = {"q": q, "placed_at": now, "live_from": now + lat,
                           "dead_after": float("inf"),
                           "seen": (now, k_sides[q.kalshi_name].ask)}
            st["last"] = now
            self.stats[v]["quotes"] += 1

    def summary(self) -> str:
        return " | ".join(
            f"{v}: quotes {s['quotes']} fills {s['fills']} hedged {s['hedged']} "
            f"adverse {s['adverse']} pnl ${s['pnl']:+.2f}" for v, s in self.stats.items())
