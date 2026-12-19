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
# Two Discord channels (2026-12-18, Michael: "do two channel picks as the one with less text. and then update with the
# one with more text"): WEBHOOK = the short version, WEBHOOK_LONG = the detailed one. Same moments, same picks.
WEBHOOK_LONG = os.getenv("PICK_ALERT_DISCORD_WEBHOOK_LONG") or ""
# Singles-only channel (2026-12-18, Michael: "create a seperate channel for single only"): each new Underdog
# own-price single posted once, as soon as it qualifies (doesn't wait for an entry pair).
WEBHOOK_SINGLES = os.getenv("PICK_ALERT_DISCORD_WEBHOOK_SINGLES") or ""
# iMessage (2026-12-13, Michael: "lets do imessage"): sent by this Mac's own Messages app to each phone number / Apple ID
# email in PICK_ALERT_IMESSAGE (comma-separated). Needs the Mac signed into Messages; nothing goes through a third party.
IMESSAGE_TO = [x.strip() for x in (os.getenv("PICK_ALERT_IMESSAGE") or "").split(",") if x.strip()]
# View-only recipients (2026-12-17, Michael: "start sending alert to this number too... you dont need to ask him to log
# the pick"): they get every alert without the "reply if placed" line; their replies can only ask for "more" / "picks" /
# "help" - they never log entries into Michael's record (bot/text_replies.py).
VIEW_TO = [x.strip() for x in (os.getenv("PICK_ALERT_IMESSAGE_VIEW") or "").split(",") if x.strip()]
# Reply-only (2026-12-18, alerts moved to Discord: "for my friend just make sure that when he send picks the command
# works"): these numbers get NO alert texts but can still text "picks" / "more" and get an answer (view-only rules).
REPLY_TO = [x.strip() for x in (os.getenv("PICK_ALERT_IMESSAGE_REPLY") or "").split(",") if x.strip()]
CMDS = '"more" details · "picks" list\n"fillers" = filler picks'


def for_viewer(text: str) -> str:
    """The same text minus the lines asking to log placed picks. Pure."""
    return "\n".join(x for x in text.split("\n") if "if placed" not in x and not x.startswith("Placed? Reply"))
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
CREATE TABLE IF NOT EXISTS pick_alert_msgs (id INTEGER PRIMARY KEY, ts REAL, picks TEXT);
CREATE TABLE IF NOT EXISTS pick_alert_gone (id INTEGER PRIMARY KEY, ts REAL, bkey TEXT, app TEXT, rule TEXT, alert_ts REAL,
    reason TEXT, edge_then REAL, edge_now REAL, p_then REAL, p_now REAL, books_then TEXT, books_now TEXT);"""
_schema: set = set()


def enabled() -> bool:
    return os.getenv("PICK_ALERTS", "1") != "0"


def conn():
    c = bt.conn()
    if bt.DB not in _schema:
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(pick_alerts)")}
        if "rule" not in cols:
            c.execute("ALTER TABLE pick_alerts ADD COLUMN rule TEXT")
        for col in ("n_fresh INTEGER", "n_agree INTEGER", "spread REAL"):      # 2026-12-18: for the gone-single study
            if col.split()[0] not in cols:
                c.execute(f"ALTER TABLE pick_alerts ADD COLUMN {col}")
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


# Wider rule (2026-12-14, Michael: "use whatever to do the alert rule for single. i want to have as many as possible...
# you can combine rules like treshold of broader"): Broader agreement at 5%+ edge (pa.broad + edge >= 5%), added on top
# of the main rule. First for singles only; from 2026-12-17 (Michael: "yes. also add broader/route 2 w 5%+ edge to the
# alert") for entry picks too. Back-test Dec 1-16, near-even, first moment passing: singles 1.6/day kickoff +2.0%
# (-1.3..+5.3), entry picks 5.1/day +1.9% (-0.6..+4.4). The other route (clears its bar with the exchange only at 0%+)
# was dropped the same day: ~0 at kickoff for both. Tagged "wide" (shown with a circle) and saved with rule='wide' so
# they're judged apart from the main rule. WIDE_ENTRY_SINCE = when entry picks joined.
WIDE = {"since": 1797300722.0, "broad_edge": 0.05}     # 2026-12-14 18:12 PT
WIDE_ENTRY_SINCE = 1797495300.0                         # 2026-12-17 00:15 PT (entry picks from here)
# Singles: Broader at ANY edge (Broader itself needs 2%+) from WIDE_SINGLE_ANY_SINCE (2026-12-18, Michael: "even
# broader for any edge should be sent, as seen from the profit"; paper: 198 singles, kickoff +0.6% (-0..+2), result
# +8.7% per $1 (-7..+24) - inside the luck range). Still marked ○; entry picks keep the 5% bar.
WIDE_SINGLE_ANY_SINCE = 1797637176.4


def rule_of(p: dict, now: float) -> str | None:
    """'main' (the fixed rule), 'wide' (see WIDE) or None. Pure."""
    if qualifies(p, now):
        return "main"
    if p["app"] not in RULE["apps"] or p.get("flags") or p.get("edge") is None or p.get("p_best") is None:
        return None
    if now < (WIDE["since"] if p["app"] == "underdog" else WIDE_ENTRY_SINCE):
        return None
    if p["start"] - now < RULE["lead_s"] or p.get("seen_s", 0) < RULE["held_s"] or p["mult"] / p["be"] >= RULE["max_pay"]:
        return None
    q = {**p, "fbasis": (p.get("detail") or {}).get("basis"), "books": (p.get("detail") or {}).get("books") or p.get("books") or {}}
    single_any = p["app"] == "underdog" and now >= WIDE_SINGLE_ANY_SINCE
    if (single_any or p["edge"] >= WIDE["broad_edge"]) and pa.broad(q):
        return "wide"
    return None


# Flicker fix (2026-12-18, Michael: "some picks keep disappearing then coming back"; 28 of 127 picks in 3 days left a
# text and came back). Picks sit right at the line - the edge or the exchange dips a hair under the bar for one scan.
# A pick ALREADY SENT stays in the list while it's within KEEP of the rule (edge down to bar - 1 pt, exchange down to
# +1%; wide picks down to 4% edge), and a pick that does drop out is only reported gone after it's been missing for
# KEEP["grace_s"] (it often comes straight back). Fillers already shown are preferred when picking fillers again.
KEEP = {"wide_single_edge": 0.01, "bar_slack": 0.01, "exch_edge": 0.01, "wide_edge": 0.04, "grace_s": 90}


def keeps(p: dict, rule: str, now: float) -> bool:
    """Should an already-sent pick stay in the list? Looser than rule_of (see KEEP). Pure."""
    if p["app"] not in RULE["apps"] or p.get("flags") or p.get("edge") is None or p.get("p_best") is None:
        return False
    if p["start"] - now < RULE["lead_s"] or p["mult"] / p["be"] >= RULE["max_pay"]:
        return False
    q = {**p, "fbasis": (p.get("detail") or {}).get("basis")}
    if rule == "wide":
        floor = KEEP["wide_single_edge"] if p["app"] == "underdog" and now >= WIDE_SINGLE_ANY_SINCE else KEEP["wide_edge"]
        return p["edge"] >= floor and p["n_best"] >= 2
    if p["edge"] < pa.bar(q) - KEEP["bar_slack"]:
        return False
    return p.get("p_exch") is not None and p["p_exch"] * p["mult"] / p["be"] - 1 >= KEEP["exch_edge"]


PARTNER = {"since": None, "min_edge": 0.0, "exch_edge": 0.0}   # since = when partners were switched on (set below)
PARTNER["since"] = 1797224400.0                              # 2026-12-13 20:20 PT
PLACED_LOOKBACK_S = 36 * 3600
FILLER_LIST_N = 8   # picks in the "fillers" reply
VIEW_FILLERS = 5   # filler options in the Discord / view-only stream (Michael's own texts: 3)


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


def partners_for(ok: list[dict], cands: list[dict], prefer: set | None = None, n: int = 3) -> list[dict]:
    """When the rule's entry picks are all from ONE game (so they can't make an entry), the best partner from another
    game - at most one per game the rule picks don't cover, best first, up to 3; fillers already shown (prefer) come
    first so they don't swap in and out. Pure."""
    prefer = prefer or set()
    std = [p for p in ok if p["app"] == "underdog_std"]
    if not std or len({p["event_id"] for p in std}) >= 2:
        return []
    games = {p["event_id"] for p in std}
    out, seen = [], set()
    for c in sorted(cands, key=lambda c: (c["bkey"] not in prefer, -c["edge"])):
        if c["event_id"] in games or c["event_id"] in seen:
            continue
        seen.add(c["event_id"])
        out.append({**c, "partner": True})
        if len(out) >= n:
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
    """The best 2-pick entry (different games), or None. Pure."""
    b = pairs(std, 1)
    return (b[0][0], b[0][1]) if b else None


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
        return "size unknown"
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


