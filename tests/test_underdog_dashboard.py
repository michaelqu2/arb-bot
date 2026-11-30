from bot import underdog_dashboard as u, underdog_lines as ul

NOW = 1_800_000_000.0


def _row(first_ts, status="open", fee=10.0, legs=None, test=False):
    return {"venue": "underdog", "market": f"e{first_ts}", "first_ts": first_ts, "status": status,
            "cost": fee, "test_entry": test, "legs": legs or []}


def test_tracked_rows_keeps_every_underdog_entry_since_start():
    # a public record: $1 test entries are real money and stay in
    rows = [_row(100), _row(200), _row(300, test=True),
            {"venue": "kalshi", "market": "k", "first_ts": 500, "status": "open"}]
    got = u.tracked_rows(rows, since=150)
    assert [r["market"] for r in got] == ["e200", "e300"]


def _leg(beat, clv, source="pinnacle", refs=None, est=None):
    return {"beat": {"novig": beat, "book": beat}, "clv": {"novig": clv, "book": clv},
            "estimated": est, "source": source, "refs": refs or {}, "your_prob": {"novig": 0.5}}


def test_leg_stats_counts_direction_only_verdicts_but_averages_priced_only():
    legs = [_leg(True, 0.04), _leg(False, -0.02), _leg(True, None, source="line")]
    s = u.leg_stats(legs)
    assert s["legs"] == 3 and s["beat"] == 2 and s["priced"] == 2
    assert abs(s["avg_clv"] - 0.01) < 1e-12
    assert s["direction_only"] == 1
    assert s["verdict"] == "too_early"


def test_verdict_needs_the_whole_range_past_zero():
    assert u.verdict({"n": 40, "lo": 0.001, "hi": 0.03}) == "beating"
    assert u.verdict({"n": 40, "lo": -0.03, "hi": -0.001}) == "losing"
    assert u.verdict({"n": 40, "lo": -0.01, "hi": 0.02}) == "unclear"
    assert u.verdict({"n": 10, "lo": 0.01, "hi": 0.02}) == "too_early"


def test_by_source_compares_every_source_on_the_legs_it_priced():
    legs = [_leg(True, 0.05, refs={"pinnacle": 0.55, "underdog": 0.48}),
            _leg(False, -0.01, source="kalshi", refs={"kalshi": 0.49})]
    rows = {s["source"]: s for s in u.by_source(legs)}
    assert rows["pinnacle"]["legs"] == 1 and rows["pinnacle"]["beat_pct"] == 1.0
    assert rows["underdog"]["beat_pct"] == 0.0
    assert rows["kalshi"]["used"] == 1


def _cap_leg(start, ou="ou1"):
    return {"label": "x", "scheduled_ts": start, "ou_id": ou, "sport_id": "ZZZ", "stat": "none",
            "player": "A B"}


def test_capture_states():
    r_open = [_row(NOW - 3600, legs=[_cap_leg(NOW - 60, "done"), _cap_leg(NOW - 60, "miss"),
                                     _cap_leg(NOW + 1800, "soon"), _cap_leg(NOW + 1800, "soon_none"),
                                     _cap_leg(NOW + 10 * 3600, "later")])]
    snaps = [{"ou_id": "done", "ts": NOW - 120}, {"ou_id": "miss", "ts": NOW - 7200},   # before the pick: no use
             {"ou_id": "soon", "ts": NOW - 30}]
    states = [c["state"] for c in u.capture(r_open, snaps, [], NOW)]
    assert states == ["close_captured", "missed", "capturing", "waiting_first_snapshot", "scheduled"]


def test_capture_ignores_settled_entries():
    assert u.capture([_row(NOW - 10, status="settled", legs=[_cap_leg(NOW + 60)])], [], [], NOW) == []


def _ol(entry, start):
    return {"entry_id": entry, "scheduled_ts": start}


def test_snapshot_due_for_a_new_entry_even_far_from_start():
    assert ul.due([_ol("new", NOW + 86400)], NOW, NOW - 5, set())


def test_snapshot_every_minute_in_the_last_15_minutes():
    legs = [_ol("a", NOW + 10 * 60)]
    assert not ul.due(legs, NOW, NOW - 30, {"a"})
    assert ul.due(legs, NOW, NOW - 61, {"a"})


def test_snapshot_every_4_minutes_within_75_minutes():
    legs = [_ol("a", NOW + 60 * 60)]
    assert not ul.due(legs, NOW, NOW - 120, {"a"})
    assert ul.due(legs, NOW, NOW - 241, {"a"})


def test_no_snapshot_when_nothing_starts_soon():
    assert not ul.due([_ol("a", NOW + 5 * 3600)], NOW, 0, {"a"})


def test_timeline_accumulates_settled_entries_only():
    es = [{"status": "settled", "placed_ts": 2, "pnl": 25.0, "ev_kickoff": 1.0},
          {"status": "open", "placed_ts": 3, "pnl": None, "ev_kickoff": 2.0},
          {"status": "settled", "placed_ts": 1, "pnl": -10.0, "ev_kickoff": -0.5}]
    assert u.timeline(es) == [{"ts": 1, "actual": -10.0, "expected": -0.5},
                              {"ts": 2, "actual": 15.0, "expected": 0.5}]


def _e(n, wins, ts):
    return [{"status": "settled", "result": "win" if w else "loss", "pnl": 25.0 if w else -10.0,
             "settled_ts": ts + i, "placed_ts": ts + i, "cost": 10.0} for i, w in enumerate(wins)]


def test_drawdown_and_streaks():
    es = _e(0, [True, False, False, False, True, True], 0)   # +25, -10x3, +25, +25
    assert u.drawdown(es) == {"max": -30.0, "current": 0.0}
    assert u.streaks(es) == {"longest_win": 2, "longest_loss": 3, "current": {"kind": "win", "length": 2}}


def test_leg_hits_skips_test_entries():
    rows = [{"status": "settled", "breakeven_per_leg": 0.5345,
             "legs": [{"result": "won"}, {"result": "lost"}]},
            {"status": "settled", "test_entry": True, "breakeven_per_leg": 0.5,
             "legs": [{"result": "lost"}, {"result": "lost"}]}]
    assert u.leg_hits(rows) == {"won": 1, "lost": 1, "rate": 0.5, "needed": 0.5345}


def test_luck_z_score():
    # one entry: $10 at 3x, 50% to hit -> worth +$5, sd = 30 * 0.5 = 15; lost -> -10
    e = {"status": "settled", "p_all": 0.5, "ev_final": True, "cost": 10.0, "eff_multiplier": 3.0,
         "pnl": -10.0, "ev_kickoff": 5.0}
    got = u.luck([e])
    assert got["sd"] == 15.0 and abs(got["z"] - (-1.0)) < 1e-12


def test_attach_proof_marks_logged_before_start():
    es = [{"market": "a", "legs": [{"start_ts": 1000}]}, {"market": "b", "legs": [{"start_ts": 1000}]},
          {"market": "c", "legs": [{"start_ts": 1000}]}]
    log = [{"kind": "placed", "entry_id": "a", "seq": 1, "hash": "h1", "logged_ts": 900},
           {"kind": "placed", "entry_id": "b", "seq": 2, "hash": "h2", "logged_ts": 1100},
           {"kind": "settled", "entry_id": "a", "seq": 3, "hash": "h3", "logged_ts": 5000}]
    got = u.attach_proof(es, log)
    assert got == {"entries": 3, "logged": 2, "logged_before_start": 1}
    assert es[0]["proof"]["before_start"] and es[0]["proof"]["settle_logged"]
    assert es[2]["proof"] is None
