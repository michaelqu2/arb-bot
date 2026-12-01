"""
Underdog sync for the account bet tracker - added 2026-10-13 (Michael:
"sync to underdog ... do it in the same way as pikkit").

Pikkit-style: bot/underdog_login.py has you log in once in a real Chrome
window and keeps the session in ~/.underdog/session.json. This module then
talks to the same private API the Underdog web app uses
(api.underdogfantasy.com), read-only:

    GET /v10/user/settled_entry_slips?page=N   (15 per page, meta.next)
    GET /v10/user/active_entry_slips

Each response bundles the slips plus every option/line/player/game they
reference. Underdog access tokens last 10 MINUTES; the login also hands out
a refresh token (rotated on every use), which this module trades for a new
access token through Underdog's own login server the same way the web app
does - so after one browser login, syncs keep working on their own until
Underdog ends the login. If that ever fails, it says so and you run
`python -m bot.underdog_login` again.

What an Underdog entry is (seen in Michael's account, 2026-10-13): a
Pick'em slip - usually 2 legs ("Higher 26.5 Kills on Maps 1+2") - with an
entry fee, a FIXED payout multiplier (2.5x / 3.5x - NOT the product of the
legs' odds, which multiply to ~3.6x) and a result won/lost/refunded. Many
are paid with bonus money (`used_bonus_funds`), tracked separately.

CLV for Pick'em: legs don't record the price at the moment you picked,
only each option's last price before it locked (e.g. -112). So the
closing-line measure is the slip's EXPECTED VALUE AT CLOSING ODDS:

    close_ev = multiplier * product(fair_prob of each leg) - 1

with fair_prob = (1 / decimal_price) / UD_OVERROUND - Underdog only returns
the side you picked, so its margin is estimated from its standard balanced
line (-112 both ways, overround 2/1.9 = 1.0526). Positive = the slip was
worth more than the fee at the final prices. That's an estimate and is
labelled as one everywhere it's shown.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time

import requests

from . import account_sync as acct, db, underdog_login as login

log = logging.getLogger("arb_bot.underdog_sync")

UNDERDOG = "underdog"
API = "https://api.underdogfantasy.com"
TOKEN_URL = "https://login.underdogsports.com/oauth/token"
UD_OVERROUND = 2 / 1.9
_DEFAULT_PARAMS = {"product": "fantasy"}

_SPORTS = {"NFL": "NFL", "CFB": "CFB", "NCAAF": "CFB", "MLB": "MLB", "NBA": "NBA", "WNBA": "WNBA",
           "NHL": "NHL", "CBB": "CBB", "NCAAB": "CBB", "TENNIS": "Tennis", "SOCCER": "Soccer",
           "FIFA": "Soccer", "MMA": "UFC", "UFC": "UFC", "PGA": "Golf", "GOLF": "Golf",
           "CS": "Esports", "LOL": "Esports", "VAL": "Esports", "DOTA": "Esports",
           "COD": "Esports", "R6": "Esports", "KBO": "KBO", "NPB": "NPB", "NASCAR": "NASCAR"}


NEED_LOGIN = "Underdog needs a login (it lasts 10 minutes) - double-click 'Sync Underdog.command' in the arb-bot folder"


class UnderdogAuthError(RuntimeError):
    """The saved Underdog login no longer works - log in again."""


# --- session ------------------------------------------------------------------

_refused: set = set()     # refresh tokens Underdog's login server has refused: never sent again


def _refresh(session: dict) -> dict:
    if not session.get("refresh_token") or not session.get("client_id"):
        raise UnderdogAuthError("no refresh token saved - run `python -m bot.underdog_login`")
    if session["refresh_token"] in _refused:
        raise UnderdogAuthError(NEED_LOGIN)
    r = requests.post(TOKEN_URL, timeout=30, json={
        "grant_type": "refresh_token", "client_id": session["client_id"],
        "refresh_token": session["refresh_token"]})
    if r.status_code != 200:
        # 2026-12-01: their login server is behind Cloudflare and refuses every script (a made-up token
        # gets the same block page), so a login lasts its 10 minutes. Not worked around; not retried.
        if r.status_code in (400, 401, 403):
            _refused.add(session["refresh_token"])
        raise UnderdogAuthError(f"{NEED_LOGIN} ({r.status_code})")
    tok = r.json()
    headers = dict(session.get("headers") or {})
    headers["authorization"] = f"Bearer {tok['access_token']}"
    extra = {"access_expires_ts": time.time() + float(tok.get("expires_in") or 600)}
    if tok.get("refresh_token"):  # rotated: the old one is now dead, save the new one first
        extra["refresh_token"] = tok["refresh_token"]
    login.save_session(headers, extra)
    return login.load_session()


class _RefreshLock:
    """Cross-process lock around a token refresh. Underdog's refresh token is
    single-use (rotated): two processes refreshing at once (the dashboard's
    background sync and a hand-run `python -m bot.account_sync`) would both
    spend the same token, which can get the whole login revoked. A lock file
    created with O_EXCL is atomic on Windows and POSIX; a stale one (a
    crashed process) is ignored after 60s."""

    def __init__(self, timeout: float = 30.0):
        self.path = str(login.HOME / "refresh.lock")
        self.timeout = timeout
        self.fd = None

    def __enter__(self):
        login.HOME.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.timeout
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > 60:
                        os.remove(self.path)
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise UnderdogAuthError("another process is renewing the Underdog login - try again")
                time.sleep(0.2)

    def __exit__(self, *exc):
        os.close(self.fd)
        try:
            os.remove(self.path)
        except OSError:
            pass


def _session() -> dict:
    s = login.load_session()
    if not s or not (s.get("headers") or {}).get("authorization"):
        raise UnderdogAuthError("not logged in - run `python -m bot.underdog_login`")
    if time.time() > (s.get("access_expires_ts") or 0) - 60:
        with _RefreshLock():
            s = login.load_session()  # another process may have just renewed it
            if time.time() > (s.get("access_expires_ts") or 0) - 60:
                s = _refresh(s)
    return s


def _get(path: str, params: dict, session: dict) -> dict:
    headers = {**session["headers"], "User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    r = requests.get(API + path, params=params, headers=headers, timeout=30)
    if r.status_code == 401:
        raise UnderdogAuthError("Underdog session rejected (401)")
    r.raise_for_status()
    return r.json()


# --- normalizing ----------------------------------------------------------------

def _index(data: dict) -> dict:
    keys = ("over_under_options", "over_under_lines", "over_unders", "appearances",
            "players", "games", "solo_games", "teams")
    return {k: {x["id"]: x for x in data.get(k) or []} for k in keys}


def _leg(sel: dict, ix: dict) -> dict:
    opt = ix["over_under_options"].get(sel.get("option_id")) or {}
    line = ix["over_under_lines"].get(opt.get("over_under_line_id")) or {}
    ou = ix["over_unders"].get(line.get("over_under_id")) or {}
    app_id = (ou.get("appearance_stat") or {}).get("appearance_id")
    app = ix["appearances"].get(app_id) or {}
    player = ix["players"].get(app.get("player_id")) or {}
    game = ix["games"].get(app.get("match_id")) or ix["solo_games"].get(app.get("match_id")) or {}
    sport_id = (game.get("sport_id") or player.get("sport_id") or "").upper()
    try:
        dec = float(opt["decimal_price"]) if opt.get("decimal_price") else None
    except (TypeError, ValueError):
        dec = None
    head = (opt.get("selection_header") or "").strip()
    sub = (opt.get("selection_subheader") or "").strip()
    return {
        "label": f"{head} {sub}".strip() or ou.get("title") or "?",
        "sport": _SPORTS.get(sport_id, sport_id.title() or "Other"),
        "game": game.get("title") or game.get("full_title"),
        "scheduled_ts": acct._iso_ts(game.get("scheduled_at")),
        "decimal_price": dec, "american_price": opt.get("american_price"),
        "line_type": line.get("line_type"), "stat_value": line.get("stat_value"),
        "result": sel.get("result"), "actual": sel.get("actual_stat_value"),
        "category": ou.get("category"),
        # What bot/underdog_clv.py needs to find the same prop on Kalshi.
        "player": " ".join(x for x in (player.get("first_name"), player.get("last_name")) if x).strip(),
        "sport_id": sport_id, "stat": (ou.get("appearance_stat") or {}).get("stat"),
        "choice": opt.get("choice"),  # 'higher' | 'lower'
        "line": _float(line.get("stat_value")),
        # Underdog closes a line instance whenever its odds change and the
        # pick keeps the OLD one - so decimal_price above is the price at
        # pick time. over_under_id ties the pick to the board's current line
        # for the same player/stat (bot/underdog_lines.py snapshots it).
        "ou_id": line.get("over_under_id"), "line_id": line.get("id"),
    }


def _float(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def normalize_slip(slip: dict, ix: dict, state: str) -> dict:
    legs = [_leg(sel, ix) for g in slip.get("selection_groups") or [] for sel in g.get("selections") or []]
    result = slip.get("display_result") or None
    return {
        "entry_id": slip["id"], "created_ts": acct._iso_ts(slip.get("created_at")) or 0.0,
        "settled_ts": acct._iso_ts(slip.get("payout_at")) if state == "settled" else None,
        "state": state, "fee": float(slip.get("fee") or 0), "payout": float(slip.get("payout") or 0),
        "result": result, "multiplier": float(slip.get("initial_max_payout_multiplier") or 0) or None,
        "bonus": 1 if slip.get("used_bonus_funds") else 0, "slip_type": slip.get("type"),
        "title": slip.get("subtitle"), "legs_json": json.dumps(legs),
    }


# Michael (2026-10-13): "bonus pick treat it as regular x2.5 -> x3.5". Bonus-
# funded entries pay a reduced 2.5x where a regular 2-pick pays 3.5x; for
# judging the PICKS (EV / break-even / CLV), they're valued as regular 3.5x
# entries. Real P&L is never changed.
BONUS_AS_REGULAR = {2.5: 3.5}


def effective_multiplier(multiplier: float | None, bonus) -> float | None:
    if multiplier and bonus:
        return BONUS_AS_REGULAR.get(multiplier, multiplier)
    return multiplier


def close_ev(multiplier: float | None, legs: list[dict]) -> float | None:
    """Slip EV per $1 of fee at the legs' closing odds (see module docstring)."""
    if not multiplier or not legs or any(not leg.get("decimal_price") for leg in legs):
        return None
    p = math.prod((1 / leg["decimal_price"]) / UD_OVERROUND for leg in legs)
    return multiplier * p - 1


