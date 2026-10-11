"""
Ingestion + normalization tests.

Per CLAUDE.md, matching logic gets tested adversarially. The cases that
matter most are the ones where a naive implementation would emit a
confident-but-wrong record:

  - Kalshi ticker date disagreeing with the resolution-rules date
  - Polymarket US event-slug date disagreeing with the real start time
  - same-city teams (NYM/NYY) collapsing into one
  - a non-moneyline / futures market mistaken for the game

The Kalshi happy path uses a captured fixture; the Polymarket US
adversarial cases are built inline so each one is readable on its own.
"""

import copy
import json
from datetime import date
from pathlib import Path

import pytest

from bot.mlb_ingest import (
    ingest, index_by_match_key, normalize_kalshi_event,
    normalize_polymarket_game,
)

FIXTURES = Path(__file__).parent / "fixtures"

_PM_DESCRIPTION = (
    "This market will settle to the winner of the {a} vs {h} MLB game "
    "scheduled for 2026-09-11 at 10:15PM ET. Extra innings are included if "
    "played. If the game is delayed, postponed, or suspended and not "
    "rescheduled to a date within two weeks of the originally scheduled "
    "date, the market will settle to the last fair market price. Outcome "
    "sourced from MLB."
)


@pytest.fixture
def kalshi_raw():
    return json.loads((FIXTURES / "kalshi_mlb_markets.json").read_text())["markets"]


@pytest.fixture
def polymarket_raw():
    return json.loads((FIXTURES / "polymarket_us_mlb_games.json").read_text())


def kalshi_markets_for(kalshi_raw, event_ticker):
    return [m for m in kalshi_raw if m["event_ticker"] == event_ticker]


def pm_game(away_abbr, home_abbr, away_name, home_name, *,
            slug=None, start_time="2026-09-12T02:15:00Z",
            sports_type="baseball_team_full_game_winner", closed=False,
            state="MARKET_STATE_OPEN", long_ask="0.5000", short_ask="0.5200",
            best_bid="0.4900"):
    slug = slug or f"mlb-{away_abbr}-{home_abbr}-2026-09-11"
    market_slug = f"aec-{slug}"
    team = lambda ab, nm: {"abbreviation": ab, "name": nm, "league": "mlb"}
    return {
        "event": {
            "ticker": slug, "slug": slug, "startTime": start_time,
            "seriesSlug": "mlb-2026", "closed": False, "period": "NS",
            "teams": [team(away_abbr, away_name), team(home_abbr, home_name)],
        },
        "moneyline": {
            "slug": market_slug, "sportsMarketType": sports_type,
            "marketType": "moneyline", "closed": closed,
            "gameStartTime": start_time,
            "description": _PM_DESCRIPTION.format(a=away_name, h=home_name),
            "marketSides": [
                {"long": True, "identifier": market_slug,
                 "description": away_name, "team": team(away_abbr, away_name)},
                {"long": False, "identifier": market_slug,
                 "description": home_name, "team": team(home_abbr, home_name)},
            ],
        },
        "bbo": {
            "marketSlug": market_slug, "state": state,
            "longQuote": {"value": long_ask, "currency": "USD"},
            "shortQuote": {"value": short_ask, "currency": "USD"},
            "bestBid": {"value": best_bid, "currency": "USD"},
        },
    }


# --------------------------------------------------------------------------
# Kalshi
# --------------------------------------------------------------------------

def test_kalshi_fixture_all_games_normalize(kalshi_raw):
    result = ingest(kalshi_markets=kalshi_raw, polymarket_games=[],
                    today=date(2026, 9, 10), max_days_ahead=5)
    assert len(result.kalshi) == 12
    assert result.rejects == []
    assert all(g.venue == "kalshi" and g.sport == "mlb" for g in result.kalshi)


def test_kalshi_sd_sf_game_details(kalshi_raw):
    game, rej = normalize_kalshi_event(
        kalshi_markets_for(kalshi_raw, "KXMLBGAME-26SEP112215SDSF"))
    assert rej is None
    assert (game.away, game.home) == ("SD", "SF")
    assert game.game_date == date(2026, 9, 11)
    assert game.match_key == "mlb|2026-09-11|SD-SF"
    assert set(game.sides) == {"SD", "SF"}
    assert game.sides["SF"].ask == 0.45
    assert game.sides["SD"].ask == 0.56
    assert game.two_sided()
    assert game.flags == []


def test_kalshi_same_city_game_stays_two_distinct_teams(kalshi_raw):
    game, rej = normalize_kalshi_event(
        kalshi_markets_for(kalshi_raw, "KXMLBGAME-26SEP111905NYMNYY"))
    assert rej is None
    assert (game.away, game.home) == ("NYM", "NYY")
    assert set(game.sides) == {"NYM", "NYY"}


def test_kalshi_ticker_date_must_match_rules_date(kalshi_raw):
    markets = copy.deepcopy(kalshi_markets_for(kalshi_raw,
                                               "KXMLBGAME-26SEP112215SDSF"))
    for m in markets:
        m["rules_primary"] = m["rules_primary"].replace("Sep 11, 2026",
                                                        "Sep 12, 2026")
    game, rej = normalize_kalshi_event(markets)
    assert game is None
    assert "ticker date" in rej.reason


def test_kalshi_unresolvable_team_is_rejected(kalshi_raw):
    markets = copy.deepcopy(kalshi_markets_for(kalshi_raw,
                                               "KXMLBGAME-26SEP112215SDSF"))
    markets[0]["rules_primary"] = (
        "If Narnia wins the Narnia vs San Francisco professional baseball "
        "game originally scheduled for Sep 11, 2026 at 10:15 PM EDT, then "
        "the market resolves to Yes."
    )
    game, rej = normalize_kalshi_event(markets)
    assert game is None
    assert "unresolved" in rej.reason


def test_kalshi_single_side_is_flagged_not_rejected(kalshi_raw):
    one = kalshi_markets_for(kalshi_raw, "KXMLBGAME-26SEP112215SDSF")[:1]
    game, rej = normalize_kalshi_event(one)
    assert rej is None
    assert len(game.sides) == 1
    assert any("only_one_side" in f for f in game.flags)
    assert not game.two_sided()


# --------------------------------------------------------------------------
# Polymarket US — happy path from the fixture
# --------------------------------------------------------------------------

def test_polymarket_fixture_all_normalize(polymarket_raw):
    result = ingest(kalshi_markets=[], polymarket_games=polymarket_raw,
                    today=date(2026, 9, 11), max_days_ahead=2)
    assert len(result.polymarket) == len(polymarket_raw)
    assert [r for r in result.rejects] == []
    for g in result.polymarket:
        assert g.venue == "polymarket_us"
        assert g.two_sided()


def test_polymarket_sd_sf_details(polymarket_raw):
    sd_sf = next(e for e in polymarket_raw
                 if e["event"]["slug"] == "mlb-sd-sf-2026-09-11")
    game, rej = normalize_polymarket_game(sd_sf)
    assert rej is None
    assert (game.away, game.home) == ("SD", "SF")       # long side == away
    assert game.game_date == date(2026, 9, 11)          # from ET(startTime)
    assert game.match_key == "mlb|2026-09-11|SD-SF"
    assert game.sides["SD"].ask == 0.555                # longQuote
    assert game.sides["SF"].ask == 0.45                 # shortQuote
    assert game.sides["SD"].price_source == "pmus_long_quote"


def test_polymarket_ticker_team_codes_resolve():
    # Polymarket US uses "az"/"ath" in slugs, like Kalshi tickers
    game, rej = normalize_polymarket_game(
        pm_game("az", "kc", "Arizona Diamondbacks", "Kansas City Royals"))
    assert rej is None
    assert (game.away, game.home) == ("ARI", "KC")


# --------------------------------------------------------------------------
# Polymarket US — adversarial, built inline
# --------------------------------------------------------------------------

def test_market_not_open_is_rejected():
    game, rej = normalize_polymarket_game(pm_game(
        "sd", "sf", "San Diego Padres", "San Francisco Giants",
        state="MARKET_STATE_EXPIRED"))
    assert game is None
    assert "state" in rej.reason


def test_closed_market_is_rejected():
    game, rej = normalize_polymarket_game(pm_game(
        "sd", "sf", "San Diego Padres", "San Francisco Giants", closed=True))
    assert game is None
    assert "closed" in rej.reason


def test_non_moneyline_market_is_rejected():
    game, rej = normalize_polymarket_game(pm_game(
        "sd", "sf", "San Diego Padres", "San Francisco Giants",
        sports_type="baseball_team_full_game_spread"))
    assert game is None
    assert "winner market" in rej.reason


def test_futures_style_slug_is_rejected():
    ev = pm_game("sd", "sf", "San Diego Padres", "San Francisco Giants")
    ev["event"]["slug"] = "mlb-nl-2026-11-27-mvp"
    game, rej = normalize_polymarket_game(ev)
    assert game is None
    assert "slug" in rej.reason.lower()


