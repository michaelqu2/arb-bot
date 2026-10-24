"""
Polymarket US market-data client — read-only.

Targets **Polymarket US** (the CFTC-regulated exchange, api.polymarket.us),
via the official `polymarket-us` SDK. NOT the international exchange at
polymarket.com, which is geoblocked to US IPs — see CLAUDE.md for that
history.

Public market data (events, markets, order books) needs no credentials.
Order placement (not built) needs an Ed25519 API key created at
polymarket.us/developer after identity verification in the app.

Docs: https://docs.polymarket.us
"""

import contextlib
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from . import config

try:
    import fcntl  # POSIX only (macOS/Linux) - this project doesn't target Windows
except ImportError:  # pragma: no cover - platform-dependent
    fcntl = None

try:
    from polymarket_us import PolymarketUS
    from polymarket_us.errors import RateLimitError
    _client = PolymarketUS()  # no keys -> public endpoints only
except Exception:  # pragma: no cover - SDK missing; ingest() will surface it
    _client = None
    RateLimitError = Exception  # never matches; keeps the except clause below valid

log = logging.getLogger("arb_bot.polymarket_client")

# REAL BUG found live 2026-09-18: every one of the ~14 call sites below
# wrapped its own client.markets.bbo(slug) in a bare try/except that
# silently swallowed a Cloudflare rate-limit ban (RateLimitError - a
# temporary IP-level ban, not a per-request 429 that clears on its own
# next try) the exact same way it swallowed a genuine one-off failure,
# then immediately moved on to the NEXT market's bbo() call - which,
# still banned, also failed, and so on through however many hundreds or
# thousands of markets a single ingest call was working through. With
# four long-running processes (bot.main/live_detector/ev_main/ev_live)
# all sharing this same module from the same machine/IP, this became
# self-sustaining: a single real ban got re-triggered by the very act of
# continuing to hammer through it. Measured live: one bot.ev_main cycle
# made 8,203 Polymarket requests, 8,169 (99.6%) were 429s; over a full
# 13h run, 672,942 of 676,692 (99.4%). That's not "some opportunities
# missed" - it's most of the Polymarket side of nearly every market
# family going dark for hours at a time, a direct, material cause of
# "why are there so few executable opportunities" alongside the
# already-thin real edge documented elsewhere in this project.
# _bbo() adds the same class of circuit breaker bot/sharp_odds_client.py
# already uses for a different API: the FIRST RateLimitError opens the
# circuit and every call for POLYMARKET_CIRCUIT_COOLDOWN_S afterward
# returns {} immediately, with NO request sent - stopping the
# self-inflicted re-triggering instead of blindly retrying. No per-call
# pacing is added (unlike sharp_odds_client's 0.2s/request) - a single
# ingest call can need thousands of these, so a fixed per-request delay
# would make a real cycle unworkably slow; letting a ban actually expire
# by not re-triggering it is the fix that matters here, not spacing out
# well-behaved traffic.
#
# REAL BUG found live 2026-09-19 (Michael: "there is DEFINITELY a lot of
# opportunity with polymarket. try to figure out bug if it exists"):
# `_circuit_open_until` is PER-PROCESS module state, but the ban itself is
# a Cloudflare IP-level ban shared by bot.main/live_detector/ev_main/
# ev_live all at once (4 processes, one machine, one IP). Confirmed live:
# in an 18-minute window, the four processes tripped this circuit 34
# separate times between them - each process's own circuit had no idea
# the OTHER three had just gotten the same IP banned seconds earlier, so
# as soon as any one process's local 60s cooldown expired, it (or another
# process) would immediately re-trigger a ban that, from Cloudflare's
# side, may never have actually cleared - the exact self-sustaining
# re-triggering pattern the ORIGINAL circuit breaker was built to stop,
# just recreated one level up, across processes instead of within one.
# Every request made during a live ban - even a well-behaved one from a
# process whose OWN circuit was still closed - fails and reads back as
# "no live ask" to the ingest layer, which is then reported as a
# venue-record flag ("missing an ask") indistinguishable from a genuinely
# thin market. This is a real, material cause of Polymarket opportunities
# looking one-sided/untradeable far more often than the real book is.
#
# Fixed with a small shared cooldown file (`data/polymarket_circuit.json`)
# that every process reads before a request and writes on a trip - cheap
# (a few bytes, best-effort, all I/O wrapped so a permissions/disk issue
# degrades to the old per-process-only behavior rather than crashing).
# Wall-clock time.time() throughout (not time.monotonic()) specifically
# because monotonic time is only comparable within ONE process - sharing
# a cooldown across processes needs a clock they actually agree on.
#
# EXPONENTIAL BACKOFF added 2026-09-19, same day, after confirming live
# that the flat cooldown above still wasn't enough on its own: a direct
# probe (list_cfb_spreads(), a single real ingest call) got banned again
# within seconds of the shared circuit closing, three separate times in a
# row - the real ban outlasts one cooldown period under this project's
# actual aggregate request volume. Each consecutive trip now DOUBLES the
# cooldown (base POLYMARKET_CIRCUIT_COOLDOWN_S, capped at
# POLYMARKET_CIRCUIT_MAX_COOLDOWN_S), resetting to the base once
# POLYMARKET_CIRCUIT_RESET_AFTER_S has passed since the last trip with no
# new one - see config.py's comments on both constants for the reasoning.
_circuit_open_until = 0.0
_CIRCUIT_FILE = "data/polymarket_circuit.json"


