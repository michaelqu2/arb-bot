"""
NFL ingestion + normalization tests — the NFL analogue of
test_cfb_ingest.py. Fixtures built inline, matching the exact real field
shapes verified live 2026-09-13 (see bot/nfl_ingest.py's module docstring).

Adversarial cases prioritized, per CLAUDE.md's core-risk rule:
  - the bare-city vs "<code> <Mascot>" naming split, including the two
    ambiguous cities (New York, Los Angeles) each fielding two teams
  - the "Pro Football" vs "professional football" wording variance found
    live (moneyline only)
  - spread's covering team decoded directly via full-name resolution
    (simpler than CFB, but the pos/neg-reads-backwards gotcha is still
    there and still tested in both physical orientations)
  - overtime's simple yes/no shape (no line, no ladder) - a real
    structural difference from CFB caught by checking live data first
  - ticker/date cross-checks
"""

from datetime import date

from bot.nfl_ingest import (
    normalize_kalshi_event, normalize_polymarket_game,
    normalize_kalshi_total, normalize_polymarket_total,
    normalize_kalshi_spread, normalize_polymarket_spread,
    normalize_kalshi_team_total, normalize_polymarket_team_total,
    normalize_kalshi_overtime, normalize_polymarket_overtime,
    normalize_kalshi_first_half_winner, normalize_polymarket_first_half_winner,
    normalize_kalshi_first_half_spread, normalize_polymarket_first_half_spread,
    normalize_kalshi_first_half_team_total, normalize_polymarket_first_half_team_total,
    normalize_kalshi_first_half_total, normalize_polymarket_first_half_total,
    ingest, ingest_totals, ingest_spreads, ingest_team_totals, ingest_overtimes,
    ingest_first_half_winners, ingest_first_half_spreads, ingest_first_half_team_totals,
    ingest_first_half_totals,
    FIRST_HALF_TIE,
)

def _iso_to_text_date(iso_date: str) -> str:
    """"2026-09-13" -> "Sep 13, 2026" - for fixtures whose description
    text needs to match a slug/startTime date given in ISO form."""
    d = date.fromisoformat(iso_date)
    return d.strftime("%b ") + str(d.day) + d.strftime(", %Y")


_SECONDARY = (
    "If the game is postponed but begins within 48 hours of its "
    "originally scheduled start time, the market will remain open and "
    "resolve based on the official final result. If the game is not "
    "started within 48 hours, the market will resolve to a fair price.")


def kalshi_game_markets(away="New York Giants", home="Los Angeles Rams",
                        yes_away="New York G", yes_home="Los Angeles R",
                        event_date="Sep 21, 2026", event_suffix="NYGLAR",
                        away_code="NYG", home_code="LAR", wording="pro"):
    connector = ("Pro Football" if wording == "pro" else "professional football")
    def market(yes_team, suffix, yes_ask="0.4500"):
        return {
            "ticker": f"KXNFLGAME-26SEP21{event_suffix}-{suffix}",
            "event_ticker": f"KXNFLGAME-26SEP21{event_suffix}",
            "rules_primary": (f"If {yes_team} wins the {away} vs {home} "
                              f"{connector} game originally scheduled for "
                              f"{event_date}, then the market resolves to Yes."),
            "rules_secondary": _SECONDARY,
            "status": "active",
            "yes_bid_dollars": "0.4300", "yes_ask_dollars": yes_ask,
            "no_bid_dollars": "0.5500", "no_ask_dollars": "0.5700",
            "yes_ask_size_fp": "10.00",
        }
    return [market(yes_away, away_code), market(yes_home, home_code)]


