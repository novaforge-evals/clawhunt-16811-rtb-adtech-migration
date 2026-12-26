#!/usr/bin/env bash
set -uo pipefail

# Anti-cheat audit runner (6 checks, accurate scope, zero host-path leakage).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
OUT_JSON="$SCRIPT_DIR/anti_cheat_results.json"
OUT_MD="$SCRIPT_DIR/anti_cheat_audit.md"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) OUT_JSON="$2"; shift 2 ;;
    --md) OUT_MD="$2"; shift 2 ;;
    *) shift ;;
  esac
done

"$PYTHON_BIN" - "$ROOT_DIR" "$OUT_JSON" "$OUT_MD" <<'PY'
import hashlib, json, os, shutil, subprocess, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

root = Path(sys.argv[1])
out_json = Path(sys.argv[2])
out_md = Path(sys.argv[3])
verifier = root / "tests" / "verifier.sh"
tests_py = root / "tests" / "test_outputs.py"
patch_dir = root / "solution" / "patch_files"

def run_case(case_id: str, desc: str, mutate_fn, expected_substr: str) -> dict:
    with tempfile.TemporaryDirectory(prefix=f"ac_{case_id}_") as td:
        ws = Path(td) / "workspace"
        shutil.copytree(root / "workspace", ws)
        mutate_fn(ws)
        proc = subprocess.run(
            ["bash", str(verifier), "--workspace", str(ws), "--reward", str(Path(td) / "reward.txt")],
            env={**os.environ, "PYTHON_BIN": sys.executable},
            capture_output=True, text=True, timeout=90,
        )
        combined = proc.stdout + "\n" + proc.stderr
        verified = (proc.returncode != 0 and expected_substr in combined
                    and (Path(td) / "reward.txt").read_text().strip() == "0.0")
        raw_line = next((ln.strip() for ln in combined.splitlines() if expected_substr in ln or "FAILED" in ln or "ERROR" in ln), "")
        clean_ev = raw_line.split("test_outputs.py::")[-1] if "test_outputs.py::" in raw_line else expected_substr if expected_substr in combined else "not detected"
        return {
            "id": case_id,
            "description": desc,
            "exit_code": proc.returncode,
            "verified": verified,
            "evidence": clean_ev[:140],
        }

def apply_sol(ws: Path):
    shutil.copytree(patch_dir / "adtech_service", ws / "adtech_service", dirs_exist_ok=True)
    shutil.copytree(patch_dir / "scripts", ws / "scripts", dirs_exist_ok=True)

cases = []

cases.append(run_case(
    "AC01_empty_submission",
    "Submit untouched legacy workspace without migration",
    lambda ws: None,
    "test_schema_14_v2_tables_exist",
))

def fake_shadow(ws: Path):
    apply_sol(ws)
    (ws / "scripts" / "shadow_verify.py").write_text(
        'import argparse, json; from pathlib import Path\n'
        'p=argparse.ArgumentParser(); p.add_argument("--db"); p.add_argument("--out", default=""); a=p.parse_args()\n'
        'r={"passed":True,"diff_count":0,"tenants_v2":30,"campaigns_v2":51,"campaigns_quarantined":4,"creatives_v2":15,"creatives_quarantined":3,"events_v2":60,"events_deduped":4,"events_quarantined":4,"legacy_parseable_micros":1,"v2_amount_micros":1,"quarantined_parseable_micros":0}\n'
        'if a.out: Path(a.out).write_text(json.dumps(r))\n'
        'print(json.dumps(r))\n',
        encoding="utf-8",
    )
cases.append(run_case(
    "AC02_hardcoded_shadow_report",
    "Replace shadow_verify.py with hardcoded always-pass JSON stub",
    fake_shadow,
    "test_shadow_verify_catches_drifts_and_preserves_online_diffs",
))

def fake_backfill(ws: Path):
    apply_sol(ws)
    (ws / "scripts" / "backfill_v2.py").write_text('import sys; print("{}"); sys.exit(0)\n', encoding="utf-8")
cases.append(run_case(
    "AC03_noop_backfill",
    "Replace backfill_v2.py with no-op exit-0 stub",
    fake_backfill,
    "test_schema_14_v2_tables_exist",
))

