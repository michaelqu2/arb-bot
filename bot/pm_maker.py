"""
Polymarket-side maker - PAPER test (2026-10-12, Michael: "ok yes do that").

WHY: after the Kalshi ghost-level fix, real 1-contract attempts showed the
two venues behave very differently: Kalshi's books are deep (hundreds to
16,000+ contracts at the quote) and its IOC leg filled almost every time,
while Polymarket's cheap quote was gone before our IOC landed (1 fill in
15+ tries). So chasing Polymarket loses the race. The inverse of the first
maker attempt (which rested on Kalshi, the side that moved first, and got
picked off): REST a small bid on POLYMARKET at a price that locks
MIN_ARB_EDGE against Kalshi's current ask, and when it fills, take the
other side on Kalshi, where the liquidity is deep and steady.

This module only SIMULATES it on the live feed (no orders):
  - quote: for each Polymarket side, the highest bid b with
    1 - b - k_lim - fee(k_lim, b) > MIN_ARB_EDGE, where k_lim is the other
    Kalshi side's ask + PM_MAKER_KALSHI_SLIPPAGE_CENTS; posted only when it
    sits <= PM_MAKER_MAX_GAP_CENTS below Polymarket's ask (closer quotes
    are the ones that actually get hit) and doesn't cross it.
  - fill: PM_MAKER_LATENCY_S after "placing", the bid is live (and stays
    fillable that long after a cancel); it fills on the first tick where
    Polymarket's ask on that side is at/below the bid. Queue position is
    ignored, so fill COUNTS are optimistic - the point is the outcome.
  - hedge: PM_MAKER_LATENCY_S after the fill, the Kalshi ask on the other
    side is checked: within PM_MAKER_MAX_HEDGE_LOSS_CENTS of break-even ->
    "hedged" (pnl = the locked pair), else "adverse" with a mark-to-market
    estimate (Kalshi's implied price for the side we hold, minus 2c out).
  - variants: "none" (always quote) and "quiet" (only while Polymarket's
    ask on our side hasn't DROPPED and Kalshi's hedge ask hasn't RISEN in
    the last PM_MAKER_QUIET_S - the moves that would hurt this trade).
Outcomes -> data/pm_maker_paper_<date>.jsonl; "PM MAKER PAPER" summary
line every 5 minutes in the live_detector log.
"""

from __future__ import annotations

import json
import logging

from . import config
from .maker import MoveTracker

log = logging.getLogger("pm_maker")

_PASS_PREFIXES = ("DISAGREEMENT", "STALE QUOTE", "STALE PRICE", "THIN BOOK")


def _blocking(flags) -> bool:
    """A maker POSTS a price, so staleness/thin-book/disagreement flags on
    either venue don't block (they exist to stop us HITTING a bad quote).
    Rules drift and missing asks do."""
    return any(not f.startswith(_PASS_PREFIXES) for f in flags)


def best_pm_quote(live, fee_fn):
    """[(pm_side, kalshi_side, bid, k_ask, pm_ask)] for every quotable side."""
    m = live.matched
    em = getattr(live, "exec_map", None)
    if not em or _blocking(m.flags):
        return []
    if set(em["kalshi"]) != set(em["pm"]) or len(em["pm"]) != 2:
        return []
    slip = config.PM_MAKER_KALSHI_SLIPPAGE_CENTS / 100.0
    out = []
    for pn in em["pm"]:
        kn = next(n for n in em["kalshi"] if n != pn)
        k_ask = m.kalshi.sides[kn].ask
        p_ask = m.polymarket.sides[pn].ask
        k_size = m.kalshi.sides[kn].ask_size
        if k_ask is None or p_ask is None or not k_size:
            continue
        k_lim = min(0.99, k_ask + slip)
        bid = None
        for c in range(98, 0, -1):
            b = c / 100.0
            if 1.0 - b - k_lim - fee_fn(k_lim, b) > config.MIN_ARB_EDGE:
                bid = b
                break
        if bid is None or bid >= p_ask - 1e-9:
            continue
        if p_ask - bid > config.PM_MAKER_MAX_GAP_CENTS / 100.0 + 1e-9:
            continue
        out.append((pn, kn, bid, k_ask, p_ask))
    return out


