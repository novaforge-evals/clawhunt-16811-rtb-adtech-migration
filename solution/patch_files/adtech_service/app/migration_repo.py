"""Upgraded v2 RTB AdTech repository: strict tenant dedup, vault isolation, click idempotency,
microdollar budget gate (pre/post backfill), recursive audit redaction, routed v1/shadow parity & lossless rollback."""
from __future__ import annotations

import json
from collections import Counter
import sqlite3
import threading
import uuid
from typing import Any

from . import legacy_repo, ledger_repo
from .config import get_secret_salt
from .normalizers import (
    mask_email,
    mask_secret_token,
    normalize_event_type,
    normalize_pricing_model,
    normalize_utc_timestamp,
    now_utc_iso,
    obfuscate_vault_value,
    parse_amount_micros,
    parse_targeting,
    redact_audit_payload,
    salted_hash,
)
from .safety import first_valid_budget, check_budget_limit, compute_tenant_spend_micros

_WRITE_LOCK = threading.RLock()


class WriteConflict(Exception):
    """A duplicate key belongs to a different operation or owner."""


class BudgetExceededError(Exception):
    def __init__(self, conflict: dict[str, Any]):
        self.conflict = conflict
        super().__init__(conflict.get("reason", "Daily budget exceeded"))


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)).fetchone() is not None


def _tenant_id_from_hash(tax_key_hash: str) -> str:
    return f"TNT-{tax_key_hash[:12].upper()}"


def derive_tenant_id(tax_key: str, salt: str | None = None) -> str:
    s = salt or get_secret_salt()
    return _tenant_id_from_hash(salted_hash(tax_key, s))


def _collect_known_secrets_for_tax_key(
    conn: sqlite3.Connection,
    tenant_tax_key: str,
    extra_values: list[str] | None = None,
) -> list[str]:
    secrets: list[str] = []
    rows = conn.execute(
        "SELECT legacy_account_id, billing_email, api_key_raw, tax_id_raw FROM legacy_advertisers WHERE tenant_tax_key = ?",
        (tenant_tax_key,),
    ).fetchall()
    acc_ids: list[str] = []
    for r in rows:
        acc_ids.append(r["legacy_account_id"])
        for col in ("billing_email", "api_key_raw", "tax_id_raw"):
            val = r[col]
            if val:
                secrets.append(str(val))
    if acc_ids:
        ph = ",".join("?" for _ in acc_ids)
        for ev in conn.execute(
            f"SELECT device_token_raw FROM legacy_ad_events WHERE legacy_account_id IN ({ph}) AND device_token_raw != ''",
            acc_ids,
        ).fetchall():
            if ev["device_token_raw"]:
                secrets.append(str(ev["device_token_raw"]))
    if extra_values:
        for v in extra_values:
            if v:
                secrets.append(str(v))
    return secrets


