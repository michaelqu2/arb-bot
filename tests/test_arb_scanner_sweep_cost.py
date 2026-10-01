"""
arb_scanner.sweep_cost() — sport-agnostic ladder-walking math, added
2026-09-14 as part of the depth/sweep-cost check (the second of the three
checks Michael asked for after price-proximity, following the recency
check that surfaced a real 11-hour-stale quote). Pure and stateless on
purpose, so it's tested standalone rather than through any sport's
NormalizedGame/MatchedGame fixtures.
"""

from bot.arb_scanner import sweep_cost, realistic_fill


def test_sweep_cost_returns_none_for_an_empty_ladder():
    assert sweep_cost([], 10) is None


def test_sweep_cost_fills_entirely_from_the_top_level():
    # 20 contracts sit right at the best price - filling 10 never needs
    # a worse level
    assert sweep_cost([(0.40, 20), (0.50, 100)], 10) == (0.40, 10)


def test_sweep_cost_walks_into_worse_levels_when_the_top_is_too_thin():
    # 5 @ 0.40 then 5 more @ 0.44 to reach 10 -> weighted avg 0.42
    avg, filled = sweep_cost([(0.40, 5), (0.44, 20)], 10)
    assert filled == 10
    assert round(avg, 4) == 0.42


def test_sweep_cost_reports_partial_fill_when_the_book_runs_out():
    avg, filled = sweep_cost([(0.40, 3), (0.44, 2)], 10)
    assert filled == 5  # only 5 total contracts exist on the book
    assert round(avg, 4) == round((3 * 0.40 + 2 * 0.44) / 5, 4)


def test_sweep_cost_ignores_zero_and_negative_qty_levels():
    """Real bug caught by this exact test: the first version's loop
    treated a qty=0 level as "ladder exhausted" and stopped there instead
    of skipping past it to the next real level."""
    avg, filled = sweep_cost([(0.40, 0), (0.44, 10)], 10)
    assert filled == 10
    assert round(avg, 4) == 0.44


# realistic_fill() -- added 2026-09-15, the follow-up to sweep_cost() once
# the depth check went live and turned out to be a binary "fits or
# doesn't" gate, discarding the real "9 fit cleanly, not 10" case.


def test_realistic_fill_returns_none_for_an_empty_ladder():
    assert realistic_fill([], 0.035, [(0.55, 10)], 0.06, 10) is None
    assert realistic_fill([(0.40, 10)], 0.035, [], 0.06, 10) is None


def test_realistic_fill_returns_none_when_a_ladder_has_no_real_depth():
    assert realistic_fill([(0.40, 0)], 0.035, [(0.55, 10)], 0.06, 10) is None


def test_realistic_fill_computes_size_weighted_edge_when_both_legs_are_deep():
    result = realistic_fill([(0.40, 20)], 0.035, [(0.55, 20)], 0.06, 10)
    assert result["fillable_contracts"] == 10
    assert result["leg_1_avg_price"] == 0.40
    assert result["leg_2_avg_price"] == 0.55
    fees = 0.035 * 0.40 * (1.0 - 0.40) + 0.06 * 0.55 * (1.0 - 0.55)
    assert result["realistic_net_edge"] == round(1.0 - (0.40 + 0.55) - fees, 4)


def test_realistic_fill_uses_the_more_constrained_leg_size():
    # leg 1 only has 9 contracts resting; leg 2 has plenty - the shared
    # fillable size must be the SMALLER of the two, not leg 2's own max
    result = realistic_fill([(0.40, 9)], 0.035, [(0.55, 20)], 0.06, 10)
    assert result["fillable_contracts"] == 9
    assert result["leg_1_avg_price"] == 0.40
    assert result["leg_2_avg_price"] == 0.55


def test_realistic_fill_resweeps_to_the_shared_size_not_each_legs_own_price():
    # leg 1 can only supply 8 total (5 @ 0.40 + 3 @ 0.44); leg 2 is deep.
    # the shared size is 8, so leg 1's avg price must reflect walking BOTH
    # of its own levels to reach 8 - not the price it would have taken to
    # fill its own unconstrained max.
    result = realistic_fill(
        [(0.40, 5), (0.44, 3)], 0.035, [(0.55, 50)], 0.06, 10
    )
    assert result["fillable_contracts"] == 8
    assert result["leg_1_avg_price"] == round((5 * 0.40 + 3 * 0.44) / 8, 4)
    assert result["leg_2_avg_price"] == 0.55
