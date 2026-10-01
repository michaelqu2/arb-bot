"""
YOU maintain this file by hand. Each entry pairs one Kalshi market with
one Polymarket market that you have personally verified resolve on the
same underlying event, with the same cutoff time and the same resolution
source.

Do not auto-generate this list from title similarity — that's exactly
the failure mode that creates fake "arbitrage" between contracts that
aren't actually equivalent.

polymarket_yes_token_id / polymarket_no_token_id come from calling
polymarket_client.get_market(condition_id) and reading the `tokens` field.
"""

EVENT_MAPPINGS = [
    # Example entry — replace with real, verified pairs before running.
    # {
    #     "pair_name": "fed-rate-decision-march-2027",
    #     "kalshi_ticker": "FED-27MAR-T4.50",
    #     "polymarket_condition_id": "0xabc123...",
    #     "polymarket_yes_token_id": "1234567890",
    #     "polymarket_no_token_id": "0987654321",
    #     "notes": "Verify: same meeting date, same rate threshold, same "
    #              "resolution source (FOMC statement) on both platforms.",
    # },
]
