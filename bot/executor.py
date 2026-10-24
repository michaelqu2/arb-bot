"""
Executor. Default is DRY_RUN=True in config.py — this logs exactly what
orders it would place, with real pre-trade price rechecks and leg-fill
simulation, but sends nothing. The orchestration logic (recheck -> send
both legs -> handle leg failure) stays identical in dry-run and live
modes on purpose, so what you tested is what runs live.

`_place_kalshi_order`/`_place_polymarket_order` are now implemented
(2026-09-15/16, at Michael's explicit request to build order-placement
infrastructure ahead of a real edge conclusion, so it's ready the moment
one exists — see CLAUDE.md's "Known gaps" step 8 for the standing rule
this follows: still gated entirely behind DRY_RUN, which nothing in this
change touches). **Both are UNVERIFIED against a live/sandbox call** -
this project's real credentials were never used to send a request while
building this, since even a "test" order sent to PRODUCTION risks real
money the moment DRY_RUN is off. What they ARE built from:
  - Kalshi: docs.kalshi.com's Create Order V2 reference (fetched
    2026-09-15/16), cross-checked across two independent fetches that
    agreed on every field name and a full example request/response body.
    One real discrepancy caught and deliberately NOT followed: the docs
    report the production host as either `external-api.kalshi.com` or
    `api.elections.kalshi.com` depending on which page is asked - this
    module keeps using `config.KALSHI_API_BASE`
    (`api.elections.kalshi.com`), the host EVERY read-only call in this
    project has already verified live and working, rather than trusting
    an unverified doc summary over already-proven behavior.
  - Polymarket US: read directly from the INSTALLED `polymarket-us` SDK
    source (`orders.py`/`types/orders.py`), not external docs - genuine
    ground truth, not a summary. `PolymarketUS(key_id=..., secret_key=
    ...)` is the SAME client-construction pattern `bot/polymarket_ws.py`
    already uses successfully with these same credentials (`--check`
    passed live 2026-09-10), so the auth PATH here is proven even though
    this specific endpoint hasn't been called yet.
  - Kalshi DOES have a separate demo environment
    (`external-api.demo.kalshi.co`) with its own credentials, confirmed
    live via docs.kalshi.com/getting_started/api_environments - the
    right next step before ever flipping DRY_RUN is testing
    `_place_kalshi_order` against THAT, with demo keys, not against
    production. Polymarket US's SDK also exposes `orders.preview()`
    (dry-runs a real order against the live matching engine without
    executing it) - worth using the same way before going live.
Both functions raise on any unexpected shape rather than guessing -
consistent with this project's core-risk discipline of failing closed,
not silently misreading a response into a false "filled".
"""

import json
import logging
import threading
import time
import uuid

import requests

from . import config, db, kalshi_auth, kalshi_client, polymarket_client

log = logging.getLogger("arb_bot.executor")


# One real trade per market at a time across BOTH real-order paths (the IOC
# fast path and lead-lag). Seen live 2026-10-12: both fired on the same NFL
# team-total within 0.3s, sending overlapping orders to one market.
_CLAIMS: set = set()
_CLAIM_LOCK = threading.Lock()


def claim_market(game_key: str) -> bool:
    """True if this caller now owns `game_key` for a real trade."""
    with _CLAIM_LOCK:
        if game_key in _CLAIMS:
            return False
        _CLAIMS.add(game_key)
        return True


def release_market(game_key: str) -> None:
    with _CLAIM_LOCK:
        _CLAIMS.discard(game_key)

_KALSHI_ORDER_PATH = "/trade-api/v2/portfolio/events/orders"

# A pure sanity backstop, independent of risk_manager's own MAX_TRADE_SIZE_
# DOLLARS check - these functions are private and only ever reached via
# execute_matched_opportunity today (which already enforces that cap before
# calling send_leg), but a single-order dollar size this large would be
# wildly outside this project's own stated scale ("Realistic expectations":
# modest, uncertain upside, plausibly a few hundred dollars a MONTH if this
# works at all) no matter what future code path reaches this function - so
# it fails loudly here too, not just upstream.
_MAX_SANE_ORDER_DOLLARS = 500.0


def _validate_order_inputs(price: float, size: float) -> None:
    if price <= 0 or price >= 1:
        raise ValueError(f"price must be between 0 and 1, got {price!r}")
    if size <= 0:
        raise ValueError(f"size must be positive, got {size!r}")
    if size > _MAX_SANE_ORDER_DOLLARS:
        raise ValueError(
            f"size ${size:.2f} exceeds the ${_MAX_SANE_ORDER_DOLLARS:.2f} "
            "sanity ceiling for a single order leg - refusing rather than "
            "risking a units/upstream bug turning into a real oversized order")


class LegFailure(Exception):
    pass


class OrderRejected(Exception):
    """The venue refused the order request (HTTP 4xx): no order exists, so
    nothing can have filled - unlike a timeout, which is UNKNOWN state."""


def _record_naked_position(game_key, *, filled_platform, filled_ref,
                            filled_side, filled_price, size_per_leg,
                            other_platform, other_ref, other_side,
                            other_price_attempted):
    """
    Best-effort wrapper around db.log_naked_position() — a failure writing
    this record must NEVER swallow the LegFailure it's called right before
    raising (the naked position is real either way; losing the DB row
    would just mean losing visibility into it, not losing the position).
    Returns the new row's id (or None on a DB failure) so a caller can
    later mark it resolved automatically — see `_resolve_via_unwind`,
    added 2026-09-16 when automated unwind needed this id for the first
    time (every earlier caller only needed the alert, not the id back).
    """
    try:
        return db.log_naked_position(
            game_key, filled_platform, filled_ref, filled_side,
            filled_price, size_per_leg, other_platform, other_ref,
            other_side, other_price_attempted)
    except Exception as e:  # noqa: BLE001 - see docstring
        log.error(
            "Could not record naked position for %s in the DB (%s) — "
            "THE LOG LINE ABOVE IS THE ONLY RECORD, don't miss it.",
            game_key, e)
        return None


def _resolve_arb_fill(row_id, status: str, realized_pnl: float | None = None) -> None:
    """
    Best-effort wrapper around db.resolve_arb_fill_attempt() - added
    2026-09-22 alongside the arb_fills cross-process dedup table. A
    failure here must never propagate: the real outcome (return value /
    raised LegFailure) is already decided and must not be disturbed by a
    DB write problem, same reasoning as _record_naked_position() above.
    `row_id=None` (record_arb_fill_attempt() itself failed, or this
    execution lost the cross-process race before even sending) is a
    silent no-op - nothing to resolve.
    """
    if row_id is None:
        return
    try:
        db.resolve_arb_fill_attempt(row_id, status, realized_pnl)
    except Exception as e:  # noqa: BLE001 - see docstring
        log.error(
            "Could not resolve arb_fills row %s (status=%s) in the DB (%s) "
            "- the row stays 'pending' but the real outcome above is what "
            "actually happened.", row_id, status, e)


def _place_kalshi_order(ticker: str, side: str, price: float, size: float,
                        *, reduce_only: bool = False, count: int | None = None,
                        resting_until: int | None = None,
                        client_order_id_prefix: str = ""):
    """
    side: 'yes' (buy the "<team> wins"/"cover"/"over" contract) or 'no'
    (buy the complementary side) - the SAME yes/no vocabulary every other
    price in this codebase already uses (see e.g. LiveSpread.
    update_kalshi's `cover`/`no_cover` -> yes/no mapping). `price` is
    always "the dollar price to buy THIS side", matching how `.ask` is
    read everywhere else here - never a raw YES-denominated price for a
    'no' order. `size` is DOLLARS (matching every existing caller of this
    function), converted to a whole contract count here since Kalshi's
    own unit is contracts, not dollars.

    Kalshi's V2 order API always denominates price/side in YES terms
    (side="bid" buys YES at `price`; side="ask" SELLS YES at `price`,
    economically identical to buying NO at `1-price` - confirmed via two
    independent doc fetches quoting the exact field description). So a
    'no' order here translates to api side="ask" at api
    price=round(1-price, 4), not a direct "buy no" primitive - Kalshi's
    engine doesn't have one.

    `time_in_force="immediate_or_cancel"` deliberately, not
    "good_till_canceled": an arb leg that can't fill NOW at this price
    should not sit resting in the book afterward - a resting leg that
    fills LATER, alone, is exactly the naked-position risk this whole
    executor already treats as a LegFailure the moment it happens
    synchronously; it must not also happen asynchronously, unnoticed,
    minutes later. `self_trade_prevention_type="taker_at_cross"` is the
    conservative default (cancel the taker order on a self-match rather
    than continuing to match against your own resting orders).

    `reduce_only` (added 2026-09-16, for `_unwind_kalshi_position`): when
    True, Kalshi's own engine caps the fill at whatever position is
    actually currently held, never opening a NEW position in the
    opposite direction - confirmed as a real Create Order V2 field via
    docs.kalshi.com. This is the backstop against an unwind's own size
    computation being slightly wrong: requesting too MANY contracts to
    close is safe with reduce_only set (the exchange just won't overfill
    past flat), where without it an over-sized closing order could flip a
    naked long into a naked short instead of flattening it. Every
    existing entry-order caller leaves this False (the default) -
    identical wire behavior to before this parameter existed.
    """
    if side not in ("yes", "no"):
        raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
    _validate_order_inputs(price, size)

    api_side = "bid" if side == "yes" else "ask"
    api_price = price if side == "yes" else round(1 - price, 4)
    # `count` (added 2026-10-10): an explicit contract count, used by the arb
    # executor so both legs hold the SAME number of contracts - see
    # execute_matched_opportunity()'s sizing note. Without it, the old
    # dollars/price conversion still applies (unwind, +EV callers).
    count = int(count) if count is not None else max(1, round(size / price))
    if count < 1:
        raise ValueError(f"count must be >= 1, got {count}")

    url = f"{config.KALSHI_API_BASE}/portfolio/events/orders"
    headers = kalshi_auth.auth_headers("POST", _KALSHI_ORDER_PATH)
    headers["Content-Type"] = "application/json"
    body = {
        "ticker": ticker,
        "side": api_side,
        "count": f"{count:.2f}",
        "price": f"{api_price:.4f}",
        # `resting_until` (2026-10-11, maker mode - bot/maker.py): a Unix
        # second. Makes this a RESTING order (good_till_canceled) that Kalshi
        # itself cancels at that time - verified live: an 8s-expiry order
        # was canceled by the exchange with no action from the bot - so an
        # order can never outlive a crashed bot. Kalshi rejects
        # expiration_time with immediate_or_cancel, and reduce_only with
        # anything BUT immediate_or_cancel. Default (None): IOC, unchanged.
        "time_in_force": "good_till_canceled" if resting_until else "immediate_or_cancel",
        "self_trade_prevention_type": "taker_at_cross",
        # A unique id per call, for tracing/reconciling a specific order
        # against Kalshi's own records later. NOTE: this alone does NOT
        # make a retry-after-timeout safe - that needs the SAME id reused
        # across retry attempts of one logical order, and no retry logic
        # exists in this codebase yet (a failed/timed-out call just raises
        # - see execute_matched_opportunity's try/except around send_leg).
        # If retry logic is ever added, it MUST reuse one client_order_id
        # across attempts, not generate a fresh one each time.
        "client_order_id": client_order_id_prefix + str(uuid.uuid4()),
    }
    if resting_until:
        if reduce_only:
            raise ValueError("reduce_only orders must be immediate_or_cancel")
        body["expiration_time"] = int(resting_until)
        body["cancel_order_on_pause"] = True
    if reduce_only:
        body["reduce_only"] = True

    resp = _http().post(url, json=body, headers=headers, timeout=10)
    if 400 <= resp.status_code < 500:
        # A 4xx means Kalshi refused the request: no order exists (2026-10-12:
        # a 400 used to surface as "state unknown" - a needless manual-check
        # alert - and its reason was never logged).
        raise OrderRejected(f"Kalshi rejected order on {ticker} ({resp.status_code}): "
                            f"{resp.text[:300]}")
    resp.raise_for_status()
    data = resp.json()

    fill_count = float(data["fill_count"])
    if fill_count >= count - 1e-9:
        status = "filled"
    elif fill_count > 0:
        status = "partially_filled"
    else:
        status = "unfilled"
    avg_fill_price = data.get("average_fill_price")

    return {
        "status": status,
        "fill_price": round(float(avg_fill_price), 4) if avg_fill_price is not None else None,
        "order_id": data.get("order_id"),
        "requested_count": count,
        "fill_count": fill_count,
        "raw": data,
    }


