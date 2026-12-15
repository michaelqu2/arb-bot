"""
+EV screener - added 2026-11-26 (Michael: "start designing a clean dashboard
that pushes out +ev bets ... with all the sportsbooks available. use oddsjam
as a very good example ... I want everything set and ready" - ahead of buying
the SportsGameOdds subscription).

For every bet SportsGameOdds lists (moneyline, spread, total, team totals,
periods, player props - any two-way market), every sportsbook's price is
compared with the SHARP books' no-vig price for the SAME line:

  1. A bet and its opposite side are paired by SportsGameOdds' own
     `opposingOddID` (or the side swapped: home<->away, over<->under,
     yes<->no). Markets without a clean two-way pair (soccer 3-way) are
     skipped, never guessed.
  2. Each sharp book's two prices at one line -> its fair chances, margin
     removed with the power method (bot/devig.py; it measured best on this
     project's own settled legs). Sharp books at a DIFFERENT line are not
     used for that line.
  3. Fair chance = the weighted average over the sharp books at that line.
     When the book being judged is itself a sharp book, it's left out of
     its own fair price (judged only against the others).
  4. EV = fair chance x decimal odds - 1. Only EV > 0 is kept.

Detection and alerts only - nothing here places a bet. `Screener` runs it on
a background thread inside bot/dashboard.py, every SCREENER_POLL_S seconds,
when SPORTSGAMEODDS_API_KEY is set. Without a working key the page can show
DEMO data (`demo_events()`), always labelled as such.
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import threading
import time
from datetime import datetime, timezone

import requests

from . import config, db, devig, line_shift

log = logging.getLogger("arb_bot.ev_screener")

# SportsGameOdds leagueIDs. NFL/NCAAF/MLB/ATP/WTA confirmed live 2026-09;
# the rest follow SportsGameOdds' documented IDs but are UNVERIFIED until
# the subscription is active - a wrong one just returns no events (shown per
# league on the page), it can't produce a wrong price.
LEAGUES = [x.strip() for x in os.getenv(
    "SCREENER_LEAGUES",
    "NFL,NCAAF,NBA,NCAAB,WNBA,NHL,MLB,ATP,WTA,EPL,UEFA_CHAMPIONS_LEAGUE,UEFA_EUROPA_LEAGUE,LA_LIGA,BUNDESLIGA,"
    "IT_SERIE_A,FR_LIGUE_1,MLS,UFC").split(",") if x.strip()]
# Every ID above confirmed against SportsGameOdds' /leagues/ on 2026-11-26 (Pro key).
POLL_S = float(os.getenv("SCREENER_POLL_S", "60"))
# Where game lines come from (2026-11-29): "sgo" = SportsGameOdds (the original feed),
# "owls" = Owls Insight via bot/owls_feed.py. Read from .env at each poll, so switching
# back and forth needs no code change.
def source() -> str:
    v = os.getenv("SCREENER_SOURCE")
    if v is None:
        try:
            from dotenv import dotenv_values
            v = dotenv_values(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")).get("SCREENER_SOURCE")
        except Exception:  # noqa: BLE001
            v = None
    return (v or "sgo").strip().lower()
HOURS_AHEAD = float(os.getenv("SCREENER_HOURS_AHEAD", "72"))
SHARP_BOOKS = [x.strip() for x in os.getenv("SCREENER_SHARP_BOOKS", "pinnacle,circa,betonline,bookmakereu").split(",") if x.strip()]
# Pinnacle and Bookmaker.eu measured ~2x better calibrated on moneylines than
# Circa/BetOnline (bot/sharp_ingest.py, 4,696 real predictions); equal on
# spreads/totals. Weights apply to every market here - a simplification.
SHARP_WEIGHTS = {"pinnacle": 2.0, "bookmakereu": 2.0, "circa": 1.0, "betonline": 1.0}
# Pick'em apps list a flat placeholder price (+100) on every prop: it is not
# odds you can bet at, and treating it as one made ~40% of all "+EV bets" and
# ~60% of all "arbs" fake on the first live run (2026-11-26). Never used.
EXCLUDE_BOOKS = {x.strip() for x in os.getenv(
    "SCREENER_EXCLUDE_BOOKS", "underdog,prizepicks,sleeper,pick6,dabble,betr,chalkboard,parlayplay").split(",") if x.strip()}
# Exchange fees per contract = coef x P x (1 - P), the same quadratic taker
# curves this project verified for Kalshi (0.07 base; MLB series are 0.5x,
# so this is conservative there) and Polymarket US (0.06). For a California
# bettor these exchanges are most of what's left, so EV and arbs must be
# AFTER fees. Override with SCREENER_FEES=book:coef,... (ProphetX / Novig
# fees unverified -> 0 until set).
FEE_COEF = {"kalshi": 0.07, "polymarket": 0.06,
            # the +EV bot's own direct reads of the same two exchanges (bot/ev_bridge.py)
            "kalshi_bot": 0.07, "polymarket_bot": config.POLYMARKET_FEE_COEF,
            "cdna": 0.07}      # Crypto.com taker fee (bot/cdna_map.py)
# FanDuel Predicts (CME event contracts): a flat fee per $1 contract, reported
# as ~2 cents (2026-11-27; FanDuel's own fee page couldn't be read - check the
# order preview). Its prices aren't in any feed, so it's only ever priced by hand.
FLAT_FEE = {"fanduelpredicts": float(os.getenv("FANDUEL_PREDICTS_FEE", "0.02"))}
# DraftKings Predictions (2026-12-01, Michael): no odds feed carries it - prices are typed in like FanDuel Predicts'.
# Fee per contract by price, from review sites (casino.org / gamblinginsider, tiered schedule since May 2026; not from
# DraftKings itself): 1c under 20c, 2c from 20c to 96c, 1c from 97c.
TIERED_FEE = {"dkpredictions": ((0.195, 0.01), (0.965, 0.02), (1.0, 0.01))}
MANUAL_BOOKS = {"fanduelpredicts", "dkpredictions"}


def flat_fee(book: str, price: float) -> float:
    """Per-contract fee in dollars for a book that charges one (0 otherwise)."""
    for top, f in TIERED_FEE.get(book, ()):
        if price < top:
            return f
    return FLAT_FEE.get(book, 0.0)
# books the Game page offers (Michael is in California, under 21): real Kalshi / Polymarket US
# order books (the +EV bot's own prices), SportsGameOdds' copy of Kalshi, Fliff. SportsGameOdds'
# "polymarket" is polymarket.com (international), NOT Polymarket US - left out (2026-11-29).
GAME_BOOKS = {"kalshi_bot", "polymarket_bot", "kalshi", "fliff", "underdogpredict", "cdna"}
DERIVED_BOOKS = {"dkpredictions"}     # a price worked out from another book's (bot/cdna_map.py): never counted as a fair price
EXCHANGE_BOOKS = {"kalshi", "polymarket", "kalshi_bot", "polymarket_bot", "cdna", "novig", "prophetexchange"}
for _kv in filter(None, os.getenv("SCREENER_FEES", "").split(",")):
    _k, _, _v = _kv.partition(":")
    FEE_COEF[_k.strip()] = float(_v)


# Books whose FEED price already includes the taker fee. SportsGameOdds' "kalshi" price is
# Kalshi's ask + 0.07*p*(1-p): checked 2026-11-29 against 50 real Kalshi order books (41 within
# half a cent of ask + fee, 4 at the bare ask). Charging the fee again understated every Kalshi
# edge by ~1.7 pts. FEE_COEF still holds the real fee for raw order-book prices (raw=True).
PRICE_FEE_INCLUDED = {"kalshi"}


def price_fee_coef() -> dict:
    """Fee to add on top of a FEED price, per book (the page uses this)."""
    return {k: (0.0 if k in PRICE_FEE_INCLUDED else v) for k, v in FEE_COEF.items()}


def eff_decimal(book: str, dec: float, raw: bool = False) -> float:
    """Decimal odds after the exchange's fee: you pay price + fee per $1 contract.
    raw=True: `dec` is a raw order-book price (always add the fee)."""
    p = 1 / dec
    c, flat = FEE_COEF.get(book, 0.0), flat_fee(book, p)
    if book in PRICE_FEE_INCLUDED and not raw:
        c = 0.0
    if not c and not flat:
        return dec
    return 1 / (p + c * p * (1 - p) + flat)


def price_to_american(price: float) -> float:
    """A prediction-market price (0-1, e.g. 0.47 = 47 cents) as American odds."""
    if not 0 < price < 1:
        raise ValueError("price must be between 1 and 99 cents")
    return -100 * price / (1 - price) if price >= 0.5 else 100 * (1 - price) / price


# Pick'em apps (2026-11-27, Michael: "where is the underdog and all the
# fantasy pick em platform"). They're excluded from the +EV/arb boards above
# (their "+100" isn't a price), but their LINES are real: an Underdog
# "Higher 24.5" is worth taking when the sharp books' fair chance of over
# 24.5 beats the app's break-even per pick (set on the page, it depends on
# the payout table). scan_pickem() lists every pick'em line with that fair
# chance.
PICKEM_BOOKS = [x.strip() for x in os.getenv("SCREENER_PICKEM_BOOKS", "underdog,prizepicks,sleeper,pick6,dabble,betr,parlayplay").split(",") if x.strip()]
# SportsGameOdds stat id -> bot/line_shift.py stat (its distribution, fitted
# on Kalshi ladders) - only for estimating the fair chance at the app's line
# when no sharp book has that exact number. Per sport: "points"/"hits"/
# "blocks" mean different things in the NBA, NHL and MLB. Unmapped stats get
# a fair chance only at the exact same line.
PICKEM_STATS = {
    "basketball": {"points": "points", "rebounds": "rebounds", "assists": "assists", "threePointersMade": "three_points_made",
                   "points+rebounds+assists": "pts_rebs_asts", "points+rebounds": "pts_rebs", "points+assists": "pts_asts",
                   "rebounds+assists": "rebs_asts", "steals": "steals", "blocks": "blocks", "fantasyScore": "fantasy_points"},
    "football": {"receiving_yards": "receiving_yds", "rushing_yards": "rushing_yds", "receiving_receptions": "receptions",
                 "passing_yards": "passing_yds", "rushing+receiving_yards": "rush_rec_yds", "passing_touchdowns": "passing_tds",
                 "passing_attempts": "passing_att", "passing_completions": "passing_comps", "rushing_attempts": "rushing_att",
                 "fantasyScore": "fantasy_points"},
    "hockey": {"shots_onGoal": "shots", "goals": "goals", "goalie_saves": "saves", "assists": "goals",
               "goals+assists": "goals", "blocks": "blocked_shots"},
    "baseball": {"pitching_strikeouts": "strikeouts", "batting_totalBases": "total_bases", "batting_hits": "hits",
                 "batting_homeRuns": "home_runs", "batting_hits+runs+rbi": "hits_runs_rbis", "fantasyScore": "fantasy_points"},
}
_SPORT_OF = {"NBA": "basketball", "NCAAB": "basketball", "WNBA": "basketball", "NFL": "football", "NCAAF": "football",
             "NHL": "hockey", "MLB": "baseball"}

STALE_S = 15 * 60            # a book price older than this is flagged stale
DISCORD_WEBHOOK = os.getenv("SCREENER_DISCORD_WEBHOOK", "")
PUSH_MIN_EV = float(os.getenv("SCREENER_PUSH_MIN_EV", "0.03"))
PUSH_BOOKS = [x.strip() for x in os.getenv("SCREENER_PUSH_BOOKS", "").split(",") if x.strip()]
PUSH_MIN_SHARP = int(os.getenv("SCREENER_PUSH_MIN_SHARP", "2"))
PUSH_ARB_MIN = float(os.getenv("SCREENER_PUSH_ARB_MIN", "0.01"))   # arbs at >= 1% profit go to Discord too

BOOK_NAMES = {
    "draftkings": "DraftKings", "fanduel": "FanDuel", "betmgm": "BetMGM", "caesars": "Caesars",
    "williamhill": "Caesars (WH)", "espnbet": "ESPN BET", "fanatics": "Fanatics", "betrivers": "BetRivers",
    "hardrockbet": "Hard Rock", "bet365": "bet365", "pointsbet": "PointsBet", "unibet": "Unibet",
    "ballybet": "Bally Bet", "betparx": "betPARX", "fliff": "Fliff", "bovada": "Bovada", "betonline": "BetOnline",
    "mybookie": "MyBookie", "betus": "BetUS", "lowvig": "LowVig", "pinnacle": "Pinnacle", "circa": "Circa",
    "bookmakereu": "Bookmaker", "betfairexchange": "Betfair Ex", "kalshi": "Kalshi (feed copy)", "polymarket": "Polymarket intl (not US)", "kalshi_bot": "Kalshi", "polymarket_bot": "Polymarket US",
    "novig": "Novig", "prophetexchange": "ProphetX", "sporttrade": "Sporttrade", "prizepicks": "PrizePicks",
    "underdog": "Underdog single pick", "underdog_std": "Underdog entry (2+ picks)", "sleeper": "Sleeper", "betway": "Betway", "superbook": "SuperBook",
    "wynnbet": "WynnBET", "tipico": "Tipico", "betanysports": "BetAnySports", "everygame": "Everygame",
    "sugarhouse": "SugarHouse", "thescorebet": "theScore Bet", "gtbets": "GTbets", "1xbet": "1xBet", "leovegas": "LeoVegas",
    "matchbook": "Matchbook", "tab": "TAB", "tabtouch": "TABtouch", "sportsbet": "Sportsbet", "ladbrokes": "Ladbrokes",
    "coral": "Coral", "casumo": "Casumo", "betfair": "Betfair", "fanduelpredicts": "FanDuel Predicts", "dkpredictions": "DraftKings Predictions (rough est.)", "underdogpredict": "Underdog Predict", "cdna": "Crypto.com / Underdog Predict", "pick6": "DK Pick6",
}
BET_TYPES = {"ml": "Moneyline", "sp": "Spread", "ou": "Total", "yn": "Yes/No", "eo": "Even/Odd"}
PERIODS = {"game": "", "reg": "Regulation", "1h": "1st Half", "2h": "2nd Half", "1q": "1st Quarter",
           "2q": "2nd Quarter", "3q": "3rd Quarter", "4q": "4th Quarter", "1p": "1st Period", "2p": "2nd Period",
           "3p": "3rd Period", "1i": "1st Inning", "1ix5": "First 5 Innings", "1ix3": "First 3 Innings",
           "1ix7": "First 7 Innings", "1s": "1st Set", "2s": "2nd Set", "1r": "Round 1"}
_SWAP = {"home": "away", "away": "home", "over": "under", "under": "over", "yes": "no", "no": "yes",
         "even": "odd", "odd": "even"}


def book_name(book: str) -> str:
    return BOOK_NAMES.get(book) or book.replace("_", " ").title()


def american_to_decimal(a) -> float | None:
    try:
        a = float(a)
    except (TypeError, ValueError):
        return None
    if -100 < a < 100:
        return None
    return 1 + (a / 100 if a > 0 else 100 / -a)


def prob_to_american(p: float) -> float | None:
    if not p or p <= 0 or p >= 1:
        return None
    return -100 * p / (1 - p) if p >= 0.5 else 100 * (1 - p) / p


def _parse_ts(s) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def opposing_id(odd_id: str, entry: dict) -> str | None:
    if entry.get("opposingOddID"):
        return entry["opposingOddID"]
    parts = odd_id.split("-")
    if len(parts) < 5 or parts[-1] not in _SWAP:
        return None
    side = parts[-1]
    parts[-1] = _SWAP[side]
    if parts[1] == side:                     # e.g. points-home-game-ml-home
        parts[1] = _SWAP[side]
    return "-".join(parts)


def _line(entry: dict, bb: dict, bet_type: str) -> float | None:
    key = {"sp": "spread", "ou": "overUnder"}.get(bet_type)
    if key is None:
        return None
    try:
        return float(bb.get(key) if bb.get(key) is not None else entry.get("book" + key[0].upper() + key[1:]))
    except (TypeError, ValueError):
        return None


def _quotes(entry: dict, bet_type: str) -> dict:
    """{book: (american, decimal, line, updated_ts, deeplink)} for one side."""
    out = {}
    for book, bb in (entry.get("byBookmaker") or {}).items():
        if book in EXCLUDE_BOOKS or not isinstance(bb, dict) or bb.get("available") is False:
            continue
        dec = american_to_decimal(bb.get("odds"))
        if dec is None:
            continue
        out[book] = (float(bb["odds"]), dec, _line(entry, bb, bet_type),
                     _parse_ts(bb.get("lastUpdatedAt")), bb.get("deeplink"))
    return out


def _player_name(event: dict, pid: str) -> str:
    p = (event.get("players") or {}).get(pid) or {}
    name = p.get("name") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x)
    if name:
        return name
    bits = [b for b in pid.split("_") if not b.isdigit()]
    return " ".join(b.title() for b in bits[:-1] or bits)


def _team(event: dict, side: str) -> str:
    names = ((event.get("teams") or {}).get(side) or {}).get("names") or {}
    return names.get("long") or names.get("medium") or names.get("short") or side.title()


def event_links(event: dict) -> dict:
    """{book: URL of this game's page at that book} - SportsGameOdds'
    event-level `links.bookmakers` (documented; the fallback when a price has
    no bet-slip `deeplink`)."""
    links = ((event.get("links") or {}).get("bookmakers")) or {}
    return {k: v for k, v in links.items() if isinstance(v, str) and v.startswith("http")}


def describe(event: dict, odd_id: str, entry: dict, line: float | None) -> tuple[str, str]:
    """(market label, selection label) for one side."""
    parts = odd_id.split("-")
    stat, entity, period, bet_type, side = (parts + [""] * 5)[:5] if len(parts) == 5 else (
        parts[0], "-".join(parts[1:-3]), parts[-3], parts[-2], parts[-1])
    per = PERIODS.get(period, period.upper())
    stat_label = stat.replace("_", " ").replace("+", " + ").title()
    is_player = entity not in ("home", "away", "all", "")
    who = (_player_name(event, entity) if is_player else _team(event, entity) if entity in ("home", "away") else "")
    market = entry.get("marketName") or " ".join(x for x in (
        who if is_player else "", per, stat_label if stat != "points" or is_player else "",
        BET_TYPES.get(bet_type, bet_type)) if x)
    if bet_type == "ml":
        sel = _team(event, side) if side in ("home", "away") else side.title()
    elif bet_type == "sp":
        sel = f"{_team(event, side)} {line:+g}" if line is not None else _team(event, side)
    elif bet_type == "ou":
        prefix = f"{who} " if who else ""
        unit = f" {stat_label}" if is_player else ""
        sel = f"{prefix}{side.title()} {line:g}{unit}" if line is not None else f"{prefix}{side.title()}"
    else:
        sel = f"{who + ' ' if who else ''}{side.title()}"
    if per and per not in market:
        market = f"{per} {market}"
    return market, sel


def _venue(book: str) -> str:
    """kalshi_bot -> kalshi: the bot's direct read of an exchange vs the feed's copy."""
    return book[:-4] if book.endswith("_bot") else book


def scan_event(event: dict, sharp_books=None, now: float | None = None, weights=None,
               keep_books=()) -> tuple[list[dict], int]:
    """All +EV bets in one SportsGameOdds event. Returns (bets, lines compared).
    Prices at `keep_books` are returned even when not +EV (the bot's prices,
    for the comparison summary). Pure."""
    sharp_books = SHARP_BOOKS if sharp_books is None else sharp_books
    weights = SHARP_WEIGHTS if weights is None else weights
    now = time.time() if now is None else now
    odds = event.get("odds") or {}
    status = event.get("status") or {}
    start = _parse_ts(status.get("startsAt"))
    live = bool(status.get("live") or status.get("started"))
    if status.get("ended") or status.get("cancelled"):
        return [], 0
    league = event.get("leagueID") or ""
    title = f"{_team(event, 'away')} @ {_team(event, 'home')}" if event.get("teams") else event.get("eventID", "")
    links = event_links(event)
    bets, compared, done = [], 0, set()
    for odd_id, entry in odds.items():
        opp_id = opposing_id(odd_id, entry)
        if not opp_id or opp_id not in odds or (opp_id, odd_id) in done:
            continue
        done.add((odd_id, opp_id))
        parts = odd_id.split("-")
        bet_type = parts[-2] if len(parts) >= 5 else ""
        if bet_type not in ("ml", "sp", "ou", "yn", "eo"):
            continue
        qa, qb = _quotes(entry, bet_type), _quotes(odds[opp_id], bet_type)
        # sharp fair chances per line pair, per sharp book
        sharp_fair, sharp_upd, holds, mkt_fair, ex_fair = {}, {}, {}, {}, {}
        for book in qa:
            if book not in qb:
                continue
            a, b = qa[book], qb[book]
            pa = devig.power_two_way(1 / a[1], 1 / b[1])
            if pa is None:
                continue
            holds[book] = 1 / a[1] + 1 / b[1] - 1
            if book in sharp_books:
                sharp_fair.setdefault((a[2], b[2]), {})[book] = pa
                # a two-way price is only as fresh as its older side
                sharp_upd[book] = min(a[3], b[3]) if a[3] and b[3] else None
            elif book not in PICKEM_BOOKS and book not in DERIVED_BOOKS and not bad_two_way(book, holds[book]):
                mkt_fair.setdefault((a[2], b[2]), {})[book] = pa
            if book in EXCHANGE_BOOKS and SHARP_MIN_HOLD <= holds[book] <= 0.15:
                ex_fair.setdefault((a[2], b[2]), {})[book] = pa   # wider: only to ask whether exchanges agree
        if not sharp_fair:
            continue
        for side_id, mine, other, ent, flip in ((odd_id, qa, qb, entry, False), (opp_id, qb, qa, odds[opp_id], True)):
            for book, (am, dec, line, upd, link) in mine.items():
                if book not in other:
                    continue
                key = (line, other[book][2]) if not flip else (other[book][2], line)
                raw = {k: v for k, v in sharp_fair.get(key, {}).items() if k != book}
                if not raw:
                    continue
                mkt = {k: v for k, v in mkt_fair.get(key, {}).items() if k != book}
                fairs, dropped, chk = sharp_check(raw, holds, mkt, flip=flip, live=live)
                if not fairs:
                    continue
                xflag = exchanges_disagree(book, fairs, {k: v for k, v in ex_fair.get(key, {}).items() if k != book}, qa, qb, flip)
                if xflag:
                    chk["flags"].append(xflag)
                compared += 1
                w = {k: weights.get(k, 1.0) for k in fairs}
                pa = sum(fairs[k] * w[k] for k in fairs) / sum(w.values())
                p = 1 - pa if flip else pa
                edec = eff_decimal(book, dec)
                ev = p * edec - 1
                if ev <= 0 and book not in keep_books:
                    continue
                market, sel = describe(event, side_id, ent, line)
                others = {bk: q[0] for bk, q in mine.items() if q[2] == line and bk != book}
                # the other side of the same bet (at the matching line), so the
                # page can show both sides' prices and value side by side
                opp_line = other[book][2]
                opp_ent = odds[odd_id] if flip else odds[opp_id]
                opp_side_id = odd_id if flip else opp_id
                opp_quotes = {bk: q[0] for bk, q in other.items() if q[2] == opp_line}
                sh_ages = [now - sharp_upd[k] if sharp_upd.get(k) else None for k in fairs]
                fl = (lambda v: 1 - v if flip else v)
                # every sharp book behind this price, both of its sides, its
                # margin and whether it was used - for the page's check table
                sharp_detail = {}
                for k, v in raw.items():
                    sharp_detail[k] = {"odds": mine[k][0], "opp_odds": other[k][0], "hold": holds.get(k),
                                       "fair": fl(v), "used": k in fairs, "reason": dropped.get(k)}
                book_hold = 1 / dec + 1 / other[book][1] - 1
                flags = list(chk["flags"])
                if book_hold < SHARP_MIN_HOLD:
                    flags.append(f"{book_name(book)}'s own two sides add up to {1 + book_hold:.1%} - "
                                 "one of its prices is probably stale or about to move")
                bets.append({
                    "key": f"{event.get('eventID')}|{side_id}|{line}|{book}",
                    "bet_key": f"{event.get('eventID')}|{side_id}|{line}",
                    "event_id": event.get("eventID"), "league": league, "event": title,
                    "start_ts": start, "live": live, "market": market, "selection": sel,
                    "odd_id": side_id, "bet_type": bet_type, "line": line,
                    "book": book, "book_name": book_name(book), "odds": am, "decimal": dec,
                    "fair_p": p, "fair_odds": prob_to_american(p), "ev": ev,
                    "kelly": ev / (edec - 1) if edec > 1 else None, "eff_decimal": edec,
                    "sharp_books": {k: (1 - v if flip else v) for k, v in fairs.items()},
                    "n_sharp": len(fairs), "updated_ts": upd,
                    "stale": bool(upd and now - upd > STALE_S), "deeplink": link, "event_link": links.get(book),
                    # SportsGameOdds' Kalshi price folded into the Kalshi book (bot/ev_bridge.merge_kalshi)
                    "feed_copy": bool((((odds.get(side_id) or {}).get("byBookmaker") or {}).get(book) or {}).get("feedCopy")),
                    "others": others, "is_sharp_book": book in sharp_books,
                    "sharp_age_s": None if None in sh_ages else max(sh_ages),   # oldest sharp quote behind the fair price
                    "sharp_detail": sharp_detail, "book_hold": book_hold,
                    "mkt_p": None if chk["mkt_p"] is None else fl(chk["mkt_p"]), "n_mkt": chk["n_mkt"],
                    "mkt_books": {k: fl(v) for k, v in mkt.items()},
                    "check": {"ok": not flags, "flags": flags},
                    "opp": {"selection": describe(event, opp_side_id, opp_ent, opp_line)[1], "line": opp_line,
                            "fair_p": 1 - p, "prices": opp_quotes},
                })
    return bets, compared


def _two_way(qa: dict, qb: dict, book: str):
    """(line, devigged over-chance) for one book quoting both sides at the
    same line, else None."""
    if book not in qa or book not in qb:
        return None
    a, b = qa[book], qb[book]
    if a[2] is None or a[2] != b[2]:
        return None
    pa = devig.power_two_way(1 / a[1], 1 / b[1])
    return None if pa is None else (a[2], pa)


# A sharp book's own two-way margin outside this range means one of its two
# prices is stale or broken (2026-11-27, Michael: "every odds agree except
# 1 sharp book which has really bad odds ... check the other side").
SHARP_MAX_HOLD = float(os.getenv("SCREENER_SHARP_MAX_HOLD", "0.10"))
SHARP_MIN_HOLD = -0.005
SHARP_PROP_OLD_S = float(os.getenv("SCREENER_SHARP_PROP_OLD_S", "60"))
# A non-sharp book's price counts as "the market" only from a sane two-way: an exchange with one
# real side and one empty one (2026-11-30: Polymarket Xavier Worthy 19.5 at -108 / -4900 "said"
# 7.6% while every book said 50%) has no fair price in it.
MKT_MAX_HOLD = float(os.getenv("SCREENER_MKT_MAX_HOLD", "0.10"))
# 2026-12-01, measured on 1,900 live over/unders: an exchange with under 4% between its sides sits ~0.8 pt from the books' middle (0-2%
# of them 4+ pts off); at 10-12% 65% are 4+ pts off and 12%+ 80%, nearly all toward the under. Was 10%.
MKT_MAX_HOLD_EXCHANGE = float(os.getenv("SCREENER_MKT_MAX_HOLD_EXCHANGE", "0.04"))
# a pick'em fair price ignores a book this much older than the newest one at the number, while 3+ others remain
SCAN_STALE_S = 240.0    # book prices older than this (last full scan) are never used for a pick'em pick
PICKEM_OLD_S = 900


def bad_two_way(book: str, hold: float) -> str | None:
    """Why this book's own two sides can't be devigged into a fair price, or None. Pure."""
    if hold < SHARP_MIN_HOLD:
        return f"its two sides add up to {1 + hold:.1%} (under 100%), so one side is stale"
    cap = MKT_MAX_HOLD_EXCHANGE if book in EXCHANGE_BOOKS or book in ("matchbook", "betfairexchange", "sporttrade") else MKT_MAX_HOLD
    return f"{hold:.1%} gap between its two sides, too wide to mean anything" if hold > cap else None
# A sharp book whose fair chance is this far (probability points) from BOTH the
# other sharp books and the rest of the market is a lone outlier and dropped.
SHARP_OUTLIER = float(os.getenv("SCREENER_SHARP_OUTLIER", "0.04"))


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def sharp_check(fairs: dict, holds: dict, mkt: dict, tol: float = SHARP_OUTLIER, flip: bool = False,
                live: bool = False) -> tuple[dict, dict, dict]:
    """Sanity-check the sharp books behind one fair price. `fairs` {book: fair
    chance}, `holds` {book: its own two-way margin}, `mkt` {book: devigged
    chance} for every other (non-sharp) book at the same line.

    A sharp book is dropped when its two sides don't make a sane market
    (margin under -0.5% = one side stale; over SHARP_MAX_HOLD), or when it is
    a LONE outlier: more than `tol` from the other sharp books AND from the
    rest of the market (or, with no market to ask, from at least 2 other
    sharp books). Sharp books that move together away from the soft books are
    kept - that's the edge, not an error. If every sharp book would be
    dropped as an outlier, none is (it's a split, flagged instead).
    `flip`: write the reasons in terms of the OTHER side (1 - p).
    `live`: in play the books update at different moments and the odd one out is
    often the one that moved FIRST, so outliers are only flagged, never dropped.
    Returns (kept, dropped {book: reason}, info {mkt_p, n_mkt, flags}). Pure."""
    f = (lambda v: 1 - v) if flip else (lambda v: v)
    dropped = {}
    for k in fairs:
        h = holds.get(k)
        if h is None:
            continue
        if h < SHARP_MIN_HOLD:
            dropped[k] = f"its two sides add up to {1 + h:.1%} (under 100%), so one side is stale"
        elif h > SHARP_MAX_HOLD:
            dropped[k] = f"{h:.1%} margin, too wide to trust"
    cand = {k: v for k, v in fairs.items() if k not in dropped}
    mkt_p = _median(mkt.values()) if len(mkt) >= 2 else None
    outl = {}
    for k, v in cand.items():
        others = [x for kk, x in cand.items() if kk != k]
        if not others:
            continue
        med = _median(others)
        if abs(v - med) <= tol:
            continue
        if mkt_p is not None:
            if abs(v - mkt_p) > tol:
                outl[k] = (f"says {f(v):.1%} vs {f(med):.1%} at the other sharp books and {f(mkt_p):.1%} "
                           f"across {len(mkt)} other books")
        elif len(others) >= 2:
            outl[k] = f"says {f(v):.1%} vs {f(med):.1%} at the other sharp books"
    flags = []
    if outl and len(outl) < len(cand) and not live:
        dropped.update(outl)
        cand = {k: v for k, v in cand.items() if k not in outl}
    elif outl and live:
        flags += [f"{book_name(k)} {why} (in play - may just have moved first)" for k, why in outl.items()]
    if len(cand) >= 2 and max(cand.values()) - min(cand.values()) > tol:
        lo, hi = sorted((f(min(cand.values())), f(max(cand.values()))))
        flags.append(f"the sharp books disagree ({lo:.1%} to {hi:.1%})")
    if cand and mkt_p is not None:
        fair = sum(cand.values()) / len(cand)
        if abs(fair - mkt_p) > tol and len(cand) == 1:
            flags.append(f"only 1 sharp book, and the other {len(mkt)} books say {f(mkt_p):.1%} vs its {f(fair):.1%}")
    return cand, dropped, {"mkt_p": mkt_p, "n_mkt": len(mkt), "flags": flags}


# Exchanges: two of them agreeing is strong evidence (2026-11-30: Browns +4.5 at Circa -110 while
# Kalshi and Polymarket US both had ~40c - Circa's number was the stale one).


def exchanges_disagree(book: str, fairs: dict, mkt: dict, qa: dict, qb: dict, flip: bool,
                       tol: float = SHARP_OUTLIER) -> str | None:
    """A bet at an exchange whose fair price rests on ONE sharp book, where this exchange and
    another exchange agree with each other (within `tol`) and both differ from that sharp book
    by more than `tol` -> a flag (the lone sharp price is probably stale), else None.
    `mkt`: the other books' devigged chances (this book excluded). Pure."""
    if len(fairs) != 1 or book not in EXCHANGE_BOOKS or book not in qa or book not in qb:
        return None
    own = devig.power_two_way(1 / qa[book][1], 1 / qb[book][1])
    sharp_book, sp = next(iter(fairs.items()))
    if own is None or abs(own - sp) <= tol:
        return None
    agree = [k for k, v in mkt.items() if k in EXCHANGE_BOOKS and abs(v - own) <= tol and abs(v - sp) > tol]
    if not agree:
        return None
    f = (lambda v: 1 - v) if flip else (lambda v: v)
    return (f"only 1 sharp book ({book_name(sharp_book)} {f(sp):.1%}); {book_name(book)} and "
            f"{', '.join(book_name(k) for k in agree)} both say about {f(own):.1%} - its price is probably stale")


PICKEM_NEED_EDGE = {"3+": 0.02, "1-2": 0.04, "nearby": 0.05, "1-sided": 0.04}   # edge to demand per pick, by how it was priced

# One-sided prices (an over with no under: FanDuel / DraftKings / Caesars / BetMGM alternate ladders, anytime TD,
# double-double) - 2026-12-07. Fitted that day on 1,433 live one-sided prices against the other books' two-way
# fair price at the same number: fair = implied x ratio, the ratio by book and implied chance (points = the
# middle of each fitted group). Median miss 1.1 pts, 90% within 3.2 pts - about as close as two books agree.
# Fitted on one day's live board: re-fit as more data comes in (the pick test records the basis "1-sided").
ONE_SIDED_RATIO = {
    "fanduel": [(0.083, 0.975), (0.137, 0.963), (0.238, 0.952), (0.357, 0.885), (0.446, 0.911), (0.548, 0.900), (0.649, 0.905)],
    "draftkings": [(0.077, 1.000), (0.143, 0.936), (0.250, 0.929), (0.337, 0.910), (0.441, 0.943), (0.562, 0.898), (0.653, 0.901)],
    "caesars": [(0.083, 0.784), (0.154, 0.761), (0.247, 0.873), (0.344, 0.904), (0.452, 0.920), (0.554, 0.922), (0.634, 0.916), (0.714, 0.885)],
    "betmgm": [(0.078, 0.919), (0.154, 0.864), (0.235, 0.929), (0.351, 0.922), (0.455, 0.924), (0.535, 0.916), (0.615, 0.908)],
    "": [(0.083, 0.965), (0.143, 0.909), (0.244, 0.911), (0.345, 0.906), (0.448, 0.922), (0.545, 0.917), (0.632, 0.906), (0.712, 0.885)],
}


# Used only where both sides are 20-80%: long shots (anytime goal for a defenseman, a 1st-half TD at 5%) are where
# one-sided prices carry the most margin and the fit the least certainty - on the first live check every one-sided
# "edge" over 2% was such a long shot paying x7-x30 (2026-12-07), and long-shot overs already failed in the pick test.
ONE_SIDED_RANGE = (0.20, 0.80)


def one_sided_fair(book: str, implied: float) -> float | None:
    """Fair chance from a one-sided price's implied chance (ONE_SIDED_RATIO, linear between the fitted points,
    flat past the ends, never above the implied chance). None outside 3-90% (not fitted there). Pure."""
    if not 0.03 <= implied <= 0.90:
        return None
    t = ONE_SIDED_RATIO.get(book) or ONE_SIDED_RATIO[""]
    if implied <= t[0][0]:
        r = t[0][1]
    elif implied >= t[-1][0]:
        r = t[-1][1]
    else:
        i = next(j for j in range(len(t) - 1) if t[j][0] <= implied <= t[j + 1][0])
        w = (implied - t[i][0]) / (t[i + 1][0] - t[i][0])
        r = t[i][1] + w * (t[i + 1][1] - t[i][1])
    return implied * min(r, 1.0)


def _alt_prices(entry: dict, ln: float, skip) -> tuple[dict, dict]:
    """A book's alternate lines at exactly `ln` (entry["alts"], bot/owls_books.py): ({book: devigged over chance}
    for two-way ones with a sane margin, {book: fair over chance} for one-sided overs). Pure."""
    two, one = {}, {}
    for book, rows in (entry.get("alts") or {}).items():
        if book in skip or book in EXCLUDE_BOOKS:
            continue
        for r in rows:
            if r[0] != ln:
                continue
            do, du = american_to_decimal(r[1]), american_to_decimal(r[2]) if r[2] is not None else None
            if do is None:
                continue
            if du is not None:
                if bad_two_way(book, 1 / do + 1 / du - 1) is None and (p := devig.power_two_way(1 / do, 1 / du)) is not None:
                    two[book] = p
            elif (p := one_sided_fair(book, 1 / do)) is not None:
                one[book] = p
    return two, one
PICKEM_NEARBY_SHRINK = 1.0   # lines 6+, small jump: no pull (refit 2026-12-04, see nearby_trust)


NHL_NEARBY = (0.05, 0.97, 0.45)    # (edge bar, highest chance, largest jump) for NHL nearby estimates - see nearby_trust


def nearby_trust(jump: float, line: float, league: str = ""):
    """(how much of the converted move away from 50% to keep, edge to demand, highest chance allowed) for a price
    moved from a nearby number, or None to not use it.

    Refit 2026-12-04 (tools/nearby_fit.py; Michael: "more accurate for estimate line") on every graded pick'em-lab
    line with NO book at the app's number (789 lines, 25 games), against what happened:
      - lines 6+: the plain converted estimate was, if anything, too CAUTIOUS (said 56%, hit 62%; said 65%, hit 68%)
        - the old pull toward 50% (x0.88 / x0.80) threw real information away, so it's gone for small jumps;
        big jumps (20+ pts) still run a little high (said 66%, hit 58%) and keep x0.85;
      - lines 2-6: right up to ~75%, above that high (said 83%, hit 65%): x0.9, capped at 75%;
      - lines under 2: too confident (said 75%, hit 67%; 83% -> 71%): x0.6, capped at 70% - a count of 0-2 depends
        on playing time more than any shape captures.
    Still a small sample; re-run tools/nearby_fit.py as the lab grows. Pure."""
    if league.upper() == "NHL":
        # NHL (2026-12-04, first graded NHL lines via bot/nhl_stats.py, 27 games): the plain conversion (Poisson-like
        # counts) matched what happened - points said 85% hit 90%, shots 72% -> 75%, and the books at the number within
        # ~2 pts. The NBA-fitted pull toward 50% and the 70-75% cap below made NHL's lopsided lines (assists 1.5 when books
        # sit at 0.5) look like 30% long shots that were really ~5-10%: the page's NHL nearby picks said 35%, hit 26%,
        # returned ~-20% (70 picks). So NHL keeps the whole conversion; long-shot sides still read slightly high, hence
        # the 5% bar.
        bar, cap, max_jump = NHL_NEARBY
        return (1.0, bar, cap) if jump < max_jump and line >= 1 else None
    if jump >= 0.35 or line < 1:          # 0.5 lines: never from a nearby number (2026-12-04, see pickem_fair)
        return None
    if line < 2:
        return 0.60, 0.08, 0.70
    if line < 6:
        return (0.90, 0.05, 0.75) if jump < 0.20 else (0.80, 0.06, 0.75)
    return (PICKEM_NEARBY_SHRINK, 0.04, 0.85) if jump < 0.20 else (0.85, 0.05, 0.80)


NEARBY_YARDS_MIN_LINE = 10.0
QB_RUSH_STEP = 0.045    # a quarterback's rush yards at low numbers: chance per yard (see qb_rush_nearby)


def passers(event: dict) -> set[str]:
    """Player ids the books list passing props for = the game's quarterbacks. Pure."""
    return {k.split("-")[1] for k in (event.get("odds") or {}) if k.split("-")[0].startswith("passing") and k.count("-") >= 3}


def qb_rush_nearby(ls_stat: str | None, line: float, qb: bool) -> bool:
    """Price a quarterback's rush yards under 10 from a nearby number with a flat step per yard instead of
    bot/line_shift.py's shape (2026-12-04, Michael: "yes" after the Bryce Young check). In 160 past NFL games with a
    QB rush-yards line at 12.5 or lower (Owls history, tools in the scratchpad), each single yard from about -3 to 15
    happened in ~5% of games (11% ended negative, from kneel-downs), so one yard moved the chance +5.0 pts; the fitted
    shape gave +8.7 on average and +18 at 2.5 -> 1.5. Used at 4.5 pts (cautious), at most 2 yards away. Non-QBs at low
    numbers moved only +1.1 per yard (88 games) - they stay unpriced. Pure."""
    s = (ls_stat or "").lower()
    return qb and "rush" in s and ("yds" in s or "yard" in s) and line < NEARBY_YARDS_MIN_LINE


def nearby_ok(ls_stat: str | None, line: float) -> bool:
    """No nearby estimate for a yards stat under 10 (2026-12-04, Michael on Bryce Young over 1.5 rush yards, priced from
    FanDuel + DraftKings at 2.5: "are you sure the line still good"). The yards shapes in bot/line_shift.py were fitted on
    running backs' / receivers' ladders (whole, non-negative counts). A quarterback's or a seldom-used player's yards
    can be negative (kneel-downs, losses) and pile up near 0, so one yard at 1.5-2.5 isn't the ~18-pt step the shape
    gives. Untested: 3 graded NFL low-number rush-yard lines in the lab. Agreement between books checks their own price
    at THEIR number, not the step to the app's number. Pure."""
    s = (ls_stat or "").lower()
    return not (("yds" in s or "yard" in s) and line < NEARBY_YARDS_MIN_LINE)


def nearby_estimate(raw: float, jump: float, line: float, league: str = ""):
    """(over chance, edge to demand) from the raw converted nearby estimate, or None. Pure."""
    t = nearby_trust(jump, line, league)
    if not t:
        return None
    keep, bar, cap = t
    p = 0.5 + keep * (raw - 0.5)
    return min(max(p, 1 - cap), cap), bar


SINGLE_BOOK_CAP = 0.60      # one book alone: a side from 60% up is pulled in ...
SINGLE_BOOK_KEEP = 0.25     # ... keeping a quarter of the part above 60% (max 3.75 pts, at 65%) ...
SINGLE_BOOK_TOP = 0.75      # ... tapering back to no change at 75%: only where it was measured


def single_book_adjust(p_over: float) -> float:
    """One book alone at the number. Measured 2026-12-02 on near-50/50 props: one book saying a side
    was ~65% (60-70%) hit ~61%. So a side from 60% to 65% keeps a quarter of the part above 60%
    (65% -> 61.25%), and the pull tapers back to zero at 75%. Long shots (a side at 75%+, e.g. a
    player to score at 19%) are left alone: the test had none, and pulling them toward 50% invented
    huge fake edges (found the same day: every NHL goalscorer showed ~32%). Pure."""
    side = max(p_over, 1 - p_over)
    if side <= SINGLE_BOOK_CAP or side >= SINGLE_BOOK_TOP:
        return p_over
    peak = (1 - SINGLE_BOOK_KEEP) * 0.05                      # 3.75 pts at 65%
    cut = (1 - SINGLE_BOOK_KEEP) * (side - SINGLE_BOOK_CAP) if side <= 0.65 else peak * (SINGLE_BOOK_TOP - side) / (SINGLE_BOOK_TOP - 0.65)
    side -= cut
    return side if p_over >= 0.5 else 1 - side


def pickem_fair(entry: dict, under: dict, ln: float, ls_stat: str | None, is_player: bool,
                sharp_books=None, weights=None, league: str = "", is_qb: bool = False) -> dict:
    """Fair chance of OVER `ln` for one SportsGameOdds over/under pair:
      1. sharp books quoting that exact line (devigged, weighted average);
      2. else sharp books at another line, moved to `ln` with
         bot/line_shift.py's fitted distribution (`estimated`; player game
         props of a mapped stat only, never beyond its 1.5-sd limit);
      3. separately `p_over_mkt`: the average of every other (non-sharp,
         non-pick'em) book at exactly `ln` - for props no sharp book lists.
    Pure."""
    sharp_books = SHARP_BOOKS if sharp_books is None else sharp_books
    weights = SHARP_WEIGHTS if weights is None else weights
    qa, qb = _quotes(entry, "ou"), _quotes(under, "ou")
    sharp_at = {k: v for k in sharp_books if (v := _two_way(qa, qb, k))}
    others = {k: v for k in qa if k not in sharp_books and k not in PICKEM_BOOKS and k not in DERIVED_BOOKS and (v := _two_way(qa, qb, k))}
    mkt_dropped = {k: why for k in others if (why := bad_two_way(k, 1 / qa[k][1] + 1 / qb[k][1] - 1))}
    others = {k: v for k, v in others.items() if k not in mkt_dropped}
    upd = {k: min(qa[k][3] or 0, qb[k][3] or 0) for k in others if others[k][0] == ln}
    newest = max(upd.values(), default=0)
    for k in sorted(upd, key=upd.get):
        if upd[k] and newest - upd[k] > PICKEM_OLD_S and sum(1 for j in others if others[j][0] == ln) > 3:
            mkt_dropped[k] = f"its price is {(newest - upd[k]) / 60:.0f} minutes older than the newest one"
            others = {j: v for j, v in others.items() if j != k}
    # 2026-12-02 (dropping SportsGameOdds): Owls' Pinnacle props are 1-3+ min behind. A sharp prop price older than
    # the newest regular book's at the same number by more than SHARP_PROP_OLD_S is left out (never a fake edge).
    if is_player and newest:
        for k in [k for k, v in sharp_at.items() if v[0] == ln]:
            t = min(qa[k][3] or 0, qb[k][3] or 0)
            if t and newest - t > SHARP_PROP_OLD_S:
                mkt_dropped[k] = f"sharp price {(newest - t) / 60:.1f} min older than the regular books'"
                sharp_at.pop(k)
    # 2026-12-07: a book whose main line is another number but which also lists the app's exact number as an
    # alternate line - that exact two-way price is better than moving its main line there
    alt_two, alt_one = _alt_prices(entry, ln, set(PICKEM_BOOKS) | DERIVED_BOOKS | set(mkt_dropped))
    for k, p in alt_two.items():
        if k in sharp_books and (k not in sharp_at or sharp_at[k][0] != ln):
            sharp_at[k] = (ln, p)
        elif k not in sharp_books and (k not in others or others[k][0] != ln):
            others[k] = (ln, p)
    fairs = {k: v[1] for k, v in sharp_at.items() if v[0] == ln}
    mkt = {k: v[1] for k, v in others.items() if v[0] == ln}
    holds = {k: 1 / qa[k][1] + 1 / qb[k][1] - 1 for k in fairs}
    fairs, dropped, chk = sharp_check(fairs, holds, mkt) if fairs else ({}, {}, {"flags": []})
    # every book quoting ANOTHER number, its price moved to `ln` (small moves only)
    moved, jumps = {}, {}
    qb_rush = is_player and qb_rush_nearby(ls_stat, ln, is_qb)
    if qb_rush:
        for k, (l2, p2) in {**sharp_at, **others}.items():
            if l2 != ln and abs(l2 - ln) <= 2.0:
                q = p2 + QB_RUSH_STEP * (l2 - ln)
                if 0.05 <= q <= 0.95:
                    moved[k] = q
                    jumps[k] = abs(q - p2)
    elif ls_stat and is_player:
        for k, (l2, p2) in {**sharp_at, **others}.items():
            if l2 != ln and abs(l2 - ln) <= max(1.0, 0.2 * ln):
                q = line_shift.prob_at_line(p2, l2, ln, "higher", ls_stat)
                if q is not None and 0.05 <= q <= 0.95:
                    moved[k] = q
                    jumps[k] = abs(q - p2)          # how far the conversion moved this book's chance
    estimated = False
    if not fairs and ls_stat and is_player and not qb_rush and nearby_ok(ls_stat, ln):
        for k, (l2, p2) in sharp_at.items():
            # small moves only: on live data (2026-11-27) bigger ones, mostly
            # from one book's alternate lines, produced 85-100% "fair" chances
            if abs(l2 - ln) > max(1.0, 0.2 * ln):
                continue
            q = line_shift.prob_at_line(p2, l2, ln, "higher", ls_stat)
            if q is not None and 0.05 <= q <= 0.95:
                fairs[k] = q
        estimated = bool(fairs)
    p_over = None
    if fairs:
        w = {k: weights.get(k, 1.0) for k in fairs}
        p_over = sum(fairs[k] * w[k] for k in fairs) / sum(w.values())
    # The fair price (2026-12-02, tools/pickem_accuracy.py on ~4,800 graded props from the pick'em lab,
    # mostly NBA): every book at the app's exact number, plain average - sharp, regular and exchanges.
    # On props the sharp books were no more accurate than the regular books (same 944 props), and
    # "everyone" beat the regular books alone slightly. Two measured corrections:
    #   - ONE book alone saying a side is 60%+ overstated it (said 65% avg, hit 61%): above 60% only a
    #     quarter of the extra counts (single_book_adjust);
    #   - no book at the number, only nearby numbers moved to it (bot/line_shift.py): well calibrated
    #     in the lab but a little too confident (slope ~0.88), so pulled 12% toward 50% - and it gets
    #     the highest edge bar. (The 2026-11-30 backtest found Pinnacle-at-another-number poor when it
    #     disagreed with the books at the number; here it's only used when NO book is at the number.)
    # Each line also carries the edge to demand for how it was priced (PICKEM_NEED_EDGE).
    at = {**(fairs if not estimated else {}), **mkt}
    best, basis = None, None
    # 0.5 lines need 2+ books at the number (2026-12-04, Michael: "if below 2 line is bad adjust them"): in the pick
    # test, 0.5 lines priced by ONE book at 2%+ shown were -14.5% at kickoff (-19..-10, 82 picks; mostly overs on
    # "1+" props a single book prices loosely), while 0.5 lines with 2+ books held (+0.4%) and 1.5 lines were fine.
    if ln < 1 and len(at) == 1 and is_player:
        at = {}
    if at:
        best = sum(at.values()) / len(at)
        if len(at) == 1:
            best = single_book_adjust(best)
        basis = "3+" if len(at) >= 3 else "1-2"
    # No two-way price at the number: one-sided prices there (ONE_SIDED_RATIO), from 2+ books. One book's
    # ladder alone isn't used: the one-book correction was measured on two-way prices, and on the first live
    # check it turned BetMGM's 34.8% alone into a 38.5% "edge" (2026-12-07).
    one = {k: v for k, v in alt_one.items() if k not in at and ONE_SIDED_RANGE[0] <= v <= ONE_SIDED_RANGE[1]}
    if not at and len(one) >= 2:
        best = sum(one.values()) / len(one)
        basis = "1-sided"
    nearby = None
    if basis:                     # priced from one-sided prices at the number: no nearby estimate
        pass
    elif not at and moved and qb_rush:
        nearby = (1.0, PICKEM_NEED_EDGE.get("nearby_qb", 0.05), 0.85)
        best = min(max(sum(moved.values()) / len(moved), 0.15), 0.85)
        basis = "nearby"
    elif not at and moved and is_player and nearby_ok(ls_stat, ln):
        nearby = nearby_trust(sum(jumps.values()) / len(jumps), ln, league)
        if nearby:
            best = nearby_estimate(sum(moved.values()) / len(moved), sum(jumps.values()) / len(jumps), ln, league)[0]
            basis = "nearby"
    return {"p_over_best": best, "n_best": len(at), "best_books": at if basis != "1-sided" else one,
            "n_one": len(one), "one_books": one,
            "fair_basis": basis, "need_edge": nearby[1] if basis == "nearby" else PICKEM_NEED_EDGE.get(basis),
            "nearby_jump": sum(jumps.values()) / len(jumps) if basis == "nearby" else None,
            "nearby_keep": nearby[0] if basis == "nearby" else None,
            # which books a nearby estimate came from (2026-12-04, Michael: "shows the line estimated from such sportsbook"):
            # book -> [its own number, its over chance there, that chance converted to the app's number]
            "nearby_src": {k: [v[0], round(v[1], 4), round(moved[k], 4)] for k, v in {**sharp_at, **others}.items() if k in moved}
                          if basis == "nearby" else None,
            "spread_best": max(at.values()) - min(at.values()) if len(at) >= 2 else None,
            "best_upd": {k: round(min(qa[k][3] or 0, qb[k][3] or 0)) for k in at if k in qa and k in qb},
            "p_over": p_over, "n_sharp": len(fairs), "estimated": estimated, "sharp_books": fairs,
            "sharp_dropped": dropped, "check_flags": chk["flags"],
            # every book's own over/under price at exactly this line
            "book_odds": {k: [qa[k][0], qb[k][0]] for k in qa
                          if k in qb and k not in PICKEM_BOOKS and qa[k][2] == ln and qb[k][2] == ln},
            "sharp_lines": {k: v[0] for k, v in sharp_at.items()},
            "p_over_mkt": sum(mkt.values()) / len(mkt) if mkt else None, "n_mkt": len(mkt), "mkt_books": mkt,
            "mkt_dropped": mkt_dropped, "moved": moved,
            # every sane two-way: book -> [line, devigged over chance] (bot/pickem_lab.py; not sent to the page)
            "quotes": {k: [v[0], round(v[1], 4)] for k, v in {**sharp_at, **others}.items()}, "ls_stat": ls_stat}


def stat_label(stat: str) -> str:
    """'receiving_longestReception' -> 'Receiving Longest Reception'."""
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", stat).replace("_", " ").replace("+", " + ")
    return " ".join(w[:1].upper() + w[1:] for w in s.split(" ") if w).replace(" + ", " + ")


def _ou_pairs(event: dict):
    """(odd_id, over entry, under entry, stat, period, entity) for every
    over/under pair in an event."""
    odds = event.get("odds") or {}
    for odd_id, entry in odds.items():
        parts = odd_id.split("-")
        if len(parts) < 5 or parts[-2] != "ou" or parts[-1] != "over":
            continue
        opp_id = opposing_id(odd_id, entry)
        under = odds.get(opp_id) if opp_id else None
        if under:
            yield odd_id, entry, under, parts[0], parts[-3], "-".join(parts[1:-3])


def _event_info(event: dict) -> dict:
    status = event.get("status") or {}
    title = f"{_team(event, 'away')} @ {_team(event, 'home')}" if event.get("teams") else event.get("eventID", "")
    return {"event_id": event.get("eventID"), "league": event.get("leagueID") or "", "event": title,
            "start_ts": _parse_ts(status.get("startsAt")), "live": bool(status.get("live") or status.get("started")),
            "over": bool(status.get("ended") or status.get("cancelled"))}


def scan_pickem(event: dict, sharp_books=None, now: float | None = None, weights=None, skip_apps=()) -> list[dict]:
    """Every pick'em-app line SportsGameOdds lists in one event (no prices -
    their "+100" is a placeholder), with the fair chance of over/under at
    that line (`pickem_fair`). Apps in `skip_apps` are left out (Underdog,
    when its own board - with real per-pick payouts - is available). Pure."""
    now = time.time() if now is None else now
    info = _event_info(event)
    if info.pop("over"):
        return []
    sport_stats = PICKEM_STATS.get(_SPORT_OF.get(info["league"], ""), {})
    links = event_links(event)
    out = []
    qbs = passers(event)
    for odd_id, entry, under, stat, period, entity in _ou_pairs(event):
        bb_o, bb_u = entry.get("byBookmaker") or {}, under.get("byBookmaker") or {}
        apps = {}
        for app in PICKEM_BOOKS:
            x = bb_o.get(app) or bb_u.get(app)
            if not isinstance(x, dict) or x.get("available") is False:
                continue
            ln = _line(entry, x, "ou")
            if ln is not None:
                apps[app] = (ln, x, app in bb_o and bb_o[app].get("available") is not False,
                             app in bb_u and bb_u[app].get("available") is not False)
        is_player = entity not in ("home", "away", "all", "")
        ls_stat = sport_stats.get(stat) if period == "game" else None
        for app, (ln, x, has_over, has_under) in apps.items():
            if app in skip_apps:
                continue
            fair = pickem_fair(entry, under, ln, ls_stat, is_player, sharp_books, weights, league=event.get("leagueID") or "",
                               is_qb=entity in qbs)
            if fair["p_over"] is None and fair["p_over_mkt"] is None:
                continue
            market, _ = describe(event, odd_id, entry, ln)
            upd = _parse_ts(x.get("lastUpdatedAt"))
            out.append({**info, **fair,
                "key": f"{info['event_id']}|{odd_id[:-5]}|{app}", "prop_key": f"{info['event_id']}|{odd_id[:-5]}",
                "odd_id": odd_id, "bet_type": "ou", "market": market,
                "player": _player_name(event, entity) if is_player else "",
                "stat": stat_label(stat), "period": PERIODS.get(period, period.upper()),
                "book": app, "book_name": book_name(app), "line": ln, "has_over": has_over, "has_under": has_under,
                "mult_over": None, "mult_under": None, "source": "sportsgameodds",
                "apps": {a: v[0] for a, v in apps.items()},
                "updated_ts": upd, "stale": bool(upd and now - upd > STALE_S),
                "deeplink": x.get("deeplink"), "event_link": links.get(app)})
    return out


def _arb_line_match(bet_type: str, la, lb) -> bool:
    """Do side A at line la and side B at line lb cover every outcome exactly?
    Spread: B's own number is minus A's (home -3.5 / away +3.5). Total: the
    same number. Moneyline / yes-no: no line."""
    if bet_type == "sp":
        return la is not None and lb is not None and abs(la + lb) < 1e-9
    if bet_type == "ou":
        return la is not None and lb is not None and abs(la - lb) < 1e-9
    return la is None and lb is None


def scan_arbs(event: dict, now: float | None = None) -> list[dict]:
    """Sportsbook arbitrage in one SportsGameOdds event: the best price on
    each side of a two-way bet, at books that may differ, adding up to less
    than 100% implied. Staking each side in proportion to 1/decimal odds pays
    the same whichever side wins. Pure.

    Only exactly matching lines pair (a spread -3.5 with +3.5, a total 47.5
    with 47.5); different numbers would leave a gap (a "middle"), which is
    not a guaranteed profit. Exchange commissions (Kalshi, Polymarket, Novig,
    ProphetX...) are NOT taken off - the page says so."""
    now = time.time() if now is None else now
    odds = event.get("odds") or {}
    status = event.get("status") or {}
    if status.get("ended") or status.get("cancelled"):
        return []
    start = _parse_ts(status.get("startsAt"))
    live = bool(status.get("live") or status.get("started"))
    league = event.get("leagueID") or ""
    title = f"{_team(event, 'away')} @ {_team(event, 'home')}" if event.get("teams") else event.get("eventID", "")
    links = event_links(event)
    arbs, done = [], set()
    for odd_id, entry in odds.items():
        opp_id = opposing_id(odd_id, entry)
        if not opp_id or opp_id not in odds or (opp_id, odd_id) in done:
            continue
        done.add((odd_id, opp_id))
        parts = odd_id.split("-")
        bet_type = parts[-2] if len(parts) >= 5 else ""
        if bet_type not in ("ml", "sp", "ou", "yn", "eo"):
            continue
        qa, qb = _quotes(entry, bet_type), _quotes(odds[opp_id], bet_type)
        by_line_a, by_line_b = {}, {}
        for book, q in qa.items():
            by_line_a.setdefault(q[2], []).append((book, q))
        for book, q in qb.items():
            by_line_b.setdefault(q[2], []).append((book, q))
        for la, a_quotes in by_line_a.items():
            for lb, b_quotes in by_line_b.items():
                if not _arb_line_match(bet_type, la, lb):
                    continue
                best_a = max(a_quotes, key=lambda x: eff_decimal(x[0], x[1][1]))
                best_b = max(b_quotes, key=lambda x: eff_decimal(x[0], x[1][1]))
                implied = 1 / eff_decimal(best_a[0], best_a[1][1]) + 1 / eff_decimal(best_b[0], best_b[1][1])
                if implied >= 1:
                    continue
                # the bot's direct read and the feed's copy of the SAME exchange
                # can't make an arb: one of them is just older
                if _venue(best_a[0]) == _venue(best_b[0]):
                    continue
                legs = []
                for (book, (am, dec, line, upd, link)), side_id, ent, all_q in (
                        (best_a, odd_id, entry, a_quotes), (best_b, opp_id, odds[opp_id], b_quotes)):
                    market, sel = describe(event, side_id, ent, line)
                    legs.append({"book": book, "book_name": book_name(book), "odds": am, "decimal": dec,
                                 "line": line, "selection": sel, "odd_id": side_id,
                                 "bet_key": f"{event.get('eventID')}|{side_id}|{line}",
                                 "eff_decimal": eff_decimal(book, dec),
                                 "share": (1 / eff_decimal(book, dec)) / implied, "updated_ts": upd,
                                 "stale": bool(upd and now - upd > STALE_S), "deeplink": link,
                                 "event_link": links.get(book),
                                 "others": {bk: q[0] for bk, q in all_q}})
                upds = [lg["updated_ts"] for lg in legs if lg["updated_ts"]]
                arbs.append({
                    "key": f"{event.get('eventID')}|{odd_id}|{la}|{best_a[0]}|{best_b[0]}",
                    "event_id": event.get("eventID"), "league": league, "event": title,
                    "start_ts": start, "live": live, "market": describe(event, odd_id, entry, la)[0],
                    "bet_type": bet_type, "odd_id": odd_id, "line": la,
                    "implied": implied, "profit": 1 / implied - 1, "legs": legs,
                    "books": [best_a[0], best_b[0]], "updated_ts": min(upds) if upds else None,
                    "stale": any(lg["stale"] for lg in legs),
                })
    return arbs


# --- fetching -------------------------------------------------------------------

def fetch_league(league: str, hours_ahead: float = HOURS_AHEAD) -> list[dict]:
    from . import sharp_odds_client as sgo
    now = datetime.now(timezone.utc)
    params = {"leagueID": league, "oddsAvailable": "true", "limit": 100,
              "startsBefore": datetime.fromtimestamp(now.timestamp() + hours_ahead * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}  # format proven live by bot/book_backtest.py
    events, cursor = [], None
    for _ in range(20):
        page = sgo._get("/events/", {**params, "cursor": cursor})
        events += page.get("data") or []
        cursor = page.get("nextCursor")
        if not cursor:
            break
    return events


def _reload_key() -> None:
    """Pick up a key added to .env after the tracker started (no restart needed)."""
    try:
        from dotenv import dotenv_values
        key = (dotenv_values(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")).get("SPORTSGAMEODDS_API_KEY")
               or os.environ.get("SPORTSGAMEODDS_API_KEY") or "").strip()
    except Exception:  # noqa: BLE001
        return
    if key:
        config.SPORTSGAMEODDS_API_KEY = key


def _owls_plan() -> dict | None:
    """Owls plan usage for the pages (switch_plan = time to move to Hall of Fame)."""
    if source() != "owls":
        return None
    try:
        from bot import owls_client
        return owls_client.status()
    except Exception:
        return None


def key_status() -> dict:
    """Is the feed's key set and working, and on which plan?"""
    if source() == "owls":
        from . import owls_feed
        return owls_feed.key_status()
    _reload_key()
    if not config.SPORTSGAMEODDS_API_KEY:
        return {"ok": False, "reason": "no_key", "message": "No SPORTSGAMEODDS_API_KEY in .env yet."}
    try:
        r = requests.get("https://api.sportsgameodds.com/v2/account/usage/",
                         headers={"x-api-key": config.SPORTSGAMEODDS_API_KEY}, timeout=15)
        data = r.json() if "json" in (r.headers.get("content-type") or "") else {}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": "unreachable", "message": str(e)[:200]}
    if r.status_code != 200 or not data.get("success", True):
        return {"ok": False, "reason": "rejected",
                "message": str(data.get("error") or f"HTTP {r.status_code}")[:200]}
    d = data.get("data") or {}
    return {"ok": True, "tier": d.get("tier"), "limits": d.get("rateLimits")}


# --- logged bets (screener_bets) -------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS screener_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    logged_ts REAL NOT NULL,
    bet_key TEXT NOT NULL,             -- event|oddID|line (same bet at any book)
    event_id TEXT, league TEXT, event TEXT, start_ts REAL,
    market TEXT, selection TEXT, book TEXT,
    odds REAL NOT NULL,                -- American odds you got
    stake REAL,
    fair_p REAL,                       -- sharp no-vig chance when logged
    ev REAL,
    close_fair_p REAL,                 -- last sharp no-vig chance before the start
    close_ts REAL,
    result TEXT,                       -- 'win' | 'loss' | 'push' | NULL (open)
    demo INTEGER NOT NULL DEFAULT 0,
    arb_key TEXT                       -- both legs of one logged arbitrage share it
);
"""


def _ensure() -> None:
    with db.get_conn() as conn:
        conn.executescript(_SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(screener_bets)")}
        # settled_ts / final_score / graded ('auto' from the final score, 'manual' from the W/L/P
        # buttons) and close_odds (your book's own price at the same line, last before the
        # start) added 2026-12-02 so logged bets grade themselves and show in the Bet Tracker.
        for col, typ in (("arb_key", "TEXT"), ("settled_ts", "REAL"), ("final_score", "TEXT"),
                         ("graded", "TEXT"), ("close_odds", "REAL")):
            if col not in cols:
                conn.execute(f"ALTER TABLE screener_bets ADD COLUMN {col} {typ}")


def log_bet(bet: dict, stake: float | None, odds: float | None = None, demo: bool = False) -> int:
    _ensure()
    am = float(odds) if odds is not None else bet["odds"]
    dec = american_to_decimal(am)
    if dec is None:
        raise ValueError("odds must be American odds, e.g. -110 or +150")
    with db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO screener_bets (logged_ts, bet_key, event_id, league, event, start_ts, market, selection,"
            " book, odds, stake, fair_p, ev, demo) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), bet["bet_key"], bet.get("event_id"), bet.get("league"), bet.get("event"),
             bet.get("start_ts"), bet.get("market"), bet.get("selection"), bet.get("book"), am, stake,
             bet.get("fair_p"), bet["fair_p"] * dec - 1 if bet.get("fair_p") else None, int(demo)))
        return cur.lastrowid


def bet_from_snapshot(b: dict) -> dict | None:
    """A bet the page sent itself (its price left the board, or it was picked from the fair-price
    list): only the fields log_bet needs, checked. None if it isn't usable."""
    key = str(b.get("bet_key") or "")
    ev_id, odd, _, bt = _parse_key(key)
    if not ev_id or bt not in ("ml", "sp", "ou", "yn", "eo") or not b.get("book"):
        return None
    try:
        fair = float(b["fair_p"]) if b.get("fair_p") not in (None, "") else None
        start = float(b["start_ts"]) if b.get("start_ts") not in (None, "") else None
    except (TypeError, ValueError):
        return None
    if fair is not None and not 0 < fair < 1:
        fair = None
    s = lambda k: str(b.get(k) or "")[:200]  # noqa: E731
    return {"bet_key": key, "event_id": ev_id, "league": s("league"), "event": s("event"), "start_ts": start,
            "market": s("market"), "selection": s("selection"), "book": s("book"), "fair_p": fair,
            "odds": b.get("odds")}


def log_arb(arb: dict, legs: list[dict], demo: bool = False) -> list[int]:
    """Log both legs of an arbitrage. `legs` = [{odds, stake}] in the arb's
    leg order (the odds you actually got, the stake you actually placed)."""
    _ensure()
    if len(legs) != 2:
        raise ValueError("an arb has two legs")
    tag = f"{arb['key']}|{time.time():.3f}"
    ids = []
    for leg, mine in zip(arb["legs"], legs):
        am = float(mine.get("odds") if mine.get("odds") not in (None, "") else leg["odds"])
        if american_to_decimal(am) is None:
            raise ValueError("odds must be American odds, e.g. -110 or +150")
        stake = float(mine["stake"]) if mine.get("stake") not in (None, "") else None
        with db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO screener_bets (logged_ts, bet_key, event_id, league, event, start_ts, market, selection,"
                " book, odds, stake, fair_p, ev, demo, arb_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,?)",
                (time.time(), leg["bet_key"], arb.get("event_id"), arb.get("league"), arb.get("event"),
                 arb.get("start_ts"), arb.get("market"), leg["selection"], leg["book"], am, stake, int(demo), tag))
            ids.append(cur.lastrowid)
    return ids


def list_bets() -> list[dict]:
    _ensure()
    return db._acct_select("SELECT * FROM screener_bets ORDER BY logged_ts DESC")


def set_result(bet_id: int, result: str | None) -> None:
    """Your own W/L/P (overrides the automatic grade; clearing it lets the automatic grade
    run again)."""
    if result not in ("win", "loss", "push", None):
        raise ValueError("result must be win, loss, push or empty")
    _ensure()
    with db.get_conn() as conn:
        conn.execute("UPDATE screener_bets SET result = ?, graded = ?, settled_ts = ? WHERE id = ?",
                     (result, "manual" if result else None, time.time() if result else None, bet_id))


def _parse_key(bet_key: str):
    """'event|oddID|line' -> (event_id, odd_id, line, bet_type)."""
    ev, odd, line = (bet_key.split("|") + ["", "", ""])[:3]
    try:
        ln = float(line) if line not in ("", "None") else None
    except ValueError:
        ln = None
    parts = odd.split("-")
    return ev, odd, ln, (parts[3] if len(parts) == 5 else "")


def settle_logged(now: float | None = None, fetch=None) -> int:
    """Grade your logged bets from the final score (the simulation's own grader,
    bot/screener_sim.grade) once their game should be over. A result you set by hand is
    never overwritten. Push/void both count as push (stake back)."""
    from . import screener_sim
    _ensure()
    now = time.time() if now is None else now
    rows = db._acct_select("SELECT * FROM screener_bets WHERE result IS NULL AND demo = 0 "
                           "AND COALESCE(start_ts, logged_ts) < ?", (now - 2 * 3600,))
    if not rows:
        return 0
    fetch = fetch or screener_sim.fetch_results
    ids = sorted({_parse_key(r["bet_key"])[0] for r in rows} - {""})
    events = {}
    for i in range(0, len(ids), 25):
        try:
            for e in fetch(ids[i:i + 25]):
                events[e.get("eventID")] = e
        except Exception:  # noqa: BLE001 - try again next round
            log.exception("logged-bet settle fetch failed")
    n = 0
    with db.get_conn() as conn:
        for r in rows:
            ev_id, odd, line, bt = _parse_key(r["bet_key"])
            ev = events.get(ev_id)
            if not ev or not bt:
                continue
            res, txt = screener_sim.grade({"odd_id": odd, "line": line, "bet_type": bt}, ev)
            if res in ("void", "unresolvable"):
                res = "push" if res == "void" else None
            if res:
                conn.execute("UPDATE screener_bets SET result = ?, graded = 'auto', settled_ts = ?, final_score = ? "
                             "WHERE id = ? AND result IS NULL", (res, now, txt, r["id"]))
                n += 1
    return n


def ledger_rows() -> list[dict]:
    """Your logged sportsbook bets as Bet Tracker rows (bot/account_sync.py's row shape):
    venue = the book, origin 'manual', CLV against the sharp kickoff price ('No-vig') and your
    own book's last price before the start ('Same book', when it was quoted). Demo bets left out."""
    try:
        _ensure()
        bets = db._acct_select("SELECT * FROM screener_bets WHERE demo = 0")
    except Exception:  # noqa: BLE001
        log.exception("logged bets unreadable")
        return []
    sport = {"NCAAF": "CFB", "NCAAB": "NCAAB", "ATP": "Tennis", "WTA": "Tennis"}
    kind = {"ml": "moneyline", "sp": "spread", "ou": "total", "yn": "game prop", "eo": "game prop"}
    out = []
    for b in bets:
        dec = american_to_decimal(b["odds"])
        if not dec:
            continue
        stake = b["stake"] or 0.0
        _, odd, line, bt = _parse_key(b["bet_key"])
        res = b["result"]
        status = "open" if not res else "settled"
        payout = stake * dec if res == "win" else stake if res == "push" else 0.0
        pnl = None if not res else payout - stake
        entry = 1 / dec
        pre = b["start_ts"] is None or b["logged_ts"] < b["start_ts"]
        close_dec = american_to_decimal(b["close_odds"]) if b.get("close_odds") else None
        close_book = 1 / close_dec if close_dec else None
        fair = b["close_fair_p"]
        row = {
            "venue": b["book"], "market": f"sb{b['id']}", "event": b["event"],
            "label": f"{b['selection']} · {b['market']}" + (f" · {b['event']}" if b.get("event") else ""),
            "sport": sport.get(b["league"] or "", b["league"] or "Other"),
            "type": "player prop" if odd.split("-")[1:2] and odd.split("-")[1] not in GAME_ENTITIES else kind.get(bt, "other"),
            "origin": "manual", "status": status, "first_ts": b["logged_ts"],
            "close_ts": b["settled_ts"] or (b["logged_ts"] if res else None), "n_fills": 1, "side": "yes",
            "qty": stake * dec, "avg_price": entry, "single_side": True, "cost": stake, "proceeds": 0.0,
            "payout": payout, "fees": 0.0, "pnl": pnl, "open_qty": stake * dec if not res else 0.0,
            "at_risk": stake if not res else 0.0, "result": res, "american_odds": b["odds"],
            "logged_bet_id": b["id"], "graded": b.get("graded"), "final_score": b.get("final_score"),
            "kickoff_ts": b["start_ts"], "line": line,
            "clv_kind": None, "clv_entry": None, "close_ask": None, "close_fair": None, "clv_pts": None,
            "clv_pct": None, "clv_ev": None, "clv_stake": None, "clv_gross": None, "clv_fees": None,
            "clv_status": "not_checked" if fair is None else "ok",
        }
        if fair is not None and stake > 0:
            row.update({"clv_kind": "pregame" if pre else "live", "clv_entry": entry,
                        "close_ask": close_book if close_book is not None else fair, "close_fair": fair,
                        "clv_pts": fair - entry, "clv_pct": fair / entry - 1, "clv_gross": stake * dec * fair - stake,
                        "clv_fees": 0.0, "clv_ev": stake * dec * fair - stake, "clv_stake": stake,
                        "refs": {"pinnacle": fair}})
        out.append(row)
    return out


def delete_bet(bet_id: int) -> None:
    _ensure()
    with db.get_conn() as conn:
        conn.execute("DELETE FROM screener_bets WHERE id = ?", (bet_id,))


def fair_by_bet_key(events: list[dict], sharp_books=None) -> dict:
    """{bet_key: sharp no-vig chance} for EVERY two-way bet at every line the
    sharp books quote (not only +EV ones) - for closing-line updates."""
    sharp_books = SHARP_BOOKS if sharp_books is None else sharp_books
    out = {}
    for ev in events:
        odds = ev.get("odds") or {}
        for odd_id, entry in odds.items():
            opp = opposing_id(odd_id, entry)
            if not opp or opp not in odds:
                continue
            bt = odd_id.split("-")[-2] if odd_id.count("-") >= 4 else ""
            qa, qb = _quotes(entry, bt), _quotes(odds[opp], bt)
            vals = {}
            for b in sharp_books:
                if b in qa and b in qb:
                    p = devig.power_two_way(1 / qa[b][1], 1 / qb[b][1])
                    if p is not None:
                        vals.setdefault(qa[b][2], []).append((p, SHARP_WEIGHTS.get(b, 1.0)))
            for line, ps in vals.items():
                out[f"{ev.get('eventID')}|{odd_id}|{line}"] = sum(p * w for p, w in ps) / sum(w for _, w in ps)
    return out


KALSHI_LEG_FAIR_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "kalshi_leg_fair.json")


def kalshi_leg_fairs(events: list[dict], quotes: list[dict], sharp_books=None, venue: str = "kalshi_bot") -> dict:
    """{Kalshi ticker: {"p_yes", "n_sharp", "books", "event_id", "odd_id", "line", "live"}}: the
    sharp books' no-vig chance (power method, same weights as everywhere) that each Kalshi market
    matched to a game settles YES - at exactly that market's line. For bot/combo_watch.py, which
    prices combo legs with it (2026-12-02). Pure."""
    sharp_books = SHARP_BOOKS if sharp_books is None else sharp_books
    by_ev = {e.get("eventID"): e for e in events}
    same = lambda a, b: (a is None and b is None) or (a is not None and b is not None and abs(float(a) - float(b)) < 1e-6)  # noqa: E731
    out = {}
    for q in quotes:
        tk = q.get("ref")
        if q.get("venue") != venue or not tk or tk in out or q.get("side") not in ("yes", "no", "long", "short"):
            continue
        ev = by_ev.get(q.get("event_id"))
        odds = (ev or {}).get("odds") or {}
        entry = odds.get(q.get("odd_id"))
        opp = opposing_id(q["odd_id"], entry) if entry else None
        if not opp or opp not in odds:
            continue
        bt = q["odd_id"].split("-")[-2] if q["odd_id"].count("-") >= 4 else ""
        qa, qb = _quotes(entry, bt), _quotes(odds[opp], bt)
        ps = {}
        for b in sharp_books:
            if b in qa and b in qb and same(qa[b][2], q.get("line")):
                p = devig.power_two_way(1 / qa[b][1], 1 / qb[b][1])
                if p is not None:
                    ps[b] = p
        alt = False
        if not ps and q.get("line") is not None:
            # no sharp main line at this number: the sharp books' ALTERNATE line at exactly it (Pinnacle's, from
            # bot/owls_pinnacle._add_alts) - 2026-12-13, so alternate Kalshi spread / total rungs get a fair price too
            for b, rows in (entry.get("alts") or {}).items():
                if b not in sharp_books:
                    continue
                for r in rows:
                    if r[2] is not None and same(r[0], q.get("line")):
                        da, db = american_to_decimal(r[1]), american_to_decimal(r[2])
                        if da and db and (p := devig.power_two_way(1 / da, 1 / db)) is not None:
                            ps[b], alt = p, True
        if not ps:
            continue
        p = sum(v * SHARP_WEIGHTS.get(b, 1.0) for b, v in ps.items()) / sum(SHARP_WEIGHTS.get(b, 1.0) for b in ps)
        st = ev.get("status") or {}
        # p_yes = chance the market's YES (Kalshi) / LONG (Polymarket) side wins
        out[tk] = {"p_yes": p if q["side"] in ("yes", "long") else 1 - p, "n_sharp": len(ps), "books": sorted(ps), "alt": alt,
                   "event_id": q.get("event_id"), "odd_id": q["odd_id"], "line": q.get("line"),
                   "live": bool(st.get("live") or st.get("started"))}
    return out


PM_LEG_FAIR_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "pm_leg_fair.json")


def save_kalshi_leg_fairs(events: list[dict], quotes: list[dict], now: float) -> int:
    """Kalshi legs -> data/kalshi_leg_fair.json (bot/combo_watch.py); Polymarket US legs, keyed by market slug with
    p_yes = the LONG side's chance -> data/pm_leg_fair.json (bot/pm_combo_watch.py, 2026-12-13)."""
    n = 0
    for venue, path in (("kalshi_bot", KALSHI_LEG_FAIR_FILE), ("polymarket_bot", PM_LEG_FAIR_FILE)):
        legs = kalshi_leg_fairs(events, quotes, venue=venue)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"ts": now, "legs": legs}, f)
        os.replace(tmp, path)
        n += len(legs)
    return n


