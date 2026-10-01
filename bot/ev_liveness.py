"""
Shared "is this real-world game currently in progress" detection for the
+EV subsystem's pre-game/in-game split (added 2026-09-13, Michael: "lets
seperate two build" — bot/ev_main.py handles pre-game, bot/ev_live.py
handles in-game only). bot/ev_main.py STOPS acting on a matched game the
moment this says it's live, handing off to bot/ev_live.py, which only
ever tracks games this confirms ARE live — so the two builds partition
every matched game between them rather than double-processing one.

Detection tries THREE signals, in order, falling through only when one is
genuinely unavailable (never guesses):

1. Polymarket's OWN live period/state signal (already captured on every
   Polymarket Normalized* record's `live_state` field — empty pre-game,
   populated once a game starts — see bot/nfl_ingest.py /
   bot/cfb_ingest.py's normalize_polymarket_* functions). Kalshi's own
   normalized records never populate `live_state` at all (confirmed by
   reading normalize_kalshi_event() — it's simply never set), so a
   Kalshi-venue match always falls through past this one.

2. **SportsGameOdds' own event.status.live flag, read off `matched.
   sharp_record`** — added 2026-09-15 after a real incident (see below).
   This is available for EITHER venue's match (Kalshi or Polymarket),
   since every MatchedVsSharp carries the SAME sharp_record regardless of
   which venue it's for — unlike signal #1, which only Polymarket-venue
   matches ever have. Confirmed live: `status.live` is a plain boolean,
   backed by `status.started`/`status.ended`/`currentPeriodID`/`clock`
   detail, and `status.startsAt` matches Polymarket's own real kickoff
   time to the minute.

3. A scheduled-kickoff + typical-duration TIME WINDOW, used only if
   neither signal above is available (e.g. the sharp ingest itself failed
   this cycle, or SportsGameOdds' own status data is ever missing). This
   is the weakest signal and, as of 2026-09-15, effectively unreachable
   in normal operation for NFL/CFB — see `_time_window_live()`'s
   docstring for why: no venue currently supplies a trustworthy Kalshi
   kickoff timestamp, so this always returns False for Kalshi records.
   Kept only as a last-resort fallback, not a real detector on its own.

**Real incident, 2026-09-15**: bot/nfl_ingest.py's Kalshi-side normalizers
originally left `start_utc` at its dataclass default of None everywhere,
which combined with Kalshi never setting `live_state` either meant
`is_live()` returned False UNCONDITIONALLY for every Kalshi record, live
or not. Caught live: a genuinely in-progress Broncos@Chiefs game (Kalshi
ask crashed to $0.01, pre-game sharp consensus still ~26%) was processed
by bot/ev_main.py as if pre-game, producing a nonsense "+24.9% edge"
DRY_RUN order — exactly the stale-quote-vs-live-price trap this project
has hit before (see bot/live_detector.py's stale-flags/stale-size
incidents in CLAUDE.md). The first fix attempt populated `start_utc` from
Kalshi's own `occurrence_datetime` field — this was ALSO wrong, caught
before landing: `occurrence_datetime` is consistently ~3 hours LATER than
real kickoff (confirmed against both SportsGameOdds' status.startsAt and
Polymarket US's real startTime for the same real games, across both
primetime and 1pm-ET-slot games — not a one-off or DST artifact), so
using it as a kickoff timestamp would have created a DIFFERENT bug: a
window that falsely reports "live" mostly AFTER a game has already ended,
rather than during it. That attempt was reverted; signal #2 above (which
needs no Kalshi timestamp at all) is the actual fix.

Polymarket's own API has also shown real, persistent degradation this
session (repeated 429s) — that data is NOT trusted alone, which is the
whole reason signal #2 exists as an independent, third-party check rather
than just widening trust in signal #1.
"""

from __future__ import annotations

import datetime as dt

from .nfl_ingest import _parse_iso_utc  # shared ISO-8601 parser, same one
                                        # sharp_ingest.py already reuses

# Generous on purpose — real games run long (overtime, weather delays,
# replay review). Better to treat a genuinely-ended game as "still live"
# a bit too long (bot/ev_live.py just finds nothing new to update and
# does no harm; the next rescan drops it) than to cut a real live game
# off early and leave it uncovered by EITHER bot in the gap.
_TYPICAL_DURATION = {
    "nfl": dt.timedelta(hours=4),
    "cfb": dt.timedelta(hours=4, minutes=30),
    # Tennis matches have no fixed clock, so these are deliberately
    # generous — ATP covers rare best-of-5 slam matches that can run past
    # 4 hours; WTA is always best-of-3.
    "tennis_atp": dt.timedelta(hours=4),
    "tennis_wta": dt.timedelta(hours=3),
    # MLB has no fixed clock either (extra innings) - generous like tennis,
    # a bit above the typical ~3h game to cover a long extras game.
    "mlb": dt.timedelta(hours=4, minutes=30),
}
_DEFAULT_DURATION = dt.timedelta(hours=4)

# Polymarket's own convention for "not started yet" - confirmed live in
# nfl_ingest.py/cfb_ingest.py: `live_state="" if period in ("", "NS") else period`.
_PREGAME_STATES = {"", "NS"}