def _cancel_kalshi_order(order_id: str, ticker: str) -> float:
    """Cancel one resting Kalshi order (maker mode). Returns the number of
    contracts actually removed (`reduced_by`) - 0 means it had already
    filled or expired. Endpoint verified live 2026-10-11:
    DELETE /portfolio/events/orders/{id}?market_ticker=..."""
    path = f"{_KALSHI_ORDER_PATH}/{order_id}"
    url = f"{config.KALSHI_API_BASE}/portfolio/events/orders/{order_id}"
    resp = _http().delete(url, params={"market_ticker": ticker},
                           headers=kalshi_auth.auth_headers("DELETE", path), timeout=10)
    if resp.status_code == 404:
        return 0.0   # already gone (filled, expired, or canceled)
    resp.raise_for_status()
    return float(resp.json().get("reduced_by") or 0)


_SETTLED_MARKET_STATUSES = {"finalized", "settled", "determined"}


def _kalshi_position_state(ticker: str) -> str:
    """'settled' (market resolved), 'flat' (we hold nothing there any more),
    or 'open'. Raises on a network/API error - the caller just tries again."""
    path = f"/trade-api/v2/markets/{ticker}"
    r = _http().get(f"{config.KALSHI_API_BASE}/markets/{ticker}",
                     headers=kalshi_auth.auth_headers("GET", path), timeout=10)
    r.raise_for_status()
    m = r.json().get("market") or {}
    if m.get("status") in _SETTLED_MARKET_STATUSES or m.get("result") in ("yes", "no"):
        return "settled"
    path = "/trade-api/v2/portfolio/positions"
    r = _http().get(f"{config.KALSHI_API_BASE}/portfolio/positions",
                     headers=kalshi_auth.auth_headers("GET", path),
                     params={"ticker": ticker}, timeout=10)
    r.raise_for_status()
    for p in r.json().get("market_positions") or []:
        pos = float(p.get("position_fp") or 0)
        if p.get("ticker") == ticker and abs(pos) > 1e-9:
            # 2026-10-13: a held side nobody will buy (its bid 0) while the
            # other side bids >= 0.99 is already decided against us - worth
            # $0, no further downside, so it must not hold a position slot
            # until the game ends (seen live: two such 1-contract leftovers
            # plus one other filled MAX_CONCURRENT_POSITIONS mid-evening).
            def _bid(key):
                try:
                    return float(m.get(key) or 0)
                except (TypeError, ValueError):
                    return 0.0
            own, other = (("no_bid_dollars", "yes_bid_dollars") if pos < 0
                          else ("yes_bid_dollars", "no_bid_dollars"))
            if _bid(own) <= 0 and _bid(other) >= 0.99:
                return "worthless"
            return "open"
    return "flat"


def _polymarket_position_state(market_slug: str) -> str:
    """'flat' if we hold nothing on that Polymarket slug any more (sold back
    or settled - a settled market drops out of positions or reads expired),
    else 'open'. Raises on an API error (caller retries next round)."""
    client = _polymarket_client()
    try:
        resp = client.portfolio.positions({"market": market_slug})
    finally:
        _pm_release(client)
    entry = (resp.get("positions") or {}).get(market_slug)
    if entry is None or entry.get("expired"):
        return "flat"
    left = _remaining_polymarket_position(resp, market_slug)
    return "flat" if left is not None and left < 1e-9 else "open"


# Polymarket slugs where the account holds a position right now, refreshed
# every 60s (refresh_polymarket_holdings). 2026-10-13: a 1-contract bot buy
# on Delaware@Middle Tennessee netted into Michael's own 45-contract short -
# Polymarket keeps ONE net position per market, so the bot can't tell its
# contract from his and can't sell it back. The bot now skips such markets.
_PM_HELD: set = set()
_PM_HELD_AT = 0.0


def refresh_polymarket_holdings() -> int:
    """Re-read every Polymarket position on the account. Returns the count."""
    global _PM_HELD, _PM_HELD_AT
    client = _polymarket_client()
    try:
        resp = client.portfolio.positions()
    finally:
        _pm_release(client)
    held = set()
    for slug, v in (resp.get("positions") or {}).items():
        try:
            if abs(float(v.get("netPosition") or 0)) > 1e-9 and not v.get("expired"):
                held.add(slug)
        except (TypeError, ValueError):
            held.add(slug)
    _PM_HELD, _PM_HELD_AT = held, time.time()
    return len(held)


def polymarket_slug_held(slug: str) -> bool:
    return slug in _PM_HELD


def release_settled_positions(risk_manager, counted_since: float) -> int:
    """
    Frees risk-manager position slots held by naked/unknown positions that
    no longer exist (2026-10-11 fix). Found live: three maker fills whose
    sell-back didn't fill were counted as open positions forever, so the
    bot hit MAX_CONCURRENT_POSITIONS at 6:52am and refused every trade for
    the rest of the day even though all three markets had settled hours
    earlier. Each open naked_positions row whose Kalshi market has settled,
    or where the Kalshi position is now flat (closed by hand), is marked
    resolved; rows created by THIS process (ts >= counted_since - the only
    ones counted in risk_manager) also free their slot. Errors are skipped
    and retried on the next round. Returns slots freed.
    """
    freed = 0
    for row in db.open_naked_positions():
        platform = row.get("filled_platform")
        if platform not in ("kalshi", "polymarket_us") or not row.get("filled_ref"):
            continue
        try:
            state = (_kalshi_position_state(row["filled_ref"]) if platform == "kalshi"
                     else _polymarket_position_state(row["filled_ref"]))
        except Exception as e:  # noqa: BLE001 - retry next round
            log.warning("position check failed for %s: %s", row["filled_ref"], e)
            continue
        if state == "open":
            continue
        if db.resolve_naked_position(row["id"]):
            counted = (row.get("ts") or 0) >= counted_since
            if counted:
                risk_manager.record_fill_result(0.0, position_closed=True)
                freed += 1
            log.warning("POSITION RELEASED %s (%s, %s) - %s%s", row.get("game_key"),
                        row["filled_ref"], state, "slot freed" if counted else "older row",
                        f", open count now {risk_manager.open_position_count}" if counted else "")
    return freed


def _get_kalshi_order(order_id: str) -> dict | None:
    """One order's record (maker-mode reconciliation). Verified live: this
    lags a few seconds behind reality (a fresh order can 404), so callers
    use it only as a backstop, never as the primary fill signal. None if
    not found (yet)."""
    path = f"/trade-api/v2/portfolio/orders/{order_id}"
    resp = _http().get(f"{config.KALSHI_API_BASE}/portfolio/orders/{order_id}",
                        headers=kalshi_auth.auth_headers("GET", path), timeout=10)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json().get("order")


