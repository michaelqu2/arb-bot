"""CLV verdict (bot/account_clv.clv_verdict), Underdog line CLV
(bot/underdog_lines.leg_close) and the bonus-as-regular multiplier."""

import time

import pytest

from bot import devig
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
    k = devig.power_exponent(1 / 1.72, 1 / 2.13)                       # power method (bot/devig.py)
    assert out["close_ts"] == 900 and out["close_final"] is True        # after-start snapshot ignored
    assert out["p_close"] == pytest.approx((1 / 1.72) ** k)
    assert out["p_close"] + (1 / 2.13) ** k == pytest.approx(1.0)       # both sides sum to 1
    assert out["ud_clv"] == pytest.approx((1 / 1.72) ** k - (1 / 1.83) ** k)  # moved toward the pick: positive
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
    got = rows[0]["legs"][0]
    assert got["clv"] is None                                   # not final before the start
    assert got["clv_so_far"] == pytest.approx(out["p_close"] - 1 / got["payout_odds"])


def test_leg_close_without_snapshots_before_the_pick():
    leg = {"ou_id": "ou1", "line": 1.5, "choice": "higher", "decimal_price": 1.9, "scheduled_ts": 1000}
    assert ul.leg_close(leg, [], 0)["ud_status"] == "no_snapshots"
    assert ul.leg_close(leg, [_snap(40, 1.5, 1.9, 1.9)], created_ts=50)["ud_status"] == "no_close_snapshot"


def test_bonus_two_and_a_half_x_is_valued_as_regular_three_and_a_half():
    assert ud.effective_multiplier(2.5, 1) == 3.5
    assert ud.effective_multiplier(2.5, 0) == 2.5
    assert ud.effective_multiplier(34.54, 1) == 34.54


def test_combine_prices_each_leg_from_its_share_of_the_payout():
    rows = [{"venue": "underdog", "eff_multiplier": 3.5, "multiplier": 2.5, "cost": 10.0, "legs": [
        {"decimal_price": 1.9, "market_p": 0.55, "close_final": True, "p_close": 0.9},
        {"decimal_price": 1.9, "market_p": None, "close_final": True, "p_close": 0.56}]}]
    uc.combine(rows)
    a, b = rows[0]["legs"]
    assert a["payout_odds"] == pytest.approx(3.5 ** 0.5) and a["p_your"] == pytest.approx(3.5 ** -0.5)
    assert [a["clv_source"], b["clv_source"]] == ["kalshi", "underdog"]
    assert a["clv"] == pytest.approx(0.55 - 3.5 ** -0.5)
    assert rows[0]["ev_at_close"] == pytest.approx(3.5 * 0.55 * 0.56 - 1)


def test_leg_payout_odds_follow_each_legs_own_odds():
    o = uc.leg_payout_odds(34.54, [2.3, 13.9])
    assert o[0] * o[1] == pytest.approx(34.54) and o[1] / o[0] == pytest.approx(13.9 / 2.3)
    assert uc.leg_payout_odds(3.5, [1.9, None]) == [pytest.approx(3.5 ** 0.5)] * 2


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


def test_pikkit_rows_skip_live_bets_and_split_slips_into_legs():
    live = {"venue": "kalshi", "market": "L", "label": "x", "sport": "NFL", "type": "t", "origin": "manual",
            "status": "settled", "result": "win", "first_ts": 1.0, "pnl": 1.0, "clv_kind": "live", "clv_pts": 0.1}
    o = 3.5 ** 0.5
    slip = {"venue": "underdog", "market": "S", "label": "x", "sport": "NBA", "type": "pick'em", "origin": "manual",
            "status": "settled", "result": "loss", "first_ts": 2.0, "pnl": -10.0, "cost": 10.0,
            "multiplier": 2.5, "eff_multiplier": 3.5,
            "legs": [{"label": "A", "clv": 0.55 - 1 / o, "payout_odds": o, "p_close_best": 0.55, "close_dec": 1.75,
                      "clv_source": "underdog", "scheduled_ts": 5, "sport": "NBA", "beat": True, "beat_basis": "underdog"},
                     {"label": "B", "clv": None, "payout_odds": o, "p_close_best": None, "scheduled_ts": 6,
                      "beat": None}]}
    rows = c.pikkit_rows([live, slip])
    assert [r["kind"] for r in rows] == ["leg"]          # live left out; leg B has no kickoff line yet
    leg = rows[0]
    assert leg["stake"] == 5.0 and leg["pnl"] == -5.0    # half the fee, half the real P&L
    assert leg["your_prob"]["novig"] == pytest.approx(1 / o)
    assert leg["clv"]["novig"] == pytest.approx(0.55 - 1 / o)
    # Expected profit is the ENTRY's (2026-10-20): leg B has no kickoff line,
    # so it counts at its pick price (1/o here) - the slip's value lands on A.
    assert leg["ev"]["novig"] == pytest.approx(10 * (0.55 * o * (1 / o) * o - 1))
    assert leg["ev_slip"]["novig"]["legs_without_kickoff"] == 1
    assert leg["kick_prob"]["book"] == pytest.approx(1 / 1.75)


