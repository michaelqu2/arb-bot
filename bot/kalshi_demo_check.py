"""
One-shot verification of Kalshi order placement against Kalshi's DEMO
environment (mock funds, its own account/API key - see config.py's
KALSHI_DEMO_* comment for how to get demo credentials). This is the safe
next step CLAUDE.md's executor.py docstring calls out before ever pointing
`_place_kalshi_order` at production: exercise the REAL function (not a
reimplementation) against real Kalshi order-matching infrastructure, with
mock money, before config.DRY_RUN is ever considered for a flip.

Deliberately reuses bot.executor._place_kalshi_order() itself, not a copy -
temporarily points config at the demo host/credentials for the duration of
this one process only (restored afterward), so what's being tested is the
exact code path production would run, not a parallel one that could drift.
This process is isolated from any other running bot.* process - Python
config module state is per-process, so this can never affect a concurrently
running bot.main/bot.live_detector/bot.ev_main.

Picks one open, liquid-looking market, places a tiny $1 IMMEDIATE_OR_CANCEL
order, and prints the result plus the demo balance before/after. Does NOT
touch config.KALSHI_API_KEY_ID/KALSHI_PRIVATE_KEY_PATH (production
credentials) or config.DRY_RUN.

Usage: python -m bot.kalshi_demo_check
"""

import logging
import sys

import requests

from . import config, kalshi_auth

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
log = logging.getLogger("arb_bot.kalshi_demo_check")


def _demo_headers(method: str, path: str) -> dict:
    key = kalshi_auth.load_private_key(config.KALSHI_DEMO_PRIVATE_KEY_PATH)
    return kalshi_auth.auth_headers(
        method, path,
        key_id=config.KALSHI_DEMO_API_KEY_ID,
        private_key=key,
    )


def _get_balance() -> dict:
    path = "/trade-api/v2/portfolio/balance"
    headers = _demo_headers("GET", path)
    resp = requests.get(f"{config.KALSHI_DEMO_API_BASE}/portfolio/balance",
                        headers=headers, timeout=10)
    resp.raise_for_status()
    return resp.json()


def _find_tradeable_market() -> tuple[dict, float, bool] | None:
    """
    (market, price, has_real_ask). Prefers a market with a real two-sided
    yes ask between $0.10-$0.90 (would let this order actually fill).
    Falls back to any open market at a fixed $0.50 probe price if none has
    a quoted ask - confirmed live 2026-09-16 that Kalshi's demo environment
    lists thousands of real markets (scanned 10,000+ across every page)
    with EVERY SINGLE one showing yes_ask=None - the demo book appears to
    be genuinely empty account-wide, not just for one category. An IOC
    order against an empty book still fully exercises the real
    _place_kalshi_order() code path (signing, request shape, response
    parsing) - Kalshi's engine accepts it, finds no counterparty, and
    cancels it immediately (fill_count=0) - it just can't demonstrate an
    actual FILL until either the demo book gets real resting liquidity or
    Michael places two opposing orders himself.
    """
    resp = requests.get(f"{config.KALSHI_DEMO_API_BASE}/markets",
                        params={"status": "open", "limit": 1000}, timeout=10)
    resp.raise_for_status()
    markets = resp.json().get("markets", [])
    for m in markets:
        ask = m.get("yes_ask")
        if ask is None:
            continue
        price = ask / 100.0 if ask > 1 else ask
        if 0.10 < price < 0.90:
            return (m, price, True)
    if markets:
        log.warning(
            "No open demo market has a quoted yes_ask (checked %d) - "
            "Kalshi's demo book appears empty right now. Falling back to "
            "a fixed $0.50 IOC probe on the first open market: this still "
            "verifies order placement itself, but can't demonstrate a "
            "real fill.", len(markets))
        return (markets[0], 0.50, False)
    return None


def main() -> int:
    if not config.KALSHI_DEMO_API_KEY_ID or not config.KALSHI_DEMO_PRIVATE_KEY_PATH:
        log.error(
            "Missing demo credentials. Set KALSHI_DEMO_API_KEY_ID and "
            "KALSHI_DEMO_PRIVATE_KEY_PATH (see the comment above "
            "config.KALSHI_DEMO_API_BASE in bot/config.py for how to get "
            "them - a SEPARATE signup at https://demo.kalshi.co/, not your "
            "real Kalshi account).")
        return 1

    log.info("Demo host: %s", config.KALSHI_DEMO_API_BASE)

    try:
        balance_before = _get_balance()
    except Exception as e:  # noqa: BLE001
        log.error("Could not authenticate against the demo environment: %s", e)
        return 1
    log.info("Demo balance before: %s", balance_before)

    found = _find_tradeable_market()
    if found is None:
        log.error("No open demo markets found at all - the demo "
                   "environment itself may be down or unpopulated right "
                   "now, try again later.")
        return 1
    market, price, has_real_ask = found
    ticker = market["ticker"]
    log.info("Target demo market: %s @ $%.4f (title: %s) - %s",
             ticker, price, market.get("title"),
             "real quoted ask, a fill is possible" if has_real_ask else
             "NO quoted ask, this is a probe-only order that WILL cancel unfilled")

    # Point the REAL executor at the demo host/credentials for this one
    # process only - restored in `finally` regardless of outcome.
    orig_base = config.KALSHI_API_BASE
    orig_key_id = config.KALSHI_API_KEY_ID
    orig_key_path = config.KALSHI_PRIVATE_KEY_PATH
    config.KALSHI_API_BASE = config.KALSHI_DEMO_API_BASE
    config.KALSHI_API_KEY_ID = config.KALSHI_DEMO_API_KEY_ID
    config.KALSHI_PRIVATE_KEY_PATH = config.KALSHI_DEMO_PRIVATE_KEY_PATH
    try:
        from . import executor
        result = executor._place_kalshi_order(ticker, "yes", price, size=1.0)
    except Exception as e:  # noqa: BLE001 - report, don't crash the script
        log.error("_place_kalshi_order raised: %s", e)
        return 1
    finally:
        config.KALSHI_API_BASE = orig_base
        config.KALSHI_API_KEY_ID = orig_key_id
        config.KALSHI_PRIVATE_KEY_PATH = orig_key_path

    log.info("Order result: %s", result)

    try:
        balance_after = _get_balance()
        log.info("Demo balance after: %s", balance_after)
    except Exception as e:  # noqa: BLE001
        log.warning("Could not re-fetch demo balance: %s", e)

    return 0


if __name__ == "__main__":
    sys.exit(main())