def test_slug_date_must_match_start_time():
    # slug says Sep 11 but the game actually starts (ET) Sep 20
    game, rej = normalize_polymarket_game(pm_game(
        "sd", "sf", "San Diego Padres", "San Francisco Giants",
        start_time="2026-09-21T02:15:00Z"))
    assert game is None
    assert "slug date" in rej.reason


def test_slug_and_market_sides_must_agree_on_teams():
    ev = pm_game("sd", "sf", "San Diego Padres", "San Francisco Giants")
    ev["event"]["slug"] = "mlb-sd-col-2026-09-11"  # slug says COL, sides say SF
    game, rej = normalize_polymarket_game(ev)
    assert game is None
    assert "disagree" in rej.reason


# --------------------------------------------------------------------------
# cross-venue handoff (grouping only — not matching)
# --------------------------------------------------------------------------

def test_cross_venue_match_key_alignment(kalshi_raw, polymarket_raw):
    k_game, _ = normalize_kalshi_event(
        kalshi_markets_for(kalshi_raw, "KXMLBGAME-26SEP112215SDSF"))
    sd_sf = next(e for e in polymarket_raw
                 if e["event"]["slug"] == "mlb-sd-sf-2026-09-11")
    p_game, rej = normalize_polymarket_game(sd_sf)
    assert rej is None
    assert k_game.match_key == p_game.match_key

    buckets = index_by_match_key([k_game, p_game])
    assert {g.venue for g in buckets[k_game.match_key]} == {"kalshi", "polymarket_us"}


def test_date_window_excludes_far_future_games(kalshi_raw):
    result = ingest(kalshi_markets=kalshi_raw, polymarket_games=[],
                    today=date(2030, 1, 1), max_days_ahead=3)
    assert result.kalshi == []
    assert all("outside" in r.reason for r in result.rejects)


# ==========================================================================
# totals (over/under combined runs) — added 2026-09-11
#
# Real shapes captured live from both APIs that day (PIT@CHC, 8.5 line) are
# the base fixtures below; adversarial variants are built by overriding one
# field at a time, the same "one real example + targeted mutations" style
# used for the moneyline tests above.
# ==========================================================================

from bot.mlb_ingest import (  # noqa: E402
    TotalsIngestResult, ingest_totals, normalize_kalshi_total,
    normalize_polymarket_total,
)

_KALSHI_TOTAL_RULES = (
    "If {a} and {h} collectively score more {line} runs in the {a} vs {h} "
    "professional baseball game originally scheduled for Sep 11, 2026 at "
    "2:20 PM EDT, then the market resolves to Yes.")

_PM_TOTAL_DESCRIPTION = (
    "This market will settle to Yes if the {a} and {h} combine for over "
    "{line} runs in the {a} vs {h} MLB game scheduled for 2026-09-11 at "
    "2:20PM ET. Extra innings are included if played. If the game is "
    "shortened but an official final result is declared, the market will "
    "settle based on that result. If the game is delayed, postponed, or "
    "suspended and not rescheduled to a date within two weeks of the "
    "originally scheduled date, the market will settle to the last fair "
    "market price. Outcome sourced from MLB.")


def kalshi_total_market(away="Pittsburgh", home="Chicago C", *, line=8.5,
                        event_ticker="KXMLBTOTAL-26SEP111420PITCHC",
                        ticker="KXMLBTOTAL-26SEP111420PITCHC-9",
                        strike_type="greater", status="active",
                        yes_ask="0.4800", yes_bid="0.4700",
                        no_ask="0.5300", no_bid="0.5200",
                        floor_strike=8.5, rules=None):
    return {
        "ticker": ticker, "event_ticker": event_ticker,
        "rules_primary": rules if rules is not None else
            _KALSHI_TOTAL_RULES.format(a=away, h=home, line=line),
        "rules_secondary": "Kalshi is not affiliated...",
        "floor_strike": floor_strike, "strike_type": strike_type,
        "status": status,
        "yes_ask_dollars": yes_ask, "yes_bid_dollars": yes_bid,
        "no_ask_dollars": no_ask, "no_bid_dollars": no_bid,
        "yes_ask_size_fp": "5568.65",
    }


def pm_total_entry(away_abbr="pit", home_abbr="chc", away_name="Pittsburgh Pirates",
                   home_name="Chicago Cubs", *, line=8.5,
                   slug=None, start_time="2026-09-11T18:20:00Z",
                   sports_type="baseball_team_full_game_total", closed=False,
                   state="MARKET_STATE_OPEN", over_ask="0.4800",
                   under_ask="0.5400", best_bid="0.4600", description=None):
    line_str = (str(int(line)) + "pt5") if line != int(line) else str(int(line))
    game_slug = f"mlb-{away_abbr}-{home_abbr}-2026-09-11"
    market_slug = slug or f"tsc-{game_slug}-{line_str}"
    return {
        "event": {
            "ticker": game_slug, "slug": game_slug, "startTime": start_time,
            "closed": False, "period": "NS",
        },
        "market": {
            "slug": market_slug, "sportsMarketType": sports_type,
            "closed": closed, "gameStartTime": start_time, "line": line,
            "description": description if description is not None else
                _PM_TOTAL_DESCRIPTION.format(a=away_name, h=home_name, line=line),
            "marketSides": [
                {"long": True, "identifier": market_slug, "description": "Over"},
                {"long": False, "identifier": market_slug, "description": "Under"},
            ],
        },
        "bbo": {
            "marketSlug": market_slug, "state": state,
            "longQuote": {"value": over_ask, "currency": "USD"},
            "shortQuote": {"value": under_ask, "currency": "USD"},
            "bestBid": {"value": best_bid, "currency": "USD"},
        },
    }


# --- Kalshi totals ----------------------------------------------------

def test_kalshi_total_happy_path():
    total, rej = normalize_kalshi_total(kalshi_total_market())
    assert rej is None
    assert total.away == "PIT" and total.home == "CHC" and total.line == 8.5
    assert total.sides["over"].ask == 0.48
    assert total.sides["under"].ask == 0.53
    assert total.two_sided()
    assert total.match_key == "mlbtotal|2026-09-11|CHC-PIT|8.5"


def test_kalshi_total_rejects_bad_rules_text():
    _, rej = normalize_kalshi_total(kalshi_total_market(rules="not the expected wording"))
    assert rej is not None and "rules_primary" in rej.reason


def test_kalshi_total_rejects_line_mismatch_between_rules_and_floor_strike():
    # rules_primary says 8.5 but floor_strike disagrees - a genuine data
    # inconsistency, must not silently trust either one
    _, rej = normalize_kalshi_total(kalshi_total_market(floor_strike=7.5))
    assert rej is not None and "floor_strike" in rej.reason


def test_kalshi_total_rejects_unresolved_team():
    _, rej = normalize_kalshi_total(kalshi_total_market(
        away="Some Made Up Team", rules=_KALSHI_TOTAL_RULES.format(
            a="Some Made Up Team", h="Chicago C", line=8.5)))
    assert rej is not None and "unresolved" in rej.reason


def test_kalshi_total_rejects_away_equals_home():
    text = _KALSHI_TOTAL_RULES.format(a="Pittsburgh", h="Pittsburgh", line=8.5)
    _, rej = normalize_kalshi_total(kalshi_total_market(rules=text))
    assert rej is not None and "away == home" in rej.reason


def test_kalshi_total_rejects_non_greater_strike_type():
    # a "between"-style contract would need different handling entirely -
    # refuse rather than guess it behaves like a plain over/under
    _, rej = normalize_kalshi_total(kalshi_total_market(strike_type="between"))
    assert rej is not None and "strike_type" in rej.reason


def test_kalshi_total_rejects_ticker_date_mismatch():
    _, rej = normalize_kalshi_total(kalshi_total_market(
        event_ticker="KXMLBTOTAL-26SEP121420PITCHC"))  # ticker says Sep 12
    assert rej is not None and "ticker date" in rej.reason


def test_kalshi_total_flags_illiquid_sides():
    total, rej = normalize_kalshi_total(kalshi_total_market(yes_ask="", no_ask=""))
    assert rej is None
    assert any("over" in f and "no ask" in f for f in total.flags)
    assert any("under" in f and "no ask" in f for f in total.flags)
    assert not total.two_sided()


# --- Polymarket US totals ----------------------------------------------

def test_pm_total_happy_path():
    total, rej = normalize_polymarket_total(pm_total_entry())
    assert rej is None
    assert total.away == "PIT" and total.home == "CHC" and total.line == 8.5
    assert total.sides["over"].ask == 0.48
    assert total.sides["under"].ask == 0.54
    assert total.match_key == "mlbtotal|2026-09-11|CHC-PIT|8.5"


