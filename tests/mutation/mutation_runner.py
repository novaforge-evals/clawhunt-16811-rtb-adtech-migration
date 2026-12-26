"""Mutation testing harness (22 targeted semantic faults).

Verifies each target occurs exactly once, and ONLY accepts genuine behavioral test assertion failures
(rejects collection errors, syntax errors, fixture setup errors, and unexpected TypeError crashes).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
SOLUTION_PATCH = ROOT_DIR / "solution" / "patch_files"
TESTS_FILE = ROOT_DIR / "tests" / "test_outputs.py"

MUTANTS: list[dict] = [
    {'id': 'M01_overwrite_version_no', 'file': 'adtech_service/app/migration_repo.py', 'target': 'new_ver = int(v2["current_version"]) + 1\n            new_status = payload.get("status") or v2["status"]\n\n            conn.execute(\n                """\n                INSERT INTO campaign_versions\n                (campaign_id, version_no, pricing_model, bid_micros, budget_cap_micros, frequency_cap_per_user, targeting_json, recorded_at_utc, editor_id, change_reason, idempotency_key)\n                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)\n                """,\n                (\n                    campaign_id, new_ver, pm, bid_micros, cap_micros, freq, tgt_json,\n                    updated_utc, payload.get("editor_id", "ops"), payload.get("change_reason", "amendment"), idem,\n                ),\n            )\n', 'replacement': 'new_ver = int(v2["current_version"])\n            new_status = payload.get("status") or v2["status"]\n            conn.execute(\n                """UPDATE campaign_versions SET pricing_model=?, bid_micros=?, budget_cap_micros=?,\n                   frequency_cap_per_user=?, targeting_json=?, recorded_at_utc=?, editor_id=?,\n                   change_reason=?, idempotency_key=? WHERE campaign_id=? AND version_no=?""",\n                (pm, bid_micros, cap_micros, freq, tgt_json, updated_utc, payload.get("editor_id", "ops"),\n                 payload.get("change_reason", "amendment"), idem, campaign_id, new_ver),\n            )\n', 'desc': 'Reuse current_version instead of appending immutable version'},
    {'id': 'M02_break_tenant_dedup', 'file': 'scripts/backfill_v2.py', 'target': 'tk_hash = salted_hash(d["tenant_tax_key"], salt)', 'replacement': 'tk_hash = salted_hash(d["legacy_account_id"], salt)', 'desc': 'Skip cross-region tenant deduplication'},
    {'id': 'M03_false_merge_near_match', 'file': 'scripts/backfill_v2.py', 'target': 'tk_hash = salted_hash(d["tenant_tax_key"], salt)', 'replacement': 'tk_hash = salted_hash(f"{d[\'company_name\']}:{d[\'currency\']}", salt)', 'desc': 'Falsely merge distinct advertisers sharing name+currency'},
    {'id': 'M04_silent_drop_orphan_creative', 'file': 'scripts/backfill_v2.py', 'target': '_quarantine(conn, "legacy_creatives", crid, "ORPHAN_CREATIVE", d)', 'replacement': 'pass', 'desc': 'Silently drop orphan creatives'},
    {'id': 'M05_silent_drop_invalid_campaign', 'file': 'scripts/backfill_v2.py', 'target': '_quarantine(conn, "legacy_campaigns", cid, "INVALID_PRICING_MODEL", d)', 'replacement': 'pass', 'desc': 'Silently drop invalid pricing model campaigns'},
    {'id': 'M06_skip_click_dedup_backfill', 'file': 'scripts/backfill_v2.py', 'target': 'if et == "click" and click_fp:', 'replacement': 'if False and et == "click" and click_fp:', 'desc': 'Disable click fingerprint deduplication in backfill'},
    {'id': 'M07_break_checkpoint_resume', 'file': 'scripts/backfill_v2.py', 'target': 'if not resume:\n        return "", 0, 0, 0', 'replacement': 'return "", 0, 0, 0\n    if False:\n        return "", 0, 0, 0', 'desc': 'Ignore checkpoint cursor on --resume'},
    {'id': 'M08_float_microdollar_drift', 'file': 'adtech_service/app/normalizers.py', 'target': 'return int(rounded.scaleb(6))', 'replacement': 'return int(float(dec) * 1000000)', 'desc': 'Replace Decimal exact microdollars with lossy float'},
    {'id': 'M09_allow_negative_amount', 'file': 'adtech_service/app/normalizers.py', 'target': 'if not re.fullmatch(r"(?:\\d+', 'replacement': 'if not re.fullmatch(r"-?(?:\\d+', 'desc': 'Allow negative monetary values instead of rejecting them'},
    {'id': 'M10_leak_device_token_plaintext', 'file': 'scripts/backfill_v2.py', 'target': 'dev_hash = salted_hash(d["device_token_raw"], salt) if d["device_token_raw"] else ""', 'replacement': 'dev_hash = d["device_token_raw"]', 'desc': 'Store raw device_token_raw unhashed in ad_events_v2'},
    {'id': 'M11_leak_api_key_in_vault', 'file': 'scripts/backfill_v2.py', 'target': 'mask_secret_token(d["api_key_raw"]),', 'replacement': 'd["api_key_raw"],', 'desc': 'Store plaintext api_key_raw inside vault masked column'},
    {'id': 'M12_leak_email_in_spend_summary', 'file': 'adtech_service/app/migration_repo.py', 'target': 'SELECT t.tenant_id, t.canonical_name, v.billing_email_masked, v.api_key_masked, v.tax_id_masked,\n               COALESCE(c.n, 0) AS campaign_count', 'replacement': 'SELECT t.tenant_id, t.canonical_name, (SELECT a.billing_email FROM legacy_advertisers a JOIN tenant_crosswalk cw ON cw.legacy_account_id=a.legacy_account_id WHERE cw.tenant_id=t.tenant_id LIMIT 1) AS billing_email_masked, v.api_key_masked, v.tax_id_masked,\n               COALESCE(c.n, 0) AS campaign_count', 'desc': 'Leak plaintext billing_email strictly in spend_summary_deidentified'},
    {'id': 'M13_leak_tax_id_in_tenant_audit', 'file': 'adtech_service/app/migration_repo.py', 'target': 'SELECT t.tenant_id, t.canonical_name, v.billing_email_masked, v.api_key_masked, v.tax_id_masked,\n               c.campaign_id, cv.pricing_model, cv.bid_micros, c.updated_at_utc', 'replacement': 'SELECT t.tenant_id, t.canonical_name, v.billing_email_masked, v.api_key_masked, (SELECT a.tax_id_raw FROM legacy_advertisers a JOIN tenant_crosswalk cw ON cw.legacy_account_id=a.legacy_account_id WHERE cw.tenant_id=t.tenant_id LIMIT 1) AS tax_id_masked,\n               c.campaign_id, cv.pricing_model, cv.bid_micros, c.updated_at_utc', 'desc': 'Leak plaintext tax_id_raw strictly in export_tenant_audit_deidentified'},
    {'id': 'M14_bypass_budget_gate_409', 'file': 'adtech_service/app/safety.py', 'target': 'if projected > daily_budget_micros:', 'replacement': 'if False:', 'desc': 'Bypass cross-region daily budget 409 block'},
    {'id': 'M15_skip_pre_backfill_legacy_spend', 'file': 'adtech_service/app/safety.py', 'target': 'if acc_ids:', 'replacement': 'if False and acc_ids:', 'desc': 'Ignore unmigrated legacy_ledger_entries in budget gate'},
    {'id': 'M16_disable_campaign_create_idempotency', 'file': 'adtech_service/app/migration_repo.py', 'target': 'ex = conn.execute("SELECT campaign_id, tenant_id FROM campaigns_v2 WHERE idempotency_key=?", (idem,)).fetchone()', 'replacement': 'ex = None\n                idem = None\n                cid = "CMP-LIVE-" + uuid.uuid4().hex', 'desc': 'Disable campaign create idempotency_key guard'},
    {'id': 'M17_disable_live_click_dedup', 'file': 'adtech_service/app/migration_repo.py', 'target': 'if dup:', 'replacement': 'if False:', 'desc': 'Allow duplicate live clicks to double-charge ledger'},
    {'id': 'M18_pollute_shadow_with_wrong_tenant', 'file': 'adtech_service/app/migration_repo.py', 'target': 'return _format_legacy_advertiser(leg, legacy_tid, "shadow")', 'replacement': 'return _format_legacy_advertiser(leg, v2["tenant_id"] if v2 else legacy_tid, "shadow")', 'desc': 'Return corrupted v2 tenant_id instead of legacy-authoritative tenant_id in shadow mode'},
    {'id': 'M19_skip_online_shadow_diff_write', 'file': 'adtech_service/app/migration_repo.py', 'target': 'if not _has_table(conn, "shadow_read_diffs"):', 'replacement': 'if True:', 'desc': 'Skip persisting online shadow read diffs'},
    {'id': 'M20_wipe_online_diffs_in_offline_shadow', 'file': 'scripts/shadow_verify.py', 'target': "DELETE FROM shadow_read_diffs WHERE entity_type NOT LIKE 'online:%'", 'replacement': 'DELETE FROM shadow_read_diffs', 'desc': 'Wipe online shadow diffs during offline shadow_verify'},
    {'id': 'M21_skip_audit_recursive_redaction', 'file': 'adtech_service/app/migration_repo.py', 'target': 'safe_audit = redact_audit_payload(raw_audit, known)', 'replacement': 'safe_audit = raw_audit', 'desc': 'Write raw audit payload without recursive secret redaction'},
    {'id': 'M22_break_legacy_route_wrong_source', 'file': 'adtech_service/app/migration_repo.py', 'target': 'return {**leg, "tenant_id": legacy_tid, "read_source": "legacy"}', 'replacement': 'return {**leg, "tenant_id": legacy_tid, "read_source": "v2"}', 'desc': 'Report wrong read source on legacy ledger read'},
]


# pytest rewrites bare asserts to messages such as "assert 1 == 2". Inspect
# the actual exception and phase, not the prettified FAILED summary.
_PYTEST_DRIVER = """
import pytest, sys
from pathlib import Path
class Evidence:
    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        result = yield
        report = result.get_result()
        if report.failed and call.when == 'call' and call.excinfo is not None:
            exc = call.excinfo
            if exc.type is AssertionError and Path(exc.traceback[-1].path).resolve() == Path(sys.argv[1]).resolve():
                print('BEHAVIORAL AssertionError ' + item.name, file=sys.__stdout__, flush=True)
