"""
All-Kalshi two-leg trades (2026-10-18, Michael: "allow" all-Kalshi real
orders). bot/kalshi_internal.py finds a pair of Kalshi contracts that pays at
least $1 whatever happens:

  * ladder:   YES "over a" + NO "over b", a < b, one "greater than" ladder
              (one game's total, or one team's spread / team total)
  * ML+spread: YES "<team> wins" + NO "<team> wins by more than L"

and this module trades it for real - 1 contract per leg, both legs sent at
once as immediate-or-cancel orders at the asks just re-read from Kalshi.

  * both filled  -> the pair is locked; nothing more to do (it settles itself).
                    No profit is booked toward the daily-loss limit until then.
  * one filled   -> that contract is sold back with the existing sell-back
                    ladder (executor._resolve_via_unwind); the small loss is
                    booked against KALSHI_COMBO_MAX_DAILY_LOSS_DOLLARS.
  * neither      -> nothing happened, nothing spent.
  * unknown      -> (timeout / server error on a send) alert row in
                    naked_positions, counted as open, no further orders.

Guards: config.KALSHI_COMBO_LIVE must be on and config.DRY_RUN off; the pair
must still clear KALSHI_COMBO_MIN_EDGE at FRESH asks with >= 1 contract
showing on each; markets the account already holds are skipped (an unwind is
reduce-only and Kalshi nets one position per market, so it could otherwise
sell someone else's contract); per-pair cooldown and per-game daily cap; its
own RiskManager (daily loss persisted to disk, concurrent-position cap).
Every attempt is logged to data/kalshi_combo_attempts_<date>.jsonl.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import config, executor, kalshi_auth, kalshi_client
from .risk_manager import RiskManager

log = logging.getLogger("arb_bot.kalshi_combo")


def fee(coef: float, p: float) -> float:
    return coef * p * (1 - p)


def pair_edge(pa: float, pb: float, coef: float) -> float:
    """Profit per pair if both legs fill at these prices: $1 - cost - fees."""
    return 1 - pa - pb - fee(coef, pa) - fee(coef, pb)


def game_of(ticker: str) -> str:
    """The real game a ticker belongs to: 'KXNCAAFGAME-26OCT17NDBYU-ND' ->
    '26OCT17NDBYU'. Used for the per-game daily attempt cap."""
    parts = ticker.split("-")
    return parts[1] if len(parts) > 1 else ticker


def _side_ask(m: dict, side: str):
    return m.get("yes_ask") if side == "yes" else m.get("no_ask")


def _side_size(m: dict, side: str) -> float:
    """Contracts showing at that side's ask. The NO ask is fed by YES bids."""
    raw = m.get("raw") or {}
    key = "yes_ask_size_fp" if side == "yes" else "yes_bid_size_fp"
    try:
        return float(raw.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


class KalshiComboTrader:
    def __init__(self, risk_manager: RiskManager | None = None, *,
                 get_market=None, place_order=None, held_tickers=None, now=None,
                 book_ask=None):
        self.rm = risk_manager or RiskManager(
            max_trade_size_dollars=config.KALSHI_COMBO_MAX_PAIR_DOLLARS,
            max_daily_loss_dollars=config.KALSHI_COMBO_MAX_DAILY_LOSS_DOLLARS,
            max_concurrent_positions=config.KALSHI_COMBO_MAX_OPEN,
            state_path=config.KALSHI_COMBO_RISK_STATE_PATH)
        self._get_market = get_market or kalshi_client.get_market
        self._place = place_order or executor._place_kalshi_order
        self._held_fn = held_tickers or _held_kalshi_tickers
        self._now = now or time.time
        self._book_fn = book_ask
        self._held: set = set()
        self._held_at = 0.0
        self._last_try: dict = {}            # (a, b) -> time
        self._game_tries: dict = {}          # (day, game) -> count
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- guards
    def _refresh_held(self) -> None:
        if self._now() - self._held_at < config.KALSHI_COMBO_HELD_REFRESH_S:
            return
        try:
            self._held = set(self._held_fn())
            self._held_at = self._now()
        except Exception as e:  # noqa: BLE001 - keep the last known set
            log.warning("could not refresh Kalshi holdings (%s) - keeping the last set",
                        type(e).__name__)
            if not self._held_at:
                raise

    def _skip_reason(self, a: str, b: str) -> str | None:
        if not config.KALSHI_COMBO_LIVE:
            return "KALSHI_COMBO_LIVE is off"
        if config.DRY_RUN:
            return "DRY_RUN is on"
        if a == b:
            return "same ticker on both legs"
        now = self._now()
        if now - self._last_try.get((a, b), 0) < config.KALSHI_COMBO_COOLDOWN_S:
            return "cooldown"
        key = (time.strftime("%Y%m%d", time.gmtime(now)), game_of(a))
        if self._game_tries.get(key, 0) >= config.KALSHI_COMBO_MAX_TRIES_PER_GAME:
            return "per-game daily attempt cap"
        try:
            self._refresh_held()
        except Exception:  # noqa: BLE001
            return "Kalshi holdings unknown"
        if a in self._held or b in self._held:
            return "account already holds one of these markets"
        return None

    # ----------------------------------------------------------------- trade
    def try_pair(self, kind: str, a: str, a_side: str, b: str, b_side: str,
                 coef: float) -> dict | None:
        """Re-read both markets, and if the pair still pays, trade 1 + 1.
        Returns the attempt record, or None when it was skipped."""
        with self._lock:
            return self._try_pair(kind, a, a_side.lower(), b, b_side.lower(), coef)

    def _try_pair(self, kind, a, a_side, b, b_side, coef):
        reason = self._skip_reason(a, b)
        if reason:
            if reason not in ("cooldown", "KALSHI_COMBO_LIVE is off", "DRY_RUN is on"):
                log.info("combo %s / %s skipped: %s", a, b, reason)
            return None
        try:
            ma, mb = self._get_market(a), self._get_market(b)
        except Exception as e:  # noqa: BLE001
            log.warning("combo %s / %s: fresh quote failed (%s)", a, b, e)
            return None
        pa, pb = _side_ask(ma, a_side), _side_ask(mb, b_side)
        sa, sb = _side_size(ma, a_side), _side_size(mb, b_side)
        why = None
        if pa is None or pb is None or not (0 < pa < 1 and 0 < pb < 1):
            why = "no ask on recheck"
        elif ma.get("status") not in (None, "active", "open") or mb.get("status") not in (None, "active", "open"):
            why = f"market not open ({ma.get('status')}/{mb.get('status')})"
        else:
            edge = pair_edge(pa, pb, coef)
            if edge < config.KALSHI_COMBO_MIN_EDGE:
                why = f"edge {edge:+.4f} at fresh asks"
            elif sa < 1 or sb < 1:
                why = f"size {sa:.0f}/{sb:.0f} at fresh asks"
        if why:
            # 2026-10-18: three qualifying scans were dropped here silently;
            # logged so "scan saw it / recheck didn't" can be measured.
            # The order book is Kalshi's most direct price source; read AFTER the
            # decision (no delay to any trade) to tell whether the scan's bulk
            # list or the single-market read was the stale one.
            ba, bb = self._book_ask(a, a_side), self._book_ask(b, b_side)
            log.info("combo %s / %s passed on: %s (fresh %s / %s, book %s / %s)",
                     a, b, why, pa, pb, ba, bb)
            _log_attempt({"kind": kind, "a": a, "a_side": a_side, "a_px": pa, "a_size": sa,
                          "b": b, "b_side": b_side, "b_px": pb, "b_size": sb,
                          "a_book": ba, "b_book": bb, "outcome": "passed_on", "reason": why})
            return None
        ok, why = self.rm.can_trade(pa + pb)
        if not ok:
            log.info("combo %s / %s refused: %s", a, b, why)
            return None

        now = self._now()
        self._last_try[(a, b)] = now
        gkey = (time.strftime("%Y%m%d", time.gmtime(now)), game_of(a))
        self._game_tries[gkey] = self._game_tries.get(gkey, 0) + 1
        log.warning("ALL-KALSHI TRADE %s: %s %s @%.2f + %s %s @%.2f, edge %+.4f (sizes %.0f/%.0f)",
                    kind, a, a_side.upper(), pa, b, b_side.upper(), pb, edge, sa, sb)

        t0 = time.time()
        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(self._send, a, a_side, pa)
            fb = pool.submit(self._send, b, b_side, pb)
            ra, rb = fa.result(), fb.result()
        rec = {"kind": kind, "a": a, "a_side": a_side, "a_px": pa, "a_size": sa,
               "b": b, "b_side": b_side, "b_px": pb, "b_size": sb, "edge": round(edge, 4),
               "a_result": ra["state"], "b_result": rb["state"],
               "a_fill_px": ra.get("fill_price"), "b_fill_px": rb.get("fill_price"),
               "seconds": round(time.time() - t0, 3)}
        rec["outcome"] = self._settle(kind, rec, ra, rb, coef)
        _log_attempt(rec)
        return rec

    def _book_ask(self, ticker: str, side: str):
        try:
            return (self._book_fn or _orderbook_ask)(ticker, side)
        except Exception:  # noqa: BLE001 - diagnostics only
            return None

    def _send(self, ticker: str, side: str, price: float) -> dict:
        """One 1-contract IOC buy. state: filled / unfilled / unknown."""
        try:
            r = self._place(ticker, side, price, price, count=1)
        except executor.OrderRejected as e:
            log.warning("combo leg %s %s rejected: %s", ticker, side, e)
            return {"state": "unfilled"}
        except Exception as e:  # noqa: BLE001 - timeout / 5xx: we don't know
            log.error("combo leg %s %s state UNKNOWN: %s", ticker, side, e)
            return {"state": "unknown"}
        got = float(r.get("fill_count") or 0)
        return {"state": "filled" if got >= 1 - 1e-9 else "unfilled",
                "fill_price": r.get("fill_price")}

    def _settle(self, kind, rec, ra, rb, coef) -> str:
        sa, sb = ra["state"], rb["state"]
        legs = ((rec["a"], rec["a_side"], rec["a_px"], sa), (rec["b"], rec["b_side"], rec["b_px"], sb))
        if sa == "filled" and sb == "filled":
            # Locked: pays >= $1 at settlement. Nothing booked until then.
            log.warning("ALL-KALSHI LOCKED %s / %s: edge %+.4f per pair", rec["a"], rec["b"], rec["edge"])
            return "locked"
        if sa == "unfilled" and sb == "unfilled":
            return "neither"
        pair = f"kalshi-combo {rec['a']} + {rec['b']}"
        if "unknown" in (sa, sb):
            for (t, s, p, st), (ot, os_, op, ost) in ((legs[0], legs[1]), (legs[1], legs[0])):
                if st in ("unknown", "filled"):
                    executor._record_naked_position(
                        pair, filled_platform="kalshi", filled_ref=t, filled_side=s,
                        filled_price=p, size_per_leg=p, other_platform="kalshi",
                        other_ref=ot, other_side=os_, other_price_attempted=op)
                    self.rm.record_fill_result(0.0, position_closed=False)
            log.error("ALL-KALSHI %s: a leg's state is UNKNOWN (%s/%s) - recorded in "
                      "naked_positions, no further orders. Check Kalshi.", pair, sa, sb)
            return "unknown"
        (t, s, p, _), (ot, os_, op, _) = legs if sa == "filled" else (legs[1], legs[0])
        row = executor._record_naked_position(
            pair, filled_platform="kalshi", filled_ref=t, filled_side=s, filled_price=p,
            size_per_leg=p, other_platform="kalshi", other_ref=ot, other_side=os_,
            other_price_attempted=op)
        self.rm.record_fill_result(0.0, position_closed=False)
        log.error("ALL-KALSHI one leg only (%s %s) - selling it back", t, s)
        executor._resolve_via_unwind(row, platform="kalshi", ref=t, held_count=1,
                                     entry_price=p, risk_manager=self.rm, pair=pair,
                                     held_side=s)
        return "one_leg_sold_back"


def _orderbook_ask(ticker: str, side: str):
    """Best ask for `side` from GET /markets/{t}/orderbook (bids only, both
    sides): the YES ask is 1 - best NO bid, the NO ask is 1 - best YES bid.
    Levels with < config.MIN_QUOTE_QTY contracts are ignored."""
    path = f"/trade-api/v2/markets/{ticker}/orderbook"
    r = executor._http().get(f"{config.KALSHI_API_BASE}/markets/{ticker}/orderbook",
                             headers=kalshi_auth.auth_headers("GET", path), timeout=5)
    r.raise_for_status()
    book = r.json().get("orderbook_fp") or {}
    levels = book.get("no_dollars" if side == "yes" else "yes_dollars") or []
    best = max((float(p) for p, q in levels if float(q) >= config.MIN_QUOTE_QTY), default=None)
    return round(1 - best, 4) if best is not None else None


def _held_kalshi_tickers() -> list[str]:
    """Every Kalshi market the account holds a position in right now."""
    out, cursor = [], None
    path = "/trade-api/v2/portfolio/positions"
    for _ in range(20):
        params = {"limit": 1000, "count_filter": "position"}
        if cursor:
            params["cursor"] = cursor
        r = executor._http().get(f"{config.KALSHI_API_BASE}/portfolio/positions",
                                 headers=kalshi_auth.auth_headers("GET", path),
                                 params=params, timeout=10)
        r.raise_for_status()
        data = r.json()
        for p in data.get("market_positions") or []:
            try:
                if abs(float(p.get("position_fp") or 0)) > 1e-9:
                    out.append(p.get("ticker"))
            except (TypeError, ValueError):
                out.append(p.get("ticker"))
        cursor = data.get("cursor")
        if not cursor:
            break
    return out


def _log_attempt(rec: dict) -> None:
    try:
        folder = os.path.dirname(os.path.abspath(config.DB_PATH))
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, time.strftime("kalshi_combo_attempts_%Y%m%d.jsonl")), "a") as f:
            f.write(json.dumps({"t": round(time.time(), 3), **rec}) + "\n")
    except Exception as e:  # noqa: BLE001
        log.debug("could not log combo attempt: %s", e)
