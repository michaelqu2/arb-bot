"""
The IN-GAME-ONLY +EV detector — one of TWO separate builds (Michael,
2026-09-13: "lets seperate two build. one build is live ingame only bots
that detects whcih game is actually in game through kalshi/polyamrket to
only allow these game to ask polling. another is just pregame that does
everything"). bot/ev_main.py is the other build — it covers everything
pre-game but STOPS acting on a game the instant bot/ev_liveness.is_live()
says it's actually in progress. This module ONLY ever tracks games that
function confirms ARE live, so the two builds partition every matched
game between them instead of double-processing the same one.

Kalshi and Polymarket US ride REAL WebSocket streams (reusing
bot/kalshi_ws.py / bot/polymarket_ws.py exactly as bot/live_detector.py
does — no new streaming code). The sharp-book side has NO WebSocket at
all (SportsGameOdds is REST-only), so it's refreshed by periodic polling
instead — but TARGETED, not a league sweep: once a game is confirmed
live, this polls SportsGameOdds for ONLY that game's specific eventID
(bot/sharp_odds_client.get_events_by_ids()) — one event object bundles
ALL of a game's markets (moneyline/spread/total), so one cheap request
per live game refreshes every family at once, letting
config.EV_LIVE_SHARP_REFRESH_SECONDS be much shorter than a full-league
sweep could ever sustain. A separate, much slower cadence
(config.EV_LIVE_RESCAN_SECONDS) periodically redoes a FULL sweep — that's
still needed occasionally, since detecting a NEWLY-live game or a
just-finished one requires fresh Kalshi/Polymarket data across the whole
league, which a targeted eventIDs query can't provide on its own (you
have to already know which games to ask about). Each rescan tears down
and rebuilds the WebSocket subscriptions with the fresh live-game roster
— a brief reconnect gap on rescan is an accepted tradeoff for the much
simpler engineering of "restart with a fresh roster" over fine-grained
dynamic subscription management.

Unlike live_detector.py's Live* classes (which wrap BOTH venues at once,
since an arb pair needs both legs to fill), each Live class here wraps
exactly ONE bot.ev_matcher.MatchedVsSharp — a +EV bet is a single,
unhedged position, so there is no second leg to track. A
LiveEvGame/LiveEvTotal/LiveEvSpread instance only listens to whichever
ONE of Kalshi/Polymarket US its own `.matched.venue` actually is; the
sharp side updates independently via the periodic refresh loop, which
calls the exact same `.recompute()` every matched item goes through on a
real book tick — so a sharp-only price move can also open or close a
window on its own, not just a Kalshi/Polymarket tick.

WIRED TO bot/ev_executor.py 2026-09-18 (Michael: "i want it for both the
pregame and live game" — the bet analyzer needed real live-game fills to
report on, which meant this detector had to actually place trades, not
just log windows). `recompute()` now takes an optional `risk_manager`
and, whenever a combo clears `threshold`, hands it to
`ev_executor.execute_ev_opportunity(..., source="live")` — the exact
same call bot/ev_main.py's pregame loop makes, with the same EV_DRY_RUN
gate, the same recheck-before-fire, the same dedup (so a combo that
keeps re-qualifying on every WS tick only ever attempts ONE real send).
`risk_manager=None` (the default) makes this a pure no-op, so every
existing detection-only test and caller keeps working unchanged.

Run: python -m bot.ev_live
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from collections import defaultdict

from . import config, db, ev_bridge, ev_executor, ev_liveness, ev_matcher, ev_scanner, sharp_ingest
from . import sharp_odds_client
from .ev_registry import SHARP_INGEST as _SHARP_INGEST
from .ev_registry import VENUE_INGEST as _VENUE_INGEST
from .kalshi_auth import KalshiAuthError
from .kalshi_orderbook import OrderBook as KalshiBook
from .kalshi_ws import KalshiOrderBookStream
from .polymarket_orderbook import OrderBook as PMBook
from .polymarket_ws import PolymarketCredentialsError, PolymarketOrderBookStream
from .risk_manager import RiskManager

log = logging.getLogger("ev_live")


class LiveEvGame:
    """Wraps one MatchedVsSharp for the 'game' (moneyline) family, for
    ONE venue only — see this module's docstring for why."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.venue_record.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None

    @property
    def kalshi_away_ticker(self) -> str | None:
        if self.matched.venue != "kalshi":
            return None
        return self.matched.venue_record.sides[self.matched.away].ref

    @property
    def kalshi_home_ticker(self) -> str | None:
        if self.matched.venue != "kalshi":
            return None
        return self.matched.venue_record.sides[self.matched.home].ref

    @property
    def pm_slug(self) -> str | None:
        if self.matched.venue != "polymarket_us":
            return None
        return self.matched.venue_record.sides[self.matched.away].ref

    @property
    def kalshi_ticker(self) -> str | None:  # unused; keeps duck-typing uniform
        return None

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        team = (self.matched.away if ticker == self.kalshi_away_ticker
               else self.matched.home)
        side = self.matched.venue_record.sides[team]
        ask = book.yes_ask()
        side.ask = round(ask[0] / 100, 4) if ask else None
        side.ask_size = ask[1] if ask else None

    def update_polymarket(self, book: PMBook) -> None:
        # Which outcome is the physical "long"/"short" side is read from
        # each Side's own price_source (set once at ingest time), NOT
        # assumed to always be `matched.away` — true for NFL/CFB (away is
        # always long there, confirmed live) but NOT for tennis, where
        # player_a/player_b are sorted alphabetically and have no fixed
        # relationship to long/short (see bot/tennis_ingest.py). Reading
        # price_source works identically for NFL/CFB (unchanged behavior)
        # and correctly for tennis, without a family-specific branch.
        sides = self.matched.venue_record.sides
        long_outcome = next(
            (o for o, s in sides.items() if s.price_source == "pmus_long_quote"), None)
        short_outcome = next(
            (o for o, s in sides.items() if s.price_source == "pmus_short_quote"), None)
        if long_outcome is None or short_outcome is None:
            return
        long_side = sides[long_outcome]
        short_side = sides[short_outcome]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        long_side.ask = long_ask[0] if long_ask else None
        long_side.ask_size = long_ask[1] if long_ask else None
        short_side.ask = short_ask[0] if short_ask else None
        short_side.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 risk_manager=None) -> None:
        self.matched.flags = ev_matcher.sharp_flags(
            self.matched.venue_record, self.matched.sharp_record)
        _recompute_ev_window(self, ev_scanner.best_ev_opportunity(self.matched),
                             out, threshold, now, risk_manager)


