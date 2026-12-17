# Underdog: everything recorded, working and being tested

Snapshot: 2026-12-16 evening. Numbers come from the live databases on this Mac.

## Words used below

- **Entry pick:** a pick from Underdog's standard board. It pays a fixed 1.87x per pick, so a 2-pick entry pays 3.5x.
  Some picks pay more (boosted) or less (reduced).
- **Single:** a pick from Underdog's own-price lines. It's one pick at its own price, e.g. 2.02x.
- **Edge (shown):** how much better the sportsbooks' chance is than what the payout needs, at the moment the pick is seen.
- **Kickoff edge:** the same comparison, using the sportsbooks' price right before the game starts. This is the most
  honest test, because books are most accurate at kickoff and it doesn't depend on luck.
- **Result:** what the pick actually paid per $1. It swings a lot with luck, so it needs hundreds of picks.
- **Bar:** the minimum edge required: 2% with 3+ books at the exact number, 4% with 1-2 books, 5% when estimated from a
  nearby number.
- **Exchange agrees:** Kalshi or Polymarket prices the same pick at least 2% above break-even.
- **Range (a to b):** the 95% range by game. If the whole range is above 0, it's very unlikely to be luck.

## 1. What is recording (all automatic, on this Mac)

| # | Recorder | What it records | How often | Where |
|---|---|---|---|---|
| 1 | Underdog board reader (`bot/pickem_board.py`) | Underdog's standard board and its own-price board, both public, no login | every ~10 s | in memory, feeds everything below |
| 2 | Sportsbook prices (`bot/owls_*`, `bot/entry.py`) | FanDuel, DraftKings, Caesars, BetMGM, Novig, Pinnacle props at every number they list | every ~1-3 min (props), faster near games | in memory |
| 3 | Exchange prices (`bot/kalshi_live_books.py`, `bot/pm_live_books.py`) | Kalshi and Polymarket live order books for player props | live stream | in memory |
| 4 | **Pick test** (`bot/pick_test.py`) | every pick at 0%+ edge, again whenever its edge class changes, its kickoff price, and its result | each scan + every Underdog board change | `data/bet_test.db`, table `picks` (24,055 rows since Dec 1; 13,555 entry picks + 5,608 singles) |
| 5 | **Pick'em lab** (`bot/pickem_lab.py`) | EVERY Underdog line, +EV or not: each book's number and chance when first seen and in the last 30 min, then the real stat | each scan | `data/arb_bot.db`, table `pk_lab` (69,470 Underdog lines) |
| 6 | **Alerts** (`bot/pick_alert.py`) | every alert sent, with the exact picks shown; fillers; each numbered list | when the rule fires | `pick_alerts` (125), `pick_alert_partners` (83), `pick_alert_msgs` (134) |
| 7 | **Your entries** (`bot/text_replies.py`, `bot/entry.py`) | entries you log by text ("1 2", "used 4"), graded from box scores | when you reply | `entries` table (12 since Dec 4) |
| 8 | Exchange-moves-first (`bot/follow_rec.py`) | when Kalshi/Polymarket move 3+ points but Underdog hasn't: does Underdog follow? | each scan | `follows` (102 moves, all apps) |
| 9 | Underdog account sync (`bot/underdog_sync.py`) | your real Underdog entries and results | only after you run **Sync Underdog.command** (login lasts 10 min) | `ud_entries` (125) |
| 10 | Kickoff lines for your real entries (`bot/underdog_lines.py`, `bot/pinnacle_props.py`) | Underdog's and Pinnacle's line just before each of your legs starts | every 30 s, every 60 s in the last 15 min | `ud_line_snaps` (691), `ud_leg_clv` (249) |
| 11 | Proof log (`bot/underdog_proof.py`) | tamper-proof record of each entry: placed + settled, hash-chained | when entries sync | `ud_proof_log` (31 records); check with `tools/verify_underdog_proof.py` |

