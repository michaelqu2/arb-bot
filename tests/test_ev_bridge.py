import pytest
from types import SimpleNamespace as NS

from bot import ev_bridge as br, ev_screener as es

NOW = 1_800_000_000.0


def _m(family, sharp, sides, venue="kalshi", sport="nfl"):
    return NS(family=family, sharp_record=sharp, venue=venue, sport=sport, match_key=f"{family}|k",
              venue_record=NS(sides={k: NS(ask=v, ref=f"T-{k}") for k, v in sides.items()}))


def test_moneyline_total_spread_team_total_map_to_the_same_bet():
    g = NS(sides={"bills": 1, "chiefs": 1}, away="bills", home="chiefs", event_ref="E1")
    assert br.odd_map(_m("game", g, {})) == {"bills": ("points-away-game-ml-away", None),
                                              "chiefs": ("points-home-game-ml-home", None)}
    t = NS(sides={"over": 1, "under": 1}, line=47.5, event_ref="E1")
    assert br.odd_map(_m("total", t, {}))["under"] == ("points-all-game-ou-under", 47.5)
    # the AWAY team -3.5: cover = away -3.5, no_cover = home +3.5
    sp = NS(sides={}, away="bills", home="chiefs", team="bills", line=-3.5, event_ref="E1")
    assert br.odd_map(_m("spread", sp, {})) == {"cover": ("points-away-game-sp-away", -3.5),
                                                 "no_cover": ("points-home-game-sp-home", 3.5)}
    tt = NS(sides={}, away="bills", home="chiefs", team="chiefs", line=24.5, event_ref="E1")
    assert br.odd_map(_m("team_total", tt, {}))["yes"] == ("points-home-game-ou-over", 24.5)
    # a team that is neither side -> nothing (never a guess)
    bad = NS(sides={}, away="bills", home="chiefs", team="jets", line=1.5, event_ref="E1")
    assert br.odd_map(_m("spread", bad, {})) == {}


def test_tennis_keeps_away_home_from_the_side_order():
    # tennis records sort .away/.home by name; the sides dict keeps (away, home)
    s = NS(sides={"zverev": 1, "alcaraz": 1}, away="alcaraz", home="zverev", event_ref="E9")
    assert br.odd_map(_m("match", s, {}))["zverev"][0] == "points-away-game-ml-away"


def test_publish_load_overlay_and_screen_as_an_extra_book():
    g = NS(sides={"bills": 1, "chiefs": 1}, away="bills", home="chiefs", event_ref="E1")
    m = _m("game", g, {"bills": 0.40, "chiefs": 0.58})
    assert br.publish([m], now=NOW) == 2
    q = br.load(NOW + 60)
    assert {x["odd_id"] for x in q} == {"points-away-game-ml-away", "points-home-game-ml-home"}
    assert br.load(NOW + br.PREGAME_MAX_AGE_S + 1) == []
    ev = {"eventID": "E1", "leagueID": "NFL", "status": {"startsAt": "2027-01-01T18:00:00Z"},
          "teams": {"home": {"names": {"long": "Chiefs"}}, "away": {"names": {"long": "Bills"}}},
          "odds": {"points-home-game-ml-home": {"byBookmaker": {"pinnacle": {"odds": "-110"}, "circa": {"odds": "-110"}}},
                   "points-away-game-ml-away": {"byBookmaker": {"pinnacle": {"odds": "-110"}, "circa": {"odds": "-110"}}}}}
    assert br.overlay([ev], q) == 2
    bets, _ = es.scan_event(ev, sharp_books=["pinnacle", "circa"], now=NOW + 60)
    [b] = [x for x in bets if x["book"] == "kalshi_bot"]
    # fair 50% vs a 40c ask, after Kalshi's 0.07 x P x (1-P) fee
    assert b["selection"] == "Bills" and abs(b["fair_p"] - 0.5) < 1e-9
    assert abs(b["ev"] - (0.5 / (0.40 + 0.07 * 0.4 * 0.6) - 1)) < 1e-3


def test_live_quotes_expire_fast_and_are_throttled():
    s = NS(sides={"over": 1, "under": 1}, line=47.5, event_ref="E2")
    m = _m("total", s, {"over": 0.5, "under": 0.52})
    assert br.publish([m], now=NOW, live=True) == 2
    assert br.publish([m], now=NOW + 0.5, live=True) == 0          # throttled
    assert len(br.load(NOW + 30)) == 2
    assert br.load(NOW + br.LIVE_MAX_AGE_S + 1) == []


def test_bot_placed_bet_is_imported_into_the_simulation():
    from bot import screener_sim as ss
    g = NS(sides={"bills": 1, "chiefs": 1}, away="bills", home="chiefs", event_ref="E1")
    m = _m("game", g, {})
    assert br.log_placed(7, m, "bills", 0.40, 0.5, 0.2, 3.0, True, "pregame", now=NOW)
    fair = [{"event_id": "E1", "league": "NFL", "event": "Bills @ Chiefs", "start_ts": NOW + 86400, "market": "Moneyline",
             "bet_type": "ml", "live": False, "n_sharp": 2,
             "a": {"odd_id": "points-away-game-ml-away", "line": None, "selection": "Bills", "fair_p": 0.5, "bet_key": "E1|a|"},
             "b": {"odd_id": "points-home-game-ml-home", "line": None, "selection": "Chiefs", "fair_p": 0.5, "bet_key": "E1|b|"}}]
    ss.ensure()
    assert ss.import_bot_bets(fair, NOW + 30) == 1
    assert ss.import_bot_bets(fair, NOW + 60) == 0          # once only
    from bot import db
    with db.get_conn() as c:
        row = c.execute("SELECT source, book, stake, selection FROM sim_bets WHERE side_key = 'bot|7'").fetchone()
    assert row == ("bot", "kalshi_bot", 3.0, "Bills")


