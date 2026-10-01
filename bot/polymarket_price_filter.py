"""
The real fix behind "only fetch Polymarket prices for markets that could
plausibly match something on Kalshi/sharp data" (Michael, 2026-09-21:
"lets fix this completely", following up on the Polymarket rate-limit
investigation earlier the same session). bot/polymarket_client.py's
_bbo() is one HTTP call per market with no batch alternative (confirmed
by inspecting the installed SDK's own type stubs directly) - the actual
fix isn't pacing or caching that volume more cleverly, it's never asking
for a price this codebase was never going to use in the first place.

Generic, sport/family-agnostic join plumbing (identical status to
bot/ev_matcher.match_against_sharp() - shared because it's a mechanical
pattern, not a market-family rule, so sharing it doesn't cross CLAUDE.md's
line about keeping each family's own decode logic independent).

TWO-PHASE fetch:
  1. Normalize every candidate Polymarket entry WITHOUT its price (bbo={})
     - cheap, pure computation, no network call. Every normalize_polymarket_*
       function in this codebase already derives team/line/date/match_key
       from event+market+description metadata alone; bbo is only read at
       the very end for the actual ask/bid. This phase's ONLY job is
       discovering each market's real identity (its match_key) for free.
  2. Fetch bbo() ONLY for the entries whose match_key is actually wanted -
     the union of (a) this SAME cycle's own Kalshi match_keys (always
     useful - an arb pair needs both legs, and a sharp record with no
     venue counterpart on EITHER Kalshi or Polymarket is unusable to
     +EV too) and (b) an optional extra set the caller supplies (+EV's
     sharp-consensus match_keys, letting a Polymarket-only opportunity
     with no Kalshi counterpart survive - see bot/ev_registry.py's
     wrapper functions, which fetch sharp data FIRST specifically so
     they can pass this in).
  3. Re-normalize the retained entries WITH their now-fetched bbo attached
     to produce the final, real records.

A market whose match_key was never wanted is simply never priced or
returned at all - not an error, not logged as a reject (mirrors bot/
ev_matcher.match_against_sharp()'s own "no sharp coverage is silently
skipped, not an error" precedent for the identical kind of gap).
"""

from __future__ import annotations

from . import polymarket_client


def filter_and_price(entries: list[dict], normalize_fn, kalshi_records: list,
                     relevant_match_keys: set | None = None,
                     market_key: str = "market") -> tuple:
    """
    entries: raw Polymarket {"event", <market_key>, "bbo"} dicts, already
        fetched with fetch_prices=False (metadata only, bbo == {} on every
        entry going in).
    normalize_fn: the sport/family's own normalize_polymarket_*() function
        - takes ONE entry, returns (record_or_None, reject_or_None).
    kalshi_records: this SAME cycle's already-ingested Kalshi records for
        this family (their own .match_key values are always kept).
    relevant_match_keys: an OPTIONAL extra set of match_keys to also keep
        even without a Kalshi counterpart (+EV's sharp-consensus keys).
    market_key: the dict key holding the market object - "market" for
        every family EXCEPT the moneyline/game family, which (for
        historical reasons - see e.g. bot/cfb_ingest.normalize_polymarket_
        game()) uses "moneyline" instead.

    Returns (records, rejects) in the exact same shape ingest_*() already
    returns - a drop-in replacement for "normalize every raw entry",
    just with an extra pricing-avoidance step in the middle.
    """
    wanted = {r.match_key for r in kalshi_records} | (relevant_match_keys or set())

    prelim = []
    rejects = []
    for entry in entries:
        record, reject = normalize_fn(entry)
        if record is None:
            rejects.append(reject)
        else:
            prelim.append((entry, record))

    to_price = [(entry, record) for entry, record in prelim
               if record.match_key in wanted]
    slugs = [entry[market_key]["slug"] for entry, _ in to_price]
    client = polymarket_client._require_client()
    bbo_by_slug = polymarket_client.fetch_bbo_batch(client, slugs)

    out = []
    for entry, _ in to_price:
        slug = entry[market_key]["slug"]
        priced_entry = dict(entry)
        priced_entry["bbo"] = bbo_by_slug.get(slug, {})
        record, reject = normalize_fn(priced_entry)
        if record is not None:
            out.append(record)
        else:
            rejects.append(reject)

    return out, rejects
