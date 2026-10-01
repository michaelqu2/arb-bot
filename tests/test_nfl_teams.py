"""Tests for bot/nfl_teams.py — the hand-typed 32-team NFL registry."""

from bot import nfl_teams


def test_bare_city_and_full_name_agree():
    assert nfl_teams.resolve("Arizona") == nfl_teams.resolve("Arizona Cardinals")
    assert nfl_teams.resolve("Denver") == nfl_teams.resolve("Denver Broncos")


def test_kalshi_code_mascot_form_agrees_with_full_name():
    assert nfl_teams.resolve("ARI Cardinals") == nfl_teams.resolve("Arizona Cardinals")
    assert nfl_teams.resolve("NY Giants") == nfl_teams.resolve("New York Giants")


def test_ambiguous_cities_resolve_via_disambiguating_letter():
    # New York and Los Angeles each field two teams - the bare city alone
    # is NOT an alias for either (must stay unresolved), only the
    # disambiguated form is.
    assert nfl_teams.resolve("New York G") == nfl_teams.resolve("New York Giants")
    assert nfl_teams.resolve("New York J") == nfl_teams.resolve("New York Jets")
    assert nfl_teams.resolve("Los Angeles R") == nfl_teams.resolve("Los Angeles Rams")
    assert nfl_teams.resolve("Los Angeles C") == nfl_teams.resolve("Los Angeles Chargers")
    assert nfl_teams.resolve("New York Giants") != nfl_teams.resolve("New York Jets")
    assert nfl_teams.resolve("Los Angeles Rams") != nfl_teams.resolve("Los Angeles Chargers")


def test_bare_ambiguous_city_alone_does_not_resolve():
    assert nfl_teams.resolve("New York") is None
    assert nfl_teams.resolve("Los Angeles") is None


def test_polymarket_abbreviation_forms_resolve():
    assert nfl_teams.resolve("nyg") == nfl_teams.resolve("New York Giants")
    assert nfl_teams.resolve("lac") == nfl_teams.resolve("Los Angeles Chargers")
    assert nfl_teams.resolve("no") == nfl_teams.resolve("New Orleans Saints")


def test_all_32_teams_are_pairwise_distinct():
    codes = {t.code for t in nfl_teams.TEAMS}
    assert len(codes) == 32 == len(nfl_teams.TEAMS)


def test_empty_input_returns_none():
    assert nfl_teams.resolve("") is None
    assert nfl_teams.resolve(None) is None


def test_unknown_text_returns_none():
    assert nfl_teams.resolve("Nonexistent Team") is None
