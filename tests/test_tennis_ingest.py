"""
Adversarial tests for bot/tennis_ingest.py, matching the discipline CLAUDE.md
requires for any new cross-venue matching logic: test the cross-venue
match_key agreement directly, not just each venue's normalize function in
isolation (that's exactly the gap that let CFB's mascot/school-name spread
bug through on the first pass, per CLAUDE.md's own account).
"""

from datetime import date, datetime, timezone

from bot import tennis_ingest as ti


def _kalshi_match_market(player, other, occurrence="2026-09-15T02:00:00Z",
                         event_ticker="KXWTAMATCH-26SEP14SONSHY",
                         status="active", yes_ask="0.7700"):
    return {
        "ticker": f"{event_ticker}-{player[:3].upper()}",
        "event_ticker": event_ticker,
        "rules_primary": (
            f"If {player} wins the {player.split()[-1]} vs {other.split()[-1]} "
            f"professional tennis match in the 2026 WTA Guadalajara Round Of 32 "
            f"after a ball has been played, then the market resolves to Yes."),
        "rules_secondary": (
            "The following market refers to the match after a ball has been "
            "played. If the match does not occur (signaled by a ball being "
            "played) due to a player injury, walkover, forfeiture, or any "
            "other cancellation (all before the match starts), the market "
            "will resolve to a fair price in accordance with the rules. If "
            "this match is postponed or delayed, the market will remain "
            "open and close after the rescheduled match has finished "
            "(within two weeks)."),
        "occurrence_datetime": occurrence,
        "status": status,
        "yes_ask_dollars": yes_ask, "yes_bid_dollars": "0.7600",
        "no_ask_dollars": None, "no_bid_dollars": None,
        "yes_ask_size_fp": "100",
    }


def _pm_match_entry(player_a="Zeynep Sonmez", player_b="Iryna Shymanovich",
                    slug="aec-wta-sonzey-shyiry-2026-09-14",
                    ticker="wta-sonzey-shyiry-2026-09-14",
                    start_time="2026-09-15T02:00:00Z", closed=False,
                    long_ask="0.7700", short_ask="0.2400"):
    event = {
        "ticker": ticker, "slug": slug, "startTime": start_time, "period": "NS",
        "teams": [{"safeName": player_a, "abbreviation": "sonzey"},
                 {"safeName": player_b, "abbreviation": "shyiry"}],
    }
    market = {
        "slug": slug, "sportsMarketType": ti.polymarket_client.TENNIS_MATCH_TYPE,
        "closed": closed,
        "marketSides": [
            {"long": True, "team": {"name": player_a}, "description": player_a},
            {"long": False, "team": {"name": player_b}, "description": player_b},
        ],
    }
    bbo = {"longQuote": {"value": long_ask}, "shortQuote": {"value": short_ask},
          "bestBid": {"value": "0.7600"}, "state": "MARKET_STATE_OPEN"}
    return {"event": event, "match": market, "bbo": bbo}


def test_kalshi_match_happy_path_groups_two_sibling_markets():
    markets = [_kalshi_match_market("Zeynep Sonmez", "Iryna Shymanovich"),
              _kalshi_match_market("Iryna Shymanovich", "Zeynep Sonmez")]
    m, reject = ti.normalize_kalshi_match("wta", markets)
    assert reject is None
    assert m.match_date == date(2026, 9, 14)
    assert set(m.sides) == {"zeynep sonmez", "iryna shymanovich"}


def test_kalshi_match_rejects_wrong_sibling_count():
    markets = [_kalshi_match_market("Zeynep Sonmez", "Iryna Shymanovich")]
    m, reject = ti.normalize_kalshi_match("wta", markets)
    assert m is None
    assert "expected exactly 2" in reject.reason


def test_kalshi_match_rejects_duplicate_player():
    markets = [_kalshi_match_market("Zeynep Sonmez", "Iryna Shymanovich"),
              _kalshi_match_market("Zeynep Sonmez", "Iryna Shymanovich")]
    m, reject = ti.normalize_kalshi_match("wta", markets)
    assert m is None
    assert "duplicate player" in reject.reason


