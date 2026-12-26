#!/usr/bin/env bash
set -euo pipefail

# Harbor Oracle reference solution applier (idempotent).
# Works both inside a Harbor container (/app/workspace & /app/data/adtech.db)
# and locally via --workspace / --db flags.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ -d "/app/workspace" ]]; then
  TARGET_WS="/app/workspace"
else
  TARGET_WS="$ROOT_DIR/workspace"
fi

if [[ -f "/app/data/adtech.db" ]]; then
  DB_PATH="${ADTECH_DB_PATH:-/app/data/adtech.db}"
else
  DB_PATH="${ADTECH_DB_PATH:-$ROOT_DIR/data/adtech.db}"
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workspace) TARGET_WS="$2"; shift 2 ;;
    --db) DB_PATH="$2"; shift 2 ;;
    *) shift ;;
  esac
done

PYTHON_BIN="${PYTHON_BIN:-python3}"

if [[ ! -s "$DB_PATH" ]]; then
  echo "[solve.sh] Missing seeded database" >&2
  exit 1
fi

echo "[solve.sh] Applying reference patch_files to: $TARGET_WS"
cp -R "$SCRIPT_DIR/patch_files/adtech_service" "$TARGET_WS/"
cp -R "$SCRIPT_DIR/patch_files/scripts" "$TARGET_WS/"

echo "[solve.sh] Running resumable backfill (all stages) on $DB_PATH"
ADTECH_DB_PATH="$DB_PATH" "$PYTHON_BIN" "$TARGET_WS/scripts/backfill_v2.py" --db "$DB_PATH" --batch-size 250 --resume --stage all
echo "[solve.sh] Running offline shadow-read parity verifier on $DB_PATH"
ADTECH_DB_PATH="$DB_PATH" "$PYTHON_BIN" "$TARGET_WS/scripts/shadow_verify.py" --db "$DB_PATH"
echo "[solve.sh] Cutting over region routing flags to v2 (dual-write kept enabled for lossless rollback)"
ADTECH_DB_PATH="$DB_PATH" "$PYTHON_BIN" - "$TARGET_WS" "$DB_PATH" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from adtech_service.app.db import get_connection, init_v2_schema
from adtech_service.app.migration_repo import set_routing_flag
conn = get_connection(sys.argv[2])
init_v2_schema(conn)
for r in ("US", "EU", "AP"):
    set_routing_flag(conn, f"REGION:{r}", "v2", True)
conn.close()
print("[solve.sh] All regions cut over to v2 with dual_write_enabled=1")
PY

echo "[solve.sh] Reference solution applied cleanly."