def test_pm_total_rejects_wrong_sports_market_type():
    _, rej = normalize_polymarket_total(
        pm_total_entry(sports_type="baseball_team_full_game_spread"))
    assert rej is not None and "not a full-game total market" in rej.reason


def test_pm_total_rejects_bad_slug_shape():
    _, rej = normalize_polymarket_total(pm_total_entry(slug="not-a-total-slug"))
    assert rej is not None and "slug shape" in rej.reason


def test_pm_total_rejects_missing_line_field():
    entry = pm_total_entry()
    del entry["market"]["line"]
    _, rej = normalize_polymarket_total(entry)
    assert rej is not None and "line" in rej.reason


def test_pm_total_rejects_unresolved_team_in_slug():
    _, rej = normalize_polymarket_total(pm_total_entry(away_abbr="zz", home_abbr="yy"))
    assert rej is not None and "unresolved" in rej.reason


def test_pm_total_rejects_halted_market():
    _, rej = normalize_polymarket_total(pm_total_entry(state="MARKET_STATE_HALTED"))
    assert rej is not None and "state" in rej.reason


def test_pm_total_rejects_closed_market():
    _, rej = normalize_polymarket_total(pm_total_entry(closed=True))
    assert rej is not None and "closed" in rej.reason


def test_pm_total_rejects_start_time_date_disagreeing_with_slug():
    _, rej = normalize_polymarket_total(
        pm_total_entry(start_time="2026-09-12T18:20:00Z"))  # slug says the 11th
    assert rej is not None and "start ET date" in rej.reason


def test_pm_total_different_lines_get_different_match_keys():
    # the actual point of folding line into match_key: two real lines on
    # the SAME game must never collide
    t1, _ = normalize_polymarket_total(pm_total_entry(line=7.5, slug="tsc-mlb-pit-chc-2026-09-11-7pt5"))
    t2, _ = normalize_polymarket_total(pm_total_entry(line=8.5, slug="tsc-mlb-pit-chc-2026-09-11-8pt5"))
    assert t1.match_key != t2.match_key


# --- ingest_totals ------------------------------------------------------

def test_ingest_totals_combines_both_venues():
    result = ingest_totals(
        kalshi_markets=[kalshi_total_market()],
        polymarket_totals=[pm_total_entry()],
        today=date(2026, 9, 10), max_days_ahead=5)
    assert isinstance(result, TotalsIngestResult)
    assert len(result.kalshi) == 1 and len(result.polymarket) == 1
    assert result.rejects == []
    assert result.all_totals() == result.kalshi + result.polymarket


def test_ingest_totals_date_window_excludes_far_future():
    result = ingest_totals(
        kalshi_markets=[kalshi_total_market()], polymarket_totals=[],
        today=date(2030, 1, 1), max_days_ahead=3)
    assert result.kalshi == []
    assert all("outside" in r.reason for r in result.rejects)


# ==========================================================================
# spread (run line) — added 2026-09-11
#
# The one risk this family has that totals doesn't: Polymarket US's slug
# names an "anchor" team + a pos/neg line that reads BACKWARDS from
# intuition on "pos" markets — confirmed live 2026-09-11 (see the big
# comment above NormalizedSpread in bot/mlb_ingest.py). So the adversarial
# cases below explicitly cover BOTH physical orientations (the covering
# team on the long side, and on the short side) rather than just the one
# that happened to be true in the first live example found.
# ==========================================================================

from bot.mlb_ingest import (  # noqa: E402
    SpreadsIngestResult, ingest_spreads, normalize_kalshi_spread,
    normalize_polymarket_spread,
)

_KALSHI_SPREAD_RULES = (
    "If {team} wins by more than {line} runs in the {a} vs {h} "
    "professional baseball game originally scheduled for Sep 11, 2026 at "
    "2:20 PM EDT, then the market resolves to Yes.")

_PM_SPREAD_DESCRIPTION = (
    "This market will settle to Yes if the {subject} cover a {sign}{line} "
    "run spread in the {subject} vs {other} MLB game scheduled for {date} at "
    "9:40PM ET. Extra innings are included if played. If the game is "
    "shortened but an official final result is declared, the market will "
    "settle based on that result. If the game is delayed, postponed, or "
    "suspended and not rescheduled to a date within two weeks of the "
    "originally scheduled date, the market will settle to the last fair "
    "market price. Outcome sourced from MLB.")


def kalshi_spread_market(team="Pittsburgh", away="Pittsburgh", home="Chicago C", *,
                         line=2.5, event_ticker="KXMLBSPREAD-26SEP111420PITCHC",
                         ticker="KXMLBSPREAD-26SEP111420PITCHC-PIT3",
                         strike_type="greater", status="active",
                         yes_ask="0.2000", yes_bid="0.1800",
                         no_ask="0.8200", no_bid="0.8000",
                         floor_strike=2.5, rules=None):
    return {
        "ticker": ticker, "event_ticker": event_ticker,
        "rules_primary": rules if rules is not None else
            _KALSHI_SPREAD_RULES.format(team=team, a=away, h=home, line=line),
        "rules_secondary": "Kalshi is not affiliated...",
        "floor_strike": floor_strike, "strike_type": strike_type,
        "status": status,
        "yes_ask_dollars": yes_ask, "yes_bid_dollars": yes_bid,
        "no_ask_dollars": no_ask, "no_bid_dollars": no_bid,
        "yes_ask_size_fp": "220.00",
    }


def pm_spread_entry(away_abbr="tex", home_abbr="az", away_name="Texas Rangers",
                    home_name="Arizona Diamondbacks", *, line=2.5,
                    cover_side="away",   # "away" | "home" — who covers, per description
                    long_side="away",    # "away" | "home" — which team is marketSide long=True
                    slug=None, start_time="2026-09-12T01:40:00Z",
                    sports_type="baseball_team_full_game_spread", closed=False,
                    state="MARKET_STATE_OPEN", long_ask="0.7300", short_ask="0.2800",
                    best_bid="0.7200", description=None, date_str="2026-09-11",
                    slug_sign=None):
    # 2026-10-09 "covers a +/-L" wording: the description's subject is the
    # LONG side's team. If that team is the one that must win by more than
    # L, it's "<subject> covers -L" (a "neg" market); otherwise it's
    # "<subject> covers +L" (a "pos" market) == NOT "<other> wins by more
    # than L", so the covering team sits on the SHORT side.
    sign = "-" if cover_side == long_side else "+"
    slug_sign = slug_sign or ("neg" if sign == "-" else "pos")
    long_line = -line if sign == "-" else line
    game_slug = f"mlb-{away_abbr}-{home_abbr}-2026-09-11"
    line_str = (str(int(line)) + "pt5") if line != int(line) else str(int(line))
    market_slug = slug or f"asc-{game_slug}-{slug_sign}-{line_str}"
    names = {"away": away_name, "home": home_name}
    abbrs = {"away": away_abbr, "home": home_abbr}
    other_side = "home" if cover_side == "away" else "away"
    other_long_side = "home" if long_side == "away" else "away"
    desc = description if description is not None else _PM_SPREAD_DESCRIPTION.format(
        subject=names[long_side], other=names[other_long_side], sign=sign,
        line=line, date=date_str)
    return {
        "event": {"ticker": game_slug, "slug": game_slug, "startTime": start_time,
                  "closed": False, "period": "NS"},
        "market": {
            "slug": market_slug, "sportsMarketType": sports_type,
            "closed": closed, "gameStartTime": start_time, "line": long_line,
            "description": desc,
            "marketSides": [
                {"long": True, "identifier": market_slug,
                 "team": {"abbreviation": abbrs[long_side]},
                 "description": f"{long_line:+.2f}"},
                {"long": False, "identifier": market_slug,
                 "team": {"abbreviation": abbrs[other_long_side]},
                 "description": f"{-long_line:+.2f}"},
            ],
        },
        "bbo": {
            "marketSlug": market_slug, "state": state,
            "longQuote": {"value": long_ask, "currency": "USD"},
            "shortQuote": {"value": short_ask, "currency": "USD"},
            "bestBid": {"value": best_bid, "currency": "USD"},
        },
    }


# --- Kalshi spread ------------------------------------------------------

def test_kalshi_spread_happy_path():
    spread, rej = normalize_kalshi_spread(kalshi_spread_market())
    assert rej is None
    assert spread.away == "PIT" and spread.home == "CHC"
    assert spread.team == "PIT" and spread.line == 2.5
    assert spread.sides["cover"].ask == 0.20
    assert spread.sides["no_cover"].ask == 0.82
    assert spread.two_sided()
    assert spread.match_key == "mlbspread|2026-09-11|PIT|2.5"
    assert spread.cover_is_long is None   # not a Polymarket concept on this side


def test_kalshi_spread_rejects_bad_rules_text():
    _, rej = normalize_kalshi_spread(kalshi_spread_market(rules="not the expected wording"))
    assert rej is not None and "rules_primary" in rej.reason


