# Model Blind-Trial & Verification Log — ClawHunt `#16811`

All current grading runs were executed inside the rebuilt Harbor agent Docker container (`clawhunt-p16811-env:latest`, `python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f`, built from `environment/` only with **zero** `solution/` or `tests/` inside the image) and via native **Harbor `0.31.0`** CLI.

> **Telemetry Honesty Note:** Agent billing token totals are **not** exposed directly by the subagent runtime, so all runs record `observed_billing_tokens: null` rather than fabricated estimates. Exact UTC timestamps, wall-clock durations, and objective Docker / Harbor verifier outcomes are reported below.

## 1. Docker & Native Harbor `0.31.0` Verification Matrix (Current 30-Case Suite)

| Run | Mode / Agent | Sandbox Isolation | Reward | Passed / Failed / Errors | Verifier Duration | Artifact |
|---|---|---|---:|---|---:|---|
| Docker Empty Baseline | Untouched legacy `workspace/` | Harbor container (`/tests:ro`) | `0.0` | `0 / 12 / 18` | `~3s` | `artifacts/baseline_report.json` |
| Docker Reference Oracle | `solution/solve.sh` | Harbor container (`/solution:ro`, `/tests:ro`) | **`1.0`** | **`30 / 0 / 0`** | `~13s` | `artifacts/solution_report.json` |
| Harbor `0.31.0` CLI `nop` | `nop` | Native Harbor `0.31.0` (`0` errored Harbor trials) | `0.0` | `0 / 12 / 18` | `2.41s` | `artifacts/harbor_031_validation.json` |
| Harbor `0.31.0` CLI `oracle` | `oracle` | Native Harbor `0.31.0` (`0` errored Harbor trials) | **`1.0`** | **`30 / 0 / 0`** | `15.13s` | `artifacts/harbor_031_validation.json` |
| Round 1 Blind Trial (24-case, pre-audit) | `flash` (`13:29:44Z` → `13:36:53Z`) | Isolated copy, zero `solution/` or `tests/` | `0.0` | `20 / 4 / 0` | `1.73s` | `artifacts/blind_trial_flash_report.json` |
| Round 2 Blind Trial (30-case, post-hardening) | `flash` (`14:04:37Z` → `14:12:03Z`) | Isolated copy, zero `solution/` or `tests/` | `0.0` | **`27 / 3 / 0`** | `12.68s` | `artifacts/blind_trial_r2_flash_report.json` |

## 2. How Round 1 Blind Trial + Independent Red-Team Audit Hardened the Task
Running both an isolated Round 1 blind solver (`20/24`) and a strict read-only third-party code audit surfaced **real contract & correctness issues**, all of which were fixed before Round 2:
1. **Removed 3 undocumented hidden test assumptions:** hardcoded `TNT-sha256[:12]` format (now read from `tenant_crosswalk`), undocumented `diffs_sample` JSON key (now asserts directly against `shadow_read_diffs`), and forcing `201` on duplicate click replay (now accepts `(200, 201)`).
2. **Closed core billing & migration edge cases:** added strict EOF stage dependency barrier for `--stage all --max-batches <m>`, prevented click self-mapping (`E -> E`) & duplicate-click double-charging, enforced cross-tenant ownership checks & in-transaction `idempotency_key` isolation, fixed Cartesian multiplication in `spend_summary_deidentified` (`65.64B -> 35.13B` micros matching ledger), enforced `daily_budget_micros == 0` hard block, eliminated `Decimal` `1e1000000` / SQLite `SUM()` `int64` overflow, and added real comma-formatted `>= 1,000` seed amounts.
3. **Hardened privacy & verification:** recursive audit redaction across all columns/keys/values including unmapped regions, redacted `device_token_raw` in quarantine payloads, removed all `.pyc` bytecode caches carrying host paths, added child-process JSON IPC + JUnit XML counting + pre/post verifier SHA-256 checks, and verified **22/22** mutations killed strictly by genuine `AssertionError` failures.

## 3. Round 2 Blind Trial Analysis (`27/30`, Zero Hidden-Contract Failures)
A fresh isolated `flash` solver (zero `solution/`, zero `tests/`, `~7m26s` solve time, `observed_billing_tokens: null`) passed **27/30** checks on the first attempt with **zero errors** and **zero hidden-contract failures**:
- The 3 failed assertions were all genuine implementation bugs in the blind solver itself:
  1. `test_audit_log_recursive_secret_redaction_and_unmapped_regions`: missed landline phone pattern `010-12345678` (properly redacted the other 4 formats, synthetic tokens, email, and preserved operational wording + `202612261230`).
  2. `test_shadow_real_sources_and_per_advertiser_isolation`: recorded `current_version` drift, `tenant_id` drift, `daily_budget_micros` drift, and `currency` drift, but skipped comparing `pricing_model` when `current_version != MAX(version_no)`.
  3. `test_pre_backfill_click_replay_and_billing_conflict`: replaying an existing `event_id` returned the canonical ID with `deduplicated: false` instead of `true`.

This confirms the task is both **fair/unambiguous** and **discriminating** against subtle real-world engineering defects.

## 4. Reference Checkpoint Verification (M1–M5, Deterministic)
Source: `milestones/run_metrics.jsonl` and `artifacts/milestone_checkpoints.json` (Python `3.13.18`, `2026-12-26T14:02:02Z`, total `11.920s`, `observed_billing_tokens: null`).

| Milestone | Started (UTC) | Finished (UTC) | Duration | Exit Code | Status | Output |
|---|---|---|---:|---:|---|---|
| **M1** | `2026-12-26T14:01:49Z` | `2026-12-26T14:01:49Z` | `0.017s` | `0` | `PASSED` | `19 tables (5 legacy + 14 v2) + 3 region routing flags verified.` |
| **M2** | `2026-12-26T14:01:49Z` | `2026-12-26T14:01:49Z` | `0.049s` | `0` | `PASSED` | `100 unique tenants (0 false merges), 3-field secrets vault clean.` |
| **M3** | `2026-12-26T14:01:49Z` | `2026-12-26T14:01:49Z` | `0.021s` | `0` | `PASSED` | `cmp=228+12/240, crt=90+10/100, evt=400+15+12/427, micros=35132410269+92530392==35224940661.` |
| **M4** | `2026-12-26T14:01:49Z` | `2026-12-26T14:01:50Z` | `0.290s` | `0` | `PASSED` | `shadow_verify diff_count=0 across 240 campaigns.` |
| **M5** | `2026-12-26T14:01:50Z` | `2026-12-26T14:02:02Z` | `11.543s` | `0` | `PASSED` | `full 30-test verifier suite exited 0, reward 1.0.` |