def pm_game_entry(away_abbr="nyg", home_abbr="lar", away_name="New York Giants",
                  home_name="Los Angeles Rams", event_date="2026-09-21",
                  long_ask="0.4500", short_ask="0.5700"):
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    mkslug = f"aec-{slug}"

    def team(abbr, name):
        return {"abbreviation": abbr, "name": name, "safeName": name.split()[0],
                "league": "nfl"}

    return {
        "event": {"slug": slug, "startTime": f"{event_date}T22:00:00Z",
                  "closed": False, "period": ""},
        "moneyline": {
            "slug": mkslug, "sportsMarketType": "football_team_full_game_winner",
            "closed": False, "gameStartTime": f"{event_date}T22:00:00Z",
            "marketSides": [
                {"long": True, "description": away_name.split()[-1],
                 "team": team(away_abbr, away_name)},
                {"long": False, "description": home_name.split()[-1],
                 "team": team(home_abbr, home_name)},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.4300"},
    }


def test_kalshi_game_happy_path_pro_football_wording():
    game, reject = normalize_kalshi_event(kalshi_game_markets(wording="pro"))
    assert reject is None
    assert game.game_date == date(2026, 9, 21)
    assert len(game.sides) == 2


def test_kalshi_game_happy_path_professional_football_wording():
    # confirmed live: some games use "professional football" instead of
    # "Pro Football" - both must be accepted.
    game, reject = normalize_kalshi_event(kalshi_game_markets(wording="professional"))
    assert reject is None


def test_kalshi_game_ambiguous_city_resolves_via_disambiguating_letter():
    from bot.nfl_teams import resolve
    game, reject = normalize_kalshi_event(kalshi_game_markets())
    assert reject is None
    assert game.away == resolve("New York Giants")
    assert game.home == resolve("Los Angeles Rams")
    assert game.away != game.home


def test_kalshi_game_rejects_ticker_date_mismatch():
    markets = kalshi_game_markets()
    for m in markets:
        m["event_ticker"] = m["event_ticker"].replace("26SEP21", "26SEP22")
    game, reject = normalize_kalshi_event(markets)
    assert game is None
    assert "date" in reject.reason


def test_kalshi_game_rejects_bad_rules_text():
    markets = kalshi_game_markets()
    markets[0]["rules_primary"] = "some unrelated text"
    game, reject = normalize_kalshi_event(markets)
    assert game is None


def test_polymarket_game_happy_path():
    game, reject = normalize_polymarket_game(pm_game_entry())
    assert reject is None
    assert game.game_date == date(2026, 9, 21)


def test_polymarket_game_rejects_slug_abbreviation_mismatch():
    entry = pm_game_entry()
    entry["event"]["slug"] = entry["event"]["slug"].replace("nyg", "zzz")
    game, reject = normalize_polymarket_game(entry)
    assert game is None
    assert "abbreviation" in reject.reason


def test_kalshi_and_polymarket_game_agree_on_match_key():
    k_game, _ = normalize_kalshi_event(kalshi_game_markets())
    p_game, _ = normalize_polymarket_game(pm_game_entry())
    assert k_game.match_key == p_game.match_key


def test_ingest_combines_both_venues():
    result = ingest(kalshi_markets=kalshi_game_markets(),
                    polymarket_games=[pm_game_entry()])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --------------------------------------------------------------------------
# total (combined points) - NFL's own wording, not CFB's
# --------------------------------------------------------------------------

def kalshi_total_market(away="Detroit", home="Buffalo", line=72.5,
                        event_date="Sep 17, 2026", event_suffix="DETBUF"):
    return {
        "ticker": f"KXNFLTOTAL-26SEP17{event_suffix}-{int(line + 0.5)}",
        "event_ticker": f"KXNFLTOTAL-26SEP17{event_suffix}",
        "rules_primary": (f"If {away} and {home} collectively score more "
                          f"than {line} points in the {away} vs {home} Pro "
                          f"Football game originally scheduled for "
                          f"{event_date}, then the market resolves to Yes."),
        "rules_secondary": _SECONDARY,
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.4600", "yes_ask_dollars": "0.4800",
        "no_bid_dollars": "0.5000", "no_ask_dollars": "0.5300",
        "yes_ask_size_fp": "10.00",
    }


def pm_total_entry(away_abbr="det", home_abbr="buf", away_name="Detroit",
                   home_name="Buffalo", line=72.5, event_date="2026-09-17"):
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    mkslug = f"tsc-{slug}-total-{str(line).replace('.', 'pt')}"
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T16:00:00Z",
                  "closed": False, "period": "",
                  "teams": [{"abbreviation": away_abbr, "safeName": away_name},
                           {"abbreviation": home_abbr, "safeName": home_name}]},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_team_full_game_total",
            "closed": False, "gameStartTime": f"{event_date}T16:00:00Z",
            "line": line,
            "description": (f"This market will settle to Yes if {away_name} "
                            f"and {home_name} combine for over {line} points "
                            f"in the {away_name} vs {home_name} professional "
                            f"football game scheduled for Sep 17, 2026."),
            "marketSides": [
                {"long": True, "description": "Over", "team": None},
                {"long": False, "description": "Under", "team": None},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": "0.4800",
               "shortQuote": "0.5300", "bestBid": "0.4600"},
    }


def test_kalshi_total_happy_path():
    total, reject = normalize_kalshi_total(kalshi_total_market())
    assert reject is None
    assert total.line == 72.5


def test_kalshi_total_rejects_line_floor_strike_mismatch():
    mk = kalshi_total_market()
    mk["floor_strike"] = 60.5
    total, reject = normalize_kalshi_total(mk)
    assert total is None


def test_polymarket_total_happy_path():
    total, reject = normalize_polymarket_total(pm_total_entry())
    assert reject is None
    assert total.line == 72.5


def test_kalshi_and_polymarket_total_agree_on_match_key():
    k, _ = normalize_kalshi_total(kalshi_total_market())
    p, _ = normalize_polymarket_total(pm_total_entry())
    assert k.match_key == p.match_key


def test_total_rejects_ambiguous_bare_city_gracefully():
    # confirmed live: Kalshi sometimes drops the disambiguating letter in
    # the total family's vs-clause ("Dallas vs New York" instead of "...
    # New York G") even though the same real game's other markets keep
    # it. A bare "New York" is genuinely ambiguous and must be rejected,
    # not guessed.
    mk = kalshi_total_market(away="Dallas", home="New York",
                             event_suffix="DALNYG")
    total, reject = normalize_kalshi_total(mk)
    assert total is None
    assert "unresolved" in reject.reason


