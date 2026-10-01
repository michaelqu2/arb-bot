"""
+EV bet analysis — "is the bet actually profitable", scoped down hard
2026-09-16 from the full trade-analytics-platform sketch Michael shared
(Postgres, FastAPI, Next.js, Celery, Monte Carlo simulation, Bayesian
inference) to what this project actually needs right now: ONE script,
reusing the SQLite `ev_fills` table (bot/db.py, new the same day, logs
every +EV order this codebase places — dry-run or real — with full
decision-time context) and the SAME completed-event/final-score lookup
bot/book_backtest.py already built and tested — no new database, no new
data source, no new dependency.

Two jobs, both under `python -m bot.ev_bet_analysis`:

  1. RESOLVE every still-open fill whose game has actually finished — pull
     the real final score from SportsGameOdds (sgo.get_events_by_ids(),
     the same call bot/ev_live.py already uses) and grade win/loss/push
     the same way bot/book_backtest.py's moneyline_predictions()/
     spread_predictions()/total_predictions() already grade a BOOK's
     pre-game prediction against the real outcome — reused directly
     (`_game_points`), not re-derived a second way.
  2. REPORT: realized vs. expected PnL, calibration (predicted fair_prob
     vs realized win rate — literally the Brier-score idea book_backtest
     .py already established for judging a sharp book, applied here to
     judge THIS strategy's own bets), and a plain normal-approximation
     confidence interval on total realized PnL — the minimized version of
     the mega-doc's Monte Carlo/Bayesian "is this real or am I just
     running bad" question, using Python's stdlib `statistics` module
     instead of a simulation engine. Small samples get an explicit
     "too early to tell" caveat rather than a false-precision verdict.

Deliberately NOT built here, even though they're real ideas from the
sketch Michael shared: a second database, a web dashboard, execution-
quality/CLV-by-holding-period tracking, Kelly sizing, drawdown
percentiles, cross-platform lead/lag analysis. Worth revisiting once
there are enough resolved bets (tens, not a handful) to make any of them
mean something — not before.
"""

from __future__ import annotations

import logging
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass

from . import config, db, sharp_odds_client as sgo
from .book_backtest import _game_points
from .nfl_ingest import _parse_iso_utc  # shared ISO-8601 parser (also used by ev_liveness.py)

log = logging.getLogger("arb_bot.ev_bet_analysis")

# REAL BUG found live 2026-09-19 (Michael: "the ev bet has settled check
# again"): this used to be a flat 1.0-day buffer past a fill's own
# game_date, checked BEFORE ever calling SportsGameOdds at all — so a
# fill was refused resolution for a full 24h no matter what, even for an
# 8:30am kickoff that had genuinely finished (SportsGameOdds' own
# `status.completed` already True) hours earlier the same afternoon.
# Confirmed live: 11 of 28 distinct games behind 40 "pending" fills were
# already `completed: True` while sitting well under the 1-day mark. The
# buffer's own original reasoning ("games run long, get postponed a day,
# or start later than the sharp-side snapshot implied") is exactly what
# `status.completed` itself already answers authoritatively — there's no
# need to withhold the CHECK, only to accept "not completed yet" as a
# normal, expected answer (which _resolve_one already does via
# "still_pending"). Resolution is now attempted on every open fill on
# every run regardless of age — a fill from a game still in progress
# just correctly comes back "still_pending", same as before, just not
# needlessly delayed for everything else. _GIVE_UP_AFTER_DAYS below is
# unaffected — still the ceiling for when to stop retrying forever.
# If a fill's game_date is this old and SportsGameOdds STILL hasn't marked
# the event completed (or the event can't be found at all - e.g. a very
# long-dated future/canceled game), stop retrying it every run and mark it
# unresolvable instead of asking the API forever for something that may
# never come back completed.
_GIVE_UP_AFTER_DAYS = 14.0


def _grade(fill: dict, event: dict) -> str | None:
    """Returns 'win' | 'loss' | 'push', or None if the event's final score
    can't be read (caller leaves the fill open rather than guessing)."""
    pts = _game_points(event)
    if pts is None:
        return None
    home_pts, away_pts = pts
    family, outcome = fill["family"], fill["outcome"]
    away, home = fill["away"], fill["home"]

    if family == "match":
        # REAL BUG found live 2026-09-19, confirmed against a real match
        # (Cristina Bucsa lost 0-2, was graded a WIN and paid out
        # +$90.30): fill["home"]/fill["away"] for tennis are bot/
        # tennis_ingest.py's player_a/player_b - an ALPHABETICAL sort
        # label with no relationship to SportsGameOdds' own (arbitrary)
        # home/away assignment for that specific match. Reusing them as
        # if they were the event's real home/away silently paired the
        # WRONG name with the winning point tally whenever the two
        # labelings didn't coincidentally agree - confirmed on a SECOND
        # real match (Samsonova/Stearns) too, also inverted. Must resolve
        # the winner's real NAME from the event's own team objects
        # (bot/tennis_players.resolve(), the SAME resolver ingest already
        # uses) and compare THAT to outcome, never home_pts/away_pts
        # blindly zipped with fill["home"]/fill["away"].
        if home_pts == away_pts:
            return "push"
        from .tennis_players import resolve as _resolve_player
        teams = event.get("teams") or {}
        event_home = _resolve_player(((teams.get("home") or {}).get("names") or {}).get("long"))
        event_away = _resolve_player(((teams.get("away") or {}).get("names") or {}).get("long"))
        if event_home is None or event_away is None:
            return None
        winner = event_home if home_pts > away_pts else event_away
        return "win" if outcome == winner else "loss"

    if family == "game":
        if home_pts == away_pts:
            return "push"
        winner = home if home_pts > away_pts else away
        return "win" if outcome == winner else "loss"

    if family == "spread":
        team, line = fill["team"], fill["line"]
        if team is None or line is None:
            return None
        margin = (home_pts - away_pts + line if team == home
                  else away_pts - home_pts + line)
        if margin == 0:
            return "push"
        covered = margin > 0
        return "win" if (outcome == "cover") == covered else "loss"

    if family == "total":
        line = fill["line"]
        if line is None:
            return None
        combined = home_pts + away_pts
        if combined == line:
            return "push"
        over = combined > line
        return "win" if (outcome == "over") == over else "loss"

    if family == "team_total":
        # REAL BUG found live 2026-09-19 (Michael: "pnl is clearly wrong
        # because i am up in money"): team_total was never handled here at
        # all - every CFB team_total fill fell through to the final
        # `return None` and stayed status='open' forever, no matter how
        # long ago its game finished. Confirmed on 4 real fills stuck open
        # since 2026-09-18: fixing this revealed two of them were WINS
        # ($31.16 and $5.18) that had simply never been counted - exactly
        # the kind of one-sided omission that makes a "down $33.56" report
        # wrong when the real number (after counting the missed wins) is
        # much closer to break-even. team=fill["team"]'s own points
        # (bot/cfb_ingest.py's normalize_kalshi_team_total: "yes" =
        # strike_type "greater", i.e. that team scored MORE than line -
        # same convention _closing_fair_prob already assumes for this
        # family, just never wired into grading).
        team, line = fill["team"], fill["line"]
        if team is None or line is None:
            return None
        team_pts = home_pts if team == home else away_pts
        if team_pts == line:
            return "push"
        over = team_pts > line
        return "win" if (outcome == "yes") == over else "loss"

    return None  # unknown family - fail closed, don't guess


