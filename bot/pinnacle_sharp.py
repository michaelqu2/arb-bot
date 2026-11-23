"""
Pinnacle's free guest feed as a +EV sharp source (added 2026-10-21).

Turns Pinnacle's game lines into the SAME NormalizedSharp* records
bot/sharp_ingest.py builds from SportsGameOdds (same match_key/game_key
functions, same SharpQuote shape), so bot/ev_matcher.py and
bot/ev_scanner.py work on them unchanged. When SportsGameOdds is paid for
again, bot/ev_paper.py switches source with one setting; nothing here is
needed for that.

What this feed is and isn't (measured live 2026-10-21):
  - guest.api.arcadia.pinnacle.com, the key Pinnacle's own site ships.
    Answers from Michael's PC; refuses AWS (HTTP 403), so this runs on the PC.
  - Served from a CDN cache that holds each copy for ~5-15 minutes
    (Cache-Control max-age 333-904, responses 500-750s old). Fine for
    pre-game lines that persist for hours; useless in-game.
  - ONE book, so every SharpQuote has n_books=1.

Scope, on purpose:
  - Full game only (period 0). Halves / first 5 innings are left out.
  - Half-point lines only for spread/total/team total. A whole-number line
    can push at Pinnacle (stake refunded) but loses on Kalshi/Polymarket,
    so it isn't the same bet.
  - Pre-game only: live matchups are skipped.
  - Main and alternate lines both used - each is a separate market, devigged
    on its own (power method, the same devig the tracker's CLV uses, so the
    paper test and the tracker grade against the same number).
Team names go through sharp_ingest's own resolvers; a name that doesn't
resolve is rejected, never guessed.
"""

from __future__ import annotations

from datetime import datetime, timezone

from . import devig
from .pinnacle_props import _get, american_to_decimal
from .sharp_ingest import (
    _ET, _GAME_KEY, _MATCH_KEY, _RESOLVERS, NormalizedSharpGame, NormalizedSharpSpread,
    NormalizedSharpTeamTotal, NormalizedSharpTotal, SharpIngestResult, SharpQuote, SharpReject,
)

LEAGUES = {"nfl": 889, "cfb": 880, "mlb": 246}
FAMILIES = ("game", "total", "spread", "team_total")
BOOK = "pinnacle"