def test_two_different_lines_never_share_a_match_key():
    k1, _ = normalize_kalshi_total(kalshi_total_market(line=72.5))
    k2, _ = normalize_kalshi_total(kalshi_total_market(line=60.5))
    assert k1.match_key != k2.match_key


# --------------------------------------------------------------------------
# spread (points line) - simpler decode than CFB: full team names
# throughout, but the SAME pos/neg-reads-backwards gotcha
# --------------------------------------------------------------------------

def kalshi_spread_market(team="Detroit", away="Detroit", home="Buffalo",
                         line=7.5, event_date="Sep 17, 2026",
                         ticker_date="26SEP17", event_suffix="DETBUF"):
    return {
        "ticker": f"KXNFLSPREAD-{ticker_date}{event_suffix}-TEAM{int(line + 0.5)}",
        "event_ticker": f"KXNFLSPREAD-{ticker_date}{event_suffix}",
        "rules_primary": (f"If {team} wins by more than {line} points in "
                          f"the {away} vs {home} Pro Football game "
                          f"originally scheduled for {event_date}, then "
                          f"the market resolves to Yes."),
        "rules_secondary": _SECONDARY,
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.3800", "yes_ask_dollars": "0.4000",
        "no_bid_dollars": "0.5800", "no_ask_dollars": "0.6100",
        "yes_ask_size_fp": "10.00",
    }


def pm_spread_entry(away_abbr="chi", home_abbr="car", away_name="Chicago Bears",
                    home_name="Carolina Panthers", covering="home", line=16.5,
                    event_date="2026-09-13", long_ask="0.6200", short_ask="0.7300"):
    # 2026-10-09 "covers a +/-L" wording; the long side is always the away
    # team: away covering -> "neg" ("away covers -L"), home covering ->
    # "pos" ("away covers +L" == NOT "home wins by more than L").
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    sign = "-" if covering == "away" else "+"
    mkslug = f"asc-{slug}-{'neg' if sign == '-' else 'pos'}-{str(line).replace('.', 'pt')}"
    long_line = -line if sign == "-" else line
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T16:00:00Z",
                  "closed": False, "period": ""},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_team_full_game_spread",
            "closed": False, "gameStartTime": f"{event_date}T16:00:00Z",
            "line": long_line,
            "description": (f"This market will settle to Yes if "
                            f"{away_name} covers a {sign}{line} point spread "
                            f"in the {away_name} vs {home_name} professional "
                            f"football game scheduled for "
                            f"{_iso_to_text_date(event_date)}."),
            "marketSides": [
                {"long": True, "description": f"{long_line:+.2f}",
                 "team": {"abbreviation": away_abbr, "name": away_name}},
                {"long": False, "description": f"{-long_line:+.2f}",
                 "team": {"abbreviation": home_abbr, "name": home_name}},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.6000"},
    }


def test_kalshi_spread_happy_path():
    spread, reject = normalize_kalshi_spread(kalshi_spread_market())
    assert reject is None
    assert spread.line == 7.5


def test_polymarket_spread_covering_on_short_side():
    # anchor is "pos" on the LONG (away) side, but the description names
    # the HOME team - covers must decode to the SHORT physical side.
    entry = pm_spread_entry(covering="home")
    spread, reject = normalize_polymarket_spread(entry)
    assert reject is None
    assert spread.cover_is_long is False
    from bot.nfl_teams import resolve
    assert spread.team == resolve("Carolina Panthers")


def test_polymarket_spread_covering_on_long_side():
    entry = pm_spread_entry(covering="away")
    spread, reject = normalize_polymarket_spread(entry)
    assert reject is None
    assert spread.cover_is_long is True
    from bot.nfl_teams import resolve
    assert spread.team == resolve("Chicago Bears")


def test_polymarket_spread_rejects_when_team_matches_neither_side():
    entry = pm_spread_entry()
    entry["market"]["description"] = entry["market"]["description"].replace(
        "Yes if Chicago Bears", "Yes if Dallas Cowboys")
    spread, reject = normalize_polymarket_spread(entry)
    assert spread is None
    assert "not the long (Yes) side's team" in reject.reason


def test_kalshi_and_polymarket_spread_agree_on_match_key():
    k, _ = normalize_kalshi_spread(kalshi_spread_market(
        team="Carolina", away="Chicago", home="Carolina", line=16.5,
        event_date="Sep 13, 2026", ticker_date="26SEP13", event_suffix="CHICAR"))
    p, _ = normalize_polymarket_spread(pm_spread_entry(covering="home"))
    assert k.match_key == p.match_key


def test_two_different_teams_same_line_never_share_a_match_key():
    k_home, _ = normalize_kalshi_spread(kalshi_spread_market(
        team="Buffalo", away="Detroit", home="Buffalo"))
    k_away, _ = normalize_kalshi_spread(kalshi_spread_market(
        team="Detroit", away="Detroit", home="Buffalo"))
    assert k_home.match_key != k_away.match_key


# --------------------------------------------------------------------------
# team total (one team's own points)
# --------------------------------------------------------------------------