def _list_resting_kalshi_orders() -> list[dict]:
    """Every resting order on the account (maker-mode startup cleanup)."""
    out, cursor = [], None
    path = "/trade-api/v2/portfolio/orders"
    for _ in range(20):
        params = {"status": "resting", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        resp = _http().get(f"{config.KALSHI_API_BASE}/portfolio/orders", params=params,
                            headers=kalshi_auth.auth_headers("GET", path), timeout=10)
        resp.raise_for_status()
        data = resp.json()
        out += data.get("orders") or []
        cursor = data.get("cursor")
        if not cursor:
            break
    return out


def _build_polymarket_order_request(market_slug: str, side: str, price: float,
                                    size: float, count: int | None = None) -> dict:
    """
    Build the CreateOrderParams body `_place_polymarket_order` sends to
    `orders.create()` - pulled out as its own pure function (2026-09-16) so
    `bot/polymarket_preview_check.py` can feed the EXACT same payload into
    `orders.preview()` (evaluates a real order against the live matching
    engine without executing it - confirmed via the installed SDK source,
    see `_place_polymarket_order`'s docstring) to verify this construction
    is actually accepted by Polymarket before DRY_RUN is ever flipped off,
    without duplicating the construction logic a second time.

    side: 'long' (buy the away team) or 'short' (buy the home team) of the
    full-game winner market - matching mlb_ingest.py's own long=away/
    short=home convention. price/size: price = dollar cost of THIS side;
    size = dollars, converted to a whole share count here.
    """
    if side not in ("long", "short"):
        raise ValueError(f"side must be 'long' or 'short', got {side!r}")
    _validate_order_inputs(price, size)

    intent = "ORDER_INTENT_BUY_LONG" if side == "long" else "ORDER_INTENT_BUY_SHORT"
    quantity = int(count) if count is not None else max(1, round(size / price))
    if quantity < 1:
        raise ValueError(f"quantity must be >= 1, got {quantity}")
    # The price field is ALWAYS in LONG terms, even for SHORT intents
    # (confirmed live 2026-10-11: a SELL_SHORT at "0.99" filled as a buy of
    # long at 0.785; the order record says side=BUY). A BUY_SHORT is a sell of
    # long, so "pay at most P for the short" must be sent as long price 1 - P.
    # Before this fix, short legs sent P itself - i.e. "sell long at >= P" -
    # which capped the short cost at 1 - P: effectively no price protection.
    wire_price = price if side == "long" else round(1.0 - price, 4)
    return {
        "marketSlug": market_slug,
        "intent": intent,
        "type": "ORDER_TYPE_LIMIT",
        "price": {"value": f"{wire_price:.4f}", "currency": "USD"},
        "quantity": quantity,
        # Same reasoning as Kalshi's IOC choice above: an arb leg must not
        # rest in the book and fill later, alone, unnoticed - it either
        # fills now or the leg is a bust.
        "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
    }


def _short_price(px: float, intent: str | None) -> float:
    """Polymarket US reports BUY_SHORT fills as the LONG price (confirmed
    live 2026-10-11: a short bought at 0.035 came back avgPx 0.965,
    position cost 0.035). Convert to what the short side actually cost.
    SELL_SHORT is assumed to report the same way (not yet seen live)."""
    return round(1 - px, 4) if intent in ("ORDER_INTENT_BUY_SHORT",
                                          "ORDER_INTENT_SELL_SHORT") else px


def _parse_polymarket_fill(resp: dict, quantity: int, intent: str | None = None) -> dict:
    """Shared by `_place_polymarket_order`'s real response and (potentially)
    a preview response - both carry the same `executions`/`id` shape.

    WARNING (found live 2026-10-11): a real create() response can come back
    with "executions": [] for an order that DID fill - the authoritative
    record is orders.retrieve(id) (see _polymarket_fill_from_order)."""
    executions = resp.get("executions") or []
    filled_shares = sum(float(e["lastShares"]) for e in executions)
    if filled_shares >= quantity - 1e-9:
        status = "filled"
    elif filled_shares > 0:
        status = "partially_filled"
    else:
        status = "unfilled"
    fill_price = None
    if filled_shares > 0:
        notional = sum(float(e["lastShares"]) * float(e["lastPx"]["value"])
                       for e in executions if e.get("lastPx"))
        fill_price = _short_price(round(notional / filled_shares, 4), intent)

    return {
        "status": status,
        "fill_price": fill_price,
        "order_id": resp.get("id"),
        "requested_count": quantity,
        "fill_count": filled_shares,
        "raw": resp,
    }


_PM_TERMINAL_STATES = ("ORDER_STATE_FILLED", "ORDER_STATE_CANCELED", "ORDER_STATE_CANCELLED",
                       "ORDER_STATE_EXPIRED", "ORDER_STATE_REJECTED")


def _polymarket_fill_from_order(order: dict, quantity: int) -> dict | None:
    """Fill result from an orders.retrieve(id)["order"] record - the
    authoritative source. None while the order is still working."""
    state = order.get("state")
    leaves = order.get("leavesQuantity")
    if state not in _PM_TERMINAL_STATES and leaves not in (0, "0", 0.0):
        return None
    cum = float(order.get("cumQuantity") or 0)
    avg = (order.get("avgPx") or {}).get("value")
    price = _short_price(round(float(avg), 4), order.get("intent")) if cum > 0 and avg else None
    status = "filled" if cum >= quantity - 1e-9 else ("partially_filled" if cum > 0 else "unfilled")
    return {"status": status, "fill_price": price, "order_id": order.get("id"),
            "requested_count": quantity, "fill_count": cum, "raw": order}


def _place_polymarket_order(market_slug: str, side: str, price: float, size: float,
                            count: int | None = None):
    """
    Polymarket US. side: 'long' (buy the away team) or 'short' (buy the
    home team) of the full-game winner market - matching mlb_ingest.py's
    own long=away/short=home convention. price/size same contract as
    _place_kalshi_order (price = dollar cost of THIS side; size = dollars,
    converted to a whole share count here).

    Schema read directly from the installed `polymarket-us` SDK source
    (polymarket_us/resources/orders.py + types/orders.py) - genuine
    ground truth, not summarized docs. `PolymarketUS(key_id=...,
    secret_key=...)` is the exact client-construction pattern
    bot/polymarket_ws.py already uses successfully with these same
    POLYMARKET_US_KEY_ID/_SECRET_KEY credentials.

    `tif="TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"` for the same reason as the
    Kalshi side: an arb leg must not rest in the book and fill later,
    alone, unnoticed - it either fills now or the leg is a bust.

    **No idempotency key available here, unlike Kalshi**: `CreateOrderParams`
    (the installed SDK's own type, ground truth - see module docstring)
    has no client-supplied order-id field at all, so a retry-after-timeout
    on this leg specifically cannot be made safely idempotent at this
    layer - a real gap, not an oversight; noted rather than papered over.
    """
    body = _build_polymarket_order_request(market_slug, side, price, size, count=count)
    if config.PM_SYNC_EXECUTION:
        body["synchronousExecution"] = True

    client = _polymarket_client()
    try:
        resp = client.orders.create(body)
        result = _sync_final_result(resp, body["quantity"])
        if result is None:
            result = _parse_polymarket_fill(resp, body["quantity"], body["intent"])
        if result["status"] != "filled" and not result.get("final"):
            # The create() response's `executions` can be empty for an order
            # that filled (live 2026-10-11) - confirm from the order record.
            result = _confirm_polymarket_fill(client, resp.get("id"), body["quantity"], result)
    finally:
        _pm_release(client)
    return result


def _place_polymarket_resting(market_slug: str, side: str, price: float, count: int,
                              seconds: float) -> dict:
    """
    A Polymarket order that RESTS for `seconds` instead of IOC (2026-10-12,
    ARB_LEG_MODE "pm_rest"): Polymarket's cheap quote is usually gone by
    the time an IOC lands, but prices often flicker back within a second or
    two. Sent good-till-date (Polymarket itself expires it - verified live:
    an order with goodTillTime +4s read EXPIRED ~6s later - so it can't be
    left behind by a crash), then watched until it is terminal. Past the
    deadline it is canceled and re-read; if its state still can't be
    confirmed the result is "unknown" (the caller alerts, never guesses).
    """
    import datetime
    body = _build_polymarket_order_request(market_slug, side, price, price, count=count)
    gtt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds)
    body.update(tif="TIME_IN_FORCE_GOOD_TILL_DATE",
                goodTillTime=gtt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), synchronousExecution=True)
    client = _polymarket_client()
    try:
        resp = client.orders.create(body)
        oid = resp.get("id")
        rec = _sync_final_result(resp, count)
        if rec is not None:
            return rec
        deadline = time.time() + seconds + 1.5
        while time.time() < deadline:
            time.sleep(0.15)
            try:
                rec = _polymarket_fill_from_order(client.orders.retrieve(oid)["order"], count)
            except Exception:  # noqa: BLE001 - a fresh order can 404 briefly
                rec = None
            if rec is not None:
                return rec
        try:
            client.orders.cancel(oid, {"marketSlug": market_slug})
        except Exception as e:  # noqa: BLE001
            log.warning("cancel of resting Polymarket order %s failed: %s", oid, e)
        for _ in range(8):
            time.sleep(0.25)
            try:
                rec = _polymarket_fill_from_order(client.orders.retrieve(oid)["order"], count)
            except Exception:  # noqa: BLE001
                rec = None
            if rec is not None:
                return rec
        return {"status": "unknown", "fill_count": None, "fill_price": None, "order_id": oid}
    finally:
        _pm_release(client)


def _sync_final_result(resp: dict, quantity: int) -> dict | None:
    """With synchronousExecution (config.PM_SYNC_EXECUTION, 2026-10-12),
    create() returns the order's executions including the final one (live:
    EXECUTION_TYPE_NEW then EXECUTION_TYPE_EXPIRED, each carrying the order
    record). If the LAST execution's order is in a terminal state, that is
    the authoritative result - no retrieve() polling needed (which took
    0.3-1s because a fresh order 404s on retrieve). Otherwise None."""
    execs = resp.get("executions") or []
    if not execs:
        return None
    order = execs[-1].get("order") or {}
    if order.get("state") not in _PM_TERMINAL_STATES:
        return None
    rec = _polymarket_fill_from_order(order, quantity)
    if rec is not None:
        rec["final"] = True
        if not rec.get("fill_count"):
            # Diagnostic (2026-10-12): Polymarket misses with plenty of size
            # showing and a 5c cushion - record WHY the exchange ended it.
            last = execs[-1]
            detail = {k: v for k, v in order.items()
                      if k not in ("marketMetadata", "executions")}
            log.info("Polymarket order not filled: exec=%s detail=%s",
                     last.get("type"), json.dumps(detail, default=str)[:600])
    return rec


def _confirm_polymarket_fill(client, order_id, quantity: int, fallback: dict) -> dict:
    """Poll orders.retrieve(order_id) (~1s max) for the final state. If it
    can't be confirmed, return status "unknown" with fill_count None - the
    caller must treat that as UNKNOWN, never as 0 filled."""
    if order_id:
        for attempt in range(6):
            try:
                rec = _polymarket_fill_from_order(
                    client.orders.retrieve(order_id)["order"], quantity)
            except Exception as e:  # noqa: BLE001 - retried, then reported unknown
                log.warning("Polymarket order %s status check failed: %s", order_id, e)
                rec = None
            if rec is not None:
                return rec
            time.sleep(0.2)
    unknown = dict(fallback)
    unknown.update(status="unknown", fill_count=None, fill_price=None)
    return unknown


def _polymarket_client():
    """
    Shared credential-check + client construction for every Polymarket US
    order-side call (`_place_polymarket_order`, `_unwind_polymarket_
    position`) - pulled out 2026-09-16 when the unwind path needed the
    exact same construction a second time, rather than duplicating the
    credential-missing error message twice.
    """
    if not config.POLYMARKET_US_KEY_ID or not config.POLYMARKET_US_SECRET_KEY:
        raise RuntimeError(
            "Polymarket US order placement needs an Ed25519 key. Set "
            "POLYMARKET_US_KEY_ID and POLYMARKET_US_SECRET_KEY (from "
            "polymarket.us/developer).")
    from polymarket_us import PolymarketUS
    if config.KEEP_ALIVE_CONNECTIONS:
        global _PM_SHARED
        with _CONN_LOCK:
            if _PM_SHARED is None:
                _PM_SHARED = PolymarketUS(key_id=config.POLYMARKET_US_KEY_ID,
                                          secret_key=config.POLYMARKET_US_SECRET_KEY)
            return _PM_SHARED
    return PolymarketUS(key_id=config.POLYMARKET_US_KEY_ID,
                        secret_key=config.POLYMARKET_US_SECRET_KEY)


# Kept-open connections (2026-10-12). Measured live: a fresh connection per
# order costs ~0.29s (TLS handshake) vs ~0.10-0.15s on a warm one - on
# windows that mostly last < 0.5s, and Polymarket's cheap quote is usually
# gone before a fresh-connection order lands. One shared Kalshi session and
# one shared Polymarket client (both are safe to share across threads);
# `warm_connections()` is pinged periodically so they don't go idle.
_CONN_LOCK = threading.Lock()
_PM_SHARED = None
_KALSHI_SESSION = None


def _http():
    """Where Kalshi HTTP calls go: one shared keep-alive Session when
    config.KEEP_ALIVE_CONNECTIONS, else the plain `requests` module."""
    if not config.KEEP_ALIVE_CONNECTIONS:
        return requests
    global _KALSHI_SESSION
    with _CONN_LOCK:
        if _KALSHI_SESSION is None:
            _KALSHI_SESSION = requests.Session()
        return _KALSHI_SESSION


def _pm_release(client) -> None:
    """Close a Polymarket client unless it's the shared kept-open one."""
    if client is not _PM_SHARED:
        client.close()


def warm_connections() -> None:
    """Cheap authenticated reads on both venues so the kept-open connections
    stay warm (called every ~25s from live_detector). Best effort."""
    if not config.KEEP_ALIVE_CONNECTIONS:
        return
    path = "/trade-api/v2/portfolio/balance"
    try:
        _http().get(f"{config.KALSHI_API_BASE}/portfolio/balance",
                    headers=kalshi_auth.auth_headers("GET", path), timeout=10)
    except Exception as e:  # noqa: BLE001
        log.debug("kalshi warm-up failed: %s", e)
    try:
        _polymarket_client().account.balances()
    except Exception as e:  # noqa: BLE001
        log.debug("polymarket warm-up failed: %s", e)


# --------------------------------------------------------------------------
# Automated unwind (added 2026-09-16). Michael's original answer to "how
# should a leg failure be handled" was alert-only (see bot/db.py's
# naked_positions table / bot/naked_positions.py) - this does NOT replace
# that, it supplements it: the naked_positions row is still written first,
# unconditionally, exactly as before; these functions are the automated
# attempt to close it that Michael asked for on top, the same day. Both
# close via each venue's OWN purpose-built closing primitive (identified
# but left unused when the alert-only version was built), not by manually
# re-deriving an opposing order from scratch:
#   - Kalshi has no "close position" endpoint, but Create Order V2's
#     `reduce_only` flag (confirmed live via docs.kalshi.com) makes a
#     normal opposing order safe to use for this: the exchange itself
#     caps the fill at the actual held size, so an unwind can safely
#     request MORE than it thinks it needs without risking a self-
#     inflicted flip into a new naked position on the other side.
#   - Polymarket US has a dedicated `orders.close_position()` endpoint
#     (confirmed via the installed SDK's own type stubs) that needs only
#     a market slug - no side/size to get right at all.
# Both are priced/bounded to prioritize ACTUALLY CLOSING over getting a
# good price - the whole point of an unwind is eliminating naked exposure
# fast, matching this project's `TRADE_FRESHNESS_SECONDS`/`SWEEP_*`
# precedent of favoring certainty over optimism when real risk is on the
# line. Neither has been exercised against a live/demo fill yet (same
# "verify before DRY_RUN ever flips" status as order placement itself
# when it was first built) - there has never been a real naked position
# to unwind, since DRY_RUN being True means both legs of every real
# opportunity always "fill" via `_dry_run_order`, so a genuine leg
# failure literally cannot happen yet.
# --------------------------------------------------------------------------


