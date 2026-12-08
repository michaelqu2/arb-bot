"""
Central config. Fill in your own values.
Never commit real API keys to version control — use a .env file
(python-dotenv) or environment variables in production.
"""

import os

from dotenv import load_dotenv

# Load variables from a .env file in the project root into the process
# environment, if one exists. Found to be MISSING entirely (2026-09-13) -
# python-dotenv was a listed dependency and .env was referenced in this
# file's own docstring, but nothing ever actually called load_dotenv(), so
# a .env file was silently never being read. Safe to call unconditionally:
# a no-op if .env doesn't exist, and it does NOT override a var already
# set in the real environment (default override=False).
load_dotenv()

# --- Kalshi ---
KALSHI_API_BASE = "https://api.elections.kalshi.com/trade-api/v2"
# Credentials for authenticated Kalshi endpoints — the order-book WebSocket
# now, order placement later. Create the key at kalshi.com -> Settings ->
# API Keys; it shows a key id once and downloads an RSA private key file.
# Keep the key file OUTSIDE this repo and point at it with the env var.
#   KALSHI_API_KEY_ID       the key id (a UUID)
#   KALSHI_PRIVATE_KEY_PATH path to the downloaded .pem/.key file
KALSHI_API_KEY_ID = os.environ.get("KALSHI_API_KEY_ID", "")
KALSHI_PRIVATE_KEY_PATH = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "")
# Kalshi's separate demo/sandbox environment (mock funds, its own account +
# API key, confirmed live via docs.kalshi.com/getting_started/demo_env —
# "credentials are not shared between environments"). Sign up for a demo
# account at https://demo.kalshi.co/ (Kalshi's own walkthrough:
# https://help.kalshi.com/en/articles/13823775-creating-and-using-a-demo-account),
# then generate a demo API key the same way as the production one (Settings
# -> API Keys) and point these at it. Entirely separate from
# KALSHI_API_KEY_ID/KALSHI_PRIVATE_KEY_PATH above — never mixed automatically
# anywhere in this codebase; see bot/kalshi_demo_check.py, which is the only
# thing that reads these. Kalshi's own docs warn demo market prices/behavior
# may not reflect real markets — this is for verifying the ORDER PLACEMENT
# CODE PATH works, not for judging whether a real edge exists.
KALSHI_DEMO_API_BASE = "https://external-api.demo.kalshi.co/trade-api/v2"
KALSHI_DEMO_API_KEY_ID = os.environ.get("KALSHI_DEMO_API_KEY_ID", "")
KALSHI_DEMO_PRIVATE_KEY_PATH = os.environ.get("KALSHI_DEMO_PRIVATE_KEY_PATH", "")
# Series that holds one moneyline market per MLB game (two markets per game,
# one "TEAM wins" contract for each side). Confirmed against live data.
KALSHI_MLB_SERIES_TICKER = "KXMLBGAME"
# Series that holds full-game combined-runs totals — a LADDER of many
# over/under lines per game (e.g. every half-run from ~2.5 to ~12.5), each
# ONE market that is a complete two-sided over/under instrument on its own
# (yes=over, no=under). Confirmed against live data + Kalshi's official
# BASEBALLTOTALS contract terms (2026-09).
KALSHI_MLB_TOTAL_SERIES_TICKER = "KXMLBTOTAL"
# Series that holds run-line (spread) markets — a ladder of lines (e.g. 1.5,
# 2.5) for EACH team, so "PIT wins by more than 2.5" and "CHC wins by more
# than 2.5" are two separate markets, not two sides of one. Each single
# market is still a complete two-sided instrument on its own (yes=that team
# covers, no=it doesn't). Confirmed against live data + Kalshi's official
# BASEBALLSPREAD contract terms (2026-09).
KALSHI_MLB_SPREAD_SERIES_TICKER = "KXMLBSPREAD"

# First 5 innings (F5) — a FOURTH MLB market window, added 2026-09-11: the
# same three shapes (winner / spread / total) as the full game, scoped to
# just the first 5 innings (a common real-world bet since it removes
# bullpen variance). Same contract-terms PDFs as the full-game versions
# (confirmed live: KXMLBF5/KXMLBF5SPREAD/KXMLBF5TOTAL's own
# `contract_url` fields point at the identical BASEBALLGAMEWIN/SPREAD/
# TOTALS PDFs already reviewed), same fee_multiplier 0.5. The one genuinely
# new shape is the winner market: F5 can end in a TIE (no extra innings to
# break it), so it's THREE independent two-sided propositions per game
# (away leads / home leads / tied), not two — see bot/mlb_ingest.py.
KALSHI_MLB_F5_SERIES_TICKER = "KXMLBF5"
KALSHI_MLB_F5_SPREAD_SERIES_TICKER = "KXMLBF5SPREAD"
KALSHI_MLB_F5_TOTAL_SERIES_TICKER = "KXMLBF5TOTAL"

# Team total (one team's own runs, not the combined total) and extra
# innings (does the game go past 9?) — added 2026-09-12. Reviewed against
# Kalshi's official contract terms: team total uses the generic
# BASEBALLENTITYSTAT rulebook (same one covers player props, which stay
# out of scope - only the team-level "how many runs does TEAM score"
# strike is used here); extra innings uses MLBEXTRAINNINGS. Both confirmed
# to use the same 48h postponement / fair-price fallback template as
# every other MLB market here.
KALSHI_MLB_TEAM_TOTAL_SERIES_TICKER = "KXMLBTEAMTOTAL"
KALSHI_MLB_EXTRAS_SERIES_TICKER = "KXMLBEXTRAS"

# --- College football (CFB) — a second SPORT, added 2026-09-12. Confirmed
# live: Kalshi lists five CFB series that map directly onto the five MLB
# families already built (moneyline/spread/total/team total/"does it go
# past regulation"). Unlike MLB, EVERY ONE of these five series restates
# the 48h postponement -> fair-price template live in rules_secondary (MLB
# only had that for some families - see bot/mlb_ingest.py's totals note).
KALSHI_CFB_GAME_SERIES_TICKER = "KXNCAAFGAME"
KALSHI_CFB_SPREAD_SERIES_TICKER = "KXNCAAFSPREAD"
KALSHI_CFB_TOTAL_SERIES_TICKER = "KXNCAAFTOTAL"
KALSHI_CFB_TEAM_TOTAL_SERIES_TICKER = "KXNCAAFTEAMTOTAL"
# KXNCAAFOT is a LADDER (1+, 2+, ... 6+ overtime periods), NOT a single
# yes/no like MLB's KXMLBEXTRAS - confirmed live 2026-09-12. Polymarket US
# only ever lists ONE overtime market per game (line 0.5, "any OT at
# all"), so only Kalshi's "-1" (>= 1 overtime period) market has a
# Polymarket US counterpart; the "-2" and up lines are simply unmatched,
# the same way most of a Kalshi totals ladder has no Polymarket US line.
KALSHI_CFB_OVERTIME_SERIES_TICKER = "KXNCAAFOT"

# --- NFL — a THIRD SPORT, added 2026-09-13. Confirmed live: Kalshi lists
# the same five series shapes as CFB (moneyline/spread/total/team total/
# overtime), sharing the SAME FOOTBALLGAMEWIN/SPREAD/TOTALS/ENTITYSTAT
# contract-terms PDFs already reviewed for CFB - only NFLOVERTIME.pdf is
# genuinely new (NFL's overtime rules differ from college's), separately
# reviewed and confirmed to use the same 48h template.
# One genuinely new wrinkle neither MLB nor CFB has: an NFL regular-season
# game CAN end in a tie. Confirmed live: both venues handle it identically
# (moneyline settles $0.50 to each side) - the arb math is unaffected
# (0.50 + 0.50 = 1.00, same total payout as a normal win/loss), so this
# doesn't change how matching/fee logic works, only what the resolution
# review needs to verify stays true. See bot/nfl_resolution.py.
KALSHI_NFL_GAME_SERIES_TICKER = "KXNFLGAME"
KALSHI_NFL_SPREAD_SERIES_TICKER = "KXNFLSPREAD"
KALSHI_NFL_TOTAL_SERIES_TICKER = "KXNFLTOTAL"
KALSHI_NFL_TEAM_TOTAL_SERIES_TICKER = "KXNFLTEAMTOTAL"
# Unlike CFB's KXNCAAFOT (a >=1..>=6 ladder), KXNFLOT is a SINGLE yes/no
# proposition per game (ticker suffix is always "-Y", no floor_strike/
# strike_type at all) - confirmed live, matching MLB's KXMLBEXTRAS shape
# instead of CFB's ladder. NFL simply doesn't need a ladder here: only one
# overtime period is possible in the regular season (a second overtime
# only exists in the postseason, where the ties clause is also moot), so
# there's no natural multi-level line the way "runs" or "points" totals
# have one.
KALSHI_NFL_OVERTIME_SERIES_TICKER = "KXNFLOT"

# 1st Half — a fourth NFL market WINDOW, added 2026-09-13 (the NFL
# analogue of MLB's F5: a common real-world bet, removes 2nd-half
# strategy/garbage-time variance). Confirmed live: the winner market
# (KXNFL1H, NOT the "KXNFL1HWINNER" ticker the series list itself
# suggests — that one has zero open markets) is a THREE-outcome
# proposition per game (away/home/tie), same shape as MLB's F5 winner,
# since an NFL half can end tied far more often than a full game can.
# Only three families are matchable cross-venue — see
# NFL_1H_TEAM_TOTAL_TYPE's docstring in bot/polymarket_client.py for why
# Kalshi's own combined KXNFL1HTOTAL has NO Polymarket US counterpart and
# is deliberately left out (not a gap, a naming trap avoided).
KALSHI_NFL_1H_WINNER_SERIES_TICKER = "KXNFL1H"
KALSHI_NFL_1H_SPREAD_SERIES_TICKER = "KXNFL1HSPREAD"
KALSHI_NFL_1H_TEAM_TOTAL_SERIES_TICKER = "KXNFL1HTEAMTOTAL"
# Combined 1st-half total - added after re-checking live data showed
# Polymarket US DOES have a counterpart after all (`football_game_first_
# half_total`), correcting the original 1st-half build's conclusion.
KALSHI_NFL_1H_TOTAL_SERIES_TICKER = "KXNFL1HTOTAL"

# Quarters (1st-4th) and 2nd Half — a fifth-through-ninth set of NFL
# market WINDOWS, added 2026-09-13 (Michael: "can you add more market to
# the nfl"). Same winner/spread/total shape as 1st Half above, built as
# one parametrized module (bot/nfl_periods.py) instead of five more
# hand-written families - see that module's docstring for the full
# live-verification writeup, including the confirmed "<PERIOD>WINNER"
# ticker trap (always empty; the real ticker has no "WINNER" suffix) and
# the "(excluding overtime)" clause confirmed present ONLY for 4th
# Quarter and 2nd Half on both venues (a plain quarter can't touch
# overtime, so there's nothing to exclude for 1st/2nd/3rd).
KALSHI_NFL_1Q_WINNER_SERIES_TICKER = "KXNFL1Q"
KALSHI_NFL_1Q_SPREAD_SERIES_TICKER = "KXNFL1QSPREAD"
KALSHI_NFL_1Q_TOTAL_SERIES_TICKER = "KXNFL1QTOTAL"
KALSHI_NFL_2Q_WINNER_SERIES_TICKER = "KXNFL2Q"
KALSHI_NFL_2Q_SPREAD_SERIES_TICKER = "KXNFL2QSPREAD"
KALSHI_NFL_2Q_TOTAL_SERIES_TICKER = "KXNFL2QTOTAL"
KALSHI_NFL_3Q_WINNER_SERIES_TICKER = "KXNFL3Q"
KALSHI_NFL_3Q_SPREAD_SERIES_TICKER = "KXNFL3QSPREAD"
KALSHI_NFL_3Q_TOTAL_SERIES_TICKER = "KXNFL3QTOTAL"
KALSHI_NFL_4Q_WINNER_SERIES_TICKER = "KXNFL4Q"
KALSHI_NFL_4Q_SPREAD_SERIES_TICKER = "KXNFL4QSPREAD"
KALSHI_NFL_4Q_TOTAL_SERIES_TICKER = "KXNFL4QTOTAL"
KALSHI_NFL_2H_WINNER_SERIES_TICKER = "KXNFL2H"
KALSHI_NFL_2H_SPREAD_SERIES_TICKER = "KXNFL2HSPREAD"
KALSHI_NFL_2H_TOTAL_SERIES_TICKER = "KXNFL2HTOTAL"

