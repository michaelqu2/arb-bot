"""
Tests for bot/sharp_odds_client.py's rate-limit handling — specifically
the circuit breaker added after a real live run (2026-09-13) showed each
of ev_main.py's 6 market families independently paying a ~60s retry cost
against an already-confirmed-exhausted rate limit. Network calls are
monkeypatched; time.sleep/time.monotonic are controlled directly so the
tests run instantly instead of actually waiting.
"""

import time as _time_module

import pytest

from bot import sharp_odds_client as sgo

# Captured at module-import time, BEFORE any fixture/test can monkeypatch
# sgo.time (which IS the real `time` module - same object, not a copy).
# The pacing-lock test below needs REAL sleep/monotonic to observe actual
# delays; referencing `time.sleep` from inside a test body is too late if
# the autouse fixture already clobbered it on the shared module object.
_REAL_SLEEP = _time_module.sleep
_REAL_MONOTONIC = _time_module.monotonic


class _FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = str(self._payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")  # requests.HTTPError-ish


@pytest.fixture(autouse=True)
def _reset_client_state(monkeypatch, tmp_path):
    # Module-level rate-limit/circuit state must not leak between tests.
    monkeypatch.setattr(sgo, "_last_request_ts", 0.0)
    monkeypatch.setattr(sgo, "_circuit_open_until", 0.0)
    monkeypatch.setattr(sgo.time, "sleep", lambda s: None)
    # Added 2026-09-20 alongside the single-flight events cache - a stale
    # cache entry left over from one test could make an unrelated later
    # test see 0 real requests and wrongly pass/fail.
    monkeypatch.setattr(sgo, "_events_cache", {})
    monkeypatch.setattr(sgo, "_events_cache_locks", {})
    # Added 2026-09-20 alongside the cross-process shared circuit file -
    # tests must NEVER touch the real data/sportsgameodds_circuit.json,
    # which live bot.ev_main/bot.ev_live processes may be reading/writing
    # for real at the same time this test suite runs.
    monkeypatch.setattr(sgo, "_SHARED_CIRCUIT_FILE", str(tmp_path / "circuit.json"))


class _FakeClock:
    def __init__(self, start=0.0):
        self.now = start

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_persistent_429_opens_the_circuit(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)
    # Circuit tracking is wall-clock (time.time()), not monotonic, so the
    # cross-process shared circuit file is comparable across processes -
    # see sharp_odds_client.py's _SHARED_CIRCUIT_FILE comment. Driven by
    # the same fake clock so clock.advance() moves both together.
    monkeypatch.setattr(sgo.time, "time", clock.monotonic)
    monkeypatch.setattr(sgo.requests, "get", lambda *a, **k: _FakeResponse(429))

    with pytest.raises(Exception):
        sgo._get("/events/", {"leagueID": "NFL"})

    assert sgo._circuit_open_until > 0.0


def test_open_circuit_fails_fast_without_a_real_request(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sgo.time, "time", clock.monotonic)

    calls = {"n": 0}

    def fake_get(*a, **k):
        calls["n"] += 1
        return _FakeResponse(429)

    monkeypatch.setattr(sgo.requests, "get", fake_get)

    with pytest.raises(Exception):
        sgo._get("/events/", {"leagueID": "NFL"})
    first_call_count = calls["n"]
    assert first_call_count > 0

    # circuit is now open - a second call should raise CircuitOpen WITHOUT
    # making any additional HTTP request at all.
    with pytest.raises(sgo.CircuitOpen):
        sgo._get("/events/", {"leagueID": "NCAAF"})
    assert calls["n"] == first_call_count  # no new request was made


def test_circuit_closes_again_after_cooldown(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sgo.time, "time", clock.monotonic)
    monkeypatch.setattr(sgo.requests, "get", lambda *a, **k: _FakeResponse(429))

    with pytest.raises(Exception):
        sgo._get("/events/", {"leagueID": "NFL"})

    clock.advance(sgo.CIRCUIT_COOLDOWN_S + 1)
    # after cooldown, a call proceeds to a real request again (and fails on
    # its own merits, not via CircuitOpen) - assert it's NOT a CircuitOpen.
    try:
        sgo._get("/events/", {"leagueID": "NFL"})
    except sgo.CircuitOpen:
        pytest.fail("circuit should have closed after cooldown")
    except Exception:
        pass  # the underlying 429 itself still raises - that's expected


def test_successful_call_never_opens_the_circuit(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sgo.time, "time", clock.monotonic)
    monkeypatch.setattr(
        sgo.requests, "get",
        lambda *a, **k: _FakeResponse(200, {"success": True, "data": []}))

    data = sgo._get("/events/", {"leagueID": "NFL"})
    assert data["success"] is True
    assert sgo._circuit_open_until == 0.0


def test_get_events_by_ids_passes_comma_joined_ids(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)
    captured = {}

    def fake_get(url, params, headers, timeout):
        captured["params"] = params
        return _FakeResponse(200, {"success": True, "data": [{"eventID": "e1"}]})

    monkeypatch.setattr(sgo.requests, "get", fake_get)
    result = sgo.get_events_by_ids(["e1", "e2", "e3"])
    assert captured["params"]["eventIDs"] == "e1,e2,e3"
    assert result == [{"eventID": "e1"}]


def test_get_events_by_ids_empty_list_short_circuits_without_a_request(monkeypatch):
    calls = []
    monkeypatch.setattr(sgo.requests, "get", lambda *a, **k: calls.append(1))
    assert sgo.get_events_by_ids([]) == []
    assert calls == []


# --- Cross-process shared circuit file, added 2026-09-20 - regression
# tests for the SAME live incident the pacing lock fixes: bot/ev_main.py
# and bot/ev_live.py are TWO SEPARATE processes sharing one SportsGameOdds
# key, each with its OWN per-process pacing - a real restart of both at
# once (or ev_live's periodic full rescan landing at the same moment as
# ev_main's continuous cycle) let their COMBINED rate exceed the real
# 300/min limit even though each process's own pacing was individually
# within budget, and each process kept re-tripping its own local circuit
# independently of the other. Mirrors bot/polymarket_client.py's already-
# proven shared-cooldown-file fix for the identical cross-process pattern
# on Polymarket's side. -------------------------------------------------


def test_a_trip_writes_the_shared_circuit_file(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sgo.time, "time", clock.monotonic)
    monkeypatch.setattr(sgo.requests, "get", lambda *a, **k: _FakeResponse(429))

    with pytest.raises(Exception):
        sgo._get("/events/", {"leagueID": "NFL"})

    state = sgo._read_shared_circuit_state()
    assert state["until"] == pytest.approx(clock.now + sgo.CIRCUIT_COOLDOWN_S)


def test_another_processs_shared_trip_blocks_this_process_without_a_request(monkeypatch):
    """
    The actual cross-process scenario: THIS process's own local
    `_circuit_open_until` is still 0 (it never tripped locally), but
    another process (bot.ev_live, say) already wrote a trip to the shared
    file moments ago - this process must respect that and fail fast,
    exactly like tripping its own circuit would.
    """
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sgo.time, "time", clock.monotonic)
    sgo._write_shared_circuit_state(clock.now + sgo.CIRCUIT_COOLDOWN_S)

    calls = []
    monkeypatch.setattr(sgo.requests, "get", lambda *a, **k: calls.append(1))

    assert sgo._circuit_open_until == 0.0  # confirms this is the OTHER process's trip
    with pytest.raises(sgo.CircuitOpen):
        sgo._get("/events/", {"leagueID": "NFL"})
    assert calls == []