def test_kalshi_contract_side_guards_a_missing_no_flag():
    from types import SimpleNamespace as N
    from bot import ev_bridge
    yes, no = N(ref="T1", kalshi_side="yes"), N(ref="T1", kalshi_side="yes")   # flag forgotten on "no"
    rec = N(sides={"yes": yes, "no": no})
    assert ev_bridge.kalshi_contract_side(rec, "no", no) == "no"
    assert ev_bridge.kalshi_contract_side(rec, "yes", yes) == "yes"
    # moneyline: two different tickers, both bought as YES
    a, b = N(ref="G-A", kalshi_side="yes"), N(ref="G-B", kalshi_side="yes")
    assert ev_bridge.kalshi_contract_side(N(sides={"a": a, "b": b}), "b", b) == "yes"
    # reconstructed spread cover = NO on the other team's ticker: kept as set
    cov, nc = N(ref="S-OTHER", kalshi_side="no"), N(ref="S-OWN", kalshi_side="yes")
    rec = N(sides={"cover": cov, "no_cover": nc})
    assert ev_bridge.kalshi_contract_side(rec, "cover", cov) == "no"
    assert ev_bridge.kalshi_contract_side(rec, "no_cover", nc) == "yes"


def test_strip_kalshi_fee_inverts_the_fee():
    for p in (0.05, 0.3, 0.5, 0.77, 0.95):
        eff = p + 0.07 * p * (1 - p)
        assert abs(br.strip_kalshi_fee(eff) - p) < 1e-9


def test_merge_kalshi_folds_the_feed_copy_into_one_kalshi_book():
    ev = {"eventID": "E", "links": {"bookmakers": {"kalshi": "https://kalshi.com/x"}}, "odds": {
        # feed only: becomes kalshi_bot at the raw ask, fee taken back out
        "a": {"byBookmaker": {"kalshi": {"odds": "-122.22", "available": True, "spread": "3.5"},
                              "fanduel": {"odds": "-110"}}},
        # bot and feed: the bot's direct read wins, feed copy dropped
        "b": {"byBookmaker": {"kalshi": {"odds": "+150"}, "kalshi_bot": {"odds": "+140", "botRef": "T"}}},
        # feed copy marked unavailable: dropped, nothing added
        "c": {"byBookmaker": {"kalshi": {"odds": "+150", "available": False}}},
    }}
    assert br.merge_kalshi([ev]) == 1
    a = ev["odds"]["a"]["byBookmaker"]
    assert "kalshi" not in a and a["kalshi_bot"]["feedCopy"] is True and a["kalshi_bot"]["spread"] == "3.5"
    p_eff = 122.22 / 222.22
    p_raw = 100 / (100 + abs(float(a["kalshi_bot"]["odds"]))) if float(a["kalshi_bot"]["odds"]) > 0 else \
        abs(float(a["kalshi_bot"]["odds"])) / (100 + abs(float(a["kalshi_bot"]["odds"])))
    assert abs(p_raw + 0.07 * p_raw * (1 - p_raw) - p_eff) < 1e-4
    assert ev["odds"]["b"]["byBookmaker"] == {"kalshi_bot": {"odds": "+140", "botRef": "T"}}
    assert ev["odds"]["c"]["byBookmaker"] == {}
    assert ev["links"]["bookmakers"]["kalshi_bot"] == "https://kalshi.com/x"
    assert br.merge_kalshi([ev]) == 0   # idempotent


def test_merged_feed_copy_pays_the_fee_once():
    from bot import ev_screener as es
    ev = {"odds": {"a": {"byBookmaker": {"kalshi": {"odds": "+100"}}}}}
    feed_dec = es.eff_decimal("kalshi", 2.0)            # fee already in the feed price
    br.merge_kalshi([ev])
    bot_dec = es.american_to_decimal(ev["odds"]["a"]["byBookmaker"]["kalshi_bot"]["odds"])
    assert abs(es.eff_decimal("kalshi_bot", bot_dec) - feed_dec) < 1e-3   # odds string rounded to 0.01


def test_nhl_team_total_feed_price_is_not_fee_stripped():
    from bot import ev_bridge as b
    ev = {"leagueID": "NHL", "odds": {
        "points-home-game-ou-over": {"byBookmaker": {"kalshi": {"odds": "+100", "available": True}}},
        "points-all-game-ou-over": {"byBookmaker": {"kalshi": {"odds": "+100", "available": True}}}}}
    b.merge_kalshi([ev])
    tt = ev["odds"]["points-home-game-ou-over"]["byBookmaker"]["kalshi_bot"]["odds"]
    tot = ev["odds"]["points-all-game-ou-over"]["byBookmaker"]["kalshi_bot"]["odds"]
    from bot.ev_screener import american_to_decimal
    assert 1 / american_to_decimal(tt) == pytest.approx(0.50, abs=1e-3)     # kept as-is
    assert 1 / american_to_decimal(tot) < 0.49                               # fee taken out
