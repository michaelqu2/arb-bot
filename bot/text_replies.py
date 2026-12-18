"""Log placed picks by replying to an alert text (2026-12-13, Michael: "add like a sync command on phone through the text
so it tracks when picks are used").

Reads this Mac's own Messages database (~/Library/Messages/chat.db, read-only) for NEW texts from the alert numbers in
PICK_ALERT_IMESSAGE, and answers by iMessage. macOS only lets a program read that file with Full Disk Access (System
Settings -> Privacy & Security -> Full Disk Access -> the Python app); without it this does nothing and says why once.

Replies (case doesn't matter):
  used 1 2          the picks numbered 1 and 2 in the LATEST alert, as one 2-pick entry at $UNIT
  used 1 2 $20      same, $20
  used 1 2 x6       same, but the entry pays 6x (when Underdog's payout isn't the picks multiplied)
  used 4            a single (an own-price pick) - several single numbers = several singles
  undo              remove the last entry logged by text
  sync              what's been logged by text today, and the latest alert's picks
  picks             the current list right now (numbered; replies then refer to it)
  help              this list
Entries are saved exactly like "I placed it" on the Pick'em page (bot/entry.py), so they're graded and show up in the
alert report's real-money line.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime

from . import bet_test as bt
from . import pick_alert as al

log = logging.getLogger("arb_bot.text_replies")

CHAT_DB = os.path.expanduser(os.getenv("MESSAGES_DB") or "~/Library/Messages/chat.db")
STATE = os.path.join(os.path.dirname(__file__), "..", "data", "text_replies.json")
POLL_S = 10
ALERT_MAX_AGE_S = 12 * 3600           # "used 1 2" refers to the latest alert, if it's from the last 12 hours
HELP = ('Replies: "1 2" (or "used 1 2") = picks 1 and 2 from the latest alert as one entry ($' + f"{al.UNIT:g}" + ' unless you add "$20"; '
        'add "x6" if the entry pays a different amount). "used 4" = a single. "undo" = remove the last one. '
        '"sync" = what\'s logged today. "picks" = the current list. "fillers" = filler picks. "more" = the full version of the last text.')


VIEW_HELP = '"more" = full details of the last alert\n"picks" = the current list\n"fillers" = filler picks'
VIEW_CMDS = ("help", "more", "picks", "fillers")

MAX_REPLY_AGE_S = 600
_APPLE_EPOCH = 978307200                      # chat.db dates count from 2001-01-01 (nanoseconds on current macOS)


def is_old(apple_date, now: float) -> bool:
    """True when a Messages row was sent more than MAX_REPLY_AGE_S ago (or has no date). Pure."""
    if not apple_date:
        return True
    secs = apple_date / 1e9 if apple_date > 1e11 else apple_date
    return now - (secs + _APPLE_EPOCH) > MAX_REPLY_AGE_S


def digits(h: str) -> str:
    d = re.sub(r"\D", "", h or "")
    return d[-10:] if len(d) >= 10 else d


def body_text(text, blob) -> str | None:
    """The message text: the plain column, else the text inside newer macOS's attributedBody blob. Pure."""
    if text:
        return text
    if not blob or b"NSString" not in blob:
        return None
    rest = blob.split(b"NSString", 1)[1]
    k = rest.find(b"+")
    if k < 0:
        return None
    rest = rest[k + 1:]
    if not rest:
        return None
    n, off = rest[0], 1
    if n == 0x81:
        n, off = int.from_bytes(rest[1:3], "little"), 3
    elif n == 0x82:
        n, off = int.from_bytes(rest[1:4], "little"), 4
    return rest[off:off + n].decode("utf-8", "ignore") or None


