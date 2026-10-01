"""
Adversarial tests for bot/tennis_matcher.py — same reject/flag discipline
as every other sport's matcher (ambiguous pairing rejected, not guessed;
disagreement flagged, not silently dropped).
"""

from datetime import date

from bot.tennis_ingest import NormalizedMatch, NormalizedSetWinner, Side
from bot.tennis_matcher import match_matches, match_set_winners, match_flags


def _nm(venue, player_a="alexander zverev", player_b="ben shelton",
       a_ask=0.45, b_ask=0.57, match_date=date(2026, 9, 14)):
    sides = {player_a: Side(side=player_a, ref=f"{venue}-a", bid=None, ask=a_ask,
                            price_source="t"),
            player_b: Side(side=player_b, ref=f"{venue}-b", bid=None, ask=b_ask,
                           price_source="t")}
    return NormalizedMatch(venue=venue, sport="tennis", tour="atp", match_date=match_date,
                           player_a=player_a, player_b=player_b, event_ref=venue,
                           sides=sides, match_key="k", game_key="tennisatpmatch|k")


def test_match_matches_happy_path():
    k, p = _nm("kalshi"), _nm("polymarket_us")
    k.match_key = p.match_key = "same"
    matched, rejects = match_matches([k], [p])
    assert len(matched) == 1
    assert not rejects
    assert matched[0].player_a == "alexander zverev"


def test_match_matches_rejects_player_set_disagreement():
    k = _nm("kalshi", player_a="alexander zverev", player_b="ben shelton")
    p = _nm("polymarket_us", player_a="alexander zverev", player_b="someone else")
    k.match_key = p.match_key = "same"
    matched, rejects = match_matches([k], [p])
    assert not matched
    assert len(rejects) == 1
    assert "differ" in rejects[0].reason


def test_match_matches_rejects_ambiguous_multiple_per_key():
    k1, k2 = _nm("kalshi"), _nm("kalshi")
    p = _nm("polymarket_us")
    k1.match_key = k2.match_key = p.match_key = "same"
    matched, rejects = match_matches([k1, k2], [p])
    assert not matched
    assert "pair by hand" in rejects[0].reason


def test_match_matches_leaves_unmatched_venue_only_records_out_not_rejected():
    k = _nm("kalshi")
    matched, rejects = match_matches([k], [])
    assert not matched
    assert not rejects


def test_match_flags_disagreement_on_large_ask_gap():
    k = _nm("kalshi", a_ask=0.30, b_ask=0.72)
    p = _nm("polymarket_us", a_ask=0.60, b_ask=0.42)
    flags = match_flags(k, p)
    assert any("DISAGREEMENT" in f for f in flags)


def test_match_flags_missing_ask_flagged():
    k = _nm("kalshi", a_ask=None)
    p = _nm("polymarket_us")
    flags = match_flags(k, p)
    assert any("missing a live ask" in f for f in flags)


def test_match_flags_drops_a_stale_no_ask_note_once_a_live_price_arrives():
    """REAL BUG found live 2026-09-13/14: a 'no live ask quoted' note baked
    into .flags at ingest time (e.g. because a rate-limited bbo() call came
    back empty) must stop being reported once update_polymarket() has since
    set a real .ask - live_detector.py never touches .flags itself, so
    match_flags() is the only place that can tell the note is now stale."""
    k, p = _nm("kalshi"), _nm("polymarket_us")
    p.flags = ["alexander zverev: no live ask quoted", "ben shelton: no live ask quoted"]
    # a live tick has since arrived - p's sides already carry a real ask
    # (set by the _nm() fixture above), simulating update_polymarket()
    # having refreshed the price without touching .flags.
    flags = match_flags(k, p)
    assert not any("no live ask quoted" in f for f in flags)


def test_match_flags_keeps_a_no_ask_note_that_is_still_genuinely_true():
    k, p = _nm("kalshi"), _nm("polymarket_us")
    p.sides["alexander zverev"].ask = None
    p.flags = ["alexander zverev: no live ask quoted"]
    flags = match_flags(k, p)
    assert any("polymarket_us: alexander zverev: no live ask quoted" in f for f in flags)


def test_match_flags_keeps_unrelated_stale_notes_untouched():
    """Only 'no (live) ask quoted' notes are re-checked - a genuinely
    different kind of ingest-time note (e.g. the scheduling-quirk flag)
    must keep showing up unchanged, since it isn't about ask availability
    at all and nothing here can tell it's gone stale."""
    k, p = _nm("kalshi"), _nm("polymarket_us")
    p.flags = ["ticker date 2026-09-13 != current occurrence date 2026-09-14 "
              "(match likely rescheduled within the tournament)"]
    flags = match_flags(k, p)
    assert any("rescheduled within the tournament" in f for f in flags)


# --------------------------------------------------------------------------
# set winner — the team/tie-style collision case: two different set
# numbers on the same match must never match against each other even
# though they share a player pair and date.
# --------------------------------------------------------------------------

def _nsw(venue, set_number=1, player_a="alexander zverev", player_b="ben shelton",
        match_date=date(2026, 9, 14)):
    sides = {player_a: Side(side=player_a, ref=f"{venue}-a", bid=None, ask=0.55,
                            price_source="t"),
            player_b: Side(side=player_b, ref=f"{venue}-b", bid=None, ask=0.47,
                           price_source="t")}
    return NormalizedSetWinner(venue=venue, sport="tennis", tour="atp",
                               set_number=set_number, match_date=match_date,
                               player_a=player_a, player_b=player_b, event_ref=venue,
                               sides=sides, match_key=f"tennisatpsetwinner|k|{set_number}",
                               game_key=f"tennisatpsetwinner|k|{set_number}")


def test_set_winner_set_1_and_set_2_never_match_each_other():
    k1 = _nsw("kalshi", set_number=1)
    p2 = _nsw("polymarket_us", set_number=2)
    matched, rejects = match_set_winners([k1], [p2])
    assert not matched
    assert not rejects  # simply no shared key - not even an ambiguity reject


def test_set_winner_happy_path():
    k = _nsw("kalshi", set_number=3)
    p = _nsw("polymarket_us", set_number=3)
    matched, rejects = match_set_winners([k], [p])
    assert len(matched) == 1
    assert matched[0].set_number == 3
    assert not rejects
