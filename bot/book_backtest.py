"""
Book-reliability backtest: for each (bookmaker, market type), checks how
well-CALIBRATED that book's price was against what actually happened,
across a set of completed games — instead of just assuming one book is
"the sharp line". Michael's own verdict from experience running
PickTheOdds (2026-09-13): Pinnacle alone isn't reliable enough as a sole
reference, and different books are probably sharper for different market
types (e.g. a book might be sharp on moneyline but soft on player props).
This module exists to test that empirically per market type rather than
guess — the same "verify, don't assume" discipline CLAUDE.md's core-risk
section holds every other piece of matching logic in this project to.

Method: bucket each (book, market type)'s pre-game de-vigged probability
predictions and compare against the REALIZED frequency of that outcome
across every game landing in that bucket; score the gap with a Brier
score (mean squared error between predicted probability and the 0/1
outcome — lower is better-calibrated, i.e. sharper). This is the standard
closing-line-value/calibration method bettors already use to validate a
line source, not a metric invented for this repo.

A LOW sample size right now is expected, not a bug: this project only
just started polling, and bot/sharp_odds_client.py confirmed live that
this tier's per-bookmaker historical odds only go back a short window —
see that module's docstring. Treat any ranking from a small `n` as
illustrative, not conclusive; rerun as more completed games accumulate.
"""

from __future__ import annotations

from dataclasses import dataclass

from bot.devig import devig_market


@dataclass
class Prediction:
    book: str
    market: str  # "moneyline" | "spread" | "total"
    fair_prob: float  # this book's de-vigged probability that outcome happened
    outcome: bool  # did it actually happen
    event_id: str


def _game_points(event: dict) -> tuple[float, float] | None:
    results = (event.get("results") or {}).get("game") or {}
    home = (results.get("home") or {}).get("points")
    away = (results.get("away") or {}).get("points")
    if home is None or away is None:
        return None
    return home, away


def moneyline_predictions(event: dict, book: str) -> list[Prediction]:
    pts = _game_points(event)
    if pts is None:
        return []
    home_pts, away_pts = pts
    if home_pts == away_pts:
        return []  # a tie - moneyline push, excluded rather than guessed

    odds = event.get("odds", {})
    home_o = odds.get("points-home-game-ml-home")
    away_o = odds.get("points-away-game-ml-away")
    if not home_o or not away_o:
        return []
    home_book = (home_o.get("byBookmaker") or {}).get(book)
    away_book = (away_o.get("byBookmaker") or {}).get(book)
    if not home_book or not away_book:
        return []

    fair = devig_market({"home": home_book.get("odds"), "away": away_book.get("odds")})
    if fair is None:
        return []

    home_won = home_pts > away_pts
    return [
        Prediction(book, "moneyline", fair["home"], home_won, event["eventID"]),
        Prediction(book, "moneyline", fair["away"], not home_won, event["eventID"]),
    ]


def spread_predictions(event: dict, book: str) -> list[Prediction]:
    pts = _game_points(event)
    if pts is None:
        return []
    home_pts, away_pts = pts

    odds = event.get("odds", {})
    home_o = odds.get("points-home-game-sp-home")
    away_o = odds.get("points-away-game-sp-away")
    if not home_o or not away_o:
        return []
    home_book = (home_o.get("byBookmaker") or {}).get(book)
    away_book = (away_o.get("byBookmaker") or {}).get(book)
    if not home_book or not away_book:
        return []
    try:
        home_line = float(home_o["bookSpread"])
        away_line = float(away_o["bookSpread"])
    except (KeyError, TypeError, ValueError):
        return []

    fair = devig_market({"home": home_book.get("odds"), "away": away_book.get("odds")})
    if fair is None:
        return []

    # Each side scored independently against ITS OWN line rather than
    # assuming the two lines are exact mirror images - a push on either
    # side excludes that whole game rather than guessing a direction.
    home_margin = (home_pts - away_pts) + home_line
    away_margin = (away_pts - home_pts) + away_line
    if home_margin == 0 or away_margin == 0:
        return []

    return [
        Prediction(book, "spread", fair["home"], home_margin > 0, event["eventID"]),
        Prediction(book, "spread", fair["away"], away_margin > 0, event["eventID"]),
    ]


def total_predictions(event: dict, book: str) -> list[Prediction]:
    pts = _game_points(event)
    if pts is None:
        return []
    home_pts, away_pts = pts
    combined = home_pts + away_pts

    odds = event.get("odds", {})
    over_o = odds.get("points-all-game-ou-over")
    under_o = odds.get("points-all-game-ou-under")
    if not over_o or not under_o:
        return []
    over_book = (over_o.get("byBookmaker") or {}).get(book)
    under_book = (under_o.get("byBookmaker") or {}).get(book)
    if not over_book or not under_book:
        return []
    try:
        line = float(over_o["bookOverUnder"])
    except (KeyError, TypeError, ValueError):
        return []
    if combined == line:
        return []  # push, excluded

    fair = devig_market({"over": over_book.get("odds"), "under": under_book.get("odds")})
    if fair is None:
        return []

    over_hit = combined > line
    return [
        Prediction(book, "total", fair["over"], over_hit, event["eventID"]),
        Prediction(book, "total", fair["under"], not over_hit, event["eventID"]),
    ]


