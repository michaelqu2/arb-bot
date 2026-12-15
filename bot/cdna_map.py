"""Crypto.com's event-contract exchange (CDNA) - full order books (2026-11-30, Michael: "add more
book ... especially the pick ems and prediction market").

Fanatics Markets, Underdog Predict and Crypto.com all trade on CDNA. Owls carries Fanatics Markets'
copy with every contract's order book (`books-*`); Underdog Predict's prices equalled that book's best
ask on 36 of 36 contracts checked live 2026-11-30, so it is one shared book. Fanatics is reported 21+;
Crypto.com and Underdog Predict 18+, so the book is shown as "Crypto.com / Underdog Predict". Taker fee
0.07*C*P*(1-P) (reported schedule since 2026-06-30; it also matches Underdog Predict's quoted odds).

Contracts (checked live): moneyline (YES = that team wins), spread (YES = that team covers its line,
always negative; NO = the other team + the same number), totals / team totals / player milestones
(YES = over, NO = under; half-point lines). Only periodType "Full Game" is used - CDNA's full-game
markets include overtime. Games join by both team names + start (owls_books.find_game). Pre-game only:
the copy is up to a couple of minutes old.

NOTE on props: CDNA settles a player who is active but never enters as NO (books void that bet).
"""
from __future__ import annotations

import logging
import threading
import time

from . import owls_client
from .owls_books import _state, _ts, find_game
from .owls_pinnacle import player_id

log = logging.getLogger("arb_bot.cdna_map")

SPORTS = {"NBA": "nba", "NFL": "nfl", "NHL": "nhl", "NCAAF": "ncaaf", "NCAAB": "ncaab"}
BOOKS_EVERY_S = 75
META_EVERY_S = 3 * 3600         # contracts for one game are re-read this often (new rungs appear)
EMPTY_EVERY_S = 1800
MAX_BOOK_AGE_S = 240            # Owls' copy of the books may be at most this old
META_BATCH, META_PER_PASS = 3, 5
BOOK = "cdna"
# DraftKings Predictions: NOT this book for (at least) NHL - DraftKings' own exchange DKeX (Railbird) certified its own
# NHLWIN contracts with the CFTC on 2026-10-05 (filing shared by Michael). Its prices track this book closely but higher: checked 2026-12-01 in Michael's app on five
# contracts (+1, +2, +1, +2, +2 cents over the best ask here), then charges its own fee on top (Canadiens to win:
# 56c shown + 2c fee = 58c, against 55c here). So it is added as its own book at this book's ask + DK_MARKUP
# (rounded up) with DraftKings' tiered fee (ev_screener.TIERED_FEE) - an estimate, labelled as one.
DK_BOOK, DK_MARKUP = "dkpredictions", 0.02

PROP_STATS = {
    "NBA": {"Total Points": "points", "Total Rebounds": "rebounds", "Total Assists": "assists",
            "Total Points, Rebounds, & Assists": "points+rebounds+assists", "Total 3-Pointers Made": "threePointersMade",
            "Total Steals": "steals", "Total Blocks": "blocks"},
    "NFL": {"Total Receiving Yards": "receiving_yards", "Total Receptions": "receiving_receptions",
            "Total Rushing Yards": "rushing_yards", "Total Rushing + Receiving Yards": "rushing+receiving_yards",
            "Total Passing Yards": "passing_yards", "Total Pass Completions": "passing_completions",
            "Total Passing Touchdowns": "passing_touchdowns", "Longest Reception": "receiving_longestReception",
            "Interceptions Thrown": "passing_interceptions", "Total Rushing Attempts": "rushing_attempts"},
    "NHL": {"Total Shots on Goal OU": "shots_onGoal", "Total Points": "goals+assists", "Total Assists": "assists",
            "Total Goals": "goals"}}
PROP_STATS["NCAAF"] = PROP_STATS["NFL"]
TOTAL_NAMES = {"NBA": "Total Points", "NFL": "Total Points", "NCAAF": "Total Points", "NCAAB": "Total Points", "NHL": "Total Goals"}