def test_shared_circuit_trip_also_clears_after_its_own_cooldown(monkeypatch):
    clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sgo.time, "time", clock.monotonic)
    sgo._write_shared_circuit_state(clock.now + sgo.CIRCUIT_COOLDOWN_S)

    monkeypatch.setattr(
        sgo.requests, "get",
        lambda *a, **k: _FakeResponse(200, {"success": True, "data": []}))

    clock.advance(sgo.CIRCUIT_COOLDOWN_S + 1)
    data = sgo._get("/events/", {"leagueID": "NFL"})  # must NOT raise CircuitOpen
    assert data["success"] is True


# --- Pacing lock + single-flight events cache, added 2026-09-20 after a
# real live run showed bot.ev_main.py's own thread-pool parallelization
# (EV_POLL_MAX_WORKERS) blew straight through this client's intended
# rate-limit pacing - see sharp_odds_client.py's `_pacing_lock` and
# `_events_cache` comments for the full incident. ---------------------


def test_get_is_paced_under_real_concurrent_callers(monkeypatch):
    """
    Regression test for the actual bug: without _pacing_lock, N threads
    calling _get() at once could all read the same stale _last_request_ts
    and fire together instead of serializing to one request per
    MIN_REQUEST_INTERVAL_S. Uses REAL threads and REAL time.sleep (not the
    autouse fake-sleep fixture) so a race would actually be observable.
    """
    import threading as _threading

    monkeypatch.setattr(sgo.time, "sleep", _REAL_SLEEP)
    monkeypatch.setattr(sgo.time, "monotonic", _REAL_MONOTONIC)
    monkeypatch.setattr(sgo, "MIN_REQUEST_INTERVAL_S", 0.05)

    call_times = []
    lock = _threading.Lock()

    def fake_get(*a, **k):
        with lock:
            call_times.append(_REAL_MONOTONIC())
        return _FakeResponse(200, {"success": True, "data": []})

    monkeypatch.setattr(sgo.requests, "get", fake_get)

    threads = [
        _threading.Thread(target=lambda: sgo._get("/events/", {"leagueID": "NFL"}))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert len(call_times) == 8
    call_times.sort()
    gaps = [b - a for a, b in zip(call_times, call_times[1:])]
    # Every consecutive pair of real requests must be spaced by at least
    # (nearly) MIN_REQUEST_INTERVAL_S - a burst (the bug) would produce
    # gaps near 0.
    assert all(gap > 0.04 for gap in gaps), gaps


def test_iter_events_shares_one_fetch_across_concurrent_identical_calls(monkeypatch):
    """
    The single-flight cache: multiple callers asking for the SAME
    (sport, filters) within the TTL should trigger exactly one real
    page fetch, not one per caller - this is what stops NFL's 4 +EV
    families from each re-sweeping the whole league independently.
    """
    clock = _FakeClock()
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)

    page_calls = []

    def fake_list_events_page(sport, **kwargs):
        page_calls.append(sport)
        return {"data": [{"eventID": "e1"}, {"eventID": "e2"}], "nextCursor": None}

    monkeypatch.setattr(sgo, "list_events_page", fake_list_events_page)

    results = [
        list(sgo.iter_events("nfl", odds_available=True)) for _ in range(4)
    ]

    assert len(page_calls) == 1
    for r in results:
        assert r == [{"eventID": "e1"}, {"eventID": "e2"}]


