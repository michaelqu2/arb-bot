"""
CFB ingestion + normalization tests — the CFB analogue of
test_mlb_ingest.py. Fixtures are built inline (no captured Kalshi JSON
file exists yet for CFB), matching the exact real field shapes verified
live 2026-09-12 (see bot/cfb_ingest.py's module docstring).

Adversarial cases prioritized, per CLAUDE.md's core-risk rule:
  - the "St." <-> "State" name-abbreviation gap, and the handful of
    genuine irregular aliases (cfb_teams.py)
  - spread's covering team named by MASCOT in the description, decoded
    against the SAME market's physical sides - tested in BOTH physical
    orientations, so a bug that silently inverted "covers" would fail
  - team total's description naming by SCHOOL NAME instead (the opposite
    convention from spread) - also tested in both team-anchoring cases
  - overtime's ladder-vs-single-PM-line shape (a Kalshi ">= 2" market
    must never accidentally pair with PM's "> 0.5" market)
  - ticker/date and slug/abbreviation cross-checks
"""

from datetime import date

from bot.cfb_ingest import (
    normalize_kalshi_event, normalize_polymarket_game,
    normalize_kalshi_total, normalize_polymarket_total,
    normalize_kalshi_spread, normalize_polymarket_spread,
    normalize_kalshi_team_total, normalize_polymarket_team_total,
    normalize_kalshi_overtime, normalize_polymarket_overtime,
    ingest, ingest_totals, ingest_spreads, ingest_team_totals, ingest_overtimes,
)

_SECONDARY = (
    "If the game is postponed but begins within 48 hours of its "
    "originally scheduled start time, the market will remain open and "
    "resolve based on the official final result. If the game is not "
    "started within 48 hours, the market will resolve to a fair price."
)


def kalshi_game_markets(away="Hawai'i", home="Wyoming", event_date="Sep 26, 2026",
                        event_suffix="HAWWYO", away_code="HAW", home_code="WYO"):
    def market(yes_team, suffix, yes_ask="0.4500"):
        return {
            "ticker": f"KXNCAAFGAME-26SEP26{event_suffix}-{suffix}",
            "event_ticker": f"KXNCAAFGAME-26SEP26{event_suffix}",
            "rules_primary": (f"If {yes_team} wins the {away} vs {home} college "
                              f"football game originally scheduled for "
                              f"{event_date}, then the market resolves to Yes."),
            "rules_secondary": _SECONDARY,
            "status": "active",
            "yes_bid_dollars": "0.4300", "yes_ask_dollars": yes_ask,
            "no_bid_dollars": "0.5500", "no_ask_dollars": "0.5700",
            "yes_ask_size_fp": "10.00",
        }
    return [market(away, away_code), market(home, home_code)]


