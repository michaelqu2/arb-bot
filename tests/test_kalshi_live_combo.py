import asyncio

from bot import config, kalshi_live_combo as klc
from bot.kalshi_orderbook import OrderBook


def _m(ticker, event, floor=None):
    return {"ticker": ticker, "event_ticker": event, "strike_type": "greater", "floor_strike": floor}


EV = "26OCT17NDBYU"
GAME = f"KXNCAAFGAME-{EV}-ND"
SP2, SP3 = f"KXNCAAFSPREAD-{EV}-ND2", f"KXNCAAFSPREAD-{EV}-ND3"
BOOKS = {
    "KXNCAAFGAME": [_m(GAME, f"KXNCAAFGAME-{EV}")],
    "KXNCAAFSPREAD": [_m(SP3, f"KXNCAAFSPREAD-{EV}", 2.5), _m(SP2, f"KXNCAAFSPREAD-{EV}", 1.5)],
    "KXMLBF5": [_m(f"KXMLBF5-{EV}-ND", f"KXMLBF5-{EV}")],
}


def _lm(series_ticker):
    return BOOKS.get(series_ticker, [])


def test_structure_pairs_ladder_low_yes_high_no_and_own_series_moneyline():
    combos = klc.build_structure(_lm)
    pairs = {(c[0], c[2], c[3], c[4], c[5]) for c in combos}
    assert ("KXNCAAFSPREAD", SP2, "yes", SP3, "no") in pairs
    assert ("KXNCAAFSPREAD", SP3, "yes", SP2, "no") not in pairs
    assert ("KXNCAAFSPREAD+ML", GAME, "yes", SP2, "no") in pairs
    assert not any("KXMLBF5" in c[2] for c in combos)


def _book(ticker, yes_ask_c=None, no_ask_c=None, qty=5):
    b = OrderBook(ticker)
    # a YES ask at p comes from a NO bid at 100-p, and vice versa
    b.apply_snapshot({"no": [[100 - yes_ask_c, qty]] if yes_ask_c else [],
                      "yes": [[100 - no_ask_c, qty]] if no_ask_c else []}, seq=1)
    return b


class Trader:
    def __init__(self):
        self.calls = []

    def try_pair(self, *a):
        self.calls.append(a)


def _run(scanner, books):
    async def go():
        for b in books:
            scanner.on_change(b)
        await asyncio.sleep(0.05)
    asyncio.run(go())


def test_positive_live_edge_is_handed_to_the_trader(monkeypatch):
    monkeypatch.setattr(config, "KALSHI_COMBO_MIN_EDGE", 0.01)
    tr = Trader()
    sc = klc.LiveComboScanner(klc.build_structure(_lm), tr)
    _run(sc, [_book(GAME, yes_ask_c=60), _book(SP2, no_ask_c=30), _book(SP3, no_ask_c=45)])
    assert [(c[1], c[3]) for c in tr.calls] == [(GAME, SP2)]
    assert tr.calls[0][2] == "yes" and tr.calls[0][4] == "no"


def test_no_edge_dust_or_missing_leg_is_not_traded(monkeypatch):
    monkeypatch.setattr(config, "KALSHI_COMBO_MIN_EDGE", 0.01)
    tr = Trader()
    sc = klc.LiveComboScanner(klc.build_structure(_lm), tr)
    _run(sc, [_book(GAME, yes_ask_c=66), _book(SP2, no_ask_c=33)])        # no edge
    sc1 = klc.LiveComboScanner(klc.build_structure(_lm), tr)
    _run(sc1, [_book(GAME, yes_ask_c=60), _book(SP2, no_ask_c=30, qty=0.5)])  # dust
    sc2 = klc.LiveComboScanner(klc.build_structure(_lm), tr)
    _run(sc2, [_book(GAME, yes_ask_c=60)])                               # other leg unseen
    assert tr.calls == []


def test_small_positive_edge_is_logged_but_not_traded(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "KALSHI_COMBO_MIN_EDGE", 0.05)
    monkeypatch.setattr(config, "KALSHI_LIVE_COMBO_LOG_EVERY_S", 5)
    tr = Trader()
    p = tmp_path / "s.jsonl"
    sc = klc.LiveComboScanner(klc.build_structure(_lm), tr, log_path=lambda: str(p))
    _run(sc, [_book(GAME, yes_ask_c=60), _book(SP2, no_ask_c=35), _book(SP2, no_ask_c=34)])
    assert tr.calls == [] and sc.sightings == 2
    assert len(p.read_text().splitlines()) == 1        # rate-limited per pair