def parse_event(league: str, e: dict) -> dict | None:
    """One Fanatics Markets game -> {away, home, start, contracts: {symbol: [(odd_id, side, line)]}}.
    Each contract gives its YES bet and its NO bet. Anything unexpected is skipped. Pure."""
    mp = e.get("matchupProps") or {}
    sides = {(mp.get(k) or {}).get("homeAway"): (mp.get(k) or {}).get("name") for k in ("sideA", "sideB")}
    away, home, start = sides.get("AWAY"), sides.get("HOME"), _ts(e.get("startTime"))
    if not e.get("isMatchupEvent") or not away or not home or start is None:
        return None
    team = {home: "home", away: "away"}
    other = {"home": "away", "away": "home"}
    out, seen, dup = {}, {}, set()

    def put(sym, rows):
        key = rows[0][0], rows[0][2]
        if key in seen and seen[key] != sym:
            dup.add(key)                       # two contracts for one bet: use neither
        seen[key] = sym
        out[sym] = rows

    for group, ms in (e.get("markets") or {}).items():
        for m in ms or []:
            sym, typ, oc, ln = m.get("symbol"), m.get("marketGroupTypeName"), m.get("outcomeType"), m.get("line")
            if not sym or m.get("periodType") != "Full Game":
                continue
            side = {"HOME": "home", "AWAY": "away"}.get(oc)
            half = ln is not None and (float(ln) * 2) % 2 == 1
            if group == "moneyline" and typ in ("Winner", "Moneyline", None) and side and team.get(m.get("title")) == side:
                put(sym, [(f"points-{side}-game-ml-{side}", "yes", None),
                          (f"points-{other[side]}-game-ml-{other[side]}", "no", None)])
            elif group == "spread" and typ in ("Spread", None) and side and half and ln < 0 and team.get(m.get("title")) == side:
                put(sym, [(f"points-{side}-game-sp-{side}", "yes", float(ln)),
                          (f"points-{other[side]}-game-sp-{other[side]}", "no", -float(ln))])
            elif group == "over_and_under" and oc == "OVER" and half and typ == TOTAL_NAMES.get(league):
                put(sym, [("points-all-game-ou-over", "yes", float(ln)), ("points-all-game-ou-under", "no", float(ln))])
            elif group == "team_prop" and oc == "OVER" and half and typ == "Total Points" and m.get("title") in team:
                t = team[m["title"]]
                put(sym, [(f"points-{t}-game-ou-over", "yes", float(ln)), (f"points-{t}-game-ou-under", "no", float(ln))])
            elif group == "player_prop_milestone" and oc == "OVER" and half and m.get("title"):
                stat = PROP_STATS.get(league, {}).get(typ)
                if stat:
                    base = f"{stat}-{player_id(m['title'], league)}-game-ou-"
                    put(sym, [(base + "over", "yes", float(ln)), (base + "under", "no", float(ln))])
    # moneyline lists both teams: each bet then has two contracts (own YES / other's NO) - fine, both kept
    out = {s: r for s, r in out.items() if (r[0][0], r[0][2]) not in dup}
    return {"away": away, "home": home, "start": start, "contracts": out} if out else None


def ladders(book: dict) -> dict | None:
    """One contract's book -> {'yes': [(ask, qty)...], 'no': [...]} cheapest first. Pure."""
    from .exchange_depth import _min_qty
    if not book or not book.get("live"):
        return None
    q = _min_qty()
    out = {}
    for s in ("yes", "no"):
        try:
            out[s] = sorted((float(x["price"]), float(x["size"])) for x in (book.get(s) or {}).get("asks") or []
                            if float(x["size"]) >= q)
        except (KeyError, TypeError, ValueError):
            return None
    return out


