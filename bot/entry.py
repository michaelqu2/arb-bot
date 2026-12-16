"""Build a pick'em entry, pregame or live (2026-12-01, Michael: "make the pick'em build entry easy and convenient. it should
be easy to use even in live too").

The page asks this module to price any line the person sees in an app - including live lines no public feed carries
(Underdog's in-game board needs a login): search the player, enter the number and the pick's payout, get the books'
chance at exactly that number. Pregame: the screener's own prices. Live: the sportsbooks' in-play props, read every few
seconds only while the page is in use (Owls /props + SportsGameOdds' full live games), never older than LIVE_MAX_AGE_S.
Read-only apart from the list of entries the person says they placed.
"""
from __future__ import annotations

import json
import logging
import statistics as S
import threading
import time

from . import bet_test as bt
from . import ev_screener as es
from . import line_shift
from .pickem_board import norm_name

log = logging.getLogger("arb_bot.entry")
APPS = {"underdog_std": "Underdog entry (2+ picks)", "underdog": "Underdog single pick", "sleeper": "Sleeper", "pick6": "DraftKings Pick6", "prizepicks": "PrizePicks"}
LIVE_MAX_AGE_S = 60.0
PRE_MAX_AGE_S = 1800.0
OWLS_S, SGO_S = 3.0, 6.0        # live book props (2026-12-02: was 7 / 12 s; 2026-12-15 Owls 5 -> 3 s, faster for live Pick6)
LIVE_MAX_CHANCE = 0.57
IDLE_S = 180.0                                   # nobody looking: stop polling
OWLS_BOOKS = ("fanduel", "draftkings", "caesars", "betmgm", "novig", "pinnacle")

SCHEMA = """CREATE TABLE IF NOT EXISTS entries (id INTEGER PRIMARY KEY, ts REAL, app TEXT, stake REAL, payout REAL, chance REAL, live INTEGER, legs TEXT,
 result TEXT, won REAL, settled REAL);"""
_have_schema: set = set()
# Underdog entries Michael checked in the app: (picks multiplied, what Underdog paid). 2026-12-01 Eberle +
# Bailey (different games); 2026-12-02 Jarrett Allen + Isaac Okoro (same team).
KNOWN_UD_GAPS = ((3.80, 3.64), (4.04, 3.97))


def conn():
    c = bt.conn()
    if bt.DB not in _have_schema:
        c.executescript(SCHEMA)
        if "product" not in {r[1] for r in c.execute("PRAGMA table_info(entries)")}:
            c.execute("ALTER TABLE entries ADD COLUMN product REAL")      # the picks' prices multiplied (Underdog)
        c.commit()
        _have_schema.add(bt.DB)
    return c


# --- props and their prices -----------------------------------------------------------

def quotes(entry: dict, under: dict) -> dict:
    """{book: [line, over chance, updated]} for every book whose two sides make sense. Pure."""
    qa, qb = es._quotes(entry, "ou"), es._quotes(under, "ou")
    out = {}
    for k in qa:
        if k in es.PICKEM_BOOKS or k not in qb:
            continue
        v = es._two_way(qa, qb, k)
        if v and not es.bad_two_way(k, 1 / qa[k][1] + 1 / qb[k][1] - 1):
            out[k] = [v[0], v[1], min(qa[k][3] or 0, qb[k][3] or 0)]
    return out


def app_lines(entry: dict, under: dict) -> dict:
    out = {}
    for app in es.PICKEM_BOOKS:
        x = (entry.get("byBookmaker") or {}).get(app) or (under.get("byBookmaker") or {}).get(app)
        ln = es._line(entry, x, "ou") if isinstance(x, dict) and x.get("available") is not False else None
        if ln is not None:
            out[app] = [ln, es._parse_ts(x.get("lastUpdatedAt")) or 0]
    return out


def prop(ev: dict, odd_id: str, entry: dict, under: dict, stat: str, period: str, entity: str, live: bool | None = None) -> dict:
    info = es._event_info(ev)
    ls = es.PICKEM_STATS.get(es._SPORT_OF.get(info["league"], ""), {}).get(stat) if period == "game" else None
    return {"key": f"{info['event_id']}|{odd_id}", "event_id": info["event_id"], "odd_id": odd_id, "league": info["league"], "game": info["event"],
            "live": info["live"] if live is None else live, "start": info["start_ts"], "player": es._player_name(ev, entity), "stat": es.stat_label(stat),
            "period": "" if period == "game" else es.PERIODS.get(period, period.upper()), "ls_stat": ls, "quotes": quotes(entry, under), "apps": app_lines(entry, under)}