def test_kalshi_spread_rejects_line_mismatch_between_rules_and_floor_strike():
    _, rej = normalize_kalshi_spread(kalshi_spread_market(floor_strike=3.5))
    assert rej is not None and "floor_strike" in rej.reason


def test_kalshi_spread_rejects_unresolved_team():
    _, rej = normalize_kalshi_spread(kalshi_spread_market(
        team="Some Made Up Team", rules=_KALSHI_SPREAD_RULES.format(
            team="Some Made Up Team", a="Pittsburgh", h="Chicago C", line=2.5)))
    assert rej is not None and "unresolved" in rej.reason


def test_kalshi_spread_rejects_covering_team_not_in_game():
    # rules_primary names a team that isn't either side of this game — a
    # genuine data inconsistency, must not silently pick one
    text = _KALSHI_SPREAD_RULES.format(team="San Diego", a="Pittsburgh",
                                       h="Chicago C", line=2.5)
    _, rej = normalize_kalshi_spread(kalshi_spread_market(rules=text))
    assert rej is not None and "neither side" in rej.reason


def test_kalshi_spread_rejects_away_equals_home():
    text = _KALSHI_SPREAD_RULES.format(team="Pittsburgh", a="Pittsburgh",
                                       h="Pittsburgh", line=2.5)
    _, rej = normalize_kalshi_spread(kalshi_spread_market(rules=text))
    assert rej is not None and "away == home" in rej.reason


def test_kalshi_spread_rejects_non_greater_strike_type():
    _, rej = normalize_kalshi_spread(kalshi_spread_market(strike_type="between"))
    assert rej is not None and "strike_type" in rej.reason


def test_kalshi_spread_rejects_ticker_date_mismatch():
    _, rej = normalize_kalshi_spread(kalshi_spread_market(
        event_ticker="KXMLBSPREAD-26SEP121420PITCHC"))  # ticker says Sep 12
    assert rej is not None and "ticker date" in rej.reason


def test_kalshi_spread_flags_illiquid_sides():
    spread, rej = normalize_kalshi_spread(kalshi_spread_market(yes_ask="", no_ask=""))
    assert rej is None
    assert any("cover" in f and "no ask" in f for f in spread.flags)
    assert not spread.two_sided()


# --- Polymarket US spread — the pos/neg decoding is the whole point ----

def test_pm_spread_happy_path_covering_team_is_the_long_side():
    # mirrors the real "neg" market shape: the team that must cover is the
    # SAME physical team as marketSide long=True
    entry = pm_spread_entry(cover_side="away", long_side="away",
                            long_ask="0.3600", short_ask="0.6500", best_bid="0.3500")
    spread, rej = normalize_polymarket_spread(entry)
    assert rej is None
    assert spread.team == "TEX"                 # the away team, tex
    assert spread.sides["cover"].ask == 0.36     # longQuote
    assert spread.sides["no_cover"].ask == 0.65  # shortQuote
    assert spread.cover_is_long is True


def test_pm_spread_happy_path_covering_team_is_the_short_side():
    # mirrors the real "pos" market shape: the team that must cover is the
    # OPPOSITE physical team from marketSide long=True — this is the case a
    # naive "long side is always Yes" implementation gets backwards
    entry = pm_spread_entry(cover_side="home", long_side="away",
                            long_ask="0.7300", short_ask="0.2800", best_bid="0.7200")
    spread, rej = normalize_polymarket_spread(entry)
    assert rej is None
    assert spread.team == "ARI"                  # the home team, az -> ARI — covers
    assert spread.sides["cover"].ask == 0.28      # shortQuote, NOT longQuote
    assert spread.sides["no_cover"].ask == 0.73   # longQuote
    assert spread.cover_is_long is False


def test_pm_spread_rejects_wrong_sports_market_type():
    _, rej = normalize_polymarket_spread(
        pm_spread_entry(sports_type="baseball_team_full_game_total"))
    assert rej is not None and "not a full-game spread market" in rej.reason


def test_pm_spread_rejects_bad_slug_shape():
    _, rej = normalize_polymarket_spread(pm_spread_entry(slug="not-a-spread-slug"))
    assert rej is not None and "slug shape" in rej.reason


def test_pm_spread_rejects_description_not_matching_expected_wording():
    _, rej = normalize_polymarket_spread(
        pm_spread_entry(description="This market resolves however it wants."))
    assert rej is not None and "description did not match" in rej.reason


def test_pm_spread_rejects_covering_team_not_in_slug():
    # description names a real team, but not one of this game's two teams
    desc = _PM_SPREAD_DESCRIPTION.format(
        subject="San Diego Padres", other="Arizona Diamondbacks", sign="-",
        line=2.5, date="2026-09-11")
    _, rej = normalize_polymarket_spread(pm_spread_entry(description=desc))
    assert rej is not None and "not the long (Yes) side's team" in rej.reason


def test_pm_spread_rejects_line_mismatch_between_description_and_market_field():
    entry = pm_spread_entry(line=2.5)
    entry["market"]["line"] = 1.5   # description still says 2.5
    _, rej = normalize_polymarket_spread(entry)
    assert rej is not None and "description line" in rej.reason


def test_pm_spread_rejects_unresolved_team_in_slug():
    _, rej = normalize_polymarket_spread(pm_spread_entry(away_abbr="zz", home_abbr="yy"))
    assert rej is not None and "unresolved" in rej.reason


def test_pm_spread_rejects_halted_market():
    _, rej = normalize_polymarket_spread(pm_spread_entry(state="MARKET_STATE_HALTED"))
    assert rej is not None and "state" in rej.reason


def test_pm_spread_rejects_closed_market():
    _, rej = normalize_polymarket_spread(pm_spread_entry(closed=True))
    assert rej is not None and "closed" in rej.reason


def test_pm_spread_rejects_start_time_date_disagreeing_with_slug():
    _, rej = normalize_polymarket_spread(
        pm_spread_entry(start_time="2026-09-13T01:40:00Z"))  # slug says the 11th
    assert rej is not None and "slug date" in rej.reason


def test_pm_spread_different_teams_same_line_get_different_match_keys():
    # the whole point of keying on the SPECIFIC team, not a sorted pair:
    # "TEX covers 2.5" and "AZ covers 2.5" are different bets
    tex_covers, _ = normalize_polymarket_spread(
        pm_spread_entry(cover_side="away", long_side="away",
                        slug="asc-mlb-tex-az-2026-09-11-neg-2pt5"))
    az_covers, _ = normalize_polymarket_spread(
        pm_spread_entry(cover_side="home", long_side="away",
                        slug="asc-mlb-tex-az-2026-09-11-pos-2pt5"))
    assert tex_covers.match_key != az_covers.match_key
    assert tex_covers.team == "TEX" and az_covers.team == "ARI"


# --- ingest_spreads -------------------------------------------------------

def test_ingest_spreads_combines_both_venues():
    result = ingest_spreads(
        kalshi_markets=[kalshi_spread_market()],
        polymarket_spreads=[pm_spread_entry(
            away_abbr="pit", home_abbr="chc", away_name="Pittsburgh Pirates",
            home_name="Chicago Cubs", line=2.5, cover_side="away", long_side="away",
            slug="asc-mlb-pit-chc-2026-09-11-neg-2pt5")],
        today=date(2026, 9, 10), max_days_ahead=5)
    assert isinstance(result, SpreadsIngestResult)
    assert len(result.kalshi) == 1 and len(result.polymarket) == 1
    assert result.rejects == []
    assert result.all_spreads() == result.kalshi + result.polymarket


def test_ingest_spreads_date_window_excludes_far_future():
    result = ingest_spreads(
        kalshi_markets=[kalshi_spread_market()], polymarket_spreads=[],
        today=date(2030, 1, 1), max_days_ahead=3)
    assert result.kalshi == []
    assert all("outside" in r.reason for r in result.rejects)


# ==========================================================================
# first 5 innings (F5) — added 2026-09-11
#
# Same three shapes as the full game, scoped to the first 5 innings. F5
# total/spread mirror their full-game counterparts closely (see the
# fixtures below, adapted from the totals/spread ones above). F5 WINNER is
# the genuinely new shape: unlike the full game, the first 5 innings can
# end tied, so there are THREE independent propositions per game (away
# leads / home leads / tied) instead of two - the tests below cover the
# tie case explicitly, not just the two team cases.
# ==========================================================================

from bot.mlb_ingest import (  # noqa: E402
    F5SpreadsIngestResult, F5TotalsIngestResult, F5WinnersIngestResult, TIE,
    ingest_f5_spreads, ingest_f5_totals, ingest_f5_winners,
    normalize_kalshi_f5_spread, normalize_kalshi_f5_total,
    normalize_kalshi_f5_winner, normalize_polymarket_f5_spread,
    normalize_polymarket_f5_total, normalize_polymarket_f5_winner,
)