def _closing_fair_prob(fill: dict, event: dict) -> tuple:
    """
    PREGAME closing-line-value, REDESIGNED 2026-09-22 (Michael: "clv for
    live game is very inaccurate a close to useles... It should be a
    horizontal snapshot"). Now called ONLY for source='pregame' fills
    (see _resolve_one()) - LIVE fills get an entirely different, honest
    metric instead (bot/ev_live.py's short-horizon post-bet snapshot,
    already captured directly on the fill row's live_snapshot_* columns
    by bot.ev_live itself, needing no work here at all).

    Why the OLD approach (re-deriving fair_prob from the CURRENT sharp
    event fetched at RESOLUTION time - i.e. well after the game ends) was
    abandoned entirely, not just for live bets: Michael's diagnosis was
    exactly right - "closing_fair_prob" by that method could be
    arbitrarily far in TIME and in GAME STATE from decision time, so a
    big gap said nothing about market skill, only about how much the game
    had moved on since the bet. For pregame specifically it happened to
    be a smaller problem in practice (the sharp market sometimes keeps
    quoting a while past kickoff), but it was never actually measuring
    "the closing line" - just "whatever SportsGameOdds had on file
    whenever this tool got around to resolving the bet".

    NEW method, actually "closing" in the classic sense: the sharp
    consensus for this EXACT outcome from the LAST row bot.ev_main itself
    already logged (its own per-cycle <sport>_<family>_ev_evals table -
    bot.ev_main polls and logs every matched pregame item continuously,
    right up until bot.ev_liveness.is_live() hands the game off to
    bot.ev_live) strictly BEFORE the game's REAL kickoff time. Sourced
    entirely from this project's OWN continuously-polled local history -
    no new API call, no re-derivation of sharp_ingest normalizers, and
    (since the query is keyed on the fill's own exact match_key, which
    already encodes the spread/total LINE) no "nearest line" fallback
    needed either - the whole class of "which line is this even close to"
    approximation the old version needed simply doesn't arise here.

    Real kickoff comes from `event["status"]["startsAt"]` - SportsGameOdds'
    own field, confirmed live 2026-09-15 (see bot/ev_liveness.py) to match
    Polymarket's real kickoff to the minute, already present on the SAME
    event object resolve_pending() fetched to grade the result.

    Returns (None, None) if kickoff can't be read, or nothing was logged
    before it (e.g. a bet placed so close to kickoff no earlier poll
    cycle exists, or an eval table that doesn't exist yet for this
    sport/family combination).
    """
    starts_at = (event.get("status") or {}).get("startsAt")
    kickoff = _parse_iso_utc(starts_at) if starts_at else None
    if kickoff is None:
        return None, None
    row = db.last_eval_before(fill["sport"], fill["family"], fill["match_key"],
                              fill["venue"], fill["outcome"], kickoff.timestamp())
    if row is None:
        return None, None
    return row["fair_prob"], row["n_books"]


def _realized_pnl(fill: dict, result: str) -> float:
    """
    size_dollars was staked at fill_price per $1 of the outcome, buying
    size/fill_price CONTRACTS (each worth $1 if it resolves this way).
    `fee` is bot/ev_scanner.compute_edge's per-CONTRACT dollar fee
    estimate (fee_coef * ask * (1-ask), the SAME units as `ask` itself -
    dollars per $1 of face value, not a rate per dollar staked). The
    total fee for the position is therefore that per-contract fee times
    the NUMBER OF CONTRACTS (size/fill_price), not size directly -

    REAL BUG found live 2026-09-19 (Michael: "make sure the expected gain
    is accurate"): this function used to multiply fee by `size` directly
    (fee_dollars = fill["fee"] * size), silently UNDERSTATING the real
    fee whenever fill_price < 1 (i.e. always) - by a factor of
    1/fill_price. Small in absolute terms (fee_coef*P*(1-P) tops out
    around 1.75c per $1 of face value) but real and worth fixing now that
    it's being checked, and for consistency with the `gross` calculation
    two lines below, which already correctly divides by fill_price.
    """
    size = fill["size_dollars"]
    fee_dollars = fill["fee"] * size / fill["fill_price"]
    if result == "push":
        return -fee_dollars
    if result == "win":
        gross = size / fill["fill_price"] - size
    else:
        gross = -size
    return gross - fee_dollars


def resolve_pending() -> dict:
    """Resolves every open ev_fills row whose game is old enough to have
    plausibly finished. Returns a small summary dict for the caller to
    print - deliberately not printing here itself, so bot/ev_live.py or a
    future scheduled job could call this silently."""
    now = time.time()
    summary = {"resolved": 0, "unresolvable": 0, "still_pending": 0, "errored": 0}

    for fill in db.list_open_ev_fills():
        try:
            _resolve_one(fill, now, summary)
        except Exception as e:  # noqa: BLE001
            # REAL BUG found live 2026-09-19: before this try/except, one
            # bad fill (a tennis "match" family row hitting the game/match
            # routing bug documented in _closing_fair_prob()) raised
            # uncaught and aborted the ENTIRE loop - silently leaving
            # every fill queued after it in db.list_open_ev_fills()'s
            # iteration order unresolved too, not just the one that
            # actually failed. One bad row must never block every other
            # row's resolution.
            log.error("Could not resolve ev_fill id=%s (%s): %s",
                     fill.get("id"), fill.get("match_key"), e)
            summary["errored"] += 1

    return summary


def _resolve_one(fill: dict, now: float, summary: dict) -> None:
    from datetime import date as _date
    game_date = _date.fromisoformat(fill["game_date"])
    age_days = (now - time.mktime(game_date.timetuple())) / 86400.0

    events = sgo.get_events_by_ids([fill["event_ref"]])
    event = events[0] if events else None
    if event is None or not (event.get("status") or {}).get("completed"):
        if age_days > _GIVE_UP_AFTER_DAYS:
            db.mark_ev_fill_unresolvable(fill["id"])
            summary["unresolvable"] += 1
        else:
            summary["still_pending"] += 1
        return

    result = _grade(fill, event)
    if result is None:
        if age_days > _GIVE_UP_AFTER_DAYS:
            db.mark_ev_fill_unresolvable(fill["id"])
            summary["unresolvable"] += 1
        else:
            summary["still_pending"] += 1
        return

    pnl = _realized_pnl(fill, result)
    # PREGAME ONLY, as of 2026-09-22 - a 'live' fill already got its own,
    # honest convergence signal captured directly on the row by bot/
    # ev_live.py's short-horizon post-bet snapshot (live_snapshot_*), and
    # _closing_fair_prob()'s "last local eval row before real kickoff"
    # method has no meaning for a bet placed mid-game. See that
    # function's own docstring for the full reasoning.
    if fill.get("source", "pregame") == "pregame":
        closing_fair_prob, closing_n_books = _closing_fair_prob(fill, event)
    else:
        closing_fair_prob, closing_n_books = None, None
    db.mark_ev_fill_resolved(fill["id"], result, pnl,
                             closing_fair_prob, closing_n_books)
    summary["resolved"] += 1


@dataclass
class _Bucket:
    n: int = 0
    wins: int = 0
    losses: int = 0
    pushes: int = 0
    realized_pnl: float = 0.0
    expected_pnl: float = 0.0
    staked: float = 0.0
    weighted_edge: float = 0.0
    brier_terms: list = None

    def __post_init__(self):
        self.brier_terms = []


def _bucket(fills: list[dict]) -> _Bucket:
    b = _Bucket()
    for f in fills:
        b.n += 1
        if f["result"] == "win":
            b.wins += 1
            b.brier_terms.append((f["fair_prob"] - 1.0) ** 2)
        elif f["result"] == "loss":
            b.losses += 1
            b.brier_terms.append((f["fair_prob"] - 0.0) ** 2)
        else:
            b.pushes += 1  # excluded from Brier, same as book_backtest.py's push handling
        b.realized_pnl += f["realized_pnl"] or 0.0
        # REAL BUG found live 2026-09-19 (Michael: "make sure the expected
        # gain is accurate"): net_edge is EV per CONTRACT (fair_prob - ask
        # - fee, all in "dollars per $1 of face value" units - see
        # bot/ev_scanner.compute_edge). A $size stake buys size/ask
        # contracts, not "size" of them - `net_edge * size_dollars` was
        # missing that division, UNDERSTATING the real expected profit by
        # a factor of 1/ask (e.g. 10x too small on a $0.10 ask). Dividing
        # by `ask` (the decision-time price, matching _realized_pnl's own
        # `size / fill_price` for the realized side) gives the true
        # expected dollar profit for the actual position size.
        b.expected_pnl += f["net_edge"] * f["size_dollars"] / f["ask"]
        b.staked += f["size_dollars"]
    if b.staked > 0:
        # Added 2026-09-19 (Michael: "use the proportion of the volume
        # placed times the expected value ... so one bet doesn't
        # influence the whole thing"): the RAW expected_pnl total above is
        # a real dollar figure, but it's driven by CONTRACT COUNT
        # (size/ask), which blows up for a cheap ask regardless of how
        # much was actually staked - a real live incident (2026-09-19)
        # found one $15 bet at a thin $0.02 ask alone accounted for 75%
        # of a 56-bet total. Weighting each bet's own net_edge by its
        # SHARE OF TOTAL DOLLARS STAKED (not its contract count) gives an
        # honest average edge that a single small-stake/thin-price
        # outlier cannot dominate - the same fix for the identical
        # distortion, applied to the SUMMARY stat instead of one row.
        b.weighted_edge = sum(f["net_edge"] * f["size_dollars"] for f in fills) / b.staked
    return b