def price(p: dict, line: float, side: str, now: float) -> dict:
    """The books' chance of `side` at exactly `line`. Pre-game, when no book has the number, an estimate from nearby
    numbers (marked); live never estimated. Pure."""
    live = p["live"]
    lim = LIVE_MAX_AGE_S if live else PRE_MAX_AGE_S
    f = (lambda x: x) if side == "over" else (lambda x: 1 - x)
    q = {k: v for k, v in p["quotes"].items() if v[2] and now - v[2] <= lim}
    at = {k: v[1] for k, v in q.items() if abs(v[0] - line) < 1e-9}
    base = lambda k: k.split("@")[0]  # noqa: E731 - "<book>@<line>" = that book's alternate line
    sharp, rest = {k: v for k, v in at.items() if base(k) in es.SHARP_BOOKS}, {k: v for k, v in at.items() if base(k) not in es.SHARP_BOOKS}
    mean = lambda d: sum(d.values()) / len(d)  # noqa: E731
    chance = 0.5 * mean(sharp) + 0.5 * mean(rest) if sharp and rest else mean(at) if at else None
    est = False
    if chance is None and not live and p.get("ls_stat") and es.nearby_ok(p["ls_stat"], line):
        mv = [(x, abs(x - v[1])) for k, v in q.items() if abs(v[0] - line) <= max(1.0, .2 * line)
              and (x := line_shift.prob_at_line(v[1], v[0], line, "higher", p["ls_stat"])) is not None and .05 <= x <= .95]
        # the same trust rule as the board (ev_screener.nearby_estimate, refit 2026-12-04 on graded lab lines)
        ne = es.nearby_estimate(sum(x for x, _ in mv) / len(mv), sum(j for _, j in mv) / len(mv), line, p.get("league") or "") if len(mv) >= 2 else None
        if ne:
            chance, est = ne[0], True
    books = sorted(({"book": k, "name": es.book_name(base(k)) + (" (alt)" if "@" in k else ""), "line": v[0], "p": round(f(v[1]), 4), "age": round(now - v[2]),
                     "at": k in at, "sharp": base(k) in es.SHARP_BOOKS}
                    for k, v in q.items()), key=lambda b: (not b["at"], not b["sharp"], b["name"]))
    nums = [v[0] for k, v in q.items() if "@" not in k]
    return {"p": None if chance is None else f(chance), "n": len(at), "n_sharp": len(sharp), "est": est, "spread": max(at.values()) - min(at.values()) if len(at) > 1 else None,
            "age": min((now - q[k][2] for k in (at or q)), default=None), "books": books, "number": S.median(nums) if nums else None, "n_books": len(q)}


# --- live props, read only while the page is in use -------------------------------------

