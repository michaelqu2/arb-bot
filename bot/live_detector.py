"""
Real-time cross-venue net-edge detector.

`bot/main.py` polls REST every ~6s. `bot/ws_crosscheck.py` analyzes a
capture file after the fact, once the game is over. This is the missing
middle: run the Kalshi and Polymarket US WebSocket streams together, LIVE,
for tonight's matched MLB markets, and recompute each match's net edge the
instant either venue's book changes — no polling lag, and no waiting until
after the game to find out something happened.

Covers all six MLB market families (moneyline, totals, spread, and their
first-5-innings (F5) analogues), all five CFB families, and all fourteen
NFL families (full-game x5, 1st Half x4, and Quarters/2nd Half x5 more
via bot/nfl_periods.py's parametrized module) — 35 market families total,
over ONE shared pair of WebSocket connections. See the module note above
LiveTotal/LiveSpread for why they're structurally simpler than LiveGame
(one Kalshi ticker instead of two) and why LiveSpread/LiveF5Spread need
`cover_is_long` instead of re-deriving anything; see the note above
LiveF5Winner for why F5 winner needs a third, tie, proposition moneyline
never did.

**NFL 1st Half and NFL Quarters/2nd Half were wired in 2026-09-13 to
close a real, confirmed coverage gap**, not just to round out the family
list: bot/main.py's REST polling loop had grown to a ~2-minute full cycle
across ~35 market families as they were added one by one, and until this
fix this module still only watched MLB's 6 + CFB's 5 + NFL full-game's 5
= 16 families (CFB and NFL full-game were wired earlier the same day).
Any family watched ONLY by the REST loop could have a human-executable
window open and fully close between two ~2-minute-apart polls without
this codebase ever seeing it — the concrete, motivating case: Michael
reported PickTheOdds occasionally showing a Kalshi/Polymarket gap
sizeable and long-lived enough to execute BY HAND, which this bot's own
tooling wasn't catching. See the module notes above LiveNflFirstHalfWinner
and LivePeriodWinner for the rest of that story.

DETECTION ONLY. This module never calls bot/executor.py and places no
orders. CLAUDE.md is explicit that order placement isn't built
speculatively, and the one live window gathered so far (35s, ~$968,
+3.2c net, 2026-09-09/10, moneyline pre-game/in-game) is nowhere near
enough evidence to justify it — let alone for totals/spread, which have no
live in-game data yet at all. This tool exists to gather MORE evidence,
live and cheaply — not to trade.

WHY THIS REUSES bot.mlb_ingest / bot.mlb_matcher / bot.arb_scanner
instead of re-deriving ticker matching or fee math: bot/ws_crosscheck.py's
first version keyed games by (away, home) only and silently merged three
different days of the same team-pair's series into one fake game. That
bug came from re-deriving matching logic ad hoc instead of reusing the
already-adversarially-tested production matcher. This module avoids that
class of mistake entirely by using the real `MatchedGame`/`MatchedTotal`/
`MatchedSpread` objects `bot/main.py` uses, and feeding live WebSocket
prices into their existing `.sides[...].ask` fields — so every edge
computed here goes through the exact same, already-tested
`arb_scanner.best_combo()` / `best_total_combo()` / `best_spread_combo()`.

Run: python -m bot.live_detector
"""

from __future__ import annotations

import asyncio
import collections
import copy
import json
import logging
import os
import sys
import time

from . import arb_scanner, config, executor, mlb_ingest, mlb_matcher
from . import cfb_ingest, cfb_matcher
from . import nfl_ingest, nfl_matcher
from . import nfl_periods
from . import paper_trade, polymarket_client
from . import tennis_ingest, tennis_matcher
from .kalshi_auth import KalshiAuthError
from .kalshi_orderbook import OrderBook as KalshiBook
from .kalshi_ws import KalshiOrderBookStream
from .polymarket_orderbook import OrderBook as PMBook
from .polymarket_ws import PolymarketCredentialsError, PolymarketOrderBookStream
from .risk_manager import RiskManager
from . import maker
from .kalshi_fills import KalshiFillStream

# Maker mode manager for this process (bot/maker.py) - set by run() when
# config.MAKER_MODE is on and a real risk_manager is given; None otherwise,
# which makes every maker hook below a no-op.
_MAKER = None
# Paper (no-order) maker simulation, config.MAKER_PAPER - see maker.PaperMaker.
_PAPER_MAKER = None
# Lead-lag paper test (config.LEADLAG_PAPER) - see bot/leadlag.py.
_LEADLAG = None
# Polymarket-side maker paper test (config.PM_MAKER_PAPER) - see bot/pm_maker.py.
_PM_MAKER = None
# Latest Polymarket game-state poller (bot/game_state.py), for event logging.
_GAME_STATE = None

log = logging.getLogger("live_detector")


class LiveGame:
    """
    Wraps one bot.mlb_matcher.MatchedGame and keeps its four `.ask` /
    `.ask_size` fields updated live from the two WebSocket streams, plus
    tracks whether a net-edge window is currently open for it.
    """

    def __init__(self, matched):
        self.matched = matched
        # Kalshi sides start out carrying whatever `.ask_size` mlb_ingest.py
        # set from the REST `yes_ask_size_fp` field at startup ingest - the
        # SAME field bot/report.py already warns is untrustworthy for MLB
        # (see its _SIZE_WARNING). Reset to None here so a side that
        # update_kalshi() hasn't touched yet reports "unknown", not a
        # phantom REST-inflated number, in any window logged before its
        # first live update. Real bug found live 2026-09-12/13: a handful
        # of "clean" (unflagged) windows that night carried Kalshi sizes
        # in the thousands-to-tens-of-thousands (one over 74,000, all with
        # a live_windows duration under 1s) - the same inflated-REST-size
        # pattern bot/report.py documents, leaking through here instead of
        # being genuinely WS-derived. Polymarket sides don't need this:
        # mlb_ingest.py never sets an initial ask_size for them.
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0
        # same-venue arb check, added 2026-09-14 - see _recompute_same_venue
        self.sv_open_since: float | None = None
        self.sv_peak: float | None = None
        self.sv_peak_combo: dict | None = None
        self.sv_flags: list = []

    @property
    def kalshi_away_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.away].ref

    @property
    def kalshi_home_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.home].ref

    @property
    def pm_slug(self) -> str:
        # both sides of a PM US moneyline market share one slug/market
        return self.matched.polymarket.sides[self.matched.away].ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        team = (self.matched.away if ticker == self.kalshi_away_ticker
               else self.matched.home)
        side = self.matched.kalshi.sides[team]
        ask = book.yes_ask()  # (price_cents, qty) | None
        side.ask = round(ask[0] / 100, 4) if ask else None
        side.ask_size = ask[1] if ask else None

    def update_polymarket(self, book: PMBook) -> None:
        away_side = self.matched.polymarket.sides[self.matched.away]
        home_side = self.matched.polymarket.sides[self.matched.home]
        long_ask = book.long_ask()     # (price, qty) | None - the away price
        short_ask = book.short_ask()   # (price, qty) | None - the home price
        away_side.ask = long_ask[0] if long_ask else None
        away_side.ask_size = long_ask[1] if long_ask else None
        home_side.ask = short_ask[0] if short_ask else None
        home_side.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        """Recheck this game's best cross-venue combo and log/record a
        window opening, extending its peak, or closing.

        Re-derives `.matched.flags` from the CURRENT live asks first (via
        mlb_matcher.game_flags()) rather than trusting the snapshot taken
        once when this game was first matched at stream startup — a
        disagreement that only develops hours into a live game would
        otherwise never get flagged. See mlb_matcher.game_flags()'s
        docstring for why this was a real bug, caught 2026-09-11/12."""
        self.matched.flags = mlb_matcher.game_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)
        _recompute_same_venue(
            self, arb_scanner.same_venue_arb(self.matched.kalshi, config.KALSHI_FEE_COEF),
            out, threshold, now, market_data)


def _write_event(out, kind: str, game, combo: dict | None,
                 now: float, *, duration: float | None = None) -> None:
    """`game` is a LiveGame, LiveTotal, or LiveSpread — all it touches is
    `.matched.game_key`, `.matched.flags`, and `.window_peak`, which every
    one of the three has."""
    rec = {
        "t": round(now, 3), "kind": kind, "game_key": game.matched.game_key,
        "flags": list(game.matched.flags),
        "net_edge": combo["net_edge"] if combo else None,
        "direction": combo.get("direction") if combo else None,
        "leg_1": combo.get("leg_1") if combo else None,
        "leg_1_ref": combo.get("leg_1_ref") if combo else None,
        "leg_1_price": combo.get("leg_1_price") if combo else None,
        "leg_2": combo.get("leg_2") if combo else None,
        "leg_2_ref": combo.get("leg_2_ref") if combo else None,
        "leg_2_price": combo.get("leg_2_price") if combo else None,
        "kalshi_ask_size": combo.get("kalshi_ask_size") if combo else None,
    }
    # Game period when the event happened (2026-10-12): data to check
    # whether gaps cluster around breaks / scoring moments.
    if _GAME_STATE is not None:
        try:
            st = _GAME_STATE.state(getattr(game, "pm_slug", None))
            if st is not None:
                rec["period"] = st[0]
        except Exception:  # noqa: BLE001 - never break logging
            pass
    if duration is not None:
        rec["duration_s"] = round(duration, 1)
        rec["peak_edge"] = game.window_peak
        # Per-window tradeability (2026-10-11). The `flags` above are only
        # the CLOSING tick's - and the stale-quote / thin-book checks only
        # run while the edge is above threshold, so a window that was
        # flagged STALE/THIN the whole time it was open can still close
        # with flags == [] and read as "clean". These count what the
        # execution path actually saw on every tick it evaluated.
        if getattr(game, "win_ticks", None) is not None:
            rec["exec_ticks"] = game.win_ticks
            rec["exec_clean_ticks"] = game.win_clean_ticks
            rec["exec_block_reasons"] = dict(game.win_blocks.most_common(4))
    out.write(json.dumps(rec) + "\n")
    out.flush()


def build_live_games(matched_games: list) -> list[LiveGame]:
    return [LiveGame(m) for m in matched_games]


# --------------------------------------------------------------------------
# totals (over/under) and spread (run line) — added 2026-09-11.
#
# Structurally simpler than LiveGame: each MatchedTotal/MatchedSpread has
# ONE Kalshi ticker and ONE Polymarket US slug (the market on each venue is
# already a complete two-sided instrument — see bot/mlb_ingest.py), not two
# Kalshi tickers, so there's no "which team does this ticker belong to"
# branch. Both still duck-type the same protocol LiveGame does
# (update_kalshi/update_polymarket/recompute), so run() below can dispatch
# all three kinds through the same by-ticker / by-slug maps and the same
# pair of WebSocket connections.
# --------------------------------------------------------------------------

