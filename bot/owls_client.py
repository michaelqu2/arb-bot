"""Owls Insight API client (2026-11-29, Michael: "switch to owls").

Base https://api.owlsinsight.com, auth `Authorization: Bearer <OWLS_API_KEY>` (.env).
Read-only. Every response carries the plan's remaining requests
(x-ratelimit-remaining-month / -minute, reset time in x-ratelimit-reset-month);
`budget_ok()` uses them so the screener can't spend the month's allowance early:
it allows at most remaining / minutes-until-reset requests a minute (with a floor),
so the pace adapts to whatever plan the key is on.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime

import requests

log = logging.getLogger("arb_bot.owls_client")
BASE = "https://api.owlsinsight.com"
_ENV = os.path.join(os.path.dirname(__file__), "..", ".env")
_lock = threading.Lock()
_state = {"remaining_month": None, "remaining_minute": None, "reset_month": None, "recent": []}


def api_key() -> str | None:
    """The key from the environment, else re-read from .env (so a new key works without a restart)."""
    k = os.getenv("OWLS_API_KEY")
    if k:
        return k.strip()
    try:
        for line in open(_ENV):
            m = re.match(r"\s*OWLS_API_KEY\s*=\s*(.*?)\s*$", line)
            if m:
                return m.group(1).strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def _note_headers(h) -> None:
    def num(x):
        try:
            return int(x)
        except (TypeError, ValueError):
            return None
    _state["remaining_month"] = num(h.get("x-ratelimit-remaining-month")) if h.get("x-ratelimit-remaining-month") \
        not in (None, "unlimited") else (10 ** 9 if h.get("x-ratelimit-remaining-month") == "unlimited" else _state["remaining_month"])
    _state["remaining_minute"] = num(h.get("x-ratelimit-remaining-minute"))
    r = h.get("x-ratelimit-reset-month")
    if r and r != "unlimited":
        try:
            _state["reset_month"] = datetime.fromisoformat(r.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass


# OWLS_PACE=full (2026-12-02, Michael: "just use as many for now as needed for MVP, and when you
# need to switch tell me"): read as fast as the readers want (up to FULL_PER_MIN) instead of
# spreading the month's allowance evenly - until only OWLS_RESERVE requests are left, then fall
# back to spreading that reserve over the rest of the month (so nothing stops dead) and
# status()["switch_plan"] turns on (banner on the screener pages: time to move to Hall of Fame).
PACE = os.getenv("OWLS_PACE", "month").strip().lower()
FULL_PER_MIN = float(os.getenv("OWLS_FULL_PER_MIN", "380"))     # MVP allows 400 a minute
RESERVE = int(os.getenv("OWLS_RESERVE", "5000"))   # 20,000 until 2026-12-02 ("dont slow it down"): ~12 h of trickle left
WARN_DAYS = float(os.getenv("OWLS_WARN_DAYS", "1.5"))         # warn when the plan runs out sooner than this


def allowed_per_minute(now: float | None = None) -> float:
    """Requests a minute: full pace (OWLS_PACE=full, above the reserve), else what still lasts
    the month: remaining / minutes left (floor 2)."""
    now = time.time() if now is None else now
    rem, reset = _state["remaining_month"], _state["reset_month"]
    if rem is None or reset is None:
        return FULL_PER_MIN if PACE == "full" else 30.0   # unknown yet (first response not in)
    if PACE == "full" and rem > RESERVE:
        return FULL_PER_MIN
    mins = max(1.0, (reset - now) / 60)
    return float(max(2, int(rem / mins)))


def budget_ok(now: float | None = None) -> bool:
    now = time.time() if now is None else now
    with _lock:
        _state["recent"] = [t for t in _state["recent"] if now - t < 60]
        if (_state["remaining_minute"] is not None and _state["remaining_minute"] <= 1) or \
                len(_state["recent"]) >= allowed_per_minute(now):
            return False
        _state["recent"].append(now)
        return True


# --- one cache and one request budget for every process (2026-11-29) ------------------
# The tracker, ev_main and ev_live each read Owls. Responses are kept in data/owls_cache/
# (one file per path+params) and the budget state (recent request times, plan remaining)
# in data/owls_cache/state.json, both under one file lock - so the three processes share
# one copy of each response and one per-minute allowance instead of tripling the usage.
CACHE_DIR = os.getenv("OWLS_CACHE_DIR") or os.path.join(os.path.dirname(__file__), "..", "data", "owls_cache")


def _cache_file(path: str, params: dict) -> str:
    import hashlib
    key = path + "?" + "&".join(f"{k}={params[k]}" for k in sorted(params))
    return os.path.join(CACHE_DIR, hashlib.sha1(key.encode()).hexdigest()[:20] + ".json")


def _read_json(fn: str):
    import json
    try:
        with open(fn) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(fn: str, obj) -> None:
    import json
    tmp = f"{fn}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, fn)


class _SharedLock:
    """An exclusive lock across processes (fcntl on data/owls_cache/.lock) and threads."""
    def __enter__(self):
        import fcntl
        _lock.acquire()
        os.makedirs(CACHE_DIR, exist_ok=True)
        self.f = open(os.path.join(CACHE_DIR, ".lock"), "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        import fcntl
        try:
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()
        finally:
            _lock.release()


def _load_state() -> None:
    st = _read_json(os.path.join(CACHE_DIR, "state.json")) or {}
    for k in ("remaining_month", "remaining_minute", "reset_month"):
        if st.get(k) is not None:
            _state[k] = st[k]
    _state["recent"] = [t for t in st.get("recent") or [] if isinstance(t, (int, float))]


def _save_state() -> None:
    _write_json(os.path.join(CACHE_DIR, "state.json"),
                {k: _state[k] for k in ("remaining_month", "remaining_minute", "reset_month", "recent")})


LOW_SHARE = 0.6       # low-priority reads (extra books) stop at this share of the minute's allowance


def _budget_ok_locked(now: float, low: bool = False) -> bool:
    _state["recent"] = [t for t in _state["recent"] if now - t < 60]
    if (_state["remaining_minute"] is not None and _state["remaining_minute"] <= 1) or \
            len(_state["recent"]) >= allowed_per_minute(now) * (LOW_SHARE if low else 1.0):
        return False
    _state["recent"].append(now)
    return True


def get(path: str, timeout: float = 30, cache_s: float | None = None, low: bool = False, **params) -> dict:
    """GET one endpoint -> JSON. With `cache_s`, a copy saved by ANY process within that many
    seconds is returned instead of a new request, and when the shared budget is used up the
    last saved copy (any age) is returned rather than nothing. Raises on HTTP errors, a missing
    key, or a spent budget with nothing saved. low=True: an extra read that must leave room for the
    board and Pinnacle (allowed only while under LOW_SHARE of the minute's allowance)."""
    params = {k: v for k, v in params.items() if v is not None}
    fn = _cache_file(path, params)
    if cache_s:
        hit = _read_json(fn)
        if hit and time.time() - hit.get("ts", 0) < cache_s:
            return hit["body"]
    key = api_key()
    if not key:
        raise RuntimeError("OWLS_API_KEY not set in .env")
    with _SharedLock():
        now = time.time()
        if cache_s:                                  # another process may have just fetched it
            hit = _read_json(fn)
            if hit and now - hit.get("ts", 0) < cache_s:
                return hit["body"]
        _load_state()
        if not _budget_ok_locked(now, low):
            _save_state()
            hit = _read_json(fn) if cache_s else None
            if hit:
                log.info("Owls budget used up this minute - serving %s from %.0fs ago", path, now - hit.get("ts", 0))
                return hit["body"]
            raise RuntimeError("Owls request budget for this minute used up (pacing to last the month)")
        try:
            r = requests.get(BASE + path, headers={"Authorization": f"Bearer {key}", "Accept-Encoding": "gzip"},
                             params=params, timeout=timeout)
            _note_headers(r.headers)
        finally:
            _save_state()
        if r.status_code == 429:
            raise RuntimeError("Owls rate limit (429)")
        r.raise_for_status()
        body = r.json()
        if cache_s:
            _write_json(fn, {"ts": time.time(), "path": path, "params": params, "body": body})
        return body


def status() -> dict:
    """For the page: is the key set, and how much of the plan is left (shared state)."""
    try:
        with _SharedLock():
            _load_state()
    except OSError:
        pass
    now = time.time()
    rem, reset = _state["remaining_month"], _state["reset_month"]
    per_min = len([t for t in _state["recent"] if now - t < 60])
    days_left = rem / per_min / 1440 if rem is not None and per_min else None
    to_reset = (reset - now) / 86400 if reset else None
    unlimited = rem is not None and rem >= 10 ** 9
    switch = bool(not unlimited and rem is not None and (
        rem <= RESERVE or (days_left is not None and days_left < WARN_DAYS and
                           (to_reset is None or days_left < to_reset))))
    if switch and not _warned[0]:
        _warned[0] = True
        log.warning("Owls plan running low: %s requests left (~%s days at %d/min) - time to switch to Hall of Fame",
                    rem, f"{days_left:.1f}" if days_left is not None else "?", per_min)
        _notify("Owls plan running low", "Time to switch Owls to Hall of Fame - the bots are slowing down to make the rest last.")
    return {"key": bool(api_key()), "remaining_month": rem, "reset_month": reset,
            "allowed_per_minute": round(allowed_per_minute(), 1), "pace": PACE, "used_last_minute": per_min,
            "days_left": None if days_left is None else round(days_left, 2),
            "days_to_reset": None if to_reset is None else round(to_reset, 2), "switch_plan": switch}


_warned = [False]


def _notify(title: str, text: str) -> None:
    """A Mac notification (once per process), so the warning reaches Michael off the page too."""
    import subprocess
    import sys
    if sys.platform != "darwin" or os.getenv("PYTEST_CURRENT_TEST"):
        return
    try:
        subprocess.Popen(["osascript", "-e", f'display notification "{text}" with title "{title}" sound name "Glass"'])
    except OSError:
        pass