# --- sync ----------------------------------------------------------------------

def sync_underdog(max_pages: int = 40) -> dict:
    session = _session()
    params = {**_DEFAULT_PARAMS, **(session.get("params") or {})}
    rows = []
    page = 1
    while page and page <= max_pages:
        data = _get("/v10/user/settled_entry_slips", {**params, "page": page}, session)
        ix = _index(data.get("data") or {})
        rows += [normalize_slip(s, ix, "settled") for s in (data.get("data") or {}).get("entry_slips") or []]
        page = (data.get("meta") or {}).get("next")
        time.sleep(0.3)
    data = _get("/v10/user/active_entry_slips", params, session)
    ix = _index(data.get("data") or {})
    active = [normalize_slip(s, ix, "active") for s in (data.get("data") or {}).get("entry_slips") or []]
    # An entry we stored as open that's now in NEITHER list was cancelled or
    # edited before lock (editing creates a new entry id) - it's no longer a
    # bet, so it must stop counting as open money at risk.
    seen = {r["entry_id"] for r in rows + active}
    # Only when every settled page was read: after a gap without a login, an entry that settled on a
    # later page is in neither list of a one-page sync.
    gone = [] if page else [e for e in db.list_ud_entries() if e["state"] == "active" and e["entry_id"] not in seen]
    for e in gone:
        e["state"] = "cancelled"
    db.upsert_ud_entries(rows + active + gone)
    db.record_acct_sync(UNDERDOG, None, f"{len(rows)} settled, {len(active)} active")
    return {"settled": len(rows), "active": len(active), "cancelled": len(gone)}