def test_kalshi_match_ticker_date_mismatch_is_a_flag_not_a_reject():
    """Real scheduling quirk confirmed live 2026-09-14: tennis matches get
    bumped between days within a tournament routinely - this must NOT
    hard-reject the way every other sport's ticker/date check does."""
    markets = [_kalshi_match_market("Zeynep Sonmez", "Iryna Shymanovich",
                                    occurrence="2026-09-16T02:00:00Z"),
              _kalshi_match_market("Iryna Shymanovich", "Zeynep Sonmez",
                                   occurrence="2026-09-16T02:00:00Z")]
    m, reject = ti.normalize_kalshi_match("wta", markets)
    assert reject is None
    assert m.match_date == date(2026, 9, 15)  # ET date of 2026-09-16T02:00 UTC
    assert any("rescheduled" in f for f in m.flags)


def test_polymarket_match_happy_path():
    m, reject = ti.normalize_polymarket_match("wta", _pm_match_entry())
    assert reject is None
    assert set(m.sides) == {"zeynep sonmez", "iryna shymanovich"}
    assert m.sides["zeynep sonmez"].ask == 0.77


def test_polymarket_match_slug_date_mismatch_is_a_flag_not_a_reject():
    entry = _pm_match_entry(slug="aec-wta-sonzey-shyiry-2026-09-13",
                            ticker="wta-sonzey-shyiry-2026-09-13",
                            start_time="2026-09-14T19:30:00Z")
    m, reject = ti.normalize_polymarket_match("wta", entry)
    assert reject is None
    assert any("rescheduled" in f for f in m.flags)


def test_kalshi_and_polymarket_match_agree_on_match_key():
    k, _ = ti.normalize_kalshi_match(
        "wta", [_kalshi_match_market("Zeynep Sonmez", "Iryna Shymanovich"),
               _kalshi_match_market("Iryna Shymanovich", "Zeynep Sonmez")])
    p, _ = ti.normalize_polymarket_match("wta", _pm_match_entry())
    assert k.match_key == p.match_key


def test_polymarket_match_rejects_both_sides_same_player():
    entry = _pm_match_entry(player_b="Zeynep Sonmez")
    m, reject = ti.normalize_polymarket_match("wta", entry)
    assert m is None
    assert "same player" in reject.reason


# --------------------------------------------------------------------------
# game total / total sets
# --------------------------------------------------------------------------

def _kalshi_total_market(unit="games", line=47.5, occurrence="2026-09-14T02:00:00Z",
                         event_ticker="KXATPGTOTAL-26SEP13ZVESHE"):
    if unit == "games":
        rules = (f"If the number of completed games in the full match is "
                f"above {line} in the Alexander Zverev vs Ben Shelton "
                f"professional tennis match in the 2026 US Open Men Singles "
                f"Final, then the market resolves to Yes.")
    else:
        rules = (f"If above {line} sets are played in the Alexander Zverev "
                f"vs Ben Shelton professional tennis match in the 2026 US "
                f"Open Men Singles Final, then the market resolves to Yes.")
    return {
        "ticker": f"{event_ticker}-{int(line + 0.5)}",
        "event_ticker": event_ticker,
        "rules_primary": rules,
        "floor_strike": line, "strike_type": "greater",
        "occurrence_datetime": occurrence,
        "yes_ask_dollars": "0.5000", "no_ask_dollars": "0.5200",
        "yes_bid_dollars": "0.4900", "no_bid_dollars": "0.5100",
        "yes_ask_size_fp": "50",
    }