def test_iter_events_cache_expires_after_ttl(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sgo.config, "SHARP_EVENTS_CACHE_TTL_S", 10.0)

    page_calls = []

    def fake_list_events_page(sport, **kwargs):
        page_calls.append(sport)
        return {"data": [{"eventID": "e1"}], "nextCursor": None}

    monkeypatch.setattr(sgo, "list_events_page", fake_list_events_page)

    list(sgo.iter_events("nfl", odds_available=True))
    assert len(page_calls) == 1

    clock.advance(11)  # past the TTL
    list(sgo.iter_events("nfl", odds_available=True))
    assert len(page_calls) == 2  # fetched again, cache had expired


def test_iter_events_cache_is_keyed_by_full_call_signature(monkeypatch):
    """Different sports/filters must never share a cached result."""
    clock = _FakeClock()
    monkeypatch.setattr(sgo.time, "monotonic", clock.monotonic)

    page_calls = []

    def fake_list_events_page(sport, **kwargs):
        page_calls.append((sport, kwargs.get("odds_available")))
        return {"data": [{"eventID": sport}], "nextCursor": None}

    monkeypatch.setattr(sgo, "list_events_page", fake_list_events_page)

    nfl_result = list(sgo.iter_events("nfl", odds_available=True))
    cfb_result = list(sgo.iter_events("cfb", odds_available=True))
    different_filter = list(sgo.iter_events("nfl", odds_available=False))

    assert len(page_calls) == 3  # every distinct signature fetched separately
    assert nfl_result == [{"eventID": "nfl"}]
    assert cfb_result == [{"eventID": "cfb"}]
    assert different_filter == [{"eventID": "nfl"}]