def _print_bucket(label: str, fills: list[dict], movement_fn=None,
                  live_snapshots_by_fill: dict | None = None) -> None:
    """
    `movement_fn` (added 2026-09-22): which "did the market move toward
    my side" section to print - defaults to _print_line_movement
    (pregame closing-line-value). report() passes _print_live_drift
    instead for the live-game bucket specifically, since pregame CLV and
    live drift are now two genuinely different metrics, not one shared
    calculation applied to both (see both functions' own docstrings for
    why they had to be split).
    `live_snapshots_by_fill` (added 2026-09-22): needed for the CLV-
    implied PnL line - see _clv_implied_pnl_dollars()'s own docstring.
    """
    b = _bucket(fills)
    print(f"\n--- {label} ({b.n} resolved bets) ---")
    if b.n == 0:
        print("  (none yet)")
        return
    decided = b.wins + b.losses
    win_rate = b.wins / decided if decided else None
    brier = sum(b.brier_terms) / len(b.brier_terms) if b.brier_terms else None
    print(f"  W-L-Push: {b.wins}-{b.losses}-{b.pushes}"
          + (f"   win rate {win_rate:.1%}" if win_rate is not None else ""))
    print(f"  Realized PnL: ${b.realized_pnl:+.2f}   Expected PnL (at decision time, RAW - "
          f"can be dominated by one thin-quote outlier): ${b.expected_pnl:+.2f}")
    clv_pnls = []
    for f in fills:
        implied = _clv_implied_prob(f, live_snapshots_by_fill or {})
        if implied is not None:
            clv_pnls.append(_clv_implied_pnl_dollars(f, implied))
    if clv_pnls:
        print(f"  CLV-implied PnL (\"if the closing line was right\", n={len(clv_pnls)}"
             f"/{b.n} with a known closing/snapshot prob): ${sum(clv_pnls):+.2f}")
    roi = (b.realized_pnl / b.staked * 100) if b.staked else None
    print(f"  Total staked: ${b.staked:.2f}   Size-weighted average edge (decision-time, "
          f"NOT outlier-distorted): {b.weighted_edge*100:+.1f}%"
          + (f"   Realized ROI: {roi:+.1f}%" if roi is not None else ""))
    if brier is not None:
        print(f"  Brier score (lower=sharper calibration): {brier:.4f}")

    pnls = [f["realized_pnl"] for f in fills if f["realized_pnl"] is not None]
    if len(pnls) >= 2:
        mean = statistics.mean(pnls)
        stdev = statistics.stdev(pnls)
        stderr = stdev / (len(pnls) ** 0.5)
        lo, hi = mean - 1.96 * stderr, mean + 1.96 * stderr
        print(f"  Per-bet PnL: mean ${mean:+.2f}, 95% CI [${lo:+.2f}, ${hi:+.2f}]")
        if lo > 0:
            print("  -> 95% CI is entirely above zero: real evidence of a positive edge,")
            print("     for what a sample this size is worth (see caveat below).")
        elif hi < 0:
            print("  -> 95% CI is entirely below zero: real evidence AGAINST a positive edge.")
        else:
            print("  -> 95% CI straddles zero: not enough evidence yet either way.")
        if b.n < 30:
            print(f"  CAVEAT: n={b.n} is small - this normal-approximation CI is illustrative,")
            print("     not a real statistical guarantee, until many more bets resolve.")
    else:
        print("  (need >=2 resolved bets for a confidence interval)")

    (movement_fn or _print_line_movement)(fills)


def _is_pregame_clv(f: dict) -> bool:
    """
    True only for a fill with a REAL, current-method pregame CLV value.
    Guards against a subtle trap, added 2026-09-22 alongside the CLV
    redesign: a fill resolved BEFORE this redesign landed can still carry
    a non-null closing_fair_prob computed the OLD (contaminated, post-hoc)
    way, including for source='live' rows - `f.get("closing_fair_prob")
    is not None` alone isn't enough to tell "real pregame CLV" apart from
    "stale live number from before the fix". Requiring source='pregame'
    (the state _resolve_one() enforces for every fill resolved AFTER this
    redesign) keeps any pre-redesign live row's leftover number out of
    every CLV display, without deleting it from the database.
    """
    return f.get("source", "pregame") == "pregame" and f.get("closing_fair_prob") is not None


def _print_line_movement(fills: list[dict]) -> None:
    """
    PREGAME closing-line-value section, added 2026-09-18 (Michael: "build
    the bet analysis tool to compare how line moves"), REDESIGNED
    2026-09-22 alongside _closing_fair_prob() to mean the classic
    definition (the last locally-logged sharp consensus before REAL
    kickoff) instead of a post-hoc re-fetch made well after the game.
    Live fills never populate closing_fair_prob at all any more (see
    _resolve_one()) - this section is naturally empty for a live-only
    bucket, which is correct, not a bug; _print_live_drift() below is
    their own, honest replacement.

    clv = closing_fair_prob - fair_prob_at_decision, for the SPECIFIC
    outcome bet - positive means the sharp consensus moved TOWARD our
    side between decision time and kickoff (we found value before the
    market fully priced it in); negative means it moved away.
    """
    with_clv = [f for f in fills if _is_pregame_clv(f)]
    if not with_clv:
        return
    clvs = [f["closing_fair_prob"] - f["fair_prob"] for f in with_clv]
    mean_clv = statistics.mean(clvs)
    print(f"\n  Line movement (closing line value, n={len(with_clv)}):")
    print(f"    mean CLV {mean_clv:+.3f}   median {statistics.median(clvs):+.3f}"
          + (f"   (median line moved OUR way)" if statistics.median(clvs) > 0
             else f"   (median line moved AGAINST us)" if statistics.median(clvs) < 0
             else ""))
    positive = [f for f in with_clv if f["closing_fair_prob"] - f["fair_prob"] > 0]
    negative = [f for f in with_clv if f["closing_fair_prob"] - f["fair_prob"] < 0]
    for label, group in (("positive CLV", positive), ("negative CLV", negative)):
        decided = [f for f in group if f["result"] in ("win", "loss")]
        wins = sum(1 for f in decided if f["result"] == "win")
        if decided:
            print(f"    {label}: {len(group)} bets, win rate {wins}/{len(decided)} "
                  f"({wins / len(decided):.1%})")
        elif group:
            print(f"    {label}: {len(group)} bets, no decided results yet")


def _live_drift_by_delay(fills: list[dict]) -> list[dict]:
    """
    The LIVE-bet analogue of pregame CLV, added 2026-09-22 to entirely
    replace the old (contaminated) mechanism for live bets - see
    bot/db.py's ev_fills SCHEMA comment and bot/ev_live.py's
    _take_live_snapshot() for the full reasoning. Widened the SAME day
    (Michael: "for live clv do multiple not just 60s") from one fixed
    delay to ONE ROW PER config.EV_LIVE_SNAPSHOT_DELAYS_S entry, sourced
    from the ev_live_snapshots table (bot/db.py's list_live_snapshots())
    instead of columns on the fill itself - a genuine convergence CURVE:
    does the market correct fast (visible already at the earliest delay)
    or only slowly (visible only at the latest one)?

    "drift" for a given delay = that snapshot's fair_prob minus the value
    AT DECISION TIME - "did the market move toward my side by THIS POINT
    after I bet", a completely different and much more honest question
    than "who ended up winning" (what the old closing-line number was
    really measuring for a live bet, whether it meant to or not).
    sharp_drift is the primary number, directly analogous to classic CLV;
    ask_drift is a diagnostic companion (the QUOTED PRICE on the actual
    venue moving reflects that venue's own liquidity too, not just the
    sharp consensus). Only 'live'-source fills are considered - a
    pregame fill never gets a live_snapshot at all.
    """
    fill_by_id = {f["id"]: f for f in fills if f.get("source") == "live"}
    if not fill_by_id:
        return []
    snaps = db.list_live_snapshots(fill_ids=list(fill_by_id.keys()))
    by_delay = defaultdict(list)
    for s in snaps:
        by_delay[s["delay_s"]].append(s)

    rows = []
    for delay in sorted(by_delay):
        pairs = [(fill_by_id[s["fill_id"]], s) for s in by_delay[delay]
                if s["fill_id"] in fill_by_id]
        with_sharp = [(f, s) for f, s in pairs if s.get("fair_prob") is not None]
        if not with_sharp:
            continue
        sharp_drifts = [s["fair_prob"] - f["fair_prob"] for f, s in with_sharp]
        row = {"delay_s": delay, "n": len(with_sharp),
              "mean_sharp_drift": statistics.mean(sharp_drifts),
              "median_sharp_drift": statistics.median(sharp_drifts)}
        for key, group in (
            ("positive", [f for (f, s), d in zip(with_sharp, sharp_drifts) if d > 0]),
            ("negative", [f for (f, s), d in zip(with_sharp, sharp_drifts) if d < 0]),
        ):
            decided = [f for f in group if f["result"] in ("win", "loss")]
            wins = sum(1 for f in decided if f["result"] == "win")
            row[key] = {"n": len(group), "decided": len(decided), "wins": wins,
                        "win_rate": (wins / len(decided)) if decided else None}
        with_ask = [(f, s) for f, s in pairs if s.get("ask") is not None]
        if with_ask:
            ask_drifts = [s["ask"] - f["ask"] for f, s in with_ask]
            row["mean_ask_drift"] = statistics.mean(ask_drifts)
            row["median_ask_drift"] = statistics.median(ask_drifts)
        rows.append(row)
    return rows


