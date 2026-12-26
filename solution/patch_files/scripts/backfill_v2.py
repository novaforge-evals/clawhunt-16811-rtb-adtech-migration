"""Resumable cursor-based zero-downtime backfill CLI (5 legacy -> 14 v2 tables, exact microdollars & click dedup)."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adtech_service.app.config import get_secret_salt  # noqa: E402
from adtech_service.app.db import get_connection, init_v2_schema  # noqa: E402
from adtech_service.app.safety import first_valid_budget
from adtech_service.app.normalizers import (  # noqa: E402
    mask_email,
    mask_secret_token,
    normalize_event_type,
    normalize_pricing_model,
    normalize_utc_timestamp,
    now_utc_iso,
    obfuscate_vault_value,
    parse_amount_micros,
    parse_targeting,
    salted_hash,
    redact_audit_payload,
)


def _get_checkpoint(conn: sqlite3.Connection, job_name: str, resume: bool) -> tuple[str, int, int, int]:
    if not resume:
        return "", 0, 0, 0
    row = conn.execute(
        "SELECT last_cursor, batches_completed, rows_processed, rows_quarantined FROM migration_checkpoints WHERE job_name = ?",
        (job_name,),
    ).fetchone()
    if not row:
        return "", 0, 0, 0
    return row["last_cursor"], int(row["batches_completed"]), int(row["rows_processed"]), int(row["rows_quarantined"])


def _save_checkpoint(conn: sqlite3.Connection, job_name: str, cursor: str, batches: int, processed: int, quarantined: int) -> None:
    conn.execute(
        """
        INSERT INTO migration_checkpoints (job_name, last_cursor, batches_completed, rows_processed, rows_quarantined, updated_at_utc)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(job_name) DO UPDATE SET
            last_cursor = excluded.last_cursor,
            batches_completed = excluded.batches_completed,
            rows_processed = excluded.rows_processed,
            rows_quarantined = excluded.rows_quarantined,
            updated_at_utc = excluded.updated_at_utc
        """,
        (job_name, cursor, batches, processed, quarantined, now_utc_iso()),
    )


def _quarantine(conn: sqlite3.Connection, source_table: str, source_id: str, reason_code: str, raw_row: dict) -> None:
    # Only amount_raw must remain byte-for-byte recoverable for conservation.
    known = [raw_row.get(k) for k in ("billing_email", "api_key_raw", "tax_id_raw", "device_token_raw")]
    payload = redact_audit_payload(raw_row, known)
    if "amount_raw" in raw_row:
        payload["amount_raw"] = raw_row["amount_raw"]
    conn.execute(
        """
        INSERT INTO migration_quarantine (source_table, source_id, reason_code, raw_payload, quarantined_at_utc)
        VALUES (?, ?, ?, ?, ?)
        """,
        (source_table, source_id, reason_code, json.dumps(payload, ensure_ascii=False), now_utc_iso()),
    )


SOURCES = {
    "advertisers": ("legacy_advertisers", "legacy_account_id"),
    "campaigns": ("legacy_campaigns", "campaign_id"),
    "creatives": ("legacy_creatives", "creative_id"),
    "events": ("legacy_ad_events", "event_id"),
    "ledger": ("legacy_ledger_entries", "entry_id"),
}


class PendingParent(Exception):
    """The parent exists but its stage has not committed a disposition yet."""


def _require_resolved(conn, stage, key):
    table, pk = SOURCES[stage]
    if conn.execute(f"SELECT 1 FROM {table} WHERE {pk}=?", (key,)).fetchone() and not conn.execute(
        "SELECT 1 FROM migration_quarantine WHERE source_table=? AND source_id=?", (table, key)
    ).fetchone():
        raise PendingParent


def _run_stage(conn, stage, salt, batch_size, max_batches, resume):
    table, pk = SOURCES[stage]
    job = "backfill_" + stage
    cursor, batches, processed, quarantined = _get_checkpoint(conn, job, resume)
    start = batches
    while max_batches is None or batches - start < max_batches:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE {pk} > ? ORDER BY {pk} LIMIT ?", (cursor, batch_size)
            ).fetchall()
            if not rows:
                conn.commit()
                break
            good = 0
            for row in rows:
                # A full replay can repair older false-orphan decisions. Any
                # pending parent rolls the entire batch back, including deletes.
                conn.execute("DELETE FROM migration_quarantine WHERE source_table=? AND source_id=?", (table, row[pk]))
                _migrate_row(conn, stage, dict(row), salt)
                bad = conn.execute("SELECT 1 FROM migration_quarantine WHERE source_table=? AND source_id=?",
                                   (table, row[pk])).fetchone()
                if bad is None:
                    good += 1
            _save_checkpoint(conn, job, rows[-1][pk], batches + 1, processed + good, quarantined + len(rows) - good)
            conn.commit()
        except PendingParent:
            conn.rollback()
            break
        except Exception:
            conn.rollback()
            raise
        cursor = rows[-1][pk]
        batches += 1
        processed += good
        quarantined += len(rows) - good
    eof = not conn.execute(f"SELECT 1 FROM {table} WHERE {pk} > ? LIMIT 1", (cursor,)).fetchone()
    return {"job": job, "batches_completed": batches, "processed": processed,
            "quarantined": quarantined, "last_cursor": cursor, "eof": eof}


def _migrate_row(conn, stage, d, salt):
    now = now_utc_iso()
    if stage == "advertisers":
        lacc = d["legacy_account_id"]
        tk_hash = salted_hash(d["tenant_tax_key"], salt)
        tid = f"TNT-{tk_hash[:12].upper()}"
        if parse_amount_micros(d["daily_budget_raw"]) is None:
            _quarantine(conn, "legacy_advertisers", lacc, "INVALID_BUDGET", d)
            return
        budget_micros = first_valid_budget(conn, d["tenant_tax_key"])
        created_utc = normalize_utc_timestamp(d["created_at"]) or now
        conn.execute(
            """
            INSERT OR IGNORE INTO tenants_v2
            (tenant_id, tax_key_hash, canonical_name, currency, daily_budget_micros, status, created_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (tid, tk_hash, d["company_name"], d["currency"], budget_micros, d["status"], created_utc),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO tenant_crosswalk
            (legacy_account_id, tenant_id, region_code, source_status, mapped_at_utc)
            VALUES (?, ?, ?, ?, ?)
            """,
            (lacc, tid, d["region_code"], d["status"], now),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO tenant_secrets_vault
            (tenant_id, billing_email_masked, api_key_masked, tax_id_masked, billing_email_hash, api_key_hash, tax_id_hash, billing_email_enc, api_key_enc, tax_id_enc, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                mask_email(d["billing_email"]),
                mask_secret_token(d["api_key_raw"]),
                mask_secret_token(d["tax_id_raw"]),
                salted_hash(d["billing_email"], salt),
                salted_hash(d["api_key_raw"], salt),
                salted_hash(d["tax_id_raw"], salt),
                obfuscate_vault_value(d["billing_email"], salt),
                obfuscate_vault_value(d["api_key_raw"], salt),
                obfuscate_vault_value(d["tax_id_raw"], salt),
                now,
            ),
        )
        return

    if stage == "campaigns":
        cid = d["campaign_id"]
        cw = conn.execute("SELECT tenant_id FROM tenant_crosswalk WHERE legacy_account_id = ?", (d["legacy_account_id"],)).fetchone()
        if not cw:
            _require_resolved(conn, "advertisers", d["legacy_account_id"])
            _quarantine(conn, "legacy_campaigns", cid, "MISSING_TENANT", d)
            return
        pm = normalize_pricing_model(d["pricing_model"])
        if not pm:
            _quarantine(conn, "legacy_campaigns", cid, "INVALID_PRICING_MODEL", d)
            return
        bid = parse_amount_micros(d["bid_price_raw"])
        cap = parse_amount_micros(d["budget_cap_raw"])
        if bid is None or cap is None:
            _quarantine(conn, "legacy_campaigns", cid, "INVALID_MONETARY_VALUE", d)
            return
        c_utc = normalize_utc_timestamp(d["created_at"])
        u_utc = normalize_utc_timestamp(d["updated_at"])
        if not c_utc or not u_utc:
            _quarantine(conn, "legacy_campaigns", cid, "INVALID_TIMESTAMP", d)
            return
        tgt, ok_t = parse_targeting(d["targeting_raw"])
        if not ok_t:
            _quarantine(conn, "legacy_campaigns", cid, "INVALID_TARGETING", d)
            return
        tgt_json = json.dumps(tgt, ensure_ascii=False)
        conn.execute(
            """
            INSERT OR IGNORE INTO campaigns_v2
            (campaign_id, tenant_id, region_code, campaign_name, current_version, status, created_at_utc, updated_at_utc)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (cid, cw["tenant_id"], d["region_code"], d["campaign_name"], d["status"], c_utc, u_utc),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO campaign_versions
            (campaign_id, version_no, pricing_model, bid_micros, budget_cap_micros, frequency_cap_per_user, targeting_json, recorded_at_utc, editor_id, change_reason)
            VALUES (?, 1, ?, ?, ?, ?, ?, ?, 'backfill', 'initial-migration')
            """,
            (cid, pm, bid, cap, int(d["frequency_cap_per_user"]), tgt_json, u_utc),
        )
        return

    if stage == "creatives":
        crid = d["creative_id"]
        cmp = conn.execute("SELECT tenant_id FROM campaigns_v2 WHERE campaign_id = ?", (d["campaign_id"],)).fetchone()
        if not cmp:
            _require_resolved(conn, "campaigns", d["campaign_id"])
            _quarantine(conn, "legacy_creatives", crid, "ORPHAN_CREATIVE", d)
            return
        up_utc = normalize_utc_timestamp(d["uploaded_at"])
        if not up_utc:
            _quarantine(conn, "legacy_creatives", crid, "INVALID_TIMESTAMP", d)
            return
        conn.execute(
            """
            INSERT OR IGNORE INTO creatives_v2
            (creative_id, campaign_id, tenant_id, asset_url, mime_type, sha256_digest, moderation_status, migrated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (crid, d["campaign_id"], cmp["tenant_id"], d["asset_url"], d["mime_type"], d["sha256_digest"], d["moderation_status"], up_utc),
        )
        return

    if stage == "events":
        eid = d["event_id"]
        cmp = conn.execute("SELECT tenant_id FROM campaigns_v2 WHERE campaign_id = ?", (d["campaign_id"],)).fetchone()
        if not cmp:
            _require_resolved(conn, "campaigns", d["campaign_id"])
            _quarantine(conn, "legacy_ad_events", eid, "ORPHAN_EVENT", d)
            return
        owner = conn.execute("SELECT tenant_id FROM tenant_crosswalk WHERE legacy_account_id=?", (d["legacy_account_id"],)).fetchone()
        if not owner:
            _require_resolved(conn, "advertisers", d["legacy_account_id"])
        if not owner or owner[0] != cmp["tenant_id"]:
            _quarantine(conn, "legacy_ad_events", eid, "TENANT_MISMATCH", d)
            return
        et = normalize_event_type(d["event_type"])
        if not et:
            _quarantine(conn, "legacy_ad_events", eid, "INVALID_EVENT_TYPE", d)
            return
        price_micros = parse_amount_micros(d["clearing_price_raw"])
        if price_micros is None:
            _quarantine(conn, "legacy_ad_events", eid, "INVALID_CLEARING_PRICE", d)
            return
        ev_utc = normalize_utc_timestamp(d["event_at"])
        if not ev_utc:
            _quarantine(conn, "legacy_ad_events", eid, "INVALID_TIMESTAMP", d)
            return
        click_fp = (d["click_fingerprint"] or "").strip()
        # Repair historical self-maps on a full replay of upgraded databases.
        conn.execute("DELETE FROM event_dedup_map WHERE duplicate_event_id=? AND canonical_event_id=?", (eid, eid))
        if et == "click" and click_fp:
            canon = conn.execute(
                "SELECT event_id FROM ad_events_v2 WHERE campaign_id = ? AND event_type = 'click' AND click_fingerprint = ?",
                (d["campaign_id"], click_fp),
            ).fetchone()
            if canon and canon["event_id"] != eid:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO event_dedup_map
                    (duplicate_event_id, canonical_event_id, campaign_id, event_type, click_fingerprint, recorded_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (eid, canon["event_id"], d["campaign_id"], et, click_fp, ev_utc),
                )
                return
        dev_hash = salted_hash(d["device_token_raw"], salt) if d["device_token_raw"] else ""
        conn.execute(
            """
            INSERT OR IGNORE INTO ad_events_v2
            (event_id, campaign_id, tenant_id, region_code, event_type, impression_id, click_fingerprint, device_token_hash, clearing_price_micros, event_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (eid, d["campaign_id"], cmp["tenant_id"], d["region_code"], et, d["impression_id"], click_fp, dev_hash, price_micros, ev_utc),
        )
        return

    if stage == "ledger":
        eid = d["entry_id"]
        amt_micros = parse_amount_micros(d["amount_raw"])
        if amt_micros is None:
            _quarantine(conn, "legacy_ledger_entries", eid, "INVALID_AMOUNT", d)
            return
        cmp = conn.execute("SELECT tenant_id FROM campaigns_v2 WHERE campaign_id = ?", (d["campaign_id"],)).fetchone()
        if not cmp:
            _require_resolved(conn, "campaigns", d["campaign_id"])
            _quarantine(conn, "legacy_ledger_entries", eid, "ORPHAN_LEDGER_ENTRY", d)
            return
        owner = conn.execute("SELECT tenant_id FROM tenant_crosswalk WHERE legacy_account_id=?", (d["legacy_account_id"],)).fetchone()
        if not owner:
            _require_resolved(conn, "advertisers", d["legacy_account_id"])
        if not owner or owner[0] != cmp["tenant_id"]:
            _quarantine(conn, "legacy_ledger_entries", eid, "TENANT_MISMATCH", d)
            return
        rec_utc = normalize_utc_timestamp(d["recorded_at"])
        if not rec_utc:
            _quarantine(conn, "legacy_ledger_entries", eid, "INVALID_TIMESTAMP", d)
            return
        conn.execute(
            """
            INSERT OR IGNORE INTO billing_ledger_v2
            (entry_id, campaign_id, tenant_id, region_code, event_id, entry_type, amount_micros, currency, recorded_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (eid, d["campaign_id"], cmp["tenant_id"], d["region_code"], d["event_id"], d["entry_type"], amt_micros, d["currency"], rec_utc),
        )
        return


def backfill_advertisers(conn: sqlite3.Connection, salt: str, batch_size: int, max_batches: int | None, resume: bool) -> dict:
    return _run_stage(conn, "advertisers", salt, batch_size, max_batches, resume)


def backfill_campaigns(conn: sqlite3.Connection, batch_size: int, max_batches: int | None, resume: bool) -> dict:
    return _run_stage(conn, "campaigns", None, batch_size, max_batches, resume)


def backfill_creatives(conn: sqlite3.Connection, batch_size: int, max_batches: int | None, resume: bool) -> dict:
    return _run_stage(conn, "creatives", None, batch_size, max_batches, resume)


def backfill_events(conn: sqlite3.Connection, salt: str, batch_size: int, max_batches: int | None, resume: bool) -> dict:
    return _run_stage(conn, "events", salt, batch_size, max_batches, resume)


def backfill_ledger(conn: sqlite3.Connection, batch_size: int, max_batches: int | None, resume: bool) -> dict:
    return _run_stage(conn, "ledger", None, batch_size, max_batches, resume)


def main() -> None:
    p = argparse.ArgumentParser(description="Resumable zero-downtime RTB AdTech backfill CLI.")
    p.add_argument("--db", required=True)
    p.add_argument("--batch-size", type=int, default=100)
    p.add_argument("--max-batches", type=int, default=None)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--stage", default="all", choices=["all", "advertisers", "campaigns", "creatives", "events", "ledger"])
    args = p.parse_args()

    conn = get_connection(args.db)
    salt = get_secret_salt()
    try:
        init_v2_schema(conn)
        results = []
        if args.batch_size < 1 or (args.max_batches is not None and args.max_batches < 1):
            p.error("batch limits must be positive")
        for stage in (SOURCES if args.stage == "all" else [args.stage]):
            result = _run_stage(conn, stage, salt, args.batch_size, args.max_batches, args.resume)
            results.append(result)
            if not result["eof"]:
                break
        print(json.dumps({"stages": results}, ensure_ascii=False, indent=2))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
