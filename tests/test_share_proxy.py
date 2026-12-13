import json

from bot import share_proxy as sp


def test_only_the_ev_page_passes():
    assert sp.allowed("/screener") and sp.allowed("/api/screener") and sp.allowed("/nav.js")
    for p in ("/", "/api/accounts", "/api/sim", "/api/screener/bet", "/pickem", "/arbs", "/api/pickem/alerts", "/accounts"):
        assert not sp.allowed(p)


def test_scrub_removes_logged_bets():
    out = json.loads(sp.scrub(json.dumps({"bets": [1], "logged": [{"stake": 50}]}).encode()))
    assert out == {"bets": [1], "logged": []}
