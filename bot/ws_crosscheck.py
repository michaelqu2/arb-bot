"""
Cross-venue tick-level join over a matched Kalshi + Polymarket US capture
pair (bot/kalshi_ws.py + bot/polymarket_ws.py), for games present in both.

bot/ws_capture.py measures each venue's book movement in isolation - useful,
but not the actual question. This is: during a live game, did Kalshi and
Polymarket US disagree on the SAME two teams by more than it costs in fees
to trade both legs (bot/arb_scanner.compute_mlb_fees), at native tick
resolution (not the ~6s bot/main.py polls at) - and if so, for how long, at
what depth, and would a 6-second REST poll even have landed inside that
window to see it?

Usage:
    python -m bot.ws_crosscheck data/kalshi_ws_*.jsonl data/polymarket_ws_*.jsonl
"""

from __future__ import annotations

import bisect
import glob
import math
import re
import sys
from dataclasses import dataclass, field

from . import arb_scanner, config
from .mlb_ingest import _KALSHI_MARKET_RE, _TICKER_MONTHS
from .mlb_teams import resolve as resolve_team, split_concatenated_pair
from .ws_capture import load

REST_POLL_S = 6.0

_PM_SLUG_RE = re.compile(
    r"^aec-mlb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})$")

# A team pair alone is NOT a game key: MLB plays 3-4 game series, so the
# SAME two teams' ticker blob (e.g. "LAAWSH") repeats across consecutive
# days with three unrelated markets. An earlier version of this module
# keyed games by (away, home) only and silently spliced three different
# days' prices into one fake series - producing a huge, persistent-looking
# "opportunity" that was actually just three unrelated games' prices
# compared to each other. The date must be part of the key.


def _parse_kalshi_ticker(ticker: str) -> tuple[str, str, str, bool] | None:
    """ticker -> (date_iso, away, home, is_this_the_away_leg), or None."""
    m = _KALSHI_MARKET_RE.match(ticker)
    if not m:
        return None
    yy, mon, dd, _hhmm, blob, suffix = m.groups()
    month = _TICKER_MONTHS.get(mon)
    if not month:
        return None
    date_iso = f"20{yy}-{month:02d}-{int(dd):02d}"

    pair = split_concatenated_pair(blob, suffix)
    if not pair:
        return None
    away_raw, home_raw = pair
    away, home, leg = (resolve_team(away_raw), resolve_team(home_raw),
                       resolve_team(suffix))
    if not away or not home or not leg:
        return None
    return date_iso, away, home, leg == away


def _parse_pm_ticker(ticker: str) -> tuple[str, str, str, str] | None:
    """
    ticker (bot.polymarket_ws's "<slug>:away"/"<slug>:home") ->
    (date_iso, away, home, side).
    """
    slug, sep, side = ticker.rpartition(":")
    if not sep or side not in ("away", "home"):
        return None
    m = _PM_SLUG_RE.match(slug)
    if not m:
        return None
    away, home = resolve_team(m.group(1)), resolve_team(m.group(2))
    if not away or not home:
        return None
    date_iso = f"{m.group(3)}-{m.group(4)}-{m.group(5)}"
    return date_iso, away, home, side


class _Series:
    """A sorted (t, ask_c, qty) series with a fast as-of-time lookup."""

    def __init__(self, points: list[tuple[float, float | None, float | None]]):
        points = sorted(points, key=lambda p: p[0])
        self.times = [p[0] for p in points]
        self.vals = [(p[1], p[2]) for p in points]

    def asof(self, t: float) -> tuple[float | None, float | None]:
        idx = bisect.bisect_right(self.times, t) - 1
        return self.vals[idx] if idx >= 0 else (None, None)


@dataclass
class _Game:
    date: str
    away: str
    home: str
    kalshi_away: list = field(default_factory=list)
    kalshi_home: list = field(default_factory=list)
    pm_away: list = field(default_factory=list)
    pm_home: list = field(default_factory=list)


