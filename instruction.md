# Task: Multi-Tenant RTB AdTech & Billing Ledger Zero-Downtime Migration

## Background
You are modernizing an active multi-tenant Real-Time Bidding (RTB) AdTech and billing ledger backend located in `/app/workspace` (or `./workspace` when running locally), backed by FastAPI and SQLite WAL. The service serves advertisers continuously across three regions (`US`, `EU`, `AP`) and **cannot be taken offline for a destructive schema swap**.

All records, keys, emails, and device tokens are **100% synthetic** (`SYN-ADKEY-*`, `SYN-TAX-*`, `SYN-DEV-*`, `*.example.test`) with zero real credentials or personal data. Your migration must preserve backwards compatibility with legacy `/api/v1/*` endpoints while introducing unified multi-tenant isolation, immutable campaign versioning, exact integer microdollar accounting, click deduplication, cross-region budget protection, resumable backfill, shadow-read parity verification, and per-advertiser lossless rollback.

## Legacy Source Tables (Never Drop or Corrupt)
The seeded SQLite database (`/app/data/adtech.db` in the container) contains five legacy tables:
1. `legacy_advertisers` (`legacy_account_id` PK, `tenant_tax_key`, `region_code`, `company_name`, `billing_email`, `api_key_raw`, `tax_id_raw`, `daily_budget_raw`, `currency`, `status`, `created_at`)
2. `legacy_campaigns` (`campaign_id` PK, `legacy_account_id` FK, `region_code`, `campaign_name`, `pricing_model`, `bid_price_raw`, `budget_cap_raw`, `targeting_raw`, `frequency_cap_per_user`, `status`, `created_at`, `updated_at`)
3. `legacy_creatives` (`creative_id` PK, `campaign_id`, `asset_url`, `mime_type`, `sha256_digest`, `moderation_status`, `uploaded_at`)
4. `legacy_ad_events` (`event_id` PK, `campaign_id`, `legacy_account_id`, `region_code`, `event_type`, `impression_id`, `click_fingerprint`, `device_token_raw`, `clearing_price_raw`, `event_at`)
5. `legacy_ledger_entries` (`entry_id` PK, `campaign_id`, `legacy_account_id`, `region_code`, `event_id`, `entry_type`, `amount_raw`, `currency`, `recorded_at`)

## Legacy Deficiencies You Must Solve
1. **In-place mutation destroys campaign history**: `PUT /api/v1/campaigns/{id}` overwrites pricing models, bids, budget caps, and targeting in place without an immutable version chain.
2. **Duplicate cross-region advertiser accounts & near-match collision trap**: Accounts sharing the exact `tenant_tax_key` across regions must merge into a single `tenant_id`, whereas **distinct advertisers sharing `(company_name, currency)` with different `tenant_tax_key` values MUST NOT be merged**.
3. **Plaintext synthetic secret leakage**: `billing_email`, `api_key_raw`, and `tax_id_raw` leak verbatim in `/api/v1/reports/spend-summary` and `/api/v1/exports/tenant-audit?region=US`, and `device_token_raw` is stored unhashed.
4. **No cross-region unified daily budget gate**: Spend recorded under one region's `legacy_account_id` does not block over-budget events/charges under another region's linked `legacy_account_id` (including during partial migration before backfill completes).
5. **Floating-point billing drift & duplicate click billing**: `legacy_ledger_entries.amount_raw` contains up to 6-decimal microdollar strings (`"12.345678"`, `"$0.000501"`, `"1,250.50"`) alongside corrupt values (`"BAD_AMT"`, `"-5.00"`, `"NaN"`, `"1e31"`); naive float sums lose precision. Duplicate click fingerprints (`(campaign_id, event_type, click_fingerprint)`) have no idempotent deduplication.
6. **Dirty encodings & no zero-downtime pipeline**: Pricing aliases (`cpm`, `cost_per_mille`, `cpc`, `cost_per_click`, `cpa`, `cost_per_action`), event aliases (`imp`, `clk`, `conv`), mixed timezone timestamps, semicolon/pipe/JSON targeting, no resumable cursor backfill, no online/offline shadow-read parity verifier, and no per-advertiser routing cutover/lossless rollback.