def _read_circuit_state() -> dict:
    try:
        with open(_CIRCUIT_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _shared_circuit_until() -> float:
    return float(_read_circuit_state().get("until", 0.0))


def _retry_after_seconds(exc: Exception) -> float | None:
    """
    REAL FINDING live 2026-09-20 (Michael: "for polymarket do i need a
    new api key or you can fix this"): inspected the actual 429 response
    directly (bypassing our own retry logic) rather than continuing to
    guess. It's Cloudflare error 1015 ("Access denied ... used Cloudflare
    to restrict access") - a genuine rate-limiting WAF rule, NOT an
    account/API-key-level block (a new API key would authenticate at a
    layer Cloudflare never reaches when it blocks like this - it would
    not help). Critically, the response carries a real
    `Retry-After: 10` header - Cloudflare itself says 10 SECONDS, not
    the 60-600s this module had been guessing and escalating to. A live
    burst probe confirmed the shape: 5 rapid requests succeeded, the 6th
    got this exact 429/1015 response. The prior fixed/escalating cooldown
    was self-imposing an outage far longer than the server ever asked
    for, and because multiple processes kept bursting again the instant
    OUR OWN (too-long) cooldown ended, the exponential backoff kept
    compounding a problem rooted in ignoring the server's own answer.
    Returns None if the header is missing/unparseable - callers fall
    back to the configured default in that case, never crash on it.
    """
    response = getattr(exc, "response", None)
    if response is None:
        return None
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _trip_circuit(base_cooldown_s: float, retry_after_s: float | None = None) -> tuple:
    global _circuit_open_until
    now = time.time()
    state = _read_circuit_state()
    last_trip_ts = float(state.get("trip_ts", 0.0))
    consecutive = int(state.get("consecutive_trips", 0))
    if now - last_trip_ts > config.POLYMARKET_CIRCUIT_RESET_AFTER_S:
        consecutive = 0  # long enough clean stretch - treat this as a fresh, isolated trip
    consecutive += 1

    if retry_after_s is not None:
        # REAL BUG found live 2026-09-20, the SAME day the Retry-After fix
        # itself landed: with 4 processes sharing one circuit, several of
        # them can race through the instant it closes and each independently
        # 429 within the same second or two - a real coordination/
        # thundering-herd effect, not evidence the underlying violation is
        # getting worse. Exponentially multiplying a REAL 10s server value
        # on top of that (10 -> 20 -> 40 -> 80 -> ...) reached the 600s cap
        # within about 6 near-simultaneous trips and then stayed pinned
        # there - a live circuit-state check showed 81 consecutive trips,
        # almost entirely capped at 600s, hours after the Retry-After fix
        # was supposed to have made this faster, not the same. Cloudflare's
        # own header is the authoritative answer to "how long until this
        # specific violation clears" - trusted directly, uninflated. If a
        # SUSTAINED problem exists (not just a startup race), it will show
        # up as Cloudflare returning a LARGER Retry-After on its own, which
        # this still respects - it just no longer compounds a punishment
        # on top of the server's own number for the common race case.
        cooldown = min(retry_after_s, config.POLYMARKET_CIRCUIT_MAX_COOLDOWN_S)
    else:
        # No real signal to anchor to - fall back to escalating our own
        # guessed default, same reasoning as before: a sustained problem
        # with no server guidance should back off harder each time, not
        # retry at the same guessed rate forever.
        cooldown = min(base_cooldown_s * (2 ** (consecutive - 1)),
                       config.POLYMARKET_CIRCUIT_MAX_COOLDOWN_S)

    until = now + cooldown
    _circuit_open_until = until
    try:
        with open(_CIRCUIT_FILE, "w") as f:
            json.dump({"until": until, "trip_ts": now, "consecutive_trips": consecutive}, f)
    except Exception:
        pass  # best-effort - a write failure just falls back to per-process-only protection
    return until, cooldown


_last_request_ts = 0.0
# REAL BUG found live 2026-09-21 (Michael: "Polymarket definitely should
# have edge since on picktheodds there are a ton. So make sure you are
# correct with that"): investigating why bot.ev_main's recent cycles
# showed 0 Polymarket US records for EVERY (sport, family), every single
# cycle, found the EXACT SAME thread-safety bug already found and fixed
# in bot/sharp_odds_client.py's pacing THE SAME DAY: this pacing was
# written assuming ONE caller at a time (true before bot/ev_main.py's
# poll_once() ran its 10 (sport, family) pairs concurrently via a thread
# pool - see config.EV_POLL_MAX_WORKERS). With no lock around the
# read-wait-write of `_last_request_ts`, multiple threads calling _pace()
# at once (every family's Polymarket ingest calls this before every
# _bbo()/_events_list() call - easily hundreds to thousands of times per
# cycle for CFB alone) could all see the same stale timestamp and fire in
# a burst instead of serializing to one request per
# POLYMARKET_MIN_REQUEST_INTERVAL_S - a direct, plausible cause of the
# persistent Cloudflare rate-limit hits seen in the logs (the shared
# circuit file showed `consecutive_trips: 10`, i.e. barely closing before
# re-tripping) and the resulting near-total Polymarket data loss (a
# blocked circuit makes _events_list() return [] silently - see that
# function's docstring - so a circuit that's open more often than not
# during a sweep can wipe out an entire sport's Polymarket catalog for
# that cycle, even though Kalshi's own REST calls are unaffected).
_pacing_lock = threading.Lock()

# CROSS-PROCESS pacing, added 2026-09-21 (Michael: "keep fixing"),
# following up on the match-key price-filtering fix landed earlier the
# same session. That fix cut circuit trips roughly 5x (measured live:
# ~2.6 trips/sec -> ~0.5 trips/sec) and got real Polymarket data flowing
# again for the first time in hours - but the circuit was still
# essentially always-open, because `_pace()` above only paces ONE
# process's own traffic. bot.main/bot.live_detector/bot.ev_main/
# bot.ev_live are FOUR always-on processes, each independently pacing to
# "the whole POLYMARKET_MIN_REQUEST_INTERVAL_S budget" - the same
# per-process-only gap already found and fixed for bot/sharp_odds_
# client.py's own rate limit, just one level up (across processes, not
# across threads within one). A shared file holding the next allowed
# request time - read, waited on if needed, then advanced - makes ALL
# FOUR processes draw from the SAME global slot queue, so the combined
# rate across every process, not just each one individually, respects
# POLYMARKET_MIN_REQUEST_INTERVAL_S. Best-effort, no OS-level file lock
# (a rare read-then-write race between two processes just means an
# occasional slightly-tighter-than-intended gap, not a correctness bug) -
# the same risk tradeoff this project's own shared circuit-cooldown file
# already accepts, not a new one.
_PACING_FILE = "data/polymarket_pacing.json"


def _read_shared_next_slot() -> float:
    try:
        with open(_PACING_FILE) as f:
            return float(json.load(f).get("next_allowed_ts", 0.0))
    except Exception:
        return 0.0


def _write_shared_next_slot(next_allowed_ts: float) -> None:
    try:
        with open(_PACING_FILE, "w") as f:
            json.dump({"next_allowed_ts": next_allowed_ts}, f)
    except Exception:
        pass  # best-effort - a write failure just falls back to per-process-only pacing


@contextlib.contextmanager
def _cross_process_pacing_lock():
    """
    REAL RACE found live 2026-09-22 (investigating why opportunity volume
    seemed capped): bot.main and bot.live_detector's "Polymarket US rate
    limit hit" warnings landed at the SAME MILLISECOND on the SAME real
    run, on two DIFFERENT slugs (e.g. both at 03:58:59.377 local,
    asc-nfl-atl-gb-...-pos-2pt5 in one process's log and
    asc-nfl-atl-gb-...-pos-6pt5 in the other's) - each process read
    `_PACING_FILE`'s next_allowed_ts, both saw it was clear, and both
    fired a real request in the same instant. `_pacing_lock` above only
    ever protected threads WITHIN one process; it has no way to stop two
    separate OS processes from racing the same read-then-write on the
    shared file. This is an actual TOCTOU gap between
    `_read_shared_next_slot()` and `_write_shared_next_slot()`, not a
    theoretical one - it shows up as extra, avoidable circuit trips
    (each one costs a real ~10s Cloudflare cooldown across ALL four
    processes) on top of whatever the genuine external rate limit is.

    `fcntl.flock` is a real OS-level lock shared by every process that
    opens the same path (POSIX; this project runs on macOS/Linux only -
    see the `fcntl` import guard above). Locking the read+compute+write
    critical section (NOT the subsequent time.sleep - see `_pace()`)
    closes the race: whichever process gets the lock first writes its
    reservation before the other can even read the stale value. If
    locking fails for any reason (missing fcntl, permissions, disk
    issue), this silently degrades to the old best-effort-only behavior
    instead of raising - matching every other piece of this module's
    fail-open design (the shared circuit/pacing files themselves are
    already "best effort, never crash on I/O failure").
    """
    if fcntl is None:
        yield
        return
    handle = None
    try:
        handle = open(_PACING_FILE + ".lock", "a")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except Exception:
        handle = None
    try:
        yield
    finally:
        if handle is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                handle.close()
            except Exception:
                pass


def _pace() -> None:
    """Proactive pacing before a real network call - see config.
    POLYMARKET_MIN_REQUEST_INTERVAL_S's comment for why this was added
    (measured live: the reactive circuit breaker alone wasn't enough, the
    shared circuit was found stuck open for hours) and `_PACING_FILE`'s
    comment above for why it's now CROSS-PROCESS, not just cross-thread.
    The in-process lock still matters even with the shared file - it
    keeps this process's own concurrent threads (bot/ev_main.py's thread
    pool) from racing each other on the shared-file read-then-write the
    same way _last_request_ts itself used to race. `_cross_process_
    pacing_lock()` (added 2026-09-22) closes the analogous race ACROSS
    processes - see its own docstring for the real, live evidence this
    was actually happening, not just a theoretical gap. The reservation
    is computed and written to the shared file WHILE HOLDING that lock,
    but the actual `time.sleep()` happens AFTER releasing it, so one
    process sleeping doesn't block every other process's ability to read
    the now-current slot and compute its own (later) wait."""
    global _last_request_ts
    with _pacing_lock:
        with _cross_process_pacing_lock():
            now = time.time()
            next_slot = max(_last_request_ts, _read_shared_next_slot())
            wait = next_slot - now
            reserved_until = (next_slot if wait > 0 else now) + config.POLYMARKET_MIN_REQUEST_INTERVAL_S
            _last_request_ts = reserved_until
            _write_shared_next_slot(reserved_until)
        if wait > 0:
            time.sleep(wait)


# Added 2026-10-09. bot/live_detector.py gets every Polymarket price from
# the market-data WebSocket, so the REST bbo() calls its ingest step made
# (one per market, for every family) were pure overhead - and they spent
# the SAME cross-process request budget bot/main.py needs, tripping the
# shared cooldown repeatedly. live_detector calls disable_rest_prices() at
# startup so its ingest normalizes metadata only (every normalize_
# polymarket_*() already treats bbo == {} as "no live ask quoted", not a
# reject) and the WebSocket fills in the real prices. Per-process state:
# bot/main.py is unaffected. The executor's pre-trade recheck calls
# get_moneyline_bbo() directly, NOT _bbo(), so it still fetches a real
# fresh price.
_rest_prices_enabled = True


def disable_rest_prices() -> None:
    global _rest_prices_enabled
    _rest_prices_enabled = False


def _bbo(client, slug: str) -> dict:
    global _circuit_open_until
    if not _rest_prices_enabled:
        return {}
    now = time.time()
    open_until = max(_circuit_open_until, _shared_circuit_until())
    if now < open_until:
        _circuit_open_until = open_until  # cache the (possibly longer) shared cooldown
        return {}
    _pace()
    try:
        return client.markets.bbo(slug).get("marketData", {})
    except RateLimitError as e:
        retry_after = _retry_after_seconds(e)
        until, cooldown = _trip_circuit(config.POLYMARKET_CIRCUIT_COOLDOWN_S, retry_after)
        log.warning(
            "Polymarket US rate limit hit (slug=%s, server Retry-After=%s) - "
            "pausing ALL Polymarket bbo() calls in EVERY process (shared "
            "cooldown file) for %ds instead of continuing to hammer a known "
            "ban.", slug, retry_after, cooldown)
        return {}
    except Exception:
        return {}


def fetch_bbo_batch(client, slugs: list[str]) -> dict[str, dict]:
    """
    Added 2026-09-21 (Michael: "lets fix this completely" - the real
    architecture fix behind the "only fetch Polymarket prices for markets
    that could plausibly match something on Kalshi/sharp data" plan).
    Fetches _bbo() for exactly the given slugs (already filtered down by
    the caller - see bot/cfb_ingest.py's/bot/nfl_ingest.py's restructured
    ingest_*() functions) and nothing else - the REAL fix for the
    thousands-of-unconditional-bbo()-calls-per-cycle problem is never
    asking for a price this codebase was never going to use, not pacing
    or caching the same excessive volume more cleverly. `{}` per slug on
    any failure, same as `_bbo()` itself - callers already handle a
    missing ask as "no live ask quoted", not a crash.
    """
    return {slug: _bbo(client, slug) for slug in slugs}


# REAL GAP found live 2026-09-19, reviewing this same day's shared-
# circuit fix for signs it was actually working: every `_list_*_events()`
# function below calls `client.events.list(...)` directly, completely
# UNPROTECTED by the circuit breaker above - no try/except at all at four
# separate call sites (MLB/CFB/NFL/tennis event discovery). A RateLimitError
# there wouldn't be caught by `_bbo()`'s logic (different call, different
# function), wouldn't open the shared cooldown file, and would propagate
# straight out of these functions to whatever ingest code called them -
# caught only because bot/main.py's poll_once() wraps each per-sport poll
# step in its own broad try/except (confirmed: zero ERROR-level lines in
# a 10h log, so this hasn't actually crashed anything YET), but a ban hit
# here would still silently abort that sport's WHOLE discovery step for
# the cycle, AND wouldn't feed into the shared cooldown the way a bbo()
# ban does - undermining the same cross-process protection just built.
# CORRECTED 2026-09-21, investigating "0 Polymarket US records for every
# family": the "far less often than bbo()" claim above was WRONG, not
# just imprecise - `list_cfb_games()`/`list_cfb_spreads()`/`list_cfb_
# totals()`/`list_cfb_team_totals()` (and the MLB/NFL/tennis analogues)
# EACH independently call `_list_*_events()` again, so one bot.ev_main
# cycle triggers 4 REDUNDANT full-event-list sweeps per sport, not 1 -
# the EXACT SAME redundancy pattern already found and fixed for
# bot/sharp_odds_client.py's iter_events() the same day (see that
# module's SHARP_EVENTS_CACHE_TTL_S). Fixed the same way: a short-lived
# cache keyed by an explicit `cache_key` (NOT the raw params - every call
# bakes in `datetime.now()` at millisecond precision for startTimeMin/
# startTimeMax, so a params-based cache key would never hit twice) that
# each `_list_*_events()` function passes explicitly (its sport name, or
# f"tennis:{series_id}"). This doesn't reduce the (much larger) per-
# market `_bbo()` call volume - that's a separate, deeper architecture
# problem (no batch price endpoint exists in the installed SDK, confirmed
# by inspecting `MarketDetail`'s fields directly - live pricing genuinely
# needs one bbo() call per market) flagged to Michael as real follow-up
# engineering work, not attempted here.
_events_cache: dict[str, tuple[float, list]] = {}
# Last SUCCESSFUL events.list() result per cache_key, kept indefinitely
# and served (up to config.POLYMARKET_EVENTS_STALE_MAX_AGE_S old) when the
# shared cooldown is open or the call fails - see that config's comment.
_events_last_good: dict[str, tuple[float, list]] = {}


# Found 2026-10-24: Polymarket's events.list() now returns ONLY each game's
# winner market; its spreads/totals/team totals/etc. appear only in the full
# event (events.retrieve_by_slug). From about 2026-10-16 every Polymarket
# spread/total family here silently ingested 0 markets (CFB 2,097 Kalshi
# spreads vs 0 Polymarket). markets.list's eventSlug filter is ignored by
# the server (returns unrelated futures), so the full event is fetched per
# game. Opt-in per process (live_detector, the process that trades), because
# every fetch spends the cross-process _pace() budget; cached per event for
# POLYMARKET_EVENT_DETAIL_TTL_S; only games starting within
# POLYMARKET_EVENT_DETAIL_HOURS_AHEAD. Any failure keeps the last good full
# copy, else the listed markets - the winner market is never lost.
_full_event_markets_enabled = False
_event_detail_cache: dict[str, tuple[float, list]] = {}


def enable_full_event_markets() -> None:
    global _full_event_markets_enabled
    _full_event_markets_enabled = True


def _is_game_event(event: dict) -> bool:
    types = [str(m.get("sportsMarketType") or "") for m in event.get("markets", [])]
    return bool(types) and all("winner" in t for t in types)


def _starts_soon(event: dict) -> bool:
    raw = event.get("startTime") or event.get("startDate")
    if not raw:
        return False
    try:
        start = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    hours = (start - datetime.now(timezone.utc)).total_seconds() / 3600
    return -12 <= hours <= config.POLYMARKET_EVENT_DETAIL_HOURS_AHEAD


def _with_all_markets(client, event: dict) -> dict:
    global _circuit_open_until
    slug = event.get("slug")
    if not slug or not _is_game_event(event) or not _starts_soon(event):
        return event
    cached = _event_detail_cache.get(slug)
    if cached is not None and time.time() - cached[0] < config.POLYMARKET_EVENT_DETAIL_TTL_S:
        return {**event, "markets": cached[1]}
    fallback = {**event, "markets": cached[1]} if cached else event
    if time.time() < max(_circuit_open_until, _shared_circuit_until()):
        return fallback
    _pace()
    try:
        full = client.events.retrieve_by_slug(slug)
        full = full.get("event", full)
        markets = full.get("markets") or []
    except RateLimitError as e:
        retry_after = _retry_after_seconds(e)
        _trip_circuit(config.POLYMARKET_CIRCUIT_COOLDOWN_S, retry_after)
        log.warning("Polymarket US rate limit hit (event detail %s) - pausing all calls", slug)
        return fallback
    except Exception:
        return fallback
    listed = {m.get("slug") for m in event.get("markets", [])}
    if not listed <= {m.get("slug") for m in markets}:
        return fallback    # full event doesn't contain what the list showed: don't trust it
    _event_detail_cache[slug] = (time.time(), markets)
    return {**event, "markets": markets}


def _stale_events(cache_key: str | None) -> list[dict]:
    if cache_key is None:
        return []
    last = _events_last_good.get(cache_key)
    if last is None or time.time() - last[0] > config.POLYMARKET_EVENTS_STALE_MAX_AGE_S:
        return []
    return last[1]


# Hasn't manifested in 10h of live data because events.list() is called
# far less often than bbo() (once per sport per cycle vs. potentially
# thousands of per-market bbo() calls) - a real, closeable gap, not
# (yet) an active incident. `_events_list()` mirrors `_bbo()`'s exact
# circuit-breaker check/trip logic so a ban from EITHER endpoint pauses
# and backs off ALL Polymarket traffic together, not just bbo() calls.
def _events_list(client, params: dict, cache_key: str | None = None) -> list[dict]:
    global _circuit_open_until
    if cache_key is not None:
        cached = _events_cache.get(cache_key)
        if cached is not None and time.time() - cached[0] < config.POLYMARKET_EVENTS_CACHE_TTL_S:
            return cached[1]
    now = time.time()
    open_until = max(_circuit_open_until, _shared_circuit_until())
    if now < open_until:
        _circuit_open_until = open_until
        return _stale_events(cache_key)
    _pace()
    try:
        events = client.events.list(params).get("events", [])
        if _full_event_markets_enabled and cache_key is not None:
            events = [_with_all_markets(client, e) for e in events]
        if cache_key is not None:
            _events_cache[cache_key] = (time.time(), events)
            _events_last_good[cache_key] = (time.time(), events)
        return events
    except RateLimitError as e:
        retry_after = _retry_after_seconds(e)
        until, cooldown = _trip_circuit(config.POLYMARKET_CIRCUIT_COOLDOWN_S, retry_after)
        log.warning(
            "Polymarket US rate limit hit (events.list, seriesId=%s, server "
            "Retry-After=%s) - pausing ALL Polymarket calls in EVERY process "
            "(shared cooldown file) for %ds instead of continuing to hammer "
            "a known ban.", params.get("seriesId"), retry_after, cooldown)
        return _stale_events(cache_key)
    except Exception:
        return _stale_events(cache_key)

# Event tickers for a single game look like "mlb-lad-mia-2026-09-12".
# Futures/props ("mlb-nl-2026-11-27-mvp", "mlb-champ-...") are excluded.
_GAME_TICKER_RE = re.compile(r"^mlb-[a-z0-9]{2,3}-[a-z0-9]{2,3}-\d{4}-\d{2}-\d{2}$")

# The full-game moneyline market for a sports event.
MONEYLINE_TYPE = "baseball_team_full_game_winner"
# The full-game combined-runs over/under market. A game usually lists 2-3
# lines (much narrower than Kalshi's wider ladder) — see bot/mlb_ingest.py.
TOTAL_TYPE = "baseball_team_full_game_total"
# The full-game run-line (spread) market. A game usually lists 4 of these
# (2 lines x 2 anchor teams via the slug's pos/neg suffix) — see
# bot/mlb_ingest.py for why the slug's pos/neg naming can't be trusted and
# the literal `description` text is decoded instead.
SPREAD_TYPE = "baseball_team_full_game_spread"
# First 5 innings (F5) analogues, added 2026-09-11 — same market shapes,
# scoped to the first 5 innings. F5_WINNER_TYPE lists THREE markets per
# game (away leads / home leads / tied), not two — see bot/mlb_ingest.py.
F5_WINNER_TYPE = "baseball_team_first_five_winner"
F5_SPREAD_TYPE = "baseball_team_first_five_spread"
F5_TOTAL_TYPE = "baseball_team_first_five_total"
# Added 2026-09-12. TEAM_TOTAL_TYPE is ONE team's own runs (not the
# combined game total already covered by TOTAL_TYPE); EXTRAS_TYPE is a
# single yes/no proposition per game with no team or line at all.
TEAM_TOTAL_TYPE = "baseball_team_total_runs"
EXTRAS_TYPE = "baseball_game_extra_innings"


def _require_client():
    if _client is None:
        raise RuntimeError(
            "polymarket-us SDK not available — `pip install polymarket-us`")
    return _client


def _list_mlb_events(days_ahead: int | None) -> list[dict]:
    """
    Raw event list for the MLB series, each carrying its full `markets`
    array (moneyline, spread, total, props, ...) — callers filter by
    sportsMarketType. Window starts 6h in the PAST so games already
    underway are included — that's where prices actually move. `closed:
    False` plus each market's own `state` check (done in bot/mlb_ingest.py)
    drops finished games.
    """
    client = _require_client()
    if days_ahead is None:
        days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD + 1

    now = datetime.now(timezone.utc)
    return _events_list(client, {
        "seriesId": [config.POLYMARKET_US_MLB_SERIES_ID],
        "startTimeMin": (now - timedelta(hours=6)).isoformat(),
        "startTimeMax": (now + timedelta(days=days_ahead)).isoformat(),
        "closed": False,
        "limit": 200,
        "orderBy": ["startTime"],
        "orderDirection": "asc",
    }, cache_key=f"mlb:{days_ahead}")


def list_mlb_games(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """
    Return one enriched dict per MLB game (in progress or upcoming within
    the window) that has a full-game winner market:

        {"event": <event>, "moneyline": <market>, "bbo": <marketData>}

    `bbo` carries longQuote (ask to buy the AWAY team) / shortQuote (ask to
    buy the HOME team) / bestBid / state. Normalization happens in
    bot/mlb_ingest.py — this just fetches. `fetch_prices` (added
    2026-09-21, wiring MLB into +EV): see bot/polymarket_client.py's
    _list_cfb_markets() docstring for the full reasoning - False skips
    the per-market _bbo() call (metadata only, no price).
    """
    client = _require_client()
    games = []
    for event in _list_mlb_events(days_ahead):
        if not _GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        moneylines = [m for m in event.get("markets", [])
                      if m.get("sportsMarketType") == MONEYLINE_TYPE]
        if not moneylines:
            continue
        market = moneylines[0]
        bbo = {}
        if fetch_prices:
            try:
                bbo = _bbo(client, market["slug"])
            except Exception:
                bbo = {}
        games.append({"event": event, "moneyline": market, "bbo": bbo})

    return games


def list_mlb_totals(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """
    Return one enriched dict per (game, total line) on Polymarket US:

        {"event": <event>, "market": <total market>, "bbo": <marketData>}

    A game usually lists 2-3 lines, each its own entry here. `bbo` carries
    longQuote (ask to buy OVER) / shortQuote (ask to buy UNDER) / bestBid /
    state — same shape as list_mlb_games's moneyline bbo, just relabeled.
    Normalization happens in bot/mlb_ingest.py — this just fetches.
    `fetch_prices`: see list_mlb_games()'s docstring.
    """
    client = _require_client()
    entries = []
    for event in _list_mlb_events(days_ahead):
        if not _GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        totals = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == TOTAL_TYPE]
        for market in totals:
            bbo = {}
            if fetch_prices:
                try:
                    bbo = _bbo(client, market["slug"])
                except Exception:
                    bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})

    return entries


