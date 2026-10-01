# Kalshi ↔ Polymarket Arbitrage Scanner

Starter scaffold. This is **alert-only by default** — it detects and logs
arbitrage opportunities, it does not place any orders. Wire up execution
yourself once you trust the detection logic (see `bot/executor.py` stub).

## Why alert-only first

The biggest way this kind of bot loses money isn't bad pricing — it's
mismatched contracts. Kalshi and Polymarket word their resolution criteria
differently even for "the same" event. If you auto-execute on a false
match, you're not actually hedged and can lose on both legs.

So step 1 is: watch real prices, watch your hand-curated event mapping,
and confirm the detected "arbs" are actually real and would have been
fillable — before any money moves.

## Structure

```
bot/
  config.py          # API keys, thresholds, fee constants (edit this)
  db.py               # SQLite schema + helpers
  kalshi_client.py     # Kalshi market data (REST)
  polymarket_client.py # Polymarket CLOB market data (REST)
  event_mapping.py     # YOU maintain this — manual Kalshi<->Polymarket pairs
  arb_scanner.py        # Core EV/arb math
  executor.py           # Stub — not implemented, see warnings inside
  main.py                # Polling loop entrypoint
data/
  arb_bot.db            # SQLite DB (created on first run)
logs/
  arb_bot.log
```

## Setup

```bash
pip install -r requirements.txt --break-system-packages
```

Get API credentials:
- Kalshi: https://kalshi.com (Account -> API Keys). Read-only market data
  does not strictly require auth for public markets, but you'll want a key
  for anything beyond basic polling, and definitely for order placement later.
- Polymarket: CLOB API is public for reading order books
  (https://docs.polymarket.com). Trading requires a Polygon wallet and
  signing setup, which is intentionally NOT included here yet.

Edit `bot/config.py` with your keys and risk thresholds.

Edit `bot/event_mapping.py` — this is the manually curated list of which
Kalshi ticker corresponds to which Polymarket condition_id. Do NOT
automate this matching step until you have a lot of confidence in it;
false matches are the main tail risk.

## Run

```bash
python -m bot.main
```

This polls both platforms, computes combined YES+NO cost for each mapped
pair, and logs to `data/arb_bot.db` whenever the combined cost (including
fees) is under $1.00 by more than your configured threshold. No orders
are ever sent by this scaffold.

## Next steps (in order)

1. Run this for a while. Look at `data/arb_bot.db` — how often do real
   opportunities appear, how big are they, how long do they last?
2. Add slippage modeling — the "cost" fields here use best bid/ask, but
   size at that price is often thin.
3. Build a paper-trading layer that simulates fills.
4. Only after that, implement `executor.py` with strict per-market and
   daily loss caps.