STD_PAY = 1.871                     # Underdog standard pick: 2-pick entry pays 3.5x

_TWO_WORD = ("Blue Jackets", "Red Wings", "Maple Leafs", "Golden Knights", "White Sox", "Red Sox", "Trail Blazers", "Blue Jays",
             "Golden State", "Kraken", "Hockey Club")


def _team(name: str) -> str:
    for t in _TWO_WORD:
        if name.endswith(t) and " " in t:
            return t
    return name.split()[-1] if name.split() else name


def _game(p: dict) -> str:
    """'Capitals @ Stars 6:37p NHL' - short enough for a phone line. Pure."""
    g = p.get("game") or ""
    teams = "@".join(_team(x.strip()) for x in g.split(" @ ")) if " @ " in g else g
    st = datetime.fromtimestamp(p["start"])
    when = st.strftime("%-I:%M%p").lower()[:-1]
    if st.date() != datetime.now().date():
        when = st.strftime("%a ") + when
    return f"{teams} {when}".strip()


def _pct(x: float) -> str:
    return f"{100 * x:.1f}%"


LOW = "○"                       # marks a lower-confidence pick (the wider rule)


def _low(p: dict) -> bool:
    return p.get("rule") == "wide"


def _who(p: dict) -> str:
    """Who agrees: '5 books, exch 61%'. Pure."""
    nb = p.get("n_best") or 0
    ex = f"exch {100 * p['p_exch']:.0f}%" if p.get("p_exch") is not None else "no exch"
    return f"{nb} book{'s' if nb != 1 else ''}, {ex}"


def _block(i: int, p: dict, tag: str) -> list[str]:
    """One pick in ~28-char lines (2026-12-16, Michael: "too much word and it overruns one line... short concise but
    have all the info"): number, ○ if lower confidence, pick, new · game + time · chance (need) edge · who agrees ·
    pay (+ size for singles). Pure."""
    need = p["be"] / p["mult"]
    head = f"{i} {LOW + ' ' if _low(p) else ''}{_short(p)}" + (f"  {tag.lower()}" if tag else "")
    out = [head, f"  {_game(p)}", f"  {_pct(p['p_best'])} (need {_pct(need)}) {100 * p['edge']:+.1f}%",
           f"  {'filler, ' if p.get('partner') else ''}{_who(p)}"]
    if p["app"] == "underdog":
        d = p.get("depth")
        out.append(f"  pays {p['mult']:.2f}x")
        if d:
            top = d.get("usd_ev") if d.get("usd_ev") is not None else d["usd_at_price"]
            out.append(f"  size {_usd(d['usd_at_price'])}" + (f" ({_usd(top)} +EV)" if top > d["usd_at_price"] + 1 else ""))
    elif abs(p["mult"] - STD_PAY) > 0.005:
        out.append(f"  pays {p['mult']:.2f}x (std {STD_PAY:.2f})")
    return out


def ordered(avail: list[dict]) -> list[dict]:
    """The order picks are numbered in an alert: entry picks best first, then fillers, then singles. Pure."""
    std = sorted((p for p in avail if p["app"] == "underdog_std" and not p.get("partner")), key=lambda p: -p["edge"])
    par = sorted((p for p in avail if p.get("partner")), key=lambda p: -p["edge"])
    sgl = sorted((p for p in avail if p["app"] == "underdog"), key=lambda p: -p["edge"])
    return std + par + sgl


def pairs(std: list[dict], k: int = 3) -> list[tuple]:
    """The best 2-pick entries (different games, not two fillers), best first: (a, b, pays, chance both hit, edge). Pure."""
    out = []
    for i, a in enumerate(std):
        for b in std[i + 1:]:
            if a["event_id"] == b["event_id"] or (a.get("partner") and b.get("partner")):
                continue
            pays, both = a["mult"] * b["mult"], a["p_best"] * b["p_best"]
            out.append((a, b, pays, both, pays * both - 1))
    out.sort(key=lambda x: (-x[4], bool(x[0].get("partner")) + bool(x[1].get("partner"))))
    return out[:k]


def _clock(now: float | None) -> str:
    return datetime.fromtimestamp(now or time.time()).strftime("%-I:%M%p").lower()


def _gone_lines(gone: list) -> list[str]:
    """Gone picks: '#2 LaVine U2.5 3PM' then the reason indented. Accepts (num, name, reason[, filler]) or strings."""
    out = []
    for g in gone:
        if isinstance(g, str):
            out.append(g)
            continue
        num, name, reason = g[:3]
        out += [f"{'#' + str(num) + ' ' if num else ''}{name}{' (filler)' if len(g) > 3 and g[3] else ''}", f"  {reason}"]
    return out


