#!/usr/bin/env bash
set -euo pipefail

# Reproducibility gate: dual cold seed generations match SHA-256,
# workspace/ matches environment/workspace/, and Dockerfile has no placeholder digest or answer leaks.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
LOG_OUT="$ROOT_DIR/artifacts/repro_check.log"

mkdir -p "$(dirname "$LOG_OUT")"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

{
  echo "[repro] Started at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  "$PYTHON_BIN" "$ROOT_DIR/environment/seed_data.py" --db "$TMP_DIR/run1.db" --seed 20261227 --manifest "$TMP_DIR/m1.json" >/dev/null
  "$PYTHON_BIN" "$ROOT_DIR/environment/seed_data.py" --db "$TMP_DIR/run2.db" --seed 20261227 --manifest "$TMP_DIR/m2.json" >/dev/null

  "$PYTHON_BIN" - "$TMP_DIR/m1.json" "$TMP_DIR/m2.json" "$ROOT_DIR" <<'PY'
import hashlib, json, sys
from pathlib import Path

m1 = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
m2 = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
root = Path(sys.argv[3])

assert m1["content_sha256"] == m2["content_sha256"]
assert m1["tables"] == m2["tables"]
print(f"[repro] Deterministic seed SHA-256 MATCH: {m1['content_sha256']}")
print(f"[repro] Seed manifest tables: {json.dumps(m1['tables'], ensure_ascii=False)}")

required = [
    "task.toml", "instruction.md", "README.md", "LICENSE", "PROVENANCE.md",
    "environment/Dockerfile", "environment/docker-compose.yml", "environment/requirements.lock", "environment/seed_data.py",
    "solution/solve.sh", "tests/verifier.sh", "tests/test.sh", "tests/test_outputs.py",
    "tests/mutation/mutation_runner.py", "milestones/milestones.md", "milestones/dependency_graph.mmd",
]
missing = [f for f in required if not (root / f).exists()]
assert not missing, f"Missing required Harbor files: {missing}"

df = (root / "environment" / "Dockerfile").read_text(encoding="utf-8")
assert "0000000000000000" not in df
assert "USER app" in df and "python:3.13-slim@sha256:" in df
for ln in df.splitlines():
    if ln.strip().upper().startswith("COPY "):
        assert "solution" not in ln.lower() and "tests" not in ln.lower(), f"Dockerfile leaks answer/tests: {ln}"

def manifest(base: Path) -> dict[str, str]:
    out = {}
    for p in sorted(base.rglob("*")):
        if "__pycache__" in p.parts or not p.is_file():
            continue
        out[str(p.relative_to(base))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out

assert manifest(root / "workspace") == manifest(root / "environment" / "workspace"), "workspace/ and environment/workspace/ drifted!"
print("[repro] Harbor structure, Dockerfile cleanliness/digest, and workspace sync ALL VERIFIED.")
PY
  echo "[repro] Finished cleanly at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
} | tee "$LOG_OUT"