def build_games(records: list[dict]) -> dict[tuple[str, str, str], _Game]:
    """Keyed by (date_iso, away, home) - NOT (away, home) alone, since the
    same two teams play again on other days in the same capture window."""
    games: dict[tuple[str, str, str], _Game] = {}
    for r in records:
        ticker = r.get("ticker", "")
        t, ask_c, qty = r.get("t"), r.get("yes_ask_c"), r.get("yes_ask_qty")
        if t is None:
            continue

        if ticker.startswith("KXMLBGAME-"):
            parsed = _parse_kalshi_ticker(ticker)
            if not parsed:
                continue
            date, away, home, is_away_leg = parsed
            g = games.setdefault((date, away, home), _Game(date, away, home))
            (g.kalshi_away if is_away_leg else g.kalshi_home).append(
                (t, ask_c, qty))
        else:
            parsed = _parse_pm_ticker(ticker)
            if not parsed:
                continue
            date, away, home, side = parsed
            g = games.setdefault((date, away, home), _Game(date, away, home))
            (g.pm_away if side == "away" else g.pm_home).append((t, ask_c, qty))
    return games


def edge_timeline(g: _Game) -> list[dict]:
    """
    One row per moment any of the 4 legs changed, once all 4 have priced at
    least once: both venues' asks (cents) and the best net edge (dollars per
    $1 pair, fees included) across the two cross-venue combos.
    """
    ka_s = _Series(g.kalshi_away)
    kh_s = _Series(g.kalshi_home)
    pa_s = _Series(g.pm_away)
    ph_s = _Series(g.pm_home)

    times = sorted({t for series in (g.kalshi_away, g.kalshi_home,
                                     g.pm_away, g.pm_home) for t, _, _ in series})
    rows = []
    for t in times:
        ka, ka_q = ka_s.asof(t)
        kh, kh_q = kh_s.asof(t)
        pa, pa_q = pa_s.asof(t)
        ph, ph_q = ph_s.asof(t)
        if None in (ka, kh, pa, ph):
            continue  # not all four legs primed yet

        ka_d, kh_d, pa_d, ph_d = ka / 100, kh / 100, pa / 100, ph / 100
        # combo 1: buy AWAY on Kalshi + HOME on Polymarket
        edge1 = 1.0 - (ka_d + ph_d) - arb_scanner.compute_mlb_fees(ka_d, ph_d)
        # combo 2: buy AWAY on Polymarket + HOME on Kalshi
        edge2 = 1.0 - (pa_d + kh_d) - arb_scanner.compute_mlb_fees(kh_d, pa_d)

        if edge1 >= edge2:
            best_edge, combo, size = edge1, "kalshi_away+pm_home", _min_or_none(ka_q, ph_q)
        else:
            best_edge, combo, size = edge2, "pm_away+kalshi_home", _min_or_none(pa_q, kh_q)

        rows.append({"t": t, "kalshi_away_c": ka, "kalshi_home_c": kh,
                     "pm_away_c": pa, "pm_home_c": ph,
                     "net_edge": round(best_edge, 4), "combo": combo, "size": size})
    return rows


def _min_or_none(a, b):
    if a is None or b is None:
        return None
    return min(a, b)


def find_windows(rows: list[dict], threshold: float) -> list[dict]:
    """
    Maximal runs of consecutive rows with net_edge > threshold. `end_t` is
    the timestamp the edge is KNOWN to have dropped back below threshold
    (the next row after the run), so duration includes the full time the
    edge held, not just the span between the observations inside the run.
    A run still above threshold at the last row in the capture is marked
    `still_open` since we don't know when it actually ended.
    """
    windows = []
    i, n = 0, len(rows)
    while i < n:
        if rows[i]["net_edge"] > threshold:
            start = i
            while i < n and rows[i]["net_edge"] > threshold:
                i += 1
            run = rows[start:i]
            still_open = i == n
            end_t = run[-1]["t"] if still_open else rows[i]["t"]
            windows.append({
                "start_t": run[0]["t"],
                "end_t": end_t,
                "duration_s": end_t - run[0]["t"],
                "peak_edge": max(r["net_edge"] for r in run),
                "peak_size": max((r["size"] for r in run if r["size"] is not None),
                                default=None),
                "events": len(run),
                "still_open": still_open,
            })
        else:
            i += 1
    return windows