class Live:
    def __init__(self):
        self.asked = 0.0
        self.sgo: dict = {}                      # key -> prop (SportsGameOdds)
        self.owls: dict = {}                     # (event_id, norm player, stat) -> {book: [line, p_over, ts]}
        self.owls_meta: dict = {}
        self.ts = {"sgo": 0.0, "owls": 0.0}
        self.err: dict = {}
        self.thread = None
        self.lock = threading.Lock()

    def want(self):
        self.asked = time.time()
        if self.thread is None:
            self.thread = threading.Thread(target=self._loop, daemon=True, name="entry-live")
            self.thread.start()

    def _loop(self):
        import requests
        sess = requests.Session()
        while True:
            now = time.time()
            if now - self.asked > IDLE_S:
                time.sleep(1)
                continue
            try:
                if now - self.ts["sgo"] >= SGO_S:
                    self.read_sgo(sess, now)
                if now - self.ts["owls"] >= OWLS_S:
                    self.read_owls(now)
            except Exception:  # noqa: BLE001
                log.exception("live props")
            time.sleep(1)

    def read_sgo(self, sess, now):
        from . import sgo_sharp
        self.ts["sgo"] = now
        if not sgo_sharp.ON:                     # SportsGameOdds dropped: live props from Owls only
            self.sgo = {}
            return
        try:
            evs = sgo_sharp._get_all(sess, live="true")
            self.err.pop("sgo", None)
        except Exception as e:  # noqa: BLE001
            self.err["sgo"] = str(e)[:120]
            return
        got = from_sgo(evs, events())
        with self.lock:
            self.sgo = got

    def read_owls(self, now):
        from . import owls_client
        from .owls_books import PROPS
        self.ts["owls"] = now
        live = {e.get("leagueID") for e in events() if es._event_info(e)["live"]} | {p["league"] for p in self.sgo.values()}
        out: dict = {}
        meta: dict = {}
        for lg in sorted(live & set(PROPS)):
            try:
                body = owls_client.get(f"/api/v1/{PROPS[lg]}/props", cache_s=OWLS_S - 2, low=True, books=",".join(OWLS_BOOKS))
                o, m = from_owls(body, lg, now)
                out.update(o)
                meta.update(m)
                self.err.pop("owls", None)
            except Exception as e:  # noqa: BLE001
                self.err["owls"] = str(e)[:120]
        with self.lock:
            self.owls, self.owls_meta = out, meta

    def props(self) -> dict:
        """key -> prop, the two feeds merged (the newer quote of each book wins)."""
        with self.lock:
            sgo, ow, meta = dict(self.sgo), dict(self.owls), dict(self.owls_meta)
        out = {}
        for k, p in sgo.items():
            extra = ow.pop((p["event_id"], norm_name(p["player"]), p["odd_id"].split("-")[0]), None) if not p["period"] else None
            q = dict(p["quotes"])
            for b, v in (extra or {}).items():
                if b not in q or v[2] > q[b][2]:
                    q[b] = v
            out[k] = {**p, "quotes": q}
        for kk, q in ow.items():
            m = meta.get(kk)
            if m:
                out[m["key"]] = {**m, "quotes": q, "apps": {}}
        return out


def from_sgo(evs: list[dict], ours: list[dict]) -> dict:
    """SportsGameOdds live events -> {key: prop}, on our own event ids (for grading). Pure."""
    from .owls_books import find_game
    from .owls_feed import NO_LIVE_BOOKS
    out = {}
    for e in evs:
        st = e.get("status") or {}
        if not st.get("live") or st.get("ended"):
            continue
        t = e.get("teams") or {}
        try:
            g = find_game(t["away"]["names"]["long"], t["home"]["names"]["long"], es._parse_ts(st.get("startsAt")), ours)
        except KeyError:
            g = None
        eid = (g or e).get("eventID")
        ev = {**e, "eventID": eid}
        for odd_id, en, un, stat, per, ent in es._ou_pairs(ev):
            if ent in ("home", "away", "all", ""):
                continue
            p = prop(ev, odd_id, en, un, stat, per, ent, True)
            p["quotes"] = {k: v for k, v in p["quotes"].items() if k not in NO_LIVE_BOOKS}
            if p["quotes"] or p["apps"]:
                out[p["key"]] = p
    return out


def from_owls(body: dict, league: str, now: float) -> tuple[dict, dict]:
    """Owls /props -> live two-way quotes by (event, player, stat). Pure."""
    from .owls_books import PROP_STATS, _am, _imp
    from .owls_pinnacle import player_id
    from . import devig
    stats = PROP_STATS.get(league) or {}
    out: dict = {}
    meta: dict = {}
    lines: dict = {}
    for g in body.get("data") or []:
        if not g.get("isLive"):
            continue
        for bk in g.get("books") or []:
            for p in bk.get("props") or []:
                stat, o, u = stats.get(p.get("category")), _am(p.get("overPrice")), _am(p.get("underPrice"))
                ts = es._parse_ts(p.get("lastUpdate") or bk.get("lastUpdate"))
                if not stat or o is None or u is None or p.get("line") is None or p.get("withdrawn") or not ts or es.bad_two_way(bk["key"], _imp(o) + _imp(u) - 1):
                    continue
                pr = devig.power_two_way(_imp(o), _imp(u))
                if pr is None:
                    continue
                k = (g["gameId"], norm_name(p.get("playerName") or ""), stat)
                lines.setdefault(k, {}).setdefault(bk["key"], {})[float(p["line"])] = [float(p["line"]), pr, ts]
                odd = f"{stat}-{player_id(p['playerName'], league)}-game-ou-over"
                meta.setdefault(k, {"key": f"{g['gameId']}|{odd}", "event_id": g["gameId"], "odd_id": odd, "league": league, "game": f"{g.get('awayTeam')} @ {g.get('homeTeam')}",
                                    "live": True, "start": es._parse_ts(g.get("commenceTime")), "player": p["playerName"], "stat": es.stat_label(stat), "period": "", "ls_stat": None})
    # a book listing several lines for one player: the most even one is its main line (key = the book); every other
    # line is kept too as "<book>@<line>" (2026-12-15: live Pick6 numbers are often a book's alternate line - keeping
    # only the main one left 93% of live picks priced by a single book)
    for k, books in lines.items():
        q = out.setdefault(k, {})
        for b, by_line in books.items():
            main = min(by_line.values(), key=lambda v: abs(v[1] - .5))
            q[b] = main
            for ln, v in by_line.items():
                if ln != main[0]:
                    q[f"{b}@{ln:g}"] = v
    return out, meta


