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

Then open http://127.0.0.1:8765 in a browser. The page auto-refreshes
every 15s by re-fetching /api/data; a "Resolve now" button POSTs to
/api/resolve, which calls ev_bet_analysis.resolve_pending() (the same
network-dependent resolution step the CLI tool runs) - kept as an
explicit action, not automatic on every page load, since it makes real
calls to SportsGameOdds and shouldn't fire every 15s.
"""

from __future__ import annotations

import argparse
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import db, ev_bet_analysis

log = logging.getLogger("arb_bot.dashboard")

_STATIC_DIR = Path(__file__).parent / "dashboard_static"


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
        if self.path in ("/", "/index.html"):
            self._send_file("index.html", "text/html")
        elif self.path == "/api/data":
            try:
                self._send_json(ev_bet_analysis.api_data())
            except Exception as e:  # noqa: BLE001 - never let one bad row 500 the whole page
                log.exception("api_data() failed")
                self._send_json({"error": str(e)}, status=500)
        else:
            self.send_error(404)

    def do_POST(self):  # noqa: N802
        if self.path == "/api/resolve":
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
    server = ThreadingHTTPServer(("127.0.0.1", args.port), _Handler)
    print(f"Dashboard running at http://127.0.0.1:{args.port} (Ctrl+C to stop)")
    print("Real trading data - stays on this machine, nothing is uploaded anywhere.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
