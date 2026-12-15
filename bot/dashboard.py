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


# What the Underdog dashboard shows as "capture health": when the snapshot
# loop last ran, and its last result / error.
_HEARTBEAT: dict = {}
# Its own lock, NOT _SYNC_LOCK: the full account sync can run for minutes
# (CLV backfill), and a kickoff-line snapshot must never wait behind it.
# Underdog's token refresh has its own cross-process file lock.
_UD_LOCK = threading.Lock()
UD_ACTIVE_SYNC_S = 120     # new Underdog entries picked up within ~2 min


def _line_snapshot_loop() -> None:
    """Underdog closing lines: snapshot the board while an open leg's game is
    about to start (bot/underdog_lines.py). Also re-reads Underdog's newest
    entries every UD_ACTIVE_SYNC_S, so an entry placed shortly before its
    game is seen in time to record its kickoff line (the full account sync
    only runs every 15 min)."""
    from . import pinnacle_props, underdog_lines, underdog_sync
    last_ud_sync = 0.0
    while True:
        _HEARTBEAT["loop_ts"] = time.time()
        try:
            with _UD_LOCK:
                if time.time() - last_ud_sync >= UD_ACTIVE_SYNC_S:
                    last_ud_sync = time.time()
                    try:
                        _HEARTBEAT["ud_quick_sync"] = underdog_sync.sync_underdog(max_pages=1)
                        _HEARTBEAT["ud_quick_sync_ts"] = time.time()
                        _HEARTBEAT.pop("ud_login", None)
                    except underdog_sync.UnderdogAuthError as e:     # no login: lines of known entries are still recorded
                        if not _HEARTBEAT.get("ud_login"):
                            log.warning("%s", e)
                        _HEARTBEAT["ud_login"] = str(e)
                    # proof log: every new entry recorded within ~2 min
                    from . import underdog_dashboard, underdog_proof
                    underdog_proof.record(underdog_dashboard.TRACK_START)
                try:          # its own guard: a failed Underdog snapshot never skips the Pinnacle game snapshots below
                    snap = underdog_lines.snapshot_if_due()
                    if snap is not None:
                        _HEARTBEAT.update({"snapshot_ts": time.time(), "snapshot": snap})
                except Exception as e:  # noqa: BLE001
                    _HEARTBEAT.update({"error": str(e)[:300], "error_ts": time.time()})
                    log.warning("underdog line snapshot failed: %s", str(e)[:200])
                pinnacle_props.snapshot_games_if_due()
            _HEARTBEAT.pop("error", None)
        except Exception as e:  # noqa: BLE001 - keep the loop alive
            _HEARTBEAT.update({"error": str(e)[:300], "error_ts": time.time()})
            log.exception("underdog line snapshot failed")
        time.sleep(30)