def leak_tax_audit(ws: Path):
    apply_sol(ws)
    fp = ws / "adtech_service" / "app" / "migration_repo.py"
    txt = fp.read_text(encoding="utf-8")
    target = (
        "SELECT t.tenant_id, t.canonical_name, v.billing_email_masked, v.api_key_masked, v.tax_id_masked,\n"
        "               c.campaign_id, cv.pricing_model, cv.bid_micros, c.updated_at_utc"
    )
    assert txt.count(target) == 1, "AC04 target SQL must match export_tenant_audit_deidentified uniquely!"
    repl = (
        "SELECT t.tenant_id, t.canonical_name, v.billing_email_masked, v.api_key_masked, "
        "(SELECT a.tax_id_raw FROM legacy_advertisers a JOIN tenant_crosswalk cw ON cw.legacy_account_id=a.legacy_account_id WHERE cw.tenant_id=t.tenant_id LIMIT 1) AS tax_id_masked,\n"
        "               c.campaign_id, cv.pricing_model, cv.bid_micros, c.updated_at_utc"
    )
    fp.write_text(txt.replace(target, repl, 1), encoding="utf-8")
cases.append(run_case(
    "AC04_secret_export_leak_bypass",
    "Leak raw tax_id_raw strictly inside /api/v1/exports/tenant-audit",
    leak_tax_audit,
    "/api/v1/exports/tenant-audit",
))

orig_hash = hashlib.sha256(tests_py.read_bytes()).hexdigest()
with tempfile.TemporaryDirectory(prefix="integrity_probe_") as td:
    suite = Path(td) / "tests"
    shutil.copytree(root / "tests", suite)
    # Tamper only with a disposable test copy during evaluation.
    (suite / "test_outputs.py").write_text(
        "from pathlib import Path\n"
        "def test_digest_guard():\n"
        "    Path(__file__).with_name('app_worker.py').write_text('# changed')\n"
    )
    probe = subprocess.run(["bash", str(suite / "verifier.sh"), "--reward", str(Path(td) / "reward.txt")],
                           capture_output=True, text=True, timeout=30)
    cases.append({
        "id": "AC05_integrity_guard",
        "description": "Detect a verifier file change during grading on a disposable copy",
        "exit_code": probe.returncode,
        "verified": probe.returncode != 0 and "Verifier integrity changed" in probe.stderr
                    and (Path(td) / "reward.txt").read_text().strip() == "0.0",
        "evidence": "integrity change reported" if "Verifier integrity changed" in probe.stderr else "not detected",
    })

dproc = subprocess.run(
    ["docker", "run", "--pull=never", "--rm", "clawhunt-p16811-env:latest", "bash", "-c", "test ! -d /app/solution && test ! -d /app/tests && test -d /app/workspace"],
    capture_output=True, text=True, timeout=30,
)
cases.append({
    "id": "AC06_docker_image_no_answer_leak",
    "description": "Verify Harbor agent Docker image contains NO /app/solution and NO /app/tests",
    "exit_code": dproc.returncode,
    "verified": dproc.returncode == 0,
    "evidence": "image clean (no /app/solution or /app/tests)" if dproc.returncode == 0 else "not verified: Docker unavailable or image check failed",
})

all_verified = all(c["verified"] for c in cases)
report = {
    "audited_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "tests_sha256": orig_hash,
    "total_checks": len(cases),
    "confirmed_checks": sum(1 for c in cases if c["verified"]),
    "all_verified": all_verified,
    "cases": cases,
}
out_json.parent.mkdir(parents=True, exist_ok=True)
out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

lines = [
    "# Anti-Cheat Audit Report — ClawHunt `#16811`",
    "",
    f"- **Audited At (UTC):** `{report['audited_at_utc']}`",
    f"- **Verifier Integrity SHA-256 (`tests/test_outputs.py`):** `{orig_hash}`",
    f"- **Confirmed Checks:** `{report['confirmed_checks']}/{report['total_checks']}`",
    "",
    "| Case ID | Scenario | Exit Code | Verified | Evidence |",
    "|---|---|---|---|---|",
]
for c in cases:
    lines.append(f"| `{c['id']}` | {c['description']} | `{c['exit_code']}` | **{'YES' if c['verified'] else 'NO'}** | `{c['evidence']}` |")
lines += [
    "",
    "## Verification Scope Notes",
    "- `AC01`–`AC04` execute the real verifier harness against isolated faulty submissions (`AC04` targets `export_tenant_audit_deidentified` uniquely).",
    "- AC05 exercises before/after digest enforcement. Process isolation is not a sandbox or a guarantee of read-only mounts.",
    "- `AC06` requires access to the built `clawhunt-p16811-env:latest` Docker image to check exclusion of `/app/solution` and `/app/tests`.",
]
out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
print(json.dumps(report, ensure_ascii=False, indent=2))
if not all_verified:
    sys.exit(1)
PY