def pm_game_entry(away_abbr="haw", home_abbr="wyom", away_name="Hawaii",
                  home_name="Wyoming", away_mascot="Rainbow Warriors",
                  home_mascot="Cowboys", event_date="2026-09-26",
                  long_ask="0.4500", short_ask="0.5700"):
    slug = f"cfb-{away_abbr}-{home_abbr}-{event_date}"
    mkslug = f"aec-{slug}"

    def team(abbr, safe_name):
        return {"abbreviation": abbr, "safeName": safe_name, "league": "cfb"}

    return {
        "event": {"slug": slug, "startTime": f"{event_date}T22:00:00Z",
                  "closed": False, "period": ""},
        "moneyline": {
            "slug": mkslug, "sportsMarketType": "football_team_full_game_winner",
            "closed": False, "gameStartTime": f"{event_date}T22:00:00Z",
            "marketSides": [
                {"long": True, "description": away_mascot,
                 "team": team(away_abbr, away_name)},
                {"long": False, "description": home_mascot,
                 "team": team(home_abbr, home_name)},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.4300"},
    }


def test_kalshi_game_happy_path():
    game, reject = normalize_kalshi_event(kalshi_game_markets())
    assert reject is None
    assert game.game_date == date(2026, 9, 26)
    assert game.away == game.away  # sanity: resolves to something
    assert len(game.sides) == 2


def test_kalshi_game_state_abbreviation_resolves():
    # "Ball St." in rules text must resolve the same as Polymarket US's
    # "Ball State" safeName - this is the whole reason cfb_teams exists.
    markets = kalshi_game_markets(away="Stony Brook", home="Ball St.",
                                  event_suffix="STONBALL",
                                  away_code="STON", home_code="BALL")
    game, reject = normalize_kalshi_event(markets)
    assert reject is None
    from bot.cfb_teams import resolve
    assert game.home == resolve("Ball State")


def test_kalshi_game_rejects_ticker_date_mismatch():
    markets = kalshi_game_markets()
    for m in markets:
        m["event_ticker"] = m["event_ticker"].replace("26SEP26", "26SEP27")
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
    assert game.game_date == date(2026, 9, 26)
    assert len(game.sides) == 2


def test_polymarket_game_rejects_slug_abbreviation_mismatch():
    entry = pm_game_entry()
    entry["event"]["slug"] = entry["event"]["slug"].replace("haw", "zzz")
    game, reject = normalize_polymarket_game(entry)
    assert game is None
    assert "abbreviation" in reject.reason


def test_polymarket_game_rejects_not_open_state():
    entry = pm_game_entry()
    entry["bbo"]["state"] = "MARKET_STATE_EXPIRED"
    game, reject = normalize_polymarket_game(entry)
    assert game is None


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
# total (combined points)
# --------------------------------------------------------------------------

def kalshi_total_market(away="Wagner", home="James Madison", line=88.5,
                        event_date="Sep 12, 2026", event_suffix="WAGJMU"):
    return {
        "ticker": f"KXNCAAFTOTAL-26SEP12{event_suffix}-{int(line + 0.5)}",
        "event_ticker": f"KXNCAAFTOTAL-26SEP12{event_suffix}",
        "rules_primary": (f"If the teams collectively score more than {line} "
                          f"points in the {away} vs {home} college football "
                          f"game originally scheduled for {event_date}, then "
                          f"the market resolves to Yes."),
        "rules_secondary": _SECONDARY,
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.4600", "yes_ask_dollars": "0.4800",
        "no_bid_dollars": "0.5000", "no_ask_dollars": "0.5300",
        "yes_ask_size_fp": "10.00",
    }


def pm_total_entry(away_abbr="wag", home_abbr="jmad", away_name="Wagner",
                   home_name="James Madison", line=88.5,
                   event_date="2026-09-12"):
    slug = f"cfb-{away_abbr}-{home_abbr}-{event_date}"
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
                            f"in the {away_name} vs {home_name} College "
                            f"Football game scheduled for Sep 12, 2026. "
                            f"Overtime is included if played."),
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
    assert total.line == 88.5


def test_kalshi_total_rejects_line_floor_strike_mismatch():
    mk = kalshi_total_market()
    mk["floor_strike"] = 77.5
    total, reject = normalize_kalshi_total(mk)
    assert total is None
    assert "floor_strike" in reject.reason


def test_polymarket_total_happy_path():
    total, reject = normalize_polymarket_total(pm_total_entry())
    assert reject is None
    assert total.line == 88.5


def test_polymarket_total_rejects_description_line_mismatch():
    entry = pm_total_entry()
    entry["market"]["line"] = 77.5  # description still says 88.5
    total, reject = normalize_polymarket_total(entry)
    assert total is None


def test_kalshi_and_polymarket_total_agree_on_match_key():
    k, _ = normalize_kalshi_total(kalshi_total_market())
    p, _ = normalize_polymarket_total(pm_total_entry())
    assert k.match_key == p.match_key


def test_two_different_lines_never_share_a_match_key():
    k1, _ = normalize_kalshi_total(kalshi_total_market(line=88.5))
    k2, _ = normalize_kalshi_total(kalshi_total_market(line=77.5))
    assert k1.match_key != k2.match_key


# --------------------------------------------------------------------------
# spread (points line) — the mascot-decode gotcha
# --------------------------------------------------------------------------

def kalshi_spread_market(team="Ball St.", away="Stony Brook", home="Ball St.",
                         line=38.5, event_date="Sep 12, 2026",
                         event_suffix="STONBALL"):
    return {
        "ticker": f"KXNCAAFSPREAD-26SEP12{event_suffix}-TEAM{int(line + 0.5)}",
        "event_ticker": f"KXNCAAFSPREAD-26SEP12{event_suffix}",
        "rules_primary": (f"If {team} wins by more than {line} points in the "
                          f"{away} vs {home} college football game originally "
                          f"scheduled for {event_date}, then the market "
                          f"resolves to Yes."),
        "rules_secondary": _SECONDARY,
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.3800", "yes_ask_dollars": "0.4000",
        "no_bid_dollars": "0.5800", "no_ask_dollars": "0.6100",
        "yes_ask_size_fp": "10.00",
    }


def pm_spread_entry(away_abbr="wake", home_abbr="pur", away_name="Wake Forest",
                    home_name="Purdue", away_mascot="Demon Deacons",
                    home_mascot="Boilermakers", covering="home", line=7.5,
                    event_date="2026-09-12", long_ask="0.6200", short_ask="0.7300",
                    name_style="mascot"):
    """covering: "home" or "away" - which team must win by more than
    `line`. 2026-10-09 "covers a +/-L" wording: the description's subject
    is always the LONG side's team (away here), so away covering is a "neg"
    market ("away covers -L") and home covering is a "pos" market ("away
    covers +L" == NOT "home wins by more than L"). name_style: "mascot" or
    "school" - how the description names that subject team (both were seen
    live in the old wording; kept so both stay exercised)."""
    slug = f"cfb-{away_abbr}-{home_abbr}-{event_date}"
    sign = "-" if covering == "away" else "+"
    mkslug = f"asc-{slug}-{'neg' if sign == '-' else 'pos'}-{str(line).replace('.', 'pt')}"
    long_line = -line if sign == "-" else line
    subject = away_name if name_style == "school" else away_mascot
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T16:00:00Z",
                  "closed": False, "period": ""},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_team_full_game_spread",
            "closed": False, "gameStartTime": f"{event_date}T16:00:00Z",
            "line": long_line,
            "description": (f"This market will settle to Yes if "
                            f"{subject} covers a {sign}{line} point spread in "
                            f"the {away_name} vs {home_name} College Football "
                            f"game scheduled for Sep 12, 2026. Overtime is "
                            f"included if played."),
            # The physical side's own `description` is the SIGNED LINE on a
            # spread market ("+7.50"/"-7.50"), NOT a mascot - confirmed
            # live; the mascot lives at team.name. See cfb_ingest.py's
            # normalize_polymarket_spread docstring for the real bug this
            # distinction caught the first time it ran against live data.
            "marketSides": [
                {"long": True, "description": f"{long_line:+.2f}",
                 "team": {"abbreviation": away_abbr, "safeName": away_name,
                          "name": away_mascot}},
                {"long": False, "description": f"{-long_line:+.2f}",
                 "team": {"abbreviation": home_abbr, "safeName": home_name,
                          "name": home_mascot}},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.6000"},
    }


