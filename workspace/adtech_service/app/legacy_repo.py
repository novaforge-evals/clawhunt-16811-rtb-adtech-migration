"""Legacy flat-table repository (intentionally exhibits migration deficiencies)."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_advertiser(conn: sqlite3.Connection, legacy_account_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM legacy_advertisers WHERE legacy_account_id = ?", (legacy_account_id,)).fetchone()
    return dict(row) if row else None


def create_advertiser(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    conn.execute(
        """
        INSERT INTO legacy_advertisers
        (legacy_account_id, tenant_tax_key, region_code, company_name, billing_email, api_key_raw, tax_id_raw, daily_budget_raw, currency, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payload["legacy_account_id"], payload["tenant_tax_key"], payload["region_code"],
            payload["company_name"], payload["billing_email"], payload["api_key_raw"],
            payload["tax_id_raw"], payload.get("daily_budget_raw", "1000.000000"),
            payload.get("currency", "USD"), payload.get("status", "active"),
            payload.get("created_at") or _now_iso(),
        ),
    )
    conn.commit()
    return get_advertiser(conn, payload["legacy_account_id"]) or {}


def get_campaign(conn: sqlite3.Connection, campaign_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM legacy_campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    return dict(row) if row else None


def list_creatives_for_campaign(conn: sqlite3.Connection, campaign_id: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM legacy_creatives WHERE campaign_id = ? ORDER BY creative_id", (campaign_id,)).fetchall()
    return [dict(r) for r in rows]


def create_campaign(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    cid = payload.get("campaign_id") or f"CMP-LIVE-{uuid.uuid4().hex[:8].upper()}"
    ts = payload.get("created_at") or _now_iso()
    tgt = payload.get("targeting", [])
    tgt_str = tgt if isinstance(tgt, str) else json.dumps(tgt, ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO legacy_campaigns
        (campaign_id, legacy_account_id, region_code, campaign_name, pricing_model, bid_price_raw, budget_cap_raw, targeting_raw, frequency_cap_per_user, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cid, payload["legacy_account_id"], payload["region_code"], payload["campaign_name"],
            payload["pricing_model"], payload["bid_price_raw"], payload["budget_cap_raw"],
            tgt_str, payload.get("frequency_cap_per_user", 3), payload.get("status", "active"), ts, ts,
        ),
    )
    conn.commit()
    return get_campaign(conn, cid) or {}


def update_campaign_inplace(conn: sqlite3.Connection, campaign_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    existing = get_campaign(conn, campaign_id)
    if not existing:
        return None
    # Deficiency: overwrites historical pricing/bid/targeting in place with no version chain
    tgt = payload.get("targeting")
    tgt_str = (tgt if isinstance(tgt, str) else json.dumps(tgt, ensure_ascii=False)) if tgt is not None else existing["targeting_raw"]
    conn.execute(
        """
        UPDATE legacy_campaigns
        SET pricing_model = ?, bid_price_raw = ?, budget_cap_raw = ?, targeting_raw = ?,
            frequency_cap_per_user = ?, status = ?, updated_at = ?
        WHERE campaign_id = ?
        """,
        (
            payload["pricing_model"], payload["bid_price_raw"], payload["budget_cap_raw"], tgt_str,
            payload.get("frequency_cap_per_user") if payload.get("frequency_cap_per_user") is not None else existing["frequency_cap_per_user"],
            payload.get("status") or existing["status"], payload.get("updated_at") or _now_iso(), campaign_id,
        ),
    )
    conn.commit()
    return get_campaign(conn, campaign_id)


def create_event_legacy(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    eid = payload.get("event_id") or f"EVT-LIVE-{uuid.uuid4().hex[:8].upper()}"
    ts = payload.get("event_at") or _now_iso()
    conn.execute(
        """
        INSERT INTO legacy_ad_events
        (event_id, campaign_id, legacy_account_id, region_code, event_type, impression_id, click_fingerprint, device_token_raw, clearing_price_raw, event_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            eid, payload["campaign_id"], payload["legacy_account_id"], payload["region_code"],
            payload["event_type"], payload["impression_id"], payload.get("click_fingerprint", ""),
            payload.get("device_token_raw", "SYN-DEV-0000000"), payload.get("clearing_price_raw", "0.000000"), ts,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM legacy_ad_events WHERE event_id = ?", (eid,)).fetchone()
    return dict(row) if row else {}


def spend_summary_legacy(conn: sqlite3.Connection) -> dict[str, Any]:
    # Deficiency: leaks raw plaintext billing_email, api_key_raw, tax_id_raw
    rows = conn.execute(
        """
        SELECT a.legacy_account_id, a.region_code, a.company_name, a.billing_email, a.api_key_raw, a.tax_id_raw,
               COUNT(l.entry_id) AS entry_count
        FROM legacy_advertisers a
        LEFT JOIN legacy_ledger_entries l ON l.legacy_account_id = a.legacy_account_id
        GROUP BY a.legacy_account_id ORDER BY a.legacy_account_id LIMIT 100
        """
    ).fetchall()
    return {"source": "legacy", "advertisers": [dict(r) for r in rows]}
