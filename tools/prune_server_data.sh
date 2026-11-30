#!/bin/sh
# Weekly disk cleanup for the AWS bot server (cron, see CLAUDE.md "Server
# disk"). Added 2026-11-24 after the disk filled on 2026-11-21 and every
# DB/log/risk-state write failed for ~2 days.
#
#  1. Deletes price_snapshots and *_evals rows older than KEEP_DAYS from
#     data/arb_bot.db. Trade records (fills, attempts, naked positions,
#     opportunities, ...) are never touched.
#  2. zstd-compresses data/*.jsonl files not written to in 2+ days
#     (lossless; read back with `zstd -dc file.jsonl.zst`).
#
# Deleted rows go to SQLite free pages, which the bots reuse, so the file
# stops growing without needing a VACUUM (which would lock the DB while
# the bots run).
set -eu
cd "$(dirname "$0")/.."
KEEP_DAYS="${KEEP_DAYS:-14}"
DB=data/arb_bot.db
cutoff=$(python3 -c "import time; print(time.time() - $KEEP_DAYS * 86400)")

tables=$(sqlite3 -readonly "$DB" "select name from sqlite_master where type='table' and (name='price_snapshots' or name like '%\_evals' escape '\');")
for t in $tables; do
    # small batches so the bots never wait long on the write lock
    while :; do
        n=$(sqlite3 "$DB" ".timeout 30000" "DELETE FROM \"$t\" WHERE rowid IN (SELECT rowid FROM \"$t\" WHERE ts < $cutoff LIMIT 20000); SELECT changes();")
        [ "$n" -gt 0 ] || break
        sleep 1
    done
done

find data -maxdepth 1 -name '*.jsonl' -size +0 -mtime +1 -exec zstd -q -10 --rm {} \;
echo "$(date -u +%FT%TZ) pruned (keep ${KEEP_DAYS}d); disk: $(df -h / | tail -1 | awk '{print $5}') used"
