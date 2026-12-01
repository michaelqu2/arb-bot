"""bot/underdog_sync.py - fixtures mirror Michael's real Underdog Pick'em
responses (2026-10-13), trimmed to the fields the code reads."""

import json
import time

import pytest

from bot import underdog_login as login, underdog_sync as u


def _data(result="lost", fee="50.0", payout="0.0", mult="2.5", bonus=True, prices=("1.9", "1.87")):
    opts, lines, ous, apps, players, games, sels = [], [], [], [], [], [], []
    for i, price in enumerate(prices):
        opts.append({"id": f"o{i}", "over_under_line_id": f"l{i}", "decimal_price": price,
                     "american_price": "-112", "selection_header": f"Player{i}",
                     "selection_subheader": f"Higher {20 + i}.5 Points"})
        lines.append({"id": f"l{i}", "over_under_id": f"ou{i}", "line_type": "balanced", "stat_value": "20.5"})
        ous.append({"id": f"ou{i}", "appearance_stat": {"appearance_id": f"a{i}"}, "category": "player_prop"})
        apps.append({"id": f"a{i}", "player_id": f"p{i}", "match_id": 100 + i})
        players.append({"id": f"p{i}", "sport_id": "NBA"})
        games.append({"id": 100 + i, "sport_id": "NBA", "title": "A vs B", "scheduled_at": "2026-10-12T00:00:00Z"})
        sels.append({"option_id": f"o{i}", "result": "won" if i == 0 else "lost", "actual_stat_value": "30"})
    slip = {"id": "s1", "created_at": "2026-10-11T20:24:38Z", "payout_at": "2026-10-13T06:26:00Z",
            "fee": fee, "payout": payout, "display_result": result, "initial_max_payout_multiplier": mult,
            "used_bonus_funds": bonus, "type": "ClassicGrouped", "subtitle": "x",
            "selection_groups": [{"selections": sels}]}
    return {"entry_slips": [slip], "over_under_options": opts, "over_under_lines": lines,
            "over_unders": ous, "appearances": apps, "players": players, "games": games}


def _row(**kw):
    d = _data(**kw)
    return u.ledger_rows([u.normalize_slip(d["entry_slips"][0], u._index(d), "settled")])[0]


def test_lost_bonus_entry():
    r = _row()
    assert (r["venue"], r["sport"], r["result"], r["pnl"], r["funding"]) == ("underdog", "NBA", "loss", -50.0, "bonus")
    assert r["label"].startswith("2.5x · Player0 Higher 20.5 Points + Player1")


def test_won_and_refunded_entries():
    assert _row(result="won", fee="60.0", payout="149.52")["pnl"] == pytest.approx(89.52)
    r = _row(result="refunded", fee="45.0", payout="45.0")
    assert r["result"] == "push" and r["pnl"] == 0


def test_close_ev_uses_fixed_multiplier_and_devigged_legs():
    # two -112 legs: fair 50% each, so 3.5x -> 3.5 * 0.25 - 1 = -12.5%
    assert u.close_ev(3.5, [{"decimal_price": 1.9}, {"decimal_price": 1.9}]) == pytest.approx(-0.125)
    assert u.close_ev(3.5, [{"decimal_price": 1.9}, {"decimal_price": None}]) is None
    assert _row(mult="3.5", prices=("1.9", "1.9"))["close_ev"] == pytest.approx(-0.125)


def test_active_entry_is_open_and_at_risk():
    d = _data()
    r = u.ledger_rows([u.normalize_slip(d["entry_slips"][0], u._index(d), "active")])[0]
    assert r["status"] == "open" and r["pnl"] is None and r["at_risk"] == 50.0


def test_ev_summary_leg_counts_and_breakeven():
    s = u.ev_summary([_row(mult="3.5")])
    assert (s["legs"], s["legs_won"]) == (2, 1)
    assert s["breakeven"] == [{"legs": 2, "multiplier": 3.5, "per_leg": round((1 / 3.5) ** 0.5, 3)}]


def test_expired_token_is_refreshed_and_rotation_saved(monkeypatch, tmp_path):
    monkeypatch.setattr(login, "HOME", tmp_path)
    monkeypatch.setattr(login, "SESSION_FILE", tmp_path / "session.json")
    login.save_session({"authorization": "Bearer old", "client-type": "web"},
                       {"refresh_token": "r1", "client_id": "cid", "access_expires_ts": time.time() - 5})
    sent = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"access_token": "new", "refresh_token": "r2", "expires_in": 600}

    def fake_post(url, json, timeout):
        sent.update(json)
        return _Resp()

    monkeypatch.setattr(u.requests, "post", fake_post)
    s = u._session()
    assert sent == {"grant_type": "refresh_token", "client_id": "cid", "refresh_token": "r1"}
    assert s["headers"]["authorization"] == "Bearer new" and s["headers"]["client-type"] == "web"
    assert json.loads((tmp_path / "session.json").read_text())["refresh_token"] == "r2"


