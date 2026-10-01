"""
tennis_players.py's resolver — adversarial per CLAUDE.md's core-risk
discipline: this is the module a wrong tennis match rests on, the same
way mlb_teams.py/cfb_teams.py/nfl_teams.py are for their sports.
"""

from bot.tennis_players import normalize_full, resolve


def test_resolve_none_and_empty():
    assert resolve(None) is None
    assert resolve("") is None
    assert resolve("   ") is None


def test_resolve_simple_two_word_name():
    assert resolve("Alexander Zverev") == "alexander zverev"


def test_resolve_single_token_name():
    assert resolve("Nadal") == "nadal"


def test_resolve_drops_a_middle_name_kalshi_side():
    """Real case found live 2026-09-13: Kalshi 'Nauhany Vitoria Leme Da
    Silva' vs Polymarket 'Nauhany Leme Da Silva' - both must resolve to
    the same key."""
    assert resolve("Nauhany Vitoria Leme Da Silva") == resolve("Nauhany Leme Da Silva")
    assert resolve("Nauhany Vitoria Leme Da Silva") == "nauhany silva"


def test_resolve_drops_a_middle_name_either_direction():
    """Real case found live: Kalshi 'Victoria Luiza Barros' vs Polymarket
    'Victoria Barros' - the opposite direction from Nauhany's case, both
    still resolve to the same key via the same rule."""
    assert resolve("Victoria Luiza Barros") == resolve("Victoria Barros")


def test_resolve_middle_initial_added_by_polymarket():
    """Real case found live: Kalshi 'Carolina Alves' vs Polymarket
    'Carolina M. Alves' - Polymarket ADDS an initial here, the opposite
    direction from the other two cases, still resolved by the same
    first+last rule (not a per-player alias)."""
    assert resolve("Carolina Alves") == resolve("Carolina M. Alves")
    assert resolve("Carolina Alves") == "carolina alves"


def test_resolve_strips_accents_defensively():
    assert resolve("Iga Świątek") == resolve("Iga Swiatek")


def test_resolve_case_and_punctuation_insensitive():
    assert resolve("iryna SHYMANOVICH") == resolve("Iryna Shymanovich.")


def test_normalize_full_is_the_whole_name_not_reduced():
    assert normalize_full("Nauhany Vitoria Leme Da Silva") == "nauhany vitoria leme da silva"


def test_known_accepted_limitation_first_last_collision():
    """Documented residual risk (see module docstring): two DIFFERENT
    players sharing both a first and last name but differing by middle
    name would collide under this rule. This test pins that this is a
    real, known property of resolve() - not something silently 'fixed' by
    accident - so a future change here can't quietly alter the tradeoff
    without a test noticing."""
    assert resolve("John Middle Smith") == resolve("John OtherMiddle Smith")