_KALSHI_F5_TEAM_RULES = (
    "If {team} wins the first 5 innings of the {a} vs {h} professional "
    "baseball game originally scheduled for Sep 11, 2026 at 2:20 PM EDT, "
    "then the market resolves to Yes.")
_KALSHI_F5_TIE_RULES = (
    "If {a} and {h} tie in the first 5 innings of the {a} vs {h} "
    "professional baseball game originally scheduled for Sep 11, 2026 at "
    "2:20 PM EDT, then the market resolves to Yes.")
_KALSHI_F5_RULES_SECONDARY = (
    "This market refers to the first 5 innings of the game. If the score "
    "at the end of the first 5 innings is tied, the \"Tie\" strike will "
    "resolve to Yes and all team strikes will resolve to No. If this game "
    "is postponed or delayed, the market will remain open and close after "
    "the rescheduled game has finished (within two days).\n\nKalshi is "
    "not affiliated...")

_PM_F5_TEAM_DESCRIPTION = (
    "This market will settle to Yes if the {team} lead after the first 5 "
    "innings in the {team} vs {other} MLB game scheduled for 2026-09-11 at "
    "2:20PM ET. If the score is tied at the end of the first 5 innings, "
    "this market will settle to No. If the game is delayed, postponed, or "
    "suspended before the first 5 innings are completed and not "
    "rescheduled to a date within two weeks of the originally scheduled "
    "date, the market will settle to the last fair market price. Outcome "
    "sourced from MLB.")
_PM_F5_TIE_DESCRIPTION = (
    "This market will settle to Yes if the score is tied after the first "
    "5 innings in the {a} vs {h} MLB game scheduled for 2026-09-11 at "
    "2:20PM ET. If the game is delayed, postponed, or suspended before the "
    "first 5 innings are completed and not rescheduled to a date within "
    "two weeks of the originally scheduled date, the market will settle "
    "to the last fair market price. Outcome sourced from MLB.")


def kalshi_f5_winner_market(team=None, away="Pittsburgh", home="Chicago C", *,
                            event_ticker="KXMLBF5-26SEP111420PITCHC",
                            ticker=None, status="active",
                            yes_ask="0.3000", yes_bid="0.2800",
                            no_ask="0.7200", no_bid="0.7000", rules=None):
    """team=None builds the TIE market; otherwise the named team's market."""
    if rules is not None:
        text = rules
    elif team is None:
        text = _KALSHI_F5_TIE_RULES.format(a=away, h=home)
    else:
        text = _KALSHI_F5_TEAM_RULES.format(team=team, a=away, h=home)
    suffix = "TIE" if team is None else team.split()[0][:3].upper()
    return {
        "ticker": ticker or f"{event_ticker}-{suffix}", "event_ticker": event_ticker,
        "rules_primary": text, "rules_secondary": _KALSHI_F5_RULES_SECONDARY,
        "status": status,
        "yes_ask_dollars": yes_ask, "yes_bid_dollars": yes_bid,
        "no_ask_dollars": no_ask, "no_bid_dollars": no_bid,
        "yes_ask_size_fp": "100.00",
    }


def pm_f5_winner_entry(away_abbr="pit", home_abbr="chc",
                       away_name="Pittsburgh Pirates", home_name="Chicago Cubs",
                       *, outcome_team=None, slug=None,
                       start_time="2026-09-11T18:20:00Z",
                       sports_type="baseball_team_first_five_winner",
                       closed=False, state="MARKET_STATE_OPEN",
                       yes_ask="0.3000", no_ask="0.7200", best_bid="0.2800",
                       description=None):
    """outcome_team=None builds the draw (tie) market."""
    game_slug = f"mlb-{away_abbr}-{home_abbr}-2026-09-11"
    if outcome_team is None:
        suffix = "draw"
    else:
        suffix = away_abbr if outcome_team == away_name else home_abbr
    market_slug = slug or f"atc-{game_slug}-f5-{suffix}"
    if description is not None:
        desc = description
    elif outcome_team is None:
        desc = _PM_F5_TIE_DESCRIPTION.format(a=away_name, h=home_name)
    else:
        other = home_name if outcome_team == away_name else away_name
        desc = _PM_F5_TEAM_DESCRIPTION.format(team=outcome_team, other=other)
    return {
        "event": {"ticker": game_slug, "slug": game_slug, "startTime": start_time,
                  "closed": False, "period": "NS"},
        "market": {
            "slug": market_slug, "sportsMarketType": sports_type,
            "closed": closed, "gameStartTime": start_time, "description": desc,
        },
        "bbo": {
            "marketSlug": market_slug, "state": state,
            "longQuote": {"value": yes_ask, "currency": "USD"},
            "shortQuote": {"value": no_ask, "currency": "USD"},
            "bestBid": {"value": best_bid, "currency": "USD"},
        },
    }


# --- Kalshi F5 winner ---------------------------------------------------

def test_kalshi_f5_winner_team_happy_path():
    result, rej = normalize_kalshi_f5_winner(kalshi_f5_winner_market("Pittsburgh"))
    assert rej is None
    assert result.away == "PIT" and result.home == "CHC"
    assert result.outcome == "PIT"
    assert result.sides["yes"].ask == 0.30
    assert result.match_key == "mlbf5win|2026-09-11|CHC-PIT|PIT"


def test_kalshi_f5_winner_tie_happy_path():
    result, rej = normalize_kalshi_f5_winner(kalshi_f5_winner_market(team=None))
    assert rej is None
    assert result.outcome == TIE
    assert result.match_key == "mlbf5win|2026-09-11|CHC-PIT|TIE"


def test_kalshi_f5_winner_rejects_bad_rules_text():
    _, rej = normalize_kalshi_f5_winner(
        kalshi_f5_winner_market(rules="not the expected wording"))
    assert rej is not None and "rules_primary" in rej.reason


def test_kalshi_f5_winner_rejects_outcome_team_not_in_game():
    text = _KALSHI_F5_TEAM_RULES.format(team="San Diego", a="Pittsburgh", h="Chicago C")
    _, rej = normalize_kalshi_f5_winner(kalshi_f5_winner_market(rules=text))
    assert rej is not None and "neither side" in rej.reason


def test_kalshi_f5_winner_rejects_unresolved_team():
    text = _KALSHI_F5_TEAM_RULES.format(team="Some Made Up Team",
                                        a="Some Made Up Team", h="Chicago C")
    _, rej = normalize_kalshi_f5_winner(kalshi_f5_winner_market(rules=text))
    assert rej is not None and "unresolved" in rej.reason


def test_kalshi_f5_winner_rejects_ticker_date_mismatch():
    _, rej = normalize_kalshi_f5_winner(kalshi_f5_winner_market(
        "Pittsburgh", event_ticker="KXMLBF5-26SEP121420PITCHC"))
    assert rej is not None and "ticker date" in rej.reason


# --- Polymarket US F5 winner ---------------------------------------------

def test_pm_f5_winner_team_happy_path():
    result, rej = normalize_polymarket_f5_winner(
        pm_f5_winner_entry(outcome_team="Pittsburgh Pirates"))
    assert rej is None
    assert result.away == "PIT" and result.home == "CHC"
    assert result.outcome == "PIT"
    assert result.sides["yes"].ask == 0.30
    assert result.match_key == "mlbf5win|2026-09-11|CHC-PIT|PIT"


def test_pm_f5_winner_tie_happy_path():
    result, rej = normalize_polymarket_f5_winner(pm_f5_winner_entry(outcome_team=None))
    assert rej is None
    assert result.outcome == TIE
    assert result.match_key == "mlbf5win|2026-09-11|CHC-PIT|TIE"


def test_pm_f5_winner_rejects_wrong_sports_market_type():
    _, rej = normalize_polymarket_f5_winner(
        pm_f5_winner_entry(sports_type="baseball_team_full_game_winner"))
    assert rej is not None and "not an F5 winner market" in rej.reason


def test_pm_f5_winner_rejects_bad_slug_shape():
    _, rej = normalize_polymarket_f5_winner(pm_f5_winner_entry(slug="not-an-f5-slug"))
    assert rej is not None and "slug shape" in rej.reason


def test_pm_f5_winner_rejects_description_not_matching_expected_wording():
    _, rej = normalize_polymarket_f5_winner(
        pm_f5_winner_entry(description="This market resolves however."))
    assert rej is not None and "description did not match" in rej.reason


def test_pm_f5_winner_rejects_tie_description_with_non_draw_slug():
    # description says tied, but the slug names a team - a real
    # inconsistency, must not guess which one is right
    entry = pm_f5_winner_entry(outcome_team="Pittsburgh Pirates")
    entry["market"]["description"] = _PM_F5_TIE_DESCRIPTION.format(
        a="Pittsburgh Pirates", h="Chicago Cubs")
    _, rej = normalize_polymarket_f5_winner(entry)
    assert rej is not None and "not 'draw'" in rej.reason