GAME_ENTITIES = ("home", "away", "all")


def fair_lines(events: list[dict], sharp_books=None, now: float | None = None) -> list[dict]:
    """Every game-level two-way market (moneyline, spread, total, yes/no; no
    player props) with both sides' sharp no-vig chances at every line the
    sharp books quote - the price check for books that aren't in the feed
    (FanDuel Predicts). One row per market line. Pure."""
    sharp_books = SHARP_BOOKS if sharp_books is None else sharp_books
    now = time.time() if now is None else now
    out = []
    for ev in events:
        status = ev.get("status") or {}
        if status.get("ended") or status.get("cancelled"):
            continue
        odds = ev.get("odds") or {}
        title = f"{_team(ev, 'away')} @ {_team(ev, 'home')}" if ev.get("teams") else ev.get("eventID", "")
        done = set()
        for odd_id, entry in odds.items():
            parts = odd_id.split("-")
            if len(parts) != 5 or parts[1] not in GAME_ENTITIES or parts[3] not in ("ml", "sp", "ou", "yn"):
                continue
            opp = opposing_id(odd_id, entry)
            if not opp or opp not in odds or (opp, odd_id) in done:
                continue
            done.add((odd_id, opp))
            bt = parts[3]
            qa, qb = _quotes(entry, bt), _quotes(odds[opp], bt)
            by_line: dict = {}
            for b in sharp_books:
                if b in qa and b in qb:
                    p = devig.power_two_way(1 / qa[b][1], 1 / qb[b][1])
                    if p is not None:
                        by_line.setdefault((qa[b][2], qb[b][2]), {})[b] = p
            for (la, lb), fairs in by_line.items():
                w = {k: SHARP_WEIGHTS.get(k, 1.0) for k in fairs}
                pa = sum(fairs[k] * w[k] for k in fairs) / sum(w.values())
                market, sel_a = describe(ev, odd_id, entry, la)
                sel_b = describe(ev, opp, odds[opp], lb)[1]
                ref = {bk: {"a": qa[bk][0] if bk in qa and qa[bk][2] == la else None,
                            "b": qb[bk][0] if bk in qb and qb[bk][2] == lb else None}
                       for bk in ("kalshi_bot", "polymarket_bot", "cdna")}     # raw prices (before fees) from the exchanges themselves
                out.append({
                    "key": f"{ev.get('eventID')}|{odd_id}|{la}", "event_id": ev.get("eventID"),
                    "league": ev.get("leagueID") or "", "event": title, "start_ts": _parse_ts(status.get("startsAt")),
                    "live": bool(status.get("live") or status.get("started")), "market": market, "bet_type": bt,
                    "a": {"odd_id": odd_id, "line": la, "selection": sel_a, "fair_p": pa,
                          "bet_key": f"{ev.get('eventID')}|{odd_id}|{la}"},
                    "b": {"odd_id": opp, "line": lb, "selection": sel_b, "fair_p": 1 - pa,
                          "bet_key": f"{ev.get('eventID')}|{opp}|{lb}"},
                    "n_sharp": len(fairs), "sharp_books": fairs, "ref": ref,
                })
    order = {"ml": 0, "sp": 1, "ou": 2, "yn": 3}
    out.sort(key=lambda r: (r["start_ts"] or 9e18, r["event"], r["a"]["odd_id"].split("-")[2] != "game",
                            r["a"]["odd_id"].split("-")[2], order.get(r["bet_type"], 9), -r["n_sharp"], r["market"]))
    return out