# --- ledger rows ------------------------------------------------------------------

# Michael's $1 entries (2026-10-12) took BOTH sides of the same props to test
# the sync - half their legs lose to the line by construction. Real money, so
# they stay in P&L, but they're left out of every CLV figure (Michael,
# 2026-10-15: yes, leave them out).
TEST_ENTRY_MAX_FEE = 1.0


def is_test_entry(fee) -> bool:
    return fee is not None and fee <= TEST_ENTRY_MAX_FEE


def ledger_rows(entries: list[dict]) -> list[dict]:
    """Underdog entries in the same row shape account_sync.build_ledger makes,
    so every report/table/filter treats them like any other bet."""
    out = []
    for e in entries:
        if e["state"] == "cancelled":
            continue
        legs = json.loads(e["legs_json"] or "[]")
        sports = {leg["sport"] for leg in legs}
        settled = e["state"] == "settled"
        pnl = e["payout"] - e["fee"] if settled else None
        eff = effective_multiplier(e["multiplier"], e["bonus"])
        ev = close_ev(eff, legs)
        result = None
        if settled:
            result = ("push" if e["result"] == "refunded" or abs(pnl) < 0.005
                      else "win" if pnl > 0 else "loss")
        label = " + ".join(leg["label"] for leg in legs) or e.get("title") or "Underdog entry"
        out.append({
            "venue": UNDERDOG, "market": e["entry_id"], "event": None,
            "label": f"{e['multiplier'] or '?'}x · {label}", "sport": sports.pop() if len(sports) == 1 else "Mixed",
            "type": "pick'em", "origin": "manual", "status": "settled" if settled else "open",
            "first_ts": e["created_ts"], "close_ts": e["settled_ts"] if settled else None,
            "n_fills": len(legs), "side": None, "qty": 1.0, "avg_price": None, "single_side": False,
            "cost": e["fee"], "test_entry": is_test_entry(e["fee"]), "proceeds": 0.0, "payout": e["payout"] if settled else 0.0,
            "fees": 0.0, "pnl": pnl, "open_qty": 0.0 if settled else 1.0,
            "at_risk": 0.0 if settled else e["fee"], "result": result,
            "funding": "bonus" if e["bonus"] else "cash", "legs": legs,
            "multiplier": e["multiplier"], "eff_multiplier": eff, "close_ev": ev,
            "close_ev_dollars": None if ev is None else ev * e["fee"],
        })
    return out


