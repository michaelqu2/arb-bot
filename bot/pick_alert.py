"""Real-money pick'em alerts (2026-12-12, Michael: "pick'em with proper category should be good. lets try starting
building the alert system specifically designed to test with real money").

The rule is FIXED here before any alert is sent, so the real-money record is a fair test (not re-picked afterwards):
  - Underdog only (entries = standard board, singles = own-price lines): the one app whose picks held up.
  - "Clears its bar + exchange agrees" - the page default, the filter whose kickoff edge stayed above zero
    (bot/pick_accuracy.py: +2.3%, range +2..+3, 379 picks / 81 games by 2026-12-12).
  - No long shots (per-pick payout x2.2+), no check flags, at least 10 min before the start, on the board 30 s+
    (a price that flickers on and off can't be placed), and the book prices are fresh (no alerts after the Mac slept).
Each pick is alerted once, and only in an alert with 2+ placeable picks (an entry pick needs a partner from another game). Every alert is saved in `pick_alerts` (data/bet_test.db) with what was shown; the report
joins it to the pick test (the books' kickoff price for that exact pick) and to entries placed with "I placed it".

Delivery: a Mac notification always; iMessage to PICK_ALERT_IMESSAGE recipients; Discord too when PICK_ALERT_DISCORD_WEBHOOK (or SCREENER_DISCORD_WEBHOOK) is set.
Off switch: PICK_ALERTS=0. Nothing is ever placed - you place the bet yourself.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime

from . import bet_test as bt
from . import pick_accuracy as pa
from . import pick_test as pt

log = logging.getLogger("arb_bot.pick_alert")

RULE = {"name": "Underdog, clears its bar + exchange agrees, no long shots",
        "since": 1797077700.0,                  # 2026-12-12 04:15 PT: alerts and the real-money record count from here
        "apps": ("underdog_std", "underdog"), "exch_edge": 0.02, "max_pay": pa.LONG_PAY,
        "lead_s": 600, "held_s": 30}
UNIT = float(os.getenv("PICK_ALERT_UNIT") or 10)            # suggested $ per entry / single
WEBHOOK = os.getenv("PICK_ALERT_DISCORD_WEBHOOK") or os.getenv("SCREENER_DISCORD_WEBHOOK") or ""
# iMessage (2026-12-13, Michael: "lets do imessage"): sent by this Mac's own Messages app to each phone number / Apple ID
# email in PICK_ALERT_IMESSAGE (comma-separated). Needs the Mac signed into Messages; nothing goes through a third party.
IMESSAGE_TO = [x.strip() for x in (os.getenv("PICK_ALERT_IMESSAGE") or "").split(",") if x.strip()]
_IMSG_SCRIPT = """on run argv
  set msg to item 1 of argv
  set who to item 2 of argv
  tell application "Messages"
    set svc to 1st account whose service type = iMessage
    send msg to participant who of svc
  end tell
end run"""

SCHEMA = """CREATE TABLE IF NOT EXISTS pick_alerts (id INTEGER PRIMARY KEY, ts REAL, bkey TEXT UNIQUE, app TEXT, event_id TEXT, league TEXT,
 game TEXT, start REAL, player TEXT, stat TEXT, odd_id TEXT, line REAL, side TEXT, mult REAL, be REAL, p REAL, p_exch REAL, edge REAL,
 n_books INTEGER, basis TEXT, sent TEXT, rule TEXT);
CREATE TABLE IF NOT EXISTS pick_alert_partners (id INTEGER PRIMARY KEY, ts REAL, bkey TEXT, app TEXT, event_id TEXT, league TEXT,
 game TEXT, start REAL, player TEXT, stat TEXT, odd_id TEXT, line REAL, side TEXT, mult REAL, be REAL, p REAL, p_exch REAL, edge REAL,
 n_books INTEGER, basis TEXT, with_bkey TEXT, UNIQUE(bkey, with_bkey));