def update_closes(fair: dict, now: float | None = None, events_by_id: dict | None = None) -> int:
    """Logged bets whose game hasn't started: store the latest sharp chance - the last one
    before the start is the closing line (CLV) - and, when the events are given, your own
    book's latest price at the same line (the "Same book" CLV)."""
    _ensure()
    now = time.time() if now is None else now
    n = 0
    with db.get_conn() as conn:
        rows = conn.execute("SELECT id, bet_key, start_ts, book FROM screener_bets WHERE demo = 0").fetchall()
        for bid, key, start, book in rows:
            if start is not None and now >= start:
                continue
            if key in fair:
                conn.execute("UPDATE screener_bets SET close_fair_p = ?, close_ts = ? WHERE id = ?", (fair[key], now, bid))
                n += 1
            if events_by_id:
                ev_id, odd, line, bt = _parse_key(key)
                entry = ((events_by_id.get(ev_id) or {}).get("odds") or {}).get(odd)
                q = _quotes(entry, bt).get(book) if entry else None
                if q and ((q[2] is None and line is None) or (q[2] is not None and line is not None and abs(q[2] - line) < 1e-6)):
                    conn.execute("UPDATE screener_bets SET close_odds = ? WHERE id = ?", (q[0], bid))
    return n


def bet_clv(b: dict) -> float | None:
    """CLV in chance points: closing sharp chance - the chance your odds implied."""
    dec = american_to_decimal(b["odds"])
    if b.get("close_fair_p") is None or not dec:
        return None
    return b["close_fair_p"] - 1 / dec


