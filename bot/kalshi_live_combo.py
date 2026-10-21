"""
All-Kalshi combos priced from the LIVE order-book stream (2026-10-18).

Why: bot/kalshi_internal.py priced every combo from Kalshi's bulk /markets
list, and during live play that list lags the real book - measured on
Florida St @ Miami, 6-10 of 48 in-play markets were 2-17c off the order book
at any moment, so nearly every in-game "deal" the scanner found was an old
price (every recheck at the single-market endpoint and the order book agreed
with each other, not with the list).

Now the bulk list is used only for STRUCTURE (which markets form a ladder,
which spread pairs with which moneyline - that doesn't change mid-game),
rebuilt every config.KALSHI_LIVE_COMBO_RESCAN_S. Prices come from the same
orderbook_delta WebSocket feed bot/live_detector.py uses. Every time a book
changes, the combos touching that market are re-priced; one clearing
KALSHI_COMBO_MIN_EDGE with >= 1 contract on each leg is handed to
bot/kalshi_combo.py, which re-reads both markets and trades 1 + 1 for real
when KALSHI_COMBO_LIVE=1 (all of its guards unchanged).

Positive-edge sightings go to data/kalshi_live_combo_<date>.jsonl (at most
one line per pair per KALSHI_LIVE_COMBO_LOG_EVERY_S) so how often / how big /
how long they last can be measured.

Usage: python -m bot.kalshi_live_combo
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import re
import time

from . import config, kalshi_client
from .kalshi_combo import KalshiComboTrader, pair_edge
from .kalshi_internal import GAMES, LADDERS, coef, ladder_key

log = logging.getLogger("arb_bot.kalshi_live_combo")


def build_structure(list_markets=None):
    """Every two-leg combo that pays >= $1 whatever happens:
    [(kind, coef, a_ticker, 'yes', b_ticker, 'no'), ...].
    Ladder: YES(over a) + NO(over b), a < b. ML+spread: YES(team wins) +
    NO(team wins by > L), with the moneyline from the spread's OWN game
    series (full-game spreads never pair with first-5 winners)."""
    lm = list_markets or kalshi_client.list_markets
    combos = []
    game_yes = {}
    for g in set(GAMES.values()):
        for m in lm(series_ticker=g):
            team = m["ticker"].rsplit("-", 1)[-1]
            game_yes[(g, m["event_ticker"].split("-", 1)[1], team)] = m["ticker"]
    for s in LADDERS:
        c = coef(s)
        groups = collections.defaultdict(list)
        for m in lm(series_ticker=s):
            if m.get("strike_type") != "greater" or m.get("floor_strike") is None:
                continue
            groups[ladder_key(m)].append(m)
        for (ev, team), ms in groups.items():
            ms.sort(key=lambda m: m["floor_strike"])
            for i, a in enumerate(ms):
                for b in ms[i + 1:]:
                    if b["floor_strike"] > a["floor_strike"]:
                        combos.append((s, c, a["ticker"], "yes", b["ticker"], "no"))
            if s in GAMES and team:
                g = game_yes.get((GAMES[s], ev.split("-", 1)[1], team))
                if g:
                    for b in ms:
                        combos.append((s + "+ML", c, g, "yes", b["ticker"], "no"))
    for s in PROP_LADDERS + EXTRA_LADDERS:
        combos += generic_ladder_combos(s, lm(series_ticker=s))
    return combos


def rules_template(m) -> str:
    """The market's rules text with every number blanked out. Two rungs are
    only paired when this matches exactly - same subject, same stat, same
    event, only the threshold differs (2026-10-21 guard for every non-game-
    line ladder: a mis-keyed pair would look like free money and isn't)."""
    return re.sub(r"\d[\d,]*(?:\.\d+)?", "#", m.get("rules_primary") or "").strip()


def generic_ladder_combos(series: str, markets) -> list:
    """Ladder pairs for one series of '<subject>-<line>' tickers.
      greater (YES = value > floor): YES(lower floor) + NO(higher floor)
      less    (YES = value < cap):   YES(higher cap)  + NO(lower cap)
    Either pair pays >= $1 whatever the value. Markets are grouped by
    (ticker minus its last segment, strike type, rules template)."""
    groups = collections.defaultdict(list)
    for m in markets:
        st = m.get("strike_type")
        strike = m.get("floor_strike") if st == "greater" else m.get("cap_strike") if st == "less" else None
        if strike is None or not m.get("rules_primary"):
            continue
        groups[(prop_ladder_key(m), st, rules_template(m))].append((float(strike), m))
    out = []
    for (_, st, _), ms in groups.items():
        ms.sort(key=lambda x: x[0])
        for i, (sa, a) in enumerate(ms):
            for sb, b in ms[i + 1:]:
                if sb <= sa:
                    continue
                if st == "greater":
                    out.append((series, PROP_FEE_COEF, a["ticker"], "yes", b["ticker"], "no"))
                else:
                    out.append((series, PROP_FEE_COEF, b["ticker"], "yes", a["ticker"], "no"))
    return out


# Player-prop ladders (2026-10-21, Michael: "what if we try more niche market
# like player"). Ticker shape <series>-<event>-<PLAYER>-<line>, e.g.
# KXNFLRECYDS-26OCT25DENARI-ARIEHIGGINS84-40 (40+ receiving yards). The
# game-line key (`ladder_key`) strips digits from the LAST segment, which for
# props is just the line - it would lump every player in a game into one
# ladder and pair different players' lines. Props are keyed by everything
# before the line, i.e. one ladder per player per stat. The "...PROT" twins
# of these series carry identical rules text and are left out.
PROP_LADDERS = ["KXNFLRECYDS", "KXNFLPASSYDS", "KXNFLRSHYDS", "KXNFLREC", "KXNFLPASSTDS", "KXNFLTD",
                "KXNBAPTS", "KXNBAREB", "KXNBAAST", "KXNBA3PT", "KXNBAPRA",
                "KXMLBHIT", "KXMLBHR", "KXMLBKS", "KXMLBHRR"]
# Prop fee multipliers aren't verified per series: price every prop at the
# full 0.07 base (the higher fee - it can only make a combo look worse).
PROP_FEE_COEF = 0.07


def prop_ladder_key(m):
    return m["ticker"].rsplit("-", 1)[0]


# Non-sports and other-sport ladders found by surveying every open Kalshi
# market for liquid ladder series (2026-10-21, Michael: "find more niche but
# liquid market... keep adding more markets"). Watch-only unless
# KALSHI_COMBO_EXTRA_LIVE=1. Same full 0.07 fee as props.
EXTRA_LADDERS = [
    # crypto daily price ladders (24/7, the most-traded ladders on Kalshi)
    "KXBTCD", "KXETHD", "KXBNBD", "KXXRPD",
    # NBA game lines (season opens 2026-10-21), soccer, tennis game ladders
    "KXNBASPREAD", "KXNBATOTAL", "KXNBA1HSPREAD", "KXNBA1HTOTAL", "KXNBATEAMTOTAL",
    "KXUCLTOTAL", "KXUCLSPREAD", "KXUCLTEAMTOTAL", "KXUCL1HSPREAD", "KXUCL1HTOTAL",
    "KXJLEAGUETOTAL", "KXJLEAGUESPREAD", "KXJLEAGUE1HTOTAL", "KXJ2LEAGUETOTAL",
    "KXLALIGASPREAD", "KXLALIGATOTAL", "KXEPLSPREAD", "KXEPLTOTAL",
    "KXATPGSPREAD", "KXATPGTOTAL", "KXNHLTOTAL", "KXNHLSPREAD",
    # economics, commodities, weather, culture
    "KXAAAGASW", "KXAAAGASM", "KXAAAGASMINM", "KXAAAGASMAXM", "KXDIESELW", "KXDIESELMON",
    "KXWTI", "KXBRENTD", "KXCPI", "KXCPIYOY", "KXRAIN", "KXRT", "KXYTVIEWSHIGH",
    "KXALBUMEQUIV", "KXSPACEXCOUNT", "KXMC", "KXEOWEEK", "KXBWAYATTENDANCE",
    "KXHORMUZWEEKLY", "KXSUEZWEEKLY", "KXPANAMAWEEKLY", "KXBABELMANDEBWEEKLY",
]


def is_prop(kind: str) -> bool:
    return kind in PROP_LADDERS


def watch_only(kind: str) -> bool:
    if kind in PROP_LADDERS:
        return not config.KALSHI_COMBO_PROPS_LIVE
    if kind in EXTRA_LADDERS:
        return not config.KALSHI_COMBO_EXTRA_LIVE
    return False


def book_ask(book, side: str):
    """(price dollars, contracts) at the best ask for `side`, or None."""
    if book is None or not book.is_ready():
        return None
    q = book.yes_ask() if side == "yes" else book.no_ask()
    if q is None:
        return None
    cents, qty = q
    if not 0 < cents < 100:
        return None
    return cents / 100.0, qty


class LiveComboScanner:
    def __init__(self, combos, trader=None, *, now=None, log_path=None):
        self.combos = combos
        # combos indexed by (ticker, side) of each leg: when a market's YES ask
        # moves, only combos using its YES side need re-pricing (2026-10-18:
        # re-pricing every combo on every delta blocked the stream's ping).
        self.by_leg = collections.defaultdict(list)
        for cb in combos:
            self.by_leg[(cb[2], cb[3])].append(cb)
            self.by_leg[(cb[4], cb[5])].append(cb)
        self.quotes: dict = {}          # (ticker, side) -> (price, size) or None
        self.trader = trader
        self._now = now or time.time
        self._log_path = log_path
        self._last_logged: dict = {}
        self._pending: set = set()
        self.sightings = 0

    def tickers(self):
        return list(dict.fromkeys(t for t, _ in self.by_leg))

    def on_change(self, book, event=None):
        t = book.market_ticker
        self._event_ms = getattr(book, "exchange_ts_ms", None)
        for side in ("yes", "no"):
            if (t, side) not in self.by_leg:
                continue
            q = book_ask(book, side)
            if self.quotes.get((t, side)) == q:
                continue                    # this side's best ask didn't move
            self.quotes[(t, side)] = q
            if q is None:
                continue
            for cb in self.by_leg[(t, side)]:
                self._evaluate(cb)

    def edge_of(self, cb):
        kind, c, a, a_side, b, b_side = cb
        qa, qb = self.quotes.get((a, a_side)), self.quotes.get((b, b_side))
        if qa is None or qb is None:
            return None
        (pa, sa), (pb, sb) = qa, qb
        return pair_edge(pa, pb, c), pa, sa, pb, sb

    def _evaluate(self, cb):
        r = self.edge_of(cb)
        if r is None:
            return
        edge, pa, sa, pb, sb = r
        if edge <= 0 or sa < 1 or sb < 1:
            return
        self.sightings += 1
        self._record(cb, edge, pa, sa, pb, sb)
        if edge >= config.KALSHI_COMBO_MIN_EDGE and self.trader is not None:
            if watch_only(cb[0]):
                return      # new market types stay watch-only until switched on
            self._dispatch(cb)

    def _record(self, cb, edge, pa, sa, pb, sb):
        key = (cb[2], cb[4])
        now = self._now()
        if now - self._last_logged.get(key, 0) < config.KALSHI_LIVE_COMBO_LOG_EVERY_S:
            return
        self._last_logged[key] = now
        log.info("LIVE COMBO %s %s YES @%.2f + %s NO @%.2f edge %+.4f (sizes %.0f/%.0f)",
                 cb[0], cb[2], pa, cb[4], pb, edge, sa, sb)
        if not self._log_path:
            return
        try:
            with open(self._log_path(), "a") as f:
                f.write(json.dumps({"t": round(now, 3), "kind": cb[0], "a": cb[2], "a_px": pa,
                                    "a_size": sa, "b": cb[4], "b_px": pb, "b_size": sb,
                                    "edge": round(edge, 4)}) + "\n")
        except OSError as e:
            log.debug("could not log sighting: %s", e)

    def _dispatch(self, cb):
        """Hand the combo to the trader off the stream's read loop (its REST
        recheck and orders take ~0.1-0.5s); one in flight per pair."""
        key = (cb[2], cb[4])
        if key in self._pending:
            return
        self._pending.add(key)
        from . import latency
        latency.record("combo_trigger_ms", latency.since_epoch_ms(getattr(self, "_event_ms", None)))
        loop = asyncio.get_running_loop()

        def run():
            try:
                self.trader.try_pair(cb[0], cb[2], cb[3], cb[4], cb[5], cb[1])
            except SystemExit:
                log.error("kill switch tripped in the all-Kalshi trader - stopping")
                os._exit(1)
            except Exception:  # noqa: BLE001
                log.exception("combo trade on %s / %s crashed", cb[2], cb[4])
            finally:
                self._pending.discard(key)

        loop.run_in_executor(None, run)


def _sighting_path():
    folder = os.path.dirname(os.path.abspath(config.DB_PATH))
    return os.path.join(folder, time.strftime("kalshi_live_combo_%Y%m%d.jsonl"))


async def run_forever() -> None:
    from .kalshi_ws import KalshiOrderBookStream
    trader = KalshiComboTrader()
    from . import latency
    latency_tasks = latency.start("kalshi_combo")  # noqa: F841 - read-only timing
    log.warning("all-Kalshi LIVE combo scanner started: real orders %s (min edge %.3f, 1 contract/leg)",
                "ON" if config.KALSHI_COMBO_LIVE and not config.DRY_RUN else "OFF",
                config.KALSHI_COMBO_MIN_EDGE)
    loop = asyncio.get_running_loop()
    while True:
        try:
            combos = await loop.run_in_executor(None, build_structure)
        except Exception as e:  # noqa: BLE001
            log.warning("structure build failed (%r) - retrying in 30s", e)
            await asyncio.sleep(30)
            continue
        scanner = LiveComboScanner(combos, trader, log_path=_sighting_path)
        tickers = scanner.tickers()[:config.KALSHI_LIVE_COMBO_MAX_TICKERS]
        log.warning("streaming %d markets covering %d combos", len(tickers), len(combos))
        stream = KalshiOrderBookStream(tickers, on_change=scanner.on_change)
        task = asyncio.ensure_future(stream.run())
        await asyncio.sleep(config.KALSHI_LIVE_COMBO_RESCAN_S)
        stream.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        log.info("rescan: %d positive sightings this round", scanner.sightings)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    asyncio.run(run_forever())