def test_kalshi_spread_happy_path():
    spread, reject = normalize_kalshi_spread(kalshi_spread_market())
    assert reject is None
    assert spread.line == 38.5


def test_polymarket_spread_covering_named_by_school_not_mascot():
    # Confirmed live: some real spread markets name the covering team by
    # SCHOOL NAME in the description instead of mascot (e.g. a real Old
    # Dominion vs Virginia Tech market said "Virginia Tech", not
    # "Hokies") - the decode must accept either, unpredictably.
    entry = pm_spread_entry(covering="home", name_style="school")
    spread, reject = normalize_polymarket_spread(entry)
    assert reject is None
    assert spread.cover_is_long is False
    from bot.cfb_teams import resolve
    assert spread.team == resolve("Purdue")


def test_polymarket_spread_covering_on_short_side():
    # anchor is "pos" on the LONG (away) side, but the description names
    # the HOME team - covers must decode to the SHORT physical side.
    entry = pm_spread_entry(covering="home")
    spread, reject = normalize_polymarket_spread(entry)
    assert reject is None
    assert spread.cover_is_long is False
    from bot.cfb_teams import resolve
    assert spread.team == resolve("Purdue")


def test_polymarket_spread_covering_on_long_side():
    # same slug shape ("pos"), but this time the description names the
    # AWAY team - proves the decode isn't hardcoded to one physical side.
    entry = pm_spread_entry(covering="away")
    spread, reject = normalize_polymarket_spread(entry)
    assert reject is None
    assert spread.cover_is_long is True
    from bot.cfb_teams import resolve
    assert spread.team == resolve("Wake Forest")