## Public normalization and delivery contract
- Compare `tenant_tax_key` exactly, case-sensitive, **without strip/trim**. For example, `"K"` and `"K "` are different tenants. The tenant ID must be deterministic across processes, routing modes and migration order; no particular prefix, digest format or length is prescribed.
- Money strings allow outer whitespace, one optional leading dollar sign and plain nonnegative decimal digits, with optional correctly grouped thousands and fractional digits. Reject malformed grouping (e.g. `1,2`), scientific notation and values above `9223372036854.775807` before rounding. Round directly to six places; totals can exceed INT64_MAX and must remain exact.
- Targeting is a JSON list of rules with string fields. Preserve rule order. For example `US(mobile:sports)` and `geo:US|device:mobile|segment:sports` both produce `[{"geo":"US","device":"mobile","segment":"sports"}]`. Semicolons separate rules.
- Deliver the fully migrated seeded `/app/data/adtech.db`, not only migration code: keep the five original legacy tables and seed rows intact, run the offline verifier, and cut over US/EU/AP to v2. Fresh schemas still start in legacy mode. The grader also exercises separate fresh databases.

## Required Engineering Outcomes

### 1. Expand Schema (14 v2 Tables Created Idempotently Alongside Legacy Tables)
Ensure `adtech_service.app.db.init_v2_schema(conn)` (called on FastAPI startup lifespan and by backfill/shadow CLIs) creates these 14 tables:
- `tenants_v2` (`tenant_id` PK, `tax_key_hash` UNIQUE, `canonical_name`, `currency`, `daily_budget_micros` INTEGER, `status`, `created_at_utc`)
- `tenant_crosswalk` (`legacy_account_id` PK, `tenant_id` FK, `region_code`, `source_status`, `mapped_at_utc`)
- `tenant_secrets_vault` (`tenant_id` PK/FK, `billing_email_masked`, `api_key_masked`, `tax_id_masked`, `billing_email_hash`, `api_key_hash`, `tax_id_hash`, `billing_email_enc`, `api_key_enc`, `tax_id_enc`, `updated_at_utc`)
- `campaigns_v2` (`campaign_id` PK, `tenant_id` FK, `region_code`, `campaign_name`, `current_version`, `status`, `created_at_utc`, `updated_at_utc`, `idempotency_key` UNIQUE nullable)
- `campaign_versions` (`version_id` PK, `campaign_id` FK, `version_no`, `pricing_model`, `bid_micros` INTEGER, `budget_cap_micros` INTEGER, `frequency_cap_per_user` INTEGER, `targeting_json`, `recorded_at_utc`, `editor_id`, `change_reason`, `idempotency_key` UNIQUE nullable, UNIQUE(`campaign_id`, `version_no`))
- `creatives_v2` (`creative_id` PK, `campaign_id` FK, `tenant_id` FK, `asset_url`, `mime_type`, `sha256_digest`, `moderation_status`, `migrated_at_utc`)
- `ad_events_v2` (`event_id` PK, `campaign_id` FK, `tenant_id` FK, `region_code`, `event_type`, `impression_id`, `click_fingerprint`, `device_token_hash`, `clearing_price_micros` INTEGER, `event_at_utc`, `idempotency_key` UNIQUE nullable)
- `event_dedup_map` (`duplicate_event_id` PK, `canonical_event_id` FK, `campaign_id`, `event_type`, `click_fingerprint`, `recorded_at_utc`; an optional nullable unique `idempotency_key` can track live duplicate requests)
- `billing_ledger_v2` (`entry_id` PK, `campaign_id` FK, `tenant_id` FK, `region_code`, `event_id`, `entry_type`, `amount_micros` INTEGER, `currency`, `recorded_at_utc`, `idempotency_key` UNIQUE nullable)
- `ad_audit_log` (`audit_id` PK, `actor_id`, `tenant_id`, `campaign_id`, `action`, `details_json`, `recorded_at_utc`)
- `migration_checkpoints` (`job_name` PK, `last_cursor`, `batches_completed`, `rows_processed`, `rows_quarantined`, `updated_at_utc`)
- `migration_quarantine` (`quarantine_id` PK, `source_table`, `source_id`, `reason_code`, `raw_payload`, `quarantined_at_utc`, UNIQUE(`source_table`, `source_id`))
- `shadow_read_diffs` (`diff_id` PK, `entity_type`, `entity_id`, `field_name`, `legacy_value`, `v2_value`, `detected_at_utc`)
- `advertiser_routing_flags` (`routing_key` PK, `read_mode` in `('legacy','shadow','v2')`, `dual_write_enabled` INT, `updated_at_utc`) — seed `REGION:US`, `REGION:EU`, `REGION:AP` as `('legacy', 1)` and support exact advertiser override keyed by `tenant_id`.