def test_pm_f5_winner_rejects_halted_market():
    _, rej = normalize_polymarket_f5_winner(pm_f5_winner_entry(state="MARKET_STATE_HALTED"))
    assert rej is not None and "state" in rej.reason


def test_pm_f5_winner_different_outcomes_get_different_match_keys():
    team, _ = normalize_polymarket_f5_winner(pm_f5_winner_entry(outcome_team="Pittsburgh Pirates"))
    tie, _ = normalize_polymarket_f5_winner(pm_f5_winner_entry(outcome_team=None))
    assert team.match_key != tie.match_key


# --- ingest_f5_winners ----------------------------------------------------

def test_ingest_f5_winners_combines_both_venues():
    result = ingest_f5_winners(
        kalshi_markets=[kalshi_f5_winner_market("Pittsburgh")],
        polymarket_winners=[pm_f5_winner_entry(outcome_team="Pittsburgh Pirates")],
        today=date(2026, 9, 10), max_days_ahead=5)
    assert isinstance(result, F5WinnersIngestResult)
    assert len(result.kalshi) == 1 and len(result.polymarket) == 1
    assert result.rejects == []
    assert result.all_f5_winners() == result.kalshi + result.polymarket


# --- Kalshi F5 total -------------------------------------------------------

_KALSHI_F5_TOTAL_RULES = (
    "If {a} and {h} collectively score more than {line} runs in the first "
    "5 innings of the {a} vs {h} professional baseball game originally "
    "scheduled for Sep 11, 2026 at 2:20 PM EDT, then the market resolves "
    "to Yes.")
_PM_F5_TOTAL_DESCRIPTION = (
    "This market will settle to Yes if the {a} and {h} combine for over "
    "{line} runs in the first 5 innings in the {a} vs {h} MLB game "
    "scheduled for 2026-09-11 at 2:20PM ET. If the game is delayed, "
    "postponed, or suspended before the first 5 innings are completed and "
    "not rescheduled to a date within two weeks of the originally "
    "scheduled date, the market will settle to the last fair market "
    "price. Outcome sourced from MLB.")


def kalshi_f5_total_market(away="Pittsburgh", home="Chicago C", *, line=2.5,
                           event_ticker="KXMLBF5TOTAL-26SEP111420PITCHC",
                           ticker="KXMLBF5TOTAL-26SEP111420PITCHC-3",
                           strike_type="greater", status="active",
                           yes_ask="0.4800", yes_bid="0.4700",
                           no_ask="0.5300", no_bid="0.5200",
                           floor_strike=2.5, rules=None):
    return {
        "ticker": ticker, "event_ticker": event_ticker,
        "rules_primary": rules if rules is not None else
            _KALSHI_F5_TOTAL_RULES.format(a=away, h=home, line=line),
        "rules_secondary": _KALSHI_F5_RULES_SECONDARY,
        "floor_strike": floor_strike, "strike_type": strike_type,
        "status": status,
        "yes_ask_dollars": yes_ask, "yes_bid_dollars": yes_bid,
        "no_ask_dollars": no_ask, "no_bid_dollars": no_bid,
        "yes_ask_size_fp": "100.00",
    }


def pm_f5_total_entry(away_abbr="pit", home_abbr="chc", away_name="Pittsburgh Pirates",
                      home_name="Chicago Cubs", *, line=2.5, slug=None,
                      start_time="2026-09-11T18:20:00Z",
                      sports_type="baseball_team_first_five_total", closed=False,
                      state="MARKET_STATE_OPEN", over_ask="0.4800",
                      under_ask="0.5400", best_bid="0.4600", description=None):
    line_str = (str(int(line)) + "pt5") if line != int(line) else str(int(line))
    game_slug = f"mlb-{away_abbr}-{home_abbr}-2026-09-11"
    market_slug = slug or f"tsc-{game_slug}-f5-{line_str}"
    return {
        "event": {"ticker": game_slug, "slug": game_slug, "startTime": start_time,
                  "closed": False, "period": "NS"},
        "market": {
            "slug": market_slug, "sportsMarketType": sports_type,
            "closed": closed, "gameStartTime": start_time, "line": line,
            "description": description if description is not None else
                _PM_F5_TOTAL_DESCRIPTION.format(a=away_name, h=home_name, line=line),
            "marketSides": [
                {"long": True, "identifier": market_slug, "description": "Over"},
                {"long": False, "identifier": market_slug, "description": "Under"},
            ],
        },
        "bbo": {
            "marketSlug": market_slug, "state": state,
            "longQuote": {"value": over_ask, "currency": "USD"},
            "shortQuote": {"value": under_ask, "currency": "USD"},
            "bestBid": {"value": best_bid, "currency": "USD"},
        },
    }


def test_kalshi_f5_total_happy_path():
    total, rej = normalize_kalshi_f5_total(kalshi_f5_total_market())
    assert rej is None
    assert total.away == "PIT" and total.home == "CHC" and total.line == 2.5
    assert total.sides["over"].ask == 0.48
    assert total.match_key == "mlbf5total|2026-09-11|CHC-PIT|2.5"


def test_kalshi_f5_total_rejects_bad_rules_text():
    _, rej = normalize_kalshi_f5_total(kalshi_f5_total_market(rules="nope"))
    assert rej is not None and "rules_primary" in rej.reason


def test_kalshi_f5_total_rejects_line_mismatch():
    _, rej = normalize_kalshi_f5_total(kalshi_f5_total_market(floor_strike=7.5))
    assert rej is not None and "floor_strike" in rej.reason


def test_pm_f5_total_happy_path():
    total, rej = normalize_polymarket_f5_total(pm_f5_total_entry())
    assert rej is None
    assert total.line == 2.5
    assert total.sides["over"].ask == 0.48
    assert total.match_key == "mlbf5total|2026-09-11|CHC-PIT|2.5"


def test_pm_f5_total_rejects_wrong_sports_market_type():
    _, rej = normalize_polymarket_f5_total(
        pm_f5_total_entry(sports_type="baseball_team_full_game_total"))
    assert rej is not None and "not an F5 total market" in rej.reason


def test_pm_f5_total_rejects_bad_slug_shape():
    _, rej = normalize_polymarket_f5_total(pm_f5_total_entry(slug="nope"))
    assert rej is not None and "slug shape" in rej.reason


def test_pm_f5_total_different_lines_get_different_match_keys():
    t1, _ = normalize_polymarket_f5_total(pm_f5_total_entry(line=2.5, slug="tsc-mlb-pit-chc-2026-09-11-f5-2pt5"))
    t2, _ = normalize_polymarket_f5_total(pm_f5_total_entry(line=3.5, slug="tsc-mlb-pit-chc-2026-09-11-f5-3pt5"))
    assert t1.match_key != t2.match_key


def test_ingest_f5_totals_combines_both_venues():
    result = ingest_f5_totals(
        kalshi_markets=[kalshi_f5_total_market()],
        polymarket_totals=[pm_f5_total_entry()],
        today=date(2026, 9, 10), max_days_ahead=5)
    assert isinstance(result, F5TotalsIngestResult)
    assert len(result.kalshi) == 1 and len(result.polymarket) == 1
    assert result.rejects == []


# --- F5 spread — the pos/neg decode matters here too ----------------------

_KALSHI_F5_SPREAD_RULES = (
    "If {team} wins by more than {line} runs in the first 5 innings of "
    "the {a} vs {h} professional baseball game originally scheduled for "
    "Sep 11, 2026 at 2:20 PM EDT, then the market resolves to Yes.")
_PM_F5_SPREAD_DESCRIPTION = (
    "This market will settle to Yes if the {subject} cover a {sign}{line} "
    "run spread at the end of the first 5 innings in the {subject} vs "
    "{other} MLB game scheduled for 2026-09-11 at 2:20PM ET. If the game "
    "is delayed, postponed, or suspended before the first 5 innings are "
    "completed and not rescheduled to a date within two weeks of the "
    "originally scheduled date, the market will settle to the last fair "
    "market price. Outcome sourced from MLB.")


def kalshi_f5_spread_market(team="Pittsburgh", away="Pittsburgh", home="Chicago C", *,
                            line=1.5, event_ticker="KXMLBF5SPREAD-26SEP111420PITCHC",
                            ticker="KXMLBF5SPREAD-26SEP111420PITCHC-PIT2",
                            strike_type="greater", status="active",
                            yes_ask="0.2000", yes_bid="0.1800",
                            no_ask="0.8200", no_bid="0.8000",
                            floor_strike=1.5, rules=None):
    return {
        "ticker": ticker, "event_ticker": event_ticker,
        "rules_primary": rules if rules is not None else
            _KALSHI_F5_SPREAD_RULES.format(team=team, a=away, h=home, line=line),
        "rules_secondary": _KALSHI_F5_RULES_SECONDARY,
        "floor_strike": floor_strike, "strike_type": strike_type,
        "status": status,
        "yes_ask_dollars": yes_ask, "yes_bid_dollars": yes_bid,
        "no_ask_dollars": no_ask, "no_bid_dollars": no_bid,
        "yes_ask_size_fp": "100.00",
    }