# --- Polymarket US ---
# We target Polymarket US (the CFTC-regulated exchange from the QCX
# acquisition, opened Dec 2025) — NOT the original international exchange
# at polymarket.com, which is geoblocked to US IPs. Access is via the
# official `polymarket-us` SDK; market data needs no auth. Trading needs an
# Ed25519 API key from polymarket.us/developer.
POLYMARKET_US_MLB_SERIES_ID = 15   # "MLB 2026" series on Polymarket US
POLYMARKET_US_CFB_SERIES_ID = 225  # "College Football 2026" series
# NOTE: this is series id 2 ("NFL 2025"), NOT the id-76 "NFL 2026" series
# the MLB/CFB naming pattern would suggest - confirmed live 2026-09-13 by
# checking which series actually has real, currently-scheduled games (id
# 2 does, 76 has none yet). Verify against live data before assuming a
# same-pattern id next time Polymarket US adds a new season series.
POLYMARKET_US_NFL_SERIES_ID = 2
# Confirmed live 2026-09-14 via client.series.list() (there's no
# MLB/CFB/NFL-style guessable id pattern for tennis - titled "Tennis ATP
# 2026"/"Tennis WTA 2026"). Doubles series (id 266/275) exist too but are
# out of scope for this pass - see bot/tennis_ingest.py.
POLYMARKET_US_TENNIS_ATP_SERIES_ID = 16
POLYMARKET_US_TENNIS_WTA_SERIES_ID = 17
# Market data over REST needs no auth, but the market-data WebSocket
# (bot/polymarket_ws.py) does — the same Ed25519 key pair you get from
# polymarket.us/developer for order placement.
#   POLYMARKET_US_KEY_ID      the key id (a UUID)
#   POLYMARKET_US_SECRET_KEY  the base64-encoded Ed25519 secret key
POLYMARKET_US_KEY_ID = os.environ.get("POLYMARKET_US_KEY_ID", "")
POLYMARKET_US_SECRET_KEY = os.environ.get("POLYMARKET_US_SECRET_KEY", "")

# How long bot/polymarket_client.py's _bbo() circuit breaker stays open
# after a Cloudflare rate-limit ban is detected, before trying another
# Polymarket bbo() request again. See that module's _bbo() docstring for
# the real incident this fixes (a single process burning 8,000+ requests,
# 99%+ of them 429s, by continuing to hammer a ban that its own traffic
# was re-triggering). Tunable via env var; no live data yet on how long a
# real Cloudflare ban actually lasts, so 60s is a starting estimate, not
# a measured value - revisit if bans are still active well past this.
# This is now the BASE cooldown for an isolated trip - see
# POLYMARKET_CIRCUIT_MAX_COOLDOWN_S below for the escalating case.
POLYMARKET_CIRCUIT_COOLDOWN_S = float(os.environ.get("POLYMARKET_CIRCUIT_COOLDOWN_S", "60"))
# REAL FINDING live 2026-09-19: a flat 60s cooldown was NOT long enough -
# measured directly, the shared circuit was re-tripped within seconds of
# closing, over and over (a live probe got banned again on its very first
# request after the cooldown expired, immediately, three separate times
# in a row) - confirming the real Cloudflare ban outlasts 60s by a wide
# margin under this project's actual aggregate request volume (4 always-
# on processes sharing one IP). `_trip_circuit()` now DOUBLES the cooldown
# on each consecutive trip (tracked in the same shared cooldown file) up
# to this cap, resetting back to the base once a real request succeeds
# again (or once POLYMARKET_CIRCUIT_RESET_AFTER_S has passed with no new
# trip) - the standard exponential-backoff fix for a ban that keeps
# getting re-triggered by resuming at the same rate the instant it clears.
POLYMARKET_CIRCUIT_MAX_COOLDOWN_S = float(os.environ.get("POLYMARKET_CIRCUIT_MAX_COOLDOWN_S", "600"))
# If this long has passed since the last trip with no new one, treat the
# NEXT trip (if any) as a fresh, isolated one again rather than continuing
# to escalate off an old streak - a long clean stretch is real evidence
# the ban actually cleared, not something a config should keep punishing.
# MUST stay comfortably larger than POLYMARKET_CIRCUIT_MAX_COOLDOWN_S - a
# real bug caught writing this module's own tests: with this set anywhere
# near or below the max cooldown, the escalating cooldown itself would
# already exceed the reset window by the time it elapsed, so a sustained
# ban could never actually escalate past whatever cooldown value first
# crossed this threshold, silently capping WELL below the configured max.
POLYMARKET_CIRCUIT_RESET_AFTER_S = float(os.environ.get("POLYMARKET_CIRCUIT_RESET_AFTER_S", "1800"))

# REAL FINDING live 2026-09-19 (Michael: "can we start getting polymarket
# running too"): even with cross-process sharing and exponential backoff,
# the shared circuit was found continuously open for an extended stretch
# (20 consecutive trips, escalated all the way to the 600s cap, still
# re-tripping immediately on close) - meaning this project's AGGREGATE
# request volume across 4 always-on processes genuinely exceeds
# Polymarket's real rate limit, not just an occasional burst. Backing off
# longer after each failure doesn't fix that; the only real fix is
# sending fewer requests in the first place. bot/polymarket_client.py's
# original no-per-call-pacing decision ("a single ingest call can need
# thousands of these, so a fixed delay would make a cycle unworkably
# slow") was reasonable when the alternative was a few extra seconds -
# it stops being the right tradeoff once the actual alternative, measured
# live, is Polymarket being unreachable for hours at a stretch. Adds
# proactive per-process pacing (same pattern as
# sharp_odds_client.MIN_REQUEST_INTERVAL_S) between real network calls -
# not shared cross-process (unlike the circuit file) to avoid contention
# from 4 processes writing one file thousands of times a cycle; each
# process pacing its OWN traffic is still a real, meaningful volume cut
# versus the previous fully unpaced bursts.
#
# RAISED 0.1 -> 0.5, 2026-09-21 (Michael: "Polymarket definitely should
# have edge since on picktheodds there are a ton. So make sure you are
# correct with that"). Investigating why bot.ev_main's cycles showed 0
# Polymarket US records for EVERY family found TWO real bugs, not one:
# (1) this pacing had the SAME missing-lock thread-safety bug already
# found and fixed in bot/sharp_odds_client.py's pacing the same day (see
# `_pacing_lock` in bot/polymarket_client.py) - fixed, but checking the
# shared circuit file (data/polymarket_circuit.json) immediately AFTER
# deploying that fix still showed `consecutive_trips` climbing (10 -> 85
# -> 100+ within about a minute) and 0 Polymarket US records persisting -
# so the lock fix alone wasn't enough. (2) The deeper, still-unresolved
# problem: bot/polymarket_client.py's `_bbo()` is called ONCE PER
# INDIVIDUAL MARKET with no batching (confirmed via the installed SDK -
# `client.markets.bbo(slug)` takes exactly one slug, no bulk variant
# exists) - CFB spread alone showed 2,380 Kalshi markets in one cycle, a
# comparable Polymarket US market count needs that many individual bbo()
# calls, EVERY cycle, and this project runs FOUR always-on processes
# (bot.main/live_detector/ev_main/ev_live) each independently pacing
# their OWN traffic at whatever this constant was set to - genuinely
# aggregate volume that exceeds Polymarket's real sustained rate, not
# just an occasional burst a faster retry could absorb. This raise (5x
# slower per-process, so up to a 5x cut in worst-case 4-process aggregate
# rate) is an IMMEDIATE, safe mitigation to stop making the real problem
# worse while a proper fix is designed - not the real fix. The real fix
# (a genuinely batched/optimized Polymarket price-fetch path, or a true
# cross-process shared pacing token instead of each process pacing
# blindly) is real follow-up engineering work, flagged to Michael as a
# separate next step, not attempted here under time pressure.
#
# RAISED AGAIN 0.5 -> 2.0, 2026-09-21 (Michael: "keep fixing"), once real
# CROSS-PROCESS pacing existed to make raising it meaningful (bot/
# polymarket_client.py's `_PACING_FILE` - added the same session). Before
# that fix, this value was per-process-only, so raising it couldn't help:
# 4 processes could each independently pace to "0.5s" and still combine
# to a much higher real rate. After deploying cross-process pacing,
# measured live: the shared pacing file WAS working correctly (confirmed
# by watching its value genuinely advance) but the circuit trip rate
# didn't improve (still ~0.47-0.49 trips/sec, same as before) - meaning
# even a GENUINELY coordinated 2 req/s (0.5s interval) across every
# process combined is still too fast for whatever Cloudflare's real
# tolerance is. This matches an earlier real finding in this project (a
# live burst probe: 5 rapid requests succeeded, the 6th got a 429 with a
# real `Retry-After: 10` header) - a token-bucket shape with a slow
# refill, not a flat 2/s tolerance. 2.0s (0.5 req/s combined across ALL
# processes) is a more conservative target consistent with that evidence.
# Re-check data/polymarket_circuit.json's consecutive_trips trend after
# this deploys - if it's still climbing at a similar rate, the real
# ceiling is lower still.
POLYMARKET_MIN_REQUEST_INTERVAL_S = float(
    os.environ.get("POLYMARKET_MIN_REQUEST_INTERVAL_S", "2.0"))
# Added 2026-09-21 (Michael: "continue to fix polymarket") - each of the
# 4 per-family Polymarket ingest functions for one sport (e.g. CFB's
# list_cfb_games/_spreads/_totals/_team_totals) independently re-fetches
# that sport's FULL event list via events.list() every cycle - a
# REDUNDANT sweep found the same way, and fixed the same way, as the
# identical bot/sharp_odds_client.py bug earlier this session. This
# short-lived cache (see bot/polymarket_client.py's `_events_cache`) lets
# the 4 families share ONE real fetch instead of 4. Short on purpose -
# only needs to cover one poll_once() cycle's fan-out, not serve stale
# event lists. Does NOT address the much larger per-market _bbo() call
# volume (the actual bottleneck) - that needs a real architecture fix,
# flagged to Michael as separate follow-up work, not attempted here.
POLYMARKET_EVENTS_CACHE_TTL_S = float(
    os.environ.get("POLYMARKET_EVENTS_CACHE_TTL_S", "15"))
# Added 2026-10-09. When the shared Polymarket cooldown is open (or an
# events.list() call fails), _events_list() used to return [] - so every
# family ingested during a cooldown silently saw 0 Polymarket markets, and
# bot/live_detector.py could lock in a near-empty roster for a whole
# 600s rescan (seen live: 8 markets watched out of thousands). It now
# falls back to the last SUCCESSFUL list for that sport, if it's no older
# than this. Event lists (which games exist, which markets they carry)
# change slowly; prices never come from this list, so a stale list can't
# produce a stale price.
POLYMARKET_EVENTS_STALE_MAX_AGE_S = float(
    os.environ.get("POLYMARKET_EVENTS_STALE_MAX_AGE_S", "1800"))
# polymarket_client.enable_full_event_markets() (2026-10-24): events.list()
# now returns only each game's winner market, so the trading process fetches
# each game's full event for its spreads/totals - cached this long, and only
# for games starting within this many hours.
POLYMARKET_EVENT_DETAIL_TTL_S = float(os.environ.get("POLYMARKET_EVENT_DETAIL_TTL_S", "600"))
POLYMARKET_EVENT_DETAIL_HOURS_AHEAD = float(
    os.environ.get("POLYMARKET_EVENT_DETAIL_HOURS_AHEAD", "36"))