def _print_live_drift(fills: list[dict]) -> None:
    """Prints _live_drift_by_delay()'s convergence curve - the live-game
    companion to _print_line_movement(), passed as report()'s
    movement_fn for the live-game bucket specifically. Also reminds the
    reader that Brier score (already printed above by _print_bucket
    itself) is the primary calibration signal for live bets now, per
    Michael's own framing: "Brier score... sidesteps the closing line
    problem entirely... Low Brier score across a large sample is a much
    stronger skill signal than any single-bet CLV number." """
    rows = _live_drift_by_delay(fills)
    if not rows:
        delays = ", ".join(f"{d:.0f}s" for d in config.EV_LIVE_SNAPSHOT_DELAYS_S)
        print(f"\n  Live short-horizon drift: no snapshots captured yet "
             f"(fires at {delays} after each live fill - see the Brier "
             "score above in the meantime, the primary calibration signal "
             "for live bets now that CLV isn't a reliable proxy here).")
        return
    print("\n  Live short-horizon drift (\"did the market move toward my "
         "side by this point after I bet\", NOT who ended up winning):")
    for r in rows:
        print(f"    +{r['delay_s']:.0f}s (n={r['n']}): mean sharp drift "
             f"{r['mean_sharp_drift']:+.3f}   median {r['median_sharp_drift']:+.3f}"
             + (f"   mean ask drift {r['mean_ask_drift']:+.3f}"
                if "mean_ask_drift" in r else ""))
        for key, label in (("positive", "positive"), ("negative", "negative")):
            g = r[key]
            if g["decided"]:
                print(f"      {label} drift: {g['n']} bets, win rate "
                     f"{g['wins']}/{g['decided']} ({g['wins'] / g['decided']:.1%})")
            elif g["n"]:
                print(f"      {label} drift: {g['n']} bets, no decided results yet")
    print("  Reminder: Brier score (printed above) is the PRIMARY calibration "
         "signal for live bets - this drift curve is a faster, lower-variance "
         "EARLY-WARNING proxy while realized ROI's sample size is still small, "
         "not a replacement for it.")


def trading_health_check(min_n: int | None = None) -> dict:
    """
    Performance-based kill switch, added 2026-09-18: Michael, "stop
    trading as soon as it is becoming obviously not profitable or trade
    is constantly being below ev level after the analysis has been ran".
    Two independent trip conditions, checked against REAL (dry_run=0)
    resolved fills only - a dry-run result says nothing about whether
    real execution is actually working:

      (a) "obviously not profitable" - the same 95% CI on realized
          per-bet PnL report() already prints is entirely below zero.
      (b) "constantly below ev level" - the realized win rate is
          meaningfully (config.EV_KILL_SWITCH_CALIBRATION_GAP) below the
          average fair_prob the sharp consensus predicted at decision
          time - a calibration failure (the model's own edge estimate
          doesn't match reality), not just ordinary variance.

    Requires at least config.EV_KILL_SWITCH_MIN_RESOLVED_BETS real
    resolved bets before EITHER check can trip - exactly the "n=3 is
    illustrative, not a guarantee" caution this module's own report()
    already applies, now enforced as a real gate instead of just a
    printed caveat. Returns {"keep_trading": bool, "reason": str, "n": int}
    - callers (bot/ev_executor.py) treat keep_trading=False as an
    immediate refusal to place any further REAL order, independent of
    every other risk check.
    """
    min_n = config.EV_KILL_SWITCH_MIN_RESOLVED_BETS if min_n is None else min_n
    real = [f for f in db.list_resolved_ev_fills() if not f["dry_run"]]
    n = len(real)
    if n < min_n:
        return {"keep_trading": True,
                "reason": f"only {n} real resolved bet(s), need {min_n} before this check activates",
                "n": n}

    b = _bucket(real)
    pnls = [f["realized_pnl"] for f in real if f["realized_pnl"] is not None]
    if len(pnls) >= 2:
        mean = statistics.mean(pnls)
        stderr = statistics.stdev(pnls) / (len(pnls) ** 0.5)
        ci_hi = mean + 1.96 * stderr
        if ci_hi < 0:
            return {"keep_trading": False, "n": n, "reason": (
                f"realized PnL 95% CI is entirely below zero (mean "
                f"${mean:+.2f}/bet across {n} real resolved bets) - "
                f"obviously not profitable")}

    decided = b.wins + b.losses
    win_rate = b.wins / decided if decided else None
    avg_fair_prob = statistics.mean(f["fair_prob"] for f in real)
    if win_rate is not None and (avg_fair_prob - win_rate) > config.EV_KILL_SWITCH_CALIBRATION_GAP:
        return {"keep_trading": False, "n": n, "reason": (
            f"realized win rate {win_rate:.1%} is {avg_fair_prob - win_rate:.1%} "
            f"below the {avg_fair_prob:.1%} the sharp consensus predicted "
            f"across {n} real resolved bets - constantly below EV level")}

    return {"keep_trading": True, "n": n,
            "reason": f"{n} real resolved bets, no trip condition met"}


_EDGE_BUCKETS = [(0.02, 0.05), (0.05, 0.10), (0.10, 0.15), (0.15, 0.25), (0.25, float("inf"))]
_FAIR_PROB_BUCKETS = [(0.0, 0.10), (0.10, 0.20), (0.20, 0.30), (0.30, 0.50),
                      (0.50, 0.70), (0.70, 1.01)]


def _print_buckets(title: str, fills: list[dict], field: str, buckets: list[tuple],
                   label: str) -> None:
    print(f"\n--- {title} ---")
    any_row = False
    for lo, hi in buckets:
        sub = [f for f in fills if lo <= f[field] < hi]
        if not sub:
            continue
        any_row = True
        staked = sum(f["size_dollars"] for f in sub)
        pnl = sum(f["realized_pnl"] or 0.0 for f in sub)
        wins = sum(1 for f in sub if f["result"] == "win")
        losses = sum(1 for f in sub if f["result"] == "loss")
        roi = (pnl / staked * 100) if staked else 0.0
        hi_label = f"{hi:.0%}" if hi not in (float("inf"), 1.01) else "100%"
        print(f"  {label} [{lo:.0%},{hi_label}):  n={len(sub):3d}  W-L={wins}-{losses}  "
              f"staked=${staked:7.2f}  realized=${pnl:+8.2f}  roi={roi:+6.1f}%")
    if not any_row:
        print("  (no resolved real fills yet)")


def _print_edge_buckets(fills: list[dict]) -> None:
    """
    Real, data-driven finding 2026-09-19 (Michael: "on the pikkit site it
    says the expected profit should be +22%... research around it"):
    broke resolved real fills down by their OWN decision-time net_edge
    and found the loss is NOT spread evenly - it's concentrated almost
    entirely in the lowest edge band. One real snapshot: the [2%,5%)
    band was 7-21 (-60.4% ROI, -$68.69 on $113.65 staked) while every
    band above 5% was roughly break-even to strongly positive (the
    [10%,15%) band was 4-0, +129.6% ROI). This is a real, plausible
    explanation for a "Pikkit shows +22%" comparison looking so much
    better than this report's blended average: Pikkit reflects Michael's
    OWN manually-selected bets (presumably a much higher edge bar than
    this bot's MIN_EV_EDGE=0.02 blanket threshold), not an apples-to-
    apples number. Small samples per band - a standing diagnostic to
    re-check as more bets resolve, not a one-time verdict.
    """
    _print_buckets("Realized performance by decision-time edge band "
                   "(is the edge threshold too loose?)", fills, "net_edge",
                   _EDGE_BUCKETS, "edge")