class Cdna:
    def __init__(self):
        self.lock = threading.Lock()
        self.meta: dict = {}          # (league, fm event id) -> (ts, parsed or None)
        self.books: dict = {}         # symbol -> (as_of, ladders)
        self.read_ts: dict = {}       # league -> last books read
        self.gap: dict = {}           # league -> seconds until the next books read
        self.error: str | None = None

    # -- reading
    def refresh(self, league: str, now: float) -> None:
        sport = SPORTS.get(league)
        if not sport or now - self.read_ts.get(league, 0) < self.gap.get(league, 0):
            return
        self.read_ts[league], self.gap[league] = now, BOOKS_EVERY_S
        path = f"/api/v2/fanaticsmarkets/{sport}"
        try:
            near = [i for (lg, i), (_, p) in list(self.meta.items()) if lg == league and p and -600 < p["start"] - now < 30 * 3600]
            full = not near or now - self.read_ts.get(league + "|all", 0) > 1800
            params = {"marketIds": "books-*"} if full else {"marketIds": ",".join(f"books-{i}-*" for i in sorted(near))}
            body = owls_client.get(path, cache_s=BOOKS_EVERY_S - 10, low=True, **params)
            if full:
                self.read_ts[league + "|all"] = now
            data = body.get("data") or {}
            if not data:
                self.gap[league] = EMPTY_EVERY_S
                return
            as_of = _ts((body.get("meta") or {}).get("cacheTimestamp")) or 0
            ids = {}
            for v in data.values():
                # any group counts (2026-12-14): Owls' books reply is cut at ~3 MB and often has no moneyline group for a
                # game, which left most games' contract lists unread; non-game events just parse to None once
                ids[str(v.get("eventId"))] = True
                for sym, b in (v.get("books") or {}).items():
                    lad = ladders(b)
                    if lad is not None:
                        self.books[sym] = (as_of, lad)
            need = [i for i, game in ids.items() if game and now - self.meta.get((league, i), (0, None))[0] > META_EVERY_S]
            for k in range(0, min(len(need), META_BATCH * META_PER_PASS), META_BATCH):
                batch = need[k:k + META_BATCH]
                got = owls_client.get(path, cache_s=META_EVERY_S / 2, low=True, marketIds=",".join(batch)).get("data") or {}
                for i, e in got.items():       # a big game can push others out of the reply: they're asked again next pass
                    self.meta[(league, str(i))] = (now, parse_event(league, e))
            self.error = None
        except RuntimeError as e:
            self.error = str(e)[:120]
        except Exception as e:  # noqa: BLE001
            self.error = str(e)[:120]
            log.warning("cdna %s failed: %s", league, e)

    # -- using
    def quotes(self, events: list[dict], now: float | None = None) -> list[dict]:
        """[{venue, event_id, odd_id, line, ref, side}] for pre-game events (exchange_depth's shape)."""
        now = time.time() if now is None else now
        out = []
        by_league: dict = {}
        for e in events:
            if e.get("leagueID") in SPORTS:
                by_league.setdefault(e["leagueID"], []).append(e)
        for (league, _), (_, p) in list(self.meta.items()):
            if not p or league not in by_league:
                continue
            ev = find_game(p["away"], p["home"], p["start"], by_league[league])
            if not ev or _state(ev, now) != "pregame":
                continue
            for sym, rows in p["contracts"].items():
                for odd_id, side, line in rows:
                    out.append({"venue": BOOK, "event_id": ev["eventID"], "odd_id": odd_id, "line": line,
                                "ref": sym, "side": side})
        return out

    def ladders(self, sym: str, now: float | None = None) -> dict | None:
        now = time.time() if now is None else now
        hit = self.books.get(sym)
        return hit[1] if hit and now - hit[0] <= MAX_BOOK_AGE_S else None

    def as_of(self, sym: str) -> float:
        return (self.books.get(sym) or (0.0,))[0]

    def status(self) -> dict:
        return {"games": sum(1 for v in self.meta.values() if v[1]), "contracts": len(self.books), "error": self.error}


CDNA = Cdna()


def add_prices(events: list[dict], now: float | None = None) -> int:
    """CDNA's best ask (raw; the screener adds the fee) on every bet the screener already has, at the
    sharp books' line. Replaces Underdog Predict's copy of the same book. In place; returns count."""
    from .ev_screener import price_to_american
    from .owls_books import _iso
    from .owls_feed import _rung_at_sharp_line
    now = time.time() if now is None else now
    for lg in {e.get("leagueID") for e in events} & set(SPORTS):
        CDNA.refresh(lg, now)
    by_id = {e.get("eventID"): e for e in events}
    cands: dict = {}
    qs = CDNA.quotes(events, now)
    _IDX.clear()
    _IDX.update({(q["event_id"], q["odd_id"], q["line"]): (q["ref"], q["side"]) for q in qs})
    for q in qs:
        entry = by_id[q["event_id"]]["odds"].get(q["odd_id"])
        lad = CDNA.ladders(q["ref"], now) if entry else None
        lv = (lad or {}).get(q["side"]) or []
        if lv and 0.01 < lv[0][0] < 0.99:
            cands.setdefault((q["event_id"], q["odd_id"]), []).append((q["line"], lv[0][0], q["ref"], q["side"]))
    n = 0
    for (eid, odd_id), rows in cands.items():
        entry = by_id[eid]["odds"][odd_id]
        if "-ml-" in odd_id:             # this team's YES, or the other team's NO: the cheaper one
            rows = [min(rows, key=lambda r: r[1])]
        pick, fld = _rung_at_sharp_line(entry, odd_id, rows)
        if not pick:
            continue
        bb = entry["byBookmaker"]
        bb[BOOK] = {"odds": f"{price_to_american(pick[1]):+.2f}", "available": True, "feedCopy": True,
                    "lastUpdatedAt": _iso(CDNA.as_of(pick[2])), "cdnaSymbol": pick[2], "cdnaSide": pick[3],
                    **({fld: pick[0]} if fld else {})}
        dk = min(0.99, pick[1] + DK_MARKUP)
        bb[DK_BOOK] = {"odds": f"{price_to_american(dk):+.2f}", "available": True, "feedCopy": True, "estimated": True,
                       "lastUpdatedAt": _iso(CDNA.as_of(pick[2])), **({fld: pick[0]} if fld else {})}
        up = bb.get("underdogpredict")
        if up and (not fld or up.get(fld) == pick[0]):
            del bb["underdogpredict"]
        n += 1
    return n