def _pm_total_entry(unit="games", line=47.5, slug="tsc-atp-zveale-shebe1-2026-09-13-tg-47pt5",
                    ticker="atp-zveale-shebe1-2026-09-13", start_time="2026-09-13T21:00:00Z"):
    market_type = (ti.polymarket_client.TENNIS_GAME_TOTAL_TYPE if unit == "games"
                  else ti.polymarket_client.TENNIS_TOTAL_SETS_TYPE)
    desc = (f"This market will settle to Yes if over {line} games are played "
           f"across the full Alexander Zverev vs. Ben Shelton ATP match "
           f"scheduled for September 13, 2026." if unit == "games" else
           f"This market will settle to Yes if over {line} sets are played "
           f"in the Alexander Zverev vs. Ben Shelton ATP match scheduled "
           f"for September 13, 2026.")
    event = {
        "ticker": ticker, "slug": slug, "startTime": start_time, "period": "NS",
        "teams": [{"safeName": "Alexander Zverev", "abbreviation": "zveale"},
                 {"safeName": "Ben Shelton", "abbreviation": "shebe1"}],
    }
    market = {
        "slug": slug, "sportsMarketType": market_type, "closed": False, "line": line,
        "description": desc,
        "marketSides": [{"long": True, "team": None, "description": "Over"},
                        {"long": False, "team": None, "description": "Under"}],
    }
    bbo = {"longQuote": {"value": "0.5000"}, "shortQuote": {"value": "0.5200"},
          "bestBid": {"value": "0.4900"}, "state": "MARKET_STATE_OPEN"}
    return {"event": event, "market": market, "bbo": bbo}


def test_kalshi_game_total_happy_path():
    t, reject = ti.normalize_kalshi_total("atp", "games", _kalshi_total_market())
    assert reject is None
    assert t.line == 47.5
    assert {t.player_a, t.player_b} == {"alexander zverev", "ben shelton"}


def test_kalshi_total_rejects_line_disagreement_with_floor_strike():
    mk = _kalshi_total_market(line=47.5)
    mk["floor_strike"] = 40.5
    t, reject = ti.normalize_kalshi_total("atp", "games", mk)
    assert t is None
    assert "floor_strike" in reject.reason


def test_polymarket_game_total_happy_path():
    t, reject = ti.normalize_polymarket_total("atp", "games", _pm_total_entry())
    assert reject is None
    assert t.line == 47.5


def test_kalshi_and_polymarket_game_total_agree_on_match_key():
    k, _ = ti.normalize_kalshi_total("atp", "games", _kalshi_total_market())
    p, _ = ti.normalize_polymarket_total("atp", "games", _pm_total_entry())
    assert k.match_key == p.match_key


def test_total_sets_and_game_total_never_share_a_match_key():
    """The one that matters most, per every prior sport's totals section:
    two different units on the same match/line must never collide."""
    games, _ = ti.normalize_kalshi_total("atp", "games", _kalshi_total_market(unit="games", line=4.5))
    sets, _ = ti.normalize_kalshi_total("atp", "sets", _kalshi_total_market(unit="sets", line=4.5))
    assert games.match_key != sets.match_key


# --------------------------------------------------------------------------
# game spread / set spread — the pos/neg-reads-backwards gotcha, BOTH
# orientations, exactly the adversarial case every other spread family
# here is tested against.
# --------------------------------------------------------------------------

def _kalshi_spread_market(unit="games", player="Alexander Zverev", other="Ben Shelton",
                          line=4.5, occurrence="2026-09-14T02:00:00Z",
                          event_ticker="KXATPGSPREAD-26SEP13ZVESHE"):
    if unit == "games":
        rules = (f"If the game differential in favor of {player} across the "
                f"full match is above {line} games in the {player} vs {other} "
                f"professional tennis match in the 2026 US Open Men Singles "
                f"Final, then the market resolves to Yes.")
    else:
        rules = (f"If {player} wins by over {line} sets in the {player} vs "
                f"{other} professional tennis match in the 2026 US Open Men "
                f"Singles Final, then the market resolves to Yes.")
    return {
        "ticker": f"{event_ticker}-{player[:3].upper()}{int(line + 0.5)}",
        "event_ticker": event_ticker,
        "rules_primary": rules,
        "floor_strike": line, "strike_type": "greater",
        "occurrence_datetime": occurrence,
        "yes_ask_dollars": "0.4500", "no_ask_dollars": "0.5700",
        "yes_bid_dollars": "0.4400", "no_bid_dollars": "0.5600",
        "yes_ask_size_fp": "50",
    }


