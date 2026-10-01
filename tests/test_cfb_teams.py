"""Tests for bot/cfb_teams.py — the name-based CFB team resolver."""

from bot import cfb_teams


def test_plain_names_match_across_venues():
    # Kalshi rules-text form vs Polymarket US team.safeName form.
    assert cfb_teams.resolve("Wake Forest") == cfb_teams.resolve("Wake Forest")
    assert cfb_teams.resolve("Purdue") == cfb_teams.resolve("Purdue")


def test_state_suffix_rule():
    assert cfb_teams.resolve("Ball St.") == cfb_teams.resolve("Ball State")
    assert cfb_teams.resolve("Ohio St.") == cfb_teams.resolve("Ohio State")
    assert cfb_teams.resolve("Michigan St.") == cfb_teams.resolve("Michigan State")


def test_state_suffix_rule_does_not_touch_a_leading_st():
    # "St. Thomas" is a school NAMED St. Thomas - "St" is the first word,
    # not an abbreviation of a trailing "State". Must not become "State Thomas".
    assert cfb_teams.resolve("St. Thomas") != "state thomas"
    assert cfb_teams.resolve("St. Thomas (MN)") == cfb_teams.resolve("St. Thomas")


def test_hawaii_apostrophe_normalizes():
    assert cfb_teams.resolve("Hawai'i") == cfb_teams.resolve("Hawaii")


def test_miami_oh_and_fl_stay_distinct():
    oh = cfb_teams.resolve("Miami (OH)")
    fl = cfb_teams.resolve("Miami (FL)")
    plain = cfb_teams.resolve("Miami")
    assert oh != fl
    assert fl == plain  # Kalshi's "Miami (FL)" is Polymarket US's bare "Miami"
    assert oh != plain


def test_accented_name_matches_its_plain_ascii_spelling():
    # Real bug found live 2026-09-17/18: SportsGameOdds' sharp-book event
    # data spelled this team "San José State" while Kalshi/Polymarket US
    # both spell it "San Jose State" - the accent alone silently broke
    # the cross-venue match_key every cycle until _norm() stripped it.
    assert cfb_teams.resolve("San José State") == cfb_teams.resolve("San Jose State")
    assert cfb_teams.resolve("San José State") == "san jose state"


def test_known_alias_irregulars():
    assert cfb_teams.resolve("NC St.") == cfb_teams.resolve("North Carolina State")
    assert cfb_teams.resolve("UMass") == cfb_teams.resolve("Massachusetts")
    assert cfb_teams.resolve("UConn") == cfb_teams.resolve("Connecticut")
    assert cfb_teams.resolve("University at Albany") == cfb_teams.resolve("Albany")
    assert cfb_teams.resolve("Tennessee-Martin") == cfb_teams.resolve("UT Martin")
    assert cfb_teams.resolve("Louisiana") == cfb_teams.resolve("Louisiana-Lafayette")
    assert cfb_teams.resolve("McNeese") == cfb_teams.resolve("McNeese State")
    assert cfb_teams.resolve("Merrimack") == cfb_teams.resolve("Merrimack College")
    assert cfb_teams.resolve("Southern University") == cfb_teams.resolve("Southern")


def test_sharp_book_only_spellings_found_live_20260918():
    # Real gap found live 2026-09-18: SportsGameOdds' sharp-book data uses
    # "UAlbany" and "Pennsylvania" where Kalshi/Polymarket US use "Albany"
    # and "Penn" - neither is a State/St. pattern.
    assert cfb_teams.resolve("UAlbany") == cfb_teams.resolve("Albany")
    assert cfb_teams.resolve("Pennsylvania") == cfb_teams.resolve("Penn")
    # Must not collide with the real, different HBCU program "Albany State"
    # or with "Penn State" - both distinct schools.
    assert cfb_teams.resolve("Albany State") != cfb_teams.resolve("Albany")
    assert cfb_teams.resolve("Pennsylvania") != cfb_teams.resolve("Penn State")


def test_nicholls_is_an_exception_to_the_state_rule():
    # Nicholls State is nicknamed/spelled "Nicholls" on Polymarket US - the
    # general St./State rule would wrongly leave it as "Nicholls State".
    assert cfb_teams.resolve("Nicholls St.") == cfb_teams.resolve("Nicholls")


def test_ole_miss_is_not_touched_by_any_rule():
    # Confirmed live: Polymarket US spells it "Ole Miss" too, not
    # "Mississippi" - must NOT be in the alias table redirecting it away.
    assert cfb_teams.resolve("Ole Miss") == cfb_teams.resolve("Ole Miss")
    assert cfb_teams.resolve("Ole Miss") != cfb_teams.resolve("Mississippi")


def test_different_schools_never_collide():
    names = ["Ohio", "Ohio St.", "Miami (OH)", "Miami (FL)", "Georgia",
            "Georgia St.", "Georgia Tech", "Georgia Southern",
            "Washington", "Washington St.", "San Diego", "San Diego St.",
            "St. Thomas", "Nicholls St."]
    resolved = [cfb_teams.resolve(n) for n in names]
    assert len(set(resolved)) == len(resolved), "two different schools resolved to the same key"


def test_empty_input_returns_none():
    assert cfb_teams.resolve("") is None
    assert cfb_teams.resolve(None) is None
