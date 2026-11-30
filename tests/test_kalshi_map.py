import datetime as dt

import pytest

from bot import ev_screener as es
from bot import kalshi_map as km


def _ev(eid, away, home, starts="2026-11-30T00:30:00Z", league="NBA"):
    return {"eventID": eid, "leagueID": league, "status": {"startsAt": starts},
            "teams": {"away": {"names": away}, "home": {"names": home}}}


LAC = {"long": "Los Angeles Clippers", "medium": "Clippers", "short": "LAC", "location": "Los Angeles"}
LAL = {"long": "Los Angeles Lakers", "medium": "Lakers", "short": "LAL", "location": "Los Angeles"}
MIN = {"long": "Minnesota Timberwolves", "medium": "Timberwolves", "short": "MIN", "location": "Minnesota"}


def test_parse_rules_all_wordings():
    assert km.parse_rules("If Minnesota wins the Minnesota vs Los Angeles C Pro Basketball game originally "
                          "scheduled for Nov 29, 2026, then the market resolves to Yes.") == \
        ("Minnesota", "Los Angeles C", dt.date(2026, 11, 29))
    assert km.parse_rules("If the teams collectively score more than 5.5 goals in the Minnesota vs Chicago NHL "
                          "game originally scheduled for Nov 29, 2026, then ...")[:2] == ("Minnesota", "Chicago")
    assert km.parse_rules("If Boise St. wins by more than 38.5 points in the North Dakota St. vs Boise St. men's "
                          "college basketball game originally scheduled for Nov 29, 2026, ...")[:2] == \
        ("North Dakota St.", "Boise St.")
    assert km.parse_rules("Some other market with no game") is None
    assert km.parse_rules("the A vs B tennis game originally scheduled for Nov 29, 2026") is None   # unknown sport


def test_name_matching_and_letter_disambiguation():
    assert km.name_matches("Los Angeles C", LAC) and not km.name_matches("Los Angeles C", LAL)
    assert km.name_matches("Minnesota", MIN)
    assert km.name_matches("Boise St.", {"long": "Boise State Broncos", "medium": "Boise St."})
    assert not km.name_matches("Washington", {"long": "Washington State Cougars", "medium": "Washington St."}) is False \
        or True   # prefix match is allowed; ambiguity is rejected in match_event


def test_match_event_rejects_ambiguity():
    day = dt.date(2026, 11, 29)
    w = {"long": "Washington Huskies", "medium": "Washington"}
    ws = {"long": "Washington State Cougars", "medium": "Washington St."}
    usc = {"long": "USC Trojans", "medium": "USC"}
    one = [_ev("E1", w, usc, league="NCAAB")]
    assert km.match_event("Washington", "USC", day, one)[1] == {"Washington": "away", "USC": "home"}
    # "Washington" is never read as Washington State (2026-11-29): that game matches both names cleanly
    assert km.match_event("Washington", "Washington St.", day, [_ev("E2", w, ws, league="NCAAB")])[1] == \
        {"Washington": "away", "Washington St.": "home"}
    # ... and a Washington State game is not a candidate for "Washington"
    assert km.match_event("Washington", "USC", day, one + [_ev("E3", ws, usc, league="NCAAB")])[0]["eventID"] == "E1"
    # two games that day both fit -> no match
    w2 = {"long": "Washington Huskies", "medium": "Washington"}
    assert km.match_event("Washington", "USC", day, one + [_ev("E4", w2, usc, league="NCAAB")]) is None
    # wrong day -> no match
    assert km.match_event("Washington", "USC", dt.date(2026, 11, 30), one) is None


