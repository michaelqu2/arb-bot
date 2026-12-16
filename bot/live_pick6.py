"""DraftKings Pick6 LIVE lines vs the live sportsbooks (2026-12-01, Michael: "yes, include them" - after a first check
found 7 live Pick6 picks at 2%+ out of 201 comparable ones in one snapshot, most resting on a single book).

Owls' Pick6 copy (GET /api/v2/pick6/{sport}, ~8 s old) carries the in-game lines with each side's real payout multiplier
and the player's current stat. bot/pickem_more.py skips them (pregame only); here they are:
  - priced against the live books' chance at EXACTLY that number (bot/entry.py's live props: FanDuel / DraftKings /
    Caesars / Pinnacle ... via Owls + SportsGameOdds, nothing older than 60 s, never estimated);
  - shown on the Pick'em page's Live tab (entry.live_board());
  - recorded: every pick that reaches 0%+ edge once per (prop, number, side), then followed: the books' chance at the same
    number and whether Pick6 still offers it at +10 s / +30 s / +60 s / +5 min, and graded from the box score.
Payout: the same 3-pick 6x entry the pregame test assumes (bot/pick_test.py ENTRY; third-party figure). Read-only.
LIVE_PICK6=0 turns the recorder off.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import threading
import time

from . import bet_test as bt
from . import entry as en
from .pickem_board import norm_name
from .pickem_more import PICK6_SPORTS, PICK6_STATS, _f, _iso_ts

log = logging.getLogger("arb_bot.live_pick6")
ON = os.getenv("LIVE_PICK6", "1") != "0"
EVERY_S = 2.0               # 2026-12-15: 3 -> 2 s (Michael: "add speed too"). 2026-12-02 (Michael: "read pick6 faster, but I don't want to limit the volume"): was 10 s;
                            # Owls' own copy is ~8 s old, so this mostly saves waiting for our next read. Nothing filtered more.
MAX_FEED_AGE_S = 45.0          # Owls' copy older than this: not used
MARKS = (5, 10, 30, 60, 300)
EXCH_EVERY_S = 60.0            # how often the exchange prop index (which Kalshi / Polymarket market is which line) is rebuilt
EXCH_MAX_GAP = 0.08            # an exchange book whose YES ask + NO ask is over 1.08 is too wide to read a chance from

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_picks (id INTEGER PRIMARY KEY, ts REAL, app TEXT, bkey TEXT UNIQUE, event_id TEXT, odd_id TEXT, league TEXT,
 game TEXT, player TEXT, stat TEXT, line REAL, side TEXT, mult REAL, be REAL, p REAL, n INTEGER, n_sharp INTEGER, edge REAL, book_age REAL,
 feed_age REAL, now_stat REAL, books TEXT, marks TEXT DEFAULT '{}', marks_done INTEGER DEFAULT 0, result TEXT, actual REAL, settled REAL);
"""
# 2026-12-15 (Michael: "use exchange book and have more live book add speed too"): p = the combined chance (books and
# exchanges averaged half-half when both exist); p_books / p_exch kept separately so each can be judged on its own.
_ADD = {"p_books": "REAL", "n_books": "INTEGER", "p_exch": "REAL", "n_exch": "INTEGER", "exch": "TEXT", "seen_s": "REAL", "v2": "INTEGER"}
_ready: set = set()


def conn():
    c = bt.conn()
    if bt.DB not in _ready:
        c.executescript(SCHEMA)
        have = {r[1] for r in c.execute("PRAGMA table_info(live_picks)")}
        for k, t in _ADD.items():
            if k not in have:
                c.execute(f"ALTER TABLE live_picks ADD COLUMN {k} {t}")
        c.commit()
        _ready.add(bt.DB)
    return c


