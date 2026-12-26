"""SQLite WAL connection helper & idempotent v1+v2 schema initializer (5 legacy + 14 v2 tables)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import get_db_path
from .normalizers import now_utc_iso


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_legacy_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS legacy_advertisers (
            legacy_account_id TEXT PRIMARY KEY,
            tenant_tax_key TEXT NOT NULL,
            region_code TEXT NOT NULL,
            company_name TEXT NOT NULL,
            billing_email TEXT NOT NULL,
            api_key_raw TEXT NOT NULL,
            tax_id_raw TEXT NOT NULL,
            daily_budget_raw TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS legacy_campaigns (
            campaign_id TEXT PRIMARY KEY,
            legacy_account_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            campaign_name TEXT NOT NULL,
            pricing_model TEXT NOT NULL,
            bid_price_raw TEXT NOT NULL,
            budget_cap_raw TEXT NOT NULL,
            targeting_raw TEXT NOT NULL DEFAULT '[]',
            frequency_cap_per_user INTEGER NOT NULL DEFAULT 3,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (legacy_account_id) REFERENCES legacy_advertisers(legacy_account_id)
        );

        CREATE TABLE IF NOT EXISTS legacy_creatives (
            creative_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            asset_url TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            sha256_digest TEXT NOT NULL,
            moderation_status TEXT NOT NULL DEFAULT 'approved',
            uploaded_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS legacy_ad_events (
            event_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            legacy_account_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            event_type TEXT NOT NULL,
            impression_id TEXT NOT NULL,
            click_fingerprint TEXT NOT NULL DEFAULT '',
            device_token_raw TEXT NOT NULL,
            clearing_price_raw TEXT NOT NULL,
            event_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS legacy_ledger_entries (
            entry_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            legacy_account_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            event_id TEXT NOT NULL DEFAULT '',
            entry_type TEXT NOT NULL DEFAULT 'spend',
            amount_raw TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            recorded_at TEXT NOT NULL
        );
        """
    )
    conn.commit()