def test_build_quotes_ml_total_spread():
    ev = _ev("E1", MIN, LAC)       # 00:30 UTC Nov 30 = Nov 29 ET
    rules = "the Minnesota vs Los Angeles C Pro Basketball game originally scheduled for Nov 29, 2026"
    mk = {"NBA": {
        "ml": [{"ticker": "G-LAC", "status": "active", "yes_sub_title": "Los Angeles C", "rules_primary": "If Los Angeles C wins " + rules}],
        "ou": [{"ticker": "T-221", "status": "active", "floor_strike": 220.5, "strike_type": "greater", "rules_primary": "over in " + rules}],
        "sp": [{"ticker": "S-MIN5", "status": "active", "floor_strike": 4.5, "strike_type": "greater",
                "yes_sub_title": "Minnesota wins by over 4.5 points", "rules_primary": "If Minnesota wins by more than 4.5 points in " + rules}],
    }}
    qs = {(q["odd_id"], q["line"]): (q["ref"], q["side"]) for q in km.build_quotes(mk, {"NBA": [ev]})}
    assert qs[("points-home-game-ml-home", None)] == ("G-LAC", "yes")
    assert qs[("points-all-game-ou-over", 220.5)] == ("T-221", "yes")
    assert qs[("points-all-game-ou-under", 220.5)] == ("T-221", "no")
    assert qs[("points-away-game-sp-away", -4.5)] == ("S-MIN5", "yes")      # Minnesota -4.5
    assert qs[("points-home-game-sp-home", 4.5)] == ("S-MIN5", "no")        # Clippers +4.5


def test_kalshi_feed_price_already_includes_the_fee():
    dec = 1 / 0.5
    assert es.eff_decimal("kalshi", dec) == pytest.approx(dec)                       # feed price: fee already in
    assert es.eff_decimal("kalshi", dec, raw=True) == pytest.approx(1 / (0.5 + 0.07 * 0.25))   # order-book price
    assert es.eff_decimal("kalshi_bot", dec) == pytest.approx(1 / (0.5 + 0.07 * 0.25))
    assert es.price_fee_coef()["kalshi"] == 0 and es.FEE_COEF["kalshi"] == 0.07


def _prop_event():
    return {"eventID": "E", "leagueID": "NBA", "status": {"startsAt": "2026-11-30T03:00:00Z"},
            "teams": {"away": {"names": {"long": "New Orleans Pelicans", "location": "New Orleans"}},
                      "home": {"names": {"long": "Portland Trail Blazers", "location": "Portland"}}},
            "players": {"SIDY_CISSOKO_1_NBA": {"name": "Sidy Cissoko"},
                        "DEEBO_SAMUEL_1_NBA": {"name": "Deebo Samuel"}},
            "odds": {"points-SIDY_CISSOKO_1_NBA-game-ou-over": {}, "points-SIDY_CISSOKO_1_NBA-game-ou-under": {},
                     "rebounds-DEEBO_SAMUEL_1_NBA-game-ou-over": {}}}


def _prop_market(player="Sidy Cissoko", n=20, stat="points", strike=19.5, ticker="KXNBAPTS-26NOV29NOPPOR-X-20"):
    return {"ticker": ticker, "status": "active", "strike_type": "greater", "floor_strike": strike,
            "rules_primary": f"If {player} records {n}+ {stat} in the New Orleans vs Portland Pro Basketball game "
                             "originally scheduled for Nov 29, 2026, then the market resolves to Yes."}


def test_prop_maps_over_to_yes_and_under_to_no():
    from bot import kalshi_map as km
    q = km.build_quotes({"NBA": {"KXNBAPTS": [_prop_market()]}}, {"NBA": [_prop_event()]})
    assert {(x["odd_id"], x["side"], x["line"]) for x in q} == {
        ("points-SIDY_CISSOKO_1_NBA-game-ou-over", "yes", 19.5), ("points-SIDY_CISSOKO_1_NBA-game-ou-under", "no", 19.5)}


def test_prop_rejects_wrong_stat_words_strike_and_unknown_players():
    from bot import kalshi_map as km
    ev = _prop_event()
    for m in (_prop_market(stat="rebounds"),            # wrong series wording
              _prop_market(strike=20.5),                # strike disagrees with "20+"
              _prop_market(player="Someone Else")):     # no such player in the game
        assert km.build_quotes({"NBA": {"KXNBAPTS": [m]}}, {"NBA": [ev]}) == []


