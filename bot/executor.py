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

import logging
import uuid

import requests

from . import config, db, kalshi_auth, kalshi_client, polymarket_client

log = logging.getLogger("arb_bot.executor")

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
                        *, reduce_only: bool = False):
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
    count = max(1, round(size / price))

    url = f"{config.KALSHI_API_BASE}/portfolio/events/orders"
    headers = kalshi_auth.auth_headers("POST", _KALSHI_ORDER_PATH)
    headers["Content-Type"] = "application/json"
    body = {
        "ticker": ticker,
        "side": api_side,
        "count": f"{count:.2f}",
        "price": f"{api_price:.4f}",
        "time_in_force": "immediate_or_cancel",
        "self_trade_prevention_type": "taker_at_cross",
        # A unique id per call, for tracing/reconciling a specific order
        # against Kalshi's own records later. NOTE: this alone does NOT
        # make a retry-after-timeout safe - that needs the SAME id reused
        # across retry attempts of one logical order, and no retry logic
        # exists in this codebase yet (a failed/timed-out call just raises
        # - see execute_matched_opportunity's try/except around send_leg).
        # If retry logic is ever added, it MUST reuse one client_order_id
        # across attempts, not generate a fresh one each time.
        "client_order_id": str(uuid.uuid4()),
    }
    if reduce_only:
        body["reduce_only"] = True

    resp = requests.post(url, json=body, headers=headers, timeout=10)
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


def _build_polymarket_order_request(market_slug: str, side: str, price: float,
                                    size: float) -> dict:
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
    quantity = max(1, round(size / price))
    return {
        "marketSlug": market_slug,
        "intent": intent,
        "type": "ORDER_TYPE_LIMIT",
        "price": {"value": f"{price:.4f}", "currency": "USD"},
        "quantity": quantity,
        # Same reasoning as Kalshi's IOC choice above: an arb leg must not
        # rest in the book and fill later, alone, unnoticed - it either
        # fills now or the leg is a bust.
        "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
    }


def _parse_polymarket_fill(resp: dict, quantity: int) -> dict:
    """Shared by `_place_polymarket_order`'s real response and (potentially)
    a preview response - both carry the same `executions`/`id` shape."""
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
        fill_price = round(notional / filled_shares, 4)

    return {
        "status": status,
        "fill_price": fill_price,
        "order_id": resp.get("id"),
        "requested_count": quantity,
        "fill_count": filled_shares,
        "raw": resp,
    }


def _place_polymarket_order(market_slug: str, side: str, price: float, size: float):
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
    body = _build_polymarket_order_request(market_slug, side, price, size)

    client = _polymarket_client()
    try:
        resp = client.orders.create(body)
    finally:
        client.close()

    return _parse_polymarket_fill(resp, body["quantity"])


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
    return PolymarketUS(key_id=config.POLYMARKET_US_KEY_ID,
                        secret_key=config.POLYMARKET_US_SECRET_KEY)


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
                            reference_price: float) -> dict:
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
    try:
        fresh = kalshi_client.get_market(ticker)
        bid = fresh.get("yes_bid")
    except Exception as e:  # noqa: BLE001 - fall back to the stale price below
        log.error(
            "Unwind: could not fetch a fresh Kalshi quote for %s (%s) - "
            "pricing the close off the stale entry price instead.", ticker, e)
        bid = None

    base = bid if bid is not None else reference_price
    sell_price = max(0.01, min(0.99,
                     round(base - config.UNWIND_KALSHI_SLIPPAGE_CENTS / 100.0, 4)))
    no_price = round(1 - sell_price, 4)  # _place_kalshi_order's own price-of-"no" convention
    size_dollars = held_count * no_price  # recovers count == held_count inside that function

    return _place_kalshi_order(ticker, "no", no_price, size_dollars, reduce_only=True)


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
        client.close()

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


def _attempt_unwind(platform: str, ref: str, held_count: float,
                    reference_price: float) -> dict:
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
        return _unwind_kalshi_position(ref, held_count, reference_price)
    return _unwind_polymarket_position(ref)


def _resolve_via_unwind(row_id, *, platform: str, ref: str, held_count: float,
                        entry_price: float, risk_manager, pair: str) -> None:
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
        result = _attempt_unwind(platform, ref, held_count, entry_price)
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