def _pm_spread_entry(unit="games", subject="Alexander Zverev", other="Ben Shelton",
                     line=4.5, subject_is_long=True, slug=None,
                     ticker="atp-zveale-shebe1-2026-09-13", start_time="2026-09-13T21:00:00Z"):
    """`subject`/`subject_is_long`: which player must win by more than
    `line`, and whether that player is the long side. 2026-10-09 "covers a
    +/-L" wording: the description always names the LONG player (Zverev
    here) - "Zverev covers -L" when Zverev is the one who must win by more
    than L, "Zverev covers +L" (== NOT "Shelton wins by more than L") when
    it's Shelton."""
    market_type = (ti.polymarket_client.TENNIS_GAME_SPREAD_TYPE if unit == "games"
                  else ti.polymarket_client.TENNIS_SET_SPREAD_TYPE)
    sign = "-" if subject_is_long else "+"
    seg = "gs" if unit == "games" else "ss"
    slug = slug or (f"asc-atp-zveale-shebe1-2026-09-13-{seg}-"
                    f"{'neg' if sign == '-' else 'pos'}-{str(line).replace('.', 'pt')}")
    long_player, short_player = ("Alexander Zverev", "Ben Shelton")
    desc = (f"This market will settle to Yes if {long_player} covers a {sign}{line} "
           f"game spread against {short_player} across the full Alexander Zverev "
           f"vs. Ben Shelton ATP match scheduled for September 13, 2026." if unit == "games" else
           f"This market will settle to Yes if {long_player} covers a {sign}{line} "
           f"set spread against {short_player} in the Alexander Zverev vs. Ben "
           f"Shelton ATP match scheduled for September 13, 2026.")
    event = {
        "ticker": ticker, "slug": slug, "startTime": start_time, "period": "NS",
        "teams": [{"safeName": long_player, "abbreviation": "zveale"},
                 {"safeName": short_player, "abbreviation": "shebe1"}],
    }
    signed_line = -line if subject_is_long else line
    market = {
        "slug": slug, "sportsMarketType": market_type, "closed": False, "line": signed_line,
        "description": desc,
        "marketSides": [
            {"long": True, "team": {"name": long_player}, "description": f"{signed_line:+.2f}"},
            {"long": False, "team": {"name": short_player}, "description": f"{-signed_line:+.2f}"},
        ],
    }
    bbo = {"longQuote": {"value": "0.4500"}, "shortQuote": {"value": "0.5700"},
          "bestBid": {"value": "0.4400"}, "state": "MARKET_STATE_OPEN"}
    return {"event": event, "market": market, "bbo": bbo}


def test_kalshi_game_spread_happy_path():
    s, reject = ti.normalize_kalshi_spread("atp", "games", _kalshi_spread_market())
    assert reject is None
    assert s.player == "alexander zverev"
    assert s.line == 4.5


def test_polymarket_game_spread_subject_is_the_long_side():
    entry = _pm_spread_entry(subject="Alexander Zverev", subject_is_long=True)
    s, reject = ti.normalize_polymarket_spread("atp", "games", entry)
    assert reject is None
    assert s.subject_is_long is True
    assert s.sides["cover"].ask == 0.45  # long_ask
    assert s.sides["no_cover"].ask == 0.57  # short_ask