def parse(text: str) -> dict | None:
    """A reply -> {"cmd": ..., "nums": [...], "stake": float|None, "pay": float|None}, or None if it isn't one. Pure."""
    t = (text or "").strip().lower()
    if t in ("undo", "help", "sync", "?"):
        return {"cmd": "help" if t == "?" else t}
    if t in ("picks", "pick", "list", "now", "p"):
        return {"cmd": "picks"}
    if t in ("fillers", "filler", "fill", "f"):
        return {"cmd": "fillers"}
    if t in ("more", "details", "detail", "full", "m"):
        return {"cmd": "more"}
    m = re.match(r"^(used|use|placed|place|u)\b(.*)$", t)
    if m:
        rest = m.group(2)
    elif re.fullmatch(r"[\d\s,+&$x.]+", t) and re.search(r"(?<![$x.\d])\d", t):
        rest = t  # bare numbers ("1 3") mean "used 1 3" (2026-12-13, Michael)
    else:
        return None
    stake = re.search(r"\$\s*(\d+(?:\.\d+)?)", rest)
    pay = re.search(r"\bx\s*(\d+(?:\.\d+)?)", rest)
    rest = re.sub(r"\$\s*\d+(?:\.\d+)?|\bx\s*\d+(?:\.\d+)?", " ", rest)
    nums = [int(x) for x in re.findall(r"\d+", rest)]
    if not nums:
        return {"cmd": "bad", "why": 'Which picks? e.g. "used 1 2"'}
    return {"cmd": "used", "nums": nums, "stake": float(stake.group(1)) if stake else None, "pay": float(pay.group(1)) if pay else None}


def _leg(p: dict) -> dict:
    return {"key": f"{p['event_id']}|{p['odd_id']}", "player": p["player"], "stat": p["stat"], "game": p["game"], "line": p["line"],
            "side": p["side"], "mult": p["mult"], "p": p["p_best"], "live": False, "start": p["start"]}


def build(cmd: dict, picks: list[dict], now: float) -> tuple[list[dict], str | None]:
    """The entries to save for a "used" reply against an alert's numbered picks, or an error. Pure."""
    if any(not 1 <= n <= len(picks) for n in cmd["nums"]):
        return [], f"That alert only had picks 1-{len(picks)}."
    chosen = [picks[n - 1] for n in dict.fromkeys(cmd["nums"])]
    stake = cmd["stake"] or al.UNIT
    singles = [p for p in chosen if p["app"] == "underdog"]
    std = [p for p in chosen if p["app"] != "underdog"]
    if any(p["start"] <= now for p in chosen):
        late = ", ".join(p["player"] for p in chosen if p["start"] <= now)
        return [], f"Already started: {late}. Not logged."
    out = []
    if std:
        if len(std) < 2:
            return [], f"Pick {picks.index(std[0]) + 1} is an entry pick - it needs at least one more entry pick (e.g. \"used 1 2\")."
        if len({p["event_id"] for p in std}) < len(std):
            return [], "Two of those entry picks are from the same game. Not logged - reply again if you really placed it that way."
        pay = cmd["pay"]
        if pay is None:
            pay = 1.0
            for p in std:
                pay *= p["mult"]
        out.append({"app": "underdog_std", "stake": stake, "payout": round(pay, 3), "legs": [_leg(p) for p in std]})
    elif cmd["pay"] is not None and len(singles) == 1:
        singles[0] = {**singles[0], "mult": cmd["pay"]}
    for p in singles:
        out.append({"app": "underdog", "stake": stake, "payout": round(p["mult"], 3), "legs": [_leg(p)]})
    return out, None


def describe(e: dict) -> str:
    names = " + ".join(f"{lg['player']} {lg['side'].title()} {lg['line']:g} {lg['stat']}" for lg in e["legs"])
    kind = "single" if e["app"] == "underdog" else f"{len(e['legs'])}-pick entry"
    return f"{kind} ${e['stake']:g} -> pays ${e['stake'] * e['payout']:.2f} ({e['payout']:g}x): {names}"


