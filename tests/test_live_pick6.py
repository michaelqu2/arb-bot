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
    assert m[1] == 1 and mk["10"]["still"] and mk["60"] == {"p": None, "n": None, "still": False}
    got = lp.settle(NOW + 4 * 3600, fetch=lambda ids: [{"eventID": "E", "odds": {"points-BRANDON_INGRAM_1_NBA-game-ou-over": {"score": 30}}}])
    s = lp.summary()
    assert got == 2 and (s["graded"], s["won"]) == (2, 1) and s["still_30s"] == 1.0