def test_polymarket_game_spread_subject_is_the_short_side():
    """The critical adversarial case: the slug's anchor (long side) is
    Zverev, but THIS market's subject (per the literal description) is
    Shelton - `subject_is_long` must correctly flip to False, not default
    to "long is always the subject"."""
    entry = _pm_spread_entry(subject="Ben Shelton", subject_is_long=False,
                             slug="asc-atp-zveale-shebe1-2026-09-13-gs-pos-4pt5")
    s, reject = ti.normalize_polymarket_spread("atp", "games", entry)
    assert reject is None
    assert s.subject_is_long is False
    assert s.player == "ben shelton"
    assert s.sides["cover"].ask == 0.57  # short_ask (Shelton is short)
    assert s.sides["no_cover"].ask == 0.45  # long_ask


def test_kalshi_and_polymarket_game_spread_agree_on_match_key():
    k, _ = ti.normalize_kalshi_spread("atp", "games", _kalshi_spread_market())
    p, _ = ti.normalize_polymarket_spread("atp", "games", _pm_spread_entry())
    assert k.match_key == p.match_key


def test_spread_rejects_subject_neither_side():
    mk = _kalshi_spread_market()
    mk["rules_primary"] = mk["rules_primary"].replace("Alexander Zverev", "Someone Else", 1)
    s, reject = ti.normalize_kalshi_spread("atp", "games", mk)
    assert s is None
    assert "neither side" in reject.reason


# --------------------------------------------------------------------------
# set winner
# --------------------------------------------------------------------------

def _kalshi_set_winner_market(player, other, set_number=1,
                              event_ticker="KXATPSETWINNER-26SEP13ZVESHE-1",
                              occurrence="2026-09-14T02:00:00Z"):
    return {
        "ticker": f"{event_ticker}-{player[:3].upper()}",
        "event_ticker": event_ticker,
        "rules_primary": (
            f"If {player} wins set {set_number} in the {player} vs {other} "
            f"professional tennis match in the 2026 US Open Men Singles "
            f"Final, then the market resolves to Yes."),
        "occurrence_datetime": occurrence,
        "yes_ask_dollars": "0.5500", "no_ask_dollars": "0.4700",
        "yes_bid_dollars": "0.5300", "no_bid_dollars": "0.4500",
        "yes_ask_size_fp": "50",
    }


def _pm_set_winner_entry(anchor="Alexander Zverev", other="Ben Shelton", set_number=1,
                         slug="astatc-atp-zveale-shebe1-2026-09-13-sw1",
                         ticker="atp-zveale-shebe1-2026-09-13", start_time="2026-09-13T21:00:00Z"):
    event = {
        "ticker": ticker, "slug": slug, "startTime": start_time, "period": "NS",
        "teams": [{"safeName": anchor, "abbreviation": "zveale"},
                 {"safeName": other, "abbreviation": "shebe1"}],
    }
    market = {
        "slug": slug,
        "sportsMarketType": ti.polymarket_client.TENNIS_SET_WINNER_TYPES[set_number],
        "closed": False,
        "description": (f"This market will settle to the winner of Set "
                       f"{set_number} in the Alexander Zverev vs. Ben "
                       f"Shelton ATP match scheduled for September 13, 2026."),
        "marketSides": [
            {"long": True, "team": {"name": anchor}, "description": "Yes"},
            {"long": False, "team": {"name": anchor}, "description": "No"},
        ],
    }
    bbo = {"longQuote": {"value": "0.5500"}, "shortQuote": {"value": "0.4700"},
          "bestBid": {"value": "0.5300"}, "state": "MARKET_STATE_OPEN"}
    return {"event": event, "market": market, "bbo": bbo, "set_number": set_number}


def test_kalshi_set_winner_happy_path_groups_two_sibling_markets():
    markets = [_kalshi_set_winner_market("Alexander Zverev", "Ben Shelton"),
              _kalshi_set_winner_market("Ben Shelton", "Alexander Zverev")]
    sw, reject = ti.normalize_kalshi_set_winner("atp", markets)
    assert reject is None
    assert sw.set_number == 1
    assert set(sw.sides) == {"alexander zverev", "ben shelton"}