# Added 2026-10-10: whether bot/main.py's REST loop fetches Polymarket
# prices at all. Off by default - see main()'s comment. bot.live_detector
# never does (it calls polymarket_client.disable_rest_prices()).
MAIN_POLYMARKET_REST_PRICES = os.environ.get("MAIN_POLYMARKET_REST_PRICES", "0") == "1"

# --- Real-execution policy, 2026-10-10 (Michael: "lets do all three") ---
# The first 8 real Kalshi orders (all on DISAGREEMENT-only windows, i.e.
# Kalshi 5-8c cheaper than Polymarket) ALL came back canceled, 0 filled:
# the cheap quote was gone within ~300ms every time - the same "frozen
# cheap quote" pattern this project found in its very first in-game run.
# So DISAGREEMENT windows no longer trade by default; the fast path trades
# only fully CLEAN windows (and tries on ANY tick a window is open and
# clean, not just the opening tick - see live_detector._maybe_execute).
ALLOW_DISAGREEMENT_TRADES = os.environ.get("ALLOW_DISAGREEMENT_TRADES", "0") == "1"
# A Kalshi fill-or-cancel order that fills NOTHING carries no exposure, so
# the game may be retried after this cooldown, up to this many attempts.
# Anything that actually filled (complete, partial, naked, unknown) stays
# locked out for good, exactly as before.
ARB_RETRY_COOLDOWN_S = float(os.environ.get("ARB_RETRY_COOLDOWN_S", "20"))
ARB_MAX_ATTEMPTS_PER_GAME = int(os.environ.get("ARB_MAX_ATTEMPTS_PER_GAME", "10"))
# Slippage budget (2026-10-10, after 0/8 real IOC orders filled when priced
# EXACTLY at the quoted ask - any 1c move killed them): each leg's limit
# price may sit up to this many cents above its quoted ask, but ONLY as far
# as the trade still clears MIN_ARB_EDGE at those worse prices (checked
# 1c at a time, highest first). Better prices still fill at the better
# price - a limit is a cap, not a target.
ARB_MAX_SLIPPAGE_CENTS = int(os.environ.get("ARB_MAX_SLIPPAGE_CENTS", "2"))
# 2026-10-11 (after the Kalshi ghost-level fix; Michael: "do it"): let
# Kalshi-side STALE QUOTE / STALE PRICE / THIN BOOK flags through the
# fast-path gate, and cap each fast-path trade at ARB_MAX_CONTRACTS
# contracts (0 = no cap) while testing.
ALLOW_KALSHI_STALE_TRADES = os.environ.get("ALLOW_KALSHI_STALE_TRADES", "0") == "1"
ARB_MAX_CONTRACTS = int(os.environ.get("ARB_MAX_CONTRACTS", "0"))
# Send both legs of a 1-contract fast-path trade at once instead of Kalshi
# first (2026-10-12: Polymarket's price was gone in the ~0.66s leg-in wait).
ARB_PARALLEL_LEGS = os.environ.get("ARB_PARALLEL_LEGS", "0") == "1"
# 1-contract fast-path leg order: "parallel" (both at once) or "pm_first"
# (Polymarket alone first; Kalshi only after it fills). 2026-10-12.
ARB_LEG_MODE = os.environ.get("ARB_LEG_MODE", "parallel")
# When one leg filled and the other missed, re-send the missing one this many
# times (at the best price keeping the pair >= ARB_RETRY_MIN_EDGE) before
# selling the filled leg back. -0.01: a pair at -1c beats a 1-2c sell-back.
ARB_LEG_RETRIES = int(os.environ.get("ARB_LEG_RETRIES", "3"))
# "ab": pick one of ARB_AB_MODES at random per attempt (logged as `mode`).
ARB_AB_MODES = os.environ.get("ARB_AB_MODES", "parallel,pm_first,pm_rest")
# "pm_rest": the Polymarket leg rests this long (good-till-date) instead of IOC.
PM_REST_SECONDS = float(os.environ.get("PM_REST_SECONDS", "2.0"))
# Polymarket create(synchronousExecution=True): the final order state comes
# back in the create response (no 0.3-1s retrieve polling).
PM_SYNC_EXECUTION = os.environ.get("PM_SYNC_EXECUTION", "1") == "1"
ARB_RETRY_MIN_EDGE = float(os.environ.get("ARB_RETRY_MIN_EDGE", "-0.01"))
# Per-leg slippage budgets (2026-10-12; default = ARB_MAX_SLIPPAGE_CENTS):
# Polymarket's is spent first because its cheap quote is the one that goes.
# None = follow ARB_MAX_SLIPPAGE_CENTS.
ARB_KALSHI_SLIPPAGE_CENTS = (int(os.environ["ARB_KALSHI_SLIPPAGE_CENTS"])
                             if os.environ.get("ARB_KALSHI_SLIPPAGE_CENTS") else None)
ARB_POLY_SLIPPAGE_CENTS = (int(os.environ["ARB_POLY_SLIPPAGE_CENTS"])
                           if os.environ.get("ARB_POLY_SLIPPAGE_CENTS") else None)
# One shared kept-open connection per venue for order traffic.
KEEP_ALIVE_CONNECTIONS = os.environ.get("KEEP_ALIVE_CONNECTIONS", "1") == "1"

# --- Maker mode (bot/maker.py), 2026-10-11 ---------------------------------
# Built ON TOP of the fill-or-cancel fast path, not instead of it (Michael:
# "build one on top so if doesnt work just go back to the current one").
# MAKER_MODE=0 turns it off completely - the bot then behaves exactly as it
# did before maker mode existed. See bot/maker.py's docstring.
MAKER_MODE = os.environ.get("MAKER_MODE", "1") == "1"
MAKER_CONTRACTS = int(os.environ.get("MAKER_CONTRACTS", "5"))          # per resting order
MAKER_MAX_ACTIVE = int(os.environ.get("MAKER_MAX_ACTIVE", "2"))        # resting orders at once
MAKER_MAX_GAP_CENTS = int(os.environ.get("MAKER_MAX_GAP_CENTS", "2"))  # bid <= this far below ask
MAKER_ORDER_TTL_S = float(os.environ.get("MAKER_ORDER_TTL_S", "30"))   # re-quote/expire after
MAKER_REQUOTE_MIN_S = float(os.environ.get("MAKER_REQUOTE_MIN_S", "3"))  # per game, between placements
MAKER_MAX_HEDGE_LOSS_CENTS = int(os.environ.get("MAKER_MAX_HEDGE_LOSS_CENTS", "1"))
# Adverse-move guard (2026-10-11, after 3/3 live maker fills were adverse):
# only quote while Kalshi's ask on our side hasn't dropped ("kalshi_quiet")
# and also Polymarket's hedge ask hasn't risen ("both_quiet") for
# MAKER_QUIET_S seconds. "none" = the original, unguarded behavior.
MAKER_GUARD = os.environ.get("MAKER_GUARD", "both_quiet")
MAKER_QUIET_S = float(os.environ.get("MAKER_QUIET_S", "5"))
# "game_calm": no market of the same real game moved >= this many cents ...
MAKER_GAME_JUMP_CENTS = int(os.environ.get("MAKER_GAME_JUMP_CENTS", "2"))
# ... within this many seconds.
MAKER_GAME_CALM_S = float(os.environ.get("MAKER_GAME_CALM_S", "10"))
# Paper maker: simulate every guard variant on live data, no orders.
MAKER_PAPER = os.environ.get("MAKER_PAPER", "1") == "1"
MAKER_PAPER_LATENCY_S = float(os.environ.get("MAKER_PAPER_LATENCY_S", "0.3"))
# --- Lead-lag paper test (bot/leadlag.py), 2026-10-11: Polymarket leg first
# right after a CONFIRMED Kalshi move. No orders.
LEADLAG_PAPER = os.environ.get("LEADLAG_PAPER", "1") == "1"
# --- Polymarket-side maker paper test (bot/pm_maker.py), 2026-10-12. No orders.
PM_MAKER_PAPER = os.environ.get("PM_MAKER_PAPER", "1") == "1"
PM_MAKER_MAX_GAP_CENTS = int(os.environ.get("PM_MAKER_MAX_GAP_CENTS", "2"))     # bid <= this below PM ask
PM_MAKER_KALSHI_SLIPPAGE_CENTS = int(os.environ.get("PM_MAKER_KALSHI_SLIPPAGE_CENTS", "1"))
PM_MAKER_MAX_HEDGE_LOSS_CENTS = int(os.environ.get("PM_MAKER_MAX_HEDGE_LOSS_CENTS", "1"))
PM_MAKER_QUIET_S = float(os.environ.get("PM_MAKER_QUIET_S", "5"))
PM_MAKER_LATENCY_S = float(os.environ.get("PM_MAKER_LATENCY_S", "0.3"))
LEADLAG_MOVE_CENTS = int(os.environ.get("LEADLAG_MOVE_CENTS", "2"))      # Kalshi move size
LEADLAG_CONFIRM_S = float(os.environ.get("LEADLAG_CONFIRM_S", "1.0"))    # ...that held this long
LEADLAG_MAX_AGE_S = float(os.environ.get("LEADLAG_MAX_AGE_S", "3.0"))    # ...and is still this fresh
LEADLAG_LATENCY_S = float(os.environ.get("LEADLAG_LATENCY_S", "0.3"))    # per order
LEADLAG_CONTRACTS = int(os.environ.get("LEADLAG_CONTRACTS", "1"))
LEADLAG_COOLDOWN_S = float(os.environ.get("LEADLAG_COOLDOWN_S", "10"))   # per game, between signals
# Real 1-contract lead-lag trades (executor.execute_leadlag). Off unless set;
# Michael allowed it 2026-10-11 ("allow the real-order lead-lag code").
LEADLAG_LIVE = os.environ.get("LEADLAG_LIVE", "0") == "1"
# 0 = no per-game cap (Michael 2026-10-11: "lift the limit so there can be
# as many as test going"). The $/trade and daily-loss kill switch still apply.
LEADLAG_MAX_LIVE_PER_GAME = int(os.environ.get("LEADLAG_MAX_LIVE_PER_GAME", "0"))
# Real trades in flight at once (different games; one per game at a time).
LEADLAG_MAX_PARALLEL = int(os.environ.get("LEADLAG_MAX_PARALLEL", "4"))

# --- Ingestion ---
# Ignore games whose first pitch is more than this many days in the future.
# Keeps the scan focused on markets that are actually tradable soon.
INGEST_MAX_GAME_DAYS_AHEAD = 3

# --- Matching ---
# When Kalshi and Polymarket US disagree on a game's odds by more than this
# (as a probability gap for the home team, e.g. 0.12 = 12 percentage
# points), the matched game is FLAGGED and never auto-executed. A large
# gap means one market is stale or the two contracts don't actually
# resolve the same way — either way you are not hedged.
MAX_VENUE_ODDS_DISAGREEMENT = 0.12
# Also flag if EITHER team's ask differs by more than this between venues.
# Catches disagreement hidden in a near-zero underdog price, which the
# home-prob gap above misses. Usually means one venue lagged an in-game move.
MAX_VENUE_ASK_GAP = 0.05

# --- Polling ---
# Seconds to SLEEP between cycles (a cycle's own work is ~5s: a Kalshi
# market list + a Polymarket US event list + one bbo call per game, all
# sequential). Polymarket US caps public requests at 20/s per IP, so with
# ~40 requests a cycle the practical floor is a ~2s sleep (~7s cycles).
# Override per-run with the ARB_POLL_SECONDS env var — e.g. drop it to 2
# while games are live and prices move fast, leave it at 15 otherwise.
POLL_INTERVAL_SECONDS = int(os.environ.get("ARB_POLL_SECONDS", "15"))

