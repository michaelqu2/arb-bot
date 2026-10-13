"""CLV verdict (bot/account_clv.clv_verdict), Underdog line CLV
(bot/underdog_lines.leg_close) and the bonus-as-regular multiplier."""

import time

import pytest

from bot import account_clv as c, underdog_clv as uc, underdog_lines as ul, underdog_sync as ud


def _bet(pts, stake=10.0, fee=0.3):
    return {"clv_pts": pts, "clv_stake": stake, "clv_gross": pts * stake / 0.5, "clv_fees": fee,
            "clv_ev": pts * stake / 0.5 - fee}


def test_verdict_needs_30_bets():
    v = c.clv_verdict([_bet(0.05)] * 5)
    assert v["verdict"] == "too_early" and v["bets"] == 5


def test_verdict_beating_losing_and_unclear():
    beat = [_bet(0.04 + 0.01 * (i % 3)) for i in range(40)]
    assert c.clv_verdict(beat)["verdict"] == "beating"
    lose = [_bet(-0.04 - 0.01 * (i % 3)) for i in range(40)]
    assert c.clv_verdict(lose)["verdict"] == "losing"
    mixed = [_bet(0.05 if i % 2 else -0.05) for i in range(40)]
    v = c.clv_verdict(mixed)
    assert v["verdict"] == "unclear" and v["ci_low"] < 0 < v["ci_high"]


def test_verdict_separates_before_and_after_fees():
    bets = [_bet(0.01 + 0.001 * (i % 5), fee=0.5) for i in range(40)]   # +2% edge, -5% fees
    v = c.clv_verdict(bets)
    assert v["avg_return_before_fees"] > 0 > v["avg_return_after_fees"]
    assert v["verdict"] == "losing"


def _snap(ts, value, higher, lower, line_type="balanced", ou="ou1"):
    return {"ts": ts, "ou_id": ou, "line_id": "x", "line_type": line_type, "stat_value": value,
            "status": "active", "higher_dec": higher, "lower_dec": lower}


def test_leg_close_same_line_uses_the_real_two_sided_margin():
    leg = {"ou_id": "ou1", "line": 2.5, "choice": "lower", "decimal_price": 1.83, "scheduled_ts": 1000}
    snaps = [_snap(100, 2.5, 2.13, 1.72), _snap(900, 2.5, 2.13, 1.72), _snap(1100, 2.5, 3.0, 1.3)]
    out = ul.leg_close(leg, snaps, created_ts=50)
    over = 1 / 2.13 + 1 / 1.72
    assert out["close_ts"] == 900 and out["close_final"] is True        # after-start snapshot ignored
    assert out["p_close"] == pytest.approx((1 / 1.72) / over)
    assert out["ud_clv"] == pytest.approx((1 / 1.72 - 1 / 1.83) / over)  # moved toward the pick: positive
    assert out["ud_clv"] > 0


def test_leg_close_line_moved_is_signed_in_your_favour():
    leg = {"ou_id": "ou1", "line": 22.5, "choice": "higher", "decimal_price": 1.9, "scheduled_ts": 1000}
    out = ul.leg_close(leg, [_snap(500, 23.5, 1.9, 1.9)], created_ts=50)
    assert out["ud_status"] == "line_moved" and out["line_move"] == 1.0
    leg["choice"] = "lower"
    assert ul.leg_close(leg, [_snap(500, 23.5, 1.9, 1.9)], created_ts=50)["line_move"] == -1.0


def test_leg_close_before_the_game_is_only_so_far():
    start = time.time() + 3600
    leg = {"ou_id": "ou1", "line": 1.5, "choice": "higher", "decimal_price": 1.93, "scheduled_ts": start}
    out = ul.leg_close(leg, [_snap(time.time() - 10, 1.5, 1.82, 2.0)], created_ts=0)
    assert out["close_final"] is False
    rows = [{"venue": "underdog", "eff_multiplier": 3.5, "multiplier": 3.5, "cost": 10.0,
             "legs": [{**leg, **out, "leg_clv": None, "ud_p": 0.5}]}]
    uc.combine(rows)
    assert rows[0]["legs"][0]["clv"] is None and rows[0]["legs"][0]["clv_so_far"] == pytest.approx(out["ud_clv"])


def test_leg_close_without_snapshots_before_the_pick():
    leg = {"ou_id": "ou1", "line": 1.5, "choice": "higher", "decimal_price": 1.9, "scheduled_ts": 1000}
    assert ul.leg_close(leg, [], 0)["ud_status"] == "no_snapshots"
    assert ul.leg_close(leg, [_snap(40, 1.5, 1.9, 1.9)], created_ts=50)["ud_status"] == "no_close_snapshot"


def test_bonus_two_and_a_half_x_is_valued_as_regular_three_and_a_half():
    assert ud.effective_multiplier(2.5, 1) == 3.5
    assert ud.effective_multiplier(2.5, 0) == 2.5
    assert ud.effective_multiplier(34.54, 1) == 34.54


def test_combine_prefers_kalshi_and_builds_slip_ev():
    rows = [{"venue": "underdog", "eff_multiplier": 3.5, "multiplier": 2.5, "cost": 10.0, "legs": [
        {"leg_clv": 0.02, "market_p": 0.55, "ud_p": 0.53, "ud_clv": 0.10, "close_final": True, "p_close": 0.9, "p_pick": 0.8},
        {"leg_clv": None, "ud_clv": 0.03, "close_final": True, "p_close": 0.56, "p_pick": 0.53, "ud_p": 0.5}]}]
    uc.combine(rows)
    r = rows[0]
    assert [l["clv_source"] for l in r["legs"]] == ["kalshi", "underdog"]
    assert r["ev_at_close"] == pytest.approx(3.5 * 0.55 * 0.56 - 1)
    assert r["ev_at_pick"] == pytest.approx(3.5 * 0.53 * 0.53 - 1)