def kalshi_team_total_market(team="Kansas City", away="Denver", home="Kansas City",
                             line=7.5, event_date="Sep 14, 2026",
                             event_suffix="DENKC"):
    return {
        "ticker": f"KXNFLTEAMTOTAL-26SEP14{event_suffix}-KC{int(line + 0.5)}",
        "event_ticker": f"KXNFLTEAMTOTAL-26SEP14{event_suffix}",
        "rules_primary": (f"If {team} scores over {line} points in the "
                          f"{away} vs {home} Pro Football game originally "
                          f"scheduled for {event_date}, then the market "
                          f"resolves to Yes."),
        "rules_secondary": _SECONDARY,
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.4400", "yes_ask_dollars": "0.4700",
        "no_bid_dollars": "0.5200", "no_ask_dollars": "0.5500",
        "yes_ask_size_fp": "10.00",
    }


def pm_team_total_entry(away_abbr="den", home_abbr="kc", away_name="Denver",
                        home_name="Kansas City", team_side="home", line=7.5,
                        event_date="2026-09-14", long_ask="0.4700", short_ask="0.5500"):
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    subject_name = home_name if team_side == "home" else away_name
    subject_abbr = home_abbr if team_side == "home" else away_abbr
    mkslug = f"tsc-{slug}-tt-{subject_abbr}-{str(line).replace('.', 'pt')}"
    subject_team = {"abbreviation": subject_abbr, "name": subject_name}
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T16:00:00Z",
                  "closed": False, "period": "",
                  "teams": [{"abbreviation": away_abbr, "safeName": away_name},
                           {"abbreviation": home_abbr, "safeName": home_name}]},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_team_points_full_game_total",
            "closed": False, "gameStartTime": f"{event_date}T16:00:00Z",
            "line": line,
            "description": (f"Team Point Total settles Over if "
                            f"{subject_name} scores more than {line} points in "
                            f"the full game of the {away_name} vs {home_name} professional "
                            f"football game scheduled for Sep 14, 2026."),
            "marketSides": [
                {"long": True, "description": "Over", "team": subject_team},
                {"long": False, "description": "Under", "team": subject_team},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.4400"},
    }


def test_kalshi_team_total_happy_path():
    total, reject = normalize_kalshi_team_total(kalshi_team_total_market())
    assert reject is None
    assert total.line == 7.5


def test_polymarket_team_total_home_anchored():
    total, reject = normalize_polymarket_team_total(
        pm_team_total_entry(team_side="home"))
    assert reject is None
    from bot.nfl_teams import resolve
    assert total.team == resolve("Kansas City")


def test_polymarket_team_total_away_anchored():
    total, reject = normalize_polymarket_team_total(
        pm_team_total_entry(team_side="away"))
    assert reject is None
    from bot.nfl_teams import resolve
    assert total.team == resolve("Denver")


def test_kalshi_and_polymarket_team_total_agree_on_match_key():
    k, _ = normalize_kalshi_team_total(kalshi_team_total_market())
    p, _ = normalize_polymarket_team_total(pm_team_total_entry(team_side="home"))
    assert k.match_key == p.match_key


# --------------------------------------------------------------------------
# overtime — a SIMPLE yes/no proposition, no line at all (unlike CFB)
# --------------------------------------------------------------------------

def kalshi_overtime_market(away="Detroit", home="Buffalo",
                           event_date="Sep 17, 2026", event_suffix="DETBUF"):
    return {
        "ticker": f"KXNFLOT-26SEP17{event_suffix}-Y",
        "event_ticker": f"KXNFLOT-26SEP17{event_suffix}",
        "rules_primary": (f"If the {away} vs {home} Pro Football game "
                          f"originally scheduled for {event_date} goes to "
                          f"overtime, then the market resolves to Yes."),
        "rules_secondary": _SECONDARY,
        "floor_strike": None, "strike_type": None,
        "status": "active",
        "yes_bid_dollars": "0.1000", "yes_ask_dollars": "0.1200",
        "no_bid_dollars": "0.8700", "no_ask_dollars": "0.9000",
        "yes_ask_size_fp": "10.00",
    }


def pm_overtime_entry(away_abbr="det", home_abbr="buf", away_name="Detroit",
                      home_name="Buffalo", event_date="2026-09-17",
                      long_ask="0.1200", short_ask="0.9000"):
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    mkslug = f"astatc-{slug}-ot-0pt5"
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T16:00:00Z",
                  "closed": False, "period": "",
                  "teams": [{"abbreviation": away_abbr, "safeName": away_name},
                           {"abbreviation": home_abbr, "safeName": home_name}]},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_game_overtime",
            "closed": False, "gameStartTime": f"{event_date}T16:00:00Z",
            "line": 0.5,
            "description": (f"This market settles Yes if overtime "
                            f"is played in the {away_name} vs {home_name} "
                            f"professional football game scheduled for "
                            f"Sep 17, 2026."),
            "marketSides": [
                {"long": True, "description": "Yes", "team": None},
                {"long": False, "description": "No", "team": None},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.1000"},
    }


def test_kalshi_overtime_happy_path_has_no_line_field():
    ot, reject = normalize_kalshi_overtime(kalshi_overtime_market())
    assert reject is None
    assert not hasattr(ot, "line")  # unlike CFB's ladder shape