**Not recordable:** Underdog's in-game (live) lines. They only show for logged-in accounts, not on the public board.
Logging the bot in as you was ruled out (account risk).

## 2. What is working

### A. The alert rule: Underdog + clears its bar + exchange agrees + no long shots

| Group | Picks | Games | Kickoff edge | Result | Won vs said |
|---|---|---|---|---|---|
| Entry picks (all history, paper) | 450 | 168 | **+2.2% (+1.6 to +2.9)** | +3.8% (-4.9 to +12.5) | 54% vs 55% |
| Singles (all history, paper) | 63 | 41 | **+3.0% (+1.4 to +4.6)** | +35.5% (+15.5 to +55.5) | 75% vs 60% |
| Entry picks actually alerted | 107 | - | **+2.8%** (69 with a kickoff price) | - | 38 of 69 vs 37.1 |
| Singles actually alerted | 17 | - | +1.7% (10 with a kickoff price) | - | 4 of 6 vs 3.8 |
| Fillers actually used | 45 | - | +1.1% (37) | - | 14 of 23 vs 12.3 |

- **About 29 entry picks and 4 singles a day pass the rule** (paper, all hours). Alerts are fewer, because an alert
  also needs 10+ min before the start, the pick up 30+ s, and a partner from another game.
- **An entry of two +2.2% picks is about +5%**, since the edges multiply.
- The singles' +35% result is mostly luck. Use the +3% kickoff edge as the realistic number.

### B. Other filters that also hold up at kickoff (entry picks)

| Filter | Picks/day | Kickoff edge |
|---|---|---|
| Broader agreement + exchange | 29 | +2.1% (+1.4 to +2.7) |
| Broader agreement (2+ books, plus an exchange, DraftKings, or tight books) | 50 | +1.6% (+1.0 to +2.2) |
| 3+ books at the number, 2%+ | 50 | +1.3% (+0.7 to +2.0) |

From the category lab (all apps, 14 days):

| Category | Kickoff edge |
|---|---|
| FanDuel and DraftKings both 2%+ | +2.1% |
| Unders, 3+ books, 1%+ | +1.6% |
| An exchange says 2%+ | +1.1% |
| NHL, 4+ books | +0.9% |
| Shots props | +0.4% |

### C. Rules of thumb confirmed by the data

1. **An exchange agreeing is the single best signal.** Without it, singles are -2.1% at kickoff; with it, +3.0%.
2. **More books at the exact number = more trustworthy.** Priced by 1-2 books: -2.6% at kickoff. 3+ books: about even,
   and positive once the edge clears 2%.
3. **Long shots lose** (payout x2.2+): entries -1.9%, singles won 30% vs 35% said.
4. **Things that don't work:**
   - lines estimated from a nearby number (-5.3%)
   - yards props (-5.8%) and NFL props in general (-3.5%)
   - overs (-3.0%; unders are better)
   - picks seen 6+ hours before the game (-2.3%)
   - lines where the same player has several stats pointing the same way
5. **The shown edge is always bigger than the real one.** Shown +4.2% becomes about +2.2% at kickoff on the alert rule;
   roughly half survives.

## 3. Real money so far

- **Your logged entries:** 5 settled, $50 staked, **+$6.95** (the books expected +$9.23).
  - Won: Ace Bailey + Gui Santos entry; Bunting U1.5 SOG single.
  - Lost: Wolf/Giddey, Johnston/Boldy, Khusnutdinov/Nemec.
  - Pending: Keaton Mitchell/Poeltl (Dec 13), Harper/Guentzel (Dec 15), and today's
    Tippett/Hayes, Hayes/Gui Santos, Robinson/Fears, and the Cairo Santos single.
- **Underdog account (synced Dec 16 17:44):** 15 settled, 5 active.
- **The fake-entry bug** (texts replayed after the Mac slept) was fixed Dec 16. Its 6 fake entries were deleted.

## 4. What is being tested right now

