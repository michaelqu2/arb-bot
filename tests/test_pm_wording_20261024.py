"""Real Polymarket US texts seen 2026-10-24 (full month names, "settle to
Yes if ... scores over", "within two days"): ingest parses them and the
rules checks accept them."""
from bot import cfb_ingest, cfb_resolution, nfl_ingest, nfl_resolution

_TAIL = (" (as of the listing of the event's first instrument). Overtime is included if played. "
         "If the game is delayed, postponed, suspended or otherwise rescheduled to a date and time "
         "not within two days of the originally scheduled date and time, the market will settle to "
         "the last fair market price. Outcome sourced from the relevant governing body.")
CFB_TT = ("This market will settle to Yes if Auburn scores over 13.5 points in the LSU vs Auburn "
          "college football game scheduled for October 24, 2026 at 12:00PM ET" + _TAIL)
CFB_TOTAL = ("This market will settle to Yes if New Hampshire and Merrimack combine for over 41.5 "
             "points in the New Hampshire vs Merrimack college football game scheduled for "
             "October 24, 2026 at 12:00PM ET" + _TAIL)
CFB_OT = ("This market will settle to Yes if overtime is played in the Rutgers vs Northwestern "
          "college football game scheduled for October 24, 2026 at 12:00PM ET (as of the listing "
          "of the event's first instrument). If the game is delayed, postponed, suspended or "
          "otherwise rescheduled to a date and time not within two days of the originally "
          "scheduled date and time, the market will settle to the last fair market price.")
NFL_TT = ("This market will settle to Yes if New Orleans Saints scores over 10.5 points in the "
          "Pittsburgh Steelers vs New Orleans Saints professional football game scheduled for "
          "October 25, 2026 at 9:30AM ET" + _TAIL)


def _all(expected, text):
    return [name for name, rx in expected.items() if not rx.search(text)]


def test_cfb_texts_parse():
    assert cfb_ingest._parse_polymarket_team_total_description(CFB_TT)["line"] == 13.5
    assert cfb_ingest._parse_polymarket_total_description(CFB_TOTAL)["line"] == 41.5
    assert cfb_ingest._PM_OT_DESC_RE.search(CFB_OT)


def test_nfl_team_total_text_parses():
    m = nfl_ingest._PM_TEAM_TOTAL_DESC_RE.search(NFL_TT)
    assert (m.group("team"), m.group("line")) == ("New Orleans Saints", "10.5")


def test_rules_checks_accept_the_new_texts():
    assert _all(cfb_resolution._POLY_TEAM_TOTAL_EXPECTED, CFB_TT) == []
    assert _all(cfb_resolution._POLY_TOTAL_EXPECTED, CFB_TOTAL) == []
    assert _all(cfb_resolution._POLY_OVERTIME_EXPECTED, CFB_OT) == []
    assert _all(nfl_resolution._POLY_TEAM_TOTAL_EXPECTED, NFL_TT) == []


def test_an_unreviewed_window_still_flags():
    bad = CFB_TOTAL.replace("two days", "ten days")
    assert _all(cfb_resolution._POLY_TOTAL_EXPECTED, bad) != []
