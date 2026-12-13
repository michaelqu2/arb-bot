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


def test_alternate_line_prices_a_rung_with_no_main_line_match():
    ev = _ev()
    ev["odds"]["points-away-game-sp-away"]["alts"] = {"pinnacle": [[4.5, "-140", "+120", None]], "fanduel": [[4.5, "-200", "+170", None]]}
    q = [{"venue": "kalshi_bot", "event_id": "E1", "odd_id": "points-away-game-sp-away", "line": 4.5, "ref": "K-ALT", "side": "no"}]
    out = es.kalshi_leg_fairs([ev], q, sharp_books=("pinnacle", "circa"))
    from bot import devig
    p_away = devig.power_two_way(1 / es.american_to_decimal("-140"), 1 / es.american_to_decimal("+120"))
    assert out["K-ALT"]["alt"] is True and out["K-ALT"]["books"] == ["pinnacle"]      # fanduel isn't a sharp book
    assert abs(out["K-ALT"]["p_yes"] - (1 - p_away)) < 1e-9


def test_polymarket_long_short():
    q = [{"venue": "polymarket_bot", "event_id": "E1", "odd_id": "points-home-game-ml-home", "line": None, "ref": "pm-slug", "side": "short"}]
    out = es.kalshi_leg_fairs([_ev()], q, sharp_books=("pinnacle", "circa"), venue="polymarket_bot")
    assert 0.41 < out["pm-slug"]["p_yes"] < 0.43          # long side = away when the home line is the short side
    assert es.kalshi_leg_fairs([_ev()], q, sharp_books=("pinnacle",)) == {}   # Kalshi file ignores Polymarket quotes


def test_pinnacle_alts_go_on_both_sides():
    from bot import owls_pinnacle as op
    ev = {"odds": {"points-home-game-sp-home": {"byBookmaker": {}}, "points-away-game-sp-away": {"byBookmaker": {}}}}
    m = {"markets": [{"type": "spread", "period": 0, "isAlternate": True, "status": "open",
                      "prices": [{"designation": "home", "price": -126, "points": -5.5}, {"designation": "away", "price": 106, "points": 5.5}]},
                     {"type": "spread", "period": 6, "isAlternate": True, "status": "open",
                      "prices": [{"designation": "home", "price": 300, "points": -2.5}, {"designation": "away", "price": -400, "points": 2.5}]}]}
    assert op._add_alts(ev, m, {0: "game"}, "t") == 2
    assert ev["odds"]["points-home-game-sp-home"]["alts"]["pinnacle"] == [[-5.5, "-126", "+106", "t"]]
    assert ev["odds"]["points-away-game-sp-away"]["alts"]["pinnacle"] == [[5.5, "+106", "-126", "t"]]