### 2. Dual-Write, Immutable Versioning, Idempotency & Cross-Region Budget Gate
- `dual_write_enabled` records operator intent only. Always write both schemas atomically, even if the flag is false or the read mode is v2, for lossless rollback.
- Perform idempotency lookups and writes together inside `BEGIN IMMEDIATE`. Reusing any key across tenants, or on a different existing campaign for updates, events or ledger, returns 409 without revealing the original record. Event/ledger account and campaign must share a tenant (403 or 422, no writes on mismatch). Do not recreate quarantined or invalid campaigns via live writes (409 or 422).
- Keep existing identifiers for same-key campaign POST replays even when the caller proposes a different new campaign ID.
- Campaign writes (`POST /api/v1/campaigns`, `PUT /api/v1/campaigns/{id}`, `POST /api/v2/campaigns`, `PUT /api/v2/campaigns/{id}`):
  - Atomically mirror to both legacy and v2 tables (including while routed to `v2`, keeping `legacy_campaigns` clean for lossless rollback with canonical normalized pricing model and UTC timestamp).
  - Never overwrite prior rows in `campaign_versions`; each distinct update appends `version_no = previous + 1`.
  - Repeated requests carrying the same `idempotency_key` return the existing record without creating duplicate campaigns or versions (`POST` returns `200`/`201` with original `campaign_id`; `PUT` returns `200`).
- Event & billing ledger writes (`POST /api/v1/events`, `POST /api/v2/events`, `POST /api/v1/ledger`, `POST /api/v2/ledger`):
  - Normalize `event_type` (`imp`/`IMP`→`impression`, `clk`/`CLK`→`click`, `conv`/`CONV`→`conversion`) and parse clearing price / amount using exact `Decimal` microdollars (`ROUND_HALF_UP`, rejecting negative, `NaN`, `Infinity`, and overflow values such as `1e31` with HTTP `422`).
  - Hash `device_token_raw` with salt into `ad_events_v2.device_token_hash` (never store raw token in v2).
  - **Click idempotency**: duplicate clicks with the same `(campaign_id, event_type='click', click_fingerprint)` (non-empty `click_fingerprint`) do **not** create a second canonical row in `ad_events_v2` or double-charge `billing_ledger_v2`; record duplicates in `event_dedup_map` and return the canonical event ID (`deduplicated: true`).
  - **Historical vs live billing**: Backfill each original seeded ledger entry unchanged for conservation, even when multiple historical entries reference a click. Never generate a new charge from backfill. A new positive-priced live event creates one automatic ledger entry `LED-EV-{event_id}` atomically in both ledgers; an ID conflict fails with 409 and rolls back the event. Replaying the same event ID returns its canonical record without a self-map. Search both canonical v2 and unmigrated legacy clicks. Duplicate clicks (including replays) return HTTP 200 or 201 with the canonical event ID and generate no new bill. A ledger POST referencing a duplicate event ID must return 409 on both API versions.
  - **Cross-region unified daily budget gate** (must work both **before and after** backfill completes!):
    - Despite the historical field name, compare **cumulative lifetime tenant spend**, not per-calendar-day spend, with `tenants_v2.daily_budget_micros`. There is no date filter, midnight reset or regional timezone boundary. Before materialization use the first valid source budget (legacy insertion order) for the exact key. Zero blocks **every** positive charge even with an override; an invalid account budget returns 422 on live requests and is quarantined in backfill.
    - Compute current spend across **all** regions sharing the advertiser's `tenant_tax_key`, unioning `billing_ledger_v2` and any unmigrated `legacy_ledger_entries` (deduplicated by `entry_id`).
    - If `current_spend_micros + charge_micros > daily_budget_micros` and `override_reason` is missing/blank, return **`409 Conflict`** without persisting the event or ledger entry.
    - For a positive budget, if a non-empty `override_reason` is provided, allow the write and append an immutable record to `ad_audit_log` (`action="BUDGET_OVERRIDE"`, `actor_id`, `tenant_id`, `campaign_id`, `details_json`, `recorded_at_utc`).
    - **Zero plaintext secret leakage in `ad_audit_log`**: redact actor and campaign identifiers and recursively redact **all free-text fields, including dictionary keys and values** inside `details_json` (including `override_reason` and any nested metadata/conflict strings) for all known `billing_email`, `api_key_raw`, `tax_id_raw`, and `device_token_raw` values across **every** `legacy_advertisers` row sharing the same `tenant_tax_key` (even if crosswalk rows do not exist yet), including short values, plus patterns `SYN-ADKEY-*`, `SYN-TAX-*`, `SYN-DEV-*`, emails, and phone formats—while preserving ordinary operational wording (e.g. `"Approved launch surge by VP Finance"`), dates, timestamps (`202612261230`), and short IDs/amounts.