def message(new: list[dict], avail: list[dict], now: float | None = None, title: str = "UNDERDOG", gone: list | None = None,
            before: set | None = None, hide: set | None = None) -> str:
    """The alert text, sized for a phone (2026-12-16): header, picks by section (4-5 short lines each), best entry,
    how to reply; an update (gone=...) opens with what's gone by its OLD number and why. `before` = picks in the
    previous text (anything else is new). Pure."""
    keys = {p["bkey"] for p in new}
    picks = ordered(avail)
    n_main = sum(1 for p in picks if not p.get("partner") and p["app"] == "underdog_std")
    n_fill = sum(1 for p in picks if p.get("partner"))
    n_sgl = sum(1 for p in picks if p["app"] == "underdog")
    bits = ([f"{n_main} entry"] if n_main else []) + ([f"{n_fill} filler"] if n_fill else []) \
        + ([f"{n_sgl} single{'s' if n_sgl != 1 else ''}"] if n_sgl else [])
    out = [f"{title} {_clock(now)} · ${UNIT:g} each", " · ".join(bits)]
    if gone:
        out += ["", "GONE"] + _gone_lines(gone) + ["", "STILL GOOD (new #s)"]
    heads = {"main": "ENTRY PICKS", "fill": "FILLERS (pair only)", "single": "SINGLES"}
    last = None
    hide = hide or set()
    for i, p in enumerate(picks, 1):
        if p["bkey"] in hide and not p.get("partner"):   # already listed earlier; fillers always listed
            continue
        sec = "fill" if p.get("partner") else "single" if p["app"] == "underdog" else "main"
        if sec != last:
            out += ([] if gone and last is None else [""]) + [heads[sec]]
            last = sec
        tag = "" if p.get("partner") else "new" if (p["bkey"] in keys or (before is not None and p["bkey"] not in before)) else ""
        out += _block(i, p, tag)
    out += _still_open(picks, hide)
    std = [p for p in picks if p["app"] == "underdog_std"]
    best = pairs(std)
    ex = str(next((i for i, p in enumerate(picks, 1) if p["app"] == "underdog"), 1))
    if best:
        num = lambda x: picks.index(x) + 1  # noqa: E731
        a, b, pays, both, edge = best[0]
        i, j = sorted((num(a), num(b)))
        out += ["", f"BEST {i}+{j}: {pays:.2f}x", f"  both hit {100 * both:.0f}%, {100 * edge:+.1f}%"]
        for a2, b2, pays2, _, edge2 in best[1:]:
            i2, j2 = sorted((num(a2), num(b2)))
            out.append(f"  or {i2}+{j2}: {pays2:.2f}x, {100 * edge2:+.1f}%")
        ex = f"{i} {j}"
    elif not std and not n_sgl:
        out += ["", "Nothing to pair right now."]
    if any(_low(p) for p in picks):
        out += ["", f"{LOW} = lower confidence"]
    out += ["", f'Placed? Reply "{ex}"', CMDS]
    return "\n".join(x.rstrip() for x in out)


def _line(i: int | None, p: dict, new: bool = False) -> list[str]:
    """One pick in two short lines: '3 ○ Santos O1.5 FG Made' / '   2.02x · +12% · new'. Pure."""
    pay = [f"{p['mult']:.2f}x"] if p["app"] == "underdog" or abs(p["mult"] - STD_PAY) > 0.005 else []
    return [f"{str(i) + ' ' if i else ''}{LOW + ' ' if _low(p) else ''}{_short(p)}",
            "   " + " · ".join([_when(p)] + pay + [f"{100 * p['edge']:+.1f}%"])]


def _when(p: dict) -> str:
    """'4:10p', or 'Thu 4:10p' when not today. Pure."""
    st = datetime.fromtimestamp(p["start"])
    w = st.strftime("%-I:%M%p").lower()[:-1]
    return w if st.date() == datetime.now().date() else st.strftime("%a ") + w


_SHORT_WHY = (("pays less", "pays less"), ("line moved", "line moved"), ("edge ", "edge gone"), ("exch", "exch dropped"),
              ("not needed", "not needed"), ("books no longer", "books moved"), ("books moved", "books moved"),
              ("books disagree", "books disagree"), ("starts in", "starting soon"), ("game started", "started"),
              ("off the board", "off board"), ("side removed", "off board"))


def _short_gone(gone: list) -> list[str]:
    out = []
    for g in gone:
        if isinstance(g, str):
            out.append(g)
            continue
        num, name, reason = g[:3]
        why = next((w for k, w in _SHORT_WHY if reason.startswith(k)), reason)
        out.append(f"{'#' + str(num) + ' ' if num else ''}{_last_word(name)}: {why}")
    return out


def _last_word(name: str) -> str:
    """'Robinson U5.5 Pts' -> 'Robinson'. Pure."""
    return name.split()[0] if name else name


def short_message(new: list[dict], avail: list[dict], now: float | None = None, title: str = "UNDERDOG",
                  gone: list | None = None, before: set | None = None, hide: set | None = None) -> str:
    """The concise alert (2026-12-16, Michael: "have a concise version and a longer version. concise version should be
    the pick ... and the reasonable payout"): one line per pick (pick, payout, edge, new), the best entry, how to reply.
    Reply "more" for message() - the full version. Same numbering as message().
    hide (2026-12-18, Michael: "make it so that the same picks only appear once... quickley and makar has been
    appearing multiple times"): picks already shown in an earlier text aren't listed again - only named in one line
    when they're part of the best entry; the numbering still covers them so "1 4" replies work. Pure."""
    keys = {p["bkey"] for p in new}
    picks = ordered(avail)
    hide = hide or set()
    isnew = lambda p: not p.get("partner") and (p["bkey"] in keys or (before is not None and p["bkey"] not in before))  # noqa: E731
    std = [p for p in picks if p["app"] == "underdog_std"]
    best = pairs(std, 1)
    hide = set(hide) - {p["bkey"] for p in picks if p.get("partner")}   # fillers are always listed
    show = [p for p in picks if p["bkey"] not in hide]
    out = [f"{title} {_clock(now)} · ${UNIT:g} each"]
    fresh = [str(i) for i, p in enumerate(picks, 1) if isnew(p) and p["bkey"] not in hide]
    if fresh:
        out.append(f"New: {', '.join(fresh)}")
    if gone:
        out += ["", "GONE"] + _short_gone(gone)
    heads = {"main": "ENTRY", "fill": "FILLER (pair only)", "single": "SINGLES"}
    last = None
    for i, p in enumerate(picks, 1):
        if p["bkey"] in hide:
            continue
        sec = "fill" if p.get("partner") else "single" if p["app"] == "underdog" else "main"
        if sec != last:
            out += ["", heads[sec]]
            last = sec
        out += _line(i, p)
    out += _still_open(picks, hide)
    ex = str(next((i for i, p in enumerate(picks, 1) if p["app"] == "underdog"), 1))
    if best:
        a, b, pays, _, edge = best[0]
        i, j = sorted((picks.index(a) + 1, picks.index(b) + 1))
        out += ["", f"BEST {i}+{j}: {pays:.2f}x ({100 * edge:+.1f}%)"]
        ex = f"{i} {j}"
    foot = f'Reply "{ex}" if placed' if picks else ""
    out += [""] + ([f"{LOW} = lower confidence"] if any(_low(p) for p in show) else []) + ([foot] if foot else []) + [CMDS]
    return "\n".join(out)


