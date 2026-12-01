from bot import db, screener_sim as sim, sim_placement as sp


def test_placement_groups_edges_and_results():
    sim.ensure()
    with db.get_conn() as c:
        for i, (res, pnl) in enumerate((("win", 12.0), ("loss", -10.0), (None, None), ("unresolvable", 0.0))):
            c.execute("INSERT INTO sim_bets (id, placed_ts, kind, phase, side_key, bet_key, event_id, book, odds, ev, eff_decimal,"
                      " fair_p, stake, req_stake, liq_usd, liq_status, sharp_age_s, n_sharp, result, pnl, source, run_id) VALUES"
                      " (?,?, 'ev','live',?,?,'e','kalshi_bot',120,.05,2.1,.5,10,10,500,'full',8,1,?,?,'check ok',1)",
                      (i + 1, sp.SGO_SINCE + 1, f"k{i}", f"b{i}", res, pnl))
        c.execute("INSERT INTO sim_marks (bet_id, offset_s, ts, fair_p, book_odds) VALUES (1, 30, 0, .49, 120)")
    g = sp.stats(1)
    a = next(x for x in g if x["source"] == "all" and x["book"] == "all")
    assert a["n"] == 3 and a["era"] == "SportsGameOdds" and a["done"] == 2 and a["wins"] == 1 and a["pnl"] == 2.0
    assert abs(a["later"][30]["edge"] - (.49 * 2.1 - 1)) < 1e-9 and a["later"][30]["n"] == 1 and a["full"] == 1.0
    assert sp.stats(99) == []
