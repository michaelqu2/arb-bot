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
