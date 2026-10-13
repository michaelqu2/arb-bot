"""
Lead-lag arb (2026-10-11): buy the STALE Polymarket leg first, right after
Kalshi has made a real (confirmed, non-flicker) move, then the Kalshi leg.

WHY: every real fill-or-cancel miss (10/10) was a cheap Kalshi ask that was
gone within ~300ms, and every maker fill (6/6, real + paper) came the
instant Kalshi re-priced a game event before Polymarket did. Kalshi leads,
Polymarket lags. So the catchable moment is just after Kalshi MOVES: its
new price is real (it held), and Polymarket is still showing the old one.
The existing fast path does the opposite - it sends Kalshi first (the leg
most likely to vanish) and refuses DISAGREEMENT windows, which is what
this situation looks like.

This module is the PAPER test (config.LEADLAG_PAPER, no orders): on every
tick of every allow-listed live object it looks for a confirmed Kalshi
move with Polymarket not yet moved, and if the pair locks >= MIN_ARB_EDGE
it simulates the two IOCs in order - Polymarket lands LEADLAG_LATENCY_S
after the signal, Kalshi LEADLAG_LATENCY_S after that - each at its ask +
ARB_MAX_SLIPPAGE_CENTS, judged against the price actually in force at
landing time. Outcomes in data/leadlag_paper_<date>.jsonl:
  both_filled   - locked edge at the limit prices actually needed
  pm_missed     - Polymarket's stale price was gone: no exposure
  kalshi_missed - holding an unhedged Polymarket leg; loss estimated at
                  Kalshi's implied price for it minus 2c to get out
"""

from __future__ import annotations

import json
import logging
import time

import threading
from concurrent.futures import ThreadPoolExecutor

from . import config, db, executor

log = logging.getLogger("leadlag")


class _Hist:
    """(t, ask) change history for one side; price_at(t) = the ask in force."""

    def __init__(self):
        self.pts: list[tuple[float, float | None]] = []

    def observe(self, now, ask):
        if not self.pts or self.pts[-1][1] != ask:
            self.pts.append((now, ask))
        while len(self.pts) > 2 and self.pts[1][0] < now - 120:
            self.pts.pop(0)

    def price_at(self, t):
        val = None
        for pt, a in self.pts:
            if pt <= t:
                val = a
            else:
                break
        return val

    def last_change(self):
        return self.pts[-1][0] if self.pts else None