def parse(league: str, data: dict) -> list[dict]:
    """Owls' Pick6 cards -> every open LIVE single-player line (each number separately). Pure."""
    stats, out = PICK6_STATS.get(league, {}), []
    for key, c in (data or {}).items():
        if not key.startswith("cards-"):
            continue
        mk, ents = c.get("pickSixMarketById") or {}, c.get("entityInfoByDkId") or {}
        for card in (c.get("pickCardByPickableId") or {}).values():
            if len(card.get("entities") or []) != 1 or len(card["entities"][0].get("compIds") or []) != 1:
                continue
            name = (ents.get(str(card["entities"][0].get("dkId"))) or {}).get("fullName")
            for m in card.get("activePickableMarkets") or []:
                mkt = mk.get(str(m.get("pickSixMarketId"))) or {}
                stat = stats.get(mkt.get("name"))
                if not name or not stat or not m.get("isLive") or m.get("isPaused") or m.get("promoPickTypeId") != 1 \
                        or mkt.get("propositionNameById") != {"1": "More", "2": "Less"}:
                    continue
                sel = {s.get("statLinePropositionId"): _f(s.get("standingsMultiplier")) for s in m.get("activeSelections") or []}
                line = _f(m.get("targetValue"))
                if line is None or not (sel.get(1) or sel.get(2)):
                    continue
                out.append({"league": league, "player": name, "norm": norm_name(name), "stat_id": stat[0], "period": stat[1],
                            "display_stat": mkt.get("name"), "line": line, "mult_over": sel.get(1), "mult_under": sel.get(2),
                            "now_stat": _f(m.get("liveStatValue"))})
    return out


def _index(props: dict) -> dict:
    """(league, player, statID, period code) -> [prop]: the live props bot/entry.py reads."""
    idx = collections.defaultdict(list)
    for p in props.values():
        if not p.get("live"):
            continue
        parts = p["odd_id"].split("-")
        idx[(p.get("league"), norm_name(p["player"]), parts[0], parts[-3])].append(p)
    return idx


def exch_index(live_events: list[dict], now: float) -> dict:
    """(league, player, statID, 'game') -> [{venue, line, ref, over}] for every Kalshi / Polymarket US player-prop rung of
    a game in progress. Kalshi: its own prop series (bot/kalshi_map listing), game matched by the two team names and
    date in the rules text; Polymarket US: its prop markets, game in progress by its own start time. 'over' = which
    contract side is the over (Kalshi yes, Polymarket long). One player in two live games: dropped (never guessed)."""
    from . import kalshi_map as km
    from . import pm_map as pm
    out: dict = collections.defaultdict(list)
    evs_by = collections.defaultdict(list)
    for e in live_events:
        evs_by[e.get("leagueID")].append(e)
    games: dict = collections.defaultdict(set)
    for lg, evs in evs_by.items():
        cache: dict = {}
        for ser, (stat, rx, mode, _yn) in (km.PROP_SERIES.get(lg) or {}).items():
            if mode != "plus":
                continue
            for m in ((km.KMAP.markets.get(lg) or {}).get(ser) or []):
                if m.get("status") not in ("active", "open") or m.get("strike_type") != "greater" or m.get("floor_strike") is None:
                    continue
                pp = km.parse_prop(m.get("rules_primary"), rx)
                if not pp or km.rules_period(m.get("rules_primary")) != "game" or abs(float(m["floor_strike"]) - (int(pp[1]) - .5)) > 1e-9:
                    continue
                key = (pp[2], pp[3], pp[4])
                if key not in cache:
                    cache[key] = km.match_event(*key, evs)
                hit = cache[key]
                if not hit:
                    continue
                k = (lg, norm_name(pp[0]), stat, "game")
                games[k].add(hit[0].get("eventID"))
                out[k].append({"venue": "kalshi", "line": float(m["floor_strike"]), "ref": m["ticker"], "over": "yes",
                               "event_id": hit[0].get("eventID")})
        if lg in pm.LEAGUES:
            for pe in pm.PM._list(lg, now):
                st = pm._ts(pe.get("startTime"))
                if st is None or st > now or now - st > 5 * 3600 or pe.get("closed") or pe.get("ended"):
                    continue
                for m in pe.get("markets") or []:
                    mm = pm._PROP.search(m.get("description") or "")
                    if m.get("closed") or not mm or not m.get("slug"):
                        continue
                    stat = pm.PROP_STATS.get(mm.group("stat"))
                    sd = {bool(x.get("long")): x for x in m.get("marketSides") or []}
                    if not stat or set(sd) != {True, False} or sd[True].get("description") != "Yes" or pm._period(mm.group("rest"), m.get("description") or "") != "game":
                        continue
                    k = (lg, norm_name(mm.group("p")), stat, "game")
                    games[k].add("pm:" + str(pe.get("slug") or pe.get("id")))
                    out[k].append({"venue": "polymarket", "line": int(mm.group("n")) - .5, "ref": m["slug"], "over": "long"})
    # a player in two live games (same name): never guess. Kalshi and Polymarket ids differ, so only compare within a venue.
    for k in list(out):
        if len({g for g in games[k] if not g.startswith("pm:")}) > 1 or len({g for g in games[k] if g.startswith("pm:")}) > 1:
            out.pop(k)
    return dict(out)


