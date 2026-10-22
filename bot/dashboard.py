"""
Local web dashboard for bot/ev_bet_analysis.py's data - Michael: "lets try
build a bets analysis tool that connects to a front end" (2026-09-22).

Runs entirely on this machine, stdlib only (no new dependency - matches
this project's deliberately minimal requirements.txt): a plain
http.server serving one JSON endpoint (bot/ev_bet_analysis.api_data(), the
SAME aggregation the CLI report already uses, so the dashboard can never
show a different number than `python -m bot.ev_bet_analysis`) plus the
static frontend file. Real trading data never leaves this machine - no
cloud service, no external hosting.

    python -m bot.dashboard [--port 8765]

Then open http://127.0.0.1:8765 in a browser. the "All bets" tab is the whole-
account bet tracker (bot/account_sync.py - every Kalshi and Polymarket US
trade, bot or hand-placed), re-synced in the background every
config.ACCOUNT_SYNC_INTERVAL_S. The page auto-refreshes
every 15s by re-fetching /api/data; a "Resolve now" button POSTs to
/api/resolve, which calls ev_bet_analysis.resolve_pending() (the same
network-dependent resolution step the CLI tool runs) - kept as an
explicit action, not automatic on every page load, since it makes real
calls to SportsGameOdds and shouldn't fire every 15s.
"""

from __future__ import annotations

import argparse
import json
import re
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import account_sync, config, db, ev_bet_analysis

log = logging.getLogger("arb_bot.dashboard")

_STATIC_DIR = Path(__file__).parent / "dashboard_static"

# One account sync at a time - the background loop and the "Sync now"
# button share this, so they can't hit the exchanges twice at once.
_SYNC_LOCK = threading.Lock()
_LAST_SYNC_RESULT: dict = {}


def _run_account_sync() -> dict:
    global _LAST_SYNC_RESULT
    with _SYNC_LOCK:
        _LAST_SYNC_RESULT = {"ts": time.time(), "result": account_sync.sync_all()}
        return _LAST_SYNC_RESULT


def _sync_loop(interval_s: float) -> None:
    while True:
        try:
            _run_account_sync()
        except Exception:  # noqa: BLE001 - keep the loop alive
            log.exception("background account sync failed")
        time.sleep(interval_s)


def _line_snapshot_loop() -> None:
    """Underdog closing lines: snapshot the board every few minutes while an
    open leg's game is about to start (bot/underdog_lines.py)."""
    from . import underdog_lines
    while True:
        try:
            with _SYNC_LOCK:
                underdog_lines.snapshot_if_due()
                from . import pinnacle_props
                pinnacle_props.snapshot_games_if_due()
        except Exception:  # noqa: BLE001 - keep the loop alive
            log.exception("underdog line snapshot failed")
        time.sleep(60)


def _account_filters(query: str) -> dict:
    q = {k: v[0] for k, v in parse_qs(query).items() if v and v[0]}
    days = q.get("days")
    dates = {d for d in (q.get("dates") or "").split(",") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)}
    return {"days": int(days) if days and days.isdigit() else None,
            "origin": q.get("origin"), "venue": q.get("venue"), "sport": q.get("sport"),
            "dates": dates or None, "bonus": q.get("bonus") == "1"}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003 - quiet by default, matches other bot/*.py tools
        log.debug(fmt, *args)

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - required name by BaseHTTPRequestHandler
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            self._send_file("index.html", "text/html")
        elif url.path in ("/accounts", "/accounts.html"):
            # The separate accounts page was folded into the main tracker.
            self.send_response(302)
            self.send_header("Location", "/")
            self.end_headers()
        elif url.path == "/api/accounts/bet":
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                detail = account_sync.bet_detail(q.get("venue", ""), q.get("market", ""))
                self._send_json(detail or {"error": "bet not found"}, status=200 if detail else 404)
            except Exception as e:  # noqa: BLE001
                log.exception("bet_detail() failed")
                self._send_json({"error": str(e)}, status=500)
        elif url.path == "/api/accounts":
            try:
                data = account_sync.api_data(**_account_filters(url.query))
                data["last_sync_result"] = _LAST_SYNC_RESULT
                self._send_json(data)
            except Exception as e:  # noqa: BLE001
                log.exception("account api_data() failed")
                self._send_json({"error": str(e)}, status=500)
        elif self.path == "/api/data":
            try:
                self._send_json(ev_bet_analysis.api_data())
            except Exception as e:  # noqa: BLE001 - never let one bad row 500 the whole page
                log.exception("api_data() failed")
                self._send_json({"error": str(e)}, status=500)
        else:
            self.send_error(404)

    def do_POST(self):  # noqa: N802
        if self.path == "/api/accounts/sync":
            try:
                self._send_json(_run_account_sync())
            except Exception as e:  # noqa: BLE001
                log.exception("account sync failed")
                self._send_json({"error": str(e)}, status=500)
        elif self.path == "/api/resolve":
            try:
                summary = ev_bet_analysis.resolve_pending()
                self._send_json(summary)
            except Exception as e:  # noqa: BLE001
                log.exception("resolve_pending() failed")
                self._send_json({"error": str(e)}, status=500)
        else:
            self.send_error(404)

    def _send_file(self, name, content_type):
        path = _STATIC_DIR / name
        try:
            body = path.read_bytes()
        except FileNotFoundError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    db.init_db()  # idempotent - same as every other bot/*.py entry point
    if config.ACCOUNT_SYNC_INTERVAL_S > 0:
        threading.Thread(target=_sync_loop, args=(config.ACCOUNT_SYNC_INTERVAL_S,),
                         daemon=True, name="account-sync").start()
        threading.Thread(target=_line_snapshot_loop, daemon=True, name="underdog-lines").start()
        print(f"Syncing Kalshi + Polymarket account history every "
              f"{config.ACCOUNT_SYNC_INTERVAL_S / 60:.0f} min (All bets tab)")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), _Handler)
    print(f"Dashboard running at http://127.0.0.1:{args.port} (Ctrl+C to stop)")
    print("Real trading data - stays on this machine, nothing is uploaded anywhere.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