# --- demo data ----------------------------------------------------------------------

def demo_events(now: float | None = None, seed: int | None = None) -> list[dict]:
    """Made-up events in SportsGameOdds' shape, so the page can be tried
    before the subscription. Prices drift slowly with time. NOT real odds."""
    now = time.time() if now is None else now
    rnd = random.Random(seed if seed is not None else int(now // 60))
    books = ["pinnacle", "circa", "bookmakereu", "betonline", "draftkings", "fanduel", "betmgm", "caesars",
             "espnbet", "fanatics", "betrivers", "hardrockbet", "bet365", "bovada", "fliff", "novig"]
    games = [("NFL", "Buffalo Bills", "Kansas City Chiefs"), ("NFL", "Detroit Lions", "Green Bay Packers"),
             ("NBA", "Boston Celtics", "Milwaukee Bucks"), ("NBA", "Denver Nuggets", "Los Angeles Lakers"),
             ("NHL", "Edmonton Oilers", "Colorado Avalanche"), ("NCAAF", "Ohio State Buckeyes", "Michigan Wolverines"),
             ("NCAAB", "Duke Blue Devils", "North Carolina Tar Heels"), ("EPL", "Arsenal", "Liverpool")]
    players = {0: [("JOSH_ALLEN_1_NFL", "Josh Allen", "passing_yards", 245.5)],
               2: [("JAYSON_TATUM_1_NBA", "Jayson Tatum", "points", 27.5)]}     # by game index

    def am(p):
        return round(prob_to_american(min(max(p, 0.03), 0.97)))

    def two(pa, vig, noise):
        qa = pa + rnd.uniform(-noise, noise)
        return am(qa * (1 + vig / 2)), am((1 - qa) * (1 + vig / 2))

    events = []
    for i, (lg, away, home) in enumerate(games):
        start = now + (i + 1) * 3 * 3600
        markets = [("points-home-game-ml-home", "points-away-game-ml-away", None, rnd.uniform(0.35, 0.7)),
                   ("points-home-game-sp-home", "points-away-game-sp-away", round(rnd.uniform(-7, 7)) + 0.5, 0.5),
                   ("points-all-game-ou-over", "points-all-game-ou-under", round(rnd.uniform(40, 225)) + 0.5, 0.5)]
        for pid, _n, stat, ln in players.get(i, []):
            markets.append((f"{stat}-{pid}-game-ou-over", f"{stat}-{pid}-game-ou-under", ln, 0.5))
        odds = {}
        for a_id, b_id, line, pa in markets:
            bt = a_id.split("-")[-2]
            ent_a, ent_b = {"oddID": a_id, "opposingOddID": b_id, "byBookmaker": {}}, {"oddID": b_id, "opposingOddID": a_id, "byBookmaker": {}}
            for bk in books:
                sharp = bk in ("pinnacle", "circa", "bookmakereu", "betonline")
                # soft books mostly track the market; now and then one lags (where +EV and arbs come from)
                noise = 0.004 if sharp else (0.04 if rnd.random() < 0.12 else 0.012)
                x, y = two(pa, 0.03 if sharp else rnd.uniform(0.045, 0.08), noise)
                upd = datetime.fromtimestamp(now - rnd.uniform(5, 900), timezone.utc).isoformat()
                qa = {"odds": f"{x:+d}", "lastUpdatedAt": upd, "available": True}
                qb = {"odds": f"{y:+d}", "lastUpdatedAt": upd, "available": True}
                if bt == "sp":
                    qa["spread"], qb["spread"] = f"{line:g}", f"{-line:g}"
                if bt == "ou":
                    qa["overUnder"] = qb["overUnder"] = f"{line:g}"
                ent_a["byBookmaker"][bk], ent_b["byBookmaker"][bk] = qa, qb
            if bt == "ou" and not a_id.startswith("points-all"):
                # pick'em apps: a flat +100 placeholder, sometimes a half point off the sharp line
                for app in ("underdog", "prizepicks"):
                    pl = {"odds": "+100", "available": True, "overUnder": f"{line + rnd.choice((0, 0, -1, 1)):g}",
                          "lastUpdatedAt": datetime.fromtimestamp(now - rnd.uniform(5, 600), timezone.utc).isoformat()}
                    ent_a["byBookmaker"][app], ent_b["byBookmaker"][app] = pl, dict(pl)
            odds[a_id], odds[b_id] = ent_a, ent_b
        events.append({"eventID": f"DEMO{i}", "leagueID": lg,
                       "status": {"startsAt": datetime.fromtimestamp(start, timezone.utc).isoformat()},
                       "teams": {"away": {"names": {"long": away}}, "home": {"names": {"long": home}}},
                       "players": {pid: {"name": n} for pid, n, _s, _l in players.get(i, [])},
                       "odds": odds})
    return events


# --- the running screener ------------------------------------------------------------

def _push_discord(bets: list[dict]) -> None:
    lines = []
    for b in bets[:10]:
        when = datetime.fromtimestamp(b["start_ts"]).strftime("%a %-I:%M%p") if b.get("start_ts") else ""
        lines.append(f"**+{b['ev'] * 100:.1f}% EV** · {b['book_name']} **{b['odds']:+.0f}** · {b['selection']} "
                     f"({b['market']}) · {b['event']} · {b['league']} {when} · fair {b['fair_odds']:+.0f}, "
                     f"{b['n_sharp']} sharp book{'s' if b['n_sharp'] != 1 else ''}")
    requests.post(DISCORD_WEBHOOK, json={"content": "\n".join(lines)[:1900]}, timeout=10)


def select_push(bets: list[dict], pushed: set, min_ev: float = PUSH_MIN_EV, books=None,
                min_sharp: int = PUSH_MIN_SHARP) -> list[dict]:
    """New bets worth pushing: EV >= min_ev, enough sharp books, not stale,
    not started, at one of `books` (all when empty), not pushed before. Pure."""
    books = PUSH_BOOKS if books is None else books
    return [b for b in sorted(bets, key=lambda b: -b["ev"])
            if b["ev"] >= min_ev and b["n_sharp"] >= min_sharp and not b["stale"] and not b["live"]
            and (not books or b["book"] in books) and b["key"] not in pushed]


def _push_arbs(arbs: list[dict]) -> None:
    lines = []
    for a in arbs[:10]:
        when = datetime.fromtimestamp(a["start_ts"]).strftime("%a %-I:%M%p") if a.get("start_ts") else ""
        legs = " + ".join(f"{lg['book_name']} **{lg['odds']:+.0f}** {lg['selection']}" for lg in a["legs"])
        lines.append(f"**ARB +{a['profit'] * 100:.2f}%** · {legs} · {a['market']} · {a['event']} · {a['league']} {when}")
    requests.post(DISCORD_WEBHOOK, json={"content": "\n".join(lines)[:1900]}, timeout=10)


def select_arb_push(arbs: list[dict], pushed: set, min_profit: float = PUSH_ARB_MIN, books=None) -> list[dict]:
    """New arbs worth pushing: profit >= min_profit, no stale leg, not
    started, both books in `books` (all when empty), not pushed before. Pure."""
    books = PUSH_BOOKS if books is None else books
    return [a for a in sorted(arbs, key=lambda a: -a["profit"])
            if a["profit"] >= min_profit and not a["stale"] and not a["live"]
            and (not books or all(b in books for b in a["books"])) and a["key"] not in pushed]


BOT_BOOKS = ("kalshi_bot", "polymarket_bot")


def bot_summary(rows: list[dict], now: float) -> dict:
    """How the +EV bot's own Kalshi/Polymarket prices compare with the sharp
    fair price - every price, not only the +EV ones. Pure."""
    out = {"n": len(rows), "by_book": {}, "best": []}
    for bk in BOT_BOOKS:
        r = sorted((x for x in rows if x["book"] == bk and not x.get("feed_copy")), key=lambda x: x["ev"])
        if not r:
            continue
        evs = [x["ev"] for x in r]
        out["by_book"][bk] = {"n": len(r), "median_ev": evs[len(evs) // 2], "best_ev": evs[-1],
                              "positive": sum(e > 0 for e in evs), "passed_check": sum(x["check"]["ok"] for x in r),
                              "families": sorted({x["bet_type"] for x in r}), "live": sum(bool(x["live"]) for x in r)}
    out["best"] = [{k: x.get(k) for k in ("book", "league", "event", "market", "selection", "odds", "fair_p", "ev",
                                          "n_sharp", "live", "start_ts", "event_id", "odd_id", "line", "decimal")} | {"check_ok": x["check"]["ok"]}
                   for x in sorted((x for x in rows if not x.get("feed_copy")), key=lambda x: -x["ev"])[:10]]
    return out


def depth_quotes(events: list[dict], now: float) -> list[dict]:
    """Which exchange market + side to read for each line: bot/kalshi_map.py's direct Kalshi
    matches (any NBA/NHL/NCAAB/NFL/NCAAF full-game line), then the +EV bot's own quotes
    (bot/ev_bridge.py), which win when both exist. Only for order-book reads - never prices."""
    from . import ev_bridge, kalshi_map, pm_map
    try:
        km = kalshi_map.KMAP.quotes(events, now)
    except Exception:  # noqa: BLE001
        log.exception("kalshi map failed")
        km = []
    try:
        pm = pm_map.PM.quotes(events, now)          # Polymarket US moneylines (bot/pm_map.py)
    except Exception:  # noqa: BLE001
        log.exception("polymarket US map failed")
        pm = []
    from . import cdna_map
    return km + pm + cdna_map.depth_quotes(events) + ev_bridge.load(now)


class Screener:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"bets": [], "arbs": [], "pickem": [], "updated_ts": None, "leagues": {}, "compared": 0, "events": 0}
        self.first_seen: dict[str, float] = {}
        self.pushed: set[str] = set()
        self.key = {"ok": False, "reason": "not_checked"}
        self._key_ts = 0.0

    def scan(self, events_by_league: dict, now: float, skip_apps=(), extra_pickem=None) -> dict:
        bets, arbs, pickem, compared, n_events, bot_all = [], [], [], 0, 0, []
        for league, events in events_by_league.items():
            for ev in events:
                ev.setdefault("leagueID", league)
                b, c = scan_event(ev, now=now, keep_books=BOT_BOOKS)
                bot_all += [x for x in b if x["book"] in BOT_BOOKS]
                bets += [x for x in b if x["ev"] > 0]
                arbs += scan_arbs(ev, now=now)
                pickem += scan_pickem(ev, now=now, skip_apps=skip_apps)
                compared += c
                n_events += 1
        pickem += extra_pickem or []
        for x in bets + arbs + pickem:
            x["first_seen_ts"] = self.first_seen.setdefault(x["key"], now)
        live_keys = {x["key"] for x in bets + arbs + pickem}
        self.first_seen = {k: v for k, v in self.first_seen.items() if k in live_keys}
        bets.sort(key=lambda b: -b["ev"])
        arbs.sort(key=lambda a: -a["profit"])
        return {"bets": bets, "arbs": arbs, "pickem": pickem, "compared": compared, "events": n_events,
                "bot": bot_summary(bot_all, now)}

    def poll_once(self) -> None:
        now = time.time()
        if now - self._key_ts > 600 or not self.key.get("ok"):
            self.key, self._key_ts = key_status(), now
        if not self.key.get("ok"):
            return
        by_league, leagues = {}, {}
        _t = [("start", time.time())]
        all_events = []
        owls = source() == "owls"
        if owls:
            from . import kalshi_map, owls_feed
            kalshi_map.REFRESH_S = min(kalshi_map.REFRESH_S, 120)   # Kalshi prices come from its listing now
        for lg in LEAGUES:
            try:
                evs = owls_feed.fetch_league(lg, now) if owls else fetch_league(lg)
                if owls and lg not in owls_feed.SPORTS:
                    continue
                by_league[lg] = evs
                all_events += evs
                leagues[lg] = {"events": len(evs), "error": None}
            except Exception as e:  # noqa: BLE001 - one league never stops the rest
                leagues[lg] = {"events": 0, "error": str(e)[:200]}
        _t.append(("league fetch", time.time()))
        if owls:                            # FanDuel / DraftKings player props, ~2 min fresher from Owls
            from . import owls_props
            for lg, evs in by_league.items():
                owls_props.overlay(lg, evs, now)
        _t.append(("owls props", time.time()))
        if owls:                            # Kalshi prices straight from Kalshi (no Owls requests)
            try:
                owls_feed.add_kalshi(all_events, now)
            except Exception:  # noqa: BLE001
                log.exception("owls kalshi prices failed")
        _t.append(("kalshi", time.time()))
        # the +EV bot's own Kalshi/Polymarket prices as two extra books (bot/ev_bridge.py)
        try:
            from . import ev_bridge
            self.bot_quotes = ev_bridge.overlay(all_events, ev_bridge.load(now))
        except Exception:  # noqa: BLE001 - the bot's prices never stop the screener
            log.exception("ev_bridge overlay failed")
        _t.append(("bot quotes", time.time()))
        if owls:                            # Polymarket US live prices (after the bots' older copies)
            try:
                owls_feed.add_polymarket(all_events, now)
            except Exception:  # noqa: BLE001
                log.exception("owls polymarket prices failed")
            try:
                from . import cdna_map, sgo_sharp
                if True:                        # Underdog Predict / Crypto.com order books via Owls (pregame; minutes old at most)
                    cdna_map.add_prices(all_events, now)
            except Exception:  # noqa: BLE001
                log.exception("crypto.com prices failed")
        _t.append(("polymarket", time.time()))
        # Underdog's own board (real per-pick payouts) replaces SportsGameOdds'
        # copy of Underdog's lines whenever it loads.
        from . import pickem_board
        ud_rows, ud_err = [], None
        try:
            picks = pickem_board.BOARD.get(now)
            ud_err = pickem_board.BOARD.error
            self._ud_idx = pickem_board.index_events(all_events)
            ud_rows = pickem_board.underdog_rows(picks, self._ud_idx, now) if picks else []
            std = pickem_board.BOARD_STD.get(now)
            ud_rows += pickem_board.underdog_rows(std, self._ud_idx, now, "underdog_std") if std else []
        except Exception as e:  # noqa: BLE001 - pick'em never stops the screener
            ud_err = str(e)[:200]
            log.exception("Underdog board match failed")
        more_status = {}
        try:
            from . import pickem_more
            for app, pks in pickem_more.MORE.get(now).items():       # Sleeper, DraftKings Pick6
                rows = pickem_board.match_rows(pks, self._ud_idx, app, book_name(app), app + "_board")
                ud_rows = ud_rows + rows
                more_status[app] = {"picks": len(pks), "rows": len(rows), "error": pickem_more.MORE.error[app]}
        except Exception:  # noqa: BLE001
            log.exception("Sleeper / Pick6 match failed")
        n_ud = sum(1 for x in ud_rows if x["book"] == "underdog")
        _t.append(("pickem match", time.time()))
        out = self.scan(by_league, now, skip_apps=tuple({x["book"] for x in ud_rows}), extra_pickem=ud_rows)
        _t.append(("scan", time.time()))
        try:
            from . import cdna_map
            cdna_map.attach_singles(out["pickem"], now)
        except Exception:  # noqa: BLE001
            log.exception("singles depth failed")
        try:
            from . import pickem_lab
            pickem_lab.LAB.record(out["pickem"], now)
        except Exception:  # noqa: BLE001
            log.exception("pick'em lab failed")
        try:
            from . import board_health, pick_test
            pick_test.T.step(out["pickem"], now)
            from . import follow_rec
            follow_rec.R.step(out["pickem"], now)
            from . import pick_alert
            pick_alert.A.step(now)
            board_health.update(all_events, now)
            from . import entry
            entry.tick(now)
        except Exception:  # noqa: BLE001
            log.exception("pick test failed")
        for x in out["pickem"]:
            x.pop("quotes", None)
        out["pickem_sources"] = {"underdog_board": bool(n_ud), "underdog_rows": n_ud, "underdog_error": ud_err, "more": more_status,
                                 "underdog_ts": pickem_board.BOARD.changed_ts or None}
        _t.append(("tests", time.time()))
        # order-book depth for the exchange bets (bot/exchange_depth.py) - best-effort
        try:
            from . import ev_bridge, exchange_depth
            quotes = depth_quotes(all_events, now)
            fee_of = lambda bk: FEE_COEF.get(bk, 0.0)  # noqa: E731
            out["liq_status"] = exchange_depth.attach(out["bets"] + out["bot"]["best"], quotes, fee_of, now)
            from . import kalshi_live_books
            out["kalshi_live"] = kalshi_live_books.LIVE.status()     # the arb bots' live Kalshi stream
            from . import pm_live_books
            out["pm_live"] = pm_live_books.LIVE.status()
            from . import owls_realtime
            out["realtime"] = owls_realtime.status(now)
            from . import sgo_sharp
            out["sgo_sharp"] = sgo_sharp.status(now)
            from . import owls_props
            out["owls_props"] = owls_props.status(now)
            out["timing"] = getattr(self, "timing", None)
            exchange_depth.attach_arbs(out["arbs"], quotes, fee_of, now)
        except Exception:  # noqa: BLE001
            log.exception("exchange depth failed")
            quotes = None
        try:                                 # sharp fair for every matched Kalshi market (bot/combo_watch.py)
            if quotes is not None:
                save_kalshi_leg_fairs(all_events, quotes, now)
        except Exception:  # noqa: BLE001
            log.exception("kalshi leg fairs failed")
        try:                                 # Kalshi spread legs priced like pick'em picks (bot/spread_test.py)
            if quotes is not None:
                from . import spread_test
                spread_test.T.step(all_events, quotes, now)
        except Exception:  # noqa: BLE001
            log.exception("spread test failed")
        _t.append(("depth", time.time()))
        try:
            fl = fair_lines(all_events, now=now)
        except Exception:  # noqa: BLE001
            log.exception("fair-line list failed")
            fl = []
        with self.lock:
            self.events_by_id = {e.get("eventID"): e for e in all_events if e.get("eventID")}
            self.state = {**out, "updated_ts": now, "leagues": leagues}
            self.fair = {"rows": fl, "by_key": {r["key"]: r for r in fl}, "ts": now}
        try:
            update_closes(fair_by_bet_key(all_events), now, {e.get("eventID"): e for e in all_events})
        except Exception:  # noqa: BLE001
            log.exception("screener close update failed")
        if now - getattr(self, "_settled_ts", 0) > 600:          # grade your logged bets (every 10 min)
            self._settled_ts = now
            try:
                settle_logged(now)
            except Exception:  # noqa: BLE001
                log.exception("logged-bet settle failed")
        try:
            from . import ev_wide           # the +EV bot on every line with a Kalshi order book (paper)
            ev_wide.step(out["bets"], now)
        except Exception:  # noqa: BLE001
            log.exception("ev_wide failed")
        try:
            from . import screener_sim      # paper bets on the side (never places anything)
            screener_sim.SIM.step(out, all_events, now)
        except Exception:  # noqa: BLE001
            log.exception("screener simulation failed")
        if DISCORD_WEBHOOK:
            for pick, send in ((select_push(out["bets"], self.pushed), _push_discord),
                               (select_arb_push(out["arbs"], self.pushed), _push_arbs)):
                if pick:
                    try:
                        send(pick)
                        self.pushed.update(x["key"] for x in pick)
                    except Exception:  # noqa: BLE001
                        log.exception("Discord push failed")
        _t.append(("after", time.time()))
        self.timing = {n: round(t - p, 2) for (_, p), (n, t) in zip(_t, _t[1:])}
        if _t[-1][1] - _t[0][1] > 45:
            log.info("screener poll took %.0fs: %s", _t[-1][1] - _t[0][1], self.timing)

    def on_underdog_board(self, picks: list[dict], now: float, app: str = "underdog") -> None:
        """Underdog's board changed (pickem_board thread, every ~10 s): rebuild
        just the Underdog pick'em rows against the last scan's sharp prices,
        without waiting for the next full scan."""
        idx = getattr(self, "_ud_idx", None)
        if not idx:
            return
        from . import pickem_board
        if app in ("pick6", "sleeper"):   # Pick6 every ~10 s (2026-12-08), Sleeper every 60 s (2026-12-13), same fast path
            rows = pickem_board.match_rows(picks, idx, app, book_name(app), app + "_board")
        else:
            rows = pickem_board.underdog_rows(picks, idx, now, app)
        with self.lock:
            st = self.state
            if not st.get("updated_ts") or now - st["updated_ts"] > SCAN_STALE_S:
                return                    # computer slept / feed down: never compare a fresh app line with old book prices
            for x in rows:
                x["first_seen_ts"] = self.first_seen.setdefault(x["key"], now)
            if app == "underdog":
                try:
                    from . import cdna_map
                    cdna_map.attach_singles(rows, now)
                except Exception:  # noqa: BLE001
                    log.exception("singles depth failed")
            try:
                from . import pick_test
                pick_test.T.step(rows, now, {app})
                from . import follow_rec
                follow_rec.R.step(rows, now, {app})
                from . import pick_alert
                pick_alert.A.step(now)
            except Exception:  # noqa: BLE001
                log.exception("pick test failed")
            for x in rows:
                x.pop("quotes", None)
            keep = [x for x in st.get("pickem", []) if x.get("book") != app]
            src = dict(st.get("pickem_sources") or {})
            if app == "underdog":
                src.update(underdog_board=bool(rows), underdog_rows=len(rows), underdog_ts=now)
            self.state = {**st, "pickem": keep + rows, "pickem_sources": src}

    def on_owls_props(self, league: str) -> None:
        """New FanDuel / DraftKings props (bot/owls_props.py, every ~12 s): onto the board's events, then
        Underdog's rows again, so its edges use them without waiting for the next full scan."""
        from . import owls_props, pickem_board
        evs = [e for e in list((getattr(self, "events_by_id", None) or {}).values()) if e.get("leagueID") == league]
        if evs and owls_props.overlay(league, evs, add_new=False).get("set") and pickem_board.BOARD.picks:
            self.on_underdog_board(pickem_board.BOARD.picks, time.time())

    def loop(self) -> None:
        from . import owls_props, pickem_board
        owls_props.on_update = self.on_owls_props
        pickem_board.BOARD.on_change = self.on_underdog_board
        pickem_board.BOARD.start()
        pickem_board.BOARD_STD.on_change = lambda picks, t: self.on_underdog_board(picks, t, "underdog_std")
        pickem_board.BOARD_STD.start()
        from . import pickem_more
        pickem_more.MORE.on_pick6 = lambda picks, t: self.on_underdog_board(picks, t, "pick6")
        pickem_more.MORE.start_pick6()
        pickem_more.MORE.on_sleeper = lambda picks, t: self.on_underdog_board(picks, t, "sleeper")
        pickem_more.MORE.start_sleeper()
        while True:
            t0 = time.time()
            try:
                self.poll_once()
            except Exception:  # noqa: BLE001
                log.exception("screener poll failed")
            time.sleep(max(5.0, POLL_S - (time.time() - t0)))     # one scan a minute, counting the scan itself

    def demo_state(self) -> dict:
        now = time.time()
        out = self.scan({"": demo_events(now)}, now)
        return {**out, "updated_ts": now, "leagues": {}, "demo": True}

    def api(self, demo: bool = False) -> dict:
        with self.lock:
            st = dict(self.state)
        if demo:
            st = self.demo_state()
        bets = list_bets()
        for b in bets:
            b["clv"] = bet_clv(b)
        return {**st, "owls_plan": _owls_plan(), "demo": demo, "key": self.key, "sharp_books": SHARP_BOOKS, "sharp_weights": SHARP_WEIGHTS, "fee_coef": price_fee_coef(), "book_fee": FEE_COEF,
                "flat_fee": FLAT_FEE, "poll_s": POLL_S, "hours_ahead": HOURS_AHEAD, "pickem_books": PICKEM_BOOKS,
                "leagues_configured": LEAGUES, "book_names": BOOK_NAMES, "now": time.time(),
                "push": {"discord": bool(DISCORD_WEBHOOK), "min_ev": PUSH_MIN_EV, "books": PUSH_BOOKS,
                         "min_sharp": PUSH_MIN_SHARP, "min_arb": PUSH_ARB_MIN},
                "logged": bets}

    def fair_api(self, q: str = "", league: str = "", limit: int = 400, demo: bool = False) -> dict:
        """The price-check list, filtered by a search string and league."""
        if demo:
            rows, ts = fair_lines(demo_events(time.time())), time.time()
        else:
            with self.lock:
                f = getattr(self, "fair", None) or {}
            rows, ts = f.get("rows") or [], f.get("ts")
        words = [w for w in q.lower().split() if w]
        if words or league:
            rows = [r for r in rows if (not league or r["league"] == league) and all(
                w in f"{r['event']} {r['market']} {r['a']['selection']} {r['b']['selection']} {r['league']}".lower()
                for w in words)]
        leagues = sorted({r["league"] for r in rows if r["league"]})
        return {"rows": rows[:limit], "total": len(rows), "leagues": leagues, "ts": ts, "now": time.time(),
                "flat_fee": FLAT_FEE, "tiered_fee": TIERED_FEE, "manual_books": sorted(MANUAL_BOOKS), "book_names": BOOK_NAMES}

    def game_api(self, q: str = "", event_id: str = "", bankroll: float = 1000.0, kelly_frac: float = 0.25,
                 max_stake: float = 50.0, refresh: bool = True) -> dict:
        """The Game page (2026-11-29, Michael: "find the best way to place bets for a certain game").
        Search games by team; for one game list every bet you can place (GAME_BOOKS), each with the
        sharp fair price, EV after fees, order-book depth and a stake. The chosen game is re-read
        from SportsGameOdds on each call, so it works in play."""
        now = time.time()
        with self.lock:
            evs = dict(getattr(self, "events_by_id", {}) or {})
            pick_rows = list(self.state.get("pickem") or [])
        words = [w for w in q.lower().split() if w]
        games = []
        for e in evs.values():
            name = f"{_team(e, 'away')} @ {_team(e, 'home')}"
            if words and not all(w in f"{name} {e.get('leagueID', '')}".lower() for w in words):
                continue
            st = e.get("status") or {}
            if st.get("ended") or st.get("cancelled"):
                continue
            games.append({"event_id": e.get("eventID"), "event": name, "league": e.get("leagueID"),
                          "start_ts": _parse_ts(st.get("startsAt")), "live": bool(st.get("live") or st.get("started"))})
        games.sort(key=lambda g: (not g["live"], g["start_ts"] or 9e18))
        out = {"games": games[:60], "now": now, "book_names": BOOK_NAMES, "books": sorted(GAME_BOOKS)}
        if not event_id:
            return out
        ev, fresh = evs.get(event_id), False
        if refresh and source() == "owls":
            try:
                from . import owls_feed
                lg = (evs.get(event_id) or {}).get("leagueID")
                got = [e for e in owls_feed.fetch_league(lg, now) if e.get("eventID") == event_id] if lg else []
                if got:
                    ev, fresh = got[0], True
                    owls_feed.add_kalshi([ev], now)
                    owls_feed.add_polymarket([ev], now)
            except Exception as e:  # noqa: BLE001
                log.warning("game refresh failed: %s", e)
        elif refresh:
            try:
                from . import sharp_odds_client as sgo
                got = sgo.get_events_by_ids([event_id])
                if got:
                    ev, fresh = got[0], True
                    ev.setdefault("leagueID", (evs.get(event_id) or {}).get("leagueID"))
            except Exception as e:  # noqa: BLE001 - fall back to the last scan's copy
                log.warning("game refresh failed: %s", e)
        if not ev:
            return {**out, "error": "game not found"}
        from . import ev_bridge, exchange_depth
        ev_bridge.overlay([ev], ev_bridge.load(now))
        quotes = depth_quotes([ev], now)
        rows, _ = scan_event(ev, now=now, keep_books=tuple(GAME_BOOKS))
        rows = [r for r in rows if r["book"] in GAME_BOOKS]
        fee_of = lambda bk: FEE_COEF.get(bk, 0.0)  # noqa: E731
        try:
            exchange_depth.attach(rows, quotes, fee_of, now, cache_s=5)
        except Exception:  # noqa: BLE001
            log.exception("game depth failed")
        for r in rows:
            k = max(0.0, r.get("kelly") or 0.0) * kelly_frac * bankroll
            liq = r.get("liq") or {}
            cap = liq.get("ev_usd") if liq.get("ok") and not liq.get("empty") else None
            r["stake"] = round(min(k, max_stake, cap if cap is not None else max_stake), 2) if r["ev"] > 0 else 0.0
            r["verified"] = (r["book"] not in EXCHANGE_BOOKS) or bool(liq.get("ok") and not liq.get("empty"))
        st = ev.get("status") or {}
        pk = [x for x in pick_rows if x.get("event_id") == event_id]
        return {**out, "event_id": event_id, "fresh": fresh, "rows": rows, "pickem": pk,
                "game": {"event": f"{_team(ev, 'away')} @ {_team(ev, 'home')}", "league": ev.get("leagueID"),
                         "start_ts": _parse_ts(st.get("startsAt")), "live": bool(st.get("live") or st.get("started")),
                         "period": st.get("currentPeriodID"), "clock": st.get("clock"),
                         "score": {"away": (ev.get("results") or {}).get("game", {}).get("away", {}).get("points"),
                                   "home": (ev.get("results") or {}).get("game", {}).get("home", {}).get("points")}}}

    def find_fair(self, key: str) -> dict | None:
        with self.lock:
            f = getattr(self, "fair", None) or {}
        return (f.get("by_key") or {}).get(key)

    def find(self, key: str, demo: bool = False, kind: str = "bets") -> dict | None:
        rows = self.demo_state()[kind] if demo else self.state.get(kind, [])
        return next((b for b in rows if b["key"] == key), None)


SCREENER = Screener()