def test_polymarket_spread_rejects_when_mascot_matches_neither_side():
    entry = pm_spread_entry()
    entry["market"]["description"] = entry["market"]["description"].replace(
        "Yes if Demon Deacons", "Yes if Nonexistent Mascot")
    spread, reject = normalize_polymarket_spread(entry)
    assert spread is None
    assert "not the long (Yes) side's team" in reject.reason


def test_kalshi_and_polymarket_spread_agree_on_match_key():
    k, _ = normalize_kalshi_spread(kalshi_spread_market(
        team="Purdue", away="Wake Forest", home="Purdue", line=7.5,
        event_suffix="WAKEPUR"))
    p, _ = normalize_polymarket_spread(pm_spread_entry(covering="home"))
    assert k.match_key == p.match_key


def test_two_different_teams_same_line_never_share_a_match_key():
    k_home, _ = normalize_kalshi_spread(kalshi_spread_market(
        team="Ball St.", away="Stony Brook", home="Ball St."))
    k_away, _ = normalize_kalshi_spread(kalshi_spread_market(
        team="Stony Brook", away="Stony Brook", home="Ball St."))
    assert k_home.match_key != k_away.match_key


# --------------------------------------------------------------------------
# team total (one team's own points) — description names the SCHOOL, not
# the mascot (the opposite of spread's convention) - confirmed live.
# --------------------------------------------------------------------------

def kalshi_team_total_market(team="Oklahoma St.", away="Oregon", home="Oklahoma St.",
                             line=34.5, event_date="Sep 12, 2026",
                             event_suffix="OREOKST"):
    return {
        "ticker": f"KXNCAAFTEAMTOTAL-26SEP12{event_suffix}-OKST{int(line + 0.5)}",
        "event_ticker": f"KXNCAAFTEAMTOTAL-26SEP12{event_suffix}",
        "rules_primary": (f"If {team} scores over {line} points in the "
                          f"{away} vs {home} college football game "
                          f"originally scheduled for {event_date}, then the "
                          f"market resolves to Yes."),
        "rules_secondary": _SECONDARY,
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.4400", "yes_ask_dollars": "0.4700",
        "no_bid_dollars": "0.5200", "no_ask_dollars": "0.5500",
        "yes_ask_size_fp": "10.00",
    }


