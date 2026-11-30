import json

from bot import underdog_proof as p


def _entry(eid, ts, state="active", **kw):
    legs = [{"player": "A", "label": "A Higher 20.5 Points", "stat": "points", "line": 20.5, "choice": "higher",
             "american_price": "-112", "decimal_price": 1.89, "scheduled_ts": ts + 3600, "game": "X @ Y", "sport": "NBA"}]
    return {"entry_id": eid, "created_ts": ts, "settled_ts": kw.get("settled_ts"), "state": state, "fee": 10.0,
            "payout": kw.get("payout", 0.0), "result": kw.get("result"), "multiplier": 3.5, "bonus": 0,
            "legs_json": json.dumps(legs)}


def test_record_appends_placed_then_settled_and_chain_verifies():
    p.record(100, [_entry("a", 200), _entry("old", 50), _entry("gone", 300, state="cancelled")], now=1000)
    rows = p.list_log()
    assert [(r["kind"], r["entry_id"]) for r in rows] == [("placed", "a")]
    # settling appends; re-running appends nothing new
    p.record(100, [_entry("a", 200, state="settled", settled_ts=9000, payout=35.0, result="won")], now=9100)
    p.record(100, [_entry("a", 200, state="settled", settled_ts=9000, payout=35.0, result="won")], now=9200)
    rows = p.list_log()
    assert [(r["kind"], r["entry_id"]) for r in rows] == [("placed", "a"), ("settled", "a")]
    v = p.verify_chain(rows)
    assert v["ok"] and v["records"] == 2 and v["head"] == rows[-1]["hash"]
    assert rows[0]["prev_hash"] == p.GENESIS and rows[1]["prev_hash"] == rows[0]["hash"]


def test_editing_any_old_record_breaks_the_chain():
    p.record(0, [_entry("a", 1), _entry("b", 2), _entry("c", 3)], now=10)
    rows = p.list_log()
    tampered = [dict(r) for r in rows]
    payload = json.loads(tampered[0]["payload"])
    payload["stake"] = 100.0                      # pretend a bigger stake
    tampered[0]["payload"] = p.canonical(payload)
    assert p.verify_chain(tampered) == {"ok": False, "records": 3, "broken_at": 0}
    assert p.verify_chain(rows[1:])["ok"] is False   # deleting the first record breaks it too


def test_export_is_self_checking():
    p.record(0, [_entry("a", 1)], now=10)
    out = p.export(p.list_log())
    assert out["verify"]["ok"] and out["records"][0]["kind"] == "placed"
    recomputed = p.chain_hash(p.GENESIS, "placed", "a", out["records"][0]["logged_ts"], out["records"][0]["payload"])
    assert recomputed == out["records"][0]["hash"]
