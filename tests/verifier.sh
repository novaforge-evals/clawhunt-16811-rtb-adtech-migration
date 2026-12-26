#!/usr/bin/env bash
set -uo pipefail

# Standard Harbor verifier script.
# Explicitly verifies reward.txt is written and valid (1.0 or 0.0); exits 2 on write failure.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ -d "/app/workspace" ]]; then
  TARGET_WS="/app/workspace"
else
  TARGET_WS="$ROOT_DIR/workspace"
fi

REPORT_PATH=""
REWARD_PATH="/logs/verifier/reward.txt"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workspace) TARGET_WS="$2"; shift 2 ;;
    --report) REPORT_PATH="$2"; shift 2 ;;
    --reward) REWARD_PATH="$2"; shift 2 ;;
    *) shift ;;
  esac
done

PYTHON_BIN="${PYTHON_BIN:-python3}"
START_TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
export PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
unset PYTEST_ADDOPTS PYTEST_PLUGINS PYTHONPATH
TMP_RUN="$(mktemp -d)" || exit 2
trap 'rm -rf "$TMP_RUN"' EXIT
TMP_OUT="$TMP_RUN/pytest.log"

suite_digest() {
  "$PYTHON_BIN" -I -B - "$SCRIPT_DIR" <<'PY'
import hashlib, sys
from pathlib import Path
root = Path(sys.argv[1])
print(hashlib.sha256(b"".join(hashlib.sha256((root / name).read_bytes()).digest()
    for name in ("test.sh", "verifier.sh", "test_outputs.py", "app_worker.py"))).hexdigest())
PY
}
BEFORE="$(suite_digest)" || exit 2
ADTECH_TARGET_WORKSPACE="$TARGET_WS" "$PYTHON_BIN" -I -B -m pytest "$SCRIPT_DIR/test_outputs.py" \
  --noconftest -c /dev/null -p no:cacheprovider -v --tb=short --junitxml="$TMP_RUN/results.xml" >"$TMP_OUT" 2>&1
RC=$?
END_TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
cat "$TMP_OUT"

if [[ "$(suite_digest)" != "$BEFORE" ]]; then
  echo "[verifier.sh] Verifier integrity changed during evaluation" >&2
  RC=1
fi

"$PYTHON_BIN" -I -B - "$TMP_RUN/results.xml" "$REPORT_PATH" "$RC" "$START_TS" "$END_TS" <<'PY'
import json, sys
from pathlib import Path
import xml.etree.ElementTree as ET

xml, dest, rc, start, end = sys.argv[1:]
try:
    cases = ET.parse(xml).findall(".//testcase")
except (ET.ParseError, OSError):
    cases = []
def count(kind):
    return sum(case.find(kind) is not None for case in cases)
failed, errors, skipped = map(count, ("failure", "error", "skipped"))
passed = sum(all(case.find(k) is None for k in ("failure", "error", "skipped")) for case in cases)
ok = int(rc) == 0 and passed == len(cases) == 30
if dest:
    path = Path(dest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "started_at_utc": start, "finished_at_utc": end, "exit_code": 0 if ok else int(rc) or 1,
        "reward": float(ok), "passed_tests": passed, "failed_tests": failed,
        "error_tests": errors, "skipped_tests": skipped, "status": "PASSED" if ok else "FAILED",
    }, indent=2) + "\n", encoding="utf-8")
sys.exit(0 if ok else int(rc) or 1)
PY
RC=$?
EXPECTED_REWARD="0.0"
if [[ $RC -eq 0 ]]; then
  EXPECTED_REWARD="1.0"
fi

if ! mkdir -p "$(dirname "$REWARD_PATH")" 2>/dev/null || ! printf '%s\n' "$EXPECTED_REWARD" > "$REWARD_PATH" 2>/dev/null; then
  echo "[verifier.sh] ERROR: Failed to write reward file at $REWARD_PATH" >&2
  rm -f "$TMP_OUT"
  exit 2
fi

ACTUAL_REWARD="$(tr -d '[:space:]' < "$REWARD_PATH" 2>/dev/null || true)"
if [[ "$ACTUAL_REWARD" != "$EXPECTED_REWARD" ]]; then
  echo "[verifier.sh] ERROR: Reward file validation mismatch: got '$ACTUAL_REWARD', expected '$EXPECTED_REWARD'" >&2
  rm -f "$TMP_OUT"
  exit 2
fi

exit $RC