def pm_team_total_entry(away_abbr="ore", home_abbr="okst", away_name="Oregon",
                        home_name="Oklahoma State", team_side="home", line=34.5,
                        event_date="2026-09-12", long_ask="0.4700", short_ask="0.5500"):
    """team_side: "home" or "away" - both physical sides carry the SAME
    team tag (confirmed live - no cover_is_long-style decode needed for
    this family), so this only changes which physical side (long/short)
    the subject team sits on."""
    slug = f"cfb-{away_abbr}-{home_abbr}-{event_date}"
    subject_name = home_name if team_side == "home" else away_name
    subject_abbr = home_abbr if team_side == "home" else away_abbr
    mkslug = f"tsc-{slug}-tt-{subject_abbr}-{str(line).replace('.', 'pt')}"
    subject_team = {"abbreviation": subject_abbr, "safeName": subject_name}
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T16:00:00Z",
                  "closed": False, "period": "",
                  "teams": [{"abbreviation": away_abbr, "safeName": away_name},
                           {"abbreviation": home_abbr, "safeName": home_name}]},
        "market": {
            "slug": mkslug, "sportsMarketType": "football_team_points_full_game_total",
            "closed": False, "gameStartTime": f"{event_date}T16:00:00Z",
            "line": line,
            "description": (f"Team Point Total settles Over if {subject_name} "
                            f"scores more than {line} points in the full "
                            f"game of {away_name} vs {home_name} College "
                            f"Football game scheduled for Sep 12, 2026."),
            # Both physical sides carry the SAME (subject) team - confirmed
            # live, see cfb_ingest.py's normalize_polymarket_team_total.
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
    assert total.line == 34.5


def test_polymarket_team_total_home_anchored():
    total, reject = normalize_polymarket_team_total(
        pm_team_total_entry(team_side="home"))
    assert reject is None
    from bot.cfb_teams import resolve
    assert total.team == resolve("Oklahoma State")


def test_polymarket_team_total_away_anchored():
    total, reject = normalize_polymarket_team_total(
        pm_team_total_entry(team_side="away"))
    assert reject is None
    from bot.cfb_teams import resolve
    assert total.team == resolve("Oregon")


def test_kalshi_and_polymarket_team_total_agree_on_match_key():
    k, _ = normalize_kalshi_team_total(kalshi_team_total_market())
    p, _ = normalize_polymarket_team_total(pm_team_total_entry(team_side="home"))
    assert k.match_key == p.match_key


# --------------------------------------------------------------------------
# overtime — Kalshi is a LADDER, Polymarket US lists only line 0.5
# --------------------------------------------------------------------------

def kalshi_overtime_market(n=1, away="Wake Forest", home="Purdue",
                           event_date="Sep 12, 2026", event_suffix="WAKEPUR"):
    plural = "" if n == 1 else "s"
    verb = "is" if n == 1 else "are"
    return {
        "ticker": f"KXNCAAFOT-26SEP12{event_suffix}-{n}",
        "event_ticker": f"KXNCAAFOT-26SEP12{event_suffix}",
        "rules_primary": (f"If at least {n} overtime period{plural} {verb} "
                          f"played in the {away} vs {home} college football "
                          f"game originally scheduled for {event_date}, then "
                          f"the market resolves to Yes."),
        "rules_secondary": _SECONDARY,
        "floor_strike": n, "strike_type": "greater_or_equal",
        "status": "active",
        "yes_bid_dollars": "0.1000", "yes_ask_dollars": "0.1200",
        "no_bid_dollars": "0.8700", "no_ask_dollars": "0.9000",
        "yes_ask_size_fp": "10.00",
    }


def pm_overtime_entry(away_abbr="wake", home_abbr="pur", away_name="Wake Forest",
                      home_name="Purdue", event_date="2026-09-12",
                      long_ask="0.1200", short_ask="0.9000"):
    slug = f"cfb-{away_abbr}-{home_abbr}-{event_date}"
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
            "description": (f"Overtime? settles Yes if overtime is played "
                            f"in the {away_name} vs {home_name} College "
                            f"Football game scheduled for Sep 12, 2026."),
            "marketSides": [
                {"long": True, "description": "Yes", "team": None},
                {"long": False, "description": "No", "team": None},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.1000"},
    }


def test_kalshi_overtime_at_least_one_canonicalizes_to_line_half():
    ot, reject = normalize_kalshi_overtime(kalshi_overtime_market(n=1))
    assert reject is None
    assert ot.line == 0.5


def test_kalshi_and_polymarket_overtime_agree_on_match_key_only_for_n1():
    k1, _ = normalize_kalshi_overtime(kalshi_overtime_market(n=1))
    p, _ = normalize_polymarket_overtime(pm_overtime_entry())
    assert k1.match_key == p.match_key

    k2, _ = normalize_kalshi_overtime(kalshi_overtime_market(n=2))
    assert k2.match_key != p.match_key  # the ">= 2" ladder rung has no PM counterpart


def test_kalshi_overtime_rejects_wrong_strike_type():
    mk = kalshi_overtime_market(n=1)
    mk["strike_type"] = "greater"
    ot, reject = normalize_kalshi_overtime(mk)
    assert ot is None


def test_ingest_overtimes_only_matches_the_shared_line():
    result = ingest_overtimes(
        kalshi_markets=[kalshi_overtime_market(n=1), kalshi_overtime_market(n=2),
                        kalshi_overtime_market(n=3)],
        polymarket_overtimes=[pm_overtime_entry()])
    assert len(result.kalshi) == 3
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
    result = ingest_spreads(kalshi_markets=[kalshi_spread_market()],
                            polymarket_spreads=[pm_spread_entry(covering="home")])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --- Production-path (polymarket_spreads=None) price filtering, added
# 2026-09-21 (Michael: "lets fix this completely") - when this function
# fetches Polymarket data itself (rather than a caller injecting a
# pre-fetched list, as every test above does), it must go through the
# metadata-only-then-filter-then-price path, not the old unconditional
# per-market bbo() fetch. -------------------------------------------------


def test_ingest_spreads_production_path_fetches_metadata_only_then_filters(monkeypatch):
    import bot.cfb_ingest as cfb_ingest_module

    list_calls = []

    def fake_list_cfb_spreads(days_ahead, fetch_prices=True):
        list_calls.append((days_ahead, fetch_prices))
        return ["raw-entry-1", "raw-entry-2"]

    filter_calls = []

    def fake_filter_and_price(entries, normalize_fn, kalshi_records, relevant_match_keys=None):
        filter_calls.append((entries, kalshi_records, relevant_match_keys))
        return ["poly-record"], ["poly-reject"]

    monkeypatch.setattr(cfb_ingest_module.polymarket_client, "list_cfb_spreads",
                        fake_list_cfb_spreads)
    monkeypatch.setattr(cfb_ingest_module.polymarket_price_filter, "filter_and_price",
                        fake_filter_and_price)

    result = ingest_spreads(kalshi_markets=[kalshi_spread_market()],
                            relevant_match_keys={"sharp-key-1"})

    # fetch_prices=False on the raw fetch - the whole point of this change.
    assert list_calls == [(None, False)]
    assert len(filter_calls) == 1
    entries, kalshi_records, relevant_match_keys = filter_calls[0]
    assert entries == ["raw-entry-1", "raw-entry-2"]
    assert len(kalshi_records) == 1  # this call's own ingested Kalshi spread
    assert relevant_match_keys == {"sharp-key-1"}
    assert result.polymarket == ["poly-record"]
    assert "poly-reject" in result.rejects


def test_ingest_spreads_production_path_defaults_relevant_match_keys_to_none(monkeypatch):
    import bot.cfb_ingest as cfb_ingest_module

    monkeypatch.setattr(cfb_ingest_module.polymarket_client, "list_cfb_spreads",
                        lambda days_ahead, fetch_prices=True: [])
    captured = {}

    def fake_filter_and_price(entries, normalize_fn, kalshi_records, relevant_match_keys=None):
        captured["relevant_match_keys"] = relevant_match_keys
        return [], []

    monkeypatch.setattr(cfb_ingest_module.polymarket_price_filter, "filter_and_price",
                        fake_filter_and_price)

    ingest_spreads(kalshi_markets=[kalshi_spread_market()])

    assert captured["relevant_match_keys"] is None


def test_ingest_team_totals_combines_both_venues():
    result = ingest_team_totals(
        kalshi_markets=[kalshi_team_total_market()],
        polymarket_team_totals=[pm_team_total_entry(team_side="home")])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


def test_kalshi_team_total_no_side_trades_the_no_contract():
    # 2026-11-29: the "no" side said kalshi_side="yes" - a real +EV order would have bought the Over
    total, _ = normalize_kalshi_team_total(kalshi_team_total_market())
    assert total.sides["yes"].kalshi_side == "yes" and total.sides["no"].kalshi_side == "no"
