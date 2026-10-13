"""
Suite-wide safety net (added 2026-10-11): EVERY test runs against a
throwaway SQLite file, never the live data/arb_bot.db.

Found the hard way: the real-money bots write that file, and during
2026-10-10 a few test runs (before a missing stub was added) let the
executor's clean-miss release step rewrite a real arb_fills row in it.
Per-file stubs/fixtures stay as they are; this just guarantees that if
one is ever forgotten again, the write lands in tmp_path instead.
Tests that want their own DB path (e.g. test_db_arb_fills.py) still
override config.DB_PATH themselves - their fixture runs after this one.
"""

import pytest

from bot import config


@pytest.fixture(autouse=True)
def _never_touch_the_live_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test_arb_bot.db"))


@pytest.fixture(autouse=True)
def _code_defaults_not_live_env(monkeypatch):
    """bot/config.py reads the live .env, so a live trading switch (e.g.
    ARB_MAX_CONTRACTS=1, set 2026-10-12) used to leak into tests and change
    their results. Pin every live-tunable trading switch to its CODE default
    here; tests that need another value set it themselves."""
    for name, value in {
        "ARB_MAX_CONTRACTS": 0,
        "ARB_PARALLEL_LEGS": False,
        "ARB_LEG_MODE": "parallel",
        "PM_SYNC_EXECUTION": False,
        "ARB_LEG_RETRIES": 0,
        "KEEP_ALIVE_CONNECTIONS": False,
        "ARB_KALSHI_SLIPPAGE_CENTS": None,
        "ARB_POLY_SLIPPAGE_CENTS": None,
        "ALLOW_DISAGREEMENT_TRADES": False,
        "ALLOW_KALSHI_STALE_TRADES": False,
        "LEADLAG_LIVE": False,
        "MAKER_MODE": True,
    }.items():
        monkeypatch.setattr(config, name, value)
