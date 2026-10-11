"""
Tests for bot/polymarket_client.py's _bbo() circuit breaker — added after
a real live run (2026-09-18) showed a single bot.ev_main cycle making
8,203 Polymarket requests with 8,169 (99.6%) failing as 429s, because
every one of the ~14 call sites silently swallowed a Cloudflare rate-
limit ban and immediately moved on to the next market's request, which
was also banned, and so on. Network calls are faked; time.time is
controlled directly so the tests run instantly instead of actually
waiting on config.POLYMARKET_CIRCUIT_COOLDOWN_S.

The circuit's cooldown was made CROSS-PROCESS 2026-09-19 (a real live
run showed the four always-on processes - bot.main/live_detector/
ev_main/ev_live - tripping their own, separate, per-process circuits 34
times in 18 minutes, each unaware the other three had just gotten the
SAME IP banned) via a small shared cooldown file. `_CIRCUIT_FILE` is
monkeypatched to a pytest tmp_path in every test here so the real
project's data/polymarket_circuit.json is never touched by a test run.
"""

import time as _time_module

import httpx
import pytest

from bot import config, polymarket_client as pc

# Captured at module-import time, BEFORE any fixture/test can monkeypatch
# pc.time (which IS the real `time` module - same object, not a copy) -
# see tests/test_sharp_odds_client.py's identical comment for why a
# thread-safety test needs these saved up front rather than referenced
# fresh from inside a test body.
_REAL_SLEEP = _time_module.sleep
_REAL_TIME = _time_module.time


def _rate_limit_error(retry_after=None):
    request = httpx.Request("GET", "https://gateway.polymarket.us/v1/markets/x/bbo")
    headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
    response = httpx.Response(429, request=request, headers=headers)
    return pc.RateLimitError("rate limited", response=response, body=None)


class _FakeMarkets:
    def __init__(self, behavior):
        self.behavior = behavior  # slug -> dict | Exception
        self.calls = []

    def bbo(self, slug):
        self.calls.append(slug)
        result = self.behavior[slug]
        if isinstance(result, Exception):
            raise result
        return result


class _FakeClient:
    def __init__(self, behavior):
        self.markets = _FakeMarkets(behavior)