| Test | Since | What it asks | Status |
|---|---|---|---|
| **Alert rule, real money** | Dec 12 | does the paper edge survive real placing? | +2.8% kickoff on 69 entry picks; you're up $6.95 on 5 bets |
| **Wider singles rule (○)** | Dec 14 | singles without the exchange check (exchange at 0%+, or 5%+ edge with DraftKings agreeing) | lower confidence; back-tested on only ~17 picks; 4 alerted, none graded yet |
| **Fillers** | Dec 13 | near-break-even picks used only to complete an entry (exchange 0%+) | +1.1% kickoff; 14 of 23 won vs 12.3 expected |
| **Category lab** (`bot/pick_categories.py`) | Dec 14 | ~70 ways of grouping picks: which groups beat kickoff? | "Exchange 2%+", "FanDuel and DraftKings both 2%+", "Broader", "Unders 3+ books" usable; most others not |
| **Registered filters** (`bot/pick_accuracy.py`) | Dec 4-14 | NHL 4+ books (Dec 7); Sleeper/apps2/rose/stack/lean (Dec 14) | judged only on picks after their start dates |
| **Moved-line kickoff estimate** | Dec 14 | when the books move to a different number before kickoff, estimate the price at your number | said 59.4%, won 55.9% (603 picks): runs high, use with care |
| **Exchange-moves-first** | Dec 13 | when Kalshi/Polymarket move 3+ points, does Underdog follow? | **No**: 0 of 30 moved the line within 15 min; Underdog isn't reacting to exchanges |
| **Underdog in-game** | - | - | **not possible**: live lines need a login |

## 5. How to use it day to day

**Text replies** (to your own number):

| Reply | What it does |
|---|---|
| `1 2` | log picks 1 and 2 from the latest alert as an entry |
| `4` or `used 4` | log a single |
| `$20` / `x6` | add to a reply to set the stake / payout |
| `picks` | the current list |
| `more` | the full version of the last text |
| `undo` | remove the last logged entry |
| `sync` | what's logged today |
| `help` | list the commands |

**Reading an alert:**
- `3 ○ Santos O1.5 FG Made` then `5:20p · 2.02x · +12%`
- **○** means lower confidence (the wider singles rule).
- `New: 3, 4` lists picks you haven't seen before.
- `BEST 1+2` is the best 2-pick entry. Fillers are only for pairing.