CREATE TABLE IF NOT EXISTS pick_alert_msgs (id INTEGER PRIMARY KEY, ts REAL, picks TEXT);"""
_schema: set = set()


def enabled() -> bool:
    return os.getenv("PICK_ALERTS", "1") != "0"


def conn():
    c = bt.conn()
    if bt.DB not in _schema:
        c.executescript(SCHEMA)
        if "rule" not in {r[1] for r in c.execute("PRAGMA table_info(pick_alerts)")}:
            c.execute("ALTER TABLE pick_alerts ADD COLUMN rule TEXT")
        c.commit()
        _schema.add(bt.DB)
    return c


def qualifies(p: dict, now: float) -> bool:
    """The fixed real-money rule. `p` = a pick from pick_test (sides()). Pure."""
    if p["app"] not in RULE["apps"] or p.get("flags") or p.get("edge") is None or p.get("p_best") is None:
        return False
    if p["start"] - now < RULE["lead_s"] or p.get("seen_s", 0) < RULE["held_s"] or p["mult"] / p["be"] >= RULE["max_pay"]:
        return False
    q = {**p, "fbasis": (p.get("detail") or {}).get("basis")}
    if p["edge"] < pa.bar(q):
        return False
    return p.get("p_exch") is not None and p["p_exch"] * p["mult"] / p["be"] - 1 >= RULE["exch_edge"]


# Wider rule for SINGLES only (2026-12-14, Michael: "use whatever to do the alert rule for single. i want to have as many
# as possible... you can combine rules like treshold of broader"). Every looser rule tested on past singles lost at
# kickoff (exchange 2%+ alone -1.8%, Novig 2%+ -1.8%, 3+ books 3%+ -2.3%...) except two, added on top of the main rule:
# clears its bar with the exchange at 0%+ (0.4/day, -0.1%, n=4) and Broader at 5%+ (1.4/day, +1.6% +-4.1, n=13).
# Tagged "wide" in the alert and saved with rule='wide' so they're judged apart from the main rule.
WIDE = {"since": 1797300722.0, "exch_edge": 0.0, "broad_edge": 0.05}     # 2026-12-14 18:12 PT


def rule_of(p: dict, now: float) -> str | None:
    """'main' (the fixed rule), 'wide' (singles only, see WIDE) or None. Pure."""
    if qualifies(p, now):
        return "main"
    if p["app"] != "underdog" or now < WIDE["since"] or p.get("flags") or p.get("edge") is None or p.get("p_best") is None:
        return None
    if p["start"] - now < RULE["lead_s"] or p.get("seen_s", 0) < RULE["held_s"] or p["mult"] / p["be"] >= RULE["max_pay"]:
        return None
    q = {**p, "fbasis": (p.get("detail") or {}).get("basis"), "books": (p.get("detail") or {}).get("books") or p.get("books") or {}}
    exch_ok = p.get("p_exch") is not None and p["p_exch"] * p["mult"] / p["be"] - 1 >= WIDE["exch_edge"]
    if p["edge"] >= pa.bar(q) and exch_ok:
        return "wide"
    if p["edge"] >= WIDE["broad_edge"] and pa.broad(q):
        return "wide"
    return None


PARTNER = {"since": None, "min_edge": 0.0, "exch_edge": 0.0}   # since = when partners were switched on (set below)
PARTNER["since"] = 1797224400.0                              # 2026-12-13 20:20 PT


def is_partner(p: dict, now: float) -> bool:
    """A near-miss entry pick that may fill the second slot of an entry next to a pick that passes the rule (2026-12-13,
    Michael: "lets do exchange"): Underdog standard board, shows 0%+ edge AND the exchanges at 0%+, no long shot, same
    timing checks. Past picks like this were about break-even at kickoff (0-1% -0.4%, 1-2% 0.0%). A partner never
    triggers an alert by itself. Pure."""
    if p["app"] != "underdog_std" or p.get("flags") or p.get("edge") is None or p.get("p_best") is None:
        return False
    if p["start"] - now < RULE["lead_s"] or p.get("seen_s", 0) < RULE["held_s"] or p["mult"] / p["be"] >= RULE["max_pay"]:
        return False
    if p["edge"] < PARTNER["min_edge"] or qualifies(p, now):
        return False
    return p.get("p_exch") is not None and p["p_exch"] * p["mult"] / p["be"] - 1 >= PARTNER["exch_edge"]


def partners_for(ok: list[dict], cands: list[dict]) -> list[dict]:
    """When the rule's entry picks are all from ONE game (so they can't make an entry), the best partner from another
    game - at most one per game the rule picks don't cover, best first, up to 3. Pure."""
    std = [p for p in ok if p["app"] == "underdog_std"]
    if not std or len({p["event_id"] for p in std}) >= 2:
        return []
    games = {p["event_id"] for p in std}
    out, seen = [], set()
    for c in sorted(cands, key=lambda c: -c["edge"]):
        if c["event_id"] in games or c["event_id"] in seen:
            continue
        seen.add(c["event_id"])
        out.append({**c, "partner": True})
        if len(out) >= 3:
            break
    return out