def list_mlb_spreads(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """
    Return one enriched dict per (game, spread market) on Polymarket US:

        {"event": <event>, "market": <spread market>, "bbo": <marketData>}

    A game usually lists 4 of these (2 lines x 2 anchor teams). `bbo` carries
    longQuote/shortQuote for the market's two physical sides — which side is
    which TEAM covering is decided in bot/mlb_ingest.py by reading the
    market's own settlement description, not the slug. Normalization happens
    there — this just fetches. `fetch_prices`: see list_mlb_games()'s
    docstring.
    """
    client = _require_client()
    entries = []
    for event in _list_mlb_events(days_ahead):
        if not _GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        spreads = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == SPREAD_TYPE]
        for market in spreads:
            bbo = {}
            if fetch_prices:
                try:
                    bbo = _bbo(client, market["slug"])
                except Exception:
                    bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})

    return entries


def list_mlb_f5_winners(days_ahead: int | None = None) -> list[dict]:
    """
    Return one enriched dict per (game, F5 winner market) on Polymarket US -
    up to THREE per game (away leads / home leads / tied), each its own
    two-sided market. Same {"event", "market", "bbo"} shape as the other
    list_mlb_* functions.
    """
    client = _require_client()
    entries = []
    for event in _list_mlb_events(days_ahead):
        if not _GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        markets = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == F5_WINNER_TYPE]
        for market in markets:
            try:
                bbo = _bbo(client, market["slug"])
            except Exception:
                bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})

    return entries


