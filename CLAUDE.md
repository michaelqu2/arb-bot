# arb-bot — project context for Claude Code

## What this is

A bot that looks for arbitrage opportunities between **Kalshi** and
**Polymarket US** (two CFTC-regulated US prediction-market exchanges) —
buying both sides of the same real-world bet across two venues when the
combined cost is under $1, locking a guaranteed profit regardless of
outcome.

**Polymarket US, not international Polymarket.** The original
polymarket.com exchange is geoblocked to US IPs; Michael (a US person)
trades on Polymarket US — the separate CFTC-regulated exchange from the
QCX acquisition (api.polymarket.us, official `polymarket-us` SDK). The
code briefly pointed at the international API by mistake; that's fixed.

**Current scope: MLB games only**, not general prediction markets. This
was a deliberate narrowing — MLB game outcomes are unambiguous (the box
score decides it), which avoids the hardest failure mode of this whole
category of bot (see "The core risk" below).

## Who's building this

The user (goes by Michael) has limited coding experience — explain
things plainly, avoid assuming familiarity with dev tools or jargon,
and prefer walking through *why* something is built a certain way over
just producing code. He's using Claude Code Desktop specifically to
avoid context-switching between a chat window and a separate editor.

## The core risk this whole codebase is designed around

Two platforms can list what looks like the same bet with different
resolution rules (different cutoff time, different data source, subtly
different criteria). If the bot treats two non-equivalent contracts as
equivalent, it's not hedged — it can lose on both legs instead of
guaranteeing a profit. This isn't a hypothetical: while testing the
general-purpose auto-matcher (see below) with realistic synthetic data,
it took two rounds of testing to catch two real false-positive bugs
(a year digit read as a price threshold; a title-similar but
month-apart event scoring above the match threshold). Treat any new
matching logic with the same suspicion — test it adversarially before
trusting it, not just on the happy path.

## Architecture

- `bot/config.py` — thresholds, fees, and `DRY_RUN` (currently `True`
  — must stay `True` until the person deciding to flip it has reviewed
  real dry-run data over time; don't flip it as part of a coding task
  without them explicitly asking).
- `bot/kalshi_client.py` — read-only Kalshi market data. `get_market()`
  plus `list_markets(series_ticker=...)` (cursor pagination).
- `bot/polymarket_client.py` — read-only Polymarket US market data via the
  `polymarket-us` SDK (no auth for market data). `list_mlb_games()`
  returns enriched `{event, moneyline, bbo}` dicts; `get_moneyline_bbo()`
  for the executor recheck.
- `bot/mlb_teams.py` — canonical MLB team registry. The old assumption
  that "both platforms use the same 3-letter codes, no translation table
  needed" is **wrong**: Kalshi uses `AZ` / `ATH` / `Chicago WS` /
  2-letter `SD`,`SF`,`TB`,`KC` concatenated in tickers with no separator;
  Polymarket US uses `az`/`ath` in slugs plus a structured `team` object
  with an `abbreviation`. `resolve()` maps every observed spelling to one
  code, returns `None` (caller must reject, not guess) when ambiguous.
- `bot/mlb_ingest.py` — ingestion + normalization. Pulls upcoming MLB
  games from Kalshi + Polymarket US and turns each into a canonical
  `NormalizedGame` (two teams, ET date, per-side ref + prices).
  Cross-checks everything (Kalshi ticker date vs rules date; Polymarket US
  event-slug date vs real `startTime`; slug teams vs market-side teams).
  For PM US, `marketSides[].long==true` is the away team, `bbo.longQuote` /
  `shortQuote` are the away / home asks. Emits per-venue lists + `rejects`.
  Does **not** pair venues. `python -m bot.mlb_ingest` for a live summary.
- `bot/mlb_matcher.py` — pairs a Kalshi `NormalizedGame` with the
  Polymarket US one for the same matchup: group by `match_key` (exact
  team pair + exact ET date), then `reject` doubleheader ambiguity /
  team-set mismatch and `flag` missing liquidity, orientation flips,
  resolution-rule drift, and price DISAGREEMENT (home-prob gap >
  `MAX_VENUE_ODDS_DISAGREEMENT`, or any per-team ask gap >
  `MAX_VENUE_ASK_GAP`). A DISAGREEMENT flag is **not a dismissal** — for
  MLB moneylines the rules are verified equivalent, so a sharp gap is
  most likely one book lagging a live move (the actual arb). It's flagged
  because a snapshot can't tell a real lagging quote from a stale one;
  `tradeable()` stays False and `report.py` measures converge-vs-persist.
  Each family's flag-building logic is a standalone function —
  `game_flags()`/`total_flags()`/`spread_flags()`/`f5_winner_flags()`/
  `f5_total_flags()`/`f5_spread_flags()` — that `match_*()` calls once at
  match time, but which can ALSO be called again later on the same two
  records to re-derive flags from whatever their `.sides[...].ask` values
  are *now*. **This split exists because of a real bug found live
  2026-09-11/12**: `bot/live_detector.py` was calling `match_*()` exactly
  ONCE at startup and then just trusting that flags list for the rest of
  a multi-hour run — so a game that matched clean (no flags) but then
  developed a huge live price gap (one quote frozen for over an hour
  while the other drifted) never got flagged, no matter how large or how
  long the gap ran, because nothing ever re-checked it. Caught via a
  first full live game-night run: the single biggest-looking "opportunity"
  of the night (+65.7% edge, `flags: []`) turned out to be exactly this —
  a Kalshi quote stuck at 0.24 for over an hour while Polymarket drifted
  from 0.70 down to 0.24. Fixed by having `bot/live_detector.py`'s
  `recompute()` call the relevant `*_flags()` function fresh every time
  (see the `bot/live_detector.py` architecture bullet below) instead of
  ever trusting a flags list computed before the game started.
- `bot/mlb_resolution.py` — the written record of comparing Kalshi vs
  Polymarket US MLB resolution rules (2026-09, from live rules text +
  PM US Sports FAQ). They match for every normal outcome and both settle
  the cancellation tail at a fair-value estimate (Kalshi "fair price" /
  PM US "last fair market price" — NOT a flat 50-50; that mismatch is why
  we left international Polymarket). Residual divergence: replay window
  (Kalshi ~2 days vs PM US ~2 weeks) and ties (Kalshi ~fair-price vs PM US
  $0.50). Accepted as small tail risk, NOT flagged per game.
  `resolution_mismatch_flags()` flags only rules-text drift.
  `total_resolution_mismatch_flags()` does the same for totals (see below)
  — reviewed against Kalshi's OFFICIAL contract-terms PDFs (not just live
  API text, which for totals/spread doesn't restate the postponement
  clause at all — see that function's docstring for the real limitation
  this creates).
- `bot/arb_scanner.py` — arb math. `check_matched_game()` takes a
  `MatchedGame`, returns the ≤2 cross-venue combos that clear
  `MIN_ARB_EDGE`. Fees via `compute_mlb_fees()` — quadratic taker curves
  `COEF * P * (1-P)`: Kalshi 0.035 (= 0.07 base × MLB's live
  `fee_multiplier` 0.5, unique to MLB), Polymarket US 0.06 (fee schedule
  effective 2026-07-01, taker theta). Verified against published formulas,
  live API, and anchor points. ~2.4¢ per $1 pair at mid-price → need the
  two asks under ~$0.976 to break even. Ignores flags on purpose.
  `check_matched_total()`/`best_total_combo()` are the totals analogue
  (see below) — same `compute_mlb_fees()`, same coefficients (confirmed,
  not assumed: PM US exposes `feeCoefficient: 0.06` directly on total
  market objects, identical to moneyline's; Kalshi's KXMLBTOTAL series
  reports the same `fee_multiplier: 0.5`).
- **Totals (over/under combined runs) — a second MLB market family, added
  2026-09-11, built the same way moneyline was: ingest -> resolution
  review -> matcher -> fee/arb math -> tests, each verified against live
  data before moving on.** Kalshi's `KXMLBTOTAL` series lists a wide LADDER
  of lines per game (e.g. every half-run ~2.5 to ~12.5); Polymarket US
  (`sportsMarketType: "baseball_team_full_game_total"`) lists far fewer
  (usually 2-3, centered near consensus) — so most Kalshi lines have no PM
  counterpart, and the two are the same bet only if team pair, date, AND
  line value all match exactly. `bot/mlb_ingest.py`:
  `TotalSide`/`NormalizedTotal` (line folded directly into `match_key`/
  `game_key` so mismatched lines can never silently pair),
  `normalize_kalshi_total()` (ONE Kalshi market is already a complete
  two-sided over/under instrument — yes_ask/no_ask price Over/Under
  directly, unlike moneyline's two-markets-per-event pairing; team+date
  parsed from `rules_primary`'s "<away> vs <home> professional baseball
  game..." clause, same safe pattern as moneyline, with the line
  cross-checked against the market's own `floor_strike` field),
  `normalize_polymarket_total()` (mirrors moneyline's PM normalizer
  exactly - `long`=Over, `short`=Under - reading the market's structured
  `line` field), `ingest_totals()`. `bot/polymarket_client.py`:
  `TOTAL_TYPE`, `list_mlb_totals()`. `bot/mlb_matcher.py`: `MatchedTotal`,
  `match_totals()` (no home/away-orientation flag - Over/Under isn't
  team-oriented - otherwise the same reject/flag shape as `match_games`).
  Wired into `bot/main.py`'s polling loop (2026-09-11) and into
  `bot/live_detector.py`'s real-time streaming (2026-09-11, see that
  architecture bullet below) - monitor only in both, not executed.
- **Spread (run line) — a THIRD MLB market family, added 2026-09-11, same
  build discipline again (ingest -> resolution review -> matcher -> fee/arb
  math -> tests, each checked against live data).** A run line asks "does
  TEAM win by more than N runs?" - team-specific, unlike totals: "PIT covers
  2.5" and "CHC covers 2.5" are different bets on the same game (a team can
  fail to cover without the other covering either, e.g. PIT wins by 1), so
  the SPECIFIC team is folded into `match_key`/`game_key` alongside line and
  date. Kalshi's `KXMLBSPREAD` ticker suffix names the covering team
  directly (e.g. `...-PIT4`), so no decoding needed there - `rules_primary`
  reads "If Pittsburgh wins by more than 3.5 runs in the...", parsed the
  same safe way as moneyline/totals. **Polymarket US is the one with a real
  gotcha, confirmed live 2026-09-11**: its slug names an "anchor" team plus
  a pos/neg line (`asc-mlb-tex-az-...-pos-2pt5`) that reads BACKWARDS from
  intuition on "pos" markets - a market anchored on team X with a POSITIVE
  line actually settles Yes on the OPPONENT covering, while a NEGATIVE line
  settles Yes on the anchor team itself; confirmed two ways: reading the
  literal settlement `description` text side by side with the slug, and a
  live price sanity check (Kalshi's and Polymarket's "covers" ask prices
  for the same real (team, line) agree to within a cent once decoded
  correctly - they'd look like near-complements, ~0.20 vs ~0.80, if the
  decode were backwards). So the slug's pos/neg + anchor team is NOT trusted
  at all; `normalize_polymarket_spread()` instead parses the literal
  `description` text for which team must cover, then matches that team
  against the market's two physical `marketSides` (by team abbreviation) to
  decide which physical side (long/short) to price as "covers" - not
  assumed to always be the same physical side, since the two observed
  orientations put "covers" on opposite sides. `bot/mlb_ingest.py`:
  `SpreadSide`/`NormalizedSpread`, `normalize_kalshi_spread()`,
  `normalize_polymarket_spread()`, `ingest_spreads()`.
  `bot/polymarket_client.py`: `SPREAD_TYPE`, `list_mlb_spreads()`.
  `bot/mlb_matcher.py`: `MatchedSpread`, `match_spreads()` (no home/away-
  orientation flag - the team is explicit, not inferred - otherwise the same
  reject/flag shape as `match_games`/`match_totals`). `bot/arb_scanner.py`:
  `check_matched_spread()`/`best_spread_combo()`, same `compute_mlb_fees()`,
  same coefficients (PM US exposes `feeCoefficient: 0.06` directly on
  spread market objects too, confirmed live, not inferred; Kalshi's
  KXMLBSPREAD series reports the same `fee_multiplier: 0.5`).
  `bot/mlb_resolution.py`: `spread_resolution_mismatch_flags()`, reviewed
  against Kalshi's OFFICIAL BASEBALLSPREAD contract-terms PDF - confirms the
  SAME 48-hour postponement/fair-price template as moneyline and totals -
  with the same LIMITATION as totals' resolution check (Kalshi's live
  per-market text for spread doesn't restate the postponement clause
  either, only the static PDF does). Pre-game live check (2026-09-11, 59
  matched lines): best net edge +0.55¢, essentially at break-even and below
  `MIN_ARB_EDGE` - consistent with the settled pre-game conclusion, now
  confirmed for a third market type. Wired into `bot/main.py`'s polling
  loop and `bot/live_detector.py`'s real-time streaming (both 2026-09-11,
  monitor only) same as totals - see those architecture bullets.
- **First 5 innings (F5) — a FOURTH MLB market window, added 2026-09-11.**
  Same three shapes as the full game (winner / spread / total), scoped to
  just the first 5 innings — a common real-world bet since it removes
  bullpen variance. Confirmed live: F5's own Kalshi series
  (`KXMLBF5`/`KXMLBF5SPREAD`/`KXMLBF5TOTAL`) each report a `contract_url`
  pointing at the IDENTICAL BASEBALLGAMEWIN/SPREAD/TOTALS PDFs already
  reviewed for the full game — same 48h/fair-price template, no new
  resolution-risk category. One pleasant difference: Kalshi's live
  `rules_secondary` for F5 spread/total DOES restate the postponement
  clause (unlike the full-game versions, whose `rules_secondary` is just
  the generic disclaimer — see the totals architecture bullet's
  LIMITATION note), so `f5_total_resolution_mismatch_flags()`/
  `f5_spread_resolution_mismatch_flags()` can verify live postponement-
  policy drift too, not just payout phrasing.
  **F5 winner is the one genuinely new shape**: unlike the full game
  (always resolved — extra innings if needed), the first 5 innings can end
  TIED, so both venues model it as THREE independent two-sided
  propositions per game — "does AWAY lead after 5?", "does HOME lead
  after 5?", "is it tied after 5?" — not two. Confirmed live: Kalshi lists
  three tickers per `KXMLBF5` event (team suffixes plus `-TIE`); Polymarket
  US lists three markets per event (slugs suffixed `-f5-<team>` and
  `-f5-draw`). A team's market resolves NO on a tie on BOTH venues
  (confirmed by reading the literal text), so a cross-venue arb never
  needs to touch the tie market — it's just also independently listed.
  `bot/mlb_ingest.py`: `NormalizedF5Winner` (`outcome`: a canonical team
  code, or the literal string `TIE`), `NormalizedF5Total`,
  `NormalizedF5Spread` (with its own `cover_is_long` — same pos/neg
  backwards-reading gotcha as full-game spread, decoded the identical way
  from the literal `description` text), `normalize_kalshi_f5_winner()` /
  `normalize_polymarket_f5_winner()` / `..._f5_total()` / `..._f5_spread()`,
  `ingest_f5_winners()` / `ingest_f5_totals()` / `ingest_f5_spreads()`.
  **Found and fixed a real bug while building this**: `_KALSHI_EVENT_RE`
  (used to cross-check a Kalshi ticker's embedded date) required the
  series-suffix to be letters-only (`[A-Z]+`), so it silently failed to
  match `KXMLBF5-...` tickers (the "5" in "F5" is a digit) — the
  ticker-date cross-check was quietly never firing for F5 at all, with no
  error. Fixed by widening to `[A-Z0-9]+`; re-verified live that moneyline/
  totals/spread ingestion counts were unaffected. Caught by a failing
  adversarial test (`test_kalshi_f5_winner_rejects_ticker_date_mismatch`
  expected a reject and got none), not by inspection — exactly the kind of
  silent gap CLAUDE.md's core-risk section warns about.
  `bot/polymarket_client.py`: `F5_WINNER_TYPE`/`F5_SPREAD_TYPE`/
  `F5_TOTAL_TYPE`, `list_mlb_f5_winners()`/`list_mlb_f5_totals()`/
  `list_mlb_f5_spreads()`. `bot/mlb_matcher.py`: `MatchedF5Winner`
  (match_key includes the SPECIFIC outcome, so "AWAY leads" and "tied" can
  never collide even though they share a team pair and date) /
  `MatchedF5Total` / `MatchedF5Spread`, `match_f5_winners()` /
  `match_f5_totals()` / `match_f5_spreads()` (same reject/flag shape as
  the full-game versions). `bot/arb_scanner.py`:
  `check_matched_f5_winner()`/`best_f5_winner_combo()` (legs are the
  outcome's `yes`/`no` sides) and the total/spread analogues — same
  `compute_mlb_fees()`, same coefficients (Kalshi's three F5 series report
  the same `fee_multiplier: 0.5`; Polymarket US's F5 market objects expose
  `feeCoefficient: 0.06` directly, confirmed live for all three, not
  assumed). `bot/mlb_resolution.py`: `f5_winner_resolution_mismatch_flags()`
  (branches on outcome — TIE vs a team — since the expected wording
  genuinely differs) / `f5_total_resolution_mismatch_flags()` /
  `f5_spread_resolution_mismatch_flags()`. Pre-game live check
  (2026-09-11/12): moneyline -1.1¢, total -0.3¢, spread +3.5¢ (flagged
  DISAGREEMENT, not clean), F5 winner -1.1¢, F5 total -0.2¢, F5 spread
  +4.6¢ (also flagged DISAGREEMENT) — consistent with the established
  pattern: apparent edges are venue-disagreement flags pending
  convergence, not clean executable arbs. Wired into `bot/main.py`'s
  polling loop AND `bot/live_detector.py`'s real-time streaming
  (2026-09-11) — monitor only in both, same as totals/spread (see those
  architecture bullets). 323 tests.
- **Team total (one team's own runs) and extra innings — a fifth and
  sixth MLB market, added 2026-09-12.** Team total uses Kalshi's generic
  `BASEBALLENTITYSTAT` rulebook (the SAME one covers player props, which
  stay entirely out of scope — only the team-level "TEAM scores N+ runs"
  strike is used here); extra innings uses `MLBEXTRAINNINGS`. Both
  confirmed via the official contract-terms PDFs to use the same 48h
  postponement/fair-price template as everything else — no new
  resolution-risk category. Both are SIMPLER than spread: Polymarket US's
  `long` side is fixed as the Yes outcome for both (confirmed live — both
  physical marketSides carry the same team tag, not a complementary
  team-vs-team pair), so neither needs a `cover_is_long`-style decode.
  Extra innings is the simplest shape anywhere in this file — one plain
  yes/no proposition per game, no team or line dimension at all.
  **One genuine, confirmed-live surprise**: Polymarket US's postponement
  clause for extra innings says "within two days", not the "within two
  weeks" every other PM market family here uses — checked across every
  open extras market, 100% consistent, not a one-off. This actually
  *reduces* the known tail risk for this one market (PM now matches
  Kalshi's ~48h window instead of diverging to ~2 weeks); the resolution
  check's expected template reflects that instead of assuming the usual
  phrase. `bot/mlb_ingest.py`: `NormalizedTeamTotal`/`NormalizedExtras`,
  `normalize_kalshi_team_total()`/`normalize_polymarket_team_total()`/
  `normalize_kalshi_extras()`/`normalize_polymarket_extras()`,
  `ingest_team_totals()`/`ingest_extras()`. `bot/polymarket_client.py`:
  `TEAM_TOTAL_TYPE`/`EXTRAS_TYPE`, `list_mlb_team_totals()`/
  `list_mlb_extras()`. `bot/mlb_matcher.py`: `MatchedTeamTotal`
  (match_key folds in the SPECIFIC team, same reasoning as spread) /
  `MatchedExtras` (match_key is just date + sorted team pair — no team or
  line to fold in), `match_team_totals()`/`match_extras()`, plus their
  `team_total_flags()`/`extras_flags()` re-callable functions (same
  pattern as `game_flags()` — see that bullet's note on why these are
  standalone, not inlined). `bot/arb_scanner.py`:
  `check_matched_team_total()`/`best_team_total_combo()` and the extras
  analogues — same `compute_mlb_fees()`, same coefficients (confirmed
  live: both market types expose `feeCoefficient: 0.06` directly, and
  their Kalshi series report the same `fee_multiplier: 0.5`).
  `bot/mlb_resolution.py`: `team_total_resolution_mismatch_flags()` /
  `extras_resolution_mismatch_flags()`. 367 tests. Live pre-game check
  found real matches on both (149 team totals, 30 extras) with zero
  ingest rejects on either side. **NOT yet wired into `bot/main.py`'s
  polling loop or `bot/live_detector.py`'s streaming** — same next step
  every other family went through: prove this layer live first (done),
  then wire in.
- **College football (CFB) — a SECOND SPORT, added 2026-09-12.** Michael:
  "lets do college football and set all these up" (after "expand to more
  market in mlb then branch out to nfl" — CFB was substituted for the
  planned NFL branch-out; the project's real gate is proving in-game
  edge, which building more markets doesn't satisfy — noted, not
  blocking). Built the same disciplined way as every MLB addition:
  research live data first, then ingest -> resolution review -> matcher
  -> fee/arb math -> tests, each layer checked against live data before
  the next. Five market families confirmed live to map directly onto
  five of MLB's: `KXNCAAFGAME`/`football_team_full_game_winner`
  (moneyline), `KXNCAAFSPREAD`/`football_team_full_game_spread`,
  `KXNCAAFTOTAL`/`football_team_full_game_total`,
  `KXNCAAFTEAMTOTAL`/`football_team_points_full_game_total`, and
  `KXNCAAFOT`/`football_game_overtime` (the "does it go past
  regulation" analogue of MLB's extra innings). Polymarket US's CFB
  series id is 225 ("College Football 2026").
  **New team-name problem, solved differently from MLB on purpose**:
  CFB has 260+ Division I schools across the two venues, vs MLB's 30 —
  hand-typing a roster (`bot/mlb_teams.py`'s approach) at that scale is
  exactly the kind of guessing CLAUDE.md's core-risk section warns
  against (a typo nobody double-checks). `bot/cfb_teams.py` instead
  normalizes both venues' text the same way and applies ONE verified
  rule (Kalshi abbreviates "State" to "St." in its rules text; Polymarket
  US's `team.safeName` always spells it out) plus a SMALL alias table for
  the dozen genuine irregulars — every one of which was found
  empirically, not guessed: 264 unique Kalshi team names and 283 unique
  Polymarket US names were cross-referenced live 2026-09-12, and after
  the St./State rule only 6 Kalshi names still failed to resolve; each
  got one alias after checking Polymarket US's own name list for the
  obvious match (e.g. "NC St." -> "North Carolina State", "Nicholls St."
  -> bare "Nicholls" — an EXCEPTION to the St./State rule, not an
  instance of it). `resolve()` never guesses: two spellings that don't
  reduce to the same key are just left as different keys, which safely
  fails the match rather than risking a false one — the same safety
  property as MLB's closed roster, achieved a different way because the
  scale demanded it.
  **A second bridging problem this uncovered, found by testing the
  cross-venue match_key, not by inspection**: Polymarket US's `total`,
  `team_total`, and `overtime` markets have NO team-tagged physical
  side to read a school name off (total/overtime are Over/Under or
  Yes/No; team_total's two sides both carry the SAME team, not a
  complementary away/home pair) — so away/home for those three families
  can't come from `marketSide.team.safeName` the way moneyline/spread
  get it. The first version tried resolving the slug's raw abbreviation
  text ("wag", "jmad") straight through `cfb_teams`, which returned a
  string but the WRONG one (an abbreviation is not a school name, so it
  normalizes to itself, not to the real team) — an adversarial test
  asserting the Kalshi and Polymarket US `match_key`s agree caught this
  immediately (they never did), before it reached live wiring. Fixed by
  `_event_team_names()`, which bridges the slug's abbreviations to school
  names via the EVENT's own `teams` list — confirmed live to always carry
  both `abbreviation` and `safeName` for both teams — instead of via
  `cfb_teams` at all for this specific lookup.
  **A third real bug, also caught by running the finished code against
  live data, not by inspection**: `normalize_polymarket_spread()`
  initially decoded the covering team's mascot (see below) by reading
  each physical marketSide's own `description` field — correct for the
  WINNER market (where that field IS the mascot, "Demon Deacons"), but
  wrong for SPREAD, where that same field is actually the SIGNED LINE
  ("+7.50"/"-7.50"); the real mascot lives at `team.name` instead. Live
  ingestion of the real KXNCAAFSPREAD/PM spread markets came back with
  100% of Polymarket US spreads rejected ("covering team matches neither
  physical side") before this was caught and fixed — a clean illustration
  of why a smoke test that only counts ingested records per venue isn't
  enough; the adversarial check has to be "do the two venues' match_keys
  actually agree", which the ingest-only smoke test doesn't exercise at
  all (it normalizes each venue independently). **A fourth real bug, found
  immediately after re-running that same live check**: even after fixing
  bug #3, ~15% of real spread markets (353 of 2,302) still failed with the
  same reject shape — reading the actual raw market confirmed the
  covering team in the description ISN'T reliably a mascot at all: a real
  live Old Dominion vs Virginia Tech market said "Virginia Tech wins by
  more than 18.5" — the SCHOOL NAME, not "Hokies" — with no discoverable
  pattern for which games use which convention. `normalize_polymarket_
  spread()` now tries a mascot self-match first, then falls back to
  resolving the text as a school name via `cfb_teams` and comparing
  against the already-resolved away/home; live-reverified clean at 1,281
  matched spreads, 0 non-benign ingest rejects, 2 benign doubleheader-
  shaped match-rejects (2 Polymarket US markets sharing one Kalshi key —
  correctly refused to guess which is which, not auto-matched).
  **Genuinely new shape**: `KXNCAAFOT` is a LADDER (>=1, >=2, ... >=6
  overtime periods), not a single yes/no like MLB's `KXMLBEXTRAS` —
  confirmed live by reading the actual ticker suffixes, not assumed from
  the extras precedent. Polymarket US only ever lists ONE overtime market
  per game (line 0.5, "any OT at all"), so only Kalshi's ">= 1" market
  can find a Polymarket US counterpart; canonicalized the same way MLB
  team totals convert "N+" to "N - 0.5" so the two venues' lines compare
  directly, and the other ladder rungs are simply left unmatched, same as
  a totals ladder.
  **Confirmed description-text convention split, not assumed uniform**:
  Polymarket US's settlement `description` names the team by MASCOT
  ("Boilermakers") for winner/spread/total, but by SCHOOL NAME ("Purdue")
  for team_total/overtime — verified by reading the literal text for all
  five families live. Where a mascot appears it's decoded by matching
  against the SAME market's own physical side (self-consistency, never
  routed through `cfb_teams`); where a school name appears it resolves
  normally.
  **Resolution rules — BETTER data than MLB had**: all FIVE Kalshi CFB
  series restate the 48-hour postponement -> fair-price template live in
  `rules_secondary`, with IDENTICAL wording across all five (MLB only had
  that live restatement for some families — see the totals/spread
  LIMITATION note above). `bot/cfb_resolution.py`'s live drift check can
  therefore verify the postponement policy itself for every CFB family,
  not just payout phrasing. **Same "two days, not two weeks" surprise as
  MLB's extra innings, confirmed live again, not assumed from that
  precedent**: Polymarket US's overtime market gives itself only ~2 days
  to reschedule a postponed game before falling back to fair-price
  settlement, vs ~2 weeks for every other CFB family. Also confirmed:
  Polymarket US phrases "last fair market price" with a space for
  winner/spread/total, but hyphenated ("last-fair-market-price") for
  team_total/overtime — one regex accepts both rather than assuming
  either.
  **Fees**: Kalshi's five `KXNCAAF*` series all report `fee_multiplier: 1`
  (confirmed live via `/series/<ticker>`) — MLB's 0.5 discount is
  MLB-specific, so CFB pays the full 0.07 base rate, double MLB's
  per-contract fee (`KALSHI_CFB_FEE_COEF`). Polymarket US's CFB market
  objects all expose `feeCoefficient: 0.06` directly, confirmed live for
  all five families — identical to MLB's. `bot/arb_scanner.py`'s CFB
  functions are named with a `cfb_` prefix (`compute_cfb_fees()`,
  `check_matched_cfb_game()`, `best_cfb_combo()`, and the total/spread/
  team_total/overtime analogues) since they live in the same module as
  MLB's.
  Files: `bot/cfb_teams.py` (name resolver), `bot/cfb_ingest.py`
  (`NormalizedGame`/`NormalizedTotal`/`NormalizedSpread`/
  `NormalizedTeamTotal`/`NormalizedOvertime`, the `normalize_kalshi_*`/
  `normalize_polymarket_*`/`ingest_*` functions for all five families),
  `bot/cfb_matcher.py` (`MatchedGame`/`MatchedTotal`/`MatchedSpread`/
  `MatchedTeamTotal`/`MatchedOvertime`, `match_*()` + the re-callable
  `*_flags()` functions — same stale-flags-safe pattern as MLB's, ready
  for a future live_detector-style wiring), `bot/cfb_resolution.py`
  (`resolution_mismatch_flags()` + the total/spread/team_total/overtime
  analogues). `bot/polymarket_client.py`: `CFB_MONEYLINE_TYPE`/
  `CFB_SPREAD_TYPE`/`CFB_TOTAL_TYPE`/`CFB_TEAM_TOTAL_TYPE`/
  `CFB_OVERTIME_TYPE`, `list_cfb_games()`/`list_cfb_spreads()`/
  `list_cfb_totals()`/`list_cfb_team_totals()`/`list_cfb_overtimes()`.
  439 tests (72 new). Live-verified end to end 2026-09-12 (real games,
  not fixtures): 301 Kalshi + 117 Polymarket US moneylines (4 benign
  rejects, all already-started games); 1882 Kalshi + 1858 Polymarket US
  totals matching to 674 real cross-venue pairs, 0 match-rejects; 2201
  Kalshi + 3536 Polymarket US spreads matching to 1,281 pairs after the
  fourth bug fix above, 0 non-benign rejects; 1225 Kalshi + 667
  Polymarket US team totals matching to 167 pairs; 79 Kalshi + 68
  Polymarket US overtime markets matching to 52 pairs.
  **Wired into `bot/main.py`'s polling loop AND `bot/live_detector.py`'s
  real-time streaming, 2026-09-13** (Michael: "lets now do the nfl and
  finish up cfb") — monitor only, same reasoning as every MLB family past
  moneyline (bot/executor.py only knows how to recheck/send MLB moneyline
  legs). `bot/main.py`: `_poll_cfb_games`/`_poll_cfb_totals`/
  `_poll_cfb_spreads`/`_poll_cfb_team_totals`/`_poll_cfb_overtimes` and
  their `_process_matched_cfb_*` twins, reusing the EXISTING `_snapshot_
  game`/`_snapshot_total`/`_snapshot_spread`/`_snapshot_f5_winner` helpers
  unchanged (cfb_ingest.py's Normalized* records carry the identical
  `.sides` shapes those already expect - team_total/overtime both reuse
  the yes/no-shaped `_snapshot_f5_winner`). `bot/db.py`: five new SEPARATE
  tables (`cfb_game_evals`/`cfb_total_evals`/`cfb_spread_evals`/
  `cfb_team_total_evals`/`cfb_overtime_evals`) and their `log_cfb_*_eval`
  functions, same one-table-per-family reasoning as every MLB addition.
  `bot/live_detector.py`: `LiveCfbGame`/`LiveCfbTotal`/`LiveCfbSpread`/
  `LiveCfbTeamTotal`/`LiveCfbOvertime` (plus their `build_live_cfb_*`
  helpers) join the SAME shared dispatch maps and ONE pair of WebSocket
  connections as the six MLB families - now eleven market families on one
  pair of sockets, not eleven. Each new class already resets Kalshi
  `.ask_size` to `None` at construction and calls its matching `cfb_
  matcher.*_flags()` function fresh in `recompute()` - both bugfixes from
  the MLB stale-size/stale-flags incidents were built in from the start
  here, not retrofitted. Live smoke-tested end-to-end 2026-09-13 (one real
  `bot.main` cycle: all five CFB families polled with zero crashes, all
  five correctly returned 0 Polymarket US matches at ~1:40am — the
  already-known "Polymarket US CFB markets populate later than Kalshi's"
  off-hours pattern, not a bug; the MLB families' `_ingest_all()` dispatch
  (261 real objects, 301 Kalshi tickers, 261 Polymarket US slugs, zero
  collisions) was verified the same way at the same off-hours moment).
  Confirming CFB's `Live*` objects actually populate `_ingest_all()`'s
  dispatch maps at real size needed a live CFB game - confirmed
  2026-09-13 while smoke-testing the NFL 1st Half/period wiring below
  (see that bullet): a same-day `_ingest_all()` run returned nonzero
  counts for every CFB class (`LiveCfbGame` 1, `LiveCfbTotal` 9,
  `LiveCfbSpread` 26, `LiveCfbTeamTotal` 3, `LiveCfbOvertime` 1) - the
  dispatch wiring genuinely works at real size, not just in theory.
  14 new wiring tests in `test_live_detector_cfb.py` covering each
  `LiveCfb*` class's own `update_kalshi`/`update_polymarket` (including
  spread's `cover_is_long` decode in both orientations) - the shared
  window/stale-size/stale-flags state machine itself is already covered
  exhaustively by test_live_detector.py's MLB tests and isn't re-derived.
  456 tests. No arb-edge conclusion drawn for CFB yet - that needs an
  actual live game night (next slate: Thu Sep 17 / Sat Sep 19 2026), same
  as MLB's own staged discipline.
- **NFL — a THIRD SPORT, ingest/match/resolution/arb-math layer DONE
  (2026-09-13).** Michael: "lets now do the nfl and finish up cfb" (the
  CFB half wired that same day - see the CFB bullet above; this is the
  NFL half). Built the same disciplined way as CFB: research live data
  first, then ingest -> resolution review -> matcher -> fee/arb math ->
  tests, each layer checked against live data before the next, at the
  same 5-family shape as CFB (`KXNFLGAME`/`KXNFLSPREAD`/`KXNFLTOTAL`/
  `KXNFLTEAMTOTAL`/`KXNFLOT`, Polymarket US series id 2 — confirmed live
  to be the one with real current games, NOT the id-76 "NFL 2026" series
  the MLB/CFB naming pattern would suggest). Landed cleanly at the
  ingest/match layer: all five families matched real live games with
  ZERO bugs needed on the first full pass (unlike CFB's two spread bugs)
  - a sign the accumulated pattern knowledge from MLB/CFB is paying off,
  not that NFL turned out to be simpler. One real bug WAS found one layer
  up, the day after, once this was wired into `bot/main.py` and actually
  run (see the wiring bullet's note below) - the resolution-drift check
  itself, not ingest/matching. Several other genuinely NEW wrinkles were
  found and had to be handled correctly at the ingest/match layer itself:
  - **A team-name problem CFB's design didn't have**: Kalshi's rules text
    uses TWO different naming conventions in ONE sentence - "If New York
    G wins the NY Giants vs LA Rams Pro Football game..." (bare city +
    disambiguating letter for the "yes" team, "<code> <Mascot>" for the
    vs-clause). The bare-city form turned out to be identical to
    Polymarket US's own `team.safeName`. Unlike CFB's normalize-with-
    exceptions design (260+ schools made a table impractical),
    `bot/nfl_teams.py` is a full hand-typed 32-team roster in
    `mlb_teams.py`'s style (32 is small and stable enough) whose alias
    set covers all three conventions. First draft tried a simpler
    "mascots are all unique league-wide, just match the mascot" design
    and it broke immediately on real data (the bare-city form has no
    mascot to match at all) - rewritten before it ever reached a test
    file, a case where checking live data first caught a bad design
    before it cost anything.
  - **A genuinely new resolution wrinkle neither MLB nor CFB has**: an
    NFL regular-season game CAN end in a tie. Confirmed live: BOTH venues
    settle it identically (moneyline pays $0.50 to each side) - the arb
    math is unaffected (0.50 + 0.50 = 1.00, same as a normal win/loss),
    so only `bot/nfl_resolution.py`'s template check needed a new clause
    to verify the tie-handling text hasn't drifted.
  - **Wording variance found live, not assumed**: Kalshi's moneyline
    rules_primary sometimes says "Pro Football game", sometimes
    "professional football game" for the same series - both accepted.
    Total's Kalshi wording ("If Detroit and Buffalo collectively score...")
    differs from CFB's generic "If the teams collectively score...".
    Overtime's wording differs even more, and the SHAPE itself is
    simpler: `KXNFLOT` is a SINGLE yes/no proposition (ticker suffix
    always "-Y", no floor_strike/strike_type) - confirmed live, matching
    MLB's `KXMLBEXTRAS` shape, NOT CFB's `KXNCAAFOT` ladder. `Normalized
    Overtime`/`MatchedOvertime` here have no `line` field at all.
  - **Better resolution alignment than MLB/CFB**: every NFL family uses
    "within two days" / "48 hours" on BOTH venues - confirmed for all
    five families, not just moneyline - unlike MLB/CFB's usual 2-day-vs-
    2-week divergence (CFB only had this alignment for its one overtime
    exception; NFL has it everywhere).
  - **A known, accepted limitation, not a bug**: Kalshi's total-market
    vs-clause sometimes drops the disambiguating letter for the two
    ambiguous cities ("Dallas vs New York" instead of "...New York G")
    even though the SAME real game's spread/team_total markets keep it.
    A bare "New York"/"Los Angeles" is genuinely ambiguous (Giants/Jets,
    Rams/Chargers) and correctly fails to resolve - that total market is
    rejected, not guessed, which is the safe outcome.
  - Spread has the identical pos/neg-reads-backwards gotcha as MLB/CFB,
    confirmed live again, but the decode is simpler: Polymarket US names
    the covering team by FULL "City Mascot" name consistently across
    every family (unlike CFB's mixed mascot/school-name split), so it
    resolves directly via `nfl_teams.resolve()` with no same-market
    self-match trick needed.
  Files: `bot/nfl_teams.py`, `bot/nfl_ingest.py`, `bot/nfl_matcher.py`,
  `bot/nfl_resolution.py`, plus the `list_nfl_*` functions in
  `bot/polymarket_client.py` and `compute_nfl_fees()`/`check_matched_nfl_
  *()`/`best_nfl_*_combo()` in `bot/arb_scanner.py`. 526 tests (70 new).
  Live-verified 2026-09-13: moneyline 30 Kalshi + 14 Polymarket US -> 14
  matched, 0 rejects; total 228+433 -> 148 matched; spread 379+504 -> 346
  matched; team total 383+382 -> 105 matched; overtime 15+14 -> 14
  matched - 627 real matched markets total, zero non-benign rejects
  anywhere.
  **Wired into `bot/main.py`'s polling loop AND `bot/live_detector.py`'s
  real-time streaming the same day** (Michael: "lets build the next
  step", immediately following the ingest/match/math build above) —
  monitor only, same reasoning as CFB and every MLB family past
  moneyline. `bot/main.py`: `_poll_nfl_*` / `_process_matched_nfl_*`,
  reusing the same existing `_snapshot_*` helpers CFB already proved
  work unchanged for this shape. `bot/db.py`: five new SEPARATE tables
  (`nfl_*_evals`) - `nfl_overtime_evals` has NO `line` column, unlike
  `cfb_overtime_evals`, matching `NormalizedOvertime`'s NFL-specific
  shape. `bot/live_detector.py`: `LiveNflGame`/`LiveNflTotal`/
  `LiveNflSpread`/`LiveNflTeamTotal`/`LiveNflOvertime` join the SAME
  shared dispatch maps and one pair of WebSocket connections as MLB/CFB —
  sixteen market families on one pair of sockets now, not sixteen.
  Live smoke-tested end-to-end (one real `bot.main` cycle across all
  sixteen families, zero crashes; `_ingest_all()` dispatch checked for
  Kalshi-ticker/Polymarket-slug collisions across all three sports). 15
  new wiring tests in `test_live_detector_nfl.py`, same pattern as
  `test_live_detector_cfb.py` - including a test asserting `MatchedOvertime`
  genuinely has no `line` attribute, so a future accidental copy-paste
  from CFB's ladder-shaped overtime would fail loudly instead of silently
  carrying a meaningless field.
  **A REAL BUG this live smoke test caught, immediately, that no unit
  test had**: `bot/nfl_resolution.py`'s `total_resolution_mismatch_flags`/
  `spread_resolution_mismatch_flags`/`team_total_resolution_mismatch_
  flags` wrongly expected the 48h postponement clause in Kalshi's live
  text - directly contradicting that same file's OWN documented finding
  (confirmed live the day before while building NFL) that only
  `KXNFLGAME`/`KXNFLOT` restate that clause; total/spread/team_total
  never have. Running `bot.main` for real against live NFL markets
  produced a resolution-drift "FLAGGED" warning on every single matched
  NFL total/spread/team_total - not a handful, ALL of them, since the
  expected text can never be there. The unit tests never caught this
  because their hand-built fixtures used a placeholder `rules_primary`
  ("x") and only exercised `rules_secondary` (which the tests DID
  populate with the postpone clause, matching the wrong expectation
  instead of catching it). Fixed by checking rules_primary's PAYOUT
  PHRASING instead for those three families - exactly the pattern
  `mlb_resolution.py`'s own totals/spread already use for the identical
  "doesn't restate live" limitation - and rewriting the three tests to
  use real `rules_primary` text so a regression would be caught again.
  Re-verified live after the fix - and found a SECOND bug the same way,
  immediately: `KXNFLGAME`'s own postponement clause has TWO live
  wordings, confirmed by reading the real text - "resolve to a fair
  price" for some games, "resolve to a fair MARKET price" for others
  (the closer/live ones), the same games that also use the "professional
  football" + bare-city wording variant found earlier at the ingest
  layer. Only the first was expected, so every live NFL moneyline was
  ALSO getting flagged "drifted" even after fixing bug #1. Fixed to
  accept both. A comprehensive re-check after both fixes - every open
  Kalshi market in all five families, not a spot check - came back
  0/30 game, 0/228 total, 0/379 spread, 0/383 team total, 0/15 overtime
  flagged. 543 tests total. No arb-edge conclusion drawn for NFL yet -
  same staged discipline as CFB and MLB: an actual live game night is
  what settles that, not the wiring itself. Lesson worth remembering,
  twice over in one sitting: a module's own inline documentation of a
  live-data finding can still drift out of sync with its actual regex,
  and fixing the first bug a spot-check reveals doesn't mean a second
  one isn't hiding right behind it - only a genuinely comprehensive
  live re-check (every market, not a sample) earns the "fixed" claim.
- **NFL 1st Half — a fourth NFL market WINDOW, added 2026-09-13** (Michael:
  "can you expand nfl to more markets"). The NFL analogue of MLB's F5:
  removes 2nd-half strategy/garbage-time variance from the bet. Researched
  live BEFORE building anything, the same discipline as every other
  addition here, and it paid off immediately - the naive design (mirror
  full-game's combined total) would have been wrong. Confirmed live:
  Kalshi lists SIX 1st-half-scoped series (`KXNFL1H`/`KXNFL1HSPREAD`/
  `KXNFL1HTOTAL`/`KXNFL1HTEAMTOTAL`, plus 1H fulltime/TD props kept out of
  scope) but Polymarket US only has THREE matching types -
  `football_team_first_half_winner`/`_spread`/`_total` - and there is
  **no Polymarket US counterpart to Kalshi's combined KXNFL1HTOTAL at
  all**. The real trap, caught by reading actual market objects before
  writing any decode logic, not assumed from the full-game naming
  pattern: `football_team_first_half_total` LOOKS like it should mean
  "combined game total" by analogy with full-game's
  `football_team_full_game_total` (which genuinely is the combined
  total), but confirmed live it is actually TEAM-scoped - every real
  market under that type carries exactly one team, never a combined
  figure. Full-game's naming convention ("_total"=combined,
  "_points_..._total"=team) flips for 1st half ("_total"=team, no
  combined type exists at all). So only Kalshi's KXNFL1HTEAMTOTAL pairs
  with this Polymarket US type; KXNFL1HTOTAL is deliberately left
  unmatched, not a gap to fix later. Also confirmed live and deliberately
  NOT built: quarter-scoped series (`KXNFL1Q`/`KXNFL2Q`/`KXNFL3Q`/
  `KXNFL4Q` and their spread/total analogues) and 2nd half - Polymarket US
  does list `football_team_second_half_*` and per-quarter winner/spread
  types, but 1st half alone already mirrors F5's proven role; quarters/2nd
  half are candidates for a future pass, not silently skipped by mistake.
  **1st half winner is a THREE-outcome proposition per game (away/home/
  tie)**, confirmed live the same way MLB's F5 winner is (a half ties far
  more often than a full game does) - Kalshi lists three tickers per
  event (team suffixes plus `-TIE`, e.g. `KXNFL1H-26SEP14DENKC-KC` /
  `...-TIE`), Polymarket US lists three markets per event (slugs suffixed
  `-winner-1h-<team>` and `-winner-1h-draw`). Unlike MLB's F5 winner,
  whose Polymarket US description names the specific outcome per market,
  **NFL's 1st-half winner description is generic and byte-identical
  across all three sibling markets** (confirmed live) - it describes the
  whole 3-way group, not which specific outcome this one market is about.
  So `normalize_polymarket_first_half_winner()` gets the outcome from the
  slug suffix, cross-checked against the physical marketSide's own team
  tag (both team-outcome markets carry that team on BOTH sides; the draw
  market carries no team tag on either side, confirmed live) - never
  trusted from the description alone, which can't distinguish the three
  siblings. Spread and team total mirror the full-game families with "1st
  half of the"/"in the first half" inserted into the wording - confirmed
  live, not assumed identical (team total's Kalshi wording differs
  slightly: "in the 1st half of the", spread: "in the 1st half of the").
  Spread has the same pos/neg-reads-backwards gotcha as every other
  spread family here, confirmed live again on a real 1st-half market
  (decodes the same way, not a new variant).
  **Resolution**: confirmed live that NONE of the three families restate
  the 48h postponement clause in Kalshi's `rules_secondary` (same
  LIMITATION as full-game spread/total/team_total - see that bullet's
  note on why this matters) - all three check `rules_primary` payout
  phrasing instead, the same pattern that had to be learned the hard way
  for full-game NFL. Unlike MLB's F5 winner, 1st-half winner does NOT
  need outcome-based branching in the resolution check: confirmed live
  that Kalshi's `rules_secondary` is byte-identical across a team-outcome
  market and the tie market in the same event (checked directly, not
  assumed), and Polymarket US's description is likewise shared across
  all three siblings - so `first_half_winner_resolution_mismatch_flags()`
  uses ONE shared expected-text set for every outcome, simpler than F5
  winner's team/tie split. Fees: confirmed live, not assumed -
  `KXNFL1H`/`KXNFL1HSPREAD`/`KXNFL1HTEAMTOTAL` all report the same
  `fee_multiplier: 1` as every other NFL series, and Polymarket US's
  1st-half market objects all expose `feeCoefficient: 0.06`, identical to
  every other NFL family - `compute_nfl_fees()` applies unchanged, no new
  fee function needed.
  Files: `bot/nfl_ingest.py` (`NormalizedFirstHalfWinner`/
  `FirstHalfWinnersIngestResult`, `NormalizedFirstHalfSpread`/
  `FirstHalfSpreadsIngestResult`, `NormalizedFirstHalfTeamTotal`/
  `FirstHalfTeamTotalsIngestResult` - each its own dataclass and
  match_key namespace, never shared with the full-game classes, same
  precedent as MLB's F5 additions; `FIRST_HALF_TIE` constant;
  `normalize_kalshi_first_half_winner()`/`normalize_polymarket_first_half_
  winner()`/`..._spread()`/`..._team_total()`,
  `ingest_first_half_winners()`/`ingest_first_half_spreads()`/
  `ingest_first_half_team_totals()`). `bot/polymarket_client.py`:
  `NFL_1H_WINNER_TYPE`/`NFL_1H_SPREAD_TYPE`/`NFL_1H_TEAM_TOTAL_TYPE`,
  `list_nfl_first_half_winners()`/`_spreads()`/`_team_totals()`.
  `bot/config.py`: `KALSHI_NFL_1H_WINNER_SERIES_TICKER`/
  `_SPREAD_SERIES_TICKER`/`_TEAM_TOTAL_SERIES_TICKER`. `bot/nfl_matcher.py`:
  `MatchedFirstHalfWinner`/`MatchedFirstHalfSpread`/
  `MatchedFirstHalfTeamTotal`, `match_first_half_winners()`/`_spreads()`/
  `_team_totals()`, plus their `first_half_winner_flags()`/
  `first_half_spread_flags()`/`first_half_team_total_flags()`
  re-callable functions (same stale-flags-safe pattern as every other
  family here). `bot/nfl_resolution.py`:
  `first_half_winner_resolution_mismatch_flags()`/`_spread_...()`/
  `_team_total_...()`. `bot/arb_scanner.py`:
  `check_matched_nfl_first_half_winner()`/`best_nfl_first_half_winner_
  combo()` and the spread/team_total analogues, same `compute_nfl_fees()`.
  59 new tests (602 total) across `test_nfl_ingest.py` (cross-venue
  match_key agreement for all three, the team/tie collision-never-matches
  case, the draw-slug-with-team-tag and team-slug-disagrees-with-side-tag
  adversarial rejects, both spread orientations), `test_nfl_matcher.py`,
  `test_nfl_resolution.py` (template-silent for team AND tie outcomes,
  drift detection, the two-week-window-is-drift case), and
  `test_arb_scanner_nfl.py`. Live-verified 2026-09-13 (real Sunday NFL
  slate, mid-game): winner 18+18 -> 18 matched; spread 99+200 -> 99
  matched; team total 409+109 -> 65 matched; zero non-benign rejects
  anywhere (every reject was a market already past its 1st-half cutoff -
  correctly rejected, not guessed). Wired into `bot/main.py`'s polling
  loop the same day (`_poll_nfl_first_half_winners`/`_spreads`/
  `_team_totals`, reusing the existing `_snapshot_f5_winner`/
  `_snapshot_spread` helpers unchanged - winner and team total reuse the
  yes/no-shaped `_snapshot_f5_winner`, same as CFB/NFL team_total and
  overtime already do) and `bot/db.py` (three new SEPARATE tables -
  `nfl_first_half_winner_evals`/`_spread_evals`/`_team_total_evals` -
  same one-table-per-family reasoning as every market addition here).
  Smoke-tested end to end against the live mid-game slate: a full
  `poll_once()` cycle covering all three new families completed with
  zero crashes and zero tracebacks. **Wired into
  `bot/live_detector.py`'s real-time streaming 2026-09-13**, the same
  day as the Quarters/2nd-Half build below, once a real, confirmed
  coverage gap made it worth doing before another live game night rather
  than after (see the "REAL COVERAGE GAP FOUND" note below the Quarters/
  2nd Half bullet for the full story) — `LiveNflFirstHalfWinner`/
  `LiveNflFirstHalfSpread`/`LiveNflFirstHalfTotal`/
  `LiveNflFirstHalfTeamTotal` in `bot/live_detector.py`, same
  duck-typed update_kalshi/update_polymarket/recompute protocol as every
  other family on the shared socket pair. No arb-edge conclusion drawn
  for this window yet, same as every other family that hasn't had a full
  live game night analyzed against it.
  **CORRECTION, same day**: the "no Polymarket US counterpart for
  Kalshi's combined KXNFL1HTOTAL" conclusion above was wrong - re-
  checking live data later in the day, once more games had populated
  more market types, showed `football_game_first_half_total` (note
  "_game_", not "_team_") IS the genuine combined-total type: both
  physical marketSides carry team=None, and the description says
  "<away> and <home> combine for over ... points" - exactly Kalshi's own
  semantics. `NFL_1H_TEAM_TOTAL_TYPE` (team-scoped, already correct) and
  `NFL_1H_TOTAL_TYPE` (combined, this fix) are genuinely different types
  that happen to look alike by name. Added `NormalizedFirstHalfTotal`/
  `FirstHalfTotalsIngestResult`, `normalize_kalshi_first_half_total()`/
  `normalize_polymarket_first_half_total()`, `ingest_first_half_totals()`
  (`bot/nfl_ingest.py`); `NFL_1H_TOTAL_TYPE`/`list_nfl_first_half_totals()`
  (`bot/polymarket_client.py`); `KALSHI_NFL_1H_TOTAL_SERIES_TICKER`
  (`bot/config.py`); `MatchedFirstHalfTotal`/`first_half_total_flags()`/
  `match_first_half_totals()` (`bot/nfl_matcher.py`);
  `first_half_total_resolution_mismatch_flags()` (`bot/nfl_resolution.py`);
  `check_matched_nfl_first_half_total()`/`best_nfl_first_half_total_combo()`
  (`bot/arb_scanner.py`); `nfl_first_half_total_evals` table +
  `log_nfl_first_half_total_eval()` (`bot/db.py`); `_poll_nfl_first_half_
  totals`/`_process_matched_nfl_first_half_total` (`bot/main.py`).
  Live-reverified clean: 41 Kalshi + 15 Polymarket US -> 5 matched,
  zero non-benign rejects, zero resolution false-positives. Lesson
  matching the NFL resolution-bug pattern from step 15: a "confirmed
  live" negative result is only as good as the live snapshot it was
  checked against - a market type that hadn't populated yet for the
  games on hand at the time looks identical to one that genuinely
  doesn't exist, and only a later, fuller re-check told them apart.
- **NFL Quarters (1st-4th) and 2nd Half — a fifth-through-ninth set of
  NFL market WINDOWS, added 2026-09-13** (Michael: "can you add more
  market to the nfl", after being offered a choice of scope and picking
  "2nd Half + all 4 quarters" over the smaller "2nd Half only" option).
  Same winner/spread/total shape 1st Half has, extended to every other
  period-scoped window both venues expose - confirmed live BEFORE
  writing any code (research-first discipline paid off immediately, see
  below). **Built as ONE parametrized module, `bot/nfl_periods.py`,
  instead of five more hand-written ~600-line families** - a deliberate,
  one-time exception to this codebase's usual "duplicate, don't
  abstract" style (every other family here, including 1st Half itself,
  is its own hand-written copy on purpose, so each one's regex/tests are
  independently verifiable and a bug in one can't silently propagate to
  another). The exception was made because live verification showed the
  wording across these five periods is uniform modulo a small, explicit,
  fully-enumerated set of substitutions (the period phrase itself, and
  an "(excluding overtime)" clause - see below) - five more copies would
  have been the same regex fixed-in-one-forgotten-in-another risk this
  style is supposed to prevent, not genuine independence. A `PERIODS`
  dict holds each period's phrase/ticker/type metadata; every
  normalize/match/resolution/arb function takes a `period` key and reads
  from that table, so a wording bug shows up (and gets fixed) in exactly
  one place for all five periods, not five separate places.
  **Confirmed live, not assumed uniform:**
  - Kalshi's real winner ticker is `<PERIOD>` (e.g. `KXNFL2Q`), NOT
    `<PERIOD>WINNER` (e.g. `KXNFL2QWINNER`) - the `*WINNER` series exist
    but are permanently empty for all four quarters and 2nd half, the
    identical trap 1st Half's `KXNFL1HWINNER` had, confirmed live again
    rather than assumed from that precedent.
  - Winner is a THREE-outcome proposition (team/team/tie) for every
    period, same shape and same reason as 1st Half (any bounded window
    can end level) - Kalshi's `rules_secondary` confirmed byte-identical
    in shape across sibling markets for every period checked (not just
    1st Half), so no outcome-based branching is needed in the resolution
    check anywhere in this family.
  - Total is COMBINED on Polymarket US (`football_game_<period>_total`)
    for every one of the five periods - unlike 1st Half, NONE of these
    five periods has a matching per-period team-total series on Kalshi
    at all, so there is no team-total shape here (1st Half's team total
    stays 1st-Half-only).
  - **A genuinely period-specific wrinkle, confirmed on BOTH venues, not
    assumed**: 4th Quarter and 2nd Half explicitly EXCLUDE overtime -
    Kalshi says "(excluding overtime)" inline in its rules text (in all
    three shapes); Polymarket US adds a separate sentence, "Overtime is
    not included if played." 1st/2nd/3rd Quarter have NEITHER phrase at
    all (a plain quarter can't touch overtime, so there's nothing to
    exclude) - confirmed by reading the real text, not inferred from the
    two periods that need it. The resolution check requires this clause
    ONLY for the two periods where it's confirmed present.
  - Two more real, confirmed-live-not-assumed quirks the regexes had to
    handle: a genuine double-space in some of Kalshi's rules text
    ("...in the 1st Quarter&nbsp;&nbsp;of the...") handled with `\s+`/
    `\s*` instead of a literal single space; and the winner's Kalshi
    "yes"-clause case varying ("2nd Half" vs "2nd half" in different
    market fields for the SAME period) handled with `re.I` throughout
    rather than assuming one case.
  - Fees: confirmed live, not assumed - all ten new Kalshi series
    (5 periods x winner+spread+total) report the same `fee_multiplier: 1`
    as every other NFL series, and Polymarket US's period market objects
    all expose `feeCoefficient: 0.06` too, so `compute_nfl_fees()`
    applies completely unchanged - no new fee function anywhere in this
    module.
  `bot/nfl_periods.py`: `PERIODS`, `NormalizedPeriodWinner`/
  `NormalizedPeriodSpread`/`NormalizedPeriodTotal`, `PeriodIngestResult`,
  the `normalize_kalshi_period_*`/`normalize_polymarket_period_*`/
  `ingest_period_*` functions, `MatchedPeriodWinner`/`MatchedPeriodSpread`/
  `MatchedPeriodTotal`, `match_period_*()` + their re-callable
  `period_*_flags()` functions (same stale-flags-safe pattern as every
  other family here), `period_*_resolution_mismatch_flags()` (reusing
  `nfl_resolution.py`'s shared `_check_kalshi_text`/`_check_poly_text`
  helpers rather than re-deriving them), `check_matched_period_*()`/
  `best_period_*_combo()` (reusing `arb_scanner.compute_nfl_fees()`).
  `bot/config.py`: fifteen new `KALSHI_NFL_<PERIOD>_<SHAPE>_SERIES_TICKER`
  constants. `bot/polymarket_client.py`: `list_nfl_period_markets()`, one
  generic public wrapper around the existing shared `_list_nfl_markets()`
  body (rather than fifteen near-identical named functions). `bot/db.py`:
  **THREE shared tables** (`nfl_period_winner_evals`/`_spread_evals`/
  `_total_evals`, each with a `period` column) rather than fifteen
  near-identical ones - the schema-level analogue of the code-level
  decision not to duplicate five times, explicitly called out as a
  deliberate departure from this codebase's usual one-table-per-family
  rule, not an oversight. `bot/main.py`: three generic
  `_poll_nfl_period_*` functions called in a `for period in nfl_periods.
  PERIODS` loop inside `poll_once()`, instead of fifteen named poll
  functions. 128 new tests in `tests/test_nfl_periods.py`, itself
  parametrized across all five periods for the shared cases
  (`pytest.mark.parametrize("period", ALL_PERIODS)`) so a wording
  regression in any one period's fixture would fail that period
  specifically - plus period-specific adversarial cases: the overtime-
  exclusion clause firing as drift when stripped from either venue for
  4Q/2H, and confirmed absent (not required, not incorrectly flagged) for
  1Q/2Q/3Q; the team/tie match_key collision case; both spread
  `cover_is_long` orientations - all repeated per period via the same
  parametrization, not just checked once. Live-verified 2026-09-13
  against a real Sunday NFL slate mid-game across all five periods and
  three shapes: 1Q 6+6/22+42/20+18, 2Q 9+6/33+42/30+18, 3Q 18+18/67+125/
  60+55, 4Q 18+18/65+125/60+53, 2H 18+18/93+201/82+46 (winner/spread/
  total Kalshi+Polymarket counts) -> 435 real matched markets total
  across all fifteen, zero non-benign ingest rejects, zero match-rejects,
  zero resolution-check false positives anywhere - the parametrized
  design's first real live test came back completely clean, no bugs
  needed fixing after the initial live smoke-check phase (unlike CFB's
  two spread bugs or NFL's own two resolution bugs at the full-game
  layer) - attributed to front-loading verification of every period's
  exact wording BEFORE writing the parametrized regexes, rather than
  writing one period's code and assuming the rest matched. Wired into
  `bot/main.py`'s polling loop the same day and smoke-tested end to end
  (one real `poll_once()` cycle covering the full MLB+CFB+NFL pipeline
  including all fifteen new families, zero crashes, zero tracebacks).

  **REAL COVERAGE GAP FOUND AND FIXED, still 2026-09-13**: Michael
  reported that manually checking PickTheOdds during a live game
  sometimes shows a Kalshi/Polymarket gap sizeable and long-lived enough
  to execute BY HAND — evidence this bot's own tooling was missing real,
  executable windows, not just "the user is too slow." Root cause,
  confirmed from `logs/main_*.log` timestamps: `bot/main.py`'s REST
  polling loop had grown, family by family, from its original MLB-only
  ~15-43s cadence to a ~2-minute full cycle across ~35 market families
  (five consecutive cycle-start log lines 117-125s apart). Any family
  watched ONLY by that loop could have a window open and fully close
  between two polls without ANY part of this codebase ever seeing it —
  and at that point `bot/live_detector.py`'s fast WebSocket path only
  covered MLB's 6 + CFB's 5 + NFL full-game's 5 = 16 families (CFB and
  NFL full-game were wired earlier the same day, per step 14), leaving
  NFL 1st Half (4) and these nine period families with zero real-time
  coverage. Fixed the same day: `LiveNflFirstHalfWinner`/
  `LiveNflFirstHalfSpread`/`LiveNflFirstHalfTotal`/
  `LiveNflFirstHalfTeamTotal` and `LivePeriodWinner`/`LivePeriodSpread`/
  `LivePeriodTotal` (the last three parametrized over `period`, matching
  `bot/nfl_periods.py`'s own one-module-not-five discipline, rather than
  fifteen more near-duplicate Live classes) now join the SAME shared
  dispatch maps and one pair of WebSocket connections as every earlier
  family — all 35 market families across three sports now have real-time
  coverage, not 16. 62 new wiring tests (`test_live_detector_nfl_first_
  half.py`, `test_live_detector_nfl_periods.py` — the latter itself
  parametrized across all five periods, same pattern as
  `test_nfl_periods.py`). Live-smoke-tested the same way the original
  moneyline build was: a real `_ingest_all()` run against live off-hours
  data built all seven new classes at nonzero real size (`LiveNflFirst
  HalfSpread` 16, `LiveNflFirstHalfTeamTotal` 22, `LiveNflFirstHalfTotal`
  2, `LiveNflFirstHalfWinner` 3, `LivePeriodSpread` 97, `LivePeriodTotal`
  40, `LivePeriodWinner` 24 — 552 live objects total across all 35
  families, 596 Kalshi tickers, 552 Polymarket US slugs, zero crashes)
  and `run()` itself built its dispatch maps and reached the point of
  opening the two WebSocket connections cleanly before failing on a
  missing Kalshi credential in this sandboxed environment (not a code
  bug — the same credential dependency `--check` already documents).
  897 tests total. No arb-edge conclusion drawn for any of these nine new
  windows yet - same standing gate as every other NFL family and window;
  this fix is about DETECTION coverage, not a claim that an edge exists.
- `bot/kalshi_auth.py` — RSA-PSS request signing for Kalshi's authenticated
  endpoints (the order-book WebSocket now; order placement later use the same
  `auth_headers()`). Reads an RSA private key from `KALSHI_PRIVATE_KEY_PATH`
  + key id from `KALSHI_API_KEY_ID` (both env vars; key file kept outside the
  repo). Signs `timestamp_ms + METHOD + path` (path only, no host/query).
- `bot/kalshi_orderbook.py` — pure local replica of ONE Kalshi market's book
  from the `orderbook_delta` feed. Kalshi streams resting BIDS on both sides
  (`yes` = bids to buy YES, `no` = bids to buy NO), never asks, so
  `yes_ask_cents = 100 - best_no_bid` and the size there is that NO bid's
  size. That inversion is the whole risk — `test_kalshi_orderbook.py` pins it
  with concrete numbers. `seq` must increase by 1; a gap raises `SequenceGap`.
- `bot/kalshi_ws.py` — async `orderbook_delta` stream. `KalshiOrderBookStream`
  keeps a live `OrderBook` per ticker, detects per-`sid` seq gaps (drops the
  socket + re-subscribes for a clean snapshot), reconnects with backoff,
  fires `on_change(book, event)`. `python -m bot.kalshi_ws --check` = one-shot
  credential test; `python -m bot.kalshi_ws` streams today's MLB markets and
  writes every top-of-book change to `data/kalshi_ws_<date>.jsonl` (ms
  timestamps + 3-level ladder) — the dataset for "are the in-game windows
  real, fillable depth or a stale quote". NOT wired into `main.py` yet.
  **The real wire shape differs from the docs** (found live 2026-09-10 mid
  in-game capture): deltas carry `price_dollars`/`delta_fp` decimal-string
  fields, not integer `price`/`delta`; snapshot price levels live under
  `yes_dollars_fp`/`no_dollars_fp` (each a `[price_str, qty_str]` pair), not
  `yes`/`no`. The wrong key names didn't crash — they silently produced an
  empty book. `_translate_delta` / `_translate_book` in kalshi_ws.py do the
  real-shape -> cents-int conversion `bot/kalshi_orderbook.py` expects;
  `_handle()` also logs-and-skips (never crash-loops) on any further shape
  surprise, and logs the very first snapshot in full so an incorrect
  assumption shows up immediately instead of silently.
- `bot/ws_capture.py` — `python -m bot.ws_capture data/kalshi_ws_*.jsonl`
  reads those captures back: per-market book-move frequency, median gap
  between moves, top-of-book depth, and the key metric — what fraction of
  ask jumps SNAP BACK within a REST poll (`REST_POLL_S`=6s). Many fast
  movers + low snap-back → real catchable in-game moves (streaming wins);
  few movers or high snap-back → churny stale quotes, the fat gaps aren't
  fillable. Analyzes each venue in ISOLATION — doesn't join Kalshi to PM US.
- `bot/ws_crosscheck.py` — joins a matched Kalshi + Polymarket US capture
  pair into one tick-level net-edge timeline per real game (reuses
  `arb_scanner.compute_mlb_fees`), finds windows above `MIN_ARB_EDGE`, and
  checks whether a 6s-spaced REST poller would ever have landed inside each
  one. **Games are keyed by (date, away, home), not just (away, home)** —
  MLB plays 3-4 game series, so the same team-pair ticker blob repeats
  across days with unrelated markets; an early version of this file keyed
  by team pair alone and silently spliced 3 different days' prices into one
  fake "persistent" opportunity (see step 6 below — caught before being
  reported, not after). `python -m bot.ws_crosscheck data/kalshi_ws_*.jsonl
  data/polymarket_ws_*.jsonl`.
- `bot/live_detector.py` — the live counterpart to `ws_crosscheck.py`:
  runs the Kalshi + Polymarket US streams together for tonight's matched
  markets and recomputes each match's edge the instant either book changes,
  instead of analyzing a capture file after the game is over. Deliberately
  does NOT re-derive ticker matching or fee math a third time — it reuses
  the real `MatchedGame`/`MatchedTotal`/`MatchedSpread` objects from
  `bot.mlb_ingest` + `bot.mlb_matcher` (the adversarially-tested production
  matcher `bot/main.py` uses) and feeds live prices into their existing
  `.sides[...].ask` fields, so every edge goes through the same,
  already-tested `arb_scanner.best_combo()` / `best_total_combo()` /
  `best_spread_combo()`. `LiveGame.recompute()` logs `WINDOW OPEN`/`WINDOW
  CLOSE` (peak edge, duration) and appends the same events to
  `data/live_windows_<date>.jsonl`. Detection only — never calls
  `bot/executor.py`, places no orders. `python -m bot.live_detector`.
  **Totals and spread wired in, 2026-09-11**: `LiveTotal`/`LiveSpread`
  (plus `build_live_totals`/`build_live_spreads`) mirror `LiveGame`/
  `build_live_games`, but simpler — each has only ONE Kalshi ticker and ONE
  Polymarket US slug (the market on each venue is already a complete
  two-sided instrument, unlike moneyline's two-tickers-per-game), so
  `update_kalshi` sets both sides (`over`/`under` or `cover`/`no_cover`) at
  once from `book.yes_ask()`/`book.no_ask()` instead of branching on which
  team the ticker belongs to. `LiveSpread.update_polymarket` reads
  `NormalizedSpread.cover_is_long` (a new field, set once at ingest time by
  `normalize_polymarket_spread()`) to know which physical side prices
  "cover" — needed because that flips per market on Polymarket US (see the
  Spread architecture bullet); it does NOT re-decode this on every tick.
  All three families now share ONE pair of WebSocket connections — `run()`
  ingests+matches all three, merges their tickers/slugs into the same
  `by_kalshi_ticker`/`by_pm_slug` dispatch maps (`LiveGame`, `LiveTotal`,
  `LiveSpread` all duck-type the same `update_kalshi`/`update_polymarket`/
  `recompute` protocol, so `_write_event`/the window state machine
  (factored out into `_recompute_window`) don't care which kind they're
  handling) — NOT three separate connection pairs. Verified against live
  data 2026-09-11: `_ingest_all()` built 45 moneyline + 45 total + 59
  spread live objects -> 194 Kalshi tickers + 149 Polymarket US slugs with
  zero collisions between families. The credentialed WebSocket path itself
  (auth, subscribe, reconnect) is unchanged code, already proven live for
  moneyline (`--check` passed 2026-09-10) — this change only widens which
  tickers/slugs get passed to it. **F5 winner/total/spread wired the same
  day**: `LiveF5Winner`/`LiveF5Total`/`LiveF5Spread` (plus their
  `build_live_f5_*` helpers) join the same shared dispatch maps and
  connection pair — now SIX market families on one pair of sockets, not
  six. `LiveF5Winner`'s sides are already named `yes`/`no` (Kalshi's own
  contract naming), and — confirmed live — Polymarket US's `long` side is
  ALWAYS the Yes outcome for F5 winner (both physical marketSides carry
  the same team tag, unlike spread's complementary team-vs-team pair), so
  no `cover_is_long`-style decode was needed there; `LiveF5Spread` does
  need it, identically to `LiveSpread`. Verified live 2026-09-11:
  `_ingest_all()` built 435 live objects across all six families -> 479
  Kalshi tickers + 435 Polymarket US slugs, zero collisions.
  **STALE-FLAGS BUG fixed 2026-09-11/12** (found during the first full
  live game-night run — see the `bot/mlb_matcher.py` bullet above for the
  concrete example that surfaced it): every `recompute()` now starts by
  calling the matching family's `mlb_matcher.*_flags()` function fresh —
  `game_flags()` / `total_flags()` / `spread_flags()` / `f5_winner_flags()`
  / `f5_total_flags()` / `f5_spread_flags()` — and assigns the result to
  `self.matched.flags` BEFORE evaluating the window, instead of leaving
  `.flags` as whatever `match_*()` computed once when `_ingest_all()` ran
  at startup. Live-verified the fix: forced a frozen-quote scenario
  (Kalshi ask stuck, Polymarket ask drifted 15c away) on a real live
  object and confirmed `recompute()` now flags it immediately. Regression
  test: `test_recompute_derives_flags_from_live_prices_not_the_match_time_
  snapshot` in `test_live_detector.py` — builds a game that matches CLEAN,
  then pushes a live disagreement through `recompute()` and asserts a
  DISAGREEMENT flag appears; this test would have caught the original bug.
  **STALE-SIZE BUG fixed 2026-09-12/13** (found reviewing the second full
  live game-night run, ~12.5h): every `Live*.__init__` now resets each
  Kalshi side's `.ask_size` to `None`, because `mlb_ingest.py` seeds it at
  startup from Kalshi's REST `yes_ask_size_fp` field — the SAME field
  `bot/report.py` already warns is untrustworthy for MLB. Before this
  fix, a side `update_kalshi()` hadn't touched yet could report that
  stale, REST-inflated number as if it were a genuine live WS size. Live
  evidence: across 26,868 logged events that night, exactly ONE
  `kalshi_ask_size` value (74491.61) was non-integer — the tell, since a
  real WS-derived size is always a whole number (`kalshi_ws.py`'s
  `_qty()` rounds to int) while the REST field is a float. Every other
  logged size that night, including plenty of genuinely large ones
  (thousands of contracts), was a clean integer and is NOT this bug —
  Kalshi order books can legitimately show more depth on some nights
  than others; this fix only removes the one fabricated non-integer
  value and closes off the startup window where it could recur.
  Regression test: `test_init_discards_the_ingest_time_kalshi_ask_size`
  in `test_live_detector.py`.
  **WINDOW-MERGING BUG fixed 2026-09-13** (found investigating Michael's
  "is 0 opportunities really right, or is something buggy" question):
  `_recompute_window()` treated a window as one continuous span as long
  as SOME combo kept clearing `MIN_ARB_EDGE`, even as the specific combo
  (`direction`) driving it changed completely underneath - so a game
  where the qualifying combo kept switching as the game evolved read as
  one giant window that never closed, silently swallowing everything
  that happened inside it. Concrete real example: `mlb|2026-09-12|
  CIN@MIL` opened a window early (a flagged 8.8% DISAGREEMENT on a close
  game) and then logged NOTHING else for the rest of a 5-hour game - not
  because nothing happened, but because the window was still nominally
  "open" (something kept clearing the threshold) when the process was
  killed. Buried inside that unclosed window: a genuinely UNFLAGGED
  (both venues agreeing), ~16-minute, +3.2% episode mid-game (kalshi CIN
  @ $0.01 + Polymarket US MIL @ $0.955, `Bot 5th` -> `Top 6th`) that
  never appeared in ANY live_detector report. Fixed: `_recompute_window`
  now closes and immediately reopens a fresh window whenever `direction`
  changes (even above threshold), and also closes (instead of leaving
  stuck open forever) if `best_combo()` ever returns `None`. Verified
  by replaying that game's real captured REST-poll price sequence
  through the fixed logic: it now correctly splits into 2 distinct
  episodes (the 17.5-min flagged one, the 16-min unflagged one) instead
  of one opaque blob. Regression tests: `test_recompute_closes_and_
  reopens_when_direction_changes_above_threshold` and `test_recompute_
  closes_an_open_window_if_the_combo_disappears` in `test_live_detector.
  py`. **Broader result of re-analyzing the whole night with this fix**
  (all 6 wired MLB families, direction-aware episode splitting applied
  to the real REST-poll data): 262 distinct episodes total; only TWO
  were genuinely unflagged AND above `MIN_ARB_EDGE` at peak —
  `CIN@MIL` (+3.2%, ~16min) and `BAL@TOR` (+3.9%, ~95s) — independently
  cross-checked against `bot/report.py`'s own separately-computed
  "2 clean executable episodes" count, which matches. Real, WS-confirmed
  SIZE for both is still unknown (both fell inside this exact bug in the
  live run, so their true depth was never captured, and the REST size
  field for them is the already-documented unreliable one) - the honest
  state of the "is there ANY real MLB in-game edge" question is now: yes,
  rare (2 in one full night across 6 market types) genuinely
  price-clean opportunities exist, but their fillable size is still
  unconfirmed - that's what the NEXT live run with this fix should
  settle, not a reason to assume they're real OR fake.
  **STALE PER-VENUE INGEST-FLAGS BUG fixed 2026-09-14** (Michael, looking
  at a tennis window that stayed `[FLAGGED]` for 90+ minutes on an
  unmoving price: "i still think that tennis flagged one has bugs...
  double check the codes... there is definitely edges that are
  excuatable" - a specific, well-founded suspicion that turned out to be
  right, and bigger than tennis). Root cause: every sport's `*_flags()`
  function ends with `for record in (k, p): for note in record.flags:
  flags.append(...)` — re-surfacing whatever ingest-time notes (e.g.
  "SD: no live ask quoted") `mlb_ingest.py`/`cfb_ingest.py`/
  `nfl_ingest.py`/`nfl_periods.py`/`tennis_ingest.py`'s `normalize_*`
  functions wrote into `record.flags` the ONE TIME the record was first
  built. `live_detector.py`'s `update_kalshi()`/`update_polymarket()`
  correctly refresh `.sides[...].ask` on every live WebSocket tick, but
  NEVER touch `.flags` itself - so a "no live ask quoted" note baked in
  because the very first ingest call happened to catch that side with no
  price yet (common during Polymarket US rate-limiting, or just an
  unlucky first poll) sits there FOREVER, stapled onto an otherwise-
  fresh, correct DISAGREEMENT flag on every single `recompute()`, even
  hours after a real live price arrived. Confirmed with the concrete
  tennis case: `tenniswtamatch|...|elina avanesyan-julia riera` carried
  "polymarket_us: julia riera: no live ask quoted" on all 1028 logged
  events across 90+ minutes, while that SAME record's own DISAGREEMENT
  flag (computed from that side's genuinely-live 0.55 ask) proved the
  price had been real the entire time - the two notes flatly contradicted
  each other on every single row.
  **This is NOT tennis-specific** - the identical
  `for record in (k, p): for note in record.flags` tail exists in
  `mlb_matcher.py` (8 places), `cfb_matcher.py` (5), `nfl_matcher.py` (9),
  and `nfl_periods.py` (3), so the same staleness was always possible
  everywhere; it simply became visible in tennis because tennis's ingest
  happened to run during the tail end of a Polymarket rate-limit ban (see
  the tennis architecture bullet), producing an unusually large fraction
  of records with a false "no ask" note baked in at birth. Fixed
  identically in all five matcher modules:
  `_fresh_venue_notes(record)` re-checks each ingest-time note against
  the record's CURRENT `.sides[...].ask` (via the note's own "`<side>`:
  no (live) ask quoted" prefix) before letting it back into the flags
  list, dropping it the moment a real price has arrived; every OTHER
  ingest-time note (market-status text, tennis's own reschedule-flag,
  etc.) is left completely alone, since only this one note category can
  be proven stale from data the record already carries. 12 new/changed
  tests across `test_tennis_matcher.py` and `test_mlb_matcher.py` (two
  existing MLB tests had unknowingly encoded the OLD, buggy behavior as
  "correct" — fixed to assert the real, intended behavior: the note
  survives when still true, drops the instant it's stale). 988 tests
  total.
  **Quantified impact on the 2026-09-13 tennis run specifically**: re-
  scoring that whole night's `data/live_windows_20260913.jsonl` (27,959
  closed windows, all four sports) against the fix shows **317 windows
  were flagged SOLELY by this stale note** — i.e. would have counted as
  genuinely clean/agreeing the whole time. The true clean count for that
  night is **331, not the 14** originally reported before this fix was
  found — including real, sustained, well-collateralized cases the
  original (buggy) read never surfaced at all: `nflteamtotal|commanders@
  eagles|eagles+10.5` (+3.3% for 13.2s, size 3,500), `nflteamtotal|
  ravens@colts|ravens+10.5` (+8.1% for 222s / ~3.7min, size 4),
  `mlb|SEA@OAK` (+6.1% for 253s, size 5). This meaningfully strengthens
  the "is there a real, catchable edge" question first raised by the
  PickTheOdds observation in step 18 — it does not settle it (most of
  the newly-clean windows still have either a sub-5-second lifespan or a
  single-digit contract size, and none of the tests above hit both large
  size AND multi-minute duration at once), but it confirms real,
  multi-minute, thousands-of-contracts-deep clean windows were being
  actively hidden by a bug, not just theorized about. The next live run
  with this fix in place is what actually settles it - this session's
  finding is "the bug was real and made things look worse than they
  are," not "the edge is definitely tradeable."
  **TRADE-FRESHNESS CHECK added 2026-09-14**, same day, investigating a
  real DISAGREEMENT window from a fresh (post-fix) live run: Michael
  asked "why is the gap so wide... if we are able to actually capture
  these flagged moments, we can use that as trading opportunity." Pulled
  the actual price history for the specific window (tennis WTA set
  winner, carolina alves vs suzan lamens set 1): Kalshi's ask sat at
  EXACTLY 0.24 for the entire 33-minute capture with a tight 1c spread
  and 3,935 contracts of resting size — looked like real, live liquidity.
  Cross-checked against Kalshi's own `GET /markets/trades` REST endpoint:
  the last ACTUAL fill on that market was 11 HOURS before the capture
  window even started. A tight spread and plausible size said nothing
  about whether the quote was live — only real trade history did.
  Polymarket's own `carolina alves` ask (frozen at 0.98 the whole time)
  was independently proven dead the same way: internally inconsistent
  with its own sibling side (0.98 + 0.70 = 1.68, impossible for a real
  two-sided market) — a resting order nobody had refreshed.
  Built a real-time version of this same check directly into
  `live_detector.py` rather than something to run by hand after the
  fact: **Kalshi's WS API has a separate `trade` channel**, confirmed
  live (`{"type":"trade","msg":{"market_ticker","ts",...}}`, one message
  per real fill) — added to the existing `orderbook_delta` subscription
  on the SAME connection (`bot/kalshi_ws.py`'s `_on_trade()`), so no
  second socket or extra auth handshake. **Polymarket needs no new
  subscription at all**: every `marketData` message already carries
  `stats.lastTradeSetTime`, confirmed live to be a genuinely different,
  usually much OLDER timestamp than the message's own `transactTime`
  (which moves on any book/mark update, trade or not) — parsed directly
  in `bot/polymarket_orderbook.py`'s `apply()`.
  `bot/live_detector.py`'s `_trade_freshness_notes(combo, kalshi_last_trade,
  pm_last_trade, now)` looks up each leg's last-real-trade time via
  `combo["leg_1_ref"]`/`combo["leg_2_ref"]` — already present on every
  combo dict `arb_scanner.py` builds (the exact Kalshi ticker / Polymarket
  slug used for that specific leg, not a coarser per-game guess) — against
  `config.TRADE_FRESHNESS_SECONDS`, and appends a `STALE QUOTE: ...` note
  to `.matched.flags` for any leg that fails, the same flag-don't-hide
  pattern every other check here uses. **Deliberately short, not "the
  last minute"**: Michael explicitly asked for the freshness window to be
  "a lot shorter... a lot less than last minute" — set to 5s by default
  (`TRADE_FRESHNESS_SECONDS` env var), reasoning from this project's own
  "Realistic expectations" research already citing a ~3.6s median real
  arb-window lifespan, so anything without a trade in the last several
  seconds is well past being informative either way.
  `run()` keeps two shared `{ref: last_trade_ts}` maps (`kalshi_last_trade`/
  `pm_last_trade`) fed by the existing `on_kalshi_change`/`on_pm_change`
  callbacks — no new callback wiring, no per-family ticker/slug mapping
  needed anywhere, since the maps are keyed by the SAME ref strings
  `leg_1_ref`/`leg_2_ref` already use. `recompute()`'s two new params
  default to `None` on all 27 `Live*` classes (mechanically threaded
  through, not hand-written 27 times), which makes the check a no-op
  everywhere it isn't explicitly wired — every existing test keeps
  passing unchanged. 19 new tests across `test_kalshi_orderbook.py`
  (`record_trade()`), `test_kalshi_ws.py` (the `trade` channel's message
  routing, and — the one real gotcha found writing these — its `sid`/`seq`
  is a SEPARATE counter from `orderbook_delta`'s and must never be checked
  against that channel's seq-gap tracking), `test_polymarket_orderbook.py`
  (`lastTradeSetTime` parsing), and `test_live_detector.py`
  (`_trade_freshness_notes` directly, plus an end-to-end `recompute()`
  test proving the notes actually reach the logged event). 1022 tests
  total. Live-smoke-tested: `python -m bot.kalshi_ws --check` subscribes
  cleanly to both channels on one connection (`subscribed sid=1` for
  orderbook_delta, `sid=2` for trade). **Not yet run for a full live game
  night** — this closes a real blind spot (price alone can't tell a live
  quote from a dead one) but doesn't itself prove any given fresh-traded
  window is executable; that's still the same "prove it live" gate every
  other finding here is held to.
  **TWO MORE CHECKS added the same day**, Michael: "i want to keep fixing
  so that as many opportunity (flagged or not) can be as excuatable as
  possible" — asked to pick, in order: price-proximity, depth/sweep-cost,
  persistence.
  **Price-proximity** (extends the check above, doesn't replace it):
  recency alone doesn't prove a quote is real — a trade 1s ago at a
  totally different price says nothing about the CURRENT ask. Kalshi's
  `trade` messages carry `yes_price_dollars` (that ticker's own yes-side
  traded price, directly comparable to `.ask`); Polymarket's `stats.
  lastTradePx` is on the LONG token specifically, so a caller checks the
  quoted price against BOTH `lastTradePx` and its complement
  (`1-lastTradePx`) rather than needing to know which physical side its
  own leg is (a trade on the long side at P is the identical transaction
  as one on the short side at 1-P). `_leg_trade_notes()` now does both the
  recency AND proximity check per leg (up to two notes each — `STALE
  QUOTE` / `STALE PRICE`), reusing the SAME `{ref: (ts, price)}` maps as
  before, so this needed only kalshi_ws.py/kalshi_orderbook.py/
  polymarket_orderbook.py to also carry price alongside timestamp, not
  new plumbing. Default tolerance `TRADE_PRICE_PROXIMITY_CENTS` = 5¢ (an
  engineering estimate, not derived from a study the way the 5s recency
  window was).
  **Depth/sweep-cost**: a "huge edge" can be one contract at the top of
  the book — the headline price alone can't tell that apart from a real,
  deep opportunity. `arb_scanner.sweep_cost(ladder, target_contracts)`
  (new, sport-agnostic, pure — its own test file) walks a price/qty
  ladder accumulating quantity and returns the size-weighted average price
  to fill the target, or as much as the book actually has. `run()` now
  also tracks `kalshi_ladder`/`pm_ladder` — Kalshi's from
  `OrderBook.yes_ask_ladder()`, Polymarket's from the raw `bids`/`offers`
  halves (orientation resolved the same "check which one matches the
  quoted price" way as price-proximity, via `_pm_ask_ladder()`, since a
  Polymarket ask can be either physical side). `_depth_notes()` flags
  `THIN BOOK` when the book can't supply `SWEEP_TARGET_CONTRACTS` (default
  10) at all, or when the size-weighted price is more than
  `SWEEP_PRICE_SLIPPAGE_CENTS` (default 3¢) worse than top-of-book.
  **Two real bugs caught live building this, both by testing against
  actual data rather than trusting the logic by inspection**: (1)
  `sweep_cost`'s first version treated a zero-quantity ladder level as
  "book exhausted" and stopped there instead of skipping past it — caught
  by the function's own test, not a live check; (2) a genuinely dangerous
  one — `OrderBook.yes_ask_ladder()` returns prices in Kalshi's native
  integer CENTS (bot/kalshi_orderbook.py works in cents throughout), but
  every price this whole module compares against (`.ask`, `leg_1_price`,
  `TRADE_PRICE_PROXIMITY_CENTS`'s dollar math) is DOLLARS — feeding a raw
  cents ladder into `sweep_cost` and comparing the result against a
  dollar-denominated quote would have produced a nonsense "58 dollars off"
  slippage on literally every single Kalshi leg, silently flagging
  everything THIN BOOK forever. Caught live testing the ladder against a
  real Kalshi market (top price came back as integer `59`, not `0.59`) —
  fixed by converting once, in `run()`, right where the ladder is read.
  **Persistence gate**: unlike the two checks above (which only add
  flags), this changes the window state machine itself — a brand-new
  candidate window (nothing open yet, or the direction just changed)
  doesn't actually open/get logged until it's survived
  `config.PERSISTENCE_MIN_TICKS` consecutive qualifying recomputes in the
  same direction, tracked as `live.pending_*` state separate from the
  real, already-confirmed `live.window_*` state; the peak/combo that
  finally gets logged is the best one seen across the pending ticks, not
  just whatever the confirming tick itself showed. **Defaults to 1**
  (confirm-on-first-tick = open immediately, today's existing behavior,
  unchanged) deliberately — turning this up redefines what counts as "a
  window" for every report this codebase has ever produced, so unlike the
  other two checks' always-on numeric defaults, this one stays an
  explicit opt-in (`PERSISTENCE_MIN_TICKS` env var), matching how DRY_RUN/
  order-placement stay opt-in here. All three checks share ONE
  `market_data` dict threaded through `recompute()` (a single param,
  refactored from the two separate params the recency check first landed
  with) rather than growing the signature again for each new check — the
  27 `Live*` classes' `recompute()` signatures only needed touching once
  more for this whole batch of three.
  33 more new tests (1052 total): `test_arb_scanner_sweep_cost.py` (new,
  sweep_cost standalone, including the zero-qty regression), plus
  `_pm_ask_ladder`/`_depth_notes`/persistence-gate tests added to
  `test_live_detector.py` (monkeypatching `config.PERSISTENCE_MIN_TICKS`
  up from its default-1 to actually exercise the gating, since every
  other test in the file relies on the default staying a no-op). Live-
  smoke-tested: a real Kalshi ladder run through `sweep_cost` end-to-end
  post-fix matches `yes_ask()`'s own dollar price exactly at the top
  level. **None of these three has been run through a full live game
  night yet** — same standing gate as the recency check above.
  **FIRST FULL LIVE RUN, ~10 hours, 2026-09-14** (started unattended by
  Michael 05:07-15:04, all four checks live): 844 events, 414 closed
  windows, almost entirely tennis (412 of 414 - no MLB/CFB/NFL was
  actually live most of that stretch). Only 10 windows came back with
  ZERO flags across every check, old and new; of those, only 2 also
  cleared a real size/duration bar (both on the same match, `carole
  monnet` vs `sloane stephens`, +4.2% edge, size 7) - but that SAME match
  produced 10 distinct clean windows over 35 minutes, repeatedly flipping
  direction, 3-9% edges, one held nearly 12 minutes - the most consistent
  repeatable signal this project has seen yet.
  **Michael asked two pointed follow-up questions that both paid off**:
  (1) "recheck all the flagged... make sure the arbitrage were set up
  correctly, that one app is the opposite of the other" - verified BOTH
  ways: read `arb_scanner.py`'s tennis combo functions directly (always
  pairs `matched.player_a` against `matched.player_b`, never the same
  player twice) and `tennis_ingest.py`'s ingest (player identity and
  price are always read off the SAME physical market side together, with
  an explicit reject if Kalshi's two sibling tickers or Polymarket US's
  two physical sides ever disagree on identity) - then, separately,
  DATA-checked all 414 closed windows: every DISAGREEMENT flag really
  does name one of the two legs actually being traded (0 of 284 pointed
  at an unrelated side), and every single flagged window traces to
  exactly one of two honest reasons (missing ask, or DISAGREEMENT) - zero
  windows flagged ONLY by the three newer checks with nothing else behind
  them. (2) "are you sure disagreement are actually not tradeable?" - a
  fair challenge to an assertion made too quickly. Rechecked rigorously
  and updated the read: median size across the 284 disagreement-only
  windows is 250 contracts (226 have size >=10 - not thin), and the SAME
  converge-vs-persist method this project used for the original MLB
  finding, applied to tonight's data, found a genuinely MIXED signal (4
  of 21 recurring matches converged cleanly - real evidence of a lagging
  book catching up - one going 8.8%->5.8%->settling at a stable 3.8%; 4
  diverged; 8 flat) - not proof DISAGREEMENT windows are fake, and not
  proof they're all real either. Honest position: DISAGREEMENT was never
  meant to mean "false positive", it means "unresolved, verify before
  trusting" - the size and convergence evidence for a meaningful chunk of
  tonight's flagged set is stronger than "flagged" alone conveys, and the
  only test that would fully settle it (does an order actually fill) is
  beyond what a detection-only tool can determine.
  **SAME-VENUE ARB CHECK, found and built the same conversation**: the
  internal-consistency pass done to answer question (1) turned up a real,
  independent finding - on a Kalshi tennis match-winner market (two
  SEPARATELY quoted tickers, one per player), the two complementary asks
  summed to only ~0.79-0.83 for over an HOUR (`carole monnet` + `sloane
  stephens`, the same match from the clean-window finding above) - a
  risk-free arb needing NO cross-venue settlement-correlation assumption
  at all, unlike everything else in `arb_scanner.py`. New
  `arb_scanner.same_venue_arb(record, fee_coef)` (sport-agnostic, its own
  test file) checks any Normalized* record's own two sides for exactly
  this - deliberately returns `None` when the two sides share one `.ref`
  (a totals/spread-style yes/no pair on ONE Kalshi ticker is
  mathematically linked by construction and would trivially show ~$1
  every time, not a real finding). Wired into the five two-independent-
  Kalshi-ticker classes (`LiveGame`/`LiveCfbGame`/`LiveNflGame`/
  `LiveTennisMatch`/`LiveTennisSetWinner`) via a parallel, simpler window
  state machine (`_recompute_same_venue`/`_open_same_venue_window`/
  `_close_same_venue_window`, logged as `same_venue_open`/
  `same_venue_close` events in the same JSONL) - simpler than the
  cross-venue state machine because a same-venue combo has only ONE
  possible direction, nothing to flip between. 17 new tests (1062 total).
  Live-smoke-tested against all 727 currently-live objects across every
  sport with zero errors; zero positive candidates at that moment
  (expected - this was always a rare, situational finding, not a
  standing condition). Not yet observed live a second time - whether the
  carole/sloane case was a one-off or something that recurs on
  thinly-traded matches is still open.
  **`bot/paper_trade.py` — a manual "what if I had traded this" recheck
  tool, added the same day.** Michael asked to simulate a fake trading
  scenario; this reuses bot/executor.py's own recheck-decide-simulate
  pattern (never places a real order — doesn't even import
  `_place_kalshi_order`/`_place_polymarket_order`), generalized to work
  off any logged same-venue combo (`python -m bot.paper_trade
  data/live_windows_*.jsonl --game-key "..."`). **Real, live result**:
  tested against 3 real same-venue findings from that night (BAL@NYM,
  DET@TOR, broncos@chiefs) — all 3 came back "edge gone on recheck." Not
  a bug: the recheck itself only takes ~300ms (measured live), but a
  HUMAN has to notice the logged event and run the script, which took
  minutes in practice — a direct, hands-on demonstration of this
  project's own "~3.6s median real arb window" research finding. **Found
  and fixed a real gap doing this**: logged events had never carried
  `leg_1_ref`/`leg_2_ref` at all (only the human-readable direction
  label) — true since `_write_event`/`_write_same_venue_event` were first
  written, and would have made a recheck tool impossible without it.
  Fixed in both writers, with a regression test, and the running session
  restarted so new data would actually be usable.
  **Fast-execution simulation, added the same day, extended from same-
  venue to Michael's original cross-venue idea in the next step**:
  Michael: "just make it a simulation. also make the execution as fast
  as possible that is realistic based on bot actually trading." The key
  design insight: a real bot reacting to its own WebSocket tick would
  NOT waste time on a redundant REST recheck (the WS price is already
  fresher than any REST call could return) — it would trade off the
  in-memory price directly. So `simulate_same_venue_execution()`/
  `simulate_cross_venue_execution()` (sharing one engine, `_simulate_
  execution()`) model ONLY the one latency a real bot genuinely can't
  avoid: actually getting an order to the exchange and back
  (`config.SIMULATED_ORDER_LATENCY_MS`, defaulting to 300ms — an
  ESTIMATE from the closest real, measured number this project has,
  since real order placement isn't built). Fired the instant ANY window
  opens (`_open_same_venue_window`/`_open_window`), via
  `asyncio.ensure_future` guarded by `get_running_loop()` (so a sync
  test calling `recompute()` directly safely no-ops instead of leaking a
  Task nothing would ever drive forward). After the simulated latency,
  re-derives a fresh combo from the SAME live object's CURRENT state
  (kept moving by real WS ticks the whole time) and reports
  `would_have_filled` or `missed` (`edge_gone` / `no_live_ask` /
  `direction_changed` — the last one only reachable cross-venue, since a
  same-venue combo's direction structurally can't flip). Logs its own
  `simulated_execution` event kind, never confused with a real fill.
  Cross-venue needed one real design problem solved: 27 different Live*
  classes each know how to recompute their OWN specific combo (a
  different `arb_scanner.best_X_combo`/`nfl_periods.best_period_X_combo`
  function per family), but `_open_window` is one shared function that
  doesn't know which one applies. Solved with `_COMBO_FN`, a single
  {class: function} lookup table built once (not 27 separate copies of
  the simulation, not a 27-way if/elif) — validated live against 610 real
  currently-open objects across 22 different market families, zero
  errors, zero mismatched functions.
  **Real, live results, same night**: same-venue simulation, 55 windows
  opened, 47 (85%) `would_have_filled` at realistic latency, average
  fill edge 4.1%, across 9 real games — a dramatic contrast with
  `paper_trade.py`'s 0-for-3 human-paced result, directly demonstrating
  that speed (not whether the edge is "real") is the actual bottleneck.
  Cross-venue simulation confirmed working live immediately on startup
  (`would_have_filled` on real WTA tennis set-winner combos within
  seconds of the process starting). 33 new tests (1089 total; the
  same-venue-only version's tests were refactored, not duplicated, once
  the shared `_simulate_execution` engine was extracted). **Still 100%
  simulated — no real order has ever been sent, and DRY_RUN stays True.**
  **First real numbers from that first cross-venue-enabled session**: 550
  windows opened (511 cross-venue + 39 same-venue) across 49 games, EVERY
  one got a simulated result. Both strategies landed at almost exactly the
  same ~85% simulated fill rate at realistic latency (cross-venue: 436/511,
  avg edge 7.0%, 45 distinct games; same-venue: 33/39, avg edge 3.8%,
  3 games) — spot-checked the highest-edge cross-venue fill (43%) to rule
  out the degenerate near-zero pattern from the earlier finding; legitimate
  moderate prices (0.23-0.66), not an artifact. Naive flat-$50-per-trade
  hypothetical P&L: ~$1,590 over 45 minutes — reported to Michael with
  explicit, substantive caveats (not just a disclaimer): it assumes full
  fills at whatever size was checked (the sim checked price/direction, not
  depth, YET — see below), overstates diversification (many of the 550
  are correlated sub-markets on the same handful of matches), and is still
  best-case, zero-slippage-beyond-latency.
  **Depth check folded into the fill simulation itself, same day,
  immediately after that caveat was named out loud**: the first version's
  "would_have_filled" only checked price and direction, silently meaning
  "at whatever size happened to be quoted" - exactly the gap the
  STALE QUOTE/THIN BOOK flags exist to catch on the DETECTION side (see
  the recency/depth checks above) but had never been carried over to the
  fill side. `_simulate_execution()` now takes an injected `check_depth`
  callable alongside `get_fresh_combo`; `_same_venue_depth_check()`/
  `_cross_venue_depth_check()` build one from `market_data`'s CURRENT
  ladders (the SAME dicts `run()` already keeps mutating from real WS
  ticks - reusing `_leg_depth_note()`/`_depth_notes()` directly, not
  re-deriving the sweep-cost logic a second time), threaded through
  `_open_window`/`_open_same_venue_window` -> `_schedule_*_execution` ->
  `simulate_*_execution`. A non-empty result now reports
  `missed`/`insufficient_depth` (carrying the specific note) instead of a
  fill the real depth wouldn't have supported. 9 new tests (1098 total),
  including one genuine end-to-end test using the REAL `asyncio.sleep`
  (not the injected fake) to confirm `market_data` passed into
  `recompute()` actually survives the full call chain down to the
  scheduled task, not just that each piece works in isolation. Live-
  smoke-tested against real current data with empty `market_data` (the
  real state at process startup, before any WS ticks have arrived) -
  confirmed the checks correctly skip (never falsely flag) rather than
  crash or over-trigger on absent data. **Still not evidence of a
  specific dollar figure** - only of whether a fast, depth-aware
  automated bot could plausibly have captured what this session's
  detection layer found.
  **Depth-corrected real numbers, same night, right after the fix landed**:
  the honest, undiluted read - cross-venue simulated fill rate dropped
  from the earlier (depth-blind) 85% down to **37%**, with fully HALF of
  all cross-venue opportunities that night failing specifically on
  `insufficient_depth` (not `edge_gone`/`direction_changed`). Average
  fill edge among the survivors actually ROSE to 11.0% - consistent with
  a real depth filter: the windows that fail depth tend to be the
  thinnest, priciest-looking (biggest apparent edge, smallest real size)
  ones, so removing them concentrates the surviving sample toward
  genuinely fillable, moderately-edged trades. Reported to Michael as
  "the most important correction of the night" - the earlier 85%/$1,590
  headline number materially overstated what a real bot could have
  captured, exactly the optimism-creep this project's "Realistic
  expectations" section warns against.
  **Realistic sized fill, added 2026-09-15, the immediate follow-up**:
  the depth check above is BINARY (does the FULL `config.
  SWEEP_TARGET_CONTRACTS` fit within tolerance, yes/no) - discarding real
  information every time it doesn't: a book with 9 clean contracts, not
  10, got an identical flat "missed" as a book with 0, when a real bot
  would just size down and take the 9. New `arb_scanner.realistic_fill
  (leg_1_ladder, leg_1_fee_coef, leg_2_ladder, leg_2_fee_coef,
  target_contracts)` computes the actual size BOTH legs can support
  TOGETHER (the more-constrained leg wins - an arb needs matching
  quantity on both sides) and the REAL size-weighted edge at exactly that
  size, via a two-pass `sweep_cost()`: first to find the shared fillable
  size from each leg's own sweep to `target_contracts`, then re-swept to
  that SPECIFIC shared size on both legs (a leg's own unconstrained sweep
  price at its individual max isn't the right price for the smaller
  shared trade). Wired into `_simulate_execution()` via a new optional
  `get_realistic_fill` parameter, called ONLY when `check_depth` already
  found insufficient depth - attaches a `realistic_fill` dict
  (`fillable_contracts`/`leg_1_avg_price`/`leg_2_avg_price`/
  `realistic_net_edge`) to the record WITHOUT changing the outcome
  classification itself (still reported `missed`/`insufficient_depth`,
  since this simulation still fires at the FULL target size - the point
  is only to stop discarding what a smaller, real order would have
  gotten). `_same_venue_realistic_fill()`/`_cross_venue_realistic_fill()`
  mirror the existing depth-check closures exactly; cross-venue's
  Kalshi-leg fee coefficient is resolved via the EXISTING `paper_trade.
  kalshi_fee_coef_for(game_key)` (already sport-generic by design, not
  same/cross-venue-specific - reused as-is, not re-derived), Polymarket's
  leg always `config.POLYMARKET_FEE_COEF` (confirmed uniform across every
  family in this project). 7 new tests (1101 total, full suite verified
  passing): 5 standalone `realistic_fill()` tests in `test_arb_scanner_
  sweep_cost.py` (empty/zero-depth ladders, both legs deep, one leg
  constrained, and the case that matters most - a constrained leg gets
  RE-swept to the shared size rather than reusing its own unconstrained
  sweep price) plus 2 `live_detector.py` integration tests (same-venue and
  cross-venue) confirming the outcome classification is unchanged while
  the new field is attached, using the exact same thin-book fixtures the
  existing depth-check "missed" tests already use. Live-smoke-tested
  against plausible real-shaped ladders before trusting it; the running
  live session was restarted the same day to pick up the fix.
  **A REAL BUG this feature's own output caught within its first hour
  live, 2026-09-15/16** (found reviewing that hour's data for a scheduled
  1-hour check-in, not by inspection): a `realistic_fill` record for a
  real KC@HOU `mlbspread` computed `leg_1_avg_price=0.32` for a
  "no_cover" leg whose own quoted ask was 0.71 - a huge, suspicious swing
  for a 300ms window. Root cause: a single Kalshi ticker can price TWO
  named legs at once on a two-sided single-ticker family (spread's
  cover=yes/no_cover=no, totals' over=yes/under=no, and identically for
  every *_total/*_spread/*_team_total family across MLB/CFB/NFL/tennis -
  see `LiveSpread.update_kalshi`'s own comment). But `market_data[
  "kalshi_ladder"]` was keyed ONLY by ticker, and `on_kalshi_change` had
  only ever built `book.yes_ask_ladder()` into it (added 2026-09-14,
  before this asymmetry was noticed) - so any depth/realistic-fill check
  for the "no"-side leg (no_cover, under, ...) silently swept the WRONG
  (yes-side) ladder, the only one that existed. The 0.32 in the bug
  report WAS that same ticker's real "cover" (yes) price at that moment,
  confirmed by reading the DISAGREEMENT flag text on the very same
  window's `open` event logged one line earlier. Quantified impact on
  that hour's real data: 81 of 450 (18%) logged `realistic_fill` records
  had a Kalshi leg on the affected "no" side; the worst case (this exact
  KC@HOU record) fabricated a swing from a real `net_edge` of +13.6% to a
  `realistic_net_edge` of +36.5% - not just noisy, capable of flipping a
  correctly-identified thin/unfillable window into a fake attractive one.
  **Fix, not tennis/spread-specific - the same bug would eventually have
  hit every two-sided single-ticker family**: `bot/kalshi_orderbook.py`
  gained `no_ask_ladder()` (the NO-side analogue of the existing
  `yes_ask_ladder()`, built from the YES bids the same way `no_ask()`
  already derives its single-point price from `best_yes_bid_cents()`).
  `market_data["kalshi_ladder"][ref]` is now `(yes_ladder, no_ladder)`,
  not a bare ladder; a new `_kalshi_ask_ladder(entry, quoted_price)`
  picks whichever side's TOP price actually matches the leg being
  checked - the exact same "don't need to know the side, just check
  which one fits" trick `_pm_ask_ladder` already uses for Polymarket's
  long/short ambiguity, applied here for Kalshi's yes/no ambiguity
  instead. Every call site that reads `kalshi_ladder` (`_depth_notes`,
  `_same_venue_market_notes`, `_same_venue_depth_check`,
  `_same_venue_realistic_fill`, `_cross_venue_realistic_fill`) now routes
  through this picker rather than reading the dict directly. 7 new/
  changed tests (1105 total): `no_ask_ladder()` pinned directly in
  `test_kalshi_orderbook.py`; `_kalshi_ask_ladder` tested standalone
  (matching side selection, missing/one-sided entries); a `_depth_notes`
  regression test reproducing the exact bug shape (a 0.71-priced leg
  against a mismatched 0.32 yes-ladder top must NOT be swept - only the
  matching 0.71 no-ladder counts); every existing `kalshi_ladder` test
  fixture across the file updated to the new tuple shape. Live session
  restarted the same evening to run the fix.
  **`realistic_net_edge` promoted from a diagnostic footnote to the real
  pass/fail line, 2026-09-15/16**, prompted directly by reviewing the
  first hour of live data with the ladder fix above: 94.5% of that
  hour's `insufficient_depth` windows had a NEGATIVE `realistic_net_edge`
  - not just a smaller profit, an outright loss if a bot had actually
  bought the full target size (worst real case: a quoted 0.11 Kalshi ask
  that looked like a genuine +3.85% edge cost 0.71 on average to actually
  fill 10 contracts, turning it into a real -59.7% loss - the classic
  "one-lot quote" trap this project has hit before, now precisely
  quantified rather than just suspected). But a small minority were the
  OPPOSITE case: the book genuinely can't supply the full
  `config.SWEEP_TARGET_CONTRACTS`, yet the smaller size it CAN supply is
  still priced well and still clears `MIN_ARB_EDGE` - a real bot would
  just take that smaller, real trade rather than walk away, the same
  "9 not 10" reasoning that motivated `realistic_fill` in the first
  place, just discovered to also apply on the SIZE axis, not only price.
  A single non-empty `depth_notes` check can't distinguish these two
  cases; the realistic PRICE can. `_simulate_execution()` now always
  computes `realistic_fill` when `check_depth` flags anything (not just
  attaching it as a side note), and its `realistic_net_edge` - not the
  original detected edge - decides the outcome:
  `realistic_net_edge > config.MIN_ARB_EDGE` -> `"would_have_filled"` at
  the REALISTIC size/price (`fill_size`/`fill_leg_1_price`/
  `fill_leg_2_price`/`fill_net_edge` all reflect the smaller real trade,
  never the original too-good top-of-book numbers); otherwise ->
  `"missed"`/`"unprofitable_at_size"` - a genuinely more precise finding
  than the old blanket `"insufficient_depth"`, since a real price WAS
  computed and simply wasn't good enough. The old `"insufficient_depth"`
  reason is kept as a narrower fallback for when a realistic price
  can't be computed AT ALL (either leg's ladder is completely missing/
  empty) - the one case where there's genuinely no depth information to
  decide with. `depth_notes`/`realistic_fill` are both still attached to
  the record regardless of which way the outcome lands, so the full
  diagnostic trail survives even on a "would_have_filled" verdict.
  10 changed/new tests (1107 total): the same-venue and cross-venue
  "insufficient depth" tests were split into three each - reduced-size-
  but-still-profitable (now `would_have_filled`), genuinely
  `unprofitable_at_size` (a hard price jump past the first couple
  contracts), and a fallback case with a leg's ladder missing entirely
  (still `insufficient_depth`) - plus the one end-to-end
  `asyncio.sleep`-based threading test updated to use an unprofitable-
  shaped ladder so it still demonstrates a genuine miss surviving the
  full scheduling chain. Live-smoke-tested against both real patterns
  from tonight's actual data (the profitable-small-size PHI@WSH shape and
  the unprofitable-large-jump DET@TOR shape) before trusting it - both
  classified correctly. Live session restarted the same evening to run
  the fix.
  **FIRST FULL-NIGHT READ WITH EVERY FIX ACTIVE, 2026-09-16** (Michael
  declined the Kalshi demo-environment order-placement check as the next
  step ("it is weird"), so this session used the accumulated live data
  instead — the previous "not yet run for a full live game night" gap
  above). Analyzed `data/live_windows_20260915.jsonl` — the CURRENT
  session, started 2026-09-15 18:20, so unambiguously after every fix in
  this bullet (stale-flags, window-merging, stale-per-venue-ingest-flags,
  trade-freshness, price-proximity, depth/sweep-cost) was already live,
  unlike the 9/11-9/13 capture files, which straddle some of those fixes
  being deployed mid-run. ~17h, all four sports/35 families on the shared
  socket pair: 11,402 window closes (97.7% flagged - consistent with
  every prior night), 11,909 `simulated_execution` verdicts (1,060
  `would_have_filled`). Cross-referencing those against the window's OWN
  flag state (not just the simulated fill outcome) matters here: 955 of
  the 1,060 were on a FLAGGED window - the sweep-cost sim says the size is
  there, but the quote itself is a live DISAGREEMENT/staleness candidate,
  exactly the pick-off risk this whole flag system exists to catch.
  **Only 10 were on a genuinely unflagged window - and all 10 were the
  SAME underlying market recurring**: `mlb|2026-09-15|SF@STL`,
  `kalshi:SF@0.94 + polymarket_us:STL@0.025`, ~3.2% net edge, kalshi WS
  size ~7 contracts. Toggled between flagged (STALE QUOTE, no trade in
  5-30s) and unflagged (a real trade just ticked through) repeatedly over
  ~65 minutes near the end of a clearly-decided game before the market
  closed - a thin, late-game, heavily-lopsided "cheap longshot leg", the
  exact shape already named in Known Gaps step 6 and seen on prior
  nights (CIN@MIL/BAL@TOR) - fresh confirmation with the now-fully-fixed
  stack, not a new phenomenon. **One thing this session deliberately did
  NOT do**: the older 9/11-9/13 files contain two much bigger-looking
  numbers (a 26%-edge/56-minute MLB window and a 65.7%-edge/190s F5-
  winner window) that were excluded from this analysis rather than
  reported as new findings - the 65.7% figure exactly matches the
  ALREADY-DIAGNOSED stale-flags-bug example earlier in this same bullet
  (same night, same edge, same mechanism), and the other shares its
  pre-fix timing, so both are almost certainly the same class of
  artifact, not real signal. Separately, `data/ev_live_windows_
  20260916.jsonl` (+EV in-game, only ~7h old at analysis time, started
  this session) showed 0/30 closed windows unflagged - every one flagged
  for single-book low-confidence sharp consensus - consistent with the
  standing "no +EV edge proven yet" gate, small sample. **Bottom line**:
  the now-fully-fixed detection stack, run for a genuinely full night,
  still finds only rare, small, thin-size opportunities - not zero (the
  bug-fix work was real and mattered), but nothing resembling a
  dependable, sizeable edge. Order-placement verification is on hold
  (Michael declined the Kalshi demo route) - this is the honest current
  state of "is there anything to place an order on yet": still no.
- `bot/live_report.py` — the after-the-fact digest for a
  `live_detector` run, same two-step pattern as `report.py`/`ws_capture.py`/
  `ws_crosscheck.py` (run live, then summarize). A "close" event already
  carries everything about its window (peak edge, duration, the peak
  combo's prices/size, flags); an "open" with no matching "close" means the
  window was still running when the log ends. `python -m bot.live_report
  data/live_windows_*.jsonl`.
- `bot/polymarket_orderbook.py` — local replica of one PM US market's book
  from a `marketData` WS message. Confirmed against live data (2026-09-10):
  a WS message was diffed against REST `GET /markets/<slug>/book` for the
  same market — identical shape, and it's a FULL snapshot each time (no
  delta/seq protocol, unlike Kalshi). The book quotes the AWAY ("long")
  token: `long_ask()` = away price, `short_ask() = 1 - long_bid` = home
  price — the same complementary-price idea as Kalshi's YES/NO, verified
  to the cent against a live REST bbo (`bestAsk`==`longQuote`,
  `1-bestBid`==`shortQuote`). `qty` is contract count (confirmed against
  the book's own `sharesTraded`/`notionalTraded`).
- `bot/polymarket_ws.py` — Polymarket US market-data WS (SDK
  `client.ws.markets()`, `wss://api.polymarket.us/v1/ws/markets`). Needs
  the Ed25519 developer key (`POLYMARKET_US_KEY_ID` / `_SECRET_KEY`) — set
  up and `--check` passed live 2026-09-10. `PolymarketOrderBookStream`
  keeps a live `OrderBook` per market slug. `python -m bot.polymarket_ws`
  writes one row per team per top-of-book change to
  `data/polymarket_ws_<date>.jsonl`, in the SAME field names
  `bot/kalshi_ws.py` uses (price in cents as `yes_ask_c`, sized
  `yes_ask_qty`) so `bot/ws_capture.py` reads either venue's capture with
  no changes.
- `bot/ticker_parser.py` / `bot/auto_matcher.py` / `bot/event_mapping.py`
  — **not on the live path.** `ticker_parser` is the old single-ticker
  parser; `auto_matcher` the general non-sports matcher; `event_mapping`
  the old hand-curated list. Kept for reference only.
- `bot/risk_manager.py` — hard caps: max trade size, max daily loss
  (kill switch), max concurrent positions. The executor cannot bypass it.
- `bot/executor.py` — `execute_matched_opportunity()`: recheck both
  contracts → send both legs → handle leg failure. Refuses outright to
  touch a flagged `MatchedGame`. `_place_kalshi_order` /
  `_place_polymarket_order` are `NotImplementedError` — Kalshi needs
  API-key request signing (same signer as its WebSocket); Polymarket US
  needs an Ed25519 key from polymarket.us/developer + the SDK's
  `orders.create`.
- `bot/db.py` — SQLite. `price_snapshots` + `opportunities` (arbs over
  threshold) + **`game_evals`**: one row per matched game per cycle —
  best-combo economics (`net_edge`, usually negative), Kalshi ask size,
  all four asks, `game_period` (PM US live state), flags. The dataset for
  the DRY_RUN decision. Override the path with `ARB_DB_PATH` to keep
  separate runs apart. `total_evals` / `spread_evals` / `f5_winner_evals` /
  `f5_total_evals` / `f5_spread_evals` (added 2026-09-11) are the same
  shape for the other five market families, kept as SEPARATE tables rather
  than folded into `game_evals` — matches every other market-family
  addition in this codebase (its own ingest/match/arb functions, never
  sharing a function or a table with moneyline) so this couldn't touch
  `game_evals` or `bot/report.py`'s existing moneyline analysis.
- `bot/report.py` — `python -m bot.report [--db ...]` reads `game_evals`:
  edge distribution, contiguous-cycle "episodes", and **venue-disagreement
  windows** classified converged (venues re-agreed → real lag) vs
  persisted, with whether the cheap quote moved (live) or was frozen
  (stale). Pre-game 1h run (2026-09-09, ~24k obs): best net edge ever
  **-1.3¢**, zero positive, prices barely moved — pre-game arb is dead
  after fees. In-game is the open question.
  **DATA-QUALITY ISSUE found 2026-09-11/12, first full in-game run across
  all six market families (~4.5h, 209 cycles, `data/gameday_2026-09-
  11.db`): Kalshi's `yes_ask_size_fp` field (REST) is NOT a trustworthy
  fillable-size signal FOR MLB SPECIFICALLY.** Root-caused, not just
  flagged: checked the same field across other Kalshi categories
  (NFL, NBA, Fed rate, CPI, NYC weather) and every one of them looks
  completely normal (size-to-open-interest ratios ~0-13x); only the MLB
  series (`KXMLBGAME`/`KXMLBTOTAL`/`KXMLBSPREAD`/`KXMLBF5*`) show the
  problem, with MEDIAN ratios of 13-125x and worst cases over 1,000,000x.
  Confirmed this is NOT a bug in this codebase's parsing: a live market's
  `yes_ask_size_fp` matches its own `/orderbook` endpoint's resting
  quantity at that exact price level to the decimal — the number really
  is what the API returns, faithfully read. Most likely explanation
  (not provable from outside, but the evidence fits): this environment's
  MLB markets specifically carry synthetic/seeded liquidity depth that
  doesn't represent real fillable size — plausible given this whole
  project is MLB-focused. Whatever the exact cause, the practical
  takeaway is settled: **trust `bot/live_detector.py`'s WebSocket-derived
  sizes (median ~1-2 contracts that night — consistent with every prior
  finding in this project), never this report's REST-derived ones.**
  `report.py` now prints an explicit warning banner right under its
  header on every run, and appends a caveat to the "N clean executable
  episode(s)" verdict line specifically, so this can't be missed by
  accident again — see `_SIZE_WARNING` in `bot/report.py`.
- `bot/main.py` — the loop: each cycle `mlb_ingest.ingest()` →
  `mlb_matcher.match_games()` → snapshot prices + `game_evals` for every
  matched game → log + (DRY_RUN) simulate any arb. No hand-maintained list.
  **Totals and spread wired in 2026-09-11** (`_poll_totals`/
  `_poll_spreads`, same ingest → match → snapshot → `total_evals`/
  `spread_evals` shape) but MONITOR ONLY — `bot/executor.py` only knows how
  to recheck/send moneyline legs (it's built around
  `polymarket_client.get_moneyline_bbo` and away/home orientation), so a
  total/spread opportunity is logged (`opportunities` table, unchanged
  schema, generic enough to hold any leg shape) but never handed to the
  executor. Live smoke-tested end-to-end 2026-09-11 (one real cycle: 45
  moneyline + 45 total + 59 spread evals written, 298 price snapshots, 0
  crashes, 0 opportunities — matches the "no pre-game edge" result already
  established for all three). **F5 winner/total/spread wired in the same
  way, same day** (`_poll_f5_winners`/`_poll_f5_totals`/`_poll_f5_spreads`
  → `f5_winner_evals`/`f5_total_evals`/`f5_spread_evals`), also monitor
  only, also live smoke-tested (one real cycle: 44+69+92+69+115+46 = 435
  evals written across all six MLB market families, 870 price snapshots,
  0 crashes).
- `tests/` — pytest suite (543 tests) + captured real API responses in
  `tests/fixtures/`. Run `python -m pytest`. `test_mlb_ingest.py` /
  `test_mlb_matcher.py` / `test_mlb_resolution.py` / `test_report.py` are
  deliberately adversarial (non-open markets, same-city teams, date
  disagreements, non-moneyline markets, doubleheaders, price disagreement,
  underdog-price disagreement, rules drift, converge-vs-persist windows).
  The totals sections of `test_mlb_ingest.py` / `test_mlb_matcher.py` /
  `test_mlb_resolution.py` / `test_arb_scanner_mlb.py` add: bad rules text,
  a line disagreeing between `rules_primary` and `floor_strike`, a
  non-"greater" strike_type, and — the one that matters most — two
  different lines on the same real game never getting matched. The spread
  sections of the same four files add the analogous case for run lines (two
  different TEAMS on the same line/game never getting matched), plus the
  one specific to spread: Polymarket US fixtures built in BOTH physical
  orientations (covering team on the long side, and on the short side) to
  prove the pos/neg decode doesn't just default to "long is always Yes".
  The F5 sections of the same four files add: the same pos/neg-both-
  orientations case for F5 spread, a team-outcome-vs-tie-outcome collision
  case for F5 winner (two different propositions on the same game must
  never match even though they share a team pair and date), a slug/
  description tie-vs-team disagreement reject, and resolution-check
  templates tested separately for the team case and the tie case (the
  expected wording genuinely differs between them). The team total/extras
  sections add: both PM fixtures built for the home-team-anchored AND
  away-team-anchored case (proving `long`-is-always-Yes holds either way,
  since there's no pos/neg gotcha to lean on here), and a dedicated
  extras case proving the resolution check wants "two days" specifically
  and flags the more common "two weeks" phrasing as drift if it shows up
  on this one market by mistake.
  `test_cfb_teams.py` covers the name resolver: the St./State rule, its
  one deliberate exception (Nicholls), every alias found empirically, and
  a same-key collision check across similarly-named schools. `test_cfb_
  ingest.py` / `test_cfb_matcher.py` / `test_cfb_resolution.py` /
  `test_arb_scanner_cfb.py` mirror the MLB adversarial pattern for CFB's
  five families, with the two CFB-specific gotchas covered directly:
  spread's covering team decoded via mascot self-match in BOTH physical
  orientations, and team total's description-names-the-school-not-the-
  mascot case; plus overtime's ladder-vs-single-Polymarket-US-line
  match_key test and its "two days, not two weeks" resolution check.
  `test_live_detector_cfb.py` covers each `LiveCfb*` class's own
  `update_kalshi`/`update_polymarket` wiring (spread's `cover_is_long`
  decode in both orientations) - the shared window/stale-size/stale-flags
  state machine is already covered by `test_live_detector.py`'s MLB tests
  and isn't re-derived. `test_nfl_teams.py` covers the 32-team roster:
  the bare-city/code-mascot/full-name alias agreement, the two ambiguous
  cities (New York, Los Angeles) resolving via their disambiguating
  letter while the bare city alone correctly stays unresolved, and
  Polymarket US's abbreviation forms. `test_nfl_ingest.py` /
  `test_nfl_matcher.py` / `test_nfl_resolution.py` /
  `test_arb_scanner_nfl.py` mirror the same adversarial pattern for NFL's
  five families, with NFL's own specifics covered directly: both the
  "Pro Football"/"professional football" wording variants, the total
  family's known-ambiguous-bare-city reject case, the tie-handling
  resolution clause (missing from either venue gets flagged), and
  overtime's no-`line`-field shape (asserted directly, so a future
  accidental copy-paste from CFB's ladder-shaped overtime would fail
  loudly).
  `test_kalshi_orderbook.py` / `test_kalshi_auth.py` / `test_kalshi_ws.py`
  cover the YES/NO ask inversion, PSS signing, and stream seq-gap routing.
  `test_polymarket_orderbook.py` uses a real captured message as its
  fixture; `test_polymarket_ws.py` / `test_ws_capture.py` cover stream
  routing and the transient-vs-sustained move classifier.
  `test_ws_crosscheck.py` covers ticker-to-game matching (including the
  same-team-pair-different-day case that broke it once), the as-of join,
  and window/REST-visibility detection. `test_live_detector.py` covers
  live book updates feeding into a MatchedGame's `.ask` fields and the
  window open/peak/close state machine, plus (added 2026-09-11) the totals/
  spread analogues — including the spread case that matters most here too:
  Polymarket US book updates applied in BOTH `cover_is_long` orientations,
  so a bug that silently inverted which physical side is "cover" would
  fail these tests, not just the happy path. `test_live_report.py` covers
  open/close event pairing, including the still-open-at-log-end case.
- **Tennis (ATP + WTA) — a FOURTH SPORT, added 2026-09-14** (Michael:
  "can we expand it into tennis now since all the other markets are
  close... expand into all the tennis market and double check with all
  the fix and stuff"). Built through every layer this project has —
  ingest, resolution review, matcher, fee/arb math, tests, the
  `bot/main.py` polling loop, AND `bot/live_detector.py` real-time
  streaming — in ONE pass, wiring streaming in the SAME cycle it was
  built rather than deferring it (the lesson from the NFL 1st Half/
  periods coverage-gap incident: a deferred streaming wire-in is exactly
  what let that gap grow before anyone noticed). **Scope, stated
  explicitly**: lawn tennis only (NOT table tennis — a completely
  different Kalshi category despite the name), singles only (doubles is
  out of scope this pass), six CORE families confirmed live to exist on
  both venues: match winner (the anchor), game total, game spread, set
  winner (per set, 1-5), set spread, total sets. Every prop/futures
  market (aces, exact score, rankings, "player to reach round",
  tournament-winner futures, per-tournament brackets) is deliberately out
  of scope, the same way every sport here excludes props on its first
  pass.
  **CONFIRMED LIVE ASYMMETRY, not a bug**: WTA has NO Kalshi series for
  game spread / set spread / total sets at all (`GET /series/
  KXWTAGSPREAD` → 404, confirmed directly) even though Polymarket US
  lists all six types for both tours — those three families simply never
  produce a WTA match, expected and documented, not a code gap.
  **Player-name resolution needed a THIRD design**, different from both
  precedents: `bot/mlb_teams.py`'s hand-typed roster doesn't scale to
  thousands of active players, and `bot/cfb_teams.py`'s abbreviation-
  substitution rule doesn't apply (neither venue abbreviates tennis
  player names systematically). `bot/tennis_players.py`'s `resolve()` is
  a first-name+last-name reduction instead — confirmed live against
  every ATP+WTA player name in currently-open Kalshi matches (39 of 42
  resolved on an exact normalized match; the 3 that didn't were
  INCONSISTENT middle-name handling in BOTH directions — "Nauhany
  Vitoria Leme Da Silva" vs "Nauhany Leme Da Silva" drops a middle name,
  but "Carolina Alves" vs "Carolina M. Alves" ADDS one — no single
  "always drop" rule would cover both, but first+last handles all three
  at once). Never trusts Kalshi's 3-letter ticker player code (e.g.
  "-ZVE") as an identifier — a real surname-prefix collision risk — the
  literal `rules_primary` sentence is always parsed for the full name
  instead.
  **Match winner's "&lt;p1&gt; vs &lt;p2&gt;" clause is SURNAMES ONLY,
  confirmed live**, unlike every other family (which uses full names) —
  so match winner (and set winner, which shares this shape) groups
  Kalshi's two sibling per-player markets by `event_ticker`, mirroring
  `mlb_ingest.normalize_kalshi_event()`'s grouping, rather than parsing
  the second player from that clause.
  **The pos/neg-reads-backwards spread gotcha strikes a fourth time,
  confirmed live, same shape as MLB/CFB/NFL**: Polymarket US's game/set
  spread slugs anchor on one player with a pos/neg suffix that does NOT
  reliably mean "this market is about the anchor" — decoded the same
  safe way as every prior sport, by parsing the literal `description`
  text and comparing against the market's own physical sides
  (`subject_is_long`, the tennis-specific name for `cover_is_long`).
  **A genuinely new scheduling wrinkle no team sport has**: tennis
  matches get bumped between days within a tournament far more routinely
  than a fixed kickoff time (order-of-play changes, rain delays, the
  preceding match running long) — confirmed live via a real match whose
  Polymarket US event slug read "...-2026-09-13" (fixed at creation)
  while its live `startTime` had moved to "2026-09-14T19:30:00Z", a full
  calendar day later, confirmed as a genuine reschedule (not a UTC/ET
  artifact) via the event's own two-day-apart `createdAt`/`updatedAt`
  timestamps. Every other sport here hard-rejects a ticker/slug-vs-
  actual-date disagreement; tennis does NOT (it would reject the large
  majority of real open matches) — the current live date is used as
  canonical, the original ticker/slug date only as a flag, never a
  reject.
  **THE MOST IMPORTANT FINDING OF THIS BUILD — a real, confirmed
  resolution-rule mismatch, not a rare tail risk like MLB's rainout
  handling**: when a player RETIRES mid-match, Polymarket US's
  match-winner rule is a clean, deterministic "the opponent will be
  recorded as the winner" (confirmed live from the market's own
  settlement text). Kalshi's own `contract_url` for KXATPMATCH/
  KXWTAMATCH is BROKEN — it points at a file literally titled
  "ACHIEVEMENTS Amendment" in its own PDF metadata (confirmed via
  `pdftotext`), not a tennis document at all. The closest verified
  official document (Kalshi's TENNISSETWINNER contract-terms PDF,
  downloaded and read directly, since the SDK/WebFetch couldn't extract
  its text — `pdftotext` could) states retirement resolves to "the last
  fair price AS DETERMINED AT THE SOLE DISCRETION OF THE EXCHANGE" — a
  discretionary estimate, not a guaranteed $1.00. Every OTHER Kalshi
  tennis PDF checked (TOTALGAMES/GAMEDIFF/WINMARGIN/TOTALSETS) uses the
  same mechanism. Tennis retirements are NOT rare (real, ongoing
  frequency across both tours, not a once-a-season rainout), so this is
  NOT treated as accepted small tail risk the way MLB's postponement/tie
  divergence is — **match winner should be treated as monitor-only
  indefinitely**, a decision distinct from, and in addition to, the
  standard "no sport has proven a real edge yet" gate every family here
  is under. Confirmed, by contrast, that the OTHER five families (game
  total, game spread, set winner, set spread, total sets) share the SAME
  "settle definitively if already decided before the retirement, else
  fair price" template on BOTH venues — only match winner is the
  outlier. See `bot/tennis_resolution.py` for the full writeup;
  `match_resolution_flags()` deliberately does NOT flag this per-match
  (it's true of every match, so a permanent flag on 100% of rows would
  be noise) — it only checks the KNOWN template hasn't drifted further,
  same narrow job every other sport's resolution-drift checker does.
  **A genuinely new per-set wrinkle**: Kalshi lists TWO markets per
  (match, set) — one per player, sharing an event_ticker that embeds the
  set number — while Polymarket US lists ONE market per (match, set),
  anchored on one specific player (confirmed live: both physical
  marketSides carry the SAME team tag, "long is always Yes" shape like
  team_total elsewhere) — the other player's identity is bridged via the
  event's own `teams` list (`_pm_players()`), the same bridge CFB/NFL use
  for team-tagged-on-one-side-only families.
  **Built as ONE parametrized module PER SHAPE (not per family x tour)**,
  the same justified exception `bot/nfl_periods.py` established: ATP/WTA
  wording was confirmed byte-parallel modulo player names, and Kalshi's
  nine real series all follow one mechanical `KX<TOUR><SUFFIX>` naming
  rule (verified against all nine, not assumed) — `bot/tennis_ingest.py`
  parametrizes by `tour` throughout, and further shares ONE
  implementation across `unit` ("games"/"sets") for the two totals and
  two spread families, since the wire shape is identical either way.
  `bot/db.py` uses FOUR shared tables (one per shape, `tour` + `unit`
  columns) instead of twelve near-identical ones, matching
  `bot/nfl_periods.py`'s own precedent for this kind of departure from
  the usual one-table-per-family rule. `bot/live_detector.py`'s
  `LiveTennisMatch`/`LiveTennisTotal`/`LiveTennisSpread`/
  `LiveTennisSetWinner` (four classes covering all six families, same
  reasoning) join the SAME shared dispatch maps and one pair of
  WebSocket connections every earlier family already used.
  Files: `bot/tennis_players.py` (name resolver), `bot/tennis_ingest.py`
  (`TOURS`, `NormalizedMatch`/`NormalizedTotal`/`NormalizedSpread`/
  `NormalizedSetWinner`, the `normalize_kalshi_*`/`normalize_polymarket_*`/
  `ingest_*` functions), `bot/tennis_matcher.py` (`MatchedMatch`/
  `MatchedTotal`/`MatchedSpread`/`MatchedSetWinner`, `match_*()` + the
  re-callable `*_flags()` functions, same stale-flags-safe pattern as
  every other sport), `bot/tennis_resolution.py` (the retirement-mismatch
  writeup + the four drift-only checks). `bot/polymarket_client.py`:
  `TENNIS_MATCH_TYPE`/`TENNIS_GAME_TOTAL_TYPE`/`TENNIS_GAME_SPREAD_TYPE`/
  `TENNIS_SET_SPREAD_TYPE`/`TENNIS_TOTAL_SETS_TYPE`/
  `TENNIS_SET_WINNER_TYPES`, `list_tennis_*()`. `bot/config.py`:
  `POLYMARKET_US_TENNIS_ATP_SERIES_ID`/`_WTA_SERIES_ID` (16/17, confirmed
  live via `client.series.list()` — no guessable id pattern the way MLB/
  CFB/NFL have), `KALSHI_TENNIS_FEE_COEF`/`POLYMARKET_TENNIS_FEE_COEF`
  (fee_multiplier 1 confirmed live for all nine real Kalshi series, same
  full 0.07 base as CFB/NFL; Polymarket US `feeCoefficient: 0.06`,
  identical to every other sport). `bot/arb_scanner.py`:
  `compute_tennis_fees()`, `check_matched_tennis_match/_total/_spread/
  _set_winner()`, `best_tennis_*_combo()`. 66 new tests (963 total) across
  `test_tennis_players.py` (the first+last reduction on all three real
  cases, a documented-not-hidden collision-risk test), `test_tennis_
  ingest.py` (cross-venue match_key agreement for all four shapes, the
  scheduling-quirk flag-not-reject regression, BOTH spread orientations,
  set-1-vs-set-2 never colliding), `test_tennis_matcher.py`,
  `test_tennis_resolution.py` (template-silent + drift-detected for both
  match winner and the shared total/spread/set-winner template),
  `test_arb_scanner_tennis.py`, and `test_live_detector_tennis.py`.
  **Live-verified 2026-09-14** (real currently-open matches, not
  fixtures): WTA match 21+62→11 matched, WTA game total 39+138→4 matched,
  WTA set winner 42+42→22 matched, WTA game/set spread and total sets
  correctly 0-matched (the confirmed Kalshi-WTA asymmetry above, not a
  bug); zero non-benign ingest rejects, zero match-rejects across every
  family checked. ATP was 0/0 across every family at verification time —
  confirmed genuinely off-cycle (KXATPMATCH itself had 0 open markets,
  not a code issue). A full `_ingest_all()` + `run()` dry run reached the
  point of opening both WebSocket connections cleanly before failing on
  a missing Kalshi credential in this sandboxed dev environment (not a
  code bug, same as every other family's smoke test here).
  **One honest limitation of this verification pass**: extensive live
  testing during this build tripped Polymarket US's Cloudflare rate
  limit (a temporary ban, confirmed via a direct `bbo()` call returning
  a literal "you are being rate limited" page) partway through, which
  had NOT cleared by the end of the session — so the live-verified match
  counts above are real and solid (ingest/match/decode logic, confirmed
  against real bid/ask data before the ban hit), but a full price-level
  re-check across ALL six families with live asks flowing is still owed
  once the ban clears — the next `python -m bot.main` or
  `python -m bot.live_detector` run will surface it immediately if
  anything was missed. No arb-edge conclusion drawn for tennis yet, same
  standing gate as CFB/NFL.

## Known gaps / next steps, in the order they were being tackled

1–4. ~~team data / matcher rework / resolution+fees / pivot to PM US~~ — done.
5. ~~Instrument the dry run + evaluation report~~ — done. Ran 1h pre-game
   at ~6s polling: **no arb, ever** (best net -1.3¢ / 24k obs), and
   pre-game prices barely move, so streaming wouldn't help the pre-game
   case. **The pre-game cross-venue moneyline arb does not exist after
   fees** — that's a settled result.
6. **In-game — partial result (2026-09-09, 1h in-game run, ~4.8k in-progress
   obs).** In-game is NOT dead like pre-game (best net +16.8¢; 476 rows above
   break-even vs 0 pre-game). BUT: the fat edges (5-17¢) are ALL
   venue-disagreement flags, and of the 21 profitable disagreement windows,
   19 had the cheap quote FROZEN (gap closed by the other venue moving to it
   → the cheap quote was stale/unfillable, a pick-off). Median window life
   ~6s = one poll cycle. The only clean (venues-agree) edges were ~1-4¢ on
   thin late-inning longshot legs — 3 games in an hour. Verdict: nothing
   here is executable with ~6s REST polling. The open sub-question: are the
   frozen cheap quotes truly phantom, or just faster than REST? → needs
   streaming to answer.
7. **Streaming — first real cross-venue result, 2026-09-10.** Both venues
   built + credentialed (kalshi_ws.py / polymarket_ws.py, `--check` passed
   live). First live capture (~44 min, mid-evening, mostly PRE-game markets
   for games 1-3 days out + one game actually in progress, PIT@CWS) hit two
   real bugs worth remembering:
   - Kalshi's wire format didn't match the docs at all (`price_dollars`/
     `delta_fp` decimal strings, not `price`/`delta` ints; snapshot levels
     under `yes_dollars_fp`/`no_dollars_fp`, not `yes`/`no`). Wrong delta
     field crashed loudly (good); wrong snapshot key name did NOT crash -
     it silently produced an empty book. Fixed both in kalshi_ws.py against
     real captured messages (now regression tests).
   - `bot/ws_crosscheck.py`'s first version keyed games by (away, home)
     only and merged 3 different days of the same team-pair's series into
     one fake, "persistently disagreeing" combined game - producing a
     huge, exciting-looking, totally fake edge. Caught by checking whether
     any team-pair ticker blob spanned multiple dates (it did, for nearly
     every matchup) before reporting the result. Fixed by keying on
     (date, away, home).
   **Result after both fixes, across 47 real games (46 pre-game + 1 live
   in-progress, PIT@CWS):** the 46 pre-game games never cleared
   `MIN_ARB_EDGE` even ONCE at tick resolution - reconfirms step 5's
   pre-game finding, now at finer granularity and a 3-day/47-game sample
   instead of 6s snapshots. The ONE live in-progress game found one
   genuinely credible window: +3.2c net, 35s, ~968 contracts of resting
   size - real money, would have cleared fees, AND a 6s REST poller would
   also have landed inside it (not a streaming-exclusive catch). The same
   game also showed much bigger-looking edges (+8.3c, +14.5c) that are
   almost certainly not real: resting size of only 1-22 contracts, i.e., a
   one-lot quote, not tradeable at any real scale.
   n=1 live game was nowhere near enough to conclude anything, so instead
   of capturing more files to analyze after the fact, built the live
   version: `bot/live_detector.py` (2026-09-11) runs both streams together
   and recomputes + logs each game's edge the instant it changes, using
   the real production matcher (see Architecture) rather than a third
   hand-rolled ticker parser. 152 tests. A startup smoke test against real
   (off-hours, ~3am) data confirmed the matching/ticker-wiring works
   end-to-end; Polymarket US had 0 open games at that hour (Kalshi still
   had 45) — not a bug, just off-hours market availability, matches
   the pattern already seen (PM markets seem to populate later than
   Kalshi's). `bot/live_report.py` (2026-09-11) closes the loop with the
   after-the-fact digest every other tool here has (run live, then
   summarize) — 163 tests. NEXT: run `python -m bot.live_detector` during
   actual live games, then `python -m bot.live_report
   data/live_windows_*.jsonl` — replaces the two-terminal
   capture+ws_crosscheck workflow for future game nights. Only build a
   combined AUTOMATIC detector-to-execution path once several live nights
   show the ~35s/$968/3.2c window is representative, not a one-off.
8. **Real order placement — code built 2026-09-15/16, Polymarket half
   live-verified 2026-09-16; Kalshi half still needs Michael's action.**
   `_place_kalshi_order`/`_place_polymarket_order` in `bot/executor.py` are
   now real implementations (built at Michael's explicit request, ahead of
   step 6's "real edge" gate the same way CFB/NFL/tennis were — see the
   "Not a numbered step" note below). Kalshi's built from two independently
   cross-checked docs.kalshi.com fetches; Polymarket US's from the
   installed `polymarket-us` SDK source directly. Security-reviewed (5 real
   bugs found and fixed, including a naked-position exception-handling gap
   and a repeated-execution dedup gap — see `RiskManager.executed_game_keys`
   and `execute_matched_opportunity`'s per-leg try/except). 1158 tests.
   **Still entirely gated behind `config.DRY_RUN=True`, untouched.**
   Both functions were built UNVERIFIED against any live/sandbox call —
   until this step, real credentials had never actually been used to send
   a request, since even a "test" order sent to PRODUCTION risks real
   money the moment DRY_RUN is off. Two verification tools follow the
   executor's own docstring guidance on the safe next step:
   - `bot/kalshi_demo_check.py` (built, NOT yet run) — points the REAL
     `_place_kalshi_order` at Kalshi's separate demo environment
     (`external-api.demo.kalshi.co`, mock funds) for one process only,
     restoring config afterward. **Blocked on Michael**: needs a separate
     signup at demo.kalshi.co and `KALSHI_DEMO_API_KEY_ID`/
     `KALSHI_DEMO_PRIVATE_KEY_PATH` added to `.env` (config.py already has
     the scaffolding) — this is an account-creation step outside what an
     agent can do; nothing to build until those credentials exist.
   - `bot/polymarket_preview_check.py` (built AND live-verified
     2026-09-16) — reuses the REAL `_build_polymarket_order_request()`
     (extracted from `_place_polymarket_order` as its own pure function
     specifically so this script and production share the exact payload
     logic, not a parallel copy) and feeds it into the Polymarket US SDK's
     `orders.preview()` — confirmed via the installed SDK source
     (`polymarket_us/resources/orders.py`, `POST /v1/order/preview`) to
     evaluate a real order against the live matching engine WITHOUT
     executing it, so it's safe to run with the same production
     `POLYMARKET_US_KEY_ID`/`_SECRET_KEY` every other Polymarket process
     here already uses — no new credentials needed, unlike the Kalshi
     side. **Live result**: Polymarket's real engine accepted the exact
     payload `_place_polymarket_order` builds (a real NFL moneyline
     market, `intent=ORDER_INTENT_BUY_LONG`), returned
     `state=ORDER_STATE_PENDING_NEW`, and correctly resolved `long` to the
     AWAY team (`outcome: "Lions"`, `team.ordering: "away"` for DET@BUF) —
     confirming the long=away convention this whole codebase relies on
     holds at the real order layer too, not just market data. One real
     infrastructure finding while running this: the project's OWN
     always-on bots (`bot.main`/`live_detector`/`ev_main`/`ev_live`, all
     polling Polymarket continuously) had already rate-limited (Cloudflare
     429) the specific `markets.bbo()` endpoint by the time this ran — the
     script works around it by reading the raw events listing for a market
     slug (uncontended) and falling back to a placeholder price if a live
     ask can't be fetched, since this script tests order CONSTRUCTION
     validity, not a real edge. Independently re-verified live via
     docs.kalshi.com search (2026-09-16, this session) that Kalshi's V2
     `side` field really is `bid`(buy yes)/`ask`(sell yes at `1-price`)
     with no separate action field, matching what was already built —
     also surfaced `reduce_only` as a real V2 field (caps an order by
     current position), the right primitive for step 9's unwind logic
     below.
9. **Leg-failure recovery — ALERT-ONLY built 2026-09-16, then AUTOMATED
   UNWIND added on top the same day.** Asked Michael directly rather than
   guessing (an unwind's actual behavior — cross the spread to guarantee
   a fill vs. a limit attempt, retry policy, alert-only vs. auto-execute —
   is a real risk-tolerance decision affecting his money, not just
   plumbing, the same discipline this file already applies to flipping
   DRY_RUN itself). His first answer: alert-only for now. So
   `execute_matched_opportunity`'s two LEG FAILURE branches record the
   full picture via `executor._record_naked_position()` ->
   `db.log_naked_position()` into `bot/db.py`'s `naked_positions` table
   (platform/ticker-or-slug/side/price/size for BOTH the leg that filled
   and the leg that didn't) — a DB write failure is caught and logged but
   never suppresses the LegFailure raise above it. `python -m bot.naked_
   positions` lists every currently-open one in a directly-actionable
   format and `--resolve <id>` marks one closed once Michael has done
   that manually.

   **Later the same day, a separate conversation with Michael** (after
   order placement itself had just been verified end-to-end - see the
   "Real order placement" section below) asked directly: "actually,
   build automated unwind too" - explicitly reopening the earlier
   answer, not overriding it silently. Built as a genuine ADDITION, not
   a replacement: the naked_positions alert record is still written
   first, unconditionally, exactly as before - automated unwind is the
   fallback attempted on top of that alert, not instead of it.
   `executor._unwind_kalshi_position()`/`_unwind_polymarket_position()`
   finally use the two primitives identified but left unused when the
   alert-only version was built:
     - Kalshi has no dedicated "close position" endpoint, but Create
       Order V2's `reduce_only` flag (confirmed live via docs.kalshi.com)
       makes an ordinary opposing order safe to use for this - the
       exchange itself caps the fill at whatever is ACTUALLY held, so
       requesting more than needed (the unwind deliberately does, for
       safety margin) can't flip a naked long into a naked short by
       mistake. Reuses `_place_kalshi_order(ticker, "no", ...,
       reduce_only=True)` directly (side="no" already means "sell yes"
       in this function's own vocabulary) rather than a new order-
       construction path. Priced off a FRESH `yes_bid` minus
       `config.UNWIND_KALSHI_SLIPPAGE_CENTS` (default 5c) - deliberately
       aggressive, since eliminating naked exposure fast matters more
       than getting a good exit price.
     - Polymarket US has a dedicated `orders.close_position()` endpoint
       (confirmed via the installed SDK's own type stubs) that needs
       only a market slug - no side/size computation to get wrong at
       all. Bounded by a `slippageTolerance` built from a fresh bbo
       (`config.UNWIND_POLYMARKET_SLIPPAGE_BIPS`, default 1000 = 10%,
       generous on purpose) when that fetch succeeds, omitted (not
       blocked) when it doesn't - attempting the close still matters
       more than bounding its price precisely.
   **Verified independently, not just trusted from either close
   response** - `_unwind_polymarket_position()` immediately follows its
   close with a real `portfolio.positions()` call
   (`_remaining_polymarket_position()`) to confirm the position is
   ACTUALLY flat afterward, the same "check a second, independent
   source" discipline this project used to verify the real Kalshi order-
   placement fill (see the balance-delta + positions-endpoint cross-
   check in the "Real order placement" section) - a `None` result from
   that check (couldn't be determined) is treated as NOT confirmed
   closed, never guessed away. `_resolve_via_unwind()` orchestrates both
   platforms identically: attempt the close, confirm it actually
   flattened the position, record the REAL realized loss from the round
   trip via `risk_manager.record_fill_result()` (bought at entry_price,
   sold at exit_price - usually a small loss from spread + fees, not a
   bug), and call the new `db.resolve_naked_position()` to mark that
   alert row resolved automatically - so most leg failures should never
   even need a human to look at `bot.naked_positions` anymore; what still
   shows up there is genuinely stuck risk (the unwind itself failed or
   only partially closed), exactly the case that tool was always for.
   `held_count` for the unwind is always the REAL `fill_count` from the
   entry order's own response, never re-derived from dollars/price - a
   missing/falsy `fill_count` skips the unwind entirely (logs "UNWIND
   SKIPPED") rather than guessing a size, the same fail-closed discipline
   as everywhere else in this project. 39 new tests (1211 total,
   including whatever the concurrent +EV-side session added the same
   day - see "Concurrent sessions") covering both venues' price/size
   computation, the positions-check confirming vs. NOT confirming a
   close, DRY_RUN being a genuine no-op, and the full integration path
   through `execute_matched_opportunity` for both a successful unwind
   (risk_manager ends with the position closed, a real small loss
   recorded) and a failed one (position stays open, exactly like the
   original alert-only behavior). **Not yet exercised against a live or
   demo fill** - there has never been a real leg failure to unwind, since
   DRY_RUN being True means both legs of every real opportunity always
   "fill" via `_dry_run_order`, so a genuine leg failure literally cannot
   happen yet - same "verify before DRY_RUN ever flips" status every
   other order-placement piece carries. `bot.main` (PID 88788, replacing
   the process running since 9/13) restarted the same session to run
   this code, smoke-tested clean with zero crashes. Also covers
   unwinding the still-open leg when a game is postponed (see
   `mlb_resolution` replay-window tail risk) — same treatment, no
   separate code path needed since a postponement-driven naked position
   looks identical to any other row in this table.
10. **More MLB markets — DONE (2026-09-11).** All three MLB market families
    (moneyline, totals, spread) now built end-to-end — ingest, resolution
    review (against Kalshi's official contract-terms PDFs, not just live
    API text), matcher, fee/arb math, polling loop, real-time streaming,
    252 tests, each layer verified against live data before moving to the
    next. Totals: best net edge -2.3¢ across every matched line, zero
    positive. Spread: best net edge +0.55¢ across 59 matched lines,
    essentially break-even. Both confirm the same pre-game conclusion
    moneyline already showed — now true for all three market types, not a
    moneyline-specific quirk. Spread needed one extra decoding step totals
    didn't: Polymarket US ties both spread directions to one anchor team
    via `pos`/`neg` naming that reads backwards from what the name
    suggests (a market labeled with team X's `pos` line actually settles
    on the OTHER team covering) — solved by parsing the market's literal
    settlement `description` text directly instead of trusting the slug,
    then matching the decoded team against the market's physical sides to
    find which one to price (see the Spread architecture bullet above).
    Wired into `bot/main.py`'s polling loop AND `bot/live_detector.py`'s
    real-time streaming (both 2026-09-11) — monitor only in both, never
    executed (see those architecture bullets for why). The staged order
    moneyline itself followed is now complete for all three: ingest/match/
    math live -> polling loop -> streaming. Only order placement (step 8)
    remains un-built, and that's deliberately gated on real evidence of an
    edge, which none of the three market types have shown yet.
11. **First 5 innings (F5) — a fourth MLB market window — DONE, full
    stack (2026-09-11).** Same three shapes again (winner/spread/total),
    scoped to the first 5 innings — see the F5 architecture bullet above
    for the full writeup, including the new 3-way (away/home/tie) shape F5
    winner needed and the real `_KALSHI_EVENT_RE` digit bug this build
    caught and fixed (silently broke the ticker-date cross-check for any
    `KXMLBF5*` series). Wired into `bot/main.py`'s polling loop AND
    `bot/live_detector.py`'s real-time streaming the same day, monitor
    only in both (same reasoning as totals/spread). 323 tests. Pre-game
    live check: all three F5 windows land in the same place as their
    full-game counterparts (near break-even, the two apparent positive
    edges seen live were both flagged venue DISAGREEMENT, not clean).
    All SIX MLB market families (moneyline, totals, spread, F5 winner, F5
    total, F5 spread) are now built through every layer this project has,
    end to end. Only order placement (step 8) remains, still deliberately
    gated on real edge evidence none of the six have shown yet.
12. **Team total and extra innings — a fifth and sixth MLB market,
    ingest/match/math/test layer DONE (2026-09-12).** Michael: "expand to
    more market in mlb then branch out to nfl." See the architecture
    bullet above for the full writeup, including the real "PM says two
    days, not two weeks" resolution-rules surprise this build found and
    confirmed live (not assumed) across every open extras market. 367
    tests. NOT yet wired into `bot/main.py`'s polling loop or
    `bot/live_detector.py`'s streaming — same next step every other
    family went through: prove this layer live first (done), then wire
    in. EIGHT MLB market families now exist at the ingest/match/math
    layer; six of the eight (all but these two) are also wired through
    the polling loop and real-time streaming.
13. **College football (CFB) — a second SPORT, ingest/match/resolution/
    math/test layer DONE (2026-09-12).** Michael: "lets do college
    football and set all these up" — substituted for the NFL branch-out
    mentioned in step 12 (noted, not blocked: the project's real gate is
    proving in-game edge exists, which building more markets doesn't
    satisfy — see the "Not a numbered step" note below, now also true of
    CFB). See the architecture bullet above for the full writeup: the
    name-based `bot/cfb_teams.py` resolver (built differently from
    `bot/mlb_teams.py` on purpose — 260+ schools vs MLB's 30 makes a
    hand-typed roster the wrong tool), the `_event_team_names()` bridge
    for market families with no team-tagged physical side, the mascot-
    vs-school-name description convention split, the `KXNCAAFOT` ladder
    shape, and FOUR real bugs this build caught and fixed by testing
    cross-venue `match_key` agreement and running against live data
    rather than trusting an ingest-only smoke test (two of them both in
    spread's covering-team decode — first the wrong marketSide field,
    then discovering the description names the team by mascot OR school
    name unpredictably). Five market families (moneyline, spread, total,
    team total, overtime). 439 tests. Live-verified: 301+117 moneylines,
    1882+1858 totals -> 674 matched pairs, 2201+3536 spreads -> 1,281
    matched pairs, 1225+667 team totals -> 167 matched pairs, 79+68
    overtimes -> 52 matched pairs — all with zero non-benign rejects.
    At the time this step was written, not yet wired into `bot/main.py`'s
    polling loop or `bot/live_detector.py`'s streaming — see step 14,
    which did that wiring the next day.
14. **CFB wired into the live path; NFL built ingest-through-arb-math —
    both 2026-09-13.** Michael: "lets now do the nfl and finish up cfb".
    CFB half: `bot/main.py`'s `_poll_cfb_*` functions and five new
    SEPARATE `db.py` tables (`cfb_*_evals`), `bot/live_detector.py`'s
    `LiveCfb*` classes joining the SAME shared MLB dispatch maps/socket
    pair (eleven market families on one pair of sockets now) — see the
    CFB architecture bullet above for the full wiring writeup, including
    the live smoke test's off-hours 0-Polymarket-US-CFB-matches result
    (expected, not a bug - PM CFB markets populate later than Kalshi's,
    same pattern already seen for MLB). NFL half: same ingest -> match ->
    math build CFB went through a day earlier, same 5-family shape,
    landing with ZERO bugs needed on the first live pass (a sign the
    accumulated MLB/CFB pattern knowledge is paying off) - but still
    surfacing genuinely new things checking live data first caught: a
    real team-name design mistake (a "match mascots only" first draft
    broke immediately on Kalshi's bare-city-name convention, rewritten
    before it reached a test file), the tie-handling resolution clause,
    and NFL overtime's simpler single-yes/no shape vs CFB's ladder. See
    the NFL architecture bullet above for the complete writeup. 526 tests
    total. At the time this step was written, NFL was not yet wired into
    either live path - see step 15, which did that the same day.
15. **NFL wired into the live path — 2026-09-13.** Michael: "lets build
    the next step", immediately following step 14's NFL build - the
    natural next stage, mirroring exactly what step 14 had just done for
    CFB. `bot/main.py`'s `_poll_nfl_*` functions, five new SEPARATE
    `db.py` tables (`nfl_overtime_evals` has no `line` column, unlike
    CFB's), `bot/live_detector.py`'s `LiveNfl*` classes joining the same
    shared MLB/CFB dispatch maps and socket pair (sixteen market families
    on one pair of sockets now). Live smoke-tested, zero crashes - and
    this same smoke test immediately caught TWO real bugs in
    `bot/nfl_resolution.py` that unit tests had missed (wrong postpone-
    clause expectations for three families, plus a second live wording
    variant on top of that); see the NFL architecture bullet above for
    the full writeup. Both fixed and re-verified against every open
    Kalshi market in all five families, not a sample. 543 tests total.
    All three sports (MLB, CFB, NFL) are now fully wired
    through ingest, matching, fee/arb math, the polling loop, AND
    real-time streaming - only order placement (step 8) remains
    unbuilt anywhere, still deliberately gated on real edge evidence none
    of the sixteen market families across three sports have shown yet.
16. **NFL 1st Half — a fourth NFL market WINDOW, ingest/match/resolution/
    math/test layer AND polling-loop wiring DONE (2026-09-13).** Michael:
    "can you expand nfl to more markets." See the NFL 1st Half
    architecture bullet above for the full writeup: the real
    `football_team_first_half_total` naming trap caught by reading live
    market objects before writing any code (it's team-scoped, not the
    combined-total analogue its name suggests - Kalshi's own combined
    KXNFL1HTOTAL is deliberately left unmatched, not a gap), the 3-way
    (away/home/tie) winner shape with a generic shared Polymarket US
    description (simpler resolution check than MLB's F5 winner, which
    needs outcome branching), and confirmation that quarter-scoped series
    and 2nd half exist live but were deliberately not built this pass.
    59 new tests (602 total). Live-verified 2026-09-13 against a real
    Sunday NFL slate mid-game: winner 18+18 -> 18 matched, spread
    99+200 -> 99 matched, team total 409+109 -> 65 matched, zero
    non-benign rejects anywhere. Wired into `bot/main.py`'s polling loop
    the same day (three new `_poll_nfl_first_half_*` functions, three new
    SEPARATE `db.py` tables) and smoke-tested end to end with zero
    crashes. Wired into `bot/live_detector.py`'s real-time streaming the
    same day too — see step 18. No arb-edge conclusion drawn for this
    window yet.
17. **NFL Quarters (1st-4th) and 2nd Half, plus a correction to 1st
    Half's combined total — 2026-09-13.** Michael: "can you add more
    market to the nfl", offered a scope choice and picked the full
    "2nd Half + all 4 quarters" build over the smaller "2nd Half only"
    option. Corrected a real gap found while researching this step: the
    1st Half combined total (`KXNFL1HTOTAL`) DOES have a Polymarket US
    counterpart after all (`football_game_first_half_total`) - the
    earlier "no counterpart" conclusion in step 16 was a live snapshot
    that hadn't populated that market type yet, not a real absence; now
    fixed and live-verified. See the two architecture bullets above for
    the complete writeup, including the deliberate one-time exception to
    this codebase's "duplicate, don't abstract" style: five periods
    sharing confirmed-uniform wording (modulo an explicit, fully-
    enumerated substitution table) are handled by ONE parametrized
    module (`bot/nfl_periods.py`) instead of five more hand-written
    families, with matching one-time exceptions in `bot/db.py` (three
    shared, period-columned tables instead of fifteen) and
    `bot/main.py` (a loop instead of fifteen named poll functions).
    128 new tests, parametrized across all five periods so a wording
    regression in any one period fails that period specifically, not
    silently passing because a different period happened to be checked.
    Live-verified 2026-09-13 against a real Sunday NFL slate mid-game:
    435 real matched markets across the fifteen new period families plus
    5 more for the corrected 1st-half total, zero non-benign rejects,
    zero match-rejects, zero resolution-check false positives anywhere -
    the parametrized design's first live pass came back completely
    clean, no bugs needed fixing (unlike CFB's two spread bugs or NFL's
    own two full-game resolution bugs), attributed to front-loading
    verification of every period's exact wording before writing the
    parametrized regexes rather than writing one period and assuming the
    rest matched. Wired into `bot/main.py`'s polling loop the same day
    and smoke-tested end to end (one real `poll_once()` cycle covering
    the full MLB+CFB+NFL pipeline, zero crashes). Wired into
    `bot/live_detector.py`'s real-time streaming the same day too — see
    step 18. NFL now has ten market windows total (full game, 1st Half,
    and five period windows) across up to four shapes each; no arb-edge
    conclusion drawn for any of them yet.
18. **Closed a real detection-coverage gap: NFL 1st Half and NFL
    Quarters/2nd Half wired into `bot/live_detector.py`'s real-time
    streaming — 2026-09-13**, prompted by Michael noticing PickTheOdds
    occasionally shows a Kalshi/Polymarket gap sizeable and long-lived
    enough to execute BY HAND, evidence this bot's own tooling was
    missing real opportunities. Root cause: `bot/main.py`'s REST polling
    loop had grown to a ~2-minute full cycle across ~35 market families
    (confirmed from live log timestamps), while `bot/live_detector.py`'s
    fast WebSocket path covered only MLB's 6 + CFB's 5 + NFL full-game's
    5 = 16 families (CFB and NFL full-game were wired earlier the same
    day, per step 14) — NFL 1st Half (4) and NFL's nine period families
    had zero real-time coverage at all, so any window shorter than
    ~2 minutes in one of those thirteen families could open and close
    invisibly. See the
    NFL Quarters/2nd Half architecture bullet's "REAL COVERAGE GAP FOUND
    AND FIXED" note for the full writeup — new `LiveNflFirstHalfWinner`/
    `LiveNflFirstHalfSpread`/`LiveNflFirstHalfTotal`/
    `LiveNflFirstHalfTeamTotal` and `LivePeriodWinner`/`LivePeriodSpread`/
    `LivePeriodTotal` (the last three parametrized over `period`,
    mirroring `bot/nfl_periods.py`'s own one-module-not-five discipline)
    now join the same shared dispatch maps and one pair of WebSocket
    connections every earlier family already used. All 35 market
    families across three sports now have real-time coverage. 897 tests
    total (62 new). Live-smoke-tested: a real `_ingest_all()` run against
    live off-hours data built every new class at nonzero real size (and,
    as a side effect, also confirmed for the first time that CFB's own
    `Live*` classes — wired earlier per step 14 but never yet checked
    against a populated dispatch — build at nonzero real size too, see
    the CFB architecture bullet), and `run()` reached the point of
    opening both WebSocket connections cleanly before failing on a
    missing Kalshi credential in this sandboxed dev environment (not a
    code bug). **This closes a detection-coverage gap, not an edge
    claim** — no arb-edge conclusion changes for any of these families;
    the point is that if an edge exists in one of them, this codebase can
    now actually see it happen instead of missing it between polls.

19. **Tennis (ATP + WTA) — a FOURTH SPORT, built through every layer in
    ONE pass — 2026-09-14.** Michael: "can we expand it into tennis now
    since all the other markets are close... expand into all the tennis
    market and double check with all the fix and stuff." See the tennis
    architecture bullet above for the complete writeup: the new
    first+last player-name resolver design, the confirmed WTA-vs-Kalshi
    asymmetry (three families exist on Polymarket US but not Kalshi for
    WTA), the surnames-only match-winner "vs" clause, the pos/neg spread
    gotcha's fourth appearance, the new tournament-reschedule scheduling
    quirk, and — most importantly — the confirmed match-winner
    retirement-settlement mismatch that puts match winner under its OWN
    standing monitor-only gate, separate from the usual "no edge proven
    yet" gate. Six families (match winner, game total, game spread, set
    winner, set spread, total sets), 66 new tests (963 total), wired into
    BOTH `bot/main.py`'s polling loop AND `bot/live_detector.py`'s
    real-time streaming in the SAME cycle it was built — deliberately not
    deferring the streaming wire-in this time, applying the lesson from
    step 18's coverage-gap discovery. Live-verified against real
    currently-open WTA matches (11 match / 4 game-total / 22 set-winner
    matched pairs, zero non-benign rejects); ATP was genuinely off-cycle
    (0 open Kalshi matches) at verification time, not a bug. Extensive
    live testing during this build tripped Polymarket US's Cloudflare
    rate limit partway through and it had not cleared by session end, so
    a full price-level re-check across all six families is still owed
    once it clears — the ingest/match/decode LOGIC is already confirmed
    correct against real bid/ask data from before the ban hit. No arb-edge
    conclusion drawn for tennis yet, same standing gate as CFB/NFL.

20. **Found and fixed a real, project-wide bug: stale per-venue
    ingest-time flags never got cleared — 2026-09-14.** Michael, looking
    at a tennis window flagged for 90+ minutes straight on an unmoving
    price: "i still think that tennis flagged one has bugs... double
    check the codes... there is definitely edges that are excuatable."
    He was right, and it wasn't tennis-specific. See the `bot/live_
    detector.py` architecture bullet above for the full writeup:
    `update_kalshi()`/`update_polymarket()` refresh `.sides[...].ask`
    live but never touch `.flags`, so an ingest-time "no live ask
    quoted" note (common when the first poll catches a side with no
    price yet, e.g. during Polymarket US rate-limiting) got re-surfaced
    by every sport's `*_flags()` function FOREVER, even long after a
    real price arrived - stapled onto an otherwise-correct, fresh
    DISAGREEMENT flag. Fixed identically across `mlb_matcher.py`,
    `cfb_matcher.py`, `nfl_matcher.py`, `nfl_periods.py`, and
    `tennis_matcher.py` via `_fresh_venue_notes()`, which drops a
    "no ask" note the moment the record's current price proves it false.
    988 tests. Re-scoring the full 2026-09-13 tennis run against the fix
    found the true clean-window count was 331, not the 14 originally
    reported - 317 windows had been flagged SOLELY by this stale note,
    including real multi-minute, thousands-of-contracts-deep cases the
    buggy read never surfaced. This strengthens but does not settle the
    "is there a catchable edge" question from step 18 - the next live
    run with this fix in place is what actually answers it.

Not a numbered step, but noted: NFL was built (step 14) ahead of the
"prove in-game edge exists" gate the same way CFB was (step 13) - at
Michael's explicit request, not because the gate was satisfied. Treat
NFL's pre-game edge as absent until shown otherwise, exactly like MLB's
settled pre-game result and CFB's still-open question. The same is true
of tennis (step 19), built at Michael's request the same way.

## Realistic expectations (important — don't let optimism creep back in)

**This section describes the CROSS-VENUE ARB strategy specifically (the
Kalshi-vs-Polymarket US hedged-pair strategy this whole file starts
with) — it does NOT describe the +EV sharp-book comparison strategy
below.** Michael corrected this scoping directly (2026-09-14): the two
strategies have different, independently-assessed ceilings, and treating
this section's caution as if it covered both was wrong.

Research pulled during this project's planning consistently shows, FOR
ARB: small edges (roughly 1-5% pre-fee), thin liquidity (many
opportunities cap out around one executable contract), and short windows
(a rigorous NBA study found single-market arb episodes lasting a median
of 3.6 seconds, faster than the researchers' own data pipeline could
reliably poll). Big trading firms mostly ignore this space specifically
because the liquidity is too shallow to be worth their infrastructure —
which also caps what a solo project can realistically earn from ARB.
Treat cross-venue arb as a learning project with modest, uncertain
upside (plausibly zero to a few hundred dollars a month if it works),
not a path to significant income. Push back if a plan for THIS strategy
implicitly assumes otherwise.

**The +EV strategy's ceiling is a separate, higher assessment — grounded
in Michael's own real results, not speculation.** Michael already earns
real money running PickTheOdds (his existing manual/semi-manual
sharp-book-comparison operation) — direct, lived proof that the
underlying edge the `bot/ev_*` subsystem below is trying to automate is
real and profitable for him personally, not a hypothetical this project
is testing from zero. When discussing money or effort tradeoffs on the
+EV side specifically (a sharp-data subscription like SportsGameOdds
Pro, engineering time, which books to prioritize), treat the high-ceiling
framing as the credible one, not this section's arb-specific caution.
This does NOT relax the engineering discipline the rest of this file
holds every strategy to — the +EV pipeline still needs to prove out
against real data (see that section's own "no +EV edge conclusion exists
yet" status) before any of it is trusted or executed for real; it only
means the a-priori ceiling assumption going in is high, not modest.

## +EV sharp-book comparison — a SECOND, DIFFERENT strategy, added 2026-09-13

Michael: "lets focus on positve ev trading only... compare the odds of
kalshi and polymarket with sharp sportsbook such as pinnacle, circa, and
these sharp books" — the OddsJam/PickTheOdds model, run against NFL + CFB
(both already have full ingest/match code here). **This is a
fundamentally different risk shape from every strategy above**: cross-
venue arb is a hedged, locked profit if both legs fill; a +EV bet is a
SINGLE, UNHEDGED position that wins or loses on that one game — a
statistical edge that only pays off over many bets, the same shape as a
casino's edge, not "wins no matter what." Built detection/monitoring only,
same staged discipline as everything above — no order placement.

**The "just use Pinnacle" plan didn't survive contact with real data,
twice.** First: every provider researched (SportsGameOdds, OddsPapi, The
Odds API) either doesn't confirm Pinnacle on a free tier or gates it
behind a paid one — confirmed live: SportsGameOdds' free "Amateur" tier
400s on `bookmakerID=pinnacle`/`circa`/`betonline` ("unavailable at your
current subscription tier"); real Pinnacle access there needs the
$299/mo Pro tier. Second, more fundamental: Michael's own experience
running PickTheOdds (a combination of Pinnacle + Circa + BetOnline +
Bookmaker) is that Pinnacle ALONE isn't reliable enough as the sole sharp
reference, and which book is sharpest likely varies by market type (e.g.
a book might be sharp on moneyline but soft on player props) — so the
design target was never "trust one book," it's "empirically determine
which book(s) to trust, per market type."

- **`bot/devig.py`** — the no-vig fair-probability math everything else
  here depends on (this subsystem's analogue of the core-risk section: a
  wrong devig silently produces a false +EV signal the same way a bad
  team-match silently produces a false arb). `american_to_implied_prob()`
  converts one side's American odds to its own vig-included probability
  (rejects anything not a real American price — 0, or strictly between
  -100/+100). `devig_market()` takes a market's full odds (2-way or N-way)
  and proportionally rescales every side's implied probability to sum to
  exactly 1.0 — the standard baseline method (not Shin's/power devigging,
  which correct for a longshot bias but aren't needed for the near-even
  moneyline/spread/total markets this project targets). Returns `None`
  rather than guessing on any malformed/missing side. Adversarially
  tested: symmetric vig devigs to exactly 50/50, three-way markets sum to
  1.0, one bad price taints the WHOLE market rather than silently
  devigging the other side against garbage.

- **`bot/book_backtest.py`** — before trusting ANY book as "sharp," this
  measures each one's own CALIBRATION empirically: for each (book, market
  type), de-vig its pre-game price into a probability, bucket by that
  probability across many completed games, and score the gap to the
  REALIZED outcome frequency with a Brier score (mean squared error vs.
  the 0/1 outcome — lower = better calibrated). This is the standard
  closing-line-value method bettors already use to validate a line
  source, run here per market type since sharpness isn't assumed uniform
  across moneyline/spread/total. `python -m bot.book_backtest` pulls
  completed NFL+CFB games from SportsGameOdds and ranks the free tier's 9
  retail books (DraftKings/FanDuel/Caesars/BetMGM/ESPN Bet/Bovada/
  WilliamHill/Unibet/PointsBet — Pinnacle/Circa/BetOnline are NOT in this
  ranking, they're tier-gated). First real run (317 completed games,
  mostly CFB): Unibet came out best-calibrated on moneyline (0.021) and
  spread (0.182); BetMGM best on total (0.214) — explicitly flagged as
  illustrative, not conclusive: CFB blowouts inflate apparent calibration
  (easy to predict, not evidence of sharpness), and several cells have
  thin samples (n=18-34). Re-run as more games complete; this is a
  standing tool, not a one-time verdict.

- **`bot/sharp_odds_client.py`** — thin read-only wrapper around the
  SportsGameOdds v2 REST API (`https://api.sportsgameodds.com/v2`, auth
  via `x-api-key` header). Confirmed live: free tier is rate-limited to
  10 req/min (tripped a real 429 pulling NFL+CFB back to back) — `_get()`
  paces every request to `MIN_REQUEST_INTERVAL_S` (6.5s) and retries once
  on a 429 with backoff. CFB's leagueID is `"NCAAF"`, not `"CFB"` —
  confirmed live (both other guesses 400'd). Every odds entry can carry a
  `fairOdds` field: SportsGameOdds' OWN de-vigged consensus (confirmed
  live to genuinely sum to 1.0), described in their docs as a regression/
  consensus across their book panel, NOT literally "Pinnacle's number" —
  this project does NOT use that field, building its own consensus
  instead (see sharp_ingest.py) for full auditability of which books fed
  it. Historical per-bookmaker odds (`byBookmaker`) are populated for
  RECENT completed games but come back EMPTY for games from previous
  seasons — confirmed by comparing a Sept 2026 game against a Feb 2024
  one; the backtest's usable sample only grows as this project keeps
  polling week to week, there's no deep history to backfill from on this
  tier.

- **`bot/sharp_ingest.py`** — normalizes SportsGameOdds' raw odds into
  `NormalizedSharpGame`/`NormalizedSharpTotal`/`NormalizedSharpSpread`,
  deliberately parallel to `nfl_ingest.py`/`cfb_ingest.py`'s own
  `Normalized*` shapes (same `match_key`/`game_key` format strings,
  literally imported and reused, not re-implemented) so a sharp record
  joins against a Kalshi/Polymarket US record with a plain dict-key
  lookup — see `bot/ev_matcher.py`. Team names resolved through the
  EXISTING `nfl_teams.resolve()`/`cfb_teams.normalize_team()` (SportsGame-
  Odds' `team.names.long` field confirmed live to be the same full "City
  Mascot"/school-name form those resolvers already handle) — never a new
  alias table. **`SHARP_BOOKS` is currently `sharp_odds_client.
  FREE_TIER_BOOKS`** (the 9 free retail books) **— swap it for
  `("pinnacle", "circa", "betonline")` the moment that subscription
  exists; no other code in this module changes.** Builds its OWN
  consensus rather than trusting SportsGameOdds' `fairOdds`: de-vigs EACH
  available book's own quote independently via `bot/devig.py`, then
  averages every book's fair probability into one consensus per outcome
  (an unweighted mean for now — every per-book probability is KEPT in
  `SharpQuote.per_book`, so upgrading to book_backtest-informed weights
  later is a config/aggregation change, not a re-ingest).
  **A real bug found running this against live data, before any test
  existed**: different books can and do quote a DIFFERENT line under the
  same spread oddID (a real NFL game showed 7 books agreeing on +7.5 and
  Bovada alone at +8.5) — home's and away's lines are also OPPOSITE SIGNS
  by design (+7.5/-7.5), so the first version's single shared
  `reference_line` check silently zeroed out every book on whichever side
  didn't match it, rejecting 100% of real spread markets (0 records from
  242 candidate events). Fixed by keying `reference_lines` per outcome,
  not one shared scalar; `test_spread_uses_the_correct_per_side_
  reference_line` in `test_sharp_ingest.py` pins the regression. Live-
  reverified after the fix: 460 NFL spread records (was 0), moneyline 242
  records/0 rejects, total 230/12 benign no-common-line rejects. CFB has
  a much higher benign-reject rate (thin book coverage on smaller
  matchups, e.g. 58 moneyline records/77 rejects) — expected, not a bug.
  Team_total and overtime are explicitly OUT of scope for this pass
  (thinner, unproven sharp-book coverage) — add them later the same way
  MLB's team_total/extras were added after the core three families were
  solid.

- **`bot/ev_matcher.py`** — ONE shared function, `match_against_sharp
  (venue_records, sharp_records, venue, sport, family)`, called twice per
  family (once with Kalshi's records, once with Polymarket US's) rather
  than four near-duplicate matchers — generic join plumbing (group by
  `match_key`, reject on ambiguity/team-set mismatch, same discipline
  every venue-vs-venue matcher already uses), not a market-family rule,
  so sharing it doesn't cross CLAUDE.md's line about keeping market
  families independent. `sharp_flags()` (re-callable, same stale-flags-
  safe pattern as `mlb_matcher.game_flags()`) flags a venue side missing
  liquidity or a sharp consensus backed by fewer than
  `config.MIN_SHARP_BOOKS_FOR_CONFIDENCE` (2) books.

- **`bot/ev_scanner.py`** — the +EV analogue of `arb_scanner.py`.
  `compute_edge(ask, fair_prob, fee_coef) = fair_prob - ask -
  fee_coef*ask*(1-ask)` — the exact one-leg analogue of arb_scanner's
  `net_edge = 1 - combined - fees`, reusing the SAME quadratic fee
  coefficients already verified for Kalshi/Polymarket US NFL/CFB.
  `check_ev_opportunities()`/`best_ev_opportunity()` mirror `arb_scanner`'s
  `check_matched_game()`/`best_combo()` shape exactly (ignore `.flags` on
  purpose — the caller decides loggable-only vs actionable).

- **`bot/ev_main.py`** — the +EV polling loop, run as its OWN SEPARATE
  PROCESS from `bot/main.py` (`python -m bot.ev_main`), the same reasoning
  `bot/live_detector.py` already established for running alongside
  `bot/main.py` instead of inside it: SportsGameOdds' free-tier 10 req/min
  limit is fundamentally incompatible with `main.py`'s ~15s Kalshi/
  Polymarket cycle (one full NFL+CFB ingest already takes minutes to stay
  under it) — `config.EV_POLL_INTERVAL_SECONDS` defaults to 300s, its own
  cadence. Each cycle: ingest venue records (reusing the SAME production
  `nfl_ingest.py`/`cfb_ingest.py` the arb path uses), ingest the sharp
  consensus, match each venue independently against it, score every side,
  log an eval row every cycle (`ev_db.py`'s `<sport>_<family>_ev_evals`
  tables, own tables per family, same reasoning as every other market-
  family addition — the `opportunities` table's two-leg-shaped columns
  don't fit a single-venue-vs-reference row) plus an `ev_opportunities`
  row for anything clearing `config.MIN_EV_EDGE`. Monitor only.

- **`bot/ev_executor.py`** — the single-leg analogue of `bot/executor.py`,
  built on Michael's explicit direction (2026-09-13) to build the FULL
  pipeline (recheck → confirm edge still clears threshold → DRY_RUN
  simulate) but stop short of the real order-placement HTTP calls, given
  the +EV strategy is even earlier-stage than arb was when THAT call got
  made (still free-tier retail-book consensus, no Pinnacle/Circa/
  BetOnline yet, one day of backtest data). `_place_kalshi_order`/
  `_place_polymarket_order` are REUSED from `bot/executor.py`, not
  duplicated — exactly ONE place in this codebase ever gets real order
  placement wired up. `_refetch_venue_record()` re-runs the SAME
  production ingest function (not a bespoke second "get one fresh price"
  path) so the recheck reuses already-tested decode logic — spread's
  `cover_is_long` backwards-reading gotcha included — instead of
  re-deriving it a second time. A filled +EV order records an OPEN
  position (`position_closed=False`), never a fabricated instant PnL —
  unlike arb's two-leg fill, this is an unhedged bet that only resolves
  when the game ends.

**Status**: ingest → match → scan → executor-scaffolding built and
tested (679 tests as of this write-up; 807 after the NFL quarters/2nd-
half work landed the same day — see the arb-side "Known gaps" step 17),
verified against live data at every layer.
NOT yet run for a real accumulation period — no +EV edge conclusion
exists yet, same "prove it live before trusting it" gate every other
strategy here was held to. Next: let `bot/ev_main.py` run, review real
`ev_evals` data, and separately decide on Pinnacle/Circa/BetOnline access
(SportsGameOdds Pro $299/mo confirmed to include them; Owls Insight
claims BetOnline/Bovada/Circa but its pricing page blocks automated
fetches — check `owlsinsight.com/pricing` directly) once the free-tier
consensus has proven the pipeline is worth paying for.

**A real, hard finding from trying to actually run this (2026-09-13)**:
the free "Amateur" tier's binding limit ISN'T its advertised 10 req/min
rate (confirmed via the real `GET /account/usage/` endpoint — that
counter sat at 0 the whole time we were blocked) — it's a
**2,500-objects-per-MONTH cap**, and one day of building + testing this
subsystem burned through it (hit 2,507). A persistent 429 that never
clears even after 10 minutes of isolated, spaced-out single requests is
the tell that it's this monthly cap, not the per-minute one — check
`/account/usage/` directly (`rateLimits.per-month.current-entities` vs
`max-entities`) rather than assuming which limit is actually binding.
Added `bot/sharp_odds_client.py`'s `CircuitOpen`/`CIRCUIT_COOLDOWN_S`
circuit breaker after watching a real run pay a ~60s futile retry cost
independently for each of 6 market families against a wall already known
to be up — one confirmed failure now short-circuits every subsequent
call for 90s instead of each one retrying blind.

- **`bot/ev_live.py`** — the in-game counterpart to `bot/ev_main.py`, the
  same relationship `bot/live_detector.py` has to `bot/main.py`. Kalshi
  and Polymarket US ride the REAL WebSocket streams (`bot/kalshi_ws.py` /
  `bot/polymarket_ws.py`, reused exactly as `live_detector.py` uses
  them — no new streaming code). The sharp-book side has NO WebSocket at
  all (SportsGameOdds is REST-only), so it refreshes on its own periodic
  cadence (`config.EV_LIVE_SHARP_REFRESH_SECONDS`, default 60s) instead —
  a genuinely different design from every `Live*` class in
  `live_detector.py`, all of which wire both their venues live. **A key
  design difference, not a simplification**: `live_detector.py`'s
  `Live*` classes always wrap BOTH venues (an arb pair needs both legs);
  `LiveEvGame`/`LiveEvTotal`/`LiveEvSpread` each wrap exactly ONE
  `bot.ev_matcher.MatchedVsSharp` — a +EV bet is a single unhedged
  position, so `kalshi_away_ticker`/`kalshi_home_ticker`/`pm_slug` all
  return `None` for whichever venue ISN'T `.matched.venue`, and
  `run()`'s dispatch maps only register the one that applies. Spread's
  `cover_is_long` decode is read from the already-decoded field, exactly
  like `live_detector.py`'s `LiveSpread`/`LiveNflSpread` — never
  re-derived. The window-tracking state machine
  (`_recompute_ev_window`/`_open_ev_window`/`_close_ev_window`) is a
  fresh implementation of `live_detector.py`'s already-proven
  direction-change-reopens-the-window pattern (see that module's own
  bullet for the real CIN@MIL bug this design avoids), not a reuse of
  the literal functions, since the EV combo shape (`outcome`/`ask`/
  `fair_prob`/`n_books`, single-leg) differs from arb's two-leg combo
  shape those functions expect. **Real cost tradeoff, not a footnote**:
  refreshing the sharp side every ~60s through even one 3-hour live game
  can burn through a large fraction of the free tier's whole MONTHLY
  budget (see the finding above) in one game night — this in-game path
  is realistically a Pro-tier feature, and `EV_LIVE_SHARP_REFRESH_SECONDS`
  should be set much longer than 60s if run on the free tier at all.
  15 wiring tests (`test_ev_live.py`) cover each class's own
  `update_kalshi`/`update_polymarket` (spread's `cover_is_long` in both
  orientations) plus the new window state machine directly — NOT yet
  live-verified end-to-end (blocked on the same monthly quota exhaustion
  noted above), same "prove it once access is available" gate as
  everything else un-run in this section. 833 tests total.

**A real gap found during a "make sure everything is actually built and
executable" verification pass (2026-09-13), not caught by the test suite
passing or the modules importing cleanly**: `bot/ev_executor.py` had been
built and fully tested, but nothing in `bot/ev_main.py`'s polling loop
ever actually CALLED it — every qualifying +EV opportunity was logged and
scored but never handed to the executor, so the DRY_RUN-simulated
"automation" Michael explicitly asked for was dead code, reachable only
by importing and calling it manually. Fixed: `ev_main.py`'s
`_process_matched()` now calls `ev_executor.execute_ev_opportunity()` for
every opportunity that clears `MIN_EV_EDGE`, the same "hand it to the
executor, let the executor decide" pattern `bot/main.py`'s
`_process_matched_game()` already uses for arb — `RiskManager()` is now
instantiated in `ev_main.main()` and threaded through `poll_once()` ->
`_poll_family()` -> `_process_matched()`, matching arb's threading
exactly. Wiring this in surfaced a circular import (`ev_main` needs
`ev_executor`, `ev_executor` needed `ev_main`'s `_VENUE_INGEST`) —
resolved by extracting the shared `VENUE_INGEST`/`SHARP_INGEST`/
`LOG_EVAL` dispatch tables into a new `bot/ev_registry.py` that
`ev_main.py`, `ev_executor.py`, and `ev_live.py` all import from instead
of each other. Caught by `test_ev_main.py`'s
`test_process_matched_calls_the_executor_for_a_qualifying_opportunity` —
a wiring-level test written specifically because "imports cleanly" and
"tests pass" both stayed green the entire time this gap existed; only an
explicit "does the loop actually call the thing" assertion would have
caught it.

**Split into TWO SEPARATE builds, 2026-09-13** (Michael: "lets seperate
two build. one build is live ingame only bots that detects whcih game is
actually in game through kalshi/polyamrket to only allow these game to
ask polling. another is just pregame that does everything"). Prompted by
a real, grounded finding: even SportsGameOdds Pro is REST-polling only
(confirmed via their own docs — genuine push streaming exists, via
Pusher protocol with an `events:live` feed, but it's gated to their
custom-priced "AllStar" tier, not Pro), so a single combined pre-game +
in-game design was always going to waste most of its request budget
re-sweeping the full NFL+CFB league on every cycle even though only a
handful of games are ever actually live at once.

- **`bot/ev_liveness.py`** (new) — the shared "is this real-world game
  currently in progress" signal both builds key off of. Trusts
  Polymarket's OWN live period/state signal (already captured on every
  Polymarket Normalized* record) when available; Kalshi's records never
  populate this field at all, so a Kalshi-venue match always falls
  through to a scheduled-kickoff + typical-game-duration time window —
  by design, not a gap, since Kalshi structurally has no equivalent
  signal to read. Polymarket's own API has shown real, repeated
  degradation this session (429s), so its signal is never trusted as the
  ONLY path — the time-window fallback means a game is never invisible
  to both builds just because Polymarket's feed is having a bad day.

- **`bot/ev_main.py` (pre-game build)** — unchanged in scope (still
  sweeps the whole NFL+CFB league every `EV_POLL_INTERVAL_SECONDS`), but
  `_process_matched()` now checks `ev_liveness.is_live()` FIRST and, if
  true, skips logging/scoring/executing for that game entirely — just a
  one-line handoff note. No eval row is written for a live game in this
  build's tables from that point on; `bot/ev_live.py` owns it from there.

- **`bot/ev_live.py` (in-game build) — fully redesigned, not just
  renamed.** The old single-cadence design swept the ENTIRE league's
  sharp data every refresh regardless of how many games were actually
  live (wasteful, and the whole reason this split was requested). The
  new design: an outer loop rebuilds the live-game roster every
  `config.EV_LIVE_RESCAN_SECONDS` (a full sweep + `ev_liveness.is_live()`
  filter — still needed periodically, since detecting a NEWLY-live game
  needs fresh league-wide Kalshi/Polymarket data, which a targeted query
  can't provide on its own), then for the games actually confirmed live,
  runs Kalshi/Polymarket WebSocket streams (unchanged, still instant) PLUS
  a MUCH faster, TARGETED sharp refresh
  (`config.EV_LIVE_SHARP_REFRESH_SECONDS`, now defaulting to 20s instead
  of 60s) that polls SportsGameOdds for ONLY those specific games via
  `sharp_odds_client.get_events_by_ids()` — one event object bundles a
  game's moneyline/spread/total together, so ONE cheap request per cycle
  refreshes every family for every live game at once, not a per-family
  league sweep. Each rescan tears down and rebuilds the WebSocket
  subscriptions with the fresh roster (`kalshi_stream.stop()` +
  cancelling the PM stream's task) — a brief reconnect gap is an accepted
  tradeoff for the much simpler engineering of "restart with a fresh
  roster" over fine-grained dynamic subscription add/remove.
  `bot/sharp_odds_client.py` gained `get_events_by_ids()` for this (the
  `eventIDs` comma-separated query param — no leagueID needed, an
  eventID is already globally unique).

**Speed reality check, established BEFORE building this** (worth staying
honest about, not just because the split was implemented): even this
targeted design tops out at whatever `EV_LIVE_SHARP_REFRESH_SECONDS` is
set to — realistically 10-20s sustained on Pro tier, based on measured
~0.25s per request and the small number of requests a targeted eventIDs
query needs. That is NOT fast enough to catch the ~3.6-second median
arb-window lifespan this project's own research already flagged as
typical in this space (see "Realistic expectations" below) — only
SportsGameOdds' gated AllStar push tier (or PickTheOdds' own paid,
company-scale infrastructure — their FREE tier is 15-60s, matching this
project's estimate almost exactly; only their PAID tier claims "instant")
could plausibly do that. This split makes the in-game path meaningfully
cheaper and faster than the old design, and correctly scoped to just the
games that matter — it does not, and was never going to, turn REST
polling into genuine real-time push.

56 new/changed tests across `test_ev_liveness.py` (new, 11 tests),
`test_ev_main.py` (+1, the handoff), `test_ev_live.py` (+6, the new
targeting layer: per-event re-normalization, dispatch-map venue
isolation, and the liveness filter itself), `test_sharp_odds_client.py`
(+2, `get_events_by_ids()`). 983 tests total. Not yet live-verified
end-to-end (still blocked on the same monthly SportsGameOdds quota
exhaustion noted above) — `_build_live_candidates()` was smoke-tested
against real Kalshi/Polymarket data and degrades gracefully when the
sharp side is unavailable, same bar every other piece here was held to.

**Tennis added to the +EV path (match winner only) — 2026-09-14**
(Michael: "can you add the tennis market too... so I can test it more
often" — tennis matches happen far more often than NFL/CFB's weekly
cadence, so this is about test FREQUENCY, not proving a new edge).
**Built with an explicit exception to this project's own "verify against
live data before trusting it" discipline, made deliberately, not by
accident**: the SportsGameOdds account-wide monthly quota was already
exhausted when this was requested (confirmed again live: still
2,507/2,500, blocking even a bare `GET /leagues/` metadata call, not
just `/events/`) — so there was no way to check tennis's real leagueID,
oddID keys, or event-team-schema against a live payload. Michael chose
"build it now anyway, verify later" over waiting, so this is flagged
UNVERIFIED at every guessed point rather than presented as confirmed —
see `sharp_odds_client.py`'s `LEAGUE_IDS` comment and
`sharp_ingest.py`'s `normalize_sharp_tennis_match()` docstring for
exactly what's a guess (the ATP/WTA leagueID strings, and reusing NFL/
CFB's literal `points-away-game-ml-away`/`points-home-game-ml-home`
oddID keys) vs. what's already proven (`bot/tennis_players.py`'s
resolver and `bot/tennis_ingest.py`'s Kalshi/Polymarket US venue ingest
are the SAME code already live-verified during the tennis arb build —
only the NEW sharp-book comparison layer is unverified). Every guess is
designed to fail CLOSED (a clean per-event reject, 0 records) rather
than silently produce a wrong number if wrong — the same property CFB's
first leagueID guess ("CFB", wrong on the first try before "NCAAF" was
found) already had.

Scoped to match winner only (Kalshi/Polymarket US's `game`-equivalent,
tennis's anchor family) — total/spread aren't included this pass, the
same staged-build discipline used everywhere else in this project
(moneyline before totals/spread, over and over). ATP and WTA are kept as
two separate `sport` strings (`"tennis_atp"`/`"tennis_wta"`) threaded
through every dict in this subsystem, rather than adding a `tour`
parameter to every function signature — matches how
`bot/tennis_ingest.py` already bakes the tour into its own `match_key`
format string, so this was the path of least new surface area, not a
new design choice.

**Two real, generic bugs found and fixed while wiring this in — both
would have silently mispriced the Polymarket US side of ANY non-team
sport added later, not just tennis, and neither was tennis-specific
guesswork**: `bot/ev_matcher.py`'s `match_against_sharp()` and
`bot/ev_live.py`'s `LiveEvGame.update_polymarket()` /
`bot/ev_executor.py`'s `_polymarket_side_for_outcome()` all hard-assumed
the NFL/CFB convention that the venue record's `.away`/`.home` fields
exist and that Polymarket's "long" side is always `.away`. Tennis's
`NormalizedMatch` has no home team at all (`.player_a`/`.player_b`,
alphabetically sorted — see `bot/tennis_ingest.py`), so neither
assumption holds. Fixed generically, not with a tennis-specific branch:
`ev_matcher._away_home_date()` falls back from `.away`/`.home`/
`.game_date` to `.player_a`/`.player_b`/`.match_date` via `getattr`
(NFL/CFB records always take the first branch — zero behavior change
there); `LiveEvGame.update_polymarket()` and
`_polymarket_side_for_outcome()` both now read each `Side`'s own
`price_source` field (already set to `"pmus_long_quote"`/
`"pmus_short_quote"` at ingest time by every sport's Polymarket
normalizer, confirmed by grepping `nfl_ingest.py`/`tennis_ingest.py`
directly) instead of assuming `.away` is long — provably identical
output for NFL/CFB (their away side's `price_source` is always
`"pmus_long_quote"`), and now actually correct for tennis instead of
silently swapping which player's ask feeds which physical side. Caught
by reading the actual code paths a tennis match would traverse, not by
running anything live (couldn't, given the quota block) — the same
"trace it by hand before trusting it" step this project falls back to
whenever live verification isn't available.

`bot/db.py`: ONE shared `tennis_match_ev_evals` table (with a `sport`
column) for both tours, matching `bot/nfl_periods.py`'s /
`bot/tennis_ingest.py`'s own precedent for this kind of near-duplicate
situation rather than two more copy-pasted tables.
`bot/ev_registry.py`: `("tennis_atp"|"tennis_wta", "match")` entries in
`VENUE_INGEST` (via `functools.partial(tennis_ingest.ingest_matches,
tour)`, since that function needs the tour bound) and `LOG_EVAL`, plus a
`"match"` entry in `SHARP_INGEST` — `bot/ev_main.py` and `bot/ev_live.py`
needed ZERO changes to pick these up, since both already iterate
`VENUE_INGEST` generically (the two-build split from the previous
section was already written generically enough to extend without
touching either loop). `bot/ev_scanner.py`: tennis fee-coefficient
entries reusing the ALREADY-VERIFIED `KALSHI_TENNIS_FEE_COEF`/
`POLYMARKET_TENNIS_FEE_COEF` constants from the tennis arb build (not
re-derived). `bot/ev_liveness.py`: generous typical-duration fallbacks
for both tours (ATP 4h to cover rare best-of-5 slam matches, WTA 3h),
used only when Polymarket's own live-state signal is unavailable.

26 new tests across `test_sharp_ingest.py` (hand-built fixtures matching
the guessed shape — prove the plumbing, not the guess),
`test_ev_matcher.py` (the `.player_a`/`.player_b` fallback, including a
team-set-mismatch adversarial case through that same fallback),
`test_ev_scanner.py` (fee-coefficient wiring for both tours/venues),
`test_ev_executor.py` (`price_source`-based long/short lookup, including
a deliberate trap where `.away` and the real long side disagree, to
prove the fix isn't just coincidentally right), `test_ev_registry.py`
(new — every `VENUE_INGEST` key has a matching `LOG_EVAL`/`SHARP_INGEST`
entry, the same class of wiring gap the ev_executor incident above
already found once), and `test_ev_live.py` (`"match"` resolves to
`LiveEvGame` in `_LIVE_CLASS`). 1,006 tests total. Smoke-tested exactly
the way every other addition here has been: one real `bot.ev_main.
poll_once()` cycle covering the FULL registry including both tennis
entries completed with zero crashes — Kalshi/Polymarket US tennis venue
ingest genuinely ran (hit Polymarket's own pre-existing, unrelated 429s,
not a new bug), SportsGameOdds' sharp side failed closed through the
existing circuit breaker exactly as designed, and `tennis_match_ev_evals`
was confirmed created in a real SQLite file. **What this smoke test does
NOT prove**: whether any real tennis sharp data will actually ingest
successfully once quota/Pro access returns — that's the one piece still
gated on live access, flagged as such everywhere above, not glossed
over.

**SportsGameOdds Pro activated, `SHARP_BOOKS` swapped to the real sharp
books, and every previously-UNVERIFIED tennis guess confirmed correct —
2026-09-15.** Michael provided a new API key; confirmed live via
`GET /account/usage/` before trusting it: `"tier":"pro"`, 300 req/min,
**unlimited monthly objects** (the 2,500-object/month cap that blocked
this whole session's testing is gone — that was a free-tier-only limit).
`.env`'s `SPORTSGAMEODDS_API_KEY` updated. `bot/sharp_ingest.py`'s
`SHARP_BOOKS` changed from `sharp_odds_client.FREE_TIER_BOOKS` to
`("pinnacle", "circa", "betonline", "bookmakereu")` — confirmed live that
`bookmakereu` is the real bookmakerID for Bookmaker.eu (found by listing
every key under one real event's `byBookmaker` dict; SportsGameOdds' own
docs don't enumerate every ID) — matching Michael's actual PickTheOdds
book combination exactly, not a guess at which four to pick.

**Every guess flagged UNVERIFIED when tennis was added the day before
(2026-09-14, built without live access) turned out correct on the first
real check, 2026-09-15**: `GET /leagues/?sportID=TENNIS` returned exactly
`ATP`/`WTA` (the guessed leagueID strings); a real WTA event confirmed
the `teams.away`/`teams.home` schema, `.names.long` real player names,
and the `points-away-game-ml-away`/`points-home-game-ml-home` oddID keys
all matched what `normalize_sharp_tennis_match()` already assumed.
`python -m bot.sharp_ingest` run for real against live Pro data: NFL 17
moneyline/18 total/30 spread records, CFB 51/56/106, tennis_wta 12 match
records (tennis_atp: 0 — genuinely off-hours, confirmed by checking
`GET /leagues/` returned real ATP/WTA league objects, just no open ATP
events at that moment, the same "not every source has data at every
hour" pattern already documented elsewhere in this project) — zero
unresolved-name rejects anywhere. The reject counts look high at first
glance (e.g. NFL moneyline 17 records / 221 rejects) — checked directly,
not assumed benign: every sampled reject was a real game still 5-10+
days out where NONE of the four required sharp books (pinnacle/circa/
betonline/bookmakereu) had posted a line yet, only soft/regional books
had — sharp books simply price closer to game time, a real and expected
pattern, not a bug. Updated every "UNVERIFIED"-flagged docstring/comment
in `sharp_odds_client.py` and `sharp_ingest.py` to reflect this.

**One real regression this surfaced, caught by the full test suite, not
missed**: `test_ev_live.py`'s `_sgo_event()` fixture had defaulted to
`books=("draftkings", "fanduel")` — once `SHARP_BOOKS` no longer
includes those, `_refresh_one_event_family()`'s calls into
`normalize_sharp_*()` (which use the real `SHARP_BOOKS` default, not a
test-injected list) started returning empty consensuses for every
fixture-built event, failing 3 tests immediately. Fixed by changing the
fixture's default books to `("pinnacle", "circa")`, matching the real
set. A clean illustration of why this codebase runs the full suite after
every change that touches shared config, not just the tests that look
related.

**Also updated, now that the real rate limit is known rather than
assumed**: `sharp_odds_client.py`'s `MIN_REQUEST_INTERVAL_S` was paced
to the free tier's 10 req/min (6.5s between requests) even though Pro's
real limit — confirmed live via `/account/usage/` — is 300 req/min;
paced down to 0.2s/request (5 req/s, well under the real cap, leaving
headroom for a concurrent manual session sharing the same key). This
directly speeds up `bot/ev_live.py`'s targeted per-event sharp refresh,
which was the whole point of the earlier "10-20s sustained on Pro"
estimate in the two-build-split section above — that estimate was
conservative specifically because the old pacing hadn't been revisited;
worth re-measuring the real sustained refresh rate once `ev_live.py` runs
against actual live games. `CIRCUIT_COOLDOWN_S` (90s) was left unchanged
— with no monthly cap left to trip, a 429 now can only come from a
genuine per-minute burst, and 90s is still a cheap, reasonable safety
margin for that case, not the multi-week wall it used to guard against.

**Status, updated**: the +EV pipeline is no longer blocked on data
access. Next real step (not yet done): let `bot/ev_main.py` run for a
real accumulation period against genuine Pinnacle/Circa/BetOnline/
Bookmaker consensus data, then review with `python -m bot.ev_report` —
the same "prove it live before trusting it" gate every other feature in
this codebase has been held to, now finally reachable for this
subsystem. See the "+EV project ceiling" note: this strategy's ceiling
is assessed as high, grounded in Michael's own real PickTheOdds
profitability — see the "Realistic expectations" section above.

**A real, serious bug found within minutes of the first-ever live run
against real sharp data — 2026-09-15.** `bot/ev_main.py` was started for
real for the first time this session (Pro tier active). Within the first
cycle it logged a nonsense "+EV opportunity": Kalshi's Broncos@Chiefs
moneyline ask had crashed to $0.01 (the game was already in the 4th
quarter — Denver was losing badly) while the pre-game Pinnacle/Circa/
BetOnline/Bookmaker consensus still said ~26% fair value, producing a
fake "+24.9% edge" and a DRY_RUN order. **Root cause**: `bot/ev_liveness.
py`'s `is_live()` relies on Polymarket's own `live_state` field (only
ever present on a Polymarket-venue match) with a time-window fallback for
Kalshi-venue matches — but `bot/nfl_ingest.py`'s Kalshi-side normalizers
left `start_utc` at its dataclass default of `None` everywhere, so that
fallback silently could never activate. Combined with Kalshi never
setting `live_state` either, `is_live()` returned `False`
UNCONDITIONALLY for every Kalshi-venue match, live or not — the exact
failure mode CLAUDE.md's core-risk section and the live_detector.py
stale-flags/stale-size incidents already warn about: comparing a moving
live price against stale reference data.

**The first fix attempt was ALSO wrong, and caught before landing —
worth remembering as its own lesson**: populating `start_utc` from
Kalshi's own `occurrence_datetime` field (the same field
`bot/tennis_ingest.py` already reads for this purpose) seemed like the
obvious fix and was applied first. Checking it against real data before
trusting it (this project's standing discipline) immediately disproved
it: `occurrence_datetime` for a real, verifiably-live Broncos@Chiefs game
was `03:15 UTC`, while BOTH SportsGameOdds' own `status.startsAt` and
Polymarket US's real `startTime` independently agreed on `00:15 UTC` —
a consistent ~3 HOUR gap, confirmed across primetime AND 1pm-ET-slot
games (not a one-off, not a DST artifact). Using it as a kickoff
timestamp would have created a DIFFERENT, subtler bug: a time window that
falsely reports "live" mostly AFTER a game has already ended, rather than
during it. Reverted cleanly (`bot/nfl_ingest.py` and `bot/cfb_ingest.py`
Kalshi normalizers now explicitly document why `start_utc` stays `None`,
rather than silently reverting with no trace).

**The actual fix**: SportsGameOdds' own `event.status.live` field
(confirmed live: a plain boolean, backed by `started`/`ended`/
`currentPeriodID`/`clock` detail, with `status.startsAt` matching
Polymarket's real kickoff to the minute — a reliable, independent,
THIRD-PARTY signal). `bot/ev_liveness.py`'s `_sharp_status_live_signal()`
reads it straight off `matched.sharp_record.raw["event"]["status"]`
(every `normalize_sharp_*()` function already stores the full raw event
there — no new ingest call needed), checked AFTER Polymarket's own
signal but BEFORE the now-mostly-decorative time-window fallback. Unlike
either prior signal, this one works for a Kalshi-venue match too, since
`sharp_record` is shared context on every `MatchedVsSharp` regardless of
venue. Verified live against the exact match that exposed the bug:
`is_live()` now correctly returns `True` for Kalshi's Broncos@Chiefs
record. 1,082 tests still pass (no test needed new fixtures - the fix
only changes fallback priority, and existing `is_live()` tests already
exercise records without a sharp status).

**Practical fallout**: `bot/ev_main.py` was killed as soon as this was
caught (it had been running well under a minute) and restarted clean
after the fix landed — a small number of bad eval/opportunity rows from
that first minute may be sitting in `data/arb_bot.db` (the default
`ARB_DB_PATH`, shared with the arb side). Harmless — DRY_RUN was on the
whole time, so no real order was ever at risk — but worth knowing about
if `bot/ev_report.py`'s early output looks inconsistent with everything
after the restart.

**A second real bug, found reviewing the FIRST real +EV report generated
from live data — same day, 2026-09-15.** Michael: "CAN I SEE THE
REPORT" / "YES DO THAT" (to fixing it). After the liveness bug above was
fixed, the report still showed something suspicious: NFL spread
"opportunities" had a median edge of +31.0% across 65 rows, CFB spread
+17.8% across 160 rows — far too large and far too SYSTEMATIC to be a
real market inefficiency (a properly-set spread line is specifically
designed to devig to close to a 50/50 coinflip, so a consistent 20-40
point gap on nearly every row is a signal something's wrong with the
DATA, not the market). Checked one concretely (Colts +6.5, a week out)
rather than assume: Kalshi's ask implied a 15% cover chance while
Circa+BetOnline both priced it as a genuine 50/50 coinflip — and
Kalshi's own `/markets` response for that EXACT contract reported
`"liquidity_dollars": 0.0`, i.e. Kalshi's own API is directly saying
there's no real market-maker behind that posted ask, only a stale/wide
opening quote. This is the exact same "thin/synthetic liquidity" failure
mode `bot/report.py` already found and warned about for MLB (see that
architecture bullet's `_SIZE_WARNING` note) — just newly confirmed for
NFL/CFB spread markets several days out.

**Fix**: `liquidity_dollars` is now captured from Kalshi's raw market
object onto every `GameSide`/`TotalSide`/`SpreadSide` in BOTH
`bot/nfl_ingest.py` and `bot/cfb_ingest.py` (all nine and five Kalshi-side
normalize functions respectively, not just the three families wired into
+EV — cheap, consistent with `ask_size` already being captured
everywhere, and sets up team_total/overtime/first_half/period families
for the same protection if they're ever added to +EV). Always `None` on
Polymarket sides (by construction — Polymarket's own normalizers never
set it), so the check below is a guaranteed no-op there, never a false
flag. `bot/ev_matcher.py`'s `sharp_flags()` — the SAME re-callable
flag-derivation function every match already runs through — now flags
any side where `liquidity_dollars is not None and liquidity_dollars <=
0`, using `getattr()` rather than direct attribute access since not
every sport's Side dataclass has this field (tennis's doesn't) and this
is shared, generic join plumbing across all of them. Verified live
against the exact Colts +6.5 record that exposed this: now flagged
`"'cover' has no real Kalshi market-maker liquidity (liquidity_dollars=
0.0) - posted ask is likely not fillable"`, `tradeable() -> False`.
`bot/ev_report.py`'s warning banner rewritten to match reality (it was
still saying "FREE-TIER retail books only," stale since the Pro-tier
swap above) and now explains that `check_ev_opportunities()` logs by
design even on a flagged row — the per-`(sport,family,venue)` breakdown's
`clean(no flags)` column, not the raw opportunity count, is the honest
fillability signal. 11 new regression tests in `test_ev_matcher.py`,
including one proving the check is a genuine no-op for tennis's Side
type (would have crashed with direct attribute access instead of
`getattr`). 1,093 tests total. `bot/ev_main.py` killed and restarted
again with this fix live.

**The pattern worth remembering from this whole day**: real sharp data
access didn't just unblock testing — it immediately surfaced two
independent, real bugs (the liveness gap and this liquidity gap) that
had been sitting invisible the entire time this subsystem ran on
synthetic/free-tier data, because neither bug could produce a visibly
WRONG number until the reference data was itself real and trustworthy.
Both were caught by treating a suspicious result (a too-good-to-be-true
edge, a too-systematic pattern) as a signal to investigate the DATA
before trusting the CONCLUSION — the same discipline this project's
core-risk section has held every matching layer to from the start, now
paying off on the scoring layer too.

**CORRECTION, same day: the `liquidity_dollars` fix above was itself
wrong.** After an 18h clean run, EVERY Kalshi row across every NFL/CFB
family showed `clean(no flags)=0` — literally zero, not "mostly
flagged", itself a signal to double-check rather than trust. Checked
directly against known-liquid Kalshi categories (`KXFED`, `KXHIGHNY`):
`liquidity_dollars` reads `0.0000` there too, on markets with real
$10K+ volume. The field is dead/always-zero on this account, not a real
signal — reverted cleanly (removed from `GameSide`/`TotalSide`/
`SpreadSide` in both `nfl_ingest.py`/`cfb_ingest.py`, all 14 Kalshi-side
normalizers, and from `ev_matcher.sharp_flags()`). The REAL version of
that concern — Kalshi's REST ask *size* being unreliable for NFL/CFB
spread/total, confirmed via the same size-to-open-interest ratio method
that already caught this for MLB (ratios up to ~870,000x vs under 120x
on a genuinely liquid baseline) — is now a report-level warning in
`bot/ev_report.py`, not a per-row auto-flag with a guessed threshold.

## FIRST clean-data +EV checkpoint, 2026-09-16 (Michael: "this is the +ev
project. not arb-bot lets do +ev stuff")

Ran `python -m bot.ev_report` against the live `ev_main` DB and got
burned by exactly the trap the arb-side session earlier this same day
had just caught itself on: the default `data/arb_bot.db` this restarted
process writes to still contains the OLD, pre-liveness-fix rows from
2026-09-14 19:42 (the Broncos@Chiefs +24.9% bug documented above) —
`ev_report.py` has no `--since` filter, so the unfiltered report's "best
observation" and top opportunities were dominated by that known-stale
minute, not current data. Re-ran filtered to `ts >=` the CURRENT
`ev_main` process's own start time (confirmed via `Get-CimInstance
Win32_Process` — PID 88152, 2026-09-16 04:29, restarted after the prior
PID 32888 died silently around 04:27, an external kill per the note
above, not a code bug) — 7.6h, 61 cycles, 10,615 priced rows, ALL after
every documented fix (liveness signal, liquidity-flag revert, spread
reconstruction).

**One real, credible, persistent signal**: `cfbgame|2026-09-19|byu-
colorado state`, Kalshi ask $0.10 on Colorado State (the underdog),
sharp fair value $0.127 from 4 real books (Pinnacle/Circa/BetOnline/
Bookmaker.eu), ~2.0-2.1% net edge — logged on EVERY one of 29
consecutive cycles across the full 7.6h window, completely unflagged,
price never moved. Cross-checked against the OLDER (contaminated) DB
segment too: this exact opportunity was already showing there as far
back as 2026-09-15 18:30 — so this single mispricing has now held
essentially unchanged for 17+ hours straight, the longest-lived clean
signal found anywhere in this project (arb or +EV) to date.

**Everything else that looked exciting was traced and ruled out, not
just distrusted on sight**: every other row clearing 2% edge was
`cfb spread polymarket_us` (5 total rows in the whole 7.6h window,
edges +3.0% to +45.2%, each appearing only ONCE, never repeating).
Traced one live end-to-end (`ev_matcher.match_against_sharp` output for
`north carolina|3.5`): team/line alignment between venue and sharp
record is genuinely correct, and the sharp fair_prob (~50.5%, built from
real Pinnacle 0.507/Circa 0.50/BetOnline 0.511/Bookmaker.eu 0.502) is
exactly the EXPECTED shape for a well-set spread line, not a bug. The
market itself had `ask=None` (no live quote) moments later - these are
thin/stale one-off ask ticks on illiquid, 4-days-out CFB spread markets,
the same "huge number = thin quote, not real edge" pattern already
established repeatedly on the arb side, now confirmed here too. Added
as a new warning bullet in `bot/ev_report.py`'s banner so this doesn't
get re-investigated as a suspected bug next time; 1165 tests still pass
(no behavior change, only new `print()` lines).

**Bottom line**: after real Pro-tier sharp-book data and every known
bug fix, the +EV pipeline has found exactly ONE credible, multi-book,
long-persisting mispricing (BYU-Colorado State, ~2%) in ~1.7 combined
days of accumulation — modest, and still just one data point (a +EV
strategy needs many independent bets over time to prove out
statistically, unlike arb's per-trade guarantee), not proof the strategy
works, but a genuinely clean, real signal, not noise. `config.DRY_RUN`
untouched throughout.

## A THIRD, much bigger finding the same day: Kalshi's spread ladder asks a genuinely different question than the sharp consensus

Michael: "so how is it" → (median +28.9% NFL spread edge, +19.3% CFB,
persistent across three separate runs) → "yes dig it in first". This
was NOT a data-quality issue like the two above — it's a genuine
**proposition mismatch**, confirmed live, not guessed:

Kalshi's NFL/CFB spread markets are a LADDER of "does TEAM win by more
than N points" contracts, one market per (team, N) — confirmed by
pulling every rung of a real Colts@Chiefs ladder. For the FAVORITE,
that phrasing genuinely IS the standard spread bet: "Chiefs wins by
more than 6.5" == "Chiefs -6.5 covers" (Kalshi ask $0.52, a genuine
~50% coinflip). For the UNDERDOG, it is NOT: "Colts wins by more than
6.5" (ask $0.14) demands an outright blowout win — a completely
different, much rarer bet than the standard "Colts +6.5 covers" (loses
by fewer than 6.5, or wins by any margin — a genuine ~49.6% coinflip
per Circa+BetOnline). Kalshi does not sell a direct "underdog covers"
contract at all.

**A second, related effect explains why the favorite side never even
appeared in the report**: `sharp_ingest.py` stores SIGNED lines from
the book's own reported spread (confirmed live: `chiefs: -6.5`,
`colts: +6.5`), but `nfl_ingest.py`/`cfb_ingest.py`'s Kalshi spread
records store only the UNSIGNED magnitude (parsed from "wins by more
than 6.5", which has no sign). Kalshi's favorite match_key
(`chiefs|6.5`) can never equal sharp's (`chiefs|-6.5`) — so the
favorite side silently found "no sharp coverage" every time (treated by
`ev_matcher.match_against_sharp()` as an ordinary, expected non-match,
not an error). Only the underdog side ever accidentally matched
(`colts|6.5` == `colts|6.5`), which is exactly why 100% of the observed
"opportunities" were underdog-side, not an even mix.

**The fix, `bot/ev_spread_reconstruct.py` (new module)**: the
traditional signed "TEAM covers ±L" price for EITHER team is always
derivable from the OTHER team's own raw Kalshi ticker at the same
magnitude, because the two teams' game margins are exact negatives of
each other: `team_A covers +L == team_B's own "no_cover" side` (Kalshi
already quotes a real no_ask/no_bid directly, not a derived
1-minus-yes-ask) and `team_A covers -L == team_A's own "cover" side,
unchanged` (only its match_key's sign needed fixing). For each
(game, |line|) pair with both teams' raw tickers present, the module
emits all four signed combinations and lets `match_against_sharp()`'s
existing "no sharp coverage is silently skipped" behavior do the actual
filtering — no new join logic needed, reusing what's already tested.
Wired in ONLY at `bot/ev_registry.py`'s `VENUE_INGEST` for
`("nfl","spread")`/`("cfb","spread")` (new `_ev_ingest_nfl_spreads()`/
`_ev_ingest_cfb_spreads()` wrappers) — the cross-venue ARB pipeline
(`bot/main.py`/`bot/live_detector.py`) calls `nfl_ingest.ingest_spreads()`
directly and is completely untouched; Polymarket US's spread side is
also unchanged (it's already a genuine two-sided "covers" contract, not
a ladder). Verified live on the exact Colts@Chiefs example: reconstructed
Colts+6.5 cover price is $0.49, matching the sharp consensus's ~49.6% to
within a cent (previously $0.14, a ~35 point fake gap). Re-ran the full
NFL+CFB spread match+score pipeline end to end: median edge dropped from
+28.9%/+19.3% to **-1.1%/-1.2%**, max **+0.17%/-0.14%** — now landing in
exactly the same near-break-even pattern already established for
moneyline and totals, not an outlier family.

A known, deliberately-deferred follow-up: a reconstructed record's `ref`
points at the COUNTERPART team's ticker (the contract that would
actually need to be traded — buying NO on it, not YES on the named
team's own ticker) and carries a flag saying so. `bot/executor.py`'s
`_place_kalshi_order` always sends "yes" today; if real Kalshi order
placement is ever built (still deliberately unimplemented project-wide),
it will need to special-case this flag. Not a live risk now — DRY_RUN's
`_dry_run_order` never references side. 9 new tests in
`test_ev_spread_reconstruct.py`, including a regression pin on the exact
real Colts@Chiefs numbers. 1,116 tests total. `bot/ev_main.py` restarted
again, clean, once more.

## Real order placement — built 2026-09-15/16 (step 8's gate lifted)

Michael, after being told real order placement wasn't built yet and the
+EV pipeline had found three real bugs in one day: "ok let it run and
build the order placement. I dont want to waste my free trial. lets try
move toward order placement as fast as possible." `_place_kalshi_order`/
`_place_polymarket_order` in `bot/executor.py` are now REAL — built by
two sessions working the same repo concurrently (see the "Concurrent
sessions" memory note) that landed compatible, independently-researched
implementations; reconciled rather than one overwriting the other.

**Both are deliberately UNVERIFIED against a live/sandbox call** — this
project's real credentials were never used to send an actual order while
building this, on purpose: this Kalshi account carries a REAL balance
(confirmed live via `GET /portfolio/balance` while researching the order
schema — $561.49 + further balances across other exchange indices), so
even a "test" order sent to production risks real money the moment
`DRY_RUN` is off. **`config.DRY_RUN` was NOT touched — still `True`,
still the one switch that actually lets either function fire, still
Michael's call alone to flip (per this file's own standing rule).**

**Kalshi** — schema confirmed from `docs.kalshi.com`'s Create Order V2
reference, cross-checked across two independent fetches that agreed on
every field and a full example body. One real discrepancy caught and
deliberately NOT followed: the docs report the production host as either
`external-api.kalshi.com` or `api.elections.kalshi.com` depending on
which page is asked — live-tested BOTH against a harmless authenticated
`GET /portfolio/balance` call with the real credentials (identical
response from both), then kept using `config.KALSHI_API_BASE`
(`api.elections.kalshi.com`), the host every read-only call in this
project has already verified working, rather than trusting an
unverified doc summary over already-proven behavior. The real schema has
NO separate yes/no field: `side` is `"bid"` (buy YES) or `"ask"` (sell
YES — economically buying NO), and `price` is ALWAYS quoted from the YES
perspective. `_place_kalshi_order(ticker, side, price, size)` keeps this
codebase's own "yes"/"no" vocabulary (matching `GameSide`/`TotalSide`/
`SpreadSide.ask` everywhere else) and translates it into that wire
format internally, converting DOLLARS to a whole contract count.

**A real correctness bug this surfaced and fixed alongside it**: the
spread-reconstruction fix from the section above deliberately deferred
fixing which real Kalshi side ("yes" vs "no") a reconstructed record
actually trades through, since nothing called `_place_kalshi_order` for
real yet. Building real order placement made that deferral live-relevant
immediately — added an explicit `kalshi_side` field to `GameSide`/
`TotalSide`/`SpreadSide` (defaults `"yes"`, correct for every existing
case; explicitly `"no"` on every Kalshi `no_cover`/`under` side, and
correctly re-pinned by `ev_spread_reconstruct.py`'s swap for reconstructed
records — a reconstructed "cover" price trades through the OTHER team's
`no_cover` contract, so it must send `"no"`, not `"yes"`). `bot/
ev_executor.py`'s Kalshi branch now reads `getattr(fresh_side,
"kalshi_side", "yes")` instead of hardcoding `"yes"`.

**Polymarket US** — schema read directly from the INSTALLED `polymarket-
us` SDK's own type stubs (`polymarket_us.types.orders.CreateOrderParams`/
`CreateOrderResponse`, confirmed as real `TypedDict`s via
`typing.is_typeddict()`, not summarized docs) — genuine ground truth.
`PolymarketUS(key_id=..., secret_key=...)` is the exact client-
construction pattern `bot/polymarket_ws.py` already uses successfully
with these same credentials. Response parsing computes a proper
VOLUME-WEIGHTED average fill price across every `FILL`/`PARTIAL_FILL`
execution (not just the last one), and closes the client in a `finally`
block.

**A real, safety-relevant gap found and fixed the same day, independent
of order placement's own schema work**: `bot/main.py`'s polling loop
calls `execute_matched_opportunity()`/`execute_ev_opportunity()` again
every cycle for every game/outcome still clearing threshold — with no
dedup, a persistent multi-cycle opportunity (already documented
elsewhere in this project as the common case, not rare) would get
executed AGAIN each cycle, stacking repeated real positions on ONE game
instead of diversifying across `MAX_CONCURRENT_POSITIONS`. Fixed with
`RiskManager.has_executed()`/`.mark_executed()` (a plain per-run set,
deliberately no expiry — the conservative starting choice, not a
permanent limit) — marked BEFORE sending, unconditionally, so even a
leg failure or a mid-send exception still blocks a retry next cycle.
Wired into both `bot/executor.py`'s `execute_matched_opportunity()` and
`bot/ev_executor.py`'s `execute_ev_opportunity()` (keyed on
`match_key|outcome` there, not `match_key` alone, since one +EV match
can have several genuinely distinct outcomes worth separate bets).

**Test coverage added, since none existed for any of this before
2026-09-16**: `tests/test_executor.py` (14 tests, fully mocked — no real
HTTP/SDK calls, verifying request construction, the yes/no <-> bid/ask
+ price-inversion translation, count/quantity math, and the
volume-weighted Polymarket fill-price calc against a hand-built
multi-execution example) and `tests/test_risk_manager.py` (13 tests —
first coverage ever for `can_trade()`'s limits, the kill switch, and the
new dedup methods). 1,143 tests total.

**What's still actually needed before `DRY_RUN` could responsibly flip,
unchanged from the standing plan**: Kalshi's own demo environment
(`external-api.demo.kalshi.co`, confirmed live via docs.kalshi.com,
needs its own separate demo credentials) is the right next place to
actually exercise `_place_kalshi_order` for real, not production;
Polymarket US's SDK also exposes `orders.preview()` (dry-runs a real
order against the live matching engine without executing it) — worth
using the same way. Neither has been tried yet. And per the standing
rule repeated throughout this file: real accumulated evidence that the
now-doubly-corrected pipeline finds genuine, repeatable edges — not
just "the code runs without crashing" — is still the actual gate, not a
formality to skip because the code is ready.

**Both safe verification paths above done, 2026-09-16 — one exercised
live, one built and ready.**

**Polymarket US `orders.preview()` — exercised live and passed.** Called
against a real, live open NFL market (`aec-nfl-det-buf-2026-09-17`,
Lions long ask $0.33, quantity 1, IOC) using the EXISTING production
`POLYMARKET_US_KEY_ID`/`_SECRET_KEY` — safe to do with real credentials
specifically because `preview()` is documented and confirmed to never
execute, unlike `orders.create()`. Confirmed genuinely unexecuted from
the response itself, not just trusted from the docs: `id: ''`,
`avgPx: {value: '0.0000'}`, `state: 'ORDER_STATE_PENDING_NEW'`,
`insertTime: None`, `lastTransactTime: None`. More importantly, it
ACCEPTED the exact same `CreateOrderParams` body shape
`_place_polymarket_order()` already builds (same field names: `intent`,
`type`, `price.value`/`price.currency`, `quantity`, `tif`) — a real,
live confirmation that the schema reverse-engineered from the SDK's own
type stubs (see that function's docstring) is actually correct against
Polymarket's real API, not just internally self-consistent with the
stubs. This substantially de-risks the Polymarket side of real order
placement specifically.

**Kalshi's demo/sandbox environment — set up and ready, not yet run**
(needs Michael to sign up first, which is a manual step neither an
agent nor this session can do on his behalf). Confirmed live via
docs.kalshi.com/getting_started/demo_env: demo REST host
`https://external-api.demo.kalshi.co/trade-api/v2`, a genuinely SEPARATE
account signup at `https://demo.kalshi.co/` (Kalshi's own walkthrough:
`https://help.kalshi.com/en/articles/13823775-creating-and-using-a-demo-account`),
mock funds, and credentials that do NOT cross over from production
("credentials are not shared between environments" — Kalshi's own
docs). Kalshi's docs also warn demo market prices/behavior may not
reflect real markets — this path verifies the ORDER-PLACEMENT CODE PATH
works, not whether a real edge exists; that's still the separate,
standing gate this whole file holds every strategy to.
`bot/config.py` gained `KALSHI_DEMO_API_BASE`/`_API_KEY_ID`/
`_PRIVATE_KEY_PATH` (env-var-backed, entirely separate from the
production `KALSHI_API_KEY_ID`/`_PRIVATE_KEY_PATH` — never mixed
automatically anywhere in this codebase). New
`bot/kalshi_demo_check.py` (`python -m bot.kalshi_demo_check`):
confirms demo auth via `/portfolio/balance`, finds one open demo market
with a real two-sided ask between $0.10-$0.90, then calls the REAL
`bot.executor._place_kalshi_order()` itself — not a reimplementation —
with `config.KALSHI_API_BASE`/`_API_KEY_ID`/`_PRIVATE_KEY_PATH`
temporarily repointed at the demo host/credentials for that one process
only, restored in a `finally` regardless of outcome — so what gets
exercised the moment Michael has demo credentials is the EXACT code
path production would run, not a parallel copy that could silently
drift from it. Because Python config state is per-process, running this
script can never affect a concurrently running `bot.main`/
`bot.live_detector`/`bot.ev_main` process, even though they share the
same `config` module source. Run once already with no demo credentials
set, to confirm it fails closed with a clear, actionable message
("Missing demo credentials...") rather than crashing or silently
no-opping — the same fail-closed discipline this project holds every
other external-data path to. 1,158 tests passing (full suite re-run
after these changes; the pre-existing count had grown to 1,143 since
this section was last written, unrelated to today's changes).

**Also found and fixed while checking on things this session**:
`bot.ev_main`'s background process (PID 32888 from the previous
session) had stopped sometime around 04:27 on 2026-09-16 with no Python
traceback in its log — the signature of an external kill (terminal
closed, machine sleep) rather than a code bug. `bot.main` and
`bot.live_detector` were both still running fine. Restarted cleanly
(new PID, fresh log file) — same standing "let it keep accumulating
real data" instruction from every prior session.

**Kalshi demo run completed the same day, 2026-09-16 — the order-
placement code path is now verified end to end against real Kalshi
infrastructure, mock money only.** Michael signed up at demo.kalshi.co
and provided a demo key id + RSA private key directly in chat; the
private key was saved to `C:\Users\Michael\.kalshi\kalshi_demo_key.pem`
(same directory convention as the production key, outside the repo) and
`KALSHI_DEMO_API_KEY_ID`/`KALSHI_DEMO_PRIVATE_KEY_PATH` added to `.env`
— never printed back in full anywhere after being saved.

Two real, confirmed characteristics of this demo environment, not code
bugs:
  - **The demo account starts with $0 mock balance** — confirmed via a
    real `/portfolio/balance` call (`balance_dollars: '0.0000'`), and via
    Kalshi's own help article ("Your demo account won't have funds
    preloaded, so follow the tutorial to add mock funds using a test
    payment method" — a test debit card, Google Pay, Plaid-sandbox ACH,
    or a testnet crypto faucet, all through the demo.kalshi.co UI).
  - **Every demo market's order book is genuinely empty** — scanned
    10,000+ open demo markets across every page and found ZERO with a
    quoted `yes_ask` (all `None`). Not a pagination or filter bug in
    `bot/kalshi_demo_check.py` (checked directly with a raw, unfiltered
    request) — the demo book appears to have no resting liquidity
    account-wide right now.

Neither blocker stopped real verification: placed a genuine
$0.50-probe IOC order via the UNMODIFIED `bot.executor._place_kalshi_order()`
(config temporarily repointed at the demo host/credentials, same
pattern as before) against a real demo market with no ask at all.
Kalshi's real API accepted it, returned a genuine `order_id` and
correctly round-tripped `client_order_id`, evaluated it against the
(nonexistent) book, and canceled it immediately per its IOC semantics
(`fill_count: '0.00'`, `remaining_count: '0.00'`) — parsed correctly by
the SAME code into `status: 'unfilled'`. Balance was confirmed unchanged
before/after (`$0.0000` both times) — no phantom money movement on an
order that never filled. This exercises the ENTIRE code path (RSA-PSS
signing, request body construction, response parsing, status
classification) against Kalshi's real order-matching engine — the one
piece a schema read from docs alone could never confirm.

`bot/kalshi_demo_check.py`'s `_find_tradeable_market()` updated to match
reality: still prefers a market with a real quoted ask between
$0.10-$0.90 (would demonstrate an actual fill, the moment demo
liquidity exists), but falls back to a fixed $0.50 probe order on any
open market when none has a quote — logging plainly that this is
"order-mechanics-only, can't demonstrate a real fill" rather than
silently treating a probe-cancel as equivalent to a genuine fill test.
1,158 tests still passing.

**What's still needed for an actual FILL, not just a well-formed
accepted order**: Michael funding the demo account with mock money
through demo.kalshi.co's own UI (test card/Plaid/crypto faucet — none
of this is API-scriptable in a way this session attempted, since it's a
one-time manual account-setup step, the same category as the account
signup itself), AND either real resting liquidity showing up on some
demo market naturally, or Michael placing two opposing orders himself
(a buy and a sell on the same market) to generate a genuine, observable
fill end to end. Still zero bearing on config.DRY_RUN, which stays
`True`, and zero bearing on whether a real edge exists anywhere in this
project — this only ever verified the ORDER-PLACEMENT MECHANICS.

**Same day, immediately after: one real, deliberately-unfillable order
placed on PRODUCTION itself, at Michael's explicit choice.** Michael
asked directly "why not just do on the actual account" after the demo
run above. Explained the real difference (production holds Michael's
real ~$713 balance — confirmed live via `/portfolio/balance`, up from
the ~$561 figure recorded earlier in this file — so a fill there is a
real position, not a log line) and gave him three concrete options
before acting (unmarketable probe / tiny real fill / keep working
demo) — real money risk is exactly the class of action this file's own
standing rule says requires his explicit choice, not an agent's
judgment call. He picked the unmarketable probe.

Found a real, liquid, currently open production market
(`KXMLBGAME-26SEP182215SFLAD-SF`, SF Giants moneyline, real
`yes_ask_dollars: 0.2600`) and placed a real IOC "yes" order through the
UNMODIFIED `bot.executor._place_kalshi_order()` — no monkeypatching,
this ran against production config exactly as it already was — at
$0.01, 25 cents below the real ask, a margin no normal market move
could cross. Balance was read via a real authenticated
`/portfolio/balance` call both immediately before and immediately after:
`$713.5819` both times, byte-for-byte identical. The order itself came
back with a genuine `order_id`, `fill_count: '0.00'`, correctly parsed
into `status: 'unfilled'` — Kalshi's real production matching engine
evaluated it against the real book and canceled it exactly as IOC
semantics require.

This is the strongest verification this code path has had: real
signing, real request construction, real response parsing, against
Michael's actual account, with zero dollars ever at risk by
construction (not just "small" risk — a $0.01 bid 25 cents under a
$0.26 real ask cannot fill under any normal market move). Complements,
doesn't replace, the demo verification above — demo is still the right
place for anything that might actually need to fill (a real fill test,
size-scaling checks, etc.), since production carries real financial
consequences the moment an order is priced to actually match. Still
zero bearing on `config.DRY_RUN` (untouched, still `True`) and zero
bearing on whether a real edge exists anywhere in this project.

**Real FILL verification, same day, 2026-09-16 — the last untested
code path, now proven.** Asked to keep pushing toward real-fill
verification, next investigated whether a single account (demo OR
production) could ever generate a genuine fill against itself — checked
Kalshi's own Create Order V2 API reference directly: `self_trade_
prevention_type` has exactly two values, `taker_at_cross` (cancels the
INCOMING order on a self-match) and `maker` (cancels the RESTING order
instead) — there is no third option that allows a self-cross. Kalshi
structurally prevents wash trading regardless of settings, so no
config trick could ever produce a self-fill on one account — a real,
useful finding, not just an obstacle. Also confirmed no API exists for
funding a demo account with mock money (website-only, via
demo.kalshi.co). Given demo's book was confirmed completely empty (see
above) and a second demo account was the only reliable way to get a
controlled fill there, Michael instead chose to do a small REAL fill on
production directly, explicitly, after being shown the tradeoffs.

Found a real, liquid, currently open production market
(`KXNCAAFGAME-26SEP26HCUUNT-HCU`, "Houston Christian wins", a real CFB
game closing 2026-09-28) with a genuine $0.04 ask and 75 contracts of
real resting size. Placed 1 contract at $0.04 through the UNMODIFIED
`bot.executor._place_kalshi_order()` — no special-casing, the exact
function that would run in production. Result: `status: 'filled'`,
`fill_price: 0.04`, a real `average_fee_paid: '0.0027'`. Verified
independently, not just trusted from the order response: balance before
($713.5819) minus balance after ($713.5392) = $0.0427, exactly matching
$0.04 (contract) + $0.0027 (fee) to the tenth of a cent; and
`GET /portfolio/positions` independently confirmed a real, standalone
1-contract position in that exact market (`position_fp: '1.00'`,
`market_exposure_dollars: '0.040000'`, `fees_paid_dollars: '0.002700'`).
Three independent sources (order response, balance delta, positions
endpoint) all agree — this is a real, executed trade, not a
misinterpreted response.

This closes the LAST unverified piece of the order-placement code path:
signing and unfilled/canceled responses were already proven (demo +
the unmarketable production probe above), and now the actual
`status: 'filled'`/`avg_fill_price`-parsing branch is proven too,
against Kalshi's real infrastructure, with real (if tiny — 4 cents plus
a fraction-of-a-cent fee) money. `config.DRY_RUN` remains untouched,
still `True`. **A real, small, currently-open position now genuinely
exists in Michael's account** as a direct result of this verification —
unlike the earlier probe, this one was never going to un-fill itself.
Whether to close it out now (sell back near the current bid, at a small
spread cost) or hold it to the game's actual resolution on 2026-09-28
was left as Michael's decision, not decided unilaterally — **Michael
chose to hold it to resolution.** So: as of 2026-09-16, Michael's real
Kalshi account genuinely holds 1 real contract of
`KXNCAAFGAME-26SEP26HCUUNT-HCU` ("Houston Christian wins"), cost basis
$0.04 + $0.0027 fee, that will settle on its own when that CFB game
closes (2026-09-28) — most likely worthless (Houston Christian was
priced as a ~4% underdog at purchase), occasionally worth $1 if they
win. No further action needed from anyone; it resolves itself. If a
future session finds this ticker in a real portfolio/position query and
doesn't recognize it, THIS is what it is — a deliberate, tiny,
real-money verification trade, not a stray bug or an accidental
execution.

## First honest, fully-corrected edge read — 2026-09-16

With order placement verified, Michael asked what actually moves this
project closer to real arb trading. Answer: not more building — the two
remaining pieces are (1) leg-failure/unwind logic, which doesn't exist
yet (step 9), and (2) the standing "does a real, repeatable edge exist"
question, which had never been re-answered with CURRENT data — every
number in this file's history predates one or more of the stale-flags,
Kalshi ladder-mixup, depth/trade-freshness/persistence, or
realistic-fill fixes. Michael asked for that analysis.

**Methodology, to avoid re-mixing pre-fix and post-fix data**: `data/
live_windows_20260915.jsonl` is one continuous file spanning MULTIPLE
`live_detector.py` restarts across the day (each fix required one) — so
the file itself mixes pre-fix and post-fix events. Filtered strictly to
`t >= 1789521608` (2026-09-15 18:20:08 local), the actual process-start
timestamp of the CURRENTLY running `live_detector.py` (PID 65484,
confirmed via `Get-Process`) — guaranteeing every event analyzed
postdates every fix currently in the code, not just the ones documented
by that point in the file. Yielded 17.8 hours of clean data (9/15 6:20pm
- 9/16 ~1pm), the first stretch ever analyzed entirely under the fully-
fixed pipeline.

**Raw window count is still mostly noise, as expected**: 4,007 closed
cross-venue windows, only 144 (3.6%) genuinely clean (zero flags) - this
matches, doesn't contradict, the DISAGREEMENT-flag design intent.

**The decision-relevant number is the depth+latency-aware
`simulated_execution` result** (fires automatically on every window
open, already built - see the `bot/live_detector.py` architecture
bullet's fast-execution-simulation notes): of 4,027 cross-venue attempts,
only **527 (13.1%) would actually have filled profitably at REALISTIC
size** - median edge at real size +7.8%, median fillable size 10
contracts (the sweep-target cap). Same-venue arb (structurally
risk-free, no cross-venue settlement assumption) is rarer (125
candidates) but fills more reliably: 34 (27.2%), median edge +3.3%,
same median size.

**The dominant failure mode, precisely quantified for the first time**:
90% of all cross-venue misses (3,236 of 3,591) were `unprofitable_at_
size` - the edge looked real at the quoted top-of-book price but became
an actual LOSS (median realistic edge **-2.9%**) the instant real depth
was checked. This is the "one-lot quote" trap this project has
suspected since the very first MLB finding (step 6) and repeatedly
re-confirmed since - now measured directly rather than inferred: nine
times out of ten, an apparent cross-venue edge is not just smaller than
it looks, it's a loser.

**The concentration problem, also quantified for the first time**: the
527 "would-fill" cross-venue results collapse to only **15 distinct
real games** over 17.8 hours - naive per-fill notional (~$4,376 total)
and naive per-fill PnL (~$589 total) both wildly overstate what's
achievable, because one real game's moneyline/spread/total/F5 markets
firing together is ONE correlated bet in four costumes, not four
independent opportunities - directly confirming, with real numbers this
time, the diversification caveat this file already raised about an
earlier (pre-depth-fix, later-shown-to-be-inflated) $1,590/45-min
estimate.

**Bottom line, matching this file's own "Realistic expectations"
section almost exactly, now with real evidence behind it rather than
just prior research**: a real, repeatable edge DOES exist, but it's
thin - concentrated in roughly 15-25 real underlying events a night
across both strategies combined, filling profitably at real size only
13-27% of the time depending on strategy, at modest (3-8%) edges. Not
nothing, and not the earlier inflated headline either - squarely
"modest, uncertain upside, plausibly a few hundred dollars a month," the
exact ceiling this file has held throughout. This is ONE 17.8-hour
sample (mostly MLB + WTA tennis, since that's what was live) - not yet
enough nights to call this settled the way the pre-game moneyline result
was settled, but it's the first number worth trusting since the fixes
landed.

**What this justifies doing next**: leg-failure/unwind logic (step 9)
now has real evidence behind building it, rather than being speculative
- a real, if modest, edge means a real leg-failure someday has real
consequences worth having an automated response to, before `DRY_RUN`
is ever reconsidered. Still not done as of this writing.

## +EV: `EV_DRY_RUN` split from arb's `DRY_RUN`, and a sharp-book coverage experiment — 2026-09-16

Michael: "lets move toward actual order as fast as possible. also run
experiment on which sharp book to use." Two threads, same session.

**`config.EV_DRY_RUN` is now a SEPARATE flag from arb's `config.DRY_RUN`.**
Both `bot/executor.py`'s arb path and `bot/ev_executor.py`'s +EV path used
to read the exact same `config.DRY_RUN` — meaning flipping it to move
toward real +EV orders would have ALSO turned on real arb order
placement, despite arb still having no proven edge (see the 17.8h finding
right above this section) while +EV already found a real signal (the
BYU-Colorado State convergence, same day - see the checkpoint above).
Split cleanly: `bot/ev_executor.py`'s dry-run check now reads
`config.EV_DRY_RUN` (default `True`, same safety default as `DRY_RUN`);
`bot/executor.py` and arb's `DRY_RUN` are completely untouched. Also gave
+EV its OWN, smaller trade-size/risk caps —
`EV_TRADE_SIZE_DOLLARS` (default $5, vs arb's $25 `MAX_TRADE_SIZE_DOLLARS`),
`EV_MAX_DAILY_LOSS_DOLLARS` (default $25, vs arb's $100), and
`EV_MAX_CONCURRENT_POSITIONS` (default 3) — reasoning: a +EV bet is
UNHEDGED (loses the full stake outright if wrong, unlike an arb leg's
few-cents-of-slippage failure mode), and as of this writing only ONE
credible signal has ever been observed in ~2 days of real Pro-tier data,
so starting small is deliberate. `bot/risk_manager.py`'s `RiskManager`
now takes optional `max_trade_size_dollars`/`max_daily_loss_dollars`/
`max_concurrent_positions` constructor overrides (all default to the
existing global `config.MAX_*` constants when omitted — zero behavior
change for `bot/main.py`'s arb `RiskManager()`); `bot/ev_main.py`'s
`main()` constructs its own instance with the `EV_*` values instead. 12
new tests (1172 total): `test_risk_manager.py` covers the override
constructor directly, including that two differently-configured instances
never share state; `test_ev_executor.py` proves the independence both
directions (flipping arb's `DRY_RUN` alone does NOT enable a real +EV
order; flipping `EV_DRY_RUN` alone, with arb's `DRY_RUN` left `True`,
DOES call the real `executor._place_kalshi_order`). Live session
(`bot.ev_main`) restarted the same day to run this.

**Still `EV_DRY_RUN=True` as of this writing — this is built and ready,
not yet flipped.** `bot/ev_live.py` (the in-game +EV path) was checked
too: it never calls `ev_executor.execute_ev_opportunity()` at all — still
detection-only, unaffected by any of this. So the only path that could
ever place a real +EV order today is `bot/ev_main.py`'s pre-game loop,
once `EV_DRY_RUN` is explicitly flipped.

**Sharp-book coverage experiment (`bot/sharp_book_coverage.py`, new).**
Michael's framing was "you don't always need all of them to increase the
volume of trade available" — tested directly against real Pro-tier data
by re-running every non-empty subset (15 total) of `SHARP_BOOKS`
(pinnacle/circa/betonline/bookmakereu) through the SAME already-fetched
event data (one API sweep per sport, not one per subset — SportsGameOdds
returns every book's odds on one event fetch regardless of which books
`SHARP_BOOKS` names), counting both raw records (>=1 book quoted) and
"actionable" records (n_books>=2, the `MIN_SHARP_BOOKS_FOR_CONFIDENCE`
gate `bot/ev_matcher.py`'s `sharp_flags()` actually enforces — anything
under 2 gets flagged, and a flagged match is never traded).

**The literal hypothesis doesn't hold under the current code's mechanics,
and it's worth being precise about why**: `MIN_SHARP_BOOKS_FOR_CONFIDENCE`
is an "any N of whichever of `SHARP_BOOKS` quoted" threshold, not "these
specific N books" — so a smaller subset is a strict constraint on which
pairs can count, and the full 4-book set mechanically can never produce
LESS actionable volume than any subset of itself (confirmed: every
size-4 row in the experiment output hit exactly 100%, the ceiling, in
every sport/family tested). Removing a book from `SHARP_BOOKS` can only
hold volume equal or reduce it — never increase it — under this design.
`SHARP_BOOKS` was NOT changed.

**What the experiment DID find, and it's genuinely useful**: Circa +
BetOnline alone already captures ~80% of the full 4-book actionable
volume in aggregate (217 of 273 actionable records, across NFL/CFB
moneyline/total/spread + tennis match winner) — the marginal 3rd/4th
book adds real but smaller volume on top. And, counter to the usual
"Pinnacle is the gold-standard sharp book" assumption: Pinnacle was the
WEAKEST solo contributor of the four (182 total records vs BetOnline's
274) — traced to a real, non-bug mechanism, not a data problem: `bot/
sharp_ingest.py`'s `_consensus()` only credits a book if its own quoted
line matches SportsGameOdds' designated REFERENCE line for that oddID
(`bookSpread`/`bookOverUnder`) — and Pinnacle, being the book that moves
fastest/prices sharpest, disagrees with that soft-book-driven reference
line noticeably more often than Circa/BetOnline/Bookmaker.eu do.
Confirmed directly: for NFL spread, Pinnacle is PRESENT on 16/237 events
but its line matches the reference on only 7/237 (44% of the times it's
present); BetOnline is present on 33/237 and matches on 26/237 (79%).
Same shape on CFB spread. So Pinnacle isn't unreliable — the current
single-shared-reference-line matching design specifically discounts the
book most likely to lead the market instead of follow it. Noted as a
real limitation of the consensus method, not fixed this pass (the
2-of-4 threshold already tolerates it fine for actionable volume; only
worth revisiting if Pinnacle's OWN line, when it disagrees, turns out to
be the more predictive one — an unproven question, not yet tested).

**Tennis is the one place a smaller book set genuinely is equivalent to
the full 4**: BetOnline and Bookmaker.eu had ZERO WTA match-winner
coverage in this run (0 solo records each) — only Pinnacle+Circa ever
quote WTA at all, so for tennis specifically, `SHARP_BOOKS` reduces to a
2-book set in practice already, with no volume lost by that reality.

**BYU-Colorado State update, same day**: the signal from the last +EV
checkpoint (held at Kalshi ask $0.10 for ~38.7 hours, ~2.1% edge vs a
4-book ~12.7% consensus) has since CONVERGED — ask moved 0.10 -> 0.11 ->
0.12 over the last ~2 hours of this session, edge now ~0.03%, essentially
fully priced. A clean, real demonstration of the exact mechanism this
strategy depends on (a lagging market catching up to sharp consensus),
not a fake/stale artifact — the sharp fair-value estimate barely moved
(12.66%-12.77%) the whole time, only Kalshi's own ask did.

## +EV IS NOW LIVE: `EV_DRY_RUN=False`, real money, $2/bet — 2026-09-16

Michael, asked directly whether to flip `EV_DRY_RUN` now that it's split
from arb's `DRY_RUN`: "Yes, flip it now." Asked directly about size
(offered $5/bet, $25/day as a starting recommendation): "$1-2/bet" —
landed on **$2.00/bet, $10.00/day** (`config.EV_TRADE_SIZE_DOLLARS`/
`EV_MAX_DAILY_LOSS_DOLLARS`, kept at the same 5x bet-size-to-daily-cap
ratio the original $5/$25 proposal had, not left looser just because the
bet size shrank). `bot.ev_main` (PID logged in `logs/ev_main_live_pid
.txt`) was restarted with this config live. **Arb's `DRY_RUN` is
untouched, still `True`** — confirmed directly before restarting.

**A real gap found and closed in the same motion, before the flip
mattered**: `bot/ev_executor.py` had NO durable record of a fill at all —
a filled order (real or dry-run) only ever produced a log line, so once
it scrolled past there was no way to later ask "did that bet actually
win, was it worth it". New `ev_fills` table (`bot/db.py`) — one row per
filled order, capturing the FULL decision-time context (ask/fair_prob/
n_books/fee/net_edge, plus `event_ref` = SportsGameOdds' own eventID for
later resolution) and a `dry_run` flag so simulated and real fills stay
distinguishable in the same table. `execute_ev_opportunity()` now calls
`db.log_ev_fill()` right after a fill, wrapped the same fail-safe way
`_record_naked_position()` already is (a DB write failure is logged but
never suppresses the real fill result).

**`bot/ev_bet_analysis.py` (new)** — Michael separately asked for "an ev
bet analysis tool to see if the bet is actually profitable" and pasted an
elaborate sketch (Postgres, FastAPI, Next.js, Celery, Monte Carlo
simulation, Bayesian EV inference — a full research-platform design),
explicitly asking for "a shortened and minimized version". Built as ONE
script reusing what already exists — no new database, no new data
source, no new dependency:
  - **Resolution**: pulls each open fill's real final score from
    SportsGameOdds (`sgo.get_events_by_ids()`, already used by
    `bot/ev_live.py`) and grades win/loss/push using the SAME
    `_game_points()` helper `bot/book_backtest.py` already built and
    tested for scoring a BOOK's prediction against the real outcome —
    imported and reused directly, not re-derived a second way. Handles
    moneyline/match (winner comparison), spread (margin-vs-line, same
    push-on-exact-tie handling as `book_backtest.py`'s own
    `spread_predictions()`), and total (combined-vs-line). A game less
    than 1 day past its recorded `game_date` is left alone (games run
    long/get postponed a day); one still unresolved after 14 days is
    marked `unresolvable` rather than retried forever.
  - **Report**: realized vs. expected PnL (`net_edge * size_dollars`, the
    same style of estimate `bot/executor.py`'s own arb PnL calc already
    uses), a Brier score comparing predicted `fair_prob` against the real
    0/1 outcome (literally reusing `book_backtest.py`'s own calibration
    idea, now applied to judge THIS strategy's bets instead of a sharp
    book's), and a plain normal-approximation 95% CI on realized PnL
    using Python's stdlib `statistics` module — the minimized version of
    the mega-doc's Monte Carlo/Bayesian "is this real or am I just
    running bad" question. Explicitly prints a small-sample caveat below
    n=30 rather than reporting false precision. Separates real fills from
    dry-run fills into two buckets so the (still-empty) real track record
    is never diluted by simulated history.
  - **Deliberately NOT built**: a second database, a web dashboard,
    execution-quality/CLV-by-holding-period tracking, Kelly sizing,
    drawdown percentiles, cross-platform lead/lag analysis, strategy
    tagging/thesis logging. All real ideas from the sketch Michael
    shared — worth it once there are tens of resolved bets, not before.
  - 17 new tests (`test_ev_bet_analysis.py`, all pure-function — grading
    and pnl math only, no live network/DB calls) + 2 more in
    `test_ev_executor.py` covering the `db.log_ev_fill` wiring itself
    (called with the right args; a DB write failure doesn't suppress a
    reported fill). 1191 tests total. Live-smoke-tested against the real
    (currently empty) `ev_fills` table with zero crashes — `python -m
    bot.ev_bet_analysis` also calls `db.init_db()` first specifically
    because the already-running `bot.main`/`bot.ev_main` processes
    called it once, before `ev_fills` existed in the schema, so the live
    DB file needed the new `CREATE TABLE IF NOT EXISTS` to actually run
    once before this table existed.

`python -m bot.ev_bet_analysis` is also still runnable by hand anytime for
a fresh read. Nothing has filled yet as of this writing (the flip only
just landed); the first real answer to "is this actually profitable" is
still pending real fills AND their games finishing.

**Wired to run automatically, same day, right after Michael asked "next
step"**: `bot/ev_main.py`'s own loop now calls `ev_bet_analysis.
resolve_pending()` itself every `config.EV_RESOLVE_INTERVAL_SECONDS`
(default 6h, its own cadence - deliberately much longer than the 300s
poll interval, since checking whether a game finished doesn't need
poll-cycle frequency) - closes the "someone has to remember to run this"
gap: real fills now get graded on their own as games finish, with no
person needing to remember. Wrapped in its own try/except so a bad
resolve pass logs an error rather than killing the whole +EV loop, the
same fail-soft pattern `poll_once()`'s own family loop already uses.
1211 tests total. Live session restarted the same day to pick this up -
died silently and was noticed/restarted mid-session (no traceback, the
same external-kill signature - terminal/sleep, not a code bug - already
seen and documented earlier this project); zero fills existed yet at
that point, so nothing was lost.

## Polymarket coverage fix + a NEW wording change found — 2026-10-09

Michael: "lets focus on improving the arb-bot". First look at the live
logs showed the arb bot was watching almost nothing: `bot.live_detector`
had 8 Polymarket markets subscribed out of thousands, and every
`bot.main` family after the first two logged "0 Polymarket US".
**Root cause**: `polymarket_client._events_list()` returned `[]` while the
shared rate-limit cooldown was open, so any ingest during a cooldown saw
zero Polymarket markets, and live_detector locked that empty roster in
for a full 600s rescan. The cooldown itself kept tripping because
live_detector's ingest made one REST `bbo()` call per market for prices
it never used (the WebSocket supplies them).
**Fixes**: (1) `_events_list()` now serves the last SUCCESSFUL list per
sport (up to `config.POLYMARKET_EVENTS_STALE_MAX_AGE_S`, 30 min) instead
of `[]`; prices never come from this list, so stale-list ≠ stale-price.
(2) `polymarket_client.disable_rest_prices()`, called only from
live_detector's `__main__`, makes `_bbo()` a no-op in that process.
Verified live first: the PM WebSocket delivers a full book snapshot
~0.6s after subscribe, even on quiet markets. The executor's pre-trade
recheck uses `get_moneyline_bbo()` (not `_bbo()`), so it still fetches
a real price. Result: 8 → 1,805 PM markets watched, 1,954 Kalshi
tickers, zero rate-limit trips on restart. 1,480 tests.

**Polymarket US wording change - FIXED the same day** (Michael: "ok go
ahead"). 19 Polymarket families had silently stopped ingesting: every
spread (MLB/F5/CFB/NFL/NFL-1H/NFL-quarters+2H/tennis game+set), NFL team
total/1H team total/overtime/1H+period winners, and MLB F5 winner/total/
team total/extras. Three distinct causes:
  1. **Spreads - a SEMANTIC change.** Old: "<TEAM> wins by more than L".
     New: "[the] <S> cover[s] a +/-L <point|run|game|set> spread", with
     each physical side's description now the signed line ("+2.50"/
     "-2.50"). "S covers -L" == "S wins by more than L" (cover = long);
     "S covers +L" == NOT "<other> wins by more than L" (cover = SHORT
     side, covering team = the other one). New shared decoder
     `bot/pm_spread_wording.py` (`decode()`), used by all 7 spread
     normalizers, REJECTS unless four independent signals agree:
     description sign, both sides' signed lines (exact negations), the
     market's `line` field, and the slug's pos/neg - plus the subject must
     be the long side's team and an optional `scope` regex pins the game
     window ("in the first half of the", "at the end of the first 5
     innings", full game = not first/second/third/fourth). Across ~3,000
     live spread markets none of the cross-checks ever disagreed.
     **Live price check, both orientations, every spread family** (47
     matched pairs, 4 pos + 4 neg per family where available): Kalshi and
     Polymarket "cover" mids agreed within a few cents on all 47, e.g.
     Jaguars +1.5 Kalshi 0.745 / PM 0.74 (a backwards decode would read
     ~0.26).
  2. **MLB postseason naming**: "MLB game scheduled for" became "MLB AL
     Division Series Game 5 scheduled for", breaking every MLB regex that
     pinned the literal phrase -> `MLB\b[^.]{0,60}? scheduled for`.
  3. **NFL rewordings, same meaning**: team totals ("Team Point Total
     settles Over if X scores more than L points in the full game of
     the"), 1H team totals ("Team 1st Half Point Total settles Over
     if..."), overtime ("This market settles Yes if overtime..."), and
     1H/period winners ("settle to the team that scores more points in
     the <period> of the").
Resolution-drift templates (`*_resolution.py`, `nfl_periods.py`) updated
for the same wording-only changes. Also: `nfl_teams` alias "NOLA Saints".
Result: 8 -> 4,489 Polymarket / 4,634 Kalshi markets watched live, every
family ingesting with only benign rejects (closed tennis markets,
pre-existing CFB slug-date mismatches).

**NFL replay window - ACCEPTED (Michael: "yes", 2026-10-09).** Every NFL
Polymarket family EXCEPT overtime now says "within two weeks" for a
postponed game (Kalshi: 48h) - the same 2-day-vs-2-week tail risk already
accepted for MLB/CFB. `nfl_resolution.py`/`nfl_periods.py` templates now
EXPECT two weeks ("2-week replay window"); overtime still expects two
days. A future change either way still flags as drift. Live re-check
after the change: 0 NFL resolution flags anywhere except 4Q spreads.

**Deliberately STILL FLAGGED (genuine resolution mismatch):**
  - **NFL 2nd Half**: Polymarket now says "Overtime is included if
    played"; Kalshi excludes OT -> genuinely different bets.
  - **NFL 4th Quarter spread**: Polymarket text no longer mentions OT at
    all (4Q winner/total still say "overtime is not included"); Kalshi
    excludes OT. Ambiguous -> flagged until Polymarket says otherwise.

**A SECOND real bug found verifying this live (pre-existing, not from
the wording change)**: `LiveTennisMatch`/`LiveTennisSetWinner.
update_polymarket()` assigned long -> player_a, but player_a/player_b are
ALPHABETICAL, so whenever the alphabetically-first player was on
Polymarket's short side both players' live prices were swapped. Seen live:
ATP Fery vs Khachanov, Kalshi Fery 0.27/Khachanov 0.74 vs "Polymarket"
Fery 0.74/Khachanov 0.27 - an exact mirror, a fake 47-77c DISAGREEMENT,
while PM's real long side (Khachanov) was ~0.80. Same bug the +EV side
already fixed in `ev_live.py` in September; never ported here. Fixed via
`_update_tennis_player_sides()` routing by each side's ingest-time
`price_source` (pmus_long_quote/pmus_short_quote). Regression tests
proven to fail on the old code. Every pre-2026-10-09 tennis match/set-
winner window in `data/live_windows_*.jsonl` should be treated as
suspect (roughly half had swapped Polymarket prices). Only flagged/
monitor-only data was affected - tennis is never auto-executed.

Execution scope re-confirmed in code while doing this: only MLB moneyline
can place real orders (`bot/main.py`'s `_process_matched_game`, and
`LiveGame` - the only Live* class that forwards `risk_manager`). Every
family fixed here is monitor-only. 1,497 tests.

## CFB moneyline real execution + DISAGREEMENT-only gate — 2026-10-10

Michael chose "Auto-trade CFB moneylines" then approved allowing
DISAGREEMENT-only windows ("Yes, allow DISAGREEMENT-only"). Why both were
needed, from ~23h of post-fix WebSocket data (2026-10-09 04:05 -> 10-10
03:00): 2,606 closed cross-venue windows, 3,992
simulated executions; only **5 of 3,120 windows were unflagged at the
moment they opened**, because DISAGREEMENT (venue asks >~5c apart) fires on
essentially every real arb - a +3% edge almost requires that gap. With
"block anything except DISAGREEMENT", 31 windows were eligible, 14 would
have filled (+3-6%, 10 contracts), ~5 distinct CFB games - all CFB
moneyline/spread plus one tennis match.
Changes:
  - `executor.execute_matched_opportunity(..., fee_fn=None,
    allow_disagreement=False)`. `fee_fn` = the traded sport's fee formula
    for the fresh recheck (CFB's Kalshi fee is DOUBLE MLB's - rechecking
    CFB with MLB fees would understate cost). `allow_disagreement=True`
    lets DISAGREEMENT-only flags through; EVERY other flag (STALE QUOTE,
    STALE PRICE, THIN BOOK, resolution drift, missing ask) still blocks.
    Defaults keep `bot/main.py`'s REST path exactly as before (strict
    gate, MLB fees) - the REST path doesn't run the per-tick hazard checks.
  - Polymarket side now read from the record's `price_source` label
    (pmus_long_quote/short) when present, falling back to away/home.
  - `live_detector._EXECUTION_FEE_FN` = {LiveGame: compute_mlb_fees,
    LiveCfbGame: compute_cfb_fees} is the allow-list of families that may
    place real orders; `_attempt_real_execution()` refuses anything else.
    `LiveCfbGame.recompute()` now forwards risk_manager.
  - Caps unchanged: $10/trade ($5/leg), $30/day kill switch, 3 concurrent.
    Balances at enable time: Kalshi $57.15 cash (24.89 + 32.27 across two
    exchange indices - down from ~$713 on 9/16), Polymarket buying power
    $286.43. 1,510 tests.

## Equal-contract sizing, leg-in execution, WebSocket pricing — 2026-10-10

First CFB Saturday with real execution enabled (3am-7:25pm, 90 games):
the gate blocked 2,439 windows on hazard flags and let 85 through, but
**0 orders were sent**: 74 pre-trade REST rechecks got Polymarket's
Cloudflare "Access denied | gateway.polymarket.us" page (this IP was
being rate-limited by bot.main's own per-market bbo() volume - 327 trips
since 10-09), and the 32 rechecks that worked all showed the edge gone
(median -2.8%). Michael: "fix also use the websocket to find price".

**A REAL, SERIOUS executor bug found while doing this (never hit live -
no real order had been sent): the executor sized each leg in equal
DOLLARS (trade_size/2 per leg), not equal CONTRACTS.** An arb pays $1 per
contract PAIR; Kalshi 0.14 + Polymarket 0.745 at $5/leg = 36 vs 7
contracts, i.e. a lopsided directional bet. Harmless-ish near 50/50 MLB
prices, badly wrong at CFB's lopsided ones. Fixed in
`executor.execute_matched_opportunity()`:
  - **Sizing**: one count N for both legs = floor(trade_size / (k_ask +
    p_ask)), capped by each leg's live top-of-book size; both order
    functions take an explicit `count` (`_place_kalshi_order(...,
    count=)`, `_build_polymarket_order_request/_place_polymarket_order(...,
    count=)`).
  - **Leg-in**: Kalshi first (IOC, N). 0 filled -> stop, no exposure (the
    old blind two-leg send could leave EITHER venue naked). Then
    Polymarket for exactly Kalshi's fill. If Polymarket fills less, the
    excess Kalshi contracts (exact count, reduce_only) are sold back via
    `_resolve_via_unwind`; hedged pairs stay. A Kalshi send exception, or
    a "filled" response with no usable fill_count, is UNKNOWN state:
    alert row + LegFailure + counted open, Polymarket never sent.
  - **WebSocket prices**: `live_quotes=` callable - the fast path passes
    one reading both legs' live ask AND size from the WS-fed side objects
    at call time; no REST before sending. Unknown size -> no send. REST
    recheck remains only for callers without live_quotes (bot.main).
  - `bot/main.py` no longer fetches Polymarket prices at all
    (`config.MAIN_POLYMARKET_REST_PRICES`, default off) - live_detector
    owns pricing and execution. Polymarket REST answered normally again
    within minutes of stopping it.
1,520 tests. Both bots restarted 2026-10-10 19:36.

## First real orders (8 sent, 0 filled) and the execution policy that followed — 2026-10-10

7:36-8:50pm: 211 windows reached the gate, 17 passed (DISAGREEMENT-only),
**8 real Kalshi IOC orders were sent - all canceled, 0 filled**; the other
9 were repeats on already-attempted games. Kalshi's own order records
confirm the orders were built correctly (buy yes, limit = quoted ask,
equal-contract count, IOC) and the leg-in flow worked: Polymarket was
never sent, $0 spent. The WS book replica was re-verified against REST
(11/12 identical, 1 off by a 1c tick) - so the misses were real: every
attempt was Kalshi 5-8c cheaper than Polymarket and the cheap ask was gone
within ~300ms (the same frozen/phantom cheap-quote pattern as Known Gaps
step 6). The simulator said 144 fills in the same period - treat its
"would_have_filled" as optimistic, not a forecast.
Also seen in the same Kalshi order list, NOT from this bot: 4 NFL prop
market orders at $0.99 (KXNFLTD x3, KXNFLPASSATT x1, ~$146, ~11:30am
10-10) - flagged to Michael (manual, or bots on another machine?).

Michael: "ok lets do all three and fix these" -> changes:
  1. **Clean-miss retry**: a Kalshi leg that fills NOTHING is archived via
     `db.release_arb_fill_after_miss()` (game_key -> '<key>#miss<id>',
     status 'unfilled'), freeing the UNIQUE game_key; `RiskManager.
     unmark_executed()` clears the in-memory lock. `db.arb_miss_stats()`
     (exact-prefix match, not LIKE - '_' appears in real keys) feeds a
     cooldown (`config.ARB_RETRY_COOLDOWN_S`, 20s) and cap
     (`ARB_MAX_ATTEMPTS_PER_GAME`, 10) checked in the executor. Any real
     fill / partial / unknown state stays locked forever, as before.
  2. **Clean windows only**: `config.ALLOW_DISAGREEMENT_TRADES` (default
     off) - DISAGREEMENT no longer passes the fast-path gate. To make that
     viable, `live_detector._maybe_execute()` now attempts on ANY tick a
     window is open AND fully clean (pre-filtered by the same gate, at most
     once per cooldown per live object), not only the opening tick -
     windows are rarely clean when they open (5/3,120) but often become
     clean partway (42/1,069 clean at close in ~70 min).
  3. Kept running. 1,529 tests. live_detector restarted 21:14.

## Slippage budget on limit prices — 2026-10-10 (Michael: "move to the next step")

The 0/8 real fills were IOC limits priced EXACTLY at the quoted ask - any
1c move killed them. `executor.execute_matched_opportunity()` now prices
each leg at ask + s, where s is the largest 1c step <=
`config.ARB_MAX_SLIPPAGE_CENTS` (default 2) for which the trade still
clears MIN_ARB_EDGE with BOTH legs filling at ask + s (s = 0, the old
behavior, if even 1c breaks it). Limits capped at 0.99; Kalshi limit
rounded to 1c ticks. Contract count is sized against the worse (limit)
prices so the $ cap holds; realized PnL is booked from ACTUAL fill prices
(missing Kalshi fill price -> assume the limit, the worst case). Most
valuable on the Polymarket leg: a Polymarket miss after a Kalshi fill
forces a loss-making sell-back. 1,533 tests. live_detector restarted 21:23.

## Real execution expanded to every mappable family — 2026-10-10

Michael: "expand to more markets that is currently running". Real orders
were MLB + CFB moneyline only; now 26 of 27 Live* families (all but
`LiveTennisMatch` - retirement-settlement mismatch, monitor-only
indefinitely). Two blockers solved:
  - **Order mapping derived, not guessed.** `live_detector.
    derive_exec_map(live)` runs a deep copy's OWN `update_kalshi`/
    `update_polymarket` on synthetic books (Kalshi yes ask 0.37 / no ask
    0.71; Polymarket long 0.41 / short 0.71) and records which named side
    received which price -> {side: (ticker, yes|no)} / {side: (slug,
    long|short)}; any unmapped/ambiguous side -> None -> never trades.
    Computed once per object (cached `live.exec_map`) and passed to the
    executor as `leg_map`; the executor refuses if its refs disagree with
    the combo's. Live check 2026-10-10: 2,113/2,113 objects mapped;
    single-ticker families map exactly one yes + one no side, moneyline-
    shaped ones two yes sides.
  - **Kalshi YES legs only, for now.** `_unwind_kalshi_position` and the
    fill-price bookkeeping assume a held YES position, so a combo whose
    Kalshi leg is a NO contract (e.g. under, no_cover) is skipped
    (`leg_map["kalshi_side"] != "yes"`). Supporting NO legs = generalising
    the unwind (reduce_only buy-yes) + fill-price convention - not done.
`_EXECUTION_FEE_FN` now maps every allowed class to ITS sport's fee
formula (mlb/cfb/nfl/tennis); all 27 classes forward risk_manager into
`_recompute_window` (the allow-list in `_maybe_execute` is the real gate).
Everything else unchanged: clean windows only, equal contracts, Kalshi
first, slippage budget, retry-after-miss, $10/$30/3 caps. 1,545 tests.
live_detector restarted 21:41.

## Kalshi NO legs tradeable — 2026-10-10 (Michael: "commit and continue the next step")

Committed the session's work first: e84af1f on branch
`arb-execution-and-polymarket-fixes` (not pushed, `main` untouched).
Then: combos whose Kalshi leg is a NO contract (under, no_cover, ...) now
trade - roughly doubling eligible directions in every single-ticker
family. `kalshi_side` comes from the derived leg map; a NO buy is
`_place_kalshi_order(side="no")` (Kalshi encodes it as a YES sell at
1 - price); the REST recheck reads `no_ask` for NO legs. Sell-back of an
unhedged NO excess: `_unwind_kalshi_no_position()` - BUY YES with
reduce_only (Kalshi nets YES/NO on one market, so this reduces the NO
holding and can never flip it), priced off a fresh no_bid minus
UNWIND_KALSHI_SLIPPAGE_CENTS; the YES fill price is converted back to NO
terms for PnL. NO-leg PnL is booked at the LIMIT price (worst case) since
the reported fill-price convention for these orders isn't proven.
Live zero-risk probe: 1 contract "buy NO @ $0.01" (unmarketable, IOC) on
KXMLBGAME-26OCT122000CLETB-CLE - accepted, canceled, 0 filled, balance
unchanged ($237.05); Kalshi recorded it as "sell yes @ 0.99", confirming
the encoding and that it's accepted without an existing position. The NO
*sell-back* path (reduce_only buy-yes against a real NO holding) has NOT
been exercised live - it only runs after a partial Polymarket fill.
1,548 tests. live_detector restarted 21:58.

## ATP Challenger added; tennis match winner now trades — 2026-10-11

Michael: "add atp market". Of Kalshi's ATP series with open markets, the
only head-to-head one not covered was **KXATPCHALLENGERMATCH** (134 open)
- the rest are props/futures (exact score, doubles, rankings, tournament
winner) and stay out of scope. Kalshi's Challenger rules text is word-for-
word KXATPMATCH's, same fee_multiplier 1; Polymarket US lists these matches
inside its MAIN ATP series 16 (128 of 133 Kalshi Challenger players
present; series 156 "ATP Challenger Qualifiers" was empty). So
`tennis_ingest.TOURS["atp"]["extra_match_series"]` adds it to the same
match-winner path - nothing else changed. Live: 67 Kalshi Challenger
records, 62 cross-venue matches, 0 rejects; all 62 pairs' raw full names
identical on both venues (Spanish/Portuguese double surnames make Kalshi's
ticker codes look mismatched - e.g. ...RODCUE for "Agustin Eduardo Cuellar
Lorberg" vs "Lorenzo Joaquin Rodriguez" - but the names agree). Tennis
match-winner objects 13-24 -> 69.

**Tennis match winner (ATP, ATP Challenger, WTA) now places real orders**
- Michael explicitly chose "Allow trading match winners" after being told
the retirement-settlement mismatch (PM: opponent wins; Kalshi: discretionary
fair price) can turn a trade into a loss of most of its stake. This
REVERSES the earlier "monitor-only indefinitely" stance above; the
mismatch is now accepted tail risk like the MLB/NFL postponement-window
difference. `LiveTennisMatch` is in `_EXECUTION_FEE_FN` (tennis fees).
1,550 tests. Both bots restarted ~01:45-01:49.

## Report + fixes — 2026-10-11 ~2am (Michael: "run the report and fix what is not working")

Since the 2026-10-10 21:14 execution changes: 844 windows opened, only 2
real orders (Hawaii@Arizona St ML, both clean misses, $0), 10 refusals.
Three real problems found and fixed:
  1. **The test suite had been writing to the LIVE data/arb_bot.db.** A
     handful of runs on 10-10 (before a missing stub was added) let the
     executor's clean-miss release rewrite real arb_fills row 1 six times
     (`...georgia@alabama#miss1#miss1...`). Fixed for good with
     `tests/conftest.py`: an autouse fixture points config.DB_PATH at
     tmp_path for EVERY test. Verified: a full run leaves the live DB
     byte-identical.
  2. **Pre-retry-feature misses still locked their games forever** (rows
     2-8 were 'unfilled' but never archived - Boise St@Fresno St was refused
     10x during clean windows). Repaired in the live DB (backup:
     data/arb_bot.backup-before-arbfills-repair-20261011.db): every
     'unfilled' row is now '<game_key>#miss<id>'.
  3. **"Clean window" counts were misleading.** Close records carry only
     the CLOSING tick's flags, and the STALE/THIN checks only run while the
     edge is above threshold - so a window flagged stale the whole time it
     was open can close with flags == []. The 22 "clean" closes here (and
     the 16 "clean fills" reported 10-10) overstate real tradeable
     moments. Close records now include `exec_ticks`, `exec_clean_ticks`
     and `exec_block_reasons` - what the execution path actually saw on
     every tick (`live_detector._flag_kind` categories).
Not bugs: derive_exec_map still maps 2,117/2,117 objects after simulated
streaming updates; DISAGREEMENT appears on 675 of 710 closes - real
edges almost always come with a venue disagreement, so the clean-only
policy is what keeps order volume low (a strategy finding, not a defect).
1,552 tests. live_detector restarted 02:06.

## Real 1-contract fill tests on both venues + a dangerous Polymarket fill-reading bug — 2026-10-11

Michael asked what blocks real fills. Every one of the 10 real Kalshi IOC
misses kept showing the same cheap ask in the WS feed AFTERWARDS (e.g.
Penn St @0.09 reappeared 30x), yet the feed matched REST 11/12 - so with
his OK ("Yes, run the test") two tiny real fills were placed:
  - **Kalshi**: 1 x KXNCAAFGAME-26OCT17ELONSTAN-ELON yes @ the displayed
    $0.03 on a quiet pre-game market -> FILLED in 289ms (+$0.0021 fee).
    Order path proven; the in-game misses are flickering market-maker
    quotes (pulled/re-posted faster than any IOC can land), not a bug.
    Holding 1 contract, settles itself 2026-10-17.
  - **Polymarket US**: 1 x asc-nfl-phi-jax-2026-10-11-pos-33pt5 BUY_SHORT
    @ $0.035 -> **filled for real** (orders.retrieve: ORDER_STATE_FILLED,
    cumQuantity 1, leavesQuantity 0; position netPosition -1, cost 0.035)
    **but the create() response had "executions": [] and the bot read it
    as "unfilled"**. In a real arb that means: Kalshi fills, Polymarket
    "misses" (actually filled), bot sells Kalshi back -> an UNHEDGED
    Polymarket position the bot thinks is flat. Also: Polymarket reports a
    BUY_SHORT fill as the LONG price (avgPx 0.965 for a 0.035 short).
    Polymarket commission on that fill: 0 bps.
Fixes in `bot/executor.py`: `_place_polymarket_order` now confirms any
not-clearly-filled create() via `orders.retrieve(id)` (`_confirm_
polymarket_fill`, ~1s of 0.2s polls) and parses the order record
(`_polymarket_fill_from_order`); short fills converted (`_short_price`);
if the state still can't be confirmed -> status "unknown". The executor
treats an unknown Polymarket result (or a Polymarket send exception)
AFTER a Kalshi fill as: alert + LegFailure + counted open, and does NOT
sell Kalshi back (status 'polymarket_unknown') - a human checks both.
Verified on the real order: old reading "unfilled 0", new reading
"filled 1 @ 0.035". 1,557 tests. live_detector restarted 02:40.
Next step proposed (not built): "maker mode" - rest Kalshi limit orders
at arb-locking prices instead of IOC-chasing flickering asks.

## Maker mode — built ON TOP of the IOC fast path, 2026-10-11

Michael: "build it but dont completely replace the current. just build one
on top so if doesnt work just go back to the current one". Motivation:
10/10 live IOC misses vs an instant fill on a quiet market; a 10-minute
side-by-side measurement on 10 live tennis matches showed Kalshi's best
ask flickers (leaves a price and returns within 2s) ~7.9x per side per
minute (55% of its price moves) vs ~2.7x on Polymarket.

`bot/maker.py` (`MakerManager`, `best_quote`): on every tick of every
allow-listed live object, the highest Kalshi bid that still locks
MIN_ARB_EDGE against Polymarket's current ask (+ slippage budget) is
RESTED - only when it sits <= MAKER_MAX_GAP_CENTS (2) below Kalshi's ask
(a crossing price is left to the IOC path). Kalshi-side STALE/THIN and
DISAGREEMENT flags don't block (a maker posts, it doesn't hit); Polymarket-
side flags and rules drift do. Fill -> hedge exactly that count on
Polymarket (IOC, confirmed fill); if Polymarket moved beyond
MAKER_MAX_HEDGE_LOSS_CENTS (1) or fills short -> sell the excess Kalshi
back; unknown -> alert, no sell-back. One game, one fill.
New plumbing: `bot/kalshi_fills.py` (private "fill" WS channel - the REST
order lookup LAGS, verified live: a fresh order 404s, a canceled one still
reads "resting"), `executor._place_kalshi_order(..., resting_until=,
client_order_id_prefix="mk-")` (GTC + expiration_time +
cancel_order_on_pause; verified live that Kalshi itself cancels at expiry),
`_cancel_kalshi_order`, `_get_kalshi_order`, `_list_resting_kalshi_orders`.
Safety: MAKER_MODE=0 -> exactly the pre-maker behavior; the IOC path skips
games the maker owns; 5 contracts/order, max 2 resting, resting orders count
toward MAX_CONCURRENT_POSITIONS; orders re-quoted on any price change,
expire on Kalshi after TTL(30)+5s; leftover "mk-" orders canceled at
startup; a cancel that fails/removes nothing keeps the game locked until
the Kalshi expiry passes; `reconcile()` every 10s hedges any fill the
feed missed; kill-switch SystemExit in the worker re-raised on the loop.
Found + fixed going live: the fill feed dropped on keepalive timeouts
because `_ingest_all()` (~40s) and first-tick `derive_exec_map` (~2,100
deep copies) ran ON the event loop - both now run in an executor thread
(this also stops the 10-minute rescan freezing the price feeds). First
live run (3-4am, ATP Challenger in play): ~25 resting orders, correctly
priced, re-quoted as Polymarket moved, 0 fills; no fill-feed drops after
the fix. Read-only probe at the same hour: of 2,057 priced markets, 0 came
within 2c of a locking bid at once (normal pre-game overround needs 6-10c)
- maker mode is for live-play swings, not quiet books. 1,593 tests.

## Maker mode's first live day: adverse fills + a frozen position count — 2026-10-11

Overnight run 03:34-15:18: 423 maker orders posted, **3 filled - all 3
adverse**: each filled within ~0.05-0.6s of being posted, at the moment
Kalshi moved and before Polymarket followed, so the hedge was already
beyond MAKER_MAX_HEDGE_LOSS_CENTS. The bot correctly refused to hedge,
but the reduce-only sell-back (fresh bid - 5c, IOC) didn't fill either,
leaving three one-sided bets (Zverev 5 @0.73 won, Andreeva 5 @0.09 lost,
Jaguars 1Q 2 @0.16 won: +$2.58 net, luck). Lesson: on these books Kalshi
leads and Polymarket lags, so a resting Kalshi bid gets hit exactly when
the arb is disappearing. **Maker mode turned OFF** (`MAKER_MODE=0` in
.env); revisit only with a "don't post while Kalshi has just moved and
Polymarket hasn't" guard.
Second, worse bug: those three naked positions were counted as open
forever, so the bot sat at MAX_CONCURRENT_POSITIONS from 06:52 and
refused every trade (maker and IOC) through the whole 1pm-ET NFL slate.
Fixed: `executor.release_settled_positions()` runs every 60s in
live_detector; any open naked_positions row whose Kalshi market settled
or whose Kalshi position is flat is resolved and (if counted by this
process) frees its slot. Also fixed: a fully hedged arb booked via
`record_fill_result(position_closed=True)` decremented a count it never
incremented (silently freeing a naked position's slot) - now
`RiskManager.record_pnl()`. NOT this bot: ~20 fractional-count Kalshi
fills today (NFL props, totals, an MLB F5 total) have no bot
client_order_id - Michael's manual trades or another tool. Watchdog
(scratchpad watchdog.ps1, logs/watchdog.log) restarts either bot if it
dies and keeps the PC awake. 1,597 tests.
Same day, sell-back fix: Kalshi's REST bid lags the WebSocket, so all
three sell-backs were offered ABOVE their own entry price (0.73 -> 0.76,
0.09 -> 0.12, 0.16 -> 0.20) and missed. `executor._unwind_ladder()` (both
YES and NO unwinds) now starts from min(REST bid, entry price) minus
UNWIND_KALSHI_SLIPPAGE_CENTS and retries up to UNWIND_KALSHI_ATTEMPTS (3)
times, one more 5c step lower each time, summing partial fills. Pricing
below the real bid costs nothing extra (an IOC sell fills at the resting
bid), it only makes the exit near-certain. 1,600 tests.
Same day, maker fix attempt: `maker.MoveTracker` + `config.MAKER_GUARD`
(default "both_quiet") - quote only while Kalshi's ask on our side hasn't
DROPPED and Polymarket's hedge ask hasn't RISEN for MAKER_QUIET_S (5s),
after watching the game at least that long; missing prices fail closed.
`maker.PaperMaker` (`config.MAKER_PAPER`, default on, independent of
MAKER_MODE) simulates three variants side by side - none / kalshi_quiet /
both_quiet - with NO orders: 0.3s to land and 0.3s to cancel, fill when
Kalshi's ask reaches the bid (queue ignored -> optimistic fill counts),
hedge judged 0.3s later; outcomes in data/maker_paper_<date>.jsonl and a
"PAPER MAKER" log summary every 5 min. Real maker stays OFF until the
paper adverse rate says otherwise. 1,610 tests.
Same day, two more paper variants. First paper results (~25 min of live
NFL): every simulated fill (2) was adverse, at the instant a score moved
the game - the history-based guard can't see a score coming. Added:
`game_calm` (no market of the same REAL game - `MoveTracker.group_of`,
e.g. '2026-10-11|a@b' - moved >= MAKER_GAME_JUMP_CENTS (2) within
MAKER_GAME_CALM_S (10s)) and `break_only` (quote only while
`bot/game_state.py` says the game is in a break: halftime / "End Qn" /
MLB "Mid/End <inning>"; anything else or a state older than 90s = in
play, no quote). `GameStatePoller` polls each sport's Polymarket events
list (period/live) every 30s through `_events_list` (shared rate-limit
breaker) and logs every distinct period string to
data/game_periods_<date>.jsonl - the real wording isn't documented, so
the break regex must be checked against what shows up. Also found:
SportsGameOdds key is INACTIVE ("Inactive API key", 403) - the Pro trial
ended, so the +EV pipeline has no sharp data. 1,630 tests.

## Lead-lag: Polymarket leg first after a confirmed Kalshi move — 2026-10-11

Michael: "whats the most ideal next step to get a profitable trade to
fill" -> "yes do these" -> "you can always send small contracts to test"
-> "allow the real-order lead-lag code". Evidence: all 10 real IOC misses
were a cheap Kalshi ask gone within ~300ms; all 6 maker fills came the
instant Kalshi re-priced a game event before Polymarket. Kalshi leads,
Polymarket lags - so take the STALE Polymarket price first, then Kalshi's
new (held) price. `bot/leadlag.py` `LeadLagPaper`: a signal = a Kalshi
side moved >= LEADLAG_MOVE_CENTS (2) and held LEADLAG_CONFIRM_S (1.0s,
<= 3s old), Polymarket unchanged since, and the pair locks MIN_ARB_EDGE at
ask + slippage. DISAGREEMENT and Kalshi-side stale/thin flags don't
block; rules/other flags do. Every signal is paper-simulated
(data/leadlag_paper_<date>.jsonl, "LEADLAG PAPER" in the 5-min log
summary). With LEADLAG_LIVE=1 (set in .env) it ALSO sends the real trade,
`executor.execute_leadlag()`: 1 contract only (Polymarket's close_position
closes a whole slug, so one contract keeps a sell-back exact), Polymarket
IOC first -> miss = no exposure; then Kalshi IOC -> miss = sell the
Polymarket contract back via `_resolve_via_unwind`; unknown state on
either leg = alert, no further orders. One real trade at a time, max
LEADLAG_MAX_LIVE_PER_GAME (2) per game, skips games the IOC path traded,
usual risk caps. Off switch: LEADLAG_LIVE=0. 1,645 tests.
First real lead-lag results + three fixes, same evening. 5 sequential
attempts: 2 Polymarket misses (no exposure), 3 Polymarket fills where
Kalshi then missed -> sold back for -$0.01/-$0.14/-$0.09. The Polymarket
leg took 1.0-1.5s to CONFIRM (create() returns no executions; retrieve
404s briefly), so Kalshi landed late. Paper had said 26/27 would fill -
the paper sims are far too optimistic about latency; trust real orders.
Fixes:
  1. **`execute_leadlag` now sends BOTH legs at once** (2 threads); one
     side filled alone -> that side is sold back; unknown state -> alert
     (both legs recorded), no further orders.
  2. **SERIOUS: Polymarket's price field is ALWAYS in LONG terms, even for
     SHORT intents** (confirmed live: SELL_SHORT "0.99" filled as a buy of
     long at 0.785; order records show side=BUY). Every BUY_SHORT the bot
     ever sent passed the short cost P, i.e. "sell long at >= P" - a short
     cost cap of 1 - P: no real price protection. Fills so far were at
     fair prices by luck. `_build_polymarket_order_request` now sends
     1 - P for short; verified live (BUY_SHORT capped at $0.01 -> wire
     0.99 -> correctly unfilled).
  3. `orders.close_position()` priced a short holding's close above the bid
     (never fills) -> `_sell_polymarket_position()`: explicit SELL_LONG/
     SELL_SHORT IOC ladder from min(bid, entry) - 5c, 3 tries, confirmed
     via retrieve + positions; used for any Polymarket sell-back with a
     known side. `release_settled_positions` now also frees Polymarket
     rows once the slug is flat/expired.
Also: lead-lag per-game cap lifted (LEADLAG_MAX_LIVE_PER_GAME=0), up to 4
games in flight at once (Michael: "lift the limit so there can be as many
as test going"). Polymarket's event `period` IS populated in-game (MLB:
'Top 1st', 'Mid 1st', 'Bot 1st', 'End 1st' ...). 1,651 tests.
**ROOT CAUSE of the "Kalshi flicker" misses, found 2026-10-11 ~18:15**:
the Kalshi order-book replica was WRONG, not the market. Kalshi now trades
fractional contracts (fills like 701.25, 64.71), and `kalshi_ws._qty()`
rounded every snapshot level and delta to an int - accumulated rounding
left GHOST levels (e.g. +1.5->2, -0.5->0, -1.0->-1 leaves a phantom 1-lot).
A ghost NO bid at the top makes the YES ask look cheaper than it is. A
live WS-vs-REST comparison on 64 in-play markets: 42/320 mismatches, most
of them exactly a phantom 1-contract top level; Kalshi's own trade prints
around the four lead-lag attempts showed the "moved" prices never traded
(e.g. bot saw LAD F5 yes 0.48, market was trading 0.71). Fixed: quantities
kept exact (`_qty` -> float, OrderBook stores floats, a level is dropped
at <= 1e-9). Re-check: 0/320 mismatches. Every earlier finding that
leaned on Kalshi WS prices (IOC misses blamed on flicker, flicker counts,
maker/lead-lag paper results, many DISAGREEMENT flags) was measured on a
partly-ghosted book and should be re-measured. 1,652 tests.
Loosened fast-path gate, 2026-10-12 03:04 (Michael: "do it"): after the
ghost fix, 67 windows in ~35 min were ALL blocked (every tick had
DISAGREEMENT + Kalshi-side STALE/THIN), 64 lasted < 0.5s. New
`executor.fast_path_blocking()` (shared by live_detector's pre-filter and
the executor): DISAGREEMENT passes with ALLOW_DISAGREEMENT_TRADES,
Kalshi-side STALE QUOTE/STALE PRICE/THIN BOOK pass with
ALLOW_KALSHI_STALE_TRADES; Polymarket-side staleness, rules drift and
missing asks still block. `ARB_MAX_CONTRACTS` caps a fast-path trade
(set to 1). All three set in .env. Kalshi still goes first (a miss = no
exposure). 1,653 tests.
First real fills under the loosened gate, 2026-10-12 ~03:25 (ATP
Challenger): Kalshi FILLED 2/2 (the fixed book is real), Polymarket missed
2/2 and both Kalshi contracts were sold back for -$0.01 each. The
Polymarket order expired at insert (no in-play delay: insertTime ==
lastTransactTime) - its price had moved during the ~0.66s leg-in wait for
Kalshi's confirmation. A WS-vs-REST check of Polymarket's book found no
replica bug (mismatches only on one fast-moving match, both sources
moving, feed <0.7s old). Fix: `executor._parallel_one_pair()` - with
config.ARB_PARALLEL_LEGS (set in .env) and a 1-contract trade, both legs
go out at once; one-sided fill -> sold back; neither -> archived for
retry; unknown -> alert. Also: tests/conftest.py now pins live-tunable
trading switches to code defaults (the live .env's ARB_MAX_CONTRACTS=1 had
leaked into 7 sizing tests). 1,658 tests.
Overnight 2026-10-12 03:38-11:19 under parallel legs: 14 real 1-contract
attempts (all ATP/Challenger tennis), 0 both-filled, Kalshi alone 11,
Polymarket alone 1, neither 2; every sell-back worked; -$0.14. Checked:
Polymarket's WS feed is prompt (low jitter), its orders expire at insert
(no in-play delay) - its cheap quote is simply pulled within a few tenths
of a second. Fixes (Michael: "yes do them and fix any issue that might
causes poly to not fill"):
  - **Kept-open connections** (`config.KEEP_ALIVE_CONNECTIONS`, default
    on): `executor._http()` = one shared Kalshi requests.Session,
    `_polymarket_client()` = one shared SDK client (`_pm_release()` never
    closes it), `warm_connections()` pinged every 25s from live_detector.
    Measured: fresh connection ~0.29s per order vs ~0.10-0.15s warm.
  - **Per-leg slippage** (`ARB_KALSHI_SLIPPAGE_CENTS`/`ARB_POLY_
    SLIPPAGE_CENTS`, None = follow ARB_MAX_SLIPPAGE_CENTS; .env sets 1/5):
    the Polymarket budget is spent first, both limits together must still
    clear MIN_ARB_EDGE.
  - **Liquidity log**: every parallel attempt -> data/arb_attempts_<date>
    .jsonl (asks, resting sizes, limits, fills, seconds).
  - **Reboot-proof**: the PC restarted at 11:24 and nothing came back.
    `tools/watchdog.ps1` is now launched by
    %APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\arb-bot-watchdog.cmd.
  - PC clock is ~1.25s behind Polymarket's (measured from transactTime);
    resync needs admin. 1,661 tests.

## Polymarket-side maker (paper) — 2026-10-12

Michael: "ok yes do that also there is def arb opportunities. we are just
so slow and the market we are looking is quite small... for 2 do it later
we still want to test them out and see which one is fillable" - so NO
persistence/"gap must hold" filter yet: every window keeps being tried at
1 contract and logged (data/arb_attempts_<date>.jsonl) until real data
shows which kind fills. Since the speed fixes: Bruno Fernandez (Kalshi
only, -$0.01), Rodriguez-Cigarran (Kalshi 400-rejected, $0), 2x LAD@MIL
(neither, $0). A Kalshi 4xx order response is now `executor.OrderRejected`
(no order exists) - a clean miss in every path, with Kalshi's reason
logged - instead of "state unknown".
`bot/pm_maker.py` `PMMakerPaper` (config.PM_MAKER_PAPER, default on, no
orders): the inverse of the first maker attempt. Kalshi's books are deep
and its IOC leg fills almost every time; Polymarket's cheap quote is the
one that vanishes. So: rest a bid on POLYMARKET at the highest price that
locks MIN_ARB_EDGE vs the other side's Kalshi ask (+ PM_MAKER_KALSHI_
SLIPPAGE_CENTS), only when <= PM_MAKER_MAX_GAP_CENTS below Polymarket's
ask; fill when Polymarket's ask reaches the bid (0.3s to land/cancel,
queue ignored -> optimistic counts); hedge judged 0.3s later on Kalshi.
Variants "none" and "quiet" (Polymarket ask on our side not dropping,
Kalshi hedge ask not rising, for PM_MAKER_QUIET_S). Outcomes in
data/pm_maker_paper_<date>.jsonl, "PM MAKER PAPER" every 5 min in the log.
Real Polymarket resting orders come only after this paper data looks
good. 1,669 tests.
Polymarket-first + retries, 2026-10-12 ~17:50 (Michael: "for polymarket
lets try fill it multiple times before sell the kalshi. also try poly
first ... then we can try faster server"). Monday Night Football so far:
11 attempts on the faster setup, Kalshi filled 9, Polymarket 0 (its quote
was repriced before the order landed - e.g. a 0.47 short with 461 showing
expired at insert while the market moved to 0.53-0.55); PM maker paper
496 quotes, 0 fills. `executor._parallel_one_pair()` now has
`config.ARB_LEG_MODE` ("parallel" | "pm_first", .env: pm_first) - Polymarket
alone first (a miss costs nothing), Kalshi only after it fills - and
`ARB_LEG_RETRIES` (.env: 3): when exactly one leg filled, the missing one
is re-sent at `_retry_cap()` = the best price keeping the pair >=
ARB_RETRY_MIN_EDGE (-1c; beats a 1-2c sell-back) before the filled leg is
sold back. Attempt log now carries mode + retries. If Polymarket still
can't be caught first, the next step is a server near the exchanges.
1,676 tests.
"Outside the box" round, 2026-10-12 ~17:55 (Michael: "do all of these"):
  1. **A/B leg order**: `ARB_LEG_MODE=ab` (.env) picks one of
     `ARB_AB_MODES` ("parallel,pm_first,pm_rest") at random per attempt;
     the attempt log records `mode` + `retries`.
  2. **pm_rest**: `executor._place_polymarket_resting()` - the Polymarket
     leg rests PM_REST_SECONDS (2s) good-till-date (Polymarket expires it
     itself - verified live), then Kalshi; past the deadline it is
     canceled and re-read, unresolvable -> "unknown" alert.
  3. **Lead-lag fires on the Kalshi move itself**: LEADLAG_CONFIRM_S=0.
  4. **Gap-duration analysis** (post-ghost-fix): only ~6% of gaps last
     >= 1s; best families NFL 1H spread (7/29 >= 1s), ATP Challenger match
     (17/187), NFL team totals.
  5. **Game period logged on every window event** (`period`, from
     `bot/game_state.py`) - data to test whether gaps cluster at breaks.
  6. **Faster server**: docs/fast-server.md. Both exchanges sit behind
     CDN edges 2-29ms from the PC (Kalshi: CloudFront lax53, Polymarket:
     Cloudflare), so the ~100-150ms order time is edge -> origin; an AWS
     us-east-1 VM should cut it. Needs Michael's account.
  Also: `PM_SYNC_EXECUTION` (default on) - Polymarket create() with
  synchronousExecution returns the final order state in the response
  (`executor._sync_final_result`), replacing 0.3-1s of retrieve polling;
  verified live on a real 1-contract fill (0.41s total, -$0.01 round
  trip). 1,682 tests.

## Bots moved to an AWS server in Virginia — 2026-10-13

Michael: "i want to move it to the virgina server". Both bots now run on
AWS EC2 `arb-bot` (t3.small, Ubuntu 24.04, us-east-1d, 18.215.248.16,
account 434628139976), NOT on the PC. SSH: `ssh -i
%USERPROFILE%\.ssh\arb-bot-us-east-1.pem ubuntu@18.215.248.16` (security
group `arb-bot-ssh` allows port 22 from Michael's IP 131.179.95.38 only -
update it if his IP changes). Code in `~/arb-bot` (copied with `git
archive HEAD`, venv `.venv`, Python 3.12), keys `~/arb-bot/.env` and
`~/.kalshi/kalshi_key.pem` (both 600). systemd units `arb-live_detector`/
`arb-main` (Restart=always, enabled at boot), logs
`~/arb-bot/logs/{live_detector,main}{.log,.err.log}` in UTC.
`data/arb_bot.db` there started with only the arb_fills/naked_positions/
ev_fills tables copied from the PC (dedup history); the PC's 2.4GB DB
stays on the PC. **The PC copy is OFF**: watchdog and both bots stopped,
Startup entry renamed `arb-bot-watchdog.cmd.disabled-moved-to-aws`. Never
run both at once - two copies would double every order. To deploy a code
change: commit, `git archive HEAD | ssh ... 'tar -x -C ~/arb-bot'`, then
`sudo systemctl restart arb-live_detector` (check no order in flight).
Measured before switching (kept-open connections): public live data
Kalshi 72 -> 27 ms, Polymarket 113 -> 20 ms; logged-in requests Kalshi
96 -> 70 ms, Polymarket 104 -> 34 ms. Old stopped instance "PlayByPlay"
(us-west-1, i-0b338870d148c75fa) left as is per Michael.

## New leg order "k_rest" from the first 41 real attempts — 2026-10-13

Michael: "collect all the results analyze and improve them". From the
2026-10-12 attempt log: Kalshi sent at once filled 15/22; Kalshi sent
after waiting on Polymarket 0/5 (plus 0 of all its retries); a resting
Polymarket order filled 4/11 vs 3/18 as IOC; a Kalshi sell-back costs
1-2c vs 15-32c for a Polymarket one (the bulk of the day's -$1.39).
`ARB_LEG_MODE` value `k_rest`: Kalshi IOC first (miss = no exposure),
then Polymarket resting `PM_REST_SECONDS`, then the usual IOC retries,
then a cheap Kalshi sell-back. Server .env A/B now
`ARB_AB_MODES=parallel,k_rest` (pm_first/pm_rest dropped: they leave
Polymarket as the leg to sell back). Same-venue Kalshi arbs were checked
and rejected as an improvement: 0 of 68 post-ghost-fix windows would have
filled even at 300ms. 1,688 tests.

## Whole-account bet tracker — 2026-10-13

Michael: "continue from the bet analysis thing. sync more bet and have more
features". `bot/ev_bet_analysis.py` only knows bets the +EV bot logged (idle
since the SportsGameOdds key died); `bot/account_sync.py` instead syncs EVERY
trade on both accounts - bot and hand-placed - straight from the exchanges
(Kalshi `/portfolio/fills` + `/portfolio/settlements` + `/portfolio/orders` +
`/historical/orders`; Polymarket US `portfolio.activities`) into new tables
`acct_fills`/`acct_settlements`/`acct_cash`/`acct_sync_state`, and reports
P&L by venue, by who placed it (bot vs app), sport, bet type, price-paid vs.
win-rate, daily calendar, streaks, drawdown, open positions. `python -m
bot.account_sync [--no-sync] [--days N] [--origin bot|manual] [--venue ..]
[--sport ..]`; dashboard page `/accounts` (`python -m bot.dashboard`
re-syncs every `ACCOUNT_SYNC_INTERVAL_S`, default 900s). Accounting rules,
each checked against the exchanges' own records (see the module docstring):
  - Kalshi: every fill is an ACQUISITION - `book_side` bid = YES at yes price,
    ask = NO at no price (a "sell" of YES is recorded as buying NO); a YES+NO
    pair pays $1 immediately; settlement `revenue` (cents) is the payout.
    Rebuilt counts/costs matched all 616 settlements (the naive action/side
    reading mismatched 74). Bot vs app: bot orders carry a uuid
    `client_order_id` ("mk-" for maker), app orders none.
  - Polymarket: my execution = aggressorExecution if isAggressor else
    passiveExecution; trade.price is LONG terms (short costs 1 - price);
    commission = commissionNotionalCollected. Resolution `side` = WINNING
    side, payout = beforePosition.cashValue; Polymarket's "realized" field is
    unreliable (0 on winners) and unused. Matched 436/437 cost bases, all 455
    resolutions, and the 6 open positions. `manualOrderIndicator` says app vs
    API. Polymarket's Cloudflare rejects activities `limit=500`; use 100.
    Money-in + trading lands $49 off the reported balance (margin/bonus
    bookkeeping not in the feed) - shown as a "gap", not hidden.
First full sync (all history, Kalshi from Aug 24, Polymarket from May 29):
1,099 finished bets, +$370.54 on $21.6k staked (+1.7% ROI); app bets +$377,
bot bets -$6 over 200 legs. 41 tests (`tests/test_account_sync.py`).

**CLV for every synced bet — 2026-10-13** (Michael: "for every bets give clv
analysis"). `bot/account_clv.py`, run at the end of every `sync_all()`
(time-boxed; first backfill of ~1,100 markets took ~13 min). Closing prices:
Kalshi 1-minute candlesticks + kickoff from `/milestones` `start_date`;
Polymarket US has NO price history in its official API, but the public
gateway the website charts from does - Connect/JSON POST
`gateway.polymarket.us/gateway.price_history.v1.PriceHistoryService/GetPriceHistory`
`{symbol: slug, fidelity: 1, timestamp: {startTimestamp, endTimestamp}}` ->
per-minute `longPrice`/`shortPrice` = each side's BUY price (matched 13/15
real fills), kickoff from `gateway.events.v1.EventsService/GetEventBySlug`
`startTime`. Pregame bets compare to the bid/ask MIDPOINT at kickoff; live
bets to +5 min after the first buy. Futures and closes with a bid/ask gap
over 10 pts (thin markets, e.g. a 0.605 "exact score: other" quote) get no
CLV. Result across 1,043 bets: beat the close 48%, +0.4 pts avg, price edge
+$197 vs $612 fees; app bets +0.5 pts, bot -0.6 pts.

**Underdog sync, Pikkit-style — 2026-10-13** (Michael: "sync to underdog...
do it in the same way as pikkit"). No public API/export exists, so:
`python -m bot.underdog_login` opens a real Chrome (Playwright, channel
"chrome", persistent profile `~/.underdog/chrome-profile`); Michael logs in
himself, the script captures the API headers the web app sends plus
Auth0's refresh token from `login.underdogsports.com/oauth/token` into
`~/.underdog/session.json` (outside the repo, never committed). Access
tokens last 10 MIN; `bot/underdog_sync.py` renews them with the refresh
token (rotated each use - the new one is saved before anything else) - so
after one browser login every sync runs headless. Never run the browser and
a sync at the same time: two holders of one rotating refresh token can get
the whole login revoked. Endpoints (api.underdogfantasy.com, plain scripts
work with the token; app.underdogsports.com itself is Cloudflare-walled):
`/v10/user/settled_entry_slips?page=N` (15/page, meta.next) and
`/v10/user/active_entry_slips`, params product/product_experience_id/
state_config_id saved from the capture. Entries are Pick'em slips stored in
`ud_entries` and shown as venue "underdog" everywhere in the tracker. The
payout multiplier is fixed (2.5x/3.5x for standard -112 legs, scaled up for
longshot legs - a 2.3 + 13.9 slip paid 34.54x), NOT the product of leg odds.
Legs keep only their last price before lock, so "CLV" for Underdog is the
slip's EV at closing odds = multiplier x prod((1/dec)/1.0526) - 1 (margin
estimated from the -112/-112 balanced line). First sync: 27 settled + 21
active; -$463 on $1,120 fees, legs won 48%, EV at close about -26%/entry;
every 2.5x entry was bonus-funded.

**One tracker page — 2026-10-13** (Michael: "use the old site that track
the bet. improve that old site with these new added features"). The
separate /accounts page is gone (redirects to /). `bot/dashboard_static/
index.html` now has two tabs: "All bets" (default - every Kalshi/
Polymarket/Underdog bet from bot/account_sync.py: filters, hero cards,
bankroll curve vs. "if the closing line was right" (daily
`cumulative_clv_implied` - CLV after fees, Underdog EV at close, else the
real result), Pikkit-style monthly calendar with month totals, per-venue/
origin cards, CLV tables, price-paid vs win-rate bars, ROI by sport,
Underdog section, open positions, best/worst vs close, biggest wins/losses,
recent bets, Polymarket money in/out) and "+EV bot" (the original page,
unchanged, `#ev`). Checked in headless Chrome: no page errors, no
horizontal scroll at phone width.

**Underdog market CLV, click-through, arb-bot section — 2026-10-13**
(Michael: "for underdog clv shouldn't be this bad also have the option to
click in and see. also add another section for arb bot. additionally give
more option to click and preview stuff like pikkit").
- Underdog's first "EV at close" only reflected its payout table (nearly
  every leg is -112, so every 2-pick slip read -12.5%/-37.5%). Real leg CLV
  now comes from `bot/underdog_clv.py`: each leg is matched to the same
  Kalshi player prop (ladder rung with floor_strike == line, strike_type
  "greater"; interpolated between rungs otherwise), priced at the bid/ask
  mid at Underdog's scheduled_at; leg CLV = market chance - Underdog's
  implied chance; slip "market EV" needs every leg priced. Table
  `ud_leg_clv`. Coverage on 2026-10-13 was 5/96 legs: NBA preseason isn't
  on Kalshi, and CFB yards / NHL shots / esports / tennis games / fantasy
  points (different scoring) have no Kalshi market - shown as "no market",
  never guessed.
- `bot/arb_sync.py` mirrors the server's `arb_fills` + `arb_attempts_*.jsonl`
  over SSH (ARB_SERVER_SSH / ARB_SERVER_KEY) into `arb_trades`/`arb_attempts`
  and joins each trade to the exchange ledger's bot rows for P&L - each
  market's row credited ONCE (retries share refs) and only for legs the
  status says filled. First read: 97 trades, 1 both-filled, 51 one-leg
  sell-backs (~4c each), 44 nothing filled; arb P&L -$2.09.
- The page: every bet row, calendar day, chart point, breakdown row, price
  bucket, venue/origin card and several hero cards open a pop-up (lists are
  filtered client-side from `bets` in /api/accounts; one bet fetches
  `/api/accounts/bet?venue=&market=` -> fills, close, legs, arb trades).

**CLV-first tracker + Underdog line CLV — 2026-10-13** (Michael: "the most
important i am looking at is only the clv... double make sure it is good",
then "really good clv analysis for every underdog ones (bonus pick treat it
as regular x2.5 -> x3.5)").
- CLV audit, all passed: (1) the closing fair price is well calibrated and
  beats the entry price as a predictor (pregame Brier 0.2200 vs 0.2234; bets
  closing 40-60% won 49%) - a side mix-up would invert this; (2) kickoff
  times are right - 50 sampled closes moved a median 0.0 pts in the 15 min
  before kickoff vs 4-8 pts after; (3) closes now use only candles ending at
  or before kickoff (was +60s) - 0 of 40 rechecked closes changed.
- `account_clv.clv_verdict()`: per-bet CLV per $1 (after and before fees),
  equal-weighted, 95% normal CI; calls "beating"/"losing" only when the whole
  range is past zero, "too early" under 30 bets. First read (pregame, placed
  by Michael, 692 bets): +2.0% before fees (+1.1..+2.9) but -1.5% after fees
  (-2.4..-0.6) - real price edge, eaten by fees; monthly trend improving.
- Underdog: each leg's stored price is the price AT PICK (Underdog closes a
  line instance when odds change; the pick keeps the old one). The full
  board `/v1/over_under_lines` (~6,000 lines, both sides' odds) is
  snapshotted for every open leg's over_under_id each sync and every 4 min
  within 75 min of a start (`bot/underdog_lines.py`, dashboard thread); the
  last snapshot before the start is the close; CLV = fair close - fair pick
  using the close's real two-sided margin; a moved line is reported as
  `line_move` (signed in the pick's favour). Final only after the start -
  before that it's "so far". Kalshi market CLV is preferred when present
  (`underdog_clv.combine`). Bonus 2.5x entries are valued as 3.5x
  (`underdog_sync.BONUS_AS_REGULAR`) for EV/break-even only. Legs settled
  before 2026-10-13 have no Underdog close (only Kalshi where listed).
  NEEDS THE DASHBOARD RUNNING near game times to capture closes.

**Pikkit-style CLV — 2026-10-13** (Michael: "dont do close do it right before
kick off or something make it as close to the pikkit app as possible").
Wording is now "kickoff line" (= the last price before the game starts,
which is what the "close" always was). The All-bets tab's CLV section mirrors
pikkit.com/closing-line-value: method switch No-vig fair odds / Same book
("Respective Sportsbook"), period Day/Week/Month/Year/All, % of bets beating
CLV with Pikkit's 60%-over-200-bets benchmark, average CLV (kickoff implied
prob - your implied prob), expected profit vs actual over time, % beating CLV
by sportsbook/league/bet type, every bet with your odds / kickoff line / CLV /
check-mark. Underdog slips get ONE CLV like Pikkit's parlays (legs
multiplied; bonus 2.5x valued as 3.5x). Live bets are excluded (no pregame
line). Rows from `account_clv.pikkit_rows()`; expected profit excludes
exchange fees, shown alongside. First read (Michael's pregame bets): no-vig
51.6% beating, +0.7%, +$146 expected; same book 59.8%, +1.5%, +$381; fees $419.

**CLV correctness pass — 2026-10-13** (Michael: "make sure everything is
good", then "make sure the clv is correct because it doesnt look right").
- REAL BUG: Polymarket's listed event start is sometimes really the END
  (Rice vs East Carolina listed 20:00 UTC, finished 20:18, total already
  decided; a UFC fight's listed start = result time) -> "kickoff lines" taken
  mid/after game (+53% / -36% CLV). `account_clv.pm_kickoff()` now treats a
  listed start as wrong only on evidence about THAT game: the event finished
  <45 min after it, or the bet's own market closed <45 min after it with its
  price already decided (vs normal 6h earlier). Then the real start =
  `detect_onset()` (first point the price starts swinging AND keeps swinging;
  a lone news jump doesn't count); if not found -> no CLV, never a guess.
  First version used "earliest-ending market in the event" and misfired on
  247 events (every event has 1st-quarter/1st-half markets that close early)
  - caught and replaced; `recheck_polymarket_kickoffs()` re-derived all 355
  events: exactly 4 corrected (Rice/ECU, the UFC fight, 2 tennis matches that
  "finished" before their listed start - those 2 left out). Kalshi milestone
  starts were already right (0/60 with pre-start swings).
- Polymarket cash reconciliation: `currentBalance` includes collateral for
  open SHORT positions (`marginRequirement`); with that removed the ledger
  matches the feed to the cent - a constant -$150 remains (one of two $150
  July deposits likely reversed off-feed).
- Underdog: open entries that vanish from both lists (edited/cancelled
  before lock) are marked `cancelled` and drop out of everything; token
  refresh is under a cross-process lock file (~/.underdog/refresh.lock) so a
  hand-run sync and the dashboard can't spend the single-use refresh token
  twice. Polymarket incremental sync no longer re-pulls all pages because of
  old REJECTED deposits.
- Corrected CLV, Michael's pregame bets: no-vig 51.7% beating, +0.67%,
  +$109 expected; same book 59.9%, +1.44%, +$343; fees $417.

## Lead-lag real orders turned OFF — 2026-10-13 evening

With the per-game cap lifted (LEADLAG_MAX_LIVE_PER_GAME=0), lead-lag fired
on every Kalshi move during the live CFB + MLB slate: 113 real 1-contract
trades between 5pm and 7pm PT, ZERO completed pairs (one leg every time),
-$5.75 in sell-backs (~5c each, worst -24c). `LEADLAG_LIVE=0` on the server
(and PC .env); the paper simulation keeps running. Same evening: the
all-Kalshi scanner (scratchpad kalshi_internal.py, running on the server)
found real Kalshi-only "moneyline YES + same-game spread NO" mispricings on
CFB (Delaware@Middle Tennessee, +1.5 to +9.8c after fees, recurring over
~2.5h). Its first version also paired MLB full-game moneyline with
FIRST-5-INNINGS spreads (different bets - KXMLBGAME and KXMLBF5 share the
event suffix) - a false positive, fixed by keying games by series; those
rows are in data/kalshi_internal_scan_v1_buggy_mlbf5.jsonl. Also fixed:
a worthless held Kalshi side (bid 0, other side >= 0.99) no longer holds a
MAX_CONCURRENT_POSITIONS slot (c1fb4ab). Known gap: the bot can trade a
Polymarket market where Michael holds his own position (seen live: its
1-contract buy netted into his 45-contract short).

**Three-way Underdog CLV: Pinnacle, Kalshi, Underdog - 2026-10-15** (Michael:
"make sure they are devigged and also use both comparison from underdog,
kalshi and a sharpbook too"). `bot/pinnacle_props.py` reads Pinnacle's
public guest API (the key its website ships; answers from the PC) and
snapshots the player props of every open Underdog leg's player on the same
schedule as the Underdog board. Pinnacle keeps no history, so only legs from
2026-10-15 on get it. Every kickoff line is devigged: Pinnacle and Underdog by
rescaling the two-way to 100%, Kalshi by the bid/ask midpoint. "Your price"
(the leg's payout share) is NOT devigged - it's what you were paid. Leg
verdict order: Pinnacle same line > Kalshi > Underdog board > Pinnacle at a
different number (judged by direction) > Underdog line move (direction).
Every leg also gets a beat/not verdict (`underdog_clv.leg_verdict`), and
`compare_sources()` scores the three side by side. Tracker auto-starts at
login via `tools/start_dashboard.ps1` (Startup entry `arb-bot-dashboard.cmd`).

**Every bet vs. every kickoff line - 2026-10-15** (Michael: "for each one of
them (kalshi, polymarket, and underdog) add an option for each one with
pinnacle odds, then kalshi, then underdog under the no-vig fair odds option...
i want to see every results compared not only against itself but with
everything"). The CLV section's No-vig mode has a "Kickoff line from" switch
(Best available / Pinnacle / Kalshi / Polymarket / Underdog); bets with no line
from the chosen source drop out of every number, plus a matrix of every bet
venue vs. every source. Sources per bet (`refs` on each pikkit row):
`bot/cross_venue_clv.py` finds the SAME proposition on the other exchange
for Kalshi/Polymarket game-line bets (moneyline/spread/total/team total, MLB
F5, NFL 1H) by running both venues' markets through the live arb path's own
normalize_* functions and requiring an exact match_key - no guessing; table
`acct_xclv`, looked up once per bet. Player props, soccer, tennis aren't
covered (left out, not estimated). Pinnacle game lines for OPEN Kalshi/
Polymarket bets: `pin_targets` (which Pinnacle market/side/points each bet
is, period 1 = 1st half / first 5 innings) + `pin_game_snaps`, snapshotted
each sync and every 4 min within 75 min of a start - go-forward only.
Found and fixed: Polymarket bet labels said "NOT Eagles" for a bet ON the
Eagles - Polymarket's outcome text already names the side bought (the
numbers were always right; only the wording was inverted).

## All-Kalshi real orders ON — 2026-10-18 (Michael: "allow")

The read-only scratch scanner is now `bot/kalshi_internal.py` (systemd
`arb-kalshi-scan`, `python -m bot.kalshi_internal`, log
logs/kalshi_internal.log). Two-leg Kalshi-only pairs that pay >= $1 whatever
happens - ladder (YES over a + NO over b, a < b) and moneyline+spread (YES
team wins + NO team wins by > L) - are handed to `bot/kalshi_combo.py`, which
re-reads both markets, and if the pair still clears KALSHI_COMBO_MIN_EDGE
(1c - lower than cross-venue's 3c because there's no settlement-mismatch
risk, only a one-leg miss) with >= 1 contract each side, sends 1 + 1 IOC at
the fresh asks at once. One leg alone -> sold back (existing ladder); unknown
state -> naked_positions alert, nothing more. Skips markets the account
holds (reduce-only sell-backs could otherwise sell someone else's
contract), 60s per-pair cooldown, 10 tries/game/day, own RiskManager ($5/day
loss, persisted in data/risk_state_kalshi_combo.json; 3 open; $2/pair).
3-way combos are scanned but not traded. Switch: KALSHI_COMBO_LIVE (server
.env = 1). Attempts in data/kalshi_combo_attempts_<date>.jsonl.

**All-Kalshi, first full weekend — 2026-10-17/19.** Two scanner bugs fixed:
(1) Kalshi's bulk /markets list lags in-play prices by 2-17c (6-10 of 48
markets off at a time on one live game), so nearly every in-game "deal" the
REST scanner found (incl. the 88 from 10-14..16) was a stale price. Replaced
by `bot/kalshi_live_combo.py` (systemd `arb-kalshi-scan`, log
logs/kalshi_live_combo.log, sightings data/kalshi_live_combo_<date>.jsonl):
the list gives only STRUCTURE, prices come from the orderbook_delta stream,
re-priced per market side only when its best ask moves (re-pricing every
combo on every delta blocked the loop and got the socket dropped on
keepalive every ~40s). (2) `/markets/{t}` also lagged the book in fast
moves (BYU wins 0.67 there vs 0.38 in the book), so kalshi_combo's recheck
now reads `/markets/{t}/orderbook`, both legs in parallel; a YES leg's
sell-back is booked at its real fill price. Result: ~600 qualifying
sightings over CFB Saturday + NFL Sunday, 1 real trade (BYU ML + spread,
one leg filled, sold back, -1c), every other recheck failed. Matching 542
rechecks to the sighting that triggered them (median 0.39s later): both
legs still at the stream price 0 times; one leg moved 40%, both 60%. These
are sub-second gaps during scoring plays. Trading without the recheck was
proposed but NOT approved; recommendation was to keep the recheck.

**Moved-line estimate, category cards, page fit - 2026-10-20** (Michael:
"count the one where the underdog line moved toward us so it also
calculates the expected profit", "make sure everything fits"). When the
book moved a prop to another number before the start, `bot/line_shift.py`
converts the kickoff price at the NEW number into an estimated price at the
pick's number (Poisson for small count lines like shots/assists, else a
normal curve with a per-stat CV table - rough, not fitted); Pinnacle's
price at its number first, else Underdog's own board
(`p_pinnacle_at_line` / `p_close_at_line`, both stored by the close
functions). Those legs get CLV, beat (= estimate > your price) and
expected profit, marked `estimated` and "est." on the page; moves over
1.5 sd are left out. First read: 43 legs, 34 beat, +$172 expected (39 moved
your way). The CLV section also has a Bets filter (All / Game lines 6h+
early / Everything else), "Where you beat CLV most" cards (book x sport x
type x 6h+, 8+ bets), and Best book + Underdog line columns on every bet.
Tables wrap, show 50 rows + "Show all", and become cards below 1040px;
checked with no sideways scroll at 390-1920px.

**Calendar day picking - 2026-10-20** (Michael: "track each day individually
... drag the days i want to see from calendar. also improve calendar"). The
All-bets calendar is now a full-width panel at the top: 1-3 months with
navigation, each day showing its amount (Profit / At kickoff line / Bets),
week totals, month totals with up/down days, quick picks (today, yesterday,
last 3/7 days, this week/month, last month) and a by-weekday strip (click a
weekday to pick every such day). Drag picks a range, Ctrl/Cmd-click toggles
one day, Shift-click extends. The pick goes to the server as
`/api/accounts?dates=YYYY-MM-DD,...` (`account_sync.filter_rows(dates=)`: a
bet's day = the day it settled, or was placed if still open - same as the
calendar), so every number on the page covers exactly those days; the
calendar itself reads `daily_all` (unaffected by the pick). A pick overrides
the Period dropdown and the CLV Day/Week/Month buttons (clicking one clears
the pick).

**More accurate estimates and expected profit - 2026-10-20** (Michael:
"research to show more accurate estimation and more accurate expected
profit"). Three measured changes:
1. Moved-line conversion (`bot/line_shift.py`) now uses per-stat shapes
   measured on every open Kalshi player-prop ladder (163 ladders, 672 lines;
   predict each line from the others): negative binomial for most counts
   and yards (rushing/receiving yards size 2-2.5 - very lumpy; NBA points
   12; receptions/assists/threes 40), normal for passing yards/strikeouts,
   Poisson for goals/TDs/hits. Error vs the first version: rushing yards
   7.9 -> 2.6 pts, receiving yards 5.4 -> 3.4, NBA points 7.0 -> 2.9. Also
   found a real bug: Underdog sends stat ids ("rushing_yds"), and the first
   version matched display names, so every yards leg got the generic shape.
   All-or-nothing stats (longest reception, anytime TD...) get no estimate.
   Each estimate says "fitted" or "assumed". Re-measure any time with
   `python tools/fit_prop_shapes.py`.
2. Margins on Pinnacle/Underdog two-way prices are removed with the power
   method (`devig.power_two_way`), which had the lowest log loss on the 58
   settled legs with a kickoff two-way price (differences are small, ~0.3
   pts, on near-even props).
3. Underdog expected profit is the ENTRY's: cost x (multiplier x product of
   leg kickoff chances - 1), split evenly over the legs (summing per-leg
   values roughly halved it on a 2-pick). Legs without a kickoff line count
   at their pick price; an entry with none is unknown, not $0.
   (The older "EV vs. Underdog odds" on the bet detail assumes Underdog's
   line was fair at the pick, so it's ~-12.5% on every 3.5x two-pick.)
Exchange bets need no change: the kickoff midpoint already beats the entry
price as a predictor, and Kalshi / Polymarket / their average tie.

**Bets placed + calendar navigation - 2026-10-20** (Michael: "add number
that show how many bets i actually placed. calendar should also be easy to
navigate"). `account_sync.placed_counts()` / `placed_daily()`: one bet per
Kalshi/Polymarket position or Underdog ENTRY (legs listed separately, never
counted as bets), open ones included, by the day the first order went in.
API `placed` (honours the period / day pick by placed day) and
`placed_daily`. Page: "Bets placed" card (by venue, Underdog legs, open),
a "Bets placed" calendar view, placed counts in month headers and the
selection bar, and the CLV card spells out "N bets + M Underdog legs from K
entries". Navigation: ‹ › and ←/→ keys, a month dropdown, a strip of every
month with its total (click to jump), Today, From/To date boxes, and
clicking a month name or week total picks it.

**Underdog CLV vs the pick's own odds - 2026-10-20** (Michael: "no way my
clv is this bad... most of the underdog line just doesn't move"). He was
right about the cause: an Underdog leg's "your odds" had been its share of
the slip payout (3.5x two-pick -> needs ~53.6% a leg) while Underdog's own
lines average ~50.0% fair at the pick, so every leg started ~3.6 pts behind
before the line moved at all. Line movement itself was strongly his way
(same number: 30 your way / 3 against / 15 unchanged of 48; number moved:
46 of 51 your way). Now `pikkit_rows` compares the kickoff line with
Underdog's own odds on the pick, margin removed (`p_pick`, else `ud_p`) -
Pikkit's comparison; "same book" uses the raw posted odds. The payout's cost
stays in expected profit (entry level, real multiplier) and the leg's
`breakeven` is shown under its odds. Result: Underdog legs beat the kickoff
line 79/104 (76%), avg +4.3 pts; expected profit unchanged (+$198).

**Player props added to the all-Kalshi scanner, watch-only — 2026-10-21**
(Michael: "what if we try more niche market like player"). `bot/
kalshi_live_combo.py` `PROP_LADDERS` (NFL rec/pass yds, receptions, pass TDs,
TDs; NBA pts/reb/ast/3PT/PRA; MLB hits/HR/Ks/H+R+RBI). Prop tickers are
`<series>-<event>-<PLAYER>-<line>`, so props are keyed by `prop_ladder_key`
(everything before the line) - the game-line `ladder_key` would have paired
different players' lines. Priced at the full 0.07 fee (prop multipliers not
verified). Sightings logged like any other; orders ONLY with
`KALSHI_COMBO_PROPS_LIVE=1` (not set). The "...PROT" twin series are skipped.
Also found 2026-10-21: Kalshi splits cash into exchange-index pools -
football uses index 0, MLB/tennis index 3; index 0 hit $0 and every football
order was refused "insufficient_balance" until Michael added $100 there.

**Latency measurement + play-feed probe — 2026-10-21** (Michael: "are you
sure we tried our best with the speed", then "can we not do the method of
these fastest trader where they see the play"). Both read-only.
`bot/latency.py`: Kalshi stamps every delta/trade with `ts_ms` (+
`sending_ts_ms`), Polymarket every update with `transactTime`; the server
clock is AWS Time Sync (sub-microsecond), so feed delay is exact. Records
feed delay, per-message handling time, event-loop lag, and all-Kalshi
trigger/recheck/order times; summaries every 5 min to
data/latency_<process>_<date>.jsonl (LATENCY_METRICS=0 turns off). First
quiet-hours read: Kalshi feed 13 ms median, handling 0.3 ms/message, loop
lag <1 ms - our own processing is not the bottleneck at idle. Polymarket's
first snapshot after subscribing carries an old transactTime, so only its
median is meaningful.
`bot/play_probe.py` (systemd `arb-play-probe`, log logs/play_probe.log):
polls free score feeds every 1s - ESPN scoreboard for NBA/NFL/CFB (cdn.nba.com
returns 403 to AWS) and MLB Stats API linescores - and logs every score
change with our receipt time, plus every Kalshi game-winner top-of-book
change with Kalshi's timestamp (data/play_probe_{scores,kalshi}_<date>.jsonl,
~180 MB/day of Kalshi ticks - data/ is NOT log-rotated). `python -m
bot.play_probe --report [YYYYMMDD]`: for each score change, lead = first
>=3c move of that game's home-team winner mid within +-30s minus our receipt
time; positive = the free feed was first. Unmatched team codes are skipped,
never guessed (ALIASES map ESPN codes to Kalshi's).

**Actual profit verified per venue + Polymarket account view - 2026-10-21**
(Michael: "are you sure the actual profit is accurate", then "why is
polymarket one so off. i should be up"). Every venue matches its own
records: Kalshi to the cent on all 727 settled markets (Kalshi's settlement
`revenue` leaves out the $1 it pays at trade time for each matched YES+NO
pair - $460.83 here - so its settlements alone read -$201.70 vs the true
+$259.13), Underdog = payouts - fees on all 93 entries, Polymarket ledger =
currentBalance within 13 cents. CORRECTION: the earlier "-$150 constant gap"
was my error - `reconcile_polymarket` subtracted marginRequirement, but
that collateral is a hold inside currentBalance, not missing money. The
Polymarket sync now also stores the open positions' cashValue
(`positions_value`), and the money panel shows the whole account: worth
now (cash + positions) - (deposits - withdrawals) = up $544.78, made of
trading +$53 after $448 fees, bonuses +$120, seven "transfers" +$389.16
(Polymarket gives no reason code for them - Michael to say whether they
were his own money or rewards), open positions -$17.
Follow-up the same day - Michael: the transfers are refunds Polymarket pays
when it crashes. So `cash_summary` now splits `credits` (bonuses +
transfers: profit) from `your_money_in` (deposits - withdrawals);
`credits_in_view` adds the credits inside the page's filters to the
Realized PnL card (dropped under a Kalshi/Underdog/bot/sport filter);
`net_in` stays the raw cash flow for the balance check.

**Kalshi whole-account check - 2026-10-21** (Michael: "kalshi total profit
is wrong too"). Checked against Kalshi's own money records
(`/portfolio/deposits`, `/portfolio/withdrawals`, `/portfolio/balance`
incl. `portfolio_value`): deposits $1,450 - withdrawals $1,350 = $100 in;
worth $342.02 cash + $19.67 positions = $361.69 -> up $261.69, vs the
tracker's +$259.13 settled (the $2.55 is the open position). Account
opened Aug 22; no older history missing (`/historical/fills` empty). The
Kalshi sync now stores deposits/withdrawals/positions value in its sync
note and the page shows a Kalshi account card next to Polymarket's
(`api_data()["kalshi_account"]`).

**Tracker UI revamp - 2026-10-21** (Michael: "make the bet tracker lot
more organized. top should be overall profit... completely revamp the whole
ui", using his Modulify-heavy swipe file artifact as the reference). Look:
warm bone (light) / ink (dark) backgrounds, Instrument Serif for headline
numbers, Inter for text, JetBrains Mono for small uppercase labels, thin
see-through borders, pill tabs/buttons, one accent - all via CSS tokens in
`bot/dashboard_static/index.html`, so every existing component re-skinned
without changing its code. All-bets tab is now ten numbered sections,
Novair-style "(01) OVERVIEW": Overview (total profit = bets + Polymarket
credits, per-venue cards with account-level "up", summary strip),
Calendar, Bankroll, Closing line value, Breakdown, Underdog, Open
positions, Biggest wins & losses, Recent bets, Accounts check. "+ Options"
menu: theme (auto/light/dark), accent (flare/cobalt/moss/brass), density,
and show/hide per section (saved in localStorage, `betTrackerOptions`).
Money now reads "+$1,359.01". Checked light, dark and 390px with no page
errors or sideways scroll.

**48 more ladder series in the all-Kalshi scanner, watch-only — 2026-10-21**
(Michael: "find more niche but liquid market and build more arbitrage just
keep adding more markets"). Picked from a survey of EVERY open Kalshi market
(use `mve_filter=exclude` on /markets - without it there are 1.5M+ "KXMVE"
custom-parlay markets; a first survey that kept all market objects in memory
was OOM-killed at 1.4 GB - tally per page instead). `EXTRA_LADDERS`: crypto
daily price ladders (KXBTCD/ETHD/BNBD/XRPD - the most-traded ladders), NBA/
NHL/soccer (UCL, J-League, La Liga, EPL)/ATP game ladders, gas/diesel/oil,
CPI, Rotten Tomatoes, YouTube views, album sales, SpaceX launches, shipping-
lane counts. `generic_ladder_combos()` groups rungs by (ticker minus last
segment, strike type, rules text with numbers blanked) - two rungs pair ONLY
when Kalshi's rules sentence is identical apart from the threshold, so a
different team/player/asset can never pair; "less" ladders pair YES(higher
cap) + NO(lower cap). Watch-only unless KALSHI_COMBO_EXTRA_LIVE=1 (props:
KALSHI_COMBO_PROPS_LIVE). Scanner now ~13,650 markets / ~151,600 pairs,
~126 MB, ~18% CPU, loop lag 0.6 ms median, no keepalive drops.
Same day, follow-up - Michael: "i dont like the classy style... the
organization is fireeeeee". Kept the layout; the default style is now
**Clean** (zinc/white or near-black, Inter Tight bold numbers, Geist Mono
labels, rounded shadowed cards, cobalt accent). Options -> Style adds
**Sport** (Bebas Neue scoreboard numbers) and **Editorial** (the
bone/serif look). Style tokens: `--display`/`--dw`; per-style overrides
are `:root[data-style=...]` blocks; accent "default" follows the style.

## +EV paper test on Pinnacle's free feed — 2026-10-21

Michael asked whether SportsGameOdds ($500) is worth buying; the +EV bot
never placed a single bet (ev_fills empty) in the month it had real
sharp data, and the trial key is dead. Built a free, pre-game-only paper
test first (Michael: "lets just build the pregame version first. but i am
likely going to buy sportsgameodds api soon").
- `bot/pinnacle_sharp.py` turns Pinnacle's guest feed (the key its site
  ships, `bot/pinnacle_props.py`) into the same NormalizedSharp* records
  `bot/sharp_ingest.py` builds, so matching/fees are reused unchanged.
  Full game only, half-point lines only (a whole line pushes at Pinnacle
  but loses on Kalshi), pre-game only, power devig, n_books=1.
  Measured live: the feed is a CDN cache, ~5-15 min old (max-age 333-904,
  responses 500-750s old); polling faster re-reads the same copy. It
  answers from the PC but returns 403 to the AWS server, so this runs on
  the PC. Circa has no public lines; BetOnline's odds API needs a token;
  Bookmaker's lines.bookmaker.eu is public (not wired in yet, freshness
  unmeasured).
- `bot/ev_paper.py` (`python -m bot.ev_paper [--once|--report]`) logs a
  paper bet when a Kalshi/Polymarket side's edge after fees clears
  `EV_PAPER_MIN_EDGE` (1%), keeps refreshing its sharp price until the
  start (= kickoff line), grades CLV, and settles Kalshi bets from Kalshi.
  It imports no order code (a test checks this) - config.EV_DRY_RUN is
  False. `EV_PAPER_SOURCE=sgo` switches to SportsGameOdds once a key is
  active. DB `data/ev_paper.db`. Auto-starts at login via
  `tools/start_ev_paper.ps1` (Startup entry `arb-bot-ev-paper.cmd`), log
  `logs/ev_paper.log`. A cycle takes ~3.5 min (Polymarket prices paced 2s).
- REAL BUG fixed in the live +EV path: Polymarket spread records use the
  unsigned "TEAM wins by more than L" shape (since the 2026-10-09 wording
  change) while sharp lines are signed, so the favorite never matched and
  "dog|6.5" (dog wins by MORE than 6.5) matched sharp "dog +6.5 covers".
  `ev_spread_reconstruct.sign_polymarket_spreads()` now converts them
  (TEAM -L same sides; OTHER +L sides swapped, cover_is_long flipped),
  wired into ev_registry's NFL/CFB/MLB spread wrappers.
- First full cycle (Oct 21, Wed morning): 941 matched sides; Kalshi sits a
  steady 0.5-1.3 pts above Pinnacle's no-vig price (median edge about -2%
  after fees in every family, no lopsided outliers = no side/sign bug);
  best +1.5%. Polymarket listed only moneylines at that hour (it posts
  spreads/totals closer to game time). 1,862 tests.
Second follow-up - Michael: "this is not yet at all. old one is sooo much
better... find more modulify design that is cool". Went through all 11
saved Modulify templates; new default style **Studio**, from Novair (his
coolest save): warm black with a faint orange top glow (or Novair's bone in
light), Archivo at font-stretch 125% / 800 for every number and section
title, Instrument Serif italic taglines, JetBrains Mono labels with
"01 / " counters (Novair's "RESULTS / 02"), the big total with "+$" in the
accent and small raised cents (Novair's "45%"), camera-frame corner
brackets around the overview, numbered tabs ("01 All bets"). Styles are
now always explicit (`<html data-style>`): studio (default), clean, sport,
editorial.

**Bonus money switch - 2026-10-21** (Michael: "add option to include
bonus money too"). Filter bar "Bonus money" (also in Options; saved as
`OPTS.bonus`, sent as `/api/accounts?bonus=1`). Off (default): Underdog
bonus entries cost their bonus stake, Polymarket bonuses aren't profit
(outage refunds always are). On: `account_sync.bonus_as_free()` - a
bonus entry costs $0, a win counts its whole payout, a loss/refund $0 -
and `credits_in_view(..., bonus=True)` adds Polymarket's bonuses. CLV
(`pikkit_clv`) always uses the unmodified rows: it judges prices, not
funding. 2026-10-21 read: total +$1,571.69 off / +$2,636.69 on.

## Cross-venue paused + Polymarket book probe + tennis rule change — 2026-10-22

Michael: "yes" to pausing cross-venue (Polymarket filled 4 of 77 legs, losses
all sell-backs). `config.CROSS_VENUE_LIVE` (server .env = 0) stops every
cross-venue order in both `live_detector` and `bot/main.py`; the all-Kalshi
trader is unaffected. Instead, when a cross-venue trade WOULD have been sent,
`live_detector._pm_book_probe` reads Polymarket's REST order book for that
leg (at most every `PM_BOOK_PROBE_GAP_S`, 10s) and logs it next to our
WebSocket view in data/pm_book_probe_<date>.jsonl (`still_there` = was the
price we saw really available). Purpose: tell "the price vanished" apart
from "our Polymarket feed was behind".
Tennis: from 2026-10-21 every Polymarket match-winner market was flagged
"no longer states the opponent-wins-on-retirement rule". Polymarket reworded
it to "If a player retires or is disqualified during the match, the market
will settle to the official winner" - same result, now accepted. In the same
rewording it ADDED: a match moved more than two days settles at last fair
market price, while Kalshi keeps the market open up to two weeks. That gap is
flagged (blocks trading) until Michael accepts it. Other tennis families'
texts are unchanged. Also seen 2026-10-22 ~11:30 UTC: Polymarket's API
returned 500s and only 8 open events platform-wide - an outage on their side.

## Polymarket spreads/totals restored — 2026-10-24 (built, NOT yet deployed)

Since ~2026-10-16 Polymarket's `events.list()` returns only each game's
WINNER market; spreads/totals/team totals/overtime are only in the full
event (`events.retrieve_by_slug`). Every Polymarket spread/total family
silently ingested 0 markets (CFB 2,097 Kalshi spreads vs 0), which is why
the live gap log shows no spread/total windows after 10-15.
`markets.list(eventSlug=...)` is ignored by the server. Fix:
`polymarket_client.enable_full_event_markets()` (called only in
live_detector, since every fetch spends the shared 2s `_pace()` budget)
fetches each game's full event, cached `POLYMARKET_EVENT_DETAIL_TTL_S`
(600s), games starting within `POLYMARKET_EVENT_DETAIL_HOURS_AHEAD` (36h);
any failure keeps the last good copy or the listed winner market.
New wording handled: full month names ("October 24, 2026"), "settle to Yes
if X scores over L" (team totals), "This market will settle to Yes if
overtime is played", and "within two days" replay windows on most CFB/NFL
families (= Kalshi 48h); rules checks now accept 2 days or 2 weeks.
Live check: CFB spreads 1,568 / totals 654 / team totals 386 / OT 24, NFL
spreads 280 / totals 125 / team totals 180 matched, 0 rules flags; prices
agree within 1-2c. Also: cross-venue attempt log now records `leg_s`
(each venue's round trip) and `quote_to_send_s`. Deploy + turning
cross-venue back on (`CROSS_VENUE_LIVE=1`, `ARB_LEG_MODE=parallel`) is
waiting on Michael's OK.

## Server disk filled; cleanup + redeploy — 2026-11-24

The AWS server's 19GB disk filled around 2026-11-21 02:13 UTC (`data/arb_bot.db`
had grown to 7.7GB, mostly `price_snapshots` + `*_evals`; plus ~2.3GB of
uncompressed `data/*.jsonl` play-probe captures). From then on every DB/log/
risk-state write failed with "No space left on device" while the bots kept
running. On 2026-11-23 04:52 UTC a session from the PC stopped AND disabled
all four units. Kalshi account checked afterwards: no open positions, only 4
fills Nov 20-23, all far larger than bot sizes (manual trades).

Fixed from the Mac (`ssh arb-bot`, key `~/.ssh/arb-bot-us-east-1.pem`; the
`arb-bot-ssh` security group must allow the Mac's current IP - a VPN changes it):
full DB backup (zstd) at `~/arb-bot-server-backups/arb_bot_20261121.db.zst`
on the Mac; server jsonl files zstd-compressed (`zstd -dc` to read); server DB
trimmed to the last 14 days of `price_snapshots`/`*_evals` (trade tables
untouched) and VACUUMed; current code deployed. `tools/prune_server_data.sh`
does the same trim + compression weekly (cron, Mon 09:00 UTC) - it deletes in
20k-row batches because one big DELETE needs a rollback journal about as large
as the table, which a nearly-full disk can't hold.

## Underdog dashboard — 2026-11-26

Michael: "create another tab that disregard everything except the underdog
... start tracking from this point now ... clv is the most important". The
tracker's tabs are now a left sidebar ("Dashboards") on wide screens: All
bets, Underdog, Arb bot, +EV bot. The Underdog tab (`#underdog`,
`/api/underdog`, `bot/underdog_dashboard.py`) shows ONLY Underdog entries
placed since `TRACK_START` (2026-11-26 15:20 PT; env `UNDERDOG_TRACK_START`).
CLV math is the existing code (underdog_clv.combine, account_clv.pikkit_rows
/ _slip_ev) - nothing re-derived. Adds a "kickoff-line capture" table: every
open leg and whether its kickoff line is being recorded (missed = no
snapshot before the start).
Capture made more reliable (bot/dashboard.py, bot/underdog_lines.py): the
snapshot loop runs every 30s on its OWN lock (the 15-min account sync used to
block it for minutes), re-reads Underdog's newest entries every 2 min, takes
a snapshot as soon as a new entry appears, and every 60s in the last 15 min
before a start (was every 4 min).
OPEN PROBLEM, same day: renewing the Underdog login (refresh token ->
login.underdogsports.com/oauth/token) returns 403 from this Mac even with a
fresh, unused token (each login window made exactly ONE token request, so
it was not the browser spending it - an earlier guess that was wrong). So a
sync only works for the ~10 min the access token from a browser login lasts.
Likely Underdog's login server now rejects non-browser requests; not yet
confirmed. `bot/underdog_login.py` still closes its window by itself once
the token is captured (harmless, and avoids two holders of the token).
Excluded bets: `bot/excluded_bets.json` (venue + market) are dropped from
every tracker number - the 2026-11-09 Polymarket day Michael hedged
off-exchange is listed there.
Same day, the tab became a public PROOF record for Michael's planned course
("start showing proofs of the profit"): `bot/underdog_proof.py` keeps an
append-only, SHA-256 hash-chained log (`ud_proof_log`) - a "placed" record
(stake, payout, every leg's line/side/odds/start, logged within ~2 min by the
dashboard loop) and a "settled" record per entry since TRACK_START. Editing or
deleting any old record breaks every later hash. Downloads:
`/api/underdog/entries.csv`, `/api/underdog/proof.json`; anyone can check the
JSON with `tools/verify_underdog_proof.py` (plain Python). logged_ts is hashed
as a 3-decimal STRING (a float came back from SQLite as "10.0" vs "10" and
broke the hash - caught by a test). The Underdog tab ignores
bot/excluded_bets.json and keeps $1 test entries (real money; CLV still
skips them). "Share view" hides buttons, the sidebar and the private
recorder section, for screenshots. Units toggle (default unit = median stake).

## +EV screener (OddsJam-style) — 2026-11-26, built ahead of the SportsGameOdds purchase

Michael: "a clean dashboard that pushes out +ev bets ... with all the
sportsbooks available. use oddsjam as a very good example ... I want
everything set and ready". Same server/DB as the Bet Tracker, its own page:
`/screener` (`bot/dashboard_static/screener.html`), also in the tracker's
Dashboards menu. Engine `bot/ev_screener.py`: for every two-way SportsGameOdds
market (ml/sp/ou/yn incl. periods and player props; pairs by opposingOddID
or the swapped side; 3-way soccer skipped), every book's price vs. the sharp
books' no-vig price at the SAME line (power devig; Pinnacle + Bookmaker
weight 2, Circa + BetOnline 1; a sharp book is judged only against the
others). Background thread polls `SCREENER_LEAGUES` every `SCREENER_POLL_S`
(60s) when the key works; otherwise the page shows clearly-labelled DEMO data
(`demo_events()`). Page: filters (league, market, my books, min EV, min sharp
books, odds range, stale/live), Kelly stakes from a bankroll setting, row
detail (every book + each sharp book's price), browser notifications, "Log"
-> `screener_bets` table with the closing sharp price recorded until the
start (CLV) and W/L/P buttons. Optional Discord push: `SCREENER_DISCORD_WEBHOOK`
(+ `SCREENER_PUSH_MIN_EV`, `SCREENER_PUSH_BOOKS`, `SCREENER_PUSH_MIN_SHARP`).
UNVERIFIED until a live key: leagueIDs other than NFL/NCAAF/MLB/ATP/WTA,
player names under `event.players`, `lastUpdatedAt`/`deeplink`/`available`
on byBookmaker entries (each fails soft: no events / name from the ID /
no age / no link). Detection only - never places bets.

**Arb screener, separate pages, one-click bets — 2026-11-26** (Michael:
"create a dashboard for arbitrage too", then "i dont like how both pages are
one page ... more seperated and utilize both the side and the top dashboard
options ... more options ... the one click where it instnatly brings u to
that bet"). `ev_screener.scan_arbs()`: per two-way market, the best price on
each side across ALL books at exactly matching lines (spread -3.5 vs +3.5,
total 47.5 vs 47.5 - a gap between numbers is a middle, not an arb); implied
< 100% -> profit = 1/implied - 1, stake shares = (1/decimal)/implied.
Exchange commissions not deducted (the page says so). Pages: `/` tracker,
`/screener` +EV, `/arbs` arbitrage (same screener.html, mode from the path).
TOP bar on every page switches pages; each page's SIDE bar has its own
views (board / logged bets) and, on the screeners, every adjustment (EV or
profit range, starts-within, odds range, sharp-books count, which sharp
books set the fair price - recomputed client-side from each bet's per-book
chances, my books, no exchanges, stakes/Kelly/rounding, arb amount as total
or bigger bet, alerts, density). One-click "Bet": SportsGameOdds' per-price
`deeplink` (bet slip; documented, unverified live) > event `links.bookmakers`
page > book home page; "Bet both" opens both legs (pop-ups must be allowed)
and copies names/odds/stakes. Logging an arb saves both legs with a shared
`screener_bets.arb_key`; Discord pushes arbs at >= `SCREENER_PUSH_ARB_MIN`
(1%). The "NEW" row tags are gone. Readiness: `key_status()` re-reads .env,
so a new SPORTSGAMEODDS_API_KEY goes live within ~60s with no restart;
`startsBefore` uses the "%Y-%m-%dT%H:%M:%SZ" format already proven live.

**SportsGameOdds Pro key live in the screeners — 2026-11-26.** Key in .env;
`/account/usage/` = Pro, 300 req/min, 250k entities/hour. First live scan:
346 games / 18 leagues in ~36s (every league ID confirmed via `/leagues/`;
empty ones were off-season). Confirmed live: `byBookmaker` entries carry
`odds`, `lastUpdatedAt`, `available` (always), `spread`/`overUnder`, and a
bet-slip `deeplink` on ~40% (e.g. DraftKings `...event/34118209?outcomes=...`);
events carry `links.bookmakers` and `players`. 65 books. Two real-data traps
fixed: (1) pick'em apps (Underdog, PrizePicks, Sleeper...) list a flat +100
placeholder on props - ~40% of "+EV bets" and ~60% of "arbs" were fake until
`ev_screener.EXCLUDE_BOOKS` dropped them; (2) European/Australian books
(1xBet, Unibet, LiveScore Bet, Virgin Bet...) can't be used from the US and
produced fake +12-14% NHL total edges - the page's Region setting (default
"US + offshore") hides them. Default ceilings EV <= 20%, arb <= 10% (the very
top was always a broken price, e.g. +3995 on a 2nd-half moneyline).

## +EV bot restarted with a line tracker — 2026-11-26

Michael: "start the kalshi polymarket ev bot again. this time I need you to
track the clv line (how lines move right after i bet) very carefully".
September's real record first: 146 resolved real bets, -$101.52 on $880
staked (-11.5%); 14 more still 'open' (games long over, ungraded while the
SportsGameOdds key was dead).

`bot/ev_line_tracker.py` (thread started by `bot/ev_main.py`): for EVERY
ev_fills row it takes marks at 5s, 15s, 30s, 1m, 2m, 5m, 10m, 15m, 30m, 1h,
2h, 4h after the fill, then every 30 min, every 10 min in the last 2 h,
every 2 min in the last 15 min, and one 30 s before kickoff (= the close);
live bets 5 s .. 30 min. Each mark (table `ev_line_marks`, kickoff in
`ev_line_track`) stores, for the exact contract side held: the venue's ask /
bid / mid (Kalshi live orderbook, Polymarket bbo), the sharp no-vig fair
chance for the SAME bet at the SAME line (one targeted SportsGameOdds call
for every due game, re-normalised with the bot's own sharp_ingest functions)
and the sharp books' current line. A missed slot is skipped, never
back-filled with a later price (bug caught by its own test). Moves are in
OUR direction: exchange = mid - paid (starts at minus half the spread, since
we buy at the ask), sharp = fair now - fair at bet, CLV = fair now - paid;
line moves signed for us. The close counts only once the game has started.
Checked live against real markets: the tracker's ask / fair / line equal the
bot's own decision-time values. Shown at the top of the tracker's +EV bot
tab ("Line movement after each bet", `/api/ev/lines`), and
`python -m bot.ev_line_tracker [--days N]` prints the same.
Also fixed: the +EV bots never saw Polymarket spreads/totals/team totals
(the events list carries only winners since ~10-16) - `ev_main`/`ev_live`
now call `polymarket_client.enable_full_event_markets()` like live_detector.
A full dry pass (scratch DB) on real markets: 0 errors, venue prices within
~1.5 pts of sharp fair on average in every family, 0 bets at current
thresholds.

**Screener limited to California — 2026-11-26** (Michael: "my location is
limited to california ... limit the sportsbook option"). California has no
legal sportsbooks and AB 831 banned sweepstakes books from 2026-01-01, so
the screener's Region setting defaults to "California" = Kalshi, Polymarket,
ProphetX, Novig (also: California + offshore / US legal / everywhere).
Because that's all exchanges, EV, Kelly and arbs are now AFTER fees:
`ev_screener.FEE_COEF` (Kalshi 0.07, Polymarket 0.06 x P x (1-P);
override with SCREENER_FEES=book:coef) and `eff_decimal()`, mirrored on the
page. Seen live: SportsGameOdds' Polymarket player props can be mapped to
the wrong game (LaMelo Ball under Grizzlies @ Timberwolves at "+90% EV") -
the default 20% EV ceiling hides those; check props before betting.

**Pick'em screener — 2026-11-27** (Michael: "where is the underdog and all the
fantasy pick em platform"). The +EV/arb boards exclude pick'em apps (their
"+100" in SportsGameOdds is a placeholder). New page `/pickem` (same
screener.html, PAGE 'pickem'): every Underdog / PrizePicks / Sleeper line vs
the sharp books' fair chance at the SAME line (`ev_screener.pickem_fair`;
optional nearby-line estimate via bot/line_shift.py, only for moves <=
max(1, 20% of the line), off by default; optional "other books" average).
Edge per pick = fair x payout multiplier / break-even - 1; break-even is set
on the page (Underdog: n-pick paying M -> (1/M)^(1/n), default 2-pick 3.5x;
PrizePicks/Sleeper: a % per pick, default 54.2). Underdog rows come from
Underdog's PUBLIC board (`bot/pickem_board.py`, GET
api.underdogfantasy.com/v1/over_under_lines, no login, ~4 MB gzipped, every
120s) with each option's real `payout_multiplier` (favourites ~0.76x,
underdogs ~1.12x - confirmed against fair chances); matched to SportsGameOdds
by league + normalised name + stat/period (`UD_STAT_MAP`, checked against
SportsGameOdds' own copy of Underdog's lines) + start within 3h, exactly one
candidate or skipped. PrizePicks/Sleeper payouts aren't known (Sleeper varies
its multipliers too), so lines with fair > 60% are tagged "check payout" and
hidden by default. Slip builder: EV = M x prod(fair x mult) - 1, assumes
independence. First read: ~4,200 Underdog lines matched; with >= 2 sharp books
at the exact line, 8 Underdog picks >= 1% (best +4.5%), PrizePicks 11,
Sleeper 168 (inflated - payout unknown).

**Paper simulations — 2026-11-27** (Michael: "run simulation on the side...
seperate live with pregame", then "15 minutes after is very stupid. do it right
after... a new simulation for pickem too... a treshold ev value of what is
supposed to bet. add a simulation for arb betting too"). `bot/screener_sim.py`,
page `/sim` (`sim.html`, `/api/sim`, POST `/api/sim/settings`). Paper only.
- Thresholds live in `sim_settings` (DB), edited on the page: EV range
  (default 2-15%), "likely placed" score (60), stakes, books ("all" usable or
  "california"), pick'em per-pick edge (2%) + entry EV (5%) + sizes + payout
  tables, arb profit range (0.5-10%). Novig/ProphetX never simulated (21+).
- +EV bets (`sim_bets`): 0-100 score (sharp books, price age, held > 1 update,
  believable EV, normal odds). Pregame: CLV at the last same-line sharp reading
  before the start, plus marks 1 min..24 h. LIVE: a separate fast loop
  (`live_loop`, every SIM_LIVE_POLL_S=6 s, `/events/?live=true`, ~30 games in
  ~2 s) records live bets and MARKOUTS at 5/10/20/30/60/120/300 s (same-line
  sharp chance after the bet) + "still there" (book's price 5-10 s later).
  Measured 2026-11-27: in play usually only ONE sharp book (Pinnacle) is fresh
  -> one fresh Pinnacle counts as 2; many sharp quotes in the feed are 10+ min
  old in play, so live edges need sharp quotes <= live_max_sharp_age_s (120);
  live book prices sit 60-90 s between changes (score thresholds 60/180 s).
- Pick'em entries (`sim_slips`): picks -> entries (distinct games, each pick
  once, biggest size first), entry EV = payout x prod(p x mult) - 1; graded
  like the app (void drops a size, < 2 picks = refund). Underdog 2-pick 3.5x
  confirmed from 108 of Michael's entries; other sizes/apps are assumptions.
- Arbs (`sim_arbs`): profit range, survived a 2nd update, live legs <= 30 s
  old (older = frozen quote), swapped-leg duplicates merged (canonical key),
  one per game market per 2 min; "lasted" = seconds on the board.
- Grading from `odds[oddID].score` (ml/sp vs opposing score, ou vs line, eo
  parity, yn > 0; cancelled/no score = void). Screener rows now carry `opp`
  (other side: selection, fair, prices) and `sharp_age_s`.
Volume research 2026-11-27: of ~3,000 pregame +EV prices only 17 were on
Kalshi/Polymarket (1 at 2%+); the feed has ~6k Kalshi / ~4k Polymarket prices
vs ~13.6k Kalshi markets the arb bot sees directly. Extra SGO leagues add ~0
(soccer is 3-way, skipped). Biggest lever = read Kalshi + Polymarket directly
and compare to the sharp prices; then 3-way soccer; then live.

**FanDuel Predicts + one simulation per book — 2026-11-27** (Michael: "u dont
need to remove them. can we add fnaduel predict for now. also for simulation.
add a section that simulates for each sportsbook individually"). FanDuel
Predicts has no public API, api.predicts.fanduel.com answers 403 to outside
requests and CME's pages block automated reads, so its prices can't be read
automatically. Instead, page `/predicts` (`predicts.html`, GET
`/api/screener/fair`) lists every game-level two-way line
(`ev_screener.fair_lines()`: moneyline/spread/total/yes-no, every period, no
player props, both sides' sharp no-vig chance, Kalshi/Polymarket price at the
same line for reference), with "pay at most" = fair / (1 + edge wanted) - fee.
Typing the app's price shows EV; "Record" -> POST `/api/sim/manual` ->
`screener_sim.record_manual()` saves a paper bet (book `fanduelpredicts`) that is
tracked/graded like any other. Fee: `ev_screener.FLAT_FEE` 2c per contract
(`FANDUEL_PREDICTS_FEE`; reported by review sites, FanDuel's own fee page not
readable - check the order preview). California set = kalshi, polymarket,
fanduelpredicts. Novig/ProphetX are simulated again (in "all", not
California; labelled 21+). Simulation view "03 Each book on its own": one card
per book (its own bets, W-L-P, profit, expected, CLV, live +30 s, pick'em
entries, arbs with a leg there) plus "Overall · best price only" (each bet once,
at the book with the best EV when recorded) and "Overall · every book"; a card
opens profit vs expected over time, EV ranges, line curves, latest bets.

**Pick'em page made comparable + lopsided-line rule tightened — 2026-11-27**
(Michael: "the pickem screen looks very odd. its hard to compare the odds").
Each row now shows the app's price per pick as American odds (break-even,
e.g. 54.2% = -118) next to the sharp fair price (-148), and the sharp books'
own line beside every app's line for that prop (a different number is
outlined red). A note explains live games: the sharp books stop pricing
player props once a game starts (0 of 243 live NBA lines had one), so live
pick'em only works with "Use the other books". Underdog's own board showed
that at a 55%+ fair chance most picks pay a reduced multiplier (x0.82 at
60%, only ~3% standard), so PrizePicks/Sleeper lines (payout unknown) over
55% are flagged/hidden on the page and skipped by the simulation (was 60%).
Result: the +10% Sleeper "edges" were all such lines; the board dropped from
61 to ~2 picks; Underdog (real multipliers) had none at 2+ sharp books.

**Sharp-book check + pick'em layout - 2026-11-27** (Michael: "it is very
disorganized... why is the stale price hidden... other side info should also
have other sportsbook... I've seen cases where every odds agree except 1 sharp
book which has really bad odds, check the other side"). Every sharp book was
already devigged from its own two sides (power method). New
`ev_screener.sharp_check()` (used by scan_event and pickem_fair) also: drops a
sharp book whose two sides add to < 99.5% (one side stale) or whose margin is
> SCREENER_SHARP_MAX_HOLD (10%); drops a LONE outlier (> SCREENER_SHARP_OUTLIER,
4 pts, from the other sharp books AND from the median of every other book,
devigged; or from 2+ other sharp books when no market) - sharp books moving
together away from soft books are kept (that's the edge); in play outliers are
only flagged (the odd one out is often the one that moved first). Flags: sharp
books disagree; only 1 sharp book and the market disagrees; the betting book's
own two sides add to < 100%. Bets carry sharp_detail/mkt_p/check; the +EV page
hides failed checks by default (sidebar toggle) and shows a check table (each
sharp book's two prices, margin, fair, used/dropped + why) and every book's
price on the other side. Stale prices are now shown (tagged) by default; on
pick'em the app's line age is ignored (45% of lines are "old" only because the
app didn't change them). Pick'em page: Picks / Build an entry tabs, rows grouped
by game, sort by best edge or soonest, collapsible how-to, and every
sportsbook's over/under at the line (devigged) in each row's detail.

## +EV bot merged into the screener, paper only — 2026-11-27

Michael: "try to incorporate the ev kalshi polymarket bot with this. right now
just start with simulation and testing". Found first: bot.ev_main/ev_live were
running with REAL orders (EV_DRY_RUN=False since 2026-09-16); that day ev_live
bought $6.63 of an in-play CFB team total on ONE sharp book (+20% "edge") and
lost. Asked; Michael chose paper only. `config.EV_DRY_RUN` now reads the env
(default ON = paper; .env has EV_DRY_RUN=1; EV_DRY_RUN=0 sends real orders).
`bot/ev_bridge.py`: ev_main (pre-game, every market it reads) and ev_live (in
play, WebSocket ticks, throttled 2s per market) publish every matched side's
ask into `ev_venue_quotes`, mapped to the SportsGameOdds oddID + line of the
same bet using only the sharp record they already matched (moneyline/tennis
match, total, spread incl. sign, team total; anything unmappable is skipped).
The tracker's screener overlays them onto the events as books `kalshi_bot` /
`polymarket_bot` (fresh for 15 min pre-game, 90 s live; the sim's 6s live loop
overlays the live ones too), so they get the same sharp check, +EV board, paper
simulation (CLV, markouts, grading) and per-book sim cards as every book, next
to the feed's own "kalshi"/"polymarket" copy for comparison. Both count as
California. The two copies of one exchange never make an "arb" together.
+EV page: "The +EV bot's own prices" panel (every bot price incl. negative EV:
count, median/best edge, passed check, top 10). Fees: kalshi_bot 0.07,
polymarket_bot 0.06 (MLB Kalshi is really 0.035 - conservative).

**Exchange liquidity on the +EV board — 2026-11-28** (Michael: "for the ev
bet screen. display the liquidity for exchange market too"). SportsGameOdds
gives Kalshi/Polymarket PRICES only, no size (checked live). `bot/exchange_depth.py`
reads the real order book for every Kalshi/Polymarket bet on the board once a
minute (cache 30s): Kalshi via the public `/markets/{t}/orderbook` (no login,
~0.12s), Polymarket via one short WebSocket read of all slugs (its REST is
rate-limited from the Mac by ev_main's own bbo reads). The market comes from
the +EV bot's quote for the same bet: `ev_venue_quotes` gained `side`
(Kalshi yes/no, Polymarket long/short via `ev_bridge.book_side`) and `size`;
feed rows ("kalshi"/"polymarket") reuse it when the bot has the same
event+oddID+line, otherwise "size: n/a" (NCAAB, player props, MLS - sports the
bot doesn't read). Per bet: best ask + size, contracts/$ buyable while each is
still +EV after the fee, the first 6 levels, and "book now X" when the book's
best ask is 3c+ off the board price. Shown under Stake on each row, in the row
detail, and in the bot panel. Read-only. Note: ev_main's full cycle takes
~an hour, so many bot prices pass the 15-min freshness limit between cycles.

**Bet detail redesign — 2026-11-28** (CURRENT, v3: `.cz` dense quiet tables - one combined table, a row per book with this side price/needs/edge, other side price/edge, the book's margin; beside it a small sharp-books table and the bet math; a plain-text reliability line on top; no logos, tinted rows or pills - Michael: "more info but smaller", "too many shapes colors". Earlier the same day, a compact tile version, Michael: "too big... compare to other odds, other side, reliable to place": `.cx` - a reliability strip (verdict + reason chips), this side and the other side as side-by-side tile grids of every book with fair value first and edge per tile, one line for the sharp books, one for the order book, one for the bet math). Original: (Michael: "when i click the bet it is
still hard to read especially for pick em and +ev... add line with the bet
itself so i dont need to look up"). +EV and pick'em details (`detailRow`/
`pkDetail` in screener.html) are now: a summary bar (the bet, price + what it
needs, sharp fair, edge, stake) then titled sections. +EV: Compare prices (this
bet at every book, fair row first), Sharp check, then Liquidity + Other side.
Pick'em: Compare prices (your app's pick, sharp fair, every sportsbook at the
number with both sides, margin, chance), Fair chance (per sharp book, line
moves in red), Same prop on other apps (only when another app has it), Other
side, The math. Over/Under are coloured badges everywhere (`ou()`: ▲ blue Over, ▼ orange Under; tokens --over/--under). Every comparison row has a "Bet" column naming the bet (e.g.
"Over 3.5 Assists"). CSS `.dx*`. Also: `tr.detail > td` (the old
`tr.detail td` zeroed padding in every nested table).

**Simulation "Each book on its own" → sortable leaderboard — 2026-11-28**
(Michael: "easier to sort and not forced to scroll... i want to see which
book is working which one is not. also explain the pts thing"). sim.html: one
row per book (Overall rows pinned on top), click a header to sort, click a row
to open its detail in place. Verdict per book from the per-bet "line move" in
fair-chance points (pregame: kickoff fair − fair at bet; live: 30 s markout):
95% range above 0 = Working, below 0 = Not working, else Unclear; < 10 readings
= Too early. A "What the columns mean" box explains pts. First read: 0 working,
2 not working (incl. Overall best-price-only, −0.54 pts over 391), 21 unclear.
Same day, revised (Michael: "how my own book move... why points negative but
profit positive"): verdict is now EDGE LEFT = your price vs the LATER sharp fair
(pregame `clv_ev`, live `ev_after` at the latest reading up to 5 min), since a
line moving against you doesn't make a +EV bet bad if the edge survives. New
per-bet `book_moves` / `book_close_pts` (screener_sim.api_data): your own book's
implied chance after minus at the bet (+ = the book cut your price; pregame uses
the stored `close_odds`). Read 2026-11-28: live, 5 min after, sharp −0.72 pts,
your book +4.88 pts, edge left ~+3.9% of +4.1%; 8 books Working, 0 Not
working. All of it trusts the in-play sharp price (often one fresh book).
Same day: "your book moved" (the betting book's own price after the bet,
`book_moves`/`book_close_pts`) now sits next to every sharp line-move number
in sim.html: the live summary card, +EV results by book, the EV-range table,
04 Line after the bet (own curves for pregame and live, and "book" under each
sharp cell in the per-book table), and the bet list + its per-reading marks.

**Underdog board every ~10 s — 2026-11-28** (Michael: "can you make the
underdog faster"). Was re-downloaded every 120 s and only when the 60 s screener
scan asked. Underdog's CDN refreshes the board every 10 s (max-age=10) and
answers If-None-Match with a free 304, so `pickem_board.Board.start()` now runs a
thread checking every `PICKEM_UD_POLL_S` (10 s) with the ETag; on a change it calls
`Screener.on_underdog_board()`, which rebuilds only the Underdog pick'em rows
against the last scan's sharp prices. Measured live: board 11-22 s old (was up
to ~3 min). The pick'em page reloads every 10 s and shows "Underdog board Xs old".
Sharp prices still refresh at the full-scan pace (~60-90 s).
Michael plans to switch to Owls Insight + The Odds API (said 2026-11-28 "tmr").

**Liquidity counts in the simulation; the +EV bot's own bets recorded there —
2026-11-28** (Michael: "keep the +ev bot running also record the bet placed
within the simulation. also make sure everything with exchange market is marked
with liquidity and the simulation takes that into account").
- `exchange_depth`: `fill(levels, usd, max_price)` (walk the book), `at_qty`/
  `at_usd` (depth at the quoted price or better), `attach_arbs()` for arb legs,
  `cache_s` (live uses 3 s). Read for +EV board bets, the bot panel, every arb's
  exchange legs (screener poll) and live bets/arbs (sim live loop).
- `screener_sim.size_for_liquidity()`: an exchange bet is staked at what the
  book sells at a +EV price, priced at the average fill (`liq_status` full /
  partial; skipped if the price is gone, no asks, or < `liq_min_fill` $1);
  no market to look up / Novig / ProphetX = 'unknown'. `arb_stake_for_liquidity()`:
  an arb's stake is capped by its thinnest exchange leg (at_usd / share).
  New columns sim_bets.liq_status/req_stake/liq_usd/source/fill_ref, sim_arbs.
  liq_status/req_stake.
- `ev_bridge.log_placed()` (called by ev_executor after every fill) saves the
  SportsGameOdds event/oddID/line in `ev_bot_placed`; `screener_sim.
  import_bot_bets()` records them each scan as source='bot' at the bot's price
  and stake. Sim page: "+EV bot" tag and a pinned "+EV bot · its own bets" row.
- `tools/keep_ev_running.sh` (nohup caffeinate) restarts ev_main, ev_live and
  the dashboard within 60 s if they stop; not reboot-proof. Match processes with
  `pgrep -f "m bot.X"` - macOS shows them as ".../Python -m bot.X", so
  "python -m" patterns miss them.

**Your book's move without the margin + shared DB in WAL mode — 2026-11-28**
(Michael: "is the line moved measured in the devig odds?" -> "yes do that").
The sharp line move was always devigged; "your book moved" used the book's
posted price. Each sim reading now also stores the same book's other-side price
at the matching line (`sim_marks.book_opp_odds`, `sim_bets.close_opp_odds`,
`screener_sim.other_side_odds()`), and the API adds `book_moves_nv` /
`book_close_nv` = the book's own power-method no-vig chance later minus at the
bet (`no_vig()`). sim.html sidebar "Your book's move": Posted price | No-vig
swaps which numbers every view reads. Readings before this have no other side.
Also: the tracker logged "database is locked" 143 times in one morning (three
processes share the 4 GB data/arb_bot.db in rollback-journal mode, 5 s wait).
`db.get_conn()` now waits 30 s and switches the file to WAL (stored in the file).
The +EV bot's sim row was empty because the bot placed nothing: MIN_EV_EDGE is
5% and its best edge in the prior 24 h was 2.9%.

**Paper +EV bot bar lowered to 2% — 2026-11-28** (Michael: "yea lower it").
`config.EV_PAPER_BOT_MIN_EDGE` (env, default 0.02) replaces `MIN_EV_EDGE`
only while `EV_DRY_RUN` is on; with EV_DRY_RUN=0 the real 5% bar
(`config.REAL_MIN_EV_EDGE`) comes back by itself. tests/conftest.py pins
MIN_EV_EDGE to the real bar. Watchdog fix: tools/keep_ev_running.sh matched
any process whose command text contained "m bot.ev_main" (a shell running a
restart command fooled it, so the bots stayed down); now it matches
`ython -m bot[.]X( |$)` only.
First full-day sim read (2026-11-28; each bet counted once at its best book):
pregame 1,078 settled, -$37 vs +$388 expected, beat the kickoff line 83%
(+2.3% edge left), so it's within luck. Live 3,239 settled, -$176 vs +$1,415
expected, which is outside the luck range, so the live "edge" (often one fresh
sharp book) is likely overstated. The "every book" view (+$2,450 live) counts
the same bet at many books; don't read it as profit.
**Simulation day picker + full history — 2026-11-28** (Michael: "add an option
to select which day placed bets"). sim.html sidebar "Or pick days": a month
calendar with bets placed per local day (border colour = graded profit);
click to toggle a day, shift-click for a range, "Clear days" goes back to
Day/Week/Month/All. Every view follows the pick. FOUND: /api/sim only ever sent
the newest 2,000 bets (of ~18,700), so "Week"/"All" had really been the last
~day. `/api/sim?days=N` or `?dates=YYYY-MM-DD,...&tz=<getTimezoneOffset>` now
sends every bet in the period: the newest `screener_sim.FULL_DETAIL` (2,000)
with every reading, older ones slimmed (no raw readings/other side; derived
numbers kept). Opening one fetches `/api/sim/bet?id=`. Also: `daily` = counts
per day x filter fields for the picker; `_send_json` gzips large replies (all
history ~5 MB, ~1.7 s); arbs capped at 5,000, entries 3,000.

## Game page, Polymarket US check, Kalshi matching, strict liquidity — 2026-11-29

Michael: "why is the bot placed bet volume so low ... make sure polymarket odds is
us polymarket and that everytime simulation places one, it needs to verify the
liquidity ... we can start moving towards placing real bets soon for +ev bots. but
first i want to place bets for seahawks ... find the best way to place bets for a
certain game".
- **SportsGameOdds' "polymarket" is polymarket.com (international), not Polymarket
  US**: its event links go to polymarket.com/event/nfl-... and its prices sat
  1.5-3 pts off Polymarket US's real asks (up to 24 pts on one game). Removed from
  every California / "all" set and from the simulation (`screener_sim.NOT_USABLE`);
  named "Polymarket intl (not US)". Polymarket US = "polymarket_bot" (read directly).
- **SportsGameOdds' "kalshi" price already includes Kalshi's taker fee** (41 of 50
  real order books matched ask + 0.07*p*(1-p) within half a cent). The screener
  charged the fee again, understating every Kalshi edge by ~1.7 pts.
  `ev_screener.PRICE_FEE_INCLUDED`; `eff_decimal(book, dec, raw=True)` for raw
  order-book prices (sim fills); the page gets `fee_coef` (feed prices) and
  `book_fee` (order-book ladders).
- **`bot/kalshi_map.py`**: matches full-game moneyline/total/spread for NBA, NHL,
  NCAAB, NFL, NCAAF to Kalshi tickers from Kalshi's own rules text (both teams +
  scheduled ET date; exactly one SportsGameOdds game that day; no name matching both
  teams), so their order books can be read. Checked live: feed vs real book ~1.7c
  median gap (= the fee) across all three types. `ev_screener.depth_quotes()` =
  these + the +EV bot's quotes, used for every order-book read (board, arbs, live
  sim loop, Game page). Player props and quarter/half lines are still unmatched.
- **Simulation liquidity is strict** (`sim_settings.liq_require`, default on): an
  exchange bet or arb leg whose order book wasn't read is skipped, not recorded as
  "size unknown" (Novig/ProphetX included; FanDuel Predicts typed by hand exempt).
- **REAL BUG (pre-existing): Kalshi "no" sides missing `kalshi_side="no"`** in
  NFL/CFB team total, overtime, NFL 1st-half winner and 1st-half team total
  normalizers (also mlb_ingest / nfl_periods / tennis_ingest, not on the +EV path).
  The +EV bot's real-order code reads that field, so a Kalshi team-total Under bet
  would have BOUGHT THE OVER with EV_DRY_RUN=0 (paper only so far - nothing sent);
  its liquidity reads also used the Over's book. Fixed in nfl_ingest/cfb_ingest, plus
  `ev_bridge.kalshi_contract_side()`: when both sides share one ticker the
  no/under/no_cover side is always NO; used by book_side() and ev_executor.
- **Game page** `/game` (`game.html`, `/api/game?q=&event=`,
  `Screener.game_api`): search a team, pick a game; re-reads that game from
  SportsGameOdds on every call (live: every 10 s). Lists every bet on
  `GAME_BOOKS` (Kalshi real book, Polymarket US, Kalshi feed price when its market
  was matched, Fliff) with fair price, edge after fees, $ the book fills at +EV, and
  a stake (Kelly fraction of bankroll, capped by max stake and the +EV depth);
  "each outcome: where it's cheapest"; Underdog picks for the game. Detection only.
- Why the +EV bot places so few bets: it reads only NFL/CFB (+tennis match), needs
  5%→2% edge, in play a single fresh sharp book needs 15%, rechecks every bet over
  REST (many "gone on recheck"; Polymarket refetch fails under rate limits) and bets
  each side once per run. The screener's simulation has none of those limits.
- Underdog in-game: the public board (`/v1/over_under_lines`) has NO in-game lines;
  `/v2/pickem_search/search_results` shows ~40 for trending players only; the full
  in-game list needs a login (403 from this Mac since 11-26). Sharp books also stop
  pricing props in play, so there's little to compare against anyway.

**One Kalshi book: the bots + SportsGameOdds' copy — 2026-11-29** (Michael:
"include the bots to combine with the sportsgameodds fee too"). The screeners and
simulation had two Kalshi books ("Kalshi" = the +EV bots' direct read,
"Kalshi (feed copy)" = SportsGameOdds). `ev_bridge.merge_kalshi()` (run at the end
of every `overlay()`) makes them one book, `kalshi_bot`: the bot's price wins
where it has the line; otherwise the feed price is used with its built-in Kalshi
fee taken back out (`strip_kalshi_fee`, solves p + 0.07p(1-p) = feed price), so
the fee is charged exactly once like every other raw Kalshi price. Those rows
carry `feed_copy=True` (Game page, bot panel excludes them). The separate
"kalshi" book no longer appears in new data. Polymarket is NOT merged: the
feed's "polymarket" is the international site.

**+EV bot scans every Kalshi line the screener sees — 2026-11-29** (Michael: "so
there are more lines for the bot to scan"). ev_main/ev_live only read NFL/CFB/
tennis themselves. `bot/ev_wide.py` runs after every screener poll (dashboard
process): every Kalshi +EV row that came from the feed (`feed_copy`, i.e. a line
the bots don't read) and has a matched Kalshi order book passes the bot's own bars
(sharp check ok, >= 2 sharp books or 15% edge, >= MIN_EV_EDGE (2% paper), <= 20%
(totals EV_TOTAL_MAX_EDGE), ask within EV_MAX_ASK_FAIR_GAP of fair, live only with
a sharp price <= 120 s old), then the order book is RE-READ and the edge must
still hold at the real fill price; recorded in `ev_bot_placed` (fill_id >= 1e9,
source "wide"/"live", stake EV_TRADE_SIZE_DOLLARS capped by +EV depth), once per
line, EV_MAX_BETS_PER_GAME per game, so the simulation follows it as source=bot.
PAPER ONLY: with EV_DRY_RUN off it does nothing (real orders not built here).
`bot/kalshi_map.py` now also matches PLAYER PROPS: "If <player> records N+ <stat>
in the A vs B ... game originally scheduled for <date>" -> SportsGameOdds
`<stat>-<PLAYERID>-game-ou-over/under` at L = N - 0.5 (YES / NO). Series in
`PROP_SERIES` (NBA pts/reb/ast/3PM/PRA/stl/blk, NFL rec yds/receptions/rush yds/
pass yds/pass TDs, NHL assists); the stat words must match exactly, the strike must
equal N - 0.5, and exactly one player in that game must have the name (suffixes
Jr/Sr/II.. and punctuation ignored). Not mapped: anytime TD, NHL points/goals.
Checked live: ~3,250 prop markets matched; on 37 sampled, the feed's Kalshi price
= real ask + fee (median gap 0.0); the 11 outliers were all in-play games where the
feed's prop price was stale. First 15 min after going live: 0 bets - of 31 Kalshi
rows with an edge, 15 had one sharp book, 11 were under 2%, 5 failed the check.

**Paper +EV bot uses the simulation's rules — 2026-11-29** (Michael: "i feel
like that is too strict... start first step"). Checked first: of 702 settled
sim bets on Kalshi/Polymarket, +$392 vs +$269 expected, but the 59 whose order
book was read and confirmed made -$18; the profit was in-play bets on 11-28
whose book couldn't be read (+$328 vs +$151 - winning more than fair value,
the stale-price pattern). So the order-book read stays. Paper only (EV_DRY_RUN
on): a lone sharp book is trusted at the normal bar
(`config.EV_PAPER_SINGLE_BOOK_MIN_EDGE`, default = paper MIN_EV_EDGE 2%; real
orders keep the self-tuned 15% `EV_SINGLE_BOOK_MIN_EDGE`), but in play only if
that book's price is <= `EV_PAPER_LIVE_MAX_SHARP_AGE_S` (120 s) old - new
`SharpQuote.book_updated` (each book's older-side lastUpdatedAt) feeds it via
`ev_matcher.sharp_flags()`. The wide scan's per-game cap is
`EV_PAPER_MAX_BETS_PER_GAME` (20). Not changed: the fresh order-book recheck,
the edge caps, the sharp-check/disagreement flags. 2000 tests.

**Kalshi matching widened — 2026-11-29** (Michael: "match as many kalshi markets as
possible"). `bot/kalshi_map.py` now runs off one table: `GAME_SPECS` {league: {series:
(kind, period)}} - kinds ml / ou / sp / tt (one team's total) / btts / tstat (NFL team
field goals, total yards, sacks) - and `PROP_SERIES` {series: (statID, rules regex, mode,
yn)}. Added: team totals (NBA/NCAAB/NHL/NFL/NCAAF), 1st-half and 1st-3rd quarter totals/
spreads (NBA/NFL/NCAAF), NCAAB 1st half, NHL 1st-3rd period totals/spreads + "a goal in the
period" yes/no (= the 0.5 rung), soccer total/spread/team total/both-score for EPL, La Liga,
Serie A, Bundesliga, Ligue 1, and props: NFL anytime TD (ou + yes/no), first TD, longest
reception/rush, rush+rec yds, pass completions/INTs, NBA double/triple-double and "1+"
yes/no on threes/steals/blocks. Every series' period is ALSO checked in its rules text
(`rules_period()`). Left out on purpose: 2nd half / 4th quarter (Kalshi's 2H includes OT,
the feed's unconfirmed), MLS and the Champions/Europa League (extra time possible), 3-way
soccer moneylines. Team names: "St." = "State", "Saint" = "St", accents, "The", plus 8
real renames (`_ALIASES`); a name that is only the start of another school's name
("Mississippi" vs "Mississippi State") is never a match (`_OTHER_SCHOOL`). Verified: every
new market type's feed Kalshi price = order-book ask + fee, median gap 0.0c. Exception
found: NHL team totals' feed price does NOT include the fee (all 48 checked were exactly
the fee below), so `ev_bridge.merge_kalshi()` no longer strips it there
(`_feed_price_has_fee`). Coverage of the feed's two-way Kalshi prices: 781 -> 1,743 of
2,001. The listing refresh (~85 series, ~18 s) now runs in a background thread
(`KalshiMap._refresh_soon`; `quotes(..., wait=True)` for scripts). 2006 tests.

## Owls Insight as the screener's feed — stage 1, 2026-11-29

Michael: "switch to owls" (the SportsGameOdds subscription is being replaced; The Odds API
was considered and judged unnecessary - Owls has all four sharp books). Key in .env as
`OWLS_API_KEY`; MVP trial (400/min, 300k/month, monthly counter resets 2026-12-03).
Measured live before building: Owls' merged board (`/api/v1/{sport}/odds`, The-Odds-API
shape: book -> events -> markets h2h/spreads/totals -> outcomes) has the regular books,
Novig, Circa and Pinnacle (~0.5 min old); Pinnacle's own feed (`/api/v2/pinnacle/{sport}
?league=&marketIds=*`, Pinnacle's native guest-API format, ~60 s old) adds props (149 NBA /
391 NFL upcoming), alternates, halves, and covers everything Pinnacle has posted (checked
against Pinnacle directly). BetOnline/Bookmaker are per-book native formats (BetOnline was
10 min stale, 1 NBA game; Bookmaker main lines only). Kalshi/Polymarket US are not on the
board - Kalshi prices come from Kalshi itself (below).
- `bot/owls_client.py`: auth, and self-pacing (`allowed_per_minute()` = remaining month /
  minutes to reset, from the x-ratelimit headers) so a poll can't spend the month early.
- `bot/owls_feed.py`: `build_events()` turns the board into SportsGameOdds-shaped events
  (eventID = Owls' `eventId`, e.g. `nba:Away@Home-YYYYMMDD`; odds `points-home-game-sp-home`
  etc. with each book's odds / line / lastUpdatedAt / Pinnacle limit / bet-slip deeplink),
  so the screener, simulation, kalshi_map and ev_wide run unchanged. An outcome is used only
  when its name is exactly the home/away team (or Over/Under). The Nevada books (Circa, South
  Point, Wynn, Station, SuperBook) are dropped from games IN PROGRESS - their board prices
  there are pre-game prices with fresh timestamps (Kings +315 in the 4th quarter vs FanDuel
  +10000). `add_kalshi()`: Kalshi prices from the kalshi_map listing's yes/no asks (raw, fee
  charged by the screener), the rung at a sharp book's line; listing refreshed every 120 s in
  Owls mode. `fetch_finished()`/`scored_event()`: grading from `/api/v1/history/games`
  (final + Q1-Q4/period scores, same eventId; 2nd half / 4th quarter not graded).
- `ev_screener.source()` reads `SCREENER_SOURCE` (.env, default "sgo"); "owls" switches the
  screener poll, the game page refresh and the key check. `screener_sim.settle()` routes
  Owls-style ids to Owls history and the rest to SportsGameOdds.
Live run (scratch DB): 197 games / 5 leagues, 2,000 lines compared, ~1 s and 5 Owls requests
a poll. NOT yet: props (Pinnacle's feed), Pinnacle alternates/halves, BetOnline/Bookmaker,
the +EV bots (ev_main/ev_live still use SportsGameOdds via sharp_ingest). 2015 tests.

**Owls stage 2 + switched on — 2026-11-29.** `bot/owls_pinnacle.py` reads Pinnacle's own
feed via Owls (`/api/v2/pinnacle/{sport}?league=<sport>&marketIds=*`, native guest-API
format, `flatten()` keeps each matchup's newest topic). `link_games()` joins a Pinnacle game
to a board game only when both names match (`kalshi_map.name_matches`; "Georgia" =
"Georgia Bulldogs", never "Georgia Southern"; added "Miami Florida" alias and "Miami" never
= "Miami (OH)") and starts are within 6 h, exactly one candidate. `add_props()`: "<Player>
Total <Stat>" -> `<statID>-<PLAYER>_1_<LEAGUE>-game-ou-over/under` (+ `players`), stat words
mapped to the statIDs pickem_board/kalshi_map use (`STATS`); "(1st Half)" props skipped.
`add_games()`: Pinnacle main lines - full game where the board has no Pinnacle, plus halves/
quarters/periods and team totals. Period numbers checked on live lines: football/basketball
1 = 1st half, 3/4/5 = 1st-3rd quarter; hockey 1-3 = periods, 6 = regulation 3-way (skipped);
2nd half / 4th quarter skipped. Guard: a part-of-game total outside its expected share of
the full-game total (`_SHARE`) drops that period for that game. Owls keeps finished games'
entries in Pinnacle's feed; they fall out because those games are off the board.
`owls_feed.fetch_league()` now hands out deep copies (callers add Kalshi prices in place).
Live: Kalshi prices on 1st-half / 1st-quarter / NHL-period lines and 50 player props; 42
Underdog picks matched to Pinnacle props. **`SCREENER_SOURCE=owls` set in .env** - the
running tracker's screener, simulation and wide scan run on Owls (delete the line to go
back). Not on Owls yet: soccer/tennis/UFC leagues (skipped), BetOnline/Bookmaker, other
books' props, and the +EV bots ev_main/ev_live (still SportsGameOdds). 2021 tests.

**Owls stage 3: the +EV bots on Owls — 2026-11-29.** With `SCREENER_SOURCE=owls`,
`sharp_odds_client.iter_events()` (non-historical) and `get_events_by_ids()` return Owls
events (`owls_feed.fetch_league`; ids not on the board -> `fetch_finished` final scores), so
`sharp_ingest`'s normalizers, ev_main, ev_live, ev_line_tracker and ev_bet_analysis run
unchanged. Owls covers nfl/cfb (tennis returns nothing for now); backtests stay on
SportsGameOdds. Reference lines (`bookSpread`/`bookOverUnder`) now come from the sharp books
(`owls_feed.set_reference_lines`), else the most common line. College: the board names teams
with mascots ("Texas Longhorns") but the bots' resolver wants school names - Pinnacle's
name is stored as `names["school"]` on linked college events and `sharp_ingest._team_names()`
prefers it (SportsGameOdds events never have it). Added `cfb_teams` alias "miami florida".
`screener_sim.fetch_live_events()` in Owls mode = live games from the cached (~1 min) board,
so live markouts are ~1-minute granular until a stream exists. tests/conftest.py pins
SCREENER_SOURCE=sgo. Live check: NFL Kalshi matched 14 ML / 9 totals / 18 spreads, CFB 7 /
3 / 8 / 12 team totals, fair prices within ~1c of Kalshi asks. NOTE: each process
(dashboard, ev_main, ev_live) keeps its own Owls cache and pacer - fine on the trial
(~70/min allowed), but on the 300k/month plan the three together could exceed the pace;
share the cache/budget before then. 2023 tests.

**Owls stage 4: shared cache/budget, tennis, soccer — 2026-11-29.** `owls_client.get(...,
cache_s=)` keeps responses in data/owls_cache/ and the budget state in
data/owls_cache/state.json under one fcntl lock, so the tracker, ev_main and ev_live share
one copy of each response and one per-minute allowance; when the allowance is used up the
last saved copy is served instead of nothing. Measured: 10 requests/min for all three
processes together (board + Pinnacle per active league); Pinnacle now refreshes every
~2 min (`owls_pinnacle.MIN_REFETCH_S` 115) to sit near the 300k/month pace (~7/min). Tests
point the cache at tmp_path. Tennis: Owls' one tennis board mixes tours; `tour_of()` keeps
ATP (incl. Challengers) / WTA by the books' tournament labels, skips ITF/UTR/unlabelled
(DraftKings rows carry no label), moneyline only (tennis spreads/totals can be games or
sets). Bots: tennis_atp/tennis_wta read Owls (28 ATP matches matched to Kalshi on the first
check). Soccer: EPL / La Liga / Serie A / Bundesliga / Ligue 1 by exact Owls league label
(`SOCCER`), totals / spreads / both-score only (moneyline is 3-way), quarter-goal Asian lines
skipped (half win/loss isn't graded); 352 Kalshi soccer markets map, Kalshi priced 4-6%
worse than Pinnacle on the first check. Skipped: Champions/Europa League (extra time in
knockouts), UFC (Owls has only BetOnline). 2025 tests.

**Owls live-speed probe — 2026-11-30.** Measured overnight (pre-game): Owls collects each
book on its own cycle - FanDuel/Caesars ~3 s, DraftKings/Betr ~5 s, BetMGM/Hard Rock ~6 s,
Pinnacle (merged board) ~30 s, Circa/Vegas books ~56 s, Novig ~60 s; per-book feeds:
Polymarket international ~21 s (age ~12 s), BetOnline ~31 s, Pinnacle's own feed 1-3 min,
Bookmaker ~2 min. SportsGameOdds-era simulated live bets had Pinnacle ~3 s old (median),
second sharp books ~80 s. Not on Owls at all: Betfair/Matchbook/Smarkets, Asian books.
`tools/owls_live_probe.py` (started 2026-11-30 01:15, nohup) waits for live NBA/NHL/NFL/NCAAB
games, then for 45 min records each live game's moneyline from pinnacle/circa/betonline/
fanduel/draftkings on Owls every 8 s plus Kalshi's order-book mid (direct) as the clock;
`--report` gives each book's in-game collection interval, age, and LAG behind Kalshi moves
of >= 4c. Data: data/owls_live_probe_<date>.jsonl, log logs/owls_live_probe.log. Decides
whether Owls (Hall of Fame) is fast enough live or needs a faster Pinnacle source.

**Arb bots' live Kalshi feed wired into the +EV side — 2026-11-30** (Michael: "wire the
arb-bot kalshi feed to +ev bot feed"). `bot/kalshi_live_books.py` (`LIVE`) runs the same
`kalshi_ws.KalshiOrderBookStream` the arb bots use, inside the tracker, for every Kalshi
market kalshi_map matched (`owls_feed.add_kalshi()` calls `LIVE.want()`); new markets are
added by starting a fresh stream with the larger list (at most every 60 s) while the old one
keeps serving for 20 s. `ladders_from_book()` turns a book into exchange_depth's
{'yes'/'no': [(ask $, qty)]} shape (same dust filter). Used by: screener Kalshi prices
(`add_kalshi`: live best ask stamped now, else the REST listing), every order-book read
(`exchange_depth._kalshi_fetch` and `attach()` - live book first, REST fallback), so the
simulation's sizing and the ev_wide recheck read the live book. A book is trusted only while
the stream is connected (`KalshiOrderBookStream.connected`, new attribute) and the market has
had its snapshot. Off switch: KALSHI_LIVE_BOOKS=0. Live check: 5,167 markets, all snapshots
in 2 s, 50/50 best asks identical to REST /orderbook, 674 screener prices in 0.3 s. Tests
force it off (conftest). ev_main's per-bet REST recheck and ev_live's own stream unchanged.
2028 tests.

**Polymarket US on the screener, live — 2026-11-30** (Michael: "how about polymarket us").
`bot/pm_map.py` (`PM`): Polymarket US game listings read through Owls' per-book feed
(`/api/v2/polymarketus/{sport}?league=nfl|cfb|nba|cbb|nhl|atp|wta` - Polymarket's own event
JSON, winner markets only, no Polymarket requests). `match_events()`: a winner market
(`*_team_full_game_winner` / `tennis_match_winner`) joins a screener game only when both
sides' team names match the screener's teams (kalshi_map.name_matches over name/alias/
safeName), Polymarket's own home/away `ordering` agrees, start within 6 h, exactly one
candidate, and the settlement text contains the league's words (`LEAGUES`: "Overtime is
included" / NHL "Overtime and any shootout are included" / tennis "settle to the winner of").
`bot/pm_live_books.py` (`LIVE`): the arb bots' Polymarket market-data stream for those markets
(own reconnect loop with a `connected` flag; restart to add markets at most every 60 s).
`owls_feed.add_polymarket()` sets the live best ask as the raw `polymarket_bot` price
(`liveBook: True`); `ev_bridge.overlay()` no longer overwrites a liveBook price with the bots'
older read (same for live Kalshi prices). `exchange_depth._pm_fetch`/`attach` read the live
book first. Live check: 262 games matched (NFL 15, CFB 11, NBA 30, NCAAB 77, NHL 18, ATP 86,
WTA 25), all 262 books in 2 s, 30/30 best asks identical to a separate read, sides agree
with Kalshi. NOT yet: Polymarket spreads/totals (need each event fetched from Polymarket -
stage 2), soccer (3-way). Tests force the stream off. 2032 tests.

**Polymarket US stage 2: every market type — 2026-11-30** (Michael: "yes. include as many as
possible"). Owls' Polymarket feed with `marketIds=*` returns `full-<slug>` events carrying every
market of a game (NBA/NFL/NCAAF/NHL/NCAAB; no Polymarket requests), so `pm_map._list()` reads
those and `event_quotes()` parses each market from its settlement sentence (checked on live
markets): spread "settle to Yes if <T> covers a +L point|goal spread" (long = <T> covers; the
long/short side labels must read +L/-L and the long side's team must be <T>), total "<A> and <B>
combine for over L" (long Over), team total "<T> scores over L" (both sides carry <T>; long
Over), props "<Player> records N or more <stat>" (long = over N-0.5; `PROP_STATS` words ->
statIDs; player must already be on the game from Pinnacle props). Teams identified by
Polymarket team id from the game's matched moneyline (hockey spread sides only say
"Hurricanes"); part of game from "in the first half of the" / "during the third period in the"
(1h, 1q-3q, 1p-3p; 2nd half / 4th quarter skipped); full game needs "Overtime is included".
`owls_feed.add_polymarket()` keeps one rung per bet at the sharp line (`_rung_at_sharp_line`)
and streams only those markets (~480). Live check: 14,422 Polymarket quotes matched; asks vs
Pinnacle fair median +0.5c (spreads, moneylines), +0.7c props, +1.2c totals; 1Q spreads/1H team
totals are wide thin books (fair inside bid/ask), not flipped. Seen live: a Circa-only line
(Browns +4.5 at -110 while Kalshi and Polymarket both had ~40c) passes the sharp check because
one other book isn't enough to overrule a lone sharp book - open question whether to tighten.
Player props on Polymarket aren't graded by the simulation yet (scores only). 2035 tests.

**Exchange-agreement check + player-prop grading — 2026-11-30** (Michael: "sure. you can also
connect them"). `ev_screener.exchanges_disagree()`: a bet at an exchange (`EXCHANGE_BOOKS`)
whose fair price rests on ONE sharp book is flagged when this exchange and another exchange
agree (within SHARP_OUTLIER, 4 pts) and both differ from that sharp book by more - the lone
sharp price is probably stale (sharp_check needs 2 other books to overrule, and at an exchange
the other exchange is often the only one). First run flagged Browns +4.5 at Kalshi and
Polymarket (Circa 50% vs ~35%) and a tennis match (Pinnacle 37% vs ~26%). Prop grading:
`owls_feed.fetch_finished()` also reads `/api/v1/{sport}/props/results?game_id=` (cache 6 h)
and `add_prop_scores()` puts each player's actual stat on `<stat>-<PLAYER>-game-ou-*/yn-*`
(`PROP_RESULT_STATS`; NBA/NFL names checked live; sums: anytime TD = rushing + receiving TDs,
rush+rec yards; status "ok" only - a player who didn't play voids). Checked: real NFL game 88
stats, NBA 299. NHL / college category names unconfirmed (unmapped = ungraded). 2037 tests.

**Fix, 2026-11-30: in-play sharp-price age was lost.** `SharpQuote.book_updated` (added
2026-11-29 for the paper bot's "lone in-play sharp book must be <= 120 s old" rule) was only set
in `sharp_ingest._consensus()`; `normalize_sharp_moneyline/_spreads/_tennis_match` rebuilt
their SharpQuotes without it, so every lone in-play sharp book read "age unknown" and ev_live
refused all such bets (seen live on ATP matches). All five constructors now carry it;
regression test `test_every_normalizer_keeps_each_books_update_time`. Note: ev_live's first
scan after a restart takes ~15 min before its first log line (Polymarket events fetched one by
one under its rate limit) - not a hang.

**Simulation runs as tabs — 2026-11-30** (Michael: "make everything in group tab... start a
new one and clear the old one, but save it so when I click the old one all of them appear").
`sim_runs` (one tab per run, `ended_ts` NULL = recording) + a `run_id` on sim_bets / sim_slips /
sim_arbs (everything before = run 1, "Old run": 23,177 bets, 14 entries, 17,764 arbs).
`screener_sim.new_run()` deletes nothing: it prefixes the finished run's unique keys with
`run<id>~` (`bare_key()` strips it) so the new run can record the same bet again; old open bets
keep being tracked and graded. A row's run = the run open at its placed time. `/api/sim?run=N`
(0 = current; a finished run is always sent whole), POST `/api/sim/runs` {action: new | rename}.
sim.html: tabs on top (double-click renames), "Start a new run", tables have "Show more" (were cut
at 400-600 rows; arbs were capped at the newest 5,000, so "All" arb totals had been understated).
Copy of run 1's tables: data/sim_backup_20261130_run1.db. 2042 tests.

**More books on Owls — 2026-11-30** (Michael: "wire in more like betonline and stuff").
`bot/owls_books.py` (`add_all`, called by `owls_feed.fetch_league`; OWLS_EXTRA_BOOKS=0 off):
BetOnline v2 (sharp, ~15 s old, full-game ml/sp/ou), Bookmaker v2 (sharp, but Owls' ageSeconds is
only its copy time - the page itself was ~3 h old, `pageGeneratedAt`; used only when <= 30 min, so
it contributed 0 overnight), player props two-way from FanDuel / DraftKings / Caesars / Novig
(`/api/v1/{sport}/props`; BetMGM one-sided), and Underdog Predict (`underdogpredict`: CDNA event
contracts, 18+ and CA per public sources; ml/sp/ou; american_price already includes the fee -
484 options matched 0.07*p*(1-p) - so none is added; in the CALIFORNIA / Game sets; its size isn't
read). Games join by both names (either side may be the short form: `same_team`), start within 6 h,
one candidate; pre-game prices never go on started games; a max age per book. Reads are
`owls_client.get(low=True)`: only under 60% of the minute's allowance. Checked: every book vs
Pinnacle at the same line, median gap <= 0.7 pt, max 4 pts (props), no flipped sides (Underdog
Predict NCAAB -1.5 on 4 lines). ~15 requests/min for all processes; after the Dec 3 reset (~7/min
on 300k/month) these refresh less often. Not wired: Fanatics Markets (full order books + props on
Owls, but reported 21+), 4casters / bet105 / LowVig (LowVig = BetOnline's lines), BetOnline
tennis/soccer (different format, tennis was ~10 min stale), Bookmaker tennis. Owls' /api/v1/books
says Fliff's prize play is NOT offered in CA (still in our CALIFORNIA set). 2063 tests.

**Crypto.com (CDNA) order books, Sleeper, Pick6 — 2026-11-30** (Michael: "add more book and wire
more especially the pick ems and prediction market").
`bot/cdna_map.py`: Crypto.com's exchange. Owls' Fanatics Markets feed (`/api/v2/fanaticsmarkets/{sport}`,
`books-*` = every contract's order book) is CDNA's shared book: Underdog Predict's raw price equalled its
best ask on 36/36 contracts. Book key `cdna` ("Crypto.com / Underdog Predict"; reported 18+, Fanatics 21+),
raw ask + 0.07*p*(1-p). Moneyline / spread / total / team total / player milestones, NBA NFL NHL NCAAF,
"Full Game" only, half-point lines, pre-game only, books <= 240 s old; the rung at the sharp line; replaces
`underdogpredict`'s copy of the same line; depth via exchange_depth (VENUE_OF cdna) so the simulation's
liquidity rule applies. Checked vs Pinnacle: medians <= 0.7 pt, two-sided asks sum to ~1.01. Contract lists
re-read every 3 h (3 games per request - replies are cut at ~3 MB). Props caveat: an active player who never
enters settles NO at CDNA (books void).
`bot/pickem_more.py`: Sleeper (public api.sleeper.app/lines/available, REAL payout per side; stored as
payout / 1.78, entries multiply; matched by US game date) and DraftKings Pick6 (Owls /api/v2/pick6, per-side
standingsMultiplier; base payouts 3/6/10/20/40x are third-party except 3-pick "at least 6x"). Both go through
`pickem_board.match_rows()` (shared with Underdog); `REAL_SOURCES` = boards with real per-pick payouts.
PrizePicks: 403 to automated reads, not worked around. `owls_books` props: quotes with > 15% margin dropped.
First scan: 917 Underdog (was 59 before book props), 938 Sleeper, 698 Pick6 lines; only ~115 have a sharp
book at the line, the rest only the books' average ("Use the other books"); the simulation still records only
sharp-backed picks. 2076 tests.

**Tennis grading, ev_live gaps and log size fixed — 2026-11-30.** Owls' finished tennis matches are named surname-first
with initials and may swap home/away, so no tennis bet had ever been graded: `owls_feed.tennis_result()` joins by both
players (surnames + initials), ±1 day, exactly one result, only completed matches (winner has 2-3 sets; retirements stay
ungraded). Checked: 28/28 agree with Kalshi's settlements. `ev_live` rescans in a thread while the last games keep
streaming (a sweep takes ~17 min, so it had watched ~5 of every 22 min). `ev_executor` logs the same "flagged" refusal at
most once a minute per bet (728 MB in 8 h before). First Owls live probe (1 NHL game): Pinnacle changed every ~60 s and
was ~38 s old when read - n=1. 2077 tests.

**First live experiment (tools/live_experiment.py) — 2026-11-30.** 7,849 graded live sim bets (each once at its best-EV
book, 268 games; luck counted per GAME): +0.7% ROI vs ~+4% expected (z -3.4 vs expected) - the in-play "edge" is mostly
overstated. EV 2-4% at the bet lost; 4%+ made +3.6% (both halves of time positive, z +2.3). Waiting 30-60 s and betting
only if still 4%+ at the later price: ~+5%, far fewer bets. Kalshi/Polymarket alone: +5% but z +1.4 (luck range). The
cut was chosen after seeing the data, so it must repeat in new data. Michael: live bets do NOT need 2 sharp books; recording
stays at 2%+ so every rule can be compared. `owls_live_probe` restarted ~12:40 for 620 min; now maps games that start later.

**Experiment tab "Every exchange bet" — 2026-11-30** (Michael: "there still so many polymarket and kalshi bets available
... all of them can be bet"). A SIDE run (`sim_runs.side = 1`, recorded next to the main run; `current_run()` ignores it):
every Kalshi / Polymarket US / Crypto.com price the board shows as +EV (0-20%, any sharp count, even if the sharp check
fails), $10 at the order book's real fill, source = 'check ok' / 'check failed'. `screener_sim.record_all()`, side keys
start "all~". `tools/live_experiment.py --run 3` compares the groups (default report leaves side runs out). Sizes are real
($1k-$43k at a +EV price); most rows rest on one sharp book (Pinnacle props/team totals, ~4 min old on Owls). 2081 tests.

**+EV bot's wide scan on all three exchanges — 2026-11-30** (Michael: "+ev bot should be able to bet pregame bets too").
`ev_wide` now takes every pregame / live board row on Kalshi, Polymarket US and Crypto.com (was: only Kalshi lines from the
feed), re-reads that exchange's own book, one bet per line at the best-EV exchange. Same bars (2%+, sharp check ok). Paper only.

**Live reading speed: SportsGameOdds vs Owls — 2026-11-30.** SGO-era sharp price age at a live bet: 7 s on average (93% under
10 s); 30 s after the bet the book's price had changed or gone for ~40%, sharp for 76%. Owls: ~50-60 s old, and 5-30 s readings
repeated our 55 s cached board. Live boards are now re-read every 12 s while the budget allows (`owls_feed.live_refetch_s()`,
~18 s in practice; back to ~55 s on 7 requests/min). Owls' own collection is the floor: FanDuel/DraftKings ~25-30 s, Pinnacle
~60 s (one NHL game). Owls' real-time Pinnacle endpoint (`/api/v1/{sport}/realtime`, MVP+; also ps3838-realtime) was DOWN: no
data since 09:40 UTC. SGO Pro = $299/mo "sub minute"; Owls push = $99.99/mo add-on or Hall of Fame $200 (pricing pages).

**Owls real-time Pinnacle connected, switches itself on — 2026-11-30** (`bot/owls_realtime.py`; OWLS_REALTIME=0 turns off).
`owls_feed.fetch_league()` = board + `overlay()`: down -> re-checked every 5 min per sport; up -> read every 5 s in play (60 s
pregame, slower on a small budget). Replaces Pinnacle's full-game ML/spread/total, dated by last_seen/last_update and only if
confirmed <= 60 s ago in play; a suspended game/market removes Pinnacle's leftover board price; stalled feed / pre-match
phase / name mismatch never used. Built from Owls' API reference while the feed was DOWN (status page: Pinnacle + PS3838
realtime "no data", second outage in a week) - UNVERIFIED on live data; first return: check data/owls_realtime_status.jsonl and
the probe's `pinnacle_rt` row. Owls' v2 Pinnacle also had no tennis/soccer. Screener header shows on/down. 2090 tests.

**Pick'em pricing rebuilt from a backtest — 2026-11-30.** `tools/fetch_prop_history.py` (Owls history: every recorded two-way prop
price, last 24 h before each game, + graded stats -> data/owls_hist/, NBA 294 + NFL 161 games; MLB downloading; NHL/NCAAF: no graded
results) and `tools/prop_backtest.py`. Findings (40,788 lines, luck per player-game): (1) same number: Pinnacle, books' average and
blends are equally accurate (log loss .6888-.6890); (2) Pinnacle at ANOTHER number moved to the app's number is worse than 50% (z 2.8 at
60 min, 3.0 at 10 min; not at 6 h) - when it disagreed 4-7 pts (said 56.0%, books 50.9%) it happened 50.5%; books right. May be stale
Pinnacle (few history rows) rather than wrong. (3) FanDuel slightly better than DraftKings; their disagreements end in the middle.
CAVEAT: history has no Underdog lines; section F assumes a standard payout at any line, which Underdog doesn't offer at 55%+.
Now: `pickem_fair` -> `p_over_best` (books at the app's own number; sharp half / regular half; >= 2 books) is the default on the
pick'em page and in the simulation's entries; moved lines only shown as a tag. One-sided exchange quotes (margin > 10% or < -0.5%,
e.g. -108/-4900) never enter the market average (`bad_two_way`, `mkt_dropped`). `bot/pickem_lab.py` (table pk_lab) records EVERY
Underdog/Sleeper/Pick6 full-game line with its real payout and each book's number+chance, first seen and last 30 min, then the
stat; `tools/pickem_lab_report.py` replays every method. Saved idea (sharp moved, who follows): docs/ideas.md. 2095 tests.

**Pre-game Pinnacle prices on live games — fixed 2026-11-30 17:25.** Pinnacle's v2 feed keeps its pre-game props / period lines
listed after the start and `owls_pinnacle` put them on games in progress (fresh feed time), faking +20%..+498% live edges at
Kalshi/Polymarket. Now `add_props` skips games in play and `add_games` uses only in-play topics for them. 249 open live sim bets on
such lines (runs 2+3) set to 'unresolvable' $0 with a note. Full-game live lines remain Owls' board copy of Pinnacle: in the probe it
had 1-2 distinct prices in 4 min and 8 of 9 Kalshi moves >= 4c were never followed within 3 min (FanDuel ~16 s): live +EV on Owls'
board is mostly our sharp price being late, not an edge. Pregame is unaffected.

**SportsGameOdds' sharp prices on the Owls board — 2026-11-30 17:36** (Michael: "use sportsgameodds' sharp book for pinnacle until owls
come back"). `bot/sgo_sharp.py` (Pro key active, 300/min, no monthly cap): background thread, live games every ~4-7 s, each league
pregame every ~60 s; replaces Pinnacle / BetOnline / Bookmaker (and FanDuel / DraftKings in play) on Owls' events; in play Owls' own
sharp copies are dropped (a game SGO doesn't have = no live Pinnacle: tennis, 4 NCAAB names). Off per sport while Owls real-time is up;
SGO_SHARP=0 turns off. Probe: live SGO Pinnacle 9 s old, follows Kalshi >= 4c moves in ~32 s (n=3); Owls' 108 s (4 of 67). Live exchange
bets on the board fell 132 -> 20. Side run "FanDuel + DraftKings" (`record_fd_dk`): first read, edge +3.0% at the bet is -1.5% against
Pinnacle 30 s later (n=30) - not a good live reference. Simulation panel "How the exchange bets were placed" (`bot/sim_placement.py`,
/api/sim/placement?run=N): order-book fill, sharp age, edge later, results, per feed era.

**Owls' prices off; everything from SportsGameOdds — 2026-11-30 18:07** (Michael: "dont use owl until the real time comes back").
`bot/sgo_sharp.py` now REPLACES every Owls book price (Owls = game list/ids, Polymarket market list, grading only; Crypto.com off - its
book comes through Owls; real-time Pinnacle still switches itself on top). Live: `oddID`-filtered request every 1.5 s (0.27 s, 0.5 MB
vs 2.5-5 s unfiltered), Pinnacle 2-4 s old; sharp > 20 s / other books > 60 s never used; sim live loop every 3 s (bets record at
~4.7 s sharp age, max ~10 s). Pre-game each league in full ~every 60 s in its own thread; falls back to Owls' board only if SGO stops
answering. Gaps: tennis (SGO lists none now), ~3 NCAAB games whose names don't join. Exchange tab restarted as run 5
(`restart_side_run`; run 3 = "Every exchange bet (old)"), live sharp age <= 15 s. First read (n~35): edge +3.4% at the bet,
+0.4% after 30 s, -1.6% after 60 s.

**Who leads live, Kalshi or our Pinnacle? (tools/lead_lag.py) — 2026-11-30.** Probe (3,700 readings, 14 games, SGO Pinnacle vs Kalshi mid):
Pinnacle closes 41% of a gap in 16 s, 73% in 64 s; Kalshi closes 0%. Fine test (2 s, 8 min, 17 games): of 12 Pinnacle moves >= 3 pts
Kalshi had already moved in 11, followed later in 0; of 15 Kalshi moves Pinnacle had moved first in 2, followed later in 10 (median 11 s).
Our Pinnacle is itself several seconds late, so an ~11 s gap can't say who moved first in the real world - only that what we RECEIVE from
Pinnacle is behind Kalshi. FanDuel ~30-35 s behind. 180 more min recording (data/lead_lag_20261130.jsonl, `--report`).

**Simulation verdict was flattering live bets — fixed 2026-11-30.** "Edge left" used the LATEST reading that existed; for spreads/totals
the line usually moves within a minute (only ~40-60% still have a same-line sharp price at 60 s), so the only reading left was from the
first seconds. Moneylines (line can't move), run 1 exchanges: +4.2% at the bet, +2.4% at 30 s, +0.4% at 2 min, -2.4% at 5 min; run 5: +3.7% ->
-2.2% (30 s) -> -5.9% (60 s). Sportsbook moneylines kept +3.5% at 2 min but results still trailed (run 1 +0.8% ROI vs ~+4.4%). Now: reading
at exactly 60 s, range counts games, < 80% coverage = "Line moved away", 100+ graded clearly below expected = "Not paying"; a pregame
close counts only within 15 min of the start (CLOSE_MAX_AGE_S). 2102 tests.

**Automated Kalshi, pre-game, backtested — 2026-11-30** (Michael: "kalshi and polymarket are the only two i can completely automate").
`tools/kalshi_backtest.py` (455 NBA/NFL games: Kalshi minute candles, trade-through fills, results; 16,266 prop markets) -
`tools/kalshi_vs_books.py`, `tools/kalshi_mm_backtest.py`. (1) TAKE when FanDuel+DraftKings say +EV on a Kalshi NBA prop: 3,400 bets
-8.6% ROI (z -4.7), POST under their fair -4..-6%; yet 62-85% "beat the close" measured by those same books. (2) Kalshi's mid is MORE
accurate than FD+DK at the same number (NBA 4,906 lines, log loss .6867 vs .6880, z 3.0 per player-game); books 2-4 pts above Kalshi
(78% overs): books 52.5, Kalshi 49.9, happened 46.2 (n=755; NFL 131 lines opposite). (3) Moneylines vs Pinnacle: ~68 TAKE bets in 294
games, closing edge -4.9% (Owls' history Pinnacle is slow). (4) Market making around Kalshi's own mid: ~-1% near the mid; bids 5 pts under:
NBA +5.2% (1,098, z 1.5), NFL +22% (58, z 1.3) - hypothesis, many variants tried. KXNBA*/KXNFL* player props have NO maker fee
("quadratic"); game lines do (25% of taker). Pick'em lab first night: 1,419 graded, no Underdog picks at 2%+ by any method.

**CLV = Kalshi's OWN price at the start (Michael's definition) — 2026-11-30** (`tools/kalshi_own_clv.py`, same bets as kalshi_backtest). Books'-edge
bets: NBA props TAKE 1%: Kalshi moved our way 21% / against 64%, avg -1.16c, own CLV after fee -5.8%, result -8.5%; POST 1: -1.4% / -4.3%.
Own CLV predicts results: moved 2c+ our way +7.6% CLV -> +6.8%; against -7.7% -> -10.5%. Judge Kalshi/Polymarket bets by the exchange's own
closing mid, not by a sportsbook's close (which showed 62-85% "beat close" on losing bets).

**When does Kalshi move our way? — 2026-11-30** (`tools/kalshi_move_signals.py` 803k 5-min readings / 15,005 past prop markets / 439 games, split in
time halves; `tools/kalshi_fast_signal.py` entry at the next full minute). What comes before a Kalshi move: a sportsbook MOVING (+0.20 c per point in
10 min, z 16.8; Pinnacle +0.15, z 11.4) - not the gap (slightly the wrong way, z -3.4) and not Kalshi's own momentum (z -4.3, small pull back).
FanDuel moves 3 pts and Kalshi hasn't: +1.13c / +1.12c in the two halves; 5 pts +1.77 / +1.20; 8 pts +2.14 / +1.51. Costs ~2.3c (1.7c taker fee
+ half spread) -> own CLV -2.5% / -1.1..-2.2% / -0.6..-1.3%: real signal, smaller than the fee. Posting gets filled on the wrong ones (n small,
negative). Not tested: entering in seconds (Kalshi candles are 1 min), Polymarket, game lines. Use candidates: pick'em apps (no fee per move).

**Did book and Kalshi AGREE before the move? — 2026-11-30** (`tools/kalshi_fast_signal.py`). FanDuel move, Kalshi still, by the book-minus-Kalshi gap before:
agreed (<= 1.5 pts) 3 pts +1.45 / +1.29c (CLV -1.7 / -2.0%), 5 pts +2.22 / +1.61c (-0.2 / -1.4%); book behind (only catching up) 3 pts ~+0.7c (-3.4%);
already ahead 2+ and moves 3 more: +2.23 / +2.68c (-0.3 / +2.1%, n 65 / 90, z 1.1 - hypothesis). Agreement ~doubles the signal vs. catch-up moves; still <= fee.

**Book-move paper test, live — 2026-11-30** (`bot/move_lab.py`, page `/moves`, data/move_lab.db, kept up by keep_ev_running.sh; NO order code). Pre-game
NBA/NFL/NHL/NCAAB/NCAAF: FanDuel / DraftKings / Pinnacle / BetOnline / Caesars polled from SportsGameOdds every 4 s (10 s when > 6 h out), Kalshi +
Polymarket US books live. Every 1.5+ pt move is stored raw (exchange mid before/at the move, ask + size, marks +1 s..+30 min, last mid before the start, Kalshi
result); RULES A (agreed, FanDuel 3+) and B (FanDuel 2+ ahead, 3+ more) were fixed before any data; judge on own CLV after fee, games as clusters, 300+
closed bets. Feed ages measured overnight for next-day games: Pinnacle ~6 s, DraftKings ~20 s (refresh ~25-30 s), FanDuel ~55 s (refresh ~80 s) - not yet
measured close to game time (`book_age` is stored per move). Mapping check: ~4,000 book/exchange pairs, median gap ~1 pt, 0 mirrored.

**Owls real-time Pinnacle back; vs SportsGameOdds — 2026-11-30.** Up 8:47-9:37pm PT and again from 11:09pm (NFL/NCAAF/NBA/NHL/NCAAB; tennis/soccer still down); our code
switched itself on. Correct: 378/378 markets same number, 94% identical price, max gap 0.24 pts (`tools/rt_race.py`). Speed, 371 paired in-play readings (2 games, ~8 s
apart): a tie - same new price first seen: Owls 28, same reading 56, SGO 17; equally close to Kalshi; pregame overnight 5 changes, SGO ~4.6 s first. Not a speed gain so far.

**Owls props in the recorder — 2026-12-01.** Owls `/props` stamps: FanDuel ~5 s old / every 7 s, DraftKings ~3 s (but its own pullLag says pregame up to 180 s), Pinnacle
~16 s / 30 s (SGO: 55/80, 21/30, 6/6). `move_lab.poll_owls()` adds them as `fanduel_owls` etc. (rules A-O, B-O, added before any data) and stores every changed
prop price from both feeds in `feed_changes`; `race()` = who showed the same new price first (page /moves). Timestamps may be copy times: trust the race. SGO ends soon
(Michael: too expensive); plan: Owls MVP $50 while testing, Hall of Fame $200 if it pays.

**More sharps in the recorder — 2026-12-01.** Added Circa (game lines, ~10 s refresh via SGO), Bookmaker (45 s), Novig (30 s), ProphetX (60 s), Matchbook (45 s), Betfair (26 s),
BetRivers (props 280 s); every book has an A (agreed, 3+) and B (2+ ahead, 3+ more) rule, sharps/exchanges an A2 (2+); SHARPS = a second sharp book moves 2+ the same way within
10 min, judged against the exchange before the FIRST move. All vs Pinnacle at the same number: median gap <= 1.1 pts, max 9.8. 40+ rules x 2 venues: one will look good by luck.

**Live lead-lag on the full recording, and "do several books agreeing help?" — 2026-12-01.** Lead-lag, 3 h / 19 games: of 91 Pinnacle (our SGO copy) moves >= 3 pts Kalshi had already
moved in 68, followed later in 14; of 111 Kalshi moves Pinnacle followed in 73 (~12 s). But when they differ >= 2 pts live, over 32 s Kalshi closes 1.12c and Pinnacle 1.34c (sharper: not
settled; 1.1c < fee). Consensus (`tools/consensus_test.py`): past props, FD + DK both 1%+: own CLV -3.6 / -4.0% (halves), all three with Pinnacle 1%+ (185 bets): -4.4 / -5.2%, Kalshi moved ~0.
Live sim exchange bets where 90%+ of other books agree (117): own price 60 s later -5% / -2% vs cost, results -13% (not significant), no better than the rest. Pregame sim: 15
such bets, too few -> recorder table `gaps` (tags M1/M3/U6/S2/NOPIN, up to 12 books, own CLV + Kalshi result), shown on /moves.

**New simulation (`bot/bet_test.py`, page /sim, data/bet_test.db) - 2026-12-01** (Michael: "make the simulation feel lot less messy ... record see which option actual
works and see if kalshi and others truly doesn't work under the +ev dashboard"). Replaces the five overlapping recorders in screener_sim (off; `SIM_OLD=1` brings them back; its
pick'em entries, tracking and grading still run). ONE recorder: every Kalshi / Polymarket US / Crypto.com price the dashboard shows at 0-20% EV (live: sharp price <= 20 s old),
$10 at the order book's real fill, plus the best regular sportsbook price at 2%+ as a comparison. Saved per bet: every sharp and regular book's chance, how many agree, checks,
spread, size, ages, first 5 book levels. A side is saved again only when its class changes (EV tier / every book agrees / check / 2+ sharps). Read back from the SAME contract's live
book (never lost when the line moves): 1 s (gone = "missed", not a bet) .. 5 min live / 1 h pregame, last mid before the start (own CLV), sharp fair later, Kalshi's own
result (others: final score). 9 fixed STRATEGIES x 4 venues, pregame and live separate, verdict from own CLV after fee with ranges over games. Reset = new test, old kept.
Runs before Dec 1: /sim/archive (old page, read-only).

**Pick'em test, feed status, one navigation, past runs as columns - 2026-12-01.** `bot/pick_test.py` (table `picks` in data/bet_test.db): every Underdog / Sleeper / Pick6 (real payouts)
+ PrizePicks (standard payout assumed, near-even only) pick any pricing method calls +EV, saved the moment it happens (after every Underdog board change + every scan), then: still on
the app 10 s / 1 min / 5 min later, the app's last line and payout, the books' last chance at our number, the result. 9 fixed strategies (sharp / every book / exchanges / fresh /
"books moved, app didn't" / ready...), Pick'em tab on /sim. `ready()` + the "Ready to place" box on /pickem: 2%+ edge, 3+ books at the exact number, 2+ updated < 5 min, books within 5 pts,
60%+ agree, 45 s on the board, no sharp disagreement -> 2-pick entries (Pick6: 3), never PrizePicks. Underdog payouts confirmed from Michael's entries: 2 picks 3.5x (78x), 5 picks 20x.
REAL FIX: an exchange's two-way price is a fair price only under a 4% gap (`MKT_MAX_HOLD_EXCHANGE`, was 10%; Novig was 4+ pts off on 65-80% of props over 10%, biased to the under) and
pick'em fairs drop a book 15+ min older than the newest while 3+ remain. `bot/board_health.py` + /status: every book's price age, distance from the rest, share too wide, per-app coverage.
`nav.js` = one grouped navigation (Find bets / Test / Track) on every page; /sim/archive = past runs as columns (`bot/sim_archive.py`), /sim/run?run=N = one old run in full.
Audit that day: 1,600 Underdog / 1,377 Sleeper / 499 Pick6 lines matched, 0 errors; unmatched Underdog lines = stats with no book price (NHL 398, TDs, first scorer), FIFA and tennis (not covered).
Graded lab picks (1,889): fair chances honest (56% said -> 64% won, 51-52% -> 53%).

**Pick'em entry builder, pregame and live - 2026-12-01.** `bot/entry.py` + `bot/dashboard_static/entry.js` (Pick'em page): a tray fixed at the bottom (add from any row, re-priced every 6 s, the
app's line / payout change shown with one-tap Update, amount / payout editable, Fill with the best picks, Copy, Open app, "I placed it"); tabs Picks / Live / Check a line / Placed.
Check a line = search a player, set the number and the pick's payout, books' chance at exactly that number (pregame estimates from nearby numbers are marked; LIVE IS NEVER ESTIMATED and live
prices over 60 s old are ignored). Live props are read only while the page is used: Owls /props every 7 s + SportsGameOdds full live games every 12 s; Underdog's in-game board has no
public feed (login 403), so its live lines are typed in. Placed entries (table `entries`, data/bet_test.db) are graded from box scores with the chance at the start. Built at 2am with no
live games: the live parsers are tested on real data with the live flag set, not yet on a real live game. 78 of 78 Underdog 2-pick = 3.5x; other payouts say "isn't confirmed".

**Sleep guard - 2026-12-01.** The Mac slept 4:24-5:14 am (battery 10%; caffeinate -i does not hold with the lid shut / battery low); on waking, Underdog-only updates were compared with 50-minute-old
book prices. `ev_screener.SCAN_STALE_S` (240 s): Underdog updates are skipped, `ready()` / `entry.auto()` return nothing and the screener pages show a warning until a full scan. 21 picks recorded then are run=-1.

**Kalshi live stream limit - 2026-12-01** (cap set to 6,000 in .env the same evening: 12,000 kept timing out and re-subscribing under memory pressure). `kalshi_live_books` hit its 12,000-market limit: it kept finished markets, cut the list alphabetically (NFL / NHL props last) and restarted every minute because
the cut markets always looked "new" (~half the books loaded at any time, dashboard at 100% CPU). Now: markets nobody asked for in 30 min are dropped, over the limit the LATEST games are left out (REST listing),
and a few new markets wait 5 min (`left_out` in /api/status). Sim / board rows recorded before ~13:10 on Dec 1 may have NFL / NHL Kalshi prices up to ~2 min old. Race so far (pregame props, same new price):
Owls ~2 min earlier than SportsGameOdds for FanDuel and DraftKings, SportsGameOdds ~6 min earlier for Pinnacle.

**FanDuel / DraftKings props from Owls - 2026-12-01 ~13:45** (Michael: "yes"). `bot/owls_props.py` (OWLS_PROPS=0 off): pre-game props of those two books replace SportsGameOdds' copy when Owls' is newer
(<= 5 min, exact player, two-sided); read every ~12 s, and each new read re-prices the Underdog rows at once. Pinnacle and every other book stay on SportsGameOdds. Checked on 2,300 props: same number -> median
gap 0, max 2.6 pts, none flipped; 98%+ same line. DraftKings' stamp can overstate freshness (its pull can be up to 3 min old). Pick'em test rows before this time used the slower copy.

**Underdog login - cause confirmed 2026-12-01.** Renewing the login is refused by Cloudflare in front of login.underdogsports.com: a made-up token gets the same HTML block page as the real one, so the token itself was never
judged. Not worked around (no browser disguise): a login lasts ~10 min. `Sync Underdog.command` (double-click, or `python -m bot.underdog_login && python -m bot.underdog_sync`) = log in + sync everything; run it after placing
entries, before they start (their kickoff lines are recorded only once the entry is known). A refused token is never sent again (was every 2 min, 260 times), the line recorder keeps running without a login, and a one-page sync no
longer marks entries it didn't see "cancelled".

**Underdog = Predictions prices, not the old Pick'em - 2026-12-01** (Michael: "the odds are very weird"). His app (California) shows each pick with its own price (Scottie Barnes points 24.5:
x1.90 / x1.86) and an entry pays them multiplied (his 5.43x 2-pick on 11-28). The public board only returns those when asked with his account's `product_experience_id` (no login needed);
without it, it's the generic Pick'em board (x0.95 / x1.04 for a fixed 3.5x 2-pick) - what every Underdog edge was built on before this. Now: `pickem_board` asks with it; a pick's
multiplier IS its price and the break-even is 1 (pick_test ENTRY, entry.js PAY, screener.html PK_BE, screener_sim); lines with no Predictions price (all college, soccer, tennis, esports and about
a third of NBA/NHL, most NFL right now) are left off - whether his app shows them, and how they'd pay, is not known yet. Prices carry ~11% margin on the two sides (old Pick'em ~7%).
All Underdog pick'em results before this (pick test, lab, ready list) used the wrong payouts.
Same evening, from test entries in his app: Eberle x1.89 + Ace Bailey x2.01 -> entry x3.64 (not 3.80: the entry payout is Underdog's quote, ~4% under the product, so each pick
was briefly applied as a ~2%-per-pick cut, then REMOVED at Michael's request: one example isn't a rule; picks are counted at exactly the app's price and the page says the entry may pay less); a standard-price line (Klavzar, x1.87) + Eberle -> x3.5 flat. Standard-price lines stay off the page; Isaac Okoro's standard line wasn't in his app at all.

**Live DraftKings Pick6 - 2026-12-01** (Michael: "yes, include them"). Owls' Pick6 copy (/api/v2/pick6/{sport}, ~8 s old) has the in-game lines with real per-side multipliers and the player's stat so far;
`bot/pickem_more.py` skips them (pregame only). `bot/live_pick6.py` (LIVE_PICK6=0 off) reads them every 10 s while games are live, prices each side against the live books at EXACTLY that number
(bot/entry.py's live props, < 60 s old, never estimated), shows them on the Pick'em Live tab, and records every pick reaching 0%+ once per (prop, number, side) in `live_picks` (data/bet_test.db) with
follow-ups at +10/30/60/300 s (books' chance, still offered at that payout) and a box-score grade. First snapshot (8pm): 1,355 live lines, 201 sides with a book at the number, median -12%, 7 at 2%+
(mostly one book). Payout = the 3-pick 6x assumption. Also: Underdog's live lines exist only for logged-in accounts (not on its public board or Owls' copy); a logged-in-window reader was
discussed and NOT built (account risk).

**Prediction apps - 2026-12-01** (Michael: "involve all the underdog prediction draftking prediction as well as fanduel prediction"). Underdog Predict = the Crypto.com (CDNA) order book via Owls (`cdna`):
switched back on (it had been off while SportsGameOdds supplies prices). DraftKings Predictions and FanDuel Predicts have no feed (no API found; FanDuel's answers 403): the /predicts page now does both
- pick the app, type its price, record a paper bet - with DraftKings' tiered fee (1c / 2c / 1c, from review sites) via `ev_screener.flat_fee()`. The page's reference column now shows Kalshi,
Polymarket US and Crypto.com/Underdog Predict (it had shown Kalshi's feed copy and the INTERNATIONAL Polymarket). Some reviews put DraftKings Predictions' sports contracts on CDNA too - not checked.
Pregame Pick6 at the same time: 227 lines, best -4.9% (a standard pick needs 55%).
Same night: DraftKings Predictions' sports contracts are listed on Crypto.com's exchange (CDNA; DraftKings-Crypto.com deal Feb 2026, Railbird integration announced as later) - the SAME book as Underdog Predict,
already read automatically as `cdna` (now labelled "Crypto.com (Underdog Predict / DK Predictions)"); still to confirm with one price from Michael's app. DraftKings charges its own tiered fee
(about 2c at 50c) vs the 0.07*P*(1-P) used for cdna (1.75c at 50c) - close, not identical. FanDuel Predicts (CME) has no public feed; neither Owls nor SportsGameOdds carries either app.
Checked in Michael's DraftKings Predictions app the same night: five prices 1-2c above Crypto.com's ask, and the buy screen adds a fee (Canadiens to win: 56c + 2c fee = $0.58 vs 55c on
Crypto.com). `cdna_map.add_prices` now also adds `dkpredictions` = Crypto.com ask + 2c, with DraftKings' tiered fee - an estimate (no DraftKings feed). Underdog Predict's own markup/fee not checked yet.
CORRECTION same night: Michael shared DKeX's CFTC filing (Railbird Exchange LLC d/b/a DKeX, NHLWIN certification 2026-10-05): DraftKings lists NHL contracts on its OWN exchange, not Crypto.com.
Its prices track Crypto.com's closely (all six checks within 0-2c), so `dkpredictions` = Crypto.com + 2c + DraftKings' fee stays, labelled "rough est."; `cdna` is labelled Crypto.com / Underdog Predict only.
No public DKeX market-data API found. DKeX NHL rules: full game includes OT/shootout; non-playoff game not finished within 2 days -> league's declared winner, else last fair market price.
Data for DraftKings Predictions / FanDuel Predicts (researched 2026-12-02): neither app has a public API; Owls doesn't carry them; SportsGameOdds' page calls both "coming soon" and our Pro key
rejects every bookmakerID tried for them. Betstamp (api.pro.betstamp.com) advertises both live, real-time (REST + SSE stream), moneyline/spread/total/player props - DraftKings book id 203,
FanDuel 103 in its examples; pricing by demo, trial keys offered. PredictionData.io lists both, custom pricing. Not tested.

**2026-12-02 follow-ups** (Michael). New fixed strategies in bet_test (applied to old bets too, each bet's stored per-book chances): `sh3` 3+ sharp books, `nov` Novig's own no-vig price beats the
price paid, `pinnov` Pinnacle and Novig both do. First read: pregame 3+ sharps 69/107 won vs ~60 expected but sharp close moved -2 pts against; Novig "agrees" LIVE is worse, not better (ROI -16%).
Live Pick6 now reads every 3 s (only sports with a game in play); live book props every 6 s (SportsGameOdds) / 5 s (Owls). No extra filters - book age is stored per pick for later analysis.
Book-move rules widened (Michael: "widen it"): A, FD-O-A, DK-A, DK-O-A, NOV-B, PIN-A2 and the BACK control also graded on moves 10-60 min (`@LATE`) and 6-20 h (`@EARLY`) before the start;
base rules = 10 min-6 h (MIN_TO_START_S..6 h; I had said 1-6 h - wrong). First read (1 night): no window better; the BACK control drifts our way +1-2c in every window too.

**Polymarket US fee is 0.11, not 0.06 - 2026-12-02.** Every market checked (40, all types, incl. markets created 12-01) reports `feeCoefficient: 0.11`. `config.POLYMARKET_FEE_COEF` (env, default
0.11; the CFB/NFL/tennis copies follow it), ev_screener `polymarket_bot`, bet_test / move_lab FEE, maker default now use it; bet_test re-prices stored Polymarket bets at load. Every Polymarket edge
before this was ~1-1.3% too generous (pregame Polymarket "+EV" average was really -1.0%). Tests keep 0.06 (conftest sets the env) - they check arithmetic, not the rate.
Polymarket book moves are now graded too (`move_lab.settle_polymarket`: market status RESOLVED + outcomePrices; 0.5 fair-price settlements left ungraded).
Underdog standard Pick'em lines back on (Michael: "it uses both the fantasy market as well as the pick'em market"): his app shows own-price lines AND standard Pick'em lines (fixed payouts;
all college, many pro props). `pickem_board` keeps both: `ud_kind` "price" (own decimal price) / "pickem" (payout_multiplier x 1.871 = per-pick price in a 2-pick 3.5x entry). Mixed entries:
one test (Klavzar standard + Eberle x1.89) paid x3.5 flat; the product rule gives 3.53 - close.
**How Underdog pays, settled 2026-12-02** (Michael: "1 leg play uses its own price (powered from prediction). after that like 2 leg it becomes x3.5 if no additional multiplier"). Checked against his test
entries and the pick'em lab's saved standard board: Klavzar 1.00 + Eberle 1.00 = x3.5; Eberle 1.00 + Ace Bailey 1.05 = 3.675 (app x3.64; Bailey's multiplier likely 1.04 by then). So two Underdog apps:
`underdog_std` = ENTRIES (standard public board, every line = payout_multiplier x 1.871 per pick, 2-pick 3.5x) - the default for entries, ready(), the tray; `underdog` = SINGLE picks (his account's
own-price lines only, one pick, break-even 1/price). The 12-01 evening "fix" to own prices was wrong for entries; the earlier standard-board numbers (pick test before ~17:30 12-01) were right.
Pick'em test, 2026-12-02: new strategies `b3` (3+ books 2%+), `fddk` (FanDuel and DraftKings each 2%+ at the app's number), `pin` (Pinnacle 2%+), `std` (standard payout only);
"price" split per app (Underdog entries stored as x1.871 per standard pick). 1,504 Underdog picks recorded before 2026-12-01 17:35 (standard board = entries) moved from app `underdog` to
`underdog_std` (backup data/bet_test.backup-20261202.db). First read, Underdog entries: every +EV pick +14.7% per pick [+3.6,+25.8] (130 graded, 45 games); exchanges 2%+ +38% [+13,+64] (36);
"ready" +42% (28) - one night, small.

**Ready to drop SportsGameOdds (Michael, 2026-12-02: "I am going to drop sportsgameodds").** One switch: `SGO_SHARP=0` in .env + restart. With it off: screener / pick'em / +EV prices from Owls
(board + owls_books + owls_pinnacle + real-time Pinnacle); entry.py live props from Owls only; move_lab's games and book prices from owls_feed (rules A/B then run on Owls' FanDuel - same source as
FD-O-*; the Owls-vs-SGO feed race stops). New: a sharp (Pinnacle) PROP price > SCREENER_SHARP_PROP_OLD_S (60 s) older than the newest regular book at the same number is dropped (pickem_fair).
Owls props books: FanDuel, DraftKings, Caesars, Novig, now BetMGM (no Hard Rock / ESPN / Fanatics / Bovada props on Owls). Dry run with it off (2am): Underdog entry lines matched 1,448 vs 2,079
with SportsGameOdds, 2 above 0% vs 14 - fewer books per prop.

**SportsGameOdds off; Owls at full speed on MVP — 2026-12-02** (Michael: "sportsgameodds ends today ... just use as many for now as
needed for now for mvp. and when you need to switch tell me"). .env: `SGO_SHARP=0`, `OWLS_PACE=full`. `owls_client.allowed_per_minute()`
returns OWLS_FULL_PER_MIN (380) until only OWLS_RESERVE (20,000) requests are left, then spreads that reserve over the rest of the month.
`owls_client.status()["switch_plan"]` = under the reserve, or the plan runs out within OWLS_WARN_DAYS (1.5) at the last minute's pace
and before the reset -> banner on the screener pages (`owls_plan` in /api/screener), a log warning and one Mac notification per
process. First minute Owls-only: ~69 requests/min, so MVP's 300k/month lasts ~3 days -> Hall of Fame ($200, unlimited) expected
needed around 2026-12-05/06.

**Bet Tracker: your sportsbook bets + "count from" — 2026-12-02** (Michael: "fix the bet tracker so it correctly tracks my bets
from this point. ima start placing some bets"). Bets logged from the screener (`screener_bets`) are now Bet Tracker rows
(`ev_screener.ledger_rows()`, venue = the book, origin manual) with CLV vs the sharp kickoff price and your own book's last price
before the start (`close_odds`, stored by `update_closes`). They grade themselves from the final score every 10 min
(`settle_logged`, the simulation's `screener_sim.grade`; a W/L/P set by hand is never overwritten; void = push). Log dialog: pick
the book you used (every book quoting that exact line, or type another); a bet whose price left the board is logged from the
page's copy (`bet_from_snapshot`). Fair-price page (/predicts): "Log real bet" on any game line at any book. Tracker filter
"Count from" (default "My fresh start" = 2026-12-02 20:28 PT, saved in the browser; "Restart from now"; "The beginning" shows all)
-> `/api/accounts?since=`. Kalshi/Polymarket sync every 15 min automatically; Underdog still needs "Sync Underdog.command" after
placing (10-min login). Player props from other books can't be logged yet (only game lines).

**Pick'em pricing from the accuracy test — 2026-12-02** (`tools/pickem_accuracy.py`, ~4,800 graded props / 26 games, mostly
NBA; Michael: "implement this to the dashboard"). `ev_screener.pickem_fair` -> `p_over_best` = plain average of every book at the
app's exact number (sharp, regular, exchanges: on props sharp books were no more accurate than regular books; "everyone" beat
regular-only slightly). One book alone: a side 60-65% keeps a quarter of the part above 60%, tapering to no change at 75%
(`single_book_adjust`; measured only on near-even props - applying it to long shots first invented ~+100-250% NHL goalscorer
"edges", fixed the same evening). No book at the number: books at nearby numbers moved there (line_shift), pulled 12% toward 50%.
Each line carries `fair_basis` (3+ / 1-2 / nearby) and `need_edge` (2% / 4% / 5%). Page: "Books at that number" now Any/1/2/3/4
(default Any), "Safety bar" (default on) hides picks under their bar, max edge 25% by default. Pick test: one-book and nearby
picks recorded too; new strategies `bar` / `one` / `near` (older strategies still need 2+ books).
Same night, nearby-number prices made line-aware (Michael: "it should be adjusted depend on the line", flagging Woody Marks over
1.5 receptions at +17%): (1) REAL BUG - `receiving_rec` and 9 other board stat names weren't in `line_shift.MODELS` and fell back
to a narrow normal curve (2.5 at 38% -> 1.5 at 83%; count model says 65%); added them, and a stat with no known shape now gets no
estimate (`line_shift.known_shape`). (2) `ev_screener.nearby_trust(jump, line)`: on 464 graded nearby-only props, jumps under 20
pts were right, 20-35 pts ran high (said 73%, hit 66%), lines under 2 ran very high (said 74%, hit 61%) -> keep 88% / 80% / 60% of
the move away from 50% (jump <10 / 10-20 / 20-35 pts), lines <2 at most 60% and bar 8%, lines 2-6 at most 75%, jumps 35+ unused.

**Paper resting orders on Kalshi favourites — 2026-12-03** (Michael: "ok we can build the resting order"; why: every way of
TAKING a Kalshi price lost, but buying at the bid came out +1.5-3% on 90-99c favourites in 114k past buys, `tools/fav_search.py`).
`bot/rest_paper.py` (`RestSim`) runs inside `bot/live_rec.py` (same Kalshi book + trade stream; recorder window now 6 h before the
start, REST_PAPER=0 turns the sim off). Paper bid of 10 contracts at the best bid when a side's ask is 90-98c and the gap 1-3c,
pre-game (until 1 min before) or in-game (from 2 min in); back of the queue; fills only from real trades (queue ahead used first;
level shrinking without trades = cancels assumed BEHIND us); cancels: under 85c, 2c+ behind the best bid for 60 s (re-joins),
pre-game orders at the start. Marks +10/60/300 s and at the start (picked off?), Kalshi's result; maker fee 0 on props, 0.0175
P(1-P) on game lines. Report: `python -m bot.rest_paper`. NOTHING is sent to Kalshi.
Same day, second strategy (`RestSim.sharp_move`, tagged `sharp` / `sharp_take`): OddsJam's "Momentum" method from the video
Michael sent ("Limited by the Sportsbooks? Here's How I Still Made $37,000"): Pinnacle moves 3+ pts toward the OVER on a player
prop listed on Kalshi (YES = "N+"), within 60 min of the start, while a slow book (FanDuel/DraftKings/Caesars/BetMGM/BetRivers/
Fanatics/Hard Rock) is still within 1.5 pts of Pinnacle's old price -> rest a YES bid at that slow book's old price minus 1c, only
if 3+ pts under Pinnacle's new price; one try per market; if Kalshi's ask is already that cheap it's logged as a take. Moves come
from the book-move recorder (`live_rec.sharp_moves` reads data/move_lab.db read-only). Novig/ProphetX (the video's venues) are
21+, so Kalshi only. 16 triggers in the 2 days of past moves (most big Pinnacle moves are >60 min before the start).
Same day, "test everything" (Michael): `rest_paper.BOOK_STRATS` runs side by side - `fav` (90-98c, the main test), `fav_front`
(1c above the best bid = front of the queue), `fav80` (80-89c), `coin` (40-60c), `dog` (15-35c); `SHARP_STRATS` - `sharp` (the
video), `sharp_3h` (3 h window), `sharp_both` (unders too), `sharp_fair` (Pinnacle's new price - 3c, no slow book needed); takes
logged as `<name>_take`. In-game orders carry ESPN's status text (`note`) so the report splits "during a break" vs "in play".
Orders keyed (ticker, side, strategy). Combos (same day): history 3,655 settled / 1,009 games - buyers won 433 vs 487 expected
(z -2.0): buyers overpay ~11%, sellers (market makers) profit; our paper quoting at multiplied leg prices still -1.3%; not pursued.

**Combo patterns tested live — 2026-12-03** (Michael: "yes lets test these ideas"). `bot/combo_watch.py --report` now
splits traded combos by the patterns found in `tools/combo_patterns.py` (chalk = every leg 80c+, 60c+, long-shot leg,
every leg a winner/total/spread/prop, paid under 0.9x the product). First live read (1,008 settled, 78 games): chalk
-7.8% (n=41) vs +12.1% in history (n=96) - not confirmed; every leg a winner -17.6% (history -14%) - the one pattern
seen in both. Sending our own RFQs was NOT done: Kalshi's docs say unaccepted RFQs make RFQ creation cost more of the
account's write rate budget (the same budget real orders use), and each needs a combo market created (5,000/week cap).

**Follow-a-book's-move on Kalshi, backtested on 414 past games — 2026-12-03** (`tools/follow_backtest.py`; Michael:
"give more nights as well with other sportsbook too"). Live rule A had looked like +21% (117 bets, 2 nights). Replayed
on Sep 24 - Nov 29 history (Kalshi prop minute bid/ask + FanDuel/DraftKings/Pinnacle from Owls; other books have no
history): FanDuel agreed-then-moved 3+, buying a minute later at the ask + fee: +1.2% (-5..+7), 992 bets / 281 games,
halves +3.5% / -0.1%; DraftKings -4.4%; Pinnacle +1.1%; the "behind" control -3.6%. Resting a bid at Kalshi's bid
instead: +7.6% IF it always filled, but counting a fill only when Kalshi's ask later fell to the bid: 7% fill and
-12% - adverse selection. Conclusion: the live +21% was mostly luck; signal is real but ~1-2%, under the cost.
Same bet test the same day: CLV for sportsbook bets now judged by the sharp price later (bot/bet_test.py), not the
book's own price - live sportsbook bets "work" (+9.8% over 133 games), exchanges still fail.
**Which book moves move Kalshi most — 2026-12-03** (`tools/move_patterns.py`, live tick data, 36,120 moves / 151
games Dec 1-3). Kalshi follows a book's move by +0.36c on average by the start (+0.02c in 30 s - it reacts over
hours, not seconds); best groups: 8+ pt moves +1.7c, Caesars +1.1c, book already ahead +0.8c; buying costs ~2.4c
(half gap + fee), so NET is -0.8..-2.5c in every group. 18,309 patterns (1-3 conditions) searched on the earlier
half: none positive. Owls' FanDuel history is NOT 5-min sampled - FanDuel prop prices only change every ~5 min
(live feed read every 5-7 s shows the same). Kalshi props are well calibrated (NBA 1 h before: said 48.4%, happened
48.4%, 294 games); only a resting order (half the gap back, no prop fee) can win, if fills aren't adverse.

**Combo registered test + combo-leg incentive watcher — 2026-12-04** (Michael: "register that pattern and keep recording. also build
the combo incentive program watcher"). `combo_watch.registered()` (REG_TS 2026-12-04 01:03 PT, fixed before any data): every leg
from a different game, paid 0.95-1.10x the legs' mids multiplied, each leg's gap <= 4c; judged only on later combos, buyer return per
game, decision at 100 games. `bot/combo_incentive.py`: Kalshi's Sports Prop Combo Component Legs Liquidity Incentive (CFTC filing
2026-09-02, ends 2027-01-01): 25% of each combo's fees x share of eligible (prop / part-of-game) legs, shared by MAKER VOLUME on
those legs, score prod(1+F)-1, monthly bonus credit. Estimate from combo_watch's sample, scaled by its new `seen_rate` table
(requests seen vs recorded), combo fee ASSUMED 0.07xPx(1-P). First read (sample only, unscaled): ~$250/day pool; reward per maker
contract ~0 overall (leg volume dwarfs the pool); 325 eligible legs had no trades at all. Refreshed hourly by combo_watch; both
are cards 05/06 on /questions.

**Pick'em page reorganized, singles, refit nearby estimate - 2026-12-04** (Michael: "theres so much info. organize it.
also allow me to place single bets too. in addition give odds of stuff hitting as well as more accurate for estimate
line"). Picks table = Pick | App · pays | Hits (real chance + odds + what it's based on) | Needs | Edge (bar ✓/✗,
exchange tag) | + Entry / + Single; lines and time on board moved into the row detail; view options folded into
"View"; a "How these picks have done" panel on top (entries / singles with the exchange filter, nearby estimates -
same numbers as /questions). Singles: Underdog own-price lines, kept in the tray beside the entry (stake, price, hits,
expected $, "I placed these" -> one 1-leg `entries` row each, app "underdog"; entry.save allows 1 leg only for that
app). The entry shows the chance all picks hit and of exactly k hits. Nearby estimate refit (`tools/nearby_fit.py`,
789 graded lab lines with no book at the number, 25 games): the old pull toward 50% was too strong on lines 6+ (said
56%, hit 62%), so `ev_screener.nearby_trust` now returns (keep, bar, cap): lines 6+ keep x1.0 (x0.85 for 20+ pt jumps),
bar 4-5%; lines 2-6 x0.9, cap 75%; lines < 2 x0.6, cap 70%, bar 8%. `nearby_estimate()` is shared by the board and
the tray / Check a line (entry.price used to average nearby books with no trust rule). Small sample - re-run the tool.
Same day, accuracy of the Edge number (Michael: "when it says +5.5% i want to see how accurate it is ... give a
variation too (confidence interval)"): `bot/pick_accuracy.py` (`/api/pickem/accuracy`, cached 10 min,
`python -m bot.pick_accuracy`) takes every pick-test pick at 0%+ (first moment shown, real-payout apps) and compares the
shown edge with the edge the same books gave at the same number at kickoff and with the result, 95% ranges by game, by
shown-edge range / filter / build / app. Shown on the pick'em page under "How these picks have done" (follows the
filters) and as "past: X% at kickoff" under each pick's edge (not for nearby picks). First read: every pick clearing its
bar, shown +7.4% -> -2.8% at kickoff (-4.7..-0.8); with an exchange agreeing, shown +5.8% -> +2.9% (+0.6..+5.2), 84
picks / 26 games - about half survives. Results per $1 are too noisy to judge yet.
Same day, combo leg prices at the FILL (Michael: "do this too"): combo_watch now stores each leg's bid/ask at the fill
(`fill_legs`, `fill_mid` = legs' mids multiplied just before the fill, `fill_mid_after` = in the fill's minute) from
Kalshi's 1-minute candles (`fill_leg_prices`; no candle since the request = the request price stood). Back-filled for
fills since Dec 3 (`backfill_fill_prices`, log logs/combo_fill_backfill.log). Test 2's rule is unchanged; the report and
its card add a diagnostic split. First read (115 settled): fair 0.185 at the request -> 0.174 at the fill, paid 0.166;
33 had lost their discount by the fill (leg prices moved) and won exactly as fill-time prices predicted (5 vs 4.9); the
82 still 3%+ below at the fill won 7 vs 15.1 expected (z -2.5, -52% after fee).
Same day, UI: nearby estimates carry their sources (`pickem_fair` -> `nearby_src`: book -> [its number, its over
chance, converted to the app's number]); the row shows "est. from DraftKings 2.5, FanDuel 2.5 (!)" and the detail an
"Estimated from" table. Long explanations became "!" hover tips (Michael: "add like ! ... pops up all the words when you
hover"): `tip(html)` in screener.html + one floating #tipbox (hover / focus / tap); `tipify()` turns every sidebar
`.help` into a "!" on its setting's label after each render - applies to the +EV and arbs pages too.
Same day: (1) Pinnacle props were MISSING from every pick'em line since 2026-12-03 ~11am PT - Owls' own Pinnacle feed
(/api/v2/pinnacle, bot/owls_pinnacle.py) stopped carrying player props; Owls' props feed (/api/v1/{sport}/props) still
lists them, so `owls_books` now asks it for pinnacle too (processed first). Back on ~200-400 lines at once. (2) 0.5
lines need 2+ books at the app's number (one book alone: no price) and are never estimated from a nearby number - in
the pick test, 0.5 lines priced by ONE book at 2%+ were -14.5% at kickoff (82 picks), 2+ books +0.4%, 1.5 lines fine.
(3) Fewer "!" (Michael: "use them at appropriate time"): only help texts of 140+ characters become one; short ones stay
text; a few become underlined hover text (`tip(html, label)`), e.g. a nearby row's "from DraftKings 2.5...".
Polymarket US prop prices were thin that evening (~40 streamed markets vs ~480) - its market list comes through Owls,
slowed near the end of the MVP budget; should recover on Hall of Fame.
Same day, "Broader" agreement and low-yards estimates (Michael: "theres 4 bets right now which is so little", then on
Bryce Young over 1.5 rush yards priced from FanDuel + DraftKings at 2.5: "if multiple books agree ... can it still be right").
Pick'em sidebar "Agreement" = Exchange agrees (default, was the checkbox) / Broader / Off. Broader = 2%+ edge priced by 2+
books at the number, and an exchange at 2%+, OR DraftKings alone at 2%+, OR 3+ books within 3 pts. Past picks (pick_accuracy
filter "broad"): 163 picks, shown +5.0% -> +2.3% at kickoff (0..+4%, 33 games) vs exchange-only 84 picks +2.9%. Its own
pick-test strategy "broad" counts only from 2026-12-04 17:50 PT. Nearby estimates: books agreeing at another number confirm
THEIR price, not the step to the app's number. In the lab, lines estimated from 2+ agreeing books held (said 63%, hit 68%,
334 lines / 25 games, mostly NBA); NFL low-number rush yards had 3 graded lines. `ev_screener.nearby_ok()`: no nearby
estimate for a yards stat under 10 (a QB's yards can be negative / cluster at 0; the fitted shape gave +18 pts for one yard,
50% at 2.5 -> 68% at 1.5), on the board and in the tray.
**NHL grading + NHL / QB nearby rules — 2026-12-04** (Michael: "how abt nhl", "yes"). Owls' graded player stats return 0 players
for every NHL game, so none of ~10,600 NHL pick'em lab lines (or any NHL pick-test pick) had ever been graded.
`bot/nhl_stats.py`: the NHL's own public site (api-web.nhle.com, no key): /v1/score/<date> -> the one game matching both
team nicknames within 3 h of the start, /gamecenter/<id>/boxscore stats + /play-by-play full names; goals, assists, points,
shots on goal, blocked shots, goalie saves (power-play points aren't in the box score: ungraded); name spellings with
hyphens/periods both ways (`name_ids`); a duplicate id drops both players. Called from `owls_feed.fetch_finished()` for NHL,
so lab, pick test, entries and simulation all grade. Re-opened 860 "unresolvable" NHL lab lines: 8,644 lab lines + 1,004
pick-test picks graded; 97% of lines find their player (misses = didn't dress, nicknames like Freddy/Frederick, PPP).
Check: books at the number vs what happened match (goals 20.8% / 19.9%, points 47.1 / 47.5, assists 33.3 / 31.9; 29 games).
Finding: the NBA-fitted nearby rule (pull toward 50%, cap 70-75%) turned NHL's lopsided lines into fake long-shot edges -
the page's NHL nearby picks said 35%, hit 26%, ~-20% (70 picks); the plain conversion matched results (points said 85%
hit 90%, shots 72 -> 75). `nearby_trust(..., league)`: NHL keeps the whole conversion, cap 97%, bar 5%, jump < 45 pts;
`pickem_fair(..., league=, is_qb=)` (league from the event; `pickem_board` and `entry.price` pass it too).
QB rush yards under 10 (`qb_rush_nearby`, `passers(event)` = players with passing props): flat 4.5 pts per yard from a book
at most 2 yards away, bar 5%, 15-85% - measured on 160 past NFL QB games (each yard -3..15 ~5% of games, 11% negative;
the fitted shape gave +18 pts at 2.5 -> 1.5). Non-QB low yards stay unpriced (+1.1 pts/yard, 88 games); the tray
doesn't know positions, so it never estimates low yards.
**Error sweep — 2026-12-05.** (1) The Underdog line snapshot needed a login to read the board, so with the login expired it
failed every 30 s (1,068 tracebacks) AND the same loop never reached `pinnacle_props.snapshot_games_if_due()` - Pinnacle game
snapshots for open bets were skipped. Now `underdog_lines._board()` falls back to the public boards (own-price + standard,
bot/pickem_board.py) and the dashboard loop guards the Underdog snapshot separately. (2) `owls_feed.add_kalshi` crashed on a
game with no sharp line and no reference line (float(None)), skipping Kalshi prices for that pass. (3) bet_test's Kalshi
result lookup retries "too many requests" (one 429 stopped a whole grading round). (4) data/rest_paper.db switched to WAL
(reads were blocking the resting-order sim's writes: "database is locked").

**Pick'em results page — 2026-12-06** (Michael: "how about the profit and loss ... add these to a dashboard where i can easily
observe and understand and visualize"). `/pickem/results` (`dashboard_static/pkresults.html`, `/api/pickem/results` from
`bot/pick_results.py`, cached 5 min; nav "Test" group): every pick-test pick at 0%+ (first moment shown, the same picks
bot/pick_accuracy.py judges) as one row tagged with the page filters it passes; the browser adds up per filter / app / league /
period / min edge / price basis / stake. Paper P&L = each pick as its own bet at its per-pick price. Sections: verdict + cards,
cumulative profit vs kickoff-expected with a 95% luck band, every filter side by side (kickoff edge with range, profit,
return with range per game), day by day, calibration (chance given vs won) and shown-vs-kickoff edge, breakdowns (app, league,
stat, side, edge band, basis, payout, line size), every pick. Also: `bot/__init__.py` now loads .env first (move_lab had kept
calling SportsGameOdds and recorded no moves 12-04 -> 12-06). First read: "Bar + exchange agrees" 129 picks, kickoff +2.4%
(+1..+4), +$95.78 at $10/pick (return range -31..+48%); one 22x Pick6 long shot dominates the Pick6 numbers.
Same day: the results page also checks the books' KICKOFF chance against what happened (summary kchk, column 'Won / kickoff chance' with the gap and its per-game range in both tables, a verdict line, a card, and section 05 plots kickoff chance by default). The kickoff edge is circular (books vs themselves); this is the check that the books were right on the picks the filters choose. First read: overall fine (+0.9 pts, -1..+3), but 'Bar + exchange agrees' won 40.5% vs 53.0% at kickoff (-12.5 pts, -22..-3), 84 priced picks.
Same day: section 07 'Single picks vs 2-pick entries' (Underdog own-price singles / standard-board picks one by one / the same picks paired into 3.5x entries in shown order, two different games): bets, won, avg payout, kickoff edge (entry = (1+k1)(1+k2)-1), profit, return range, longest losing run, biggest drop, running-profit chart. First read: an entry about doubles the per-pick edge either way (all picks -2.1% -> -4.2%; Broader +1.9% -> +4.3%) with far longer losing runs (15-19 vs 8-12); singles' kickoff edge is worse on the full board (-3.3%, higher margin).

**Pick'em: every Owls prop line, one-sided prices — 2026-12-07** (Michael: "lets try price everything. go through all our
feed and use all the book that is availble"). `owls_books.add_props` now keeps EVERY line each book lists (entry["alts"]
[book] = [[line, over, under|None, updated]]; the main price per book is unchanged), reads NCAAB, and more categories:
NFL touchdowns by period (1h/1q), 1Q yards, solo/combined/assisted tackles; NBA double/triple-double; NHL saves,
power-play points, blocked shots, Pinnacle/Kalshi's hockey_points/hockey_assists. Odd ids now carry the period.
Whole-number one-sided lines are "N or more" = over N-0.5 (checked: they line up with two-way prices at N-0.5, never N).
`ev_screener.pickem_fair`: a book's ALTERNATE two-way line at the app's exact number counts like a book at the number;
when no two-way book quotes the number, ONE-SIDED overs (FanDuel/DraftKings/Caesars/BetMGM; exchanges never) price it -
basis "1-sided", 2+ books required, both sides 20-80% only, bar 4%. Conversion `ONE_SIDED_RATIO` fitted on 1,433 live
one-sided prices vs other books' two-way fair at the same number: fair = implied x ~0.90-0.93 (by book and chance),
median miss 1.1 pts, 90% within 3.2. First live check without those limits: every one-sided "edge" was a long shot
(defensemen to score, 1H TDs at 4-15% paying x7-x30) or one BetMGM ladder alone pushed up by the single-book
correction - hence the limits. Underdog map: rush_rec_tds (= books' touchdowns, by period), tackles, double/triple
doubles; Sleeper: NCAAB, double-double, NFL defense/kicking, NHL PPP/saves/blocks. Pick test stores basis "1-sided"
(kickoff price recorded for it too); pick_accuracy / results page have a "one-sided prices" group. Result: priced
Underdog lines ~800/750 -> ~890/890 (std/own); NCAAB still 0 (Owls has only a few far-off DraftKings rungs per player).
Period props (1H TDs etc.) are priced but Owls' results are full-game only: they void in the pick test, not graded.

**1st-quarter / 1st-half / 1st-period props graded from play-by-play — 2026-12-07** (Michael: "can we find away to grade
1st-half/1st quarter td props"). Owls' graded player stats are full game only, so every period prop voided. Now
`owls_feed.fetch_finished` also adds period stats from free public play-by-play (keys `<stat>-<PLAYER>-<1q|1h|1p>-ou-*`):
`bot/espn_football.py` (NFL + CFB; ESPN core `/plays`: quarter, statYardage, passer/rusher/receiver ids) - TDs (rush +
rec), receiving / rushing / passing yards, receptions, passing TDs; `bot/espn_basketball.py` (NBA; ESPN summary
`plays`: scorer/assister on made shots, rebounder) - points, rebounds, assists, threes and combos;
`nhl_stats.period_stats` (NHL's own play-by-play) - 1st-period shots, goals, assists, points, saves, goals against.
Safety rule for all three: a player's stat is used only if his play-by-play totals of what it's built from equal the
box score for the whole game (checked live: NFL ~94% of stat lines, NBA 99-100%, NHL 100%); one final game matching
both teams within 3 h; ids in every spelling (`espn_football.name_ids`: hyphen joined/split, Jr kept/dropped). OT is
in no period. Regraded the pick test's voided period picks: NBA 51 of 63 graded, NFL 16 of 18; the rest are players
who didn't play, a mismatched player, and one Owls game whose opponent ESPN doesn't have (left void, not guessed).
Underdog map: NHL period_1_saves / period_1_goals_against added. Backup before regrading: data/bet_test.backup-20261207.db.

**Long shots hidden; NHL 4+ books test — 2026-12-07** (Michael: "player odds that are extremely low ... might distort
the results ... there should be more pick availble than 2-3"). Kickoff edge by per-pick payout (3,550 graded pick-test
picks): under x2.2 -2.3%, x2.2-3 -5.2%, x3-6 -12.8% (x6+ only 9). "Exchange agrees"' paper profit came from 4 long shots
(-6% without them); Broader barely has any. Now a pick paying x2.2+ (`pick_accuracy.LONG_PAY`) is hidden by default on
the Pick'em page ("Long shots: Hide/Show"), left out by default on the results page, and never "ready" (pick_test.check).
Volume: Broader is ~22 near-even picks a DAY (the page shows 2-3 at once because they come and go); lowering the bar
loses (4+ books shown 0-2%: -0.7% at kickoff, 66/day). A search over ~800 simple rules found one more group whose
kickoff edge held: NHL near-even picks with 4+ books at the number, any edge (+0.9% at kickoff 0..+2, ~20/day, 34 games)
- registered as filter "nhl4", counted only from NHL4_TS (2026-12-07 16:10 PT); a hypothesis until new picks confirm it.

**Picks counted when they first qualify, not when they first appear — 2026-12-07** (Michael: "still 22 picks are too
little"). pick_accuracy / the results page judged each pick at the first moment it showed up at 0%+; a pick re-recorded
later at a higher edge (app line stale while books moved, payout raised...) was never counted under the filter it passed
then. `pick_accuracy.load_all()` + `first_passing(by_key, f)` now count each pick at the first moment it passes each
filter; `pick_results.rows()` emits one row per such moment, tagged only with the filters whose first moment it is.
Broader, near-even: 463 picks over 6.6 days (~70/day, 40-144 a day), kickoff +1.5% (+0.6..+2.3); of these 218 qualified
later (median 39 min after first seen), kickoff +1.0% (-0.1..+2.0). "Exchange agrees", near-even: 269 (~40/day), kickoff
+2.3% (+1.4..+3.2). Either rule: ~72/day, +1.5%. The page already showed these live; only the report undercounted.
Also fixed NHL4_TS (was set 80 min late).

**Pick6 refreshed every 10 s — 2026-12-08** (Michael: "can we refresh pick6 faster"). Was every 170 s inside the
screener's full scan. `pickem_more.MORE.start_pick6()` reads Owls' Pick6 copy every `PICK6_EVERY_S` (10 s) in its own
thread and hands a changed board to `Screener.on_underdog_board(..., "pick6")`, which re-prices just the Pick6 rows
(pickem_board.match_rows) and feeds the pick test, like Underdog's fast path. Measured after: Pick6 data 10-50 s old -
Owls' own pre-game Pick6 copy changes about every 40-60 s, so that's the floor. Context: Pick6's two-sided prices sit a
median 0.85 pts from DraftKings' sportsbook (97% within 3 pts, 6,854 lines); every Pick6 pick shown at 0%+ ended about
-5% at kickoff at the assumed 3-pick 6x payout; the Pick6 line seen before an Underdog pick didn't predict the Underdog
pick's kickoff edge (an apparent effect came from Pick6 lines recorded after the pick).

**Paper quoting test for Kalshi combos — 2026-12-08** (Michael: "ook do that"). `bot/combo_quote.py` (process kept up by
tools/keep_ev_running.sh; log logs/combo_quote_*.log; table `combo_quote` in data/combo_watch.db). Buyers of Kalshi
combos overpay as a group, so this asks whether QUOTING (selling) them would pay. For single-game sports requests that
bot/combo_watch.py records (all legs one game; crypto/15-minute series skipped), within 30 s of the request it calls
Owls' `POST /api/v1/sgp/combo-compare` (`venue: kalshi`, legs `{marketTicker, side}`, `fair: true`; the books' prices
sit under `compare`) and stores Owls' fair chance, the correlation factor and each book's same-game parlay price
(`COMBO_QUOTE_PER_MIN`, default 12). Many legs fail to translate (alternate lines, 1H team totals, "PROT" series - the
books don't price them) and are skipped from then on. `python -m bot.combo_quote --report`: a pretend quote of fair x
(1 + margin) "wins" when the buyer really paid at least that much; profit = quote - payout - fee (0.07xPx(1-P),
assumed). Optimistic about being chosen and about size; Owls' fair leans optimistic (parlay margin read as correlation).
Nothing is sent to Kalshi.

**Combo categories registered + every-book leg pricing — 2026-12-08** (Michael: "register the profitable category as
tests ... try to create more category and align all the winning ones to some sort of patterns"). A search of 52,028
settled combos (1,027 one- and two-feature rules, data split in time, kept only if positive in BOTH halves) found the
buyer-side groups all inside their luck range, and one clear SELLER result: quoting NFL same-game combos at Kalshi's
legs multiplied, +4.1% per $ held (+-2.5%), +3.4% / +4.7% by half, 7,600 sales / 114 games (higher margins smaller but
still positive; same-game combos overall lose for a seller -7.5%, NBA ~0). Pattern across everything: buyers lose most
on cheap (<15c), many-leg and player-prop combos (-55% to -90%); naive selling at the legs multiplied loses on
correlated same-game combos except NFL. `combo_watch.REG4` (from `REG4_TS`, 2026-12-08 02:41 PT): buy every-leg-spread,
every-leg-total, cheaper-than-sharp-fair with 2+ sharp books per leg, NHL winners only, tennis winners only, college
football with a spread leg; sell NFL same-game at the legs multiplied (x1.0 and x1.1, decided at 40 games, the rest at
100). Report: `python -m bot.combo_watch --report`; card on /questions ("Combo categories registered Dec 8").
`bot/combo_quote.py` now also prices every combo leg from EVERY book on the Owls feed (two-way at the exact number,
margins removed, averaged; 2+ one-sided "N+" alternates; else the main-line consensus moved to the number with the
Pick'em nearby rules), x the books' correlation factor - Pinnacle isn't required. Kalshi itself is never used to price
its own leg here.

**Polymarket US combo recorder; Kalshi quoting check — 2026-12-08** (Michael: "check if my kalshi account can send quotes.
additionally i want to build it for polymarket too"). Kalshi, read-only: `/account/limits` = usage_tier basic, write 100/100,
read 600/200, no grants; a quote costs 2 write tokens; Kalshi's docs show no approval step for quoting (only a `409
quote_timed_out` restriction after unconfirmed quotes; combos give 3 s to confirm). Only sending one quote would prove it -
NOT done (needs Michael's OK). `bot/pm_combo_watch.py` (kept up by keep_ev_running.sh, data/pm_combo_watch.db, paper,
sends nothing): Polymarket US's Retail API shows everyone's open combo requests (`/v1/rfqs`, ~1,700/min) and combo trades
(`/v1/rfqs/trades`, ~160/min). Samples 2 new requests per 3 s poll (2-8 legs, every leg open and two-sided; SIDE_BUY =
long, SIDE_SELL = short at 1 - long), stores each leg's bid/ask from `/v1/market/slug/{slug}` and the legs multiplied;
the first trade on the same combo symbol within 180 s = the fill; settled from each leg market's outcomePrices once
closed (a 0.5-type fair settlement leaves the leg unsettled; void after 10 days). `--report`: buyer return before fees
(Polymarket's combo fee isn't known here) and a paper seller at legs x M, same as Kalshi. Note: the same combo symbol is
requested over and over (often by one user), so a trade may belong to another request of the same combo.

**Kalshi Advanced; Polymarket fees + combo quoting research — 2026-12-08** (Michael: "you can do it. also for polymarket
lets do some more research for it", then "sure if you think it makes it better"). Kalshi account upgraded Basic ->
Advanced (self-service, permanent): write 300 tokens/s (Basic was 100), about 30 orders or 150 combo quotes a second
(quote = 2 tokens, order = 10). Expert+ is granted only by volume share. Polymarket US (docs.polymarket.us, read
2026-12-08): retail accounts CAN quote combos via the Retail API (`POST /v1/rfqs/quotes`, 400/s, answer within ~200 ms,
best price wins, 3 s last look to confirm/decline); combo maker fee 0.03 x P x (1-P), no rebate; RFQ/trade lists 1 GET
per second each; 3,000 combo creations a week. A leg that can't settle normally counts at its last fair market price
(combo pays full payout x each leg's value). **Fee fix**: the 0.11 markets report is the APP fee; API orders (all bots)
pay 0.0695 with a 70% rebate until 2026-12-31 -> `config.POLYMARKET_FEE_COEF` now = `polymarket_api_fee()` (0.02085,
0.0695 from 2027-01-01 ET; fixed at process start - RESTART bots after New Year), `POLYMARKET_APP_FEE_COEF` = 0.11;
bet_test / move_lab read it (stored Polymarket bets are re-priced at load, so old bets now show the API fee too).
pm_combo_watch: new `payout` column, fair-price legs count at their value once the market is MARKET_STATUS_RESOLVED
(result 'fair'), paper seller pays the 0.03 maker fee. First day (234 settled): buyers +7% (luck range); paper seller
loses at every markup (-6% to -17% per $ held) - quoting Polymarket combos doesn't look profitable yet. The AWS server
copy was NOT redeployed (cross-venue is paused there).

**Mac froze twice — disk full, 2026-12-08 evening.** The Mac's disk sits ~93-95% full (most of it isn't the bots -
likely the Photos library), and at the freeze it had 3.4 GB free: swap couldn't grow, combo_watch/move_lab died with
"unable to open database file", then the whole Mac hung (19:50 watchdog reset, 20:06 power-button restart). Freed ~12 GB
(logs older than a day gzipped 10 GB -> 0.7 GB; September gameday DBs/old jsonl gzipped; Owls cache files over a day old
deleted, 2.1 GB -> 0.3 GB - it was never pruned). `tools/keep_ev_running.sh` now: every 15 s logs each bot's memory +
free disk + swap to logs/mem.log, kills any bot over MEM_LIMIT_MB (3000), stops every bot below DISK_STOP_GB (12) free
(Mac notification, no restarts until there's room), and hourly deletes Owls cache files over a day old and gzips logs
untouched for a day. Still growing: data/live_rec (~0.3-0.4 GB/day), data/arb_bot.db (4 GB, old price_snapshots/evals).
Same night, 22:00-22:30: free space swung 148 -> 51 -> 0.02 -> 156 GB with every bot STOPPED and their -wal files a few MB
- the bots are not the filler. iCloud Photos (cloudphotod/photolibraryd/mediaanalysisd), Spotlight reindexing and a pending
macOS update download were the busy writers; no Time Machine snapshots. Freed ~5 GB of app caches (update/installer caches,
Homebrew, pip, Spotify, Chrome, Codex), old bet_test/sim backups and logs older than 3 days. Advised Michael: Photos ->
Settings -> iCloud -> Optimize Mac Storage, and free space in System Settings -> General -> Storage.

**Real-money pick'em alerts — 2026-12-12** (Michael: "pick'em with proper category should be good. lets try starting building
the alert system specifically designed to test with real money"). `bot/pick_alert.py` (`A.step`, called right after every
`pick_test.T.step` - full scans and every Underdog board change). Rule FIXED before the first alert (`RULE`, counts from
2026-12-12 04:15 PT): Underdog only (entries + own-price singles), "clears its bar + exchange agrees", no long shots (x2.2+),
no check flags, 10+ min before the start, on the board 30 s+, book prices fresh (nothing after the Mac slept). Back-test of
that rule on Dec 1-12 picks: ~25-60 alerts a day while the Mac was awake, kickoff edge +2.2% (+1.4..+2.9), 319 picks / 118
games. Each pick alerted once; saved in `pick_alerts` (data/bet_test.db). Delivery: Mac notification; Discord too when
PICK_ALERT_DISCORD_WEBHOOK (or SCREENER_DISCORD_WEBHOOK) is set. Entry picks list a partner pick from another game.
Page /pickem/alerts (`/api/pickem/alerts`): every alert with "still there 1 min later", the books' kickoff edge, result,
whether it was placed (matched to entries saved with "I placed it" by player + line + side), and the real money on entries
since the start. Suggested stake PICK_ALERT_UNIT ($10). Off: PICK_ALERTS=0. `python -m bot.pick_alert` = report.

**Combos split by game state — 2026-12-13** (Michael: "start testing the combo at live games too"). Both combo recorders
always recorded requests whatever the game state; now they say which. `combo_watch`: each leg's game start from Kalshi
/milestones (cached per game, `game_start`), `n_live` = legs in play at the request, and an in-play leg is re-priced from
its own /orderbook (the REST listing lags live books; `live_px` = 1). `pm_combo_watch`: start from each leg market's
`gameStartTime`, `n_live` (Polymarket's per-market quote is current, no re-pricing). Both reports split pre-game / some
legs in play / every leg in play (buyer and paper seller); Kalshi's also has "from Dec 13 on" (`LIVE_TS`, order-book
prices only). `--backfill-live` set n_live on older rows (Kalshi ones keep their listing prices). Note: a backfill
process matches the watchdog's pgrep pattern, so while one runs the watchdog won't restart that recorder.

**Which spread legs are mispriced — 2026-12-13** (Michael: "a specific category of maybe mispriced spread ... multiple
mispriced spread that combined together have huge profits"). `tools/spread_legs.py`: every spread leg in a recorded
Kalshi combo request (combo_watch.db) as a priced observation, settled from Kalshi /markets (cache
data/spread_leg_results.json), game starts from /milestones (data/spread_leg_starts.json), favourite = the team whose
PRE-GAME rungs reached the higher price (a first version used in-game prices too, so "favourite" meant the eventual
winner - fake +15%/-83% results; fixed). Last pre-game price per leg, 8,069 legs / 1,125 games: overall +1.8% vs mid.
Two patterns, both halves positive: NHL favourite -1.5 covers (priced 38.8%, won 54.9%, 71 games, z 3.0 - but Pinnacle's
+1.5 also lost: 46% won vs 63% fair, so likely a streak, not a Kalshi mispricing) and NCAAMB favourite covers (+7.2%,
326 games, z 2.0). Registered as forward tests A/B from 2026-12-13 12:50 PT (REG_TS), 100 games each. Key point for
combos: the ~3% markup is per COMBO, so a per-leg edge e compounds to ~(1+e)^k/1.03 - 1. Caveat: only legs someone put
in a combo are observed.
Same day (Michael: "also incorporate polymarket", "add pinnacle alternative lines too"): `owls_pinnacle._add_alts` keeps
Pinnacle's ALTERNATE spreads/totals as entry["alts"]["pinnacle"] (both sides' entries, props' alts shape);
`ev_screener.kalshi_leg_fairs` uses a sharp alternate at the exact line when no sharp main line matches (`alt: True`) and
takes a `venue`; `save_kalshi_leg_fairs` also writes data/pm_leg_fair.json (Polymarket slug -> long side's chance), which
`pm_combo_watch` stores on each leg (`sharp_p`, side taken). First run: 422 Kalshi legs priced (105 from alternates),
811 Polymarket (312 from alternates). `tools/spread_legs.py` adds a "price vs sharp fair" section; `--pm` runs the same
study on Polymarket spread legs (results cache data/pm_spread_leg_results.json). First Kalshi check (main lines only,
3,361 legs): Kalshi spreads sit within 2% of sharp fair 7 times in 10 and cheaper-than-fair legs did NOT win more;
"10%+ cheaper" lost badly (stale sharp prices).

**Combo price vs fair — 2026-12-13** (Michael: "keep testing what types of kalshi combos might be profitable (focus on
the price line, like how the fair price compared)"). `tools/combo_fair.py`: 87,164 traded+settled Kalshi combos, buyer
return after the estimated fee by how the price paid compares with (A) Kalshi's legs multiplied, (B) sharp fair on every
leg (11,212 different-game combos), (C) Kalshi legs corrected by the priced legs' sharp/Kalshi ratios, (D) Owls' same-game
parlay fair (45 so far). Result: no link between "priced under fair" and winning - buyers lose ~10-20% in nearly every
band, cheaper-than-fair bands included; the only group with both halves up and range above 0 is "only NHL" (the streak).
Registered forward tests 1-4 from 13:10 PT (REG_TS, 100 games each), now that Pinnacle alternates price far more legs.
Follow-up, why "3%+ under fair" combos lose (2,184 different-game combos): wins happened 401 vs 486 the sharp fair
said, 440 Kalshi's legs said, 427 the price paid said - the sharp fair was the one that was wrong. 80% of those combos
had a leg whose sharp price was taken in play (our in-play sharp copy lags). Leg level (26,651 settled combo legs with
both prices, results cache data/combo_leg_results.json): when our sharp price is 5%+ above Kalshi's, Kalshi was right
(in play: sharp 49.2%, Kalshi 41.2%, won 41.0%); Kalshi's Brier score beat the sharp copy in every disagreement group,
pre-game included. So the "under fair" gap is mostly our sharp price being stale/off, not Kalshi mispricing.
All-spread combos, deeper (same day; Michael: "no way spread gives so much more profit"): of the +21% (730 combos),
much is repeats and one day - each distinct combo once +9.7% (-6..+26), without the top 1/3/5 games +8%/+1%/-2%;
Dec 4 alone 53 won vs 27.8 expected. But one part held: all-spread combos priced 35c+ (mostly 2 legs) +28.7%
(+13..+45; +17.7% once per distinct combo; +23.5% without Dec 4; both halves up), vs -4.5% for all-winner combos at
35c+. Leg level (every leg in settled combo requests, results cache data/combo_leg_results.json): spread legs priced
70c+ won 85.9% vs 82.3% (+4.4%, +0.6..+8.2, 568 games, both halves up; NCAAF +17%, NHL +5%, soccer +6%, NCAAMB +3.5%,
NBA +1%, NFL -3%), while winner legs 70c+ -0.6% and total legs 70c+ -1.7%. Fits a favourite-longshot tilt on Kalshi's
spread LADDERS (likely rungs underpriced, longshot rungs overpriced - spread legs under 50c / big-margin rungs lose).
Registered: spread_legs test C (spread legs 70-90c, from 13:50 PT) and combo_fair tests 5/6 (all-spread 35c+ vs
all-winner 35c+ control).
Alerts, 2026-12-13 (Michael: "make sure that every time there's an alert there are 2+ picks available"): an alert goes
out only when 2+ PLACEABLE picks from 2+ games pass the rule (`pick_alert.placeable`/`ready`): an entry pick counts only
if another entry pick from a different game passes too; own-price singles always count. A lone pick waits (not marked
sent) until a partner appears. The message lists every placeable pick (NEW / still open), the best 2-pick entry and
the singles. Discord still needs PICK_ALERT_DISCORD_WEBHOOK in .env (not set as of this note).
iMessage delivery, 2026-12-13 (Michael: "lets do imessage"): `pick_alert._imessage` sends each alert through this Mac's
Messages app (osascript, `participant` of the iMessage account) to every number / Apple ID in PICK_ALERT_IMESSAGE (.env,
comma-separated; Michael's own number added after a test message went through). Needs the Mac on and signed into Messages.
Shared +EV page (2026-12-13, Michael chose Tailscale): `bot/share_proxy.py` (127.0.0.1:8766, kept up by the watchdog)
passes through only GET /screener, /nav.js, /entry.js and /api/screener (Michael's logged bets blanked); everything else
404, non-GET 403. Published with `tailscale serve --bg --http=80 http://127.0.0.1:8766` (tailnet only; HTTPS certs
failed to enable). Link: http://michaels-macbook-pro.tail5037e2.ts.net/screener. Friend gets access via Tailscale's
"Share" on the Mac (admin console). The dashboard itself stays on 127.0.0.1 only.

**Alert partners — 2026-12-13** (Michael: "lets do exchange"). When the rule's entry picks are all from ONE game (seen
live: four Spurs picks, no alert), `pick_alert.partners_for()` adds up to 3 near-miss partners from other games:
Underdog standard board, shows 0%+ edge AND exchanges 0%+ (`is_partner`, from `PARTNER["since"]` 20:20 PT). Past
picks like this: 0-1% -0.4% at kickoff (343 / 99 games), 1-2% 0.0% (124 / 69); "broader" agreement was worse
(-0.7% / -1.2%). Results matched the kickoff chance for rule picks (68 won vs 68.3). A partner never triggers an
alert, is never "new", is labelled "partner (near break-even)", and is saved in its own table `pick_alert_partners`
(the main record in `pick_alerts` stays the rule's picks only; report prints partners separately). iMessage
temporarily goes to Michael's number only while he checks the new format (the friend's number was removed from
PICK_ALERT_IMESSAGE; add it back when he says so).

**Numbered alerts + text replies — 2026-12-13** (Michael: "add like a sync command on phone through the text so it tracks
when picks are used. also have every picks showing up"). An alert is now ONE numbered list (entry picks best first, then
partners, then singles; each says entry pick / partner / single Nx) + "Best 2-pick entry: i + j"; each alert's list is
saved in `pick_alert_msgs`. `bot/text_replies.py` (thread in the tracker, TEXT_REPLIES=0 off) reads NEW texts from the
PICK_ALERT_IMESSAGE numbers in ~/Library/Messages/chat.db (read-only; plain text or the attributedBody blob) every 10 s
and answers by iMessage: "used 1 2" (entry from the latest alert, <= 12 h old; "$20" stake, "x6" payout override),
"used 4" (single), "undo", "sync", "help". Entries are saved with bot/entry.save like "I placed it" (graded, counted in
the alert report). Refuses started picks, a lone entry pick, same-game entry picks. NEEDS Full Disk Access for the Python
app (macOS blocks chat.db otherwise; the log says "text replies off" once). State: data/text_replies.json (last message
ROWID; first run starts from now, never replays old texts).

**Exchange-moves-first recorder — 2026-12-13** (Michael: "kalshi moves and underdog hasn't. usually underdog tends to
follow up no?" ... "add the recording ... maybe we can increase the opportunity for sleeper"). `bot/follow_rec.py`
(`R.step`, called next to every `pick_test.T.step`; table `follows` in data/bet_test.db; `python -m bot.follow_rec` =
report). On each full scan, for each Underdog / Sleeper / Pick6 line: exchanges (pick_test.EXCH) and sportsbooks agreed
within 2 pts at the app's number at the previous scan (<= 3 min ago), now the exchanges moved 3+ pts, and the app kept
the same line and payout on the side the move favours -> one record per line+side per 30 min. Follow-ups at the ORIGINAL
number at 15 s / 1 / 5 / 15 / 60 min (app line + payout, exchanges, sportsbooks), sportsbooks' last chance before the
start, result. Exchange prices only refresh with a full scan (~1 min), so moves are seen up to a scan late. Earlier
snapshot study (same day, not this recorder): when an exchange sat 3+ pts above the books, Underdog later moved its line
against the pick 31% of the time (vs 9% when the exchange was below), but those picks were ~+0.3% at kickoff and the
books usually moved AWAY from the exchange (38 of 54) - this recorder tests real moves instead. Sleeper is checked every
15 s now (was 60 s).

**Kalshi spread legs priced like pick'em — 2026-12-13** (Michael: "do spread leg ... 6 leg or more parlay ... model this
off pick'em ... multiple sharp book, exchange book, broader"). `bot/spread_test.py` (`T.step(events, quotes, now)` after
save_kalshi_leg_fairs in the screener scan; table `spread_legs` in data/bet_test.db; `python -m bot.spread_test` =
report). Every pre-game Kalshi spread rung matched by kalshi_map, both sides (YES = team -L, NO = other team +L): Kalshi's
mid (live book, else REST listing), every sportsbook's no-vig chance at EXACTLY that number (main lines + Pinnacle
alternates; plain average, exchanges kept separate), exchanges (Polymarket US, Crypto.com, Novig...) at that number.
Edge = books' chance / Kalshi mid - 1 (combos are priced off leg mids). Recorded first at 0%+, then the first moment it
passes each pick'em filter (bar 2% with 3+ books / 4% with 1-2, bar + exchange 2%+, broader, 3+ books 2%+); Kalshi mid and
books' chance until the start; Kalshi's result. Report: per filter kickoff edge, Kalshi's own mid move, results, and
simulated 2/3/4/6-leg combos (different games, same day, mids x 1.03 + assumed 0.07 fee). Context: all-spread combos by
leg count (all history, after fee): 2 legs +7% (99 games), 3 +8%, 4 +56% (56 games), 5 +22%, 6+ +58% (52 games) - every
range includes zero; all combos 5+ legs lose 12-23%. First live scan: 187 legs / 47 games.

**Live combo tests registered — 2026-12-13** (Michael: "we can start testing all of these"). `bot/combo_watch.py`
REG5 (from REG5_TS = 2026-12-13 23:51 PT, decision at 100 games each, sports legs only): near-locked legs (every leg
85-97c, different games, a leg in play), buy during a break vs during play (control), every leg a spread with a leg in
play, sell during a break at legs x1.1/x1.2 vs during play (control). Break detection from Kalshi's own live data:
GET /milestones (category Sports) -> GET /live_data/{type}/milestone/{id} (cached 15 s per game); `is_break()`:
basketball/hockey `period_remaining_time` 0:00 or `last_event_is_timeout`, football `clock` 0:00, any status naming a
half/intermission/break; tennis has no clock -> unknown. Each in-play leg stores `gs` (status/period/clock/score/brk);
rfq.live_break = 1 all in-play games stopped / 0 some in play / NULL unknown. Every new status wording is logged to
data/kalshi_game_status.jsonl - check the break rule against it after the first live night (in-progress wording for
basketball/hockey/football not yet seen when this was written).

**Real Kalshi spread-combo buyer — LIVE 2026-12-15** (Michael: "i am definitely ok of sending real quotes. 5$ combos is
fine too with some sort of caps"). `bot/combo_buy.py` (kept up by tools/keep_ev_running.sh, data/combo_buy.db, log
logs/combo_buy_*.log; `python -m bot.combo_buy --report`). Every ~10 min: 2 legs from different pre-game games, each a
full-game spread at 70-92c mid, line < 5, never NBA/NFL (REG6 "core rule"); makes the combo in collection
KXMVECROSSCATEGORY-R, sends a $5 RFQ, takes the cheapest quote only if <= 1.03x the legs' mids multiplied; every quote
is stored. Caps (.env COMBO_BUY_*): $5/combo, 6 buys + $30/day, $40 unsettled, stop for the day after -$20; one try per
game per day; data/combo_buy.STOP stops it (also written automatically on a wrong-side fill / failed position check /
fill 2c+ above the quote / cost > 1.5x stake). COMBO_BUY_MODE=off|quotes|live.
**RFQ sides, checked live with 1-contract probes**: a quote's `yes_bid` is the maker BUYING YES. Accepting "yes" SELLS
us YES (we held NO at 1 - yes_bid). To BUY YES, accept "no" and pay 1 - no_bid. A fill's `side` names the contract received (its price on that
side); `action` can read "sell" when the fill nets against an opposite holding, so it's ignored. Combo fee =
0.07 x P x (1-P) per contract (matched twice). Both probes netted to flat, about -$0.08. First real buy 18:53 PT: NYR +2.5 no
x Al-Fateh no, legs 0.722, quote 0.732 (10 quotes), 6.7 contracts $4.90 + $0.09 fee.
**Spread category lab — 2026-12-15** (Michael: "run more study, data collection with categories of the spread").
`bot/spread_lab.py` (watchdog, `--run`; data/spread_lab.db; `python -m bot.spread_lab` = report). tools/spread_legs.py
only sees legs someone put in a combo (a chosen sample); this snapshots EVERY rung of every full-game spread event in
the combo collection every 20 min (games within 36 h), keeps first and last pre-game bid/ask, settles from Kalshi. Two
legs per rung (YES = team -L, NO = other team +L), favourite from the event's own rungs. ~30 fixed categories (price
band, league, line, favourite/underdog side, book gap, price drift, the combo_buy "core rule" and its splits, NBA/NFL
and big-line controls), judged at the mid and at the ask + fee, by game, both halves; counts from REG_TS 2026-12-15
19:00 PT. First pass: 1,131 rungs / 79 games.
**Live Pick6 v2: exchanges + every book line + speed — 2026-12-15** (Michael: "use exchange book and have more live
book add speed too"). First live Pick6 read (1,147 graded picks / 71 games): -13% per pick; 93% priced by ONE book,
because `entry.from_owls` kept only each book's most even line. Lines Pick6 pulled within 30 s returned +2%; lines still
up after 30 s -30% (stale book, Pick6 right). Changes: (1) `entry.from_owls` keeps every line a book lists, alternates
as "<book>@<line>" (`price()` treats them as that book; sharp by base name; display "(alt)"); Owls live props every 3 s.
(2) `live_pick6.exch_index()`: every Kalshi player-prop rung (kalshi_map listing, game matched by the rules' team names
+ date among live games) and Polymarket US prop market (game in progress by its start time) -> (league, player,
stat) -> rungs; books streamed via kalshi_live_books / pm_live_books; `exch_chance()` = book midpoint at exactly the
Pick6 number, skipped when YES ask + NO ask > 1.08. (3) p = books and exchanges half-half; p_books / p_exch / n_books /
n_exch / exch / seen_s (seconds the line + payout had been up) stored; v2=1 marks these rows; recorded when any of the
three prices is 0%+. Exchange-only lines (no book at the number) priced too, game from the Kalshi match. Reads every
2 s, marks at 5/10/30/60/300 s (books' and exchanges' chance kept per mark). First minutes: Kalshi priced every new pick.

**Alert text rewritten for phones — 2026-12-16** (Michael: "make the alert formatting better and easier to read... read on
phone... concise but retain all the info. also the update one should be better too"). `pick_alert.message()` (no emoji, 2026-12-16 follow-up): header
(icon + time / counts / $ per play), sections "— ENTRY PICKS —" etc., each pick 4 short lines ("1. Name O27.5 Pts  NEW",
game + time, "Hits 58.0% (need 53.4%)", "Edge +8.6% · 3 books · exch 57%", singles add pay + size), "★ BEST ENTRY" with
backups, reply hints. Updates (🔄) list what's GONE by its OLD number with the exact reason (`gone_why`: line moved a → b,
pays less, edge +x → +y (bar), exch now N% (needs M%), books disagree, starts in under 10 min...), then "STILL GOOD (new
numbers)"; `update_no_pair()` when nothing is placeable.
Follow-up the same day (Michael: "get rid of these emojis... how about the filler picks"): no emoji; fillers show their
books + exchange price and "Filler: only to pair"; entry picks paying above standard show "Pays 1.95x (std 1.87x)"; the
game line adds the day when it isn't today; updates also list gone fillers ("(filler)", own reasons: edge, exch below
break-even, "not needed to pair now"), but a filler alone never triggers an update. Fillers so far: 45 used, 14 won of 23
graded vs ~12.3 expected, kickoff edge +1.1% (37).

**Text replies replayed old texts — fixed 2026-12-16.** After the Mac slept (battery died 05:25-09:02), iCloud re-synced
~70 old texts (Dec 12-15) into chat.db with NEW ROWIDs; the reader (newest ROWID only) replayed old replies ("2 3",
"1+2", "1 2"...) against the current alert -> 6 fake entries (ids 11-16, deleted; backup
data/bet_test.backup-20261216-dupes.db). `text_replies.is_old()`: a text is acted on only if SENT within
MAX_REPLY_AGE_S (600 s) by its own Messages date.
Second follow-up (Michael: "add like a circle... next to lower confidence... too much word and it overruns one line"):
lines kept to ~28-30 chars - "UNDERDOG 3:00pm · $10 each", counts, then per pick "3 ○ Santos O1.5 FG Made  new" /
"  Bears@Bills 4:10p" / "  55.4% (need 49.5%) +12.0%" / "  2 books, no exch" / "  pays 2.02x" (+ "  size $40 ($120 +EV)");
"BEST 1+2: $40.03 (4.00x)", "○ = lower confidence" (= rule 'wide'). Wide singles' gone reason no longer says
"exchange price gone" (they never needed one). All ~90 alerts on Dec 16 were delivered; texts to your own number don't buzz.
Third follow-up (Michael: "have a concise version and a longer version"): texts now go out SHORT (`short_message()` /
`short_no_pair()`): header, "New: 3, 4", then each pick in 2 lines ("3 ○ Santos O1.5 FG Made" / "   5:20p · 2.02x · +12%";
payout only for singles or non-standard entry picks), "BEST 1+2: $35.01 (+4%)", reply hint. The full version
(`message()`) is saved to data/pick_alert_details.txt (`set_details()`), and replying "more" (or details/full/m) sends it.

**Alert rule widened for entry picks — 2026-12-17** (Michael: "yes. also add broader/route 2 w 5%+ edge to the alert").
`pick_alert.rule_of`: "wide" = Broader agreement at 5%+ edge, now for Underdog entry picks too (from WIDE_ENTRY_SINCE,
2026-12-17 00:15 PT), not only singles; the other wide route (clears its bar with the exchange only at 0%+) is removed
for both (~0 at kickoff). Back-test Dec 1-16: entry picks +5.1/day at +1.9% kickoff (-0.6..+4.4), singles 1.6/day +2.0%.
Wide picks show ○ and are saved with rule='wide' so they're judged apart. Best-entry line shows the payout multiplier
(not $ to win); short-text edges have one decimal.

**View-only alert stream — 2026-12-18** (Michael: "too much alerts... you can still send a lot of text to me but limit
to the other number... only do gone pick when a new entry picks arrive... 6 text in any hour shouldn't be limits").
View-only recipients (PICK_ALERT_IMESSAGE_VIEW in .env) get a text ONLY when new picks arrive (`Alerts.view_step`, no
cap); picks gone since their last text are listed in it, never sent alone; no "reply if placed" line; their replies can
only ask "more" (their own last long text, `A.v["long"]`) / "picks" (`A.fresh_view`, doesn't renumber Michael's list).
Michael's own number is unchanged (every alert + updates, 2-minute update gap).

**Discord alerts — 2026-12-18** (Michael: "lets try to move this to a discord server"; chose webhook, post only, and "stop
texting your friend"). PICK_ALERT_DISCORD_WEBHOOK (.env) gets the view-only stream (new picks only, gone listed with
them) in its FULL version, split at blank lines into <=1,900-char code blocks (`discord_chunks`). Michael's own texts
unchanged. PICK_ALERT_IMESSAGE_REPLY = numbers that get no alert texts but can still text "picks"/"more" (the friend,
once Discord is live: move his number from PICK_ALERT_IMESSAGE_VIEW to it).

**Alert flicker fix — 2026-12-18** (Michael: "some picks keep disappearing then coming back"; 28 of 127 picks in 3 days
left a text and came back; gone reasons mostly fillers "not needed", "pays less", "books moved"). `pick_alert.KEEP`/
`keeps()`: a pick already sent stays while edge >= bar - 1 pt and exchange >= +1% (wide: edge >= 4%, 2+ books); a pick
is reported gone only after missing KEEP["grace_s"] (90 s, `Alerts.miss`); fillers already shown are preferred
(`partners_for(..., prefer)`). Applies to Michael's texts and the view-only/Discord stream.
Same day, placed picks (Michael: "when you place a pick it still show up but then theres no filler pick"): Michael's
own list leaves out picks he placed in the last 36 h (`placed_keys`, matched by player + line + side to `entries` legs),
so the remaining picks get fillers again and placed picks are never reported "gone"; the view-only / Discord stream
still shows every pick (`Alerts.view_cur`). The "Logged ..." text reply points to "picks" for what's left.
Same day, each pick listed once (Michael: "make it so that the same picks only appear once... quickley and makar has been
appearing multiple times"; Makar was in 8 texts because every text re-listed every open pick): pushed texts and Discord
posts list only picks not shown before (`hide` in short_message/message; Michael's set `Alerts._shown()` from saved
lists in the last 36 h, viewers' `A.v["shown"]`); an older pick is named in one line only when it's half of the BEST
entry ("2 = Other O20.5 points (sent earlier)"), plus "+N sent earlier, still open". Numbering still covers every open
pick so "1 2" replies work; "picks" / "more" still show the full list.
Discord connected 2026-12-18 (webhook in .env PICK_ALERT_DISCORD_WEBHOOK; Michael: "you dont need to stop alert for now
but just make sure you dont spam it" - friend still gets texts too). The view-only/Discord stream's "already listed"
set is saved in data/pick_alert_view.json (36 h) so a restart never re-posts picks.
Two Discord channels (same day): PICK_ALERT_DISCORD_WEBHOOK = short version (the "picks" channel),
PICK_ALERT_DISCORD_WEBHOOK_LONG = detailed version; both post at the same moments with the same no-repeat rules.
Friend's number moved to PICK_ALERT_IMESSAGE_REPLY (no alert texts, can still text picks/more).
Discord format, 2026-12-18 (Michael: "for update channel i still need to see other filler options too... make it more
similar to what was sending before... what is the +2 sent earlier, make it clear"): the detailed channel posts the
FULL list every time (as before list-once); fillers are always listed in both channels and texts, up to
`VIEW_FILLERS` (5) in the Discord stream; picks posted earlier appear once more as one-line rows under
"STILL OPEN (posted earlier)" (number, pick, edge) instead of "+N sent earlier". Also fixed: `PLACED_LOOKBACK_S` was
defined below `A = Alerts()`, so the next dashboard restart would have crashed on startup once
data/pick_alert_view.json existed.
Text command "fillers" (or "f"), 2026-12-18 (Michael: "provide a command so i can see filler picks too"):
`Alerts.fillers()` = every current filler-quality pick (standard board, 0%+ edge, exchanges 0%+), best one per
game, up to `FILLER_LIST_N` (8), not numbered. Works for Michael and reply-only numbers; listed in the alert footer.
Singles-only Discord channel, 2026-12-18 (Michael: "create a seperate channel for single only"):
PICK_ALERT_DISCORD_WEBHOOK_SINGLES (.env) gets each new Underdog own-price single once, in full, as soon as it passes
the rule (`Alerts.singles_step`, `singles_message`; doesn't wait for an entry pair). Remembered as "S:<bkey>" in
data/pick_alert_view.json. Singles still appear in the other two channels too.
Same day (Michael: "dont post single in alert anymore just post it in single"): while WEBHOOK_SINGLES is set, the
two alert channels (and view-only / reply-only "picks") leave singles out; Michael's own texts still include them.
Same day (Michael: "give updates to when singles is gone"): the singles channel also posts "SINGLES UPDATE / GONE -
don't place / <pick>: <reason>" for a posted single that drops out (same 90 s grace + KEEP cushion, `gone_why`
reasons; started games dropped quietly), combined with any new singles in one post. Posted singles are kept in
memory only, so singles posted before a restart get no gone update.
Same day (Michael: "even broader for any edge should be sent, as seen from the profit"): singles also alert on Broader
agreement at any edge (Broader itself needs 2%+, 2+ books) from `WIDE_SINGLE_ANY_SINCE`, still ○ / rule 'wide'; kept
while edge >= 1% with 2+ books. Paper basis: 198 singles, kickoff +0.6% (-0..+2), result +8.7%/$1 (-7..+24) - inside
the luck range. Entry picks keep the 5% bar.
Gone reasons show how the books moved, 2026-12-18 (Michael: "when the edge moved or other book moved so theres no
edge... give more info like how the book moved. also research if this leads to the single picks not profitable"):
pick_test's board keeps each line's per-book over chances (`books`, `p_over`); `gone_why` now says e.g. "books moved,
no edge now: edge +4.5% → -1.2% (books 55% → 52%; FD 56→51, DK 55→53, Pin gone)" (`book_moves`, `_edge_line`).
Every gone single in the singles channel is saved to `pick_alert_gone` (bet_test.db: reason, edge/books then and
now, alert time) so "do singles whose edge fades soon after the alert still pay?" can be measured - the pick test
only re-records picks at 0%+, so that question couldn't be answered from older data. Research then (Dec 1-18 paper
singles): books moving against by kickoff didn't predict losses (Broader: moved against +10%/$1, held/for -1.3%,
both inside luck); singles priced with 0-1 books updated in the last 5 min did badly (Broader 14 picks, 2 won vs 5.0
expected) vs 2+ fresh +12.7% - a possible guard, too few picks to act on yet.
Fresh-books guard for singles (send only with 2+ books updated in the last 5 min): offered 2026-12-18, Michael
declined ("that will greatly decrease the volume"). Not built; revisit only if pick_alert_gone data shows fast-fading
singles are the stale-priced ones and he asks.
Gone-single study, 2026-12-18 (Michael: "keep recording and keep testing whether the guard might help... record which
types of pick usually causes the update of book moved no edge"): pick_alerts now also stores n_fresh / n_agree /
spread; posted singles survive restarts (data/pick_alert_singles.json) so every gone single gets logged;
`python -m bot.pick_gone_study` splits singles alerted since GONE_STUDY_SINCE by books-updated-<5-min (the declined
guard), rule, books at the number, edge, exchange, time to start, league, price basis: share that got a
'books moved / edge gone' update, minutes after the alert, and results.
