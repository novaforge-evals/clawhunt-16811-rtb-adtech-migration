# Multi-Tenant RTB AdTech & Billing Ledger Zero-Downtime Migration (`clawhunt-16811`)

An original **Harbor `0.31.0`** ultra-long-horizon backend engineering benchmark task created by `NovaForgeStudio` (Apache-2.0, including explicit AI model training, evaluation, and adaptation rights).

## Overview
- **Domain:** Real-Time Bidding (RTB) AdTech & Multi-Tenant Billing Ledger
- **Type:** Zero-downtime large-scale migration and upgrade (`5 legacy tables → 14 v2 tables`)
- **Core Challenges:** Cross-region `tenant_tax_key` deduplication (with same-name/currency near-match collision traps), immutable campaign version chains, 3-field secrets vault + recursive audit redaction (including unmapped regions), click fingerprint idempotency, exact integer `Decimal` microdollar accounting (rejecting `NaN`/`Infinity`/`1e31`), pre/post-backfill cross-region daily budget hard gate (`409 Conflict`), resumable cursor backfill safe under live concurrent writes, online + offline shadow-read parity verification, and per-advertiser routing cutover with lossless rollback.
- **Data Policy:** 100% deterministic synthetic data (`environment/seed_data.py`), zero real credentials or PII.

## Repository Structure
```text
├── task.toml                       # Harbor 0.31.0 manifest (timeout_sec=300.0, network_mode="no-network")
├── instruction.md                  # Explicit, unambiguous task & API contract specification
├── LICENSE / PROVENANCE.md         # Apache-2.0 + AI training grant + 23 pinned dependency SPDX list
├── environment/                    # Clean Docker context (NO solution/ or tests/ copied in)
│   ├── Dockerfile                  # Pinned python:3.13-slim digest, non-root USER app
│   ├── docker-compose.yml
│   ├── requirements.lock
│   ├── seed_data.py
│   └── workspace/                  # Untouched legacy baseline copy (byte-identical to workspace/)
├── workspace/                      # Untouched legacy FastAPI RTB service (5 legacy tables)
├── solution/
│   ├── solve.sh                    # Idempotent Harbor Oracle applier
│   └── patch_files/                # Reference v2 implementation + backfill_v2.py + shadow_verify.py
├── tests/
│   ├── test.sh / verifier.sh       # Harbor verifier (explicitly validates reward.txt writes)
│   ├── test_outputs.py             # 30 behavioral tests (lifespan-managed, zero secret sampling)
│   └── mutation/                   # 22 targeted semantic mutants (behavioral assertion kills only)
├── milestones/                     # M1–M5 breakdown, 9-node acyclic Mermaid DAG, checkpoints & telemetry
├── audit/                          # 6-check anti-cheat harness & blind-trial dry-run log
├── scripts/                        # Repro, milestone runner, DAG validator & provenance scanner
└── artifacts/                      # Real Docker, Harbor 0.31.0, blind-trial, repro & provenance outputs
```

## Verification Summary (Real Executed Results)
| Check | Result | Evidence |
|---|---|---|
| Docker Empty Baseline (30-case) | `reward = 0.0` (`0 passed / 12 failed / 18 pytest errors`) | `artifacts/baseline_report.json`, `artifacts/docker_empty_run.log` |
| Docker Reference Oracle (30-case) | **`reward = 1.0`** (`30 passed / 0 failed / 0 pytest errors`) | `artifacts/solution_report.json`, `artifacts/docker_oracle_run.log` |
| Native Harbor `0.31.0` CLI (30-case) | **`nop = 0.0`** (`12 failed, 18 errors in 2.41s`), **`oracle = 1.0`** (`30 passed in 15.13s`); **0 errored Harbor trials** for each | `artifacts/harbor_031_validation.json` |
| Round 1 Blind Trial (`flash`, historical 24-case) | `reward = 0.0` (`20/24`, caught 3 hidden contract assumptions + 1 phone leak) | `artifacts/blind_trial_flash_report.json`, `audit/dry_run_log.md` |
| Round 2 Blind Trial (`flash`, current 30-case) | `reward = 0.0` (**`27/30`**, `0` errors, 0 hidden-contract failures; 3 real solver bugs caught) | `artifacts/blind_trial_r2_flash_report.json`, `audit/dry_run_log.md` |
| Semantic Mutation Testing | **`22/22 killed (100.0%)`** — genuine `AssertionError` kills only | `tests/mutation/mutation_summary.md` |
| Anti-Cheat Audit | **`6/6 confirmed`** (`AC01`–`AC04` rejected, `AC05` disposable copy integrity change detected, `AC06` Docker image clean) | `audit/anti_cheat_audit.md` |
| Milestones & DAG | **`5/5 PASSED` (`11.920s`)**, 9 nodes / 10 edges acyclic DAG | Timing: `artifacts/milestone_checkpoints.json`; graph: `artifacts/milestone_validation.json` |
| Determinism & Repro | Dual cold-start SHA-256 verified | `artifacts/repro_check.log` |
| Provenance & Leak Scan | `issue_hits = 0`, `dockerfile_answer_leaks = []`, zero `.pyc`, `workspace_env_sync = true`, `passed = true` | `artifacts/provenance_scan.json` |

### Scope & Design Notes
- The verifier runs the candidate app in a child interpreter with JSON IPC, validates verifier file SHA-256 before/after pytest, and counts outcomes from JUnit XML (process separation, not an OS sandbox).
- `environment/docker-compose.yml` is for local `docker compose -f environment/docker-compose.yml up`; Harbor `0.31.0` builds directly from `environment/Dockerfile`.
- The fixture vault uses reversible obfuscation with a public synthetic salt (`harbor-adtech-synthetic-salt-v1`), not production encryption. Budget enforcement uses cumulative cross-region spend (`billing_ledger_v2` union unmigrated `legacy_ledger_entries`) with no calendar-day reset.

## Quick Verification Commands
```bash
# 1. Build clean Harbor agent image
docker build -t clawhunt-p16811-env:latest environment

# 2. Run native Harbor 0.31.0 nop & oracle evaluations
harbor run -p . -a nop
harbor run -p . -a oracle

# 3. Run 30-test suite, 22-mutant suite, 6-check anti-cheat, milestones, repro & provenance scans
export PYTHONDONTWRITEBYTECODE=1
tmp=$(mktemp -d)
cp -R workspace "$tmp/workspace"
python3 environment/seed_data.py --db "$tmp/adtech.db"
bash solution/solve.sh --workspace "$tmp/workspace" --db "$tmp/adtech.db"
ADTECH_DELIVERY_DB="$tmp/adtech.db" bash tests/verifier.sh --workspace "$tmp/workspace" --reward "$tmp/reward.txt"
python3 tests/mutation/mutation_runner.py
bash audit/run_anticheat_checks.sh
python3 scripts/run_dry_run_milestones.py
python3 scripts/validate_milestones.py --dir milestones --out artifacts/milestone_validation.json
bash scripts/check_repro.sh
python3 scripts/scan_provenance.py --out artifacts/provenance_scan.json
```
