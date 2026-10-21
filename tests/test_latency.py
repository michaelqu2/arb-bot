import time

from bot import config, latency


def test_summary_percentiles_and_reset(monkeypatch):
    monkeypatch.setattr(config, "LATENCY_METRICS", True)
    latency.summary()                       # clear anything left over
    for v in range(1, 101):
        latency.record("x_ms", v)
    s = latency.summary()["x_ms"]
    assert s["n"] == 100 and s["p50"] in (50.0, 51.0) and s["max"] == 100.0
    assert s["p99"] >= 99.0
    assert latency.summary() == {}          # reset after reporting


def test_disabled_records_nothing(monkeypatch):
    monkeypatch.setattr(config, "LATENCY_METRICS", False)
    latency.summary()
    latency.record("x_ms", 5)
    assert latency.summary() == {}


def test_since_epoch_ms_and_iso_with_nanoseconds():
    now_ms = time.time() * 1000
    assert 900 <= latency.since_epoch_ms(now_ms - 1000) <= 1500
    assert latency.since_epoch_ms(None) is None
    iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 2)) + ".123456789Z"
    ms = latency.since_iso(iso)
    assert ms is not None and 1000 <= ms <= 3500
    assert latency.since_iso("not a time") is None and latency.since_iso(None) is None


def test_timed_records_duration(monkeypatch):
    monkeypatch.setattr(config, "LATENCY_METRICS", True)
    latency.summary()
    with latency.timed("t_ms"):
        time.sleep(0.01)
    assert latency.summary()["t_ms"]["max"] >= 9


def test_kalshi_delta_keeps_exchange_time(monkeypatch):
    from bot import kalshi_ws
    from bot.kalshi_orderbook import OrderBook
    b = OrderBook("T")
    kalshi_ws._note_exchange_time(b, {"ts_ms": 1792575068100})
    assert b.exchange_ts_ms == 1792575068100