def test_underdog_expected_profit_is_the_whole_entry_not_a_sum_of_legs():
    o = 3.5 ** 0.5
    mk = lambda lab, k: {"label": lab, "payout_odds": o, "p_close_best": k, "scheduled_ts": 5, "sport": "NBA",
                         "beat": k > 1 / o, "beat_basis": "pinnacle"}
    slip = {"venue": "underdog", "market": "S2", "label": "x", "sport": "NBA", "type": "pick'em", "origin": "manual",
            "status": "settled", "result": "win", "first_ts": 2.0, "pnl": 25.0, "cost": 10.0,
            "multiplier": 3.5, "legs": [mk("A", 0.55), mk("B", 0.55)]}
    rows = c.pikkit_rows([slip])
    entry = 10 * (3.5 * 0.55 * 0.55 - 1)                 # +5.9%: pays only if both hit
    assert sum(r["ev"]["novig"] for r in rows) == pytest.approx(entry)
    per_leg_sum = 2 * 5 * (0.55 * o - 1)                  # the old way: about half
    assert entry > 1.9 * per_leg_sum > 0


def test_leg_verdict_price_clv_then_line_direction():
    from bot import underdog_clv as u
    assert u.leg_verdict({"clv": 0.02, "clv_source": "kalshi"}) == (True, "kalshi")
    assert u.leg_verdict({"clv": -0.03, "clv_source": "underdog"}) == (False, "underdog")
    # Underdog moved the number itself: direction decides, only once the game started
    assert u.leg_verdict({"clv": None, "ud_status": "line_moved", "line_move": 3.0, "close_final": True}) == (True, "line")
    assert u.leg_verdict({"clv": None, "ud_status": "line_moved", "line_move": -1.0, "close_final": True}) == (False, "line")
    assert u.leg_verdict({"clv": None, "ud_status": "line_moved", "line_move": 3.0, "close_final": False}) == (None, None)
    assert u.leg_verdict({"clv": None, "ud_status": "no_snapshots"}) == (None, None)


def test_pikkit_rows_keep_moved_line_legs_as_verdict_only():
    slip = {"venue": "underdog", "market": "S", "label": "x", "sport": "CFB", "type": "pick'em", "origin": "manual",
            "status": "settled", "result": "win", "first_ts": 2.0, "pnl": 25.0, "cost": 10.0, "multiplier": 3.5,
            "legs": [{"label": "A", "clv": None, "payout_odds": 1.87, "p_close_best": None, "beat": True,
                      "beat_basis": "line", "line_move": 7.0, "close_line": 70.5, "scheduled_ts": 5}]}
    [row] = c.pikkit_rows([slip])
    assert row["beat"] == {"novig": True, "book": True}
    assert row["clv"] == {"novig": None, "book": None} and row["ev"]["novig"] is None
    assert row["line_move"] == 7.0 and row["source"] == "line"


def test_compare_sources_scores_each_kickoff_line_on_its_own_legs():
    from bot import underdog_clv as u
    legs = [
        {"p_your": 0.535, "market_p": 0.60, "clv_kalshi": 0.065, "p_close_underdog": 0.55, "clv_underdog": 0.015, "result": "won"},
        {"p_your": 0.535, "market_p": None, "clv_kalshi": None, "p_close_underdog": 0.50, "clv_underdog": -0.035, "result": "lost"},
        {"p_your": 0.535, "beat": True, "beat_basis": "line"},
    ]
    out = u.compare_sources(legs)
    assert out["kalshi"]["legs"] == 1 and out["kalshi"]["beat"] == 1
    assert out["kalshi"]["brier"] == pytest.approx((0.60 - 1) ** 2)
    assert out["underdog"]["legs"] == 2 and out["underdog"]["beat"] == 1
    assert out["underdog"]["brier"] == pytest.approx(((0.55 - 1) ** 2 + 0.50 ** 2) / 2)
    assert out["both"]["legs"] == 1 and out["both"]["avg_gap"] == pytest.approx(0.05)
    assert out["line_moved"] == {"legs": 1, "your_way": 1}


