"""Download Owls' player-prop history (every recorded price per book, last 24 h before each game)
and graded results, one gzip file per game in data/owls_hist/. Resumable. ~3-5 requests a game.
    .venv/bin/python tools/fetch_prop_history.py nba 2026-10-15 2026-11-29 [max_games]
"""
import gzip
import json
import os
import sys
import time
from datetime import datetime, timedelta

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import owls_client as o  # noqa: E402

OUT = os.path.join(os.path.dirname(__file__), "..", "data", "owls_hist")
S = requests.Session()
S.headers["Authorization"] = "Bearer " + o.api_key()


def get(path, **k):
    for i in range(5):
        r = S.get(o.BASE + path, params=k, timeout=120)
        if r.status_code in (429, 503):
            time.sleep(float(r.headers.get("Retry-After") or 5))
            continue
        r.raise_for_status()
        if int(r.headers.get("x-ratelimit-remaining-month") or 10 ** 9) < 60000:
            sys.exit("stopping: under 60k requests left this month")
        time.sleep(0.15)
        return r.json()
    raise RuntimeError("gave up " + path)


def main(sport, a, b, cap=10 ** 9):
    os.makedirs(OUT, exist_ok=True)
    games, off = [], 0
    while True:
        d = get("/api/v1/history/games", sport=sport, startDate=a, endDate=b, limit=100, offset=off)["data"]
        games += d["games"]
        if not d["pagination"]["hasMore"]:
            break
        off += 100
    games = [g for g in games if g.get("propsSnapshots") and g.get("gradedResults") and g.get("commenceTime")]
    print(sport, len(games), "games with props and results", flush=True)
    n = 0
    for g in games[:cap]:
        fn = os.path.join(OUT, g["eventId"].replace("/", "_").replace(":", "_") + ".json.gz")
        if os.path.exists(fn):
            continue
        try:
            st = datetime.fromisoformat(g["commenceTime"].replace("Z", "+00:00"))
            rows, off = [], 0
            while True:
                x = get("/api/v1/history/props", eventId=g["eventId"], startTime=(st - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        endTime=st.strftime("%Y-%m-%dT%H:%M:%SZ"), limit=5000, offset=off)["data"]["snapshots"]
                rows += x
                if len(x) < 5000:
                    break
                off += 5000
            res = get(f"/api/v1/{sport}/props/results", game_id=g["eventId"]).get("data") or []
        except Exception as e:  # noqa: BLE001
            print("skip", g["eventId"], str(e)[:100], flush=True)
            continue
        rows = [[r["playerName"], r["propType"], r["book"], r["lineValue"], r["overPrice"], r["underPrice"], r["recordedAtUtc"]]
                for r in rows if not r["qualityFlags"] and r["overPrice"] is not None and r["underPrice"] is not None and r["recordedAtUtc"]]
        act = [[r["playerName"], r["category"], r["actual"]] for r in res if r.get("status") == "ok" and r.get("actual") is not None]
        with gzip.open(fn, "wt") as f:
            json.dump({"game": {k: g.get(k) for k in ("eventId", "sport", "commenceTime")}, "rows": rows, "actual": act}, f)
        n += 1
        if n % 25 == 0:
            print(sport, n, "done", flush=True)
    print(sport, "finished", n, flush=True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3], *(int(x) for x in sys.argv[4:5]))