def pick_text(p: dict) -> str:
    when = datetime.fromtimestamp(p["start"]).strftime("%a %-I:%M%p")
    app = "Underdog single" if p["app"] == "underdog" else "Underdog entry pick"
    pay = f"x{p['mult']:.2f}" if p["app"] == "underdog" else f"x{p['mult']:.2f} standard"
    return (f"{p['player']} {p['side'].title()} {p['line']:g} {p['stat']} - {app}, pays {pay}. "
            f"Books {100 * p['p_best']:.1f}% (needs {100 * p['be'] / p['mult']:.1f}%), edge +{100 * p['edge']:.1f}%, "
            f"exchanges {100 * p['p_exch']:.1f}%. {p['game']} ({p['league']}) {when}")


MIN_PICKS = 2


def placeable(ok: list[dict]) -> list[dict]:
    """The picks you could actually place right now (2026-12-13, Michael: "make sure that every time there's an alert
    there are 2+ picks available"): an Underdog entry pick only counts when there's another entry pick from a
    DIFFERENT game to pair it with (an entry needs 2); an own-price single always counts. Pure."""
    std = [p for p in ok if p["app"] == "underdog_std"]
    if len({p["event_id"] for p in std}) < 2 or not any(not p.get("partner") for p in std):
        std = []
    return std + [p for p in ok if p["app"] == "underdog"]


def ready(avail: list[dict]) -> bool:
    """An alert goes out with 2+ placeable picks from at least 2 different games - or with any own-price single, which
    can be placed on its own (2026-12-13, Michael: "if there's a single underdog pick send that too"). Pure."""
    return any(p["app"] == "underdog" for p in avail) or (len(avail) >= MIN_PICKS and len({p["event_id"] for p in avail}) >= 2)


def best_pair(std: list[dict]):
    """The two highest-edge entry picks from different games, or None. Pure."""
    std = sorted(std, key=lambda p: (bool(p.get("partner")), -p["edge"]))
    for i, a in enumerate(std):
        for b in std[i + 1:]:
            if b["event_id"] != a["event_id"] and not (a.get("partner") and b.get("partner")):
                return a, b
    return None


_WORDS = [("3-Pointers Made", "3PM"), ("Pts + Rebs + Asts", "PRA"), ("Fantasy Points", "Fantasy"), ("Points", "Pts"),
          ("Rebounds", "Reb"), ("Assists", "Ast"), ("Blocks", "Blk"), ("Steals", "Stl"), ("Yards", "Yds"),
          ("Receptions", "Rec"), ("Receiving", "Rec"), ("Rushing", "Rush"), ("Passing", "Pass"), ("Touchdowns", "TDs"),
          ("Shots on Goal", "SOG"), ("Attempts", "Att"), ("Completions", "Comp"), ("Strikeouts", "Ks")]
_SUFFIX = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv"}


def _stat(s: str) -> str:
    for a, b in _WORDS:
        s = s.replace(a, b)
    return s


def _last(name: str) -> str:
    w = [x for x in name.split() if x.lower() not in _SUFFIX]
    return w[-1] if w else name


def _short(p: dict) -> str:
    """Narrow enough for a phone line (2026-12-13, Michael: "the text are too long or too wide")."""
    return f"{_last(p['player'])} {p['side'][:1].upper()}{p['line']:g} {_stat(p['stat'])}"