def list_mlb_f5_totals(days_ahead: int | None = None) -> list[dict]:
    """F5 analogue of list_mlb_totals()."""
    client = _require_client()
    entries = []
    for event in _list_mlb_events(days_ahead):
        if not _GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        markets = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == F5_TOTAL_TYPE]
        for market in markets:
            try:
                bbo = _bbo(client, market["slug"])
            except Exception:
                bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})

    return entries


def list_mlb_f5_spreads(days_ahead: int | None = None) -> list[dict]:
    """F5 analogue of list_mlb_spreads()."""
    client = _require_client()
    entries = []
    for event in _list_mlb_events(days_ahead):
        if not _GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        markets = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == F5_SPREAD_TYPE]
        for market in markets:
            try:
                bbo = _bbo(client, market["slug"])
            except Exception:
                bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})

    return entries


def list_mlb_team_totals(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """One entry per (game, team, line) - a game usually lists several of
    these (one team's own runs at a few lines each), each its own
    two-sided market. `fetch_prices`: see list_mlb_games()'s docstring."""
    client = _require_client()
    entries = []
    for event in _list_mlb_events(days_ahead):
        if not _GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        markets = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == TEAM_TOTAL_TYPE]
        for market in markets:
            bbo = {}
            if fetch_prices:
                try:
                    bbo = _bbo(client, market["slug"])
                except Exception:
                    bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})

    return entries