# Underdog's own-price SINGLE picks are Crypto.com (CDNA, "nadex") contracts: the board names provider "nadex", and on
# 66 of 66 NBA lines checked 2026-12-14 Underdog's price was this book's best ask plus about 4c (its markup). So the
# size resting at the best ask is how much a single can take at the price shown (Michael: singles "sometimes don't have
# enough volume"). Index of every contract rung on the screener's games, rebuilt by add_prices().
_IDX: dict = {}
UD_MARKUP_RANGE = (-0.01, 0.08)     # Underdog price minus best ask; outside this the contract is not trusted as the same bet


def single_depth(event_id: str, odd_id: str, line, side: str, price: float, fair: float | None = None,
                 now: float | None = None) -> dict | None:
    """Volume behind one Underdog single: `odd_id` is the over/under bet id (either ending), `side` 'over'/'under',
    `price` = Underdog's price as a chance (1 / decimal). Returns {usd_at_price, usd_2c, usd_ev, contracts, ask, markup,
    age} or None when no matching contract/book. usd_* = stake (Underdog price x contracts): at the best ask only, at
    levels up to 2c worse, and at every level still +EV against `fair` (each level's price + the same markup)."""
    if not event_id or not odd_id or price is None or line is None:
        return None
    base = odd_id.rsplit("-", 1)[0] if odd_id.endswith(("-over", "-under")) else odd_id
    hit = _IDX.get((event_id, f"{base}-{side}", float(line)))
    if not hit:
        return None
    now = time.time() if now is None else now
    lv = (CDNA.ladders(hit[0], now) or {}).get(hit[1]) or []
    if not lv:
        return None
    ask = lv[0][0]
    m = price - ask
    if not UD_MARKUP_RANGE[0] <= m <= UD_MARKUP_RANGE[1]:
        return None
    at = sum(q for a, q in lv if a <= ask + 1e-9)
    c2 = sum(q for a, q in lv if a <= ask + 0.02 + 1e-9)
    ev = sum(q * (a + m) for a, q in lv if fair is not None and a + m < fair)
    return {"usd_at_price": round(at * price, 2), "usd_2c": round(sum(q * (a + m) for a, q in lv if a <= ask + 0.02 + 1e-9), 2),
            "usd_ev": round(ev, 2) if fair is not None else None, "contracts": round(at), "contracts_2c": round(c2),
            "ask": ask, "markup": round(m, 3), "age": round(now - CDNA.as_of(hit[0]))}


def attach_singles(rows: list[dict], now: float | None = None) -> None:
    """`depth_over` / `depth_under` (single_depth) on every Underdog own-price row of the pick'em board. In place."""
    for x in rows:
        if x.get("book") != "underdog":
            continue
        p = x.get("p_over_best")
        for s, dec, fair in (("over", x.get("dec_over"), p), ("under", x.get("dec_under"), None if p is None else 1 - p)):
            try:
                x["depth_" + s] = single_depth(x.get("event_id"), x.get("odd_id"), x.get("line"), s, 1 / dec, fair, now) if dec else None
            except Exception:  # noqa: BLE001 - size is extra info
                x["depth_" + s] = None


def depth_quotes(events: list[dict]) -> list[dict]:
    """The contract + side behind every CDNA price on these events (for exchange_depth)."""
    out = []
    for e in events:
        for odd_id, entry in (e.get("odds") or {}).items():
            b = (entry.get("byBookmaker") or {}).get(BOOK)
            if b and b.get("cdnaSymbol"):
                out.append({"venue": BOOK, "event_id": e.get("eventID"), "odd_id": odd_id, "ref": b["cdnaSymbol"],
                            "line": b.get("spread", b.get("overUnder")), "side": b["cdnaSide"], "size": None})
    return out