def exch_chance(rungs: list[dict], line: float, ladders=None) -> dict:
    """The exchanges' chance of the OVER at exactly `line`: each venue's book midpoint (YES ask and 1 - NO ask), only
    if that book isn't wider than EXCH_MAX_GAP. {p, n, books}. Pure given `ladders` (ref, venue) -> {...}."""
    from . import kalshi_live_books as klb
    from . import pm_live_books as plb
    got = {}
    for r in rungs:
        if abs(r["line"] - line) > 1e-9:
            continue
        lad = ladders(r) if ladders else (klb.LIVE.ladders(r["ref"]) if r["venue"] == "kalshi" else plb.LIVE.ladders(r["ref"]))
        if not lad:
            continue
        o, u = ("yes", "no") if r["over"] == "yes" else ("long", "short")
        if not lad.get(o) or not lad.get(u):
            continue
        oa, ua = lad[o][0][0], lad[u][0][0]
        if not (0 < oa < 1 and 0 < ua < 1) or oa + ua - 1 > EXCH_MAX_GAP or oa + ua < 1:
            continue
        got[r["venue"]] = round((oa + 1 - ua) / 2, 4)
    return {"p": sum(got.values()) / len(got) if got else None, "n": len(got), "books": got}


def price_lines(lines: list[dict], props: dict, now: float, be: float, exch: dict | None = None, ladders=None) -> list[dict]:
    """Each Pick6 side with the books' chance at that exact number, the exchanges' chance at that number, and the two
    combined (half-half when both). Sides nobody prices are dropped. Pure given `ladders`."""
    from .owls_pinnacle import player_id
    idx, out = _index(props), []
    for ln in lines:
        cands = idx.get((ln["league"], ln["norm"], ln["stat_id"], ln["period"])) or []
        if len(cands) > 1:                        # two games: never guess
            continue
        p = cands[0] if cands else None
        rungs = (exch or {}).get((ln["league"], ln["norm"], ln["stat_id"], ln["period"])) or []
        x = exch_chance(rungs, ln["line"], ladders) if rungs else {"p": None, "n": 0, "books": {}}
        if p is None and x["p"] is None:
            continue
        if p is None:                             # exchanges only: the game comes from the Kalshi match
            ev = next((r.get("event_id") for r in rungs if r.get("event_id")), None)
            if not ev:
                continue
            odd = f"{ln['stat_id']}-{player_id(ln['player'], ln['league'])}-{ln['period']}-ou-over"
            p = {"key": f"{ev}|{odd}", "event_id": ev, "odd_id": odd, "game": ev.split(":", 1)[-1].rsplit("-", 1)[0].replace("@", " @ "), "quotes": {}, "live": True}
        for side, mult in (("over", ln["mult_over"]), ("under", ln["mult_under"])):
            if not mult:
                continue
            v = en.price(p, ln["line"], side, now) if p.get("quotes") else {"p": None, "n": 0, "n_sharp": 0, "age": None, "spread": None, "books": []}
            px = None if x["p"] is None else (x["p"] if side == "over" else 1 - x["p"])
            pb = v["p"]
            if pb is None and px is None:
                continue
            pc = (pb + px) / 2 if pb is not None and px is not None else pb if pb is not None else px
            out.append({"key": p["key"], "event_id": p["event_id"], "odd_id": p["odd_id"], "app": "pick6", "app_name": "DraftKings Pick6",
                        "player": ln["player"], "stat": ln["display_stat"], "period": "", "game": p["game"], "league": ln["league"], "live": True,
                        "line": ln["line"], "side": side, "mult": mult, "be": be, "p": pc, "n": v["n"] + x["n"], "n_sharp": v["n_sharp"], "age": v["age"],
                        "spread": v["spread"], "edge": pc * mult / be - 1, "now_stat": ln["now_stat"],
                        "p_books": pb, "n_books": v["n"], "p_exch": px, "n_exch": x["n"], "exch": x["books"],
                        "edge_books": None if pb is None else pb * mult / be - 1, "edge_exch": None if px is None else px * mult / be - 1,
                        "books": {b["book"]: b["p"] for b in v["books"] if b["at"]}, "seen_s": ln.get("seen_s")})
    return out


