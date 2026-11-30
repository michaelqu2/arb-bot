"""
Read-only wrapper around the SportsGameOdds REST API (v2) — the data
source for this project's book-reliability backtest (bot/book_backtest.py)
and, eventually, a sharp-book comparison once a specific book/provider is
settled on. Mirrors bot/kalshi_client.py's shape: a handful of thin
functions returning raw dicts, no normalization — that happens downstream.

CONFIRMED LIVE (2026-09-13), not assumed from docs or marketing copy:
- Base URL https://api.sportsgameodds.com/v2, auth via the `x-api-key`
  header (their docs also mention an `apiKey` query param — the header
  form is used here and confirmed working).
- The free "Amateur" tier does NOT include Pinnacle, Circa, or BetOnline
  — each request for one of those returns a 400 "unavailable at your
  current subscription tier", contrary to marketing pages that implied
  Pinnacle was in the free 80+ book list. It DOES include DraftKings,
  FanDuel, Caesars, BetMGM, ESPN Bet, Bovada, WilliamHill, Unibet, and
  PointsBet — see FREE_TIER_BOOKS below.
- Every odds entry can carry a `fairOdds` field: a de-vigged CONSENSUS
  price from SportsGameOdds' own regression across their book panel —
  NOT attributable to any single sharp book. Verified live: a moneyline's
  home/away fairOdds implied probabilities summed to exactly 1.0, so it
  really is already vig-free, just not "Pinnacle's number" specifically.
- Historical per-bookmaker odds (`byBookmaker`) are populated for RECENT
  completed games but come back EMPTY for games from previous seasons —
  confirmed by comparing a Sept 2026 completed game (byBookmaker
  populated) against a Feb 2024 one (byBookmaker == {}). Don't assume a
  deep backtest window is available on this tier; the usable sample only
  grows as this project keeps polling week to week.
- CFB's leagueID is "NCAAF", not "CFB" — confirmed live (both other
  guesses 400'd).
"""

from __future__ import annotations

import json
import threading
import time

import requests

from bot import config

BASE_URL = "https://api.sportsgameodds.com/v2"

# Pacing is tuned to the ACCOUNT'S CURRENT TIER, not a fixed guess -
# re-check `GET /account/usage/` (see bot/config.py's `SPORTSGAMEODDS_
# API_KEY` note) before assuming either number below if the tier ever
# changes again. Pro tier activated 2026-09-15, confirmed live via
# /account/usage/: 300 req/min, unlimited monthly objects (vs the free
# "Amateur" tier's 10 req/min AND a 2,500-object/month cap that was the
# real binding wall for weeks - see the CIRCUIT_COOLDOWN_S note below,
# which describes that now-resolved free-tier incident).
#
# CHANGED 2026-09-20 (Michael: "run the report of the bet found and fix
# bugs" -> a live check found bot.ev_main's sharp ingest failing ~73% of
# the time): the OLD value here (0.2s = 5 req/s = exactly 300/min) left
# ZERO real headroom even for ONE process, and this key is shared with
# bot/ev_live.py running concurrently as a second process - two
# processes each independently pacing to "the whole budget" was always
# going to collide. 0.25s = 4 req/s = 240/min per process, leaving real
# room for a second process/session sharing this key (bot/main.py's arb
# path doesn't use this client, but nothing prevents a second manual test
# session from doing so concurrently - see the "Concurrent sessions"
# memory note). RETRY_BACKOFF_S is the fallback if a burst trips a 429
# anyway.
MIN_REQUEST_INTERVAL_S = 0.25
RETRY_BACKOFF_S = 5
MAX_RETRIES = 3

# Circuit breaker: a real live run (2026-09-13), BEFORE Pro access, showed
# that once the account-wide limit is genuinely exhausted (that incident
# was the free tier's 2,500-object/MONTH cap, not the per-minute number -
# see bot/config.py's SPORTSGAMEODDS_API_KEY note for the full story), it
# can stay exhausted well past a single request's own ~60s worth of
# retries. Without this, bot/ev_main.py's 6 market families each paid that
# same ~60s retry cost independently against a wall already known to be
# up. Kept at the same value post-Pro: with no monthly cap left, a 429 now
# would only come from a genuine per-minute burst (300 req/min), and a 90s
# cooldown is still a reasonable, cheap safety margin for that case - once
# MAX_RETRIES is exhausted, every SUBSEQUENT call fails FAST (no HTTP
# request at all) until CIRCUIT_COOLDOWN_S has passed.
CIRCUIT_COOLDOWN_S = 90