def _print_fair_prob_buckets(fills: list[dict]) -> None:
    """
    Real, data-driven finding 2026-09-20 (Michael: "some of them are too
    high odds (+2000). create a cap since these high odds are generally
    not sustainable and very inaccurate with sharp books"): broke
    resolved real fills down by the sharp consensus's OWN fair_prob and
    found an extremely clean pattern - EVERY one of 17 resolved bets with
    fair_prob under 30% had LOST (0-17 across three separate 10-point
    bands, -105% ROI in each), the 30-50% band was net negative too
    (13-30, -18.9% ROI), and only 50%+ (favorites) was clearly profitable
    (24-11 combined, +34% to +57% ROI). Directly motivated
    config.EV_MIN_FAIR_PROB (see bot/ev_executor.py's check) - this
    section is the standing diagnostic to confirm that floor is still
    the right level as more bets resolve, not a one-time verdict.
    """
    _print_buckets("Realized performance by sharp-consensus fair_prob "
                   "(are longshots the problem?)", fills, "fair_prob",
                   _FAIR_PROB_BUCKETS, "fair_prob")


# Labeled, not just numeric ranges - matches how Michael framed the
# question ("early-game, mid-game, garbage-time"), added 2026-09-22.
# >100% (last bucket) means the game ran past bot/ev_liveness.py's
# "typical" duration for that sport (overtime/extra innings/rain delay) -
# real information, not an error (see elapsed_fraction()'s own docstring).
_ELAPSED_BUCKETS = [
    ("early (0-33% elapsed)", 0.0, 0.33),
    ("mid (33-66% elapsed)", 0.33, 0.66),
    ("late (66-100% elapsed)", 0.66, 1.00),
    ("ran long (>100% elapsed)", 1.00, float("inf")),
]


def _elapsed_bucket_rows(fills: list[dict]) -> list[dict]:
    """Shared by _print_elapsed_buckets() and api_data() - see the former
    for the full reasoning. Reports Brier score per bucket (the primary
    signal here, per Michael's own framing) alongside realized ROI, not
    ROI alone - CLV isn't available for live bets to bucket by at all."""
    live = [f for f in fills if f.get("source") == "live"
           and f.get("elapsed_pct_at_decision") is not None]
    rows = []
    for label, lo, hi in _ELAPSED_BUCKETS:
        sub = [f for f in live if lo <= f["elapsed_pct_at_decision"] < hi]
        if not sub:
            continue
        b = _bucket(sub)
        brier = sum(b.brier_terms) / len(b.brier_terms) if b.brier_terms else None
        roi = (b.realized_pnl / b.staked * 100) if b.staked else None
        rows.append({"label": label, "lo": lo,
                     "hi": (hi if hi != float("inf") else None),
                     "n": b.n, "wins": b.wins, "losses": b.losses,
                     "staked": b.staked, "realized_pnl": b.realized_pnl,
                     "roi": roi, "brier": brier})
    return rows


def _print_elapsed_buckets(fills: list[dict]) -> None:
    """
    Added 2026-09-22 (Michael: "Bucket bets by game-time-remaining at
    placement... A bet placed at minute 5 of 120 has almost no
    convergence contamination; a bet placed at minute 115 has enormous
    contamination... If your edge is concentrated in early/mid-game bets,
    that's real. If it's concentrated in the last 5% of game time, that's
    mostly noise from the convergence effect, not skill."). LIVE fills
    only (a pregame fill's elapsed_pct is trivially ~0/negative and isn't
    the question here). Reports Brier score PRIMARILY, not ROI/CLV - see
    _elapsed_bucket_rows()'s own docstring for why.
    """
    rows = _elapsed_bucket_rows(fills)
    print("\n--- Live bets by game-time-elapsed at decision "
         "(early-game vs. garbage-time convergence risk) ---")
    if not rows:
        print("  (no live fills with a known elapsed_pct_at_decision yet)")
        return
    for r in rows:
        brier_str = f"{r['brier']:.4f}" if r["brier"] is not None else "n/a"
        roi_str = f"{r['roi']:+.1f}%" if r["roi"] is not None else "n/a"
        print(f"  {r['label']:<26} n={r['n']:3d}  W-L={r['wins']}-{r['losses']}  "
             f"brier={brier_str:<7} staked=${r['staked']:7.2f}  "
             f"realized=${r['realized_pnl']:+8.2f}  roi={roi_str}")


def _american_odds(fair_prob: float | None) -> str:
    if fair_prob is None or fair_prob <= 0 or fair_prob >= 1:
        return "n/a"
    if fair_prob < 0.5:
        return f"+{round(100 * (1 - fair_prob) / fair_prob)}"
    return f"-{round(100 * fair_prob / (1 - fair_prob))}"


def _print_recent_fills(fills: list[dict], n: int = 25) -> None:
    """
    Added 2026-09-20 (Michael: "give more detail report of the ev bets
    place") - a per-bet listing (not just aggregate buckets) so an
    individual bet can actually be inspected: what it was, what it cost,
    what the sharp consensus thought vs. the market, how it graded, and
    whether the closing line agreed with it. Most-recent-first, capped at
    `n` since this is meant to be skimmed, not a full data dump - the
    full history is always in ev_fills directly for anything deeper.
    """
    print(f"\n--- Most recent {min(n, len(fills))} real fills (detail) ---")
    if not fills:
        print("  (none yet)")
        return
    recent = sorted(fills, key=lambda f: f["ts"], reverse=True)[:n]
    # CLV/drift last-column: pregame CLV via closing_fair_prob, live drift
    # (added 2026-09-22) via the LATEST/most-mature ev_live_snapshots row
    # for that fill - a quick glance here, the full per-delay curve is in
    # _print_live_drift()'s own section above.
    live_ids = [f["id"] for f in recent if f.get("source") == "live"]
    snaps_by_fill = defaultdict(list)
    for s in db.list_live_snapshots(fill_ids=live_ids):
        snaps_by_fill[s["fill_id"]].append(s)

    header = (f"  {'match_key':<45} {'outcome':<16} {'fam':<6} {'src':<7} "
             f"{'size':>6} {'ask':>5} {'fair':>5} {'odds':>6} {'edge':>6} "
             f"{'result':<6} {'pnl':>8} {'CLV/drift':>9}")
    print(header)
    for f in recent:
        if _is_pregame_clv(f):
            movement = f["closing_fair_prob"] - f["fair_prob"]
        else:
            with_sharp = [s for s in snaps_by_fill.get(f["id"], []) if s.get("fair_prob") is not None]
            movement = (max(with_sharp, key=lambda s: s["delay_s"])["fair_prob"] - f["fair_prob"]
                       if with_sharp else None)
        pnl = f.get("realized_pnl")
        print(f"  {f['match_key'][:45]:<45} {f['outcome'][:16]:<16} "
              f"{f['family'][:6]:<6} {f.get('source','pregame')[:7]:<7} "
              f"${f['size_dollars']:>5.2f} {f['ask']:>5.2f} {f['fair_prob']:>5.2f} "
              f"{_american_odds(f['fair_prob']):>6} {f['net_edge']*100:>5.1f}% "
              f"{(f.get('result') or 'open'):<6} "
              + (f"${pnl:>+7.2f}" if pnl is not None else f"{'--':>8}") + " "
              + (f"{movement:>+8.3f}" if movement is not None else f"{'--':>9}"))


_ASK_WARNING = (
    "  !! REAL BUG fixed 2026-09-20 (Michael: \"check the report and fix\n"
    "     accordingly\"): bot/ev_executor.py used to log a fill's decision-\n"
    "     time `ask`/`net_edge`/`fee` from the CALLER's original opportunity\n"
    "     dict, not the fresh price it actually rechecked and traded on -\n"
    "     confirmed on a real fill (id=108) logged ask=0.06 while the real\n"
    "     order executed around 0.41-0.59. Fixed going forward; fills from\n"
    "     BEFORE this fix may still show a stale ask/net_edge - realized_pnl\n"
    "     and CLV are unaffected (they use fill_price/fair_prob, never the\n"
    "     buggy field), but the edge-band breakdown above and any per-row\n"
    "     ask/net_edge you read for an OLDER fill may not be. A |ask -\n"
    "     fill_price| > $0.10 gap on an older row is the tell it was hit -\n"
    "     e.g. id=22 (long assumed a genuine thin-quote outlier) turns out\n"
    "     to be exactly this: fair_prob=0.50 vs the REAL fill_price=0.62 is\n"
    "     an ordinary 12-point edge, not the 48-point one its stale logged\n"
    "     ask implied."
)