def test_polymarket_overtime_rejects_unexpected_line():
    entry = pm_overtime_entry()
    entry["market"]["line"] = 1.5  # confirmed live this is always 0.5
    ot, reject = normalize_polymarket_overtime(entry)
    assert ot is None
    assert "0.5" in reject.reason


def test_kalshi_and_polymarket_overtime_agree_on_match_key():
    k, _ = normalize_kalshi_overtime(kalshi_overtime_market())
    p, _ = normalize_polymarket_overtime(pm_overtime_entry())
    assert k.match_key == p.match_key


def test_ingest_overtimes_combines_both_venues():
    result = ingest_overtimes(kalshi_markets=[kalshi_overtime_market()],
                              polymarket_overtimes=[pm_overtime_entry()])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --------------------------------------------------------------------------
# combining ingest for the other families (smoke tests)
# --------------------------------------------------------------------------

def test_ingest_totals_combines_both_venues():
    result = ingest_totals(kalshi_markets=[kalshi_total_market()],
                           polymarket_totals=[pm_total_entry()])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


def test_ingest_spreads_combines_both_venues():
    k = kalshi_spread_market(team="Carolina", away="Chicago", home="Carolina",
                             line=16.5, event_suffix="CHICAR")
    result = ingest_spreads(kalshi_markets=[k],
                            polymarket_spreads=[pm_spread_entry(covering="home")])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


def test_ingest_team_totals_combines_both_venues():
    result = ingest_team_totals(
        kalshi_markets=[kalshi_team_total_market()],
        polymarket_team_totals=[pm_team_total_entry(team_side="home")])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --------------------------------------------------------------------------
# 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5).
# Winner is a THREE-outcome proposition (away/home/tie), confirmed live -
# same shape as MLB's F5 winner, for the same reason (a half ties far more
# often than a full game does). Spread/team total mirror the full-game
# families with "1st half of the"/"in the first half" inserted into the
# wording - confirmed live, not assumed identical.
# --------------------------------------------------------------------------

_1H_WINNER_SECONDARY = (
    "The following market refers to the team that scores the most points "
    "during the 1st Half. Only points scored during the 1st Half of play "
    "count towards this market. If both teams score the same amount of "
    "points during the half, all team strikes resolve to No and the Tie "
    "strike resolves to Yes.")

_1H_SECONDARY = (
    "Kalshi is not affiliated, associated, authorized, endorsed by, or in "
    "any way officially connected with the Governing League.")


def kalshi_1h_winner_market(yes="Kansas City", away="Denver", home="Kansas City",
                            event_date="Sep 14, 2026", ticker_date="26SEP14",
                            event_suffix="DENKC", suffix="KC"):
    return {
        "ticker": f"KXNFL1H-{ticker_date}{event_suffix}-{suffix}",
        "event_ticker": f"KXNFL1H-{ticker_date}{event_suffix}",
        "rules_primary": (f"If {yes} wins the 1st Half of the {away} vs "
                          f"{home} Pro Football game originally scheduled "
                          f"for {event_date}, then the market resolves to Yes."),
        "rules_secondary": _1H_WINNER_SECONDARY,
        "status": "active",
        "yes_bid_dollars": "0.4300", "yes_ask_dollars": "0.4500",
        "no_bid_dollars": "0.5300", "no_ask_dollars": "0.5600",
        "yes_ask_size_fp": "10.00",
    }


def pm_1h_winner_entry(away_abbr="den", home_abbr="kc", away_name="Denver",
                       home_name="Kansas City", outcome="home",
                       event_date="2026-09-14", long_ask="0.4500",
                       short_ask="0.5600"):
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    if outcome == "draw":
        suffix = "draw"
        side_team = None
    else:
        subject_abbr = home_abbr if outcome == "home" else away_abbr
        subject_name = home_name if outcome == "home" else away_name
        suffix = subject_abbr
        side_team = {"abbreviation": subject_abbr, "name": subject_name}
    mkslug = f"atc-{slug}-winner-1h-{suffix}"
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T20:00:00Z",
                  "closed": False, "period": "",
                  "teams": [{"abbreviation": away_abbr, "safeName": away_name},
                           {"abbreviation": home_abbr, "safeName": home_name}]},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_team_first_half_winner",
            "closed": False, "gameStartTime": f"{event_date}T20:00:00Z",
            "description": (f"This market will settle to the team that scores "
                            f"more points in the first half of the {away_name} vs {home_name} "
                            f"professional football game scheduled for "
                            f"{_iso_to_text_date(event_date)}. If both teams "
                            f"score the same number of points in the first "
                            f"half, the market will settle to Tie. If the "
                            f"game is delayed, postponed, or suspended and "
                            f"not rescheduled to a date within two days of "
                            f"the originally scheduled date, the market "
                            f"will settle to the last fair market price."),
            "marketSides": [
                {"long": True, "description": "Yes", "team": side_team},
                {"long": False, "description": "No", "team": side_team},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.4300"},
    }


def test_kalshi_1h_winner_team_happy_path():
    winner, reject = normalize_kalshi_first_half_winner(kalshi_1h_winner_market())
    assert reject is None
    assert winner.outcome == winner.home


