"""
Tests for bot/kalshi_client.py's 429 retry logic, added 2026-09-21
(Michael: "keep fixing" - a real, new finding while investigating the
Polymarket rate-limit crisis: Kalshi's own API started throwing 429s too,
~4% of CFB /markets calls in one sample, something this project had never
seen before this session's EV_POLL_MAX_WORKERS concurrency change).
"""

import pytest

from bot import kalshi_client as kc


class _FakeResponse:
    def __init__(self, status_code, json_body=None, headers=None):
        self.status_code = status_code
        self._json = json_body or {}
        self.headers = headers or {}

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    monkeypatch.setattr(kc.time, "sleep", lambda s: None)


def test_get_with_retry_returns_immediately_on_success(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=10):
        calls.append(url)
        return _FakeResponse(200, {"ok": True})

    monkeypatch.setattr(kc.requests, "get", fake_get)
    resp = kc._get_with_retry("http://x", timeout=10)
    assert resp.status_code == 200
    assert len(calls) == 1


def test_get_with_retry_retries_on_429_then_succeeds(monkeypatch):
    responses = [_FakeResponse(429), _FakeResponse(429), _FakeResponse(200, {"ok": True})]
    calls = []

    def fake_get(url, params=None, timeout=10):
        calls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(kc.requests, "get", fake_get)
    resp = kc._get_with_retry("http://x")
    assert resp.status_code == 200
    assert len(calls) == 3


def test_get_with_retry_gives_up_after_max_retries(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=10):
        calls.append(url)
        return _FakeResponse(429)

    monkeypatch.setattr(kc.requests, "get", fake_get)
    resp = kc._get_with_retry("http://x")
    assert resp.status_code == 429
    assert len(calls) == kc._MAX_RETRIES + 1


def test_get_with_retry_respects_a_retry_after_header(monkeypatch):
    sleeps = []
    monkeypatch.setattr(kc.time, "sleep", lambda s: sleeps.append(s))
    responses = [_FakeResponse(429, headers={"retry-after": "3"}),
                _FakeResponse(200, {"ok": True})]

    def fake_get(url, params=None, timeout=10):
        return responses.pop(0)

    monkeypatch.setattr(kc.requests, "get", fake_get)
    kc._get_with_retry("http://x")
    assert sleeps == [3.0]


def test_get_with_retry_falls_back_to_default_backoff_on_unparseable_retry_after(monkeypatch):
    sleeps = []
    monkeypatch.setattr(kc.time, "sleep", lambda s: sleeps.append(s))
    responses = [_FakeResponse(429, headers={"retry-after": "not-a-number"}),
                _FakeResponse(200, {"ok": True})]

    def fake_get(url, params=None, timeout=10):
        return responses.pop(0)

    monkeypatch.setattr(kc.requests, "get", fake_get)
    kc._get_with_retry("http://x")
    assert sleeps == [kc._RETRY_BACKOFF_S]


def test_get_market_uses_the_retry_wrapper(monkeypatch):
    responses = [_FakeResponse(429), _FakeResponse(200, {"market": {
        "yes_bid_dollars": "0.4000", "yes_ask_dollars": "0.4500",
        "no_bid_dollars": "0.5500", "no_ask_dollars": "0.6000",
        "status": "active",
    }})]

    def fake_get(url, params=None, timeout=10):
        return responses.pop(0)

    monkeypatch.setattr(kc.requests, "get", fake_get)
    result = kc.get_market("SOME-TICKER")
    assert result["yes_ask"] == pytest.approx(0.45)
    assert responses == []  # both calls consumed - retry actually happened


def test_list_markets_uses_the_retry_wrapper_per_page(monkeypatch):
    responses = [
        _FakeResponse(429),
        _FakeResponse(200, {"markets": [{"ticker": "A"}], "cursor": ""}),
    ]

    def fake_get(url, params=None, timeout=15):
        return responses.pop(0)

    monkeypatch.setattr(kc.requests, "get", fake_get)
    result = kc.list_markets(series_ticker="KXTEST")
    assert result == [{"ticker": "A"}]
    assert responses == []