class _FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def time(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def _reset_circuit_state(monkeypatch, tmp_path):
    monkeypatch.setattr(pc, "_circuit_open_until", 0.0)
    monkeypatch.setattr(pc, "_CIRCUIT_FILE", str(tmp_path / "polymarket_circuit.json"))
    # _last_request_ts (the pacing floor) is real-wall-clock-set by
    # _pace() and persists as module state across tests - reset it so a
    # fresh per-test _FakeClock (which always starts at the same value)
    # never sees it as "in the future" and triggers a real, slow
    # time.sleep() left over from a previous test's clock position.
    monkeypatch.setattr(pc, "_last_request_ts", 0.0)
    # _events_cache (added 2026-09-21) is module-level state too - a
    # cached events list from one test could leak into an unrelated
    # later test's assertions about how many real calls were made.
    monkeypatch.setattr(pc, "_events_cache", {})
    monkeypatch.setattr(pc, "_events_last_good", {})
    monkeypatch.setattr(pc, "_rest_prices_enabled", True)
    # The cross-process pacing file (added 2026-09-21) must NEVER be the
    # real data/polymarket_pacing.json - a real run (or a live process)
    # could have written a REAL epoch timestamp there, which a test using
    # a small fake clock would read as "wait until the year 2026-ish" and
    # hang for real if its own time.sleep isn't also faked. This exact
    # failure mode happened once building this fixture - a stray real
    # timestamp from a manual smoke test froze the whole suite.
    monkeypatch.setattr(pc, "_PACING_FILE", str(tmp_path / "polymarket_pacing.json"))


def test_successful_bbo_call_returns_market_data():
    client = _FakeClient({"slug-a": {"marketData": {"longQuote": 0.5}}})
    assert pc._bbo(client, "slug-a") == {"longQuote": 0.5}
    assert client.markets.calls == ["slug-a"]


def test_rate_limit_error_returns_empty_dict_and_opens_the_circuit(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({"slug-a": _rate_limit_error()})

    result = pc._bbo(client, "slug-a")

    assert result == {}
    assert pc._circuit_open_until == clock.now + config.POLYMARKET_CIRCUIT_COOLDOWN_S


def test_open_circuit_skips_the_request_entirely(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({
        "slug-a": _rate_limit_error(),
        "slug-b": {"marketData": {"longQuote": 0.9}},
    })

    pc._bbo(client, "slug-a")  # opens the circuit
    result = pc._bbo(client, "slug-b")  # should NOT call markets.bbo at all

    assert result == {}
    assert client.markets.calls == ["slug-a"]  # slug-b never actually requested


def test_circuit_closes_again_after_the_cooldown_elapses(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({
        "slug-a": _rate_limit_error(),
        "slug-b": {"marketData": {"longQuote": 0.9}},
    })

    pc._bbo(client, "slug-a")  # opens the circuit
    clock.advance(config.POLYMARKET_CIRCUIT_COOLDOWN_S + 1)
    result = pc._bbo(client, "slug-b")

    assert result == {"longQuote": 0.9}
    assert client.markets.calls == ["slug-a", "slug-b"]


def test_a_non_rate_limit_exception_still_returns_empty_dict_without_opening_the_circuit(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({
        "slug-a": ValueError("some other transient failure"),
        "slug-b": {"marketData": {"longQuote": 0.9}},
    })

    result = pc._bbo(client, "slug-a")

    assert result == {}
    assert pc._circuit_open_until == 0.0
    # slug-b must still be reachable - a one-off, non-rate-limit failure
    # should not silence every subsequent call the way a real ban does.
    assert pc._bbo(client, "slug-b") == {"marketData": {"longQuote": 0.9}}.get("marketData")


# --- cross-process shared cooldown, added 2026-09-19 --------------------


def test_a_trip_written_by_one_process_is_respected_by_another(monkeypatch):
    """Simulates two separate processes sharing one _CIRCUIT_FILE (the
    real cross-process scenario: bot.main trips it, bot.ev_main - which
    has never made a request and has its OWN local _circuit_open_until
    still at 0.0 - must still back off instead of hammering the same IP
    ban a second time."""
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({
        "slug-a": _rate_limit_error(),
        "slug-b": {"marketData": {"longQuote": 0.9}},
    })

    pc._bbo(client, "slug-a")  # "process 1" trips the circuit, writes the file
    assert pc._circuit_open_until > 0.0

    # "process 2": reset local in-memory state, but the shared file persists.
    monkeypatch.setattr(pc, "_circuit_open_until", 0.0)
    result = pc._bbo(client, "slug-b")

    assert result == {}
    assert client.markets.calls == ["slug-a"]  # slug-b never actually requested


def test_shared_cooldown_file_expires_normally(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({
        "slug-a": _rate_limit_error(),
        "slug-b": {"marketData": {"longQuote": 0.9}},
    })

    pc._bbo(client, "slug-a")
    monkeypatch.setattr(pc, "_circuit_open_until", 0.0)  # fresh "process"
    clock.advance(config.POLYMARKET_CIRCUIT_COOLDOWN_S + 1)

    result = pc._bbo(client, "slug-b")
    assert result == {"longQuote": 0.9}


# --- _pace(), added 2026-09-19 (Michael: "can we start getting polymarket
# running too") - proactive per-process pacing between real network calls,
# added after finding the reactive circuit breaker alone still left the
# shared circuit stuck open for hours (20 consecutive trips, escalated to
# the max cooldown, still re-tripping immediately on close) - the real fix
# is sending fewer requests, not just backing off harder after each one.


def test_pace_sleeps_to_maintain_the_minimum_interval(monkeypatch):
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(pc.time, "time", clock.time)
    sleeps = []
    monkeypatch.setattr(pc.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(config, "POLYMARKET_MIN_REQUEST_INTERVAL_S", 0.1)

    pc._pace()  # first call - _last_request_ts is 0.0, way in the past, no sleep needed
    assert sleeps == []

    clock.advance(0.03)  # well under the 0.1s floor
    pc._pace()
    assert sleeps == [pytest.approx(0.07, abs=1e-9)]


def test_pace_does_not_sleep_once_enough_time_has_passed(monkeypatch):
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(pc.time, "time", clock.time)
    sleeps = []
    monkeypatch.setattr(pc.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(config, "POLYMARKET_MIN_REQUEST_INTERVAL_S", 0.1)

    pc._pace()
    clock.advance(0.2)  # already past the floor
    pc._pace()
    assert sleeps == []


def test_pace_is_paced_under_real_concurrent_callers(monkeypatch):
    """
    REAL BUG found live 2026-09-21 (Michael: "Polymarket definitely
    should have edge... make sure you are correct with that" - real
    cycles showed 0 Polymarket US records for every family): without a
    lock, N threads calling _pace() at once could all read the same
    stale _last_request_ts and fire together instead of serializing to
    one request per POLYMARKET_MIN_REQUEST_INTERVAL_S - the exact same
    bug already found and fixed in bot/sharp_odds_client.py's pacing the
    same day. Uses REAL threads and REAL time.sleep (not the fake-clock
    fixtures above) so a race would actually be observable.
    """
    import threading

    monkeypatch.setattr(pc.time, "sleep", _REAL_SLEEP)
    monkeypatch.setattr(pc.time, "time", _REAL_TIME)
    monkeypatch.setattr(config, "POLYMARKET_MIN_REQUEST_INTERVAL_S", 0.05)

    call_times = []
    lock = threading.Lock()

    def call_pace():
        pc._pace()
        with lock:
            call_times.append(_REAL_TIME())

    threads = [threading.Thread(target=call_pace) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert len(call_times) == 8
    call_times.sort()
    gaps = [b - a for a, b in zip(call_times, call_times[1:])]
    assert all(gap > 0.04 for gap in gaps), gaps


# --- Cross-process pacing (the shared _PACING_FILE), added 2026-09-21
# (Michael: "keep fixing") - the real, remaining gap after the match-key
# price-filtering fix: FOUR always-on processes each pacing their OWN
# traffic independently could still send up to 4x the intended combined
# rate. A shared "next allowed request time" file makes every process
# draw from the same slot queue. ------------------------------------


def test_pace_writes_the_next_slot_to_the_shared_file(monkeypatch):
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(pc.time, "time", clock.time)
    monkeypatch.setattr(pc.time, "sleep", lambda s: None)
    monkeypatch.setattr(config, "POLYMARKET_MIN_REQUEST_INTERVAL_S", 0.1)

    pc._pace()

    assert pc._read_shared_next_slot() == pytest.approx(1000.1)


def test_pace_respects_a_slot_reserved_by_another_process(monkeypatch):
    """Simulates a SEPARATE process having just reserved a slot in the
    shared file - THIS process's own _last_request_ts is still 0.0 (it
    never called _pace() itself), but it must still wait for the slot the
    other process claimed."""
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(pc.time, "time", clock.time)
    sleeps = []
    monkeypatch.setattr(pc.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(config, "POLYMARKET_MIN_REQUEST_INTERVAL_S", 0.1)

    pc._write_shared_next_slot(1000.07)  # "another process" reserved this

    pc._pace()

    assert sleeps == [pytest.approx(0.07, abs=1e-9)]


def test_pace_advances_the_shared_slot_past_its_own_local_state(monkeypatch):
    """If THIS process's own _last_request_ts is further in the future
    than the shared file (e.g. it just paced a moment ago faster than the
    file could be read back), it must not let the slot regress."""
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(pc.time, "time", clock.time)
    monkeypatch.setattr(pc.time, "sleep", clock.advance)  # a real sleep advances real time
    monkeypatch.setattr(config, "POLYMARKET_MIN_REQUEST_INTERVAL_S", 0.1)
    monkeypatch.setattr(pc, "_last_request_ts", 1000.5)
    pc._write_shared_next_slot(1000.05)  # stale/behind the local state

    pc._pace()

    assert pc._read_shared_next_slot() == pytest.approx(1000.6)


def test_pace_missing_shared_file_degrades_to_local_pacing_only(monkeypatch):
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(pc.time, "time", clock.time)
    monkeypatch.setattr(pc.time, "sleep", lambda s: None)
    monkeypatch.setattr(config, "POLYMARKET_MIN_REQUEST_INTERVAL_S", 0.1)
    monkeypatch.setattr(pc, "_PACING_FILE", "/nonexistent/dir/pacing.json")

    pc._pace()  # must not raise despite an unwritable shared file path


def test_bbo_paces_before_a_real_request_but_not_when_the_circuit_is_open(monkeypatch):
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(pc.time, "time", clock.time)
    sleep_calls = []
    monkeypatch.setattr(pc.time, "sleep", lambda s: sleep_calls.append(s))
    monkeypatch.setattr(config, "POLYMARKET_MIN_REQUEST_INTERVAL_S", 0.1)
    client = _FakeClient({
        "slug-a": _rate_limit_error(),
        "slug-b": {"marketData": {"longQuote": 0.9}},
    })

    pc._bbo(client, "slug-a")  # opens the circuit - _pace() runs before the attempt
    first_pace_calls = len(sleep_calls)

    result = pc._bbo(client, "slug-b")  # circuit open - must skip _pace() entirely too
    assert result == {}
    assert len(sleep_calls) == first_pace_calls  # no additional pacing for a skipped call


# --- Retry-After header, added 2026-09-20 (Michael: "for polymarket do i
# need a new api key or you can fix this") - inspecting the real 429
# response directly showed it's Cloudflare error 1015, a genuine rate-
# limiting WAF rule (not an account/API-key-level block - a new key
# would not help, it never reaches that layer) with a real
# `Retry-After: 10` header. The old fixed/escalating cooldown (60-600s)
# was self-imposing an outage far longer than the server actually asked
# for. -----------------------------------------------------------------


def test_retry_after_header_is_used_as_the_cooldown_base(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({"slug-a": _rate_limit_error(retry_after=10)})

    pc._bbo(client, "slug-a")

    assert pc._circuit_open_until == clock.now + 10


def test_missing_retry_after_header_falls_back_to_the_configured_default(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({"slug-a": _rate_limit_error()})  # no header

    pc._bbo(client, "slug-a")

    assert pc._circuit_open_until == clock.now + config.POLYMARKET_CIRCUIT_COOLDOWN_S


def test_unparseable_retry_after_header_falls_back_to_the_configured_default(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({"slug-a": _rate_limit_error(retry_after="not-a-number")})

    pc._bbo(client, "slug-a")

    assert pc._circuit_open_until == clock.now + config.POLYMARKET_CIRCUIT_COOLDOWN_S


def test_retry_after_is_trusted_directly_not_escalated_on_repeated_trips(monkeypatch):
    """REAL BUG found live 2026-09-20, the SAME day the Retry-After fix
    landed: with 4 processes racing through the instant the shared
    circuit closes, several can independently 429 within the same couple
    seconds - a coordination/thundering-herd effect, not evidence of a
    worsening violation. A live circuit-state check showed 81 consecutive
    trips almost entirely pinned at the 600s cap, hours after this fix
    was supposed to make things faster. Repeated real-Retry-After trips
    must each use the server's own value directly, not compound on top
    of it."""
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({
        "slug-a": _rate_limit_error(retry_after=10),
        "slug-b": _rate_limit_error(retry_after=10),
    })

    pc._bbo(client, "slug-a")
    first_cooldown = pc._circuit_open_until - clock.now
    assert first_cooldown == 10

    clock.advance(first_cooldown + 1)
    pc._bbo(client, "slug-b")
    second_cooldown = pc._circuit_open_until - clock.now
    assert second_cooldown == 10  # trusted directly again, not doubled to 20


def test_missing_retry_after_still_escalates_on_repeated_rapid_trips(monkeypatch):
    """The exponential-backoff fallback (no real server signal to anchor
    to) is unchanged - only the real-header case stopped compounding."""
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({
        "slug-a": _rate_limit_error(),  # no header
        "slug-b": _rate_limit_error(),  # no header
    })

    pc._bbo(client, "slug-a")
    first_cooldown = pc._circuit_open_until - clock.now
    assert first_cooldown == config.POLYMARKET_CIRCUIT_COOLDOWN_S

    clock.advance(first_cooldown + 1)
    pc._bbo(client, "slug-b")
    second_cooldown = pc._circuit_open_until - clock.now
    assert second_cooldown == config.POLYMARKET_CIRCUIT_COOLDOWN_S * 2


# --- exponential backoff, added 2026-09-19 -------------------------------
# A live probe showed the flat cooldown alone wasn't enough - the shared
# circuit got re-tripped within seconds of closing, repeatedly. Each
# consecutive trip now doubles the cooldown, capped, and resets after a
# long enough clean stretch.


def test_a_second_trip_shortly_after_the_first_doubles_the_cooldown(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({"slug-a": _rate_limit_error(), "slug-b": _rate_limit_error()})

    pc._bbo(client, "slug-a")  # 1st trip: cooldown = base
    first_cooldown = pc._circuit_open_until - clock.now
    assert first_cooldown == config.POLYMARKET_CIRCUIT_COOLDOWN_S

    clock.advance(first_cooldown + 1)  # circuit closes, well within the reset window
    pc._bbo(client, "slug-b")  # 2nd trip: cooldown should double
    second_cooldown = pc._circuit_open_until - clock.now
    assert second_cooldown == config.POLYMARKET_CIRCUIT_COOLDOWN_S * 2


def test_cooldown_escalation_is_capped_at_the_configured_max(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    behavior = {f"slug-{i}": _rate_limit_error() for i in range(10)}
    client = _FakeClient(behavior)

    for i in range(10):
        pc._bbo(client, f"slug-{i}")
        cooldown = pc._circuit_open_until - clock.now
        clock.advance(cooldown + 1)

    assert cooldown == config.POLYMARKET_CIRCUIT_MAX_COOLDOWN_S


def test_a_trip_after_a_long_clean_stretch_resets_to_the_base_cooldown(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeClient({"slug-a": _rate_limit_error(), "slug-b": _rate_limit_error()})

    pc._bbo(client, "slug-a")  # 1st trip: cooldown = base
    cooldown_after_first = pc._circuit_open_until - clock.now
    clock.advance(cooldown_after_first + config.POLYMARKET_CIRCUIT_RESET_AFTER_S + 1)

    pc._bbo(client, "slug-b")  # long clean stretch since the last trip - treated as fresh
    cooldown_after_second = pc._circuit_open_until - clock.now
    assert cooldown_after_second == config.POLYMARKET_CIRCUIT_COOLDOWN_S


# --- _events_list(), added 2026-09-19 -------------------------------------
# REAL GAP found live: every _list_*_events() function called
# client.events.list(...) directly, with ZERO circuit-breaker protection -
# a RateLimitError there never opened the shared cooldown and wasn't
# caught by _bbo()'s logic at all. _events_list() mirrors _bbo()'s exact
# check/trip pattern so a ban from either endpoint protects both.


class _FakeEvents:
    def __init__(self, behavior):
        self.behavior = behavior
        self.calls = []

    def list(self, params):
        self.calls.append(params)
        result = self.behavior
        if isinstance(result, Exception):
            raise result
        return result


class _FakeEventsClient:
    def __init__(self, behavior):
        self.events = _FakeEvents(behavior)


def test_events_list_returns_the_events_list_on_success():
    client = _FakeEventsClient({"events": [{"id": "e1"}]})
    assert pc._events_list(client, {"seriesId": [1]}) == [{"id": "e1"}]


# --- cache_key single-flight cache, added 2026-09-21 (Michael: "continue
# to fix polymarket") - the SAME redundant-per-family-sweep bug found and
# fixed in bot/sharp_odds_client.py's iter_events() earlier the same
# session: e.g. CFB's list_cfb_games/_spreads/_totals/_team_totals each
# independently re-fetch the whole CFB event list every cycle. ----------


def test_events_list_with_a_cache_key_shares_one_fetch_across_callers(monkeypatch):
    monkeypatch.setattr(pc.time, "time", lambda: 1000.0)
    client = _FakeEventsClient({"events": [{"id": "e1"}]})

    r1 = pc._events_list(client, {"seriesId": [1]}, cache_key="cfb:5")
    r2 = pc._events_list(client, {"seriesId": [1]}, cache_key="cfb:5")

    assert r1 == [{"id": "e1"}] == r2
    assert len(client.events.calls) == 1  # only one real request made


def test_events_list_without_a_cache_key_never_caches(monkeypatch):
    monkeypatch.setattr(pc.time, "time", lambda: 1000.0)
    client = _FakeEventsClient({"events": [{"id": "e1"}]})

    pc._events_list(client, {"seriesId": [1]})
    pc._events_list(client, {"seriesId": [1]})

    assert len(client.events.calls) == 2  # unchanged, existing-caller behavior


def test_events_list_cache_expires_after_the_ttl(monkeypatch):
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(pc.time, "time", clock.time)
    monkeypatch.setattr(config, "POLYMARKET_EVENTS_CACHE_TTL_S", 10.0)
    client = _FakeEventsClient({"events": [{"id": "e1"}]})

    pc._events_list(client, {"seriesId": [1]}, cache_key="cfb:5")
    clock.advance(11)
    pc._events_list(client, {"seriesId": [1]}, cache_key="cfb:5")

    assert len(client.events.calls) == 2  # fetched again, cache had expired


def test_events_list_cache_is_keyed_separately_per_key(monkeypatch):
    monkeypatch.setattr(pc.time, "time", lambda: 1000.0)
    client = _FakeEventsClient({"events": [{"id": "e1"}]})

    pc._events_list(client, {"seriesId": [1]}, cache_key="cfb:5")
    pc._events_list(client, {"seriesId": [2]}, cache_key="nfl:5")

    assert len(client.events.calls) == 2  # different keys, both fetched


def test_events_list_rate_limit_opens_the_shared_circuit(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _FakeEventsClient(_rate_limit_error())

    result = pc._events_list(client, {"seriesId": [1]})

    assert result == []
    assert pc._circuit_open_until == clock.now + config.POLYMARKET_CIRCUIT_COOLDOWN_S


def test_events_list_respects_a_circuit_already_open_from_a_bbo_call(monkeypatch):
    """A ban discovered via bbo() must also block events.list() - proves
    the two paths share protection, not just the same file format."""
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    bbo_client = _FakeClient({"slug-a": _rate_limit_error()})
    pc._bbo(bbo_client, "slug-a")  # trips the circuit via the bbo() path

    events_client = _FakeEventsClient({"events": [{"id": "should-not-be-reached"}]})
    result = pc._events_list(events_client, {"seriesId": [1]})

    assert result == []
    assert events_client.events.calls == []  # never even attempted


def test_events_list_trip_is_visible_to_a_later_bbo_call(monkeypatch):
    """The reverse direction - a ban discovered via events.list() must
    also block bbo()."""
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    events_client = _FakeEventsClient(_rate_limit_error())
    pc._events_list(events_client, {"seriesId": [1]})  # trips the circuit

    monkeypatch.setattr(pc, "_circuit_open_until", 0.0)  # simulate a different process
    bbo_client = _FakeClient({"slug-a": {"marketData": {"longQuote": 0.5}}})
    result = pc._bbo(bbo_client, "slug-a")

    assert result == {}
    assert bbo_client.markets.calls == []  # never even attempted


def test_missing_or_unreadable_circuit_file_degrades_to_local_state_only(monkeypatch):
    """A read failure (file doesn't exist yet, bad permissions, corrupt
    JSON) must never crash _bbo() - it should just behave as if no shared
    cooldown is in effect."""
    monkeypatch.setattr(pc, "_CIRCUIT_FILE", "/nonexistent/dir/polymarket_circuit.json")
    client = _FakeClient({"slug-a": {"marketData": {"longQuote": 0.5}}})
    assert pc._bbo(client, "slug-a") == {"longQuote": 0.5}


# --- fetch_bbo_batch() + fetch_prices=False, added 2026-09-21 (Michael:
# "lets fix this completely" - the real architecture fix: only fetch a
# Polymarket price for a market that's actually going to be used, instead
# of unconditionally pricing every market on every cycle). -------------


def test_fetch_bbo_batch_fetches_each_slug_and_keys_the_result():
    client = _FakeClient({
        "slug-a": {"marketData": {"longQuote": 0.5}},
        "slug-b": {"marketData": {"longQuote": 0.7}},
    })
    result = pc.fetch_bbo_batch(client, ["slug-a", "slug-b"])
    assert result == {
        "slug-a": {"longQuote": 0.5},
        "slug-b": {"longQuote": 0.7},
    }
    assert sorted(client.markets.calls) == ["slug-a", "slug-b"]


def test_fetch_bbo_batch_empty_list_makes_no_calls():
    client = _FakeClient({})
    assert pc.fetch_bbo_batch(client, []) == {}
    assert client.markets.calls == []


def test_fetch_bbo_batch_a_failed_slug_gets_an_empty_dict_not_a_crash():
    client = _FakeClient({
        "slug-a": {"marketData": {"longQuote": 0.5}},
        "slug-b": _rate_limit_error(),
    })
    result = pc.fetch_bbo_batch(client, ["slug-a", "slug-b"])
    assert result["slug-a"] == {"longQuote": 0.5}
    assert result["slug-b"] == {}


class _FakeCfbMarketsClient:
    """Minimal fake for the market-pricing calls _list_cfb_markets()/
    list_cfb_games() make - separate from _FakeClient above since those
    tests only ever construct ONE market/one call, this needs to track
    calls across several markets from one events.list() response."""
    def __init__(self):
        self.bbo_calls = []

    class _Markets:
        def __init__(self, outer):
            self.outer = outer

        def bbo(self, slug):
            self.outer.bbo_calls.append(slug)
            return {"marketData": {"longQuote": 0.5}}


def _cfb_event(slugs_and_types):
    return {
        "ticker": "cfb-teama-teamb-2026-09-27",
        "markets": [{"slug": slug, "sportsMarketType": mtype}
                   for slug, mtype in slugs_and_types],
    }


def test_list_cfb_markets_with_fetch_prices_false_never_calls_bbo(monkeypatch):
    client = _FakeCfbMarketsClient()
    client.markets = _FakeCfbMarketsClient._Markets(client)
    monkeypatch.setattr(pc, "_require_client", lambda: client)
    monkeypatch.setattr(
        pc, "_list_cfb_events",
        lambda days_ahead: [_cfb_event([("s1", pc.CFB_SPREAD_TYPE), ("s2", pc.CFB_SPREAD_TYPE)])])

    entries = pc._list_cfb_markets(5, pc.CFB_SPREAD_TYPE, fetch_prices=False)

    assert len(entries) == 2
    assert all(e["bbo"] == {} for e in entries)
    assert client.bbo_calls == []  # no network calls at all


def test_list_cfb_markets_with_fetch_prices_true_calls_bbo_for_every_market(monkeypatch):
    client = _FakeCfbMarketsClient()
    client.markets = _FakeCfbMarketsClient._Markets(client)
    monkeypatch.setattr(pc, "_require_client", lambda: client)
    monkeypatch.setattr(
        pc, "_list_cfb_events",
        lambda days_ahead: [_cfb_event([("s1", pc.CFB_SPREAD_TYPE), ("s2", pc.CFB_SPREAD_TYPE)])])

    entries = pc._list_cfb_markets(5, pc.CFB_SPREAD_TYPE, fetch_prices=True)

    assert len(entries) == 2
    assert all(e["bbo"] == {"longQuote": 0.5} for e in entries)
    assert sorted(client.bbo_calls) == ["s1", "s2"]


def test_list_nfl_markets_with_fetch_prices_false_never_calls_bbo(monkeypatch):
    client = _FakeCfbMarketsClient()
    client.markets = _FakeCfbMarketsClient._Markets(client)
    monkeypatch.setattr(pc, "_require_client", lambda: client)
    monkeypatch.setattr(
        pc, "_list_nfl_events",
        lambda days_ahead: [{
            "ticker": "nfl-ta-tb-2026-09-27",
            "markets": [{"slug": "s1", "sportsMarketType": pc.NFL_SPREAD_TYPE}],
        }])

    entries = pc._list_nfl_markets(5, pc.NFL_SPREAD_TYPE, fetch_prices=False)

    assert len(entries) == 1
    assert entries[0]["bbo"] == {}
    assert client.bbo_calls == []


# --- Added 2026-10-09: stale-events fallback + disable_rest_prices() ----
# Live finding: during a shared cooldown _events_list() returned [], so
# every family ingested in that window saw 0 Polymarket markets and
# bot/live_detector.py locked in an 8-market roster for a full rescan.


class _SwitchableEventsClient:
    def __init__(self):
        self.result = {"events": [{"id": "e1"}]}
        self.calls = 0
        outer = self

        class _E:
            def list(self, params):
                outer.calls += 1
                if isinstance(outer.result, Exception):
                    raise outer.result
                return outer.result
        self.events = _E()


def test_events_list_serves_last_good_list_while_circuit_is_open(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _SwitchableEventsClient()
    assert pc._events_list(client, {"seriesId": [1]}, cache_key="nfl") == [{"id": "e1"}]

    clock.advance(config.POLYMARKET_EVENTS_CACHE_TTL_S + 1)  # short cache expired
    client.result = _rate_limit_error()
    assert pc._events_list(client, {"seriesId": [1]}, cache_key="nfl") == [{"id": "e1"}]
    # and while the circuit it just tripped is open, no request at all
    calls = client.calls
    assert pc._events_list(client, {"seriesId": [1]}, cache_key="nfl") == [{"id": "e1"}]
    assert client.calls == calls


def test_events_list_stale_fallback_expires(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _SwitchableEventsClient()
    pc._events_list(client, {"seriesId": [1]}, cache_key="nfl")

    clock.advance(config.POLYMARKET_EVENTS_STALE_MAX_AGE_S + 1)
    client.result = RuntimeError("boom")
    assert pc._events_list(client, {"seriesId": [1]}, cache_key="nfl") == []


def test_events_list_stale_fallback_is_per_key(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(pc.time, "time", clock.time)
    client = _SwitchableEventsClient()
    pc._events_list(client, {"seriesId": [1]}, cache_key="nfl")

    client.result = RuntimeError("boom")
    assert pc._events_list(client, {"seriesId": [2]}, cache_key="cfb") == []


def test_disable_rest_prices_makes_bbo_skip_the_network():
    client = _FakeClient({"slug-a": {"marketData": {"longQuote": 0.5}}})
    pc.disable_rest_prices()
    assert pc._bbo(client, "slug-a") == {}
    assert client.markets.calls == []