class LeadLagPaper:
    """Paper simulation of every signal; with config.LEADLAG_LIVE and a
    risk_manager it ALSO sends the real 1-contract trade
    (executor.execute_leadlag) - one at a time, at most
    LEADLAG_MAX_LIVE_PER_GAME per game, never on a game the IOC fast path
    already traded, inside the usual risk-manager caps."""

    def __init__(self, out_path: str | None, *, risk_manager=None, pool=None):
        self.out = open(out_path, "a", buffering=1) if out_path else None
        self.risk_manager = risk_manager
        self.pool = pool or ThreadPoolExecutor(max_workers=config.LEADLAG_MAX_PARALLEL,
                                               thread_name_prefix="leadlag")
        self.lock = threading.Lock()
        self.inflight: set[str] = set()      # games with a real trade in flight
        self.live_count: dict[str, int] = {}
        self.live_results: list[dict] = []
        self.hist: dict[tuple, _Hist] = {}
        self.cool: dict[str, float] = {}
        self.pending: list[dict] = []
        self.records: list[dict] = []
        self.stats = {"signals": 0, "both_filled": 0, "pm_missed": 0,
                      "kalshi_missed": 0, "pnl": 0.0}

    def _h(self, gk, venue, name) -> _Hist:
        return self.hist.setdefault((gk, venue, name), _Hist())

    def _write(self, rec):
        self.records.append(rec)
        if self.out is not None:
            self.out.write(json.dumps(rec) + "\n")

    @staticmethod
    def _blocking(flags) -> bool:
        """Rules/resolution/missing-quote flags block; DISAGREEMENT and the
        Kalshi-side staleness/thin-book flags don't (a confirmed Kalshi move
        is exactly what makes them fire)."""
        for f in flags:
            if f.startswith("DISAGREEMENT"):
                continue
            if f.startswith(("STALE QUOTE", "STALE PRICE", "THIN BOOK")) and "kalshi:" in f:
                continue
            return True
        return False

    def on_tick(self, live, fee_fn, now: float) -> None:
        m = live.matched
        gk = m.game_key
        for venue, rec in (("k", m.kalshi), ("p", m.polymarket)):
            for name, side in rec.sides.items():
                self._h(gk, venue, name).observe(now, side.ask)
        self._resolve(gk, live, fee_fn, now)
        em = getattr(live, "exec_map", None)
        if not em or now < self.cool.get(gk, 0.0) or self._blocking(m.flags):
            return
        if set(em["kalshi"]) != set(em["pm"]) or len(em["pm"]) != 2:
            return
        if any(p["gk"] == gk for p in self.pending):
            return
        confirm, max_age = config.LEADLAG_CONFIRM_S, config.LEADLAG_MAX_AGE_S
        move = config.LEADLAG_MOVE_CENTS / 100.0
        slip = config.ARB_MAX_SLIPPAGE_CENTS / 100.0
        # 1. a confirmed Kalshi move on any side: changed >= move, held >= confirm s
        moved_at = None
        for kn in em["kalshi"]:
            h = self._h(gk, "k", kn)
            t0 = h.last_change()
            if t0 is None or not (confirm <= now - t0 <= confirm + max_age):
                continue
            before, after = h.price_at(t0 - 1e-6), h.price_at(now)
            if before is None or after is None or abs(after - before) < move - 1e-9:
                continue
            moved_at = t0 if moved_at is None else min(moved_at, t0)
        if moved_at is None:
            return
        # 2. Polymarket hasn't moved since (still showing the old price)
        for pn in em["pm"]:
            t_p = self._h(gk, "p", pn).last_change()
            if t_p is not None and t_p >= moved_at - 0.5:
                return
        # 3. does a pair lock the edge right now?
        best = None
        for kn in em["kalshi"]:
            pn = next(n for n in em["pm"] if n != kn)
            k_ask, p_ask = m.kalshi.sides[kn].ask, m.polymarket.sides[pn].ask
            k_sz, p_sz = m.kalshi.sides[kn].ask_size, m.polymarket.sides[pn].ask_size
            if k_ask is None or p_ask is None or not k_sz or not p_sz:
                continue
            k_lim, p_lim = min(0.99, k_ask + slip), min(0.99, p_ask + slip)
            edge_at_limits = 1.0 - k_lim - p_lim - fee_fn(k_lim, p_lim)
            if edge_at_limits <= config.MIN_ARB_EDGE:
                continue
            count = min(config.LEADLAG_CONTRACTS, int(k_sz), int(p_sz),
                        int(config.MAX_TRADE_SIZE_DOLLARS // (k_lim + p_lim)))
            if count < 1:
                continue
            cand = (edge_at_limits, kn, pn, k_ask, p_ask, k_lim, p_lim, count)
            if best is None or cand[0] > best[0]:
                best = cand
        if best is None:
            return
        edge, kn, pn, k_ask, p_ask, k_lim, p_lim, count = best
        lat = config.LEADLAG_LATENCY_S
        self.pending.append({"gk": gk, "kn": kn, "pn": pn, "k_ask": k_ask, "p_ask": p_ask,
                             "k_lim": k_lim, "p_lim": p_lim, "count": count, "t": now,
                             "moved_at": moved_at, "edge": edge,
                             "pm_land": now + lat, "k_land": now + 2 * lat,
                             "flags": list(m.flags)})
        self.stats["signals"] += 1
        self.cool[gk] = now + config.LEADLAG_COOLDOWN_S
        if config.LEADLAG_LIVE and self.risk_manager is not None:
            self._go_live({"gk": gk, "kn": kn, "pn": pn,
                           "k_ref": em["kalshi"][kn][0], "k_kind": em["kalshi"][kn][1],
                           "p_ref": em["pm"][pn][0], "p_kind": em["pm"][pn][1],
                           "k_lim": round(k_lim, 2), "p_lim": round(p_lim, 3),
                           "k_ask": k_ask, "p_ask": p_ask}, fee_fn)

    def _go_live(self, sig: dict, fee_fn) -> None:
        gk, rm = sig["gk"], self.risk_manager
        cap = config.LEADLAG_MAX_LIVE_PER_GAME
        if cap > 0 and self.live_count.get(gk, 0) >= cap:
            return
        ok, why = rm.can_trade(sig["k_lim"] + sig["p_lim"])
        if not ok:
            log.info("LEADLAG live skipped for %s: %s", gk, why)
            return
        with self.lock:
            if gk in self.inflight or len(self.inflight) >= config.LEADLAG_MAX_PARALLEL:
                return                      # one per game at a time, bounded overall
            self.inflight.add(gk)
        self.live_count[gk] = self.live_count.get(gk, 0) + 1

        def run():
            try:
                if db.has_arb_fill_attempt(gk):
                    log.info("LEADLAG live skipped for %s: the IOC path already traded it", gk)
                    return
                if not executor.claim_market(gk):
                    log.info("LEADLAG live skipped for %s: another real trade is in flight", gk)
                    return
                try:
                    res = executor.execute_leadlag(sig, rm, fee_fn)
                finally:
                    executor.release_market(gk)
                self.live_results.append({"gk": gk, **res})
            except SystemExit:
                raise
            except Exception:  # noqa: BLE001 - never kill the worker
                log.exception("LEADLAG live trade failed for %s", gk)
            finally:
                with self.lock:
                    self.inflight.discard(gk)
        self.pool.submit(run)

    def _resolve(self, gk, live, fee_fn, now):
        for p in [p for p in self.pending if p["gk"] == gk and now >= p["k_land"]]:
            self.pending.remove(p)
            pm_px = self._h(gk, "p", p["pn"]).price_at(p["pm_land"])
            k_px = self._h(gk, "k", p["kn"]).price_at(p["k_land"])
            rec = {"t": p["t"], "game_key": gk, "kalshi_side": p["kn"], "poly_side": p["pn"],
                   "kalshi_ask": p["k_ask"], "poly_ask": p["p_ask"], "count": p["count"],
                   "edge_at_limits": round(p["edge"], 4),
                   "kalshi_move_age_s": round(p["t"] - p["moved_at"], 2),
                   "poly_ask_at_landing": pm_px, "kalshi_ask_at_landing": k_px,
                   "flags": p["flags"]}
            if pm_px is None or pm_px > p["p_lim"] + 1e-9:
                rec["outcome"], rec["pnl"] = "pm_missed", 0.0
            elif k_px is not None and k_px <= p["k_lim"] + 1e-9:
                k_fill, p_fill = max(k_px, 0.01), pm_px
                pnl = p["count"] * (1.0 - k_fill - p_fill - fee_fn(k_fill, p_fill))
                rec["outcome"], rec["pnl"] = "both_filled", round(pnl, 4)
            else:
                # unhedged Polymarket leg: Kalshi's implied price for it is
                # 1 - (Kalshi ask on the other side), minus 2c to get out
                k_now = self._h(gk, "k", p["kn"]).price_at(now)
                value = (1.0 - k_now) if k_now is not None else pm_px
                pnl = p["count"] * (value - 0.02 - pm_px)
                rec["outcome"], rec["pnl"] = "kalshi_missed", round(pnl, 4)
            self.stats[rec["outcome"]] += 1
            self.stats["pnl"] += rec["pnl"]
            self._write(rec)

    def summary(self) -> str:
        s = self.stats
        out = (f"paper: signals {s['signals']} both_filled {s['both_filled']} pm_missed "
               f"{s['pm_missed']} kalshi_missed {s['kalshi_missed']} pnl ${s['pnl']:+.2f}")
        if self.live_results:
            from collections import Counter
            c = Counter(r["status"] for r in self.live_results)
            pnl = sum(r.get("pnl", 0.0) for r in self.live_results)
            out += f" | REAL: {dict(c)} est pnl on completes ${pnl:+.3f}"
        return out
