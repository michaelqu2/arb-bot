"""
Latency measurement (2026-10-21, Michael: "set up measurement"). Read-only:
it never changes what the bots do, it only times it.

Every sample is in milliseconds, grouped by name:
  kalshi_feed_ms     Kalshi's own event timestamp (msg.ts_ms) -> we have the
                     message parsed. Includes any time the message sat
                     unread because our event loop was busy.
  kalshi_handle_ms   time spent handling one Kalshi message (book update +
                     every re-price/flag check it triggers).
  pm_feed_ms         Polymarket's transactTime -> we have the message.
  pm_handle_ms       time spent handling one Polymarket message.
  loop_lag_ms        how late a 100 ms timer fires: how far behind its own
                     work the process is.
  combo_trigger_ms   all-Kalshi: Kalshi event time -> combo handed to the
                     trader.
  combo_recheck_ms   all-Kalshi: the order-book recheck before sending.
  combo_order_ms     all-Kalshi: both orders sent -> both answers back.

The server clock is synced to AWS Time Sync (sub-microsecond), so
exchange-timestamp deltas are real. Each process writes a summary
(count, p50, p90, p99, max) every config.LATENCY_REPORT_S to
data/latency_<process>_<date>.jsonl and the log.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import re
import threading
import time
from datetime import datetime

from . import config

log = logging.getLogger("arb_bot.latency")

_MAX_PER_NAME = 50_000
_samples: dict = collections.defaultdict(list)
_lock = threading.Lock()


def enabled() -> bool:
    return config.LATENCY_METRICS


def record(name: str, ms: float | None) -> None:
    if ms is None or not enabled():
        return
    with _lock:
        lst = _samples[name]
        if len(lst) < _MAX_PER_NAME:
            lst.append(float(ms))


def since_epoch_ms(event_ms) -> float | None:
    """Milliseconds from an exchange epoch-ms timestamp to now."""
    try:
        return time.time() * 1000.0 - float(event_ms)
    except (TypeError, ValueError):
        return None


def since_iso(ts: str | None) -> float | None:
    """Milliseconds from an ISO-8601 timestamp (e.g. Polymarket's
    transactTime, '2026-10-21T09:31:08.123456Z') to now."""
    if not ts:
        return None
    # fromisoformat takes at most 6 fraction digits; trim nanoseconds
    s = re.sub(r"(\.\d{6})\d+", r"\1", ts.replace("Z", "+00:00"))
    try:
        return (time.time() - datetime.fromisoformat(s).timestamp()) * 1000.0
    except ValueError:
        return None


class timed:
    """with latency.timed("kalshi_handle_ms"): ..."""

    def __init__(self, name: str):
        self.name = name

    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, *exc):
        record(self.name, (time.perf_counter() - self.t0) * 1000.0)
        return False


def _pct(sorted_vals, q):
    if not sorted_vals:
        return None
    i = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return round(sorted_vals[i], 1)


def summary(reset: bool = True) -> dict:
    with _lock:
        snap = {k: list(v) for k, v in _samples.items() if v}
        if reset:
            _samples.clear()
    out = {}
    for name, vals in snap.items():
        vals.sort()
        out[name] = {"n": len(vals), "p50": _pct(vals, 0.5), "p90": _pct(vals, 0.9),
                     "p99": _pct(vals, 0.99), "max": round(vals[-1], 1)}
    return out


async def loop_lag_monitor(interval: float = 0.1) -> None:
    """Records how late a fixed timer fires on this process's event loop."""
    while True:
        t0 = time.perf_counter()
        await asyncio.sleep(interval)
        record("loop_lag_ms", (time.perf_counter() - t0 - interval) * 1000.0)


async def reporter(process: str) -> None:
    while True:
        await asyncio.sleep(config.LATENCY_REPORT_S)
        s = summary()
        if not s:
            continue
        log.warning("LATENCY %s %s", process, json.dumps(s))
        try:
            folder = os.path.dirname(os.path.abspath(config.DB_PATH))
            path = os.path.join(folder, time.strftime(f"latency_{process}_%Y%m%d.jsonl"))
            with open(path, "a") as f:
                f.write(json.dumps({"t": round(time.time(), 1), **s}) + "\n")
        except OSError as e:
            log.debug("could not write latency summary: %s", e)


def start(process: str) -> list:
    """Start the monitor + reporter on the running loop (no-op when off)."""
    if not enabled():
        return []
    return [asyncio.ensure_future(loop_lag_monitor()), asyncio.ensure_future(reporter(process))]
