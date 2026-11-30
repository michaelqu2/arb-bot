"""
SQLite persistence. Every price snapshot and every detected opportunity
gets logged — this is what lets you evaluate the strategy honestly later,
separate from whether you actually traded it.
"""

import os
import sqlite3
import time
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS price_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    platform TEXT NOT NULL,        -- 'kalshi' or 'polymarket_us'
    market_id TEXT NOT NULL,       -- kalshi event ticker or PM US market slug
    yes_bid REAL,
    yes_ask REAL,
    no_bid REAL,
    no_ask REAL
);

CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    pair_name TEXT NOT NULL,
    kalshi_ticker TEXT NOT NULL,
    polymarket_condition_id TEXT NOT NULL,
    leg_1 TEXT NOT NULL,           -- e.g. 'kalshi_yes'
    leg_1_price REAL NOT NULL,
    leg_2 TEXT NOT NULL,           -- e.g. 'polymarket_no'
    leg_2_price REAL NOT NULL,
    combined_cost REAL NOT NULL,
    est_fees REAL NOT NULL,
    net_edge REAL NOT NULL
);

-- One row per matched game per poll cycle — the FULL picture, not just
-- the arbs that cleared the threshold. This is the dataset for deciding
-- whether the strategy is real: how close do the markets get, how often,
-- for how long, with how much size behind the quote, and — for in-game
-- markets — whether a venue-disagreement window CONVERGES (a real lagging
-- book) or PERSISTS (a stale quote or structural mismatch).
CREATE TABLE IF NOT EXISTS game_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,               -- cycle timestamp (shared across the cycle)
    game_key TEXT NOT NULL,         -- 'mlb|2026-09-11|SD@SF'
    game_date TEXT NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',  -- PM US live state, e.g. 'Bot 6th' / '' pre-game
    direction TEXT NOT NULL,        -- best combo, e.g. 'kalshi:SD+pmus:SF'
    kalshi_team TEXT NOT NULL,
    pmus_team TEXT NOT NULL,
    kalshi_ask REAL,                -- best-combo legs (kalshi_team on Kalshi, ...)
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,                  -- may be negative — that's the point
    kalshi_ask_size REAL,          -- contracts at that Kalshi ask (NULL if unknown)
    -- all four asks, so venue-disagreement dynamics are reconstructable
    kalshi_away_ask REAL,
    kalshi_home_ask REAL,
    pmus_away_ask REAL,
    pmus_home_ask REAL,
    tradeable INTEGER NOT NULL,     -- 1 if matched.tradeable() (no flags, 2-sided)
    flags TEXT NOT NULL DEFAULT ''
);

-- Totals (over/under) and spread (run line) analogues of game_evals, added
-- 2026-09-11 when those two market families got wired into the poll loop.
-- Kept as SEPARATE tables rather than folded into game_evals, matching how
-- the rest of the codebase treats each MLB market family as its own
-- parallel vertical (ingest_totals/ingest_spreads next to ingest,
-- match_totals/match_spreads next to match_games, ...) — that way this
-- addition can't change game_evals's shape or corrupt bot/report.py's
-- existing moneyline analysis.
CREATE TABLE IF NOT EXISTS total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,         -- 'mlbtotal|2026-09-11|SD@SF|8.5'
    game_date TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,        -- best combo, e.g. 'kalshi:over+pmus:under'
    kalshi_side TEXT NOT NULL,      -- 'over' | 'under' | ''
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_over_ask REAL,
    kalshi_under_ask REAL,
    pmus_over_ask REAL,
    pmus_under_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS spread_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,         -- 'mlbspread|2026-09-11|SD@SF|SD+1.5'
    game_date TEXT NOT NULL,
    team TEXT NOT NULL,             -- the team the line is about
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,        -- best combo, e.g. 'kalshi:cover+pmus:no_cover'
    kalshi_side TEXT NOT NULL,      -- 'cover' | 'no_cover' | ''
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_cover_ask REAL,
    kalshi_no_cover_ask REAL,
    pmus_cover_ask REAL,
    pmus_no_cover_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

-- First 5 innings (F5) analogues, added 2026-09-11 when that market
-- window got wired into the poll loop — same SEPARATE-table reasoning as
-- total_evals/spread_evals above. f5_winner_evals additionally carries
-- `outcome` (a team code or the literal "TIE") in place of team/line.
CREATE TABLE IF NOT EXISTS f5_winner_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,         -- 'mlbf5win|2026-09-11|SD@SF|SD'
    game_date TEXT NOT NULL,
    outcome TEXT NOT NULL,          -- team code | 'TIE'
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,      -- 'yes' | 'no' | ''
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_yes_ask REAL,
    kalshi_no_ask REAL,
    pmus_yes_ask REAL,
    pmus_no_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS f5_total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,         -- 'mlbf5total|2026-09-11|SD@SF|2.5'
    game_date TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_over_ask REAL,
    kalshi_under_ask REAL,
    pmus_over_ask REAL,
    pmus_under_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS f5_spread_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,         -- 'mlbf5spread|2026-09-11|SD@SF|SD+1.5'
    game_date TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_cover_ask REAL,
    kalshi_no_cover_ask REAL,
    pmus_cover_ask REAL,
    pmus_no_cover_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

-- College football (CFB) — a second SPORT, wired into the poll loop
-- 2026-09-13. Same SEPARATE-table reasoning as every MLB family above:
-- own tables, never touching game_evals or any MLB table. cfb_overtime_
-- evals carries `line` (Kalshi's ladder; only >=1's line 0.5 ever has a
-- Polymarket US counterpart - see bot/cfb_ingest.py) but no team, since
-- overtime has no team dimension.
CREATE TABLE IF NOT EXISTS cfb_game_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_team TEXT NOT NULL,
    pmus_team TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_away_ask REAL,
    kalshi_home_ask REAL,
    pmus_away_ask REAL,
    pmus_home_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cfb_total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_over_ask REAL,
    kalshi_under_ask REAL,
    pmus_over_ask REAL,
    pmus_under_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cfb_spread_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_cover_ask REAL,
    kalshi_no_cover_ask REAL,
    pmus_cover_ask REAL,
    pmus_no_cover_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cfb_team_total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_yes_ask REAL,
    kalshi_no_ask REAL,
    pmus_yes_ask REAL,
    pmus_no_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cfb_overtime_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_yes_ask REAL,
    kalshi_no_ask REAL,
    pmus_yes_ask REAL,
    pmus_no_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_snapshots_market_ts
    ON price_snapshots (market_id, ts);
CREATE INDEX IF NOT EXISTS idx_game_evals_key_ts
    ON game_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_total_evals_key_ts
    ON total_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_spread_evals_key_ts
    ON spread_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_f5_winner_evals_key_ts
    ON f5_winner_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_f5_total_evals_key_ts
    ON f5_total_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_f5_spread_evals_key_ts
    ON f5_spread_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_cfb_game_evals_key_ts
    ON cfb_game_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_cfb_total_evals_key_ts
    ON cfb_total_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_cfb_spread_evals_key_ts
    ON cfb_spread_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_cfb_team_total_evals_key_ts
    ON cfb_team_total_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_cfb_overtime_evals_key_ts
    ON cfb_overtime_evals (game_key, ts);

-- NFL — a THIRD SPORT, wired into the poll loop 2026-09-13. Same
-- SEPARATE-table reasoning as CFB/MLB above. nfl_overtime_evals has NO
-- `line` column - unlike CFB's overtime ladder, NFL overtime is a single
-- yes/no proposition per game (see bot/nfl_ingest.py).
CREATE TABLE IF NOT EXISTS nfl_game_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_team TEXT NOT NULL,
    pmus_team TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_away_ask REAL,
    kalshi_home_ask REAL,
    pmus_away_ask REAL,
    pmus_home_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_over_ask REAL,
    kalshi_under_ask REAL,
    pmus_over_ask REAL,
    pmus_under_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_spread_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_cover_ask REAL,
    kalshi_no_cover_ask REAL,
    pmus_cover_ask REAL,
    pmus_no_cover_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_team_total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_yes_ask REAL,
    kalshi_no_ask REAL,
    pmus_yes_ask REAL,
    pmus_no_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_overtime_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_yes_ask REAL,
    kalshi_no_ask REAL,
    pmus_yes_ask REAL,
    pmus_no_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_nfl_game_evals_key_ts
    ON nfl_game_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_total_evals_key_ts
    ON nfl_total_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_spread_evals_key_ts
    ON nfl_spread_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_team_total_evals_key_ts
    ON nfl_team_total_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_overtime_evals_key_ts
    ON nfl_overtime_evals (game_key, ts);