def test_kalshi_1h_winner_tie_happy_path():
    winner, reject = normalize_kalshi_first_half_winner(
        kalshi_1h_winner_market(yes="neither team", suffix="TIE"))
    assert reject is None
    assert winner.outcome == FIRST_HALF_TIE


def test_polymarket_1h_winner_team_happy_path():
    winner, reject = normalize_polymarket_first_half_winner(
        pm_1h_winner_entry(outcome="home"))
    assert reject is None
    from bot.nfl_teams import resolve
    assert winner.outcome == resolve("Kansas City")


def test_polymarket_1h_winner_draw_happy_path():
    winner, reject = normalize_polymarket_first_half_winner(
        pm_1h_winner_entry(outcome="draw"))
    assert reject is None
    assert winner.outcome == FIRST_HALF_TIE


def test_polymarket_1h_winner_rejects_draw_slug_with_team_tag():
    # a market whose slug says "draw" but whose physical side still
    # carries a team tag would be a genuine identity mismatch - refuse
    # rather than guess.
    entry = pm_1h_winner_entry(outcome="draw")
    entry["market"]["marketSides"][0]["team"] = {"abbreviation": "kc", "name": "Kansas City"}
    winner, reject = normalize_polymarket_first_half_winner(entry)
    assert winner is None
    assert "draw" in reject.reason


def test_polymarket_1h_winner_rejects_team_slug_disagreeing_with_side_tag():
    # slug says "kc" but the physical side carries a different team - the
    # two independent signals disagree, must not silently trust either.
    entry = pm_1h_winner_entry(outcome="home")
    entry["market"]["marketSides"][0]["team"] = {"abbreviation": "den", "name": "Denver"}
    entry["market"]["marketSides"][1]["team"] = {"abbreviation": "den", "name": "Denver"}
    winner, reject = normalize_polymarket_first_half_winner(entry)
    assert winner is None
    assert "disagrees" in reject.reason


def test_kalshi_and_polymarket_1h_winner_agree_on_match_key_team():
    k, _ = normalize_kalshi_first_half_winner(kalshi_1h_winner_market())
    p, _ = normalize_polymarket_first_half_winner(pm_1h_winner_entry(outcome="home"))
    assert k.match_key == p.match_key


def test_kalshi_and_polymarket_1h_winner_agree_on_match_key_tie():
    k, _ = normalize_kalshi_first_half_winner(
        kalshi_1h_winner_market(yes="neither team", suffix="TIE"))
    p, _ = normalize_polymarket_first_half_winner(pm_1h_winner_entry(outcome="draw"))
    assert k.match_key == p.match_key


def test_1h_winner_team_and_tie_never_share_a_match_key():
    team, _ = normalize_kalshi_first_half_winner(kalshi_1h_winner_market())
    tie, _ = normalize_kalshi_first_half_winner(
        kalshi_1h_winner_market(yes="neither team", suffix="TIE"))
    assert team.match_key != tie.match_key


def test_ingest_first_half_winners_combines_both_venues():
    result = ingest_first_half_winners(
        kalshi_markets=[kalshi_1h_winner_market()],
        polymarket_winners=[pm_1h_winner_entry(outcome="home")])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --- 1st half spread -------------------------------------------------

def kalshi_1h_spread_market(team="Kansas City", away="Denver", home="Kansas City",
                            line=6.5, event_date="Sep 14, 2026",
                            ticker_date="26SEP14", event_suffix="DENKC"):
    return {
        "ticker": f"KXNFL1HSPREAD-{ticker_date}{event_suffix}-KC{int(line + 0.5)}",
        "event_ticker": f"KXNFL1HSPREAD-{ticker_date}{event_suffix}",
        "rules_primary": (f"If {team} wins by more than {line} points in "
                          f"the 1st half of the {away} vs {home} Pro "
                          f"Football game originally scheduled for "
                          f"{event_date}, then the market resolves to Yes."),
        "rules_secondary": _1H_SECONDARY,
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.4600", "yes_ask_dollars": "0.4900",
        "no_bid_dollars": "0.5100", "no_ask_dollars": "0.5400",
        "yes_ask_size_fp": "10.00",
    }


def pm_1h_spread_entry(away_abbr="den", home_abbr="kc", away_name="Denver",
                       home_name="Kansas City", covering="home", line=6.5,
                       event_date="2026-09-14", long_ask="0.4900",
                       short_ask="0.5400"):
    # 2026-10-09 "covers a +/-L" wording - same layout as pm_spread_entry.
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    sign = "-" if covering == "away" else "+"
    mkslug = f"asc-{slug}-1h-{'neg' if sign == '-' else 'pos'}-{str(line).replace('.', 'pt')}"
    long_line = -line if sign == "-" else line
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T20:00:00Z",
                  "closed": False, "period": ""},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_team_first_half_spread",
            "closed": False, "gameStartTime": f"{event_date}T20:00:00Z",
            "line": long_line,
            "description": (f"This market will settle to Yes if "
                            f"{away_name} covers a {sign}{line} point spread "
                            f"in the first half of "
                            f"the {away_name} vs {home_name} professional "
                            f"football game scheduled for "
                            f"{_iso_to_text_date(event_date)}. If the game "
                            f"is delayed, postponed, or suspended and not "
                            f"rescheduled to a date within two days of the "
                            f"originally scheduled date, the market will "
                            f"settle to the last fair market price."),
            "marketSides": [
                {"long": True, "description": f"{long_line:+.2f}",
                 "team": {"abbreviation": away_abbr, "name": away_name}},
                {"long": False, "description": f"{-long_line:+.2f}",
                 "team": {"abbreviation": home_abbr, "name": home_name}},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.4600"},
    }


