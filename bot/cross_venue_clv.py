"""
Cross-venue kickoff lines for Kalshi and Polymarket bets - added 2026-10-15
(Michael: "for each one of them (kalshi, polymarket, and underdog) add an
option for each one with pinnacle odds, then kalshi, then underdog ... i want
to see every results compared not only against itself but with everything").

For each pregame Kalshi bet this finds the SAME proposition on Polymarket US
(and the reverse) and reads that market's fair price (bid/ask midpoint = no
margin) at the bet's kickoff time, so a Kalshi bet can be judged against
Polymarket's kickoff line and vice versa.

The matching is the bot's own adversarially-tested matching: the same
normalize_* functions the live arb path uses (bot/mlb_ingest.py,
bot/cfb_ingest.py, bot/nfl_ingest.py) turn both venues' markets into records
with a match_key (team pair + ET date + family + team/line), and only an
EXACT match_key counts - never a "close enough" guess (CLAUDE.md's core
risk). Past markets are settled/closed, so a copy with status "active" is
passed in; the normalizers check nothing else about time.

Covered: game lines - moneyline, spread, total, team total for MLB/CFB/NFL,
plus MLB first-5-innings winner/total/spread and NFL 1st-half families.
NOT covered: player props, soccer, tennis - those bets simply have no
cross-venue line (left out when that line is chosen, never estimated).
"""

from __future__ import annotations

import copy
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from . import account_clv, account_sync as acct, config, db
from . import cfb_ingest, mlb_ingest, nfl_ingest, polymarket_client

log = logging.getLogger("arb_bot.cross_venue_clv")

KALSHI, POLY = acct.KALSHI, acct.POLY

