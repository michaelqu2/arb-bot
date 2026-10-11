"""
Adversarial tests for bot/pm_spread_wording.py - Polymarket US's "covers a
+/-L spread" wording, found live 2026-10-09. The descriptions/side lines
below are REAL captured markets (NFL PHI@JAX, MLB LAD@MIL, ATP), not
invented text. The thing that matters most: "S covers +L" must decode to
the OTHER team covering (cover on the SHORT side), and any disagreement
between the four independent signals (description sign, side lines,
market line field, slug pos/neg) must be a reject, never a guess.
"""

from datetime import date

from bot import pm_spread_wording as w

_NFL_POS = ("This market will settle to Yes if Philadelphia Eagles covers a "
            "+33.5 point spread in the Philadelphia Eagles vs Jacksonville "
            "Jaguars professional football game scheduled for Oct 11, 2026. "
            "Overtime is included if played.")
_NFL_NEG = ("This market will settle to Yes if Philadelphia Eagles covers a "
            "-1.5 point spread in the Philadelphia Eagles vs Jacksonville "
            "Jaguars professional football game scheduled for Oct 11, 2026. "
            "Overtime is included if played.")


def _market(desc, long_line, slug, *, line_field="same", long_name="Philadelphia Eagles",
            short_name="Jacksonville Jaguars"):
    return {
        "slug": slug,
        "description": desc,
        "line": long_line if line_field == "same" else line_field,
        "marketSides": [
            {"long": True, "description": f"{long_line:+.2f}",
             "team": {"abbreviation": "phi", "name": long_name}},
            {"long": False, "description": f"{-long_line:+.2f}",
             "team": {"abbreviation": "jax", "name": short_name}},
        ],
    }


def test_neg_market_cover_is_on_the_long_side():
    info, why = w.decode(_market(_NFL_NEG, -1.5, "asc-nfl-phi-jax-2026-10-11-neg-1pt5"), "point")
    assert why is None
    assert info["cover_is_long"] is True
    assert info["line"] == 1.5 and info["sign"] == "-"
    assert info["date"] == date(2026, 10, 11)


def test_pos_market_cover_is_on_the_short_side():
    # "PHI covers +33.5" == NOT "JAX wins by more than 33.5": the bet this
    # codebase calls "JAX covers 33.5" is the SHORT (No) side.
    info, why = w.decode(_market(_NFL_POS, 33.5, "asc-nfl-phi-jax-2026-10-11-pos-33pt5"), "point")
    assert why is None
    assert info["cover_is_long"] is False
    assert info["line"] == 33.5 and info["sign"] == "+"


def test_rejects_when_side_lines_contradict_the_description_sign():
    m = _market(_NFL_POS, 33.5, "asc-nfl-phi-jax-2026-10-11-pos-33pt5")
    m["marketSides"][0]["description"], m["marketSides"][1]["description"] = "-33.50", "+33.50"
    info, why = w.decode(m, "point")
    assert info is None and "marketSide lines" in why


def test_rejects_when_side_lines_are_not_exact_negations():
    m = _market(_NFL_NEG, -1.5, "asc-nfl-phi-jax-2026-10-11-neg-1pt5")
    m["marketSides"][1]["description"] = "+2.50"
    info, why = w.decode(m, "point")
    assert info is None


def test_rejects_when_market_line_field_disagrees():
    m = _market(_NFL_NEG, -1.5, "asc-nfl-phi-jax-2026-10-11-neg-1pt5", line_field=1.5)
    info, why = w.decode(m, "point")
    assert info is None and "line field" in why


def test_rejects_when_slug_sign_disagrees():
    m = _market(_NFL_NEG, -1.5, "asc-nfl-phi-jax-2026-10-11-pos-1pt5")
    info, why = w.decode(m, "point")
    assert info is None and "slug" in why


