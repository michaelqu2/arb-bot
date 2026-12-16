"""bot/live_pick6.py: DraftKings Pick6 live lines vs the live books."""
from bot import live_pick6 as lp

NOW = 1_000_000.0


def _card(live=True, paused=False, line=23.5, sel=((1, "1.0"), (2, "0.9")), name="Brandon Ingram", market="Points", promo=1):
    return {"cards-1-1": {"pickSixMarketById": {"7": {"name": market, "propositionNameById": {"1": "More", "2": "Less"}}},
                          "entityInfoByDkId": {"5": {"fullName": name}},
                          "pickCardByPickableId": {"9": {"entities": [{"dkId": 5, "compIds": [3]}], "activePickableMarkets": [
                              {"pickSixMarketId": 7, "targetValue": line, "isLive": live, "isPaused": paused, "promoPickTypeId": promo, "liveStatValue": 11,
                               "activeSelections": [{"statLinePropositionId": k, "standingsMultiplier": v} for k, v in sel]}]}}}}


def _prop(quotes=None):
    q = quotes or {"fanduel": [23.5, .48, NOW - 5], "draftkings": [23.5, .50, NOW - 20], "caesars": [24.5, .45, NOW - 5]}
    return {"k": {"key": "E|points-BRANDON_INGRAM_1_NBA-game-ou-over", "event_id": "E", "odd_id": "points-BRANDON_INGRAM_1_NBA-game-ou-over",
                  "league": "NBA", "player": "Brandon Ingram", "game": "LAC @ PHX", "live": True, "period": "", "quotes": q}}


def test_only_open_live_lines_are_read():
    assert [(x["line"], x["mult_over"], x["mult_under"], x["now_stat"]) for x in lp.parse("NBA", _card())] == [(23.5, 1.0, 0.9, 11.0)]
    for c in (_card(live=False), _card(paused=True), _card(promo=2), _card(market="Fantasy Points")):
        assert lp.parse("NBA", c) == []


def test_each_side_priced_at_exactly_that_number_with_its_payout():
    rows = lp.price_lines(lp.parse("NBA", _card()), _prop(), NOW, 0.55)
    by = {r["side"]: r for r in rows}
    assert abs(by["over"]["p"] - .49) < 1e-9 and by["over"]["n"] == 2                     # caesars at 24.5 is not used
    assert abs(by["under"]["edge"] - (.51 * .9 / .55 - 1)) < 1e-9


def test_no_book_at_the_number_or_stale_prices_means_no_row():
    assert lp.price_lines(lp.parse("NBA", _card(line=30.5)), _prop(), NOW, .55) == []
    assert lp.price_lines(lp.parse("NBA", _card()), _prop({"fanduel": [23.5, .48, NOW - 300]}), NOW, .55) == []


def test_recorded_once_then_followed_and_graded():
    rec = lp.Recorder()
    lines = lp.parse("NBA", _card())
    rows = lp.price_lines(lines, _prop(), NOW, 0.45)          # generous break-even so both sides are +EV
    rec.record(rows, lines, NOW)
    rec.record(rows, lines, NOW + 5)
    with lp.bt._lock:
        n = lp.conn().execute("SELECT COUNT(*) FROM live_picks").fetchone()[0]
    assert n == 2
    for t in (11, 31, 61, 301):
        rec.record(rows if t < 60 else [], lines if t < 60 else [], NOW + t)
    with lp.bt._lock:
        m = lp.conn().execute("SELECT marks, marks_done FROM live_picks WHERE side='over'").fetchone()
    import json
    mk = json.loads(m[0])
    assert m[1] == 1 and mk["10"]["still"] and mk["60"] == {"p": None, "n": None, "still": False, "pb": None, "px": None} and mk["5"]["still"]
    got = lp.settle(NOW + 4 * 3600, fetch=lambda ids: [{"eventID": "E", "odds": {"points-BRANDON_INGRAM_1_NBA-game-ou-over": {"score": 30}}}])
    s = lp.summary()
    assert got == 2 and (s["graded"], s["won"]) == (2, 1) and s["still_30s"] == 1.0


def _rungs():
    return {("NBA", lp.norm_name("Brandon Ingram"), "points", "game"): [
        {"venue": "kalshi", "line": 23.5, "ref": "KX-BI24", "over": "yes", "event_id": "E"},
        {"venue": "kalshi", "line": 24.5, "ref": "KX-BI25", "over": "yes", "event_id": "E"},
        {"venue": "polymarket", "line": 23.5, "ref": "pm-bi-24", "over": "long"}]}


def _lad(r):
    return {"KX-BI24": {"yes": [(0.55, 10)], "no": [(0.48, 10)]},       # mid over = (0.55 + 0.52) / 2 = 0.535
            "KX-BI25": {"yes": [(0.45, 10)], "no": [(0.57, 10)]},
            "pm-bi-24": {"long": [(0.60, 5)], "short": [(0.30, 5)]}}[r["ref"]]   # 0.60 + 0.30 = 0.90 < 1: crossed, ignored


def test_exchange_chance_at_exactly_the_number_and_too_wide_books_skipped():
    x = lp.exch_chance(_rungs()[("NBA", lp.norm_name("Brandon Ingram"), "points", "game")], 23.5, _lad)
    assert x["n"] == 1 and abs(x["p"] - 0.535) < 1e-9
    wide = lambda r: {"yes": [(0.60, 1)], "no": [(0.50, 1)]}             # 1.10: too wide  # noqa: E731
    assert lp.exch_chance(_rungs()[("NBA", lp.norm_name("Brandon Ingram"), "points", "game")], 23.5, wide)["p"] is None


def test_books_and_exchanges_combined_half_half_and_kept_apart():
    rows = lp.price_lines(lp.parse("NBA", _card()), _prop(), NOW, 0.55, _rungs(), _lad)
    o = {r["side"]: r for r in rows}["over"]
    assert abs(o["p_books"] - .49) < 1e-9 and abs(o["p_exch"] - .535) < 1e-9 and abs(o["p"] - (.49 + .535) / 2) < 1e-9
    assert o["n_books"] == 2 and o["n_exch"] == 1 and o["exch"] == {"kalshi": 0.535}


def test_exchange_only_line_still_priced():
    rows = lp.price_lines(lp.parse("NBA", _card(line=24.5)), {}, NOW, 0.55, _rungs(), _lad)
    o = {r["side"]: r for r in rows}["over"]
    assert o["p_books"] is None and abs(o["p_exch"] - .44) < 1e-9 and o["event_id"] == "E"
    assert o["odd_id"].startswith("points-") and o["odd_id"].endswith("-game-ou-over")


def test_alternate_book_line_counts_at_its_number():
    q = {"fanduel": [22.5, .55, NOW - 5], "fanduel@23.5": [23.5, .47, NOW - 5], "pinnacle@23.5": [23.5, .49, NOW - 5]}
    rows = lp.price_lines(lp.parse("NBA", _card()), _prop(q), NOW, 0.55)
    o = {r["side"]: r for r in rows}["over"]
    assert o["n_books"] == 2 and o["n_sharp"] == 1 and abs(o["p_books"] - .48) < 1e-9