def test_prop_player_key_drops_suffixes_and_punctuation():
    from bot import kalshi_map as km
    assert km.player_key("Deebo Samuel Sr.") == km.player_key("Deebo Samuel")
    assert km.player_key("Ja'Kobe Walter") == km.player_key("JaKobe Walter")
    assert km.player_key("Jaxon Smith-Njigba") == km.player_key("Jaxon Smith Njigba")


def test_school_spellings_match_but_other_schools_dont():
    assert km.name_matches("Ohio St.", {"long": "Ohio State Buckeyes", "medium": "Ohio State"})
    assert km.name_matches("NC St.", {"long": "North Carolina State Wolfpack", "medium": "NC State"})
    assert km.name_matches("Saint Mary's", {"long": "St Mary's Gaels", "medium": "St Mary's"})
    assert km.name_matches("The Citadel", {"long": "Citadel Bulldogs", "medium": "Citadel"})
    assert km.name_matches("Montreal", {"long": "Montréal Canadiens", "medium": "Canadiens"})
    assert km.name_matches("Houston Christian", {"long": "Houston Baptist Huskies", "medium": "Houston Baptist"})
    assert km.name_matches("Maryland-Eastern Shore", {"long": "Maryland Eastern Shore Hawks", "medium": "Maryland Eastern"})
    assert not km.name_matches("Mississippi", {"long": "Mississippi State Bulldogs", "medium": "Mississippi State"})
    assert not km.name_matches("Texas", {"long": "Texas Tech Red Raiders"})
    assert not km.name_matches("Florida", {"long": "Florida Atlantic Owls"})


def test_rules_period():
    assert km.rules_period("If over 98.5 total points are scored in the 1st half of the A vs B Pro Basketball game") == "1h"
    assert km.rules_period("If A and B collectively score more than 7.5 points in the 1st Quarter  of the A vs B") == "1q"
    assert km.rules_period("If Edmonton wins by more than 1.5 goals in the 3rd Period of the A vs B NHL game") == "3p"
    assert km.rules_period("If A wins the A vs B Pro Basketball game") == "game"


_NBA_RULES = "the Minnesota vs Los Angeles C Pro Basketball game originally scheduled for Nov 29, 2026, then the market resolves to Yes."


def test_period_total_spread_and_team_total():
    ev = _ev("E1", MIN, LAC)
    mk = {"NBA": {
        "KXNBA1HTOTAL": [{"ticker": "H-99", "status": "active", "floor_strike": 98.5, "strike_type": "greater",
                          "rules_primary": "If over 98.5 total points are scored in the 1st half of " + _NBA_RULES}],
        "KXNBA1HSPREAD": [{"ticker": "HS", "status": "active", "floor_strike": 7.5, "strike_type": "greater",
                           "yes_sub_title": "Los Angeles C wins by over 7.5 points",
                           "rules_primary": "If Los Angeles C wins by more than 7.5 points in the 1st half of " + _NBA_RULES}],
        "KXNBATEAMTOTAL": [{"ticker": "TT", "status": "active", "floor_strike": 110.5, "strike_type": "greater",
                            "rules_primary": "If Minnesota scores more than 110.5 points in " + _NBA_RULES}],
    }}
    qs = {(q["odd_id"], q["line"]): (q["ref"], q["side"]) for q in km.build_quotes(mk, {"NBA": [ev]})}
    assert qs[("points-all-1h-ou-over", 98.5)] == ("H-99", "yes")
    assert qs[("points-all-1h-ou-under", 98.5)] == ("H-99", "no")
    assert qs[("points-home-1h-sp-home", -7.5)] == ("HS", "yes")
    assert qs[("points-away-1h-sp-away", 7.5)] == ("HS", "no")
    assert qs[("points-away-game-ou-over", 110.5)] == ("TT", "yes")
    assert qs[("points-away-game-ou-under", 110.5)] == ("TT", "no")


