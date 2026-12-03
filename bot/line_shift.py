"""Estimate the kickoff price at YOUR line when the book moved the number.

Added 2026-10-20 (Michael: "count the one where the underdog line moved
toward us so it also calculates the expected profit"). When Underdog (or
Pinnacle) moved a prop from your number to another one before the start,
there's no kickoff price at your number - only at the new one. Assume a
distribution for the stat, fit its mean so it reproduces the kickoff price
at the new number, and read off the chance at your number.

Which distribution - measured, not guessed (2026-10-20, Michael: "research
to show more accurate estimation"). Every open Kalshi player-prop ladder
(one player, one stat, several "N+" lines quoted at once; 163 ladders, 672
lines with a tight bid/ask) was used as ground truth: predict each line's
price from every OTHER line on the same ladder and score the error.
Average error, probability points (the first version's guess -> now):

    NFL rushing yards     7.9 -> 4.1   negative binomial, size 2-3
    NFL receiving yards   5.4 -> 3.9   negative binomial, size 2
    NFL passing yards     2.8 -> 2.2   normal, CV 0.30 (NB size 12: 3.2)
    NFL receptions        2.0 -> 1.4   negative binomial, size 40
    NBA points            7.0 -> 3.1   negative binomial, size 12
    NBA rebounds          4.5 -> 3.0   negative binomial, size 20-40
    NBA assists           2.9 -> 2.3   negative binomial, size 40
    NBA threes            2.3 -> 2.1   negative binomial, size 40
    MLB strikeouts        3.6 -> 2.4   normal, CV 0.40
    MLB total bases      10.0 -> 2.4   negative binomial, size 1
    NHL goals, NFL TDs    ~1-2         Poisson

The ladder prices themselves carry ~1-2 points of bid/ask noise, so the
best of these are close to the floor. A negative binomial is a Poisson
with extra spread: size r small = very lumpy (a running back's yards: 15
one week, 110 the next), r large = close to Poisson. Stats with no Kalshi
ladder (NHL shots, fantasy points, esports kills, UFC strikes, attempts)
use assumed models, marked basis "assumed" so the page can say so.

It's an ESTIMATE: moves bigger than MAX_MOVE_SDS standard deviations are
left out rather than extrapolated.
"""
from __future__ import annotations

import math

# Underdog stat id -> (model, parameter, basis). Matched exactly first, then
# by the substrings in _FALLBACK. "fitted" = measured on Kalshi ladders.
MODELS = {
    "rushing_yds": ("negbin", 2.5, "fitted"), "receiving_yds": ("negbin", 2.0, "fitted"),
    "rush_rec_yds": ("negbin", 3.0, "assumed"), "receiving_long": ("negbin", 3.0, "assumed"),
    "passing_yds": ("normal", 0.30, "fitted"), "receptions": ("negbin", 40.0, "fitted"),
    "receiving_tgts": ("negbin", 30.0, "assumed"), "passing_att": ("normal", 0.22, "assumed"),
    "passing_comps": ("normal", 0.25, "assumed"), "rushing_att": ("negbin", 15.0, "assumed"),
    "rush_rec_tds": ("poisson", None, "fitted"), "passing_tds": ("poisson", None, "assumed"),
    "points": ("negbin", 12.0, "fitted"), "period_1_points": ("negbin", 8.0, "assumed"),
    "rebounds": ("negbin", 30.0, "fitted"), "assists": ("negbin", 40.0, "fitted"),
    "three_points_made": ("negbin", 40.0, "fitted"), "pts_rebs_asts": ("negbin", 15.0, "assumed"),
    "pts_rebs": ("negbin", 15.0, "assumed"), "pts_asts": ("negbin", 15.0, "assumed"),
    "rebs_asts": ("negbin", 25.0, "assumed"), "steals": ("poisson", None, "fitted"),
    "blocks": ("negbin", 2.0, "assumed"),
    "shots": ("negbin", 20.0, "assumed"), "goals": ("poisson", None, "fitted"),
    "blocked_shots": ("negbin", 10.0, "assumed"), "saves": ("normal", 0.25, "assumed"),
    "strikeouts": ("normal", 0.40, "fitted"), "total_bases": ("negbin", 1.0, "fitted"),
    "hits": ("poisson", None, "fitted"), "home_runs": ("poisson", None, "fitted"), "rbis": ("poisson", None, "assumed"),
    "hits_runs_rbis": ("negbin", 2.0, "assumed"), "pitch_outs": ("normal", 0.20, "assumed"),
    "fantasy_points": ("normal", 0.45, "assumed"), "significant_strikes": ("normal", 0.50, "assumed"),
    "games_played": ("normal", 0.15, "assumed"),
    # 2026-12-02: names the pick'em boards actually send that fell through to the generic normal
    # curve - far too narrow for small counts (Woody Marks over 1.5 receptions came out 83% from
    # books' 38% at 2.5; the count model says ~65%). Same shapes as their siblings above.
    "receiving_rec": ("negbin", 40.0, "fitted"), "passing_ints": ("poisson", None, "assumed"),
    "field_goals_made": ("poisson", None, "assumed"), "extra_points_made": ("poisson", None, "assumed"),
    "kicking_points": ("negbin", 15.0, "assumed"), "power_play_points": ("poisson", None, "assumed"),
    "blks_stls": ("poisson", None, "assumed"), "tackles_and_assists": ("negbin", 15.0, "assumed"),
    "sacks": ("poisson", None, "assumed"), "passing_and_rushing_yds": ("normal", 0.28, "assumed"),
}
_FALLBACK = [("kills", ("normal", 0.30, "assumed")), ("headshots", ("normal", 0.40, "assumed")),
             ("yds", ("negbin", 2.5, "assumed")), ("yards", ("negbin", 2.5, "assumed")),
             ("fantasy", ("normal", 0.45, "assumed"))]
