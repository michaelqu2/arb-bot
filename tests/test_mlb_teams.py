"""
Team-resolution tests. The whole point of mlb_teams.resolve() is that it
is trustworthy or silent — never confidently wrong — so these lean on the
adversarial cases, not the happy path.
"""

from bot.mlb_teams import CODES, resolve, split_concatenated_pair


def test_all_canonical_codes_resolve_to_themselves():
    for code in CODES:
        assert resolve(code) == code
        assert resolve(code.lower()) == code


def test_kalshi_prose_spellings():
    # strings exactly as they appear in Kalshi rules_primary / sub_titles
    assert resolve("San Francisco") == "SF"
    assert resolve("San Diego") == "SD"
    assert resolve("A's") == "OAK"
    assert resolve("Chicago C") == "CHC"
    assert resolve("Chicago WS") == "CWS"
    assert resolve("New York M") == "NYM"
    assert resolve("New York Y") == "NYY"
    assert resolve("Los Angeles D") == "LAD"
    assert resolve("Los Angeles A") == "LAA"
    assert resolve("St. Louis") == "STL"


def test_kalshi_ticker_codes():
    assert resolve("AZ") == "ARI"      # Kalshi uses AZ, not ARI
    assert resolve("ATH") == "OAK"     # Kalshi uses ATH, not OAK
    assert resolve("CWS") == "CWS"
    assert resolve("SD") == "SD"
    assert resolve("TB") == "TB"


def test_polymarket_full_names_and_codes():
    assert resolve("Arizona Diamondbacks") == "ARI"
    assert resolve("Athletics") == "OAK"
    assert resolve("Tampa Bay Rays") == "TB"
    assert resolve("Washington Nationals") == "WSH"
    assert resolve("ari") == "ARI"
    assert resolve("oak") == "OAK"


def test_ambiguous_or_unknown_returns_none():
    # bare shared-city strings must NOT resolve — two teams each
    assert resolve("New York") is None
    assert resolve("Los Angeles") is None
    assert resolve("Chicago") is None
    # genuinely unknown
    assert resolve("Narnia Snowflakes") is None
    assert resolve("") is None
    assert resolve(None) is None


def test_no_alias_is_claimed_by_two_teams():
    # mlb_teams builds _BY_ALIAS at import and raises on collision; importing
    # above already proved that. This just documents the guarantee.
    from bot import mlb_teams
    seen = {}
    for team in mlb_teams.TEAMS:
        for alias in team.aliases:
            assert alias not in seen or seen[alias] == team.code
            seen[alias] = team.code


def test_split_concatenated_pair():
    # "SDSF" with the home market known to be "SF"
    assert split_concatenated_pair("SDSF", "SF") == ("SD", "SF")
    # "SDSF" with the away market known to be "SD"
    assert split_concatenated_pair("SDSF", "SD") == ("SD", "SF")
    # "SEAATH" — variable length, still unambiguous once one code is known
    assert split_concatenated_pair("SEAATH", "SEA") == ("SEA", "ATH")
    assert split_concatenated_pair("SEAATH", "ATH") == ("SEA", "ATH")
    # code not present at either end -> refuse
    assert split_concatenated_pair("SDSF", "COL") is None