def _usd(x: float) -> str:
    return f"${x / 1000:.1f}k" if x >= 1000 else f"${x:.0f}"


def depth_text(d: dict | None) -> str:
    """How much a single can take (2026-12-14, Michael: singles "sometimes don't have enough volume... i will start
    trying to bet the maximum volume as possible"): stake at the price shown, and up to where it stops being +EV. Pure."""
    if not d:
        return "max ?"
    top = d.get("usd_ev") if d.get("usd_ev") is not None else d["usd_at_price"]
    out = f"max {_usd(d['usd_at_price'])}"
    return out + (f" ({_usd(top)} +EV)" if top > d["usd_at_price"] + 1 else "")


def add_depth(picks: list[dict]) -> None:
    """Attach Crypto.com's order-book size (bot/cdna_map.py) to every own-price single. In place."""
    try:
        from . import cdna_map
    except Exception:  # noqa: BLE001
        return
    for p in picks:
        if p["app"] == "underdog" and p.get("mult"):
            try:
                p["depth"] = cdna_map.single_depth(p["event_id"], p["odd_id"], p["line"], p["side"], 1 / p["mult"], p.get("p_best"))
            except Exception:  # noqa: BLE001 - size is extra info, never stops an alert
                p["depth"] = None


def _info(p: dict, new: set) -> str:
    when = datetime.fromtimestamp(p["start"]).strftime("%-I:%M%p").lower()[:-1]
    if p["app"] == "underdog":
        return (f"   {100 * p['edge']:+.1f}% {p['mult']:.2f}x · {p['game'].replace(' @ ', '@')} {when}\n"
                f"   {depth_text(p.get('depth'))}")
    return f"   {100 * p['edge']:+.1f}% · {p['game'].replace(' @ ', '@')} {when}"


def ordered(avail: list[dict]) -> list[dict]:
    """The order picks are numbered in an alert: entry picks best first, then partners, then singles. Pure."""
    std = sorted((p for p in avail if p["app"] == "underdog_std" and not p.get("partner")), key=lambda p: -p["edge"])
    par = sorted((p for p in avail if p.get("partner")), key=lambda p: -p["edge"])
    sgl = sorted((p for p in avail if p["app"] == "underdog"), key=lambda p: -p["edge"])
    return std + par + sgl


def message(new: list[dict], avail: list[dict]) -> str:
    """One numbered list of every pick (2026-12-13, Michael: "have every picks showing up"), the best 2-pick entry as
    numbers, and how to log what you placed by text reply. Pure."""
    keys = {p["bkey"] for p in new}
    picks = ordered(avail)
    n = sum(1 for p in picks if not p.get("partner"))
    out = [f"Underdog · {n} pick{'s' if n != 1 else ''} · ${UNIT:g}", ""]
    for i, p in enumerate(picks, 1):
        mark = "~" if p.get("partner") else "*" if p["bkey"] in keys else ""
        if p.get("rule") == "wide":
            mark = (mark + " w").strip()
        out += [f"{i}) {_short(p)}{(' ' + mark) if mark else ''}", _info(p, keys)]
    pair = best_pair([p for p in picks if p["app"] == "underdog_std"])
    out.append("")
    legend = []
    if any(p["bkey"] in keys and not p.get("partner") for p in picks):
        legend.append("* new")
    if any(p.get("partner") for p in picks):
        legend.append("~ partner")
    if any(p["app"] == "underdog" for p in picks):
        legend.append("1.9x = single")
    if any(p.get("rule") == "wide" for p in picks):
        legend.append("w = wider rule, bet smaller")
    ex = "1"
    if pair:
        i, j = sorted((picks.index(pair[0]) + 1, picks.index(pair[1]) + 1))
        x, y = pair
        pays = x["mult"] * y["mult"]
        both = x["p_best"] * y["p_best"]
        out.append(f"Best: {i}+{j} · pays {pays:.2f}x")
        out.append(f"   both hit {100 * both:.0f}% · edge {100 * (pays * both - 1):+.1f}%")
        ex = f"{i} {j}"
    if legend:
        out.append(" · ".join(legend))
    out.append(f"Placed? Text: {ex}")
    return "\n".join(out)