class LiveTotal:
    """Wraps one bot.mlb_matcher.MatchedTotal, keeping its over/under `.ask`
    fields updated live and tracking window state, exactly like LiveGame."""

    def __init__(self, matched):
        self.matched = matched
        # Kalshi sides start out carrying whatever `.ask_size` mlb_ingest.py
        # set from the REST `yes_ask_size_fp` field at startup ingest - the
        # SAME field bot/report.py already warns is untrustworthy for MLB
        # (see its _SIZE_WARNING). Reset to None here so a side that
        # update_kalshi() hasn't touched yet reports "unknown", not a
        # phantom REST-inflated number, in any window logged before its
        # first live update. Real bug found live 2026-09-12/13: a handful
        # of "clean" (unflagged) windows that night carried Kalshi sizes
        # in the thousands-to-tens-of-thousands (one over 74,000, all with
        # a live_windows duration under 1s) - the same inflated-REST-size
        # pattern bot/report.py documents, leaking through here instead of
        # being genuinely WS-derived. Polymarket sides don't need this:
        # mlb_ingest.py never sets an initial ask_size for them.
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        # one Kalshi ticker prices BOTH sides at once: yes=over, no=under
        over = self.matched.kalshi.sides["over"]
        under = self.matched.kalshi.sides["under"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        over.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        over.ask_size = yes_ask[1] if yes_ask else None
        under.ask = round(no_ask[0] / 100, 4) if no_ask else None
        under.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        # long=Over, short=Under — fixed for totals, no decoding needed
        over = self.matched.polymarket.sides["over"]
        under = self.matched.polymarket.sides["under"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        over.ask = long_ask[0] if long_ask else None
        over.ask_size = long_ask[1] if long_ask else None
        under.ask = short_ask[0] if short_ask else None
        under.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        # re-derive flags from live asks, not the ingest-time snapshot -
        # see LiveGame.recompute()'s docstring
        self.matched.flags = mlb_matcher.total_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_total_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


class LiveSpread:
    """Wraps one bot.mlb_matcher.MatchedSpread. Unlike totals, WHICH
    physical Polymarket side ("long"/"short") prices "cover" is not fixed —
    it flips per market (see bot/mlb_ingest.py's module note above
    NormalizedSpread) — so update_polymarket reads
    matched.polymarket.cover_is_long, decided once at ingest time, rather
    than re-deciding anything here."""

    def __init__(self, matched):
        self.matched = matched
        # Kalshi sides start out carrying whatever `.ask_size` mlb_ingest.py
        # set from the REST `yes_ask_size_fp` field at startup ingest - the
        # SAME field bot/report.py already warns is untrustworthy for MLB
        # (see its _SIZE_WARNING). Reset to None here so a side that
        # update_kalshi() hasn't touched yet reports "unknown", not a
        # phantom REST-inflated number, in any window logged before its
        # first live update. Real bug found live 2026-09-12/13: a handful
        # of "clean" (unflagged) windows that night carried Kalshi sizes
        # in the thousands-to-tens-of-thousands (one over 74,000, all with
        # a live_windows duration under 1s) - the same inflated-REST-size
        # pattern bot/report.py documents, leaking through here instead of
        # being genuinely WS-derived. Polymarket sides don't need this:
        # mlb_ingest.py never sets an initial ask_size for them.
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        # one Kalshi ticker prices both sides at once: yes=cover, no=no_cover
        cover = self.matched.kalshi.sides["cover"]
        no_cover = self.matched.kalshi.sides["no_cover"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        cover.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        cover.ask_size = yes_ask[1] if yes_ask else None
        no_cover.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no_cover.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        cover = self.matched.polymarket.sides["cover"]
        no_cover = self.matched.polymarket.sides["no_cover"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        cover_ask, no_cover_ask = (
            (long_ask, short_ask) if self.matched.polymarket.cover_is_long
            else (short_ask, long_ask)
        )
        cover.ask = cover_ask[0] if cover_ask else None
        cover.ask_size = cover_ask[1] if cover_ask else None
        no_cover.ask = no_cover_ask[0] if no_cover_ask else None
        no_cover.ask_size = no_cover_ask[1] if no_cover_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = mlb_matcher.spread_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_spread_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


# --------------------------------------------------------------------------
# first 5 innings (F5) — added 2026-09-11. Same shape as totals/spread
# above (one Kalshi ticker, one Polymarket US slug per match), just on the
# F5 window. LiveF5Winner's sides are already named "yes"/"no" (mirroring
# Kalshi's own yes/no contract naming - see the module note above
# NormalizedF5Winner in bot/mlb_ingest.py for why F5 winner needs a third,
# tie, proposition at all), and - unlike LiveF5Spread - Polymarket US's
# "long" side IS always the Yes outcome here (confirmed live: both
# physical marketSides on an F5 winner market carry the SAME team tag,
# it's not a complementary team-vs-team pair like spread), so no
# cover_is_long-style decode is needed for the winner market.
# --------------------------------------------------------------------------

class LiveF5Winner:
    """Wraps one bot.mlb_matcher.MatchedF5Winner."""

    def __init__(self, matched):
        self.matched = matched
        # Kalshi sides start out carrying whatever `.ask_size` mlb_ingest.py
        # set from the REST `yes_ask_size_fp` field at startup ingest - the
        # SAME field bot/report.py already warns is untrustworthy for MLB
        # (see its _SIZE_WARNING). Reset to None here so a side that
        # update_kalshi() hasn't touched yet reports "unknown", not a
        # phantom REST-inflated number, in any window logged before its
        # first live update. Real bug found live 2026-09-12/13: a handful
        # of "clean" (unflagged) windows that night carried Kalshi sizes
        # in the thousands-to-tens-of-thousands (one over 74,000, all with
        # a live_windows duration under 1s) - the same inflated-REST-size
        # pattern bot/report.py documents, leaking through here instead of
        # being genuinely WS-derived. Polymarket sides don't need this:
        # mlb_ingest.py never sets an initial ask_size for them.
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        yes = self.matched.kalshi.sides["yes"]
        no = self.matched.kalshi.sides["no"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        yes.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        yes.ask_size = yes_ask[1] if yes_ask else None
        no.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        # long is always the Yes outcome for F5 winner - confirmed live,
        # not a pos/neg-style decode like spread
        yes = self.matched.polymarket.sides["yes"]
        no = self.matched.polymarket.sides["no"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        yes.ask = long_ask[0] if long_ask else None
        yes.ask_size = long_ask[1] if long_ask else None
        no.ask = short_ask[0] if short_ask else None
        no.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = mlb_matcher.f5_winner_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_f5_winner_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


class LiveF5Total:
    """Wraps one bot.mlb_matcher.MatchedF5Total - identical shape to LiveTotal."""

    def __init__(self, matched):
        self.matched = matched
        # Kalshi sides start out carrying whatever `.ask_size` mlb_ingest.py
        # set from the REST `yes_ask_size_fp` field at startup ingest - the
        # SAME field bot/report.py already warns is untrustworthy for MLB
        # (see its _SIZE_WARNING). Reset to None here so a side that
        # update_kalshi() hasn't touched yet reports "unknown", not a
        # phantom REST-inflated number, in any window logged before its
        # first live update. Real bug found live 2026-09-12/13: a handful
        # of "clean" (unflagged) windows that night carried Kalshi sizes
        # in the thousands-to-tens-of-thousands (one over 74,000, all with
        # a live_windows duration under 1s) - the same inflated-REST-size
        # pattern bot/report.py documents, leaking through here instead of
        # being genuinely WS-derived. Polymarket sides don't need this:
        # mlb_ingest.py never sets an initial ask_size for them.
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        over = self.matched.kalshi.sides["over"]
        under = self.matched.kalshi.sides["under"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        over.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        over.ask_size = yes_ask[1] if yes_ask else None
        under.ask = round(no_ask[0] / 100, 4) if no_ask else None
        under.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        over = self.matched.polymarket.sides["over"]
        under = self.matched.polymarket.sides["under"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        over.ask = long_ask[0] if long_ask else None
        over.ask_size = long_ask[1] if long_ask else None
        under.ask = short_ask[0] if short_ask else None
        under.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = mlb_matcher.f5_total_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_f5_total_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


class LiveF5Spread:
    """Wraps one bot.mlb_matcher.MatchedF5Spread - identical shape to
    LiveSpread, including the cover_is_long decode (F5 spread has the SAME
    pos/neg-reads-backwards gotcha as full-game spread)."""

    def __init__(self, matched):
        self.matched = matched
        # Kalshi sides start out carrying whatever `.ask_size` mlb_ingest.py
        # set from the REST `yes_ask_size_fp` field at startup ingest - the
        # SAME field bot/report.py already warns is untrustworthy for MLB
        # (see its _SIZE_WARNING). Reset to None here so a side that
        # update_kalshi() hasn't touched yet reports "unknown", not a
        # phantom REST-inflated number, in any window logged before its
        # first live update. Real bug found live 2026-09-12/13: a handful
        # of "clean" (unflagged) windows that night carried Kalshi sizes
        # in the thousands-to-tens-of-thousands (one over 74,000, all with
        # a live_windows duration under 1s) - the same inflated-REST-size
        # pattern bot/report.py documents, leaking through here instead of
        # being genuinely WS-derived. Polymarket sides don't need this:
        # mlb_ingest.py never sets an initial ask_size for them.
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        cover = self.matched.kalshi.sides["cover"]
        no_cover = self.matched.kalshi.sides["no_cover"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        cover.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        cover.ask_size = yes_ask[1] if yes_ask else None
        no_cover.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no_cover.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        cover = self.matched.polymarket.sides["cover"]
        no_cover = self.matched.polymarket.sides["no_cover"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        cover_ask, no_cover_ask = (
            (long_ask, short_ask) if self.matched.polymarket.cover_is_long
            else (short_ask, long_ask)
        )
        cover.ask = cover_ask[0] if cover_ask else None
        cover.ask_size = cover_ask[1] if cover_ask else None
        no_cover.ask = no_cover_ask[0] if no_cover_ask else None
        no_cover.ask_size = no_cover_ask[1] if no_cover_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = mlb_matcher.f5_spread_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_f5_spread_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_f5_winners(matched_f5_winners: list) -> list[LiveF5Winner]:
    return [LiveF5Winner(m) for m in matched_f5_winners]


def build_live_f5_totals(matched_f5_totals: list) -> list[LiveF5Total]:
    return [LiveF5Total(m) for m in matched_f5_totals]


def build_live_f5_spreads(matched_f5_spreads: list) -> list[LiveF5Spread]:
    return [LiveF5Spread(m) for m in matched_f5_spreads]


# --------------------------------------------------------------------------
# College football (CFB) — a second SPORT, wired 2026-09-13. Same shapes as
# their MLB analogues: LiveCfbGame mirrors LiveGame (two Kalshi tickers),
# LiveCfbTotal mirrors LiveTotal, LiveCfbSpread mirrors LiveSpread
# (including the cover_is_long decode - CFB spread has the identical
# pos/neg-reads-backwards gotcha, see bot/cfb_ingest.py), and
# LiveCfbTeamTotal/LiveCfbOvertime both mirror LiveF5Winner's yes/no shape
# (Polymarket US's `long` is always Yes for CFB team_total too, confirmed
# live - no decode needed there either).
# --------------------------------------------------------------------------

class LiveCfbGame:
    """Wraps one bot.cfb_matcher.MatchedGame - identical shape to LiveGame."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0
        # same-venue arb check, added 2026-09-14 - see _recompute_same_venue
        self.sv_open_since: float | None = None
        self.sv_peak: float | None = None
        self.sv_peak_combo: dict | None = None
        self.sv_flags: list = []

    @property
    def kalshi_away_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.away].ref

    @property
    def kalshi_home_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.home].ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.sides[self.matched.away].ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        team = (self.matched.away if ticker == self.kalshi_away_ticker
               else self.matched.home)
        side = self.matched.kalshi.sides[team]
        ask = book.yes_ask()
        side.ask = round(ask[0] / 100, 4) if ask else None
        side.ask_size = ask[1] if ask else None

    def update_polymarket(self, book: PMBook) -> None:
        away_side = self.matched.polymarket.sides[self.matched.away]
        home_side = self.matched.polymarket.sides[self.matched.home]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        away_side.ask = long_ask[0] if long_ask else None
        away_side.ask_size = long_ask[1] if long_ask else None
        home_side.ask = short_ask[0] if short_ask else None
        home_side.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = cfb_matcher.game_flags(
            self.matched.kalshi, self.matched.polymarket)
        # risk_manager forwarded since 2026-10-09 - CFB moneyline is the
        # second family allowed to place real orders (see _EXECUTION_FEE_FN)
        _recompute_window(self, arb_scanner.best_cfb_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)
        _recompute_same_venue(
            self, arb_scanner.same_venue_arb(self.matched.kalshi, config.KALSHI_CFB_FEE_COEF),
            out, threshold, now, market_data)


def build_live_cfb_games(matched_games: list) -> list[LiveCfbGame]:
    return [LiveCfbGame(m) for m in matched_games]


class LiveCfbTotal:
    """Wraps one bot.cfb_matcher.MatchedTotal - identical shape to LiveTotal."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        over = self.matched.kalshi.sides["over"]
        under = self.matched.kalshi.sides["under"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        over.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        over.ask_size = yes_ask[1] if yes_ask else None
        under.ask = round(no_ask[0] / 100, 4) if no_ask else None
        under.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        over = self.matched.polymarket.sides["over"]
        under = self.matched.polymarket.sides["under"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        over.ask = long_ask[0] if long_ask else None
        over.ask_size = long_ask[1] if long_ask else None
        under.ask = short_ask[0] if short_ask else None
        under.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = cfb_matcher.total_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_cfb_total_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_cfb_totals(matched_totals: list) -> list[LiveCfbTotal]:
    return [LiveCfbTotal(m) for m in matched_totals]


class LiveCfbSpread:
    """Wraps one bot.cfb_matcher.MatchedSpread - identical shape to
    LiveSpread, including the cover_is_long decode (CFB spread has the
    SAME pos/neg-reads-backwards gotcha as MLB spread)."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        cover = self.matched.kalshi.sides["cover"]
        no_cover = self.matched.kalshi.sides["no_cover"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        cover.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        cover.ask_size = yes_ask[1] if yes_ask else None
        no_cover.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no_cover.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        cover = self.matched.polymarket.sides["cover"]
        no_cover = self.matched.polymarket.sides["no_cover"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        cover_ask, no_cover_ask = (
            (long_ask, short_ask) if self.matched.polymarket.cover_is_long
            else (short_ask, long_ask)
        )
        cover.ask = cover_ask[0] if cover_ask else None
        cover.ask_size = cover_ask[1] if cover_ask else None
        no_cover.ask = no_cover_ask[0] if no_cover_ask else None
        no_cover.ask_size = no_cover_ask[1] if no_cover_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = cfb_matcher.spread_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_cfb_spread_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_cfb_spreads(matched_spreads: list) -> list[LiveCfbSpread]:
    return [LiveCfbSpread(m) for m in matched_spreads]


class LiveCfbTeamTotal:
    """Wraps one bot.cfb_matcher.MatchedTeamTotal - same yes/no shape as
    LiveF5Winner. Polymarket US's `long` is always Yes for CFB team_total
    too (confirmed live, see bot/cfb_ingest.py) - no decode needed."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        yes = self.matched.kalshi.sides["yes"]
        no = self.matched.kalshi.sides["no"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        yes.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        yes.ask_size = yes_ask[1] if yes_ask else None
        no.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        yes = self.matched.polymarket.sides["yes"]
        no = self.matched.polymarket.sides["no"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        yes.ask = long_ask[0] if long_ask else None
        yes.ask_size = long_ask[1] if long_ask else None
        no.ask = short_ask[0] if short_ask else None
        no.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = cfb_matcher.team_total_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_cfb_team_total_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_cfb_team_totals(matched_team_totals: list) -> list[LiveCfbTeamTotal]:
    return [LiveCfbTeamTotal(m) for m in matched_team_totals]


class LiveCfbOvertime:
    """Wraps one bot.cfb_matcher.MatchedOvertime - same yes/no shape as
    LiveF5Winner, minus team (overtime has no team dimension)."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        yes = self.matched.kalshi.sides["yes"]
        no = self.matched.kalshi.sides["no"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        yes.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        yes.ask_size = yes_ask[1] if yes_ask else None
        no.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        yes = self.matched.polymarket.sides["yes"]
        no = self.matched.polymarket.sides["no"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        yes.ask = long_ask[0] if long_ask else None
        yes.ask_size = long_ask[1] if long_ask else None
        no.ask = short_ask[0] if short_ask else None
        no.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = cfb_matcher.overtime_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_cfb_overtime_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_cfb_overtimes(matched_overtimes: list) -> list[LiveCfbOvertime]:
    return [LiveCfbOvertime(m) for m in matched_overtimes]


# NFL — a THIRD SPORT, wired 2026-09-13. Same shapes as
# their MLB analogues: LiveNflGame mirrors LiveGame (two Kalshi tickers),
# LiveNflTotal mirrors LiveTotal, LiveNflSpread mirrors LiveSpread
# (including the cover_is_long decode - NFL spread has the identical
# pos/neg-reads-backwards gotcha, see bot/nfl_ingest.py), and
# LiveNflTeamTotal/LiveNflOvertime both mirror LiveF5Winner's yes/no shape
# (Polymarket US's `long` is always Yes for NFL team_total too, confirmed
# live - no decode needed there either).
# --------------------------------------------------------------------------

class LiveNflGame:
    """Wraps one bot.nfl_matcher.MatchedGame - identical shape to LiveGame."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0
        # same-venue arb check, added 2026-09-14 - see _recompute_same_venue
        self.sv_open_since: float | None = None
        self.sv_peak: float | None = None
        self.sv_peak_combo: dict | None = None
        self.sv_flags: list = []

    @property
    def kalshi_away_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.away].ref

    @property
    def kalshi_home_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.home].ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.sides[self.matched.away].ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        team = (self.matched.away if ticker == self.kalshi_away_ticker
               else self.matched.home)
        side = self.matched.kalshi.sides[team]
        ask = book.yes_ask()
        side.ask = round(ask[0] / 100, 4) if ask else None
        side.ask_size = ask[1] if ask else None

    def update_polymarket(self, book: PMBook) -> None:
        away_side = self.matched.polymarket.sides[self.matched.away]
        home_side = self.matched.polymarket.sides[self.matched.home]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        away_side.ask = long_ask[0] if long_ask else None
        away_side.ask_size = long_ask[1] if long_ask else None
        home_side.ask = short_ask[0] if short_ask else None
        home_side.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_matcher.game_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_nfl_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)
        _recompute_same_venue(
            self, arb_scanner.same_venue_arb(self.matched.kalshi, config.KALSHI_NFL_FEE_COEF),
            out, threshold, now, market_data)


def build_live_nfl_games(matched_games: list) -> list[LiveNflGame]:
    return [LiveNflGame(m) for m in matched_games]


class LiveNflTotal:
    """Wraps one bot.nfl_matcher.MatchedTotal - identical shape to LiveTotal."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        over = self.matched.kalshi.sides["over"]
        under = self.matched.kalshi.sides["under"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        over.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        over.ask_size = yes_ask[1] if yes_ask else None
        under.ask = round(no_ask[0] / 100, 4) if no_ask else None
        under.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        over = self.matched.polymarket.sides["over"]
        under = self.matched.polymarket.sides["under"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        over.ask = long_ask[0] if long_ask else None
        over.ask_size = long_ask[1] if long_ask else None
        under.ask = short_ask[0] if short_ask else None
        under.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_matcher.total_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_nfl_total_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_nfl_totals(matched_totals: list) -> list[LiveNflTotal]:
    return [LiveNflTotal(m) for m in matched_totals]


class LiveNflSpread:
    """Wraps one bot.nfl_matcher.MatchedSpread - identical shape to
    LiveSpread, including the cover_is_long decode (NFL spread has the
    SAME pos/neg-reads-backwards gotcha as MLB spread)."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        cover = self.matched.kalshi.sides["cover"]
        no_cover = self.matched.kalshi.sides["no_cover"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        cover.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        cover.ask_size = yes_ask[1] if yes_ask else None
        no_cover.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no_cover.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        cover = self.matched.polymarket.sides["cover"]
        no_cover = self.matched.polymarket.sides["no_cover"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        cover_ask, no_cover_ask = (
            (long_ask, short_ask) if self.matched.polymarket.cover_is_long
            else (short_ask, long_ask)
        )
        cover.ask = cover_ask[0] if cover_ask else None
        cover.ask_size = cover_ask[1] if cover_ask else None
        no_cover.ask = no_cover_ask[0] if no_cover_ask else None
        no_cover.ask_size = no_cover_ask[1] if no_cover_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_matcher.spread_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_nfl_spread_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_nfl_spreads(matched_spreads: list) -> list[LiveNflSpread]:
    return [LiveNflSpread(m) for m in matched_spreads]


class LiveNflTeamTotal:
    """Wraps one bot.nfl_matcher.MatchedTeamTotal - same yes/no shape as
    LiveF5Winner. Polymarket US's `long` is always Yes for NFL team_total
    too (confirmed live, see bot/nfl_ingest.py) - no decode needed."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        yes = self.matched.kalshi.sides["yes"]
        no = self.matched.kalshi.sides["no"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        yes.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        yes.ask_size = yes_ask[1] if yes_ask else None
        no.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        yes = self.matched.polymarket.sides["yes"]
        no = self.matched.polymarket.sides["no"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        yes.ask = long_ask[0] if long_ask else None
        yes.ask_size = long_ask[1] if long_ask else None
        no.ask = short_ask[0] if short_ask else None
        no.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_matcher.team_total_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_nfl_team_total_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_nfl_team_totals(matched_team_totals: list) -> list[LiveNflTeamTotal]:
    return [LiveNflTeamTotal(m) for m in matched_team_totals]


class LiveNflOvertime:
    """Wraps one bot.nfl_matcher.MatchedOvertime - same yes/no shape as
    LiveF5Winner, minus team (overtime has no team dimension)."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        yes = self.matched.kalshi.sides["yes"]
        no = self.matched.kalshi.sides["no"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        yes.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        yes.ask_size = yes_ask[1] if yes_ask else None
        no.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        yes = self.matched.polymarket.sides["yes"]
        no = self.matched.polymarket.sides["no"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        yes.ask = long_ask[0] if long_ask else None
        yes.ask_size = long_ask[1] if long_ask else None
        no.ask = short_ask[0] if short_ask else None
        no.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_matcher.overtime_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_nfl_overtime_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_nfl_overtimes(matched_overtimes: list) -> list[LiveNflOvertime]:
    return [LiveNflOvertime(m) for m in matched_overtimes]


# --------------------------------------------------------------------------
# NFL 1st Half — a fourth NFL market WINDOW, wired 2026-09-13. Same shapes
# as the full-game NFL families above: LiveNflFirstHalfWinner mirrors
# LiveF5Winner's yes/no shape, LiveNflFirstHalfSpread mirrors LiveSpread
# (cover_is_long decode - same pos/neg-reads-backwards gotcha, see
# bot/nfl_ingest.py), LiveNflFirstHalfTotal mirrors LiveTotal (combined
# over/under), and LiveNflFirstHalfTeamTotal mirrors LiveCfbTeamTotal's
# yes/no shape (Polymarket US's `long` is always Yes for team total,
# confirmed live - no decode needed). This closes the real gap identified
# 2026-09-13: bot/main.py's REST polling loop had grown to a ~2-minute
# full cycle across ~35 market families while this fast WebSocket path
# still only watched MLB's 6 + CFB's 5 + NFL full-game's 5 = 16 families -
# leaving NFL 1st Half and NFL quarters/2nd-half with NO real-time
# coverage at all, so any human-executable window shorter than that
# ~2-minute REST cadence in one of those thirteen families was invisible
# to every tool in this codebase. This bullet + the LivePeriod* classes
# below close that gap for both.
# --------------------------------------------------------------------------

class LiveNflFirstHalfWinner:
    """Wraps one bot.nfl_matcher.MatchedFirstHalfWinner - same yes/no shape
    as LiveF5Winner."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        yes = self.matched.kalshi.sides["yes"]
        no = self.matched.kalshi.sides["no"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        yes.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        yes.ask_size = yes_ask[1] if yes_ask else None
        no.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        yes = self.matched.polymarket.sides["yes"]
        no = self.matched.polymarket.sides["no"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        yes.ask = long_ask[0] if long_ask else None
        yes.ask_size = long_ask[1] if long_ask else None
        no.ask = short_ask[0] if short_ask else None
        no.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_matcher.first_half_winner_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(
            self, arb_scanner.best_nfl_first_half_winner_combo(self.matched),
            out, threshold, now,
                          market_data, risk_manager)


def build_live_nfl_first_half_winners(matched_list: list) -> list[LiveNflFirstHalfWinner]:
    return [LiveNflFirstHalfWinner(m) for m in matched_list]


class LiveNflFirstHalfSpread:
    """Wraps one bot.nfl_matcher.MatchedFirstHalfSpread - identical shape to
    LiveSpread, including the cover_is_long decode."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        cover = self.matched.kalshi.sides["cover"]
        no_cover = self.matched.kalshi.sides["no_cover"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        cover.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        cover.ask_size = yes_ask[1] if yes_ask else None
        no_cover.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no_cover.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        cover = self.matched.polymarket.sides["cover"]
        no_cover = self.matched.polymarket.sides["no_cover"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        cover_ask, no_cover_ask = (
            (long_ask, short_ask) if self.matched.polymarket.cover_is_long
            else (short_ask, long_ask)
        )
        cover.ask = cover_ask[0] if cover_ask else None
        cover.ask_size = cover_ask[1] if cover_ask else None
        no_cover.ask = no_cover_ask[0] if no_cover_ask else None
        no_cover.ask_size = no_cover_ask[1] if no_cover_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_matcher.first_half_spread_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(
            self, arb_scanner.best_nfl_first_half_spread_combo(self.matched),
            out, threshold, now,
                          market_data, risk_manager)


def build_live_nfl_first_half_spreads(matched_list: list) -> list[LiveNflFirstHalfSpread]:
    return [LiveNflFirstHalfSpread(m) for m in matched_list]


class LiveNflFirstHalfTotal:
    """Wraps one bot.nfl_matcher.MatchedFirstHalfTotal - identical shape to
    LiveTotal (combined over/under)."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        over = self.matched.kalshi.sides["over"]
        under = self.matched.kalshi.sides["under"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        over.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        over.ask_size = yes_ask[1] if yes_ask else None
        under.ask = round(no_ask[0] / 100, 4) if no_ask else None
        under.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        over = self.matched.polymarket.sides["over"]
        under = self.matched.polymarket.sides["under"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        over.ask = long_ask[0] if long_ask else None
        over.ask_size = long_ask[1] if long_ask else None
        under.ask = short_ask[0] if short_ask else None
        under.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_matcher.first_half_total_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(
            self, arb_scanner.best_nfl_first_half_total_combo(self.matched),
            out, threshold, now,
                          market_data, risk_manager)


def build_live_nfl_first_half_totals(matched_list: list) -> list[LiveNflFirstHalfTotal]:
    return [LiveNflFirstHalfTotal(m) for m in matched_list]


class LiveNflFirstHalfTeamTotal:
    """Wraps one bot.nfl_matcher.MatchedFirstHalfTeamTotal - same yes/no
    shape as LiveF5Winner/LiveCfbTeamTotal."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        yes = self.matched.kalshi.sides["yes"]
        no = self.matched.kalshi.sides["no"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        yes.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        yes.ask_size = yes_ask[1] if yes_ask else None
        no.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        yes = self.matched.polymarket.sides["yes"]
        no = self.matched.polymarket.sides["no"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        yes.ask = long_ask[0] if long_ask else None
        yes.ask_size = long_ask[1] if long_ask else None
        no.ask = short_ask[0] if short_ask else None
        no.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_matcher.first_half_team_total_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(
            self, arb_scanner.best_nfl_first_half_team_total_combo(self.matched),
            out, threshold, now,
                          market_data, risk_manager)


def build_live_nfl_first_half_team_totals(matched_list: list) -> list[LiveNflFirstHalfTeamTotal]:
    return [LiveNflFirstHalfTeamTotal(m) for m in matched_list]


# --------------------------------------------------------------------------
# NFL Quarters (1st-4th) + 2nd Half — a fifth-through-ninth NFL market
# WINDOW, wired 2026-09-13, same day as the coverage gap above was found.
# bot/nfl_periods.py itself is ONE parametrized module instead of five
# hand-written families (see that module's docstring for why); these three
# Live wrapper classes follow the identical discipline instead of writing
# fifteen near-duplicate Live classes - each wraps one Matched* object and
# reads `matched.period` to call the right nfl_periods.*_flags()/best_
# period_*_combo() functions, exactly the way nfl_periods.py's own
# match_period_*() functions take a `period` argument instead of being
# copy-pasted five times.
# --------------------------------------------------------------------------

class LivePeriodWinner:
    """Wraps one bot.nfl_periods.MatchedPeriodWinner - same yes/no shape as
    LiveF5Winner/LiveNflFirstHalfWinner, for any of the five periods."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        yes = self.matched.kalshi.sides["yes"]
        no = self.matched.kalshi.sides["no"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        yes.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        yes.ask_size = yes_ask[1] if yes_ask else None
        no.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        yes = self.matched.polymarket.sides["yes"]
        no = self.matched.polymarket.sides["no"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        yes.ask = long_ask[0] if long_ask else None
        yes.ask_size = long_ask[1] if long_ask else None
        no.ask = short_ask[0] if short_ask else None
        no.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_periods.period_winner_flags(
            self.matched.kalshi, self.matched.polymarket, self.matched.period)
        _recompute_window(
            self, nfl_periods.best_period_winner_combo(self.matched),
            out, threshold, now,
                          market_data, risk_manager)


def build_live_period_winners(matched_list: list) -> list[LivePeriodWinner]:
    return [LivePeriodWinner(m) for m in matched_list]


class LivePeriodSpread:
    """Wraps one bot.nfl_periods.MatchedPeriodSpread - identical shape to
    LiveSpread, including the cover_is_long decode, for any period."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        cover = self.matched.kalshi.sides["cover"]
        no_cover = self.matched.kalshi.sides["no_cover"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        cover.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        cover.ask_size = yes_ask[1] if yes_ask else None
        no_cover.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no_cover.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        cover = self.matched.polymarket.sides["cover"]
        no_cover = self.matched.polymarket.sides["no_cover"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        cover_ask, no_cover_ask = (
            (long_ask, short_ask) if self.matched.polymarket.cover_is_long
            else (short_ask, long_ask)
        )
        cover.ask = cover_ask[0] if cover_ask else None
        cover.ask_size = cover_ask[1] if cover_ask else None
        no_cover.ask = no_cover_ask[0] if no_cover_ask else None
        no_cover.ask_size = no_cover_ask[1] if no_cover_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_periods.period_spread_flags(
            self.matched.kalshi, self.matched.polymarket, self.matched.period)
        _recompute_window(
            self, nfl_periods.best_period_spread_combo(self.matched),
            out, threshold, now,
                          market_data, risk_manager)


def build_live_period_spreads(matched_list: list) -> list[LivePeriodSpread]:
    return [LivePeriodSpread(m) for m in matched_list]


class LivePeriodTotal:
    """Wraps one bot.nfl_periods.MatchedPeriodTotal - identical shape to
    LiveTotal (combined over/under), for any period."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        over = self.matched.kalshi.sides["over"]
        under = self.matched.kalshi.sides["under"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        over.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        over.ask_size = yes_ask[1] if yes_ask else None
        under.ask = round(no_ask[0] / 100, 4) if no_ask else None
        under.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        over = self.matched.polymarket.sides["over"]
        under = self.matched.polymarket.sides["under"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        over.ask = long_ask[0] if long_ask else None
        over.ask_size = long_ask[1] if long_ask else None
        under.ask = short_ask[0] if short_ask else None
        under.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = nfl_periods.period_total_flags(
            self.matched.kalshi, self.matched.polymarket, self.matched.period)
        _recompute_window(
            self, nfl_periods.best_period_total_combo(self.matched),
            out, threshold, now,
                          market_data, risk_manager)


def build_live_period_totals(matched_list: list) -> list[LivePeriodTotal]:
    return [LivePeriodTotal(m) for m in matched_list]


# --------------------------------------------------------------------------
# Tennis (ATP + WTA) — a FOURTH SPORT, wired 2026-09-14 the SAME cycle it
# was built, not deferred — a deliberate change from this codebase's usual
# staging (every other sport proved the polling layer live first, then
# wired streaming later once asked). That deferral is exactly what let a
# real detection-coverage gap grow across CFB/NFL 1st Half/NFL periods
# before anyone measured it (see this module's own docstring above the
# NFL 1st Half section) — tennis skips straight to full coverage instead
# of repeating that mistake a fourth time.
#
# Four Live classes cover all six families: LiveTennisMatch and
# LiveTennisSetWinner mirror LiveGame's two-Kalshi-ticker/one-PM-slug
# shape (tennis has no home/away, so `matched.player_a`/`player_b` play
# the role `matched.away`/`matched.home` do elsewhere) - LiveTennisTotal
# and LiveTennisSpread mirror LiveTotal/LiveSpread exactly and are reused
# UNCHANGED for both of each family's two `unit`s (game_total/total_sets,
# game_spread/set_spread) since the wire shape doesn't depend on unit at
# all, only which Kalshi series it came from - matching tennis_ingest.py's
# own choice not to duplicate across units.
#
# *** See bot/tennis_resolution.py before ever treating a LiveTennisMatch
# window as executable: match winner has a confirmed retirement-
# settlement mismatch (Polymarket US pays the opponent $1.00 outright;
# Kalshi settles to an Exchange-discretion "fair price" estimate) that
# is NOT reflected in .flags at all, because it's structural (true for
# every match), not a per-match signal. This module is detection only
# regardless (see the module's top docstring) - the extra caution here is
# about not being misled by a big-looking edge on this ONE family, not
# about executing anything now. ***
# --------------------------------------------------------------------------

def _update_tennis_player_sides(pm_record, book: PMBook) -> None:
    """
    Route a Polymarket US tennis book's long/short asks onto the record's
    two PLAYER-keyed sides by each side's own ingest-time `price_source`
    ("pmus_long_quote"/"pmus_short_quote"), never by player_a/player_b.

    REAL BUG fixed 2026-10-09: LiveTennisMatch/LiveTennisSetWinner used to
    assign long -> player_a and short -> player_b, but player_a/player_b
    are ALPHABETICAL (bot/tennis_ingest.py) while Polymarket's long side is
    whichever player that market lists first - so whenever the
    alphabetically-first player was on the SHORT side, the two players'
    live prices were swapped. Seen live: ATP Fery vs Khachanov showed
    Kalshi Fery 0.27 / Khachanov 0.74 against a "Polymarket" Fery 0.74 /
    Khachanov 0.27 - an exact mirror and a fake 47c DISAGREEMENT - while
    Polymarket's real long side (Khachanov) was ~0.80. Same fix the +EV
    side already got for bot/ev_live.py (see CLAUDE.md, tennis +EV).
    """
    long_ask = book.long_ask()
    short_ask = book.short_ask()
    for side in pm_record.sides.values():
        if side.price_source == "pmus_long_quote":
            quote = long_ask
        elif side.price_source == "pmus_short_quote":
            quote = short_ask
        else:  # pragma: no cover - every tennis PM normalizer sets one of the two
            continue
        side.ask = quote[0] if quote else None
        side.ask_size = quote[1] if quote else None


class LiveTennisMatch:
    """Wraps one bot.tennis_matcher.MatchedMatch - same two-ticker shape
    as LiveGame, with `player_a`/`player_b` standing in for `away`/`home`."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0
        # same-venue arb check, added 2026-09-14 - see _recompute_same_venue
        self.sv_open_since: float | None = None
        self.sv_peak: float | None = None
        self.sv_peak_combo: dict | None = None
        self.sv_flags: list = []

    @property
    def kalshi_away_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.player_a].ref

    @property
    def kalshi_home_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.player_b].ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.sides[self.matched.player_a].ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        player = (self.matched.player_a if ticker == self.kalshi_away_ticker
                 else self.matched.player_b)
        side = self.matched.kalshi.sides[player]
        ask = book.yes_ask()
        side.ask = round(ask[0] / 100, 4) if ask else None
        side.ask_size = ask[1] if ask else None

    def update_polymarket(self, book: PMBook) -> None:
        _update_tennis_player_sides(self.matched.polymarket, book)

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = tennis_matcher.match_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_tennis_match_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)
        _recompute_same_venue(
            self, arb_scanner.same_venue_arb(self.matched.kalshi, config.KALSHI_TENNIS_FEE_COEF),
            out, threshold, now, market_data)


def build_live_tennis_matches(matched_list: list) -> list[LiveTennisMatch]:
    return [LiveTennisMatch(m) for m in matched_list]


class LiveTennisTotal:
    """Wraps one bot.tennis_matcher.MatchedTotal - identical shape to
    LiveTotal, reused UNCHANGED for both `unit`s (game_total/total_sets)."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        over = self.matched.kalshi.sides["over"]
        under = self.matched.kalshi.sides["under"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        over.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        over.ask_size = yes_ask[1] if yes_ask else None
        under.ask = round(no_ask[0] / 100, 4) if no_ask else None
        under.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        over = self.matched.polymarket.sides["over"]
        under = self.matched.polymarket.sides["under"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        over.ask = long_ask[0] if long_ask else None
        over.ask_size = long_ask[1] if long_ask else None
        under.ask = short_ask[0] if short_ask else None
        under.ask_size = short_ask[1] if short_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = tennis_matcher.total_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_tennis_total_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_tennis_totals(matched_list: list) -> list[LiveTennisTotal]:
    return [LiveTennisTotal(m) for m in matched_list]


class LiveTennisSpread:
    """Wraps one bot.tennis_matcher.MatchedSpread - identical shape to
    LiveSpread (including the subject_is_long decode, tennis's own
    pos/neg-reads-backwards gotcha - see bot/tennis_ingest.py), reused
    UNCHANGED for both `unit`s (game_spread/set_spread)."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0

    @property
    def kalshi_ticker(self) -> str:
        return self.matched.kalshi.event_ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.event_ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        cover = self.matched.kalshi.sides["cover"]
        no_cover = self.matched.kalshi.sides["no_cover"]
        yes_ask = book.yes_ask()
        no_ask = book.no_ask()
        cover.ask = round(yes_ask[0] / 100, 4) if yes_ask else None
        cover.ask_size = yes_ask[1] if yes_ask else None
        no_cover.ask = round(no_ask[0] / 100, 4) if no_ask else None
        no_cover.ask_size = no_ask[1] if no_ask else None

    def update_polymarket(self, book: PMBook) -> None:
        cover = self.matched.polymarket.sides["cover"]
        no_cover = self.matched.polymarket.sides["no_cover"]
        long_ask = book.long_ask()
        short_ask = book.short_ask()
        cover_ask, no_cover_ask = (
            (long_ask, short_ask) if self.matched.polymarket.subject_is_long
            else (short_ask, long_ask)
        )
        cover.ask = cover_ask[0] if cover_ask else None
        cover.ask_size = cover_ask[1] if cover_ask else None
        no_cover.ask = no_cover_ask[0] if no_cover_ask else None
        no_cover.ask_size = no_cover_ask[1] if no_cover_ask else None

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = tennis_matcher.spread_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_tennis_spread_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)


def build_live_tennis_spreads(matched_list: list) -> list[LiveTennisSpread]:
    return [LiveTennisSpread(m) for m in matched_list]


class LiveTennisSetWinner:
    """Wraps one bot.tennis_matcher.MatchedSetWinner - same two-ticker
    shape as LiveTennisMatch/LiveGame."""

    def __init__(self, matched):
        self.matched = matched
        for side in matched.kalshi.sides.values():
            side.ask_size = None
        self.window_open_since: float | None = None
        self.window_peak: float | None = None
        self.window_peak_combo: dict | None = None
        self.window_direction: str | None = None
        # persistence check, added 2026-09-14 (opt-in, see
        # config.PERSISTENCE_MIN_TICKS) - an edge seen only once before
        # vanishing sits here as "pending" instead of becoming a real,
        # logged window; see _recompute_window's docstring.
        self.pending_since: float | None = None
        self.pending_direction: str | None = None
        self.pending_peak: float | None = None
        self.pending_peak_combo: dict | None = None
        self.pending_ticks: int = 0
        # same-venue arb check, added 2026-09-14 - see _recompute_same_venue
        self.sv_open_since: float | None = None
        self.sv_peak: float | None = None
        self.sv_peak_combo: dict | None = None
        self.sv_flags: list = []

    @property
    def kalshi_away_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.player_a].ref

    @property
    def kalshi_home_ticker(self) -> str:
        return self.matched.kalshi.sides[self.matched.player_b].ref

    @property
    def pm_slug(self) -> str:
        return self.matched.polymarket.sides[self.matched.player_a].ref

    def update_kalshi(self, ticker: str, book: KalshiBook) -> None:
        player = (self.matched.player_a if ticker == self.kalshi_away_ticker
                 else self.matched.player_b)
        side = self.matched.kalshi.sides[player]
        ask = book.yes_ask()
        side.ask = round(ask[0] / 100, 4) if ask else None
        side.ask_size = ask[1] if ask else None

    def update_polymarket(self, book: PMBook) -> None:
        _update_tennis_player_sides(self.matched.polymarket, book)

    def recompute(self, out, threshold: float, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
        self.matched.flags = tennis_matcher.set_winner_flags(
            self.matched.kalshi, self.matched.polymarket)
        _recompute_window(self, arb_scanner.best_tennis_set_winner_combo(self.matched),
                          out, threshold, now,
                          market_data, risk_manager)
        _recompute_same_venue(
            self, arb_scanner.same_venue_arb(self.matched.kalshi, config.KALSHI_TENNIS_FEE_COEF),
            out, threshold, now, market_data)


def build_live_tennis_set_winners(matched_list: list) -> list[LiveTennisSetWinner]:
    return [LiveTennisSetWinner(m) for m in matched_list]


def _open_window(live, combo: dict, out, now: float,
                 market_data: dict | None = None, risk_manager=None) -> None:
    live.win_ticks = 0
    live.win_clean_ticks = 0
    live.win_blocks = collections.Counter()
    live.window_open_since = now
    live.window_peak = combo["net_edge"]
    live.window_peak_combo = combo
    live.window_direction = combo.get("direction")
    log.warning(
        "WINDOW OPEN  %s  edge %+.3f  %s @ %.3f + %s @ %.3f  "
        "kalshi_size ~%s%s",
        live.matched.game_key, combo["net_edge"], combo["leg_1"],
        combo["leg_1_price"], combo["leg_2"], combo["leg_2_price"],
        combo.get("kalshi_ask_size"),
        "  [FLAGGED]" if live.matched.flags else "")
    _write_event(out, "open", live, combo, now)
    _schedule_cross_venue_execution(live, combo, out, now, market_data)
    if risk_manager is not None:
        _maybe_execute(live, combo, risk_manager, now)


# The ONLY Live* classes allowed to place real orders, each with the fee
# formula the executor's fresh recheck must use for that sport. Added
# 2026-10-09 (Michael: "auto-trade CFB moneylines") - MLB moneyline was the
# only family before. Both are two-ticker moneyline shapes the executor
# already understands (Kalshi "yes" on one team + Polymarket on the other,
# long = away on both sports' Polymarket moneylines, confirmed in ingest).
_EXECUTION_FEE_FN = {
    LiveGame: arb_scanner.compute_mlb_fees,
    LiveCfbGame: arb_scanner.compute_cfb_fees,
}
# Expanded 2026-10-10 (Michael: "expand to more markets that is currently
# running"): every family whose order mapping can be DERIVED from its own
# streaming code (derive_exec_map below) may trade, with its sport's fees.
# LiveTennisMatch (ATP main tour + ATP Challenger + WTA match winner) was
# excluded at first: Polymarket US settles a mid-match retirement as a win
# for the opponent, Kalshi at a discretionary fair price (bot/tennis_
# resolution.py), so a retirement can turn the "locked" arb into a loss on
# one side. 2026-10-11 Michael explicitly chose "Allow trading match
# winners" - accepted as tail risk, like the MLB/NFL postponement-window
# difference - after being told it can lose most of that trade's stake.
for _cls in (LiveTotal, LiveSpread, LiveF5Winner, LiveF5Total, LiveF5Spread):
    _EXECUTION_FEE_FN[_cls] = arb_scanner.compute_mlb_fees
for _cls in (LiveCfbTotal, LiveCfbSpread, LiveCfbTeamTotal, LiveCfbOvertime):
    _EXECUTION_FEE_FN[_cls] = arb_scanner.compute_cfb_fees
for _cls in (LiveNflGame, LiveNflTotal, LiveNflSpread, LiveNflTeamTotal, LiveNflOvertime,
             LiveNflFirstHalfWinner, LiveNflFirstHalfSpread, LiveNflFirstHalfTotal,
             LiveNflFirstHalfTeamTotal, LivePeriodWinner, LivePeriodSpread,
             LivePeriodTotal):
    _EXECUTION_FEE_FN[_cls] = arb_scanner.compute_nfl_fees
for _cls in (LiveTennisMatch, LiveTennisTotal, LiveTennisSpread, LiveTennisSetWinner):
    _EXECUTION_FEE_FN[_cls] = arb_scanner.compute_tennis_fees


def _kalshi_tickers_of(live) -> list[str]:
    out = []
    for attr in ("kalshi_away_ticker", "kalshi_home_ticker", "kalshi_ticker"):
        try:
            t = getattr(live, attr, None)
        except Exception:  # noqa: BLE001 - a property can raise on odd shapes
            t = None
        if t and t not in out:
            out.append(t)
    return out


def derive_exec_map(live) -> dict | None:
    """
    Which real order each named side of this live object corresponds to,
    derived EMPIRICALLY from the object's own update_kalshi()/
    update_polymarket() (2026-10-10) rather than guessed from names - so the
    order mapping can never disagree with the prices the detector sees.

    On a deep copy: feed each Kalshi ticker a synthetic book whose YES ask
    is 0.37 and NO ask is 0.71, and the Polymarket slug a book whose long
    ask is 0.41 and short ask is 0.71; record which side received which.
    Returns {"kalshi": {side: (ticker, "yes"|"no")}, "pm": {side: (slug,
    "long"|"short")}}, or None if ANY side is unmapped or ambiguous - an
    object with no clean map never trades.
    """
    try:
        probe = copy.deepcopy(live)
        k_sides = probe.matched.kalshi.sides
        p_sides = probe.matched.polymarket.sides
        k_map: dict = {}
        for t in _kalshi_tickers_of(probe):
            for side in k_sides.values():
                side.ask = None
            book = KalshiBook(t)
            book.apply_snapshot({"market_ticker": t, "yes": [[29, 5]], "no": [[63, 7]]}, seq=1)
            probe.update_kalshi(t, book)
            for name, side in k_sides.items():
                kind = {0.37: "yes", 0.71: "no"}.get(side.ask)
                if kind is None:
                    continue
                if name in k_map or side.ref != t:
                    return None
                k_map[name] = (t, kind)
        slug = probe.pm_slug
        for side in p_sides.values():
            side.ask = None
        pm_book = PMBook(slug)
        pm_book.apply({"marketSlug": slug,
                       "bids": [{"px": {"value": "0.2900"}, "qty": "5.0"}],
                       "offers": [{"px": {"value": "0.4100"}, "qty": "9.0"}]})
        probe.update_polymarket(pm_book)
        p_map: dict = {}
        for name, side in p_sides.items():
            kind = {0.41: "long", 0.71: "short"}.get(side.ask)
            if kind is None or side.ref != slug:
                return None
            p_map[name] = (slug, kind)
        if set(k_map) != set(k_sides) or set(p_map) != set(p_sides):
            return None
        if len(set(p_map.values())) != len(p_map):
            return None
        return {"kalshi": k_map, "pm": p_map}
    except Exception:  # noqa: BLE001 - unmappable shape -> never trades
        return None


_FLAG_KINDS = ("STALE QUOTE", "STALE PRICE", "THIN BOOK", "DISAGREEMENT")


def _flag_kind(flag: str) -> str:
    """Short category of a flag for counting: one of _FLAG_KINDS, else the
    flag's leading word (e.g. "polymarket_us"/"kalshi" ingest notes,
    "Kalshi"/"Polymarket" resolution-drift notes)."""
    for kind in _FLAG_KINDS:
        if flag.startswith(kind):
            return kind
    return (flag.split(":", 1)[0].split() or ["?"])[0]


def _maybe_execute(live, combo: dict, risk_manager, now: float) -> None:
    """
    Decide whether THIS tick is worth a real execution attempt (2026-10-10,
    Michael: "lets do all three"). Called on the window's opening tick AND
    on every later tick it stays open in the same direction - windows are
    almost never clean on their opening tick (5 of 3,120 in a ~23h sample)
    but often become clean partway through (42 of 1,069 were clean at
    close in one ~70-minute stretch). Cheap pre-filters only - the executor
    re-applies the flag gate, recheck, sizing and dedup itself:
      - only allow-listed families (_EXECUTION_FEE_FN);
      - the same flag gate the executor uses (so a flagged tick costs
        nothing and logs nothing);
      - at most one attempt per ARB_RETRY_COOLDOWN_S per live object.
    """
    if type(live) not in _EXECUTION_FEE_FN:
        return
    if _MAKER is not None and _MAKER.has_order(live.matched.game_key):
        return          # maker mode owns this game right now (no double-trading)
    if not hasattr(live, "exec_map"):
        live.exec_map = derive_exec_map(live)   # once per live object
    if live.exec_map is None:
        return
    blocking = executor.fast_path_blocking(live.matched.flags, config.ALLOW_DISAGREEMENT_TRADES,
                                           config.ALLOW_KALSHI_STALE_TRADES)
    if getattr(live, "win_ticks", None) is not None:
        live.win_ticks += 1
        if blocking:
            for f in {_flag_kind(f) for f in blocking}:
                live.win_blocks[f] += 1
        else:
            live.win_clean_ticks += 1
    if blocking:
        return
    last = getattr(live, "last_exec_attempt", None)
    if last is not None and now - last < config.ARB_RETRY_COOLDOWN_S:
        return
    live.last_exec_attempt = now
    if not config.CROSS_VENUE_LIVE:
        _schedule_pm_book_probe(live, combo)
        return
    _attempt_real_execution(live, combo, risk_manager)


_PM_PROBE = {"last": 0.0, "busy": False, "backoff_until": 0.0}


def _schedule_pm_book_probe(live, combo: dict) -> None:
    """Cross-venue paused: instead of trading, read Polymarket's REST order
    book for the leg we would have bought and log it next to what our
    WebSocket view showed (2026-10-22). Answers whether the cheap
    Polymarket price was really there or our feed was behind. Read-only,
    rate-limited, never on the event loop."""
    if not config.PM_BOOK_PROBE:
        return
    now = time.time()
    if _PM_PROBE["busy"] or now < _PM_PROBE["backoff_until"] or now - _PM_PROBE["last"] < config.PM_BOOK_PROBE_GAP_S:
        return
    pm_map = (getattr(live, "exec_map", None) or {}).get("pm") or {}
    side = combo["leg_2"].split(":", 1)[1]
    if side not in pm_map:
        return
    slug, physical = pm_map[side]
    p = live.matched.polymarket.sides[side]
    meta = getattr(live, "pm_meta", None)
    rec = {"game_key": live.matched.game_key, "slug": slug, "physical": physical,
           "edge": combo.get("net_edge"), "stream_ask": p.ask, "stream_size": p.ask_size,
           "stream_seen_age_s": round(now - meta[0], 3) if meta else None,
           "stream_tx": meta[2] if meta else None, "kalshi_ask": combo.get("leg_1_price")}
    _PM_PROBE["last"], _PM_PROBE["busy"] = now, True
    try:
        asyncio.get_running_loop().run_in_executor(None, _pm_book_probe, rec, now)
    except RuntimeError:
        _PM_PROBE["busy"] = False      # no running loop (tests call recompute directly)


def _pm_book_probe(rec: dict, t_decide: float) -> None:
    from .polymarket_orderbook import OrderBook as PMBook
    try:
        client = executor._polymarket_client()
        try:
            t0 = time.time()
            resp = client.markets.book(rec["slug"])
            t1 = time.time()
        finally:
            executor._pm_release(client)
        md = resp.get("marketData") or resp
        book = PMBook(rec["slug"])
        book.apply(md, ts=t1)
        q = book.long_ask() if rec["physical"] == "long" else book.short_ask()
        rec.update({"rest_ask": q[0] if q else None, "rest_size": q[1] if q else None,
                    "rest_tx": md.get("transactTime"), "rest_fetch_s": round(t1 - t0, 3),
                    "decide_to_rest_s": round(t1 - t_decide, 3)})
        if rec["stream_ask"] is not None and q:
            rec["still_there"] = q[0] <= rec["stream_ask"] + 1e-9 and q[1] >= 1
        log.info("PM BOOK PROBE %s %s stream %s x%s -> REST %s x%s", rec["game_key"], rec["physical"],
                 rec["stream_ask"], rec["stream_size"], rec.get("rest_ask"), rec.get("rest_size"))
        folder = os.path.dirname(os.path.abspath(config.DB_PATH))
        with open(os.path.join(folder, time.strftime("pm_book_probe_%Y%m%d.jsonl")), "a") as f:
            f.write(json.dumps({"t": round(t_decide, 3), **rec}) + "\n")
    except Exception as e:  # noqa: BLE001 - diagnostics only
        if "rate" in str(e).lower() or "429" in str(e):
            _PM_PROBE["backoff_until"] = time.time() + 300
        log.warning("PM book probe failed (%s)", type(e).__name__)
    finally:
        _PM_PROBE["busy"] = False


def _attempt_real_execution(live, combo: dict, risk_manager) -> None:
    """
    Real order placement from the FAST (WebSocket) path, added 2026-09-22
    (Michael: "wire to the fast path"). Calls the exact SAME
    executor.execute_matched_opportunity() bot/main.py's slower REST-poll
    loop already uses - this is the only function in this codebase that
    actually sends real arb orders, and it only understands MatchedGame's
    shape (moneyline), which is why this is wired from _open_window() via
    LiveGame.recompute() specifically - LiveTotal/LiveSpread/etc. never
    pass a real risk_manager through (see _recompute_window()'s own
    docstring), so this simply never fires for them.

    Fires once per confirmed window-open (not on every subsequent tick
    the window stays open in the same direction - see
    _recompute_window()'s state machine) - execute_matched_opportunity()
    would treat repeat calls as cheap no-ops via its own dedup anyway
    (RiskManager.has_executed() + the cross-process db.arb_fills check),
    but there is no reason to even attempt more than once per window.

    execute_matched_opportunity() does its own fresh recheck against the
    live REST APIs before sending anything real - `combo` (the tick that
    triggered this) is only used to decide WHETHER to attempt, never
    trusted as the actual execution price.

    LegFailure is caught and logged here, not re-raised: unlike
    bot.main's per-cycle catch (which just skips the rest of THAT REST
    cycle and tries again next cycle), a WebSocket callback has no
    "cycle" boundary to fall back to - the same real safety property
    (never retry a leg-failed game) is already enforced by the
    cross-process db.arb_fills dedup check inside execute_matched_
    opportunity() itself, not by anything this function does. SystemExit
    (the kill switch tripping on MAX_DAILY_LOSS_DOLLARS) is deliberately
    NOT caught - it must propagate and stop this process too, the same
    real safety mechanism bot.main already relies on.
    """
    fee_fn = _EXECUTION_FEE_FN.get(type(live))
    if fee_fn is None:
        # Defense in depth: only explicitly allow-listed families may ever
        # reach the real executor, whatever forwards a risk_manager.
        log.error("Refusing real execution for %s: %s is not allow-listed "
                  "for real orders", live.matched.game_key, type(live).__name__)
        return
    def live_quotes() -> dict:
        # Read at call time from the SAME side objects the WebSocket
        # callbacks keep updating - ask AND top-of-book size for both legs
        # (2026-10-10, Michael: "use the websocket to find price"). No REST
        # call before sending.
        team_kalshi = combo["leg_1"].split(":", 1)[1]
        team_poly = combo["leg_2"].split(":", 1)[1]
        k = live.matched.kalshi.sides[team_kalshi]
        p = live.matched.polymarket.sides[team_poly]
        q = {"kalshi_ask": k.ask, "kalshi_size": k.ask_size,
             "poly_ask": p.ask, "poly_size": p.ask_size}
        meta = getattr(live, "pm_meta", None)
        if meta is not None:
            # How old Polymarket's book was when we acted (2026-10-13): asks
            # with hundreds of contracts showing kept expiring unfilled.
            from .polymarket_orderbook import _parse_iso
            seen, state, tx = meta
            now = time.time()
            q["poly_state"] = state
            q["poly_age_s"] = round(now - seen, 3)
            txt = _parse_iso(tx) if isinstance(tx, str) else None
            if txt is not None:
                q["poly_exchange_age_s"] = round(now - txt, 3)
        return q

    leg_map = None
    exec_map = getattr(live, "exec_map", None)
    if exec_map is not None:
        try:
            k_name = combo["leg_1"].split(":", 1)[1]
            p_name = combo["leg_2"].split(":", 1)[1]
            k_ref, k_kind = exec_map["kalshi"][k_name]
            p_ref, p_kind = exec_map["pm"][p_name]
            leg_map = {"kalshi_ref": k_ref, "kalshi_side": k_kind,
                       "poly_ref": p_ref, "poly_side": p_kind}
        except (KeyError, ValueError, TypeError):
            log.error("No execution mapping for %s legs %s/%s - refusing.",
                      live.matched.game_key, combo.get("leg_1"), combo.get("leg_2"))
            return
    gk = live.matched.game_key
    if not executor.claim_market(gk):
        log.info("Skipping %s: another real trade on this market is in flight", gk)
        return
    try:
        executor.execute_matched_opportunity(
            live.matched, combo, risk_manager,
            trade_size_dollars=config.MAX_TRADE_SIZE_DOLLARS,
            source="live_detector", fee_fn=fee_fn,
            allow_disagreement=config.ALLOW_DISAGREEMENT_TRADES,
            allow_kalshi_stale=config.ALLOW_KALSHI_STALE_TRADES,
            live_quotes=live_quotes, leg_map=leg_map)
    except executor.LegFailure:
        log.error(
            "Leg failure on %s (fast path) - see `python -m "
            "bot.naked_positions` for the automated unwind attempt.",
            live.matched.game_key)
    except Exception:  # noqa: BLE001 - one bad game must not crash the WS loop
        log.exception(
            "Real execution attempt failed for %s (fast path)",
            live.matched.game_key)
    finally:
        executor.release_market(gk)


def _process_memory_mb() -> float | None:
    """This process's resident + swapped memory in MB (Linux /proc), or None."""
    try:
        kb = 0
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmSwap:")):
                    kb += int(line.split()[1])
        return kb / 1024
    except (OSError, ValueError):
        return None


def _over_memory_limit() -> bool:
    """2026-10-13: the live bot's memory floor creeps up (~0.5 GB/hour on a
    busy evening) on a 2 GB server, and it was OOM-killed twice - at a random
    moment, possibly mid-order. Checked only at a rescan boundary, when both
    price streams are already torn down and no fast-path order can be in
    flight; also requires that no lead-lag/maker trade holds a market claim.
    Off unless config.LIVE_MAX_MEMORY_MB > 0."""
    limit = config.LIVE_MAX_MEMORY_MB
    if limit <= 0:
        return False
    mb = _process_memory_mb()
    if mb is None or mb < limit:
        return False
    if executor._CLAIMS:
        log.warning("Memory %.0f MB over %d MB but a trade is in flight - restart deferred", mb, limit)
        return False
    log.warning("Memory %.0f MB is over %d MB - exiting at this rescan boundary for a clean restart",
                mb, limit)
    return True


_MEMDIAG_PREV: dict = {}
_MEMDIAG_N = [0]


def _memdiag() -> None:
    """Diagnostic (config.MEMDIAG, 2026-10-13): the live bot's memory floor
    rose ~0.5 GB/hour on a busy evening. Every MEMDIAG_EVERY summaries, log
    the sizes of the long-lived containers and the object types that grew
    most since the last report. gc.get_objects() takes a second or two."""
    _MEMDIAG_N[0] += 1
    if _MEMDIAG_N[0] % max(1, config.MEMDIAG_EVERY):
        return
    import collections
    import gc
    sizes = {"asyncio_tasks": len(asyncio.all_tasks())}
    for name, obj in (("paper_maker", _PAPER_MAKER), ("leadlag", _LEADLAG), ("pm_maker", _PM_MAKER)):
        if obj is None:
            continue
        for attr in ("records", "hist", "pending", "live_results", "state", "cool", "pts"):
            v = getattr(obj, attr, None)
            if v is not None and hasattr(v, "__len__"):
                sizes[f"{name}.{attr}"] = len(v)
        tr = getattr(obj, "tracker", None)
        if tr is not None:
            sizes[f"{name}.tracker.hist"] = len(tr.hist)
            sizes[f"{name}.tracker.points"] = sum(len(h) for h in tr.hist.values())
    counts = collections.Counter(type(o).__name__ for o in gc.get_objects())
    grew = sorted(((n, c - _MEMDIAG_PREV.get(n, 0)) for n, c in counts.items()),
                  key=lambda x: -x[1])[:12]
    _MEMDIAG_PREV.clear()
    _MEMDIAG_PREV.update(counts)
    log.warning("MEMDIAG sizes %s", sizes)
    log.warning("MEMDIAG top types %s", counts.most_common(12))
    log.warning("MEMDIAG grew %s", grew)


def _close_window(live, out, now: float) -> None:
    duration = now - live.window_open_since
    log.warning("WINDOW CLOSE %s  peak %+.3f  duration %.1fs",
               live.matched.game_key, live.window_peak, duration)
    _write_event(out, "close", live, live.window_peak_combo, now,
                duration=duration)
    live.window_open_since = None
    live.window_peak = None
    live.window_peak_combo = None
    live.window_direction = None


# --- same-venue arb check, added 2026-09-14 ---------------------------------
# Found rechecking a live run's flagged windows by hand, at Michael's
# request: a real Kalshi tennis match-winner market (two SEPARATELY quoted
# tickers, one per player) sat at a combined ask of ~0.79-0.83 for over an
# hour - a risk-free arb needing no cross-venue settlement-correlation
# assumption at all, unlike everything else in this module. Separate,
# simpler state machine from the cross-venue one above: a same-venue combo
# only ever has ONE possible direction (there's no "which venue is cheap"
# to flip between), so there's no direction-change-reopens-the-window
# logic to replicate here.

def _write_simulated_execution_event(out, rec: dict) -> None:
    out.write(json.dumps(rec) + "\n")
    out.flush()


async def _simulate_execution(live, combo: dict, out, detected_at: float,
                              get_fresh_combo, check_depth,
                              get_realistic_fill=None,
                              *, sleep=asyncio.sleep) -> dict:
    """
    Shared engine behind simulate_same_venue_execution and
    simulate_cross_venue_execution (added 2026-09-14 at Michael's
    request: "make it a simulation... make the execution as fast as
    possible that is realistic based on bot actually trading"). Models
    what a genuinely fast, automated bot would do, not what a human
    running bot/paper_trade.py minutes later would see (that tool's own
    recheck this same day showed 3 real opportunities all gone by the
    time a human-paced script got to them).

    Deliberately does NOT do a fresh REST recheck first: `combo` already
    came from the live WebSocket tick that just triggered this, which is
    already fresher than any REST call could return (confirmed live the
    same day - a Kalshi REST market-data call takes ~300ms, the same
    order of magnitude as the only latency modeled here). A real bot
    reacting to its own WS feed would trade off that in-memory price
    directly, not waste a round-trip re-confirming what it already
    knows. The ONE latency a real bot genuinely cannot avoid - actually
    getting an order to the exchange and back - is modeled by
    config.SIMULATED_ORDER_LATENCY_MS, an ESTIMATE from the closest real
    measurement this project has (since real order placement isn't
    built - see bot/executor.py's _place_*_order).

    After that latency, `get_fresh_combo(live)` re-derives a combo from
    `live.matched`'s CURRENT state - which has kept updating from real WS
    ticks the whole time this coroutine was asleep, not a fresh poll - to
    see whether a real order would have found the edge still there.
    Same-venue re-derives via arb_scanner.same_venue_arb(); cross-venue
    reuses the EXACT best_X_combo() function that detected the
    opportunity in the first place (see _COMBO_FN), so no Polymarket
    long/short re-decoding is ever needed here - that already happened
    when update_polymarket() assigned the live price to .sides[...].ask.

    **Depth check, added right after this first ran live**: the first
    version only checked price and direction, so "would_have_filled"
    silently meant "at whatever size happened to be quoted" - the same
    real gap the STALE QUOTE/THIN BOOK flags exist to catch on the
    detection side (see _depth_notes), just never carried over to the
    fill simulation. `check_depth(fresh_combo)` re-uses that exact same
    logic (walking the live order book ladder via arb_scanner.
    sweep_cost()) against `market_data`'s CURRENT ladders - which, like
    the trade/price data above, keep updating in place from real WS
    ticks the whole time this coroutine is asleep, so no extra fetch is
    needed. A non-empty result means the book can't actually supply
    config.SWEEP_TARGET_CONTRACTS at a reasonable price right now, so
    this reports "missed"/"insufficient_depth" instead of a fill a real
    order at real size likely wouldn't have gotten.

    **Realistic sized fill, added 2026-09-15 right after the depth check
    went live and turned out to be a binary "fits or doesn't" gate**: a
    book that has 9 of the requested config.SWEEP_TARGET_CONTRACTS, not
    10, got reported as an identical flat "missed" as a book with 0 - a
    real bot would just size down and take the 9, not walk away empty-
    handed. `get_realistic_fill(fresh_combo)` (if provided) computes the
    actual size BOTH legs can support together and the REAL size-weighted
    edge at that exact size (arb_scanner.realistic_fill(), reusing
    sweep_cost() again - see that function's docstring).

    **realistic_net_edge became the real pass/fail line, added
    2026-09-15/16, after the first hour of live data with this field
    showed WHY that mattered**: 94.5% of "insufficient_depth" windows
    that hour had a NEGATIVE realistic_net_edge - not just a smaller
    profit, an outright loss if a bot had actually bought the full target
    size (concrete worst case found: a quoted 0.11 Kalshi ask that looked
    like a genuine 3.85% edge cost 0.71 on average to actually fill 10
    contracts, turning a "profitable" trade into a real -59.7% loss). But
    a MINORITY of "insufficient_depth" windows are the opposite: the book
    genuinely can't supply 10 contracts, but the SMALLER size it CAN
    supply is still priced well (e.g. only 2 of 10 available, but those 2
    are priced the same as the quote, still clearing config.MIN_ARB_EDGE)
    - a real bot would just take the profitable smaller trade instead of
    walking away, exactly like the earlier "9 not 10" reasoning already
    established. A single depth_notes/non-empty check can't tell these
    two cases apart; the realistic PRICE can. So: whenever check_depth
    flags something, `realistic_fill` is now always computed (not just
    attached as a side note), and ITS edge - not the original detected
    edge - decides the outcome. `realistic_net_edge > config.MIN_ARB_EDGE`
    -> "would_have_filled" at the REALISTIC size/price (`fill_size`/
    `fill_leg_1_price`/`fill_leg_2_price`/`fill_net_edge` all reflect the
    smaller real trade, never the original too-good top-of-book numbers).
    Otherwise -> "missed"/"unprofitable_at_size" (a genuinely different
    finding from the old default "insufficient_depth": we DID compute a
    real price, and it wasn't good enough - not "we don't know"). The
    fallback `"insufficient_depth"` reason is kept for when a realistic
    price genuinely can't be computed at all (`get_realistic_fill` not
    provided, or either leg's ladder is completely empty) - the one case
    where there's truly no depth information to decide with.
    `depth_notes`/`realistic_fill` are both still attached to the record
    regardless of which way the outcome lands, so the raw diagnostic
    trail (why depth was flagged, what the real numbers were) is never
    lost even when the final call is "would_have_filled".

    Always simulated: never calls _place_kalshi_order/
    _place_polymarket_order, and writes its own `simulated_execution`
    event kind so it's never confused with a real fill.
    """
    await sleep(config.SIMULATED_ORDER_LATENCY_MS / 1000)

    fresh_combo = get_fresh_combo(live)
    elapsed_ms = round((time.time() - detected_at) * 1000, 1)

    rec = {
        "t": round(time.time(), 3), "kind": "simulated_execution",
        "game_key": live.matched.game_key, "direction": combo["direction"],
        "simulated_latency_ms": config.SIMULATED_ORDER_LATENCY_MS,
        "elapsed_ms": elapsed_ms,
        "detected_net_edge": combo["net_edge"],
        "detected_leg_1_price": combo["leg_1_price"],
        "detected_leg_2_price": combo["leg_2_price"],
    }
    if fresh_combo is None or fresh_combo["net_edge"] <= config.MIN_ARB_EDGE:
        rec["outcome"] = "missed"
        rec["reason"] = "no_live_ask" if fresh_combo is None else "edge_gone"
    elif fresh_combo.get("direction") != combo.get("direction"):
        # cross-venue only in practice (a same-venue combo's direction
        # never changes) - the qualifying combo flipped to the OPPOSITE
        # leg pairing during the latency window, so this isn't the same
        # trade filling even though some edge still exists somewhere
        rec["outcome"] = "missed"
        rec["reason"] = "direction_changed"
    else:
        depth_notes = check_depth(fresh_combo)
        if depth_notes:
            rec["depth_notes"] = depth_notes
            fill = get_realistic_fill(fresh_combo) if get_realistic_fill is not None else None
            if fill is not None:
                rec["realistic_fill"] = fill
            if fill is not None and fill["realistic_net_edge"] > config.MIN_ARB_EDGE:
                # the FULL target size isn't there (or costs too much),
                # but the size that IS there is still a real, profitable
                # trade - report that trade, not a flat miss
                rec["outcome"] = "would_have_filled"
                rec["fill_leg_1_price"] = fill["leg_1_avg_price"]
                rec["fill_leg_2_price"] = fill["leg_2_avg_price"]
                rec["fill_net_edge"] = fill["realistic_net_edge"]
                rec["fill_size"] = fill["fillable_contracts"]
            else:
                rec["outcome"] = "missed"
                rec["reason"] = ("unprofitable_at_size" if fill is not None
                                 else "insufficient_depth")
        else:
            rec["outcome"] = "would_have_filled"
            rec["fill_leg_1_price"] = fresh_combo["leg_1_price"]
            rec["fill_leg_2_price"] = fresh_combo["leg_2_price"]
            rec["fill_net_edge"] = fresh_combo["net_edge"]
            rec["fill_size"] = config.SWEEP_TARGET_CONTRACTS

    log.warning(
        "SIMULATED EXECUTION %s %s (latency %dms): %s",
        live.matched.game_key, combo["direction"],
        config.SIMULATED_ORDER_LATENCY_MS, rec["outcome"])
    _write_simulated_execution_event(out, rec)
    return rec


def _same_venue_depth_check(market_data: dict | None):
    """Builds the `check_depth` callable simulate_same_venue_execution
    passes to _simulate_execution - both legs of a same-venue combo are
    Kalshi tickers, so this only ever reads `market_data["kalshi_ladder"]`
    (no Polymarket long/short orientation to resolve, same reasoning as
    _same_venue_market_notes). Returns a no-op checker (never flags
    anything) if `market_data` wasn't provided, matching every other
    check's None-skips-the-check contract in this module."""
    kalshi_ladder = (market_data or {}).get("kalshi_ladder")

    def check(fresh_combo: dict) -> list:
        if kalshi_ladder is None:
            return []
        notes = []
        notes += _leg_depth_note(fresh_combo["leg_1"], fresh_combo["leg_1_price"],
                                 _kalshi_ask_ladder(kalshi_ladder.get(fresh_combo["leg_1_ref"]), fresh_combo["leg_1_price"]))
        notes += _leg_depth_note(fresh_combo["leg_2"], fresh_combo["leg_2_price"],
                                 _kalshi_ask_ladder(kalshi_ladder.get(fresh_combo["leg_2_ref"]), fresh_combo["leg_2_price"]))
        return notes
    return check


def _cross_venue_depth_check(market_data: dict | None):
    """Same idea for simulate_cross_venue_execution - reuses _depth_notes
    exactly as the detection-side flag does (leg_1 always Kalshi, leg_2
    always Polymarket with orientation resolved via _pm_ask_ladder)."""
    md = market_data or {}
    kalshi_ladder, pm_ladder = md.get("kalshi_ladder"), md.get("pm_ladder")

    def check(fresh_combo: dict) -> list:
        return _depth_notes(fresh_combo, kalshi_ladder, pm_ladder)
    return check


def _same_venue_realistic_fill(market_data: dict | None, fee_coef: float):
    """Builds the `get_realistic_fill` callable simulate_same_venue_
    execution passes to _simulate_execution (added 2026-09-15 - see that
    function's docstring for why). Only ever called when check_depth
    already found the full config.SWEEP_TARGET_CONTRACTS won't fit. Both
    legs are Kalshi tickers, same single fee_coef same_venue_arb() itself
    uses for both sides. No-op (always None) if market_data wasn't
    provided, same contract as _same_venue_depth_check."""
    kalshi_ladder = (market_data or {}).get("kalshi_ladder")

    def get_fill(fresh_combo: dict) -> dict | None:
        if kalshi_ladder is None:
            return None
        return arb_scanner.realistic_fill(
            _kalshi_ask_ladder(kalshi_ladder.get(fresh_combo["leg_1_ref"]), fresh_combo["leg_1_price"]), fee_coef,
            _kalshi_ask_ladder(kalshi_ladder.get(fresh_combo["leg_2_ref"]), fresh_combo["leg_2_price"]), fee_coef,
            config.SWEEP_TARGET_CONTRACTS)
    return get_fill


def _cross_venue_realistic_fill(market_data: dict | None, kalshi_fee_coef: float):
    """Same idea for simulate_cross_venue_execution - leg_1 is always
    Kalshi (`kalshi_fee_coef`, sport-specific via paper_trade.
    kalshi_fee_coef_for - correct for ANY of the 27 cross-venue classes,
    since it's keyed off the game_key's sport prefix, not same-venue-vs-
    cross-venue), leg_2 is always Polymarket (config.POLYMARKET_FEE_COEF,
    confirmed uniform across every family in this project)."""
    md = market_data or {}
    kalshi_ladder, pm_ladder = md.get("kalshi_ladder"), md.get("pm_ladder")

    def get_fill(fresh_combo: dict) -> dict | None:
        if kalshi_ladder is None or pm_ladder is None:
            return None
        leg_1_ladder = _kalshi_ask_ladder(
            kalshi_ladder.get(fresh_combo["leg_1_ref"]), fresh_combo["leg_1_price"])
        entry = pm_ladder.get(fresh_combo["leg_2_ref"])
        leg_2_ladder = (_pm_ask_ladder(entry[1], entry[0], fresh_combo["leg_2_price"])
                        if entry else None)
        return arb_scanner.realistic_fill(
            leg_1_ladder, kalshi_fee_coef,
            leg_2_ladder, config.POLYMARKET_FEE_COEF,
            config.SWEEP_TARGET_CONTRACTS)
    return get_fill


async def simulate_same_venue_execution(live, combo: dict, out, detected_at: float,
                                        market_data: dict | None = None,
                                        *, sleep=asyncio.sleep) -> dict:
    """Same-venue wrapper around _simulate_execution - see that
    function's docstring for the full reasoning. Fired the instant a
    same-venue window OPENS (see _open_same_venue_window)."""
    fee_coef = paper_trade.kalshi_fee_coef_for(live.matched.game_key)
    return await _simulate_execution(
        live, combo, out, detected_at,
        lambda lv: arb_scanner.same_venue_arb(lv.matched.kalshi, fee_coef),
        _same_venue_depth_check(market_data),
        _same_venue_realistic_fill(market_data, fee_coef),
        sleep=sleep)


# {Live* class: the best_X_combo(matched) function that class's own
# recompute() uses to detect an opportunity in the first place - lets
# simulate_cross_venue_execution() re-derive a fresh combo generically
# from ANY of the 27 cross-venue classes without needing 27 separate
# copies of this simulation, or a 27-way if/elif chain. Every entry here
# is the SAME function reference already used in that class's own
# recompute() body - grep "_recompute_window(self, X(self.matched)" (or
# the multi-line form for the four longer names) to verify.
_COMBO_FN = {
    LiveGame: arb_scanner.best_combo,
    LiveTotal: arb_scanner.best_total_combo,
    LiveSpread: arb_scanner.best_spread_combo,
    LiveF5Winner: arb_scanner.best_f5_winner_combo,
    LiveF5Total: arb_scanner.best_f5_total_combo,
    LiveF5Spread: arb_scanner.best_f5_spread_combo,
    LiveCfbGame: arb_scanner.best_cfb_combo,
    LiveCfbTotal: arb_scanner.best_cfb_total_combo,
    LiveCfbSpread: arb_scanner.best_cfb_spread_combo,
    LiveCfbTeamTotal: arb_scanner.best_cfb_team_total_combo,
    LiveCfbOvertime: arb_scanner.best_cfb_overtime_combo,
    LiveNflGame: arb_scanner.best_nfl_combo,
    LiveNflTotal: arb_scanner.best_nfl_total_combo,
    LiveNflSpread: arb_scanner.best_nfl_spread_combo,
    LiveNflTeamTotal: arb_scanner.best_nfl_team_total_combo,
    LiveNflOvertime: arb_scanner.best_nfl_overtime_combo,
    LiveNflFirstHalfWinner: arb_scanner.best_nfl_first_half_winner_combo,
    LiveNflFirstHalfSpread: arb_scanner.best_nfl_first_half_spread_combo,
    LiveNflFirstHalfTotal: arb_scanner.best_nfl_first_half_total_combo,
    LiveNflFirstHalfTeamTotal: arb_scanner.best_nfl_first_half_team_total_combo,
    LivePeriodWinner: nfl_periods.best_period_winner_combo,
    LivePeriodSpread: nfl_periods.best_period_spread_combo,
    LivePeriodTotal: nfl_periods.best_period_total_combo,
    LiveTennisMatch: arb_scanner.best_tennis_match_combo,
    LiveTennisTotal: arb_scanner.best_tennis_total_combo,
    LiveTennisSpread: arb_scanner.best_tennis_spread_combo,
    LiveTennisSetWinner: arb_scanner.best_tennis_set_winner_combo,
}


async def simulate_cross_venue_execution(live, combo: dict, out, detected_at: float,
                                         market_data: dict | None = None,
                                         *, sleep=asyncio.sleep) -> dict:
    """Cross-venue wrapper around _simulate_execution - your original
    Kalshi-vs-Polymarket idea, added 2026-09-14 right after the
    same-venue version proved out well (85% simulated fill rate at
    realistic latency on real live data the same night). Fired the
    instant ANY of the 27 cross-venue-combo classes' windows open (see
    _open_window)."""
    combo_fn = _COMBO_FN[type(live)]
    kalshi_fee_coef = paper_trade.kalshi_fee_coef_for(live.matched.game_key)
    return await _simulate_execution(
        live, combo, out, detected_at, lambda lv: combo_fn(lv.matched),
        _cross_venue_depth_check(market_data),
        _cross_venue_realistic_fill(market_data, kalshi_fee_coef),
        sleep=sleep)


def _schedule_same_venue_execution(live, combo: dict, out, now: float,
                                   market_data: dict | None = None) -> None:
    """Fire-and-forget scheduling for simulate_same_venue_execution().
    Guarded with get_running_loop() rather than a bare
    asyncio.ensure_future(): outside a running loop (a sync test calling
    recompute() directly, for instance) ensure_future's fallback behavior
    is deprecated and just creates a Task nothing will ever drive forward
    - silently leaking a pending task rather than raising. In production
    this is always called from within run()'s running loop, so the
    early-return branch below never fires there."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    asyncio.ensure_future(
        simulate_same_venue_execution(live, combo, out, now, market_data))


def _schedule_cross_venue_execution(live, combo: dict, out, now: float,
                                    market_data: dict | None = None) -> None:
    """Same guard as _schedule_same_venue_execution, for the cross-venue
    version - see that function's docstring."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    asyncio.ensure_future(
        simulate_cross_venue_execution(live, combo, out, now, market_data))


def _open_same_venue_window(live, combo: dict, out, now: float,
                            market_data: dict | None = None) -> None:
    live.sv_open_since = now
    live.sv_peak = combo["net_edge"]
    live.sv_peak_combo = combo
    log.warning(
        "SAME-VENUE ARB OPEN  %s  edge %+.3f  %s @ %.3f + %s @ %.3f  size ~%s",
        live.matched.game_key, combo["net_edge"], combo["leg_1"],
        combo["leg_1_price"], combo["leg_2"], combo["leg_2_price"],
        combo.get("kalshi_ask_size"))
    _write_same_venue_event(out, "same_venue_open", live, combo, now)
    _schedule_same_venue_execution(live, combo, out, now, market_data)


def _close_same_venue_window(live, out, now: float) -> None:
    duration = now - live.sv_open_since
    log.warning("SAME-VENUE ARB CLOSE %s  peak %+.3f  duration %.1fs",
               live.matched.game_key, live.sv_peak, duration)
    _write_same_venue_event(out, "same_venue_close", live, live.sv_peak_combo,
                            now, duration=duration)
    live.sv_open_since = None
    live.sv_peak = None
    live.sv_peak_combo = None


def _write_same_venue_event(out, kind: str, game, combo: dict | None,
                            now: float, *, duration: float | None = None) -> None:
    rec = {
        "t": round(now, 3), "kind": kind, "game_key": game.matched.game_key,
        # game.sv_flags, NOT game.matched.flags: the two are different
        # combos (this venue's own two tickers vs the cross-venue pair)
        # and can have unrelated things wrong with them at the same
        # moment - reusing matched.flags here would leak an unrelated
        # cross-venue DISAGREEMENT note into a same-venue event, or vice
        # versa.
        "flags": list(game.sv_flags),
        "net_edge": combo["net_edge"] if combo else None,
        "direction": combo.get("direction") if combo else None,
        "leg_1": combo.get("leg_1") if combo else None,
        "leg_1_ref": combo.get("leg_1_ref") if combo else None,
        "leg_1_price": combo.get("leg_1_price") if combo else None,
        "leg_2": combo.get("leg_2") if combo else None,
        "leg_2_ref": combo.get("leg_2_ref") if combo else None,
        "leg_2_price": combo.get("leg_2_price") if combo else None,
        "kalshi_ask_size": combo.get("kalshi_ask_size") if combo else None,
    }
    if duration is not None:
        rec["duration_s"] = round(duration, 1)
        rec["peak_edge"] = game.sv_peak
    out.write(json.dumps(rec) + "\n")
    out.flush()


def _same_venue_market_notes(combo: dict, kalshi_last_trade: dict | None,
                             kalshi_ladder: dict | None, now: float) -> list:
    """Same idea as _trade_freshness_notes/_depth_notes, but BOTH legs of a
    same-venue combo are Kalshi tickers - added 2026-09-14 after the SAME-
    VENUE check's first live session found a real-looking recurring
    mispricing (mlb|SF@STL, +8.3%, 570s, size 8-9) with the exact
    signature that started this whole investigation: one leg's price sat
    completely fixed while the other moved around it. That's precisely
    what the recency/price-proximity/depth checks exist to catch, but the
    same-venue path never ran them - built at the same time as the check
    itself, before a live session had exercised it enough to reveal the
    gap. No Polymarket long/short complement here (both legs are Kalshi,
    so both use `both_orientations=False`), and both legs look up the
    SAME kalshi_last_trade/kalshi_ladder maps the cross-venue check
    already keeps - no new tracking needed."""
    notes = []
    if kalshi_last_trade is not None:
        notes += _leg_trade_notes(combo["leg_1"], combo["leg_1_price"],
                                  kalshi_last_trade.get(combo["leg_1_ref"]), now,
                                  both_orientations=False)
        notes += _leg_trade_notes(combo["leg_2"], combo["leg_2_price"],
                                  kalshi_last_trade.get(combo["leg_2_ref"]), now,
                                  both_orientations=False)
    if kalshi_ladder is not None:
        notes += _leg_depth_note(combo["leg_1"], combo["leg_1_price"],
                                 _kalshi_ask_ladder(kalshi_ladder.get(combo["leg_1_ref"]), combo["leg_1_price"]))
        notes += _leg_depth_note(combo["leg_2"], combo["leg_2_price"],
                                 _kalshi_ask_ladder(kalshi_ladder.get(combo["leg_2_ref"]), combo["leg_2_price"]))
    return notes


def _recompute_same_venue(live, combo: dict | None, out, threshold: float,
                          now: float, market_data: dict | None = None) -> None:
    if combo is None or combo["net_edge"] <= threshold:
        if live.sv_open_since is not None:
            _close_same_venue_window(live, out, now)
        return
    md = market_data or {}
    live.sv_flags = _same_venue_market_notes(
        combo, md.get("kalshi_last_trade"), md.get("kalshi_ladder"), now)
    if live.sv_open_since is None:
        _open_same_venue_window(live, combo, out, now, market_data)
    elif combo["net_edge"] > (live.sv_peak or float("-inf")):
        live.sv_peak = combo["net_edge"]
        live.sv_peak_combo = combo


def _leg_trade_notes(leg_label: str, quoted_price: float, entry: tuple | None,
                     now: float, *, both_orientations: bool) -> list:
    """
    Shared per-leg check behind _trade_freshness_notes: `entry` is
    `(last_trade_ts, last_trade_price)` for the ticker/slug this leg
    trades on, or None if never observed. Two independent things can be
    wrong, so this can emit up to two notes for one leg:

    1. RECENCY (real bug found live 2026-09-14): no trade within
       config.TRADE_FRESHNESS_SECONDS - concrete case, a tennis leg with a
       1c-wide spread and 3,935 contracts of size whose last real fill
       (checked via Kalshi's own /markets/trades) was 11 hours old.
    2. PRICE PROXIMITY (the same day's natural follow-up): a trade CAN be
       recent and still be uninformative if it happened somewhere else on
       the book - a fill at 0.50 five seconds ago says nothing about
       whether a CURRENT 0.10 ask is real. Only checked when a trade price
       is available; `both_orientations=True` (Polymarket) compares
       against both the traded price and its complement, since a trade on
       the long token at P is the same transaction as one on the short
       token at 1-P and this function doesn't know which side `leg_label`
       actually is - see polymarket_orderbook.py's OrderBook.last_trade_price.
    """
    notes = []
    ts, price = entry if entry is not None else (None, None)
    age = (now - ts) if ts is not None else None
    if age is None or age > config.TRADE_FRESHNESS_SECONDS:
        notes.append(
            f"STALE QUOTE: {leg_label} no real trade in "
            f"{'over an hour' if age is None else f'{age:.0f}s'} "
            f"(want a trade within {config.TRADE_FRESHNESS_SECONDS}s) "
            f"- verify this quote is actually live before trusting it")
    if price is not None:
        candidates = (price, round(1 - price, 4)) if both_orientations else (price,)
        gap_cents = min(abs(quoted_price - c) for c in candidates) * 100
        if gap_cents > config.TRADE_PRICE_PROXIMITY_CENTS:
            notes.append(
                f"STALE PRICE: {leg_label} ask {quoted_price:.2f} is "
                f"{gap_cents:.0f}c from its last real trade price "
                f"(want <{config.TRADE_PRICE_PROXIMITY_CENTS:.0f}c) - this "
                f"quote may have drifted away from where it's actually "
                f"trading")
    return notes


def _trade_freshness_notes(combo: dict, kalshi_last_trade: dict | None,
                           pm_last_trade: dict | None, now: float) -> list:
    """
    Checks both legs of `combo` against their real trade history -
    recency AND price proximity (see _leg_trade_notes). `kalshi_last_trade`/
    `pm_last_trade` are the {ref: (last_trade_ts, last_trade_price)} maps
    run() keeps from the two streams; either being None (e.g. in tests, or
    any caller that hasn't wired trade tracking up) skips that leg's check
    entirely rather than flagging everything as stale by default.
    """
    notes = []
    if kalshi_last_trade is not None:
        notes += _leg_trade_notes(
            combo["leg_1"], combo["leg_1_price"],
            kalshi_last_trade.get(combo["leg_1_ref"]), now,
            both_orientations=False)
    if pm_last_trade is not None:
        notes += _leg_trade_notes(
            combo["leg_2"], combo["leg_2_price"],
            pm_last_trade.get(combo["leg_2_ref"]), now,
            both_orientations=True)
    return notes


# --- depth / sweep-cost check, added 2026-09-14 ----------------------------
# The third of three checks Michael asked for, in order (price-proximity
# above was the first, this the second - persistence is the third): even a
# genuinely fresh, correctly-priced quote can be a "huge edge, 1 contract"
# situation that looks identical to a real, deep opportunity until the
# actual book is walked, not just its top price.

def _pm_ask_ladder(offers: list, bids: list, quoted_price: float) -> list:
    """Polymarket books quote the LONG token directly (`offers` IS the
    long-ask ladder, best price first) but a SHORT-side ask has to be
    derived from the bids (short_ask = 1 - long_bid, same idea as
    OrderBook.short_ask()'s single-point version) - `bids` is already
    best-(highest)-first, so 1-price on each entry in order is already the
    cheapest-short-ask-first ladder. Picks whichever orientation's top
    price actually matches the leg being checked, the same "don't need to
    know the side, just check which one fits" trick _leg_trade_notes uses
    for price proximity."""
    long_top = offers[0][0] if offers else None
    short_top = round(1 - bids[0][0], 4) if bids else None
    if long_top is not None and (
            short_top is None or abs(long_top - quoted_price) <= abs(short_top - quoted_price)):
        return offers
    if short_top is not None:
        return [(round(1 - p, 4), q) for p, q in bids]
    return []


def _kalshi_ask_ladder(entry: tuple | None, quoted_price: float) -> list:
    """`market_data["kalshi_ladder"][ref]` is `(yes_ladder, no_ladder)`,
    because a single Kalshi ticker can price TWO named sides at once
    (spread's cover=yes/no_cover=no, totals' over=yes/under=no, etc. -
    see e.g. LiveSpread.update_kalshi) and this dict is keyed only by
    ticker, not by side. **REAL BUG found live 2026-09-15/16**, reviewing
    the first realistic_fill session: every depth/realistic-fill check
    for a "no"-side leg (no_cover, under, ...) was silently swept against
    the "yes"-side ladder instead - the only one this dict could ever
    hold before this fix (`on_kalshi_change` only ever built `book.
    yes_ask_ladder()`). Concrete tell that caught it: a real KC@HOU
    mlbspread `realistic_fill` computed `leg_1_avg_price=0.32` for a
    "no_cover" leg whose own quoted ask was 0.71 - 0.32 was actually
    that SAME ticker's "cover" (yes) price at that moment, read from the
    open event's own DISAGREEMENT flag text logged one line earlier.
    Picks whichever ladder's top price actually matches the leg being
    checked, the same trick `_pm_ask_ladder` already uses for
    Polymarket's long/short ambiguity - applied here for Kalshi's
    yes/no ambiguity instead."""
    if entry is None:
        return []
    yes_ladder, no_ladder = entry
    yes_top = yes_ladder[0][0] if yes_ladder else None
    no_top = no_ladder[0][0] if no_ladder else None
    if yes_top is not None and (
            no_top is None or abs(yes_top - quoted_price) <= abs(no_top - quoted_price)):
        return yes_ladder
    if no_top is not None:
        return no_ladder
    return []


def _leg_depth_note(leg_label: str, quoted_price: float, ladder: list | None) -> list:
    if not ladder:
        return []
    result = arb_scanner.sweep_cost(ladder, config.SWEEP_TARGET_CONTRACTS)
    if result is None:
        return []
    avg_price, filled = result
    if filled < config.SWEEP_TARGET_CONTRACTS:
        return [f"THIN BOOK: {leg_label} only {filled:.0f} of "
                f"{config.SWEEP_TARGET_CONTRACTS:.0f} target contracts "
                f"available on the book at any price"]
    slippage_cents = (avg_price - quoted_price) * 100
    if slippage_cents > config.SWEEP_PRICE_SLIPPAGE_CENTS:
        return [f"THIN BOOK: {leg_label} filling "
                f"{config.SWEEP_TARGET_CONTRACTS:.0f} contracts costs "
                f"{avg_price:.3f} avg, {slippage_cents:.1f}c worse than the "
                f"{quoted_price:.2f} top-of-book price"]
    return []


def _depth_notes(combo: dict, kalshi_ladder: dict | None,
                 pm_ladder: dict | None) -> list:
    """Same None-skips-the-check contract as _trade_freshness_notes.
    `kalshi_ladder` is {ref: (yes_ladder, no_ladder)} (bot/kalshi_
    orderbook.py's yes_ask_ladder()/no_ask_ladder() output - see
    _kalshi_ask_ladder for why both are needed, not just yes); `pm_ladder`
    is {ref: (bids, offers)} - the raw book halves, since which
    orientation applies isn't known until compared against the leg's own
    quoted price (see _pm_ask_ladder)."""
    notes = []
    if kalshi_ladder is not None:
        notes += _leg_depth_note(
            combo["leg_1"], combo["leg_1_price"],
            _kalshi_ask_ladder(kalshi_ladder.get(combo["leg_1_ref"]), combo["leg_1_price"]))
    if pm_ladder is not None:
        entry = pm_ladder.get(combo["leg_2_ref"])
        ladder = (_pm_ask_ladder(entry[1], entry[0], combo["leg_2_price"])
                  if entry else None)
        notes += _leg_depth_note(combo["leg_2"], combo["leg_2_price"], ladder)
    return notes


def _recompute_window(live, combo: dict | None, out, threshold: float,
                      now: float, market_data: dict | None = None,
                      risk_manager=None) -> None:
    """
    Shared window open/peak/close state machine, factored out of
    LiveGame.recompute so LiveTotal/LiveSpread (and LiveGame) share one
    implementation instead of three copies that could drift apart.

    `risk_manager` (added 2026-09-22, Michael: "wire to the fast path"):
    forwarded to _open_window() when given, where it triggers a REAL
    execution attempt - see that function and _attempt_real_execution()'s
    own docstrings. None (the default, what every caller except run()'s
    LiveGame dispatch passes) keeps this a pure detection-only no-op,
    matching every other family here (LiveTotal/LiveSpread/etc. never
    pass a real risk_manager, since executor.execute_matched_opportunity()
    only understands MatchedGame's shape).

    `market_data` bundles whatever extra per-leg signal run() has gathered
    from the two streams beyond price - currently `kalshi_last_trade`/
    `pm_last_trade` (see _trade_freshness_notes); a single dict rather than
    a growing list of positional params, since more checks like this one
    are expected (added 2026-09-14, the day price-proximity followed
    recency as the second such check onto the same plumbing).

    **Persistence gate, added the same day (third of three checks Michael
    asked for, after price-proximity and depth)**: a NEW window (nothing
    currently open, or the direction just changed) doesn't actually open/
    log until it's been seen on `config.PERSISTENCE_MIN_TICKS` consecutive
    qualifying recomputes in a row - `live.pending_*` tracks an unconfirmed
    candidate separately from `live.window_*` (a real, already-logged
    window). This is a genuine change to the state machine, not just an
    added flag like the other two checks, so PERSISTENCE_MIN_TICKS
    defaults to 1 (confirm-on-first-tick, i.e. open immediately - today's
    existing behavior, unchanged) rather than silently redefining what
    counts as "a window" for every report this codebase already produces.
    Once a window IS open, persistence plays no further role - peak
    tracking and direction-change handling below are unaffected.

    A window closes and immediately reopens whenever the qualifying
    combo's `direction` changes, even though the edge never dipped below
    `threshold` in between. Real bug found live 2026-09-12/13: without
    this, a game where SOME combo keeps clearing the threshold for hours
    - even as the specific mispricing driving it changes completely as
    the game evolves (e.g. a close game curdling into a blowout) - reads
    as one giant, never-closing window. Concretely: CIN@MIL opened a
    window early (a 6.6% DISAGREEMENT on a close game) and then logged
    NOTHING else for the rest of a 5-hour game, even though the REST
    poller independently recorded a genuinely different, UNFLAGGED,
    persisted-14-minute +3.2% opportunity in the middle of that same
    span - invisible in every live_detector report because it was
    swallowed inside one still-open window that was killed with the
    process before it could ever close. Treating a direction change as a
    fresh episode means each distinct real-world opportunity gets its own
    open/close pair instead of disappearing into whichever one happens to
    have the single highest peak edge over an entire game.
    """
    if _PM_MAKER is not None:
        pmm_fee_fn = _EXECUTION_FEE_FN.get(type(live))
        if pmm_fee_fn is not None and hasattr(live, "exec_map"):
            try:
                _PM_MAKER.on_tick(live, pmm_fee_fn, now)
            except Exception:  # noqa: BLE001 - a simulation must never break trading
                log.exception("pm maker paper tick failed")
    if _LEADLAG is not None:
        ll_fee_fn = _EXECUTION_FEE_FN.get(type(live))
        if ll_fee_fn is not None and hasattr(live, "exec_map"):
            try:
                _LEADLAG.on_tick(live, ll_fee_fn, now)
            except Exception:  # noqa: BLE001 - a simulation must never break trading
                log.exception("lead-lag paper tick failed")
    if _PAPER_MAKER is not None:
        paper_fee_fn = _EXECUTION_FEE_FN.get(type(live))
        if paper_fee_fn is not None and hasattr(live, "exec_map"):
            try:
                _PAPER_MAKER.on_tick(live, paper_fee_fn, now)
            except Exception:  # noqa: BLE001 - a simulation must never break trading
                log.exception("paper maker tick failed")
    if _MAKER is not None and risk_manager is not None:
        maker_fee_fn = _EXECUTION_FEE_FN.get(type(live))
        if maker_fee_fn is not None:
            if not hasattr(live, "exec_map"):
                live.exec_map = derive_exec_map(live)
            _MAKER.on_tick(live, maker_fee_fn, now)
    if combo is None:
        if live.window_open_since is not None:
            _close_window(live, out, now)
        _clear_pending(live)
        return
    edge = combo["net_edge"]
    direction = combo.get("direction")

    if edge > threshold:
        md = market_data or {}
        stale_notes = _trade_freshness_notes(
            combo, md.get("kalshi_last_trade"), md.get("pm_last_trade"), now)
        stale_notes += _depth_notes(
            combo, md.get("kalshi_ladder"), md.get("pm_ladder"))
        if stale_notes:
            live.matched.flags = list(live.matched.flags) + stale_notes

        if live.window_open_since is not None and direction == live.window_direction:
            if edge > (live.window_peak or float("-inf")):
                live.window_peak = edge
                live.window_peak_combo = combo
            if risk_manager is not None:
                _maybe_execute(live, combo, risk_manager, now)
            return
        if live.window_open_since is not None:
            _close_window(live, out, now)

        if direction == live.pending_direction:
            live.pending_ticks += 1
            if edge > (live.pending_peak or float("-inf")):
                live.pending_peak = edge
                live.pending_peak_combo = combo
        else:
            live.pending_direction = direction
            live.pending_since = now
            live.pending_peak = edge
            live.pending_peak_combo = combo
            live.pending_ticks = 1

        if live.pending_ticks >= config.PERSISTENCE_MIN_TICKS:
            _open_window(live, live.pending_peak_combo, out, now, market_data,
                        risk_manager)
            _clear_pending(live)
    elif live.window_open_since is not None:
        _close_window(live, out, now)
        _clear_pending(live)
    else:
        _clear_pending(live)


def _clear_pending(live) -> None:
    live.pending_since = None
    live.pending_direction = None
    live.pending_peak = None
    live.pending_peak_combo = None
    live.pending_ticks = 0


def build_live_totals(matched_totals: list) -> list[LiveTotal]:
    return [LiveTotal(m) for m in matched_totals]


def build_live_spreads(matched_spreads: list) -> list[LiveSpread]:
    return [LiveSpread(m) for m in matched_spreads]


def _ingest_all():
    """
    Ingest + match all three MLB market families. Each family's own
    ingest()/match_*() does its own error handling upstream (mlb_ingest
    hits both APIs); a failure in one family's REST catalog pull shouldn't
    take the other two down, so each is wrapped separately.
    """
    live: list = []

    try:
        catalog = mlb_ingest.ingest()
        matched, rejects = mlb_matcher.match_games(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_games(matched))
    except Exception as e:  # noqa: BLE001 - one family failing shouldn't block the rest
        log.error("Moneyline ingest/match failed: %s", e)

    try:
        catalog = mlb_ingest.ingest_totals()
        matched, rejects = mlb_matcher.match_totals(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_totals(matched))
    except Exception as e:  # noqa: BLE001
        log.error("Totals ingest/match failed: %s", e)

    try:
        catalog = mlb_ingest.ingest_spreads()
        matched, rejects = mlb_matcher.match_spreads(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_spreads(matched))
    except Exception as e:  # noqa: BLE001
        log.error("Spreads ingest/match failed: %s", e)

    try:
        catalog = mlb_ingest.ingest_f5_winners()
        matched, rejects = mlb_matcher.match_f5_winners(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("F5 WINNER MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_f5_winners(matched))
    except Exception as e:  # noqa: BLE001
        log.error("F5 winner ingest/match failed: %s", e)

    try:
        catalog = mlb_ingest.ingest_f5_totals()
        matched, rejects = mlb_matcher.match_f5_totals(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("F5 TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_f5_totals(matched))
    except Exception as e:  # noqa: BLE001
        log.error("F5 total ingest/match failed: %s", e)

    try:
        catalog = mlb_ingest.ingest_f5_spreads()
        matched, rejects = mlb_matcher.match_f5_spreads(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("F5 SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_f5_spreads(matched))
    except Exception as e:  # noqa: BLE001
        log.error("F5 spread ingest/match failed: %s", e)

    # College football (CFB) — a second SPORT, wired 2026-09-13. Same
    # try/except-per-family isolation as the MLB families above.
    try:
        catalog = cfb_ingest.ingest()
        matched, rejects = cfb_matcher.match_games(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("CFB GAME MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_cfb_games(matched))
    except Exception as e:  # noqa: BLE001
        log.error("CFB game ingest/match failed: %s", e)

    try:
        catalog = cfb_ingest.ingest_totals()
        matched, rejects = cfb_matcher.match_totals(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("CFB TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_cfb_totals(matched))
    except Exception as e:  # noqa: BLE001
        log.error("CFB total ingest/match failed: %s", e)

    try:
        catalog = cfb_ingest.ingest_spreads()
        matched, rejects = cfb_matcher.match_spreads(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("CFB SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_cfb_spreads(matched))
    except Exception as e:  # noqa: BLE001
        log.error("CFB spread ingest/match failed: %s", e)

    try:
        catalog = cfb_ingest.ingest_team_totals()
        matched, rejects = cfb_matcher.match_team_totals(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("CFB TEAM TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_cfb_team_totals(matched))
    except Exception as e:  # noqa: BLE001
        log.error("CFB team total ingest/match failed: %s", e)

    try:
        catalog = cfb_ingest.ingest_overtimes()
        matched, rejects = cfb_matcher.match_overtimes(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("CFB OVERTIME MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_cfb_overtimes(matched))
    except Exception as e:  # noqa: BLE001
        log.error("CFB overtime ingest/match failed: %s", e)

    # NFL — a THIRD SPORT, wired 2026-09-13. Same try/except-per-family
    # isolation as the MLB/CFB families above.
    try:
        catalog = nfl_ingest.ingest()
        matched, rejects = nfl_matcher.match_games(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("NFL GAME MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_nfl_games(matched))
    except Exception as e:  # noqa: BLE001
        log.error("NFL game ingest/match failed: %s", e)

    try:
        catalog = nfl_ingest.ingest_totals()
        matched, rejects = nfl_matcher.match_totals(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("NFL TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_nfl_totals(matched))
    except Exception as e:  # noqa: BLE001
        log.error("NFL total ingest/match failed: %s", e)

    try:
        catalog = nfl_ingest.ingest_spreads()
        matched, rejects = nfl_matcher.match_spreads(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("NFL SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_nfl_spreads(matched))
    except Exception as e:  # noqa: BLE001
        log.error("NFL spread ingest/match failed: %s", e)

    try:
        catalog = nfl_ingest.ingest_team_totals()
        matched, rejects = nfl_matcher.match_team_totals(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("NFL TEAM TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_nfl_team_totals(matched))
    except Exception as e:  # noqa: BLE001
        log.error("NFL team total ingest/match failed: %s", e)

    try:
        catalog = nfl_ingest.ingest_overtimes()
        matched, rejects = nfl_matcher.match_overtimes(catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("NFL OVERTIME MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_nfl_overtimes(matched))
    except Exception as e:  # noqa: BLE001
        log.error("NFL overtime ingest/match failed: %s", e)

    # NFL 1st Half — a fourth NFL market WINDOW, wired 2026-09-13 (closing
    # the real coverage gap identified that day — see the LiveNflFirstHalf*
    # module note above).
    try:
        catalog = nfl_ingest.ingest_first_half_winners()
        matched, rejects = nfl_matcher.match_first_half_winners(
            catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("NFL 1H WINNER MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_nfl_first_half_winners(matched))
    except Exception as e:  # noqa: BLE001
        log.error("NFL 1st half winner ingest/match failed: %s", e)

    try:
        catalog = nfl_ingest.ingest_first_half_spreads()
        matched, rejects = nfl_matcher.match_first_half_spreads(
            catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("NFL 1H SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_nfl_first_half_spreads(matched))
    except Exception as e:  # noqa: BLE001
        log.error("NFL 1st half spread ingest/match failed: %s", e)

    try:
        catalog = nfl_ingest.ingest_first_half_totals()
        matched, rejects = nfl_matcher.match_first_half_totals(
            catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("NFL 1H TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_nfl_first_half_totals(matched))
    except Exception as e:  # noqa: BLE001
        log.error("NFL 1st half total ingest/match failed: %s", e)

    try:
        catalog = nfl_ingest.ingest_first_half_team_totals()
        matched, rejects = nfl_matcher.match_first_half_team_totals(
            catalog.kalshi, catalog.polymarket)
        for rej in rejects:
            log.warning("NFL 1H TEAM TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)
        live.extend(build_live_nfl_first_half_team_totals(matched))
    except Exception as e:  # noqa: BLE001
        log.error("NFL 1st half team total ingest/match failed: %s", e)

    # NFL Quarters (1st-4th) + 2nd Half — wired 2026-09-13, same coverage-gap
    # fix. One loop over nfl_periods.PERIODS instead of fifteen named
    # blocks, matching that module's own one-parametrized-module discipline.
    for _period, _meta in nfl_periods.PERIODS.items():
        try:
            catalog = nfl_periods.ingest_period_winners(_period)
            matched, rejects = nfl_periods.match_period_winners(
                catalog.kalshi, catalog.polymarket, _period)
            for rej in rejects:
                log.warning("NFL %s WINNER MATCH REJECT %s: %s",
                           _meta["label"], rej.match_key, rej.reason)
            live.extend(build_live_period_winners(matched))
        except Exception as e:  # noqa: BLE001
            log.error("NFL %s winner ingest/match failed: %s", _meta["label"], e)

        try:
            catalog = nfl_periods.ingest_period_spreads(_period)
            matched, rejects = nfl_periods.match_period_spreads(
                catalog.kalshi, catalog.polymarket, _period)
            for rej in rejects:
                log.warning("NFL %s SPREAD MATCH REJECT %s: %s",
                           _meta["label"], rej.match_key, rej.reason)
            live.extend(build_live_period_spreads(matched))
        except Exception as e:  # noqa: BLE001
            log.error("NFL %s spread ingest/match failed: %s", _meta["label"], e)

        try:
            catalog = nfl_periods.ingest_period_totals(_period)
            matched, rejects = nfl_periods.match_period_totals(
                catalog.kalshi, catalog.polymarket, _period)
            for rej in rejects:
                log.warning("NFL %s TOTAL MATCH REJECT %s: %s",
                           _meta["label"], rej.match_key, rej.reason)
            live.extend(build_live_period_totals(matched))
        except Exception as e:  # noqa: BLE001
            log.error("NFL %s total ingest/match failed: %s", _meta["label"], e)

    # Tennis (ATP + WTA) — a FOURTH SPORT, wired 2026-09-14 the SAME cycle
    # it was built - see the LiveTennisMatch module note above for why.
    for _tour in tennis_ingest.TOURS:
        try:
            catalog = tennis_ingest.ingest_matches(_tour)
            matched, rejects = tennis_matcher.match_matches(catalog.kalshi, catalog.polymarket)
            for rej in rejects:
                log.warning("TENNIS %s MATCH REJECT %s: %s", _tour.upper(),
                           rej.match_key, rej.reason)
            live.extend(build_live_tennis_matches(matched))
        except Exception as e:  # noqa: BLE001
            log.error("Tennis %s match ingest/match failed: %s", _tour, e)

        for _unit in ("games", "sets"):
            try:
                catalog = tennis_ingest.ingest_totals(_tour, _unit)
                matched, rejects = tennis_matcher.match_totals(catalog.kalshi, catalog.polymarket)
                for rej in rejects:
                    log.warning("TENNIS %s TOTAL %s MATCH REJECT %s: %s", _tour.upper(),
                               _unit.upper(), rej.match_key, rej.reason)
                live.extend(build_live_tennis_totals(matched))
            except Exception as e:  # noqa: BLE001
                log.error("Tennis %s total %s ingest/match failed: %s", _tour, _unit, e)

            try:
                catalog = tennis_ingest.ingest_spreads(_tour, _unit)
                matched, rejects = tennis_matcher.match_spreads(catalog.kalshi, catalog.polymarket)
                for rej in rejects:
                    log.warning("TENNIS %s SPREAD %s MATCH REJECT %s: %s", _tour.upper(),
                               _unit.upper(), rej.match_key, rej.reason)
                live.extend(build_live_tennis_spreads(matched))
            except Exception as e:  # noqa: BLE001
                log.error("Tennis %s spread %s ingest/match failed: %s", _tour, _unit, e)

        try:
            catalog = tennis_ingest.ingest_set_winners(_tour)
            matched, rejects = tennis_matcher.match_set_winners(catalog.kalshi, catalog.polymarket)
            for rej in rejects:
                log.warning("TENNIS %s SET WINNER MATCH REJECT %s: %s", _tour.upper(),
                           rej.match_key, rej.reason)
            live.extend(build_live_tennis_set_winners(matched))
        except Exception as e:  # noqa: BLE001
            log.error("Tennis %s set winner ingest/match failed: %s", _tour, e)

    return live


def _build_dispatch_maps(live_things: list) -> tuple[dict, dict]:
    by_kalshi_ticker: dict[str, list] = {}
    by_pm_slug: dict[str, list] = {}
    for live in live_things:
        # LiveGame/LiveCfbGame/LiveNflGame/LiveTennisMatch/
        # LiveTennisSetWinner have two Kalshi tickers (away/home, or
        # player_a/player_b for tennis); everything else has one
        # (`kalshi_ticker`) - normalize to a tuple either way.
        tickers = ((live.kalshi_away_ticker, live.kalshi_home_ticker)
                  if isinstance(live, (LiveGame, LiveCfbGame, LiveNflGame,
                                       LiveTennisMatch, LiveTennisSetWinner))
                  else (live.kalshi_ticker,))
        for ticker in tickers:
            by_kalshi_ticker.setdefault(ticker, []).append(live)
        by_pm_slug.setdefault(live.pm_slug, []).append(live)
    return by_kalshi_ticker, by_pm_slug


def _log_roster_summary(live_things: list, by_kalshi_ticker: dict,
                        by_pm_slug: dict, out_path: str) -> None:
    n_games = sum(1 for g in live_things if isinstance(g, LiveGame))
    n_totals = sum(1 for g in live_things if isinstance(g, LiveTotal))
    n_spreads = sum(1 for g in live_things if isinstance(g, LiveSpread))
    n_f5_win = sum(1 for g in live_things if isinstance(g, LiveF5Winner))
    n_f5_total = sum(1 for g in live_things if isinstance(g, LiveF5Total))
    n_f5_spread = sum(1 for g in live_things if isinstance(g, LiveF5Spread))
    n_cfb_games = sum(1 for g in live_things if isinstance(g, LiveCfbGame))
    n_cfb_totals = sum(1 for g in live_things if isinstance(g, LiveCfbTotal))
    n_cfb_spreads = sum(1 for g in live_things if isinstance(g, LiveCfbSpread))
    n_cfb_team_totals = sum(1 for g in live_things if isinstance(g, LiveCfbTeamTotal))
    n_cfb_overtimes = sum(1 for g in live_things if isinstance(g, LiveCfbOvertime))
    n_nfl_games = sum(1 for g in live_things if isinstance(g, LiveNflGame))
    n_nfl_totals = sum(1 for g in live_things if isinstance(g, LiveNflTotal))
    n_nfl_spreads = sum(1 for g in live_things if isinstance(g, LiveNflSpread))
    n_nfl_team_totals = sum(1 for g in live_things if isinstance(g, LiveNflTeamTotal))
    n_nfl_overtimes = sum(1 for g in live_things if isinstance(g, LiveNflOvertime))
    n_nfl_1h_winner = sum(1 for g in live_things if isinstance(g, LiveNflFirstHalfWinner))
    n_nfl_1h_spread = sum(1 for g in live_things if isinstance(g, LiveNflFirstHalfSpread))
    n_nfl_1h_total = sum(1 for g in live_things if isinstance(g, LiveNflFirstHalfTotal))
    n_nfl_1h_team_total = sum(1 for g in live_things if isinstance(g, LiveNflFirstHalfTeamTotal))
    n_period_winner = sum(1 for g in live_things if isinstance(g, LivePeriodWinner))
    n_period_spread = sum(1 for g in live_things if isinstance(g, LivePeriodSpread))
    n_period_total = sum(1 for g in live_things if isinstance(g, LivePeriodTotal))
    n_tennis_match = sum(1 for g in live_things if isinstance(g, LiveTennisMatch))
    n_tennis_total = sum(1 for g in live_things if isinstance(g, LiveTennisTotal))
    n_tennis_spread = sum(1 for g in live_things if isinstance(g, LiveTennisSpread))
    n_tennis_set_winner = sum(1 for g in live_things if isinstance(g, LiveTennisSetWinner))

    log.info("live-detecting MLB: %d moneyline, %d total, %d spread, %d F5 "
            "winner, %d F5 total, %d F5 spread | CFB: %d game, %d total, "
            "%d spread, %d team total, %d overtime | NFL full game: %d "
            "game, %d total, %d spread, %d team total, %d overtime | "
            "NFL 1st half: %d winner, %d spread, %d total, %d team total | "
            "NFL periods (1Q-4Q+2H): %d winner, %d spread, %d total | "
            "Tennis (ATP+WTA): %d match, %d total, %d spread, %d set winner "
            "match(es): %d kalshi tickers, %d polymarket markets -> %s "
            "(next rescan in %ds)",
            n_games, n_totals, n_spreads, n_f5_win, n_f5_total, n_f5_spread,
            n_cfb_games, n_cfb_totals, n_cfb_spreads, n_cfb_team_totals,
            n_cfb_overtimes, n_nfl_games, n_nfl_totals, n_nfl_spreads,
            n_nfl_team_totals, n_nfl_overtimes,
            n_nfl_1h_winner, n_nfl_1h_spread, n_nfl_1h_total, n_nfl_1h_team_total,
            n_period_winner, n_period_spread, n_period_total,
            n_tennis_match, n_tennis_total, n_tennis_spread, n_tennis_set_winner,
            len(by_kalshi_ticker), len(by_pm_slug), out_path,
            config.LIVE_DETECTOR_RESCAN_SECONDS)


async def run(out_path: str | None = None, *, stop: asyncio.Event | None = None,
              risk_manager=None) -> None:
    """
    Watches all six MLB market families, all five CFB families, and all
    fourteen NFL families (full-game x5, 1st Half x4, Quarters/2nd Half x5
    - the last nine wired 2026-09-13 to close the REST-polling coverage
    gap, see this module's top-level docstring) over ONE shared pair of
    WebSocket connections — not 25 separate pairs. Every Live* class
    duck-types the same update_kalshi/update_polymarket/recompute
    protocol, so they all dispatch through the same by-ticker / by-slug
    maps regardless of sport or family.

    `risk_manager` (added 2026-09-22, Michael: "wire to the fast path"):
    forwarded into every g.recompute() call below - a genuine no-op for
    26 of the 27 Live* classes (only LiveGame's recompute() actually
    threads it through to a real execution attempt; see
    _recompute_window()/_open_window()/_attempt_real_execution()). None
    (the default) keeps this whole module pure detection-only, exactly
    its original behavior - real execution is opt-in via this parameter,
    the same "None means unchanged" pattern bot/ev_live.py already
    established for its own recompute() signatures.

    REAL BUG found live 2026-09-20 (Michael: "for arbbot keep trying to
    find the issue") - see config.LIVE_DETECTOR_RESCAN_SECONDS's comment
    for the full incident: this used to build the market roster
    (_ingest_all()) exactly ONCE and then run the WebSocket streams
    forever against that fixed snapshot - a session that had been running
    ~9 hours logged ZERO window events the whole time because the games
    it happened to catch at startup weren't live yet, and every game that
    started or finished afterward was invisible for the rest of the run.
    Restructured into an outer loop mirroring bot/ev_live.py's own
    already-proven periodic-rebuild pattern (see that module's run() for
    the precedent this follows): rebuild the roster and dispatch maps
    every config.LIVE_DETECTOR_RESCAN_SECONDS, tearing down and
    recreating the WebSocket streams each time. The retry-on-empty
    behavior added 2026-09-19 (config.LIVE_DETECTOR_INITIAL_INGEST_
    RETRY_S) is preserved as the fast path for a genuinely/transiently
    empty ingest, distinct from the slower rescan cadence used once a
    real roster is up and running.
    """
    os.makedirs("data", exist_ok=True)
    out_path = out_path or time.strftime("data/live_windows_%Y%m%d.jsonl")
    out = open(out_path, "a", buffering=1)

    global _MAKER, _PAPER_MAKER, _LEADLAG, _PM_MAKER, _GAME_STATE
    if config.PM_MAKER_PAPER:
        from . import pm_maker as _pmm
        _PM_MAKER = _pmm.PMMakerPaper(time.strftime("data/pm_maker_paper_%Y%m%d.jsonl"))
    paper_task = None
    if config.LEADLAG_PAPER:
        from . import leadlag as _ll
        _LEADLAG = _ll.LeadLagPaper(time.strftime("data/leadlag_paper_%Y%m%d.jsonl"),
                                    risk_manager=risk_manager)
        if config.LEADLAG_LIVE and risk_manager is not None:
            log.warning("LEADLAG LIVE ON: real 1-contract trades, Polymarket first, per-game cap "
                        "%s, up to %d games at once (LEADLAG_LIVE=0 to turn off)",
                        config.LEADLAG_MAX_LIVE_PER_GAME or "none", config.LEADLAG_MAX_PARALLEL)
    game_state_task = None
    gstate = None
    if config.MAKER_PAPER or config.MAKER_MODE:
        from . import game_state as _gs
        gstate = _gs.GameStatePoller(time.strftime("data/game_periods_%Y%m%d.jsonl"))
        _GAME_STATE = gstate

        async def _poll_game_state(g=gstate):
            loop = asyncio.get_running_loop()
            while True:
                try:
                    await loop.run_in_executor(None, g.poll_once)
                except Exception:  # noqa: BLE001 - keep polling
                    log.exception("game state poll failed")
                await asyncio.sleep(_gs.POLL_S)
        game_state_task = asyncio.ensure_future(_poll_game_state())
    if config.MAKER_PAPER:
        _PAPER_MAKER = maker.PaperMaker(time.strftime("data/maker_paper_%Y%m%d.jsonl"),
                                        game_state=gstate)

        async def _paper_summary(pm=_PAPER_MAKER):
            while True:
                await asyncio.sleep(300)
                log.warning("PAPER MAKER %s", pm.summary())
                if _LEADLAG is not None:
                    log.warning("LEADLAG PAPER %s", _LEADLAG.summary())
                if _PM_MAKER is not None:
                    log.warning("PM MAKER PAPER %s", _PM_MAKER.summary())
                if config.MEMDIAG:
                    _memdiag()
        paper_task = asyncio.ensure_future(_paper_summary())
        from . import latency as _latency
        _latency_tasks = _latency.start("live_detector")  # noqa: F841 - read-only timing
    fill_stream = fill_task = backstop_task = release_task = warm_task = None
    if risk_manager is not None:
        started_at = time.time()

        async def _release_positions(rm=risk_manager):
            # every 60s: free position slots whose market settled/closed
            loop = asyncio.get_running_loop()
            while True:
                try:
                    await loop.run_in_executor(
                        None, executor.release_settled_positions, rm, started_at)
                except Exception:  # noqa: BLE001 - keep it alive
                    log.exception("position release round failed")
                try:
                    await loop.run_in_executor(None, executor.refresh_polymarket_holdings)
                except Exception as exc:  # noqa: BLE001 - keep the last known set
                    # One line, no traceback: seen 62x in 2h on 2026-10-15 during a
                    # Polymarket server outage (InternalServerError) - not our bug.
                    log.warning("Polymarket holdings refresh failed (%s) - keeping the "
                                "last known set", type(exc).__name__)
                await asyncio.sleep(60)
        release_task = asyncio.ensure_future(_release_positions())

        async def _keep_warm():
            # every 25s: keep the order connections open (see executor._http)
            loop = asyncio.get_running_loop()
            while True:
                try:
                    await loop.run_in_executor(None, executor.warm_connections)
                except Exception:  # noqa: BLE001
                    log.exception("connection warm-up failed")
                await asyncio.sleep(25)
        warm_task = asyncio.ensure_future(_keep_warm())
    if config.MAKER_MODE and risk_manager is not None:
        _MAKER = maker.MakerManager(risk_manager)
        _MAKER.tracker.game_state = gstate
        await asyncio.get_running_loop().run_in_executor(None, _MAKER.cancel_leftovers)
        fill_stream = KalshiFillStream(_MAKER.on_fill)
        fill_task = asyncio.ensure_future(fill_stream.run())

        async def _maker_backstop(m=_MAKER):
            # every 10s: catch any fill the feed missed, prune old orders
            loop = asyncio.get_running_loop()
            while True:
                await asyncio.sleep(10)
                try:
                    await loop.run_in_executor(None, m.reconcile)
                    m.prune()
                except Exception:  # noqa: BLE001 - keep the backstop alive
                    log.exception("maker backstop round failed")
        backstop_task = asyncio.ensure_future(_maker_backstop())
        log.warning("MAKER MODE ON: resting Kalshi bids up to %d contracts, max %d at "
                    "once, <= %dc below the ask, %.0fs TTL (MAKER_MODE=0 to turn off)",
                    config.MAKER_CONTRACTS, config.MAKER_MAX_ACTIVE,
                    config.MAKER_MAX_GAP_CENTS, config.MAKER_ORDER_TTL_S)

    try:
        while stop is None or not stop.is_set():
            # Off the event loop (2026-10-11): the ~40s blocking ingest
            # used to freeze every WebSocket task, and with maker mode the
            # Kalshi fill feed dropped on keepalive timeouts during it.
            live_things = await asyncio.get_running_loop().run_in_executor(None, _ingest_all)
            # Derive every allow-listed object's execution map off the event
            # loop too: ~2,100 deep copies on the first wave of live ticks
            # froze the loop long enough (seen live 2026-10-11, ~90s after
            # startup) for the Kalshi fill feed to drop on a keepalive
            # timeout. Doing it here means no tick ever derives one.
            if _MAKER is not None or risk_manager is not None:
                def _precompute_exec_maps(objs=live_things):
                    for obj in objs:
                        if type(obj) in _EXECUTION_FEE_FN and not hasattr(obj, "exec_map"):
                            obj.exec_map = derive_exec_map(obj)
                await asyncio.get_running_loop().run_in_executor(None, _precompute_exec_maps)
            if not live_things:
                log.warning(
                    "no matched MLB, CFB, or NFL markets on this ingest "
                    "attempt (genuinely quiet, or a transient rate limit) "
                    "- retrying in %ds.", config.LIVE_DETECTOR_INITIAL_INGEST_RETRY_S)
                if stop is not None:
                    try:
                        await asyncio.wait_for(
                            stop.wait(), timeout=config.LIVE_DETECTOR_INITIAL_INGEST_RETRY_S)
                        return  # stop signaled during the wait - a real shutdown
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(config.LIVE_DETECTOR_INITIAL_INGEST_RETRY_S)
                continue

            by_kalshi_ticker, by_pm_slug = _build_dispatch_maps(live_things)
            _log_roster_summary(live_things, by_kalshi_ticker, by_pm_slug, out_path)

            # Beyond-top-of-book market context, added 2026-09-14: everything
            # _recompute_window needs to check a candidate window against real
            # trade history and real depth, not just the single quoted price -
            # see _trade_freshness_notes/_depth_notes' docstrings for the concrete
            # findings that motivated each. Bundled into ONE dict (rather than a
            # growing list of positional recompute() params) since Michael asked
            # for three checks in sequence and a fourth (persistence) is still to
            # come - every Live* class's recompute() takes a single `market_data`
            # slot and doesn't need to change again as more checks are added here.
            #   kalshi_last_trade / pm_last_trade: {ref: (last_trade_ts, last_trade_price)}
            #   kalshi_ladder: {ref: (yes_ladder, no_ladder)} (bot/kalshi_orderbook.py's
            #     yes_ask_ladder()/no_ask_ladder()) - BOTH sides, not just yes,
            #     because a single ticker can price two named legs at once (spread's
            #     cover=yes/no_cover=no, totals' over=yes/under=no, ...) and this
            #     dict is keyed only by ticker; see _kalshi_ask_ladder for the real
            #     bug (found 2026-09-15/16) a yes-only version of this had
            #   pm_ladder: {ref: (bids, offers)} - the raw book halves; which
            #     orientation is the actual ask ladder for a given leg isn't known
            #     until compared against that leg's own quoted price (see
            #     _pm_ask_ladder)
            # `ref` is always a Kalshi ticker or Polymarket US slug, matching
            # combo["leg_1_ref"]/combo["leg_2_ref"] exactly, so every check can
            # look a leg up directly with no per-family team/side->ticker mapping.
            # Kalshi's trade data is populated by the `trade` WS channel
            # (event="trade" on the SAME on_kalshi_change callback - see
            # kalshi_ws.py's _on_trade); Polymarket's trade data needs no new
            # subscription at all, since `stats.lastTradeSetTime`/`lastTradePx`
            # already ride on every marketData message this module already
            # consumes. Ladders for both venues come from the SAME book object
            # already being applied to `.ask`/`.ask_size` each update - no new
            # subscription there either. Rebuilt fresh each rescan, same as the
            # dispatch maps - a stale ladder/trade entry for a game that just
            # dropped out of the roster is harmless (never looked up again).
            market_data = {
                "kalshi_last_trade": {}, "pm_last_trade": {},
                "kalshi_ladder": {}, "pm_ladder": {},
            }

            def on_kalshi_change(book: KalshiBook, event: str,
                                 _by_kalshi_ticker=by_kalshi_ticker,
                                 _market_data=market_data) -> None:
                now = time.time()
                if book.last_trade_ts is not None:
                    _market_data["kalshi_last_trade"][book.market_ticker] = (
                        book.last_trade_ts, book.last_trade_price)
                # yes_ask_ladder()/no_ask_ladder() prices are integer CENTS
                # (bot/kalshi_orderbook.py works in cents throughout) but every leg
                # price this module compares against (combo["leg_1_price"], .ask,
                # etc.) is DOLLARS - real bug caught live 2026-09-14 testing this
                # against a real ladder (a top price of 59 read straight through
                # would compare as "58.41 off" from a 0.59 quote, not "0 off").
                # Convert here, once, rather than at every call site. BOTH ladders
                # are stored, not just yes - see _kalshi_ask_ladder for the real
                # bug (found 2026-09-15/16) a yes-only version of this line had.
                levels = max(20, int(config.SWEEP_TARGET_CONTRACTS))
                _market_data["kalshi_ladder"][book.market_ticker] = (
                    [(round(c / 100, 4), q) for c, q in book.yes_ask_ladder(levels=levels)],
                    [(round(c / 100, 4), q) for c, q in book.no_ask_ladder(levels=levels)],
                )
                for g in _by_kalshi_ticker.get(book.market_ticker, []):
                    g.update_kalshi(book.market_ticker, book)
                    g.recompute(out, config.MIN_ARB_EDGE, now, _market_data,
                               risk_manager)

            def on_pm_change(book: PMBook, _by_pm_slug=by_pm_slug,
                             _market_data=market_data) -> None:
                now = time.time()
                if book.last_trade_ts is not None:
                    _market_data["pm_last_trade"][book.market_slug] = (
                        book.last_trade_ts, book.last_trade_price)
                _market_data["pm_ladder"][book.market_slug] = (book.bids, book.offers)
                _market_data.setdefault("pm_meta", {})[book.market_slug] = (
                    now, book.state, book.transact_time)
                for g in _by_pm_slug.get(book.market_slug, []):
                    g.pm_meta = (now, book.state, book.transact_time)
                    g.update_polymarket(book)
                    g.recompute(out, config.MIN_ARB_EDGE, now, _market_data,
                               risk_manager)

            kalshi_stream = KalshiOrderBookStream(
                list(by_kalshi_ticker), on_change=on_kalshi_change)
            pm_stop = asyncio.Event()
            pm_stream = PolymarketOrderBookStream(
                list(by_pm_slug), on_change=on_pm_change)

            tasks = [asyncio.ensure_future(kalshi_stream.run()),
                    asyncio.ensure_future(pm_stream.run(stop=pm_stop))]

            if stop is not None:
                stop_waiter = asyncio.ensure_future(stop.wait())
                done, _pending = await asyncio.wait(
                    [stop_waiter], timeout=config.LIVE_DETECTOR_RESCAN_SECONDS)
                if stop_waiter not in done:
                    stop_waiter.cancel()
            else:
                await asyncio.sleep(config.LIVE_DETECTOR_RESCAN_SECONDS)

            kalshi_stream.stop()
            pm_stop.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if _over_memory_limit():
                return          # exit cleanly; systemd (Restart=always) starts a fresh process
    finally:
        if fill_stream is not None:
            fill_stream.stop()
            fill_task.cancel()
            backstop_task.cancel()
        if release_task is not None:
            release_task.cancel()
        if warm_task is not None:
            warm_task.cancel()
        if paper_task is not None:
            paper_task.cancel()
        if game_state_task is not None:
            game_state_task.cancel()
        _MAKER = None
        out.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("polymarket_us").setLevel(logging.WARNING)
    # Real execution from the fast path, added 2026-09-22 (Michael: "wire
    # to the fast path") - a SEPARATE RiskManager instance from bot/
    # main.py's own (each process has always had its own in-memory one;
    # what's new is that this one can now also send real orders). Cross-
    # process double-execution is prevented at the db.arb_fills layer,
    # not by sharing this object - see executor.execute_matched_
    # opportunity()'s own docstring.
    # Added 2026-10-09: every Polymarket price this process uses comes from
    # the WebSocket (confirmed live: a full book snapshot arrives within
    # ~0.6s of subscribing, even on quiet markets), so its ingest step's
    # per-market REST bbo() calls were pure overhead that kept tripping the
    # shared rate-limit cooldown - see polymarket_client.disable_rest_prices().
    polymarket_client.disable_rest_prices()
    # Spreads/totals are only in each game's full event now (2026-10-24).
    polymarket_client.enable_full_event_markets()
    try:
        asyncio.run(run(risk_manager=RiskManager(state_path=config.RISK_STATE_PATH)))
    except KeyboardInterrupt:
        pass
    except (KalshiAuthError, PolymarketCredentialsError) as e:
        print(f"\nCredential problem: {e}\n")
        sys.exit(1)