**Dashboard pages** (http://127.0.0.1:8765):

| Page | What's there |
|---|---|
| `/pickem` | the board, with the same rule as the alerts |
| `/pickem/alerts` | every alert, whether it was still there after 1 min, kickoff edge, result, placed or not |
| `/pickem/results` | paper P&L by filter, calibration, singles vs entries |
| `/questions` | the category lab and other open questions |
| `#underdog` (tracker) | your real Underdog entries since Nov 26, with closing-line value |

**After placing on Underdog:** double-click **Sync Underdog.command** before the games start. It logs in for 10 minutes and
pulls your entries, so their kickoff lines get recorded.

**Keep the Mac plugged in and awake:** nothing records while it sleeps. On Dec 16 the battery died 05:25-09:02.

## 6. What to watch next

1. **~100 settled alerted picks** (about a week): if the kickoff edge is still +2% or better, consider raising the stake
   above $10.
2. **The wider singles (○):** after ~30 graded, keep them or switch them off.
3. **Fillers:** if they stay at or above break-even, they keep making more entries possible.
4. **The category lab's "usable" groups:** if "FanDuel and DraftKings both 2%+" or "Unders, 3+ books" hold for another
   week, they could widen the alert rule and give more picks a day.
5. **Real results vs. books' expectation:** with 5 settled bets, luck dominates. Expect 100+ before real P&L means much.

## 7. Full stats by rule (Dec 1-16, paper, each pick counted once at the first moment it passed; no long shots)

How to read it:
- **Kickoff:** the books' edge right before the start, with its 95% range.
- **Won vs said:** real wins vs the books' chance when the pick was shown.
- **vs kickoff:** real wins vs the books' kickoff chance (only picks that have one).
- **Result:** paid per $1, with its range.
- **Paper $10:** $10 on every pick, compared with what the shown edge expected. Entry picks are scored at their per-pick
  share of the 3.5x payout.

### Entry picks
| Rule | Picks | Games | /day | Shown | Kickoff | Won vs said | vs kickoff | Result | Paper $10 vs expected |
|---|---|---|---|---|---|---|---|---|---|
| Every pick 0%+ | 6554 | 304 | 416 | +3.0% | -1.7% (-2.0..-1.4) | 2869 vs 2939 | 1715 vs 1707 | -0.3% | -$149 vs +$1173 |
| Clears its bar | 2353 | 282 | 150 | +6.7% | -0.4% (-0.9..+0.2) | 1037 vs 1095 | 606 vs 610 | -0.1% | -$16 vs +$1064 |
| 3+ books, 2%+ | 778 | 206 | 50 | +3.7% | +1.3% (+0.7..+2.0) | 377 vs 385 | 275 vs 278 | +1.5% | +$109 vs +$267 |
| Broader | 781 | 211 | 50 | +3.9% | +1.6% (+1.0..+2.2) | 375 vs 389 | 271 vs 276 | +0.3% | +$25 vs +$280 |
| Broader + exchange | 458 | 174 | 29 | +4.0% | +2.1% (+1.4..+2.7) | 233 vs 234 | 170 vs 167 | +3.6% | +$154 vs +$170 |
| **Bar + exchange (alert rule)** | 450 | 168 | 29 | +4.2% | **+2.2% (+1.6..+2.9)** | 229 vs 229 | 164 vs 163 | +4.1% | +$171 vs +$175 |
| Filler (0%+, exch 0%+) | 1121 | 232 | 71 | +0.8% | +0.0% (-0.4..+0.4) | 578 vs 547 | 422 vs 391 | +6.5% | +$662 vs +$86 |
| Long shots (x2.2+), bar | 102 | 77 | 7 | +7.2% | -1.9% | 26 vs 27 | 18 vs 13 | -3.2% | -$25 vs +$57 |

### Singles
| Rule | Picks | Games | /day | Shown | Kickoff | Won vs said | vs kickoff | Result | Paper $10 vs expected |
|---|---|---|---|---|---|---|---|---|---|
| Every pick 0%+ | 1292 | 228 | 84 | +1.9% | -3.5% (-4.0..-2.9) | 686 vs 708 | 363 vs 358 | -2.7% | -$314 vs +$76 |
| Clears its bar | 284 | 127 | 19 | +6.0% | -2.1% (-3.4..-0.7) | 152 vs 143 | 79 vs 73 | +11.0% | +$276 vs +$95 |
| 3+ books, 2%+ | 125 | 75 | 8 | +4.7% | -0.1% (-1.6..+1.3) | 68 vs 62 | 36 vs 35 | +15.8% | +$174 vs +$51 |
| Broader | 137 | 88 | 9 | +4.8% | +0.5% (-0.9..+1.8) | 75 vs 68 | 43 vs 39 | +16.0% | +$192 vs +$57 |
| Broader + exchange | 64 | 42 | 4 | +5.4% | +1.9% (+0.3..+3.5) | 45 vs 37 | 22 vs 20 | +29.2% | +$181 vs +$34 |
| **Bar + exchange (alert rule)** | 63 | 41 | 4 | +5.7% | **+3.0% (+1.4..+4.6)** | 45 vs 36 | 21 vs 19 | +33.1% | +$202 vs +$35 |
| Wider rule (○) only | 35 | 31 | 2 | +6.5% | +1.4% (-1.1..+4.0) | 14 vs 15 | 8 vs 10 | -2.4% | -$7 vs +$18 |
| Long shots (x2.2+), bar | 734 | 186 | 49 | +8.7% | +0.7% | 195 vs 228 | 78 vs 84 | -8.6% | -$557 vs +$567 |