def init_v2_schema(conn: sqlite3.Connection) -> None:
    init_legacy_tables(conn)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tenants_v2 (
            tenant_id TEXT PRIMARY KEY,
            tax_key_hash TEXT NOT NULL UNIQUE,
            canonical_name TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            daily_budget_micros INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            created_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tenant_crosswalk (
            legacy_account_id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            source_status TEXT NOT NULL DEFAULT 'active',
            mapped_at_utc TEXT NOT NULL,
            FOREIGN KEY (tenant_id) REFERENCES tenants_v2(tenant_id)
        );

        CREATE TABLE IF NOT EXISTS tenant_secrets_vault (
            tenant_id TEXT PRIMARY KEY,
            billing_email_masked TEXT NOT NULL,
            api_key_masked TEXT NOT NULL,
            tax_id_masked TEXT NOT NULL,
            billing_email_hash TEXT NOT NULL,
            api_key_hash TEXT NOT NULL,
            tax_id_hash TEXT NOT NULL,
            billing_email_enc TEXT NOT NULL,
            api_key_enc TEXT NOT NULL,
            tax_id_enc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            FOREIGN KEY (tenant_id) REFERENCES tenants_v2(tenant_id)
        );

        CREATE TABLE IF NOT EXISTS campaigns_v2 (
            campaign_id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            campaign_name TEXT NOT NULL,
            current_version INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            idempotency_key TEXT UNIQUE,
            FOREIGN KEY (tenant_id) REFERENCES tenants_v2(tenant_id)
        );

        CREATE TABLE IF NOT EXISTS campaign_versions (
            version_id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            version_no INTEGER NOT NULL,
            pricing_model TEXT NOT NULL,
            bid_micros INTEGER NOT NULL,
            budget_cap_micros INTEGER NOT NULL,
            frequency_cap_per_user INTEGER NOT NULL,
            targeting_json TEXT NOT NULL DEFAULT '[]',
            recorded_at_utc TEXT NOT NULL,
            editor_id TEXT NOT NULL,
            change_reason TEXT NOT NULL,
            idempotency_key TEXT UNIQUE,
            UNIQUE(campaign_id, version_no),
            FOREIGN KEY (campaign_id) REFERENCES campaigns_v2(campaign_id)
        );

        CREATE TABLE IF NOT EXISTS creatives_v2 (
            creative_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            asset_url TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            sha256_digest TEXT NOT NULL,
            moderation_status TEXT NOT NULL,
            migrated_at_utc TEXT NOT NULL,
            FOREIGN KEY (campaign_id) REFERENCES campaigns_v2(campaign_id),
            FOREIGN KEY (tenant_id) REFERENCES tenants_v2(tenant_id)
        );

        CREATE TABLE IF NOT EXISTS ad_events_v2 (
            event_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            event_type TEXT NOT NULL,
            impression_id TEXT NOT NULL,
            click_fingerprint TEXT NOT NULL DEFAULT '',
            device_token_hash TEXT NOT NULL,
            clearing_price_micros INTEGER NOT NULL,
            event_at_utc TEXT NOT NULL,
            idempotency_key TEXT UNIQUE,
            FOREIGN KEY (campaign_id) REFERENCES campaigns_v2(campaign_id),
            FOREIGN KEY (tenant_id) REFERENCES tenants_v2(tenant_id)
        );

        CREATE TABLE IF NOT EXISTS event_dedup_map (
            duplicate_event_id TEXT PRIMARY KEY,
            canonical_event_id TEXT NOT NULL,
            campaign_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            click_fingerprint TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL,
            FOREIGN KEY (canonical_event_id) REFERENCES ad_events_v2(event_id)
        );

        CREATE TABLE IF NOT EXISTS billing_ledger_v2 (
            entry_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            event_id TEXT NOT NULL DEFAULT '',
            entry_type TEXT NOT NULL,
            amount_micros INTEGER NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            recorded_at_utc TEXT NOT NULL,
            idempotency_key TEXT UNIQUE,
            FOREIGN KEY (campaign_id) REFERENCES campaigns_v2(campaign_id),
            FOREIGN KEY (tenant_id) REFERENCES tenants_v2(tenant_id)
        );

        CREATE TABLE IF NOT EXISTS ad_audit_log (
            audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            campaign_id TEXT NOT NULL,
            action TEXT NOT NULL,
            details_json TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS migration_checkpoints (
            job_name TEXT PRIMARY KEY,
            last_cursor TEXT NOT NULL,
            batches_completed INTEGER NOT NULL DEFAULT 0,
            rows_processed INTEGER NOT NULL DEFAULT 0,
            rows_quarantined INTEGER NOT NULL DEFAULT 0,
            updated_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS migration_quarantine (
            quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_table TEXT NOT NULL,
            source_id TEXT NOT NULL,
            reason_code TEXT NOT NULL,
            raw_payload TEXT NOT NULL,
            quarantined_at_utc TEXT NOT NULL,
            UNIQUE(source_table, source_id)
        );

        CREATE TABLE IF NOT EXISTS shadow_read_diffs (
            diff_id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            field_name TEXT NOT NULL,
            legacy_value TEXT,
            v2_value TEXT,
            detected_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS advertiser_routing_flags (
            routing_key TEXT PRIMARY KEY,
            read_mode TEXT NOT NULL CHECK(read_mode IN ('legacy', 'shadow', 'v2')),
            dual_write_enabled INTEGER NOT NULL DEFAULT 1,
            updated_at_utc TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_cmp_v2_tenant ON campaigns_v2(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_cmp_v2_region ON campaigns_v2(region_code);
        CREATE INDEX IF NOT EXISTS idx_cmp_ver_cid ON campaign_versions(campaign_id, version_no);
        CREATE INDEX IF NOT EXISTS idx_ev_v2_click ON ad_events_v2(campaign_id, event_type, click_fingerprint);
        CREATE INDEX IF NOT EXISTS idx_ledger_v2_tenant ON billing_ledger_v2(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_tenant_cw_tid ON tenant_crosswalk(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_ad_audit_tid ON ad_audit_log(tenant_id);
        """
    )
    # Older installations only stored keys on canonical events.
    conn.execute("BEGIN IMMEDIATE")
    if "idempotency_key" not in {r[1] for r in conn.execute("PRAGMA table_info(event_dedup_map)")}:
        conn.execute("ALTER TABLE event_dedup_map ADD COLUMN idempotency_key TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_dup_idem ON event_dedup_map(idempotency_key)")
    now = now_utc_iso()
    for reg in ("US", "EU", "AP"):
        conn.execute(
            """
            INSERT OR IGNORE INTO advertiser_routing_flags (routing_key, read_mode, dual_write_enabled, updated_at_utc)
            VALUES (?, 'legacy', 1, ?)
            """,
            (f"REGION:{reg}", now),
        )
    conn.commit()
