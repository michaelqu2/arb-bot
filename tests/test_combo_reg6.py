import json

from bot import combo_watch as cw


def _r(legs, **k):
    r = {"ts": cw.REG6_TS + 1, "indep_mid": .5, "n_live": 0, "same_game": 0, "n_legs": len(legs), "fill_price": .4,
         "legs": json.dumps([{"ticker": t, "side": "yes", "yes_bid": p - .01, "yes_ask": p + .01} for t, p in legs])}
    r.update(k)
    return r


def test_spread_rules():
    core = _r([("KXNCAAMBSPREAD-26DEC15ABC-AAA3", .80), ("KXNHLSPREAD-26DEC15DEF-DDD2", .75)])
    out = cw.reg6_rows([core])
    assert core in out["sp_core"] and core in out["sp_7092"] and core in out["sp_small"] and core not in out["sp_pro"]
    big = _r([("KXNCAAMBSPREAD-26DEC15ABC-AAA12", .80), ("KXNHLSPREAD-26DEC15DEF-DDD2", .75)])
    assert big not in cw.reg6_rows([big])["sp_core"]                      # line 11.5
    nba = _r([("KXNBASPREAD-26DEC15ABC-AAA3", .80), ("KXNFLSPREAD-26DEC15DEF-DDD2", .75)])
    o = cw.reg6_rows([nba])
    assert nba in o["sp_pro"] and nba not in o["sp_core"]
    live = _r([("KXNCAAMBSPREAD-26DEC15ABC-AAA3", .80), ("KXNHLSPREAD-26DEC15DEF-DDD2", .75)], n_live=1)
    assert all(live not in v for v in cw.reg6_rows([live]).values())   # pre-game only
    early = _r([("KXNCAAMBSPREAD-26DEC15ABC-AAA3", .80), ("KXNHLSPREAD-26DEC15DEF-DDD2", .75)], ts=cw.REG6_TS - 5)
    assert all(early not in v for v in cw.reg6_rows([early]).values())
    assert cw._sp_line("KXNCAAFSPREAD-26DEC04UTAHTTU-UTAH10") == 9.5
