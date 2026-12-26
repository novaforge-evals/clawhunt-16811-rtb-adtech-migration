# Mutation Testing Report — ClawHunt `#16811` RTB AdTech (22 Mutants)

- **Total Mutants:** 22
- **Killed (Behavioral Assertions Only):** 22
- **Survived / Invalid:** 0
- **Kill Rate:** 100.0%
- **Total Duration:** 41.65s

| Mutant ID | Target File | Status | Caught By |
|---|---|---|---|
| `M01_overwrite_version_no` | `adtech_service/app/migration_repo.py` | **KILLED** | `test_immutable_campaign_version_chain_and_idempotency` |
| `M02_break_tenant_dedup` | `scripts/backfill_v2.py` | **KILLED** | `test_tenant_dedup_and_crosswalk` |
| `M03_false_merge_near_match` | `scripts/backfill_v2.py` | **KILLED** | `test_tenant_dedup_and_crosswalk` |
| `M04_silent_drop_orphan_creative` | `scripts/backfill_v2.py` | **KILLED** | `test_campaign_and_creative_conservation` |
| `M05_silent_drop_invalid_campaign` | `scripts/backfill_v2.py` | **KILLED** | `test_campaign_and_creative_conservation` |
| `M06_skip_click_dedup_backfill` | `scripts/backfill_v2.py` | **KILLED** | `test_event_three_way_conservation_and_click_dedup` |
| `M07_break_checkpoint_resume` | `scripts/backfill_v2.py` | **KILLED** | `test_resumable_checkpoint_paused_and_resumed` |
| `M08_float_microdollar_drift` | `adtech_service/app/normalizers.py` | **KILLED** | `test_ledger_exact_microdollar_conservation` |
| `M09_allow_negative_amount` | `adtech_service/app/normalizers.py` | **KILLED** | `test_campaign_and_creative_conservation` |
| `M10_leak_device_token_plaintext` | `scripts/backfill_v2.py` | **KILLED** | `test_device_tokens_hashed_in_v2` |
| `M11_leak_api_key_in_vault` | `scripts/backfill_v2.py` | **KILLED** | `test_vault_and_all_exports_zero_plaintext_secrets` |
| `M12_leak_email_in_spend_summary` | `adtech_service/app/migration_repo.py` | **KILLED** | `test_vault_and_all_exports_zero_plaintext_secrets` |
| `M13_leak_tax_id_in_tenant_audit` | `adtech_service/app/migration_repo.py` | **KILLED** | `test_vault_and_all_exports_zero_plaintext_secrets` |
| `M14_bypass_budget_gate_409` | `adtech_service/app/safety.py` | **KILLED** | `test_cross_region_budget_gate_and_live_click_dedup` |
| `M15_skip_pre_backfill_legacy_spend` | `adtech_service/app/safety.py` | **KILLED** | `test_pre_backfill_cross_region_budget_gate` |
| `M16_disable_campaign_create_idempotency` | `adtech_service/app/migration_repo.py` | **KILLED** | `test_immutable_campaign_version_chain_and_idempotency` |
| `M17_disable_live_click_dedup` | `adtech_service/app/migration_repo.py` | **KILLED** | `test_cross_region_budget_gate_and_live_click_dedup` |
| `M18_pollute_shadow_with_wrong_tenant` | `adtech_service/app/migration_repo.py` | **KILLED** | `test_shadow_real_sources_and_per_advertiser_isolation` |
| `M19_skip_online_shadow_diff_write` | `adtech_service/app/migration_repo.py` | **KILLED** | `test_shadow_real_sources_and_per_advertiser_isolation` |
| `M20_wipe_online_diffs_in_offline_shadow` | `scripts/shadow_verify.py` | **KILLED** | `test_shadow_verify_catches_drifts_and_preserves_online_diffs` |
| `M21_skip_audit_recursive_redaction` | `adtech_service/app/migration_repo.py` | **KILLED** | `test_audit_log_recursive_secret_redaction_and_unmapped_regions` |
| `M22_break_legacy_route_wrong_source` | `adtech_service/app/migration_repo.py` | **KILLED** | `test_pure_unmigrated_legacy_reads_never_404` |