# (sport, family): Kalshi series, Polymarket series id, Polymarket type,
# Kalshi normalizer, whether it takes a whole event's markets, PM normalizer.
FAMILIES = {
    ("mlb", "game"): ("KXMLBGAME", config.POLYMARKET_US_MLB_SERIES_ID, polymarket_client.MONEYLINE_TYPE,
                      mlb_ingest.normalize_kalshi_event, True, mlb_ingest.normalize_polymarket_game),
    ("mlb", "total"): ("KXMLBTOTAL", config.POLYMARKET_US_MLB_SERIES_ID, polymarket_client.TOTAL_TYPE,
                       mlb_ingest.normalize_kalshi_total, False, mlb_ingest.normalize_polymarket_total),
    ("mlb", "spread"): ("KXMLBSPREAD", config.POLYMARKET_US_MLB_SERIES_ID, polymarket_client.SPREAD_TYPE,
                        mlb_ingest.normalize_kalshi_spread, False, mlb_ingest.normalize_polymarket_spread),
    ("mlb", "f5_winner"): ("KXMLBF5", config.POLYMARKET_US_MLB_SERIES_ID, polymarket_client.F5_WINNER_TYPE,
                           mlb_ingest.normalize_kalshi_f5_winner, False, mlb_ingest.normalize_polymarket_f5_winner),
    ("mlb", "f5_total"): ("KXMLBF5TOTAL", config.POLYMARKET_US_MLB_SERIES_ID, polymarket_client.F5_TOTAL_TYPE,
                          mlb_ingest.normalize_kalshi_f5_total, False, mlb_ingest.normalize_polymarket_f5_total),
    ("mlb", "f5_spread"): ("KXMLBF5SPREAD", config.POLYMARKET_US_MLB_SERIES_ID, polymarket_client.F5_SPREAD_TYPE,
                           mlb_ingest.normalize_kalshi_f5_spread, False, mlb_ingest.normalize_polymarket_f5_spread),
    ("mlb", "team_total"): ("KXMLBTEAMTOTAL", config.POLYMARKET_US_MLB_SERIES_ID, polymarket_client.TEAM_TOTAL_TYPE,
                            mlb_ingest.normalize_kalshi_team_total, False, mlb_ingest.normalize_polymarket_team_total),
    ("cfb", "game"): ("KXNCAAFGAME", config.POLYMARKET_US_CFB_SERIES_ID, polymarket_client.CFB_MONEYLINE_TYPE,
                      cfb_ingest.normalize_kalshi_event, True, cfb_ingest.normalize_polymarket_game),
    ("cfb", "total"): ("KXNCAAFTOTAL", config.POLYMARKET_US_CFB_SERIES_ID, polymarket_client.CFB_TOTAL_TYPE,
                       cfb_ingest.normalize_kalshi_total, False, cfb_ingest.normalize_polymarket_total),
    ("cfb", "spread"): ("KXNCAAFSPREAD", config.POLYMARKET_US_CFB_SERIES_ID, polymarket_client.CFB_SPREAD_TYPE,
                        cfb_ingest.normalize_kalshi_spread, False, cfb_ingest.normalize_polymarket_spread),
    ("cfb", "team_total"): ("KXNCAAFTEAMTOTAL", config.POLYMARKET_US_CFB_SERIES_ID,
                            polymarket_client.CFB_TEAM_TOTAL_TYPE, cfb_ingest.normalize_kalshi_team_total, False,
                            cfb_ingest.normalize_polymarket_team_total),
    ("nfl", "game"): ("KXNFLGAME", config.POLYMARKET_US_NFL_SERIES_ID, polymarket_client.NFL_MONEYLINE_TYPE,
                      nfl_ingest.normalize_kalshi_event, True, nfl_ingest.normalize_polymarket_game),
    ("nfl", "total"): ("KXNFLTOTAL", config.POLYMARKET_US_NFL_SERIES_ID, polymarket_client.NFL_TOTAL_TYPE,
                       nfl_ingest.normalize_kalshi_total, False, nfl_ingest.normalize_polymarket_total),
    ("nfl", "spread"): ("KXNFLSPREAD", config.POLYMARKET_US_NFL_SERIES_ID, polymarket_client.NFL_SPREAD_TYPE,
                        nfl_ingest.normalize_kalshi_spread, False, nfl_ingest.normalize_polymarket_spread),
    ("nfl", "team_total"): ("KXNFLTEAMTOTAL", config.POLYMARKET_US_NFL_SERIES_ID,
                            polymarket_client.NFL_TEAM_TOTAL_TYPE, nfl_ingest.normalize_kalshi_team_total, False,
                            nfl_ingest.normalize_polymarket_team_total),
    ("nfl", "1h_total"): ("KXNFL1HTOTAL", config.POLYMARKET_US_NFL_SERIES_ID, polymarket_client.NFL_1H_TOTAL_TYPE,
                          nfl_ingest.normalize_kalshi_first_half_total, False,
                          nfl_ingest.normalize_polymarket_first_half_total),
    ("nfl", "1h_spread"): ("KXNFL1HSPREAD", config.POLYMARKET_US_NFL_SERIES_ID, polymarket_client.NFL_1H_SPREAD_TYPE,
                           nfl_ingest.normalize_kalshi_first_half_spread, False,
                           nfl_ingest.normalize_polymarket_first_half_spread),
}
_BY_SERIES = {v[0]: k for k, v in FAMILIES.items()}
_PM_SPORT = {"mlb": "mlb", "cfb": "cfb", "nfl": "nfl"}
_PAUSE = 0.15


def _active(m: dict) -> dict:
    m = copy.deepcopy(m)
    m["status"] = "active"
    m["closed"] = False
    return m


def _records(norm, payload) -> list:
    try:
        rec, _rej = norm(payload)
    except Exception as e:  # noqa: BLE001 - one odd market never stops the rest
        log.debug("normalize failed: %s", e)
        return []
    if rec is None:
        return []
    return rec if isinstance(rec, list) else [rec]


def kalshi_records(family: tuple, markets: list[dict]) -> list:
    _series, _sid, _type, k_norm, grouped, _p = FAMILIES[family]
    out = []
    if grouped:
        by_event = defaultdict(list)
        for m in markets:
            by_event[m.get("event_ticker")].append(_active(m))
        for ms in by_event.values():
            out += _records(k_norm, ms)
    else:
        for m in markets:
            out += _records(k_norm, _active(m))
    return out


