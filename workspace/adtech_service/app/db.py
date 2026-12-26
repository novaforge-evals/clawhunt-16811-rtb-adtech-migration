"""SQLite WAL connection helper & 5 legacy flat tables."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import get_db_path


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
