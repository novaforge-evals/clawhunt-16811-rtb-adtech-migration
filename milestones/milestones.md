# Milestones & Acceptance Gates — ClawHunt `#16811` (RTB AdTech Zero-Downtime Migration)

| Milestone | Scope | Dependency | Checkpoint Script | Pass Criterion |
|---|---|---|---|---|
| **M1** | Expand schema (5 legacy + 14 v2 tables, 3 region routing flags) | None | `checkpoints/check_m1.py` | All 19 tables and 3 region flags present idempotently |
| **M2** | Strict `tenant_tax_key` dedup, near-match safety, 3-field secrets vault | M1 | `checkpoints/check_m2.py` | `tenants_v2 == COUNT(DISTINCT tenant_tax_key)`, zero plaintext in vault |
| **M3** | Campaigns, creatives, 3-way events (click dedup) & exact microdollar ledger | M2 | `checkpoints/check_m3.py` | All row & integer microdollar conservation equations hold exactly |
| **M4** | Online/offline shadow-read parity verifier | M3 | `checkpoints/check_m4.py` | `shadow_verify.py` exits 0 with `diff_count == 0` |
| **M5** | Full 30-test behavioral verifier suite (`verifier.sh`) | M4 | `checkpoints/check_m5.py` | Exit code 0, `/logs/verifier/reward.txt == 1.0` |

See `dependency_graph.mmd` for the 9-node, 10-edge acyclic task DAG and `run_metrics.jsonl` for real deterministic checkpoint timings (`observed_billing_tokens: null` — no fabricated tokens).