LIVE = Live()


# --- lookups --------------------------------------------------------------------------

def events() -> list[dict]:
    return list((getattr(es.SCREENER, "events_by_id", None) or {}).values())


def find(key: str) -> dict | None:
    """The prop behind a key, live first."""
    p = LIVE.props().get(key)
    if p:
        return p
    eid, _, odd = key.partition("|")
    ev = (getattr(es.SCREENER, "events_by_id", None) or {}).get(eid)
    en = ((ev or {}).get("odds") or {}).get(odd)
    if not en:
        return None
    un = ev["odds"].get(es.opposing_id(odd, en) or "")
    parts = odd.split("-")
    return prop(ev, odd, en, un, parts[0], parts[-3], "-".join(parts[1:-3])) if un else None


def lookup(q: str, live_only: bool = False, limit: int = 16) -> list[dict]:
    """'maxey points' -> the matching props (live games first)."""
    LIVE.want()
    toks = [t for t in (norm_name(x) for x in q.split()) if t]
    if not toks or len("".join(toks)) < 3:
        return []
    cand: dict = {}

    def match(player: str, stat: str) -> bool:
        n, s = norm_name(player), norm_name(stat)
        hit = [t in n for t in toks]
        return any(hit) and all(h or t in s for h, t in zip(hit, toks))
    for k, p in LIVE.props().items():
        if match(p["player"], p["stat"] + p["period"]):
            cand[k] = p
    if not live_only:
        for ev in events():
            if es._event_info(ev)["live"] or es._event_info(ev)["over"]:
                continue
            for odd_id, en, un, stat, per, ent in es._ou_pairs(ev):
                if ent in ("home", "away", "all", ""):
                    continue
                if match(es._player_name(ev, ent), es.stat_label(stat) + es.PERIODS.get(per, "")):
                    p = prop(ev, odd_id, en, un, stat, per, ent)
                    if p["quotes"]:
                        cand.setdefault(p["key"], p)
    out = []
    for p in cand.values():
        nums = [v[0] for k, v in p["quotes"].items() if "@" not in k] or [v[0] for v in p["apps"].values()]
        out.append({k: p[k] for k in ("key", "player", "stat", "period", "game", "league", "live", "start")} | {
            "line": S.mode(nums) if nums else None, "books": len(p["quotes"]), "apps": {a: v[0] for a, v in p["apps"].items()}})
    return sorted(out, key=lambda p: (not p["live"], bool(p["period"]), -p["books"], p["player"]))[:limit]


def app_rows() -> dict:
    """(key, app) -> the app's current line and payouts, from the pick'em board (pregame)."""
    return {(f"{r['event_id']}|{r['odd_id']}", r["book"]): r for r in (es.SCREENER.state.get("pickem") or []) if r.get("odd_id")}


def price_legs(legs: list[dict], now: float | None = None) -> list[dict]:
    """Re-price an entry's picks: the chance now, and whether the app still shows that line and payout."""
    now = time.time() if now is None else now
    if any(lg.get("live") for lg in legs):
        LIVE.want()
    rows = app_rows()
    out = []
    for lg in legs[:8]:
        p = find(lg.get("key") or "")
        if p is None:
            out.append({"gone": True})
            continue
        r = {**price(p, float(lg["line"]), lg["side"], now), "live": p["live"], "start": p["start"], "player": p["player"], "game": p["game"]}
        b = rows.get((lg["key"], lg.get("app")))
        if b and not p["live"]:
            m = b.get("mult_" + lg["side"])
            r["app"] = {"line": b["line"], "mult": m, "same": b["line"] == lg["line"] and (m is None or abs(m - float(lg.get("mult") or 1)) < .005)}
        elif p["live"] and lg.get("app") in p["apps"]:
            r["app"] = {"line": p["apps"][lg["app"]][0], "mult": None, "same": p["apps"][lg["app"]][0] == lg["line"]}
        out.append(r)
    return out