_PREDICTORS = {
    "moneyline": moneyline_predictions,
    "spread": spread_predictions,
    "total": total_predictions,
}


def collect_predictions(events, books, markets=("moneyline", "spread", "total")) -> list[Prediction]:
    """
    Run every (book, market) predictor over every COMPLETED event in
    `events`. Events not marked completed are silently skipped (no
    result to score against yet), not an error.
    """
    preds: list[Prediction] = []
    for event in events:
        if not event.get("status", {}).get("completed"):
            continue
        for book in books:
            for market in markets:
                preds.extend(_PREDICTORS[market](event, book))
    return preds


def brier_score(preds: list[Prediction]) -> float | None:
    """
    Mean squared error between each prediction's fair_prob and the
    realized 0/1 outcome. Lower = better calibrated = sharper for this
    slice. None (not 0.0 - that would look like a perfect score) when
    there's nothing to score.
    """
    if not preds:
        return None
    total = sum((p.fair_prob - (1.0 if p.outcome else 0.0)) ** 2 for p in preds)
    return total / len(preds)


def summarize(preds: list[Prediction]) -> dict[tuple[str, str], dict]:
    """
    {(book, market): {"n": int, "brier": float}} for every (book, market)
    pair actually present — the shape bot/book_backtest.py's CLI ranks
    and prints.
    """
    groups: dict[tuple[str, str], list[Prediction]] = {}
    for p in preds:
        groups.setdefault((p.book, p.market), []).append(p)
    return {
        key: {"n": len(group), "brier": brier_score(group)}
        for key, group in groups.items()
    }


def filter_competitive(preds: list[Prediction], band: float = 0.15) -> list[Prediction]:
    """
    Keep only predictions where the book's OWN pre-game fair_prob was
    within `band` of a coin flip (default: 0.35-0.65). A first real run of
    this backtest (317 games, mostly CFB) was dominated by lopsided P5-vs-
    FCS blowouts — those are "easy" to score well on (any heuristic that
    just picks the obvious favorite gets a good Brier score there too), so
    a ranking built from mostly-blowout games measures "did this book spot
    an obvious mismatch," not calibration skill on genuinely uncertain
    games, which is where a "sharp" book actually earns that label.

    Filters on the PREDICTION's own fair_prob, never the actual final
    score margin — using the outcome to decide which predictions to keep
    would be look-ahead bias (the whole point is to score predictions
    made before the outcome was known).
    """
    return [p for p in preds if (0.5 - band) <= p.fair_prob <= (0.5 + band)]


def _main():
    import datetime as dt

    from bot import sharp_ingest, sharp_odds_client as sgo

    now = dt.datetime.now(dt.timezone.utc)
    starts_after = (now - dt.timedelta(days=21)).strftime("%Y-%m-%dT%H:%M:%SZ")
    starts_before = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    all_events = []
    for sport in ("nfl", "cfb"):
        events = sgo.list_completed_events(sport, starts_after, starts_before)
        print(f"{sport}: {len(events)} completed events with odds since {starts_after}")
        all_events.extend(events)

    # Switched from sgo.FREE_TIER_BOOKS to the real SHARP_BOOKS 2026-09-19
    # (Michael: "experiment a lot with how sharp book should be used...
    # how accurate are these") - now that Pro-tier access makes this the
    # actually-relevant comparison (the free-tier retail books this used
    # to rank were never the ones the project actually trades against -
    # see bot/sharp_ingest.py's SHARP_BOOKS and MONEYLINE_BOOK_WEIGHTS,
    # the latter empirically derived from exactly this backtest).
    preds = collect_predictions(all_events, sharp_ingest.SHARP_BOOKS)

    def _print_ranking(title, scored_preds):
        summary = summarize(scored_preds)
        print(f"\n--- {title} ---")
        print(f"{'book':<12} {'market':<10} {'n':>6} {'brier':>8}")
        for (book, market), stats in sorted(
            summary.items(),
            key=lambda kv: (kv[0][1], kv[1]["brier"] if kv[1]["brier"] is not None else 1.0)
        ):
            brier = stats["brier"]
            brier_s = f"{brier:.4f}" if brier is not None else "n/a"
            print(f"{book:<12} {market:<10} {stats['n']:>6} {brier_s:>8}")

    _print_ranking("ALL games", preds)
    _print_ranking(
        "COMPETITIVE games only (pre-game fair_prob within 0.35-0.65) - "
        "the ranking that actually reflects calibration skill, not just "
        "'picked the obvious blowout favorite correctly'",
        filter_competitive(preds),
    )

    print()
    print("Lower brier = better calibrated for that market type. Small n is")
    print("expected this early in the season - treat as illustrative, not final.")


if __name__ == "__main__":
    _main()