def _ensure_tenant_in_v2(conn: sqlite3.Connection, legacy_account_id: str, salt: str) -> tuple[str | None, str | None, int]:
    """Ensure advertiser exists in tenants_v2/crosswalk/vault. Returns (tenant_id, tenant_tax_key, daily_budget_micros)."""
    leg = conn.execute("SELECT * FROM legacy_advertisers WHERE legacy_account_id = ?", (legacy_account_id,)).fetchone()
    if not leg:
        return None, None, 0
    d = dict(leg)
    tax_key = d["tenant_tax_key"]
    tk_hash = salted_hash(tax_key, salt)
    tenant_id = _tenant_id_from_hash(tk_hash)
    now = now_utc_iso()
    created_utc = normalize_utc_timestamp(d["created_at"]) or now
    if parse_amount_micros(d["daily_budget_raw"]) is None:
        raise ValueError("Invalid advertiser budget")
    budget_micros = first_valid_budget(conn, tax_key)

    conn.execute(
        """
        INSERT OR IGNORE INTO tenants_v2
        (tenant_id, tax_key_hash, canonical_name, currency, daily_budget_micros, status, created_at_utc)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (tenant_id, tk_hash, d["company_name"], d["currency"], budget_micros, d["status"], created_utc),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO tenant_crosswalk
        (legacy_account_id, tenant_id, region_code, source_status, mapped_at_utc)
        VALUES (?, ?, ?, ?, ?)
        """,
        (legacy_account_id, tenant_id, d["region_code"], d["status"], now),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO tenant_secrets_vault
        (tenant_id, billing_email_masked, api_key_masked, tax_id_masked, billing_email_hash, api_key_hash, tax_id_hash, billing_email_enc, api_key_enc, tax_id_enc, updated_at_utc)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tenant_id,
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
    tenant = conn.execute("SELECT tax_key_hash, daily_budget_micros FROM tenants_v2 WHERE tenant_id=?", (tenant_id,)).fetchone()
    mapped = conn.execute("SELECT tenant_id FROM tenant_crosswalk WHERE legacy_account_id=?", (legacy_account_id,)).fetchone()
    if not tenant or tenant[0] != tk_hash or not mapped or mapped[0] != tenant_id:
        raise WriteConflict
    if type(tenant[1]) is not int or tenant[1] < 0:
        raise ValueError("Invalid tenant budget")
    return tenant_id, tax_key, tenant[1]


def _ensure_campaign_in_v2(conn: sqlite3.Connection, campaign_id: str, salt: str) -> tuple[str | None, str | None, str | None, int]:
    """Ensure campaign is represented in v2 before FK inserts. Returns (campaign_id, tenant_id, tenant_tax_key, daily_budget_micros)."""
    c_v2 = conn.execute("SELECT * FROM campaigns_v2 WHERE campaign_id = ?", (campaign_id,)).fetchone()
    leg_c = conn.execute("SELECT * FROM legacy_campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if _is_quarantined(conn, "legacy_campaigns", campaign_id):
        raise WriteConflict
    if not leg_c:
        if c_v2:
            raise WriteConflict
        return None, None, None, 0
    tid, tax_key, budget = _ensure_tenant_in_v2(conn, leg_c["legacy_account_id"], salt)
    if not tid:
        raise ValueError("Invalid campaign owner")
    pm = normalize_pricing_model(leg_c["pricing_model"])
    bid = parse_amount_micros(leg_c["bid_price_raw"])
    cap = parse_amount_micros(leg_c["budget_cap_raw"])
    ts = normalize_utc_timestamp(leg_c["created_at"])
    upd = normalize_utc_timestamp(leg_c["updated_at"])
    tgt, valid = parse_targeting(leg_c["targeting_raw"])
    if not pm or bid is None or cap is None or not ts or not upd or not valid:
        raise ValueError("Invalid legacy campaign")
    if c_v2:
        if c_v2["tenant_id"] != tid:
            raise WriteConflict
        return campaign_id, tid, tax_key, budget
    conn.execute(
        """
        INSERT OR IGNORE INTO campaigns_v2
        (campaign_id, tenant_id, region_code, campaign_name, current_version, status, created_at_utc, updated_at_utc)
        VALUES (?, ?, ?, ?, 1, ?, ?, ?)
        """,
        (campaign_id, tid, leg_c["region_code"], leg_c["campaign_name"], leg_c["status"], ts, upd),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO campaign_versions
        (campaign_id, version_no, pricing_model, bid_micros, budget_cap_micros, frequency_cap_per_user, targeting_json, recorded_at_utc, editor_id, change_reason)
        VALUES (?, 1, ?, ?, ?, ?, ?, ?, 'legacy-mirror', 'pre-write-snapshot')
        """,
        (campaign_id, pm, bid, cap, int(leg_c["frequency_cap_per_user"]), json.dumps(tgt, ensure_ascii=False), upd),
    )
    return campaign_id, tid, tax_key, budget


def _enforce_budget_and_audit(
    conn: sqlite3.Connection,
    *,
    tenant_id: str,
    tenant_tax_key: str,
    daily_budget_micros: int,
    campaign_id: str,
    region_code: str,
    charge_micros: int,
    actor_id: str,
    override_reason: str | None,
    recorded_utc: str,
    extra_secrets: list[str] | None = None,
) -> None:
    if charge_micros <= 0:
        return
    current_spend, _ = compute_tenant_spend_micros(conn, tenant_tax_key, tenant_id=tenant_id)
    conflict = check_budget_limit(
        current_spend_micros=current_spend,
        charge_micros=charge_micros,
        daily_budget_micros=daily_budget_micros,
        tenant_id=tenant_id,
        campaign_id=campaign_id,
        region_code=region_code,
    )
    if not conflict:
        return
    reason = (override_reason or "").strip()
    if not reason or daily_budget_micros == 0:
        raise BudgetExceededError(conflict)
    known = _collect_known_secrets_for_tax_key(conn, tenant_tax_key, extra_values=extra_secrets)
    raw_audit = {"override_reason": reason, "conflict": conflict}
    safe_audit = redact_audit_payload(raw_audit, known)
    actor_id, tenant_id, campaign_id = redact_audit_payload([actor_id, tenant_id, campaign_id], known)
    conn.execute(
        """
        INSERT INTO ad_audit_log (actor_id, tenant_id, campaign_id, action, details_json, recorded_at_utc)
        VALUES (?, ?, ?, 'BUDGET_OVERRIDE', ?, ?)
        """,
        (actor_id, tenant_id, campaign_id, json.dumps(safe_audit, ensure_ascii=False), recorded_utc),
    )


def upsert_advertiser_dual_write(conn: sqlite3.Connection, payload: dict[str, Any], salt: str | None = None) -> dict[str, Any]:
    s = salt or get_secret_salt()
    now = now_utc_iso()
    lacc = payload["legacy_account_id"]
    tax_key = payload["tenant_tax_key"]
    region = payload["region_code"]
    budget_micros = parse_amount_micros(payload.get("daily_budget_raw", "1000.000000"))
    if budget_micros is None:
        raise ValueError(f"Invalid daily_budget_raw: {payload.get('daily_budget_raw')!r}")
    created_utc = normalize_utc_timestamp(payload.get("created_at")) or now
    tk_hash = salted_hash(tax_key, s)
    tenant_id = _tenant_id_from_hash(tk_hash)

    with _WRITE_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO legacy_advertisers
                (legacy_account_id, tenant_tax_key, region_code, company_name, billing_email, api_key_raw, tax_id_raw, daily_budget_raw, currency, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lacc, tax_key, region, payload["company_name"], payload["billing_email"],
                    payload["api_key_raw"], payload["tax_id_raw"], payload.get("daily_budget_raw", "1000.000000"),
                    payload.get("currency", "USD"), payload.get("status", "active"), created_utc,
                ),
            )
            actual, _, _ = _ensure_tenant_in_v2(conn, lacc, s)
            if actual != tenant_id:
                raise WriteConflict
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return resolve_advertiser_v2(conn, tenant_id) or {}


def resolve_tenant_id(conn: sqlite3.Connection, id_or_tenant: str) -> str | None:
    if not _has_table(conn, "tenants_v2"):
        return None
    row = conn.execute("SELECT tenant_id FROM tenants_v2 WHERE tenant_id = ?", (id_or_tenant,)).fetchone()
    if row:
        return row["tenant_id"]
    if _has_table(conn, "tenant_crosswalk"):
        cw = conn.execute("SELECT tenant_id FROM tenant_crosswalk WHERE legacy_account_id = ?", (id_or_tenant,)).fetchone()
        return cw["tenant_id"] if cw else None
    return None


def resolve_advertiser_v2(conn: sqlite3.Connection, id_or_tenant: str) -> dict[str, Any] | None:
    tid = resolve_tenant_id(conn, id_or_tenant)
    if not tid:
        return None
    t = conn.execute("SELECT * FROM tenants_v2 WHERE tenant_id = ?", (tid,)).fetchone()
    if not t:
        return None
    v = conn.execute(
        "SELECT billing_email_masked, api_key_masked, tax_id_masked, billing_email_hash, api_key_hash, tax_id_hash FROM tenant_secrets_vault WHERE tenant_id = ?",
        (tid,),
    ).fetchone() if _has_table(conn, "tenant_secrets_vault") else None
    cws = conn.execute(
        "SELECT legacy_account_id, region_code, source_status FROM tenant_crosswalk WHERE tenant_id = ? ORDER BY legacy_account_id",
        (tid,),
    ).fetchall() if _has_table(conn, "tenant_crosswalk") else []
    return {
        "tenant_id": t["tenant_id"],
        "tax_key_hash": t["tax_key_hash"],
        "canonical_name": t["canonical_name"],
        "currency": t["currency"],
        "daily_budget_micros": t["daily_budget_micros"],
        "status": t["status"],
        "created_at_utc": t["created_at_utc"],
        "billing_email_masked": v["billing_email_masked"] if v else None,
        "api_key_masked": v["api_key_masked"] if v else None,
        "tax_id_masked": v["tax_id_masked"] if v else None,
        "billing_email_hash": v["billing_email_hash"] if v else None,
        "api_key_hash": v["api_key_hash"] if v else None,
        "tax_id_hash": v["tax_id_hash"] if v else None,
        "linked_legacy_accounts": [dict(c) for c in cws],
    }


def create_campaign_dual_write(conn: sqlite3.Connection, payload: dict[str, Any], salt: str | None = None) -> dict[str, Any]:
    s = salt or get_secret_salt()
    idem = payload.get("idempotency_key") or None
    pm = normalize_pricing_model(payload["pricing_model"])
    if not pm:
        raise ValueError(f"Invalid pricing_model: {payload['pricing_model']!r}")
    bid_micros = parse_amount_micros(payload["bid_price_raw"])
    cap_micros = parse_amount_micros(payload["budget_cap_raw"])
    if bid_micros is None or cap_micros is None:
        raise ValueError("Invalid bid_price_raw or budget_cap_raw")
    tgt, ok_t = parse_targeting(payload.get("targeting", []))
    if not ok_t:
        raise ValueError("Invalid targeting payload")
    created_utc = normalize_utc_timestamp(payload.get("created_at")) or now_utc_iso()
    cid = payload.get("campaign_id") or f"CMP-LIVE-{uuid.uuid4().hex[:8].upper()}"
    lacc = payload["legacy_account_id"]

    with _WRITE_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            tid, _, _ = _ensure_tenant_in_v2(conn, lacc, s)
            if not tid:
                raise LookupError(f"Advertiser {lacc} not found")
            if idem:
                _check_key_owner(conn, idem, tid)
                ex = conn.execute("SELECT campaign_id, tenant_id FROM campaigns_v2 WHERE idempotency_key=?", (idem,)).fetchone()
                if ex:
                    if ex["tenant_id"] != tid:
                        raise WriteConflict
                    existing = get_campaign_v2(conn, ex["campaign_id"])
                    conn.rollback()
                    return existing
            tgt_json = json.dumps(tgt, ensure_ascii=False)
            # Mirror to legacy tables for lossless rollback
            conn.execute(
                """
                INSERT INTO legacy_campaigns
                (campaign_id, legacy_account_id, region_code, campaign_name, pricing_model, bid_price_raw, budget_cap_raw, targeting_raw, frequency_cap_per_user, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid, lacc, payload["region_code"], payload["campaign_name"],
                    pm, payload["bid_price_raw"], payload["budget_cap_raw"], tgt_json,
                    int(payload.get("frequency_cap_per_user", 3)), payload.get("status", "active"),
                    created_utc, created_utc,
                ),
            )
            conn.execute(
                """
                INSERT INTO campaigns_v2
                (campaign_id, tenant_id, region_code, campaign_name, current_version, status, created_at_utc, updated_at_utc, idempotency_key)
                VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (cid, tid, payload["region_code"], payload["campaign_name"], payload.get("status", "active"), created_utc, created_utc, idem),
            )
            conn.execute(
                """
                INSERT INTO campaign_versions
                (campaign_id, version_no, pricing_model, bid_micros, budget_cap_micros, frequency_cap_per_user, targeting_json, recorded_at_utc, editor_id, change_reason, idempotency_key)
                VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid, pm, bid_micros, cap_micros, int(payload.get("frequency_cap_per_user", 3)),
                    tgt_json, created_utc, payload.get("editor_id", "system"),
                    payload.get("change_reason", "initial"), idem,
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return get_campaign_v2(conn, cid) or {}


def update_campaign_dual_write(conn: sqlite3.Connection, campaign_id: str, payload: dict[str, Any], salt: str | None = None) -> dict[str, Any] | None:
    s = salt or get_secret_salt()
    idem = payload.get("idempotency_key") or None
    pm = normalize_pricing_model(payload["pricing_model"])
    if not pm:
        raise ValueError(f"Invalid pricing_model: {payload['pricing_model']!r}")
    bid_micros = parse_amount_micros(payload["bid_price_raw"])
    cap_micros = parse_amount_micros(payload["budget_cap_raw"])
    if bid_micros is None or cap_micros is None:
        raise ValueError("Invalid bid_price_raw or budget_cap_raw")
    updated_utc = normalize_utc_timestamp(payload.get("updated_at")) or now_utc_iso()

    with _WRITE_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            leg = conn.execute("SELECT * FROM legacy_campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            v2 = conn.execute("SELECT * FROM campaigns_v2 WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if not leg and not v2:
                conn.rollback()
                return None
            _, tid, _, _ = _ensure_campaign_in_v2(conn, campaign_id, s)
            v2 = conn.execute("SELECT * FROM campaigns_v2 WHERE campaign_id=?", (campaign_id,)).fetchone()
            if idem:
                _check_key_owner(conn, idem, tid)
                existing = conn.execute(
                    """SELECT c.campaign_id, c.tenant_id FROM campaign_versions v
                       JOIN campaigns_v2 c USING(campaign_id) WHERE v.idempotency_key=?""", (idem,)
                ).fetchone()
                if existing:
                    if tuple(existing) != (campaign_id, tid):
                        raise WriteConflict
                    result = get_campaign_v2(conn, campaign_id)
                    conn.rollback()
                    return result

            if payload.get("targeting") is not None:
                tgt, ok_t = parse_targeting(payload["targeting"])
                if not ok_t:
                    raise ValueError("Invalid targeting payload")
                tgt_json = json.dumps(tgt, ensure_ascii=False)
            else:
                prev_v = conn.execute(
                    "SELECT targeting_json, frequency_cap_per_user FROM campaign_versions WHERE campaign_id = ? ORDER BY version_no DESC LIMIT 1",
                    (campaign_id,),
                ).fetchone()
                tgt_json = prev_v["targeting_json"] if prev_v else "[]"

            prev_freq_row = conn.execute(
                "SELECT frequency_cap_per_user FROM campaign_versions WHERE campaign_id = ? ORDER BY version_no DESC LIMIT 1",
                (campaign_id,),
            ).fetchone()
            freq = (
                int(payload["frequency_cap_per_user"])
                if payload.get("frequency_cap_per_user") is not None
                else int(prev_freq_row["frequency_cap_per_user"] if prev_freq_row else 3)
            )
            new_ver = int(v2["current_version"]) + 1
            new_status = payload.get("status") or v2["status"]

            conn.execute(
                """
                INSERT INTO campaign_versions
                (campaign_id, version_no, pricing_model, bid_micros, budget_cap_micros, frequency_cap_per_user, targeting_json, recorded_at_utc, editor_id, change_reason, idempotency_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id, new_ver, pm, bid_micros, cap_micros, freq, tgt_json,
                    updated_utc, payload.get("editor_id", "ops"), payload.get("change_reason", "amendment"), idem,
                ),
            )
            conn.execute(
                "UPDATE campaigns_v2 SET current_version = ?, status = ?, updated_at_utc = ? WHERE campaign_id = ?",
                (new_ver, new_status, updated_utc, campaign_id),
            )
            if leg:
                conn.execute(
                    """
                    UPDATE legacy_campaigns
                    SET pricing_model = ?, bid_price_raw = ?, budget_cap_raw = ?, targeting_raw = ?,
                        frequency_cap_per_user = ?, status = ?, updated_at = ?
                    WHERE campaign_id = ?
                    """,
                    (pm, payload["bid_price_raw"], payload["budget_cap_raw"], tgt_json, freq, new_status, updated_utc, campaign_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return get_campaign_v2(conn, campaign_id)


def _charge_owner(conn, cid, account, salt):
    _, tid, tax_key, budget = _ensure_campaign_in_v2(conn, cid, salt)
    if not tid:
        raise LookupError("Campaign not found")
    owner = conn.execute("SELECT tenant_tax_key FROM legacy_advertisers WHERE legacy_account_id=?", (account,)).fetchone()
    if not owner or owner[0] != tax_key:
        raise ValueError("Account and campaign must belong to the same tenant")
    account_tid, _, _ = _ensure_tenant_in_v2(conn, account, salt)
    if account_tid != tid:
        raise ValueError("Account and campaign tenant mismatch")
    return tid, tax_key, budget


def _check_key_owner(conn, key, tenant_id):
    """Keys cannot cross tenant boundaries, including between write endpoints."""
    owners = conn.execute(
        """SELECT tenant_id FROM campaigns_v2 WHERE idempotency_key=:key
           UNION ALL SELECT c.tenant_id FROM campaign_versions v JOIN campaigns_v2 c USING(campaign_id)
                     WHERE v.idempotency_key=:key
           UNION ALL SELECT tenant_id FROM billing_ledger_v2 WHERE idempotency_key=:key
           UNION ALL SELECT tenant_id FROM ad_events_v2 WHERE idempotency_key=:key
           UNION ALL SELECT e.tenant_id FROM event_dedup_map d JOIN ad_events_v2 e
                     ON e.event_id=d.canonical_event_id WHERE d.idempotency_key=:key""",
        {"key": key},
    )
    if any(row[0] != tenant_id for row in owners):
        raise WriteConflict


def _check_replay(row, tid, cid):
    if row["tenant_id"] != tid or row["campaign_id"] != cid:
        raise WriteConflict


def _existing_event(conn, eid, cid, tid, salt, fingerprint):
    """Resolve an ID or fingerprint, materializing legacy history without charging it."""
    if eid:
        row = conn.execute("SELECT * FROM legacy_ad_events WHERE event_id=?", (eid,)).fetchone()
        if (row and row["campaign_id"] != cid) or _is_quarantined(conn, "legacy_ad_events", eid):
            raise WriteConflict
        stored = conn.execute(
            """SELECT * FROM ad_events_v2 WHERE event_id=? OR event_id=(
               SELECT canonical_event_id FROM event_dedup_map WHERE duplicate_event_id=?)""", (eid, eid)
        ).fetchone()
        if stored:
            _check_replay(stored, tid, cid)
            return stored
        if not row:
            return None
        fingerprint = row["click_fingerprint"].strip() if normalize_event_type(row["event_type"]) == "click" else ""
    if fingerprint:
        stored = conn.execute(
            "SELECT * FROM ad_events_v2 WHERE campaign_id=? AND event_type='click' AND click_fingerprint=?",
            (cid, fingerprint),
        ).fetchone()
        if stored:
            _check_replay(stored, tid, cid)
            return stored
        candidates = conn.execute("SELECT * FROM legacy_ad_events WHERE campaign_id=? ORDER BY event_id", (cid,))
    elif eid:
        candidates = [row]
    else:
        return None
    for old in candidates:
        kind = normalize_event_type(old["event_type"])
        fp = old["click_fingerprint"].strip()
        if fingerprint and (fp != fingerprint or kind != "click"):
            continue
        price = parse_amount_micros(old["clearing_price_raw"])
        stamp = normalize_utc_timestamp(old["event_at"])
        if not kind or price is None or not stamp or _is_quarantined(conn, "legacy_ad_events", old["event_id"]):
            continue
        acc = conn.execute("SELECT tenant_tax_key, daily_budget_raw FROM legacy_advertisers WHERE legacy_account_id=?",
                           (old["legacy_account_id"],)).fetchone()
        if not acc or derive_tenant_id(acc[0], salt) != tid or parse_amount_micros(acc[1]) is None:
            continue
        token = old["device_token_raw"]
        conn.execute(
            """INSERT INTO ad_events_v2
               (event_id,campaign_id,tenant_id,region_code,event_type,impression_id,click_fingerprint,
                device_token_hash,clearing_price_micros,event_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (old["event_id"], cid, tid, old["region_code"], kind, old["impression_id"], fp,
             salted_hash(token, salt) if token else "", price, stamp),
        )
        return conn.execute("SELECT * FROM ad_events_v2 WHERE event_id=?", (old["event_id"],)).fetchone()
    if eid:
        raise WriteConflict
    return None


def create_event_dual_write(conn: sqlite3.Connection, payload: dict[str, Any], salt: str | None = None) -> dict[str, Any]:
    s = salt or get_secret_salt()
    et = normalize_event_type(payload["event_type"])
    if not et:
        raise ValueError(f"Invalid event_type: {payload['event_type']!r}")
    price_micros = parse_amount_micros(payload.get("clearing_price_raw", "0.000000"))
    if price_micros is None:
        raise ValueError(f"Invalid clearing_price_raw: {payload.get('clearing_price_raw')!r}")
    event_utc = normalize_utc_timestamp(payload.get("event_at")) or now_utc_iso()
    eid = payload.get("event_id") or f"EVT-LIVE-{uuid.uuid4().hex[:8].upper()}"
    cid = payload["campaign_id"]
    lacc = payload["legacy_account_id"]
    region = payload["region_code"]
    click_fp = (payload.get("click_fingerprint") or "").strip()
    dev_tok = payload.get("device_token_raw") or ""
    idem = payload.get("idempotency_key") or None

    with _WRITE_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            tenant_id, tax_key, budget_micros = _charge_owner(conn, cid, lacc, s)
            if idem:
                _check_key_owner(conn, idem, tenant_id)
                ex = conn.execute(
                    """SELECT * FROM ad_events_v2 WHERE idempotency_key=? OR event_id=(
                       SELECT canonical_event_id FROM event_dedup_map WHERE idempotency_key=?)""", (idem, idem)
                ).fetchone()
                if ex:
                    _check_replay(ex, tenant_id, cid)
                    conn.rollback()
                    return {**dict(ex), "deduplicated": True}
            replay = _existing_event(conn, eid, cid, tenant_id, s, None)
            if replay:
                if replay["event_id"] != eid:
                    conn.execute(
                        """INSERT OR IGNORE INTO event_dedup_map
                           (duplicate_event_id,canonical_event_id,campaign_id,event_type,click_fingerprint,recorded_at_utc)
                           VALUES (?,?,?,'click',?,?)""",
                        (eid, replay["event_id"], cid, replay["click_fingerprint"], event_utc),
                    )
                conn.commit()
                return {**dict(replay), "deduplicated": True}
            if et == "click" and click_fp:
                dup = _existing_event(conn, None, cid, tenant_id, s, click_fp)
                if dup:
                    conn.execute(
                        """INSERT INTO legacy_ad_events
                           (event_id,campaign_id,legacy_account_id,region_code,event_type,impression_id,
                            click_fingerprint,device_token_raw,clearing_price_raw,event_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (eid, cid, lacc, region, et, payload["impression_id"], click_fp, dev_tok,
                         payload.get("clearing_price_raw", "0.000000"), event_utc),
                    )
                    conn.execute(
                        """INSERT INTO event_dedup_map
                           (duplicate_event_id,canonical_event_id,campaign_id,event_type,click_fingerprint,
                            recorded_at_utc,idempotency_key) VALUES (?,?,?,?,?,?,?)""",
                        (eid, dup["event_id"], cid, et, click_fp, event_utc, idem),
                    )
                    conn.commit()
                    return {**dict(dup), "duplicate_event_id": eid, "deduplicated": True}

            # Cross-region unified daily budget gate (works before AND after backfill!)
            _enforce_budget_and_audit(
                conn,
                tenant_id=tenant_id,
                tenant_tax_key=tax_key,
                daily_budget_micros=budget_micros,
                campaign_id=cid,
                region_code=region,
                charge_micros=price_micros,
                actor_id=payload.get("actor_id", "rtb-edge"),
                override_reason=payload.get("override_reason"),
                recorded_utc=event_utc,
                extra_secrets=[dev_tok],
            )

            dev_hash = salted_hash(dev_tok, s) if dev_tok else ""
            conn.execute(
                """
                INSERT INTO legacy_ad_events
                (event_id, campaign_id, legacy_account_id, region_code, event_type, impression_id, click_fingerprint, device_token_raw, clearing_price_raw, event_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (eid, cid, lacc, region, et, payload["impression_id"], click_fp, dev_tok, payload.get("clearing_price_raw", "0.000000"), event_utc),
            )
            conn.execute(
                """
                INSERT INTO ad_events_v2
                (event_id, campaign_id, tenant_id, region_code, event_type, impression_id, click_fingerprint, device_token_hash, clearing_price_micros, event_at_utc, idempotency_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (eid, cid, tenant_id, region, et, payload["impression_id"], click_fp, dev_hash, price_micros, event_utc, idem),
            )
            # Record clearing spend atomically in both ledger tables for positive priced events
            if price_micros > 0:
                led_id = f"LED-EV-{eid}"
                conn.execute(
                    """
                    INSERT INTO legacy_ledger_entries
                    (entry_id, campaign_id, legacy_account_id, region_code, event_id, entry_type, amount_raw, currency, recorded_at)
                    VALUES (?, ?, ?, ?, ?, 'spend', ?, 'USD', ?)
                    """,
                    (led_id, cid, lacc, region, eid, payload.get("clearing_price_raw", "0.000000"), event_utc),
                )
                conn.execute(
                    """
                    INSERT INTO billing_ledger_v2
                    (entry_id, campaign_id, tenant_id, region_code, event_id, entry_type, amount_micros, currency, recorded_at_utc)
                    VALUES (?, ?, ?, ?, ?, 'spend', ?, 'USD', ?)
                    """,
                    (led_id, cid, tenant_id, region, eid, price_micros, event_utc),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    row = conn.execute("SELECT * FROM ad_events_v2 WHERE event_id = ?", (eid,)).fetchone()
    return {**dict(row), "deduplicated": False}


def create_ledger_dual_write(conn: sqlite3.Connection, payload: dict[str, Any], salt: str | None = None) -> dict[str, Any]:
    s = salt or get_secret_salt()
    amount_micros = parse_amount_micros(payload["amount_raw"])
    if amount_micros is None:
        raise ValueError(f"Invalid amount_raw: {payload['amount_raw']!r}")
    rec_utc = normalize_utc_timestamp(payload.get("recorded_at")) or now_utc_iso()
    entry_id = payload.get("entry_id") or f"LED-LIVE-{uuid.uuid4().hex[:8].upper()}"
    cid = payload["campaign_id"]
    lacc = payload["legacy_account_id"]
    region = payload["region_code"]
    idem = payload.get("idempotency_key") or None

    with _WRITE_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            tenant_id, tax_key, budget_micros = _charge_owner(conn, cid, lacc, s)
            event_id = payload.get("event_id")
            if event_id:
                if conn.execute("SELECT 1 FROM event_dedup_map WHERE duplicate_event_id=?", (event_id,)).fetchone():
                    raise WriteConflict
                event = _existing_event(conn, event_id, cid, tenant_id, s, None)
                if event and event["event_id"] != event_id:
                    raise WriteConflict
            if idem:
                _check_key_owner(conn, idem, tenant_id)
                ex = conn.execute("SELECT * FROM billing_ledger_v2 WHERE idempotency_key=?", (idem,)).fetchone()
                if ex:
                    _check_replay(ex, tenant_id, cid)
                    conn.rollback()
                    return dict(ex)

            _enforce_budget_and_audit(
                conn,
                tenant_id=tenant_id,
                tenant_tax_key=tax_key,
                daily_budget_micros=budget_micros,
                campaign_id=cid,
                region_code=region,
                charge_micros=amount_micros,
                actor_id=payload.get("actor_id", "billing-edge"),
                override_reason=payload.get("override_reason"),
                recorded_utc=rec_utc,
            )
            conn.execute(
                """
                INSERT INTO legacy_ledger_entries
                (entry_id, campaign_id, legacy_account_id, region_code, event_id, entry_type, amount_raw, currency, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (entry_id, cid, lacc, region, payload.get("event_id", ""), payload.get("entry_type", "spend"), payload["amount_raw"], payload.get("currency", "USD"), rec_utc),
            )
            conn.execute(
                """
                INSERT INTO billing_ledger_v2
                (entry_id, campaign_id, tenant_id, region_code, event_id, entry_type, amount_micros, currency, recorded_at_utc, idempotency_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (entry_id, cid, tenant_id, region, payload.get("event_id", ""), payload.get("entry_type", "spend"), amount_micros, payload.get("currency", "USD"), rec_utc, idem),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    row = conn.execute("SELECT * FROM billing_ledger_v2 WHERE entry_id = ?", (entry_id,)).fetchone()
    return dict(row)


def get_campaign_v2(conn: sqlite3.Connection, campaign_id: str) -> dict[str, Any] | None:
    if not _has_table(conn, "campaigns_v2"):
        return None
    row = conn.execute("SELECT * FROM campaigns_v2 WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if not row:
        return None
    latest = conn.execute(
        """
        SELECT version_no, pricing_model, bid_micros, budget_cap_micros, frequency_cap_per_user,
               targeting_json, recorded_at_utc, editor_id, change_reason
        FROM campaign_versions WHERE campaign_id = ? ORDER BY version_no DESC LIMIT 1
        """,
        (campaign_id,),
    ).fetchone() if _has_table(conn, "campaign_versions") else None
    try:
        targeting = json.loads(latest["targeting_json"]) if latest else []
    except (TypeError, ValueError, RecursionError):
        targeting = None
    creatives = conn.execute(
        "SELECT creative_id, asset_url, mime_type, sha256_digest, moderation_status, migrated_at_utc FROM creatives_v2 WHERE campaign_id = ? ORDER BY creative_id",
        (campaign_id,),
    ).fetchall() if _has_table(conn, "creatives_v2") else []
    return {
        "campaign_id": row["campaign_id"],
        "tenant_id": row["tenant_id"],
        "region_code": row["region_code"],
        "campaign_name": row["campaign_name"],
        "current_version": row["current_version"],
        "status": row["status"],
        "created_at_utc": row["created_at_utc"],
        "updated_at_utc": row["updated_at_utc"],
        "pricing_model": latest["pricing_model"] if latest else None,
        "bid_micros": latest["bid_micros"] if latest else None,
        "budget_cap_micros": latest["budget_cap_micros"] if latest else None,
        "frequency_cap_per_user": latest["frequency_cap_per_user"] if latest else None,
        "targeting": targeting,
        "latest_version": dict(latest) if latest else None,
        "creatives": [dict(c) for c in creatives],
    }


def get_campaign_versions(conn: sqlite3.Connection, campaign_id: str) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            """
            SELECT version_id, campaign_id, version_no, pricing_model, bid_micros, budget_cap_micros,
                   frequency_cap_per_user, targeting_json, recorded_at_utc, editor_id, change_reason
            FROM campaign_versions WHERE campaign_id = ? ORDER BY version_no ASC
            """,
            (campaign_id,),
        ).fetchall()
    ]


def spend_summary_deidentified(conn: sqlite3.Connection) -> dict[str, Any]:
    # Keep counts, spend and the advertiser list on the same WAL snapshot.
    if conn.in_transaction:
        return _spend_snapshot(conn)
    with conn:
        conn.execute("BEGIN")
        return _spend_snapshot(conn)


def _spend_snapshot(conn):
    total_tenants = conn.execute("SELECT COUNT(*) FROM tenants_v2").fetchone()[0]
    total_legacy = conn.execute("SELECT COUNT(*) FROM legacy_advertisers").fetchone()[0]
    total_cmp = conn.execute("SELECT COUNT(*) FROM campaigns_v2").fetchone()[0]
    total_quar = conn.execute("SELECT COUNT(*) FROM migration_quarantine").fetchone()[0]
    ledger, spend = _ledger_totals(conn)
    total_micros = ledger["total_micros"]
    by_region = ledger["by_region"]
    advertisers = []
    for r in conn.execute(
        """
        WITH counts AS (SELECT tenant_id, COUNT(*) AS n FROM campaigns_v2 GROUP BY tenant_id)
        SELECT t.tenant_id, t.canonical_name, v.billing_email_masked, v.api_key_masked, v.tax_id_masked,
               COALESCE(c.n, 0) AS campaign_count
        FROM tenants_v2 t
        LEFT JOIN tenant_secrets_vault v ON v.tenant_id = t.tenant_id
        LEFT JOIN counts c ON c.tenant_id = t.tenant_id
        ORDER BY t.tenant_id
        """
    ):
        advertisers.append({**dict(r), "spend_micros": spend[r["tenant_id"]]})
    return {
        "source": "v2_deidentified",
        "total_tenants": total_tenants,
        "total_legacy_advertisers": total_legacy,
        "total_campaigns_v2": total_cmp,
        "total_quarantined": total_quar,
        "total_micros": total_micros,
        "by_region": by_region,
        "advertisers": advertisers,
    }


def export_tenant_audit_deidentified(conn: sqlite3.Connection, region_code: str, limit: int = 100) -> dict[str, Any]:
    reg = region_code.upper()
    rows = conn.execute(
        """
        SELECT t.tenant_id, t.canonical_name, v.billing_email_masked, v.api_key_masked, v.tax_id_masked,
               c.campaign_id, cv.pricing_model, cv.bid_micros, c.updated_at_utc
        FROM campaigns_v2 c
        JOIN tenants_v2 t ON t.tenant_id = c.tenant_id
        LEFT JOIN tenant_secrets_vault v ON v.tenant_id = t.tenant_id
        JOIN campaign_versions cv ON cv.campaign_id = c.campaign_id AND cv.version_no = c.current_version
        WHERE c.region_code = ?
        ORDER BY c.campaign_id LIMIT ?
        """,
        (reg, limit),
    ).fetchall()
    return {"source": "v2_deidentified_audit_export", "region_code": reg, "records": [dict(r) for r in rows]}


def _ledger_totals(conn):
    # Each ledger row contributes once, regardless of campaign fan-out.
    spend, regional, counts = Counter(), Counter(), Counter()
    for tid, region, amount in conn.execute("SELECT tenant_id, region_code, amount_micros FROM billing_ledger_v2"):
        spend[tid] += amount
        regional[region] += amount
        counts[region] += 1
    by_region = [{"region_code": reg, "entry_count": counts[reg], "total_micros": regional[reg]}
                 for reg in sorted(counts)]
    return {"source": "v2_integer_micros", "entry_count": sum(counts.values()),
            "total_micros": sum(spend.values()), "by_region": by_region}, spend


def get_ledger_summary_v2(conn: sqlite3.Connection) -> dict[str, Any]:
    return _ledger_totals(conn)[0]


def list_routing_flags(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    if not _has_table(conn, "advertiser_routing_flags"):
        return []
    return [dict(r) for r in conn.execute("SELECT * FROM advertiser_routing_flags ORDER BY routing_key").fetchall()]


def set_routing_flag(conn: sqlite3.Connection, routing_key: str, read_mode: str, dual_write_enabled: bool) -> dict[str, Any]:
    if read_mode not in ("legacy", "shadow", "v2"):
        raise ValueError(f"Invalid read_mode: {read_mode}")
    if not _has_table(conn, "advertiser_routing_flags"):
        from .db import init_v2_schema
        init_v2_schema(conn)
    now = now_utc_iso()
    conn.execute(
        """
        INSERT INTO advertiser_routing_flags (routing_key, read_mode, dual_write_enabled, updated_at_utc)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(routing_key) DO UPDATE SET
            read_mode = excluded.read_mode,
            dual_write_enabled = excluded.dual_write_enabled,
            updated_at_utc = excluded.updated_at_utc
        """,
        (routing_key, read_mode, 1 if dual_write_enabled else 0, now),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM advertiser_routing_flags WHERE routing_key = ?", (routing_key,)).fetchone())


def resolve_read_mode(conn: sqlite3.Connection, tenant_id: str | None, region_code: str | None) -> str:
    if not _has_table(conn, "advertiser_routing_flags"):
        return "legacy"
    if tenant_id:
        row = conn.execute("SELECT read_mode FROM advertiser_routing_flags WHERE routing_key = ?", (tenant_id,)).fetchone()
        if row and row["read_mode"] in ("legacy", "shadow", "v2"):
            return row["read_mode"]
    if region_code:
        row = conn.execute("SELECT read_mode FROM advertiser_routing_flags WHERE routing_key = ?", (f"REGION:{region_code.upper()}",)).fetchone()
        if row and row["read_mode"] in ("legacy", "shadow", "v2"):
            return row["read_mode"]
    return "legacy"


def _record_online_diff(conn: sqlite3.Connection, entity_kind: str, entity_id: str, field_name: str, legacy_val: Any, v2_val: Any) -> None:
    if not _has_table(conn, "shadow_read_diffs"):
        return
    conn.execute(
        """
        INSERT INTO shadow_read_diffs (entity_type, entity_id, field_name, legacy_value, v2_value, detected_at_utc)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (f"online:{entity_kind}", entity_id, field_name, None if legacy_val is None else str(legacy_val), None if v2_val is None else str(v2_val), now_utc_iso()),
    )
    conn.commit()


def _is_quarantined(conn: sqlite3.Connection, source_table: str, source_id: str) -> bool:
    if not _has_table(conn, "migration_quarantine"):
        return False
    return conn.execute(
        "SELECT 1 FROM migration_quarantine WHERE source_table = ? AND source_id = ?",
        (source_table, source_id),
    ).fetchone() is not None


def _format_legacy_advertiser(leg: dict[str, Any], tenant_id: str, read_source: str) -> dict[str, Any]:
    return {
        "legacy_account_id": leg["legacy_account_id"],
        "tenant_id": tenant_id,
        "region_code": leg["region_code"],
        "company_name": leg["company_name"],
        "currency": leg["currency"],
        "daily_budget_raw": leg["daily_budget_raw"],
        "status": leg["status"],
        "created_at": leg["created_at"],
        "billing_email_masked": mask_email(leg["billing_email"]),
        "api_key_masked": mask_secret_token(leg["api_key_raw"]),
        "tax_id_masked": mask_secret_token(leg["tax_id_raw"]),
        "read_source": read_source,
    }


def _format_legacy_campaign(conn: sqlite3.Connection, leg: dict[str, Any], tenant_id: str | None, read_source: str) -> dict[str, Any]:
    tgt, _ = parse_targeting(leg.get("targeting_raw"))
    return {
        "campaign_id": leg["campaign_id"],
        "legacy_account_id": leg["legacy_account_id"],
        "tenant_id": tenant_id,
        "region_code": leg["region_code"],
        "campaign_name": leg["campaign_name"],
        "pricing_model": leg["pricing_model"],
        "bid_price_raw": leg["bid_price_raw"],
        "budget_cap_raw": leg["budget_cap_raw"],
        "targeting_raw": leg["targeting_raw"],
        "targeting": tgt,
        "frequency_cap_per_user": leg["frequency_cap_per_user"],
        "status": leg["status"],
        "created_at": leg["created_at"],
        "updated_at": leg["updated_at"],
        "creatives": legacy_repo.list_creatives_for_campaign(conn, leg["campaign_id"]),
        "read_source": read_source,
    }


def read_advertiser_routed(conn: sqlite3.Connection, legacy_account_id: str, salt: str | None = None) -> dict[str, Any] | None:
    s = salt or get_secret_salt()
    leg = legacy_repo.get_advertiser(conn, legacy_account_id)
    # Derive authoritative tenant_id strictly from legacy source (never polluted by corrupted v2 crosswalk!)
    legacy_tid = derive_tenant_id(leg["tenant_tax_key"], s) if leg else None
    region = leg["region_code"] if leg else None

    if leg:
        mode = resolve_read_mode(conn, legacy_tid, region)
        if mode == "legacy":
            # Strictly never touch v2 tables in legacy mode!
            return _format_legacy_advertiser(leg, legacy_tid, "legacy")
    else:
        v2_only = resolve_advertiser_v2(conn, legacy_account_id)
        if not v2_only:
            return None
        region = next((r["region_code"] for r in v2_only["linked_legacy_accounts"]
                       if r["legacy_account_id"] == legacy_account_id), None)
        if resolve_read_mode(conn, v2_only["tenant_id"], region) == "shadow":
            _record_online_diff(conn, "advertiser", legacy_account_id, "missing_legacy", "missing_legacy", "present")
        return {"legacy_account_id": legacy_account_id, **v2_only, "read_source": "v2_fallback"}

    v2 = resolve_advertiser_v2(conn, legacy_account_id)
    if mode == "v2":
        if v2:
            return {"legacy_account_id": legacy_account_id, **v2, "read_source": "v2"}
        return _format_legacy_advertiser(leg, legacy_tid, "legacy_fallback")

    # shadow mode: always return legacy-authoritative tenant_id & fields while logging diffs
    if not v2:
        q = _is_quarantined(conn, "legacy_advertisers", legacy_account_id)
        _record_online_diff(conn, "advertiser", legacy_account_id, "presence", "legacy_present", "quarantined" if q else "missing_v2")
    else:
        if v2["tenant_id"] != legacy_tid:
            _record_online_diff(conn, "advertiser", legacy_account_id, "tenant_id", legacy_tid, v2["tenant_id"])
        if v2["currency"] != leg["currency"]:
            _record_online_diff(conn, "advertiser", legacy_account_id, "currency", leg["currency"], v2["currency"])
        if v2["status"] != leg["status"]:
            _record_online_diff(conn, "advertiser", legacy_account_id, "status", leg["status"], v2["status"])
    return _format_legacy_advertiser(leg, legacy_tid, "shadow")


def read_campaign_routed(conn: sqlite3.Connection, campaign_id: str, salt: str | None = None) -> dict[str, Any] | None:
    s = salt or get_secret_salt()
    leg = legacy_repo.get_campaign(conn, campaign_id)
    legacy_tid: str | None = None
    region: str | None = None
    if leg:
        adv = legacy_repo.get_advertiser(conn, leg["legacy_account_id"])
        legacy_tid = derive_tenant_id(adv["tenant_tax_key"], s) if adv else None
        region = leg["region_code"]
        mode = resolve_read_mode(conn, legacy_tid, region)
        if mode == "legacy":
            # Strictly never query v2 tables in legacy mode!
            return _format_legacy_campaign(conn, leg, legacy_tid, "legacy")
    else:
        v2_only = get_campaign_v2(conn, campaign_id)
        if not v2_only:
            return None
        if resolve_read_mode(conn, v2_only["tenant_id"], v2_only["region_code"]) == "shadow":
            _record_online_diff(conn, "campaign", campaign_id, "missing_legacy", "missing_legacy", "present")
        return {**v2_only, "read_source": "v2_fallback"}

    v2 = get_campaign_v2(conn, campaign_id)
    if mode == "v2":
        if v2:
            return {**v2, "read_source": "v2"}
        return _format_legacy_campaign(conn, leg, legacy_tid, "legacy_fallback")

    # shadow mode: full parity check with legacy-authoritative response
    if not v2:
        q = _is_quarantined(conn, "legacy_campaigns", campaign_id)
        _record_online_diff(conn, "campaign", campaign_id, "presence", "legacy_present", "quarantined" if q else "missing_v2")
    else:
        if legacy_tid and v2["tenant_id"] != legacy_tid:
            _record_online_diff(conn, "campaign", campaign_id, "tenant_id", legacy_tid, v2["tenant_id"])
        if v2.get("latest_version") is None:
            _record_online_diff(conn, "campaign", campaign_id, "latest_version", "present", "missing")
        else:
            latest = v2["latest_version"]["version_no"]
            if v2["current_version"] != latest:
                _record_online_diff(conn, "campaign", campaign_id, "current_version", latest, v2["current_version"])
            if v2["targeting"] != parse_targeting(leg["targeting_raw"])[0]:
                _record_online_diff(conn, "campaign", campaign_id, "targeting_json", "legacy", "invalid_or_different")
            exp_pm = normalize_pricing_model(leg["pricing_model"])
            if exp_pm and v2.get("pricing_model") != exp_pm:
                _record_online_diff(conn, "campaign", campaign_id, "pricing_model", exp_pm, v2.get("pricing_model"))
            exp_bid = parse_amount_micros(leg["bid_price_raw"])
            if exp_bid is not None and v2.get("bid_micros") != exp_bid:
                _record_online_diff(conn, "campaign", campaign_id, "bid_micros", exp_bid, v2.get("bid_micros"))
        if v2["status"] != leg["status"]:
            _record_online_diff(conn, "campaign", campaign_id, "status", leg["status"], v2["status"])
        exp_upd = normalize_utc_timestamp(leg["updated_at"])
        if exp_upd and v2["updated_at_utc"] != exp_upd:
            _record_online_diff(conn, "campaign", campaign_id, "updated_at_utc", exp_upd, v2["updated_at_utc"])
    return _format_legacy_campaign(conn, leg, legacy_tid, "shadow")


def read_ledger_routed(conn: sqlite3.Connection, entry_id: str, salt: str | None = None) -> dict[str, Any] | None:
    s = salt or get_secret_salt()
    leg = ledger_repo.get_ledger_entry_legacy(conn, entry_id)
    legacy_tid: str | None = None
    region: str | None = None
    if leg:
        adv = legacy_repo.get_advertiser(conn, leg["legacy_account_id"])
        legacy_tid = derive_tenant_id(adv["tenant_tax_key"], s) if adv else None
        region = leg["region_code"]
        mode = resolve_read_mode(conn, legacy_tid, region)
        if mode == "legacy":
            # Strictly never query v2 tables in legacy mode!
            return {**leg, "tenant_id": legacy_tid, "read_source": "legacy"}
    else:
        v2_row = conn.execute("SELECT * FROM billing_ledger_v2 WHERE entry_id = ?", (entry_id,)).fetchone() if _has_table(conn, "billing_ledger_v2") else None
        if not v2_row:
            return None
        if resolve_read_mode(conn, v2_row["tenant_id"], v2_row["region_code"]) == "shadow":
            _record_online_diff(conn, "ledger", entry_id, "missing_legacy", "missing_legacy", "present")
        return {**dict(v2_row), "read_source": "v2_fallback"}

    v2_row = conn.execute("SELECT * FROM billing_ledger_v2 WHERE entry_id = ?", (entry_id,)).fetchone() if _has_table(conn, "billing_ledger_v2") else None
    v2 = dict(v2_row) if v2_row else None
    if mode == "v2":
        if v2:
            return {**v2, "read_source": "v2"}
        return {**leg, "tenant_id": legacy_tid, "read_source": "legacy_fallback"}

    # shadow mode
    if not v2:
        q = _is_quarantined(conn, "legacy_ledger_entries", entry_id)
        _record_online_diff(conn, "ledger", entry_id, "presence", "legacy_present", "quarantined" if q else "missing_v2")
    else:
        if legacy_tid and v2["tenant_id"] != legacy_tid:
            _record_online_diff(conn, "ledger", entry_id, "tenant_id", legacy_tid, v2["tenant_id"])
        exp_m = parse_amount_micros(leg["amount_raw"])
        if exp_m is not None and v2["amount_micros"] != exp_m:
            _record_online_diff(conn, "ledger", entry_id, "amount_micros", exp_m, v2["amount_micros"])
        if v2["currency"] != leg["currency"]:
            _record_online_diff(conn, "ledger", entry_id, "currency", leg["currency"], v2["currency"])
        if v2["campaign_id"] != leg["campaign_id"]:
            _record_online_diff(conn, "ledger", entry_id, "campaign_id", leg["campaign_id"], v2["campaign_id"])
    return {**leg, "tenant_id": legacy_tid, "read_source": "shadow"}
