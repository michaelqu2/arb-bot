"""bot/ev_screener.kalshi_leg_fairs: the sharp chance a matched Kalshi market settles YES."""
from bot import ev_screener as es


def _ev():
    bb = lambda o, sp=None: {"odds": o, "available": True, **({"spread": sp} if sp is not None else {})}  # noqa: E731
    return {"eventID": "E1", "status": {}, "odds": {
        "points-home-game-ml-home": {"opposingOddID": "points-away-game-ml-away",
                                     "byBookmaker": {"pinnacle": bb("-150"), "circa": bb("-150")}},
        "points-away-game-ml-away": {"opposingOddID": "points-home-game-ml-home",
                                     "byBookmaker": {"pinnacle": bb("+130"), "circa": bb("+130")}},
        "points-home-game-sp-home": {"opposingOddID": "points-away-game-sp-away",
                                     "byBookmaker": {"pinnacle": bb("-110", -3.5)}},
        "points-away-game-sp-away": {"opposingOddID": "points-home-game-sp-home",
                                     "byBookmaker": {"pinnacle": bb("-110", 3.5)}},
    }}


def test_yes_and_no_legs():
    q = [{"venue": "kalshi_bot", "event_id": "E1", "odd_id": "points-home-game-ml-home", "line": None, "ref": "K-HOME", "side": "yes"},
         # Kalshi "away wins by more than 3.5" = away -3.5... here: home's NO = away +3.5 covers
         {"venue": "kalshi_bot", "event_id": "E1", "odd_id": "points-away-game-sp-away", "line": 3.5, "ref": "K-HSP", "side": "no"},
         {"venue": "kalshi_bot", "event_id": "E1", "odd_id": "points-away-game-sp-away", "line": 4.5, "ref": "K-WRONGLINE", "side": "no"}]
    out = es.kalshi_leg_fairs([_ev()], q, sharp_books=("pinnacle", "circa"))
    p_home = out["K-HOME"]["p_yes"]
    assert 0.57 < p_home < 0.59 and out["K-HOME"]["n_sharp"] == 2
    # the NO side is away +3.5 at 50%, so YES (home -3.5) is 50%
    assert abs(out["K-HSP"]["p_yes"] - 0.5) < 1e-9
    assert "K-WRONGLINE" not in out          # no sharp price at that exact line -> left out