class LiveEvTotal:
    """Wraps one MatchedVsSharp for the 'total' family, ONE venue only."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.venue_record.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None

    @property
    def kalshi_ticker(self) -> str | None:
        return self.matched.venue_record.event_ref if self.matched.venue == "kalshi" else None

    @property
    def pm_slug(self) -> str | None:
        return self.matched.venue_record.event_ref if self.matched.venue == "polymarket_us" else None

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        over = self.matched.venue_record.sides["over"]
        under = self.matched.venue_record.sides["under"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        over.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        over.ask_size = yes_ask[1] if yes_ask else None
        under.ask = round(no_ask[0] / 100, 4) if no_ask else None
        under.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        over = self.matched.venue_record.sides["over"]
        under = self.matched.venue_record.sides["under"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        over.ask = long_ask[0] if long_ask else None
        over.ask_size = long_ask[1] if long_ask else None
        under.ask = short_ask[0] if short_ask else None
        under.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 risk_manager=None) -> None:
        self.matched.flags = ev_matcher.sharp_flags(
            self.matched.venue_record, self.matched.sharp_record)
        _recompute_ev_window(self, ev_scanner.best_ev_opportunity(self.matched),
                             out, threshold, now, risk_manager)


class LiveEvSpread:
    """Wraps one MatchedVsSharp for the 'spread' family, ONE venue only.
    Polymarket US's cover_is_long decode (the pos/neg-reads-backwards
    gotcha) is read from the ALREADY-DECODED field the ingest layer set,
    never re-derived here — the same discipline live_detector.py's
    LiveSpread/LiveNflSpread already follow."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.venue_record.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None

    @property
    def kalshi_ticker(self) -> str | None:
        return self.matched.venue_record.event_ref if self.matched.venue == "kalshi" else None

    @property
    def pm_slug(self) -> str | None:
        return self.matched.venue_record.event_ref if self.matched.venue == "polymarket_us" else None

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        cover = self.matched.venue_record.sides["cover"]
        no_cover = self.matched.venue_record.sides["no_cover"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        cover.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        cover.ask_size = yes_ask[1] if yes_ask else None
        no_cover.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no_cover.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        cover = self.matched.venue_record.sides["cover"]
        no_cover = self.matched.venue_record.sides["no_cover"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        cover_ask, no_cover_ask = (
            (long_ask, short_ask) if self.matched.venue_record.cover_is_long
            else (short_ask, long_ask)
        )
        cover.ask = cover_ask[0] if cover_ask else None
        cover.ask_size = cover_ask[1] if cover_ask else None
        no_cover.ask = no_cover_ask[0] if no_cover_ask else None
        no_cover.ask_size = no_cover_ask[1] if no_cover_ask else None

    def recompute(self, out, threshold: float, now: float,
                 risk_manager=None) -> None:
        self.matched.flags = ev_matcher.sharp_flags(
            self.matched.venue_record, self.matched.sharp_record)
        _recompute_ev_window(self, ev_scanner.best_ev_opportunity(self.matched),
                             out, threshold, now, risk_manager)


class LiveEvTeamTotal:
    """Wraps one MatchedVsSharp for CFB's 'team_total' family (added
    2026-09-18), ONE venue only. Simpler than LiveEvSpread: Polymarket
    US's long side is ALWAYS "yes" for team_total (confirmed live -
    bot/cfb_ingest.py's NormalizedTeamTotal has no cover_is_long field at
    all, unlike spread's genuine per-market pos/neg gotcha), so no
    per-market decode is needed here."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.venue_record.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None

    @property
    def kalshi_ticker(self) -> str | None:
        return self.matched.venue_record.event_ref if self.matched.venue == "kalshi" else None

    @property
    def pm_slug(self) -> str | None:
        return self.matched.venue_record.event_ref if self.matched.venue == "polymarket_us" else None

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        yes = self.matched.venue_record.sides["yes"]
        no = self.matched.venue_record.sides["no"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        yes.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        yes.ask_size = yes_ask[1] if yes_ask else None
        no.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        yes = self.matched.venue_record.sides["yes"]
        no = self.matched.venue_record.sides["no"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        yes.ask = long_ask[0] if long_ask else None
        yes.ask_size = long_ask[1] if long_ask else None
        no.ask = short_ask[0] if short_ask else None
        no.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 risk_manager=None) -> None:
        self.matched.flags = ev_matcher.sharp_flags(
            self.matched.venue_record, self.matched.sharp_record)
        _recompute_ev_window(self, ev_scanner.best_ev_opportunity(self.matched),
                             out, threshold, now, risk_manager)


def _write_ev_event(out, kind: str, live, combo: dict | None, now: float,
                    *, duration: float | None = None) -> None:
    m = live.matched
    rec = {
        "t": round(now, 3), "kind": kind, "sport": m.sport, "family": m.family,
        "venue": m.venue, "match_key": m.match_key, "flags": list(m.flags),
        "net_edge": combo["net_edge"] if combo else None,
        "outcome": combo.get("outcome") if combo else None,
        "ask": combo.get("ask") if combo else None,
        "fair_prob": combo.get("fair_prob") if combo else None,
        "n_books": combo.get("n_books") if combo else None,
    }
    if duration is not None:
        rec["duration_s"] = round(duration, 1)
        rec["peak_edge"] = live.window_peak
    out.write(json.dumps(rec) + "\n")
    out.flush()


def _open_ev_window(live, combo: dict, out, now: float) -> None:
    live.window_open_since = now
    live.window_peak = combo["net_edge"]
    live.window_peak_combo = combo
    live.window_direction = combo.get("direction")
    log.warning(
        "EV WINDOW OPEN  %s %s %s (%s)  edge %+.3f  %s @ %.3f  fair=%.3f  "
        "n_books=%s%s",
        live.matched.sport, live.matched.family, live.matched.match_key,
        live.matched.venue, combo["net_edge"], combo["outcome"], combo["ask"],
        combo["fair_prob"], combo["n_books"],
        "  [FLAGGED]" if live.matched.flags else "")
    _write_ev_event(out, "open", live, combo, now)


def _close_ev_window(live, out, now: float) -> None:
    duration = now - live.window_open_since
    log.warning("EV WINDOW CLOSE %s %s %s (%s)  peak %+.3f  duration %.1fs",
               live.matched.sport, live.matched.family, live.matched.match_key,
               live.matched.venue, live.window_peak, duration)
    _write_ev_event(out, "close", live, live.window_peak_combo, now,
                    duration=duration)
    live.window_open_since = None
    live.window_peak = None
    live.window_peak_combo = None
    live.window_direction = None


def _schedule_live_snapshot(live, outcome: str, fill_id) -> None:
    """
    Fires the short-horizon post-bet snapshots a real LIVE fill needs -
    added 2026-09-22 (Michael: "clv for live game is very inaccurate and
    close to useless... It should be a horizontal snapshot... 5-10
    seconds or 20 seconds or 1 minute... after bet placed and how market
    is moved"), replacing the old "closing line" mechanism for live bets
    entirely (see bot/db.py's ev_fills SCHEMA comment for why that
    number was contaminated by end-of-game convergence, not a genuine
    early signal). Widened the SAME day (Michael: "for live clv do
    multiple not just 60s") to schedule ONE independent snapshot task per
    config.EV_LIVE_SNAPSHOT_DELAYS_S entry, not a single fixed delay - a
    convergence CURVE across several delays, not one point. Guarded by
    get_running_loop() so a sync caller/test safely no-ops instead of
    leaking undriven Tasks - the same pattern bot/live_detector.py's
    fast-execution simulation already established for an identical
    "schedule a delayed follow-up, don't block on it" need.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    for delay in config.EV_LIVE_SNAPSHOT_DELAYS_S:
        asyncio.ensure_future(_take_live_snapshot(live, outcome, fill_id, delay))


async def _take_live_snapshot(live, outcome: str, fill_id, delay: float) -> None:
    """
    Sleeps `delay` seconds, then re-reads the SAME live, in-memory
    objects this fill actually traded against - `live.matched.
    venue_record` is updated in place by update_kalshi()/update_polymarket()
    on every WS tick, and `live.matched.sharp_record` is swapped in place by
    _targeted_sharp_refresh_loop() - so no new API/WS call is made here,
    just a read of whatever those two already-running loops have most
    recently written. This asks "did the market move toward my side
    shortly after I bet", not "who ended up winning" (the old, abandoned
    closing-line approach for live bets). One independent call per
    configured delay (see _schedule_live_snapshot()) - each writes its
    own row to ev_live_snapshots, keyed by (fill_id, delay), so a fill
    ends up with a whole curve of these instead of one.
    """
    await asyncio.sleep(delay)
    side = live.matched.venue_record.sides.get(outcome)
    ask = side.ask if side else None
    sharp = getattr(live.matched, "sharp_record", None)
    quote = sharp.sides.get(outcome) if sharp is not None else None
    fair_prob = quote.fair_prob if quote else None
    n_books = quote.n_books if quote else None
    try:
        db.record_live_snapshot(fill_id, delay, time.time(), ask, fair_prob, n_books)
    except Exception:  # noqa: BLE001 - a lost snapshot must not affect the live loop
        log.exception("Could not record live snapshot for ev_fill id=%s", fill_id)


def _recompute_ev_window(live, combo: dict | None, out, threshold: float,
                         now: float, risk_manager=None) -> None:
    """
    Same direction-change-closes-and-reopens state machine as
    bot/live_detector.py's _recompute_window — see that function's
    docstring for the real bug (CIN@MIL, 2026-09-12/13) this pattern
    exists to avoid: a game where the qualifying combo keeps changing
    underneath reads as one giant never-closing window otherwise,
    silently swallowing every distinct real opportunity but the one with
    the single highest peak edge.

    `risk_manager`: when given (not None), hands any qualifying combo to
    bot/ev_executor.py, added 2026-09-18 so this detector can actually
    trade, not just log — see this module's docstring. Fires on EVERY
    tick that still clears `threshold`, not just the first one that opens
    a window: ev_executor's own dedup (keyed on match_key+outcome) makes
    every call after the first a cheap no-op, the same "hand it to the
    executor every time, let the executor decide" pattern bot/ev_main.py
    already uses for its own per-cycle loop.
    """
    if combo is None:
        if live.window_open_since is not None:
            _close_ev_window(live, out, now)
        return
    edge = combo["net_edge"]
    direction = combo.get("direction")

    if edge > threshold:
        if risk_manager is not None:
            result = ev_executor.execute_ev_opportunity(
                live.matched, combo, risk_manager, source="live")
            if result and result.get("fill_id"):
                _schedule_live_snapshot(live, combo["outcome"], result["fill_id"])
        if live.window_open_since is None:
            _open_ev_window(live, combo, out, now)
        elif direction != live.window_direction:
            _close_ev_window(live, out, now)
            _open_ev_window(live, combo, out, now)
        elif edge > (live.window_peak or float("-inf")):
            live.window_peak = edge
            live.window_peak_combo = combo
    elif live.window_open_since is not None:
        _close_ev_window(live, out, now)


_LIVE_CLASS = {
    "game": LiveEvGame, "total": LiveEvTotal, "spread": LiveEvSpread,
    # Tennis match winner is structurally identical to moneyline (one
    # event, two priceable outcomes, one Kalshi ticker per outcome, one
    # shared Polymarket slug) — LiveEvGame is reused as-is rather than a
    # near-duplicate LiveEvMatch class. See LiveEvGame.update_polymarket's
    # price_source-based long/short lookup for why this is correct for
    # tennis, not just NFL/CFB.
    "match": LiveEvGame,
    # Added 2026-09-18 alongside CFB team_total's +EV addition.
    "team_total": LiveEvTeamTotal,
}


def _build_live_candidates() -> list:
    """
    Ingest + match every (sport, family, venue) combination — the SAME
    full-league candidate pool bot/ev_main.py's pre-game sweep uses — and
    keep only the matches bot/ev_liveness.is_live() confirms are actually
    in progress right now. This full sweep is the expensive operation
    (same cost as bot/ev_main.py's own cycle) — it only runs once per
    config.EV_LIVE_RESCAN_SECONDS, NOT on the fast refresh cadence; see
    _targeted_sharp_refresh_loop() for what runs frequently instead. Each
    combination's own ingest/match already error-handles upstream (mirrors
    bot/ev_main.py's _poll_family) — a failure in one shouldn't take the
    others down, so each is wrapped separately here too.
    """
    # REORDERED 2026-09-21 (Michael: "lets fix this completely" - the
    # Polymarket rate-limit fix), same reasoning as bot/ev_main.py's own
    # _poll_family(): sharp is fetched FIRST so its match_keys can be
    # passed into venue ingest, letting a Polymarket-only opportunity
    # (real sharp coverage, no Kalshi counterpart) still get priced - see
    # bot/polymarket_price_filter.py's module docstring.
    live_things: list = []
    for (sport, family), ingest_fn in _VENUE_INGEST.items():
        try:
            sharp_result = _SHARP_INGEST[family](sport)
        except Exception as e:  # noqa: BLE001
            log.error("%s %s sharp ingest failed: %s", sport, family, e)
            continue
        sharp_match_keys = {r.match_key for r in sharp_result.records}
        try:
            catalog = ingest_fn(relevant_match_keys=sharp_match_keys)
        except Exception as e:  # noqa: BLE001
            log.error("%s %s venue ingest failed: %s", sport, family, e)
            continue

        cls = _LIVE_CLASS[family]
        for venue, records in (("kalshi", catalog.kalshi),
                               ("polymarket_us", catalog.polymarket)):
            matched, rejects = ev_matcher.match_against_sharp(
                records, sharp_result.records, venue, sport, family)
            for rej in rejects:
                log.warning("%s %s vs sharp MATCH REJECT (%s) %s: %s",
                           sport, family, venue, rej.match_key, rej.reason)
            for m in matched:
                if ev_liveness.is_live(m):
                    live_things.append(cls(m))
    return live_things


def _build_dispatch_maps(live_things: list):
    by_kalshi_ticker: dict[str, list] = {}
    by_pm_slug: dict[str, list] = {}
    for live in live_things:
        tickers = ((live.kalshi_away_ticker, live.kalshi_home_ticker)
                  if isinstance(live, LiveEvGame) else (live.kalshi_ticker,))
        for ticker in tickers:
            if ticker is not None:
                by_kalshi_ticker.setdefault(ticker, []).append(live)
        if live.pm_slug is not None:
            by_pm_slug.setdefault(live.pm_slug, []).append(live)
    return by_kalshi_ticker, by_pm_slug


def _refresh_one_event_family(event: dict, sport: str, family: str) -> dict:
    """
    Re-normalize ONE already-fetched raw SportsGameOdds event into fresh
    sharp record(s) for `family`, keyed by match_key. Spread returns up to
    TWO records (one per team — see sharp_ingest.normalize_sharp_spreads);
    moneyline/total return at most one. Reuses the exact same per-family
    normalizer functions bot/sharp_ingest.py's league-sweep path calls —
    no new decode logic, just a different (single-event) input source.
    """
    if family == "game":
        record, _ = sharp_ingest.normalize_sharp_moneyline(
            event, sport, sharp_ingest.SHARP_BOOKS)
        return {record.match_key: record} if record else {}
    if family == "total":
        record, _ = sharp_ingest.normalize_sharp_total(
            event, sport, sharp_ingest.SHARP_BOOKS)
        return {record.match_key: record} if record else {}
    if family == "spread":
        records, _ = sharp_ingest.normalize_sharp_spreads(
            event, sport, sharp_ingest.SHARP_BOOKS)
        return {r.match_key: r for r in records}
    if family == "team_total":
        records, _ = sharp_ingest.normalize_sharp_team_totals(
            event, sport, sharp_ingest.SHARP_BOOKS)
        return {r.match_key: r for r in records}
    return {}


async def _targeted_sharp_refresh_loop(live_things: list, interval_s: float,
                                       out, threshold: float,
                                       risk_manager=None) -> None:
    """
    The sharp side has no WebSocket — refresh it on its own cadence
    instead, but TARGETED: one request covers every live game's eventID
    at once (bot/sharp_odds_client.get_events_by_ids()), not a league
    sweep — this is the whole point of splitting the live-only build out
    from bot/ev_main.py's full-sweep design. Each pass swaps the fresh
    sharp record onto every matching Live* object and recomputes, so a
    sharp-only price move can open/close a window by itself, not just a
    Kalshi/Polymarket tick.
    """
    by_event_id = defaultdict(list)
    for live in live_things:
        by_event_id[live.matched.sharp_record.event_ref].append(live)
    event_ids = list(by_event_id)

    while True:
        await asyncio.sleep(interval_s)
        try:
            events = sharp_odds_client.get_events_by_ids(event_ids)
        except Exception as e:  # noqa: BLE001
            log.error("targeted sharp refresh failed for %d event(s): %s",
                     len(event_ids), e)
            continue

        now = time.time()
        for event in events:
            group = by_event_id.get(event.get("eventID"), [])
            for live in group:
                fresh_by_key = _refresh_one_event_family(
                    event, live.matched.sport, live.matched.family)
                fresh = fresh_by_key.get(live.matched.match_key)
                if fresh is None:
                    continue  # keep the last-known sharp_record, don't clobber with nothing
                live.matched.sharp_record = fresh
                live.recompute(out, threshold, now, risk_manager)


async def run(out_path: str | None = None, *, stop: asyncio.Event | None = None,
              risk_manager=None) -> None:
    """
    Outer loop: build the live-game roster (a full sweep + liveness
    check), run WebSocket streams + the targeted sharp refresh loop for
    config.EV_LIVE_RESCAN_SECONDS, then tear down and rebuild — picks up
    newly-live games and drops finished ones. See this module's docstring
    for why a periodic rebuild (not fine-grained dynamic subscription
    management) is the right tradeoff here.
    """
    os.makedirs("data", exist_ok=True)
    out_path = out_path or time.strftime("data/ev_live_windows_%Y%m%d.jsonl")
    out = open(out_path, "a", buffering=1)
    next_things = None

    try:
        while stop is None or not stop.is_set():
            # in a thread, and (below) while the last games keep streaming: a full sweep takes ~17 min
            # and used to leave nothing watched for most of every 22 minutes.
            live_things = (next_things if next_things is not None
                           else await asyncio.to_thread(_build_live_candidates))
            next_things = None

            if not live_things:
                log.info("nothing confirmed live right now - rechecking in %ds",
                         config.EV_LIVE_RESCAN_SECONDS)
                await asyncio.sleep(config.EV_LIVE_RESCAN_SECONDS)
                continue

            by_kalshi_ticker, by_pm_slug = _build_dispatch_maps(live_things)
            log.info(
                "in-game +EV tracking %d live item(s) -> %d kalshi tickers, "
                "%d polymarket markets, sharp refresh every %ds, "
                "rescanning for newly-live/finished games every %ds -> %s",
                len(live_things), len(by_kalshi_ticker), len(by_pm_slug),
                config.EV_LIVE_SHARP_REFRESH_SECONDS,
                config.EV_LIVE_RESCAN_SECONDS, out_path,
            )

            def on_kalshi_change(book: KalshiBook, event: str) -> None:
                now = time.time()
                for g in by_kalshi_ticker.get(book.market_ticker, []):
                    g.update_kalshi(book.market_ticker, book)
                    g.recompute(out, config.MIN_EV_EDGE, now, risk_manager)
                ev_bridge.publish([g.matched for g in by_kalshi_ticker.get(book.market_ticker, [])], now, live=True)

            def on_pm_change(book: PMBook) -> None:
                now = time.time()
                for g in by_pm_slug.get(book.market_slug, []):
                    g.update_polymarket(book)
                    g.recompute(out, config.MIN_EV_EDGE, now, risk_manager)
                ev_bridge.publish([g.matched for g in by_pm_slug.get(book.market_slug, [])], now, live=True)

            kalshi_stream = KalshiOrderBookStream(
                list(by_kalshi_ticker), on_change=on_kalshi_change)
            pm_stop = asyncio.Event()
            pm_stream = PolymarketOrderBookStream(
                list(by_pm_slug), on_change=on_pm_change)

            tasks = [
                asyncio.ensure_future(kalshi_stream.run()),
                asyncio.ensure_future(pm_stream.run(stop=pm_stop)),
                asyncio.ensure_future(_targeted_sharp_refresh_loop(
                    live_things, config.EV_LIVE_SHARP_REFRESH_SECONDS, out,
                    config.MIN_EV_EDGE, risk_manager)),
            ]

            if stop is not None:
                stop_waiter = asyncio.ensure_future(stop.wait())
                done, _pending = await asyncio.wait(
                    [stop_waiter], timeout=config.EV_LIVE_RESCAN_SECONDS)
                if stop_waiter not in done:
                    stop_waiter.cancel()
            else:
                await asyncio.sleep(config.EV_LIVE_RESCAN_SECONDS)
            if stop is None or not stop.is_set():
                next_things = await asyncio.to_thread(_build_live_candidates)

            kalshi_stream.stop()
            pm_stop.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        out.close()


def main():
    # Same +EV-specific caps bot/ev_main.py's own RiskManager uses (see
    # that module's main() and config.py's "+EV real order placement"
    # section) - a SEPARATE instance, not shared with ev_main.py's (two
    # separate processes can't share in-memory state anyway), which is
    # exactly why the daily-budget/concurrent-position/trading-health
    # checks in bot/ev_executor.py are DB-backed rather than trusting
    # either process's own in-memory counters.
    db.init_db()  # idempotent - picks up ev_fills' `source` column if this
                  # is the first process to start since it was added
    # Full Polymarket events (spreads/totals) - see bot/ev_main.py's main().
    from . import polymarket_client
    polymarket_client.enable_full_event_markets()
    risk_manager = RiskManager(
        max_trade_size_dollars=config.EV_TRADE_SIZE_MAX_DOLLARS,
        max_daily_loss_dollars=config.EV_MAX_DAILY_LOSS_DOLLARS,
        max_concurrent_positions=config.EV_MAX_CONCURRENT_POSITIONS,
    )
    try:
        asyncio.run(run(risk_manager=risk_manager))
    except KeyboardInterrupt:
        pass
    except (KalshiAuthError, PolymarketCredentialsError) as e:
        print(f"\nCredential problem: {e}\n")
        sys.exit(1)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("polymarket_us").setLevel(logging.WARNING)
    main()
