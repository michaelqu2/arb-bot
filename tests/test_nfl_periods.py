"""
NFL period market tests — 1st/2nd/3rd/4th Quarter and 2nd Half (see
bot/nfl_periods.py). The module itself is parametrized across five
periods sharing one code path, so most tests here are parametrized the
same way (pytest.mark.parametrize over every period) rather than picking
one representative period - a per-period wording regression (e.g. the
"(excluding overtime)" clause silently missing for 4Q/2H, or present
where it shouldn't be) would otherwise only be caught by accident.

Adversarial cases prioritized, per CLAUDE.md's core-risk rule:
  - cross-venue match_key agreement for every period x shape
  - the team-outcome vs tie-outcome collision case (same as 1st Half)
  - both spread cover_is_long orientations (same pos/neg gotcha as every
    other NFL spread family)
  - the "(excluding overtime)" resolution check actually fires when
    that clause goes missing, for 4Q/2H only - and is simply absent
    (not required) for 1Q/2Q/3Q
"""

from datetime import date

import pytest

from bot.nfl_periods import (
    PERIODS, TIE,
    normalize_kalshi_period_winner, normalize_polymarket_period_winner,
    normalize_kalshi_period_spread, normalize_polymarket_period_spread,
    normalize_kalshi_period_total, normalize_polymarket_period_total,
    ingest_period_winners, ingest_period_spreads, ingest_period_totals,
    match_period_winners, match_period_spreads, match_period_totals,
    period_winner_resolution_mismatch_flags,
    period_spread_resolution_mismatch_flags,
    period_total_resolution_mismatch_flags,
    check_matched_period_winner, best_period_winner_combo,
    check_matched_period_spread, best_period_spread_combo,
    check_matched_period_total, best_period_total_combo,
)

ALL_PERIODS = list(PERIODS.keys())
OT_EXCLUDED_PERIODS = [p for p in PERIODS if PERIODS[p]["overtime_excluded"]]
OT_UNAFFECTED_PERIODS = [p for p in PERIODS if not PERIODS[p]["overtime_excluded"]]


def _iso_to_text_date(iso_date: str) -> str:
    d = date.fromisoformat(iso_date)
    return d.strftime("%b ") + str(d.day) + d.strftime(", %Y")


def kalshi_winner_market(period, yes="Kansas City", away="Denver", home="Kansas City",
                         event_date="Sep 14, 2026", ticker_date="26SEP14",
                         event_suffix="DENKC", suffix="KC"):
    meta = PERIODS[period]
    phrase = meta["kalshi_phrase"]
    ot_clause = " (excluding overtime)" if meta["overtime_excluded"] else ""
    secondary = (
        f"The following market refers to the team that scores the most points "
        f"during the {phrase}{ot_clause}. Only points scored during the "
        f"{phrase}{ot_clause} of play count towards this market. If both teams "
        f"score the same amount of points during the period, all team strikes "
        f"resolve to No and the Tie strike resolves to Yes.")
    return {
        "ticker": f"{meta['kalshi_winner_ticker']}-{ticker_date}{event_suffix}-{suffix}",
        "event_ticker": f"{meta['kalshi_winner_ticker']}-{ticker_date}{event_suffix}",
        "rules_primary": (f"If {yes} wins the {phrase}{ot_clause} of the {away} "
                          f"vs {home} Pro Football game originally scheduled for "
                          f"{event_date}, then the market resolves to Yes."),
        "rules_secondary": secondary,
        "status": "active",
        "yes_bid_dollars": "0.4300", "yes_ask_dollars": "0.4500",
        "no_bid_dollars": "0.5300", "no_ask_dollars": "0.5600",
        "yes_ask_size_fp": "10.00",
    }