class Recorder:
    def __init__(self):
        self.rows: list[dict] = []
        self.ts = 0.0
        self.feed_ts: dict = {}
        self.err: dict = {}
        self.lock = threading.Lock()
        self.thread = None
        self.open: dict = {}                        # id -> row being followed
        self.exch: dict = {}
        self.exch_ts = 0.0
        self.first_seen: dict = {}                  # (player, stat, period, line, side, mult) -> first time in the feed

    def start(self):
        if ON and self.thread is None:
            self.thread = threading.Thread(target=self._loop, daemon=True, name="live-pick6")
            self.thread.start()

    def _loop(self):
        while True:
            t0 = time.time()
            try:
                self.step(t0)
            except Exception:  # noqa: BLE001
                log.exception("live pick6")
            time.sleep(max(1.0, EVERY_S - (time.time() - t0)))

    def lines(self, now: float) -> list[dict]:
        from . import owls_client
        out = []
        live = {e.get("leagueID") for e in en.events() if en.es._event_info(e)["live"]}
        for lg, sp in PICK6_SPORTS.items():
            if lg not in live:              # only sports with a game in progress (each read costs Owls budget)
                continue
            try:
                body = owls_client.get(f"/api/v2/pick6/{sp}", cache_s=max(1.0, EVERY_S - 1), low=True)
                ts = _iso_ts((body.get("meta") or {}).get("cacheTimestamp"))
                self.feed_ts[lg] = ts
                if ts is None or now - ts > MAX_FEED_AGE_S:
                    continue
                out += parse(lg, body.get("data") or {})
                self.err.pop(lg, None)
            except Exception as e:  # noqa: BLE001
                self.err[lg] = str(e)[:120]
        return out

    def step(self, now: float) -> None:
        from .pick_test import breakeven
        live = any(en.es._event_info(e)["live"] for e in en.events())
        if not live and not self.open:
            with self.lock:
                self.rows = []
            return
        en.LIVE.want()                              # keep the live book prices flowing while games are on
        lines = self.lines(now)
        self._exchanges(now)
        for ln in lines:                            # how long each line (number + payout) had been up when we priced it
            for side in ("over", "under"):
                k = (ln["norm"], ln["stat_id"], ln["period"], ln["line"], side, ln["mult_" + side])
                self.first_seen.setdefault(k, now)
            ln["seen_s"] = now - min(self.first_seen.get((ln["norm"], ln["stat_id"], ln["period"], ln["line"], sd, ln["mult_" + sd]), now)
                                     for sd in ("over", "under"))
        if len(self.first_seen) > 200000:
            self.first_seen = {k: v for k, v in self.first_seen.items() if now - v < 6 * 3600}
        rows = price_lines(lines, en.LIVE.props(), time.time(), breakeven("pick6"), self.exch) if lines else []
        with self.lock:
            self.rows, self.ts = rows, now
        self.record(rows, lines, now)
        if now % 600 < EVERY_S:
            settle(now)

    def _exchanges(self, now: float) -> None:
        """Rebuild the exchange prop index now and then, and keep those markets' books streaming."""
        if now - self.exch_ts < EXCH_EVERY_S:
            return
        self.exch_ts = now
        try:
            from . import kalshi_live_books as klb
            from . import pm_live_books as plb
            evs = [e for e in en.events() if en.es._event_info(e)["live"]]
            self.exch = exch_index(evs, now)
            rungs = [r for v in self.exch.values() for r in v]
            klb.LIVE.want([r["ref"] for r in rungs if r["venue"] == "kalshi"], now)
            plb.LIVE.want([r["ref"] for r in rungs if r["venue"] == "polymarket"], now)
            self.err.pop("exchanges", None)
        except Exception as e:  # noqa: BLE001
            self.err["exchanges"] = str(e)[:120]
            log.exception("live pick6 exchanges")

    def record(self, rows: list[dict], lines: list[dict], now: float) -> None:
        offered = {(ln["norm"], ln["stat_id"], ln["period"], ln["line"]): ln for ln in lines}
        by = {(r["key"], r["line"], r["side"]): r for r in rows}
        with bt._lock:
            c = conn()
            for r in rows:
                # recorded when ANY of the three prices (combined / books / exchanges) says 0%+, so each can be judged
                if max(e for e in (r["edge"], r["edge_books"], r["edge_exch"]) if e is not None) < 0:
                    continue
                bkey = f"{r['key']}|{r['line']}|{r['side']}"
                cur = c.execute("INSERT OR IGNORE INTO live_picks (ts, app, bkey, event_id, odd_id, league, game, player, stat, line, side, mult, be, p, n, n_sharp,"
                                " edge, book_age, feed_age, now_stat, books, p_books, n_books, p_exch, n_exch, exch, seen_s, v2)"
                                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                                (now, "pick6", bkey, r["event_id"], r["odd_id"], r["league"], r["game"], r["player"], r["stat"], r["line"], r["side"],
                                 r["mult"], r["be"], r["p"], r["n"], r["n_sharp"], r["edge"], r["age"],
                                 now - (self.feed_ts.get(r["league"]) or now), r["now_stat"], json.dumps(r["books"]),
                                 r["p_books"], r["n_books"], r["p_exch"], r["n_exch"], json.dumps(r["exch"]), r.get("seen_s")))
                if cur.rowcount:
                    self.open[cur.lastrowid] = {"ts": now, "key": r["key"], "line": r["line"], "side": r["side"], "mult": r["mult"], "marks": {},
                                                "pk": (norm_name(r["player"]), r["odd_id"].split("-")[0], r["odd_id"].split("-")[-3])}
            for pid, o in list(self.open.items()):
                for m in MARKS:
                    if str(m) in o["marks"] or now - o["ts"] < m:
                        continue
                    r = by.get((o["key"], o["line"], o["side"]))
                    ln = offered.get((*o["pk"], o["line"]))
                    still = bool(ln) and abs((ln.get("mult_" + o["side"]) or 0) - o["mult"]) < .005
                    o["marks"][str(m)] = {"p": None if r is None else round(r["p"], 4), "n": None if r is None else r["n"], "still": still,
                                          "pb": None if r is None or r["p_books"] is None else round(r["p_books"], 4),
                                          "px": None if r is None or r["p_exch"] is None else round(r["p_exch"], 4)}
                done = len(o["marks"]) == len(MARKS) or now - o["ts"] > 900
                c.execute("UPDATE live_picks SET marks=?, marks_done=? WHERE id=?", (json.dumps(o["marks"]), int(done), pid))
                if done:
                    self.open.pop(pid)
            c.commit()