class Replies:
    def __init__(self):
        self.state = self._load()
        self.warned = False

    def _load(self) -> dict:
        try:
            with open(STATE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, STATE)

    def _reply(self, who: str, text: str) -> None:
        log.info("text reply to ...%s: %s", who[-4:], text.replace("\n", " | ")[:200])
        al._imessage(text, [who])

    def latest_alert(self, now: float) -> list[dict] | None:
        with bt._lock:
            r = al.conn().execute("SELECT ts, picks FROM pick_alert_msgs ORDER BY id DESC LIMIT 1").fetchone()
        if not r or now - r[0] > ALERT_MAX_AGE_S:
            return None
        return json.loads(r[1])

    def handle(self, who: str, text: str, now: float) -> None:
        cmd = parse(text)
        if cmd is None:
            return
        if digits(who) in {digits(x) for x in al.VIEW_TO + al.REPLY_TO} and digits(who) not in {digits(x) for x in al.IMESSAGE_TO}:
            # view-only recipient: never logs entries into Michael's record
            if cmd["cmd"] == "more":
                return self._reply(who, al.for_viewer(al.A.v["long"] or "No alert to show details for yet."))
            if cmd["cmd"] == "picks":
                return self._reply(who, al.A.fresh_view(now))
            if cmd["cmd"] == "fillers":
                return self._reply(who, al.A.fillers(now))
            return self._reply(who, VIEW_HELP)
        from . import entry
        if cmd["cmd"] == "help":
            return self._reply(who, HELP)
        if cmd["cmd"] == "bad":
            return self._reply(who, cmd["why"])
        if cmd["cmd"] == "more":
            return self._reply(who, al.details() or "No alert to show details for yet.")
        if cmd["cmd"] == "picks":
            return self._reply(who, al.A.fresh(now)[0])
        if cmd["cmd"] == "fillers":
            return self._reply(who, al.A.fillers(now))
        mine = self.state.setdefault("entries", [])
        if cmd["cmd"] == "undo":
            if not mine:
                return self._reply(who, "Nothing logged by text to undo.")
            last = mine.pop()
            entry.delete(last["id"])
            self._save()
            return self._reply(who, f"Removed: {last['what']}")
        if cmd["cmd"] == "sync":
            day = datetime.fromtimestamp(now).date()
            today = [e for e in mine if datetime.fromtimestamp(e["ts"]).date() == day]
            lines = [f"Logged by text today: {len(today)}"] + [f"- {e['what']}" for e in today]
            picks = self.latest_alert(now)
            if picks:
                lines += ["", "Latest alert:"] + [f"{i}. {p['player']} {p['side'].title()} {p['line']:g} {p['stat']}"
                                                  + (" (single)" if p["app"] == "underdog" else " (filler)" if p.get("partner") else "")
                                                  for i, p in enumerate(picks, 1)]
            return self._reply(who, "\n".join(lines))
        picks = self.latest_alert(now)
        if not picks:
            return self._reply(who, "No alert in the last 12 hours to log against.")
        ents, err = build(cmd, picks, now)
        if err:
            return self._reply(who, err)
        done = []
        for e in ents:
            i = entry.save(e)["id"]
            what = describe(e)
            mine.append({"id": i, "ts": now, "what": what})
            done.append(what)
        self._save()
        self._reply(who, "Logged " + "; ".join(done) + '. "undo" to remove, "picks" for what\'s left.')

    def poll(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        allowed = {digits(x) for x in al.IMESSAGE_TO + al.VIEW_TO + al.REPLY_TO}
        if not allowed:
            return 0
        try:
            c = sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True, timeout=5)
            last = self.state.get("rowid")
            if last is None:                      # first run: only texts from now on
                self.state["rowid"] = c.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0]
                self._save()
                c.close()
                return 0
            rows = c.execute("SELECT m.ROWID, m.text, m.attributedBody, h.id, m.date FROM message m JOIN handle h ON m.handle_id = h.ROWID "
                             "WHERE m.ROWID > ? AND m.is_from_me = 0 ORDER BY m.ROWID", (last,)).fetchall()
            c.close()
        except sqlite3.Error as e:
            if not self.warned:
                self.warned = True
                log.warning("text replies off: can't read Messages (%s) - give the Python app Full Disk Access "
                            "(System Settings -> Privacy & Security -> Full Disk Access)", e)
            return 0
        n = 0
        for rowid, text, blob, who, sent in rows:
            self.state["rowid"] = rowid
            if is_old(sent, now):
                # 2026-12-16: after the Mac slept, iCloud re-synced ~70 old texts (Dec 12-15) with NEW ROWIDs and the
                # reader replayed old replies ("1 2", "2 3"...) against the current alert - 6 fake entries. A reply is
                # only ever acted on when it was sent within the last MAX_REPLY_AGE_S.
                continue
            if digits(who) in allowed:
                t = body_text(text, blob)
                if t:
                    try:
                        self.handle(who, t, now)
                        n += 1
                    except Exception:                     # noqa: BLE001 - one bad reply must not stop the reader
                        log.exception("text reply failed: %r", t[:80])
        if rows:
            self._save()
        return n

    def loop(self) -> None:
        while True:
            try:
                self.poll()
            except Exception:                             # noqa: BLE001
                log.exception("text replies poll failed")
            time.sleep(POLL_S)

    def start(self) -> None:
        if os.getenv("TEXT_REPLIES", "1") != "0":
            threading.Thread(target=self.loop, daemon=True, name="text-replies").start()


R = Replies()
