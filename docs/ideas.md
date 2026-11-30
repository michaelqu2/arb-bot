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