def list_mlb_extras(days_ahead: int | None = None) -> list[dict]:
    """One entry per game's extra-innings market (at most one per game)."""
    client = _require_client()
    entries = []
    for event in _list_mlb_events(days_ahead):
        if not _GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        markets = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == EXTRAS_TYPE]
        for market in markets:
            try:
                bbo = _bbo(client, market["slug"])
            except Exception:
                bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})

    return entries


def get_moneyline_bbo(market_slug: str) -> dict:
    """Fresh top-of-book for one moneyline market (executor pre-trade recheck)."""
    return _require_client().markets.bbo(market_slug).get("marketData", {})


# --------------------------------------------------------------------------
# College football (CFB) — a second SPORT, added 2026-09-12. Same "Series
# 225" series-scoped events pattern as MLB, just a different series id and
# ticker prefix ("cfb-<away>-<home>-<date>" vs "mlb-..."). Confirmed live:
# Polymarket US's CFB events carry dozens of sportsMarketTypes per game
# (quarter/half splits, props, etc.) that stay out of scope here - only
# the five filtered below are used, matching Kalshi's five KXNCAAF* series.
# --------------------------------------------------------------------------

_CFB_GAME_TICKER_RE = re.compile(r"^cfb-[a-z0-9]{2,10}-[a-z0-9]{2,10}-\d{4}-\d{2}-\d{2}$")