DEFAULT_MODEL = ("normal", 0.35, "assumed")
# Stats with a big lump at zero or an all-or-nothing outcome ("longest
# reception 0.5" really means "catches anything"): none of these shapes
# fits, so a moved line on them gets no estimate rather than a wrong one.
NO_ESTIMATE = ("long", "first", "anytime", "double_double", "triple_double", "to_score")
MAX_MOVE_SDS = 1.5


def _half_step(x: float) -> bool:
    return abs(x * 2 - round(x * 2)) < 1e-9


def model_for(stat: str | None, *lines: float) -> tuple[str, float | None, str]:
    s = (stat or "").lower().replace(" ", "_")
    if s in MODELS:
        m = MODELS[s]
    else:
        m = next((m for k, m in _FALLBACK if k in s), DEFAULT_MODEL)
    # Count models need whole-number outcomes; a decimal line (fantasy-style
    # 18.35) can't come from a count, so fall back to a normal curve.
    if m[0] != "normal" and not all(_half_step(x) for x in lines if x is not None):
        return "normal", DEFAULT_MODEL[1], "assumed"
    return m


def known_shape(stat: str | None) -> bool:
    """True when the stat has its own model (or a family fallback such as '..._yds'). Pure."""
    s = (stat or "").lower().replace(" ", "_")
    return bool(s) and (s in MODELS or any(k in s for k, _ in _FALLBACK))


def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _pois_over(lam: float, line: float) -> float:
    """P(X > line) for X ~ Poisson(lam)."""
    k_max = math.floor(line)
    term = cdf = math.exp(-lam)
    for k in range(1, k_max + 1):
        term *= lam / k
        cdf += term
    return max(0.0, 1 - cdf)


def _nb_over(mean: float, r: float, line: float) -> float:
    """P(X > line) for X ~ negative binomial with this mean and size r."""
    p = r / (r + mean)
    log_t, log_q, cdf = r * math.log(p), math.log1p(-p), 0.0
    for k in range(0, math.floor(line) + 1):
        if k:
            log_t += math.log((k - 1 + r) / k) + log_q
        cdf += math.exp(log_t)
    return min(1.0, max(0.0, 1 - cdf))


def _solve(f, target: float, lo: float, hi: float) -> float | None:
    """f increasing in its argument; returns x with f(x) = target."""
    if not (f(lo) <= target <= f(hi)):
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if f(mid) < target else (lo, mid)
    return (lo + hi) / 2


def prob_at_line(p_side: float, known_line: float, target_line: float, choice: str,
                 stat: str | None = None) -> float | None:
    """Chance your side (choice 'higher'/'lower') hits at target_line, given
    its no-vig chance p_side at known_line. None if it can't be estimated
    sensibly. Pure."""
    if any(w in (stat or "").lower() for w in NO_ESTIMATE):
        return None
    if p_side is None or not 0.01 < p_side < 0.99 or known_line is None or target_line is None:
        return None
    if choice not in ("higher", "lower") or known_line < 0 or target_line < 0:
        return None
    p_over = p_side if choice == "higher" else 1 - p_side
    if not known_shape(stat):       # no shape for this stat: no estimate, never the generic curve (2026-12-02)
        return None
    kind, par, _ = model_for(stat, known_line, target_line)
    if kind == "normal" and known_line <= 0:
        return None
    hi_mean = 6 * max(known_line, 1.0) + 30
    if kind == "poisson":
        mean = _solve(lambda m: _pois_over(m, known_line), p_over, 1e-6, hi_mean)
        sd = None if mean is None else math.sqrt(max(mean, 1.0))
        over = lambda line: _pois_over(mean, line)
    elif kind == "negbin":
        mean = _solve(lambda m: _nb_over(m, par, known_line), p_over, 1e-6, hi_mean)
        sd = None if mean is None else math.sqrt(mean + mean * mean / par)
        over = lambda line: _nb_over(mean, par, line)
    else:
        mean = _solve(lambda m: 1 - _ncdf((known_line - m) / (par * m)), p_over, known_line * 0.2, known_line * 5)
        sd = None if mean is None else par * mean
        over = lambda line: 1 - _ncdf((line - mean) / sd)
    if mean is None or abs(target_line - known_line) > MAX_MOVE_SDS * sd + 1:
        return None
    q = over(target_line)
    return q if choice == "higher" else 1 - q