def _notify(title: str, text: str) -> None:
    if sys.platform != "darwin" or os.getenv("PYTEST_CURRENT_TEST"):
        return
    t = text.replace('"', "'").replace("\\", "")[:240]
    try:
        subprocess.Popen(["osascript", "-e", f'display notification "{t}" with title "{title}" sound name "Glass"'])
    except OSError:
        pass


def _discord(text: str) -> bool:
    if not WEBHOOK or os.getenv("PYTEST_CURRENT_TEST"):
        return False
    import requests
    try:
        return requests.post(WEBHOOK, json={"content": text[:1900]}, timeout=10).ok
    except requests.RequestException:
        log.warning("pick alert: Discord send failed")
        return False


def _imessage(text: str, to: list[str] | None = None) -> list[str]:
    """Send `text` by iMessage to each recipient; returns the ones that went through."""
    to = IMESSAGE_TO if to is None else to
    if not to or sys.platform != "darwin" or os.getenv("PYTEST_CURRENT_TEST"):
        return []
    ok = []
    for who in to:
        try:
            r = subprocess.run(["osascript", "-e", _IMSG_SCRIPT, text[:3000], who], capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                ok.append(who)
            else:
                log.warning("pick alert: iMessage to %s failed: %s", who[-4:], (r.stderr or "").strip()[:200])
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("pick alert: iMessage failed: %s", e)
    return ok


BOARD_MAX_SILENCE_S = 120


def _board_down(now: float) -> bool:
    """Underdog's board hasn't answered for 2+ minutes: its lines may be out of date, so no alerts (2026-12-13, after a
    network failure left the last good board in place)."""
    from . import pickem_board as pb
    ok = max(pb.BOARD.ok_ts, pb.BOARD_STD.ok_ts)
    return bool(ok) and now - ok > BOARD_MAX_SILENCE_S


class Alerts:
    def __init__(self):
        self.sent: set | None = None
        self.lock = threading.Lock()
        self.last = {"ts": 0.0, "open": 0, "new": 0}
        self._logged = 0.0

    def step(self, now: float | None = None) -> list[dict]:
        """Check the pick test's current picks; alert and save the ones newly passing the rule."""
        now = time.time() if now is None else now
        why = ("off" if not enabled() else "before the start time" if now < RULE["since"] else "book prices old" if pt.T.old(now)
               else "Underdog board not answering" if _board_down(now) else "")
        if why:
            self.last = {"ts": now, "open": 0, "new": 0, "skipped": why}
            return []
        with pt.T.lock:
            ps = [dict(p) for p in pt.T.now_picks]
        ok = []
        for p in ps:
            r = rule_of(p, now)
            if r:
                p["rule"] = r
                ok.append(p)
        cands = [p for p in ps if is_partner(p, now)] if now >= PARTNER["since"] else []
        with self.lock:
            with bt._lock:
                c = conn()
                if self.sent is None:
                    self.sent = {r[0] for r in c.execute("SELECT bkey FROM pick_alerts")}
                avail = placeable(ok + partners_for(ok, cands))
                add_depth(avail)
                # a pick with no partner yet waits (not marked sent) until a second placeable pick shows up;
                # a partner is never "new" - it can't trigger an alert, only fill a slot
                new = [p for p in sorted(avail, key=lambda p: -p["edge"]) if p["bkey"] not in self.sent and not p.get("partner")] if ready(avail) else []
                for p in new:
                    self.sent.add(p["bkey"])
                    c.execute("INSERT OR IGNORE INTO pick_alerts (ts, bkey, app, event_id, league, game, start, player, stat, odd_id, line, side, mult, be, p, p_exch, edge, n_books, basis, sent, rule) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (now, p["bkey"], p["app"], p["event_id"], p["league"], p["game"], p["start"], p["player"], p["stat"], p["odd_id"], p["line"], p["side"],
                               p["mult"], p["be"], p["p_best"], p["p_exch"], p["edge"], p["n_best"], (p.get("detail") or {}).get("basis"), "", p.get("rule", "main")))
                if new:
                    pair = best_pair([p for p in avail if p["app"] == "underdog_std"])
                    for q in [p for p in avail if p.get("partner")]:
                        main = (pair[0] if pair and pair[1] is q else pair[1] if pair and pair[0] is q else new[0])["bkey"]
                        c.execute("INSERT OR IGNORE INTO pick_alert_partners (ts, bkey, app, event_id, league, game, start, player, stat, odd_id, line, side, mult, be, p, p_exch, edge, n_books, basis, with_bkey) "
                                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                  (now, q["bkey"], q["app"], q["event_id"], q["league"], q["game"], q["start"], q["player"], q["stat"], q["odd_id"], q["line"], q["side"],
                                   q["mult"], q["be"], q["p_best"], q["p_exch"], q["edge"], q["n_best"], (q.get("detail") or {}).get("basis"), main))
                c.commit()
            self.last = {"ts": now, "open": len(ok), "placeable": len(avail), "new": len(new), "picks": len(ps)}
            if now - self._logged > 600:
                self._logged = now
                log.info("pick alerts: %d of %d current picks pass the rule, %d new", len(ok), len(ps), len(new))
        if new:
            # delivery off the caller's thread: a slow Discord post must never hold up the screener
            threading.Thread(target=self._send, args=(new, avail), daemon=True).start()
        return new


    @staticmethod
    def _send(new: list[dict], avail: list[dict]) -> None:
        text = message(new, avail)
        log.info("PICK ALERT\n%s", text)
        keep = ("app", "bkey", "event_id", "odd_id", "league", "game", "start", "player", "stat", "line", "side", "mult", "be", "p_best", "edge", "partner", "depth", "rule")
        with bt._lock:
            c = conn()
            c.execute("INSERT INTO pick_alert_msgs (ts, picks) VALUES (?, ?)",
                      (time.time(), json.dumps([{k: p.get(k) for k in keep} for p in ordered(avail)])))
            c.commit()
        _notify("Underdog alert", text.split("\n")[0])
        via = ["mac"] + (["discord"] if _discord(text) else []) + (["imessage"] if _imessage(text) else [])
        with bt._lock:
            c = conn()
            c.executemany("UPDATE pick_alerts SET sent=? WHERE bkey=?", [(",".join(via), p["bkey"]) for p in new])
            c.commit()