CFB_MONEYLINE_TYPE = "football_team_full_game_winner"
CFB_SPREAD_TYPE = "football_team_full_game_spread"
CFB_TOTAL_TYPE = "football_team_full_game_total"
CFB_TEAM_TOTAL_TYPE = "football_team_points_full_game_total"
# Polymarket US lists exactly ONE overtime market per game (line 0.5, "any
# OT at all") - confirmed live across every open CFB event, never a
# ladder like Kalshi's KXNCAAFOT. See bot/config.py's note on this series.
CFB_OVERTIME_TYPE = "football_game_overtime"


def _list_cfb_events(days_ahead: int | None) -> list[dict]:
    """CFB analogue of _list_mlb_events() - same window/shape, different series."""
    client = _require_client()
    if days_ahead is None:
        days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD + 1

    now = datetime.now(timezone.utc)
    return _events_list(client, {
        "seriesId": [config.POLYMARKET_US_CFB_SERIES_ID],
        "startTimeMin": (now - timedelta(hours=6)).isoformat(),
        "startTimeMax": (now + timedelta(days=days_ahead)).isoformat(),
        "closed": False,
        "limit": 200,
        "orderBy": ["startTime"],
        "orderDirection": "asc",
    }, cache_key=f"cfb:{days_ahead}")


def _list_cfb_markets(days_ahead: int | None, sports_market_type: str,
                      fetch_prices: bool = True) -> list[dict]:
    """
    Shared fetch-and-filter body for every list_cfb_* function below.

    `fetch_prices` (added 2026-09-21, Michael: "lets fix this completely"):
    when False, skips the per-market _bbo() call entirely (every entry
    gets `bbo: {}`) - metadata-only, no network cost beyond the (cached)
    events.list() sweep. bot/cfb_ingest.py's restructured ingest_*()
    functions use this for a cheap first pass to discover each market's
    real identity (team/line/date - none of which need bbo, only the
    price does) BEFORE deciding which markets are actually worth pricing
    - see that module's docstring for the full two-phase design.
    """
    client = _require_client()
    entries = []
    for event in _list_cfb_events(days_ahead):
        if not _CFB_GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        markets = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == sports_market_type]
        for market in markets:
            bbo = {}
            if fetch_prices:
                try:
                    bbo = _bbo(client, market["slug"])
                except Exception:
                    bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})
    return entries


def list_cfb_games(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """
    Return one enriched dict per CFB game that has a full-game winner
    market: {"event": <event>, "moneyline": <market>, "bbo": <marketData>}.
    Same shape as list_mlb_games() (kept as "moneyline" for that reason,
    even though the sportsMarketType name says "winner"). `fetch_prices`:
    see _list_cfb_markets()'s docstring.
    """
    client = _require_client()
    games = []
    for event in _list_cfb_events(days_ahead):
        if not _CFB_GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        winners = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == CFB_MONEYLINE_TYPE]
        if not winners:
            continue
        market = winners[0]
        bbo = {}
        if fetch_prices:
            try:
                bbo = _bbo(client, market["slug"])
            except Exception:
                bbo = {}
        games.append({"event": event, "moneyline": market, "bbo": bbo})

    return games