-- 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5),
-- added 2026-09-13. Originally three SEPARATE tables (one-table-per-
-- family, same reasoning as every other market-family addition here); a
-- fourth (combined total) added after re-checking live data showed the
-- original "no Polymarket US counterpart" conclusion was wrong.
CREATE TABLE IF NOT EXISTS nfl_first_half_total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_over_ask REAL,
    kalshi_under_ask REAL,
    pmus_over_ask REAL,
    pmus_under_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_first_half_winner_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    outcome TEXT NOT NULL,          -- team code | 'TIE'
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_yes_ask REAL,
    kalshi_no_ask REAL,
    pmus_yes_ask REAL,
    pmus_no_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_first_half_spread_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_cover_ask REAL,
    kalshi_no_cover_ask REAL,
    pmus_cover_ask REAL,
    pmus_no_cover_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_first_half_team_total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_yes_ask REAL,
    kalshi_no_ask REAL,
    pmus_yes_ask REAL,
    pmus_no_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_nfl_first_half_total_evals_key_ts
    ON nfl_first_half_total_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_first_half_winner_evals_key_ts
    ON nfl_first_half_winner_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_first_half_spread_evals_key_ts
    ON nfl_first_half_spread_evals (game_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_first_half_team_total_evals_key_ts
    ON nfl_first_half_team_total_evals (game_key, ts);

-- Quarters (1st-4th) and 2nd Half — a fifth-through-ninth set of NFL
-- market WINDOWS, added 2026-09-13 (see bot/nfl_periods.py). Unlike
-- every other market-family addition here, these are NOT one table per
-- family: bot/nfl_periods.py handles all fifteen (5 periods x 3 shapes)
-- through ONE parametrized code path, so they share just THREE tables
-- (winner/spread/total) distinguished by a `period` column ('1q'/'2q'/
-- '3q'/'4q'/'2h') - fifteen near-identical tables would just be the same
-- duplication risk in schema form that the parametrized module was
-- built to avoid in code form.
CREATE TABLE IF NOT EXISTS nfl_period_winner_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    period TEXT NOT NULL,           -- '1q' | '2q' | '3q' | '4q' | '2h'
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    outcome TEXT NOT NULL,          -- team code | 'TIE'
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_yes_ask REAL,
    kalshi_no_ask REAL,
    pmus_yes_ask REAL,
    pmus_no_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_period_spread_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    period TEXT NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_cover_ask REAL,
    kalshi_no_cover_ask REAL,
    pmus_cover_ask REAL,
    pmus_no_cover_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_period_total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    period TEXT NOT NULL,
    game_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_over_ask REAL,
    kalshi_under_ask REAL,
    pmus_over_ask REAL,
    pmus_under_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_nfl_period_winner_evals_key_ts
    ON nfl_period_winner_evals (period, game_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_period_spread_evals_key_ts
    ON nfl_period_spread_evals (period, game_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_period_total_evals_key_ts
    ON nfl_period_total_evals (period, game_key, ts);

-- Tennis — a FOURTH SPORT, added 2026-09-14. FOUR shared tables (one per
-- market SHAPE, each with a `tour` column, and `tennis_total_evals`/
-- `tennis_spread_evals` ALSO sharing a `unit` column across game_total/
-- total_sets and game_spread/set_spread respectively) rather than twelve
-- near-identical ones for all six families x two tours - the schema-
-- level analogue of tennis_ingest.py's/tennis_matcher.py's own choice to
-- share code across tours (and, for totals/spreads, across units) within
-- each shape, the same deliberate departure from this codebase's usual
-- one-table-per-family rule that bot/nfl_periods.py's three shared
-- tables already established as precedent. See bot/tennis_resolution.py
-- before ever treating tennis_match_evals as executable - match winner
-- has a confirmed retirement-settlement mismatch not reflected in `flags`.
CREATE TABLE IF NOT EXISTS tennis_match_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tour TEXT NOT NULL,
    game_key TEXT NOT NULL,
    match_date TEXT NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_a_ask REAL,
    kalshi_b_ask REAL,
    pmus_a_ask REAL,
    pmus_b_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tennis_total_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tour TEXT NOT NULL,
    unit TEXT NOT NULL,
    game_key TEXT NOT NULL,
    match_date TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_over_ask REAL,
    kalshi_under_ask REAL,
    pmus_over_ask REAL,
    pmus_under_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tennis_spread_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tour TEXT NOT NULL,
    unit TEXT NOT NULL,
    game_key TEXT NOT NULL,
    match_date TEXT NOT NULL,
    player TEXT NOT NULL,
    line REAL NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_cover_ask REAL,
    kalshi_no_cover_ask REAL,
    pmus_cover_ask REAL,
    pmus_no_cover_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tennis_set_winner_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tour TEXT NOT NULL,
    set_number INTEGER NOT NULL,
    game_key TEXT NOT NULL,
    match_date TEXT NOT NULL,
    game_period TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    kalshi_side TEXT NOT NULL,
    pmus_side TEXT NOT NULL,
    kalshi_ask REAL,
    pmus_ask REAL,
    combined_cost REAL,
    est_fees REAL,
    net_edge REAL,
    kalshi_ask_size REAL,
    kalshi_a_ask REAL,
    kalshi_b_ask REAL,
    pmus_a_ask REAL,
    pmus_b_ask REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_tennis_match_evals_key_ts
    ON tennis_match_evals (tour, game_key, ts);
CREATE INDEX IF NOT EXISTS idx_tennis_total_evals_key_ts
    ON tennis_total_evals (tour, unit, game_key, ts);
CREATE INDEX IF NOT EXISTS idx_tennis_spread_evals_key_ts
    ON tennis_spread_evals (tour, unit, game_key, ts);
CREATE INDEX IF NOT EXISTS idx_tennis_set_winner_evals_key_ts
    ON tennis_set_winner_evals (tour, game_key, ts);

-- Sharp-book +EV comparison (added 2026-09-13) — a SECOND, DIFFERENT
-- strategy from every table above: each row scores ONE VENUE's price on
-- ONE SIDE against a sharp-book consensus fair probability, not two
-- venues against each other. A single unhedged bet's edge, not a locked
-- arb's. Own tables per (sport, family), same one-table-per-family
-- reasoning as every other market-family addition in this codebase — not
-- reusing game_evals/opportunities' two-leg-shaped columns, which don't
-- fit a single-venue-vs-reference-price row (no second leg, no
-- kalshi_ticker+polymarket_condition_id pair).
CREATE TABLE IF NOT EXISTS ev_opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    sport TEXT NOT NULL,
    family TEXT NOT NULL,          -- 'game' | 'spread' | 'total'
    match_key TEXT NOT NULL,
    venue TEXT NOT NULL,           -- 'kalshi' | 'polymarket_us'
    ref TEXT NOT NULL,
    outcome TEXT NOT NULL,
    ask REAL NOT NULL,
    fair_prob REAL NOT NULL,
    n_books INTEGER NOT NULL,
    fee REAL NOT NULL,
    net_edge REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS nfl_game_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_spread_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS nfl_total_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    line REAL NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cfb_game_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cfb_spread_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cfb_total_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    line REAL NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

-- Added 2026-09-18 (Michael: "lets try to find more pre game markets that
-- is acceptable (like all the cfb market)"). Same shape as
-- cfb_spread_ev_evals (team+line columns) - confirmed live that
-- SportsGameOdds DOES carry per-team total oddIDs
-- (points-<away|home>-game-ou-<over|under>, real Pinnacle/BetOnline
-- coverage) for CFB, unlike overtime, which has NO sharp-book oddID at
-- all (checked live across every open event's full oddID list) and so
-- is NOT added here - there's genuinely nothing to compare it against.
CREATE TABLE IF NOT EXISTS cfb_team_total_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

-- Added 2026-09-19 (Michael: "attempt to expand to more market"). Same
-- shape as cfb_team_total_ev_evals - nfl_ingest.py already has the
-- identical NormalizedTeamTotal record from the arb side, and
-- sharp_ingest.normalize_sharp_team_totals() was extended to accept
-- sport="nfl" the same day (see that function's docstring for the
-- "unverified until a live run confirms it" caveat).
CREATE TABLE IF NOT EXISTS nfl_team_total_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

-- MLB — added 2026-09-21 (Michael: "expand market... since there is no
-- volumn") - MLB was never wired into +EV before this (only NFL/CFB/
-- tennis were), even though the arb side has had it fully built for
-- weeks. Same 4-family shape (game/spread/total/team_total) NFL/CFB got
-- first, using their exact same table schema (an MLB run-line spread's
-- match_key/game_date/venue/team/line/outcome/ask/fair_prob/n_books/fee/
-- net_edge/tradeable/flags shape is identical to NFL/CFB's, confirmed by
-- reading bot/mlb_ingest.py's own NormalizedSpread directly, not assumed).
CREATE TABLE IF NOT EXISTS mlb_game_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS mlb_spread_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS mlb_total_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    line REAL NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS mlb_team_total_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    team TEXT NOT NULL,
    line REAL NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_ev_opportunities_key_ts
    ON ev_opportunities (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_mlb_game_ev_evals_key_ts
    ON mlb_game_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_mlb_spread_ev_evals_key_ts
    ON mlb_spread_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_mlb_total_ev_evals_key_ts
    ON mlb_total_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_mlb_team_total_ev_evals_key_ts
    ON mlb_team_total_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_game_ev_evals_key_ts
    ON nfl_game_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_spread_ev_evals_key_ts
    ON nfl_spread_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_total_ev_evals_key_ts
    ON nfl_total_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_cfb_game_ev_evals_key_ts
    ON cfb_game_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_cfb_spread_ev_evals_key_ts
    ON cfb_spread_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_cfb_total_ev_evals_key_ts
    ON cfb_total_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_cfb_team_total_ev_evals_key_ts
    ON cfb_team_total_ev_evals (match_key, ts);
CREATE INDEX IF NOT EXISTS idx_nfl_team_total_ev_evals_key_ts
    ON nfl_team_total_ev_evals (match_key, ts);

-- Tennis match winner +EV evals (added 2026-09-14) - ONE shared table for
-- both tours (sport = 'tennis_atp' | 'tennis_wta'), matching the
-- one-time-exception precedent bot/nfl_periods.py / bot/tennis_ingest.py
-- already set for near-duplicate ATP/WTA or period-scoped tables, rather
-- than two more copy-pasted tables.
CREATE TABLE IF NOT EXISTS tennis_match_ev_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    sport TEXT NOT NULL,           -- 'tennis_atp' | 'tennis_wta'
    match_key TEXT NOT NULL,
    game_date TEXT NOT NULL,
    venue TEXT NOT NULL,
    outcome TEXT,
    ask REAL,
    fair_prob REAL,
    n_books INTEGER,
    fee REAL,
    net_edge REAL,
    tradeable INTEGER NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_tennis_match_ev_evals_key_ts
    ON tennis_match_ev_evals (match_key, ts);

-- Naked positions (added 2026-09-16) — a durable record of every leg
-- failure execute_matched_opportunity() hits (one leg filled, the other
-- didn't). Michael's explicit choice (2026-09-16, over automated
-- unwind/close-position logic): ALERT-ONLY — nothing in this codebase
-- ever sends a closing order automatically, so this table plus
-- `python -m bot.naked_positions` (which reads it) is the entire safety
-- net for noticing a naked position exists at all. `resolved` is set by a
-- human running `python -m bot.naked_positions --resolve <id>` after
-- manually closing the position on that platform's own site/app — this
-- table has no way to know a position was closed on its own.
CREATE TABLE IF NOT EXISTS naked_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL,
    filled_platform TEXT NOT NULL,     -- 'kalshi' or 'polymarket_us'
    filled_ref TEXT NOT NULL,          -- kalshi ticker or PM US market slug
    filled_side TEXT NOT NULL,
    filled_price REAL NOT NULL,
    filled_size_dollars REAL NOT NULL,
    other_platform TEXT NOT NULL,      -- the leg that did NOT fill
    other_ref TEXT NOT NULL,
    other_side TEXT NOT NULL,
    other_price_attempted REAL,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolved_ts REAL
);

-- Added 2026-09-22 (Michael: "wire to the fast path" - real order
-- placement from bot/live_detector.py's WebSocket path, alongside
-- bot/main.py's existing REST-poll path). Both processes now call the
-- SAME executor.execute_matched_opportunity() independently, each with
-- its OWN in-memory RiskManager - without a SHARED, DURABLE record of
-- what's already been attempted, the two processes could each execute
-- the same real game_key, stacking double the intended position size
-- and burning through MAX_DAILY_LOSS_DOLLARS twice as fast (the exact
-- same class of bug already found and fixed once for bot.ev_main/
-- bot.ev_live double-betting the same +EV outcome - see ev_fills). One
-- row is written the INSTANT either process commits to executing a
-- game_key (before sending either leg), so the other process's dedup
-- check sees it immediately, then updated with the real outcome once
-- known. Unlike ev_fills (which stays 'open' until a real-world game
-- resolves hours later), an arb trade's outcome is known within seconds
-- (both legs fill, or a leg fails) - there is no long-lived 'open' state
-- to track here, just a short pending->resolved window during the send.
-- game_key is UNIQUE (not just indexed) so record_arb_fill_attempt()'s
-- INSERT can be the ATOMIC "did I win the race" check itself, closing
-- even the narrow window between a separate has_arb_fill_attempt() read
-- and a later write - two processes racing this INSERT at the same
-- instant get one success and one sqlite3.IntegrityError, never two
-- successes.
CREATE TABLE IF NOT EXISTS arb_fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    game_key TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,              -- 'main' | 'live_detector'
    kalshi_ref TEXT NOT NULL,
    poly_ref TEXT NOT NULL,
    leg_1_price REAL,
    leg_2_price REAL,
    trade_size_dollars REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- 'pending' | 'complete' | 'naked_kalshi' | 'naked_polymarket_us' | 'unfilled'
    realized_pnl REAL,
    resolved_ts REAL
);

-- +EV fills (added 2026-09-16, alongside EV_DRY_RUN going live) — the
-- durable trade log bot/ev_executor.py never had before: without this, a
-- real or dry-run +EV order fills, the log line scrolls away, and there is
-- no way to later ask "was that actually a good bet". One row per filled
-- order (dry_run=1 for a simulated fill, 0 for real), with the FULL
-- decision-time context (ask/fair_prob/n_books/edge) captured so grading
-- it later never has to guess what was believed at the time. `event_ref`
-- is SportsGameOdds' own eventID (matched.sharp_record.event_ref) -
-- what bot/ev_bet_analysis.py's resolver uses to pull the real final
-- score later via the SAME sgo.list_completed_events()/_game_points()
-- pattern bot/book_backtest.py already established and tested, rather
-- than inventing a second way to read a game's outcome.
CREATE TABLE IF NOT EXISTS ev_fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    sport TEXT NOT NULL,
    family TEXT NOT NULL,              -- 'game' | 'spread' | 'total' | 'match'
    match_key TEXT NOT NULL,
    event_ref TEXT NOT NULL,           -- SportsGameOdds eventID
    venue TEXT NOT NULL,               -- 'kalshi' | 'polymarket_us'
    ref TEXT NOT NULL,                 -- kalshi ticker or PM US market slug
    outcome TEXT NOT NULL,             -- team code | 'over'/'under' | 'cover'/'no_cover'
    team TEXT,                         -- spread's specific team, else NULL
    line REAL,                         -- spread/total's line, else NULL
    away TEXT NOT NULL,
    home TEXT NOT NULL,
    game_date TEXT NOT NULL,
    side TEXT NOT NULL,                -- the api-level side actually sent
    dry_run INTEGER NOT NULL,
    fill_price REAL NOT NULL,
    size_dollars REAL NOT NULL,
    ask REAL NOT NULL,                 -- decision-time ask
    fair_prob REAL NOT NULL,           -- decision-time sharp consensus
    n_books INTEGER NOT NULL,
    book_disagreement REAL,            -- spread across per-book fair_prob (NULL if n_books<2)
    fee REAL NOT NULL,
    net_edge REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',   -- 'open' | 'resolved' | 'unresolvable'
    result TEXT,                       -- 'win' | 'loss' | 'push', once resolved
    realized_pnl REAL,
    resolved_ts REAL,
    source TEXT NOT NULL DEFAULT 'pregame',  -- 'pregame' (bot.ev_main) | 'live' (bot.ev_live)
    closing_fair_prob REAL,            -- REDEFINED 2026-09-22 (was: sharp consensus re-derived
                                        -- from the event fetched at resolution time, well after
                                        -- the game - Michael correctly flagged this as
                                        -- contaminated/useless for live bets). Now: the sharp
                                        -- consensus for this outcome from the LAST locally-
                                        -- logged eval row before the game's REAL kickoff time -
                                        -- a genuine pre-kickoff closing line, PREGAME FILLS ONLY.
                                        -- Always NULL for source='live' fills - see
                                        -- live_snapshot_* below for their own, honest metric.
    closing_n_books INTEGER,           -- how many books backed the closing consensus above
    -- live_snapshot_delay_s/_ts/_ask/_fair_prob/_n_books (added 2026-09-22,
    -- Michael: "clv for live game is very inaccurate... It should be a
    -- horizontal snapshot") were SUPERSEDED the same day (Michael: "for
    -- live clv do multiple not just 60s") by the ev_live_snapshots table
    -- below, ONE ROW PER (fill, delay) instead of a single fixed delay
    -- baked into ev_fills itself - a fill can now carry a whole
    -- convergence CURVE (10s/20s/60s/120s by default), not one point.
    -- The five columns are left in place, unused, rather than dropped
    -- (SQLite DROP COLUMN is awkward pre-3.35, and nothing was ever
    -- written to them for real - the sharp API was down the whole time
    -- this feature was live under its old, single-delay design).
    live_snapshot_delay_s REAL,
    live_snapshot_ts REAL,
    live_snapshot_ask REAL,
    live_snapshot_fair_prob REAL,
    live_snapshot_n_books INTEGER,
    -- Added 2026-09-22 alongside the above: fraction of a TYPICAL game's
    -- duration elapsed at DECISION time (see bot/ev_liveness.elapsed_fraction) -
    -- lets bucket real bets by "how deep into the game was this bet" to
    -- separate real early/mid-game skill from late-game convergence noise.
    -- Negative/near-zero for a pregame fill (bet before kickoff); NULL if
    -- the game's real kickoff time couldn't be read at decision time.
    elapsed_pct_at_decision REAL
);

CREATE INDEX IF NOT EXISTS idx_ev_fills_status ON ev_fills (status, game_date);

-- Added 2026-09-22 (Michael: "for live clv do multiple not just 60s") -
-- one row per (ev_fills row, snapshot delay), written by bot/ev_live.py's
-- _take_live_snapshot() config.EV_LIVE_SNAPSHOT_DELAYS_S seconds after
-- each real live fill - see that config constant's own comment for why
-- multiple delays (10s/20s/60s/120s by default) beat one fixed point: a
-- convergence CURVE shows HOW FAST the market corrects, not just whether
-- it eventually does. A separate child table, not more columns on
-- ev_fills, because the number of delays is a config value, not a fixed
-- shape - matches this project's own "own table per shape" convention
-- (e.g. ev_dynamic_params) rather than growing ev_fills per delay added.
CREATE TABLE IF NOT EXISTS ev_live_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fill_id INTEGER NOT NULL,          -- ev_fills.id this snapshot belongs to
    delay_s REAL NOT NULL,             -- the delay actually used (nominal target)
    snapshot_ts REAL NOT NULL,         -- wall-clock time the snapshot was taken
    ask REAL,                          -- venue (Kalshi/Polymarket) ask at snapshot time
    fair_prob REAL,                    -- sharp consensus at snapshot time
    n_books INTEGER                    -- books backing that sharp consensus
);

CREATE INDEX IF NOT EXISTS idx_ev_live_snapshots_fill_id ON ev_live_snapshots (fill_id);

-- Added 2026-09-21 (Michael: "dont keep it stale. keep adapting based on
-- the results and how it works. This should be dynamic.") - bot/
-- ev_recalibrate.py periodically re-derives EV_SINGLE_BOOK_MIN_EDGE/
-- EV_MAX_BOOK_DISAGREEMENT from real resolved ev_fills and writes the
-- CURRENT live value here; bot/ev_matcher.py reads through this table
-- (falling back to the config.py constant when no row exists yet, e.g. a
-- brand-new deployment with no real history) instead of ever reading the
-- config constant directly - so a live-adjusted value survives across
-- process restarts and is shared by every process (bot.ev_main AND
-- bot.ev_live both need the SAME live threshold, not two independently
-- drifting copies). One row per parameter name, not one table per
-- parameter - this is a small, generic key/value store, not another
-- market-family table.
CREATE TABLE IF NOT EXISTS ev_dynamic_params (
    name TEXT PRIMARY KEY,
    value REAL NOT NULL,
    updated_ts REAL NOT NULL,
    sample_size INTEGER NOT NULL,
    note TEXT
);

-- Account history synced straight from the exchanges (added 2026-10-13,
-- Michael: "sync more bet and have more features") - bot/account_sync.py.
-- Unlike ev_fills/arb_fills (which only know about orders THIS bot placed),
-- these mirror every real trade on the Kalshi and Polymarket US accounts,
-- including ones placed by hand in the apps, so the bet tracker sees the
-- whole account the way Pikkit does. Re-syncing is idempotent: rows are
-- keyed by the exchange's own ids and simply overwritten.
--   acct_fills: one row per fill. `contract` is the contract acquired or
--     sold - 'yes'/'no' on Kalshi, 'long'/'short' on Polymarket US - and
--     `price` is per contract in THAT contract's own terms (never the
--     other side's), so cost is always price * qty.
--   acct_settlements: one row per settled/resolved market; `payout` is the
--     dollars the account received at settlement.
--   acct_cash: Polymarket US deposits/withdrawals/bonuses/transfers.
CREATE TABLE IF NOT EXISTS acct_fills (
    venue TEXT NOT NULL,               -- 'kalshi' | 'polymarket_us'
    fill_id TEXT NOT NULL,
    ts REAL NOT NULL,
    market TEXT NOT NULL,              -- Kalshi ticker | Polymarket market slug
    event TEXT,
    title TEXT,
    contract TEXT NOT NULL,            -- 'yes'/'no' | 'long'/'short'
    action TEXT NOT NULL,              -- 'buy' | 'sell'
    qty REAL NOT NULL,
    price REAL NOT NULL,
    fee REAL NOT NULL,
    origin TEXT NOT NULL,              -- 'bot' | 'manual' | 'unknown'
    order_id TEXT,
    PRIMARY KEY (venue, fill_id)
);
CREATE INDEX IF NOT EXISTS idx_acct_fills_market ON acct_fills (venue, market);

CREATE TABLE IF NOT EXISTS acct_settlements (
    venue TEXT NOT NULL,
    market TEXT NOT NULL,
    ts REAL NOT NULL,
    result TEXT,
    payout REAL NOT NULL,
    PRIMARY KEY (venue, market)
);

CREATE TABLE IF NOT EXISTS acct_cash (
    venue TEXT NOT NULL,
    txn_id TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,                -- 'deposit' | 'withdrawal' | 'bonus' | 'transfer'
    amount REAL NOT NULL,              -- positive; direction comes from `kind`
    status TEXT NOT NULL,
    PRIMARY KEY (venue, txn_id)
);

-- Closing line per market (bot/account_clv.py): the price of each side at
-- the bet's reference time - kickoff for a pregame bet, first buy + 5 min
-- for a live one. `a_*` is the yes/long side, `b_*` the no/short side;
-- *_ask is the buy price, *_fair the bid/ask midpoint. status: 'ok' |
-- 'pending' (reference time not reached) | 'no_kickoff' | 'no_price'.
CREATE TABLE IF NOT EXISTS acct_clv (
    venue TEXT NOT NULL,
    market TEXT NOT NULL,
    status TEXT NOT NULL,
    kickoff_ts REAL,
    ref_ts REAL,
    price_ts REAL,
    a_ask REAL, b_ask REAL, a_fair REAL, b_fair REAL,
    checked_ts REAL NOT NULL,
    PRIMARY KEY (venue, market)
);

CREATE TABLE IF NOT EXISTS acct_kickoffs (
    venue TEXT NOT NULL,
    event TEXT NOT NULL,
    kickoff_ts REAL,                   -- NULL = looked up, none found
    checked_ts REAL NOT NULL,
    PRIMARY KEY (venue, event)
);

-- Underdog Pick'em entries (bot/underdog_sync.py), one row per slip; the
-- legs are kept as JSON since a slip is one bet with 2+ legs.
CREATE TABLE IF NOT EXISTS ud_entries (
    entry_id TEXT PRIMARY KEY,
    created_ts REAL NOT NULL,
    settled_ts REAL,
    state TEXT NOT NULL,               -- 'active' | 'settled'
    fee REAL NOT NULL,
    payout REAL NOT NULL,
    result TEXT,                       -- 'won' | 'lost' | 'refunded' | NULL while active
    multiplier REAL,
    bonus INTEGER NOT NULL,            -- 1 = paid with bonus funds
    slip_type TEXT,
    title TEXT,
    legs_json TEXT
);

-- Market price for each Underdog leg at game start (bot/underdog_clv.py):
-- p = the Kalshi player-prop market's fair chance the picked side hits.
CREATE TABLE IF NOT EXISTS ud_leg_clv (
    entry_id TEXT NOT NULL,
    leg_idx INTEGER NOT NULL,
    status TEXT NOT NULL,              -- 'ok' | 'no_market' | 'no_price'
    p REAL,
    method TEXT,                       -- 'exact' | 'interpolated'
    series TEXT,
    tickers TEXT,
    note TEXT,
    checked_ts REAL NOT NULL,
    PRIMARY KEY (entry_id, leg_idx)
);

-- Arb-bot trades/attempts mirrored from the AWS server (bot/arb_sync.py).
CREATE TABLE IF NOT EXISTS arb_trades (
    trade_id TEXT PRIMARY KEY,         -- 'server:<arb_fills.id>'
    ts REAL NOT NULL,
    game_key TEXT,
    source TEXT,
    kalshi_ref TEXT,
    poly_ref TEXT,
    leg_1_price REAL,
    leg_2_price REAL,
    size_dollars REAL,
    status TEXT,
    resolved_ts REAL
);

CREATE TABLE IF NOT EXISTS arb_attempts (
    attempt_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    pair TEXT,
    mode TEXT,
    kalshi_ref TEXT,
    poly_ref TEXT,
    raw TEXT NOT NULL
);

-- Underdog board snapshots for open legs (bot/underdog_lines.py): the line
-- for each picked over_under at a point in time, both sides' prices.
CREATE TABLE IF NOT EXISTS ud_line_snaps (
    ts REAL NOT NULL,
    ou_id TEXT NOT NULL,
    line_id TEXT,
    line_type TEXT,
    stat_value REAL,
    status TEXT,
    higher_dec REAL,
    lower_dec REAL
);
CREATE INDEX IF NOT EXISTS idx_ud_line_snaps ON ud_line_snaps (ou_id, ts);

-- Pinnacle player-prop prices for open Underdog legs' players (bot/pinnacle_props.py).
CREATE TABLE IF NOT EXISTS pin_prop_snaps (
    ts REAL NOT NULL,
    league_id INTEGER,
    matchup_id INTEGER,
    player_key TEXT NOT NULL,
    player TEXT,
    stat TEXT NOT NULL,
    start_ts REAL,
    line REAL,
    over_dec REAL,
    under_dec REAL
);
CREATE INDEX IF NOT EXISTS idx_pin_prop_snaps ON pin_prop_snaps (player_key, stat, ts);

-- Which Pinnacle price IS each open Kalshi/Polymarket bet (bot/cross_venue_clv.py);
-- mtype NULL = no Pinnacle equivalent.
CREATE TABLE IF NOT EXISTS pin_targets (
    venue TEXT NOT NULL, market TEXT NOT NULL,
    sport TEXT, away TEXT, home TEXT, mtype TEXT, period INTEGER, tt_side TEXT,
    designation TEXT, points REAL,
    PRIMARY KEY (venue, market)
);
-- Pinnacle game-line snapshots (bot/pinnacle_props.py): one row per market.
CREATE TABLE IF NOT EXISTS pin_game_snaps (
    ts REAL NOT NULL, sport TEXT, away TEXT, home TEXT, start_ts REAL,
    mtype TEXT, period INTEGER, tt_side TEXT,
    d1 TEXT, p1 REAL, dec1 REAL, d2 TEXT, p2 REAL, dec2 REAL
);
CREATE INDEX IF NOT EXISTS idx_pin_game_snaps ON pin_game_snaps (away, home, ts);

-- The OTHER venue's fair kickoff price for a Kalshi/Polymarket bet
-- (bot/cross_venue_clv.py). One row per bet, looked up once.
CREATE TABLE IF NOT EXISTS acct_xclv (
    venue TEXT NOT NULL,
    market TEXT NOT NULL,
    status TEXT NOT NULL,
    prob REAL,
    ref_venue TEXT,
    ref_market TEXT,
    ref_side TEXT,
    note TEXT,
    checked_ts REAL,
    PRIMARY KEY (venue, market)
);

CREATE TABLE IF NOT EXISTS acct_sync_state (
    venue TEXT PRIMARY KEY,
    last_sync_ts REAL NOT NULL,
    balance REAL,                      -- cash balance the venue reported at sync time
    note TEXT
);
"""


_WAL_DONE: set = set()


def _ensure_wal(conn, path) -> None:
    """Switch the file to WAL once per process (2026-11-28: the tracker, ev_main and
    ev_live share one 4 GB file; in the default journal mode a reader waits on any
    writer, and the tracker hit "database is locked" 143 times in a morning). WAL
    lets reads run while one process writes. The setting is stored in the file, so
    this is a no-op after the first success; a failure (another process mid-write)
    is retried on the next connection."""
    if path in _WAL_DONE or path == ":memory:":
        return
    try:
        if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal":
            _WAL_DONE.add(path)
    except sqlite3.OperationalError:
        pass


@contextmanager
def get_conn():
    # 30 s wait instead of the default 5 s before giving up on a lock
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    _ensure_wal(conn, config.DB_PATH)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    db_dir = os.path.dirname(config.DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _migrate(conn):
    """
    Additive, idempotent column migrations for tables that already existed
    on disk before a new column was added to SCHEMA above — `CREATE TABLE
    IF NOT EXISTS` alone does nothing for a table that already exists with
    an older shape. Every project addition before this one avoided this by
    always adding a NEW table instead (see CLAUDE.md's own "own table per
    family" pattern) rather than widening a shared one; `ev_fills` is
    genuinely shared across bot.ev_main/bot.ev_live, so `source` (added
    2026-09-18) needs a real migration instead. Each ALTER is wrapped
    individually — sqlite has no "ADD COLUMN IF NOT EXISTS", so a repeat
    call (every init_db(), i.e. every process start) hits "duplicate
    column" and is ignored; any OTHER failure still surfaces.
    """
    migrations = [
        "ALTER TABLE ev_fills ADD COLUMN source TEXT NOT NULL DEFAULT 'pregame'",
        "ALTER TABLE ev_fills ADD COLUMN closing_fair_prob REAL",
        "ALTER TABLE ev_fills ADD COLUMN closing_n_books INTEGER",
        # Added 2026-09-21 alongside bot/ev_recalibrate.py (Michael: "keep
        # adapting based on the results... This should be dynamic") - the
        # spread across each sharp book's own price for this outcome at
        # decision time (bot/ev_scanner.book_disagreement()), persisted so
        # a future recalibration pass can see whether the CURRENT
        # EV_MAX_BOOK_DISAGREEMENT threshold is actually where real
        # results turn bad, instead of guessing forever. NULL for
        # single-book fills (nothing to disagree with) or older fills
        # logged before this column existed.
        "ALTER TABLE ev_fills ADD COLUMN book_disagreement REAL",
        # Added 2026-09-22 (Michael: "lets start the fix" on live CLV -
        # see the SCHEMA comment above ev_fills's live_snapshot_*/
        # elapsed_pct_at_decision columns for the full reasoning).
        "ALTER TABLE ev_fills ADD COLUMN live_snapshot_delay_s REAL",
        "ALTER TABLE ev_fills ADD COLUMN live_snapshot_ts REAL",
        "ALTER TABLE ev_fills ADD COLUMN live_snapshot_ask REAL",
        "ALTER TABLE ev_fills ADD COLUMN live_snapshot_fair_prob REAL",
        "ALTER TABLE ev_fills ADD COLUMN live_snapshot_n_books INTEGER",
        "ALTER TABLE ev_fills ADD COLUMN elapsed_pct_at_decision REAL",
    ]
    for stmt in migrations:
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise


def log_snapshot(platform, market_id, yes_bid, yes_ask, no_bid, no_ask):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO price_snapshots
               (ts, platform, market_id, yes_bid, yes_ask, no_bid, no_ask)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (time.time(), platform, market_id, yes_bid, yes_ask, no_bid, no_ask),
        )


def log_opportunity(pair_name, kalshi_ticker, poly_id, leg_1, leg_1_price,
                     leg_2, leg_2_price, combined_cost, est_fees, net_edge):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO opportunities
               (ts, pair_name, kalshi_ticker, polymarket_condition_id,
                leg_1, leg_1_price, leg_2, leg_2_price,
                combined_cost, est_fees, net_edge)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (time.time(), pair_name, kalshi_ticker, poly_id,
             leg_1, leg_1_price, leg_2, leg_2_price,
             combined_cost, est_fees, net_edge),
        )


def log_naked_position(game_key, filled_platform, filled_ref, filled_side,
                        filled_price, filled_size_dollars, other_platform,
                        other_ref, other_side, other_price_attempted):
    """
    Record a leg failure that leaves a real, unhedged position open —
    called from execute_matched_opportunity() the moment one leg fills and
    the other doesn't. See the naked_positions table comment above for why
    this exists instead of an automated unwind: this IS the alert, not a
    log of one. Returns the new row's id so a caller could reference it,
    though today's callers don't need to.
    """
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO naked_positions
               (ts, game_key, filled_platform, filled_ref, filled_side,
                filled_price, filled_size_dollars, other_platform, other_ref,
                other_side, other_price_attempted)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (time.time(), game_key, filled_platform, filled_ref, filled_side,
             filled_price, filled_size_dollars, other_platform, other_ref,
             other_side, other_price_attempted),
        )
        return cur.lastrowid


def resolve_naked_position(row_id: int) -> bool:
    """
    Mark one naked_positions row resolved — used by `bot/executor.py`'s
    automated-unwind success path (added 2026-09-16) when it closes a
    position on its own. `python -m bot.naked_positions --resolve` (a
    human closing one by hand) deliberately does NOT call this: that CLI
    supports a `--db` flag to target an arbitrary database file, while
    this function (like every other db.py function) always writes through
    `get_conn()` to the one live `config.DB_PATH` — so it kept its own
    inline UPDATE rather than losing that flexibility. Returns True if a
    row was actually updated (False if it was already resolved, or the id
    doesn't exist).
    """
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE naked_positions SET resolved = 1, resolved_ts = ? "
            "WHERE id = ? AND resolved = 0",
            (time.time(), row_id))
        return cur.rowcount > 0


def open_naked_positions() -> list[dict]:
    """Every unresolved naked_positions row, oldest first."""
    with get_conn() as conn:
        cur = conn.execute("SELECT * FROM naked_positions WHERE resolved = 0 ORDER BY id")
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def has_arb_fill_attempt(game_key: str) -> bool:
    """
    True if ANY process has already attempted (pending or resolved) a
    real execution of this game_key, ever - added 2026-09-22 alongside
    the arb_fills table (see its SCHEMA comment) as the cross-process
    dedup check bot/executor.py's execute_matched_opportunity() runs
    BEFORE its own in-memory RiskManager.has_executed() check, so
    bot.main and bot.live_detector can't each independently execute the
    same game. A game_key already encodes its own date + matchup, so
    "ever" (not scoped to today) is correct - the same real game can
    never recur under the same key.
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM arb_fills WHERE game_key = ? LIMIT 1", (game_key,)
        ).fetchone()
        return row is not None


def record_arb_fill_attempt(game_key, source, kalshi_ref, poly_ref,
                            leg_1_price, leg_2_price, trade_size_dollars) -> int | None:
    """
    Written the INSTANT execute_matched_opportunity() commits to sending
    real orders (before either leg is actually sent) - the row's mere
    EXISTENCE is what has_arb_fill_attempt() checks, so it has to land
    before any network call, not after.

    THIS is the real, atomic cross-process race guard, not just
    has_arb_fill_attempt() alone (a separate SELECT is inherently racy -
    two processes could both read "not present" a moment apart, then both
    insert): game_key is UNIQUE on the table, so if another process's
    INSERT already landed between this call's own has_arb_fill_attempt()
    check and this line, this INSERT raises sqlite3.IntegrityError -
    caught here and treated as "lost the race", returning None instead of
    a row id. Callers MUST treat None as "do not proceed" - see
    execute_matched_opportunity()'s own handling.
    """
    with get_conn() as conn:
        try:
            cur = conn.execute(
                """INSERT INTO arb_fills
                   (ts, game_key, source, kalshi_ref, poly_ref, leg_1_price,
                    leg_2_price, trade_size_dollars, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
                (time.time(), game_key, source, kalshi_ref, poly_ref,
                 leg_1_price, leg_2_price, trade_size_dollars),
            )
        except sqlite3.IntegrityError:
            return None
        return cur.lastrowid


def release_arb_fill_after_miss(row_id: int) -> None:
    """
    A Kalshi leg that filled NOTHING (added 2026-10-10): archive the attempt
    as status 'unfilled' under the game_key '<game_key>#miss<id>', freeing
    the real game_key (UNIQUE on this table) so a later retry can claim it
    again through the same atomic record_arb_fill_attempt() guard. History
    is kept - arb_miss_stats() counts these archived rows for the retry
    cooldown/cap.
    """
    with get_conn() as conn:
        conn.execute(
            "UPDATE arb_fills SET status = 'unfilled', resolved_ts = ?, "
            "game_key = game_key || '#miss' || id WHERE id = ?",
            (time.time(), row_id))


def arb_miss_stats(game_key: str) -> tuple[int, float | None]:
    """(number of archived clean misses, timestamp of the latest) for one
    game_key - see release_arb_fill_after_miss(). Exact prefix match (not
    LIKE, whose '_' wildcard appears in real game keys)."""
    prefix = game_key + "#miss"
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*), MAX(resolved_ts) FROM arb_fills "
            "WHERE substr(game_key, 1, ?) = ?", (len(prefix), prefix)).fetchone()
    return int(row[0] or 0), row[1]


def resolve_arb_fill_attempt(row_id: int, status: str, realized_pnl: float | None = None) -> None:
    """`status`: 'complete' | 'naked_kalshi' | 'naked_polymarket_us' | 'unfilled'."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE arb_fills SET status = ?, realized_pnl = ?, resolved_ts = ? "
            "WHERE id = ?",
            (status, realized_pnl, time.time(), row_id))


def log_ev_fill(matched, opp, side, dry_run, fill_price, size_dollars, source="pregame",
                elapsed_pct_at_decision=None):
    """
    matched: a bot.ev_matcher.MatchedVsSharp. opp: one dict from
    bot.ev_scanner.check_ev_opportunities(matched) - the SAME opportunity
    dict execute_ev_opportunity() already has in hand, so nothing here is
    re-derived. Called once per filled order (real or dry-run) from
    bot/ev_executor.py. `source` distinguishes which detector placed it -
    'pregame' (bot.ev_main) or 'live' (bot.ev_live, wired in 2026-09-18) -
    added so bot/ev_bet_analysis.py's report can break results down by
    detector, since Michael explicitly wants the analyzer to cover both.
    `elapsed_pct_at_decision` (added 2026-09-22): bot.ev_liveness.
    elapsed_fraction(), computed by the caller at decision time (this
    function makes no network/live-object calls of its own) - see
    bot/db.py's SCHEMA comment on ev_fills for what it's for.
    Returns the new row's id.
    """
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO ev_fills
               (ts, sport, family, match_key, event_ref, venue, ref, outcome,
                team, line, away, home, game_date, side, dry_run, fill_price,
                size_dollars, ask, fair_prob, n_books, book_disagreement, fee,
                net_edge, source, elapsed_pct_at_decision)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (time.time(), matched.sport, matched.family, matched.match_key,
             matched.sharp_record.event_ref, matched.venue, opp["ref"],
             opp["outcome"], matched.team, matched.line, matched.away,
             matched.home, matched.game_date.isoformat(), side,
             1 if dry_run else 0, fill_price, size_dollars, opp["ask"],
             opp["fair_prob"], opp["n_books"], opp.get("book_disagreement"),
             opp["fee"], opp["net_edge"], source, elapsed_pct_at_decision),
        )
        return cur.lastrowid


def last_eval_before(sport, family, match_key, venue, outcome, before_ts):
    """
    The most recent <sport>_<family>_ev_evals row (bot/ev_main.py logs
    one on every poll cycle for every matched game - see that module's
    _process_matched()) for this exact match_key/venue/outcome, logged
    strictly BEFORE `before_ts` - added 2026-09-22 for the pregame
    closing-line-value redesign: the last state THIS PROJECT ITSELF
    already logged before a game's real kickoff is a genuine pre-kickoff
    closing line, sourced from continuous local history instead of a
    post-hoc SportsGameOdds re-fetch made well after the game (the old,
    now-abandoned mechanism - see ev_fills.closing_fair_prob's own SCHEMA
    comment). Mirrors bot/ev_report.py's own table-naming convention,
    including the tennis special case (one shared table, not one per
    tour) and the same "table may not exist yet" guard.
    Returns {"fair_prob": ..., "n_books": ...} or None if nothing was
    logged before that time (or the table doesn't exist at all yet).
    """
    if family == "match":  # tennis's one shared table, not <sport>_match_ev_evals
        table, extra_where, params = ("tennis_match_ev_evals", "AND sport = ?",
                                      [match_key, venue, outcome, before_ts, sport])
    else:
        table, extra_where, params = (f"{sport}_{family}_ev_evals", "",
                                      [match_key, venue, outcome, before_ts])
    with get_conn() as conn:
        try:
            row = conn.execute(
                f"SELECT fair_prob, n_books FROM {table} WHERE match_key = ? "
                f"AND venue = ? AND outcome = ? AND ts < ? {extra_where} "
                f"ORDER BY ts DESC LIMIT 1", params).fetchone()
        except sqlite3.OperationalError:
            return None
        return {"fair_prob": row[0], "n_books": row[1]} if row else None


def record_live_snapshot(fill_id, delay_s, snapshot_ts, ask, fair_prob, n_books):
    """
    Added 2026-09-22, widened the same day from a single UPDATE onto
    ev_fills (Michael: "for live clv do multiple not just 60s") to an
    INSERT into ev_live_snapshots instead - bot/ev_live.py's
    _take_live_snapshot() calls this ONCE PER CONFIGURED DELAY
    (config.EV_LIVE_SNAPSHOT_DELAYS_S), some fixed delay after a LIVE fill
    (source='live') actually sent, each with a fresh read of the SAME live
    in-memory venue/sharp objects the fill itself traded against - see
    that function and this table's own SCHEMA comment for the full
    reasoning. Never raises on a bad/missing fill_id - a foreign key
    that doesn't exist yet is still a valid SQLite row here (no FK
    constraint declared), matching the old function's own "the fill row
    itself is what matters, don't let a lost snapshot raise" intent.
    """
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO ev_live_snapshots
               (fill_id, delay_s, snapshot_ts, ask, fair_prob, n_books)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (fill_id, delay_s, snapshot_ts, ask, fair_prob, n_books),
        )


def list_live_snapshots(fill_ids=None):
    """
    Every ev_live_snapshots row, optionally restricted to a specific set
    of ev_fills ids - bot/ev_bet_analysis.py uses this to join snapshots
    back onto their fills for the per-delay drift report/dashboard panel.
    `fill_ids=None` (the default) returns every snapshot ever recorded;
    an empty collection returns [] without a query (SQL "IN ()" is
    invalid, and there's nothing to join against anyway).
    """
    with get_conn() as conn:
        if fill_ids is None:
            cur = conn.execute(
                "SELECT fill_id, delay_s, snapshot_ts, ask, fair_prob, n_books "
                "FROM ev_live_snapshots")
        else:
            fill_ids = list(fill_ids)
            if not fill_ids:
                return []
            placeholders = ",".join("?" * len(fill_ids))
            cur = conn.execute(
                "SELECT fill_id, delay_s, snapshot_ts, ask, fair_prob, n_books "
                f"FROM ev_live_snapshots WHERE fill_id IN ({placeholders})", fill_ids)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def list_open_ev_fills():
    """Every ev_fills row still awaiting resolution - what bot/ev_bet_
    analysis.py's resolver iterates. Also used by its "open positions"
    report section (added 2026-09-21, Michael: "Add report with the bets
    placed and there remaining size") - ts/venue/ref/net_edge/source were
    added to the SELECT for that, not previously needed by the resolver."""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, ts, sport, family, match_key, event_ref, venue, ref, "
            "outcome, team, line, away, home, game_date, dry_run, fill_price, "
            "size_dollars, fee, fair_prob, net_edge, source "
            "FROM ev_fills WHERE status = 'open'")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def today_ev_stake_dollars() -> float:
    """
    Sum of size_dollars for every REAL (dry_run=0) ev_fills row placed
    TODAY (local calendar day) - the daily stake BUDGET check added
    2026-09-18 (config.EV_MAX_DAILY_LOSS_DOLLARS's real meaning for +EV;
    see that constant's comment for why this isn't "loss" in the arb
    sense). Queried fresh from the DB rather than tracked in a process's
    own memory specifically because bot/ev_main.py and bot/ev_live.py are
    two separate processes that can BOTH place real trades now - the DB
    is the only shared source of truth both can see.
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT COALESCE(SUM(size_dollars), 0.0) FROM ev_fills "
            "WHERE dry_run = 0 AND date(ts, 'unixepoch', 'localtime') "
            "= date('now', 'localtime')")
        return cur.fetchone()[0]


def count_open_real_ev_fills() -> int:
    """
    Real (dry_run=0), still-unresolved ev_fills rows right now - the
    DB-backed concurrent-position count for config.EV_MAX_CONCURRENT_
    POSITIONS, same cross-process reasoning as today_ev_stake_dollars().
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT COUNT(*) FROM ev_fills WHERE dry_run = 0 AND status = 'open'")
        return cur.fetchone()[0]


def count_real_ev_fills_for_game(away: str, home: str, game_date: str) -> int:
    """
    Real (dry_run=0) ev_fills already placed on this SPECIFIC real-world
    game - ANY family/outcome/status - added 2026-09-19 (Michael: "make
    sure that not too many bets are in the same game that they repeat
    each other"). A real live game found this concretely: 14 of 25 real
    fills so far were all on ONE game (houston-texas tech), across
    moneyline/spread/total/team_total, as its live win probability swung
    back and forth - correlated exposure to one real outcome stacked up
    under the guise of looking like independent bets. away/home are
    matched.away/matched.home exactly as stored (already the SAME
    canonical team keys venue and sharp records share, no re-resolution
    needed) - the (away, home, game_date) triple identifies one real
    game regardless of which market family or outcome was bet on it.
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT COUNT(*) FROM ev_fills WHERE dry_run = 0 AND away = ? "
            "AND home = ? AND game_date = ?",
            (away, home, game_date))
        return cur.fetchone()[0]


def has_real_ev_fill(match_key: str, outcome: str) -> bool:
    """
    REAL BUG found live 2026-09-19 (a fresh ~10h run turned up 5 real
    duplicate positions): bot/ev_executor.py's dedup_key check
    (`risk_manager.has_executed(f"{match_key}|{outcome}")`) only guards
    against a SECOND execution within the SAME process's own in-memory
    RiskManager - but bot.ev_main (pregame) and bot.ev_live (live) are
    two SEPARATE OS processes, each with its own RiskManager instance,
    so neither has any idea the other already bet the same outcome.
    Confirmed live: 5 real CFB moneylines were each bought TWICE for real
    money, once by bot.ev_main minutes-to-hours before the game went
    live, and again by bot.ev_live once it did - the exact same
    match_key AND outcome both times (e.g. "cfbgame|2026-09-19|kansas
    state-tulane" / "tulane", $3.46 at 09:08 then $4.65 at 10:09).
    Queried fresh from the DB, same cross-process reasoning as
    today_ev_stake_dollars()/count_open_real_ev_fills() above - the
    in-memory dedup stays too (cheap, catches same-process repeats
    without a DB round trip), this is the check that actually closes the
    cross-process gap.
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT 1 FROM ev_fills WHERE dry_run = 0 AND match_key = ? "
            "AND outcome = ? LIMIT 1",
            (match_key, outcome))
        return cur.fetchone() is not None


def has_real_ev_fill_for_opposite_outcome(match_key: str, outcome: str) -> bool:
    """
    Added 2026-09-21 (Michael: "I also think betting both side like
    (putting seahawks win at first then cardinals win next) isn't very
    good"). A match_key already identifies ONE specific real-world
    proposition (a team+line for spread, a team+line for total, etc), so
    any OTHER already-placed real fill sharing that SAME match_key is, by
    construction, a bet on the opposite/complementary outcome of the
    identical proposition - e.g. betting "bears" then later "panthers" on
    the SAME nflgame match_key, or "cover" then "no_cover" on the SAME
    nflspread match_key. Unlike arb's two-leg hedge (which deliberately
    buys both sides to lock a profit), a +EV bet is a single unhedged
    directional view - taking BOTH sides of the same proposition doesn't
    hedge anything here, it just guarantees paying the vig/fees on
    whichever leg loses while the other wins, which is a losing trade by
    construction unless the two edges happen to be identical in
    magnitude (they usually aren't, since fair_prob/ask move between the
    two decisions). Checked BEFORE sending, same cross-process DB-backed
    pattern as has_real_ev_fill() above (this can trigger across
    bot.ev_main and bot.ev_live just as easily as within one process -
    e.g. ev_main bets the favorite pregame, then ev_live independently
    finds value on the underdog once the game goes live).
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT 1 FROM ev_fills WHERE dry_run = 0 AND match_key = ? "
            "AND outcome != ? LIMIT 1",
            (match_key, outcome))
        return cur.fetchone() is not None


def has_real_ev_fill_for_contract(ref: str, side: str) -> bool:
    """
    Cross-process analogue of the same-session `kalshi_contract|ref|side`
    guard in bot/ev_executor.py (added earlier the same day for the
    reconstructed-spread duplicate-contract case) - that guard has the
    IDENTICAL cross-process blind spot has_real_ev_fill() above fixes for
    match_key|outcome, since it also only checks the in-memory
    RiskManager. Only meaningful for kalshi (Polymarket US opportunities
    are never reconstructed - see ev_spread_reconstruct.py).
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT 1 FROM ev_fills WHERE dry_run = 0 AND venue = 'kalshi' "
            "AND ref = ? AND side = ? LIMIT 1",
            (ref, side))
        return cur.fetchone() is not None


def mark_ev_fill_resolved(fill_id, result, realized_pnl,
                          closing_fair_prob=None, closing_n_books=None):
    """result: 'win' | 'loss' | 'push'. closing_fair_prob/closing_n_books
    (added 2026-09-18): the sharp consensus for this exact outcome,
    re-derived from the SAME event object already fetched to grade the
    result - see bot/ev_bet_analysis.py's _closing_fair_prob(). None when
    it couldn't be computed (e.g. the market type/line no longer appears
    in the event's odds) - a fill can be graded without ever getting a
    closing-line comparison, and that's a normal, expected gap, not an
    error."""
    with get_conn() as conn:
        conn.execute(
            """UPDATE ev_fills SET status = 'resolved', result = ?,
               realized_pnl = ?, resolved_ts = ?,
               closing_fair_prob = ?, closing_n_books = ? WHERE id = ?""",
            (result, realized_pnl, time.time(),
             closing_fair_prob, closing_n_books, fill_id),
        )


def mark_ev_fill_unresolvable(fill_id):
    """The event's final score was never found (e.g. postponed/canceled) -
    keeps it out of `list_open_ev_fills()`'s repeated retry loop without
    pretending it resolved to a real win/loss."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE ev_fills SET status = 'unresolvable', resolved_ts = ? WHERE id = ?",
            (time.time(), fill_id),
        )


def list_resolved_ev_fills():
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, sport, family, match_key, outcome, team, line, "
            "dry_run, fill_price, size_dollars, fee, fair_prob, ask, "
            "n_books, book_disagreement, net_edge, result, realized_pnl, "
            "ts, resolved_ts, source, closing_fair_prob, closing_n_books, "
            "elapsed_pct_at_decision "
            "FROM ev_fills WHERE status = 'resolved' ORDER BY ts")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def get_dynamic_param(name: str, default: float) -> float:
    """
    Added 2026-09-21 alongside bot/ev_recalibrate.py - the CURRENT live
    value for a self-tuning threshold (e.g. EV_SINGLE_BOOK_MIN_EDGE),
    falling back to `default` (always the config.py constant, at the call
    site) when no row exists yet - a fresh deployment or a param that
    hasn't accumulated enough real data to recalibrate yet must behave
    identically to before this system existed, never silently use 0 or
    crash.

    Called from bot/ev_matcher.py's sharp_flags() - a VERY hot path (every
    outcome of every match evaluation, many callers/tests that never set
    up an isolated DB at all) - so any sqlite-level failure (missing
    table on a DB predating this feature, a bad/missing DB_PATH in a test
    context) fails closed to `default` rather than raising. This must
    never be the thing that breaks live matching.
    """
    try:
        with get_conn() as conn:
            cur = conn.execute(
                "SELECT value FROM ev_dynamic_params WHERE name = ?", (name,))
            row = cur.fetchone()
            return row[0] if row is not None else default
    except sqlite3.Error:
        return default


def set_dynamic_param(name: str, value: float, sample_size: int, note: str = "") -> None:
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO ev_dynamic_params (name, value, updated_ts, sample_size, note)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET
                 value = excluded.value, updated_ts = excluded.updated_ts,
                 sample_size = excluded.sample_size, note = excluded.note""",
            (name, value, time.time(), sample_size, note),
        )


def list_dynamic_params() -> list[dict]:
    """Every currently-live self-tuned value - what bot/ev_bet_analysis.py's
    report prints so a glance shows what's actually governing execution
    right now, not just the config.py defaults."""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT name, value, updated_ts, sample_size, note "
            "FROM ev_dynamic_params ORDER BY name")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def _ask(game, team):
    side = game.sides.get(team)
    return side.ask if side else None


def log_game_eval(cycle_ts, matched, combo):
    """
    matched: a bot.mlb_matcher.MatchedGame. combo: a dict from
    arb_scanner.best_combo() (or None). One row per matched game per cycle.
    """
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO game_evals
               (ts, game_key, game_date, game_period, direction, kalshi_team,
                pmus_team, kalshi_ask, pmus_ask, combined_cost, est_fees,
                net_edge, kalshi_ask_size, kalshi_away_ask, kalshi_home_ask,
                pmus_away_ask, pmus_home_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_team", ""),
             combo.get("pmus_team", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _ask(k, matched.away), _ask(k, matched.home),
             _ask(p, matched.away), _ask(p, matched.home),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def _side_ask(record, side):
    s = record.sides.get(side)
    return s.ask if s else None


def log_total_eval(cycle_ts, matched, combo):
    """
    matched: a bot.mlb_matcher.MatchedTotal. combo: a dict from
    arb_scanner.best_total_combo() (or None). One row per matched total per
    cycle — the totals analogue of log_game_eval().
    """
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO total_evals
               (ts, game_key, game_date, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_over_ask,
                kalshi_under_ask, pmus_over_ask, pmus_under_ask, tradeable,
                flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "over"), _side_ask(k, "under"),
             _side_ask(p, "over"), _side_ask(p, "under"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_spread_eval(cycle_ts, matched, combo):
    """
    matched: a bot.mlb_matcher.MatchedSpread. combo: a dict from
    arb_scanner.best_spread_combo() (or None). One row per matched spread
    per cycle — the spread analogue of log_game_eval().
    """
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO spread_evals
               (ts, game_key, game_date, team, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_cover_ask,
                kalshi_no_cover_ask, pmus_cover_ask, pmus_no_cover_ask,
                tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.team, matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "cover"), _side_ask(k, "no_cover"),
             _side_ask(p, "cover"), _side_ask(p, "no_cover"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_f5_winner_eval(cycle_ts, matched, combo):
    """
    matched: a bot.mlb_matcher.MatchedF5Winner. combo: a dict from
    arb_scanner.best_f5_winner_combo() (or None). The F5-winner analogue
    of log_game_eval().
    """
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO f5_winner_evals
               (ts, game_key, game_date, outcome, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_yes_ask,
                kalshi_no_ask, pmus_yes_ask, pmus_no_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.outcome, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "yes"), _side_ask(k, "no"),
             _side_ask(p, "yes"), _side_ask(p, "no"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_f5_total_eval(cycle_ts, matched, combo):
    """matched: a bot.mlb_matcher.MatchedF5Total. The F5 analogue of
    log_total_eval()."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO f5_total_evals
               (ts, game_key, game_date, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_over_ask,
                kalshi_under_ask, pmus_over_ask, pmus_under_ask, tradeable,
                flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "over"), _side_ask(k, "under"),
             _side_ask(p, "over"), _side_ask(p, "under"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_f5_spread_eval(cycle_ts, matched, combo):
    """matched: a bot.mlb_matcher.MatchedF5Spread. The F5 analogue of
    log_spread_eval()."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO f5_spread_evals
               (ts, game_key, game_date, team, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_cover_ask,
                kalshi_no_cover_ask, pmus_cover_ask, pmus_no_cover_ask,
                tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.team, matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "cover"), _side_ask(k, "no_cover"),
             _side_ask(p, "cover"), _side_ask(p, "no_cover"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


# --------------------------------------------------------------------------
# College football (CFB) — a second SPORT, wired 2026-09-13. Same shapes
# as their MLB analogues (game/total/spread mirror log_game_eval/
# log_total_eval/log_spread_eval exactly; team_total and overtime both
# use yes/no sides, mirroring log_f5_winner_eval's shape).
# --------------------------------------------------------------------------

def log_cfb_game_eval(cycle_ts, matched, combo):
    """matched: a bot.cfb_matcher.MatchedGame. The CFB analogue of
    log_game_eval()."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO cfb_game_evals
               (ts, game_key, game_date, game_period, direction, kalshi_team,
                pmus_team, kalshi_ask, pmus_ask, combined_cost, est_fees,
                net_edge, kalshi_ask_size, kalshi_away_ask, kalshi_home_ask,
                pmus_away_ask, pmus_home_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_team", ""),
             combo.get("pmus_team", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _ask(k, matched.away), _ask(k, matched.home),
             _ask(p, matched.away), _ask(p, matched.home),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_cfb_total_eval(cycle_ts, matched, combo):
    """matched: a bot.cfb_matcher.MatchedTotal. The CFB analogue of
    log_total_eval()."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO cfb_total_evals
               (ts, game_key, game_date, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_over_ask,
                kalshi_under_ask, pmus_over_ask, pmus_under_ask, tradeable,
                flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "over"), _side_ask(k, "under"),
             _side_ask(p, "over"), _side_ask(p, "under"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_cfb_spread_eval(cycle_ts, matched, combo):
    """matched: a bot.cfb_matcher.MatchedSpread. The CFB analogue of
    log_spread_eval()."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO cfb_spread_evals
               (ts, game_key, game_date, team, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_cover_ask,
                kalshi_no_cover_ask, pmus_cover_ask, pmus_no_cover_ask,
                tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.team, matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "cover"), _side_ask(k, "no_cover"),
             _side_ask(p, "cover"), _side_ask(p, "no_cover"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_cfb_team_total_eval(cycle_ts, matched, combo):
    """matched: a bot.cfb_matcher.MatchedTeamTotal. The CFB analogue of
    log_f5_winner_eval()'s yes/no shape, plus team + line."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO cfb_team_total_evals
               (ts, game_key, game_date, team, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_yes_ask,
                kalshi_no_ask, pmus_yes_ask, pmus_no_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.team, matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "yes"), _side_ask(k, "no"),
             _side_ask(p, "yes"), _side_ask(p, "no"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_cfb_overtime_eval(cycle_ts, matched, combo):
    """matched: a bot.cfb_matcher.MatchedOvertime. Same yes/no shape as
    team_total above, minus team (overtime has no team dimension)."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO cfb_overtime_evals
               (ts, game_key, game_date, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_yes_ask,
                kalshi_no_ask, pmus_yes_ask, pmus_no_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "yes"), _side_ask(k, "no"),
             _side_ask(p, "yes"), _side_ask(p, "no"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


# --------------------------------------------------------------------------
# NFL — a THIRD SPORT, wired 2026-09-13. Same shapes as their CFB/MLB
# analogues; log_nfl_overtime_eval has NO `line` param (NFL overtime has
# no line dimension - see bot/nfl_ingest.py).
# --------------------------------------------------------------------------

def log_nfl_game_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_matcher.MatchedGame. The NFL analogue of
    log_game_eval()."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_game_evals
               (ts, game_key, game_date, game_period, direction, kalshi_team,
                pmus_team, kalshi_ask, pmus_ask, combined_cost, est_fees,
                net_edge, kalshi_ask_size, kalshi_away_ask, kalshi_home_ask,
                pmus_away_ask, pmus_home_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_team", ""),
             combo.get("pmus_team", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _ask(k, matched.away), _ask(k, matched.home),
             _ask(p, matched.away), _ask(p, matched.home),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_total_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_matcher.MatchedTotal. The NFL analogue of
    log_total_eval()."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_total_evals
               (ts, game_key, game_date, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_over_ask,
                kalshi_under_ask, pmus_over_ask, pmus_under_ask, tradeable,
                flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "over"), _side_ask(k, "under"),
             _side_ask(p, "over"), _side_ask(p, "under"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_spread_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_matcher.MatchedSpread. The NFL analogue of
    log_spread_eval()."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_spread_evals
               (ts, game_key, game_date, team, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_cover_ask,
                kalshi_no_cover_ask, pmus_cover_ask, pmus_no_cover_ask,
                tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.team, matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "cover"), _side_ask(k, "no_cover"),
             _side_ask(p, "cover"), _side_ask(p, "no_cover"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_team_total_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_matcher.MatchedTeamTotal."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_team_total_evals
               (ts, game_key, game_date, team, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_yes_ask,
                kalshi_no_ask, pmus_yes_ask, pmus_no_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.team, matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "yes"), _side_ask(k, "no"),
             _side_ask(p, "yes"), _side_ask(p, "no"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_overtime_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_matcher.MatchedOvertime. NO `line` column -
    unlike CFB's overtime ladder, NFL overtime has no line dimension."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_overtime_evals
               (ts, game_key, game_date, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_yes_ask,
                kalshi_no_ask, pmus_yes_ask, pmus_no_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "yes"), _side_ask(k, "no"),
             _side_ask(p, "yes"), _side_ask(p, "no"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_first_half_total_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_matcher.MatchedFirstHalfTotal (combined score) -
    added after correcting the original 1st-half build's "no counterpart"
    conclusion."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_first_half_total_evals
               (ts, game_key, game_date, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_over_ask,
                kalshi_under_ask, pmus_over_ask, pmus_under_ask,
                tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "over"), _side_ask(k, "under"),
             _side_ask(p, "over"), _side_ask(p, "under"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_first_half_winner_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_matcher.MatchedFirstHalfWinner - the 1st-half
    analogue of log_f5_winner_eval()."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_first_half_winner_evals
               (ts, game_key, game_date, outcome, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_yes_ask,
                kalshi_no_ask, pmus_yes_ask, pmus_no_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.outcome, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "yes"), _side_ask(k, "no"),
             _side_ask(p, "yes"), _side_ask(p, "no"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_first_half_spread_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_matcher.MatchedFirstHalfSpread."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_first_half_spread_evals
               (ts, game_key, game_date, team, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_cover_ask,
                kalshi_no_cover_ask, pmus_cover_ask, pmus_no_cover_ask,
                tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.team, matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "cover"), _side_ask(k, "no_cover"),
             _side_ask(p, "cover"), _side_ask(p, "no_cover"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_first_half_team_total_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_matcher.MatchedFirstHalfTeamTotal."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_first_half_team_total_evals
               (ts, game_key, game_date, team, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_yes_ask,
                kalshi_no_ask, pmus_yes_ask, pmus_no_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.game_key, matched.game_date.isoformat(),
             matched.team, matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "yes"), _side_ask(k, "no"),
             _side_ask(p, "yes"), _side_ask(p, "no"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_period_winner_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_periods.MatchedPeriodWinner. ONE shared table
    for all five periods (period column), unlike every other NFL family
    here - see the schema comment above nfl_period_winner_evals."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_period_winner_evals
               (ts, period, game_key, game_date, outcome, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_yes_ask,
                kalshi_no_ask, pmus_yes_ask, pmus_no_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.period, matched.game_key, matched.game_date.isoformat(),
             matched.outcome, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "yes"), _side_ask(k, "no"),
             _side_ask(p, "yes"), _side_ask(p, "no"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_period_spread_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_periods.MatchedPeriodSpread."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_period_spread_evals
               (ts, period, game_key, game_date, team, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_cover_ask,
                kalshi_no_cover_ask, pmus_cover_ask, pmus_no_cover_ask,
                tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.period, matched.game_key, matched.game_date.isoformat(),
             matched.team, matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "cover"), _side_ask(k, "no_cover"),
             _side_ask(p, "cover"), _side_ask(p, "no_cover"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_period_total_eval(cycle_ts, matched, combo):
    """matched: a bot.nfl_periods.MatchedPeriodTotal."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO nfl_period_total_evals
               (ts, period, game_key, game_date, line, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_over_ask,
                kalshi_under_ask, pmus_over_ask, pmus_under_ask,
                tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.period, matched.game_key, matched.game_date.isoformat(),
             matched.line, getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "over"), _side_ask(k, "under"),
             _side_ask(p, "over"), _side_ask(p, "under"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


# --------------------------------------------------------------------------
# Tennis — added 2026-09-14. FOUR log functions (one per shared table -
# see the schema comment above tennis_match_evals for why four tables
# cover six families).
# --------------------------------------------------------------------------

def log_tennis_match_eval(cycle_ts, matched, combo):
    """matched: a bot.tennis_matcher.MatchedMatch."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO tennis_match_evals
               (ts, tour, game_key, match_date, game_period, direction,
                kalshi_side, pmus_side, kalshi_ask, pmus_ask, combined_cost,
                est_fees, net_edge, kalshi_ask_size, kalshi_a_ask, kalshi_b_ask,
                pmus_a_ask, pmus_b_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.tour, matched.game_key, matched.match_date.isoformat(),
             getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _ask(k, matched.player_a), _ask(k, matched.player_b),
             _ask(p, matched.player_a), _ask(p, matched.player_b),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_tennis_total_eval(cycle_ts, matched, combo):
    """matched: a bot.tennis_matcher.MatchedTotal (game total or total sets,
    distinguished by matched.unit)."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO tennis_total_evals
               (ts, tour, unit, game_key, match_date, line, game_period,
                direction, kalshi_side, pmus_side, kalshi_ask, pmus_ask,
                combined_cost, est_fees, net_edge, kalshi_ask_size,
                kalshi_over_ask, kalshi_under_ask, pmus_over_ask,
                pmus_under_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.tour, matched.unit, matched.game_key,
             matched.match_date.isoformat(), matched.line,
             getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "over"), _side_ask(k, "under"),
             _side_ask(p, "over"), _side_ask(p, "under"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_tennis_spread_eval(cycle_ts, matched, combo):
    """matched: a bot.tennis_matcher.MatchedSpread (game spread or set
    spread, distinguished by matched.unit)."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO tennis_spread_evals
               (ts, tour, unit, game_key, match_date, player, line, game_period,
                direction, kalshi_side, pmus_side, kalshi_ask, pmus_ask,
                combined_cost, est_fees, net_edge, kalshi_ask_size,
                kalshi_cover_ask, kalshi_no_cover_ask, pmus_cover_ask,
                pmus_no_cover_ask, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.tour, matched.unit, matched.game_key,
             matched.match_date.isoformat(), matched.player, matched.line,
             getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _side_ask(k, "cover"), _side_ask(k, "no_cover"),
             _side_ask(p, "cover"), _side_ask(p, "no_cover"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_tennis_set_winner_eval(cycle_ts, matched, combo):
    """matched: a bot.tennis_matcher.MatchedSetWinner."""
    combo = combo or {}
    k, p = matched.kalshi, matched.polymarket
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO tennis_set_winner_evals
               (ts, tour, set_number, game_key, match_date, game_period,
                direction, kalshi_side, pmus_side, kalshi_ask, pmus_ask,
                combined_cost, est_fees, net_edge, kalshi_ask_size,
                kalshi_a_ask, kalshi_b_ask, pmus_a_ask, pmus_b_ask,
                tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.tour, matched.set_number, matched.game_key,
             matched.match_date.isoformat(), getattr(p, "live_state", "") or "",
             combo.get("direction", ""), combo.get("kalshi_side", ""),
             combo.get("pmus_side", ""), combo.get("kalshi_ask"),
             combo.get("pmus_ask"), combo.get("combined_cost"),
             combo.get("est_fees"), combo.get("net_edge"),
             combo.get("kalshi_ask_size"),
             _ask(k, matched.player_a), _ask(k, matched.player_b),
             _ask(p, matched.player_a), _ask(p, matched.player_b),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


# --- Exchange account history (bot/account_sync.py) -------------------------

def upsert_acct_rows(fills=(), settlements=(), cash=()) -> None:
    """Write synced account rows; re-syncing the same ids just overwrites."""
    with get_conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO acct_fills (venue, fill_id, ts, market, event, title, "
            "contract, action, qty, price, fee, origin, order_id) "
            "VALUES (:venue, :fill_id, :ts, :market, :event, :title, :contract, :action, "
            ":qty, :price, :fee, :origin, :order_id)", list(fills))
        conn.executemany(
            "INSERT OR REPLACE INTO acct_settlements (venue, market, ts, result, payout) "
            "VALUES (:venue, :market, :ts, :result, :payout)", list(settlements))
        conn.executemany(
            "INSERT OR REPLACE INTO acct_cash (venue, txn_id, ts, kind, amount, status) "
            "VALUES (:venue, :txn_id, :ts, :kind, :amount, :status)", list(cash))


def record_acct_sync(venue: str, balance: float | None, note: str = "") -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO acct_sync_state (venue, last_sync_ts, balance, note) "
            "VALUES (?, ?, ?, ?)", (venue, time.time(), balance, note))


def _acct_select(sql: str, args=()) -> list[dict]:
    with get_conn() as conn:
        cur = conn.execute(sql, args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def list_acct_fills() -> list[dict]:
    return _acct_select("SELECT * FROM acct_fills ORDER BY ts")


def list_acct_settlements() -> list[dict]:
    return _acct_select("SELECT * FROM acct_settlements")


def list_acct_cash() -> list[dict]:
    return _acct_select("SELECT * FROM acct_cash ORDER BY ts")


def list_acct_sync_state() -> list[dict]:
    return _acct_select("SELECT * FROM acct_sync_state")


def known_acct_fill_ids(venue: str) -> set[str]:
    with get_conn() as conn:
        return {r[0] for r in conn.execute(
            "SELECT fill_id FROM acct_fills WHERE venue = ?", (venue,))}


def store_acct_kickoff(venue: str, event: str, kickoff_ts: float | None) -> None:
    with get_conn() as conn:
        conn.execute("INSERT OR REPLACE INTO acct_kickoffs (venue, event, kickoff_ts, checked_ts) "
                     "VALUES (?, ?, ?, ?)", (venue, event, kickoff_ts, time.time()))


def list_acct_kickoffs() -> list[dict]:
    return _acct_select("SELECT * FROM acct_kickoffs")


def store_acct_clv(venue: str, market: str, status: str, kickoff_ts: float | None, *,
                   ref_ts=None, price_ts=None, a_ask=None, b_ask=None, a_fair=None,
                   b_fair=None) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO acct_clv (venue, market, status, kickoff_ts, ref_ts, price_ts, "
            "a_ask, b_ask, a_fair, b_fair, checked_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (venue, market, status, kickoff_ts, ref_ts, price_ts, a_ask, b_ask, a_fair, b_fair,
             time.time()))


def list_acct_clv() -> list[dict]:
    return _acct_select("SELECT * FROM acct_clv")


def upsert_ud_entries(rows) -> None:
    with get_conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO ud_entries (entry_id, created_ts, settled_ts, state, fee, payout, "
            "result, multiplier, bonus, slip_type, title, legs_json) VALUES (:entry_id, :created_ts, "
            ":settled_ts, :state, :fee, :payout, :result, :multiplier, :bonus, :slip_type, :title, "
            ":legs_json)", list(rows))


def list_ud_entries() -> list[dict]:
    return _acct_select("SELECT * FROM ud_entries ORDER BY created_ts")


def store_ud_leg_clv(entry_id: str, leg_idx: int, row: dict) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO ud_leg_clv (entry_id, leg_idx, status, p, method, series, tickers, "
            "note, checked_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (entry_id, leg_idx, row["status"], row.get("p"), row.get("method"), row.get("series"),
             row.get("tickers"), row.get("note"), time.time()))


def list_ud_leg_clv() -> list[dict]:
    return _acct_select("SELECT * FROM ud_leg_clv")


def upsert_arb_rows(trades=(), attempts=()) -> None:
    with get_conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO arb_trades (trade_id, ts, game_key, source, kalshi_ref, poly_ref, "
            "leg_1_price, leg_2_price, size_dollars, status, resolved_ts) VALUES (:trade_id, :ts, "
            ":game_key, :source, :kalshi_ref, :poly_ref, :leg_1_price, :leg_2_price, :size_dollars, "
            ":status, :resolved_ts)", list(trades))
        conn.executemany(
            "INSERT OR REPLACE INTO arb_attempts (attempt_id, ts, pair, mode, kalshi_ref, poly_ref, raw) "
            "VALUES (:attempt_id, :ts, :pair, :mode, :kalshi_ref, :poly_ref, :raw)", list(attempts))


def list_arb_trades() -> list[dict]:
    return _acct_select("SELECT * FROM arb_trades ORDER BY ts")


def list_arb_attempts() -> list[dict]:
    return _acct_select("SELECT * FROM arb_attempts ORDER BY ts")


def store_ud_line_snaps(rows) -> None:
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO ud_line_snaps (ts, ou_id, line_id, line_type, stat_value, status, higher_dec, "
            "lower_dec) VALUES (:ts, :ou_id, :line_id, :line_type, :stat_value, :status, :higher_dec, "
            ":lower_dec)", list(rows))


def list_ud_line_snaps() -> list[dict]:
    return _acct_select("SELECT * FROM ud_line_snaps ORDER BY ts")


def delete_acct_clv(venue: str, markets) -> None:
    """Forget stored closes so the next CLV update looks them up again."""
    with get_conn() as conn:
        conn.executemany("DELETE FROM acct_clv WHERE venue = ? AND market = ?",
                         [(venue, m) for m in markets])


def store_pin_prop_snaps(rows) -> None:
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO pin_prop_snaps (ts, league_id, matchup_id, player_key, player, stat, start_ts, line, "
            "over_dec, under_dec) VALUES (:ts, :league_id, :matchup_id, :player_key, :player, :stat, :start_ts, "
            ":line, :over_dec, :under_dec)", list(rows))


def list_pin_prop_snaps() -> list[dict]:
    return _acct_select("SELECT * FROM pin_prop_snaps ORDER BY ts")


def store_acct_xclv(venue: str, market: str, row: dict) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO acct_xclv (venue, market, status, prob, ref_venue, ref_market, ref_side, note, "
            "checked_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (venue, market, row["status"], row.get("prob"), row.get("ref_venue"), row.get("ref_market"),
             row.get("ref_side"), row.get("note"), time.time()))


def list_acct_xclv() -> list[dict]:
    return _acct_select("SELECT * FROM acct_xclv")


def store_pin_target(venue: str, market: str, t: dict | None) -> None:
    t = t or {}
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO pin_targets (venue, market, sport, away, home, mtype, period, tt_side, "
            "designation, points) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (venue, market, t.get("sport"), t.get("away"), t.get("home"), t.get("mtype"), t.get("period"),
             t.get("tt_side"), t.get("designation"), t.get("points")))


def list_pin_targets() -> list[dict]:
    return _acct_select("SELECT * FROM pin_targets")


def store_pin_game_snaps(rows) -> None:
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO pin_game_snaps (ts, sport, away, home, start_ts, mtype, period, tt_side, d1, p1, dec1, "
            "d2, p2, dec2) VALUES (:ts, :sport, :away, :home, :start_ts, :mtype, :period, :tt_side, :d1, :p1, "
            ":dec1, :d2, :p2, :dec2)", list(rows))


def list_pin_game_snaps() -> list[dict]:
    return _acct_select("SELECT * FROM pin_game_snaps ORDER BY ts")


def list_pin_game_snaps_recent(since: float) -> list[dict]:
    return _acct_select("SELECT * FROM pin_game_snaps WHERE ts >= ?", (since,))