def test_pikkit_rows_straight_bet_matches_pikkits_example():
    # Pikkit's own example: a -110 bet (52.4%) vs a 54.1% kickoff line = +1.7%.
    r = {"venue": "kalshi", "market": "M", "label": "x", "sport": "NFL", "type": "spread", "origin": "manual",
         "status": "settled", "result": "win", "first_ts": 1.0, "pnl": 9.0, "clv_kind": "pregame",
         "clv_pts": 0.017, "clv_entry": 0.524, "clv_stake": 52.4, "clv_fees": 1.0,
         "close_fair": 0.541, "close_ask": 0.55, "kickoff_ts": 100.0}
    [row] = c.pikkit_rows([r])
    assert row["clv"]["novig"] == pytest.approx(0.017)
    assert row["clv"]["book"] == pytest.approx(0.026)
    assert row["ev"]["novig"] == pytest.approx(100 * 0.541 - 52.4)   # 100 contracts at 0.524


def test_pikkit_rows_skip_live_bets_and_give_slips_one_clv():
    live = {"venue": "kalshi", "market": "L", "label": "x", "sport": "NFL", "type": "t", "origin": "manual",
            "status": "settled", "result": "win", "first_ts": 1.0, "pnl": 1.0, "clv_kind": "live", "clv_pts": 0.1}
    slip = {"venue": "underdog", "market": "S", "label": "x", "sport": "NBA", "type": "pick'em", "origin": "manual",
            "status": "settled", "result": "loss", "first_ts": 2.0, "pnl": -10.0, "cost": 10.0,
            "multiplier": 2.5, "eff_multiplier": 3.5,
            "legs": [{"p_pick_best": 0.5, "p_close_best": 0.55, "decimal_price": 1.9, "close_dec": 1.75,
                      "clv_source": "underdog", "scheduled_ts": 5},
                     {"p_pick_best": 0.5, "p_close_best": 0.5, "decimal_price": 1.9, "close_dec": 1.9,
                      "clv_source": "underdog", "scheduled_ts": 6}]}
    rows = c.pikkit_rows([live, slip])
    assert [r["market"] for r in rows] == ["S"]
    s = rows[0]
    assert s["clv"]["novig"] == pytest.approx(0.55 * 0.5 - 0.25)
    assert s["ev"]["novig"] == pytest.approx(10 * (3.5 * 0.275 - 1))
    assert s["clv"]["book"] == pytest.approx((1 / 1.75) * (1 / 1.9) - (1 / 1.9) ** 2)


def _flat_then_swinging(start, onset, end, step=60):
    pts, t, i = [], start, 0
    while t <= end:
        if t < onset:
            p = 0.50
        else:
            i += 1
            p = 0.5 + (0.2 if i % 4 < 2 else -0.2) * min(1, i / 5)
        pts.append((t, p))
        t += step
    return pts


def test_detect_onset_finds_where_play_starts():
    pts = _flat_then_swinging(0, 3 * 3600, 6 * 3600)
    on = c.detect_onset(pts)
    assert on is not None and abs(on - 3 * 3600) <= 5 * 60


def test_detect_onset_ignores_a_single_pregame_news_jump():
    pts = [(t, 0.50 if t < 2 * 3600 else 0.62) for t in range(0, 6 * 3600, 60)]
    assert c.detect_onset(pts) is None


def _event(listed, finished=None, markets=()):
    return {"event": {"startTime": listed, "finishedTimestamp": finished, "markets": list(markets)}}


def test_pm_kickoff_keeps_a_normal_listed_start(monkeypatch):
    # markets that end early BY DESIGN (1st quarter) must not trigger the check
    ev = _event("2026-10-11T17:00:00Z", "2026-10-11T20:15:00Z",
                [{"slug": "q1", "endDate": "2026-10-11T17:35:00Z"}])
    monkeypatch.setattr(c, "_connect", lambda m, b: ev)
    assert c.pm_kickoff("e") == c.acct._iso_ts("2026-10-11T17:00:00Z")


def test_pm_kickoff_rederives_a_start_that_was_really_the_end(monkeypatch):
    listed = c.acct._iso_ts("2026-10-10T20:00:00Z")
    ev = _event("2026-10-10T20:00:00Z", "2026-10-10T20:18:39Z", [{"slug": "tot", "endDate": "2026-10-10T20:21:00Z"}])
    monkeypatch.setattr(c, "_connect", lambda m, b: ev)
    monkeypatch.setattr(c, "_pm_points", lambda slug, s, e: _flat_then_swinging(listed - 8 * 3600, listed - 3 * 3600, listed))
    ko = c.pm_kickoff("e", "tot")
    assert ko is not None and abs(ko - (listed - 3 * 3600)) <= 5 * 60


def test_pm_kickoff_gives_up_rather_than_guessing(monkeypatch):
    ev = _event("2026-09-08T09:05:00Z", "2026-09-08T08:59:00Z")
    monkeypatch.setattr(c, "_connect", lambda m, b: ev)
    monkeypatch.setattr(c, "_pm_points", lambda slug, s, e: [(s + i * 60, 0.5) for i in range(400)])
    assert c.pm_kickoff("e", "m") is None
