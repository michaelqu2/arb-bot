"""The +EV page only, for sharing over Tailscale (2026-12-13, Michael: "publish the +ev page so my friend can access it
too" -> chose Tailscale).

The tracker (bot/dashboard.py, 127.0.0.1:8765) also serves account balances, every bet placed, the simulation and
settings, so it is never shared directly. This tiny server (127.0.0.1:8766) passes through ONLY:
  GET /            -> redirect to /screener
  GET /screener    -> the +EV page
  GET /nav.js, /entry.js (the page's own scripts)
  GET /api/screener (with Michael's own logged bets removed)
Everything else is 404, and anything other than GET is refused - so nothing can be changed or logged through it.
`tailscale serve` publishes 127.0.0.1:8766 to the tailnet (HTTPS, tailnet + people the Mac is shared with only).

    python -m bot.share_proxy [--port 8766]
"""
from __future__ import annotations

import argparse
import json
import logging
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

log = logging.getLogger("arb_bot.share_proxy")
UPSTREAM = "http://127.0.0.1:8765"
PAGES = {"/screener", "/screener.html", "/nav.js", "/entry.js"}
PRIVATE_KEYS = ("logged",)          # Michael's own logged bets


def allowed(path: str) -> bool:
    """Which GET paths pass through. Pure."""
    return path in PAGES or path == "/api/screener"


def scrub(body: bytes) -> bytes:
    """/api/screener without the private parts. Pure."""
    d = json.loads(body)
    for k in PRIVATE_KEYS:
        if k in d:
            d[k] = []
    return json.dumps(d).encode()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):          # quiet
        pass

    def _deny(self, code=404):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Not available on the shared page.")

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        if u.path == "/":
            self.send_response(302)
            self.send_header("Location", "/screener")
            self.end_headers()
            return
        if not allowed(u.path):
            return self._deny()
        q = ("?demo=1" if u.path == "/api/screener" and u.query == "demo=1" else "")
        try:
            with urllib.request.urlopen(UPSTREAM + u.path + q, timeout=30) as r:
                body, ctype, code = r.read(), r.headers.get("Content-Type", "text/plain"), r.status
        except urllib.error.HTTPError as e:
            return self._deny(e.code)
        except (urllib.error.URLError, OSError):
            return self._deny(502)
        if u.path == "/api/screener":
            try:
                body = scrub(body)
            except ValueError:
                return self._deny(502)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        self._deny(403)

    do_PUT = do_DELETE = do_PATCH = do_POST


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8766)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), _Handler)
    log.info("shared +EV page on http://127.0.0.1:%d (publish with: tailscale serve --bg %d)", a.port, a.port)
    srv.serve_forever()


if __name__ == "__main__":
    main()