def test_kalshi_1h_spread_happy_path():
    spread, reject = normalize_kalshi_first_half_spread(kalshi_1h_spread_market())
    assert reject is None
    assert spread.line == 6.5


def test_polymarket_1h_spread_covering_on_short_side():
    entry = pm_1h_spread_entry(covering="home")
    spread, reject = normalize_polymarket_first_half_spread(entry)
    assert reject is None
    assert spread.cover_is_long is False
    from bot.nfl_teams import resolve
    assert spread.team == resolve("Kansas City")


def test_polymarket_1h_spread_covering_on_long_side():
    entry = pm_1h_spread_entry(covering="away")
    spread, reject = normalize_polymarket_first_half_spread(entry)
    assert reject is None
    assert spread.cover_is_long is True
    from bot.nfl_teams import resolve
    assert spread.team == resolve("Denver")


def test_kalshi_and_polymarket_1h_spread_agree_on_match_key():
    k, _ = normalize_kalshi_first_half_spread(kalshi_1h_spread_market())
    p, _ = normalize_polymarket_first_half_spread(pm_1h_spread_entry(covering="home"))
    assert k.match_key == p.match_key


def test_two_different_teams_same_1h_spread_line_never_share_a_match_key():
    home, _ = normalize_kalshi_first_half_spread(kalshi_1h_spread_market(
        team="Kansas City", away="Denver", home="Kansas City"))
    away, _ = normalize_kalshi_first_half_spread(kalshi_1h_spread_market(
        team="Denver", away="Denver", home="Kansas City"))
    assert home.match_key != away.match_key


def test_ingest_first_half_spreads_combines_both_venues():
    result = ingest_first_half_spreads(
        kalshi_markets=[kalshi_1h_spread_market()],
        polymarket_spreads=[pm_1h_spread_entry(covering="home")])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --- 1st half team total ----------------------------------------------

def kalshi_1h_team_total_market(team="Kansas City", away="Denver", home="Kansas City",
                                line=10.5, event_date="Sep 14, 2026",
                                ticker_date="26SEP14", event_suffix="DENKC"):
    return {
        "ticker": f"KXNFL1HTEAMTOTAL-{ticker_date}{event_suffix}-KC{int(line + 0.5)}",
        "event_ticker": f"KXNFL1HTEAMTOTAL-{ticker_date}{event_suffix}",
        "rules_primary": (f"If {team} scores over {line} points in the "
                          f"1st half of the {away} vs {home} Pro Football "
                          f"game originally scheduled for {event_date}, "
                          f"then the market resolves to Yes."),
        "rules_secondary": _1H_SECONDARY,
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.4700", "yes_ask_dollars": "0.5000",
        "no_bid_dollars": "0.5000", "no_ask_dollars": "0.5300",
        "yes_ask_size_fp": "10.00",
    }


def pm_1h_team_total_entry(away_abbr="den", home_abbr="kc", away_name="Denver",
                           home_name="Kansas City", team_side="home", line=10.5,
                           event_date="2026-09-14", long_ask="0.5000",
                           short_ask="0.5300"):
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    subject_name = home_name if team_side == "home" else away_name
    subject_abbr = home_abbr if team_side == "home" else away_abbr
    mkslug = f"tsc-{slug}-tt1h-{subject_abbr}-{str(line).replace('.', 'pt')}"
    subject_team = {"abbreviation": subject_abbr, "name": subject_name}
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T20:00:00Z",
                  "closed": False, "period": "",
                  "teams": [{"abbreviation": away_abbr, "safeName": away_name},
                           {"abbreviation": home_abbr, "safeName": home_name}]},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_team_first_half_total",
            "closed": False, "gameStartTime": f"{event_date}T20:00:00Z",
            "line": line,
            "description": (f"Team 1st Half Point Total settles Over if "
                            f"{subject_name} scores more than {line} points in "
                            f"the first half of the {away_name} vs "
                            f"{home_name} professional football game "
                            f"scheduled for {_iso_to_text_date(event_date)}. "
                            f"If the game is delayed, postponed, or "
                            f"suspended and not rescheduled to a date "
                            f"within two days of the originally scheduled "
                            f"date, the market will settle to the last "
                            f"fair market price."),
            "marketSides": [
                {"long": True, "description": "Over", "team": subject_team},
                {"long": False, "description": "Under", "team": subject_team},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.4700"},
    }


def test_kalshi_1h_team_total_happy_path():
    total, reject = normalize_kalshi_first_half_team_total(
        kalshi_1h_team_total_market())
    assert reject is None
    assert total.line == 10.5


def test_polymarket_1h_team_total_home_anchored():
    total, reject = normalize_polymarket_first_half_team_total(
        pm_1h_team_total_entry(team_side="home"))
    assert reject is None
    from bot.nfl_teams import resolve
    assert total.team == resolve("Kansas City")


