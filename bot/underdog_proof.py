"""
Underdog proof log - added 2026-11-26 (Michael: "i want to start new so i can
start showing proofs of the profit ... for my course").

A public track record is only convincing if three things can be shown:
  1. nothing was left out - every entry since the start date is counted;
  2. nothing was edited later - picks, odds and stakes are what they were;
  3. picks were logged BEFORE their games started (no hindsight).

This is an append-only, hash-chained log. When an entry placed on or after
underdog_dashboard.TRACK_START is first seen, a "placed" record is appended
(entry id, Underdog's own placed time, stake, payout, every leg's player /
stat / line / side / odds / start time, and when WE first saw it). When it
settles, a "settled" record is appended (result, payout). Each record's hash
= sha256(previous hash + the record's canonical JSON), so changing or
deleting any old record changes every hash after it - verify_chain() checks
this. Publishing the latest hash somewhere public from time to time (a tweet,
a Discord message, a git commit) pins the whole history up to that point:
anyone can re-run the chain from the exported log and get the same hash.

Never written to except by record(); nothing here deletes or updates rows.
"""

from __future__ import annotations

import hashlib
import json
import time

from . import db

GENESIS = "0" * 64

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ud_proof_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                -- 'placed' | 'settled'
    entry_id TEXT NOT NULL,
    logged_ts REAL NOT NULL,           -- when this machine wrote the record
    payload TEXT NOT NULL,             -- canonical JSON (sorted keys)
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL,
    UNIQUE (kind, entry_id)
);
"""


def _ensure() -> None:
    with db.get_conn() as conn:
        conn.executescript(_SCHEMA)


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def chain_hash(prev_hash: str, kind: str, entry_id: str, logged_ts: float, payload: str) -> str:
    # logged_ts as a fixed 3-decimal STRING: a float would serialise as "10"
    # going in and "10.0" coming back out of SQLite, changing the hash.
    body = canonical({"kind": kind, "entry_id": entry_id, "logged_ts": f"{float(logged_ts):.3f}", "payload": payload})
    return hashlib.sha256((prev_hash + body).encode("utf-8")).hexdigest()


def placed_payload(e: dict) -> dict:
    legs = json.loads(e.get("legs_json") or "[]")
    return {"entry_id": e["entry_id"], "placed_ts": e["created_ts"], "stake": e["fee"],
            "multiplier": e["multiplier"], "funding": "bonus" if e["bonus"] else "cash",
            "legs": [{"player": leg.get("player"), "label": leg.get("label"), "stat": leg.get("stat"),
                      "line": leg.get("line"), "pick": leg.get("choice"), "odds": leg.get("american_price"),
                      "decimal": leg.get("decimal_price"), "starts_ts": leg.get("scheduled_ts"),
                      "game": leg.get("game"), "sport": leg.get("sport")} for leg in legs]}


def settled_payload(e: dict) -> dict:
    return {"entry_id": e["entry_id"], "settled_ts": e["settled_ts"], "result": e["result"],
            "payout": e["payout"], "stake": e["fee"]}


def list_log() -> list[dict]:
    _ensure()
    return db._acct_select("SELECT * FROM ud_proof_log ORDER BY seq")


def record(since: float, entries: list[dict] | None = None, now: float | None = None) -> dict:
    """Append 'placed' / 'settled' records for entries placed since `since`
    that the log doesn't have yet. Cancelled entries were never bets and are
    not logged (an entry cancelled after being logged keeps its 'placed'
    record; the dashboard shows it as cancelled)."""
    _ensure()
    entries = db.list_ud_entries() if entries is None else entries
    now = time.time() if now is None else now
    have = {(r["kind"], r["entry_id"]) for r in list_log()}
    todo = []
    for e in sorted(entries, key=lambda e: (e["created_ts"], e["entry_id"])):
        if e["created_ts"] < since or e["state"] == "cancelled":
            continue
        if ("placed", e["entry_id"]) not in have:
            todo.append(("placed", e["entry_id"], placed_payload(e)))
        if e["state"] == "settled" and ("settled", e["entry_id"]) not in have:
            todo.append(("settled", e["entry_id"], settled_payload(e)))
    if not todo:
        return {"appended": 0}
    with db.get_conn() as conn:
        row = conn.execute("SELECT hash FROM ud_proof_log ORDER BY seq DESC LIMIT 1").fetchone()
        prev = row[0] if row else GENESIS
        for kind, eid, payload in todo:
            body = canonical(payload)
            h = chain_hash(prev, kind, eid, now, body)
            conn.execute("INSERT INTO ud_proof_log (kind, entry_id, logged_ts, payload, prev_hash, hash) "
                         "VALUES (?, ?, ?, ?, ?, ?)", (kind, eid, now, body, prev, h))
            prev = h
    return {"appended": len(todo)}


def verify_chain(rows: list[dict]) -> dict:
    """Recompute every hash. Pure."""
    prev = GENESIS
    for i, r in enumerate(rows):
        if r["prev_hash"] != prev or chain_hash(prev, r["kind"], r["entry_id"], r["logged_ts"], r["payload"]) != r["hash"]:
            return {"ok": False, "records": len(rows), "broken_at": i}
        prev = r["hash"]
    return {"ok": True, "records": len(rows), "head": prev if rows else None}


def export(rows: list[dict]) -> dict:
    """Everything needed to check the chain independently."""
    return {"about": "Underdog pick'em record. hash = sha256(prev_hash + canonical JSON of "
                     "{kind, entry_id, logged_ts (a string with exactly 3 decimals), payload} with sorted keys, "
                     "no spaces (separators ',' and ':'), UTF-8; first prev_hash = 64 zeros.",
            "verify": verify_chain(rows),
            "records": [{k: r[k] for k in ("seq", "kind", "entry_id", "logged_ts", "payload", "prev_hash", "hash")}
                        for r in rows]}