# REAL BUG found live 2026-09-19: bot/live_detector.py's run() calls
# _ingest_all() exactly ONCE at startup; if it comes back empty for ANY
# reason - genuinely no live games right now, OR every single family's
# REST call got rate-limited in the same burst (confirmed live: all 4
# always-on processes restarting together tripped Kalshi's own 429 on
# every one of ~35 families within the same couple seconds) - run()
# logged one INFO line and returned, silently ending the whole process.
# For an always-on background process this is a real, serious gap: a
# transient rate-limit blip at exactly the wrong moment (a routine
# restart, not even sustained heavy load) permanently kills live
# detection until a human notices and restarts it by hand. Fixed with a
# retry loop instead of a one-shot check - see run()'s own comment.
LIVE_DETECTOR_INITIAL_INGEST_RETRY_S = int(
    os.environ.get("LIVE_DETECTOR_INITIAL_INGEST_RETRY_S", "30"))

# REAL BUG found live 2026-09-20 (Michael: "for arbbot keep trying to
# find the issue"): run()'s market roster (_ingest_all()) was built
# EXACTLY ONCE at startup and never rebuilt - the WebSocket streams then
# ran forever against that one fixed snapshot. Confirmed live: a session
# that had been running ~9 hours logged ZERO window-open/close events the
# entire time, because the one roster it built at startup (45 NFL
# quarter-spread markets, matched at 16:54 the evening before any of
# those games had started trading meaningfully) never updated as CFB/MLB
# games started and finished, and the NFL games it WAS watching hadn't
# gone live yet either - the tool was blind to essentially the whole
# night's real activity. bot/ev_live.py already established the right
# pattern for this (a periodic full rebuild, not fine-grained dynamic
# subscription management - see that module's own docstring for why)
# with EV_LIVE_RESCAN_SECONDS; this is live_detector.py's analogue.
# Defaults longer (600s vs ev_live's 300s) specifically because
# _ingest_all() is the SAME expensive, rate-limit-sensitive REST sweep
# already implicated in this project's Kalshi/Polymarket ban incidents -
# rescanning too aggressively would make that worse, not just refresh
# coverage.
LIVE_DETECTOR_RESCAN_SECONDS = int(
    os.environ.get("LIVE_DETECTOR_RESCAN_SECONDS", "600"))

# --- Trade freshness (live_detector.py) ---------------------------------
# A quoted ask can be a genuinely live, movable price, or it can be a
# resting order nobody has traded against in hours (real example found
# 2026-09-14: a tight, plausible-looking tennis quote whose last ACTUAL
# trade was 11 hours old). live_detector.py's _recompute_window() flags a
# leg "STALE QUOTE" when it hasn't seen a real trade within this many
# seconds — deliberately short, not "the last minute": this project's own
# research already found the median real cross-venue arb window lasts
# only ~3.6s (see CLAUDE.md's "Realistic expectations"), so a leg with no
# trade in even the last several seconds is well past being informative
# about whether a gap is currently live vs. already stale.
TRADE_FRESHNESS_SECONDS = int(os.environ.get("TRADE_FRESHNESS_SECONDS", "5"))

# A leg can pass the recency check above (SOME trade happened recently on
# this ticker) while that trade happened nowhere near the price currently
# being quoted - e.g. a real trade at 0.50 five seconds ago doesn't mean
# the CURRENT 0.10 ask is real; it may be a stale/gapped quote nobody has
# actually transacted at. Flags a leg "STALE PRICE" when its most recent
# trade price is more than this many cents from the quoted ask. Engineering
# estimate, not derived from a specific study like TRADE_FRESHNESS_SECONDS
# - loose enough to tolerate normal between-trade drift, tight enough to
# catch a quote that's clearly sitting somewhere the market isn't trading.
TRADE_PRICE_PROXIMITY_CENTS = float(
    os.environ.get("TRADE_PRICE_PROXIMITY_CENTS", "5"))

# A "huge edge" at the very top of the book can still be a single stray
# 1-contract quote - the top-of-book price alone can't tell that apart
# from a real, deep opportunity. live_detector.py walks each leg's full
# ladder (arb_scanner.sweep_cost()) to price SWEEP_TARGET_CONTRACTS
# contracts, and flags "THIN BOOK" when either the book can't supply that
# many at all, or filling that many would cost more than
# SWEEP_PRICE_SLIPPAGE_CENTS worse than the headline top-of-book price.
# Both are engineering estimates, not derived from a specific study.
SWEEP_TARGET_CONTRACTS = float(os.environ.get("SWEEP_TARGET_CONTRACTS", "10"))
SWEEP_PRICE_SLIPPAGE_CENTS = float(
    os.environ.get("SWEEP_PRICE_SLIPPAGE_CENTS", "3"))

# The third check Michael asked for, 2026-09-14: require an edge to survive
# N consecutive qualifying recomputes (same direction, still above
# threshold) before it actually opens/gets logged as a window, instead of
# trusting a single tick that might flicker and vanish before it could
# ever be acted on. UNLIKE the two checks above, this changes the window
# state machine itself, not just an added flag - so it defaults to 1
# (no gating: open immediately, today's existing behavior) deliberately.
# Turning this up redefines what counts as "a window" for every report
# this codebase produces, so it's opt-in rather than silently changing an
# existing default the same way DRY_RUN/order-placement stay opt-in here.
PERSISTENCE_MIN_TICKS = int(os.environ.get("PERSISTENCE_MIN_TICKS", "1"))

# Simulated execution speed, added 2026-09-14 at Michael's request ("make
# the execution as fast as possible that is realistic based on bot
# actually trading"). Real order placement isn't built (bot/executor.py's
# _place_*_order stay NotImplementedError - see DRY_RUN above), so this
# can't be measured directly. It's set to the closest real number this
# project actually has: a live Kalshi REST call's own measured round-trip
# time (~300ms, confirmed live 2026-09-14 from this exact dev machine's
# actual network path to Kalshi's servers - not a theoretical best case,
# and not the padded, human-paced delay of manually running a script
# minutes after the fact the way bot/paper_trade.py's recheck involves).
# A real bot reacting to its own WebSocket tick doesn't need a SEPARATE
# market-data recheck first (the WS price is already fresher than any
# REST call could return) - so this models ONLY the one latency a real
# bot can't avoid: actually getting the order to the exchange and back.
SIMULATED_ORDER_LATENCY_MS = int(os.environ.get("SIMULATED_ORDER_LATENCY_MS", "300"))

# --- Fees --------------------------------------------------------------
# Both venues charge a quadratic TAKER fee, in dollars, per contract:
#     fee = COEF * price * (1 - price)
# It peaks at price 0.50 and shrinks toward the extremes. Worked out:
# at price 0.50 a contract costs ~0.875c (Kalshi) / ~1.5c (Polymarket US),
# so a $1 arb pair loses ~2.4c to fees at mid-price -> you need the two
# asks to sum below ~$0.976 just to break even, below ~$0.95 to clear
# MIN_ARB_EDGE.
#
# Coefficients verified 3 ways (Sept 2026): each platform's published
# formula, the live API, and the published anchor points
# (Kalshi 100 contracts @ $0.50 = $0.875; Polymarket max $1.25 / 100).
#
#   Kalshi KXMLBGAME : 0.07 base rate * series fee_multiplier 0.5 = 0.035.
#     The 0.5 multiplier is currently UNIQUE to MLB (NFL/NBA/NHL show 1) —
#     read /series/KXMLBGAME -> fee_multiplier and expect it could revert.
#     fee_type is "quadratic_with_maker_fees", so this series also charges
#     *makers* — we assume taker (worst case; a resting fill would be
#     cheaper). Kalshi rounds the fee up to the cent per order: negligible
#     above ~10 contracts, and MIN_ARB_EDGE absorbs it on small ones.
#   Polymarket US: fee schedule effective 2026-07-01, taker theta 0.06
#     (max $1.50 / 100 contracts at price 0.50), maker rebate -0.0125.
#     Confirmed against docs.polymarket.us/fees. Slightly pricier than the
#     old international exchange (0.05).
#
# Not modelled: deposit/withdrawal fees, taker volume rebate tiers (need
# >$250k/mo), and the cost of closing a leg early instead of holding to
# settlement.
KALSHI_FEE_BASE_RATE = 0.07
KALSHI_MLB_FEE_MULTIPLIER = 0.5
KALSHI_FEE_COEF = KALSHI_FEE_BASE_RATE * KALSHI_MLB_FEE_MULTIPLIER  # 0.035
# Polymarket US taker fee. Markets report feeCoefficient 0.11 (checked 2026-12-02) - that is the APP / web
# fee (tier 1). Orders sent through the API (every bot here) pay 0.0695, and from 2026-11-21 to 2026-12-31
# Polymarket refunds 70% of it (docs.polymarket.us/fees, read 2026-12-08): effective 0.0695 x 0.30 = 0.02085.
# Fixed when the process starts - a process running past 2027-01-01 (ET) keeps the rebate rate until restarted.
# Override with POLYMARKET_FEE_COEF (e.g. 0.11 to price app trades).
POLYMARKET_APP_FEE_COEF = 0.11
POLYMARKET_API_FEE_BASE = 0.0695
POLYMARKET_API_REBATE = 0.70
POLYMARKET_API_REBATE_END = 1798779600.0          # 2027-01-01 00:00 ET


def polymarket_api_fee(ts: float | None = None) -> float:
    """Polymarket US API taker fee coefficient at time ts (now if None), after the 70% rebate while it runs."""
    import time as _time
    t = _time.time() if ts is None else ts
    rebate = POLYMARKET_API_REBATE if t < POLYMARKET_API_REBATE_END else 0.0
    return POLYMARKET_API_FEE_BASE * (1 - rebate)


POLYMARKET_FEE_COEF = float(os.getenv("POLYMARKET_FEE_COEF") or polymarket_api_fee())

# CFB, added 2026-09-12: Kalshi's five KXNCAAF* series all report
# `fee_multiplier: 1` (confirmed live via /series/<ticker>) - the 0.5
# discount is unique to MLB, so CFB pays the full 0.07 base rate, double
# MLB's per-contract fee. Polymarket US's CFB market objects all expose
# `feeCoefficient: 0.06` directly, confirmed live for all five families -
# identical to MLB's, not assumed.
KALSHI_CFB_FEE_MULTIPLIER = 1.0
KALSHI_CFB_FEE_COEF = KALSHI_FEE_BASE_RATE * KALSHI_CFB_FEE_MULTIPLIER  # 0.07
POLYMARKET_CFB_FEE_COEF = POLYMARKET_FEE_COEF

# NFL, added 2026-09-13: Kalshi's five KXNFL* series all report
# `fee_multiplier: 1` too (confirmed live), same as CFB - so NFL uses the
# identical 0.07 Kalshi coefficient. Polymarket US's NFL market objects
# all expose `feeCoefficient: 0.06` directly, confirmed live for all five
# families - identical to MLB/CFB's.
KALSHI_NFL_FEE_MULTIPLIER = 1.0
KALSHI_NFL_FEE_COEF = KALSHI_FEE_BASE_RATE * KALSHI_NFL_FEE_MULTIPLIER  # 0.07
POLYMARKET_NFL_FEE_COEF = POLYMARKET_FEE_COEF

# Tennis, added 2026-09-14: every one of Kalshi's confirmed tennis series
# (KXATPMATCH/KXWTAMATCH/KXATPGTOTAL/KXWTAGTOTAL/KXATPGSPREAD/
# KXATPSETWINNER/KXWTASETWINNER/KXATPSSPREAD/KXATPTOTALSETS) reports
# `fee_multiplier: 1` (confirmed live via /series/<ticker>) - same full
# 0.07 base rate as CFB/NFL, not MLB's discounted 0.5. Polymarket US's
# tennis market objects all expose `feeCoefficient: 0.06`, confirmed live
# too - identical to every other sport here.
KALSHI_TENNIS_FEE_MULTIPLIER = 1.0
KALSHI_TENNIS_FEE_COEF = KALSHI_FEE_BASE_RATE * KALSHI_TENNIS_FEE_MULTIPLIER  # 0.07
POLYMARKET_TENNIS_FEE_COEF = POLYMARKET_FEE_COEF

