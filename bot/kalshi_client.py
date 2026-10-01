"""
Kalshi market data client — read-only.

Public market data on Kalshi's v2 API is readable without auth for the
endpoints used here (confirmed against live data). Order placement (not
implemented) requires signed requests — don't add that until past the
paper-trading stage.

Docs: https://trading-api.readme.io/reference
"""

import logging
import time

import requests

from . import config

log = logging.getLogger("arb_bot.kalshi_client")

# REAL FINDING, live 2026-09-21 (Michael: "keep fixing", investigating
# the Polymarket rate-limit crisis): found real 429s from Kalshi's OWN
# API too (~4% of CFB /markets calls in one sample) - something this
# project has never seen before Kalshi has no rate-limit protection at
# all here. Root cause: the same EV_POLL_MAX_WORKERS=10 thread-pool
# concurrency change (added earlier the same session, for the
# SportsGameOdds fix) also made this client a genuinely concurrent entry
# point for the first time - CFB alone needs a multi-page list_markets()
# call (2,000+ markets), and with 10 families running at once across 4
# always-on processes, that's real sustained volume against an API this
# project always assumed was generous enough not to need pacing.
# Deliberately a SIMPLER fix than Polymarket's/SportsGameOdds' (no shared
# circuit file, no cross-process coordination) because the severity is
# genuinely different - ~4% failure, not near-total - a plain retry-with-
# backoff matches the problem instead of over-building for it. Revisit
# with the heavier machinery if this gets meaningfully worse.
_MAX_RETRIES = 3
_RETRY_BACKOFF_S = 2.0


def _get_with_retry(url: str, params: dict | None = None, timeout: int = 10):
    for attempt in range(_MAX_RETRIES + 1):
        resp = requests.get(url, params=params, timeout=timeout)
        if resp.status_code == 429 and attempt < _MAX_RETRIES:
            retry_after = resp.headers.get("retry-after")
            try:
                wait = float(retry_after) if retry_after is not None else _RETRY_BACKOFF_S
            except ValueError:
                wait = _RETRY_BACKOFF_S
            log.warning(
                "Kalshi rate limit hit (url=%s) - retrying in %.1fs (attempt %d/%d)",
                url, wait, attempt + 1, _MAX_RETRIES)
            time.sleep(wait)
            continue
        return resp
    return resp  # last response (still 429) if every retry was exhausted


def _dollars(value) -> float | None:
    """
    Kalshi now returns prices as decimal-dollar strings ("0.4600"). Older
    docs/responses used integer cents. Handle both, return dollars (0-1).
    """
    if value is None or value == "":
        return None
    num = float(value)
    # A bare integer >1 is almost certainly cents from the legacy shape.
    if num > 1:
        num = num / 100.0
    return round(num, 4)


def _price(data: dict, base: str) -> float | None:
    """Read `<base>_dollars` if present, else fall back to legacy `<base>`."""
    if f"{base}_dollars" in data:
        return _dollars(data[f"{base}_dollars"])
    return _dollars(data.get(base))


def get_market(ticker: str) -> dict:
    """
    Fetch one market's current top-of-book.
    Returns yes_bid / yes_ask / no_bid / no_ask in dollars (0-1).
    """
    url = f"{config.KALSHI_API_BASE}/markets/{ticker}"
    resp = _get_with_retry(url, timeout=10)
    resp.raise_for_status()
    data = resp.json().get("market", {})

    return {
        "ticker": ticker,
        "yes_bid": _price(data, "yes_bid"),
        "yes_ask": _price(data, "yes_ask"),
        "no_bid": _price(data, "no_bid"),
        "no_ask": _price(data, "no_ask"),
        "status": data.get("status"),
        "raw": data,
    }


def list_markets(series_ticker: str | None = None, status: str = "open",
                 limit: int = 1000) -> list[dict]:
    """
    Page through /markets and return every raw market dict.

    series_ticker: e.g. "KXMLBGAME" to get only MLB game markets.
    status: Kalshi's filter value — "open" returns currently tradable
            markets (their objects report status "active").

    Pagination is cursor-based: each response carries a `cursor` for the
    next page, empty when done. We also stop if the cursor repeats, so a
    misbehaving API can't spin this forever.
    """
    params: dict = {"limit": limit}
    if series_ticker:
        params["series_ticker"] = series_ticker
    if status:
        params["status"] = status

    out: list[dict] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None

    while True:
        if cursor:
            params["cursor"] = cursor
        resp = _get_with_retry(f"{config.KALSHI_API_BASE}/markets",
                               params=params, timeout=15)
        resp.raise_for_status()
        body = resp.json()

        batch = body.get("markets", [])
        out.extend(batch)

        cursor = body.get("cursor") or ""
        if not batch or not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)

    return out