def _start(iso: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _fair(price_a, price_b) -> float | None:
    """No-vig chance of side a from two American prices (power method)."""
    da, db_ = american_to_decimal(price_a), american_to_decimal(price_b)
    if not da or not db_:
        return None
    return devig.power_two_way(1 / da, 1 / db_)


def _half_point(x) -> bool:
    try:
        return abs(abs(float(x)) % 1 - 0.5) < 1e-9
    except (TypeError, ValueError):
        return False


def _q(outcome: str, p: float) -> SharpQuote:
    return SharpQuote(outcome=outcome, fair_prob=p, n_books=1, per_book={BOOK: p})


def normalize(sport: str, matchups: list[dict], markets: list[dict]) -> dict[str, SharpIngestResult]:
    """{family: SharpIngestResult} for one league's Pinnacle data. Pure."""
    resolve = _RESOLVERS[sport]
    out = {f: SharpIngestResult([], []) for f in FAMILIES}

    games = {}
    for m in matchups:
        if m.get("type") != "matchup" or m.get("units", "Regular") != "Regular" or m.get("isLive"):
            continue
        names = {p.get("alignment"): p.get("name") for p in m.get("participants") or []}
        ref = f"pinnacle:{m.get('id')}"
        away, home = resolve(names.get("away") or ""), resolve(names.get("home") or "")
        start = _start(m.get("startTime"))
        if not (away and home) or away == home:
            for f in FAMILIES:
                out[f].rejects.append(SharpReject(
                    ref, f"unresolved team name(s): away={names.get('away')!r} home={names.get('home')!r}"))
            continue
        if start is None:
            continue
        status = {"startsAt": m.get("startTime"), "live": False, "started": False}
        games[m["id"]] = (away, home, start.astimezone(_ET).date(), ref, {"event": {"status": status}})

    seen = set()
    for mk in markets:
        g = games.get(mk.get("matchupId"))
        typ = mk.get("type")
        if not g or mk.get("period") != 0 or typ not in ("moneyline", "spread", "total", "team_total"):
            continue
        # a market's "key" (e.g. "s;0;m") is only unique within one matchup
        uid = (mk.get("matchupId"), mk.get("key"))
        if mk.get("status", "open") != "open" or uid in seen:
            continue
        seen.add(uid)
        prices = {p.get("designation"): p for p in mk.get("prices") or []}
        away, home, gdate, ref, raw = g

        if typ == "moneyline":
            if "home" not in prices or "away" not in prices:
                continue
            p_home = _fair(prices["home"].get("price"), prices["away"].get("price"))
            if p_home is None:
                continue
            out["game"].records.append(NormalizedSharpGame(
                sport=sport, game_date=gdate, away=away, home=home, event_ref=ref,
                sides={away: _q(away, 1 - p_home), home: _q(home, p_home)},
                match_key=_MATCH_KEY[sport]["game"](gdate, away, home),
                game_key=_GAME_KEY[sport]["game"](gdate, away, home), raw=raw))

        elif typ == "spread":
            if "home" not in prices or "away" not in prices:
                continue
            hp, ap = prices["home"].get("points"), prices["away"].get("points")
            if not (_half_point(hp) and _half_point(ap)) or abs(float(hp) + float(ap)) > 1e-9:
                continue
            p_home = _fair(prices["home"].get("price"), prices["away"].get("price"))
            if p_home is None:
                continue
            for team, line, p in ((home, float(hp), p_home), (away, float(ap), 1 - p_home)):
                out["spread"].records.append(NormalizedSharpSpread(
                    sport=sport, game_date=gdate, away=away, home=home, team=team, line=line,
                    event_ref=ref, sides={"cover": _q("cover", p), "no_cover": _q("no_cover", 1 - p)},
                    match_key=_MATCH_KEY[sport]["spread"](gdate, team, line),
                    game_key=_GAME_KEY[sport]["spread"](gdate, away, home, team, line), raw=raw))

        elif typ in ("total", "team_total"):
            if "over" not in prices or "under" not in prices:
                continue
            line = prices["over"].get("points")
            if not _half_point(line) or prices["under"].get("points") != line:
                continue
            line = float(line)
            p_over = _fair(prices["over"].get("price"), prices["under"].get("price"))
            if p_over is None:
                continue
            if typ == "total":
                out["total"].records.append(NormalizedSharpTotal(
                    sport=sport, game_date=gdate, away=away, home=home, line=line, event_ref=ref,
                    sides={"over": _q("over", p_over), "under": _q("under", 1 - p_over)},
                    match_key=_MATCH_KEY[sport]["total"](gdate, away, home, line),
                    game_key=_GAME_KEY[sport]["total"](gdate, away, home, line), raw=raw))
            else:
                team = {"home": home, "away": away}.get(mk.get("side"))
                if team is None:
                    continue
                out["team_total"].records.append(NormalizedSharpTeamTotal(
                    sport=sport, game_date=gdate, away=away, home=home, team=team, line=line,
                    event_ref=ref, sides={"yes": _q("yes", p_over), "no": _q("no", 1 - p_over)},
                    match_key=_MATCH_KEY[sport]["team_total"](gdate, team, line),
                    game_key=_GAME_KEY[sport]["team_total"](gdate, away, home, team, line), raw=raw))
    return out


def fetch(sport: str) -> dict[str, SharpIngestResult]:
    """Two requests per league (matchups + markets), all four families."""
    lid = LEAGUES[sport]
    return normalize(sport, _get(f"/leagues/{lid}/matchups"), _get(f"/leagues/{lid}/markets/straight"))