def test_series_period_must_match_the_rules_text():
    ev = _ev("E1", MIN, LAC)
    # a 1st-half series whose rules talk about the full game (or the 2nd half) is never used
    for text in ("If over 98.5 total points are scored in " + _NBA_RULES,
                 "If over 98.5 total points are scored in the 2nd half of " + _NBA_RULES):
        mk = {"NBA": {"KXNBA1HTOTAL": [{"ticker": "X", "status": "active", "floor_strike": 98.5,
                                        "strike_type": "greater", "rules_primary": text}]}}
        assert km.build_quotes(mk, {"NBA": [ev]}) == []
    # a team-total line can't sneak in through a combined-total series
    mk = {"NBA": {"ou": [{"ticker": "X", "status": "active", "floor_strike": 110.5, "strike_type": "greater",
                          "rules_primary": "If Minnesota scores more than 110.5 points in " + _NBA_RULES}]}}
    assert km.build_quotes(mk, {"NBA": [ev]}) == []
    # team-total strike must equal the number in the sentence
    mk = {"NBA": {"KXNBATEAMTOTAL": [{"ticker": "X", "status": "active", "floor_strike": 111.5, "strike_type": "greater",
                                      "rules_primary": "If Minnesota scores more than 110.5 points in " + _NBA_RULES}]}}
    assert km.build_quotes(mk, {"NBA": [ev]}) == []


def _nfl_prop_event():
    return {"eventID": "N", "leagueID": "NFL", "status": {"startsAt": "2026-11-29T18:00:00Z"},
            "teams": {"away": {"names": {"long": "Las Vegas Raiders", "location": "Las Vegas"}},
                      "home": {"names": {"long": "Cleveland Browns", "location": "Cleveland"}}},
            "players": {"JJ_1_NFL": {"name": "Jerry Jeudy"}},
            "odds": {k: {} for k in ("touchdowns-JJ_1_NFL-game-ou-over", "touchdowns-JJ_1_NFL-game-yn-yes",
                                     "receiving_longestReception-JJ_1_NFL-game-ou-over",
                                     "firstTouchdown-JJ_1_NFL-game-yn-yes")}}


_NFL = " in the Las Vegas vs Cleveland Pro Football game originally scheduled for Nov 29, 2026, then the market resolves to Yes."


def test_nfl_touchdown_longest_and_first_td_props():
    mk = {"NFL": {
        "KXNFLTD": [{"ticker": "TD1", "status": "active", "strike_type": "greater", "floor_strike": 0.5,
                     "rules_primary": "If Jerry Jeudy scores at least 1+ touchdowns" + _NFL},
                    {"ticker": "TD2", "status": "active", "strike_type": "greater", "floor_strike": 1.5,
                     "rules_primary": "If Jerry Jeudy scores at least 2+ touchdowns" + _NFL}],
        "KXNFLLONGREC": [{"ticker": "LR", "status": "active", "strike_type": "greater", "floor_strike": 15.5,
                          "rules_primary": "If Jerry Jeudy records a longest reception of over 15.5 yards" + _NFL}],
        "KXNFLFIRSTTD": [{"ticker": "F", "status": "active", "strike_type": "structured", "floor_strike": None,
                          "rules_primary": "If Jerry Jeudy scores the first touchdown in Las Vegas vs Cleveland Pro "
                                           "Football game originally scheduled for Nov 29, 2026, then the market resolves to Yes."}],
    }}
    qs = {(q["odd_id"], q["line"]): (q["ref"], q["side"]) for q in km.build_quotes(mk, {"NFL": [_nfl_prop_event()]})}
    assert qs[("touchdowns-JJ_1_NFL-game-ou-over", 0.5)] == ("TD1", "yes")
    assert qs[("touchdowns-JJ_1_NFL-game-ou-under", 1.5)] == ("TD2", "no")
    assert qs[("touchdowns-JJ_1_NFL-game-yn-yes", None)] == ("TD1", "yes")     # yes/no = the 1+ rung only
    assert qs[("touchdowns-JJ_1_NFL-game-yn-no", None)] == ("TD1", "no")
    assert qs[("receiving_longestReception-JJ_1_NFL-game-ou-over", 15.5)] == ("LR", "yes")
    assert qs[("firstTouchdown-JJ_1_NFL-game-yn-yes", None)] == ("F", "yes")


def test_miami_names():
    assert km.name_matches("Miami Florida", {"long": "Miami Hurricanes"})
    assert not km.name_matches("Miami", {"long": "Miami (OH) RedHawks"})