def _unwind_kalshi_position(ticker: str, held_count: float,
                            reference_price: float, held_side: str = "yes") -> dict:
    """
    Close a Kalshi 'yes' position (the only side execute_matched_
    opportunity ever sends for the Kalshi leg) by selling it back via
    `_place_kalshi_order(ticker, "no", ..., reduce_only=True)` - side="no"
    is exactly "sell yes" in this function's own vocabulary (see its
    docstring), so no new order-construction path is needed, just a
    flipped side and an aggressive price.

    Prices off a FRESH `yes_bid` (not `reference_price`, the stale entry
    fill price) minus `config.UNWIND_KALSHI_SLIPPAGE_CENTS` worth of
    deliberate slippage, to maximize the chance an IOC sell actually
    crosses immediately - `reference_price` is only the fallback when a
    fresh quote can't be fetched at all (still better than not attempting
    a close). `held_count` should be the REAL fill_count from the entry
    order, not re-derived from dollars/price - the whole point of
    reduce_only is that over-requesting is safe, but the caller should
    still pass the true count, not a guess, whenever it's known.
    """
    if held_side == "no":
        return _unwind_kalshi_no_position(ticker, held_count, reference_price)
    try:
        fresh = kalshi_client.get_market(ticker)
        bid = fresh.get("yes_bid")
    except Exception as e:  # noqa: BLE001 - fall back to the stale price below
        log.error(
            "Unwind: could not fetch a fresh Kalshi quote for %s (%s) - "
            "pricing the close off the stale entry price instead.", ticker, e)
        bid = None

    def sell_yes(price, count):
        no_price = round(1 - price, 4)  # _place_kalshi_order's own price-of-"no" convention
        return _place_kalshi_order(ticker, "no", no_price, count * no_price,
                                   reduce_only=True, count=count)

    return _unwind_ladder(ticker, held_count, bid, reference_price, sell_yes)


def _unwind_ladder(ticker: str, held_count: float, bid, reference_price: float,
                   sell_one) -> dict:
    """
    Shared sell-back loop (2026-10-11). Found live: all three maker sell-
    backs that day missed because Kalshi's REST bid LAGS the WebSocket - it
    still showed the pre-move bid, so "bid - 5c" was ABOVE what we had just
    paid (bought 0.73, offered 0.76; 0.09 -> 0.12; 0.16 -> 0.20) and nothing
    crossed. Now: start from min(REST bid, entry price) - the market just
    moved against us, so the real bid is very likely <= entry - minus
    UNWIND_KALSHI_SLIPPAGE_CENTS, and if that doesn't fully fill, retry up to
    UNWIND_KALSHI_ATTEMPTS times in total, another slippage step lower each
    time. `sell_one(price, count)` places one reduce-only IOC sell in the
    HELD side's price terms and returns a result in those terms. Returns the
    combined result (fill_count summed, fill_price volume-weighted).
    """
    base = min(bid, reference_price) if bid is not None else reference_price
    step = config.UNWIND_KALSHI_SLIPPAGE_CENTS / 100.0
    remaining = max(1, int(round(held_count)))
    filled, notional, last = 0, 0.0, {}
    for attempt in range(1, max(1, config.UNWIND_KALSHI_ATTEMPTS) + 1):
        price = max(0.01, min(0.99, round(base - step * attempt, 2)))
        last = sell_one(price, remaining)
        got = int(float(last.get("fill_count") or 0) + 1e-9)
        if got > 0:
            filled += got
            notional += got * (last.get("fill_price") or price)
            remaining -= got
        if remaining <= 0:
            break
        log.warning("UNWIND %s attempt %d @ %.2f: %d still held - %s", ticker, attempt,
                    price, remaining, "retrying lower" if attempt < config.UNWIND_KALSHI_ATTEMPTS
                    else "giving up")
        if price <= 0.01:
            break
    out = dict(last)
    out["fill_count"] = filled
    out["fill_price"] = round(notional / filled, 4) if filled else None
    out["status"] = "filled" if remaining <= 0 else ("partial" if filled else "unfilled")
    return out


def _remaining_polymarket_position(positions_resp: dict, market_slug: str):
    """
    The real, confirmed remaining size in `market_slug` after a close
    attempt - `None` means "could not be determined", which the caller
    MUST treat as "not confirmed closed", never as "probably fine" (this
    project's core-risk discipline: fail closed, don't guess a naked
    position away). `positions_resp` is the raw `portfolio.positions()`
    response, queried with `{"market": market_slug}` so an EMPTY result is
    itself a real, positive signal (the filtered query found nothing left
    to report), not an absence of information.
    """
    positions = positions_resp.get("positions") or {}
    entry = positions.get(market_slug)
    if entry is None:
        for v in positions.values():
            meta = v.get("marketMetadata") or {}
            if meta.get("slug") == market_slug:
                entry = v
                break
    if entry is None:
        return 0.0
    try:
        return abs(float(entry.get("netPosition") or 0))
    except (TypeError, ValueError):
        return None


def _sell_polymarket_position(market_slug: str, held_side: str, held_count: float,
                              entry_price: float) -> dict:
    """
    Sell a held Polymarket position with explicit IOC SELL orders (2026-10-11).
    Found live: orders.close_position() on a SHORT holding placed its sell
    at 0.26 while the short bid was ~0.235 (it priced the slippage bound in
    the wrong direction), so it could never fill and a lead-lag Polymarket
    leg stayed naked. Here: sell `held_side` ('long'|'short'), priced from
    min(held-side bid, entry) minus UNWIND_KALSHI_SLIPPAGE_CENTS, up to
    UNWIND_KALSHI_ATTEMPTS tries one step lower each (same ladder as the
    Kalshi sell-back). A sell below the bid still fills AT the bid. Each try
    is confirmed via orders.retrieve; the end state via portfolio.positions.
    """
    bid = None
    try:
        bbo = polymarket_client.get_moneyline_bbo(market_slug)
        def _v(x):
            return float(x.get("value")) if isinstance(x, dict) else (float(x) if x is not None else None)
        md = bbo.get("marketData") or bbo
        best_bid, best_ask = _v(md.get("bestBid")), _v(md.get("bestAsk"))
        bid = best_bid if held_side == "long" else (1.0 - best_ask if best_ask is not None else None)
    except Exception as e:  # noqa: BLE001 - price off the entry instead
        log.error("Unwind: no fresh Polymarket quote for %s (%s) - pricing off entry.",
                  market_slug, e)
    base = min(bid, entry_price) if bid is not None else entry_price
    step = config.UNWIND_KALSHI_SLIPPAGE_CENTS / 100.0
    intent = "ORDER_INTENT_SELL_LONG" if held_side == "long" else "ORDER_INTENT_SELL_SHORT"
    remaining = max(1, int(round(held_count)))
    filled, notional, last = 0, 0.0, {}
    client = _polymarket_client()
    try:
        for attempt in range(1, max(1, config.UNWIND_KALSHI_ATTEMPTS) + 1):
            price = max(0.01, min(0.99, round(base - step * attempt, 3)))
            # price field is in LONG terms for short intents (see
            # _build_polymarket_order_request): selling the short at >= p is
            # buying long at <= 1 - p.
            wire = price if held_side == "long" else round(1.0 - price, 4)
            body = {"marketSlug": market_slug, "intent": intent, "type": "ORDER_TYPE_LIMIT",
                    "price": {"value": f"{wire:.4f}", "currency": "USD"},
                    "quantity": remaining, "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"}
            resp = client.orders.create(body)
            last = _parse_polymarket_fill(resp, remaining, intent)
            if last["status"] != "filled":
                last = _confirm_polymarket_fill(client, resp.get("id"), remaining, last)
            got = int(float(last.get("fill_count") or 0) + 1e-9)
            if got > 0:
                filled += got
                notional += got * (last.get("fill_price") or price)
                remaining -= got
            if remaining <= 0:
                break
            log.warning("UNWIND %s attempt %d @ %.3f: %d still held - %s", market_slug,
                        attempt, price, remaining,
                        "retrying lower" if attempt < config.UNWIND_KALSHI_ATTEMPTS else "giving up")
            if price <= 0.01:
                break
        positions_resp = client.portfolio.positions({"market": market_slug})
    finally:
        _pm_release(client)
    left = _remaining_polymarket_position(positions_resp, market_slug)
    status = ("filled" if left is not None and left < 1e-9
              else ("partially_filled" if filled else "unfilled"))
    return {"status": status, "fill_price": round(notional / filled, 4) if filled else None,
            "order_id": last.get("order_id"), "fill_count": filled, "remaining_position": left,
            "raw": last}


def _unwind_polymarket_position(market_slug: str) -> dict:
    """
    Close WHATEVER Polymarket US position exists on `market_slug` via the
    SDK's dedicated `orders.close_position()` - no side/size to specify at
    all (unlike Kalshi), so no risk of a size-computation bug here.
    `slippageTolerance` bounds how much worse than the current price the
    close is allowed to fill at (`config.UNWIND_POLYMARKET_SLIPPAGE_BIPS`,
    generous by design - certainty over price, same reasoning as Kalshi's
    unwind above) - built from a fresh bbo when available, omitted
    entirely (let the endpoint use its own default) if that fetch fails,
    since attempting the close at all matters more than bounding its price
    precisely.

    Verified independently, not just trusted from the close response's own
    `executions`: an immediate follow-up `portfolio.positions()` call
    (see `_remaining_polymarket_position`) confirms the position is
    ACTUALLY flat afterward - the same "check a second, independent
    source" discipline this project used to verify the real order-
    placement fill earlier (CLAUDE.md's balance-delta + positions-endpoint
    cross-check), not a new pattern invented just for this.
    """
    params: dict = {"marketSlug": market_slug}
    try:
        bbo = polymarket_client.get_moneyline_bbo(market_slug)
        current = bbo.get("longQuote")
        if isinstance(current, dict):
            current = current.get("value")
        if current is not None:
            params["slippageTolerance"] = {
                "currentPrice": {"value": f"{float(current):.4f}", "currency": "USD"},
                "bips": config.UNWIND_POLYMARKET_SLIPPAGE_BIPS,
            }
    except Exception as e:  # noqa: BLE001 - attempt the close without a bound rather than not at all
        log.error(
            "Unwind: could not fetch a fresh Polymarket US quote for %s "
            "(%s) - closing without a slippage bound.", market_slug, e)

    client = _polymarket_client()
    try:
        resp = client.orders.close_position(params)
        positions_resp = client.portfolio.positions({"market": market_slug})
    finally:
        _pm_release(client)

    executions = resp.get("executions") or []
    filled_shares = sum(float(e["lastShares"]) for e in executions)
    fill_price = None
    if filled_shares > 0:
        notional = sum(float(e["lastShares"]) * float(e["lastPx"]["value"])
                       for e in executions if e.get("lastPx"))
        fill_price = round(notional / filled_shares, 4)

    remaining = _remaining_polymarket_position(positions_resp, market_slug)
    if remaining is not None and abs(remaining) < 1e-9:
        status = "filled"
    elif filled_shares > 0:
        status = "partially_filled"
    else:
        status = "unfilled"

    return {
        "status": status,
        "fill_price": fill_price,
        "order_id": resp.get("id"),
        "fill_count": filled_shares,
        "remaining_position": remaining,
        "raw": {"close": resp, "positions": positions_resp},
    }