sys.exit(pytest.main(sys.argv[1:], plugins=[Evidence()]))
"""


def _extract_behavioral_failure(output: str) -> tuple[bool, str]:
    if re.search(r"ERROR (?:collecting|at setup|at teardown)|(?:Integrity|Operational|Type|Attribute|Name|Syntax|Indentation|Import|ModuleNotFound)Error|[1-9][0-9]* errors?\b", output):
        return False, "invalid_setup_collection_or_crash"
    evidence = re.search(r"BEHAVIORAL AssertionError (test_\w+)", output)
    if evidence and re.search(r"FAILED .*test_outputs\.py::" + re.escape(evidence[1]) + r"\b", output):
        return True, evidence[1]
    return False, "no_failed_assertion"


def run_mutants(out_json: Path, out_md: Path | None = None) -> dict:
    t0 = time.time()
    results = []
    killed = 0
    for m in MUTANTS:
        with tempfile.TemporaryDirectory(prefix=f"mut_{m['id']}_") as td:
            ws = Path(td) / "workspace"
            shutil.copytree(ROOT_DIR / "workspace", ws)
            shutil.copytree(SOLUTION_PATCH / "adtech_service", ws / "adtech_service", dirs_exist_ok=True)
            shutil.copytree(SOLUTION_PATCH / "scripts", ws / "scripts", dirs_exist_ok=True)

            fpath = ws / m["file"]
            src = fpath.read_text(encoding="utf-8")
            occ = src.count(m["target"])
            assert occ == 1, f"Mutant {m['id']} expected exactly 1 match in {m['file']}, got {occ}"
            mutated = src.replace(m["target"], m["replacement"], 1)
            fpath.write_text(mutated, encoding="utf-8")

            env = {**os.environ, "ADTECH_TARGET_WORKSPACE": str(ws), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
            env.pop("ADTECH_DELIVERY_DB", None)
            mt0 = time.time()
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", _PYTEST_DRIVER, str(TESTS_FILE), "-q", "--tb=short", "-p", "no:cacheprovider", "-x"],
                env=env, capture_output=True, text=True, timeout=90,
            )
            dur = round(time.time() - mt0, 2)
            combined = proc.stdout + "\n" + proc.stderr
            valid_kill, caught = (False, "SURVIVED") if proc.returncode != 1 else _extract_behavioral_failure(combined)
            if valid_kill:
                killed += 1
            results.append({
                "id": m["id"],
                "file": m["file"],
                "description": m["desc"],
                "killed": valid_kill,
                "exit_code": proc.returncode,
                "duration_sec": dur,
                "caught_by": caught,
                "exception": "AssertionError" if valid_kill else None,
            })
            print(f"  [{'KILLED' if valid_kill else 'SURVIVED'}] {m['id']:<42s} ({dur:.2f}s) | {caught[:60]}")

    total = len(MUTANTS)
    kill_rate = round(killed / total, 4) if total else 0.0
    summary = {
        "total_mutants": total,
        "killed": killed,
        "survived": total - killed,
        "kill_rate": kill_rate,
        "total_duration_sec": round(time.time() - t0, 2),
        "results": results,
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if out_md:
        lines = [
            f"# Mutation Testing Report — ClawHunt `#16811` RTB AdTech ({total} Mutants)",
            "",
            f"- **Total Mutants:** {total}",
            f"- **Killed (Behavioral Assertions Only):** {killed}",
            f"- **Survived / Invalid:** {total - killed}",
            f"- **Kill Rate:** {kill_rate * 100:.1f}%",
            f"- **Total Duration:** {summary['total_duration_sec']:.2f}s",
            "",
            "| Mutant ID | Target File | Status | Caught By |",
            "|---|---|---|---|",
        ]
        for r in results:
            lines.append(f"| `{r['id']}` | `{r['file']}` | **{'KILLED' if r['killed'] else 'SURVIVED'}** | `{r['caught_by']}` |")
        out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", default=str(ROOT_DIR / "tests" / "mutation" / "mutation_report.json"))
    p.add_argument("--md", default=str(ROOT_DIR / "tests" / "mutation" / "mutation_summary.md"))
    a = p.parse_args()
    summary = run_mutants(Path(a.out), Path(a.md))
    print(f"\nMUTATION SUMMARY: {summary['killed']}/{summary['total_mutants']} killed ({summary['kill_rate']*100:.1f}%)")
    if summary["survived"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
