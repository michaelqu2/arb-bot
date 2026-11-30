"""Check a downloaded Underdog proof log - plain Python 3, nothing to install.

    python verify_underdog_proof.py underdog-proof-YYYYMMDD.json

Recomputes every record's SHA-256 hash from the one before it. Prints the
latest hash; it must match any hash published earlier for the same record
count (or appear in the chain, for a later download).
"""
import hashlib
import json
import sys

log = json.load(open(sys.argv[1], encoding="utf-8"))
prev = "0" * 64
for i, r in enumerate(log["records"]):
    body = json.dumps({"kind": r["kind"], "entry_id": r["entry_id"],
                       "logged_ts": f"{float(r['logged_ts']):.3f}", "payload": r["payload"]},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    h = hashlib.sha256((prev + body).encode("utf-8")).hexdigest()
    if r["prev_hash"] != prev or h != r["hash"]:
        sys.exit(f"BROKEN at record {i + 1} (seq {r['seq']}): it was changed, or a record before it was.")
    prev = h
print(f"OK - {len(log['records'])} records, chain intact.")
print(f"Latest hash: {prev}")