def _print_open_positions(open_fills: list[dict]) -> None:
    """
    Added 2026-09-21 (Michael: "Add report with the bets placed and
    there remaining size") - what's currently OPEN (unhedged, unresolved
    - still riding on the game finishing) and how much room is left
    under today's real-money risk caps, so a glance at this report
    answers "what am I exposed to right now" without a separate DB query.
    Real (dry_run=0) rows only for the budget/position-count math - a
    dry-run "position" is never actually at risk and never counts against
    these caps (see bot/ev_executor.py's own real-only checks).
    """
    real_open = [f for f in open_fills if not f["dry_run"]]
    dry_open = [f for f in open_fills if f["dry_run"]]
    print(f"\n--- Currently OPEN real positions ({len(real_open)}) ---")
    if not real_open:
        print("  (none)")
    else:
        recent = sorted(real_open, key=lambda f: f["ts"], reverse=True)
        for f in recent:
            age_h = (time.time() - f["ts"]) / 3600.0
            print(f"  {f['match_key'][:45]:<45} {f['outcome'][:16]:<16} "
                  f"{f['venue']:<13} ${f['size_dollars']:>5.2f} @ {f['fair_prob']:.2f} "
                  f"edge={f['net_edge']*100:+5.1f}%  {f.get('source','pregame'):<7} "
                  f"opened {age_h:5.1f}h ago")
    if dry_open:
        print(f"  (+ {len(dry_open)} open DRY-RUN position(s), not real money)")

    spent_today = db.today_ev_stake_dollars()
    remaining_today = max(0.0, config.EV_MAX_DAILY_LOSS_DOLLARS - spent_today)
    open_count = len(real_open)
    remaining_slots = max(0, config.EV_MAX_CONCURRENT_POSITIONS - open_count)
    print(f"\n  Today's real stake so far: ${spent_today:.2f} / "
          f"${config.EV_MAX_DAILY_LOSS_DOLLARS:.2f} budget "
          f"(${remaining_today:.2f} remaining)")
    print(f"  Open real positions: {open_count} / "
          f"{config.EV_MAX_CONCURRENT_POSITIONS} concurrent-position cap "
          f"({remaining_slots} slot(s) free)")


def _print_dynamic_params() -> None:
    """
    Added 2026-09-21 alongside bot/ev_recalibrate.py (Michael: "dont keep
    it stale... This should be dynamic.") - what's actually governing
    execution RIGHT NOW, since these can drift away from the config.py
    defaults over time as real results accumulate.
    """
    params = db.list_dynamic_params()
    print("\n--- Dynamic (self-tuning) parameters ---")
    if not params:
        print("  (none recalibrated yet - using config.py defaults)")
        return
    for p in params:
        age_h = (time.time() - p["updated_ts"]) / 3600.0
        print(f"  {p['name']}: {p['value']:.3f}  "
              f"(n={p['sample_size']}, updated {age_h:.1f}h ago)")
        if p.get("note"):
            print(f"    {p['note']}")


def _print_breakdown(fills: list[dict]) -> None:
    """CLI companion to _breakdown_by_sport_family() - added 2026-09-22
    alongside the Pikkit-mirroring dashboard work, so the terminal report
    gets the same by-(sport,family) view, not just the dashboard."""
    rows = _breakdown_by_sport_family(fills)
    print("\n--- Realized results by sport / family ---")
    if not rows:
        print("  (no resolved real fills yet)")
        return
    for r in rows:
        win_rate = f"{r['win_rate']:.1%}" if r["win_rate"] is not None else "n/a"
        roi = f"{r['roi']:+.1f}%" if r["roi"] is not None else "n/a"
        brier = f"{r['brier']:.4f}" if r["brier"] is not None else "n/a"
        print(f"  {r['sport']:<12} {r['family']:<12} n={r['n']:3d}  "
             f"W-L={r['wins']}-{r['losses']} ({win_rate})  "
             f"staked=${r['staked']:7.2f}  realized=${r['realized_pnl']:+8.2f}  "
             f"roi={roi:<8} brier={brier:<7} expected_edge={r['weighted_edge']*100:+.1f}%")


def _print_daily_series(fills: list[dict], n: int = 14,
                        live_snapshots_by_fill: dict | None = None) -> None:
    """CLI companion to _daily_series() - the last `n` days' realized vs.
    expected vs. CLV-implied PnL and running bankroll curves, printed as
    a compact table (the dashboard's calendar heatmap + bankroll chart
    are the fuller visual version of the same data). Added 2026-09-22,
    CLV-implied column added the same day (Michael: "also add one based
    on clv calcuated to show the calculated pnl")."""
    rows = _daily_series(fills, live_snapshots_by_fill)
    print(f"\n--- Last {n} days (realized vs. expected vs. CLV-implied, running bankroll) ---")
    if not rows:
        print("  (no resolved real fills yet)")
        return
    for r in rows[-n:]:
        clv_str = (f"${r['clv_implied_pnl']:+.2f} (n={r['clv_implied_n']})"
                  if r["clv_implied_n"] else "n/a")
        print(f"  {r['date']}  n={r['n']:3d}  W-L={r['wins']}-{r['losses']}  "
             f"realized=${r['realized_pnl']:+8.2f}  expected=${r['expected_pnl']:+8.2f}  "
             f"clv-implied={clv_str}")
        print(f"    cum. realized=${r['cumulative_realized_pnl']:+9.2f}  "
             f"cum. expected=${r['cumulative_expected_pnl']:+9.2f}  "
             f"cum. clv-implied=${r['cumulative_clv_implied_pnl']:+9.2f}")


def report() -> None:
    all_resolved = db.list_resolved_ev_fills()
    real = [f for f in all_resolved if not f["dry_run"]]
    dry_run = [f for f in all_resolved if f["dry_run"]]
    open_fills = db.list_open_ev_fills()

    # Fetched ONCE and threaded through every call that needs it below
    # (CLV-implied PnL, added 2026-09-22) rather than re-querying per
    # bucket - see _clv_implied_prob()'s own docstring for why live fills
    # need this at all (their "closing-like" prob lives in a separate
    # table, not on the fill row itself).
    live_snaps_by_fill = defaultdict(list)
    for s in db.list_live_snapshots(fill_ids=[f["id"] for f in real if f.get("source") == "live"]):
        live_snaps_by_fill[s["fill_id"]].append(s)

    print(f"=== +EV bet analysis ===")
    print(_ASK_WARNING)
    print(f"Open (unresolved) fills: {len(open_fills)}")
    _print_dynamic_params()
    _print_open_positions(open_fills)
    _print_bucket("REAL money fills", real, live_snapshots_by_fill=live_snaps_by_fill)
    _print_edge_buckets(real)
    _print_fair_prob_buckets(real)
    _print_recent_fills(real)
    # Added 2026-09-18: Michael wants the analyzer to cover both the
    # pregame (bot.ev_main) and live-game (bot.ev_live, newly wired to
    # actually trade) detectors, not just an undifferentiated total -
    # each is its own unhedged strategy with a different data-freshness
    # profile, worth judging separately.
    _print_bucket("REAL money fills - pregame (bot.ev_main)",
                  [f for f in real if f.get("source", "pregame") == "pregame"],
                  live_snapshots_by_fill=live_snaps_by_fill)
    _print_bucket("REAL money fills - live game (bot.ev_live)",
                  [f for f in real if f.get("source") == "live"],
                  movement_fn=_print_live_drift, live_snapshots_by_fill=live_snaps_by_fill)
    _print_elapsed_buckets(real)
    _print_breakdown(real)
    _print_daily_series(real, live_snapshots_by_fill=live_snaps_by_fill)
    _print_bucket("DRY-RUN (simulated) fills", dry_run)

    health = trading_health_check()
    print(f"\n--- Trading health check (config.EV_KILL_SWITCH_* thresholds) ---")
    print(f"  keep_trading={health['keep_trading']}  {health['reason']}")
    if not health["keep_trading"]:
        print("  *** bot/ev_executor.py will refuse every further REAL order "
              "until this clears. ***")


# --- JSON data functions for bot/dashboard.py -----------------------------
# Added 2026-09-22 (Michael: "lets try build a bets analysis tool that
# connects to a front end"). These return plain dicts/lists instead of
# printing, so the local dashboard's /api/data endpoint can serve the SAME
# numbers the CLI report above prints - both read through _bucket() and the
# same _EDGE_BUCKETS/_FAIR_PROB_BUCKETS tables, so the dashboard can never
# silently disagree with `python -m bot.ev_bet_analysis`'s own output. The
# `_print_*` functions above are untouched (no behavior change, no risk to
# their existing tests) - this is purely additive.

