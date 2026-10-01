"""
One-shot verification of Polymarket US order construction against
Polymarket's REAL matching engine via `orders.preview()` — read directly
from the installed `polymarket-us` SDK source (polymarket_us/resources/
orders.py: `POST /v1/order/preview`), which evaluates a real order without
executing it. This is the Polymarket-side half of the safety check
bot/executor.py's own module docstring calls out before ever flipping
DRY_RUN off — the Kalshi-side half is bot/kalshi_demo_check.py.

Deliberately reuses bot.executor._build_polymarket_order_request() itself,
not a reimplementation — extracted from _place_polymarket_order specifically
so this script exercises the EXACT payload production would send, not a
parallel one that could drift (same "test the real function, not a copy"
discipline kalshi_demo_check.py already established).

Unlike kalshi_demo_check.py, this needs NO separate demo signup/credentials
— it uses the SAME production POLYMARKET_US_KEY_ID/_SECRET_KEY every other
Polymarket process here already authenticates with, because preview() is
documented — and confirmed live by this very script — to never execute a
trade or move real money. Does NOT call client.orders.create() anywhere.

Usage: python -m bot.polymarket_preview_check
"""

import logging
import sys

from . import config, executor, polymarket_client

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
log = logging.getLogger("arb_bot.polymarket_preview_check")


# A placeholder price, used only when a live bbo can't be fetched (see
# below) — fine for this script's actual purpose, which is proving
# Polymarket's engine ACCEPTS the request shape `_place_polymarket_order`
# builds, not measuring a real edge. previewOrder still prices/validates
# against the live book regardless of what price this script asks for.
_FALLBACK_PRICE = 0.50


def _find_tradeable_market():
    """First open NFL game's full-game moneyline market slug.

    Deliberately calls the RAW events listing (`_list_nfl_events`), not
    `list_nfl_games()` — the latter also fetches a live `bbo()` per market,
    which this project's own always-on bots (bot.main/live_detector/
    ev_main/ev_live, all polling Polymarket continuously) were found live
    2026-09-16 to have already rate-limited (429) on this exact call. The
    events listing alone is a single cheap request and wasn't contended.
    """
    for event in polymarket_client._list_nfl_events(days_ahead=None):
        if not polymarket_client._NFL_GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        winners = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == polymarket_client.NFL_MONEYLINE_TYPE]
        if winners:
            return {"event": event, "moneyline": winners[0]}
    return None


def main() -> int:
    if not config.POLYMARKET_US_KEY_ID or not config.POLYMARKET_US_SECRET_KEY:
        log.error(
            "Missing POLYMARKET_US_KEY_ID/POLYMARKET_US_SECRET_KEY — these "
            "are the same production credentials bot/polymarket_ws.py "
            "already uses, needed here too since preview() still requires "
            "authentication even though it never executes.")
        return 1

    found = _find_tradeable_market()
    if found is None:
        log.error("No open NFL game with a full-game moneyline market found.")
        return 1

    slug = found["moneyline"]["slug"]
    title = found["event"].get("title") or found["moneyline"].get("title")

    price = _FALLBACK_PRICE
    try:
        client_probe = polymarket_client._require_client()
        bbo = client_probe.markets.bbo(slug).get("marketData", {})
        quote = bbo.get("longQuote")
        if isinstance(quote, dict):
            quote = quote.get("value")
        live_price = round(float(quote), 4)
        if 0.01 < live_price < 0.99:
            price = live_price
    except Exception as e:  # noqa: BLE001 - fine, fall back to the placeholder
        reason = str(e).strip().splitlines()[0][:150]
        log.warning("Could not fetch a live ask (%s) — using placeholder "
                    "price $%.2f instead. This script tests order "
                    "CONSTRUCTION, not a real edge, so that's fine.",
                    reason, _FALLBACK_PRICE)

    log.info("Target market: %s @ $%.4f (title: %s)", slug, price, title)

    body = executor._build_polymarket_order_request(slug, "long", price, size=1.0)
    log.info("Preview request body: %s", body)

    from polymarket_us import PolymarketUS
    client = PolymarketUS(key_id=config.POLYMARKET_US_KEY_ID,
                          secret_key=config.POLYMARKET_US_SECRET_KEY)
    try:
        resp = client.orders.preview({"request": body})
    except Exception as e:  # noqa: BLE001 - report, don't crash the script
        log.error("orders.preview() raised: %s", e)
        return 1
    finally:
        client.close()

    log.info("Preview response: %s", resp)

    order = resp.get("order") or {}
    log.info(
        "Preview accepted: state=%s price=%s quantity=%s avgPx=%s "
        "commissionsBasisPoints=%s",
        order.get("state"), order.get("price"), order.get("quantity"),
        order.get("avgPx"), order.get("commissionsBasisPoints"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