def test_refused_refresh_says_to_log_in_again(monkeypatch, tmp_path):
    monkeypatch.setattr(u, "_refused", set())
    monkeypatch.setattr(login, "SESSION_FILE", tmp_path / "session.json")
    monkeypatch.setattr(login, "HOME", tmp_path)
    login.save_session({"authorization": "Bearer old"},
                       {"refresh_token": "r1", "client_id": "cid", "access_expires_ts": 0})

    class _Resp:
        status_code = 403

    monkeypatch.setattr(u.requests, "post", lambda *a, **k: _Resp())
    with pytest.raises(u.UnderdogAuthError, match="needs a login"):
        u._session()


def test_jwt_claim_reads_client_id():
    import base64
    payload = base64.urlsafe_b64encode(json.dumps({"azp": "abc"}).encode()).decode().rstrip("=")
    assert login.jwt_claim(f"h.{payload}.sig", "azp") == "abc"
    assert login.jwt_claim("garbage", "azp") is None


def test_open_entry_missing_from_both_lists_becomes_cancelled(monkeypatch):
    from bot import db
    db.init_db()
    d = _data()
    stale = u.normalize_slip(d["entry_slips"][0], u._index(d), "active")
    stale["entry_id"] = "old-open"
    db.upsert_ud_entries([stale])
    monkeypatch.setattr(u, "_session", lambda: {"headers": {}, "params": {}})
    monkeypatch.setattr(u.time, "sleep", lambda s: None)
    monkeypatch.setattr(u, "_get", lambda path, params, s: {"data": {"entry_slips": []}, "meta": {"next": None}})
    assert u.sync_underdog()["cancelled"] == 1
    [e] = db.list_ud_entries()
    assert e["state"] == "cancelled"
    assert u.ledger_rows(db.list_ud_entries()) == []


def test_a_second_process_reuses_a_just_renewed_token(monkeypatch, tmp_path):
    # Process A renewed while B waited on the lock: B must NOT spend the
    # (already rotated) refresh token again.
    monkeypatch.setattr(login, "HOME", tmp_path)
    monkeypatch.setattr(login, "SESSION_FILE", tmp_path / "session.json")
    login.save_session({"authorization": "Bearer stale"},
                       {"refresh_token": "r1", "client_id": "cid", "access_expires_ts": 0})
    loads = iter([None])
    real_load = login.load_session

    def load_then_renewed():
        s = real_load()
        if next(loads, "done") is None:      # first read: expired
            return s
        return {**s, "headers": {"authorization": "Bearer fresh"}, "access_expires_ts": time.time() + 600}

    monkeypatch.setattr(login, "load_session", load_then_renewed)
    monkeypatch.setattr(u.requests, "post", lambda *a, **k: pytest.fail("refresh token spent twice"))
    assert u._session()["headers"]["authorization"] == "Bearer fresh"


def test_refresh_lock_is_released(monkeypatch, tmp_path):
    import os
    monkeypatch.setattr(login, "HOME", tmp_path)
    with u._RefreshLock() as lock:
        assert os.path.exists(lock.path)
    assert not os.path.exists(lock.path)


def test_a_one_page_sync_never_marks_a_missing_entry_cancelled(monkeypatch):
    """After days without a login an entry may have settled on page 2: only a full read may call it cancelled."""
    monkeypatch.setattr(u, "_session", lambda: {})
    monkeypatch.setattr(u, "_get", lambda p, q, s: {"data": {"entry_slips": []}, "meta": {"next": 2}})
    monkeypatch.setattr(u.time, "sleep", lambda s: None)
    monkeypatch.setattr(u.db, "list_ud_entries", lambda: [{"entry_id": "x", "state": "active"}])
    saved = []
    monkeypatch.setattr(u.db, "upsert_ud_entries", saved.extend)
    monkeypatch.setattr(u.db, "record_acct_sync", lambda *a: None)
    assert u.sync_underdog(max_pages=1)["cancelled"] == 0 and saved == []


def test_a_refused_token_is_never_sent_twice(monkeypatch):
    import pytest
    calls = []
    class R:
        status_code = 403
    monkeypatch.setattr(u, "_refused", set())
    monkeypatch.setattr(u.requests, "post", lambda *a, **k: calls.append(1) or R())
    for _ in range(3):
        with pytest.raises(u.UnderdogAuthError):
            u._refresh({"refresh_token": "t", "client_id": "c"})
    assert len(calls) == 1
