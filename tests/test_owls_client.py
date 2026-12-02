

def test_full_pace_until_the_reserve_then_spread_it(monkeypatch):
    import time as _t
    from bot import owls_client as oc
    now = _t.time()
    monkeypatch.setattr(oc, "PACE", "full")
    monkeypatch.setattr(oc, "RESERVE", 20000)
    monkeypatch.setitem(oc._state, "reset_month", now + 10 * 86400)
    monkeypatch.setitem(oc._state, "remaining_month", 200000)
    assert oc.allowed_per_minute(now) == oc.FULL_PER_MIN
    monkeypatch.setitem(oc._state, "remaining_month", 14400)      # under the reserve: spread over 10 days
    assert oc.allowed_per_minute(now) == 2.0


def test_switch_plan_turns_on_when_it_runs_out_before_the_reset(monkeypatch):
    import time as _t
    from bot import owls_client as oc
    now = _t.time()
    monkeypatch.setattr(oc, "_load_state", lambda: None)
    monkeypatch.setitem(oc._state, "reset_month", now + 20 * 86400)
    monkeypatch.setitem(oc._state, "recent", [now - i for i in range(60)])   # 60 a minute
    monkeypatch.setitem(oc._state, "remaining_month", 60 * 1440 * 5)         # 5 days left
    assert oc.status()["switch_plan"] is False
    monkeypatch.setitem(oc._state, "remaining_month", 60 * 1440)             # 1 day left
    assert oc.status()["switch_plan"] is True
    monkeypatch.setitem(oc._state, "remaining_month", 10 ** 9)               # unlimited
    assert oc.status()["switch_plan"] is False