def settle(now: float | None = None, fetch=None) -> int:
    """Grade finished live picks from the box score (same rules as the pregame pick test)."""
    from . import screener_sim as ss
    now = time.time() if now is None else now
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT id, event_id, odd_id, line, side, ts FROM live_picks WHERE result IS NULL AND ts<?", (now - 3 * 3600,))]
    ev: dict = {}
    ids = sorted({r["event_id"] for r in rows})
    for i in range(0, len(ids), 25):
        for e in (fetch or ss.fetch_results)(ids[i:i + 25]):
            ev[e.get("eventID")] = e
    out = []
    for r in rows:
        e = ev.get(r["event_id"])
        s = ((e or {}).get("odds") or {}).get(r["odd_id"], {}).get("score")
        if s is not None:
            s = float(s)
            out.append(("push" if s == r["line"] else "win" if (s > r["line"]) == (r["side"] == "over") else "loss", s, now, r["id"]))
        elif now - r["ts"] > 4 * 86400:
            out.append(("unresolvable", None, now, r["id"]))
    with bt._lock:
        c = conn()
        c.executemany("UPDATE live_picks SET result=?, actual=?, settled=? WHERE id=?", out)
        c.commit()
    return len(out)


def summary() -> dict:
    """How the recorded live picks are doing so far."""
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT edge, n, mult, be, p, marks, result FROM live_picks")]
    g = [r for r in rows if r["result"] in ("win", "loss")]
    at30 = [(r, json.loads(r["marks"] or "{}").get("30")) for r in rows]
    at30 = [(r, m) for r, m in at30 if m]
    e30 = [m["p"] * r["mult"] / r["be"] - 1 for r, m in at30 if m["p"] is not None]
    # per-pick result in units of the pick's stake share: a win is worth mult / break-even, a loss loses it (a proxy - entries win or lose together)
    return {"recorded": len(rows), "graded": len(g), "won": sum(r["result"] == "win" for r in g), "expected_wins": round(sum(r["p"] for r in g), 2),
            "units": round(sum(r["mult"] / r["be"] - 1 if r["result"] == "win" else -1 for r in g), 2),
            "edge_at_bet": round(sum(r["edge"] for r in rows) / len(rows), 4) if rows else None,
            "still_30s": round(sum(m["still"] for _, m in at30) / len(at30), 3) if at30 else None,
            "edge_30s": round(sum(e30) / len(e30), 4) if e30 else None}


REC = Recorder()