def pm_winner_entry(period, away_abbr="den", home_abbr="kc", away_name="Denver",
                    home_name="Kansas City", outcome="home", event_date="2026-09-14",
                    long_ask="0.4500", short_ask="0.5600"):
    meta = PERIODS[period]
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    if outcome == "draw":
        suffix = "draw"
        side_team = None
    else:
        subject_abbr = home_abbr if outcome == "home" else away_abbr
        subject_name = home_name if outcome == "home" else away_name
        suffix = subject_abbr
        side_team = {"abbreviation": subject_abbr, "name": subject_name}
    mkslug = f"atc-{slug}-winner-{meta['pm_slug']}-{suffix}"
    ot_sentence = " Overtime is not included if played." if meta["overtime_excluded"] else ""
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T20:00:00Z",
                  "closed": False, "period": "",
                  "teams": [{"abbreviation": away_abbr, "safeName": away_name},
                           {"abbreviation": home_abbr, "safeName": home_name}]},
        "market": {
            "slug": mkslug, "sportsMarketType": meta["pm_winner_type"],
            "closed": False, "gameStartTime": f"{event_date}T20:00:00Z",
            "description": (f"This market will settle to the team that scores "
                            f"more points in the {meta['pm_phrase']} of the "
                            f"{away_name} vs {home_name} "
                            f"professional football game scheduled for "
                            f"{_iso_to_text_date(event_date)}. If both teams "
                            f"score the same number of points in the "
                            f"{meta['pm_phrase']}, the market will settle to "
                            f"Tie.{ot_sentence} If the game is delayed, "
                            f"postponed, or suspended and not rescheduled to a "
                            f"date within two weeks of the originally scheduled "
                            f"date, the market will settle to the last fair "
                            f"market price."),
            "marketSides": [
                {"long": True, "description": "Yes", "team": side_team},
                {"long": False, "description": "No", "team": side_team},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.4300"},
    }


def kalshi_spread_market(period, team="Kansas City", away="Denver", home="Kansas City",
                         line=6.5, event_date="Sep 14, 2026", ticker_date="26SEP14",
                         event_suffix="DENKC"):
    meta = PERIODS[period]
    phrase = meta["kalshi_phrase"]
    ot_clause = " (excluding overtime)" if meta["overtime_excluded"] else ""
    return {
        "ticker": f"{meta['kalshi_spread_ticker']}-{ticker_date}{event_suffix}-KC{int(line + 0.5)}",
        "event_ticker": f"{meta['kalshi_spread_ticker']}-{ticker_date}{event_suffix}",
        "rules_primary": (f"If {team} wins by more than {line} points in the "
                          f"{phrase}{ot_clause} of the {away} vs {home} Pro "
                          f"Football game originally scheduled for {event_date}, "
                          f"then the market resolves to Yes."),
        "rules_secondary": "generic disclaimer only",
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.4600", "yes_ask_dollars": "0.4900",
        "no_bid_dollars": "0.5100", "no_ask_dollars": "0.5400",
        "yes_ask_size_fp": "10.00",
    }


def pm_spread_entry(period, away_abbr="den", home_abbr="kc", away_name="Denver",
                    home_name="Kansas City", covering="home", line=6.5,
                    event_date="2026-09-14", long_ask="0.4900", short_ask="0.5100"):
    # 2026-10-09 "covers a +/-L" wording. The long side is always the away
    # team here (as before): away covering -> a "neg" market ("away covers
    # -L", cover on the long side); home covering -> a "pos" market ("away
    # covers +L" == NOT "home wins by more than L", so "home covers" is the
    # SHORT side).
    meta = PERIODS[period]
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    sign = "-" if covering == "away" else "+"
    mkslug = (f"asc-{slug}-{meta['pm_slug']}-{'neg' if sign == '-' else 'pos'}-"
              f"{str(line).replace('.', 'pt')}")
    long_line = -line if sign == "-" else line
    ot_sentence = " Overtime is not included if played." if meta["overtime_excluded"] else ""
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T20:00:00Z",
                  "closed": False, "period": ""},
        "market": {
            "slug": mkslug, "sportsMarketType": meta["pm_spread_type"],
            "closed": False, "gameStartTime": f"{event_date}T20:00:00Z",
            "line": long_line,
            "description": (f"This market will settle to Yes if {away_name} "
                            f"covers a {sign}{line} point spread "
                            f"in the {meta['pm_phrase']} of the {away_name} vs "
                            f"{home_name} professional football game scheduled "
                            f"for {_iso_to_text_date(event_date)}.{ot_sentence} "
                            f"If the game is delayed, postponed, or suspended "
                            f"and not rescheduled to a date within two weeks of "
                            f"the originally scheduled date, the market will "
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


def kalshi_total_market(period, away="Denver", home="Kansas City", line=16.5,
                        event_date="Sep 14, 2026", ticker_date="26SEP14",
                        event_suffix="DENKC"):
    meta = PERIODS[period]
    phrase = meta["kalshi_phrase"]
    ot_clause = " (excluding overtime)" if meta["overtime_excluded"] else ""
    return {
        "ticker": f"{meta['kalshi_total_ticker']}-{ticker_date}{event_suffix}-{int(line + 0.5)}",
        "event_ticker": f"{meta['kalshi_total_ticker']}-{ticker_date}{event_suffix}",
        "rules_primary": (f"If {away} and {home} collectively score more than "
                          f"{line} points in the {phrase}{ot_clause} of the "
                          f"{away} vs {home} Pro Football game originally "
                          f"scheduled for {event_date}, then the market "
                          f"resolves to Yes."),
        "rules_secondary": "generic disclaimer only",
        "floor_strike": line, "strike_type": "greater",
        "status": "active",
        "yes_bid_dollars": "0.4500", "yes_ask_dollars": "0.4800",
        "no_bid_dollars": "0.5200", "no_ask_dollars": "0.5500",
        "yes_ask_size_fp": "10.00",
    }


def pm_total_entry(period, away_abbr="den", home_abbr="kc", away_name="Denver",
                   home_name="Kansas City", line=16.5, event_date="2026-09-14",
                   long_ask="0.4800", short_ask="0.5500"):
    meta = PERIODS[period]
    slug = f"nfl-{away_abbr}-{home_abbr}-{event_date}"
    mkslug = f"tsc-{slug}-{meta['pm_slug']}-{str(line).replace('.', 'pt')}"
    ot_sentence = " Overtime is not included if played." if meta["overtime_excluded"] else ""
    return {
        "event": {"slug": slug, "startTime": f"{event_date}T20:00:00Z",
                  "closed": False, "period": "",
                  "teams": [{"abbreviation": away_abbr, "safeName": away_name},
                           {"abbreviation": home_abbr, "safeName": home_name}]},
        "market": {
            "slug": mkslug, "sportsMarketType": meta["pm_total_type"],
            "closed": False, "gameStartTime": f"{event_date}T20:00:00Z",
            "line": line,
            "description": (f"This market will settle to Yes if {away_name} "
                            f"and {home_name} combine for over {line} points "
                            f"in the {meta['pm_phrase']} of the {away_name} vs "
                            f"{home_name} professional football game scheduled "
                            f"for {_iso_to_text_date(event_date)}.{ot_sentence} "
                            f"If the game is delayed, postponed, or suspended "
                            f"and not rescheduled to a date within two weeks of "
                            f"the originally scheduled date, the market will "
                            f"settle to the last fair market price."),
            "marketSides": [
                {"long": True, "description": "Over", "team": None},
                {"long": False, "description": "Under", "team": None},
            ],
        },
        "bbo": {"state": "MARKET_STATE_OPEN", "longQuote": long_ask,
               "shortQuote": short_ask, "bestBid": "0.4500"},
    }


# --------------------------------------------------------------------------
# winner
# --------------------------------------------------------------------------

@pytest.mark.parametrize("period", ALL_PERIODS)
def test_kalshi_winner_team_happy_path(period):
    winner, reject = normalize_kalshi_period_winner(kalshi_winner_market(period), period)
    assert reject is None
    assert winner.outcome == winner.home
    assert winner.period == period


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_kalshi_winner_tie_happy_path(period):
    winner, reject = normalize_kalshi_period_winner(
        kalshi_winner_market(period, yes="neither team", suffix="TIE"), period)
    assert reject is None
    assert winner.outcome == TIE


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_polymarket_winner_team_happy_path(period):
    winner, reject = normalize_polymarket_period_winner(
        pm_winner_entry(period, outcome="home"), period)
    assert reject is None
    from bot.nfl_teams import resolve
    assert winner.outcome == resolve("Kansas City")


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_polymarket_winner_draw_happy_path(period):
    winner, reject = normalize_polymarket_period_winner(
        pm_winner_entry(period, outcome="draw"), period)
    assert reject is None
    assert winner.outcome == TIE


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_polymarket_winner_rejects_team_slug_disagreeing_with_side_tag(period):
    entry = pm_winner_entry(period, outcome="home")
    entry["market"]["marketSides"][0]["team"] = {"abbreviation": "den", "name": "Denver"}
    entry["market"]["marketSides"][1]["team"] = {"abbreviation": "den", "name": "Denver"}
    winner, reject = normalize_polymarket_period_winner(entry, period)
    assert winner is None
    assert "disagrees" in reject.reason


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_kalshi_and_polymarket_winner_agree_on_match_key(period):
    k, _ = normalize_kalshi_period_winner(kalshi_winner_market(period), period)
    p, _ = normalize_polymarket_period_winner(
        pm_winner_entry(period, outcome="home"), period)
    assert k.match_key == p.match_key


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_winner_team_and_tie_never_share_a_match_key(period):
    team, _ = normalize_kalshi_period_winner(kalshi_winner_market(period), period)
    tie, _ = normalize_kalshi_period_winner(
        kalshi_winner_market(period, yes="neither team", suffix="TIE"), period)
    assert team.match_key != tie.match_key


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_ingest_period_winners_combines_both_venues(period):
    result = ingest_period_winners(
        period, kalshi_markets=[kalshi_winner_market(period)],
        polymarket_winners=[pm_winner_entry(period, outcome="home")])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --------------------------------------------------------------------------
# spread
# --------------------------------------------------------------------------

@pytest.mark.parametrize("period", ALL_PERIODS)
def test_kalshi_spread_happy_path(period):
    spread, reject = normalize_kalshi_period_spread(kalshi_spread_market(period), period)
    assert reject is None
    assert spread.line == 6.5


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_polymarket_spread_covering_on_short_side(period):
    spread, reject = normalize_polymarket_period_spread(
        pm_spread_entry(period, covering="home"), period)
    assert reject is None
    assert spread.cover_is_long is False
    from bot.nfl_teams import resolve
    assert spread.team == resolve("Kansas City")


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_polymarket_spread_covering_on_long_side(period):
    spread, reject = normalize_polymarket_period_spread(
        pm_spread_entry(period, covering="away"), period)
    assert reject is None
    assert spread.cover_is_long is True
    from bot.nfl_teams import resolve
    assert spread.team == resolve("Denver")


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_kalshi_and_polymarket_spread_agree_on_match_key(period):
    k, _ = normalize_kalshi_period_spread(kalshi_spread_market(period), period)
    p, _ = normalize_polymarket_period_spread(
        pm_spread_entry(period, covering="home"), period)
    assert k.match_key == p.match_key


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_two_different_teams_same_line_never_share_a_match_key(period):
    home, _ = normalize_kalshi_period_spread(
        kalshi_spread_market(period, team="Kansas City", away="Denver", home="Kansas City"),
        period)
    away, _ = normalize_kalshi_period_spread(
        kalshi_spread_market(period, team="Denver", away="Denver", home="Kansas City"),
        period)
    assert home.match_key != away.match_key


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_ingest_period_spreads_combines_both_venues(period):
    result = ingest_period_spreads(
        period, kalshi_markets=[kalshi_spread_market(period)],
        polymarket_spreads=[pm_spread_entry(period, covering="home")])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --------------------------------------------------------------------------
# total (combined score)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("period", ALL_PERIODS)
def test_kalshi_total_happy_path(period):
    total, reject = normalize_kalshi_period_total(kalshi_total_market(period), period)
    assert reject is None
    assert total.line == 16.5


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_polymarket_total_happy_path(period):
    total, reject = normalize_polymarket_period_total(pm_total_entry(period), period)
    assert reject is None
    assert total.line == 16.5


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_kalshi_and_polymarket_total_agree_on_match_key(period):
    k, _ = normalize_kalshi_period_total(kalshi_total_market(period), period)
    p, _ = normalize_polymarket_period_total(pm_total_entry(period), period)
    assert k.match_key == p.match_key


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_ingest_period_totals_combines_both_venues(period):
    result = ingest_period_totals(
        period, kalshi_markets=[kalshi_total_market(period)],
        polymarket_totals=[pm_total_entry(period)])
    assert len(result.kalshi) == 1
    assert len(result.polymarket) == 1
    assert not result.rejects


# --------------------------------------------------------------------------
# resolution — every period's template must pass silently; the overtime-
# exclusion clause must be REQUIRED for 4Q/2H and simply absent (not
# required, not incorrectly flagged) for 1Q/2Q/3Q.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("period", ALL_PERIODS)
def test_winner_resolution_template_match_is_silent(period):
    k, _ = normalize_kalshi_period_winner(kalshi_winner_market(period), period)
    p, _ = normalize_polymarket_period_winner(
        pm_winner_entry(period, outcome="home"), period)
    assert period_winner_resolution_mismatch_flags(k, p, period) == []


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_spread_resolution_template_match_is_silent(period):
    k, _ = normalize_kalshi_period_spread(kalshi_spread_market(period), period)
    p, _ = normalize_polymarket_period_spread(
        pm_spread_entry(period, covering="home"), period)
    assert period_spread_resolution_mismatch_flags(k, p, period) == []


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_total_resolution_template_match_is_silent(period):
    k, _ = normalize_kalshi_period_total(kalshi_total_market(period), period)
    p, _ = normalize_polymarket_period_total(pm_total_entry(period), period)
    assert period_total_resolution_mismatch_flags(k, p, period) == []


@pytest.mark.parametrize("period", OT_EXCLUDED_PERIODS)
def test_winner_flags_when_overtime_exclusion_missing_from_kalshi(period):
    k, _ = normalize_kalshi_period_winner(kalshi_winner_market(period), period)
    k.raw["market"]["rules_primary"] = k.raw["market"]["rules_primary"].replace(
        " (excluding overtime)", "")
    k.raw["market"]["rules_secondary"] = k.raw["market"]["rules_secondary"].replace(
        " (excluding overtime)", "")
    p, _ = normalize_polymarket_period_winner(
        pm_winner_entry(period, outcome="home"), period)
    flags = period_winner_resolution_mismatch_flags(k, p, period)
    assert any("excludes overtime" in f for f in flags)


@pytest.mark.parametrize("period", OT_EXCLUDED_PERIODS)
def test_winner_flags_when_overtime_exclusion_missing_from_polymarket(period):
    k, _ = normalize_kalshi_period_winner(kalshi_winner_market(period), period)
    p, _ = normalize_polymarket_period_winner(
        pm_winner_entry(period, outcome="home"), period)
    p.raw["market"]["description"] = p.raw["market"]["description"].replace(
        " Overtime is not included if played.", "")
    flags = period_winner_resolution_mismatch_flags(k, p, period)
    assert any("excludes overtime" in f for f in flags)


@pytest.mark.parametrize("period", OT_UNAFFECTED_PERIODS)
def test_winner_does_not_require_overtime_exclusion(period):
    # 1st/2nd/3rd Quarter have no overtime-exclusion clause on either
    # venue at all (confirmed live) - the check must not require one.
    k, _ = normalize_kalshi_period_winner(kalshi_winner_market(period), period)
    p, _ = normalize_polymarket_period_winner(
        pm_winner_entry(period, outcome="home"), period)
    assert "excluding overtime" not in k.raw["market"]["rules_primary"]
    assert period_winner_resolution_mismatch_flags(k, p, period) == []


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_spread_flags_when_payout_phrasing_changes(period):
    k, _ = normalize_kalshi_period_spread(kalshi_spread_market(period), period)
    k.raw["market"]["rules_primary"] = "some unrelated text"
    p, _ = normalize_polymarket_period_spread(
        pm_spread_entry(period, covering="home"), period)
    flags = period_spread_resolution_mismatch_flags(k, p, period)
    assert any("payout phrasing" in f for f in flags)


@pytest.mark.parametrize("period", ALL_PERIODS)
def test_total_unreviewed_window_is_flagged_as_drift(period):
    k, _ = normalize_kalshi_period_total(kalshi_total_market(period), period)
    p, _ = normalize_polymarket_period_total(pm_total_entry(period), period)
    two_days = p.raw["market"]["description"].replace("two weeks", "two days")
    p.raw["market"]["description"] = two_days.replace("two days", "three weeks")
    flags = period_total_resolution_mismatch_flags(k, p, period)
    # two days or two weeks both pass since 2026-10-24; anything else flags
    assert any("replay window" in f for f in flags)
    p.raw["market"]["description"] = two_days
    assert not any("replay window" in f for f in period_total_resolution_mismatch_flags(k, p, period))


# --------------------------------------------------------------------------
# matcher + arb math — spot-checked on one representative period (3rd
# Quarter) since the matcher/arb code paths are identical for all five;
# the ingest/resolution tests above already cover the per-period wording
# differences exhaustively.
# --------------------------------------------------------------------------

def test_match_period_winners_happy_path():
    period = "3q"
    k, _ = normalize_kalshi_period_winner(kalshi_winner_market(period), period)
    p, _ = normalize_polymarket_period_winner(
        pm_winner_entry(period, outcome="home"), period)
    matched, rejects = match_period_winners([k], [p], period)
    assert not rejects
    assert matched[0].flags == []
    assert matched[0].period == period


def test_match_period_spreads_happy_path():
    period = "3q"
    k, _ = normalize_kalshi_period_spread(kalshi_spread_market(period), period)
    p, _ = normalize_polymarket_period_spread(
        pm_spread_entry(period, covering="home"), period)
    # align asks so this is purely a matching test, not a price-agreement one
    p.sides["cover"].ask = k.sides["cover"].ask
    p.sides["no_cover"].ask = k.sides["no_cover"].ask
    matched, rejects = match_period_spreads([k], [p], period)
    assert not rejects
    assert matched[0].flags == []


def test_match_period_totals_happy_path():
    period = "3q"
    k, _ = normalize_kalshi_period_total(kalshi_total_market(period), period)
    p, _ = normalize_polymarket_period_total(pm_total_entry(period), period)
    matched, rejects = match_period_totals([k], [p], period)
    assert not rejects
    assert matched[0].flags == []


def test_period_winner_arb_combo():
    period = "3q"
    k, _ = normalize_kalshi_period_winner(kalshi_winner_market(period), period)
    p, _ = normalize_polymarket_period_winner(
        pm_winner_entry(period, outcome="home"), period)
    k.sides["yes"].ask = 0.30
    k.sides["no"].ask = 0.65
    p.sides["yes"].ask = 0.65
    p.sides["no"].ask = 0.30
    matched, _ = match_period_winners([k], [p], period)
    opps = check_matched_period_winner(matched[0])
    assert len(opps) == 1
    assert opps[0]["period"] == period
    assert best_period_winner_combo(matched[0]) is not None


def test_best_period_spread_combo_none_without_asks():
    period = "3q"
    k, _ = normalize_kalshi_period_spread(kalshi_spread_market(period), period)
    p, _ = normalize_polymarket_period_spread(
        pm_spread_entry(period, covering="home"), period)
    k.sides["cover"].ask = None
    k.sides["no_cover"].ask = None
    matched, _ = match_period_spreads([k], [p], period)
    assert best_period_spread_combo(matched[0]) is None


def test_period_total_arb_combo():
    period = "3q"
    k, _ = normalize_kalshi_period_total(kalshi_total_market(period), period)
    p, _ = normalize_polymarket_period_total(pm_total_entry(period), period)
    k.sides["over"].ask = 0.30
    k.sides["under"].ask = 0.65
    p.sides["over"].ask = 0.65
    p.sides["under"].ask = 0.30
    matched, _ = match_period_totals([k], [p], period)
    opps = check_matched_period_total(matched[0])
    assert len(opps) == 1
    assert opps[0]["period"] == period