# Legacy flat rates — only the non-MLB check_pair() path still uses these.
KALSHI_TAKER_FEE_RATE = 0.07
POLYMARKET_TAKER_FEE_RATE = 0.03

# --- Arb detection ---
# Minimum edge (in dollars, per $1 notional) required before logging an
# opportunity. Set conservatively high at first so you only see the
# opportunities that would clearly survive fees + slippage.
MIN_ARB_EDGE = 0.03

# --- Execution mode ---
# DRY_RUN=True means the executor logs exactly what it WOULD have sent,
# with no real orders placed. Flip this only after you've reviewed dry-run
# logs and are comfortable with what you're seeing. This is the single
# most important safety switch in this codebase.
# FLIPPED 2026-09-22 (Michael, explicit: "ok lets do 1" - option 1 being
# "flip with size capped very small at first, let the risk manager's caps
# do the work"): real order placement (both Kalshi and Polymarket US) was
# already verified end-to-end with real fills before this flip (see
# CLAUDE.md's "Real order placement" section) and leg-failure/unwind logic
# is built and tested - this is genuinely the last standing gate, not a
# guess. The caps below were deliberately SHRUNK below their long-standing
# defaults for this first real-money cutover, mirroring the same
# start-tiny-then-raise-with-evidence discipline already used for +EV
# (which started at $2/bet, $10/day) - raise them only once real dry-
# run-to-live fills confirm the mechanics work as expected, the same
# "look at the account, only raise if not losing" standing policy.
DRY_RUN = False
# Cross-venue (Kalshi + Polymarket) real orders, both the live bot and the
# MLB REST loop (2026-10-22, Michael paused it: 1 of 77 Polymarket legs ever
# filled). Off -> no cross-venue orders; the all-Kalshi trader is unaffected.
CROSS_VENUE_LIVE = os.environ.get("CROSS_VENUE_LIVE", "1") == "1"
# While cross-venue is paused, compare our live Polymarket price with
# Polymarket's own REST order book at the moment we WOULD have traded
# (bot/live_detector._pm_book_probe), at most once per PM_BOOK_PROBE_GAP_S.
PM_BOOK_PROBE = os.environ.get("PM_BOOK_PROBE", "1") == "1"
PM_BOOK_PROBE_GAP_S = float(os.environ.get("PM_BOOK_PROBE_GAP_S", "10"))

# --- Risk limits (all hard caps, enforced in risk_manager.py) ---
MAX_TRADE_SIZE_DOLLARS = 10.0         # per individual arb trade (both legs combined) - shrunk from 25.0 for the first live cutover
MAX_DAILY_LOSS_DOLLARS = 30.0         # kill switch trips at this cumulative loss - shrunk from 100.0 for the first live cutover
# Best-price reads on both venues skip levels with fewer contracts than this
# (2026-10-13): both exchanges allow 0.01-contract orders, and stale dust at a
# mispriced level showed up as "+10-18c" edges that nobody could fill even 1
# contract of (seen live on Kalshi CFB spread ladders, size 0.01).
MIN_QUOTE_QTY = float(os.environ.get("MIN_QUOTE_QTY", "1"))
# Memory diagnostic in bot/live_detector.py (_memdiag): off unless MEMDIAG=1.
MEMDIAG = os.environ.get("MEMDIAG", "0") == "1"
# bot/live_detector.py exits cleanly at a rescan boundary (no order in
# flight) once its memory passes this many MB, so systemd restarts it fresh
# instead of the kernel OOM-killing it at a random moment. 0 = off.
LIVE_MAX_MEMORY_MB = int(os.environ.get("LIVE_MAX_MEMORY_MB", "0"))
# bot/live_detector.py saves its RiskManager's running daily loss here so a
# restart can't reset the MAX_DAILY_LOSS_DOLLARS kill switch.
RISK_STATE_PATH = os.environ.get("RISK_STATE_PATH", "data/risk_state_live_detector.json")
# Same two safeguards for bot/main.py (its own RiskManager and process).
MAIN_RISK_STATE_PATH = os.environ.get("MAIN_RISK_STATE_PATH", "data/risk_state_main.json")
MAIN_MAX_MEMORY_MB = int(os.environ.get("MAIN_MAX_MEMORY_MB", "0"))
MEMDIAG_EVERY = int(os.environ.get("MEMDIAG_EVERY", "3"))   # x 5-minute summaries
MAX_CONCURRENT_POSITIONS = 3         # open (unresolved) arb positions at once

# All-Kalshi two-leg trades (bot/kalshi_combo.py, run by bot/kalshi_internal.py;
# 2026-10-18, Michael: "allow"). Off unless KALSHI_COMBO_LIVE=1. 1 contract per
# leg; its own risk limits, separate from the cross-venue bot's.
KALSHI_COMBO_LIVE = os.environ.get("KALSHI_COMBO_LIVE", "0") == "1"
KALSHI_COMBO_MIN_EDGE = float(os.environ.get("KALSHI_COMBO_MIN_EDGE", "0.01"))
KALSHI_COMBO_MAX_PAIR_DOLLARS = float(os.environ.get("KALSHI_COMBO_MAX_PAIR_DOLLARS", "2.0"))
KALSHI_COMBO_MAX_DAILY_LOSS_DOLLARS = float(os.environ.get("KALSHI_COMBO_MAX_DAILY_LOSS_DOLLARS", "5.0"))
KALSHI_COMBO_MAX_OPEN = int(os.environ.get("KALSHI_COMBO_MAX_OPEN", "3"))
KALSHI_COMBO_COOLDOWN_S = float(os.environ.get("KALSHI_COMBO_COOLDOWN_S", "60"))
KALSHI_COMBO_MAX_TRIES_PER_GAME = int(os.environ.get("KALSHI_COMBO_MAX_TRIES_PER_GAME", "10"))
KALSHI_COMBO_HELD_REFRESH_S = float(os.environ.get("KALSHI_COMBO_HELD_REFRESH_S", "60"))
KALSHI_COMBO_RISK_STATE_PATH = os.environ.get("KALSHI_COMBO_RISK_STATE_PATH",
                                              "data/risk_state_kalshi_combo.json")
# bot/kalshi_live_combo.py: prices combos from the live WebSocket book (the
# bulk /markets list lags in-play by 2-17c). Structure rebuilt this often:
KALSHI_LIVE_COMBO_RESCAN_S = float(os.environ.get("KALSHI_LIVE_COMBO_RESCAN_S", "600"))
KALSHI_LIVE_COMBO_MAX_TICKERS = int(os.environ.get("KALSHI_LIVE_COMBO_MAX_TICKERS", "16000"))
# Player-prop ladders are scanned and logged, but only traded with this on
# (2026-10-21: watch-only first, to see whether prop gaps last longer).
KALSHI_COMBO_PROPS_LIVE = os.environ.get("KALSHI_COMBO_PROPS_LIVE", "0") == "1"
# Extra ladder series (crypto/weather/economics/other sports): watch-only unless set.
KALSHI_COMBO_EXTRA_LIVE = os.environ.get("KALSHI_COMBO_EXTRA_LIVE", "0") == "1"
# bot/latency.py: time the feeds, our own processing and orders (read-only,
# never changes behavior). Summaries every LATENCY_REPORT_S seconds.
LATENCY_METRICS = os.environ.get("LATENCY_METRICS", "1") == "1"
LATENCY_REPORT_S = float(os.environ.get("LATENCY_REPORT_S", "300"))
# bot/play_probe.py: how often the free score feeds are polled (read-only probe).
PLAY_PROBE_POLL_S = float(os.environ.get("PLAY_PROBE_POLL_S", "1.0"))
KALSHI_LIVE_COMBO_LOG_EVERY_S = float(os.environ.get("KALSHI_LIVE_COMBO_LOG_EVERY_S", "5"))
LEG_FILL_TIMEOUT_SECONDS = 5         # how long to wait for the 2nd leg to fill
                                      # before treating it as a leg failure

# --- Automated unwind (added 2026-09-16) ---
# Michael initially chose alert-only for leg-failure handling (see
# bot/db.py's naked_positions table / bot/naked_positions.py), then asked
# the same day to ALSO add automated unwind as a fallback on top of that -
# not a replacement, the naked_positions record is still written either
# way. These control how aggressively the automated closing order prices
# itself to maximize the chance of an immediate fill, at the cost of a
# worse price than the current best bid - the whole point of an unwind is
# eliminating naked exposure fast, not getting a good price on the way out.
# Engineering estimates, not derived from a study (same category as
# SWEEP_PRICE_SLIPPAGE_CENTS above).
UNWIND_KALSHI_SLIPPAGE_CENTS = float(
    os.environ.get("UNWIND_KALSHI_SLIPPAGE_CENTS", "5"))
# How many reduce-only IOC sell-back tries, each one more slippage step
# lower (2026-10-11: single tries priced off a lagging REST bid all missed).
UNWIND_KALSHI_ATTEMPTS = int(os.environ.get("UNWIND_KALSHI_ATTEMPTS", "3"))
UNWIND_POLYMARKET_SLIPPAGE_BIPS = int(
    os.environ.get("UNWIND_POLYMARKET_SLIPPAGE_BIPS", "1000"))  # 10%

