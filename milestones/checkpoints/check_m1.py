"""M1 checkpoint: verify 19 tables (5 legacy + 14 v2) and 3 seeded regional routing flags."""
from __future__ import annotations

import sqlite3
import sys

REQUIRED = {
    "legacy_advertisers", "legacy_campaigns", "legacy_creatives", "legacy_ad_events", "legacy_ledger_entries",
    "tenants_v2", "tenant_crosswalk", "tenant_secrets_vault", "campaigns_v2", "campaign_versions",
    "creatives_v2", "ad_events_v2", "event_dedup_map", "billing_ledger_v2", "ad_audit_log",
    "migration_checkpoints", "migration_quarantine", "shadow_read_diffs", "advertiser_routing_flags",
}


def main() -> None:
    db = sys.argv[1]
    conn = sqlite3.connect(db)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    missing = REQUIRED - tables
    assert not missing, f"Missing tables: {sorted(missing)}"
    flags = conn.execute("SELECT COUNT(*) FROM advertiser_routing_flags WHERE routing_key IN ('REGION:US','REGION:EU','REGION:AP')").fetchone()[0]
    conn.close()
    assert flags == 3, f"Expected 3 region routing flags, got {flags}"
    print("M1 CHECKPOINT PASSED: 19 tables (5 legacy + 14 v2) + 3 region routing flags verified.")


if __name__ == "__main__":
    main()
