"""
Logging functions for the sharp-book +EV comparison tables (ev_opportunities,
<sport>_<family>_ev_evals — see their CREATE TABLE statements in bot/db.py's
SCHEMA). Kept in their own module rather than appended into bot/db.py
directly: db.py is under heavy concurrent edit from another in-flight
build on this same repo (NFL period markets), and its schema additions
already landed there cleanly — only these log functions live here, reusing
db.get_conn()/db.SCHEMA exactly as db.py's own functions do. No functional
difference from being defined in db.py itself.

`matched` is a bot.ev_matcher.MatchedVsSharp; `combo` is a dict from
bot.ev_scanner.best_ev_opportunity() (or None, when nothing scored).
"""

import time

from . import db


def log_ev_opportunity(sport, family, match_key, venue, opp):
    """opp: one dict from bot.ev_scanner.check_ev_opportunities()."""
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO ev_opportunities
               (ts, sport, family, match_key, venue, ref, outcome, ask,
                fair_prob, n_books, fee, net_edge)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (time.time(), sport, family, match_key, venue, opp["ref"],
             opp["outcome"], opp["ask"], opp["fair_prob"], opp["n_books"],
             opp["fee"], opp["net_edge"]),
        )


def _log_game_eval(table, cycle_ts, matched, combo):
    combo = combo or {}
    with db.get_conn() as conn:
        conn.execute(
            f"""INSERT INTO {table}
               (ts, match_key, game_date, venue, outcome, ask, fair_prob,
                n_books, fee, net_edge, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.match_key, matched.game_date.isoformat(),
             matched.venue, combo.get("outcome"), combo.get("ask"),
             combo.get("fair_prob"), combo.get("n_books"), combo.get("fee"),
             combo.get("net_edge"), 1 if matched.tradeable() else 0,
             "; ".join(matched.flags)),
        )


def _log_spread_eval(table, cycle_ts, matched, combo):
    combo = combo or {}
    with db.get_conn() as conn:
        conn.execute(
            f"""INSERT INTO {table}
               (ts, match_key, game_date, venue, team, line, outcome, ask,
                fair_prob, n_books, fee, net_edge, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.match_key, matched.game_date.isoformat(),
             matched.venue, matched.team, matched.line, combo.get("outcome"),
             combo.get("ask"), combo.get("fair_prob"), combo.get("n_books"),
             combo.get("fee"), combo.get("net_edge"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def _log_total_eval(table, cycle_ts, matched, combo):
    combo = combo or {}
    with db.get_conn() as conn:
        conn.execute(
            f"""INSERT INTO {table}
               (ts, match_key, game_date, venue, line, outcome, ask,
                fair_prob, n_books, fee, net_edge, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.match_key, matched.game_date.isoformat(),
             matched.venue, matched.line, combo.get("outcome"),
             combo.get("ask"), combo.get("fair_prob"), combo.get("n_books"),
             combo.get("fee"), combo.get("net_edge"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )


def log_nfl_game_ev_eval(cycle_ts, matched, combo):
    _log_game_eval("nfl_game_ev_evals", cycle_ts, matched, combo)


def log_nfl_spread_ev_eval(cycle_ts, matched, combo):
    _log_spread_eval("nfl_spread_ev_evals", cycle_ts, matched, combo)


def log_nfl_total_ev_eval(cycle_ts, matched, combo):
    _log_total_eval("nfl_total_ev_evals", cycle_ts, matched, combo)


def log_cfb_game_ev_eval(cycle_ts, matched, combo):
    _log_game_eval("cfb_game_ev_evals", cycle_ts, matched, combo)


def log_cfb_spread_ev_eval(cycle_ts, matched, combo):
    _log_spread_eval("cfb_spread_ev_evals", cycle_ts, matched, combo)


def log_cfb_total_ev_eval(cycle_ts, matched, combo):
    _log_total_eval("cfb_total_ev_evals", cycle_ts, matched, combo)


def log_cfb_team_total_ev_eval(cycle_ts, matched, combo):
    _log_spread_eval("cfb_team_total_ev_evals", cycle_ts, matched, combo)


def log_nfl_team_total_ev_eval(cycle_ts, matched, combo):
    _log_spread_eval("nfl_team_total_ev_evals", cycle_ts, matched, combo)


def log_mlb_game_ev_eval(cycle_ts, matched, combo):
    _log_game_eval("mlb_game_ev_evals", cycle_ts, matched, combo)


def log_mlb_spread_ev_eval(cycle_ts, matched, combo):
    _log_spread_eval("mlb_spread_ev_evals", cycle_ts, matched, combo)


def log_mlb_total_ev_eval(cycle_ts, matched, combo):
    _log_total_eval("mlb_total_ev_evals", cycle_ts, matched, combo)


def log_mlb_team_total_ev_eval(cycle_ts, matched, combo):
    _log_spread_eval("mlb_team_total_ev_evals", cycle_ts, matched, combo)


def log_tennis_match_ev_eval(cycle_ts, matched, combo):
    """One shared table for both tours - matched.sport is already
    'tennis_atp' or 'tennis_wta', recorded in the sport column so a single
    table can hold both (see bot/db.py's schema comment)."""
    combo = combo or {}
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO tennis_match_ev_evals
               (ts, sport, match_key, game_date, venue, outcome, ask, fair_prob,
                n_books, fee, net_edge, tradeable, flags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (cycle_ts, matched.sport, matched.match_key,
             matched.game_date.isoformat(), matched.venue, combo.get("outcome"),
             combo.get("ask"), combo.get("fair_prob"), combo.get("n_books"),
             combo.get("fee"), combo.get("net_edge"),
             1 if matched.tradeable() else 0, "; ".join(matched.flags)),
        )