def live_board(now: float | None = None) -> dict:
    """Every live app line the feeds carry, with the live books' chance at that number."""
    now = time.time() if now is None else now
    LIVE.want()
    from .pick_test import breakeven
    out, games = [], set()
    props = LIVE.props()
    for p in props.values():
        games.add(p["game"])
        for app, (ln, ts) in p["apps"].items():
            if app not in APPS or not ts or now - ts > 120:
                continue
            be = breakeven(app)
            v = price(p, ln, "over", now)
            if v["p"] is None:
                continue
            side = "over" if v["p"] >= .5 else "under"
            c = v["p"] if side == "over" else 1 - v["p"]
            if c > LIVE_MAX_CHANCE or v["n"] < 2:      # payouts aren't in the feed, and apps pay less on lopsided lines: a "+26%" there is fake
                continue
            out.append({"key": p["key"], "app": app, "app_name": APPS[app], "player": p["player"], "stat": p["stat"], "period": p["period"], "game": p["game"], "league": p["league"],
                        "live": True, "line": ln, "side": side, "p": c, "n": v["n"], "n_sharp": v["n_sharp"], "age": v["age"], "app_age": now - ts, "edge": c / be - 1, "spread": v["spread"]})
    from . import live_pick6                    # DraftKings Pick6's live lines (real payouts) from Owls
    with live_pick6.REC.lock:
        out += [dict(r, app_age=now - (live_pick6.REC.feed_ts.get(r["league"]) or now)) for r in live_pick6.REC.rows]
    try:
        p6 = live_pick6.summary()
    except Exception:  # noqa: BLE001
        p6 = None
    return {"now": now, "rows": sorted(out, key=lambda r: -r["edge"])[:200], "props": len(props), "games": sorted(games), "ts": LIVE.ts, "errors": {**LIVE.err, **live_pick6.REC.err},
            "pick6": p6}


def auto(app: str, n: int) -> dict:
    """The best n picks on one app right now, one per game (+EV only)."""
    from . import pick_test as pt
    now = time.time()
    with pt.T.lock:
        ps = [] if pt.T.old(now) else [p for p in pt.T.now_picks if p["app"] == app and p["start"] > now + 120 and (p["edge"] or 0) > 0 and not p["flags"]]
    ps = sorted(ps, key=lambda p: (len(pt.check({**p}, now)) > 1, -(p["edge"] or 0)))
    legs, games = [], set()
    for p in ps:
        if p["event_id"] in games:
            continue
        games.add(p["event_id"])
        legs.append({"key": f"{p['event_id']}|{p['odd_id']}", "app": app, "player": p["player"], "stat": p["stat"], "game": p["game"], "line": p["line"], "side": p["side"],
                     "mult": p["mult"], "live": False, "start": p["start"], "edge": p["edge"], "why": pt.check(p, now)})
        if len(legs) == n:
            break
    return {"legs": legs, "found": len(legs), "wanted": n}


# --- entries the person placed ----------------------------------------------------------

def save(b: dict) -> dict:
    legs = [{k: lg.get(k) for k in ("key", "player", "stat", "game", "line", "side", "mult", "p", "live", "start")} for lg in b.get("legs") or []]
    stake, payout = float(b["stake"]), float(b["payout"])
    # a single pick (2026-12-04): Underdog own-price lines can be played on their own, paying stake x price
    lo = 1 if b.get("app") == "underdog" else 2
    if not lo <= len(legs) <= 8 or not 0 < stake <= 10000 or payout <= 1 or b.get("app") not in APPS:
        raise ValueError("an entry needs 2-8 picks (an Underdog single: 1), an amount, a payout and an app")
    ch = 1.0
    for lg in legs:
        ch *= float(lg["p"] or 0)
    with bt._lock:
        c = conn()
        prod = float(b["product"]) if b.get("product") not in (None, "") else None
        i = c.execute("INSERT INTO entries (ts, app, stake, payout, chance, live, legs, product) VALUES (?,?,?,?,?,?,?,?)",
                      (time.time(), b["app"], stake, payout, ch or None, int(any(lg["live"] for lg in legs)), json.dumps(legs), prod)).lastrowid
        c.commit()
    return {"id": i}