def _unwind_kalshi_no_position(ticker: str, held_count: float,
                               reference_price: float) -> dict:
    """
    Close a held Kalshi NO position (2026-10-10, when NO legs became
    tradeable). Kalshi nets YES and NO on one market, so selling NO is
    BUYING YES with reduce_only=True - the exchange caps the fill at what is
    actually held, so it can never flip the position into a YES holding.
    Priced off a FRESH no_bid minus UNWIND_KALSHI_SLIPPAGE_CENTS (certainty
    over price, same as the YES unwind): selling NO at q == buying YES at
    1 - q. Kalshi reports that fill as a YES price; it is converted back to
    the NO price actually realized so the caller's PnL math (exit - entry,
    in NO terms) stays correct.
    """
    try:
        bid = kalshi_client.get_market(ticker).get("no_bid")
    except Exception as e:  # noqa: BLE001 - fall back to the stale price below
        log.error(
            "Unwind: could not fetch a fresh Kalshi quote for %s (%s) - "
            "pricing the NO close off the stale entry price instead.", ticker, e)
        bid = None
    def sell_no(price, count):
        buy_yes = round(1 - price, 2)
        result = dict(_place_kalshi_order(ticker, "yes", buy_yes, count * buy_yes,
                                          reduce_only=True, count=count))
        yes_fill = result.get("fill_price")
        result["fill_price"] = round(1 - yes_fill, 4) if yes_fill is not None else None
        return result

    return _unwind_ladder(ticker, held_count, bid, reference_price, sell_no)


def _attempt_unwind(platform: str, ref: str, held_count: float,
                    reference_price: float, held_side: str = "yes") -> dict:
    """
    Dispatch to the right venue's close primitive - respects config.
    DRY_RUN the same way `send_leg` does inside execute_matched_
    opportunity, so this is a genuine no-op (never touches the network)
    whenever DRY_RUN is True, exactly like every other order-sending path
    in this module.
    """
    if config.DRY_RUN:
        log.info(
            "[DRY RUN] would attempt unwind: platform=%s ref=%s held=%.2f "
            "@ ~%.4f", platform, ref, held_count, reference_price)
        return {"status": "filled", "fill_price": reference_price,
               "fill_count": held_count}
    if platform == "kalshi":
        return _unwind_kalshi_position(ref, held_count, reference_price, held_side)
    if held_side in ("long", "short"):
        return _sell_polymarket_position(ref, held_side, held_count, reference_price)
    return _unwind_polymarket_position(ref)


def _resolve_via_unwind(row_id, *, platform: str, ref: str, held_count: float,
                        entry_price: float, risk_manager, pair: str,
                        held_side: str = "yes") -> None:
    """
    Attempt an automated close for a naked position that was JUST recorded
    (the `naked_positions` row already exists by the time this is called -
    see both call sites in execute_matched_opportunity below), then
    reconcile risk_manager and that DB row accordingly. Called from BOTH
    leg-failure branches - identical logic either way, only which
    platform/ref/held_count differ.

    Deliberately swallows every exception (an unwind attempt is best-
    effort on top of the alert that already exists - a failure here must
    never replace or suppress the LegFailure the caller raises right
    after this returns, the same reasoning `_record_naked_position`
    already documents for the DB write itself).
    """
    try:
        result = _attempt_unwind(platform, ref, held_count, entry_price, held_side)
    except Exception as e:  # noqa: BLE001 - see docstring
        log.error(
            "UNWIND FAILED for %s (%s %s): %s — still holding a naked "
            "position, see `python -m bot.naked_positions`.",
            pair, platform, ref, e)
        return

    if platform == "polymarket_us":
        remaining = result.get("remaining_position")
        fully_closed = remaining is not None and abs(remaining) < 1e-9
    else:
        fully_closed = result.get("status") == "filled"

    if not fully_closed:
        log.error(
            "UNWIND INCOMPLETE for %s: attempted to close %s %s but result "
            "was %r — still holding a naked (or partially naked) position, "
            "see `python -m bot.naked_positions`. Manual action needed.",
            pair, platform, ref, result.get("status"))
        return

    exit_price = result.get("fill_price")
    realized_pnl = (exit_price - entry_price) * held_count if exit_price is not None else 0.0
    log.warning(
        "UNWOUND %s: closed the %s %s position at ~%s (entry %.4f) - "
        "realized ~$%.2f from the round trip (usually a small loss - "
        "that's the cost of eliminating naked exposure, not a bug).",
        pair, platform, ref,
        f"{exit_price:.4f}" if exit_price is not None else "an unknown price",
        entry_price, realized_pnl)
    risk_manager.record_fill_result(realized_pnl, position_closed=True)

    if row_id is not None:
        try:
            db.resolve_naked_position(row_id)
        except Exception as e:  # noqa: BLE001 - best-effort, matches _record_naked_position
            log.error(
                "Could not mark naked position %s resolved in the DB (%s) "
                "- it IS closed for real, this only missed the DB update.",
                row_id, e)


def _dry_run_order(platform: str, market_id: str, side: str, price: float, size: float,
                   count: int | None = None):
    log.info(
        "[DRY RUN] would place order: platform=%s market=%s side=%s "
        "price=%.4f size=%.2f count=%s",
        platform, market_id, side, price, size, count,
    )
    out = {"status": "filled", "fill_price": price}
    if count is not None:
        out["fill_count"] = count
    return out


def _polymarket_us_ask(market_slug: str, want_away_team: bool) -> float | None:
    """Fresh ask for one side of a Polymarket US moneyline market."""
    bbo = polymarket_client.get_moneyline_bbo(market_slug)
    if bbo.get("state") and bbo["state"] != "MARKET_STATE_OPEN":
        return None
    quote = bbo.get("longQuote" if want_away_team else "shortQuote")
    if isinstance(quote, dict):
        quote = quote.get("value")
    try:
        return round(float(quote), 4)
    except (TypeError, ValueError):
        return None


def fast_path_blocking(flags, allow_disagreement: bool = False,
                       allow_kalshi_stale: bool = False) -> list:
    """Flags that block a real fast-path trade. DISAGREEMENT passes when
    allow_disagreement; Kalshi-side STALE QUOTE / STALE PRICE / THIN BOOK
    pass when allow_kalshi_stale (2026-10-11, Michael: "do it" - those
    checks were guarding a Kalshi book replica that turned out to carry
    ghost levels; with it fixed and matching REST 320/320, a quiet Kalshi
    quote is real resting liquidity, and an IOC that misses it costs
    nothing). Everything else - Polymarket-side staleness, rules drift,
    missing asks - still blocks."""
    out = []
    for f in flags:
        if allow_disagreement and f.startswith("DISAGREEMENT"):
            continue
        if (allow_kalshi_stale and f.startswith(("STALE QUOTE", "STALE PRICE", "THIN BOOK"))
                and "kalshi:" in f and "polymarket_us:" not in f):
            continue
        out.append(f)
    return out


def _log_attempt(rec: dict) -> None:
    """One line per real fast-path attempt to data/arb_attempts_<date>.jsonl
    (2026-10-12, Michael: "give me numbers of how much liquidity is in the
    bet itself"): the ask and resting size each venue showed when the order
    went out, the limits sent, and what filled. Best effort."""
    try:
        import json
        import os
        # next to the DB (tests point config.DB_PATH at a temp dir, so test
        # runs can never write into the live attempt log)
        folder = os.path.dirname(os.path.abspath(config.DB_PATH))
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, time.strftime("arb_attempts_%Y%m%d.jsonl")), "a") as f:
            f.write(json.dumps({"t": round(time.time(), 3), **rec}) + "\n")
    except Exception as e:  # noqa: BLE001
        log.debug("could not log attempt: %s", e)


def _retry_cap(other_px: float, fee_of, *, floor: float, kalshi_leg: bool, step: float,
               start: float):
    """Highest price for the leg still missing such that the PAIR (with the
    other leg already filled at other_px) still clears `floor` - never
    below `start` (the first try's limit). None if even `start` breaks it."""
    best = None
    c = 0.99
    while c >= start - 1e-9:
        x = round(c, 3)
        k, p = (x, other_px) if kalshi_leg else (other_px, x)
        if 1.0 - k - p - fee_of(k, p) >= floor - 1e-9:
            best = x
            break
        c -= step
    return best