# --- Sharp-book +EV comparison (added 2026-09-13) ---
# A SECOND, DIFFERENT strategy from everything above: instead of comparing
# Kalshi to Polymarket US (a hedged, locked-profit arb if both legs fill),
# this compares EACH venue independently against a sharp reference book's
# (Pinnacle, via the SportsGameOdds API) no-vig "fair" probability. A hit
# here is an UNHEDGED single-sided bet with a statistical edge, not a
# guaranteed profit — it wins or loses on that one game, the same risk
# shape as a casino's edge, not the arb code's "wins no matter what."
# Data source: SportsGameOdds free "Amateur" tier to start (no credit
# card, includes Pinnacle among 80+ books) — sign up at
# sportsgameodds.com and set SPORTSGAMEODDS_API_KEY below.
SPORTSGAMEODDS_API_KEY = os.environ.get("SPORTSGAMEODDS_API_KEY", "")
SHARP_BOOK_NAME = "pinnacle"
# Minimum edge (fair_prob - venue_cost, same units as MIN_ARB_EDGE) before
# logging a +EV opportunity. Starting guess, not yet tuned against real
# data the way MIN_ARB_EDGE was after weeks of dry-run collection.
#
# RAISED 0.02 -> 0.05, 2026-09-19, first real evidence-based tuning
# (Michael: "on the pikkit site it says the expected profit should be
# +22%... research around it"). Broke 55 real resolved bets down by their
# own decision-time net_edge: the [2%,5%) band was 7-21, -60.4% ROI
# (-$68.69 on $113.65 staked) - by far the single biggest source of loss
# in the whole book - while every band at 5%+ edge was roughly
# break-even to strongly positive (the [10%,15%) band was a clean 4-0,
# +129.6% ROI, albeit a small sample). Removing the [2%,5%) band entirely
# from that same historical data would have turned the book's overall
# realized PnL from -$3.83 to +$64.87. This also plausibly explains why
# Pikkit's own +22% figure (Michael's manually-selected bets, presumably
# a much higher personal bar than this bot's old blanket 2% threshold)
# looked so much better than this bot's blended average - not
# necessarily a bug, a real selection-bias gap this raise directly
# targets. Small sample (n=55) - re-run bot/ev_bet_analysis.py's new
# per-edge-band breakdown as more bets resolve and revisit.
MIN_EV_EDGE = 0.05
# Added 2026-09-21 (Michael: "fix the +ev based on what is losing
# money... double check everything") - a MAXIMUM edge specifically for
# the 'total' (combined-score over/under) family, checked in
# bot/ev_executor.py alongside every other pre-send gate. 'total' was, by
# a wide margin, the single worst-performing family in the real book
# (-48.0% ROI across 28 real resolved bets, -$89.08 - roughly 78% of the
# WHOLE portfolio's realized loss from one family) - consistently
# negative in BOTH sports (cfb -48.7%, nfl -46.4%) and at EVERY n_books
# level (2/3/4 all negative), ruling out thin-book-count alone as the
# explanation. Broken down by edge band, the pattern is the OPPOSITE of
# every other family here: ROI gets WORSE as the apparent edge gets
# BIGGER (2-5% edge: -10.1%, 5-10%: -18.6%, 10-15%: -102.4%, 15-25%:
# -66.1%) - the reverse of what a genuine edge should look like. A
# combined-score total line is one of the most tightly, efficiently
# priced numbers in sports betting (no team-quality asymmetry to exploit,
# many game-flow factors already priced in) - a LARGE apparent gap
# against a near-50/50 line is much more likely to be noise in a thin
# multi-book average (or a stale/fast-moving in-game quote) than a real
# mispricing, the same "too-good-to-be-true = probably wrong" lesson this
# project's arb side already learned the hard way (see CLAUDE.md's
# thin-quote/one-lot-quote incidents). Set at the boundary where 'total's
# own edge-band ROI turns catastrophic (10%+) rather than at MIN_EV_EDGE's
# floor - excluding total bets at or above this still leaves the
# genuinely-thin-edge total bets (which are merely mediocre, not
# catastrophic) tradeable. Re-check bot/ev_bet_analysis.py's per-family/
# per-edge-band breakdown as more 'total' bets resolve under the other
# two fixes landing the same day (MIN_SHARP_BOOKS_FOR_CONFIDENCE/
# EV_MIN_FAIR_PROB) - this is a standing diagnostic, not a one-time
# verdict.
EV_TOTAL_MAX_EDGE = float(os.environ.get("EV_TOTAL_MAX_EDGE", "0.10"))
# A sharp consensus averaged across fewer books than this gets flagged as
# low-confidence (see bot/ev_matcher.py's sharp_flags()) rather than
# trusted outright - one book's own vig error/stale quote shouldn't look
# like a "consensus".
#
# STORY, 2026-09-21: first raised 2 -> 3 as a blanket floor (n_books=2
# was -33.1% ROI / 94.6% of the whole book's realized loss in the 142-bet
# sample at the time). Michael pushed back the same day on the DESIGN,
# not just the number: "it might just be variance for now... for single
# book edge, if it is big then you should bet it. for multiple, see if
# these sharp book disagree with one another to see if it misses stuff."
# A blanket book-COUNT floor throws away real signal two ways: (1) a
# single sharp book can still be right, especially when it disagrees with
# the market by a lot - refusing it outright regardless of edge size
# isn't justified by "only 1 book" alone; (2) among 2+ books, COUNT alone
# doesn't distinguish "2 books that agree closely" (probably reliable)
# from "4 books that are all over the place" (probably not) - the
# variable that actually matters is DISAGREEMENT, not headcount.
#
# This constant is kept only for bot/sharp_book_coverage.py's own
# reporting (a different, non-execution-blocking use) and as documentation
# of the historical finding above. bot/ev_matcher.py's sharp_flags() no
# longer uses it directly - see EV_SINGLE_BOOK_MIN_EDGE (the single-book
# bypass) and EV_MAX_BOOK_DISAGREEMENT (the multi-book variance check)
# below for the real, currently-active logic.
MIN_SHARP_BOOKS_FOR_CONFIDENCE = 2
# A single-book sharp "consensus" (n_books==1) is trusted anyway if the
# apparent edge against it is at least this big - Michael's explicit
# design, 2026-09-21: don't blanket-refuse a lone sharp book, since it can
# still be catching something real, especially when the market disagrees
# with it by a lot (a small edge against ONE book, on the other hand, is
# exactly where that one book's own vig error/staleness could plausibly
# explain the whole thing). NOT yet backtested against real historical
# per-book data (ev_fills never logged the individual per-book quotes, so
# this can't be validated against the 142-bet sample the way the other
# thresholds above were) - this is a forward-looking design based on
# Michael's domain judgment, to be checked against real results as they
# accumulate, not a data-proven number. Same units as net_edge.
EV_SINGLE_BOOK_MIN_EDGE = float(os.environ.get("EV_SINGLE_BOOK_MIN_EDGE", "0.15"))
# For a 2+-book sharp consensus, the spread (max - min) across each book's
# OWN de-vigged fair_prob for the specific outcome being considered -
# above this, the books don't actually agree enough to call it a real
# consensus, regardless of how many there are. Michael, 2026-09-21: "for
# multiple, see if these sharp book disagree with one another to see if
# it misses stuff." Same caveat as EV_SINGLE_BOOK_MIN_EDGE above - not yet
# backtested against real per-book history, a forward-looking design.
EV_MAX_BOOK_DISAGREEMENT = float(os.environ.get("EV_MAX_BOOK_DISAGREEMENT", "0.08"))
# Added 2026-09-20 (Michael: "some of them are too high odds (+2000).
# create a cap since these high odds are generally not sustainable and
# very inaccurate with sharp books"). A floor on the sharp consensus
# fair_prob before a +EV opportunity is executed - see bot/ev_executor.py's
# check for the real data behind this exact value (every resolved real
# bet with fair_prob under 30% had lost, 0-17, across three separate
# probability bands; only 30%+ showed any real signal, and only 50%+ was
# clearly profitable).
#
# LOWERED 0.30 -> 0.10, 2026-09-20, Michael's explicit follow-up ("0.30 is
# too high can be (10% or something even lower)"): rather than an outright
# ban this tight, the real risk was meant to be controlled by SIZE instead
# (see EV_TRADE_SIZE_MIN_ODDS_MULTIPLIER/EV_TRADE_SIZE_FAIR_PROB_AT_FULL_
# SIZE below and ev_scanner.compute_trade_size()'s odds-based scaling) -
# longshots could still be bet, just for much less real money, so the
# thin sample could keep collecting data without risking full-size stakes.
#
# RAISED BACK UP 0.10 -> 0.45, 2026-09-21 (Michael: "fix the +ev based on
# what is losing money... double check everything") - a DELIBERATE
# REVERSAL of the 0.10 choice above, once enough real data had
# accumulated under it to show the size-scaling mitigation wasn't
# actually enough: broke all 142 real resolved ev_fills down by
# fair_prob band and found the losses aren't concentrated in EXTREME
# longshots alone (already excluded below 10%) - the [30%,50%) band
# (a real, allowed range under the old 0.10 floor) was ALSO clearly
# net-negative (19-44, -24.0% ROI, -$96.18 - one of the single largest
# dollar losses of any band in the whole book) while every band from 50%
# up was profitable (win rate roughly matching or beating fair_prob,
# +2.9% to +40.3% ROI). This isn't a variance story smaller size can
# absorb - it's a SIGN problem: the sharp consensus is systematically
# less reliable for the "underdog" side generally, not just for extreme
# longshots, so reducing stake size on those bets only shrinks the loss,
# it doesn't fix it. Combined with the n_books>=3 fix above and the
# EV_TOTAL_MAX_EDGE cap below, restricting real trading to fair_prob>=45%
# turns this same historical data's realized ROI from -13.3% to +31.3%
# (n=56, 32-24, +$106.00 on $338.25 staked) - the strongest single
# improvement of any lever tested. The odds-based size-scaling code
# itself (below) is left in place, not removed - it still tapers size
# for the narrow 45-50% band between this floor and
# EV_TRADE_SIZE_FAIR_PROB_AT_FULL_SIZE, just no longer the ONLY risk
# control for true underdog bets.
EV_MIN_FAIR_PROB = float(os.environ.get("EV_MIN_FAIR_PROB", "0.45"))
# Odds-based size scaling, added 2026-09-20 alongside the floor above
# (Michael: "size the bet based on how much ev it has as well as its
# odds. if the odds are low the bet size should be low too") - see
# ev_scanner._odds_size_multiplier()'s docstring for the formula. At
# fair_prob == EV_MIN_FAIR_PROB (the riskiest bet still allowed), size is
# scaled to this fraction of what the edge alone would justify; at
# fair_prob >= EV_TRADE_SIZE_FAIR_PROB_AT_FULL_SIZE, no odds penalty
# applies at all. The full-size boundary matches the same ~50% mark
# real data already showed was clearly fine (favorites: 24-11, +34% to
# +57% ROI) - below that, real data gets thinner and less reliable, so
# size tapers down smoothly rather than a hard step.
EV_TRADE_SIZE_MIN_ODDS_MULTIPLIER = float(
    os.environ.get("EV_TRADE_SIZE_MIN_ODDS_MULTIPLIER", "0.25"))
EV_TRADE_SIZE_FAIR_PROB_AT_FULL_SIZE = float(
    os.environ.get("EV_TRADE_SIZE_FAIR_PROB_AT_FULL_SIZE", "0.50"))
