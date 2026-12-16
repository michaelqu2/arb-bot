from bot import cdna_map, pick_alert


def _setup(monkeypatch, lad):
    cdna_map._IDX.clear()
    cdna_map._IDX[("e1", "points-X_1_NBA-game-ou-over", 9.5)] = ("SYM", "yes")
    monkeypatch.setattr(cdna_map.CDNA, "ladders", lambda sym, now=None: {"yes": lad} if sym == "SYM" else None)
    monkeypatch.setattr(cdna_map.CDNA, "as_of", lambda sym: 100.0)


def test_single_depth_sizes(monkeypatch):
    _setup(monkeypatch, [(0.50, 1000), (0.51, 500), (0.53, 2000), (0.60, 9000)])
    d = cdna_map.single_depth("e1", "points-X_1_NBA-game-ou-over", 9.5, "over", 0.54, fair=0.58, now=110)
    assert d["contracts"] == 1000 and d["usd_at_price"] == 540.0      # 1000 contracts at Underdog's 0.54
    assert d["markup"] == 0.04 and d["age"] == 10
    assert d["usd_2c"] == round(1000 * .54 + 500 * .55, 2)             # levels up to 2c worse, at ask + markup
    assert d["usd_ev"] == round(1000 * .54 + 500 * .55 + 2000 * .57, 2)  # 0.60 + 0.04 is above fair 0.58: left out


def test_single_depth_rejects_mismatch(monkeypatch):
    _setup(monkeypatch, [(0.30, 1000)])
    assert cdna_map.single_depth("e1", "points-X_1_NBA-game-ou-over", 9.5, "over", 0.54) is None   # 24c apart: not the same bet
    assert cdna_map.single_depth("e1", "points-X_1_NBA-game-ou-over", 9.5, "under", 0.54) is None  # no contract
    assert cdna_map.single_depth("e1", "points-X_1_NBA-game-ou-over", 10.5, "over", 0.54) is None


def test_depth_text():
    assert pick_alert.depth_text(None) == "size unknown"
    assert pick_alert.depth_text({"usd_at_price": 540, "usd_ev": 540}) == "max $540"
    assert pick_alert.depth_text({"usd_at_price": 540, "usd_ev": 1955.0}) == "max $540 ($2.0k +EV)"