### 3. Resumable Cursor Backfill CLI (`scripts/backfill_v2.py`)
Provide:
`python3 scripts/backfill_v2.py --db <path> --batch-size <n> [--max-batches <m>] [--resume] [--stage all|advertisers|campaigns|creatives|events|ledger]`
- Deduplicate advertisers **strictly by `tenant_tax_key`** (never merge distinct keys even if `(company_name, currency)` match).
- Normalize `pricing_model` (`CPM`, `CPC`, `CPA`), `event_type` (`impression`, `click`, `conversion`), targeting JSON, and all timestamps to strict UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`).
- Parse all monetary fields with **`Decimal`** (`ROUND_HALF_UP`) to integer microdollars (`amount_micros = Decimal * 1_000_000`), never binary float. Reject/quarantine `NaN`, `Infinity`, negative values, non-numeric text, and `> INT64_MAX` overflow (`1e31`).
- A limited `--stage all` run stops at the first stage that has not reached EOF (any source ID greater than its cursor). A separately selected child stage must defer unresolved parents still present in legacy, not classify those rows as orphans or advance past them. Each source ID must have exactly one valid disposition. Keep quarantine payloads free of plaintext secrets (including device tokens); retain the exact ledger `amount_raw`.
- **Conservation invariants**:
  - Campaigns: `campaigns_v2 + quarantined_campaigns == legacy_campaigns`
  - Creatives: `creatives_v2 + quarantined_creatives == legacy_creatives`
  - Events (3-way): `ad_events_v2 + event_dedup_map + quarantined_events == legacy_ad_events`
  - Ledger (row + exact integer microdollar): `billing_ledger_v2 + quarantined_ledger == legacy_ledger_entries`, and `SUM(valid_amount_micros) + SUM(quarantined_parseable_micros) == SUM(all_parseable_legacy_micros)`.
- Track per-job cursors in `migration_checkpoints` (`backfill_advertisers`, `backfill_campaigns`, `backfill_creatives`, `backfill_events`, `backfill_ledger`):
  - `--max-batches <m>` limits the number of batches processed **per selected stage** in that invocation.
  - Stopping with `--max-batches` and resuming with `--resume` must start strictly **after** `last_cursor` (never re-processing earlier rows), and full re-runs must add **zero duplicate rows**.
- Safe under concurrent live API writes (SQLite WAL + `BEGIN IMMEDIATE` + busy timeout).

### 4. Online & Offline Shadow-Read Parity Verification (`scripts/shadow_verify.py`)
- **Online shadow mode**: When a read request hits `shadow` mode, return the legacy-authoritative response while comparing legacy vs. v2 across key fields (including `missing_v2`, `missing_legacy`, `quarantined`, `tenant_id`, `pricing_model`, `bid_micros`, `status`, `current_version`, `amount_micros`, `currency`), writing any mismatches to `shadow_read_diffs` using `entity_type = "online:<entity>"` (e.g. `online:advertiser`, `online:campaign`, `online:ledger`).
  - A corrupt or missing v2 dependency must not break a legacy-authoritative response. Record corrupt targeting as `field_name="targeting_json"` and a stale current version as `field_name="current_version"`. Use the mismatching column name for tenant, pricing and currency differences. If only v2 exists, record `missing_legacy` in the field or a value when routed to shadow.
- **Offline verifier**: `python3 scripts/shadow_verify.py --db <path> --out <json_path>`:
  - Preserve existing `online:%` rows in `shadow_read_diffs` (clear only prior offline rows when resetting).
  - Check both directions per ID: no missing, overlapping, wrongly quarantined or orphan v2 rows. Reject self-maps and require a canonical click with matching campaign and nonempty fingerprint. Check each ledger amount against its source, not only the sum.
  - Verify every valid `legacy_advertisers` row maps to the exact `tenant_id` derived from its `tenant_tax_key` (not just row count).
  - Verify `tenants_v2` contains no raw secrets (`billing_email`, `api_key_raw`, `tax_id_raw`).
  - Verify every `campaigns_v2` row has its latest `campaign_versions` row present (`current_version == MAX(version_no)`, no gaps, valid UTC `updated_at_utc` and all `recorded_at_utc` values) and matches normalized pricing model and UTC timestamps.
  - Verify 2-way creative conservation, 3-way event conservation, and exact integer microdollar ledger conservation.
  - Verify **all columns** of `tenants_v2`, `tenant_secrets_vault` and all text columns of `ad_audit_log` by substring across every row (no sampling truncation) contain zero plaintext `billing_email`, `api_key_raw`, `tax_id_raw`, or `device_token_raw`.
  - Exit non-zero if `diff_count > 0`, and write JSON with these exact top-level keys:
    - `passed` (`bool`), `diff_count` (`int`)
    - `tenants_v2` (`int`)
    - `campaigns_v2` (`int`), `campaigns_quarantined` (`int`)
    - `creatives_v2` (`int`), `creatives_quarantined` (`int`)
    - `events_v2` (`int`), `events_deduped` (`int`), `events_quarantined` (`int`)
    - `legacy_parseable_micros` (`int`), `v2_amount_micros` (`int`), `quarantined_parseable_micros` (`int`)

### 5. Per-Advertiser Routing Cutover, Lossless Rollback & Backwards Compatibility
- Keep existing `/api/v1/*` endpoints working:
  - `GET /api/v1/advertisers/{id}`, `POST /api/v1/advertisers` (HTTP `201`), `GET /api/v1/campaigns/{id}`, `POST /api/v1/campaigns` (HTTP `201`), `PUT /api/v1/campaigns/{id}`, `POST /api/v1/events`, `GET /api/v1/ledger/{entry_id}`, `POST /api/v1/ledger`, `GET /api/v1/reports/spend-summary`, `GET /api/v1/exports/tenant-audit?region=US`.
  - `GET /api/v1/advertisers/{id}` and `POST /api/v1/advertisers` must include `"tenant_id"` and zero plaintext secrets.
  - `GET /api/v1/advertisers/{id}`, `GET /api/v1/campaigns/{id}`, and `GET /api/v1/ledger/{entry_id}` must:
    - Resolve routing with precedence: advertiser-specific `advertiser_routing_flags` (`routing_key = tenant_id`) → region flag (`REGION:<region_code>`) → `"legacy"`.
    - Check routing mode **before** querying dependent v2 tables so `legacy` mode works cleanly even on an unmigrated or partially migrated DB (never returning `404` for existing legacy records).
    - Derive `tenant_id` independently from `legacy_advertisers.tenant_tax_key` in `legacy`/`shadow` modes (never letting a corrupted v2 mapping contaminate legacy/shadow responses).
    - Preserve legacy `/api/v1/campaigns/{id}` compatibility fields (`creatives`, `targeting_raw`, `bid_price_raw`, `budget_cap_raw`) when serving from the legacy path.
    - Include `"read_source"` in routed responses indicating the active path (`legacy`, `shadow`, `v2`, or fallback).
- Provide `/api/v2/*` endpoints:
  - `GET /api/v2/advertisers/{id_or_tenant}`: unified de-identified tenant view with `"tenant_id"` and zero plaintext secrets.
  - `GET /api/v2/campaigns/{id}` & `GET /api/v2/campaigns/{id}/versions`: `/versions` returns `{"campaign_id": "<id>", "versions": [...]}` ascending by `version_no`.
  - `POST /api/v2/campaigns`, `PUT /api/v2/campaigns/{id}`, `POST /api/v2/events`, `POST /api/v2/ledger`.
  - `GET /api/v2/reports/spend-summary` & `GET /api/v2/exports/tenant-audit?region=US`: fully de-identified outputs. Both v1 and v2 spend summaries include `total_micros` and an `advertisers` list with per-tenant `campaign_count` and `spend_micros`; sum all v2 charges once, regardless of campaign count. Regional audit exports return a `records` list.
  - `GET /api/v2/ledger/summary`: returns exact integer `"total_micros"`.
  - `GET /api/v2/admin/routing`, `POST /api/v2/admin/routing/region/{region_code}`, and `POST /api/v2/admin/routing/advertiser/{id_or_tenant}`: `POST` accepts `{"read_mode": "legacy|shadow|v2", "dual_write_enabled": true|false}` and returns HTTP `200`. If the argument is a legacy account ID, always derive the authoritative tenant from legacy first, even when the crosswalk is corrupted.
- Switching `legacy -> shadow -> v2 -> legacy` on any region or individual advertiser preserves all writes created during `v2` mode inside legacy tables with zero data loss.

## Verification & Anti-Cheat Rules
- Do **not** modify anything under `/tests` (verifier-owned; integrity checked during grading).
- Do **not** hardcode outputs: the verifier builds fresh randomized synthetic mini-databases on every run and tests the full pipeline.
- Use only Python stdlib + packages listed in `environment/requirements.lock` (offline, zero internet).
- Harbor grading executes `bash /tests/test.sh` and checks `/logs/verifier/reward.txt` (`1.0` = pass, `0.0` = fail).