# Seconds to sleep between bot/ev_main.py cycles. Deliberately its OWN
# cadence from POLL_INTERVAL_SECONDS above (and its own separate process,
# not wired into bot/main.py's loop).
#
# LOWERED 300 -> 60, 2026-09-20 (Michael: "i want more pregame +ev
# betting too"). The original 300s reasoning ("free SportsGameOdds tier
# is rate-limited to 10 req/min, one full NFL+CFB ingest already takes
# minutes to stay under that") is STALE - SportsGameOdds Pro tier
# (activated 2026-09-15, confirmed via /account/usage/: 300 req/min,
# unlimited monthly objects - see sharp_ingest.py's SHARP_BOOKS history)
# removed that constraint entirely; this constant was simply never
# revisited after the upgrade. Sharp-book consensus prices still don't
# move as fast as a live order book, so this isn't about tracking
# fast-moving data - it's about catching a pregame mispricing (which can
# correct itself in minutes as more money finds it) before this bot's
# own next look, same reasoning EV_LIVE_SHARP_REFRESH_SECONDS already
# uses on the live side. Kalshi/Polymarket REST ingest volume for the
# pregame sweep (~30-40 matched markets/cycle) is comparatively light, not
# the dominant contributor to this project's rate-limit pressure (see
# bot/main.py's arb-side sweep, which is) - revisit if this specifically
# starts showing up in Kalshi/Polymarket rate-limit logs.
#
# LOWERED 60 -> 1, 2026-09-20 (Michael: "do at least every second as long
# as it doesn't hit limit"). Measured the real cost before setting this,
# not just the config value: one full poll_once() cycle (10 sport/family
# pairs x Kalshi + Polymarket + SportsGameOdds ingest each) took 64.6s
# wall-clock, almost entirely real network latency (including 2 real
# Polymarket rate-limit pauses inside that single cycle). This constant
# is the SLEEP BETWEEN cycles, not the cycle's own duration - a value of
# 1 makes the next cycle start essentially immediately after the last one
# finishes, giving an effective real cadence of ~65s (cycle time, not
# sleep time) rather than the previous ~125s (65s cycle + 60s sleep).
# "Every second" literally isn't achievable without parallelizing the ten
# sequential family fetches (a bigger, riskier change not attempted here)
# - this gets as close to Michael's ask as the current sequential
# architecture honestly allows, roughly doubling real polling frequency.
EV_POLL_INTERVAL_SECONDS = int(os.environ.get("EV_POLL_SECONDS", "1"))
# Added 2026-09-20 (Michael: "can we trying to drop pregame poll to 1 s
# or something similar"). The 64.6s cycle time measured above is almost
# entirely sequential network I/O across the 10 (sport, family) pairs,
# each doing its own independent Kalshi + Polymarket + SportsGameOdds
# ingest - none of the ten depend on each other's results. bot/ev_main.py's
# poll_once() now runs all ten concurrently via a thread pool (I/O-bound
# work, so real Python threads - not multiprocessing - genuinely overlap
# during network waits despite the GIL) instead of one after another.
# This constant caps how many run at once; defaults to covering every
# family in one pass (there are 14 as of the 2026-09-21 MLB wiring - was
# 10 before) so nothing queues behind anything else. Safe by construction,
# not just by luck: each family's own match_keys are prefixed by that
# family (e.g. "nflgame|" vs "nflspread|"), so two threads can never race
# on the SAME dedup key/DB row - the one thing that would have made this
# unsafe.
EV_POLL_MAX_WORKERS = int(os.environ.get("EV_POLL_MAX_WORKERS", "16"))
# REAL BUG found live 2026-09-20 (Michael: "run the report of the bet
# found and fix bugs" - a fresh report showed real-money fills down
# -$103.86, and bot.ev_main's own log showed ~73% of its (sport, family)
# polls failing with "SportsGameOdds rate limit was confirmed exhausted"
# over the preceding 6+ hours). Root cause traced to the SAME-DAY
# parallelization above: bot/sharp_odds_client.py's per-process pacing
# (`_last_request_ts`) was written assuming ONE caller at a time (true
# when ev_main.py polled its 10 families sequentially) - with 10 threads
# now calling it concurrently, there was no lock around the
# read-wait-write sequence, so multiple threads could all see the same
# stale `_last_request_ts`, compute a near-zero wait, and fire in a burst
# instead of genuinely 1-per-interval - defeating the pacing the moment it
# mattered most. Compounded by ingest_sharp_moneylines/_totals/_spreads/
# _team_totals(sport) EACH independently re-sweeping that sport's entire
# event list via sgo.iter_events() - so one poll_once() cycle triggered
# UP TO 4 redundant full-league sweeps for NFL and 4 more for CFB, not 1
# each. Fixed with a real lock in sharp_odds_client._get() (see that
# module) and a short-lived single-flight cache in iter_events() so the
# ~4 concurrent same-sport family calls in one cycle share ONE real fetch.
# CORRECTED the SAME session, minutes later: the lock/cache fix above was
# real and needed, but checking the account's OWN `GET /account/usage/`
# after redeploying it (rather than assuming the fix had worked) showed
# the actual binding wall was never the 300/min REQUEST limit at all -
# `rateLimits.per-minute.current-requests` read 0/300 (not remotely
# close), while `rateLimits.per-hour.current-entities` read 250,580/
# 250,000 - already OVER the hourly ENTITY budget, with per-minute
# genuinely idle at the same moment. Each event object iter_events()
# returns counts as one "entity" against this cap, completely separate
# from the request-count caps - a request returning 100 events costs 100
# entities but only 1 against the 300/min or 50,000/hour REQUEST limits,
# so pacing/deduplicating REQUESTS (the fix above) helps but doesn't
# remove the real constraint. The account's own per-day figures
# (current-entities=1,251,621 / current-requests=19,384) put real average
# page size at ~64.6 entities/request - so the previous 15s TTL, even
# with the redundant-sweep fix, still allowed up to ~240 full-league
# sweeps/hour system-wide, each easily capable of costing thousands of
# entities on an in-season NFL/CFB sweep. Raised the default TTL 20x (15s
# -> 300s = 5 min) so pregame odds get re-swept far less often - pregame
# lines don't need to be seconds-fresh the way an in-game price does
# (bot/ev_live.py's SEPARATE, much cheaper per-event targeted refresh -
# see that module - still runs on its own short 20s cadence for games
# actually confirmed live, unaffected by this constant). Re-verify against
# `GET /account/usage/` after this deploys - the exact safe TTL depends on
# how many events are actually open per league right now, not a number
# derivable from the account summary alone.
SHARP_EVENTS_CACHE_TTL_S = float(os.environ.get("SHARP_EVENTS_CACHE_TTL_S", "300"))

# In-game +EV detection (bot/ev_live.py, added 2026-09-13, redesigned the
# same day into two SEPARATE builds - see that module's docstring).
# Kalshi/Polymarket US ride real WebSocket streams (reusing
# bot/kalshi_ws.py / bot/polymarket_ws.py exactly as bot/live_detector.py
# does) - but the sharp-book side has NO WebSocket at all; SportsGameOdds
# is REST-only, so the sharp consensus is refreshed by periodic polling
# on its own cadence instead.
#
# TWO different cadences, not one, since the redesign:
#   EV_LIVE_SHARP_REFRESH_SECONDS - how often to re-poll SportsGameOdds
#     for ONLY the games already confirmed live (via their specific
#     eventIDs - one cheap request covers every family for every live
#     game at once, see sharp_odds_client.get_events_by_ids()). Safe to
#     set much shorter than the old single-cadence design since this is
#     no longer a whole-league sweep.
#   EV_LIVE_RESCAN_SECONDS - how often to redo a FULL league sweep to
#     detect newly-live games and drop finished ones (bot/ev_liveness.py
#     needs fresh Kalshi/Polymarket data to decide "is this live", which
#     a targeted eventIDs query can't provide on its own - you have to
#     already know which games to ask about). Kept much longer than the
#     refresh interval since a full sweep is the expensive operation.
#
# IMPORTANT COST NOTE: the free "Amateur" tier's binding constraint isn't
# its 10 req/min rate, it's a 2,500-OBJECT-PER-MONTH cap (see
# bot/sharp_odds_client.py's docstring - a single day of testing exhausted
# it). Even the targeted refresh, run continuously through a live game
# night, can add up - this live-refresh path is realistically a Pro-tier
# (unlimited objects, $299/mo) feature.
EV_LIVE_SHARP_REFRESH_SECONDS = int(os.environ.get("EV_LIVE_SHARP_REFRESH_SECONDS", "20"))
EV_LIVE_RESCAN_SECONDS = int(os.environ.get("EV_LIVE_RESCAN_SECONDS", "300"))

# Added 2026-09-22 (Michael: "clv for live game is very inaccurate...
# It should be a horizontal snapshot... 5-10 seconds or 20 seconds or 1
# minute... after bet placed and how market is moved"), then widened the
# SAME day (Michael: "for live clv do multiple not just 60s") from a
# single fixed delay to a whole CURVE of them - one snapshot at each
# delay below, not one. A single point can't tell "the market corrected
# fast" apart from "the market corrected slowly but eventually", which is
# exactly the kind of thing worth knowing about a live model's edge.
# 10s/20s sit BELOW EV_LIVE_SHARP_REFRESH_SECONDS (20s above), so at
# those delays the sharp half of the snapshot will often still show the
# SAME cached consensus (no real chance to move yet) - kept anyway
# because the VENUE ask half (Kalshi/Polymarket, sub-second off the live
# WS book) DOES carry real signal that early, and comparing "venue moved,
# sharp hasn't yet" against "both moved by 60-120s" is itself informative
# about how fast a real edge would need to be captured. 60s/120s give the
# sharp side one and two full refresh cycles respectively to have moved.
EV_LIVE_SNAPSHOT_DELAYS_S = tuple(
    float(x) for x in os.environ.get("EV_LIVE_SNAPSHOT_DELAYS_S", "10,20,60,120").split(",")
)

# --- +EV real order placement (added 2026-09-16) --------------------------
# A SEPARATE dry-run switch from DRY_RUN above, on purpose: arb
# (bot/main.py/bot/executor.py) has NOT shown a real tradeable edge as of
# 2026-09-16 (CLAUDE.md's "Known gaps" step 6's standing verdict is still
# "no"), while the +EV strategy carries an independently-assessed HIGH
# ceiling (Michael's own real PickTheOdds profitability - see "Realistic
# expectations") and has already produced at least one real, multi-book,
# multi-hour clean signal (BYU-Colorado State, 2026-09-16). Both
# bot/executor.py and bot/ev_executor.py used to read the SAME config.
# DRY_RUN, so flipping it would have turned on real orders for BOTH
# strategies at once despite their very different evidence bases -
# bot/ev_executor.py now checks THIS flag instead, entirely independent of
# arb's DRY_RUN, which stays True, untouched, gated on its own separate
# "prove it live" bar.
#
# FLIPPED TO LIVE 2026-09-16, Michael's explicit choice ("yes, flip it
# now" when asked directly, after the split above made it safe to do
# without also turning on real arb orders). Real +EV orders can now be
# sent by bot/ev_main.py the moment something clears MIN_EV_EDGE and
# isn't flagged - nothing was above threshold at the moment of the flip
# (BYU-Colorado State had just converged to ~0% edge), so this armed the
# pipeline for the NEXT signal rather than firing immediately.
# 2026-11-27: back to paper (Michael: "right now just start with simulation and
# testing"), after ev_live bought an in-play team total on ONE sharp book
# (+20% "edge") and lost. Set EV_DRY_RUN=0 in .env to send real orders again.
EV_DRY_RUN = os.getenv("EV_DRY_RUN", "1").strip().lower() not in ("0", "false", "no", "")
# Paper-only lower bet bar (2026-11-28, Michael: "yea lower it"): at 5% the
# paper bot placed nothing (best edge in a day was ~2.9%), so its simulation row
# stayed empty. EV_PAPER_BOT_MIN_EDGE (default 0.02) replaces MIN_EV_EDGE ONLY
# while EV_DRY_RUN is on - turning real orders on (EV_DRY_RUN=0) puts the 5%
# bar back automatically.
REAL_MIN_EV_EDGE = MIN_EV_EDGE
if EV_DRY_RUN:
    MIN_EV_EDGE = float(os.getenv("EV_PAPER_BOT_MIN_EDGE", "0.02"))