def _parallel_one_pair(pair, risk_manager, row, fee_of, *, kalshi_ref, kalshi_side,
                       kalshi_limit, poly_ref, poly_side, poly_limit, liquidity=None):
    """
    Fast-path trade of exactly ONE contract pair (config.ARB_PARALLEL_LEGS).
    One contract keeps every sell-back exact.

    Leg order (config.ARB_LEG_MODE, 2026-10-12):
      - "parallel": both legs at once (Polymarket's quote was gone in the
        ~0.66s leg-in wait for Kalshi's confirmation).
      - "pm_first" (Michael: "try poly first"): Polymarket alone first -
        it is the leg that keeps missing, so a miss there costs nothing -
        then Kalshi, whose books are deep, only once Polymarket filled.
    Retries (Michael: "try fill it multiple times before sell the kalshi"):
    when exactly one leg filled, the missing leg is re-sent up to
    ARB_LEG_RETRIES times at the highest price that keeps the pair at or
    above ARB_RETRY_MIN_EDGE (default -1c: a pair at -1c still beats a
    sell-back, which costs 1-2c). Only if those all miss is the filled leg
    sold back. Any unknown state -> alert, no further orders.
    """
    from concurrent.futures import ThreadPoolExecutor

    leg_s = {}    # 2026-10-24: each venue's round trip on its first send

    def _timed(venue, fn, *a, **kw):
        t0 = time.time()
        try:
            return fn(*a, **kw)
        finally:
            leg_s.setdefault(venue, round(time.time() - t0, 3))

    def _k(limit):
        try:
            r = _timed("kalshi", _place_kalshi_order, kalshi_ref, kalshi_side, limit, limit,
                       count=1)
        except OrderRejected as e:
            log.warning("%s - Kalshi order refused, nothing placed: %s", pair, e)
            return 0, None
        return int(float(r.get("fill_count") or 0) + 1e-9), r.get("fill_price")

    def _p(limit):
        r = _timed("polymarket", _place_polymarket_order, poly_ref, poly_side, limit, limit,
                   count=1)
        if r.get("status") == "unknown":
            return None
        return int(float(r.get("fill_count") or 0) + 1e-9), r.get("fill_price")

    def _p_rest(limit):
        r = _timed("polymarket", _place_polymarket_resting, poly_ref, poly_side, limit, 1,
                   config.PM_REST_SECONDS)
        if r.get("status") == "unknown":
            return None
        return int(float(r.get("fill_count") or 0) + 1e-9), r.get("fill_price")

    def _safe(fn, *a, venue=""):
        try:
            return fn(*a)
        except Exception as e:  # noqa: BLE001 - unknown
            log.error("%s: %s send failed: %s", pair, venue, e)
            return None

    def naked(platform, ref, side, price, oplat, oref, oside, opx):
        nid = _record_naked_position(pair, filled_platform=platform, filled_ref=ref,
                                     filled_side=side, filled_price=price, size_per_leg=price,
                                     other_platform=oplat, other_ref=oref, other_side=oside,
                                     other_price_attempted=opx)
        risk_manager.record_fill_result(0.0, position_closed=False)
        return nid

    def unknown(ks, ps):
        log.error("LEG STATE UNKNOWN on %s (kalshi=%s, polymarket=%s) - no further orders. "
                  "CHECK BOTH POSITIONS MANUALLY.", pair, ks, ps)
        naked("kalshi", kalshi_ref, kalshi_side, kalshi_limit,
              "polymarket_us", poly_ref, poly_side, poly_limit)
        _resolve_arb_fill(row, "leg_unknown")
        raise LegFailure(f"leg state unknown for {pair}")

    mode = config.ARB_LEG_MODE
    if mode == "ab":   # A/B test: pick a leg order at random per attempt
        import random
        mode = random.choice([m.strip() for m in config.ARB_AB_MODES.split(",") if m.strip()])
    liq = dict(liquidity or {})
    quote_t = liq.pop("quote_t", None)
    log.info("Sending %s for %s: kalshi %s @ <=%.2f (ask %s, %s available) and polymarket_us "
             "%s @ <=%.3f (ask %s, %s available), x1",
             {"pm_first": "POLYMARKET FIRST", "pm_rest": "POLYMARKET RESTING FIRST",
              "k_rest": "KALSHI FIRST, then POLYMARKET RESTING"}.get(
                 mode, "BOTH legs at once"), pair,
             kalshi_side, kalshi_limit, liq.get("kalshi_ask"), liq.get("kalshi_size"),
             poly_side, poly_limit, liq.get("poly_ask"), liq.get("poly_size"))
    t_sent = time.time()
    if quote_t is not None:
        liq["quote_to_send_s"] = round(t_sent - quote_t, 3)
    retries = {"kalshi": 0, "polymarket": 0}
    if mode in ("pm_first", "pm_rest"):
        ps = _safe(_p_rest if mode == "pm_rest" else _p, poly_limit, venue="Polymarket")
        if ps is None:
            unknown(None, ps)
        ks = (0, None) if ps[0] < 1 else _safe(_k, kalshi_limit, venue="Kalshi")
    elif mode == "k_rest":
        # 2026-10-13, from the 41 real attempts of 10-12: Kalshi sent at once
        # filled 15/22, Kalshi sent after waiting on Polymarket 0/5; a resting
        # Polymarket order filled 4/11 vs 3/18 as IOC; and a Kalshi sell-back
        # costs 1-2c vs 15-32c for a Polymarket one. So: Kalshi IOC first (a
        # miss = no exposure), then Polymarket resting PM_REST_SECONDS.
        ks = _safe(_k, kalshi_limit, venue="Kalshi")
        if ks is None:
            unknown(ks, None)
        ps = (0, None) if ks[0] < 1 else _safe(_p_rest, poly_limit, venue="Polymarket")
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fk = pool.submit(_safe, _k, kalshi_limit, venue="Kalshi")
            fp = pool.submit(_safe, _p, poly_limit, venue="Polymarket")
            ks, ps = fk.result(), fp.result()
    if ks is None or ps is None:
        unknown(ks, ps)
    (k_got, k_px), (p_got, p_px) = ks, ps
    # Kalshi's reported price for a NO buy isn't proven to be in NO terms:
    # book the limit (worst case), same rule as the leg-in flow.
    k_book = lambda px, lim: lim if (kalshi_side == "no" or not px) else px  # noqa: E731

    floor = config.ARB_RETRY_MIN_EDGE
    if k_got >= 1 and p_got < 1:
        k_px = k_book(k_px, kalshi_limit)
        cap = _retry_cap(k_px, fee_of, floor=floor, kalshi_leg=False, step=0.005,
                         start=poly_limit)
        while cap is not None and retries["polymarket"] < config.ARB_LEG_RETRIES:
            retries["polymarket"] += 1
            log.warning("%s: Polymarket missed - retry %d @ <=%.3f before selling Kalshi back",
                        pair, retries["polymarket"], cap)
            ps = _safe(_p, cap, venue="Polymarket")
            if ps is None:
                unknown((k_got, k_px), None)
            p_got, p_px = ps
            if p_got >= 1:
                poly_limit = cap
                break
    elif p_got >= 1 and k_got < 1:     # any mode: retry Kalshi before selling Polymarket
        p_px = p_px or poly_limit
        cap = _retry_cap(p_px, fee_of, floor=floor, kalshi_leg=True, step=0.01,
                         start=kalshi_limit)
        while cap is not None and retries["kalshi"] < config.ARB_LEG_RETRIES:
            retries["kalshi"] += 1
            log.warning("%s: Kalshi missed - retry %d @ <=%.2f before selling Polymarket back",
                        pair, retries["kalshi"], cap)
            ks = _safe(_k, round(cap, 2), venue="Kalshi")
            if ks is None:
                unknown(None, (p_got, p_px))
            k_got, k_px = ks
            if k_got >= 1:
                kalshi_limit = round(cap, 2)
                break

    _log_attempt({"pair": pair, "mode": mode, "kalshi_ref": kalshi_ref,
                  "kalshi_side": kalshi_side, "kalshi_limit": kalshi_limit,
                  "poly_ref": poly_ref, "poly_side": poly_side, "poly_limit": poly_limit, **liq,
                  "kalshi_filled": k_got, "poly_filled": p_got, "kalshi_fill_px": k_px,
                  "poly_fill_px": p_px, "retries": retries, "leg_s": leg_s,
                  "seconds": round(time.time() - t_sent, 3)})
    k_px = k_book(k_px, kalshi_limit)
    p_px = p_px or poly_limit
    if k_got >= 1 and p_got >= 1:
        pnl = 1.0 - k_px - p_px - fee_of(k_px, p_px)
        log.info("Both legs filled for %s: 1 contract pair (retries %s). Est realized PnL: "
                 "$%.3f", pair, retries, pnl)
        risk_manager.record_pnl(pnl)
        _resolve_arb_fill(row, "complete", pnl)
        return {"status": "complete", "pnl": pnl, "contracts": 1}
    if k_got < 1 and p_got < 1:
        log.warning("Neither leg filled for %s - no exposure (retry allowed).", pair)
        try:
            db.release_arb_fill_after_miss(row)
            risk_manager.unmark_executed(pair)
        except Exception as e:  # noqa: BLE001
            log.error("Could not release %s for retry (%s) - it stays locked.", pair, e)
            _resolve_arb_fill(row, "unfilled")
        return None
    if k_got >= 1:
        log.error("LEG FAILURE on %s: only Kalshi filled (after %d Polymarket retries) - "
                  "selling it back.", pair, retries["polymarket"])
        nid = naked("kalshi", kalshi_ref, kalshi_side, k_px, "polymarket_us", poly_ref,
                    poly_side, poly_limit)
        _resolve_arb_fill(row, "naked_kalshi")
        _resolve_via_unwind(nid, platform="kalshi", ref=kalshi_ref, held_count=1,
                            entry_price=k_px, risk_manager=risk_manager, pair=pair,
                            held_side=kalshi_side)
        raise LegFailure(f"only kalshi filled for {pair}")
    log.error("LEG FAILURE on %s: only Polymarket filled (after %d Kalshi retries) - "
              "selling it back.", pair, retries["kalshi"])
    nid = naked("polymarket_us", poly_ref, poly_side, p_px, "kalshi", kalshi_ref,
                kalshi_side, kalshi_limit)
    _resolve_arb_fill(row, "naked_polymarket")
    _resolve_via_unwind(nid, platform="polymarket_us", ref=poly_ref, held_count=1,
                        entry_price=p_px, risk_manager=risk_manager, pair=pair,
                        held_side=poly_side)
    raise LegFailure(f"only polymarket filled for {pair}")