def ev_summary(rows: list[dict]) -> dict:
    have = [r for r in rows if r.get("venue") == UNDERDOG and r.get("close_ev") is not None]
    fee = sum(r["cost"] for r in have)
    legs = [leg for r in rows if r.get("venue") == UNDERDOG for leg in r.get("legs") or []]
    graded = [leg for leg in legs if leg.get("result") in ("won", "lost")]
    done = [r for r in have if r["status"] != "open"]
    return {
        "entries": len(have),
        "avg_close_ev": sum(r["close_ev"] * r["cost"] for r in have) / fee if fee else None,
        "close_ev_dollars": sum(r["close_ev_dollars"] for r in have),
        "actual_pnl": sum(r["pnl"] for r in done),
        "finished_close_ev_dollars": sum(r["close_ev_dollars"] for r in done),
        "legs": len(graded), "legs_won": sum(leg["result"] == "won" for leg in graded),
        "leg_win_rate": (sum(leg["result"] == "won" for leg in graded) / len(graded)) if graded else None,
        # An n-leg slip paying M breaks even when each leg wins (1/M)^(1/n) of the time.
        "breakeven": [{"legs": n, "multiplier": m, "per_leg": round((1 / m) ** (1 / n), 3)}
                      for n, m in sorted({(len(r["legs"]), r["eff_multiplier"]) for r in have
                                          if r["eff_multiplier"] and r["legs"]})],
    }


def leg_rows(rows: list[dict]) -> list[dict]:
    """Every leg of every Underdog entry, flattened, with how far the result
    landed from the line in the picked direction (positive = cleared it)."""
    out = []
    for r in rows:
        if r.get("venue") != UNDERDOG:
            continue
        for i, leg in enumerate(r.get("legs") or []):
            margin = None
            try:
                actual, line = float(leg.get("actual")), leg.get("line")
                if line is not None and leg.get("choice") in ("higher", "lower"):
                    margin = actual - line if leg["choice"] == "higher" else line - actual
            except (TypeError, ValueError):
                pass
            out.append({**{k: leg.get(k) for k in (
                "label", "sport", "stat", "choice", "line", "actual", "result", "american_price", "ud_p",
                "market_p", "market_method", "market_status", "leg_clv", "scheduled_ts", "game", "player",
                "clv", "clv_source", "clv_so_far", "p_pick_best", "p_close_best", "line_move", "close_line",
                "ud_status", "close_min_before", "p_your", "p_close_underdog", "clv_kalshi", "clv_underdog",
                "beat", "beat_basis", "close_final", "p_close_pinnacle", "clv_pinnacle", "pin_status",
                "pin_line", "pin_line_diff", "pin_final")},
                "test_entry": r.get("test_entry", False),
                "margin": margin, "entry_id": r["market"], "entry_result": r["result"],
                "entry_status": r["status"], "multiplier": r.get("multiplier"), "funding": r.get("funding")})
    out.sort(key=lambda x: x.get("scheduled_ts") or 0, reverse=True)
    return out


def leg_groups(legs: list[dict], key) -> list[dict]:
    groups = {}
    for leg in legs:
        if leg.get("result") in ("won", "lost"):
            groups.setdefault(key(leg), []).append(leg)
    out = []
    for g, xs in groups.items():
        won = sum(x["result"] == "won" for x in xs)
        margins = sorted(x["margin"] for x in xs if x["margin"] is not None)
        out.append({"group": g, "legs": len(xs), "won": won, "lost": len(xs) - won,
                    "win_rate": won / len(xs),
                    "median_margin": margins[len(margins) // 2] if margins else None})
    out.sort(key=lambda o: o["legs"], reverse=True)
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    db.init_db()
    try:
        out = sync_underdog()
        print(f"  Synced: {out['active']} open entries, {out['settled']} settled.")
    except UnderdogAuthError as e:
        print(f"  Not synced: {e}")
        raise SystemExit(1)