def pm_records(family: tuple, events: list[dict]) -> list:
    _series, _sid, pm_type, _k, _g, p_norm = FAMILIES[family]
    out = []
    for ev in events:
        for m in ev.get("markets") or []:
            if m.get("sportsMarketType") != pm_type:
                continue
            entry = {"event": ev, "market": _active(m), "bbo": {}}
            key = "moneyline" if family[1] == "game" else "market"
            if key == "moneyline":
                entry = {"event": ev, "moneyline": _active(m), "bbo": {}}
            out += _records(p_norm, entry)
    return out


# --- which named side of a record is a given real contract ------------------------

def _pm_physical(rec, name: str, side) -> str | None:
    ps = getattr(side, "price_source", "")
    if ps == "pmus_long_quote":
        return "long"
    if ps == "pmus_short_quote":
        return "short"
    flag = getattr(rec, "cover_is_long", None)
    if flag is None:
        flag = getattr(rec, "subject_is_long", None)
    if flag is None:
        return None
    first = "cover" if "cover" in rec.sides else list(rec.sides)[0]
    return ("long" if flag else "short") if name == first else ("short" if flag else "long")


def contract_of(rec, name: str) -> tuple[str, str] | None:
    """(ref, physical side) of a record's named side: Kalshi yes/no, Polymarket long/short."""
    side = rec.sides.get(name)
    if side is None:
        return None
    if rec.venue == mlb_ingest.VENUE_PM or getattr(side, "price_source", "").startswith("pmus"):
        phys = _pm_physical(rec, name, side)
        return (side.ref, phys) if phys else None
    # Kalshi: when both named sides share ONE ticker (over/under, cover/
    # no_cover, yes/no) the first is that ticker's YES and the second its NO -
    # decided by position, not by each record's kalshi_side tag (MLB's
    # records don't carry it; found 2026-10-15 when an F5 Under matched to
    # Kalshi's Over). Separate tickers per side (moneyline) are each a YES.
    names = list(rec.sides)
    refs = {rec.sides[n].ref for n in names}
    if len(names) == 2 and len(refs) == 1:
        return side.ref, "yes" if names.index(name) == 0 else "no"
    return side.ref, "yes"


def side_of_bet(rec, ref: str, phys: str) -> str | None:
    """The record's named side that IS the contract you bought. For a two-ticker
    Kalshi moneyline a NO on one team is the other team's YES."""
    for name in rec.sides:
        c = contract_of(rec, name)
        if c == (ref, phys):
            return name
    names = list(rec.sides)
    if len(names) == 2 and phys in ("no", "yes"):
        for i, name in enumerate(names):
            c = contract_of(rec, name)
            other = contract_of(rec, names[1 - i])
            if c and other and c[0] == ref and other[0] != ref and c[1] != phys:
                return names[1 - i]
    return None


# --- fetching ---------------------------------------------------------------------

_cache: dict = {}