def _polymarket_live_signal(record) -> bool | None:
    """
    True/False if `record` carries a real Polymarket live-state signal,
    None if it doesn't (no such attribute at all — e.g. a Kalshi record —
    or the value is missing). Never guesses; the caller falls back to the
    time window when this returns None.
    """
    live_state = getattr(record, "live_state", None)
    if live_state is None:
        return None
    return live_state not in _PREGAME_STATES


def _sharp_status_live_signal(sharp_record) -> bool | None:
    """
    SportsGameOdds' own event.status.live flag — confirmed live 2026-09-15
    on a real in-progress NFL game (status.live: True, backed by started/
    ended/currentPeriodID/clock detail; status.startsAt matched Polymarket
    US's own real kickoff time to the minute, corroborating it's a
    trustworthy field, not a guess). Read off `sharp_record.raw["event"]`,
    which every normalize_sharp_*() function in bot/sharp_ingest.py already
    populates unconditionally — no new ingest call needed. Returns None
    (never guesses) if `raw` is missing, isn't shaped as expected, or the
    `status.live` key itself isn't present, so the caller falls through to
    the time-window fallback exactly like an unavailable Polymarket signal
    already does.

    This is the fix for the real 2026-09-15 incident described in this
    module's docstring: unlike the Polymarket live-state signal (only
    ever available for a Polymarket-venue match) or a Kalshi kickoff
    timestamp (no trustworthy one exists — see `_time_window_live()`),
    the sharp_record is present on EVERY MatchedVsSharp regardless of
    venue, so this works for Kalshi-venue matches too.
    """
    raw = getattr(sharp_record, "raw", None)
    if not isinstance(raw, dict):
        return None
    event = raw.get("event")
    if not isinstance(event, dict):
        return None
    status = event.get("status")
    if not isinstance(status, dict) or "live" not in status:
        return None
    return bool(status.get("live"))


def elapsed_fraction(sharp_record, sport: str, now: dt.datetime | None = None) -> float | None:
    """
    Fraction of a TYPICAL game's duration that has elapsed since kickoff,
    at `now` (defaults to the current time) — an approximate, sport-generic
    proxy for "how far into the game is this decision", added 2026-09-22
    (Michael: "Bucket bets by game-time-remaining at placement... tag
    every live bet with % of game elapsed"). The idea it's built to serve:
    a bet placed early in a game has little "convergence contamination" (a
    market catching up toward the final result rather than genuine
    mispricing); a bet placed near the end has a lot — this field lets
    bot/ev_bet_analysis.py bucket real bets by that risk instead of
    treating every in-game bet as equally trustworthy.

    Reuses the SAME `_TYPICAL_DURATION` table `is_live()`'s own time-window
    fallback already relies on, and the SAME `status.startsAt` field
    `_sharp_status_live_signal()` already trusts as a real kickoff time
    (confirmed live 2026-09-15 to match Polymarket's own real kickoff to
    the minute) — no new signal, just a new use of two already-verified
    ones. Deliberately NOT clamped to [0, 1]: a value above 1.0 means the
    game ran longer than "typical" (overtime, extra innings, rain delay) —
    real information a bucket boundary should see, not an error to hide.

    Returns None (never guesses) if the game's real kickoff time can't be
    read at all — the same fail-closed behavior every other function in
    this module already uses for a missing/malformed sharp_record.raw.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    raw = getattr(sharp_record, "raw", None)
    if not isinstance(raw, dict):
        return None
    event = raw.get("event")
    if not isinstance(event, dict):
        return None
    starts_at = (event.get("status") or {}).get("startsAt")
    kickoff = _parse_iso_utc(starts_at) if starts_at else None
    if kickoff is None:
        return None
    duration = _TYPICAL_DURATION.get(sport, _DEFAULT_DURATION)
    return (now - kickoff).total_seconds() / duration.total_seconds()


def _time_window_live(record, sport: str, now: dt.datetime) -> bool:
    """
    Last-resort fallback — see this module's docstring for why it's
    effectively unreachable for NFL/CFB as of 2026-09-15: no Kalshi
    market field has been found that reliably carries real kickoff time
    (`occurrence_datetime` was tried and disproven live), so `start_utc`
    stays None on every Kalshi record and this always returns False for
    them. Kept for the case where BOTH the Polymarket AND sharp-record
    signals are genuinely unavailable this cycle (e.g. the sharp ingest
    call itself failed) rather than removed outright — a real signal that
    almost never fires is still better than deleting the fallback and
    having NOTHING to fall back to on a bad cycle.
    """
    start = getattr(record, "start_utc", None)
    if start is None:
        return False
    duration = _TYPICAL_DURATION.get(sport, _DEFAULT_DURATION)
    return start <= now <= (start + duration)


def is_live(matched, now: dt.datetime | None = None) -> bool:
    """
    `matched`: a bot.ev_matcher.MatchedVsSharp. True if its underlying
    real-world game appears to be in progress right now. Tries, in order:
    Polymarket's own live-state signal, SportsGameOdds' own event status
    (available regardless of venue), then a scheduled-kickoff time window
    as a last resort. See this module's docstring for the real incident
    that added the middle signal.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    record = matched.venue_record

    signal = _polymarket_live_signal(record)
    if signal is not None:
        return signal

    sharp_signal = _sharp_status_live_signal(matched.sharp_record)
    if sharp_signal is not None:
        return sharp_signal

    return _time_window_live(record, matched.sport, now)