def _bucket_summary(fills: list[dict], live_snapshots_by_fill: dict | None = None) -> dict:
    b = _bucket(fills)
    decided = b.wins + b.losses
    win_rate = b.wins / decided if decided else None
    brier = sum(b.brier_terms) / len(b.brier_terms) if b.brier_terms else None
    roi = (b.realized_pnl / b.staked * 100) if b.staked else None

    ci = None
    pnls = [f["realized_pnl"] for f in fills if f["realized_pnl"] is not None]
    if len(pnls) >= 2:
        mean = statistics.mean(pnls)
        stderr = statistics.stdev(pnls) / (len(pnls) ** 0.5)
        lo, hi = mean - 1.96 * stderr, mean + 1.96 * stderr
        ci = {"mean": mean, "lo": lo, "hi": hi,
              "verdict": ("positive" if lo > 0 else "negative" if hi < 0 else "inconclusive"),
              "small_sample": b.n < 30}

    # CLV-implied PnL (added 2026-09-22, Michael: "also add one based on
    # clv calcuated to show the calculated pnl") - see
    # _clv_implied_pnl_dollars()'s own docstring. Only counts fills where
    # a closing-like probability is actually known yet (clv_implied_n may
    # be well under b.n early on) - reported alongside its own coverage
    # count rather than silently averaged over everything, since a
    # partial-coverage total shouldn't be read the same as a full one.
    clv_pnls = []
    for f in fills:
        implied = _clv_implied_prob(f, live_snapshots_by_fill or {})
        if implied is not None:
            clv_pnls.append(_clv_implied_pnl_dollars(f, implied))

    return {
        "n": b.n, "wins": b.wins, "losses": b.losses, "pushes": b.pushes,
        "win_rate": win_rate, "realized_pnl": b.realized_pnl,
        "expected_pnl": b.expected_pnl, "staked": b.staked,
        "weighted_edge": b.weighted_edge, "roi": roi, "brier": brier,
        "ci": ci, "clv": _line_movement_summary(fills),
        "clv_implied_pnl": (sum(clv_pnls) if clv_pnls else None),
        "clv_implied_n": len(clv_pnls),
    }


def _line_movement_summary(fills: list[dict]) -> dict | None:
    with_clv = [f for f in fills if _is_pregame_clv(f)]
    if not with_clv:
        return None
    clvs = [f["closing_fair_prob"] - f["fair_prob"] for f in with_clv]
    out = {"n": len(with_clv), "mean": statistics.mean(clvs), "median": statistics.median(clvs)}
    for key, group in (("positive", [f for f in with_clv if f["closing_fair_prob"] - f["fair_prob"] > 0]),
                       ("negative", [f for f in with_clv if f["closing_fair_prob"] - f["fair_prob"] < 0])):
        decided = [f for f in group if f["result"] in ("win", "loss")]
        wins = sum(1 for f in decided if f["result"] == "win")
        out[key] = {"n": len(group), "decided": len(decided), "wins": wins,
                    "win_rate": (wins / len(decided)) if decided else None}
    return out


def _bucket_rows(fills: list[dict], field: str, buckets: list[tuple]) -> list[dict]:
    rows = []
    for lo, hi in buckets:
        sub = [f for f in fills if lo <= f[field] < hi]
        if not sub:
            continue
        staked = sum(f["size_dollars"] for f in sub)
        pnl = sum(f["realized_pnl"] or 0.0 for f in sub)
        wins = sum(1 for f in sub if f["result"] == "win")
        losses = sum(1 for f in sub if f["result"] == "loss")
        rows.append({
            # hi=None means "no upper bound" - float('inf') isn't valid JSON
            # (json.dumps emits the bare token `Infinity`, which browsers'
            # JSON.parse rejects), so it's sanitized to None here rather
            # than at the dashboard layer.
            "lo": lo, "hi": (hi if hi != float("inf") else None),
            "n": len(sub), "wins": wins, "losses": losses,
            "staked": staked, "realized_pnl": pnl,
            "roi": (pnl / staked * 100) if staked else 0.0,
        })
    return rows


def _fill_row(f: dict, snapshots: list[dict] | None = None) -> dict:
    """
    `snapshots` (added 2026-09-22 alongside the multi-delay redesign):
    this fill's own rows from ev_live_snapshots (db.list_live_snapshots()),
    if any - the recent-fills table shows a quick single-number glance
    (drift at the LARGEST/most-mature captured delay), while the
    dedicated live-drift panel (_live_drift_by_delay()) shows the full
    curve across every delay. Omitted/None for a pregame fill (which
    never has any) or when the caller doesn't have them handy.
    """
    # CLV (pregame) or drift (live) - never both, mirroring _resolve_one()'s
    # own split - _is_pregame_clv() also screens out a pre-redesign live
    # row's leftover OLD-method value (see its own docstring), not just a
    # plain not-None check.
    clv = (f["closing_fair_prob"] - f["fair_prob"] if _is_pregame_clv(f) else None)
    live_sharp_drift = None
    if snapshots:
        with_sharp = [s for s in snapshots if s.get("fair_prob") is not None]
        if with_sharp:
            latest = max(with_sharp, key=lambda s: s["delay_s"])
            live_sharp_drift = latest["fair_prob"] - f["fair_prob"]
    return {
        "id": f["id"], "ts": f["ts"], "match_key": f["match_key"],
        "outcome": f["outcome"], "family": f["family"], "sport": f["sport"],
        "source": f.get("source", "pregame"),
        "size_dollars": f["size_dollars"], "fill_price": f.get("fill_price"),
        "ask": f["ask"], "fair_prob": f["fair_prob"],
        "american_odds": _american_odds(f["fair_prob"]),
        "net_edge": f["net_edge"], "n_books": f.get("n_books"),
        "result": f.get("result"), "realized_pnl": f.get("realized_pnl"),
        "clv": clv, "live_sharp_drift": live_sharp_drift,
        "elapsed_pct_at_decision": f.get("elapsed_pct_at_decision"),
        "dry_run": bool(f["dry_run"]),
    }


def _open_position_row(f: dict) -> dict:
    return {
        "match_key": f["match_key"], "outcome": f["outcome"], "venue": f["venue"],
        "size_dollars": f["size_dollars"], "fair_prob": f["fair_prob"],
        "net_edge": f["net_edge"], "source": f.get("source", "pregame"),
        "age_hours": (time.time() - f["ts"]) / 3600.0, "ts": f["ts"],
    }


def _clv_implied_prob(f: dict, live_snapshots_by_fill: dict) -> float | None:
    """
    The single BEST "closing-like" probability available for a fill,
    added 2026-09-22 (Michael: "also add one based on clv calcuated to
    show the calculated pnl"). Pregame: closing_fair_prob (the real
    pre-kickoff line, see _closing_fair_prob()). Live: the sharp
    consensus from its LATEST captured short-horizon snapshot (the most
    mature reading available - a genuine "closing line" doesn't exist
    for a live bet, so the furthest-out snapshot is the best proxy this
    project has). None if neither is available yet (e.g. a live fill
    that hasn't been open long enough for any snapshot to have fired).
    `live_snapshots_by_fill`: {fill_id: [snapshot rows]}, e.g. from
    db.list_live_snapshots() grouped by fill_id - passed in rather than
    queried here so callers can fetch it once and reuse it across many
    fills/functions in the same request.
    """
    if _is_pregame_clv(f):
        return f["closing_fair_prob"]
    with_sharp = [s for s in live_snapshots_by_fill.get(f.get("id"), [])
                 if s.get("fair_prob") is not None]
    if not with_sharp:
        return None
    return max(with_sharp, key=lambda s: s["delay_s"])["fair_prob"]


def _clv_implied_pnl_dollars(f: dict, implied_prob: float) -> float:
    """
    "If the closing line was right" theoretical profit for ONE bet - the
    standard sports-betting use of CLV, added 2026-09-22. Uses the exact
    same per-contract-edge formula every other expected-value number in
    this file already uses (edge = prob - ask - fee, times size/ask
    contracts bought - see _expected_pnl_dollars()), just substituting
    the CLOSING probability (_clv_implied_prob()) for the DECISION-TIME
    fair_prob. The reasoning this exists at all: a single bet's actual
    win/loss is high-variance and binary, but CLV is a lower-variance
    proxy for true long-run edge, since it doesn't depend on any one
    game's outcome - "was this a good bet" judged by where the market
    settled, not by a coin-flip-ish result. Never used to grade a bet
    (that's realized_pnl's job) - purely a second, complementary lens.
    """
    ask = f.get("ask")
    if not ask:
        return 0.0
    fee = f.get("fee", 0.0)
    edge = implied_prob - ask - fee
    return edge * f["size_dollars"] / ask


def _expected_pnl_dollars(f: dict) -> float:
    """One fill's decision-time expected profit in real dollars - the
    SAME formula _bucket()'s own expected_pnl total already uses
    (net_edge is EV per CONTRACT, size/ask buys that many contracts).
    Pulled out as its own function since _daily_series() below needs it
    per-row, not just summed across a whole bucket. Returns 0.0 (not a
    crash) for the pathological case of a missing/zero ask - shouldn't
    happen for a real fill (ask is NOT NULL in ev_fills), but this
    function has no business raising over a display-only number."""
    ask = f.get("ask")
    if not ask:
        return 0.0
    return f["net_edge"] * f["size_dollars"] / ask