def test_kalshi_set_winner_rejects_disagreeing_set_numbers():
    markets = [_kalshi_set_winner_market("Alexander Zverev", "Ben Shelton", set_number=1),
              _kalshi_set_winner_market("Ben Shelton", "Alexander Zverev", set_number=2,
                                        event_ticker="KXATPSETWINNER-26SEP13ZVESHE-2")]
    sw, reject = ti.normalize_kalshi_set_winner("atp", markets)
    assert sw is None
    assert "disagree" in reject.reason


def test_polymarket_set_winner_happy_path_bridges_the_other_player():
    """The other player has NO team tag anywhere on this market - it must
    come from the event's own `teams` list (_pm_players), the same bridge
    CFB/NFL use for team-total/overtime."""
    sw, reject = ti.normalize_polymarket_set_winner("atp", _pm_set_winner_entry())
    assert reject is None
    assert set(sw.sides) == {"alexander zverev", "ben shelton"}
    assert sw.sides["alexander zverev"].ask == 0.55
    assert sw.sides["ben shelton"].ask == 0.47  # 1 - short_ask... actually short_ask itself


def test_kalshi_and_polymarket_set_winner_agree_on_match_key():
    k, _ = ti.normalize_kalshi_set_winner(
        "atp", [_kalshi_set_winner_market("Alexander Zverev", "Ben Shelton"),
               _kalshi_set_winner_market("Ben Shelton", "Alexander Zverev")])
    p, _ = ti.normalize_polymarket_set_winner("atp", _pm_set_winner_entry())
    assert k.match_key == p.match_key


def test_set_1_and_set_2_never_share_a_match_key():
    """Two different propositions on the same match must never collide,
    same discipline as F5 winner's team/tie collision test elsewhere."""
    set1, _ = ti.normalize_kalshi_set_winner(
        "atp", [_kalshi_set_winner_market("Alexander Zverev", "Ben Shelton", set_number=1),
               _kalshi_set_winner_market("Ben Shelton", "Alexander Zverev", set_number=1)])
    set2, _ = ti.normalize_kalshi_set_winner(
        "atp", [_kalshi_set_winner_market("Alexander Zverev", "Ben Shelton", set_number=2,
                                          event_ticker="KXATPSETWINNER-26SEP13ZVESHE-2"),
               _kalshi_set_winner_market("Ben Shelton", "Alexander Zverev", set_number=2,
                                         event_ticker="KXATPSETWINNER-26SEP13ZVESHE-2")])
    assert set1.match_key != set2.match_key


def test_polymarket_set_winner_rejects_wrong_set_number_in_description():
    entry = _pm_set_winner_entry(set_number=1)
    entry["market"]["sportsMarketType"] = ti.polymarket_client.TENNIS_SET_WINNER_TYPES[2]
    entry["set_number"] = 2
    sw, reject = ti.normalize_polymarket_set_winner("atp", entry)
    assert sw is None
    assert "!=" in reject.reason


# --- 2026-10-11: ATP Challenger match winners (KXATPCHALLENGERMATCH) ---

def test_atp_match_ingest_also_reads_the_challenger_series(monkeypatch):
    asked = []
    monkeypatch.setattr(ti.kalshi_client, "list_markets",
                        lambda series_ticker, status=None: asked.append(series_ticker) or [])
    monkeypatch.setattr(ti.polymarket_client, "list_tennis_matches", lambda *a, **k: [])
    ti.ingest_matches("atp")
    assert asked == ["KXATPMATCH", "KXATPCHALLENGERMATCH"]
    asked.clear()
    ti.ingest_matches("wta")
    assert asked == ["KXWTAMATCH"]


def test_challenger_rules_text_parses_like_main_tour():
    rules = ("If Leonardo Suarez wins the Suarez vs Huertas Del Pino Cordova "
             "professional tennis match in the 2026 ATP Challenger Santa Cruz 2 "
             "Qualification Round 1 after a ball has been played, then the "
             "market resolves to Yes.")
    m = ti._KALSHI_MATCH_RE.search(rules)
    assert m and m.group("player") == "Leonardo Suarez"
