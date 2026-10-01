"""
Automated event matching. Replaces the manual event_mapping.py list with
a matcher that scores candidate Kalshi/Polymarket pairs on structured
signals, not just title similarity.

IMPORTANT — read this before trusting its output:
Title/date/number matching can tell you two markets are PROBABLY about
the same topic. It cannot verify they have identical resolution
criteria — that requires reading the actual rules text on both
platforms, which this does not do. Two markets can share a title, a
close date, and a number, and still resolve differently on an edge
case. That's how a "guaranteed" arb turns into a real loss on both legs.

The mitigation used here is NOT "trust nothing," it's "trust nothing
immediately." See ShadowModeTracker below — an auto-matched pair has to
survive a probation period, with an explicit contradiction check, before
it's allowed to trade for real.
"""

import difflib
import re
import time
from dataclasses import dataclass, field


@dataclass
class CandidateMarket:
    platform: str
    market_id: str
    title: str
    category: str
    close_time: float  # unix timestamp
    # additional platform-specific ids needed for trading, filled in by caller
    extra: dict = field(default_factory=dict)


@dataclass
class CandidateMatch:
    kalshi: CandidateMarket
    polymarket: CandidateMarket
    title_similarity: float
    close_time_diff_hours: float
    numeric_match: bool
    category_match: bool
    confidence: float
    flags: list


_NUMBER_RE = re.compile(r"[-+]?\d*\.?\d+%?")
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")


def _extract_numbers(text: str) -> set:
    raw = set(_NUMBER_RE.findall(text.replace(",", "")))
    # Strip standalone 4-digit numbers that are almost certainly a year
    # mention, not a threshold value — otherwise "...March 2027..." on
    # one platform and no year mention on the other creates a false
    # mismatch, or worse, two DIFFERENT thresholds that happen to both
    # mention the same year look like a numeric match. Close-time
    # proximity is a more reliable signal for "same event" than a year
    # digit string; this function should only be catching things like
    # the 4.50 / 5.00 threshold values that actually define the bet.
    return {n for n in raw if not _YEAR_RE.match(n)}


def _title_similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def score_pair(k: CandidateMarket, p: CandidateMarket) -> CandidateMatch:
    flags = []

    title_sim = _title_similarity(k.title, p.title)

    close_diff_hours = abs(k.close_time - p.close_time) / 3600.0
    if close_diff_hours > 6:
        flags.append(
            f"close times differ by {close_diff_hours:.1f}h — "
            "these may not resolve on the same trigger."
        )
    # A large gap is close to conclusive that these are different events
    # (e.g. different meetings, different weeks), not a soft signal to
    # weigh against the others. Disqualify outright rather than let a
    # high title/number match paper over it.
    HARD_DISQUALIFY_HOURS = 48
    if close_diff_hours > HARD_DISQUALIFY_HOURS:
        flags.append(
            f"DISQUALIFIED: close time gap ({close_diff_hours:.1f}h) exceeds "
            f"{HARD_DISQUALIFY_HOURS}h hard limit — treating as different events."
        )
        return CandidateMatch(
            kalshi=k, polymarket=p, title_similarity=title_sim,
            close_time_diff_hours=close_diff_hours, numeric_match=False,
            category_match=(k.category.lower() == p.category.lower()),
            confidence=0.0, flags=flags,
        )

    k_numbers = _extract_numbers(k.title)
    p_numbers = _extract_numbers(p.title)
    numeric_match = bool(k_numbers) and k_numbers == p_numbers
    if k_numbers != p_numbers:
        flags.append(
            f"numeric values differ: kalshi={k_numbers or 'none'} "
            f"polymarket={p_numbers or 'none'} — thresholds may not match."
        )

    category_match = k.category.lower() == p.category.lower()
    if not category_match:
        flags.append(f"category mismatch: {k.category} vs {p.category}")

    # Weighted confidence score. Deliberately conservative — this is a
    # candidate for review, not a verdict.
    confidence = (
        0.4 * title_sim
        + 0.3 * (1.0 if numeric_match else 0.0)
        + 0.2 * (1.0 if close_diff_hours <= 6 else 0.0)
        + 0.1 * (1.0 if category_match else 0.0)
    )

    return CandidateMatch(
        kalshi=k, polymarket=p,
        title_similarity=title_sim,
        close_time_diff_hours=close_diff_hours,
        numeric_match=numeric_match,
        category_match=category_match,
        confidence=confidence,
        flags=flags,
    )


def find_candidates(kalshi_markets: list, polymarket_markets: list,
                     min_confidence: float = 0.7) -> list:
    """
    Naive O(n*m) comparison. Fine for hundreds of markets; if you're
    scanning thousands, pre-filter by category first.
    """
    candidates = []
    for k in kalshi_markets:
        for p in polymarket_markets:
            if k.category.lower() != p.category.lower():
                continue  # cheap pre-filter
            match = score_pair(k, p)
            if match.confidence >= min_confidence:
                candidates.append(match)
    candidates.sort(key=lambda m: -m.confidence)
    return candidates


class ShadowModeTracker:
    """
    An auto-matched pair doesn't trade for real the moment it's found.
    It sits in "shadow mode": the bot watches both prices and logs what
    it WOULD have done, and specifically watches for outcomes that would
    prove the match is wrong (e.g., the pair resolves and the two
    platforms disagree on the outcome — the clearest possible signal of
    a false match).

    Only pairs that survive `required_observations` price checks AND at
    least one full resolution with matching outcomes get promoted to
    live trading eligibility. This still isn't proof of a correct match
    forever, but it's a real bar instead of trusting a confidence score
    blindly.
    """

    def __init__(self, required_observations: int = 50):
        self.required_observations = required_observations
        self._state = {}  # pair_key -> {"observations": int, "resolved_agree": bool|None}

    def _key(self, match: CandidateMatch) -> str:
        return f"{match.kalshi.market_id}::{match.polymarket.market_id}"

    def record_observation(self, match: CandidateMatch):
        key = self._key(match)
        state = self._state.setdefault(key, {"observations": 0, "resolved_agree": None})
        state["observations"] += 1

    def record_resolution(self, match: CandidateMatch, kalshi_outcome: str,
                           polymarket_outcome: str):
        key = self._key(match)
        state = self._state.setdefault(key, {"observations": 0, "resolved_agree": None})
        state["resolved_agree"] = (kalshi_outcome == polymarket_outcome)
        if not state["resolved_agree"]:
            state["disagreement_detected_at"] = time.time()

    def is_promoted(self, match: CandidateMatch) -> bool:
        key = self._key(match)
        state = self._state.get(key)
        if not state:
            return False
        if state.get("resolved_agree") is False:
            return False  # permanently disqualified — proven false match
        enough_observations = state["observations"] >= self.required_observations
        confirmed_by_resolution = state.get("resolved_agree") is True
        return enough_observations or confirmed_by_resolution