def singles_message(new: list[dict], now: float | None = None, gone: list | None = None) -> str:
    """Post for the singles-only channel: what's gone (pick: reason), then each new single in full. Pure."""
    picks = sorted(new, key=lambda p: -p["edge"])
    out = [f"SINGLE{'S' if len(picks) != 1 else ''} {_clock(now)} · ${UNIT:g} unit" if picks else f"SINGLES UPDATE {_clock(now)}"]
    if gone:
        out += ["", "GONE - don't place"] + [f"{_short(q)}: {why}" for q, why in gone]
    if gone and picks:
        out += ["", "NEW"]
    for i, p in enumerate(picks, 1):
        out += [""] + _block(i, p, "")
    if any(_low(p) for p in picks):
        out += ["", f"{LOW} = lower confidence"]
    return "\n".join(x.rstrip() for x in out)


def _still_open(picks: list[dict], hide: set) -> list[str]:
    """Picks posted in an earlier message that are still good, one line each, so their numbers can be used
    (2026-12-18, Michael: "what is the +2 sent earlier. make it clear"). Pure."""
    rows = [f"{i} {LOW + ' ' if _low(p) else ''}{_short(p)} · {100 * p['edge']:+.1f}%"
            for i, p in enumerate(picks, 1) if p["bkey"] in hide and not p.get("partner")]
    return ["", "STILL OPEN (posted earlier)"] + rows if rows else []


def short_no_pair(gone: list, ok: list[dict], now: float) -> str:
    """Concise version of update_no_pair. Pure."""
    out = [f"UPDATE {_clock(now)}", "Nothing to place now", "", "GONE"] + _short_gone(gone)
    if ok:
        out += ["", "NO PARTNER YET"] + [x for p in ordered(ok) for x in _line(None, p)]
    out += ["", CMDS]
    return "\n".join(out)


def update_no_pair(gone: list, ok: list[dict], now: float) -> str:
    """The update when nothing placeable is left. Pure."""
    out = [f"UPDATE {_clock(now)}", "Nothing to place now", "", "GONE"] + _gone_lines(gone)
    if ok:
        out += ["", "STILL GOOD, NO PARTNER"]
        for p in ordered(ok):
            out += [f"{LOW + ' ' if _low(p) else ''}{_short(p)} {100 * p['edge']:+.1f}%", f"  {_game(p)}"]
    out += ["", "I'll text when there is."]
    return "\n".join(out)


_ABBR = {"fanduel": "FD", "draftkings": "DK", "pinnacle": "Pin", "caesars": "CZR", "betmgm": "MGM", "betrivers": "BR",
         "novig": "Novig", "kalshi_bot": "Kalshi", "kalshi": "Kalshi", "polymarket_bot": "Poly", "cdna": "CDC",
         "fanatics": "Fan", "espnbet": "ESPN", "hardrock": "HR", "bovada": "Bov", "circa": "Circa", "betonline": "BOL",
         "bookmaker": "BKM", "prophetx": "PX"}


def book_now(q: dict, r: dict | None) -> tuple[dict, float | None]:
    """The pick's side chance per book on the board right now, and the books' average. Pure."""
    if not r:
        return {}, None
    f = (lambda x: x) if q["side"] == "over" else (lambda x: 1 - x)
    books = {k: f(v) for k, v in (r.get("books") or {}).items() if v is not None}
    avg = f(r["p_over"]) if r.get("p_over") is not None else None
    return books, avg


def book_moves(q: dict, r: dict | None, top: int = 4) -> str:
    """How the books moved since the alert: 'FD 55→51, DK 54→53, Pin gone'. Biggest moves first. Pure."""
    then = (q.get("detail") or {}).get("books") or {}
    now_b, _ = book_now(q, r)
    mv = []
    for k in set(then) | set(now_b):
        a, b = then.get(k), now_b.get(k)
        if a is not None and b is not None and abs(b - a) >= 0.005:
            mv.append((abs(b - a), f"{_ABBR.get(k, k[:4].title())} {100 * a:.0f}→{100 * b:.0f}"))
        elif a is not None and b is None:
            mv.append((0.001, f"{_ABBR.get(k, k[:4].title())} gone"))
        elif a is None and b is not None:
            mv.append((0.002, f"{_ABBR.get(k, k[:4].title())} new {100 * b:.0f}"))
    mv.sort(key=lambda x: -x[0])
    return ", ".join(t for _, t in mv[:top])


def _edge_line(q: dict, r: dict | None, live: dict | None, extra: str = "") -> str:
    """'edge +3.1% → -0.8% (books 55% → 52%; FD 55→51, DK 54→53)'. Pure."""
    _, avg = book_now(q, r)
    e_now = live["edge"] if live is not None else (avg * q["mult"] / q["be"] - 1 if avg is not None else None)
    p_then = q.get("p_best")
    head = f"edge {100 * q['edge']:+.1f}% → " + (f"{100 * e_now:+.1f}%" if e_now is not None else "?")
    bits = []
    if p_then is not None and avg is not None:
        bits.append(f"books {100 * p_then:.0f}% → {100 * avg:.0f}%")
    mv = book_moves(q, r)
    if mv:
        bits.append(mv)
    if extra:
        bits.append(extra)
    return head + (f" ({'; '.join(bits)})" if bits else "")