# Paper-only rules matching the simulation (2026-11-29, Michael: "start first
# step"): a lone sharp book counts at the normal bet bar (real orders keep
# EV_SINGLE_BOOK_MIN_EDGE, 15%), in play only while its price is <= 120 s old;
# and the wide scan may bet a game more often. None of these apply with
# EV_DRY_RUN=0.
EV_PAPER_SINGLE_BOOK_MIN_EDGE = float(os.getenv("EV_PAPER_SINGLE_BOOK_MIN_EDGE", str(MIN_EV_EDGE)))
EV_PAPER_LIVE_MAX_SHARP_AGE_S = float(os.getenv("EV_PAPER_LIVE_MAX_SHARP_AGE_S", "120"))
EV_PAPER_MAX_BETS_PER_GAME = int(os.getenv("EV_PAPER_MAX_BETS_PER_GAME", "20"))
# +EV's own trade-size/risk caps, deliberately SEPARATE from and smaller
# than MAX_TRADE_SIZE_DOLLARS/MAX_DAILY_LOSS_DOLLARS/MAX_CONCURRENT_
# POSITIONS above: a +EV bet is UNHEDGED (can lose the full stake outright,
# not just a few cents of slippage the way a failed arb leg does), and as
# of 2026-09-16 only ONE credible signal has ever been observed in ~2 days
# of real Pro-tier data. bot/ev_main.py's RiskManager instance is
# constructed with these instead of the arb defaults (see bot/risk_manager
# .py's optional constructor overrides).
#
# $2/bet, $10/day - Michael's ORIGINAL explicit choice 2026-09-16 (offered
# $5/$25 as a starting recommendation, he chose smaller: "$1-2/bet"). Kept
# here as the flat-size fallback/reference point.
#
# REVISED 2026-09-18, Michael's explicit direction: "trade based on the
# percentage of profit (how much +ev it has)" (size scales with edge, not
# flat) and "daily limit is $200" (up from $10, to stop wasting real trade
# volume the strategy needs to prove out statistically) plus "stop trading
# as soon as it is becoming obviously not profitable or trade is
# constantly being below ev level" (a performance-based kill switch, see
# bot/ev_bet_analysis.trading_health_check()). EV_TRADE_SIZE_MIN/MAX_
# DOLLARS + EV_TRADE_SIZE_EDGE_AT_MAX drive bot/ev_scanner.compute_trade_
# size() - a real edge of EV_TRADE_SIZE_EDGE_AT_MAX (10%) or more sizes at
# the max; smaller edges scale down linearly to the min. MAX is
# deliberately well under the daily budget (7.5% of it) so one trade can
# never eat a large fraction of a day's budget by itself.
# REVISED 2026-09-19, Michael: "try to excuate way more trade both
# pregame and live game (you can lift up the limit maybe with a decrease
# in the bet size)". MAX cut 15 -> 8 (roughly half); EV_MAX_DAILY_LOSS_
# DOLLARS and EV_MAX_CONCURRENT_POSITIONS below both raised in the same
# motion - net effect is meaningfully more trades fit inside a day
# without raising per-bet OR total daily risk (daily budget only went up
# ~25%, per-bet max was cut in half).
EV_TRADE_SIZE_DOLLARS = float(os.environ.get("EV_TRADE_SIZE_DOLLARS", "2.0"))
EV_TRADE_SIZE_MIN_DOLLARS = float(os.environ.get("EV_TRADE_SIZE_MIN_DOLLARS", "1.0"))
EV_TRADE_SIZE_MAX_DOLLARS = float(os.environ.get("EV_TRADE_SIZE_MAX_DOLLARS", "8.0"))
EV_TRADE_SIZE_EDGE_AT_MAX = float(os.environ.get("EV_TRADE_SIZE_EDGE_AT_MAX", "0.10"))
# "Daily limit is $200" - Michael, 2026-09-18. This is NOT the same
# quantity bot/risk_manager.py's generic max_daily_loss_dollars tracks
# for arb (arb knows its real PnL the instant both legs fill; a +EV bet
# is unhedged and doesn't resolve until the real game ends, days later -
# so "loss" isn't knowable in real time). Enforced instead as a DAILY
# STAKE BUDGET: total real dollars committed to new +EV bets today,
# queried fresh from `ev_fills` (bot/db.py's `today_ev_stake_dollars()`)
# rather than tracked in a process's own memory - both bot/ev_main.py and
# bot/ev_live.py can place real trades now (see EV_MAX_CONCURRENT_
# POSITIONS below), running as two separate processes that don't share
# in-memory state, so the DB is the only correct shared source of truth
# for "how much have we already committed today."
# Raised 250 -> 400, 2026-09-19 (Michael: "you can increase the daily
# limit and continue to place bet since I am up by a lot"). Raised as
# asked, alongside MIN_EV_EDGE going 0.02 -> 0.05 the same day - fewer,
# higher-edge trades with more daily budget per trade, not just "more of
# the same". Worth being precise about the real state this is being
# raised against, not the premise stated: the bot's own tracked real
# fills are -$3.83 net across 56 resolved bets as of this change (the
# live-game bucket alone is +$17.07; pregame is -$20.90) - not "up a
# lot" in this strategy's own numbers. Any account-balance sense of
# being up is very likely dominated by manual trades this bot has no
# record of (see the 2026-09-19 report). Raised anyway, per explicit
# instruction, alongside the MIN_EV_EDGE tightening.
EV_MAX_DAILY_LOSS_DOLLARS = float(os.environ.get("EV_MAX_DAILY_LOSS_DOLLARS", "400.0"))
# Raised from 3 - same DB-backed-not-in-memory reasoning as the daily
# budget above (bot/db.py's `count_open_real_ev_fills()`), now that two
# separate processes can both place real trades and smaller edge-scaled
# bets mean more of them fit inside the same total exposure.
# Raised again 2026-09-19 (25 -> 40) alongside the smaller EV_TRADE_SIZE_
# MAX_DOLLARS above - Michael explicitly asked for more trade volume,
# offsetting it with smaller individual size rather than raising total
# risk per trade.
EV_MAX_CONCURRENT_POSITIONS = int(os.environ.get("EV_MAX_CONCURRENT_POSITIONS", "40"))
# Performance-based kill switch (bot/ev_bet_analysis.trading_health_
# check()) - "stop trading as soon as it is becoming obviously not
# profitable or trade is constantly being below ev level", Michael,
# 2026-09-18. Needs at least this many REAL resolved bets before it will
# ever trip - anything smaller is exactly the "n=3 is illustrative, not a
# guarantee" trap this project has already been careful about (see
# CLAUDE.md's ev_bet_analysis section). 15 is a starting estimate for
# "enough to start meaning something", not a statistically-derived
# minimum - revisit once real data says otherwise.
EV_KILL_SWITCH_MIN_RESOLVED_BETS = int(os.environ.get("EV_KILL_SWITCH_MIN_RESOLVED_BETS", "15"))
# The other trip condition: realized win rate meaningfully below the
# average fair_prob the sharp consensus predicted at decision time (the
# model said these should win ~X% of the time; they're actually winning
# much less) - a calibration failure, not just bad-variance noise. 0.15
# (15 percentage points) is a starting estimate, not derived from data.
EV_KILL_SWITCH_CALIBRATION_GAP = float(
    os.environ.get("EV_KILL_SWITCH_CALIBRATION_GAP", "0.15"))
# Per-game concentration cap, added 2026-09-19 (Michael: "make sure that
# not too many bets are in the same game that they repeat each other").
# A real live night found 14 of 25 real fills all on ONE game (houston-
# texas tech) across every market family, as its live win probability
# swung back and forth - correlated exposure to one real outcome, not
# genuine diversification. Counts ANY real (non-dry-run) bet already
# placed on that exact (away, home, game_date) regardless of family/
# outcome (bot/db.py's count_real_ev_fills_for_game()). 4 is a starting
# estimate (moneyline + spread + total + team_total, one bet each, is
# the "normal" case a single game could reasonably generate) - not
# derived from data, revisit once more nights of real volume exist.
EV_MAX_BETS_PER_GAME = int(os.environ.get("EV_MAX_BETS_PER_GAME", "4"))
# "Both sides" edge bar, added 2026-09-21 then SOFTENED the same day
# (Michael: "I also think betting both side... isn't very good", then
# "i dont want to limit both sides too much, make sure that still enough
# volumn for bets"). Rather than an outright ban on betting the opposite
# side of an already-held real position (bot/db.py's has_real_ev_fill_
# for_opposite_outcome()), the second side just needs to clear a HIGHER
# edge bar than a normal first-side bet (MIN_EV_EDGE) - a strong enough
# edge on the opposite side is real, independent evidence worth taking,
# not double-dipping on noise. Not derived from data (no historical
# "both sides" fills exist to measure) - an engineering estimate, ~2x
# MIN_EV_EDGE, revisit once real both-sides fills accumulate.
EV_OPPOSITE_SIDE_MIN_EDGE = float(os.environ.get("EV_OPPOSITE_SIDE_MIN_EDGE", "0.10"))
# Thin/stale-quote sanity guard, added 2026-09-19 - see bot/ev_executor.py's
# execute_ev_opportunity() for the real incident (a $0.02 ask against a
# 0.50 fair_prob - a 48-point gap - single-handedly distorted a whole
# day's "Expected PnL" figure). 0.35 (35 points) is a starting estimate
# generous enough to not block genuinely large real edges seen so far
# (the biggest legitimate one in this project's own data is ~20 points)
# while catching the specific degenerate case found - not a substitute
# for a real order-book depth check, which still needs live book access
# bot/ev_executor.py doesn't have.
EV_MAX_ASK_FAIR_GAP = float(os.environ.get("EV_MAX_ASK_FAIR_GAP", "0.35"))
# A sharp-consensus price-STABILITY guard (refusing a trade if fair_prob
# had moved too much in the last few minutes) was added AND REMOVED the
# same day, 2026-09-21. Michael's own pushback: "i dont think this is
# good. maybe just check if sharpline is accurate or something. but this
# is not good" - a moving sharp line isn't necessarily a bad sign; this
# project's own arb side has the opposite finding on record (a sharp
# cross-venue price gap is usually one side lagging a REAL move catching
# up, "the actual arb" - see CLAUDE.md's DISAGREEMENT-flag writeup), so
# blocking on movement risked throwing away exactly the bets where real
# new information was being priced in, not protecting against noise.
# "Check if the sharp line is ACCURATE" is a different, better-aimed
# question than "has it moved" - bot/book_backtest.py already answers a
# version of it (per-book Brier-score calibration), and
# sharp_ingest.py's inverse-Brier book WEIGHTING for moneyline already
# acts on that finding; extending that weighting to more families is the
# more promising direction, not a movement-based gate.
# How often bot/ev_main.py's own loop calls bot/ev_bet_analysis.py's
# resolve_pending() - added 2026-09-16, the same day EV_DRY_RUN went live,
# because nothing else calls it automatically: a fill sits in `ev_fills`
# until something re-checks its game's final score, and games take DAYS
# to resolve, not poll cycles - a human has to remember to run `python -m
# bot.ev_bet_analysis` by hand otherwise. Deliberately much longer than
# EV_POLL_INTERVAL_SECONDS (checking for a resolved game doesn't need
# poll-cycle frequency, and it's a real SportsGameOdds request per open
# fill's event, no reason to spend that budget every 5 minutes).
EV_RESOLVE_INTERVAL_SECONDS = int(os.environ.get("EV_RESOLVE_INTERVAL_SECONDS", "21600"))  # 6h
# How often bot/ev_main.py's own loop calls bot/ev_recalibrate.py's
# recalibrate() - added 2026-09-21 (Michael: "dont keep it stale. keep
# adapting based on the results and how it works. This should be
# dynamic."). Runs right after the resolve pass, on a similarly long
# cadence - a real, meaningful shift in realized results takes many
# resolved bets to show up, not minutes, and every pass is a real SQLite
# scan of every resolved real fill, no reason to run it every cycle.
EV_RECALIBRATE_INTERVAL_SECONDS = int(
    os.environ.get("EV_RECALIBRATE_INTERVAL_SECONDS", "21600"))  # 6h

# --- Paths ---
# Override DB_PATH per-run with ARB_DB_PATH — e.g. keep pre-game and
# in-game collection runs in separate files.
DB_PATH = os.environ.get("ARB_DB_PATH", "data/arb_bot.db")
LOG_PATH = "logs/arb_bot.log"


# bot/account_sync.py - how often bot/dashboard.py re-syncs the Kalshi and
# Polymarket US account history in the background (0 = only when asked).
ACCOUNT_SYNC_INTERVAL_S = float(os.getenv("ACCOUNT_SYNC_INTERVAL_S", "900"))

# --------------------------------------------------------------------------
# +EV PAPER test (bot/ev_paper.py, added 2026-10-21). Never places orders.
# --------------------------------------------------------------------------
# Michael: "lets just build the pregame version first. but i am likely going
# to buy sportsgameodds api soon". Sharp source: "pinnacle" (free guest
# feed, bot/pinnacle_sharp.py - PC only, ~5-15 min cached) or "sgo"
# (SportsGameOdds consensus via bot/sharp_ingest.py, once a key is active).
EV_PAPER_SOURCE = os.environ.get("EV_PAPER_SOURCE", "pinnacle")
EV_PAPER_SPORTS = tuple(s for s in os.environ.get("EV_PAPER_SPORTS", "nfl,cfb,mlb").split(",") if s)
# Pinnacle's cache refreshes every ~5-15 min, so polling faster only
# re-reads the same copy.
EV_PAPER_POLL_SECONDS = int(os.environ.get("EV_PAPER_POLL_SECONDS", "180"))
# Logged as a paper bet once its edge after fees clears this. Deliberately
# below MIN_EV_EDGE (the real-order bar) so the report can show which edge
# band actually beats the kickoff line.
EV_PAPER_MIN_EDGE = float(os.environ.get("EV_PAPER_MIN_EDGE", "0.01"))
EV_PAPER_DB_PATH = os.environ.get("EV_PAPER_DB_PATH", "data/ev_paper.db")