def test_pinnacle_props_parse_and_devig():
    from bot import pinnacle_props as pp
    matchups = [{"id": 7, "special": {"category": "Player Props", "description": "Juraj Slafkovský Total Shots On Goal"},
                 "participants": [{"id": 71, "name": "Over"}, {"id": 72, "name": "Under"}],
                 "parent": {"startTime": "2026-10-15T23:00:00Z"}},
                {"id": 8, "special": {"category": "Game Props", "description": "Team Total Goals"}}]
    markets = [{"matchupId": 7, "period": 0, "type": "total",
                "prices": [{"participantId": 71, "points": 2.5, "price": 120}, {"participantId": 72, "points": 2.5, "price": -150}]}]
    [p] = pp.parse_props(matchups, markets)
    assert p["player_key"] == "juraj" + "slafkovsky" and p["stat"] == "Shots On Goal" and p["line"] == 2.5
    assert p["over_dec"] == pytest.approx(2.2) and p["under_dec"] == pytest.approx(1 + 100 / 150)
    snap = {**p, "ts": 100.0}
    leg = {"sport_id": "NHL", "stat": "shots", "player": "Juraj Slafkovsky", "choice": "lower", "line": 2.5,
           "scheduled_ts": p["start_ts"]}
    out = pp.leg_close(leg, [snap])
    over, under = 1 / 2.2, 0.6
    assert out["pin_status"] == "ok"
    assert out["p_pinnacle"] == pytest.approx(devig.power_two_way(under, over))   # devigged (power)
    assert out["p_pinnacle"] + devig.power_two_way(over, under) == pytest.approx(1.0)
    # a different Pinnacle number: no price, just how far it sits in your favour
    out2 = pp.leg_close({**leg, "line": 3.5}, [snap])
    assert out2["pin_status"] == "different_line" and out2["pin_line_diff"] == pytest.approx(1.0)
    # a snapshot from after the start never counts
    assert pp.leg_close(leg, [{**snap, "ts": p["start_ts"] + 60}])["pin_status"] == "no_snapshot"
    assert pp.leg_close({**leg, "sport_id": "CS"}, [snap])["pin_status"] == "not_on_pinnacle"


def test_pinnacle_is_the_first_choice_kickoff_line():
    from bot import underdog_clv as u
    leg = {"decimal_price": 1.9, "market_p": 0.50, "p_close": 0.52, "close_final": True,
           "p_pinnacle": 0.58, "pin_final": True}
    rows = [{"venue": "underdog", "multiplier": 3.5, "legs": [leg, dict(leg)]}]
    u.combine(rows)
    assert leg["clv_source"] == "pinnacle" and leg["clv"] == pytest.approx(0.58 - 1 / 3.5 ** 0.5)
    assert leg["clv_kalshi"] == pytest.approx(0.50 - 1 / 3.5 ** 0.5)
    assert leg["clv_underdog"] == pytest.approx(0.52 - 1 / 3.5 ** 0.5)
    assert leg["beat"] is True and leg["beat_basis"] == "pinnacle"


def test_dollar_test_entries_are_left_out_of_clv():
    from bot import underdog_clv as u, underdog_sync as us
    assert us.is_test_entry(1.0) and not us.is_test_entry(5.0)
    leg = {"label": "L", "payout_odds": 1.87, "beat": False, "beat_basis": "line", "line_move": -10.0, "clv": None,
           "p_close_best": None, "scheduled_ts": 5}
    test = {"venue": "underdog", "market": "T", "label": "x", "sport": "CFB", "type": "pick'em", "origin": "manual",
            "status": "settled", "result": "loss", "first_ts": 1.0, "pnl": -1.0, "cost": 1.0, "multiplier": 3.5,
            "test_entry": True, "legs": [dict(leg)]}
    real = {**test, "market": "R", "cost": 50.0, "test_entry": False, "legs": [dict(leg, beat=True, line_move=4.0)]}
    rows = c.pikkit_rows([test, real])
    assert [r["market"] for r in rows] == ["R"]
    rep = u.clv_report([test, real])
    assert rep["judged"] == 1 and rep["judged_beat"] == 1


def test_underdog_leg_clv_is_against_its_own_pick_odds_not_the_payout_share():
    # Underdog priced the pick at 50% fair; the line closed at 53%: that's
    # +3 pts of CLV. Against the 3.5x payout share (53.5% needed) it would
    # have read -0.5 - the payout's cost, which belongs in expected profit.
    o = 3.5 ** 0.5
    mk = lambda lab: {"label": lab, "payout_odds": o, "p_close_best": 0.53, "p_pick": 0.50, "decimal_price": 1.89,
                      "scheduled_ts": 5, "sport": "NHL", "beat": True, "beat_basis": "underdog"}
    slip = {"venue": "underdog", "market": "S3", "label": "x", "sport": "NHL", "type": "pick'em", "origin": "manual",
            "status": "settled", "result": "loss", "first_ts": 2.0, "pnl": -10.0, "cost": 10.0,
            "multiplier": 3.5, "legs": [mk("A"), mk("B")]}
    rows = c.pikkit_rows([slip])
    assert rows[0]["clv"]["novig"] == pytest.approx(0.03) and rows[0]["beat"]["novig"] is True
    assert rows[0]["breakeven"] == pytest.approx(1 / o)
    # expected profit still uses the real payout: 3.5 x 0.53^2 - 1 < 0
    assert sum(r["ev"]["novig"] for r in rows) == pytest.approx(10 * (3.5 * 0.53 * 0.53 - 1))