def gone_why(q: dict, board: dict, live: dict | None, now: float) -> str:
    """Why a pick from the last text dropped out, in plain words. `board` = pick_test.T.board, `live` = the same pick in
    the pick test right now (0%+ sides) or None. Pure."""
    if q["start"] <= now:
        return "game started"
    if q["start"] - now < RULE["lead_s"]:
        return "starts in under 10 min"
    r = board.get(f"{q['event_id']}|{q['odd_id']}|{q['app']}")
    if r is None:
        return "off the board"
    if r["line"] != q["line"]:
        return f"line moved {q['line']:g} → {r['line']:g}"
    m = r.get("mult_" + q["side"])
    if m is None:
        return "side removed"
    if m < q["mult"] - 1e-6:
        return f"pays less {q['mult']:.2f}x → {m:.2f}x"
    if live is None:
        detail = _edge_line(q, r, None)
        return "books moved, no edge now" + ("" if detail.endswith("→ ?") else ": " + detail)
    if live.get("flags"):
        return "books disagree (flagged)"
    if q.get("partner"):
        if live["edge"] < PARTNER["min_edge"]:
            return f"edge {100 * q['edge']:+.1f}% → {100 * live['edge']:+.1f}%"
        if live.get("p_exch") is None or live["p_exch"] < live["be"] / live["mult"]:
            return "exch below break-even"
        return "not needed to pair now"
    qq = {**live, "fbasis": (live.get("detail") or {}).get("basis")}
    if q.get("rule") == "wide":
        if live["edge"] < pa.bar(qq):
            return _edge_line(q, r, live)
        mv = book_moves(q, r)
        return "books no longer agree" + (f": {mv}" if mv else "")
    if live["edge"] < pa.bar(qq):
        return _edge_line(q, r, live, f"bar {100 * pa.bar(qq):.0f}%")
    if live.get("p_exch") is None:
        return "exchange price gone"
    need_ex = live["be"] / live["mult"] * (1 + RULE["exch_edge"])
    if live["p_exch"] < need_ex:
        return f"exch now {100 * live['p_exch']:.0f}% (needs {100 * need_ex:.0f}%)"
    if live.get("seen_s", 0) < RULE["held_s"]:
        return "flickering on the board"
    return "dropped from the list"


def gone_reason(q: dict, board: dict, live: dict | None, now: float) -> str:
    """'Name O20.5 Pts: reason' (one line). Pure."""
    return f"{_short(q)}: {gone_why(q, board, live, now)}"


DETAILS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "pick_alert_details.txt")
_DETAILS_LIVE = DETAILS
# What the view-only / Discord stream has already listed (2026-12-18, Michael: "just make sure you dont spam it"):
# saved so a restart doesn't re-post picks. {bkey: when first listed}, pruned after PLACED_LOOKBACK_S.
VIEW_STATE = os.path.join(os.path.dirname(DETAILS), "pick_alert_view.json")


SINGLES_STATE = os.path.join(os.path.dirname(DETAILS), "pick_alert_singles.json")   # singles posted, still open


def _live_path(path: str) -> bool:
    return bool(os.getenv("PYTEST_CURRENT_TEST")) and os.path.dirname(path) == os.path.dirname(_DETAILS_LIVE)


def _load_json(path: str, default):
    if _live_path(path):
        return default
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _save_json(path: str, data) -> None:
    if _live_path(path):
        return
    try:
        with open(path + ".tmp", "w") as fh:
            json.dump(data, fh)
        os.replace(path + ".tmp", path)
    except (OSError, TypeError, ValueError):
        log.warning("pick alert: couldn't save %s", path)


def _load_view_shown(now: float) -> dict:
    if os.getenv("PYTEST_CURRENT_TEST") and VIEW_STATE == os.path.join(os.path.dirname(_DETAILS_LIVE), "pick_alert_view.json"):
        return {}
    try:
        with open(VIEW_STATE) as fh:
            d = json.load(fh)
        return {k: t for k, t in d.items() if now - t <= PLACED_LOOKBACK_S}
    except (OSError, ValueError):
        return {}


def _save_view_shown(shown: dict, now: float) -> None:
    if os.getenv("PYTEST_CURRENT_TEST") and VIEW_STATE == os.path.join(os.path.dirname(_DETAILS_LIVE), "pick_alert_view.json"):
        return
    try:
        tmp = VIEW_STATE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({k: t for k, t in shown.items() if now - t <= PLACED_LOOKBACK_S}, fh)
        os.replace(tmp, VIEW_STATE)
    except OSError:
        log.warning("pick alert: couldn't save the view-only stream's state")


def set_details(text: str | None) -> None:
    """Keep the full version of the last text so a "more" reply can send it (survives a restart)."""
    if not text or (os.getenv("PYTEST_CURRENT_TEST") and DETAILS == _DETAILS_LIVE):   # tests never touch the live file
        return
    try:
        tmp = DETAILS + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, DETAILS)
    except OSError:
        log.exception("couldn't save alert details")


def details() -> str | None:
    try:
        with open(DETAILS) as f:
            return f.read() or None
    except OSError:
        return None


def _notify(title: str, text: str) -> None:
    if sys.platform != "darwin" or os.getenv("PYTEST_CURRENT_TEST"):
        return
    t = text.replace('"', "'").replace("\\", "")[:240]
    try:
        subprocess.Popen(["osascript", "-e", f'display notification "{t}" with title "{title}" sound name "Glass"'])
    except OSError:
        pass


def discord_chunks(text: str, limit: int = 1900) -> list[str]:
    """Split a long alert into Discord messages (2,000-character limit) at blank lines, each in a code block so the
    indented lines line up. Pure."""
    out, cur = [], ""
    for part in text.split("\n\n"):
        while len(part) > limit:                       # a single section longer than the limit: hard split
            out.append(part[:limit])
            part = part[limit:]
        if cur and len(cur) + len(part) + 2 > limit:
            out.append(cur)
            cur = part
        else:
            cur = f"{cur}\n\n{part}" if cur else part
    if cur:
        out.append(cur)
    return [f"```\n{c}\n```" for c in out]


def _discord(text: str, hook: str | None = None) -> bool:
    """Post to the Discord channel webhook (2026-12-18, Michael: "lets try to move this to a discord server"). Gets the
    view-only stream (new picks only, gone listed with them) in its FULL version, so nobody needs "more"."""
    hook = WEBHOOK if hook is None else hook
    if not hook or os.getenv("PYTEST_CURRENT_TEST"):
        return False
    import requests
    ok = True
    for c in discord_chunks(text):
        try:
            r = requests.post(hook, json={"content": c}, timeout=10)
            if r.status_code == 429:                   # rate limited: wait as told, try once more
                time.sleep(min(float((r.json() or {}).get("retry_after", 1)), 10))
                r = requests.post(hook, json={"content": c}, timeout=10)
            ok = ok and r.ok
            if not r.ok:
                log.warning("pick alert: Discord send failed: %s %s", r.status_code, r.text[:200])
        except requests.RequestException as e:
            log.warning("pick alert: Discord send failed: %s", e)
            ok = False
    return ok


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


UPDATE_GAP_S = 120               # (kept for reference; the pacing below decides now)
UPDATE_MAX_AGE_S = 6 * 3600      # only about the last text, if it's from the last 6 hours

# View-only stream (2026-12-18, Michael: "too much alerts that gets overwhelmed... you can still send a lot of text to
# me but limit to the other number... only do gone pick when a new entry picks arrive... 6 text in any hour shouldn't be
# limits"): view-only recipients get a text ONLY when new picks arrive (no cap); anything gone since their last text is
# listed in that text, never sent on its own. Michael's own number keeps every alert and update.