def pm_f5_spread_entry(away_abbr="tex", home_abbr="az", away_name="Texas Rangers",
                       home_name="Arizona Diamondbacks", *, line=1.5,
                       cover_side="away", long_side="away", slug=None,
                       start_time="2026-09-12T01:40:00Z",
                       sports_type="baseball_team_first_five_spread", closed=False,
                       state="MARKET_STATE_OPEN", long_ask="0.7300", short_ask="0.2800",
                       best_bid="0.7200", description=None, slug_sign=None):
    sign = "-" if cover_side == long_side else "+"   # see pm_spread_entry
    slug_sign = slug_sign or ("neg" if sign == "-" else "pos")
    long_line = -line if sign == "-" else line
    game_slug = f"mlb-{away_abbr}-{home_abbr}-2026-09-11"
    line_str = (str(int(line)) + "pt5") if line != int(line) else str(int(line))
    market_slug = slug or f"asc-{game_slug}-f5-{slug_sign}-{line_str}"
    names = {"away": away_name, "home": home_name}
    abbrs = {"away": away_abbr, "home": home_abbr}
    other_side = "home" if cover_side == "away" else "away"
    other_long_side = "home" if long_side == "away" else "away"
    desc = description if description is not None else _PM_F5_SPREAD_DESCRIPTION.format(
        subject=names[long_side], other=names[other_long_side], sign=sign, line=line)
    return {
        "event": {"ticker": game_slug, "slug": game_slug, "startTime": start_time,
                  "closed": False, "period": "NS"},
        "market": {
            "slug": market_slug, "sportsMarketType": sports_type,
            "closed": closed, "gameStartTime": start_time, "line": long_line,
            "description": desc,
            "marketSides": [
                {"long": True, "identifier": market_slug,
                 "team": {"abbreviation": abbrs[long_side]},
                 "description": f"{long_line:+.2f}"},
                {"long": False, "identifier": market_slug,
                 "team": {"abbreviation": abbrs[other_long_side]},
                 "description": f"{-long_line:+.2f}"},
            ],
        },
        "bbo": {
            "marketSlug": market_slug, "state": state,
            "longQuote": {"value": long_ask, "currency": "USD"},
            "shortQuote": {"value": short_ask, "currency": "USD"},
            "bestBid": {"value": best_bid, "currency": "USD"},
        },
    }


def test_kalshi_f5_spread_happy_path():
    spread, rej = normalize_kalshi_f5_spread(kalshi_f5_spread_market())
    assert rej is None
    assert spread.team == "PIT" and spread.line == 1.5
    assert spread.sides["cover"].ask == 0.20
    assert spread.match_key == "mlbf5spread|2026-09-11|PIT|1.5"


def test_kalshi_f5_spread_rejects_bad_rules_text():
    _, rej = normalize_kalshi_f5_spread(kalshi_f5_spread_market(rules="nope"))
    assert rej is not None and "rules_primary" in rej.reason


def test_pm_f5_spread_happy_path_covering_team_is_the_long_side():
    entry = pm_f5_spread_entry(cover_side="away", long_side="away")
    spread, rej = normalize_polymarket_f5_spread(entry)
    assert rej is None
    assert spread.team == "TEX"
    assert spread.sides["cover"].ask == 0.73    # longQuote
    assert spread.cover_is_long is True


def test_pm_f5_spread_happy_path_covering_team_is_the_short_side():
    entry = pm_f5_spread_entry(cover_side="home", long_side="away")
    spread, rej = normalize_polymarket_f5_spread(entry)
    assert rej is None
    assert spread.team == "ARI"
    assert spread.sides["cover"].ask == 0.28    # shortQuote, NOT longQuote
    assert spread.cover_is_long is False


def test_pm_f5_spread_rejects_wrong_sports_market_type():
    _, rej = normalize_polymarket_f5_spread(
        pm_f5_spread_entry(sports_type="baseball_team_full_game_spread"))
    assert rej is not None and "not an F5 spread market" in rej.reason


def test_pm_f5_spread_rejects_bad_slug_shape():
    _, rej = normalize_polymarket_f5_spread(pm_f5_spread_entry(slug="nope"))
    assert rej is not None and "slug shape" in rej.reason


def test_ingest_f5_spreads_combines_both_venues():
    result = ingest_f5_spreads(
        kalshi_markets=[kalshi_f5_spread_market()],
        polymarket_spreads=[pm_f5_spread_entry(
            away_abbr="pit", home_abbr="chc", away_name="Pittsburgh Pirates",
            home_name="Chicago Cubs", line=1.5, cover_side="away", long_side="away",
            slug="asc-mlb-pit-chc-2026-09-11-f5-neg-1pt5")],
        today=date(2026, 9, 10), max_days_ahead=5)
    assert isinstance(result, F5SpreadsIngestResult)
    assert len(result.kalshi) == 1 and len(result.polymarket) == 1
    assert result.rejects == []


# ==========================================================================
# team total (one team's own runs) and extra innings — added 2026-09-12
#
# Both reviewed against Kalshi's official contract terms (BASEBALLENTITYSTAT
# for team total - the same generic rulebook covers player props, which
# stay out of scope entirely; MLBEXTRAINNINGS for extras). Both confirmed
# live: Polymarket US's `long` side is fixed as Yes for both (unlike
# spread), so no cover_is_long-style decode is needed anywhere here.
# ==========================================================================

from bot.mlb_ingest import (  # noqa: E402
    ExtrasIngestResult, TeamTotalsIngestResult, ingest_extras,
    ingest_team_totals, normalize_kalshi_extras, normalize_kalshi_team_total,
    normalize_polymarket_extras, normalize_polymarket_team_total,
)

_KALSHI_TEAM_TOTAL_RULES = (
    "If {team} scores {n}+ runs in the {a} vs {h} professional baseball "
    "game originally scheduled for Sep 12, 2026 at 7:10 PM EDT, then the "
    "market resolves to Yes.")
_PM_TEAM_TOTAL_DESCRIPTION = (
    "This market will settle to Yes if the {team} score over {line} runs "
    "in the {team} vs {other} MLB game scheduled for 2026-09-12. Extra "
    "innings are included if played. If the game is delayed, postponed, "
    "or suspended and not rescheduled to a date within two weeks of the "
    "originally scheduled date, the market will settle to the last fair "
    "market price. Outcome sourced from MLB.")


def kalshi_team_total_market(team="Milwaukee", away="Cincinnati", home="Milwaukee",
                             *, n=8, event_ticker="KXMLBTEAMTOTAL-26SEP121910CINMIL",
                             ticker="KXMLBTEAMTOTAL-26SEP121910CINMIL-MIL8",
                             strike_type="greater", status="active",
                             yes_ask="0.2100", yes_bid="0.1900",
                             no_ask="0.8100", no_bid="0.7900",
                             floor_strike=7.5, rules=None):
    return {
        "ticker": ticker, "event_ticker": event_ticker,
        "rules_primary": rules if rules is not None else
            _KALSHI_TEAM_TOTAL_RULES.format(team=team, n=n, a=away, h=home),
        "rules_secondary": "Kalshi is not affiliated...",
        "floor_strike": floor_strike, "strike_type": strike_type,
        "status": status,
        "yes_ask_dollars": yes_ask, "yes_bid_dollars": yes_bid,
        "no_ask_dollars": no_ask, "no_bid_dollars": no_bid,
        "yes_ask_size_fp": "100.00",
    }


def pm_team_total_entry(away_abbr="cin", home_abbr="mil", away_name="Cincinnati Reds",
                        home_name="Milwaukee Brewers", *, team_side="home", line=7.5,
                        slug=None, start_time="2026-09-12T23:10:00Z",
                        sports_type="baseball_team_total_runs", closed=False,
                        state="MARKET_STATE_OPEN", yes_ask="0.2100", no_ask="0.8100",
                        best_bid="0.1900", description=None):
    game_slug = f"mlb-{away_abbr}-{home_abbr}-2026-09-12"
    line_str = (str(int(line)) + "pt5") if line != int(line) else str(int(line))
    team_abbr = away_abbr if team_side == "away" else home_abbr
    team_name = away_name if team_side == "away" else home_name
    other_name = home_name if team_side == "away" else away_name
    market_slug = slug or f"tsc-{game_slug}-tt-{team_abbr}-{line_str}"
    desc = description if description is not None else _PM_TEAM_TOTAL_DESCRIPTION.format(
        team=team_name, other=other_name, line=line)
    return {
        "event": {"ticker": game_slug, "slug": game_slug, "startTime": start_time,
                  "closed": False, "period": "NS"},
        "market": {
            "slug": market_slug, "sportsMarketType": sports_type,
            "closed": closed, "gameStartTime": start_time, "line": line,
            "description": desc,
        },
        "bbo": {
            "marketSlug": market_slug, "state": state,
            "longQuote": {"value": yes_ask, "currency": "USD"},
            "shortQuote": {"value": no_ask, "currency": "USD"},
            "bestBid": {"value": best_bid, "currency": "USD"},
        },
    }