def test_unchanged_best_ask_is_not_re_priced(monkeypatch):
    monkeypatch.setattr(config, "KALSHI_COMBO_MIN_EDGE", 0.5)
    sc = klc.LiveComboScanner(klc.build_structure(_lm), Trader())
    _run(sc, [_book(GAME, yes_ask_c=60), _book(SP2, no_ask_c=30), _book(SP2, no_ask_c=30)])
    assert sc.sightings == 1


# ------------------------------------------------------------- player props
PEV = "KXNFLRECYDS-26OCT25DENARI"
HIG40, HIG50 = f"{PEV}-ARIEHIGGINS84-40", f"{PEV}-ARIEHIGGINS84-50"
FRA40, FRA50 = f"{PEV}-DENTFRANKLIN11-40", f"{PEV}-DENTFRANKLIN11-50"
def _pm(ticker, floor, who):
    m = _m(ticker, PEV, floor)
    m["rules_primary"] = (f"If {who} records {int(floor + 0.5)}+ receiving yards in the Denver vs "
                          "Arizona Pro Football game originally scheduled for Oct 25, 2026, then the market resolves to Yes.")
    return m


PROP_BOOKS = {"KXNFLRECYDS": [_pm(HIG40, 39.5, "Marvin Harrison"), _pm(HIG50, 49.5, "Marvin Harrison"),
                              _pm(FRA40, 39.5, "Troy Franklin"), _pm(FRA50, 49.5, "Troy Franklin")]}


def _plm(series_ticker):
    return PROP_BOOKS.get(series_ticker, [])


def test_prop_ladders_never_pair_two_players():
    combos = klc.build_structure(_plm)
    pairs = {(c[2], c[4]) for c in combos}
    assert pairs == {(HIG40, HIG50), (FRA40, FRA50)}
    assert all(c[3] == "yes" and c[5] == "no" and c[1] == 0.07 for c in combos)


def test_prop_sightings_are_watch_only_unless_switched_on(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "KALSHI_COMBO_MIN_EDGE", 0.01)
    monkeypatch.setattr(config, "KALSHI_COMBO_PROPS_LIVE", False)
    tr = Trader()
    p = tmp_path / "s.jsonl"
    sc = klc.LiveComboScanner(klc.build_structure(_plm), tr, log_path=lambda: str(p))
    _run(sc, [_book(HIG40, yes_ask_c=60), _book(HIG50, no_ask_c=30)])
    assert tr.calls == [] and sc.sightings == 1 and p.read_text().strip()
    monkeypatch.setattr(config, "KALSHI_COMBO_PROPS_LIVE", True)
    sc2 = klc.LiveComboScanner(klc.build_structure(_plm), tr)
    _run(sc2, [_book(HIG40, yes_ask_c=60), _book(HIG50, no_ask_c=30)])
    assert [(c[1], c[3]) for c in tr.calls] == [(HIG40, HIG50)]



def test_ladder_guard_refuses_rungs_whose_rules_differ_beyond_the_number():
    a = _pm(HIG40, 39.5, "Marvin Harrison")
    b = _pm(HIG50, 49.5, "Someone Else")          # same ticker stem, different subject
    assert klc.generic_ladder_combos("KXNFLRECYDS", [a, b]) == []


def test_less_than_ladder_pairs_yes_higher_cap_with_no_lower_cap():
    ev = "KXHIGHNY-26OCT21"
    def m(t, cap):
        return {"ticker": f"{ev}-{t}", "event_ticker": ev, "strike_type": "less", "cap_strike": cap,
                "rules_primary": f"If the high temperature in NYC is below {cap} degrees on Oct 21, 2026, Yes."}
    combos = klc.generic_ladder_combos("KXHIGHNY", [m("T60", 60), m("T65", 65)])
    assert [(c[2], c[3], c[4], c[5]) for c in combos] == [(f"{ev}-T65", "yes", f"{ev}-T60", "no")]