# REAL BUG found live 2026-09-20, the SAME session as the pacing-lock fix
# above: this key is shared by TWO separate processes (bot/ev_main.py and
# bot/ev_live.py), each with its OWN per-process pacing/circuit state -
# every restart of both together (or ev_live's periodic full-league
# rescan, config.EV_LIVE_RESCAN_SECONDS, landing at the same moment as
# ev_main's continuous cycle) let their combined request rate exceed the
# real 300/min account limit even though each process's OWN pacing was
# individually within budget, then each process kept re-tripping its own
# LOCAL circuit independently without knowing the other had just gotten
# the shared key rate-limited seconds earlier - the exact cross-process
# thundering-herd pattern bot/polymarket_client.py already hit and fixed
# for Polymarket's Cloudflare ban (see that module's own writeup). Fixed
# the same way: a small shared cooldown file every process reads before a
# request and writes on a trip, so one process's confirmed 429 makes every
# OTHER process back off too instead of finding out the hard way a moment
# later. Wall-clock time.time() (not time.monotonic()) throughout, for the
# same reason polymarket_client.py uses it - monotonic time isn't
# comparable across processes.
_SHARED_CIRCUIT_FILE = "data/sportsgameodds_circuit.json"


def _read_shared_circuit_state() -> dict:
    try:
        with open(_SHARED_CIRCUIT_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _shared_circuit_until() -> float:
    return float(_read_shared_circuit_state().get("until", 0.0))


def _write_shared_circuit_state(until: float) -> None:
    try:
        with open(_SHARED_CIRCUIT_FILE, "w") as f:
            json.dump({"until": until, "trip_ts": time.time()}, f)
    except Exception:
        pass  # best-effort - a write failure just falls back to per-process-only protection


_last_request_ts = 0.0
_circuit_open_until = 0.0
# REAL BUG found live 2026-09-20: this pacing was written assuming ONE
# caller at a time (true when bot/ev_main.py polled its 10 (sport,
# family) pairs sequentially). The same-day parallelization
# (EV_POLL_MAX_WORKERS, see config.py) made _get() a genuinely concurrent
# entry point with NO lock protecting the read-wait-write of
# `_last_request_ts` - multiple threads could all read the same stale
# timestamp, each compute a near-zero `wait`, and fire in a burst instead
# of serializing to one request per MIN_REQUEST_INTERVAL_S. A live check
# the same day found ~73% of sharp-ingest calls failing with the circuit
# open as a direct result. This lock restores the pacing's original
# one-at-a-time guarantee under real thread-pool concurrency.
_pacing_lock = threading.Lock()


class CircuitOpen(RuntimeError):
    """Raised without making a request when a recent call already
    confirmed the account-wide rate limit is exhausted."""

LEAGUE_IDS = {
    "nfl": "NFL",
    "cfb": "NCAAF",
    # CONFIRMED LIVE 2026-09-15, once Pro access unblocked GET /leagues/
    # (?sportID=TENNIS returned exactly these two entries) — this was a
    # guess as of 2026-09-14 (the account-wide monthly quota was exhausted
    # at the time), and it happened to be right on the first try, unlike
    # "CFB" -> "NCAAF" (see the CFB architecture bullet in CLAUDE.md).
    "tennis_atp": "ATP",
    "tennis_wta": "WTA",
    # CONFIRMED LIVE 2026-09-21 via GET /leagues/?sportID=BASEBALL - "MLB"
    # is a real entry in the response (also confirmed "KBO" exists there,
    # relevant if Korean baseball is ever added).
    "mlb": "MLB",
}

# Verified live 2026-09-13 against the free "Amateur" tier key in use —
# re-check if the account tier ever changes. NOT a claim about which of
# these are "sharp"; that's exactly the question bot/book_backtest.py
# exists to answer empirically instead of assuming.
FREE_TIER_BOOKS = (
    "draftkings", "fanduel", "caesars", "betmgm",
    "espnbet", "bovada", "williamhill", "unibet", "pointsbet",
)


def _get(path: str, params: dict) -> dict:
    global _last_request_ts, _circuit_open_until
    params = {k: v for k, v in params.items() if v is not None}

    # Circuit check is wall-clock (time.time()), not monotonic, and takes
    # the LATER of this process's own trip and the cross-process shared
    # file - see _SHARED_CIRCUIT_FILE's comment above for why a shared,
    # wall-clock-comparable value is needed here (pacing below stays on
    # monotonic - it's purely per-process, no cross-process comparison
    # needed there).
    now = time.time()
    open_until = max(_circuit_open_until, _shared_circuit_until())
    if now < open_until:
        _circuit_open_until = open_until  # cache the (possibly longer) shared cooldown
        raise CircuitOpen(
            f"SportsGameOdds rate limit was confirmed exhausted "
            f"{CIRCUIT_COOLDOWN_S - (open_until - now):.0f}s ago - "
            f"skipping this call rather than retrying against a known wall. "
            f"Cools down in {open_until - now:.0f}s.")

    for attempt in range(MAX_RETRIES + 1):
        # Locked so concurrent callers (bot/ev_main.py's thread pool, see
        # config.EV_POLL_MAX_WORKERS) genuinely serialize to one request
        # per MIN_REQUEST_INTERVAL_S instead of racing on a stale
        # `_last_request_ts` and bursting - see that global's own comment
        # for the real incident this fixes. The lock is released BEFORE
        # the actual HTTP call so threads still wait on the network
        # concurrently (the point of the thread pool); it only forces the
        # requests to be *sent* one-at-a-time, spaced out.
        with _pacing_lock:
            wait = MIN_REQUEST_INTERVAL_S - (time.monotonic() - _last_request_ts)
            if wait > 0:
                time.sleep(wait)
            _last_request_ts = time.monotonic()

        resp = requests.get(
            f"{BASE_URL}{path}",
            params=params,
            headers={"x-api-key": config.SPORTSGAMEODDS_API_KEY},
            timeout=20,
        )
        if resp.status_code == 429 and attempt < MAX_RETRIES:
            time.sleep(RETRY_BACKOFF_S)
            continue
        if resp.status_code == 429:
            _circuit_open_until = time.time() + CIRCUIT_COOLDOWN_S
            _write_shared_circuit_state(_circuit_open_until)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            raise RuntimeError(f"SportsGameOdds error: {data.get('error')}")
        return data


def list_events_page(
    sport: str,
    starts_after: str | None = None,
    starts_before: str | None = None,
    odds_available: bool | None = None,
    odds_present: bool | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> dict:
    """
    One page of /events/ for `sport` (a key of LEAGUE_IDS above). Returns the raw
    {"success", "data", "nextCursor"} dict — callers that want every page
    should use iter_events() instead of calling this in a loop by hand.
    """
    if sport not in LEAGUE_IDS:
        raise ValueError(f"unknown sport {sport!r}, expected one of {list(LEAGUE_IDS)}")
    return _get("/events/", {
        "leagueID": LEAGUE_IDS[sport],
        "startsAfter": starts_after,
        "startsBefore": starts_before,
        "oddsAvailable": "true" if odds_available else None,
        "oddsPresent": "true" if odds_present else None,
        "limit": limit,
        "cursor": cursor,
    })


# REAL BUG found live 2026-09-20: bot/sharp_ingest.py's per-family sharp
# ingest functions (ingest_sharp_moneylines/_totals/_spreads/
# _team_totals) EACH independently call iter_events(sport, ...) with the
# IDENTICAL arguments for the same sport - so one bot/ev_main.py cycle
# triggered up to 4 redundant full-league sweeps for NFL and 4 more for
# CFB, not one each, directly inflating request volume against the
# shared 300/min budget (see MIN_REQUEST_INTERVAL_S's comment for the
# rest of that incident). Fixed with a short-lived, single-flight cache
# keyed by the exact call signature: the first caller for a given key
# does the real fetch (holding `_events_cache_lock_for(key)` so
# concurrent callers for the SAME key block and then reuse its result
# instead of each firing their own redundant sweep); a cache hit within
# config.SHARP_EVENTS_CACHE_TTL_S skips the network entirely. TTL is
# short on purpose - this only needs to cover one poll_once() cycle's
# concurrent fan-out, not serve minutes-stale pregame odds.
_events_cache: dict[tuple, tuple] = {}  # key -> (cached_at, list[dict])
_events_cache_locks: dict[tuple, threading.Lock] = {}
_events_cache_locks_guard = threading.Lock()


def _events_cache_lock_for(key: tuple) -> threading.Lock:
    with _events_cache_locks_guard:
        lock = _events_cache_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _events_cache_locks[key] = lock
        return lock


# --- Owls Insight routing (2026-11-29) ------------------------------------------------
# With SCREENER_SOURCE=owls (.env) the +EV bots' sharp prices come from Owls via
# bot/owls_feed.py, which builds events in this module's SportsGameOdds shape, so
# bot/sharp_ingest.py's normalizers run unchanged. Leagues Owls isn't wired for (tennis)
# return nothing. Historical/backtest queries (odds_present) stay on SportsGameOdds.
_OWLS_LEAGUE = {"nfl": "NFL", "cfb": "NCAAF", "tennis_atp": "ATP", "tennis_wta": "WTA"}
_OWLS_PREFIX = {"nfl": "NFL", "ncaaf": "NCAAF", "nba": "NBA", "ncaab": "NCAAB", "nhl": "NHL", "mlb": "MLB",
                "wnba": "WNBA"}


def _owls_mode() -> bool:
    try:
        from .ev_screener import source
        return source() == "owls"
    except Exception:  # noqa: BLE001
        return False


def _owls_events(sport: str, starts_after: str | None, starts_before: str | None) -> list[dict]:
    from . import owls_feed
    lg = _OWLS_LEAGUE.get(sport)
    if not lg:
        return []
    lo, hi = _iso_ts(starts_after), _iso_ts(starts_before)
    out = []
    for e in owls_feed.fetch_league(lg):
        t = _iso_ts((e.get("status") or {}).get("startsAt"))
        if (lo is not None and (t is None or t < lo)) or (hi is not None and (t is None or t >= hi)):
            continue
        out.append(e)
    return out


def _iso_ts(s) -> float | None:
    if not s:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def iter_events(
    sport: str,
    starts_after: str | None = None,
    starts_before: str | None = None,
    odds_available: bool | None = None,
    odds_present: bool | None = None,
    limit: int = 100,
    max_pages: int = 20,
):
    """
    Yield every event dict across all pages of a query, following
    nextCursor. max_pages is a hard stop so a pagination bug can't spin
    forever against a rate-limited free-tier key. Results are cached
    (single-flight, short TTL) per the exact call signature - see the
    module comment above `_events_cache` for why.
    """
    if not odds_present and _owls_mode():
        yield from _owls_events(sport, starts_after, starts_before)
        return
    key = (sport, starts_after, starts_before, odds_available, odds_present,
          limit, max_pages)

    cached = _events_cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < config.SHARP_EVENTS_CACHE_TTL_S:
        yield from cached[1]
        return

    with _events_cache_lock_for(key):
        # Re-check: another thread may have just populated this exact key
        # while we were waiting for the lock.
        cached = _events_cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < config.SHARP_EVENTS_CACHE_TTL_S:
            yield from cached[1]
            return

        events = list(_iter_events_uncached(
            sport, starts_after, starts_before, odds_available, odds_present,
            limit, max_pages))
        _events_cache[key] = (time.monotonic(), events)

    yield from events


def _iter_events_uncached(
    sport: str,
    starts_after: str | None,
    starts_before: str | None,
    odds_available: bool | None,
    odds_present: bool | None,
    limit: int,
    max_pages: int,
):
    cursor = None
    for _ in range(max_pages):
        page = list_events_page(
            sport, starts_after=starts_after, starts_before=starts_before,
            odds_available=odds_available, odds_present=odds_present,
            limit=limit, cursor=cursor,
        )
        yield from page.get("data", [])
        cursor = page.get("nextCursor")
        if not cursor:
            return


def list_completed_events(sport: str, starts_after: str, starts_before: str) -> list[dict]:
    """
    Every event in [starts_after, starts_before) that has odds recorded,
    filtered down to ones actually marked completed — the raw input
    bot/book_backtest.py scores. ISO 8601 UTC strings, e.g.
    "2026-09-01T00:00:00Z".
    """
    events = iter_events(sport, starts_after=starts_after, starts_before=starts_before,
                          odds_present=True)
    return [e for e in events if e.get("status", {}).get("completed")]


def get_events_by_ids(event_ids: list) -> list:
    """
    Fetch specific events by their SportsGameOdds eventID(s) in ONE
    request, via the `eventIDs` (comma-separated) query param — no
    leagueID needed, since an eventID is already globally unique. Used by
    bot/ev_live.py to refresh ONLY the games confirmed live via Kalshi/
    Polymarket's own signals (bot/ev_liveness.py), instead of re-sweeping
    an entire league every cycle the way the pre-game bot (bot/ev_main.py)
    does — one event object bundles ALL of that game's markets (moneyline/
    spread/total), so ONE request here refreshes every family at once for
    every live game, not one request per family.
    """
    if not event_ids:
        return []
    from . import owls_feed
    ow = [i for i in event_ids if owls_feed.is_owls_id(i)]
    rest = [i for i in event_ids if not owls_feed.is_owls_id(i)]
    out = []
    if ow:          # current board games first; a game no longer on the board -> its final score
        want, found = set(ow), set()
        for pre in sorted({i.split(":", 1)[0] for i in ow}):
            lgs = ["ATP", "WTA"] if pre == "tennis" else [_OWLS_PREFIX[pre]] if pre in _OWLS_PREFIX else []
            for e in (x for lg in lgs for x in owls_feed.fetch_league(lg)):
                if e.get("eventID") in want:
                    out.append(e)
                    found.add(e["eventID"])
        missing = [i for i in ow if i not in found]
        if missing:
            out += owls_feed.fetch_finished(missing)
    if rest:
        data = _get("/events/", {"eventIDs": ",".join(rest), "limit": len(rest)})
        out += data.get("data", [])
    return out