class PMMakerPaper:
    VARIANTS = ("none", "quiet")

    def __init__(self, out_path: str | None, variants=VARIANTS):
        self.out = open(out_path, "a", buffering=1) if out_path else None
        self.variants = variants
        self.tracker = MoveTracker()
        self.state: dict[tuple, dict] = {}
        self.records: list[dict] = []
        self.stats = {v: {"quotes": 0, "fills": 0, "hedged": 0, "adverse": 0, "pnl": 0.0}
                      for v in variants}

    def _write(self, rec):
        self.records.append(rec)
        if self.out is not None:
            self.out.write(json.dumps(rec) + "\n")

    def _ok(self, variant, gk, pn, kn, now):
        if variant == "none":
            return True
        secs = config.PM_MAKER_QUIET_S
        tr = self.tracker
        if now - tr.first_seen.get(gk, now) < secs:
            return False
        return not (tr.moved(gk, "p", pn, now, secs, "down")
                    or tr.moved(gk, "k", kn, now, secs, "up"))

    def on_tick(self, live, fee_fn, now: float) -> None:
        self.tracker.observe(live, now)
        m = live.matched
        gk = m.game_key
        lat = config.PM_MAKER_LATENCY_S
        quotes = None
        for v in self.variants:
            st = self.state.setdefault((v, gk), {"order": None, "fill": None, "cool": 0.0,
                                                 "last": -1e18})
            f = st["fill"]
            if f is not None:
                if now >= f["at"] + lat:
                    self._settle(v, st, live, fee_fn, now)
                continue
            o = st["order"]
            if o is not None:
                p_ask = m.polymarket.sides[o["pn"]].ask
                prev_t, prev_ask = o["seen"]
                fill_at = None
                if (prev_ask is not None and prev_ask <= o["bid"] + 1e-9
                        and max(prev_t, o["live_from"]) <= min(now, o["dead_after"])):
                    fill_at = max(prev_t, o["live_from"])
                elif (o["live_from"] <= now <= o["dead_after"] and p_ask is not None
                        and p_ask <= o["bid"] + 1e-9):
                    fill_at = now
                o["seen"] = (now, p_ask)
                if fill_at is not None:
                    st["fill"] = {"at": fill_at, **o}
                    st["order"] = None
                    self.stats[v]["fills"] += 1
                    if now >= fill_at + lat:
                        self._settle(v, st, live, fee_fn, now)
                    continue
                if now > o["dead_after"]:
                    st["order"] = None
                elif o["dead_after"] == float("inf"):
                    if quotes is None:
                        quotes = best_pm_quote(live, fee_fn)
                    want = next((q for q in quotes if q[0] == o["pn"]), None)
                    if (want is None or want[2] != o["bid"] or not self._ok(v, gk, o["pn"], o["kn"], now)
                            or now - o["placed_at"] > config.MAKER_ORDER_TTL_S):
                        o["dead_after"] = now + lat          # cancel in flight
                continue
            if now < st["cool"] or now - st["last"] < config.MAKER_REQUOTE_MIN_S:
                continue
            if quotes is None:
                quotes = best_pm_quote(live, fee_fn)
            q = next((q for q in sorted(quotes, key=lambda q: q[4] - q[2])
                      if self._ok(v, gk, q[0], q[1], now)), None)
            if q is None:
                continue
            pn, kn, bid, k_ask, p_ask = q
            st["order"] = {"pn": pn, "kn": kn, "bid": bid, "k_ask": k_ask, "p_ask": p_ask,
                           "placed_at": now, "live_from": now + lat,
                           "dead_after": float("inf"), "seen": (now, p_ask)}
            st["last"] = now
            self.stats[v]["quotes"] += 1

    def _settle(self, v, st, live, fee_fn, now):
        f = st["fill"]
        k_side = live.matched.kalshi.sides[f["kn"]]
        k_now, k_size = k_side.ask, k_side.ask_size
        rec = {"t": now, "variant": v, "game_key": live.matched.game_key, "pm_side": f["pn"],
               "kalshi_side": f["kn"], "bid": f["bid"], "pm_ask_at_quote": f["p_ask"],
               "kalshi_ask_at_quote": f["k_ask"], "kalshi_ask_at_hedge": k_now,
               "kalshi_size_at_hedge": k_size,
               "fill_after_place_s": round(f["at"] - f["placed_at"], 3)}
        floor = -config.PM_MAKER_MAX_HEDGE_LOSS_CENTS / 100.0
        if k_now is not None and k_size and 1.0 - f["bid"] - k_now - fee_fn(k_now, f["bid"]) >= floor:
            pnl = 1.0 - f["bid"] - k_now - fee_fn(k_now, f["bid"])
            rec.update(outcome="hedged", pnl=round(pnl, 4))
            self.stats[v]["hedged"] += 1
        else:
            held = (1.0 - k_now) if k_now is not None else f["bid"]
            pnl = held - 0.02 - f["bid"]
            rec.update(outcome="adverse", pnl=round(pnl, 4))
            self.stats[v]["adverse"] += 1
        self.stats[v]["pnl"] += pnl
        self._write(rec)
        st["fill"] = None
        st["cool"] = now + 30.0

    def summary(self) -> str:
        return " | ".join(
            f"{v}: quotes {s['quotes']} fills {s['fills']} hedged {s['hedged']} "
            f"adverse {s['adverse']} pnl ${s['pnl']:+.2f}/contract" for v, s in self.stats.items())