def _daily_series(fills: list[dict], live_snapshots_by_fill: dict | None = None) -> list[dict]:
    """
    Pikkit-style calendar/bankroll data, added 2026-09-22 (Michael: "lets
    try mirror with pikkit. with the calendar thing. simulated/expected
    profits"). Groups REAL resolved fills by the calendar date they
    RESOLVED on (resolved_ts - the day the bet's outcome became known,
    which is what a tracker like Pikkit means by "today's results" -
    falling back to decision ts for the rare older row logged before
    resolved_ts was reliably populated).

    Returns one row per day that had >=1 resolution, sorted oldest
    first, each carrying THREE parallel pnl figures plus their running
    CUMULATIVE totals - the bankroll-curve comparison this whole feature
    is about:
      - REALIZED: what actually happened (win/loss outcomes)
      - EXPECTED: the decision-time edge in real dollars - what the
        model believed the bet was worth the moment it was placed
      - CLV-IMPLIED (added same day, Michael: "also add one based on clv
        calcuated to show the calculated pnl"): what the bet would have
        been worth if the CLOSING line (pregame) or latest live snapshot
        was the TRUE probability instead of any one game's win/loss - a
        lower-variance third lens, since it doesn't depend on a single
        binary outcome the way realized_pnl does. `clv_n`/`clv_covered`
        below track how many of the day's fills actually had a known
        closing/snapshot prob to compute this from - early on that can be
        well under the day's full fill count, so this is reported as a
        coverage-labeled partial sum, never silently extrapolated.
    A realized curve that tracks its own expected AND clv-implied curves
    is the strongest single visual signal this project has for "is the
    model's own edge estimate trustworthy", stronger than any one bucket
    or Brier score alone.
    """
    live_snapshots_by_fill = live_snapshots_by_fill or {}
    by_day = defaultdict(list)
    for f in fills:
        ts = f.get("resolved_ts") or f["ts"]
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        by_day[day].append(f)

    cum_realized = 0.0
    cum_expected = 0.0
    cum_clv = 0.0
    rows = []
    for day in sorted(by_day):
        day_fills = by_day[day]
        realized = sum(f["realized_pnl"] or 0.0 for f in day_fills)
        expected = sum(_expected_pnl_dollars(f) for f in day_fills)
        clv_covered = []
        for f in day_fills:
            implied = _clv_implied_prob(f, live_snapshots_by_fill)
            if implied is not None:
                clv_covered.append(_clv_implied_pnl_dollars(f, implied))
        clv_pnl = sum(clv_covered)
        staked = sum(f["size_dollars"] for f in day_fills)
        wins = sum(1 for f in day_fills if f["result"] == "win")
        losses = sum(1 for f in day_fills if f["result"] == "loss")
        cum_realized += realized
        cum_expected += expected
        cum_clv += clv_pnl
        rows.append({
            "date": day, "n": len(day_fills), "wins": wins, "losses": losses,
            "staked": staked, "realized_pnl": realized, "expected_pnl": expected,
            "clv_implied_pnl": clv_pnl, "clv_implied_n": len(clv_covered),
            "cumulative_realized_pnl": cum_realized,
            "cumulative_expected_pnl": cum_expected,
            "cumulative_clv_implied_pnl": cum_clv,
        })
    return rows


def _breakdown_by_sport_family(fills: list[dict]) -> list[dict]:
    """
    Pikkit-style "results by sportsbook/sport" table, added 2026-09-22 -
    here broken down by (sport, family) instead, the natural grouping
    for this project (there's no "sportsbook" concept; venue is the
    closer analogue but sport/family is far more informative). Reuses
    _bucket() per group so this can never disagree with the rest of the
    report for the same underlying rows. weighted_edge (the EXPECTED
    side) is reported right next to realized ROI for the same
    expected-vs-realized comparison _daily_series() makes over time -
    here broken out by WHERE the edge is coming from instead.
    """
    groups = defaultdict(list)
    for f in fills:
        groups[(f["sport"], f["family"])].append(f)
    rows = []
    for (sport, family), group in sorted(groups.items()):
        b = _bucket(group)
        decided = b.wins + b.losses
        win_rate = b.wins / decided if decided else None
        brier = sum(b.brier_terms) / len(b.brier_terms) if b.brier_terms else None
        roi = (b.realized_pnl / b.staked * 100) if b.staked else None
        rows.append({
            "sport": sport, "family": family, "n": b.n, "wins": b.wins,
            "losses": b.losses, "win_rate": win_rate, "staked": b.staked,
            "realized_pnl": b.realized_pnl, "roi": roi, "brier": brier,
            "weighted_edge": b.weighted_edge,
        })
    return rows


def api_data() -> dict:
    """Everything bot/dashboard.py's /api/data endpoint needs, in one call.
    Read-only - never calls resolve_pending() itself (that's a separate,
    explicit /api/resolve action, since it makes real network calls and
    shouldn't fire on every page load/auto-refresh)."""
    all_resolved = db.list_resolved_ev_fills()
    real = [f for f in all_resolved if not f["dry_run"]]
    dry_run = [f for f in all_resolved if f["dry_run"]]
    open_fills = db.list_open_ev_fills()
    real_open = sorted((f for f in open_fills if not f["dry_run"]),
                       key=lambda f: f["ts"], reverse=True)
    dry_open = [f for f in open_fills if f["dry_run"]]
    recent = sorted(real, key=lambda f: f["ts"], reverse=True)[:50]
    # Fetched for EVERY real live fill (not just the 50 shown in the
    # recent-fills table) since _bucket_summary()/_daily_series() also
    # need it for the CLV-implied PnL figure (added 2026-09-22) across
    # the FULL history, not just the most recent rows.
    snaps_by_fill = defaultdict(list)
    for s in db.list_live_snapshots(fill_ids=[f["id"] for f in real if f.get("source") == "live"]):
        snaps_by_fill[s["fill_id"]].append(s)

    spent_today = db.today_ev_stake_dollars()
    return {
        "generated_ts": time.time(),
        "health": trading_health_check(),
        "dynamic_params": db.list_dynamic_params(),
        "open_positions": {
            "real": [_open_position_row(f) for f in real_open],
            "dry_run_count": len(dry_open),
            "spent_today": spent_today,
            "daily_budget": config.EV_MAX_DAILY_LOSS_DOLLARS,
            "remaining_today": max(0.0, config.EV_MAX_DAILY_LOSS_DOLLARS - spent_today),
            "open_count": len(real_open),
            "position_cap": config.EV_MAX_CONCURRENT_POSITIONS,
        },
        "summary": {
            "real": _bucket_summary(real, snaps_by_fill),
            "real_pregame": _bucket_summary(
                [f for f in real if f.get("source", "pregame") == "pregame"], snaps_by_fill),
            "real_live": _bucket_summary(
                [f for f in real if f.get("source") == "live"], snaps_by_fill),
            "dry_run": _bucket_summary(dry_run, snaps_by_fill),
        },
        # Added 2026-09-22: live's own convergence CURVE (one row per
        # config.EV_LIVE_SNAPSHOT_DELAYS_S entry) - see
        # _live_drift_by_delay()'s docstring for why this replaces (not
        # supplements) the "clv" key inside summary.real_live, which will
        # always be null for live bets now (closing_fair_prob is
        # pregame-only, see _resolve_one()).
        "live_drift": _live_drift_by_delay(real),
        "edge_buckets": _bucket_rows(real, "net_edge", _EDGE_BUCKETS),
        "fair_prob_buckets": _bucket_rows(real, "fair_prob", _FAIR_PROB_BUCKETS),
        "elapsed_buckets": _elapsed_bucket_rows(real),
        # Added 2026-09-22 (Michael: "lets try mirror with pikkit. with
        # the calendar thing. simulated/expected profits") - see
        # _daily_series()/_breakdown_by_sport_family()'s own docstrings.
        "daily_series": _daily_series(real, snaps_by_fill),
        "breakdown": _breakdown_by_sport_family(real),
        "recent_fills": [_fill_row(f, snaps_by_fill.get(f["id"])) for f in recent],
    }


def _main():
    db.init_db()  # idempotent (CREATE TABLE IF NOT EXISTS) - picks up
                  # ev_fills for a DB file created before this table existed
    print("Resolving pending fills against real final scores...")
    summary = resolve_pending()
    print(f"  resolved={summary['resolved']}  still_pending={summary['still_pending']}  "
          f"unresolvable={summary['unresolvable']}  errored={summary.get('errored', 0)}")
    report()


if __name__ == "__main__":
    _main()