def delete(eid: int) -> None:
    with bt._lock:
        conn().execute("DELETE FROM entries WHERE id=?", (eid,))
        conn().commit()


def track(now: float | None = None) -> None:
    """Pregame legs: the chance at the number, kept up to the start (the close)."""
    now = time.time() if now is None else now
    with bt._lock:
        rows = conn().execute("SELECT id, legs FROM entries WHERE result IS NULL").fetchall()
    for r in rows:
        legs, ch = json.loads(r["legs"]), False
        for lg in legs:
            if lg.get("live") or not lg.get("start") or now >= lg["start"]:
                continue
            p = find(lg["key"])
            v = price(p, lg["line"], lg["side"], now) if p else None
            if v and v["p"] is not None and not v["est"]:
                lg["close_p"], lg["close_ts"], ch = round(v["p"], 4), now, True
        if ch:
            with bt._lock:
                conn().execute("UPDATE entries SET legs=? WHERE id=?", (json.dumps(legs), r["id"]))
                conn().commit()


def settle(now: float | None = None, fetch=None) -> int:
    from . import screener_sim as ss
    now = time.time() if now is None else now
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT * FROM entries WHERE result IS NULL")]
    ids = sorted({lg["key"].split("|")[0] for r in rows for lg in json.loads(r["legs"]) if not lg.get("result") and now - (lg.get("start") or r["ts"]) > 2.5 * 3600})
    ev: dict = {}
    for i in range(0, len(ids), 25):
        for e in (fetch or ss.fetch_results)(ids[i:i + 25]):
            ev[e.get("eventID")] = e
    n = 0
    for r in rows:
        legs = json.loads(r["legs"])
        for lg in legs:
            eid, _, odd = lg["key"].partition("|")
            s = ((ev.get(eid) or {}).get("odds") or {}).get(odd, {}).get("score")
            if not lg.get("result") and s is not None:
                s = float(s)
                lg["actual"], lg["result"] = s, "push" if s == lg["line"] else "win" if (s > lg["line"]) == (lg["side"] == "over") else "loss"
        res = [lg.get("result") for lg in legs]
        out = "lost" if "loss" in res else None if None in res else "check" if "push" in res else "won"
        with bt._lock:
            conn().execute("UPDATE entries SET legs=?, result=?, won=?, settled=? WHERE id=?",
                           (json.dumps(legs), out, r["stake"] * r["payout"] if out == "won" else 0.0 if out == "lost" else None, now if out else None, r["id"]))
            conn().commit()
        n += bool(out)
    return n


_last = {"settle": 0.0, "track": 0.0}


def tick(now: float) -> None:
    """Called after every screener scan."""
    if now - _last["track"] > 50:
        _last["track"] = now
        track(now)
    if now - _last["settle"] > 900:
        _last["settle"] = now
        threading.Thread(target=_settle_safe, daemon=True).start()


def _settle_safe():
    try:
        settle()
    except Exception:  # noqa: BLE001
        log.exception("entry settle")


def placed() -> dict:
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT * FROM entries ORDER BY ts DESC LIMIT 200")]
    for r in rows:
        r["legs"] = json.loads(r["legs"])
        cl = [lg.get("close_p") for lg in r["legs"]]
        r["close_chance"] = None
        if all(x is not None for x in cl):
            r["close_chance"] = 1.0
            for x in cl:
                r["close_chance"] *= x
    done = [r for r in rows if r["result"] in ("won", "lost")]
    # Underdog's entry payout vs the picks' prices multiplied (2026-12-02): the two seen by hand plus every
    # placed entry where the app's number was typed in (payout != product)
    gaps = list(KNOWN_UD_GAPS) + [(r["product"], r["payout"]) for r in rows
                                  if r["app"] in ("underdog", "underdog_std") and r.get("product") and abs(r["payout"] - r["product"]) > 1e-6]
    ud_gap = {"n": len(gaps), "avg": sum(p / q - 1 for q, p in gaps) / len(gaps)} if gaps else None
    return {"now": time.time(), "entries": rows, "ud_gap": ud_gap, "staked": sum(r["stake"] for r in done), "returned": sum(r["won"] or 0 for r in done), "won": sum(r["result"] == "won" for r in done),
            "done": len(done), "apps": APPS}