def _kalshi_series_window(series: str, start: float, end: float) -> list[dict]:
    key = ("k", series, int(start // 86400))
    if key in _cache:
        return _cache[key]
    out, cursor = [], None
    while True:
        params = {"series_ticker": series, "min_close_ts": int(start), "max_close_ts": int(end), "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        data = acct._kalshi_get("/markets", params)
        time.sleep(_PAUSE)
        out += data.get("markets") or []
        cursor = data.get("cursor")
        if not cursor or len(out) > 20000:
            break
    _cache[key] = out
    return out


def _kalshi_event_markets(event: str) -> list[dict]:
    key = ("ke", event)
    if key not in _cache:
        _cache[key] = acct._kalshi_get("/markets", {"event_ticker": event, "limit": 1000}).get("markets") or []
        time.sleep(_PAUSE)
    return _cache[key]


def _pm_events_window(series_id: int, start: float, end: float) -> list[dict]:
    key = ("p", series_id, int(start // 3600))
    if key in _cache:
        return _cache[key]
    client = polymarket_client._require_client()
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    events, offset = [], 0
    while True:
        polymarket_client._pace()
        page = client.events.list({"seriesId": [series_id], "startTimeMin": iso(start), "startTimeMax": iso(end),
                                   "limit": 100, "offset": offset}).get("events") or []
        events += page
        if len(page) < 100 or offset > 1000:
            break
        offset += 100
    _cache[key] = events
    return events


def _pm_event(slug: str) -> dict | None:
    key = ("pe", slug)
    if key not in _cache:
        polymarket_client._pace()
        try:
            _cache[key] = polymarket_client._require_client().events.retrieve_by_slug(slug).get("event")
        except Exception as e:  # noqa: BLE001
            log.debug("PM event %s: %s", slug, e)
            _cache[key] = None
    return _cache[key]


def _price(venue: str, ref: str, phys: str, ts: float) -> float | None:
    if venue == KALSHI:
        p = account_clv.kalshi_price_at(ref, ts)
        time.sleep(_PAUSE)
        if not p or p["a_ask"] + p["b_ask"] - 1 > account_clv.MAX_CLOSE_SPREAD:
            return None
        return p["a_fair"] if phys == "yes" else p["b_fair"]
    p = account_clv.pm_price_at(ref, ts)
    time.sleep(_PAUSE)
    if not p or p["a_ask"] + p["b_ask"] - 1 > account_clv.MAX_CLOSE_SPREAD:
        return None
    return p["a_fair"] if phys == "long" else p["b_fair"]


# --- one bet ----------------------------------------------------------------------

def bet_record(bet: dict):
    """(family, record, side name) for a Kalshi/Polymarket bet, or (None, None, status)."""
    if bet["venue"] == KALSHI:
        family = _BY_SERIES.get(bet["market"].split("-")[0])
        if not family:
            return None, None, "not_covered"
        own = kalshi_records(family, _kalshi_event_markets(bet.get("event") or bet["market"].rsplit("-", 1)[0]))
    else:
        sport = (bet.get("event") or "").split("-")[0]
        ev = _pm_event(bet["event"]) if sport in _PM_SPORT else None
        if not ev:
            return None, None, "not_covered"
        mk = next((m for m in ev.get("markets") or [] if m.get("slug") == bet["market"]), None)
        family = next((f for f in FAMILIES if f[0] == sport and mk and FAMILIES[f][2] == mk.get("sportsMarketType")), None)
        if not family:
            return None, None, "not_covered"
        own = pm_records(family, [ev])
    for r in own:
        name = side_of_bet(r, bet["market"], bet["side"])
        if name:
            return family, r, name
    return family, None, "own_unparsed"


def counterpart(bet: dict) -> dict:
    """The other venue's fair kickoff price for this bet's side. Returns a
    stored-row dict (status + prob)."""
    ko = bet.get("kickoff_ts")
    if not ko:
        return {"status": "no_kickoff"}
    family, rec, name = bet_record(bet)
    if rec is None:
        return {"status": name}
    sid = FAMILIES[family][1]
    if bet["venue"] == KALSHI:
        others = pm_records(family, _pm_events_window(sid, ko - 12 * 3600, ko + 12 * 3600))
        other_venue = POLY
    else:
        others = kalshi_records(family, _kalshi_series_window(FAMILIES[family][0], ko - 3600, ko + 4 * 86400))
        other_venue = KALSHI
    hits = [o for o in others if o.match_key == rec.match_key]
    if len(hits) != 1:
        return {"status": "no_match" if not hits else "ambiguous", "note": rec.match_key}
    c = contract_of(hits[0], name)
    if not c:
        return {"status": "no_side", "note": rec.match_key}
    prob = _price(other_venue, c[0], c[1], ko)
    if prob is None:
        return {"status": "no_price", "ref_market": c[0], "note": rec.match_key}
    return {"status": "ok", "prob": prob, "ref_venue": other_venue, "ref_market": c[0], "ref_side": c[1],
            "note": rec.match_key}


def update_cross(max_seconds: float = 240.0) -> dict:
    """Look up the other venue's kickoff line for every pregame Kalshi/
    Polymarket bet not checked yet. Time-boxed; stored so each bet is
    looked up once."""
    started = time.time()
    done = {(r["venue"], r["market"]) for r in db.list_acct_xclv()}
    rows = acct.all_ledger_rows()
    counts = defaultdict(int)
    for r in rows:
        if r["venue"] not in (KALSHI, POLY) or r.get("clv_kind") != "pregame" or not r.get("kickoff_ts"):
            continue
        if (r["venue"], r["market"]) in done:
            continue
        if r["kickoff_ts"] > time.time() - 600:
            counts["pending"] += 1
            continue
        if time.time() - started > max_seconds:
            counts["left"] += 1
            continue
        try:
            out = counterpart(r)
        except Exception as e:  # noqa: BLE001
            counts["errors"] += 1
            log.warning("cross-venue CLV failed for %s: %s", r["market"], str(e)[:200])
            continue
        db.store_acct_xclv(r["venue"], r["market"], out)
        counts[out["status"]] += 1
    return dict(counts)


def attach(rows: list[dict]) -> None:
    """refs = {venue: fair kickoff chance of your side} on every straight bet."""
    stored = {(x["venue"], x["market"]): x for x in db.list_acct_xclv()}
    for r in rows:
        if r["venue"] not in (KALSHI, POLY):
            continue
        refs = {}
        if r.get("close_fair") is not None:
            refs[r["venue"]] = r["close_fair"]
        x = stored.get((r["venue"], r["market"]))
        if x and x["status"] == "ok" and x["prob"] is not None:
            refs[x["ref_venue"]] = x["prob"]
        r["refs"] = refs


# --- Pinnacle game lines for Kalshi/Polymarket bets -----------------------------
# Which Pinnacle market a family is: (market type, period). Pinnacle's period
# 1 is the first half (football) / the first 5 innings (baseball) - checked
# against the live feed 2026-10-15. F5 winner is left out: Kalshi/Polymarket
# list it as 3-way (tie possible), Pinnacle's period-1 moneyline is 2-way.
PIN_FAMILY = {"game": ("moneyline", 0), "total": ("total", 0), "spread": ("spread", 0),
              "team_total": ("team_total", 0), "f5_total": ("total", 1), "f5_spread": ("spread", 1),
              "1h_total": ("total", 1), "1h_spread": ("spread", 1)}


def pinnacle_target(family: tuple, rec, name: str) -> dict | None:
    """The Pinnacle price that IS this bet: which market, which designation,
    which points. Pure."""
    spec = PIN_FAMILY.get(family[1])
    if not spec:
        return None
    mtype, period = spec
    out = {"sport": family[0], "away": rec.away, "home": rec.home, "mtype": mtype, "period": period,
           "tt_side": None, "points": None}
    if mtype == "moneyline":
        team = getattr(rec.sides[name], "team", None) or name
        if team not in (rec.away, rec.home):
            return None
        out["designation"] = "home" if team == rec.home else "away"
    elif mtype == "total":
        out.update(designation="over" if name == "over" else "under", points=rec.line)
    elif mtype == "spread":
        team = rec.team
        other = rec.home if team == rec.away else rec.away
        if team not in (rec.away, rec.home):
            return None
        if name == "cover":   # "TEAM wins by more than L" = TEAM -L
            out.update(designation="home" if team == rec.home else "away", points=-rec.line)
        else:                 # its NO = the other team +L
            out.update(designation="home" if other == rec.home else "away", points=rec.line)
    elif mtype == "team_total":
        if rec.team not in (rec.away, rec.home):
            return None
        out.update(tt_side="home" if rec.team == rec.home else "away",
                   designation="over" if name in ("yes", "over") else "under", points=rec.line)
    return out


def store_targets(bets: list[dict]) -> int:
    """Remember the Pinnacle target of every OPEN Kalshi/Polymarket bet (once each)."""
    have = {(t["venue"], t["market"]) for t in db.list_pin_targets()}
    n = 0
    for b in bets:
        if (b["venue"], b["market"]) in have:
            continue
        try:
            family, rec, name = bet_record(b)
        except Exception as e:  # noqa: BLE001
            log.debug("bet_record %s: %s", b["market"], e)
            continue
        t = pinnacle_target(family, rec, name) if rec is not None else None
        db.store_pin_target(b["venue"], b["market"], t)
        n += 1
    return n