A = Alerts()


# --- reading ---------------------------------------------------------------------------

def _placed_legs() -> list[tuple[float, dict, dict]]:
    """(entry ts, entry row, leg) for every entry placed with 'I placed it'."""
    from . import entry
    with bt._lock:
        c = entry.conn()
        rows = [dict(r) for r in c.execute("SELECT * FROM entries ORDER BY ts")]
    out = []
    for e in rows:
        for lg in json.loads(e["legs"] or "[]"):
            out.append((e["ts"], e, lg))
    return out


def _same_pick(a: dict, lg: dict) -> bool:
    try:
        return (str(lg.get("player") or "").lower() == a["player"].lower() and float(lg.get("line")) == a["line"]
                and str(lg.get("side") or "").lower() == a["side"])
    except (TypeError, ValueError):
        return False


def report_data() -> dict:
    """Every alert with what happened after: still there 1 min later, the books' kickoff edge for that exact pick,
    the result, and whether it was placed. Plus the placed entries' real money."""
    with bt._lock:
        c = conn()
        al = [dict(r) for r in c.execute("SELECT * FROM pick_alerts ORDER BY ts")]
        info = {r["bkey"]: dict(r) for r in c.execute(
            "SELECT bkey, close_p, close_done, result, marks FROM picks WHERE bkey IN (SELECT bkey FROM pick_alerts) ORDER BY id")}
        pr = [dict(r) for r in c.execute(
            "SELECT a.bkey, a.mult, a.be, k.close_p, k.close_done, k.result FROM pick_alert_partners a LEFT JOIN "
            "(SELECT bkey, close_p, close_done, result FROM picks WHERE id IN (SELECT MIN(id) FROM picks GROUP BY bkey)) k ON k.bkey = a.bkey "
            "GROUP BY a.bkey")]
    pk = [r["close_p"] * r["mult"] / r["be"] - 1 for r in pr if r["close_done"] and r["close_p"] is not None]
    partners = {"n": len(pr), "kick_n": len(pk), "kick_avg": sum(pk) / len(pk) if pk else None,
                "graded": sum(r["result"] in ("win", "loss") for r in pr), "won": sum(r["result"] == "win" for r in pr)}
    legs = _placed_legs()
    placed_ids = set()
    for a in al:
        i = info.get(a["bkey"]) or {}
        marks = json.loads(i.get("marks") or "{}")
        a["there_1m"] = marks.get("60")
        a["kick_edge"] = i["close_p"] * a["mult"] / a["be"] - 1 if i.get("close_done") and i.get("close_p") is not None else None
        a["result"] = i.get("result")
        hit = [(ts, e) for ts, e, lg in legs if ts >= a["ts"] - 60 and _same_pick(a, lg)]
        a["placed"] = bool(hit)
        placed_ids |= {e["id"] for _, e in hit}
    with bt._lock:
        from . import entry
        ents = [dict(r) for r in entry.conn().execute("SELECT * FROM entries WHERE ts >= ? ORDER BY ts", (RULE["since"],))]
    for e in ents:
        e["from_alert"] = e["id"] in placed_ids
    done = [e for e in ents if e.get("result") in ("won", "lost")]      # entry.settle: won / lost / check (a push - settle by hand)
    staked = sum(e["stake"] for e in done)
    won = sum(e.get("won") or 0 for e in done)
    exp = sum(e["stake"] * ((e.get("chance") or 0) * e["payout"] - 1) for e in ents if e.get("chance"))
    k = [a["kick_edge"] for a in al if a["kick_edge"] is not None]
    g = [a for a in al if a["result"] in ("win", "loss")]
    return {"rule": RULE, "unit": UNIT, "discord": bool(WEBHOOK), "alerts": al[::-1][:300], "n_alerts": len(al),
            "kick": {"n": len(k), "avg": sum(k) / len(k) if k else None, "pos": sum(x > 0 for x in k)},
            "there_1m": [sum(1 for a in al if a["there_1m"] == 1), sum(1 for a in al if a["there_1m"] is not None)],
            "graded": {"n": len(g), "won": sum(a["result"] == "win" for a in g), "said": sum(a["p"] for a in g)},
            "partners": partners, "entries": ents[::-1], "money": {"placed": len(ents), "settled": len(done), "staked": staked, "returned": won,
                                             "profit": won - staked, "expected": exp}, "last": A.last}