def execute_matched_opportunity(matched, opportunity: dict, risk_manager,
                                trade_size_dollars: float, source: str = "main",
                                fee_fn=None, allow_disagreement: bool = False,
                                allow_kalshi_stale: bool = False,
                                live_quotes=None, leg_map: dict | None = None):
    """
    `matched` is a bot.mlb_matcher.MatchedGame, `opportunity` one dict from
    arb_scanner.check_matched_game(). `source` distinguishes which process
    called this - 'main' (bot.main's REST-poll loop, the default) or
    'live_detector' (the WebSocket fast path, wired 2026-09-22, Michael:
    "wire to the fast path") - recorded on the arb_fills row purely for
    reporting, doesn't change any decision here.

    recheck both contracts -> send both legs -> handle leg failure. Refuses
    outright to touch a flagged match.

    CROSS-PROCESS DEDUP (added 2026-09-22 alongside the live_detector
    wiring above): bot.main and bot.live_detector now BOTH call this
    function independently, each with its own in-memory RiskManager - so
    risk_manager.has_executed(pair) alone (in-memory, per-process) can no
    longer prevent the SAME real game from being executed twice by the
    two different processes. db.has_arb_fill_attempt(pair) is the shared,
    durable check that closes this - see bot/db.py's arb_fills SCHEMA
    comment for the real double-execution risk this fixes (the exact same
    class of bug already found and fixed once for bot.ev_main/
    bot.ev_live's independent +EV fills).
    """
    pair = matched.game_key

    # fee_fn (added 2026-10-09, when CFB moneyline got real execution): the
    # fresh-recheck fee estimate MUST use the traded sport's own Kalshi fee
    # - CFB's Kalshi coefficient is double MLB's (0.07 vs 0.035), so
    # rechecking a CFB trade with MLB fees would understate costs and could
    # send a trade that loses after fees. Default stays MLB (bot/main.py).
    #
    # allow_disagreement (Michael approved 2026-10-09): a DISAGREEMENT flag
    # fires whenever the two venues' asks are >~5c apart - but a real arb
    # almost REQUIRES that gap, so the strict "any flag blocks" rule let
    # through only 5 of 3,120 live windows in a ~23h sample. CLAUDE.md
    # already says DISAGREEMENT "is not a dismissal". Only the WebSocket
    # fast path passes True, because only it also runs the per-tick
    # hazard checks (STALE QUOTE / STALE PRICE / THIN BOOK) that guard the
    # actual stale-quote pick-off risk DISAGREEMENT stood in for - every
    # flag OTHER than DISAGREEMENT (those, rules drift, missing asks, ...)
    # still blocks. bot/main.py's REST path keeps the strict rule.
    blocking = fast_path_blocking(matched.flags, allow_disagreement, allow_kalshi_stale)
    if blocking:
        log.warning(
            "Not executing %s — match is flagged, treat as un-hedged: %s",
            pair, " | ".join(blocking))
        return None
    if matched.flags:
        log.warning("Executing %s despite fast-path-allowed flags: %s",
                    pair, " | ".join(matched.flags))

    # Clean-miss retry policy (2026-10-10): an attempt whose Kalshi leg
    # filled nothing is archived by release_arb_fill_after_miss(), so the
    # checks below only lock a game out for real fills/unknown states;
    # these two cap how often a game may be retried after misses.
    misses, last_miss = db.arb_miss_stats(pair)
    if misses >= config.ARB_MAX_ATTEMPTS_PER_GAME:
        log.debug("%s: %d clean misses already - attempt cap reached.", pair, misses)
        return None
    if last_miss is not None and time.time() - last_miss < config.ARB_RETRY_COOLDOWN_S:
        log.debug("%s: last clean miss %.0fs ago - in retry cooldown.",
                  pair, time.time() - last_miss)
        return None

    if risk_manager.has_executed(pair) or db.has_arb_fill_attempt(pair):
        log.info(
            "Already attempted %s (this process or another) — refusing to "
            "open a second position on the same underlying game (a "
            "persistent multi-cycle opportunity would otherwise stack "
            "repeated positions on one game instead of diversifying "
            "across MAX_CONCURRENT_POSITIONS different games).", pair)
        risk_manager.mark_executed(pair)  # sync this process's own cache too
        return None

    allowed, reason = risk_manager.can_trade(trade_size_dollars)
    if not allowed:
        log.warning("Trade blocked by risk manager: %s", reason)
        return None

    team_kalshi = opportunity["leg_1"].split(":", 1)[1]
    team_poly = opportunity["leg_2"].split(":", 1)[1]
    kalshi_ref = opportunity["leg_1_ref"]
    poly_ref = opportunity["leg_2_ref"]

    # leg_map (2026-10-10, Michael: "expand to more markets"): for families
    # beyond moneyline, WHICH Kalshi contract side (yes/no) and WHICH
    # Polymarket physical side (long/short) a combo leg trades is not
    # guessable from names - the fast path derives it empirically from the
    # live object's own streaming code (live_detector.derive_exec_map) and
    # passes it here. Its refs must equal the combo's own refs (a mismatch
    # is a bug, never traded through). Only Kalshi "yes" legs are traded
    # for now: the sell-back logic (_unwind_kalshi_position) and fill-price
    # bookkeeping assume a held YES position.
    if leg_map is not None:
        if (leg_map.get("kalshi_ref") != kalshi_ref
                or leg_map.get("poly_ref") != poly_ref
                or leg_map.get("poly_side") not in ("long", "short")
                or leg_map.get("kalshi_side") not in ("yes", "no")):
            log.error("Leg map for %s disagrees with the combo (%s vs %s/%s) - "
                      "refusing.", pair, leg_map, kalshi_ref, poly_ref)
            return None
    # Which Kalshi contract the leg buys. NO legs trade since 2026-10-10: a NO
    # buy is _place_kalshi_order(side="no") (a YES sell at 1 - price, Kalshi's
    # own encoding) and its sell-back is _unwind_kalshi_no_position().
    kalshi_side = leg_map["kalshi_side"] if leg_map is not None else "yes"
    # Prefer the side's own ingest-time label over a team-name comparison
    # (the tennis long/short swap bug, 2026-10-09, came from assuming an
    # orientation instead of reading it); fall back for records without one.
    poly_source = getattr((getattr(matched.polymarket, "sides", None) or {}).get(team_poly),
                          "price_source", None)
    if leg_map is not None:
        poly_side = leg_map["poly_side"]
    elif poly_source == "pmus_long_quote":
        poly_side = "long"
    elif poly_source == "pmus_short_quote":
        poly_side = "short"
    else:
        poly_side = "long" if team_poly == matched.polymarket.away else "short"

    # --- Step 1: fresh prices for the two specific contracts ---
    # live_quotes (added 2026-10-10, Michael: "use the websocket to find
    # price"): the WebSocket fast path passes a callable that reads both
    # legs' CURRENT top-of-book ask AND size straight from the live WS
    # books - fresher than any REST call, not rate-limited (the REST
    # recheck was blocked by Polymarket's Cloudflare "Access denied" page
    # on 74 of 85 attempts on 2026-10-10), and it supplies the top-of-book
    # SIZE the sizing below needs. Without it (bot/main.py), the REST
    # recheck is used as before, with no size information.
    kalshi_size = poly_size = None
    q = {}
    if live_quotes is not None:
        try:
            q = live_quotes()
            q.setdefault("quote_t", time.time())
        except Exception as e:  # noqa: BLE001 - never send on a bad read
            log.error("Live quote read failed for %s: %s", pair, e)
            return None
        fresh_kalshi_ask, kalshi_size = q.get("kalshi_ask"), q.get("kalshi_size")
        fresh_poly_ask, poly_size = q.get("poly_ask"), q.get("poly_size")
        if kalshi_size is None or poly_size is None:
            log.info("Live book size unknown for %s - not sending blind.", pair)
            return None
        if polymarket_slug_held(poly_ref):
            log.info("Skipping %s: the account already holds a Polymarket position on %s "
                     "(a bot leg would net into it).", pair, poly_ref)
            return None
        if q.get("poly_state") not in (None, "MARKET_STATE_OPEN"):
            log.info("Polymarket market for %s is %s, not open - not sending.",
                     pair, q.get("poly_state"))
            return None
    else:
        try:
            fresh_kalshi_ask = kalshi_client.get_market(kalshi_ref)[
                "no_ask" if kalshi_side == "no" else "yes_ask"]
            fresh_poly_ask = _polymarket_us_ask(poly_ref, poly_side == "long")
        except Exception as e:  # noqa: BLE001 - network layer, log and bail
            log.error("Recheck fetch failed for %s: %s", pair, e)
            return None

    if fresh_kalshi_ask is None or fresh_poly_ask is None:
        log.info("No live ask on recheck for %s — skipping.", pair)
        return None

    from . import arb_scanner
    combined = fresh_kalshi_ask + fresh_poly_ask
    fees = (fee_fn or arb_scanner.compute_mlb_fees)(fresh_kalshi_ask, fresh_poly_ask)
    net_edge = 1.0 - combined - fees
    if net_edge <= config.MIN_ARB_EDGE:
        log.info("Opportunity for %s gone on recheck (net edge %.3f) — skipping.",
                 pair, net_edge)
        return None

    # --- Limit prices: quoted ask + a bounded slippage budget ---
    # (2026-10-10) Highest slippage s (in 1c steps, <= ARB_MAX_SLIPPAGE_CENTS)
    # for which the trade STILL clears MIN_ARB_EDGE if BOTH legs fill at
    # ask + s. s = 0 (exactly the old behavior) when even 1c would break it.
    fee_of = fee_fn or arb_scanner.compute_mlb_fees
    # (2026-10-12) Separate budgets per leg. Live: Kalshi filled 12/14
    # attempts, Polymarket 1/14 - its cheap quote is pulled first - so the
    # budget goes to Polymarket first (most Polymarket slippage, then most
    # Kalshi slippage) as long as BOTH limits together still clear
    # MIN_ARB_EDGE. With both budgets equal to ARB_MAX_SLIPPAGE_CENTS this
    # still picks the old equal step whenever that step clears the edge.
    k_budget = (config.ARB_KALSHI_SLIPPAGE_CENTS if config.ARB_KALSHI_SLIPPAGE_CENTS is not None
                else config.ARB_MAX_SLIPPAGE_CENTS)
    p_budget = (config.ARB_POLY_SLIPPAGE_CENTS if config.ARB_POLY_SLIPPAGE_CENTS is not None
                else config.ARB_MAX_SLIPPAGE_CENTS)
    k_slip = p_slip = 0.0
    for pc in range(max(0, p_budget), -1, -1):
        found = False
        for kc in range(max(0, k_budget), -1, -1):
            kl = min(0.99, fresh_kalshi_ask + kc / 100.0)
            pl = min(0.99, fresh_poly_ask + pc / 100.0)
            if 1.0 - kl - pl - fee_of(kl, pl) > config.MIN_ARB_EDGE:
                k_slip, p_slip, found = kc / 100.0, pc / 100.0, True
                break
        if found:
            break
    slip = max(k_slip, p_slip)
    kalshi_limit = round(min(0.99, fresh_kalshi_ask + k_slip), 2)   # Kalshi: 1c ticks
    poly_limit = round(min(0.99, fresh_poly_ask + p_slip), 4)
    combined = kalshi_limit + poly_limit   # size against the WORST case

    # --- Sizing: the SAME contract count on both legs ---
    # REAL BUG fixed 2026-10-10, before any real CFB order was sent: this
    # used to send trade_size/2 DOLLARS per leg, i.e. UNEQUAL contract
    # counts whenever the two prices differ (Kalshi 0.14 + Polymarket 0.745:
    # $5 -> 36 vs 7 contracts - a lopsided bet, not a hedge). An arb pays
    # $1 per contract PAIR, so both legs must hold the same count N. N is
    # the most pairs trade_size_dollars buys at the combined price, capped
    # by the top-of-book size on each leg when known (so a fill-or-cancel
    # order at that price can actually fill in full).
    n = int(trade_size_dollars // combined)
    if config.ARB_MAX_CONTRACTS > 0:          # testing cap (Michael: small contracts)
        n = min(n, config.ARB_MAX_CONTRACTS)
    for avail in (kalshi_size, poly_size):
        if avail is not None:
            n = min(n, int(avail))
    if n < 1:
        log.info("Not enough size/budget for even 1 contract pair on %s "
                 "(combined %.3f, sizes %s/%s) — skipping.",
                 pair, combined, kalshi_size, poly_size)
        return None

    # Committing to a real send attempt from here on - mark it BEFORE
    # sending, unconditionally, so even a leg failure or an exception
    # below still blocks this game_key from being retried (see
    # RiskManager.executed_game_keys). db.record_arb_fill_attempt() is the
    # ATOMIC cross-process version of that guarantee - a None return means
    # another process won the race and this attempt must abort.
    risk_manager.mark_executed(pair)
    arb_fill_row_id = db.record_arb_fill_attempt(
        pair, source, kalshi_ref, poly_ref, fresh_kalshi_ask, fresh_poly_ask,
        round(n * combined, 2))
    if arb_fill_row_id is None:
        log.info(
            "Lost the cross-process race for %s to another process's "
            "execute_matched_opportunity() call - not sending.", pair)
        return None

    def send_leg(platform, ref, side, price, count):
        if config.DRY_RUN:
            return _dry_run_order(platform, pair, side, price, count * price, count=count)
        if platform == "kalshi":
            return _place_kalshi_order(ref, side, price, count * price, count=count)
        return _place_polymarket_order(ref, side, price, count * price, count=count)

    def filled_count(result):
        """Whole contracts filled, or None if the venue claims a fill but
        gives no usable count (state unknown - never read that as 0)."""
        if not result:
            return 0
        raw = result.get("fill_count")
        if raw is None:
            return None if result.get("status") in ("filled", "partially_filled", "unknown") else 0
        try:
            return int(float(raw) + 1e-9)
        except (TypeError, ValueError):
            return None

    if config.ARB_PARALLEL_LEGS and n == 1 and not config.DRY_RUN:
        return _parallel_one_pair(
            pair, risk_manager, arb_fill_row_id, fee_of,
            kalshi_ref=kalshi_ref, kalshi_side=kalshi_side, kalshi_limit=kalshi_limit,
            poly_ref=poly_ref, poly_side=poly_side, poly_limit=poly_limit,
            liquidity={"kalshi_ask": fresh_kalshi_ask, "kalshi_size": kalshi_size,
                       "poly_ask": fresh_poly_ask, "poly_size": poly_size,
                       **{k: q[k] for k in ("poly_state", "poly_age_s", "poly_exchange_age_s",
                                            "quote_t") if k in q}})

    # --- Step 2: leg in - Kalshi first, then Polymarket for EXACTLY what
    # Kalshi filled (2026-10-10). The old flow sent both legs blind and
    # could leave either venue naked; now Polymarket is only ever sent
    # once a real Kalshi fill exists, and only for that many contracts. ---
    log.info("Sending kalshi leg for %s (DRY_RUN=%s): %s x%d limit %.4f "
             "(ask %.4f + %.0fc slippage budget; then polymarket_us %s/%s limit "
             "%.4f; prices from %s)",
             pair, config.DRY_RUN, team_kalshi, n, kalshi_limit, fresh_kalshi_ask,
             slip * 100, team_poly, poly_side, poly_limit,
             "websocket" if live_quotes else "rest")
    try:
        leg_1_result = send_leg("kalshi", kalshi_ref, kalshi_side, kalshi_limit, n)
    except OrderRejected as e:
        log.warning("%s - nothing placed, no exposure: %s", pair, e)
        leg_1_result = {"status": "unfilled", "fill_count": 0.0, "fill_price": None}
    except Exception as e:  # noqa: BLE001 - outcome unknown: alert, never send leg 2
        log.error(
            "SEND FAILED for kalshi leg of %s - the order may or may not "
            "have actually gone through (e.g. a timeout after Kalshi "
            "already processed it) - NOT sending Polymarket. CHECK "
            "MANUALLY: %s", pair, e)
        _record_naked_position(
            pair, filled_platform="kalshi", filled_ref=kalshi_ref,
            filled_side=kalshi_side, filled_price=fresh_kalshi_ask,
            size_per_leg=n * fresh_kalshi_ask, other_platform="polymarket_us",
            other_ref=poly_ref, other_side=poly_side,
            other_price_attempted=fresh_poly_ask)
        risk_manager.record_fill_result(0.0, position_closed=False)
        _resolve_arb_fill(arb_fill_row_id, "kalshi_send_error")
        raise LegFailure(f"kalshi leg send error for {pair} - state unknown")

    k_filled = filled_count(leg_1_result)
    if k_filled is None:
        log.error(
            "Kalshi leg for %s reports a fill but no usable fill_count - "
            "state unknown, NOT sending Polymarket and NOT guessing a size "
            "to unwind. CHECK MANUALLY (`python -m bot.naked_positions`).", pair)
        _record_naked_position(
            pair, filled_platform="kalshi", filled_ref=kalshi_ref,
            filled_side=kalshi_side, filled_price=leg_1_result.get("fill_price") or fresh_kalshi_ask,
            size_per_leg=n * fresh_kalshi_ask, other_platform="polymarket_us",
            other_ref=poly_ref, other_side=poly_side,
            other_price_attempted=fresh_poly_ask)
        risk_manager.record_fill_result(0.0, position_closed=False)
        _resolve_arb_fill(arb_fill_row_id, "naked_kalshi")
        raise LegFailure(f"kalshi fill count unknown for {pair}")
    if k_filled < 1:
        log.warning("Kalshi leg did not fill for %s - nothing sent to "
                    "Polymarket, no exposure (retry allowed after %.0fs, "
                    "attempt %d of max %d).", pair, config.ARB_RETRY_COOLDOWN_S,
                    misses + 1, config.ARB_MAX_ATTEMPTS_PER_GAME)
        # No position was opened, so this game may be tried again later -
        # archive the attempt (frees the UNIQUE game_key) and clear this
        # process's in-memory lock. Best-effort: if the DB write fails the
        # game simply stays locked, the conservative outcome.
        try:
            db.release_arb_fill_after_miss(arb_fill_row_id)
            risk_manager.unmark_executed(pair)
        except Exception as e:  # noqa: BLE001
            log.error("Could not release %s for retry (%s) - it stays locked.", pair, e)
            _resolve_arb_fill(arb_fill_row_id, "unfilled")
        return None
    k_price = leg_1_result.get("fill_price") or kalshi_limit   # worst case if unreported
    if kalshi_side == "no":
        # The fill price Kalshi reports for a NO buy (sent as a YES sell) is
        # not proven to be in NO terms - book the limit, the worst case.
        k_price = kalshi_limit

    try:
        leg_2_result = send_leg("polymarket_us", poly_ref, poly_side, poly_limit, k_filled)
    except Exception as e:  # noqa: BLE001 - outcome unknown, handled below
        log.error(
            "SEND FAILED for polymarket_us leg of %s - the order may or "
            "may not have actually gone through - CHECK MANUALLY: %s", pair, e)
        leg_2_result = {"status": "unknown", "fill_count": None}
    p_count = filled_count(leg_2_result)
    if p_count is None:
        # 2026-10-11: Polymarket's fill state could not be confirmed. Selling
        # the Kalshi side back here (the old behavior) is WRONG if the
        # Polymarket order actually filled - that would leave BOTH an
        # unhedged Polymarket position and no Kalshi hedge. Stop and alert;
        # a human checks both positions.
        log.error(
            "LEG STATE UNKNOWN on %s: kalshi %s filled %d, polymarket_us fill "
            "could not be confirmed - NOT selling Kalshi back. CHECK BOTH "
            "POSITIONS MANUALLY (`python -m bot.naked_positions`).",
            pair, team_kalshi, k_filled)
        _record_naked_position(
            pair, filled_platform="kalshi", filled_ref=kalshi_ref,
            filled_side=kalshi_side, filled_price=k_price,
            size_per_leg=k_filled * k_price, other_platform="polymarket_us",
            other_ref=poly_ref, other_side=poly_side,
            other_price_attempted=fresh_poly_ask)
        risk_manager.record_fill_result(0.0, position_closed=False)
        _resolve_arb_fill(arb_fill_row_id, "polymarket_unknown")
        raise LegFailure(f"polymarket_us fill state unknown for {pair}")
    p_filled = min(p_count, k_filled)

    # --- Step 3: reconcile ---
    if p_filled == k_filled:
        # Book the ACTUAL fill prices (anything from the quoted ask up to the
        # slippage-budget limit), not the quote.
        p_price = (leg_2_result or {}).get("fill_price") or poly_limit
        realized_pnl = k_filled * (1.0 - k_price - p_price - fee_of(k_price, p_price))
        log.info("Both legs filled for %s: %d contract pairs. Est realized "
                 "PnL: $%.2f", pair, k_filled, realized_pnl)
        risk_manager.record_pnl(realized_pnl)
        _resolve_arb_fill(arb_fill_row_id, "complete", realized_pnl)
        return {"status": "complete", "pnl": realized_pnl, "contracts": k_filled}

    excess = k_filled - p_filled
    log.error(
        "LEG FAILURE on %s: kalshi %s filled %d, polymarket_us %s filled %d. "
        "%d kalshi contract(s) are naked, not hedged - recording and "
        "selling exactly that excess back (the %d hedged pair(s) stay).",
        pair, team_kalshi, k_filled, team_poly, p_filled, excess, p_filled)
    row_id = _record_naked_position(
        pair, filled_platform="kalshi", filled_ref=kalshi_ref,
        filled_side=kalshi_side, filled_price=k_price,
        size_per_leg=excess * k_price, other_platform="polymarket_us",
        other_ref=poly_ref, other_side=poly_side,
        other_price_attempted=fresh_poly_ask)
    risk_manager.record_fill_result(0.0, position_closed=False)
    _resolve_arb_fill(arb_fill_row_id, "naked_kalshi")
    _resolve_via_unwind(
        row_id, platform="kalshi", ref=kalshi_ref, held_count=excess,
        entry_price=k_price, risk_manager=risk_manager, pair=pair,
        held_side=kalshi_side)
    raise LegFailure(f"polymarket_us leg filled {p_filled}/{k_filled} for {pair}")


def execute_leadlag(sig: dict, risk_manager, fee_fn) -> dict:
    """
    Real lead-lag trade (2026-10-11, bot/leadlag.py; Michael: "allow the
    real-order lead-lag code"). 1 contract on each venue, BOTH legs sent AT
    THE SAME TIME (first version sent Polymarket, waited for its fill, then
    Kalshi: Polymarket's confirmation took 1.0-1.5s live - its create()
    response usually has no executions and the order 404s on retrieve for a
    moment - so the Kalshi leg landed 1.5s late and missed 3/3).
    Reconcile: both filled -> locked pair; exactly one filled -> sell that
    one back (Kalshi: reduce-only ladder; Polymarket: explicit SELL ladder);
    neither -> nothing; any UNKNOWN state -> alert and no further orders.
    1 contract keeps every sell-back exact.
    sig: gk, kn/pn, k_ref/k_kind, p_ref/p_kind, k_lim/p_lim.
    """
    from concurrent.futures import ThreadPoolExecutor
    gk = sig["gk"]
    pair = f"LEADLAG {gk}"
    if polymarket_slug_held(sig["p_ref"]):
        log.info("%s skipped: the account already holds a Polymarket position there", pair)
        return {"status": "skipped_held"}
    row = db.record_arb_fill_attempt(f"{gk}#ll{int(time.time() * 1000)}", "leadlag",
                                     sig["k_ref"], sig["p_ref"], sig["k_lim"], sig["p_lim"],
                                     round(sig["k_lim"] + sig["p_lim"], 2))
    log.warning("%s: sending BOTH legs x1 at once - Polymarket %s (%s) @ <=%.3f and Kalshi "
                "%s (%s) @ <=%.2f", pair, sig["pn"], sig["p_kind"], sig["p_lim"], sig["kn"],
                sig["k_kind"], sig["k_lim"])

    def _pm():
        r = _place_polymarket_order(sig["p_ref"], sig["p_kind"], sig["p_lim"], sig["p_lim"],
                                    count=1)
        return None if r.get("status") == "unknown" else (
            int(float(r.get("fill_count") or 0) + 1e-9), r.get("fill_price"))

    def _k():
        try:
            r = _place_kalshi_order(sig["k_ref"], sig["k_kind"], sig["k_lim"], sig["k_lim"],
                                    count=1)
        except OrderRejected as e:
            log.warning("%s - Kalshi order refused, nothing placed: %s", pair, e)
            return 0, None
        return int(float(r.get("fill_count") or 0) + 1e-9), r.get("fill_price")

    with ThreadPoolExecutor(max_workers=2) as pool:
        fp, fk = pool.submit(_pm), pool.submit(_k)
        try:
            pm = fp.result()
        except Exception as e:  # noqa: BLE001 - unknown
            log.error("%s: Polymarket send failed: %s", pair, e)
            pm = None
        try:
            ks = fk.result()
        except Exception as e:  # noqa: BLE001 - unknown
            log.error("%s: Kalshi send failed: %s", pair, e)
            ks = None

    def naked(platform, ref, side, price, other_platform, other_ref, other_side, other_px, status):
        nid = _record_naked_position(
            gk, filled_platform=platform, filled_ref=ref, filled_side=side, filled_price=price,
            size_per_leg=price, other_platform=other_platform, other_ref=other_ref,
            other_side=other_side, other_price_attempted=other_px)
        risk_manager.record_fill_result(0.0, position_closed=False)
        _resolve_arb_fill(row, status)
        return nid

    if pm is None or ks is None:
        log.error("%s: leg state UNKNOWN (polymarket=%s, kalshi=%s) - no further orders. "
                  "CHECK BOTH POSITIONS MANUALLY.", pair, pm, ks)
        naked("polymarket_us", sig["p_ref"], sig["p_kind"], sig["p_lim"],
              "kalshi", sig["k_ref"], sig["k_kind"], sig["k_lim"], "leg_unknown")
        if ks is not None and ks[0] >= 1:          # a known Kalshi fill: alert it too
            _record_naked_position(
                gk, filled_platform="kalshi", filled_ref=sig["k_ref"], filled_side=sig["k_kind"],
                filled_price=ks[1] or sig["k_lim"], size_per_leg=sig["k_lim"],
                other_platform="polymarket_us", other_ref=sig["p_ref"],
                other_side=sig["p_kind"], other_price_attempted=sig["p_lim"])
        return {"status": "leg_unknown"}
    (p_got, p_fill), (k_got, k_fill) = pm, ks
    p_fill = p_fill or sig["p_lim"]
    # A Kalshi NO buy is reported as a YES sell at the YES price (live
    # 2026-10-12: NO bought for 0.73 came back as 0.27, so a -$0.03 sell-back
    # was booked as +$0.43). Book NO legs at the limit, like every other path.
    k_fill = sig["k_lim"] if (sig.get("k_kind") == "no" or not k_fill) else k_fill
    if p_got >= 1 and k_got >= 1:
        pnl = 1.0 - k_fill - p_fill - fee_fn(k_fill, p_fill)
        log.warning("%s: BOTH LEGS FILLED - Polymarket @ %.3f + Kalshi @ %.2f, est PnL $%.3f",
                    pair, p_fill, k_fill, pnl)
        risk_manager.record_pnl(pnl)
        _resolve_arb_fill(row, "complete", pnl)
        return {"status": "complete", "pnl": pnl}
    if p_got < 1 and k_got < 1:
        log.warning("%s: neither leg filled - no exposure.", pair)
        _resolve_arb_fill(row, "both_missed")
        return {"status": "both_missed"}
    if p_got >= 1:
        log.error("%s: only Polymarket filled - selling it back.", pair)
        nid = naked("polymarket_us", sig["p_ref"], sig["p_kind"], p_fill,
                    "kalshi", sig["k_ref"], sig["k_kind"], sig["k_lim"], "naked_polymarket")
        _resolve_via_unwind(nid, platform="polymarket_us", ref=sig["p_ref"], held_count=1,
                            entry_price=p_fill, risk_manager=risk_manager, pair=pair,
                            held_side=sig["p_kind"])
        return {"status": "kalshi_missed"}
    log.error("%s: only Kalshi filled - selling it back.", pair)
    nid = naked("kalshi", sig["k_ref"], sig["k_kind"], k_fill,
                "polymarket_us", sig["p_ref"], sig["p_kind"], sig["p_lim"], "naked_kalshi")
    _resolve_via_unwind(nid, platform="kalshi", ref=sig["k_ref"], held_count=1,
                        entry_price=k_fill, risk_manager=risk_manager, pair=pair,
                        held_side=sig["k_kind"])
    return {"status": "pm_missed"}
