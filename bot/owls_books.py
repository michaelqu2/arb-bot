"""More books on the Owls board (2026-11-30, Michael: "wire in more like betonline and stuff").

Added to the events bot/owls_feed.py builds, in the same format:
  - BetOnline   (sharp)  GET /api/v2/betonline/{sport}: full-game moneyline / spread / total, ~15 s old.
  - Bookmaker   (sharp)  GET /api/v2/bookmaker/{sport}?league=: same markets. Owls' "ageSeconds" is only
    when Owls copied Bookmaker's public lines page; the page itself was ~3 HOURS old when checked
    (pageGeneratedAt 07:53Z at 10:43Z), so a price is used only while pageGeneratedAt is recent.
  - Player props GET /api/v1/{sport}/props: FanDuel, DraftKings, Caesars, Novig two-way lines (Pinnacle
    and Kalshi come from better sources; BetMGM's are one-sided).
  - Underdog Predict GET /api/v2/underdogpredict/{sport}: event contracts (CDNA exchange), in California.
    Its american_price ALREADY includes the fee: on 484 live options implied - raw_probability
    matched 0.07*p*(1-p) (2026-11-30), so nothing is added on top.

Rules: a game joins only when both team names match, starts are within 6 h, and exactly one board
game fits (owls_pinnacle.link_games' rule). A pre-game price is never put on a game that has started,
and every price carries when the BOOK's data was current, with a maximum age per book. These reads are
low priority (owls_client.get(low=True)): they never use up the requests Pinnacle and the board need.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timezone

from . import owls_client
from .owls_pinnacle import MATCH_WINDOW_S, player_id

log = logging.getLogger("arb_bot.owls_books")

AHEAD_S = 10 * 86400      # the board shows the whole week; the lines most in need of a second sharp book are the far ones
ON = os.getenv("OWLS_EXTRA_BOOKS", "1") != "0"
BETONLINE = {"NFL": "nfl", "NCAAF": "ncaaf", "NBA": "nba", "NCAAB": "ncaab", "NHL": "nhl", "MLB": "mlb"}
BOOKMAKER = {"NFL": ("football", "nfl"), "NCAAF": ("football", "college-football"), "NBA": ("basketball", "nba"),
             "NCAAB": ("basketball", "college-basketball"), "NHL": ("ice-hockey", "nhl")}
PREDICT = {"NFL": "nfl", "NCAAF": "ncaaf", "NBA": "nba", "NCAAB": "ncaab", "NHL": "nhl"}
PROPS = {"NFL": "nfl", "NCAAF": "ncaaf", "NBA": "nba", "NHL": "nhl", "NCAAB": "ncaab"}   # NCAAB added 2026-12-07
# how often each is read at most (s), and the oldest book data still used (s)
EVERY = {"betonline": 110, "bookmakereu": 600, "props": 170, "underdogpredict": 110}
MAX_AGE = {"betonline": 600, "betonline_live": 60, "bookmakereu": 1800, "props": 1200, "underdogpredict": 600}

_BB = {"points": "points", "rebounds": "rebounds", "assists": "assists", "threes_made": "threePointersMade",
       "pts_rebs_asts": "points+rebounds+assists", "pts_rebs": "points+rebounds", "pts_asts": "points+assists",
       "rebs_asts": "rebounds+assists", "steals": "steals", "blocks": "blocks",
       # 2026-12-07 (Michael: "price everything"): yes/no-style 0.5 lines, graded as doubleDouble / tripleDouble
       "double_double": "doubleDouble", "triple_double": "tripleDouble"}
_FB = {"receptions": "receiving_receptions", "receiving_yards": "receiving_yards", "rushing_yards": "rushing_yards",
       "passing_yards": "passing_yards", "pass_attempts": "passing_attempts", "pass_completions": "passing_completions",
       "passing_tds": "passing_touchdowns", "rush_attempts": "rushing_attempts", "interceptions": "passing_interceptions",
       "touchdowns": "touchdowns", "longest_reception": "receiving_longestReception", "longest_rush": "rushing_longestRush",
       "rush_rec_yards": "rushing+receiving_yards", "field_goals_made": "fieldGoals_made",
       # 2026-12-02: more Owls categories, same stat ids Underdog's board uses (bot/pickem_board.py UD_STAT_MAP)
       "pass_rush_yards": "passing+rushing_yards", "longest_completion": "passing_longestCompletion", "sacks": "defense_sacks",
       "extra_points_made": "extraPoints_kicksMade", "kicking_points": "kicking_totalPoints",
       # 2026-12-07: anytime TD by period, 1st-quarter yards, tackles. A (stat, period) pair = not the full game.
       "touchdowns_1h": ("touchdowns", "1h"), "touchdowns_1q": ("touchdowns", "1q"),
       "receiving_yards_1q": ("receiving_yards", "1q"), "rushing_yards_1q": ("rushing_yards", "1q"),
       "passing_yards_1q": ("passing_yards", "1q"), "tackles": "defense_soloTackles",
       "tackles_assists": "defense_combinedTackles", "assisted_tackles": "defense_assistedTackles"}
PROP_STATS = {"NBA": _BB, "NCAAB": _BB, "NFL": _FB, "NCAAF": _FB,
              "NHL": {"shots_on_goal": "shots_onGoal", "points": "goals+assists", "assists": "assists", "goals": "goals",
                      # 2026-12-07: Pinnacle and Kalshi call them hockey_points / hockey_assists
                      "hockey_points": "goals+assists", "hockey_assists": "assists", "saves": "goalie_saves",
                      "power_play_points": "powerPlay_goals+assists", "blocked_shots": "blocks"}}
# One-sided prices (an over with no under: alternate-line ladders, anytime TD, double-double) - 2026-12-07.
# A whole-number one-sided line N is "N or more" = over N - 0.5 (checked: it lines up with other books'
# two-way price at N - 0.5 at the usual margin, never at N). Exchanges' one-sided quotes are an empty
# side, not a price, so they're left out.
ONE_SIDED_BOOKS = {"fanduel", "draftkings", "caesars", "betmgm"}
MAX_PROP_HOLD = 0.15
# Pinnacle added 2026-12-04: its own feed (/api/v2/pinnacle, bot/owls_pinnacle.py) stopped carrying player props on
# 2026-12-03 ~11am PT, but this props feed still lists them (12 of 13 NFL games, 3 of 5 NBA that evening).
PROP_BOOKS = {"pinnacle": "pinnacle", "fanduel": "fanduel", "draftkings": "draftkings", "caesars": "caesars", "novig": "novig", "betmgm": "betmgm"}


def _ts(s) -> float | None:
    if isinstance(s, (int, float)):
        return float(s) / 1000 if s > 1e11 else float(s)
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return None


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _am(x) -> str | None:
    if isinstance(x, str) and x.strip().upper() in ("EV", "EVEN"):
        x = 100
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if -100 < v < 100 else (f"{v:+.0f}" if v == int(v) else f"{v:+.2f}")


def half(s) -> float | None:
    """'+1½' -> 1.5, '-3' -> -3, 'PK' -> 0, '½' -> 0.5. Pure."""
    s = str(s or "").strip().upper()
    if s in ("PK", "PICK"):
        return 0.0
    m = re.fullmatch(r"([+-]?)(\d*)(½|\.5|\.0)?", s)
    if not m or not (m.group(2) or m.group(3)):
        return None
    v = float(m.group(2) or 0) + (0.5 if m.group(3) in ("½", ".5") else 0)
    return -v if m.group(1) == "-" else v


def same_team(name: str, names: dict) -> bool:
    """The book's team vs the board's, whichever of the two is the longer form ("Missouri State
    Bears" = the board's "Missouri St"), with name_matches' different-school guards. Pure."""
    from .kalshi_map import name_matches
    return name_matches(name, names) or any(
        names.get(f) and name_matches(names[f], {"long": name}) for f in ("long", "school"))


def find_game(away: str, home: str, start: float | None, events: list[dict]) -> dict | None:
    """The one board game with these teams (home/away as given) starting within 6 h. Pure."""
    if not away or not home or start is None:
        return None
    hits = []
    for e in events:
        st, t = _ts((e.get("status") or {}).get("startsAt")), e.get("teams") or {}
        if st is not None and abs(st - start) <= MATCH_WINDOW_S \
                and same_team(home, (t.get("home") or {}).get("names") or {}) \
                and same_team(away, (t.get("away") or {}).get("names") or {}):
            hits.append(e)
    return hits[0] if len(hits) == 1 else None


def _state(ev: dict, now: float) -> str:
    s = ev.get("status") or {}
    st = _ts(s.get("startsAt"))
    if s.get("live"):
        return "live"
    return "pregame" if st is not None and st > now and not s.get("started") else "started"


def _put(ev: dict, odd_id: str, book: str, am: str, upd: float, extra: dict, newer_only: bool = True, **info) -> bool:
    p = odd_id.split("-")
    entry = ev["odds"].setdefault(odd_id, {"oddID": odd_id, "statID": p[0], "statEntityID": p[1], "periodID": p[2],
                                           "betTypeID": p[3], "sideID": p[4], "byBookmaker": {}, **info})
    old = entry["byBookmaker"].get(book)
    if old and newer_only and (_ts(old.get("lastUpdatedAt")) or 0) >= upd:
        return False
    entry["byBookmaker"][book] = {"odds": am, "available": True, "lastUpdatedAt": _iso(upd), **extra}
    return True


def _put_market(ev: dict, kind: str, book: str, upd: float, a: tuple, b: tuple) -> int:
    """kind ml/sp: a = away, b = home; ou: a = over, b = under. Each (american, line). Both sides or neither."""
    if None in (a[0], b[0]):
        return 0
    if kind == "ml":
        rows = [("points-away-game-ml-away", a[0], {}), ("points-home-game-ml-home", b[0], {})]
    elif kind == "sp":
        if a[1] is None or b[1] is None or abs(a[1] + b[1]) > 1e-9:
            return 0
        rows = [("points-away-game-sp-away", a[0], {"spread": a[1]}), ("points-home-game-sp-home", b[0], {"spread": b[1]})]
    else:
        if a[1] is None or a[1] != b[1]:
            return 0
        rows = [("points-all-game-ou-over", a[0], {"overUnder": a[1]}), ("points-all-game-ou-under", b[0], {"overUnder": b[1]})]
    return sum(_put(ev, o, book, am, upd, x) for o, am, x in rows)


# --- BetOnline --------------------------------------------------------------------------

def add_betonline(events: list[dict], body: dict, now: float) -> int:
    upd = _ts((body.get("meta") or {}).get("cacheTimestamp"))
    data, n = body.get("data") or {}, 0
    if upd is None:
        return 0
    for key, e in data.items():
        if not key.endswith("-event"):
            continue
        eid, parts = key[:-6], [(p.get("name") or [None])[0] for p in e.get("participants") or []]
        if len(parts) != 2:
            continue
        away, home = parts                   # BetOnline lists the visiting team first
        ev = find_game(away, home, _ts(e.get("start")), events)
        if not ev:
            continue
        live, st = bool(e.get("isLive") or e.get("_inplay")), _state(ev, now)
        if st != ("live" if live else "pregame") or now - upd > MAX_AGE["betonline_live" if live else "betonline"]:
            continue
        for kind, k, title in (("ml", "moneyline", "Moneyline"), ("sp", "spread", "Spread"), ("ou", "total", "Total")):
            m = data.get(f"{eid}-{k}") or {}
            if m.get("title") != title or m.get("isOnHold") or m.get("period") not in (None, "MATCH_TIME"):
                continue
            p = m.get("picks") or {}
            x, y = (p.get("over"), p.get("under")) if kind == "ou" else (p.get("away"), p.get("home"))
            if not x or not y:
                continue
            if kind != "ou" and not (str(x.get("detailLabel")).startswith(away) and str(y.get("detailLabel")).startswith(home)):
                continue                      # the label must name the team we think it is
            val = lambda o: (_am((o.get("oddsContainer") or {}).get("american")),  # noqa: E731
                             None if o.get("points") is None else float(o["points"]))
            n += _put_market(ev, kind, "betonline", upd, val(x), val(y))
    return n


# --- Bookmaker ---------------------------------------------------------------------------

def add_bookmaker(events: list[dict], body: dict, now: float) -> int:
    n = 0
    for e in (body.get("data") or {}).values():
        upd, sides = _ts(e.get("pageGeneratedAt")), e.get("sides") or []
        if e.get("kind") != "game" or len(sides) != 2 or upd is None or now - upd > MAX_AGE["bookmakereu"] \
                or e.get("live") or e.get("startPassed") or e.get("draw"):
            continue
        a, b = sides                          # visiting team first
        ev = find_game(a.get("team"), b.get("team"), _ts(e.get("startsAt")), events)
        if not ev or _state(ev, now) != "pregame":
            continue
        get = lambda s, k: s.get(k) or {}     # noqa: E731
        n += _put_market(ev, "ml", "bookmakereu", upd, (_am(get(a, "moneyline").get("price")), None),
                         (_am(get(b, "moneyline").get("price")), None))
        n += _put_market(ev, "sp", "bookmakereu", upd, (_am(get(a, "spread").get("price")), half(get(a, "spread").get("line"))),
                         (_am(get(b, "spread").get("price")), half(get(b, "spread").get("line"))))
        ta, tb = str(get(a, "total").get("line") or ""), str(get(b, "total").get("line") or "")
        if ta.startswith("O ") and tb.startswith("U "):
            n += _put_market(ev, "ou", "bookmakereu", upd, (_am(get(a, "total").get("price")), half(ta[2:])),
                             (_am(get(b, "total").get("price")), half(tb[2:])))
    return n


# --- Underdog Predict -----------------------------------------------------------------------

def add_predict(events: list[dict], body: dict, now: float) -> int:
    d, n = body.get("data") or {}, 0
    upd = _ts((body.get("meta") or {}).get("timestamp"))
    if upd is None or now - upd > MAX_AGE["underdogpredict"] or not isinstance(d, dict):
        return 0
    games = {g.get("id"): g for g in d.get("games") or []}
    for x in d.get("over_under_lines") or []:
        st = ((x.get("over_under") or {}).get("appearance_stat")) or {}
        g, opts = games.get(st.get("match_id")) or {}, x.get("options") or []
        title = g.get("full_team_names_title") or ""
        if x.get("status") != "active" or x.get("live_event") or g.get("status") != "scheduled" or len(opts) != 2 \
                or st.get("match_type") != "Game" or title.count(" @ ") != 1 or any(o.get("status") != "active" for o in opts):
            continue
        away, home = title.split(" @ ")
        ev = find_game(away, home, _ts(g.get("scheduled_at")), events)
        if not ev or _state(ev, now) != "pregame":
            continue
        by = {o.get("choice"): o for o in opts}
        stat = st.get("stat")
        if stat in ("moneyline", "spread"):
            a, h = by.get("away"), by.get("home")
            if not a or not h or a.get("selection_header") != away or h.get("selection_header") != home:
                continue
            if stat == "moneyline":
                if a.get("selection_subheader") != "To win" or h.get("selection_subheader") != "To win":
                    continue
                n += _put_market(ev, "ml", "underdogpredict", upd, (_am(a.get("american_price")), None),
                                 (_am(h.get("american_price")), None))
            else:
                ln = [re.fullmatch(r"([+-]\d+(?:\.5)?) Spread", o.get("selection_subheader") or "") for o in (a, h)]
                if all(ln):
                    n += _put_market(ev, "sp", "underdogpredict", upd, (_am(a.get("american_price")), float(ln[0].group(1))),
                                     (_am(h.get("american_price")), float(ln[1].group(1))))
        elif stat == "points":
            o, u = by.get("higher"), by.get("lower")
            if not o or not u:
                continue
            ln = [re.fullmatch(rf"{w} (\d+(?:\.5)?) Total (?:Points|Goals)", s.get("selection_subheader") or "")
                  for w, s in (("Over", o), ("Under", u))]
            if all(ln):
                n += _put_market(ev, "ou", "underdogpredict", upd, (_am(o.get("american_price")), float(ln[0].group(1))),
                                 (_am(u.get("american_price")), float(ln[1].group(1))))
    return n


# --- player props (FanDuel, DraftKings, Caesars, Novig) -----------------------------------------

def _imp(am: str) -> float:
    v = float(am)
    return 100 / (v + 100) if v > 0 else -v / (-v + 100)


def add_props(league: str, events: list[dict], body: dict, now: float) -> int:
    """Two-way lines only. A book listing several lines for one player/stat keeps the one at
    Pinnacle's number, else the most even one. Returns props added."""
    stats, by_id, n = PROP_STATS.get(league) or {}, {e["eventID"]: e for e in events}, 0
    # Every line each book lists is also kept in entry["alts"][book] = [[line, over american, under american
    # or None, updated], ...] (2026-12-07): a book's main line is one number, but its alternate lines often
    # include the app's exact number - ev_screener.pickem_fair reads them there.
    for g in body.get("data") or []:
        ev = by_id.get(g.get("gameId"))
        if not ev:
            continue
        t = ev["teams"]
        if (g.get("homeTeam"), g.get("awayTeam")) != (t["home"]["names"]["long"], t["away"]["names"]["long"]):
            continue
        if _state(ev, now) != ("live" if g.get("isLive") else "pregame"):
            continue
        # Pinnacle first: the other books then keep the line at Pinnacle's number
        for bk in sorted(g.get("books") or [], key=lambda b: b.get("key") != "pinnacle"):
            book = PROP_BOOKS.get(bk.get("key"))
            if not book:
                continue
            cand: dict = {}
            for p in bk.get("props") or []:
                stat, name = stats.get(p.get("category")), (p.get("playerName") or "").strip()
                stat, period = stat if isinstance(stat, tuple) else (stat, "game")
                o, u, upd = _am(p.get("overPrice")), _am(p.get("underPrice")), _ts(p.get("lastUpdate") or bk.get("lastUpdate"))
                if None not in (o, u) and not 0.995 <= _imp(o) + _imp(u) <= 1 + MAX_PROP_HOLD:
                    continue          # a thin quote: no fair price in it
                if not stat or not name or o is None or upd is None or p.get("line") is None or p.get("withdrawn") \
                        or now - upd > MAX_AGE["props"] or (g.get("isLive") and now - upd > 120):
                    continue
                ln = float(p["line"])
                if u is None:                     # one-sided: only the regular books, "N or more" = over N - 0.5
                    if book not in ONE_SIDED_BOOKS:
                        continue
                    ln = ln - 0.5 if ln == int(ln) else ln
                cand.setdefault((stat, period, player_id(name, league)), []).append((ln, o, u, upd, name, p))
            for (stat, period, pid), rows in cand.items():
                base = f"{stat}-{pid}-{period}-ou-"
                ev.setdefault("players", {}).setdefault(pid, {"name": rows[0][4]})
                for side in ("over", "under"):       # both sides exist even when only one-sided prices do
                    e = ev["odds"].setdefault(base + side, {"oddID": base + side, "statID": stat, "statEntityID": pid,
                                                            "periodID": period, "betTypeID": "ou", "sideID": side,
                                                            "byBookmaker": {}, "playerID": pid})
                ev["odds"][base + "over"].setdefault("alts", {})[book] = [[r[0], r[1], r[2], r[3]] for r in rows]
                two = [r for r in rows if r[2] is not None]
                if not two:
                    continue
                pin = ((ev["odds"].get(base + "over") or {}).get("byBookmaker") or {}).get("pinnacle") or {}
                ln, o, u, upd, name, p = min(two, key=lambda r: (r[0] != pin.get("overUnder"), abs(_imp(r[1]) - _imp(r[2]))))
                for side, am, lk in (("over", o, "over_link"), ("under", u, "under_link")):
                    link = p.get(lk) or p.get("event_link")
                    _put(ev, base + side, book, am, upd, {"overUnder": ln, **({"deeplink": link} if link else {})}, playerID=pid)
                n += 1
    return n


# --- reading them ----------------------------------------------------------------------------

def add_all(league: str, events: list[dict], now: float | None = None) -> dict:
    """Read every extra book for one league and add its prices. One book failing never stops the
    others. In place; {book: prices added}."""
    now = time.time() if now is None else now
    out: dict = {}
    if not ON or not events:
        return out
    soon = [e for e in events if (_ts((e.get("status") or {}).get("startsAt")) or 0) < now + AHEAD_S]
    if not soon:
        return out
    jobs = []
    if league in BETONLINE:
        jobs.append(("betonline", f"/api/v2/betonline/{BETONLINE[league]}", {}, lambda b: add_betonline(soon, b, now)))
    if league in BOOKMAKER:
        sp, lg = BOOKMAKER[league]
        jobs.append(("bookmakereu", f"/api/v2/bookmaker/{sp}", {"league": lg}, lambda b: add_bookmaker(soon, b, now)))
    if league in PROPS:
        jobs.append(("props", f"/api/v1/{PROPS[league]}/props", {"books": "pinnacle,fanduel,draftkings,caesars,novig,betmgm"},
                     lambda b: add_props(league, soon, b, now)))
    if league in PREDICT:
        jobs.append(("underdogpredict", f"/api/v2/underdogpredict/{PREDICT[league]}", {}, lambda b: add_predict(soon, b, now)))
    for name, path, params, fn in jobs:
        try:
            out[name] = fn(owls_client.get(path, cache_s=EVERY[name], low=True, **params))
        except RuntimeError as e:             # budget: skipped this time
            log.debug("owls %s %s: %s", league, name, e)
        except Exception as e:  # noqa: BLE001
            log.warning("owls %s %s failed: %s", league, name, e)
    return out
