import types

from bot import config, live_detector as ld


def _live():
    side = types.SimpleNamespace(ask=0.51, ask_size=38.5)
    matched = types.SimpleNamespace(game_key="cfb|x", flags=[],
                                    polymarket=types.SimpleNamespace(sides={"fiu": side}))
    live = types.SimpleNamespace(matched=matched, exec_map={"pm": {"fiu": ("slug-x", "long")}, "kalshi": {}})
    return live


def test_paused_cross_venue_never_sends_an_order(monkeypatch):
    sent, probed = [], []
    monkeypatch.setattr(config, "CROSS_VENUE_LIVE", False)
    monkeypatch.setattr(ld, "_attempt_real_execution", lambda *a: sent.append(a))
    monkeypatch.setattr(ld, "_schedule_pm_book_probe", lambda live, combo: probed.append(combo))
    monkeypatch.setattr(ld, "_EXECUTION_FEE_FN", {types.SimpleNamespace: None})
    monkeypatch.setattr(ld, "_MAKER", None)
    monkeypatch.setattr(ld.executor, "fast_path_blocking", lambda *a: [])
    live = _live()
    combo = {"leg_2": "polymarket_us:fiu", "net_edge": 0.04, "leg_1_price": 0.42}
    ld._maybe_execute(live, combo, risk_manager=object(), now=1000.0)
    assert sent == [] and probed == [combo]
    monkeypatch.setattr(config, "CROSS_VENUE_LIVE", True)
    ld._maybe_execute(_live(), combo, risk_manager=object(), now=2000.0)
    assert len(sent) == 1


def test_book_probe_records_whether_the_price_was_still_there(monkeypatch, tmp_path):
    class Client:
        class markets:
            @staticmethod
            def book(slug):
                return {"marketData": {"bids": [], "offers": [{"px": {"value": "0.55"}, "qty": "20"}],
                                       "transactTime": "2026-10-22T01:40:56.5Z"}}
    monkeypatch.setattr(ld.executor, "_polymarket_client", lambda: Client)
    monkeypatch.setattr(ld.executor, "_pm_release", lambda c: None)
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "x.db"))
    rec = {"game_key": "g", "slug": "slug-x", "physical": "long", "stream_ask": 0.51, "stream_size": 38.5}
    ld._pm_book_probe(rec, 1000.0)
    assert rec["rest_ask"] == 0.55 and rec["still_there"] is False
    assert list(tmp_path.glob("pm_book_probe_*.jsonl"))