def grid_points_in(window: dict, poll_s: float, t0: float) -> int:
    """
    How many fixed poll_s-spaced sample times (anchored at t0) fall inside
    [start_t, end_t]. 0 means a REST poller anchored at t0 could not have
    landed inside this window no matter how it was phased relative to it -
    the window is strictly shorter than, and unluckily placed against, the
    polling grid.
    """
    k_start = math.ceil((window["start_t"] - t0) / poll_s)
    k_end = math.floor((window["end_t"] - t0) / poll_s)
    return max(0, k_end - k_start + 1)


def analyze_game(g: _Game, *, edge_threshold: float | None = None) -> dict:
    if edge_threshold is None:
        edge_threshold = config.MIN_ARB_EDGE
    rows = edge_timeline(g)
    if not rows:
        return {"date": g.date, "away": g.away, "home": g.home,
                "priced_rows": 0, "windows": []}

    t0 = rows[0]["t"]
    windows = find_windows(rows, edge_threshold)
    for w in windows:
        w["rest_grid_points"] = grid_points_in(w, REST_POLL_S, t0)
        w["invisible_to_rest"] = w["rest_grid_points"] == 0
    return {
        "date": g.date, "away": g.away, "home": g.home, "priced_rows": len(rows),
        "span_s": rows[-1]["t"] - rows[0]["t"],
        "best_edge_ever": max(r["net_edge"] for r in rows),
        "windows": windows,
    }


def format_report(games: dict[tuple[str, str, str], dict]) -> str:
    L = ["=" * 66, "  cross-venue tick-level arb check", "=" * 66]
    any_game_priced = False
    for (date, away, home), a in sorted(games.items()):
        if a["priced_rows"] == 0:
            continue
        any_game_priced = True
        L.append(f"\n  {date} {away}@{home}: {a['priced_rows']} joint price points "
                 f"over {a['span_s'] / 60:.1f} min, "
                 f"best edge ever {a['best_edge_ever']:+.3f}")
        if not a["windows"]:
            L.append(f"    no window ever cleared MIN_ARB_EDGE ({config.MIN_ARB_EDGE:.3f})")
            continue
        for w in a["windows"]:
            vis = "INVISIBLE to 6s REST" if w["invisible_to_rest"] else \
                f"REST would sample it ({w['rest_grid_points']}x)"
            open_tag = " [still open at capture end]" if w["still_open"] else ""
            L.append(
                f"    peak {w['peak_edge']:+.3f}  dur {w['duration_s']:5.1f}s  "
                f"events {w['events']:3}  size ~{w['peak_size']!s:>8}  {vis}{open_tag}")
    if not any_game_priced:
        L.append("\n  no game had all four legs (Kalshi away/home + PM away/home) "
                 "priced at the same time - check the capture files overlap in "
                 "time and cover a shared game.")
    return "\n".join(L)


def main(argv: list[str]) -> None:
    paths: list[str] = []
    for pattern in argv:
        paths.extend(sorted(glob.glob(pattern)))
    if not paths:
        print("no capture files matched; pass e.g. "
             "data/kalshi_ws_*.jsonl data/polymarket_ws_*.jsonl")
        return

    records = load(paths)
    print(f"loaded {len(records)} records from {len(paths)} file(s)")
    games = build_games(records)
    print(f"matched {len(games)} game(s) present in the ticker data")
    results = {key: analyze_game(g) for key, g in games.items()}
    print(format_report(results))


if __name__ == "__main__":
    main(sys.argv[1:])
