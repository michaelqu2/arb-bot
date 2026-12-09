# Ideas to build later

## Sharp moved, do the other books follow? (Michael, 2026-11-30)
When a sharp book's line moves, recreational books usually follow. When they DON'T follow, the sharp
move may not be accurate (stale, a limit bet, a mistake) - so a sharp book disagreeing with everyone
else can be a warning instead of an edge. Build:
- For each prop / game line, detect a sharp move (Pinnacle price or number changes by a step).
- Measure, per other book: followed or not, how fast, how far (5 / 15 / 30 / 60 min), and whether
  Pinnacle itself moved back.
- Score what really happened: sharp moves the market followed vs. ones it ignored.
- Use it: an edge backed by a sharp move nobody followed counts less (or is hidden); a move that is
  being followed right now is the moment a slow app (Underdog, Sleeper, Pick6) is most wrong.
Data already on hand: data/owls_hist/ (every recorded price per book, last 24 h before each game,
with results - tools/fetch_prop_history.py) and the pick'em lab (pk_lab table) going forward.
Pick'em angle: a sharp book alone at another number than the rest may be exactly this case.

## Hide props whose Underdog line already moved toward the pick (saved 2026-12-08, probably not)
Re-entering a prop after Underdog moved its line/payout our way is the loudest "chasing" signal in the Oct 2026 Champions
case study (Kyren Williams under 17.05 -> 16.55 -> 16.25). We record every Underdog line/payout over time, so the page could
hide or mark such picks. Cost: some of them are still real edges. Before building, measure how many daily picks it removes
and their edge at the start. Michael (2026-12-08): "save the idea but probably not".
Also dropped the same day: a "last 30 minutes" test/tag. Late picks showed less visible movement (40% vs ~75%, n=30), but only
~4 qualify a day, so it isn't practical even if real.