def report() -> None:
    d = report_data()
    print(f"Real-money pick'em alerts - rule: {RULE['name']}, from {datetime.fromtimestamp(RULE['since']):%b %d %H:%M}")
    print(f"  alerts sent {d['n_alerts']}, Discord {'on' if d['discord'] else 'off (Mac notifications only)'}")
    t, n = d["there_1m"]
    if n:
        print(f"  still on the app 1 min later: {t} of {n}")
    k = d["kick"]
    if k["n"]:
        print(f"  books' kickoff edge on alerted picks: avg {100 * k['avg']:+.1f}% over {k['n']} ({k['pos']} above zero)")
    g = d["graded"]
    if g["n"]:
        print(f"  alerted picks graded {g['n']}: won {g['won']} vs {g['said']:.1f} the books said")
    q = d["partners"]
    if q["n"]:
        ke = f", kickoff edge {100 * q['kick_avg']:+.1f}% over {q['kick_n']}" if q["kick_n"] else ""
        print(f"  partners used {q['n']}{ke}, graded {q['graded']} (won {q['won']})")
    m = d["money"]
    print(f"  your entries since: {m['placed']} placed, {m['settled']} settled, staked ${m['staked']:.2f}, profit ${m['profit']:+.2f} "
          f"(expected ${m['expected']:+.2f} from the books' chances)")


if __name__ == "__main__":
    report()