def _dry_run_order(platform: str, market_id: str, side: str, price: float, size: float):
    log.info(
        "[DRY RUN] would place order: platform=%s market=%s side=%s "
        "price=%.4f size=%.2f",
        platform, market_id, side, price, size,
    )
    return {"status": "filled", "fill_price": price}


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


def execute_matched_opportunity(matched, opportunity: dict, risk_manager,
                                trade_size_dollars: float, source: str = "main"):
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

    if matched.flags:
        log.warning(
            "Not executing %s — match is flagged, treat as un-hedged: %s",
            pair, " | ".join(matched.flags))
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
    poly_side = "long" if team_poly == matched.polymarket.away else "short"

    # --- Step 1: re-check the two specific contracts right now ---
    try:
        fresh_kalshi_ask = kalshi_client.get_market(kalshi_ref)["yes_ask"]
        fresh_poly_ask = _polymarket_us_ask(poly_ref, poly_side == "long")
    except Exception as e:  # noqa: BLE001 - network layer, log and bail
        log.error("Recheck fetch failed for %s: %s", pair, e)
        return None

    if fresh_kalshi_ask is None or fresh_poly_ask is None:
        log.info("No live ask on recheck for %s — skipping.", pair)
        return None

    from . import arb_scanner
    combined = fresh_kalshi_ask + fresh_poly_ask
    fees = arb_scanner.compute_mlb_fees(fresh_kalshi_ask, fresh_poly_ask)
    net_edge = 1.0 - combined - fees
    if net_edge <= config.MIN_ARB_EDGE:
        log.info("Opportunity for %s gone on recheck (net edge %.3f) — skipping.",
                 pair, net_edge)
        return None

    # Committing to a real send attempt from here on - mark it BEFORE
    # sending, unconditionally, so even a leg failure or an exception in
    # Step 2 below still blocks this game_key from being retried next
    # cycle (see RiskManager.executed_game_keys for the full reasoning).
    # db.record_arb_fill_attempt() is the ATOMIC version of that same
    # guarantee, cross-process (see its own docstring) - a None return
    # means another process won the race in the gap since the earlier
    # has_arb_fill_attempt() check, and this attempt must abort before
    # sending anything real.
    risk_manager.mark_executed(pair)
    arb_fill_row_id = db.record_arb_fill_attempt(
        pair, source, kalshi_ref, poly_ref, fresh_kalshi_ask, fresh_poly_ask,
        trade_size_dollars)
    if arb_fill_row_id is None:
        log.info(
            "Lost the cross-process race for %s to another process's "
            "execute_matched_opportunity() call - not sending.", pair)
        return None

    size_per_leg = trade_size_dollars / 2

    def send_leg(platform, ref, side, price):
        if config.DRY_RUN:
            return _dry_run_order(platform, pair, side, price, size_per_leg)
        if platform == "kalshi":
            return _place_kalshi_order(ref, side, price, size_per_leg)
        return _place_polymarket_order(ref, side, price, size_per_leg)

    # --- Step 2: send both legs ---
    # Each send is wrapped individually: a network/API exception (timeout,
    # 5xx, rate limit, ...) must NOT propagate straight out of this
    # function, because that would skip Step 3 entirely - including the
    # naked-position LEG FAILURE warning below - the one time it matters
    # most (leg 1 already real and filled, leg 2's send blows up with no
    # record of what actually happened). Converting the exception to a
    # None result routes it through the SAME leg_X_filled=False path an
    # honest "unfilled" response already takes, so the failure is always
    # loud, never silent.
    log.info("Sending both legs for %s (DRY_RUN=%s): kalshi %s @ %.4f + "
             "polymarket_us %s (%s) @ %.4f", pair, config.DRY_RUN, team_kalshi,
             fresh_kalshi_ask, team_poly, poly_side, fresh_poly_ask)
    try:
        leg_1_result = send_leg("kalshi", kalshi_ref, "yes", fresh_kalshi_ask)
    except Exception as e:  # noqa: BLE001 - must not skip leg-failure handling below
        log.error(
            "SEND FAILED for kalshi leg of %s - the order may or may not "
            "have actually gone through (e.g. a timeout after Kalshi "
            "already processed it) - CHECK MANUALLY: %s", pair, e)
        leg_1_result = None
    try:
        leg_2_result = send_leg("polymarket_us", poly_ref, poly_side, fresh_poly_ask)
    except Exception as e:  # noqa: BLE001 - same reasoning as the kalshi leg above
        log.error(
            "SEND FAILED for polymarket_us leg of %s - the order may or "
            "may not have actually gone through - CHECK MANUALLY: %s", pair, e)
        leg_2_result = None

    # --- Step 3: handle leg failure ---
    leg_1_filled = leg_1_result and leg_1_result.get("status") == "filled"
    leg_2_filled = leg_2_result and leg_2_result.get("status") == "filled"

    if leg_1_filled and leg_2_filled:
        realized_pnl = net_edge * trade_size_dollars
        log.info("Both legs filled for %s. Est realized PnL: $%.2f",
                 pair, realized_pnl)
        risk_manager.record_fill_result(realized_pnl, position_closed=True)
        _resolve_arb_fill(arb_fill_row_id, "complete", realized_pnl)
        return {"status": "complete", "pnl": realized_pnl}

    if leg_1_filled and not leg_2_filled:
        entry_price = leg_1_result.get("fill_price") or fresh_kalshi_ask
        held_count = leg_1_result.get("fill_count")
        log.error(
            "LEG FAILURE on %s: kalshi %s filled, polymarket_us %s did not. "
            "You are holding a naked position, not an arb. Recording it "
            "and attempting an automated unwind.", pair, team_kalshi, team_poly)
        row_id = _record_naked_position(
            pair, filled_platform="kalshi", filled_ref=kalshi_ref,
            filled_side="yes", filled_price=entry_price,
            size_per_leg=size_per_leg, other_platform="polymarket_us",
            other_ref=poly_ref, other_side=poly_side,
            other_price_attempted=fresh_poly_ask)
        risk_manager.record_fill_result(0.0, position_closed=False)
        _resolve_arb_fill(arb_fill_row_id, "naked_kalshi")
        if held_count:
            _resolve_via_unwind(
                row_id, platform="kalshi", ref=kalshi_ref, held_count=held_count,
                entry_price=entry_price, risk_manager=risk_manager, pair=pair)
        else:
            log.error(
                "UNWIND SKIPPED for %s: kalshi's own fill response had no "
                "usable fill_count, refusing to guess a size to close - "
                "see `python -m bot.naked_positions`.", pair)
        raise LegFailure(f"polymarket_us leg failed for {pair}")

    if leg_2_filled and not leg_1_filled:
        entry_price = leg_2_result.get("fill_price") or fresh_poly_ask
        held_count = leg_2_result.get("fill_count")
        log.error(
            "LEG FAILURE on %s: polymarket_us %s filled, kalshi %s did not. "
            "You are holding a naked position, not an arb. Recording it "
            "and attempting an automated unwind.", pair, team_poly, team_kalshi)
        row_id = _record_naked_position(
            pair, filled_platform="polymarket_us", filled_ref=poly_ref,
            filled_side=poly_side, filled_price=entry_price,
            size_per_leg=size_per_leg, other_platform="kalshi",
            other_ref=kalshi_ref, other_side="yes",
            other_price_attempted=fresh_kalshi_ask)
        risk_manager.record_fill_result(0.0, position_closed=False)
        _resolve_arb_fill(arb_fill_row_id, "naked_polymarket_us")
        if held_count:
            _resolve_via_unwind(
                row_id, platform="polymarket_us", ref=poly_ref,
                held_count=held_count, entry_price=entry_price,
                risk_manager=risk_manager, pair=pair)
        else:
            log.error(
                "UNWIND SKIPPED for %s: polymarket_us's own fill response "
                "had no usable fill_count, refusing to guess a size to "
                "close - see `python -m bot.naked_positions`.", pair)
        raise LegFailure(f"kalshi leg failed for {pair}")

    log.warning("Neither leg filled for %s.", pair)
    _resolve_arb_fill(arb_fill_row_id, "unfilled")
    return None