def list_cfb_spreads(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """One entry per (game, spread line, anchor team) - see bot/cfb_ingest.py
    for why the anchor team + pos/neg naming can't be trusted."""
    return _list_cfb_markets(days_ahead, CFB_SPREAD_TYPE, fetch_prices)


def list_cfb_totals(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """One entry per (game, total line)."""
    return _list_cfb_markets(days_ahead, CFB_TOTAL_TYPE, fetch_prices)


def list_cfb_team_totals(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """One entry per (game, team, line)."""
    return _list_cfb_markets(days_ahead, CFB_TEAM_TOTAL_TYPE, fetch_prices)


def list_cfb_overtimes(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """At most one entry per game (Polymarket US never lists a ladder here)."""
    return _list_cfb_markets(days_ahead, CFB_OVERTIME_TYPE, fetch_prices)


# --------------------------------------------------------------------------
# NFL — a THIRD SPORT, added 2026-09-13. Same event-ticker pattern as CFB
# ("nfl-<away>-<home>-<date>"), same five sportsMarketType values (this is
# literally the same underlying "football" schema Polymarket US uses for
# both sports, confirmed live - only the series id differs).
# --------------------------------------------------------------------------

_NFL_GAME_TICKER_RE = re.compile(r"^nfl-[a-z0-9]{2,4}-[a-z0-9]{2,4}-\d{4}-\d{2}-\d{2}$")

NFL_MONEYLINE_TYPE = "football_team_full_game_winner"
NFL_SPREAD_TYPE = "football_team_full_game_spread"
NFL_TOTAL_TYPE = "football_team_full_game_total"
NFL_TEAM_TOTAL_TYPE = "football_team_points_full_game_total"
# Polymarket US lists exactly ONE overtime market per game (line 0.5, "any
# OT at all") - confirmed live, matching Kalshi's single "-Y" market
# (unlike CFB, NFL has no ladder on either venue - see bot/config.py).
NFL_OVERTIME_TYPE = "football_game_overtime"

# 1st Half — a fourth NFL market WINDOW, added 2026-09-13 (the NFL
# analogue of MLB's F5). Confirmed live: three families only - winner,
# spread, and team total. NO combined-game 1st-half total exists on
# Polymarket US at all: "football_team_first_half_total" LOOKS like it
# should be the analogue of the full-game combined total
# (`football_team_full_game_total`), but confirmed live it is actually
# TEAM-scoped (every real market under this type carries exactly one
# team, never a combined game total) - a genuine naming trap, since the
# full-game family uses "_total"=combined and "_points_..._total"=team,
# but 1st-half flips that: "_total" here means team, and there is no
# combined type at all. Kalshi's own combined KXNFL1HTOTAL therefore has
# NO Polymarket US counterpart and is not matchable - only
# KXNFL1HTEAMTOTAL pairs with this type. See bot/nfl_ingest.py.
NFL_1H_WINNER_TYPE = "football_team_first_half_winner"
NFL_1H_SPREAD_TYPE = "football_team_first_half_spread"
NFL_1H_TEAM_TOTAL_TYPE = "football_team_first_half_total"
# CORRECTION (found while researching the 2026-09-13 quarter/2nd-half
# expansion, by re-checking live data with more games populated): the
# original 1st-half build concluded Kalshi's combined KXNFL1HTOTAL had NO
# Polymarket US counterpart. That was wrong - `football_game_first_half_
# total` (note "_game_", not "_team_") IS the genuine combined-total type,
# confirmed live (both physical marketSides carry team=None, description
# says "<away> and <home> combine for over ... points"). It simply hadn't
# populated yet on the games checked at the time. Distinct from
# NFL_1H_TEAM_TOTAL_TYPE above, which is genuinely team-scoped.
NFL_1H_TOTAL_TYPE = "football_game_first_half_total"


def _list_nfl_events(days_ahead: int | None) -> list[dict]:
    """NFL analogue of _list_cfb_events() - same window/shape, different series."""
    client = _require_client()
    if days_ahead is None:
        days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD + 1

    now = datetime.now(timezone.utc)
    return _events_list(client, {
        "seriesId": [config.POLYMARKET_US_NFL_SERIES_ID],
        "startTimeMin": (now - timedelta(hours=6)).isoformat(),
        "startTimeMax": (now + timedelta(days=days_ahead)).isoformat(),
        "closed": False,
        "limit": 200,
        "orderBy": ["startTime"],
        "orderDirection": "asc",
    }, cache_key=f"nfl:{days_ahead}")


def _list_nfl_markets(days_ahead: int | None, sports_market_type: str,
                      fetch_prices: bool = True) -> list[dict]:
    """Shared fetch-and-filter body for every list_nfl_* function below.
    `fetch_prices`: see bot/polymarket_client.py's _list_cfb_markets()
    docstring - identical reasoning, added 2026-09-21."""
    client = _require_client()
    entries = []
    for event in _list_nfl_events(days_ahead):
        if not _NFL_GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        markets = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == sports_market_type]
        for market in markets:
            bbo = {}
            if fetch_prices:
                try:
                    bbo = _bbo(client, market["slug"])
                except Exception:
                    bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})
    return entries


def list_nfl_games(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """One enriched dict per NFL game that has a full-game winner market:
    {"event": <event>, "moneyline": <market>, "bbo": <marketData>}."""
    client = _require_client()
    games = []
    for event in _list_nfl_events(days_ahead):
        if not _NFL_GAME_TICKER_RE.match(event.get("ticker", "")):
            continue
        winners = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == NFL_MONEYLINE_TYPE]
        if not winners:
            continue
        market = winners[0]
        bbo = {}
        if fetch_prices:
            try:
                bbo = _bbo(client, market["slug"])
            except Exception:
                bbo = {}
        games.append({"event": event, "moneyline": market, "bbo": bbo})

    return games


def list_nfl_spreads(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """One entry per (game, spread line, anchor team)."""
    return _list_nfl_markets(days_ahead, NFL_SPREAD_TYPE, fetch_prices)


def list_nfl_totals(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """One entry per (game, total line)."""
    return _list_nfl_markets(days_ahead, NFL_TOTAL_TYPE, fetch_prices)


def list_nfl_team_totals(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """One entry per (game, team, line)."""
    return _list_nfl_markets(days_ahead, NFL_TEAM_TOTAL_TYPE, fetch_prices)


def list_nfl_overtimes(days_ahead: int | None = None, fetch_prices: bool = True) -> list[dict]:
    """At most one entry per game."""
    return _list_nfl_markets(days_ahead, NFL_OVERTIME_TYPE, fetch_prices)


def list_nfl_first_half_winners(days_ahead: int | None = None) -> list[dict]:
    """Three entries per game: away, home, and draw (tie at halftime)."""
    return _list_nfl_markets(days_ahead, NFL_1H_WINNER_TYPE)


def list_nfl_first_half_spreads(days_ahead: int | None = None) -> list[dict]:
    """One entry per (game, 1st-half spread line, anchor team)."""
    return _list_nfl_markets(days_ahead, NFL_1H_SPREAD_TYPE)


def list_nfl_first_half_team_totals(days_ahead: int | None = None) -> list[dict]:
    """One entry per (game, team, 1st-half line)."""
    return _list_nfl_markets(days_ahead, NFL_1H_TEAM_TOTAL_TYPE)


def list_nfl_first_half_totals(days_ahead: int | None = None) -> list[dict]:
    """One entry per (game, combined 1st-half line)."""
    return _list_nfl_markets(days_ahead, NFL_1H_TOTAL_TYPE)


def list_nfl_period_markets(days_ahead: int | None, sports_market_type: str) -> list[dict]:
    """Generic fetch for the parametrized quarter/2nd-half market families
    (bot/nfl_periods.py) - a thin public wrapper around the same shared
    _list_nfl_markets() body every list_nfl_* function above already
    uses, since those 15 families are handled by ONE parametrized module
    rather than 15 named functions here."""
    return _list_nfl_markets(days_ahead, sports_market_type)


# --------------------------------------------------------------------------
# Tennis (ATP + WTA) — a FOURTH SPORT, added 2026-09-14. Two Polymarket US
# series confirmed live: seriesId 16 = "Tennis ATP 2026", 17 = "Tennis WTA
# 2026" (bot/tennis_ingest.py's TOURS dict carries these). Event tickers
# are "<tour>-<abbrA>-<abbrB>-<yyyy>-<mm>-<dd>" - no team-tag disambiguation
# needed the way NFL's New York/LA cities require, since a tennis match's
# two "sides" are individual players, not cities that can host two teams.
#
# Six confirmed market families (see bot/tennis_ingest.py's module
# docstring for the full research writeup, including the confirmed
# asymmetry that WTA has NO game-spread/set-spread/total-sets series on
# KALSHI'S side even though Polymarket US lists all six for both tours -
# those three families will just never find a WTA match, which is
# expected, not a bug):
#   tennis_match_winner          - match winner (the anchor family)
#   tennis_match_total_games     - combined games in the match, O/U ladder
#   tennis_match_games_spread    - game differential in favor of a player
#   tennis_set_<N>_winner        - who wins set N (N=1..5; PM lists ONE
#                                  type PER set number, not a shared type
#                                  with a set-number field, so fetching
#                                  every set needs 5 separate type filters)
#   tennis_match_sets_spread     - set differential in favor of a player
#   tennis_match_total_sets      - total sets played, O/U ladder
TENNIS_MATCH_TYPE = "tennis_match_winner"
TENNIS_GAME_TOTAL_TYPE = "tennis_match_total_games"
TENNIS_GAME_SPREAD_TYPE = "tennis_match_games_spread"
TENNIS_SET_SPREAD_TYPE = "tennis_match_sets_spread"
TENNIS_TOTAL_SETS_TYPE = "tennis_match_total_sets"
# One sportsMarketType PER set number - confirmed live, not a single
# shared type with a "set" field.
TENNIS_SET_WINNER_TYPES = {n: f"tennis_set_{n}_winner" for n in range(1, 6)}

_TENNIS_EVENT_TICKER_RE = re.compile(r"^[a-z]+-[a-z0-9]{2,20}-[a-z0-9]{2,20}-\d{4}-\d{2}-\d{2}$")


def _list_tennis_events(series_id: int, days_ahead: int | None) -> list[dict]:
    """series_id: config.POLYMARKET_US_TENNIS_ATP_SERIES_ID or
    _WTA_SERIES_ID. Same 6h-lookback window every other sport uses so a
    match already in progress is still included."""
    client = _require_client()
    if days_ahead is None:
        days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD + 1

    now = datetime.now(timezone.utc)
    return _events_list(client, {
        "seriesId": [series_id],
        "startTimeMin": (now - timedelta(hours=6)).isoformat(),
        "startTimeMax": (now + timedelta(days=days_ahead)).isoformat(),
        "closed": False,
        "limit": 200,
        "orderBy": ["startTime"],
        "orderDirection": "asc",
    }, cache_key=f"tennis:{series_id}:{days_ahead}")


def _list_tennis_markets(series_id: int, days_ahead: int | None,
                         sports_market_type: str) -> list[dict]:
    """Shared fetch-and-filter body, same shape as _list_nfl_markets()."""
    client = _require_client()
    entries = []
    for event in _list_tennis_events(series_id, days_ahead):
        if not _TENNIS_EVENT_TICKER_RE.match(event.get("ticker", "")):
            continue
        markets = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == sports_market_type]
        for market in markets:
            try:
                bbo = _bbo(client, market["slug"])
            except Exception:
                bbo = {}
            entries.append({"event": event, "market": market, "bbo": bbo})
    return entries


def list_tennis_matches(series_id: int, days_ahead: int | None = None) -> list[dict]:
    """One enriched dict per match that has a match-winner market:
    {"event": <event>, "match": <market>, "bbo": <marketData>}."""
    client = _require_client()
    out = []
    for event in _list_tennis_events(series_id, days_ahead):
        if not _TENNIS_EVENT_TICKER_RE.match(event.get("ticker", "")):
            continue
        winners = [m for m in event.get("markets", [])
                  if m.get("sportsMarketType") == TENNIS_MATCH_TYPE]
        if not winners:
            continue
        market = winners[0]
        try:
            bbo = _bbo(client, market["slug"])
        except Exception:
            bbo = {}
        out.append({"event": event, "match": market, "bbo": bbo})
    return out


def list_tennis_game_totals(series_id: int, days_ahead: int | None = None) -> list[dict]:
    return _list_tennis_markets(series_id, days_ahead, TENNIS_GAME_TOTAL_TYPE)


def list_tennis_game_spreads(series_id: int, days_ahead: int | None = None) -> list[dict]:
    return _list_tennis_markets(series_id, days_ahead, TENNIS_GAME_SPREAD_TYPE)


def list_tennis_set_spreads(series_id: int, days_ahead: int | None = None) -> list[dict]:
    return _list_tennis_markets(series_id, days_ahead, TENNIS_SET_SPREAD_TYPE)


def list_tennis_total_sets(series_id: int, days_ahead: int | None = None) -> list[dict]:
    return _list_tennis_markets(series_id, days_ahead, TENNIS_TOTAL_SETS_TYPE)


def list_tennis_set_winners(series_id: int, days_ahead: int | None = None) -> list[dict]:
    """Merges all 5 per-set-number types into one list, tagging each entry
    with its `set_number` (1-5) - callers don't need to know the type
    string is set-number-specific."""
    out = []
    for set_number, sports_market_type in TENNIS_SET_WINNER_TYPES.items():
        for entry in _list_tennis_markets(series_id, days_ahead, sports_market_type):
            entry = dict(entry)
            entry["set_number"] = set_number
            out.append(entry)
    return out