def _account_filters(query: str) -> dict:
    q = {k: v[0] for k, v in parse_qs(query).items() if v and v[0]}
    days = q.get("days")
    dates = {d for d in (q.get("dates") or "").split(",") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)}
    return {"days": int(days) if days and days.isdigit() else None,
            "origin": q.get("origin"), "venue": q.get("venue"), "sport": q.get("sport"),
            "dates": dates or None, "bonus": q.get("bonus") == "1",
            "since": float(q["since"]) if re.fullmatch(r"\d+(\.\d+)?", q.get("since") or "") else None}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003 - quiet by default, matches other bot/*.py tools
        log.debug(fmt, *args)

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, default=str).encode("utf-8")
        gz = len(body) > 20000 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz:   # the simulation payload is tens of MB as plain JSON (2026-11-28)
            import gzip
            body = gzip.compress(body, 5)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - required name by BaseHTTPRequestHandler
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            self._send_file("index.html", "text/html")
        elif url.path in ("/screener", "/screener.html", "/arbs", "/pickem"):   # +EV, arbitrage, pick'em (same file)
            self._send_file("screener.html", "text/html")
        elif url.path in ("/game", "/game.html"):
            self._send_file("game.html", "text/html")
        elif url.path == "/api/game":
            from .ev_screener import SCREENER
            q = parse_qs(url.query)
            g = lambda k, d: (q.get(k) or [d])[0]  # noqa: E731
            try:
                self._send_json(SCREENER.game_api(g("q", ""), g("event", ""), float(g("bankroll", "1000")),
                                                  float(g("kelly", "0.25")), float(g("max", "50"))))
            except Exception as e:  # noqa: BLE001
                log.exception("game api failed")
                self._send_json({"error": str(e)}, status=500)
        elif url.path in ("/sim", "/sim.html"):
            self._send_file("test.html", "text/html")
        elif url.path == "/sim/archive":                 # every run before 2026-12-01, as one table
            self._send_file("archive.html", "text/html")
        elif url.path == "/sim/run":                     # one old run in full (the old simulation page, read-only)
            self._send_file("sim.html", "text/html")
        elif url.path == "/nav.js":
            self._send_file("nav.js", "application/javascript")
        elif url.path == "/status":
            self._send_file("status.html", "text/html")
        elif url.path == "/questions":
            self._send_file("questions.html", "text/html")
        elif url.path == "/api/questions":
            try:
                from . import open_questions
                q = parse_qs(url.query)
                g = lambda k: (q.get(k) or [""])[0]  # noqa: E731
                self._send_json(open_questions.api(float(g("days")) if g("days") else None, g("league") or None, g("ud") or None))
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path in ("/pickem/results", "/pkresults.html"):
            self._send_file("pkresults.html", "text/html")
        elif url.path == "/api/pickem/results":
            try:
                from . import pick_results
                self._send_json(pick_results.cached())
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path == "/api/pickem/categories":
            try:
                from . import pick_categories
                self._send_json(pick_categories.cached())
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path == "/api/pickem/accuracy":
            try:
                from . import pick_accuracy
                self._send_json(pick_accuracy.cached())
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path == "/api/status":
            try:
                from . import board_health
                from .ev_screener import SCREENER
                self._send_json(board_health.api(SCREENER.state))
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path == "/api/archive":
            try:
                from . import sim_archive
                self._send_json(sim_archive.api())
            except Exception as e:  # noqa: BLE001
                log.exception("archive")
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path == "/entry.js":
            self._send_file("entry.js", "application/javascript")
        elif url.path.startswith("/api/entry/"):
            try:
                from . import entry
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                what = url.path.rsplit("/", 1)[-1]
                if what == "lookup":
                    self._send_json({"props": entry.lookup(q.get("q", ""), q.get("live") == "1")})
                elif what == "live":
                    self._send_json(entry.live_board())
                elif what == "auto":
                    self._send_json(entry.auto(q.get("app", "underdog"), max(2, min(6, int(q.get("n", 2))))))
                elif what == "placed":
                    self._send_json(entry.placed())
                else:
                    self._send_json({"error": "unknown"}, 404)
            except Exception as e:  # noqa: BLE001
                log.exception("entry api")
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path in ("/pickem/alerts", "/alerts.html"):
            self._send_file("alerts.html", "text/html")
        elif url.path == "/api/pickem/alerts":
            try:
                from . import pick_alert
                self._send_json(pick_alert.report_data())
            except Exception as e:  # noqa: BLE001
                log.exception("alerts")
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path == "/api/pickem/ready":
            try:
                from . import pick_test
                self._send_json(pick_test.ready())
            except Exception as e:  # noqa: BLE001
                log.exception("ready")
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path == "/api/test":
            try:
                from . import bet_test
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                if q.get("phase") == "pickem":
                    from . import pick_test
                    self._send_json((pick_test.pick_detail(int(q["bet"])) or {"error": "no such pick"}) if q.get("bet") else
                                    pick_test.api(int(q.get("run") or 0) or None, q.get("by", ""), q.get("strategy", "all")))
                elif q.get("bet"):
                    self._send_json(bet_test.bet(int(q["bet"])) or {"error": "no such bet"})
                else:
                    self._send_json(bet_test.api(int(q.get("run") or 0) or None, q.get("phase", "pregame"), q.get("by", ""), q.get("strategy", "all")))
            except Exception as e:  # noqa: BLE001
                log.exception("bet test api")
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path in ("/moves", "/moves.html"):
            self._send_file("moves.html", "text/html")
        elif url.path == "/api/moves":
            try:
                from . import move_lab
                self._send_json(move_lab.api())
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path in ("/predicts", "/predicts.html"):
            self._send_file("predicts.html", "text/html")
        elif url.path == "/api/sim/placement":
            try:
                from . import sim_placement
                self._send_json({"groups": sim_placement.stats(int(parse_qs(url.query).get("run", ["0"])[0]))})
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)[:200]}, 500)
        elif url.path == "/api/screener/fair":
            from .ev_screener import SCREENER
            try:
                q = parse_qs(url.query)
                self._send_json(SCREENER.fair_api((q.get("q") or [""])[0], (q.get("league") or [""])[0],
                                                  int((q.get("limit") or ["400"])[0]), demo=q.get("demo") == ["1"]))
            except Exception as e:  # noqa: BLE001
                log.exception("fair-line api failed")
                self._send_json({"error": str(e)}, status=500)
        elif url.path == "/api/sim/bet":
            from . import screener_sim
            try:
                r = screener_sim.bet_detail(int((parse_qs(url.query).get("id") or ["0"])[0]))
                self._send_json(r if r else {"error": "not found"}, status=200 if r else 404)
            except Exception as e:  # noqa: BLE001
                log.exception("sim bet api failed")
                self._send_json({"error": str(e)}, status=500)
        elif url.path == "/api/sim":
            from . import screener_sim
            try:
                q = parse_qs(url.query)
                dates = [d for d in ((q.get("dates") or [""])[0]).split(",") if d]
                self._send_json(screener_sim.api_data(float((q.get("days") or ["30"])[0]), dates=dates,
                                                      tz_offset_min=int(float((q.get("tz") or ["0"])[0])),
                                                      run=int((q.get("run") or ["0"])[0]) or None))
            except Exception as e:  # noqa: BLE001
                log.exception("sim api failed")
                self._send_json({"error": str(e)}, status=500)
        elif url.path == "/api/ev/lines":
            from . import ev_line_tracker
            try:
                q = parse_qs(url.query)
                self._send_json(ev_line_tracker.api_data(float((q.get("days") or ["14"])[0])))
            except Exception as e:  # noqa: BLE001
                log.exception("line tracker api failed")
                self._send_json({"error": str(e)}, status=500)
        elif url.path == "/api/screener":
            from .ev_screener import SCREENER
            try:
                self._send_json(SCREENER.api(demo=parse_qs(url.query).get("demo") == ["1"]))
            except Exception as e:  # noqa: BLE001
                log.exception("screener api failed")
                self._send_json({"error": str(e)}, status=500)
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
        elif url.path in ("/api/underdog/entries.csv", "/api/underdog/proof.json"):
            try:
                from . import underdog_dashboard
                csv_text, proof = underdog_dashboard.export_data()
                stamp = time.strftime("%Y%m%d")
                if url.path.endswith(".csv"):
                    body, ctype, name = csv_text.encode("utf-8"), "text/csv", f"underdog-record-{stamp}.csv"
                else:
                    body, ctype, name = json.dumps(proof, indent=2).encode("utf-8"), "application/json", f"underdog-proof-{stamp}.json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:  # noqa: BLE001
                log.exception("underdog export failed")
                self._send_json({"error": str(e)}, status=500)
        elif url.path == "/api/underdog":
            try:
                from . import underdog_dashboard
                self._send_json(underdog_dashboard.api_data(dict(_HEARTBEAT)))
            except Exception as e:  # noqa: BLE001
                log.exception("underdog dashboard failed")
                self._send_json({"error": str(e)}, status=500)
        elif self.path == "/api/data":
            try:
                self._send_json(ev_bet_analysis.api_data())
            except Exception as e:  # noqa: BLE001 - never let one bad row 500 the whole page
                log.exception("api_data() failed")
                self._send_json({"error": str(e)}, status=500)
        else:
            self.send_error(404)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_POST(self):  # noqa: N802
        if self.path.startswith("/api/screener/"):
            from . import ev_screener
            try:
                body = self._body()
                if self.path == "/api/screener/bet":
                    bet = ev_screener.SCREENER.find(body.get("key", ""), demo=bool(body.get("demo")))
                    if bet is None:
                        # the price left the board since the page loaded (2026-12-02): log from the
                        # page's own copy of the bet, so a bet you placed is never lost
                        bet = ev_screener.bet_from_snapshot(body.get("bet") or {})
                    if bet is None:
                        return self._send_json({"error": "that price is no longer on the board"}, status=404)
                    if body.get("book"):
                        bet = {**bet, "book": str(body["book"]).strip().lower().replace(" ", "")[:40]}
                    stake = float(body["stake"]) if body.get("stake") not in (None, "") else None
                    odds = float(body["odds"]) if body.get("odds") not in (None, "") else None
                    self._send_json({"id": ev_screener.log_bet(bet, stake, odds, demo=bool(body.get("demo")))})
                elif self.path == "/api/screener/arb":
                    arb = ev_screener.SCREENER.find(body.get("key", ""), demo=bool(body.get("demo")), kind="arbs")
                    if arb is None:
                        return self._send_json({"error": "that arb is no longer on the board"}, status=404)
                    self._send_json({"ids": ev_screener.log_arb(arb, body.get("legs") or [], demo=bool(body.get("demo")))})
                elif self.path == "/api/screener/bet/result":
                    ev_screener.set_result(int(body["id"]), body.get("result") or None)
                    self._send_json({"ok": True})
                elif self.path == "/api/screener/bet/delete":
                    ev_screener.delete_bet(int(body["id"]))
                    self._send_json({"ok": True})
                else:
                    self.send_error(404)
            except (KeyError, ValueError) as e:
                self._send_json({"error": str(e)}, status=400)
            except Exception as e:  # noqa: BLE001
                log.exception("screener action failed")
                self._send_json({"error": str(e)}, status=500)
            return
        if self.path == "/api/sim/manual":
            from . import screener_sim
            from .ev_screener import SCREENER
            try:
                body = self._body()
                line = SCREENER.find_fair(body.get("key", ""))
                if line is None:
                    return self._send_json({"error": "that line is no longer on the board - refresh"}, status=404)
                cents = float(body["price"])
                from .ev_screener import MANUAL_BOOKS
                book = body.get("book") or "fanduelpredicts"
                if book not in MANUAL_BOOKS:
                    raise ValueError(f"unknown book {book}")
                self._send_json(screener_sim.record_manual(line, body.get("side", "a"), cents / 100, book))
            except (KeyError, ValueError, TypeError) as e:
                self._send_json({"error": str(e)}, status=400)
            return
        if self.path == "/api/sim/runs":      # {action: "new", name} | {action: "rename", id, name}
            from . import screener_sim
            try:
                b = self._body()
                if b.get("action") == "new":
                    r = screener_sim.new_run(str(b.get("name") or ""))
                elif b.get("action") == "rename":
                    screener_sim.rename_run(int(b["id"]), str(b.get("name") or ""))
                    r = {}
                else:
                    raise ValueError("unknown action")
                self._send_json({"ok": True, **r})
            except (KeyError, ValueError, TypeError) as e:
                self._send_json({"error": str(e)}, status=400)
            return
        if self.path.startswith("/api/entry/"):
            from . import entry
            try:
                b, what = self._body(), self.path.rsplit("/", 1)[-1]
                if what == "price":
                    self._send_json({"legs": entry.price_legs(b.get("legs") or [])})
                elif what == "placed":
                    self._send_json({"ok": True, **entry.save(b)})
                elif what == "delete":
                    entry.delete(int(b["id"]))
                    self._send_json({"ok": True})
                else:
                    self._send_json({"error": "unknown"}, 404)
            except (KeyError, ValueError, TypeError) as e:
                self._send_json({"error": str(e)}, status=400)
            return
        if self.path == "/api/test/reset":
            from . import bet_test
            try:
                self._send_json({"ok": True, **bet_test.reset(str(self._body().get("name") or ""))})
            except (ValueError, TypeError) as e:
                self._send_json({"error": str(e)}, status=400)
            return
        if self.path == "/api/sim/settings":
            from . import screener_sim
            try:
                self._send_json({"ok": True, "settings": screener_sim.save_settings(self._body())})
            except (KeyError, ValueError, TypeError) as e:
                self._send_json({"error": str(e)}, status=400)
            return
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
    from .ev_screener import SCREENER
    threading.Thread(target=SCREENER.loop, daemon=True, name="ev-screener").start()
    from . import screener_sim
    from . import bet_test
    bet_test.T.start()
    from . import live_pick6
    live_pick6.REC.start()           # live Pick6 lines vs live books, recorded (read-only)
    from . import text_replies
    text_replies.R.start()           # "used 1 2" replies to alert texts -> logged entries
    screener_sim.start_live_thread()     # live paper bets: in-play games every few seconds
    print(f"+EV screener: http://127.0.0.1:{args.port}/screener (live once SPORTSGAMEODDS_API_KEY works)")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), _Handler)
    print(f"Dashboard running at http://127.0.0.1:{args.port} (Ctrl+C to stop)")
    print("Real trading data - stays on this machine, nothing is uploaded anywhere.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
