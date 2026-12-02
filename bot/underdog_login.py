"""
Underdog login, Pikkit-style - added 2026-10-13 (Michael: "lets do 1. just
do it in the same way as pikkit").

Underdog has no public API and no bet-history export. Like Pikkit, this
opens a real browser window (your installed Chrome, driven by Playwright)
on Underdog's own login page; YOU log in there - your password never
passes through this code. While you click around, it captures:

  - the session token the Underdog web app sends with its API calls
    (Authorization header plus any client headers it needs), saved to
    ~/.underdog/session.json for bot/underdog_sync.py to reuse, and
  - a sample of every Underdog API response (~/.underdog/capture-*.jsonl),
    used once to learn where bet history lives. Contains your account
    data - it stays in your user folder and is never committed.

The browser profile is kept (~/.underdog/chrome-profile), so later logins
are usually one click, and `--refresh` re-captures a fresh token without
you doing anything as long as Underdog still considers you logged in.

    python -m bot.underdog_login            # log in, browse your bets, close the window
    python -m bot.underdog_login --refresh  # silently grab a fresh token

Why a real window: app.underdogsports.com sits behind Cloudflare's bot
check (a script gets "Attention Required"), and Underdog's login may ask
for 2FA - both need a person. api.underdogfantasy.com itself answers plain
scripts once they carry the token (verified: 401 JSON without one).
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import base64

HOME = Path.home() / ".underdog"
SESSION_FILE = HOME / "session.json"
PROFILE_DIR = HOME / "chrome-profile"
APP_URL = "https://app.underdogsports.com/"
# Headers worth replaying from a script. Cookies and browser-only headers are
# left out on purpose.
_KEEP_HEADERS = {"authorization", "client-device-id", "client-request-id", "client-type",
                 "client-version", "user-location-token", "accept-language", "x-device-id"}
_MAX_BODY = 60_000


def _is_api(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return "underdog" in host and host not in ("app.underdogsports.com", "www.underdogsports.com") \
        and not url.endswith((".js", ".css", ".png", ".svg", ".woff2", ".jpg", ".webp"))


def save_session(headers: dict | None = None, extra: dict | None = None) -> None:
    """Merge into ~/.underdog/session.json (keeps fields not passed)."""
    HOME.mkdir(parents=True, exist_ok=True)
    data = load_session() or {}
    if headers is not None:
        data["headers"] = headers
        data["captured_ts"] = time.time()
    data.update(extra or {})
    SESSION_FILE.write_text(json.dumps(data, indent=2))
    try:
        SESSION_FILE.chmod(0o600)
    except OSError:
        pass


def jwt_claim(token: str | None, claim: str):
    """Read one claim from a JWT's payload (no verification - only used to
    learn the login's client id, which the token itself states)."""
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get(claim)
    except Exception:  # noqa: BLE001
        return None


def load_session() -> dict | None:
    try:
        return json.loads(SESSION_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def capture(refresh: bool = False, minutes: float = 20.0) -> bool:
    """Open Underdog, record the token + API traffic until the window is
    closed (or `minutes` pass). Returns True if a token was captured."""
    from playwright.sync_api import sync_playwright

    HOME.mkdir(parents=True, exist_ok=True)
    log_path = HOME / f"capture-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    state = {"headers": None, "calls": 0, "refresh": False}

    with sync_playwright() as p, open(log_path, "w", encoding="utf-8") as log:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR), channel="chrome", headless=refresh,
            viewport=None if not refresh else {"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"])

        def on_request(req):
            if not _is_api(req.url):
                return
            hdrs = {k.lower(): v for k, v in req.headers.items()}
            if hdrs.get("authorization"):
                kept = {k: v for k, v in hdrs.items() if k in _KEEP_HEADERS}
                if kept != state["headers"]:
                    first = state["headers"] is None
                    state["headers"] = kept
                    save_session(kept, {"api_host": urlparse(req.url).hostname,
                                         "access_expires_ts": time.time() + 600})
                    if first:
                        print("  Got your Underdog session - now open your Predictions/"
                              "bets history (open AND settled), then close the window.")

        def on_response(resp):
            if not _is_api(resp.url):
                return
            state["calls"] += 1
            if "/oauth/token" in resp.url and resp.status == 200:
                # Underdog's access tokens last 10 minutes; the refresh token
                # (rotated on every use) lets bot/underdog_sync.py renew it.
                try:
                    tok = resp.json()
                    if tok.get("refresh_token"):
                        save_session(extra={"refresh_token": tok["refresh_token"],
                                            "access_expires_ts": time.time() + float(tok.get("expires_in") or 600),
                                            "client_id": jwt_claim(tok.get("access_token"), "azp")})
                        state["refresh"] = True
                except Exception:  # noqa: BLE001
                    pass
            if "product_experience_id" in resp.url:     # the account's state: which board Underdog shows it
                q = parse_qs(urlparse(resp.url).query)
                params = {k: v[0] for k, v in q.items()
                          if k in ("product", "product_experience_id", "state_config_id")}
                if params:
                    save_session(extra={"params": params})
            body = None
            try:
                if "json" in (resp.headers.get("content-type") or ""):
                    body = resp.text()[:_MAX_BODY]
            except Exception:  # noqa: BLE001 - some bodies can't be read (redirects etc.)
                pass
            log.write(json.dumps({"ts": time.time(), "method": resp.request.method,
                                  "url": resp.url, "status": resp.status, "body": body}) + "\n")
            log.flush()

        ctx.on("request", on_request)
        ctx.on("response", on_response)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(APP_URL)
        if refresh:
            deadline = time.time() + 45
            while state["headers"] is None and time.time() < deadline:
                page.wait_for_timeout(1000)
        else:
            print("A Chrome window opened on Underdog. Log in there (this code never sees "
                  "your password).")
            deadline = time.time() + minutes * 60
            try:
                while time.time() < deadline and ctx.pages:
                    ctx.pages[0].wait_for_timeout(1000)
                    # Close as soon as the login is complete (token + refresh
                    # token; bet-history params fall back to underdog_sync's
                    # defaults, which work). Found 2026-11-26: a window
                    # left open keeps renewing the single-use refresh token
                    # itself, and a sync running at the same time spent the
                    # same token -> Underdog revoked the whole login.
                    if state["headers"] and state["refresh"]:
                        ctx.pages[0].wait_for_timeout(3000)   # let the last writes land
                        print("  Login saved - closing the window.")
                        break
            except Exception:  # noqa: BLE001 - the user closed the window
                pass
        try:
            ctx.close()
        except Exception:  # noqa: BLE001
            pass

    print(f"  API calls recorded: {state['calls']} -> {log_path}")
    if state["headers"]:
        print(f"  Session saved to {SESSION_FILE}"
              + ("" if state["refresh"] else " (no refresh token seen - sync will need --refresh)"))
        return True
    print("  No logged-in API call seen - not logged in yet (run without --refresh).")
    return False


def _main() -> None:
    ap = argparse.ArgumentParser(description="Log in to Underdog like Pikkit does.")
    ap.add_argument("--refresh", action="store_true",
                    help="grab a fresh token silently using the saved browser login")
    ap.add_argument("--minutes", type=float, default=20.0)
    args = ap.parse_args()
    ok = capture(refresh=args.refresh, minutes=args.minutes)
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    _main()