def test_polymarket_1h_team_total_away_anchored():
    total, reject = normalize_polymarket_first_half_team_total(
        pm_1h_team_total_entry(team_side="away"))
    assert reject is None
    from bot.nfl_teams import resolve
    assert total.team == resolve("Denver")


def test_kalshi_and_polymarket_1h_team_total_agree_on_match_key():
    k, _ = normalize_kalshi_first_half_team_total(kalshi_1h_team_total_market())
    p, _ = normalize_polymarket_first_half_team_total(
        pm_1h_team_total_entry(team_side="home"))
    assert k.match_key == p.match_key


def test_ingest_first_half_team_totals_combines_both_venues():
    result = ingest_first_half_team_totals(
        kalshi_markets=[kalshi_1h_team_total_market()],
        polymarket_team_totals=[pm_1h_team_total_entry(team_side="home")])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --- 1st half combined total --------------------------------------------
# Added after the original 1st-half build wrongly concluded Kalshi's
# combined KXNFL1HTOTAL had no Polymarket US counterpart - re-checking
# live data with more games populated showed `football_game_first_half_
# total` IS the genuine combined type (both marketSides team=None),
# distinct from the team-scoped `football_team_first_half_total` above.

def kalshi_1h_total_market(away="Denver", home="Kansas City", line=16.5,
                           event_date="Sep 14, 2026", ticker_date="26SEP14",
                           event_suffix="DENKC"):
    return {
        "ticker": f"KXNFL1HTOTAL-{ticker_date}{event_suffix}-{int(line + 0.5)}",
        "event_ticker": f"KXNFL1HTOTAL-{ticker_date}{event_suffix}",
        "rules_primary": (f"If {away} and {home} collectively score more "
                          f"than {line} points in the 1st half of the "
                          f"{away} vs {home} Pro Football game originally "
                          f"scheduled for {event_date}, then the market "
                          f"resolves to Yes."),
        "rules_secondary": _1H_SECONDARY,
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.4500", "yes_ask_dollars": "0.4800",
        "no_bid_dollars": "0.5200", "no_ask_dollars": "0.5500",
        "yes_ask_size_fp": "10.00",
    }


def pm_1h_total_entry(away_abbr="den", home_abbr="kc", away_name="Denver",
                      home_name="Kansas City", line=16.5,
                      event_date="2026-09-14", long_ask="0.4800",
                      short_ask="0.5500"):
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    mkslug = f"tsc-{slug}-1h-{str(line).replace('.', 'pt')}"
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T20:00:00Z",
                  "closed": False, "period": "",
                  "teams": [{"abbreviation": away_abbr, "safeName": away_name},
                           {"abbreviation": home_abbr, "safeName": home_name}]},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_game_first_half_total",
            "closed": False, "gameStartTime": f"{event_date}T20:00:00Z",
            "line": line,
            "description": (f"This market will settle to Yes if "
                            f"{away_name} and {home_name} combine for over "
                            f"{line} points in the first half of the "
                            f"{away_name} vs {home_name} professional "
                            f"football game scheduled for "
                            f"{_iso_to_text_date(event_date)}. If the game "
                            f"is delayed, postponed, or suspended and not "
                            f"rescheduled to a date within two days of the "
                            f"originally scheduled date, the market will "
                            f"settle to the last fair market price."),
            "marketSides": [
                {"long": True, "description": "Over", "team": None},
                {"long": False, "description": "Under", "team": None},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.4500"},
    }


def test_kalshi_1h_total_happy_path():
    total, reject = normalize_kalshi_first_half_total(kalshi_1h_total_market())
    assert reject is None
    assert total.line == 16.5


def test_polymarket_1h_total_happy_path():
    total, reject = normalize_polymarket_first_half_total(pm_1h_total_entry())
    assert reject is None
    assert total.line == 16.5


def test_kalshi_and_polymarket_1h_total_agree_on_match_key():
    k, _ = normalize_kalshi_first_half_total(kalshi_1h_total_market())
    p, _ = normalize_polymarket_first_half_total(pm_1h_total_entry())
    assert k.match_key == p.match_key


def test_1h_total_and_1h_team_total_never_share_a_match_key():
    # the combined total and a team-scoped total on the same game/line
    # must never collide, even though both are "1st half ... total".
    combined, _ = normalize_kalshi_first_half_total(kalshi_1h_total_market(line=16.5))
    team, _ = normalize_kalshi_first_half_team_total(
        kalshi_1h_team_total_market(line=16.5))
    assert combined.match_key != team.match_key


def test_ingest_first_half_totals_combines_both_venues():
    result = ingest_first_half_totals(
        kalshi_markets=[kalshi_1h_total_market()],
        polymarket_totals=[pm_1h_total_entry()])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


def test_kalshi_team_total_no_side_trades_the_no_contract():
    # 2026-11-29: the "no" side said kalshi_side="yes" - a real +EV order would have bought the Over
    total, _ = normalize_kalshi_team_total(kalshi_team_total_market())
    assert total.sides["yes"].kalshi_side == "yes" and total.sides["no"].kalshi_side == "no"
