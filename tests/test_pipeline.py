"""
End-to-end: captured fixtures -> ingest -> match -> arb scan, no network.
Both fixtures hold the same 12 Sept-11 games, so they should all pair.
"""

import json
from datetime import date
from pathlib import Path

from bot import arb_scanner, mlb_ingest, mlb_matcher

FIXTURES = Path(__file__).parent / "fixtures"


def _load():
    kalshi = json.loads(
        (FIXTURES / "kalshi_mlb_markets.json").read_text())["markets"]
    poly = json.loads(
        (FIXTURES / "polymarket_us_mlb_games.json").read_text())
    return mlb_ingest.ingest(kalshi_markets=kalshi, polymarket_games=poly,
                             today=date(2026, 9, 10), max_days_ahead=3)


def test_full_pipeline_pairs_every_game_cleanly():
    catalog = _load()
    assert len(catalog.kalshi) == 12
    assert len(catalog.polymarket) == 12
    assert catalog.rejects == []

    matched, rejects = mlb_matcher.match_games(catalog.kalshi, catalog.polymarket)
    assert rejects == []
    assert len(matched) == 12

    sd_sf = next(m for m in matched if m.game_key == "mlb|2026-09-11|SD@SF")
    assert sd_sf.flags == []                 # Kalshi & Polymarket US agree
    assert sd_sf.tradeable()
    assert set(sd_sf.kalshi.sides) == {"SD", "SF"}
    assert set(sd_sf.polymarket.sides) == {"SD", "SF"}


def test_scan_runs_over_every_matched_game_without_error():
    catalog = _load()
    matched, _ = mlb_matcher.match_games(catalog.kalshi, catalog.polymarket)
    for game in matched:
        for opp in arb_scanner.check_matched_game(game):
            assert opp["leg_1"].startswith("kalshi:")
            assert opp["leg_2"].startswith("polymarket_us:")
            assert opp["net_edge"] > 0
