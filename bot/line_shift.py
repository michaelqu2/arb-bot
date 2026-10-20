"""Estimate the kickoff price at YOUR line when the book moved the number.

Added 2026-10-20 (Michael: "count the one where the underdog line moved
toward us so it also calculates the expected profit"). When Underdog (or
Pinnacle) moved a prop from your number to another one before the start,
there's no kickoff price at your number - only at the new one. The usual
fix (what line-shopping tools do when they convert "Over 24.5 -110" into a
price at 22.5) is to assume a distribution for the stat, fit it so it
reproduces the kickoff price at the new number, and read off the chance at
your number:

  - Count stats with small lines (shots, assists, rebounds, strikeouts,
    kills on one map...): Poisson, mean solved from the kickoff price.
  - Yards, fantasy points, combined stats, big lines: normal with a
    standard deviation = CV x mean, CV per stat (STAT_CV below - rough
    typical game-to-game spreads, not fitted to data).

It's an ESTIMATE: the further the line moved, the more it leans on the
assumed shape. Moves bigger than MAX_MOVE_SDS standard deviations are left
out rather than extrapolated.
"""
from __future__ import annotations

import math

# Coefficient of variation (sd / mean) by stat, matched by substring of the
# lower-cased stat name, first match wins.
STAT_CV = [
    ("fantasy", 0.40), ("rush + rec", 0.40), ("receiving yards", 0.55), ("rush yards", 0.45),
    ("pass yards", 0.25), ("passing yards", 0.25), ("yards", 0.45), ("pass attempts", 0.20),
    ("completions", 0.22), ("rush attempts", 0.30), ("significant strikes", 0.45),
    ("pts + rebs + asts", 0.25), ("pts + rebs", 0.27), ("pts + asts", 0.27), ("points", 0.30),
    ("kills", 0.30), ("headshots", 0.40), ("outs", 0.20), ("saves", 0.25),
]
DEFAULT_CV = 0.35
POISSON_MAX_LINE = 14.5         # Poisson for count stats up to this line
NEVER_POISSON = ("fantasy", "yards", "significant strikes", "kills on maps", "headshots", "+")
MAX_MOVE_SDS = 1.5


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


def _solve(f, target: float, lo: float, hi: float) -> float | None:
    """f increasing in its argument; returns x with f(x) = target."""
    if not (f(lo) <= target <= f(hi)):
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if f(mid) < target else (lo, mid)
    return (lo + hi) / 2


def model_for(stat: str | None, line: float) -> tuple[str, float | None]:
    s = (stat or "").lower()
    if line <= POISSON_MAX_LINE and not any(w in s for w in NEVER_POISSON) and abs(line - round(line)) > 1e-9:
        return "poisson", None
    return "normal", next((cv for k, cv in STAT_CV if k in s), DEFAULT_CV)


def prob_at_line(p_side: float, known_line: float, target_line: float, choice: str,
                 stat: str | None = None) -> float | None:
    """Chance your side (choice 'higher'/'lower') hits at target_line, given
    its no-vig chance p_side at known_line. None if it can't be estimated
    sensibly. Pure."""
    if p_side is None or not 0.01 < p_side < 0.99 or known_line is None or target_line is None:
        return None
    if choice not in ("higher", "lower"):
        return None
    p_over = p_side if choice == "higher" else 1 - p_side
    kind, cv = model_for(stat, max(known_line, target_line))
    if kind == "poisson":
        lam = _solve(lambda x: _pois_over(x, known_line), p_over, 1e-6, 4 * known_line + 20)
        if lam is None:
            return None
        if abs(target_line - known_line) > MAX_MOVE_SDS * math.sqrt(max(lam, 1.0)) + 1:
            return None
        q = _pois_over(lam, target_line)
    else:
        if known_line <= 0:
            return None
        over = lambda mu: 1 - _ncdf((known_line - mu) / (cv * mu))
        mu = _solve(over, p_over, known_line * 0.2, known_line * 5)
        if mu is None:
            return None
        sd = cv * mu
        if abs(target_line - known_line) > MAX_MOVE_SDS * sd:
            return None
        q = 1 - _ncdf((target_line - mu) / sd)
    return q if choice == "higher" else 1 - q