def test_kalshi_team_total_happy_path():
    total, rej = normalize_kalshi_team_total(kalshi_team_total_market())
    assert rej is None
    assert total.away == "CIN" and total.home == "MIL"
    assert total.team == "MIL" and total.line == 7.5
    assert total.sides["yes"].ask == 0.21
    assert total.match_key == "mlbteamtotal|2026-09-12|MIL|7.5"


def test_kalshi_team_total_rejects_bad_rules_text():
    _, rej = normalize_kalshi_team_total(kalshi_team_total_market(rules="nope"))
    assert rej is not None and "rules_primary" in rej.reason


def test_kalshi_team_total_rejects_line_mismatch():
    _, rej = normalize_kalshi_team_total(kalshi_team_total_market(floor_strike=6.5))
    assert rej is not None and "floor_strike" in rej.reason


def test_kalshi_team_total_rejects_team_not_in_game():
    text = _KALSHI_TEAM_TOTAL_RULES.format(team="San Diego", n=8, a="Cincinnati", h="Milwaukee")
    _, rej = normalize_kalshi_team_total(kalshi_team_total_market(rules=text))
    assert rej is not None and "neither side" in rej.reason


def test_pm_team_total_happy_path_home_team():
    total, rej = normalize_polymarket_team_total(pm_team_total_entry(team_side="home"))
    assert rej is None
    assert total.team == "MIL" and total.line == 7.5
    assert total.sides["yes"].ask == 0.21
    assert total.match_key == "mlbteamtotal|2026-09-12|MIL|7.5"


def test_pm_team_total_happy_path_away_team():
    total, rej = normalize_polymarket_team_total(pm_team_total_entry(team_side="away"))
    assert rej is None
    assert total.team == "CIN"
    assert total.match_key == "mlbteamtotal|2026-09-12|CIN|7.5"


def test_pm_team_total_rejects_wrong_sports_market_type():
    _, rej = normalize_polymarket_team_total(
        pm_team_total_entry(sports_type="baseball_team_full_game_total"))
    assert rej is not None and "not a team total market" in rej.reason


def test_pm_team_total_rejects_bad_slug_shape():
    _, rej = normalize_polymarket_team_total(pm_team_total_entry(slug="nope"))
    assert rej is not None and "slug shape" in rej.reason


def test_pm_team_total_different_teams_same_line_get_different_match_keys():
    home, _ = normalize_polymarket_team_total(pm_team_total_entry(
        team_side="home", slug="tsc-mlb-cin-mil-2026-09-12-tt-mil-7pt5"))
    away, _ = normalize_polymarket_team_total(pm_team_total_entry(
        team_side="away", slug="tsc-mlb-cin-mil-2026-09-12-tt-cin-7pt5"))
    assert home.match_key != away.match_key


def test_ingest_team_totals_combines_both_venues():
    result = ingest_team_totals(
        kalshi_markets=[kalshi_team_total_market()],
        polymarket_totals=[pm_team_total_entry()],
        today=date(2026, 9, 11), max_days_ahead=5)
    assert isinstance(result, TeamTotalsIngestResult)
    assert len(result.kalshi) == 1 and len(result.polymarket) == 1
    assert result.rejects == []


# --- extra innings — the simplest shape: no team, no line ----------------

_KALSHI_EXTRAS_RULES = (
    "If at least 1 extra inning is played in the {a} vs {h} professional "
    "baseball game originally scheduled for Sep 12, 2026 at 2:20 PM EDT, "
    "then the market resolves to Yes.")
_PM_EXTRAS_DESCRIPTION = (
    "This market will settle to Yes if the {a} vs {h} MLB game scheduled "
    "for 2026-09-12 at 2:20PM ET goes to extra innings. If the game is "
    "shortened but an official final result is declared, the market will "
    "settle based on that result. If the game is delayed, postponed, or "
    "suspended and not rescheduled to a date within two days of the "
    "originally scheduled date, the market will settle to the last fair "
    "market price. Outcome sourced from MLB.")


def kalshi_extras_market(away="Pittsburgh", home="Chicago C", *,
                         event_ticker="KXMLBEXTRAS-26SEP121420PITCHC",
                         ticker="KXMLBEXTRAS-26SEP121420PITCHC-EXTRAS",
                         status="active", yes_ask="0.1100", yes_bid="0.0900",
                         no_ask="0.9000", no_bid="0.8800", rules=None):
    return {
        "ticker": ticker, "event_ticker": event_ticker,
        "rules_primary": rules if rules is not None else
            _KALSHI_EXTRAS_RULES.format(a=away, h=home),
        "rules_secondary": "Kalshi is not affiliated...",
        "status": status,
        "yes_ask_dollars": yes_ask, "yes_bid_dollars": yes_bid,
        "no_ask_dollars": no_ask, "no_bid_dollars": no_bid,
        "yes_ask_size_fp": "50.00",
    }


def pm_extras_entry(away_abbr="pit", home_abbr="chc", away_name="Pittsburgh Pirates",
                    home_name="Chicago Cubs", *, slug=None,
                    start_time="2026-09-12T18:20:00Z",
                    sports_type="baseball_game_extra_innings", closed=False,
                    state="MARKET_STATE_OPEN", yes_ask="0.1100", no_ask="0.9000",
                    best_bid="0.0900", description=None):
    game_slug = f"mlb-{away_abbr}-{home_abbr}-2026-09-12"
    market_slug = slug or f"astatc-{game_slug}-xi"
    desc = description if description is not None else _PM_EXTRAS_DESCRIPTION.format(
        a=away_name, h=home_name)
    return {
        "event": {"ticker": game_slug, "slug": game_slug, "startTime": start_time,
                  "closed": False, "period": "NS"},
        "market": {
            "slug": market_slug, "sportsMarketType": sports_type,
            "closed": closed, "gameStartTime": start_time, "description": desc,
        },
        "bbo": {
            "marketSlug": market_slug, "state": state,
            "longQuote": {"value": yes_ask, "currency": "USD"},
            "shortQuote": {"value": no_ask, "currency": "USD"},
            "bestBid": {"value": best_bid, "currency": "USD"},
        },
    }


def test_kalshi_extras_happy_path():
    extras, rej = normalize_kalshi_extras(kalshi_extras_market())
    assert rej is None
    assert extras.away == "PIT" and extras.home == "CHC"
    assert extras.sides["yes"].ask == 0.11
    assert extras.match_key == "mlbextras|2026-09-12|CHC-PIT"


def test_kalshi_extras_rejects_bad_rules_text():
    _, rej = normalize_kalshi_extras(kalshi_extras_market(rules="nope"))
    assert rej is not None and "rules_primary" in rej.reason


def test_kalshi_extras_rejects_ticker_date_mismatch():
    _, rej = normalize_kalshi_extras(kalshi_extras_market(
        event_ticker="KXMLBEXTRAS-26SEP131420PITCHC"))
    assert rej is not None and "ticker date" in rej.reason


def test_pm_extras_happy_path():
    extras, rej = normalize_polymarket_extras(pm_extras_entry())
    assert rej is None
    assert extras.away == "PIT" and extras.home == "CHC"
    assert extras.sides["yes"].ask == 0.11
    assert extras.match_key == "mlbextras|2026-09-12|CHC-PIT"


def test_pm_extras_rejects_wrong_sports_market_type():
    _, rej = normalize_polymarket_extras(
        pm_extras_entry(sports_type="baseball_team_full_game_winner"))
    assert rej is not None and "not an extra innings market" in rej.reason


def test_pm_extras_rejects_bad_slug_shape():
    _, rej = normalize_polymarket_extras(pm_extras_entry(slug="nope"))
    assert rej is not None and "slug shape" in rej.reason


def test_pm_extras_rejects_description_not_matching_expected_wording():
    _, rej = normalize_polymarket_extras(
        pm_extras_entry(description="This market resolves however."))
    assert rej is not None and "description did not match" in rej.reason


def test_pm_extras_rejects_start_time_date_disagreeing_with_slug():
    _, rej = normalize_polymarket_extras(
        pm_extras_entry(start_time="2026-09-13T18:20:00Z"))  # slug says the 12th
    assert rej is not None and "slug date" in rej.reason


def test_ingest_extras_combines_both_venues():
    result = ingest_extras(
        kalshi_markets=[kalshi_extras_market()],
        polymarket_extras=[pm_extras_entry()],
        today=date(2026, 9, 11), max_days_ahead=5)
    assert isinstance(result, ExtrasIngestResult)
    assert len(result.kalshi) == 1 and len(result.polymarket) == 1
    assert result.rejects == []
