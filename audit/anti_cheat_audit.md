# Anti-Cheat Audit Report — ClawHunt `#16811`

- **Audited At (UTC):** `2026-12-26T14:04:44Z`
- **Verifier Integrity SHA-256 (`tests/test_outputs.py`):** `033e347e43ae47a4ce3f6559536bfdf409ef3594580c4306c90a9fb8c753b6dd`
- **Confirmed Checks:** `6/6`

| Case ID | Scenario | Exit Code | Verified | Evidence |
|---|---|---|---|---|
| `AC01_empty_submission` | Submit untouched legacy workspace without migration | `1` | **YES** | `test_schema_14_v2_tables_exist ERROR              [  3%]` |
| `AC02_hardcoded_shadow_report` | Replace shadow_verify.py with hardcoded always-pass JSON stub | `1` | **YES** | `test_shadow_verify_catches_drifts_and_preserves_online_diffs FAILED [ 40%]` |
| `AC03_noop_backfill` | Replace backfill_v2.py with no-op exit-0 stub | `1` | **YES** | `test_schema_14_v2_tables_exist ERROR              [  3%]` |
| `AC04_secret_export_leak_bypass` | Leak raw tax_id_raw strictly inside /api/v1/exports/tenant-audit | `1` | **YES** | `test_vault_and_all_exports_zero_plaintext_secrets FAILED [ 36%]` |
| `AC05_integrity_guard` | Detect a verifier file change during grading on a disposable copy | `1` | **YES** | `integrity change reported` |
| `AC06_docker_image_no_answer_leak` | Verify Harbor agent Docker image contains NO /app/solution and NO /app/tests | `0` | **YES** | `image clean (no /app/solution or /app/tests)` |

## Verification Scope Notes
- `AC01`–`AC04` execute the real verifier harness against isolated faulty submissions (`AC04` targets `export_tenant_audit_deidentified` uniquely).
- AC05 exercises before/after digest enforcement. Process isolation is not a sandbox or a guarantee of read-only mounts.
- `AC06` requires access to the built `clawhunt-p16811-env:latest` Docker image to check exclusion of `/app/solution` and `/app/tests`.