def test_rejects_when_subject_is_the_short_side_team():
    # Description names JAX, but PHI is the long side - the subject must be
    # the long (Yes) side's team, otherwise the decode is ambiguous.
    desc = _NFL_NEG.replace("Yes if Philadelphia Eagles", "Yes if Jacksonville Jaguars")
    info, why = w.decode(_market(desc, -1.5, "asc-nfl-phi-jax-2026-10-11-neg-1pt5"), "point")
    assert info is None and "not the long" in why


def test_same_team_callback_allows_an_alias():
    desc = _NFL_NEG.replace("Yes if Philadelphia Eagles", "Yes if Philly")
    m = _market(desc, -1.5, "asc-nfl-phi-jax-2026-10-11-neg-1pt5")
    assert w.decode(m, "point")[0] is None
    info, _ = w.decode(m, "point", same_team=lambda subj, side: subj == "Philly")
    assert info is not None and info["cover_is_long"] is True


def test_rejects_wrong_unit():
    info, why = w.decode(_market(_NFL_NEG, -1.5, "asc-nfl-phi-jax-2026-10-11-neg-1pt5"), "run")
    assert info is None and "unit" in why


def test_scope_pins_the_game_window():
    full_game = r" in the (?!first|second|third|fourth)"
    m = _market(_NFL_NEG, -1.5, "asc-nfl-phi-jax-2026-10-11-neg-1pt5")
    assert w.decode(m, "point", scope=full_game)[0] is not None
    first_half = dict(m, description=_NFL_NEG.replace(
        "point spread in the Philadelphia", "point spread in the first half of the Philadelphia"))
    info, why = w.decode(first_half, "point", scope=full_game)
    assert info is None and "scope" in why
    assert w.decode(first_half, "point", scope=r" in the first half of the ")[0] is not None


def test_rejects_old_wording():
    old = ("This market will settle to Yes if Philadelphia Eagles wins by more "
           "than 1.5 in the Philadelphia Eagles vs Jacksonville Jaguars "
           "professional football game scheduled for Oct 11, 2026.")
    info, why = w.decode(_market(old, -1.5, "asc-nfl-phi-jax-2026-10-11-neg-1pt5"), "point")
    assert info is None


def test_mlb_plural_cover_and_iso_date():
    desc = ("This market will settle to Yes if the Los Angeles Dodgers cover a "
            "+2.5 run spread in the Los Angeles Dodgers vs Milwaukee Brewers MLB "
            "NL Championship Series Game 1 scheduled for 2026-10-11 at 8:00PM ET.")
    m = _market(desc, 2.5, "asc-mlb-lad-mil-2026-10-11-pos-2pt5",
                long_name="Los Angeles Dodgers", short_name="Milwaukee Brewers")
    info, why = w.decode(m, "run", scope=r" in the (?!first)")
    assert why is None and info["cover_is_long"] is False
    assert info["date"] == date(2026, 10, 11)


def test_parse_scheduled_date_formats():
    assert w.parse_scheduled_date("scheduled for Oct 11, 2026.") == date(2026, 10, 11)
    assert w.parse_scheduled_date("scheduled for October 9, 2026.") == date(2026, 10, 9)
    assert w.parse_scheduled_date("scheduled for 2026-10-10 at 8:00PM ET") == date(2026, 10, 10)
    assert w.parse_scheduled_date("no date here") is None


def test_mlb_postseason_game_naming_parses():
    # 2026-10-09: "MLB game scheduled for" became "MLB AL Division Series
    # Game 5 scheduled for" - this silently broke every MLB family that
    # pinned the literal phrase.
    from bot import mlb_ingest
    desc = ("This market will settle to Yes if the Cleveland Guardians score over "
            "1.5 runs in the Cleveland Guardians vs Chicago White Sox MLB AL "
            "Division Series Game 5 scheduled for 2026-10-10. Extra innings are "
            "included if played.")
    parsed = mlb_ingest._parse_polymarket_team_total_description(desc)
    assert parsed is not None and parsed["line"] == 1.5
    assert parsed["date"] == date(2026, 10, 10)


def test_nola_saints_resolves():
    from bot import nfl_teams
    assert nfl_teams.resolve("NOLA Saints") == nfl_teams.resolve("New Orleans Saints") == "saints"