class _ShownDict(dict):
    """bkey -> first listed; works as a set for `in` / `hide`, saved on every change."""
    def mark(self, keys, now: float) -> None:
        for k in keys:
            self.setdefault(k, now)
        _save_view_shown(self, now)


class Alerts:
    def __init__(self):
        self.sent: set | None = None
        self.lock = threading.Lock()
        self.last = {"ts": 0.0, "open": 0, "new": 0}
        self._logged = 0.0
        self.prev: dict | None = None    # the last text's numbered picks: {"ts", "picks"}
        self.reported: set = set()       # picks from it already reported gone
        self.last_update = 0.0
        # view-only recipients' own stream (paced): what they last saw, what's been reported gone, when texts went out
        self.v: dict = {"picks": [], "ts": 0.0, "long": "", "shown": _ShownDict(_load_view_shown(time.time()))}
        self.miss: dict = {}             # bkey -> when it first went missing from the list (grace before "gone")
        self.placed: set = set()         # (player, line, side) of picks Michael has placed (left out of his list)
        self.shown: set | None = None    # bkeys already listed in a text to Michael (not listed again, see short_message)
        self.view_cur: tuple = ([], [])  # (passing picks, placeable list) for the view-only / Discord stream

    def _why_skip(self, now: float) -> str:
        return ("off" if not enabled() else "before the start time" if now < RULE["since"] else "book prices old" if pt.T.old(now)
                else "Underdog board not answering" if _board_down(now) else "")

    def current(self, now: float) -> tuple[list[dict], list[dict], list[dict]]:
        """(every current pick, the ones passing the rule, the placeable list incl. fillers). No saving."""
        with pt.T.lock:
            ps = [dict(p) for p in pt.T.now_picks]
        shown = {q["bkey"]: q for q in (self.prev or {"picks": []})["picks"] + self.v["picks"]}
        ok = []
        for p in ps:
            r = rule_of(p, now)
            if not r and p["bkey"] in shown and not shown[p["bkey"]].get("partner"):
                old = shown[p["bkey"]].get("rule") or "main"
                r = old if keeps(p, old, now) else None
            if r:
                p["rule"] = r
                ok.append(p)
        okk = {p["bkey"] for p in ok}
        cands = [p for p in ps if p["bkey"] not in okk and (is_partner(p, now) or (shown.get(p["bkey"], {}).get("partner")
                 and keeps(p, "main", now)))] if now >= PARTNER["since"] else []
        prefer = {k for k, q in shown.items() if q.get("partner")}
        # Placed picks (2026-12-18, Michael: "when you place a pick it still show up but then theres no filler pick"):
        # Michael's own list leaves out picks he has already placed, so what's left gets fillers again; the
        # view-only / Discord stream still shows every pick (they didn't place them).
        self.placed = placed_keys(now)
        mine = lambda p: pick_key(p) not in self.placed
        ok_me = [p for p in ok if mine(p)]
        avail = placeable(ok_me + partners_for(ok_me, [p for p in cands if mine(p)], prefer))
        # Discord gets more filler options (2026-12-18, Michael: "i still need to see other filler options too")
        avail_view = placeable(ok + partners_for(ok, cands, prefer, n=VIEW_FILLERS))
        if WEBHOOK_SINGLES:   # singles go only to their own channel (2026-12-18, Michael: "dont post single in alert anymore")
            avail_view = placeable([p for p in avail_view if p["app"] != "underdog"])
        add_depth(avail + avail_view)
        self.view_cur = (ok, avail_view)
        self.fill_cur = cands
        return ps, ok_me, avail

    def _shown(self) -> set:
        """bkeys already listed in a text to Michael in the last PLACED_LOOKBACK_S (loaded once from saved lists)."""
        if self.shown is None:
            self.shown = set()
            with bt._lock:
                for (p,) in conn().execute("SELECT picks FROM pick_alert_msgs WHERE ts > ?", (time.time() - PLACED_LOOKBACK_S,)):
                    self.shown |= {q["bkey"] for q in json.loads(p)}
        return self.shown

    def _prev(self) -> dict | None:
        if self.prev is None:
            with bt._lock:
                r = conn().execute("SELECT ts, picks FROM pick_alert_msgs ORDER BY id DESC LIMIT 1").fetchone()
            self.prev = {"ts": r[0], "picks": json.loads(r[1])} if r else {"ts": 0.0, "picks": []}
        return self.prev

    def step(self, now: float | None = None) -> list[dict]:
        """Check the pick test's current picks; alert and save the ones newly passing the rule. When picks from the
        last text are gone, text what's gone and what's still open, with replacements (2026-12-15)."""
        now = time.time() if now is None else now
        why = self._why_skip(now)
        if why:
            self.last = {"ts": now, "open": 0, "new": 0, "skipped": why}
            return []
        ps, ok, avail = self.current(now)
        with self.lock:
            here = {p["bkey"] for p in avail}
            self.miss = {k: t for k, t in self.miss.items() if k not in here}
            prev = self._prev()
            with bt._lock:
                c = conn()
                if self.sent is None:
                    self.sent = {r[0] for r in c.execute("SELECT bkey FROM pick_alerts")}
                # a pick with no partner yet waits (not marked sent) until a second placeable pick shows up;
                # a partner is never "new" - it can't trigger an alert, only fill a slot
                cand = [p for p in sorted(avail, key=lambda p: -p["edge"]) if p["bkey"] not in self.sent and not p.get("partner")] if ready(avail) else []
                new = cand
                gone = []
                if not new and now - self.last_update >= UPDATE_GAP_S:
                    gone = self.gone(ps, ok + avail, now)
                for p in new:
                    self.sent.add(p["bkey"])
                    c.execute("INSERT OR IGNORE INTO pick_alerts (ts, bkey, app, event_id, league, game, start, player, stat, odd_id, line, side, mult, be, p, p_exch, edge, n_books, basis, sent, rule, n_fresh, n_agree, spread) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (now, p["bkey"], p["app"], p["event_id"], p["league"], p["game"], p["start"], p["player"], p["stat"], p["odd_id"], p["line"], p["side"],
                               p["mult"], p["be"], p["p_best"], p["p_exch"], p["edge"], p["n_best"], (p.get("detail") or {}).get("basis"), "", p.get("rule", "main"),
                               p.get("n_fresh"), p.get("n_agree"), p.get("spread")))
                if new:
                    pair = best_pair([p for p in avail if p["app"] == "underdog_std"])
                    for q in [p for p in avail if p.get("partner")]:
                        main = (pair[0] if pair and pair[1] is q else pair[1] if pair and pair[0] is q else new[0])["bkey"]
                        c.execute("INSERT OR IGNORE INTO pick_alert_partners (ts, bkey, app, event_id, league, game, start, player, stat, odd_id, line, side, mult, be, p, p_exch, edge, n_books, basis, with_bkey) "
                                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                  (now, q["bkey"], q["app"], q["event_id"], q["league"], q["game"], q["start"], q["player"], q["stat"], q["odd_id"], q["line"], q["side"],
                                   q["mult"], q["be"], q["p_best"], q["p_exch"], q["edge"], q["n_best"], (q.get("detail") or {}).get("basis"), main))
                c.commit()
            text, save, long = None, None, None
            before = {q["bkey"] for q in prev["picks"]}
            hide = self._shown()
            if new:
                text, save = short_message(new, avail, now, before=before, hide=hide), avail
                long = message(new, avail, now, before=before)
            else:
                if gone:
                    if ready(avail):
                        text, save = short_message([], avail, now, title="UPDATE", gone=gone, before=before, hide=hide), avail
                        long = message([], avail, now, title="UPDATE", gone=gone, before=before)
                    else:
                        text, long = short_no_pair(gone, ok, now), update_no_pair(gone, ok, now)
            if save is not None:
                self.prev, self.reported = {"ts": now, "picks": [dict(p) for p in ordered(save)]}, set()
                self.shown |= {p["bkey"] for p in save}
            self.last = {"ts": now, "open": len(ok), "placeable": len(avail), "new": len(new), "picks": len(ps)}
            if now - self._logged > 600:
                self._logged = now
                log.info("pick alerts: %d of %d current picks pass the rule, %d new", len(ok), len(ps), len(new))
            vtext = self.view_step(ps, *self.view_cur, now) if (VIEW_TO or WEBHOOK or WEBHOOK_LONG) else None
            stext = self.singles_step(ok, now, ps) if WEBHOOK_SINGLES else None
        if stext:
            threading.Thread(target=_discord, args=(stext, WEBHOOK_SINGLES), daemon=True).start()
        if text:
            # delivery off the caller's thread: a slow Discord post must never hold up the screener
            set_details(long)
            threading.Thread(target=self._send, args=(text, save, new), daemon=True).start()
        if vtext:
            if VIEW_TO:
                threading.Thread(target=_imessage, args=(vtext, VIEW_TO), daemon=True).start()
            # detailed channel = the full list every time, like before list-once (2026-12-18, Michael: "make it more
            # similar to what was sending before"); the short channel keeps list-once for entry picks
            full = for_viewer(self.v["long"]).replace(CMDS, "").rstrip()
            if WEBHOOK and WEBHOOK_LONG:               # two channels: short here, detailed there
                threading.Thread(target=_discord, args=(vtext.replace(CMDS, "").rstrip(), WEBHOOK), daemon=True).start()
                threading.Thread(target=_discord, args=(full, WEBHOOK_LONG), daemon=True).start()
            elif WEBHOOK or WEBHOOK_LONG:              # one channel: the detailed version
                threading.Thread(target=_discord, args=(full, WEBHOOK or WEBHOOK_LONG), daemon=True).start()
        return new

    def singles_step(self, ok: list[dict], now: float, ps: list[dict] | None = None) -> str | None:
        """The singles channel's post, or None: singles (rule picks on Underdog's own-price board) not posted there
        before, plus updates for posted singles that are gone (2026-12-18, Michael: "give updates to when singles is
        gone") - after the same 90 s grace and KEEP cushion as the alerts, with the reason; started games are dropped
        quietly. Remembered in the view stream's saved state under "S:<bkey>". Caller holds self.lock."""
        shown = self.v["shown"]
        if "s_posted" not in self.__dict__:
            self.s_posted = _load_json(SINGLES_STATE, {})
        posted = self.s_posted
        before_n = len(posted)
        cur = {p["bkey"]: p for p in ps or []}
        here = {p["bkey"] for p in ok if p["app"] == "underdog"}
        here |= {k for k, q in posted.items() if k in cur and keeps(cur[k], q.get("rule") or "main", now)}
        gone = []
        for k, q in list(posted.items()):
            if k in here:
                self.miss.pop("S:" + k, None)
            elif q["start"] <= now:
                posted.pop(k)
            elif self._missing("S:" + k, now):
                posted.pop(k)
                self.miss.pop("S:" + k, None)
                with pt.T.lock:
                    board = dict(pt.T.board)
                why = gone_why(q, board, cur.get(k), now)
                gone.append((q, why))
                self._log_gone(q, why, board, cur.get(k), now)
        new = [p for p in ok if p["app"] == "underdog" and "S:" + p["bkey"] not in shown]
        if not new and not gone:
            if len(posted) != before_n:
                _save_json(SINGLES_STATE, posted)
            return None
        add_depth(new)
        shown.mark(("S:" + p["bkey"] for p in new), now)
        posted.update({p["bkey"]: {**p, "alert_ts": now} for p in new})
        _save_json(SINGLES_STATE, posted)
        return singles_message(new, now, gone)

    def _log_gone(self, q: dict, why: str, board: dict, live: dict | None, now: float) -> None:
        """Save a gone single with the books then and now (for "do singles whose edge fades still pay?")."""
        try:
            r = board.get(f"{q['event_id']}|{q['odd_id']}|{q['app']}")
            bn, avg = book_now(q, r)
            e_now = live["edge"] if live is not None else (avg * q["mult"] / q["be"] - 1 if avg is not None else None)
            with bt._lock:
                c = conn()
                c.execute("INSERT INTO pick_alert_gone (ts, bkey, app, rule, alert_ts, reason, edge_then, edge_now, p_then, p_now, books_then, books_now) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          (now, q["bkey"], q["app"], q.get("rule") or "main", q.get("alert_ts"), why, q["edge"], e_now, q.get("p_best"), avg,
                           json.dumps((q.get("detail") or {}).get("books") or {}), json.dumps(bn)))
                c.commit()
        except Exception:                               # never let bookkeeping break alerts
            log.exception("pick alert: couldn't save a gone single")

    def view_step(self, ps: list[dict], ok: list[dict], avail: list[dict], now: float) -> str | None:
        """The text for view-only recipients, or None: only when new picks arrive, with what's gone since their last
        text. Caller holds self.lock."""
        v = self.v
        seen = {q["bkey"] for q in v["picks"]}
        av = {p["bkey"] for p in avail}
        new = [p for p in sorted(avail, key=lambda p: -p["edge"]) if p["bkey"] not in seen and p["bkey"] not in v["shown"]
               and not p.get("partner")] if ready(avail) else []
        if not new:
            return None
        lost = [q for q in v["picks"] if q["bkey"] not in av and q["start"] > now and not q.get("partner") and self._missing(q["bkey"], now)] \
            if now - v["ts"] <= UPDATE_MAX_AGE_S else []
        with pt.T.lock:
            board = dict(pt.T.board)
        cur = {p["bkey"]: p for p in ps}
        num = {q["bkey"]: i for i, q in enumerate(v["picks"], 1)}
        gone = [(num.get(q["bkey"]), _short(q), gone_why(q, board, cur.get(q["bkey"]), now), False) for q in lost] or None
        text = short_message(new, avail, now, gone=gone, before=seen, hide=v["shown"])
        v["post"] = message(new, avail, now, gone=gone, before=seen, hide=v["shown"])
        v.update(picks=[dict(p) for p in ordered(avail)], ts=now, long=message(new, avail, now, gone=gone, before=seen))
        v["shown"].mark((p["bkey"] for p in avail), now)
        return for_viewer(text)

    def _missing(self, bkey: str, now: float) -> bool:
        """True once a pick has been missing from the list for KEEP["grace_s"]."""
        return now - self.miss.setdefault(bkey, now) >= KEEP["grace_s"]

    def gone(self, ps: list[dict], avail: list[dict], now: float, mark: bool = True) -> list[tuple]:
        """Reasons for picks from the last text that are no longer in the list (not fillers, not started, not already
        reported), or [] when it's too soon / too old to say. Marks them reported. Caller holds self.lock."""
        prev = self._prev()
        if not prev["picks"] or now - prev["ts"] > UPDATE_MAX_AGE_S:
            return []
        av = {p["bkey"] for p in avail}
        cur = {p["bkey"]: p for p in ps}
        gone = [q for q in prev["picks"] if q["bkey"] not in av and q["bkey"] not in self.reported and q["start"] > now
                and pick_key(q) not in self.placed and self._missing(q["bkey"], now)]
        if not any(not q.get("partner") for q in gone):          # a filler alone never triggers an update
            return []
        with pt.T.lock:
            board = dict(pt.T.board)
        if mark:
            self.reported |= {q["bkey"] for q in gone}
            self.last_update = now
        num = {q["bkey"]: i for i, q in enumerate(prev["picks"], 1)}
        return [(num.get(q["bkey"]), _short(q), gone_why(q, board, cur.get(q["bkey"]), now), bool(q.get("partner")), q["bkey"]) for q in gone]

    def fillers(self, now: float | None = None) -> str:
        """Text "fillers" (2026-12-18, Michael: "provide a command so i can see filler picks too"): every current
        filler-quality pick (Underdog standard board, 0%+ edge, exchanges 0%+ too), best per game, up to
        FILLER_LIST_N. Not numbered - log an entry with one by name in the app. Doesn't touch anyone's numbering."""
        now = time.time() if now is None else now
        why = self._why_skip(now)
        if why:
            return f"No list right now: {why}."
        self.current(now)
        best = {}
        for p in sorted(getattr(self, "fill_cur", []) or [], key=lambda p: -p["edge"]):
            best.setdefault(p["event_id"], p)
        rows = sorted(best.values(), key=lambda p: -p["edge"])[:FILLER_LIST_N]
        if not rows:
            return "No filler picks right now."
        out = [f"FILLERS {_clock(now)} (pair only)", "Near break-even, exch agrees", ""]
        for p in rows:
            ex = f" · exch {100 * p['p_exch']:.0f}%" if p.get("p_exch") is not None else ""
            out += [f"{LOW + ' ' if _low(p) else ''}{_short(p)}", f"   {_when(p)} · {100 * p['edge']:+.1f}%{ex}"]
        out += ["", "Use one only to pair with an entry pick."]
        return "\n".join(out)

    def fresh_view(self, now: float | None = None) -> str:
        """"picks" from a view-only recipient: the current list, without touching Michael's numbering."""
        now = time.time() if now is None else now
        why = self._why_skip(now)
        if why:
            return f"No list right now: {why}."
        self.current(now)
        avail = self.view_cur[1]
        if not avail:
            return "Nothing passes the rule right now."
        with self.lock:
            seen = {q["bkey"] for q in self.v["picks"]}
            text = short_message([], avail, now, title="PICKS NOW", before=seen)
            self.v.update(picks=[dict(p) for p in ordered(avail)], ts=now,
                          long=message([], avail, now, title="PICKS NOW", before=seen))
            self.v["shown"].mark((p["bkey"] for p in avail), now)
        return for_viewer(text)

    def fresh(self, now: float | None = None) -> tuple[str, list[dict]]:
        """The current list on request (text "picks"): the message and its numbered picks, saved so replies refer to it."""
        now = time.time() if now is None else now
        why = self._why_skip(now)
        if why:
            return f"No list right now: {why}.", []
        _, _, avail = self.current(now)
        if not avail:
            return "Nothing passes the rule right now.", []
        with self.lock:
            before = {q["bkey"] for q in self._prev()["picks"]}
            text = short_message([], avail, now, title="PICKS NOW", before=before)
            set_details(message([], avail, now, title="PICKS NOW", before=before))
            self.prev, self.reported = {"ts": now, "picks": [dict(p) for p in ordered(avail)]}, set()
            self._shown().update(p["bkey"] for p in avail)
        _save_msg(avail, now)
        return text, ordered(avail)

    @staticmethod
    def _send(text: str, save: list[dict] | None, new: list[dict]) -> None:
        log.info("PICK ALERT\n%s", text)
        if save is not None:
            _save_msg(save, time.time())
        _notify("Underdog alert", text.split("\n")[0])
        via = ["mac"] + (["imessage"] if _imessage(text) else [])
        if new:
            with bt._lock:
                c = conn()
                c.executemany("UPDATE pick_alerts SET sent=? WHERE bkey=?", [(",".join(via), p["bkey"]) for p in new])
                c.commit()


_KEEP = ("app", "bkey", "event_id", "odd_id", "league", "game", "start", "player", "stat", "line", "side", "mult", "be", "p_best", "p_exch",
         "n_best", "edge", "partner", "depth", "rule")


def _save_msg(picks: list[dict], ts: float) -> None:
    """The numbered list a text showed - text replies ("1 2") refer to the latest one."""
    with bt._lock:
        c = conn()
        c.execute("INSERT INTO pick_alert_msgs (ts, picks) VALUES (?, ?)", (ts, json.dumps([{k: p.get(k) for k in _KEEP} for p in ordered(picks)])))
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




def pick_key(p: dict) -> tuple:
    """(player, line, side) - how a placed entry leg is matched to a pick. Pure."""
    try:
        return (str(p.get("player") or "").lower(), float(p.get("line")), str(p.get("side") or "").lower())
    except (TypeError, ValueError):
        return ("", 0.0, "")


def placed_keys(now: float) -> set:
    """pick_key of every leg of an entry placed in the last PLACED_LOOKBACK_S."""
    try:
        return {pick_key(lg) for ts, _, lg in _placed_legs() if now - ts <= PLACED_LOOKBACK_S}
    except Exception:  # noqa: BLE001 - a bad read must never stop alerts
        log.exception("pick alert: reading placed entries failed")
        return set()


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
