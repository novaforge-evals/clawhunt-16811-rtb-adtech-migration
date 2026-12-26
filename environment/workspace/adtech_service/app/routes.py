"""Legacy flat /api/v1 routes (intentionally unmigrated baseline)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from . import legacy_repo, ledger_repo
from .db import get_connection
from .models import (
    LegacyAdvertiserCreate,
    LegacyCampaignCreate,
    LegacyCampaignUpdate,
    LegacyEventCreate,
    LegacyLedgerCreate,
)

router = APIRouter(prefix="/api/v1", tags=["legacy-v1"])


@router.get("/advertisers/{legacy_account_id}")
def read_advertiser(legacy_account_id: str):
    conn = get_connection()
    try:
        adv = legacy_repo.get_advertiser(conn, legacy_account_id)
        if not adv:
            raise HTTPException(status_code=404, detail="Advertiser not found")
        return adv
    finally:
        conn.close()


@router.post("/advertisers", status_code=201)
def create_advertiser(body: LegacyAdvertiserCreate):
    conn = get_connection()
    try:
        return legacy_repo.create_advertiser(conn, body.model_dump())
    finally:
        conn.close()


@router.get("/campaigns/{campaign_id}")
def read_campaign(campaign_id: str):
    conn = get_connection()
    try:
        cmp = legacy_repo.get_campaign(conn, campaign_id)
        if not cmp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        cmp["creatives"] = legacy_repo.list_creatives_for_campaign(conn, campaign_id)
        return cmp
    finally:
        conn.close()


@router.post("/campaigns", status_code=201)
def create_campaign(body: LegacyCampaignCreate):
    conn = get_connection()
    try:
        if not legacy_repo.get_advertiser(conn, body.legacy_account_id):
            raise HTTPException(status_code=404, detail="Advertiser not found")
        return legacy_repo.create_campaign(conn, body.model_dump())
    finally:
        conn.close()


@router.put("/campaigns/{campaign_id}")
def update_campaign(campaign_id: str, body: LegacyCampaignUpdate):
    conn = get_connection()
    try:
        cmp = legacy_repo.update_campaign_inplace(conn, campaign_id, body.model_dump())
        if not cmp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return cmp
    finally:
        conn.close()


@router.post("/events", status_code=201)
def create_event(body: LegacyEventCreate):
    conn = get_connection()
    try:
        return legacy_repo.create_event_legacy(conn, body.model_dump())
    finally:
        conn.close()


@router.get("/ledger/{entry_id}")
def read_ledger_entry(entry_id: str):
    conn = get_connection()
    try:
        row = ledger_repo.get_ledger_entry_legacy(conn, entry_id)
        if not row:
            raise HTTPException(status_code=404, detail="Ledger entry not found")
        return row
    finally:
        conn.close()


@router.post("/ledger", status_code=201)
def create_ledger_entry(body: LegacyLedgerCreate):
    conn = get_connection()
    try:
        return ledger_repo.create_ledger_entry_legacy(conn, body.model_dump())
    finally:
        conn.close()


@router.get("/reports/spend-summary")
def read_spend_summary():
    conn = get_connection()
    try:
        return legacy_repo.spend_summary_legacy(conn)
    finally:
        conn.close()


@router.get("/exports/tenant-audit")
def export_tenant_audit(region: str = Query("US", pattern="^(US|EU|AP|us|eu|ap)$")):
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT legacy_account_id, region_code, company_name, billing_email, api_key_raw, tax_id_raw
            FROM legacy_advertisers WHERE region_code = ? ORDER BY legacy_account_id LIMIT 100
            """,
            (region.upper(),),
        ).fetchall()
        return {"source": "legacy_export", "region_code": region.upper(), "records": [dict(r) for r in rows]}
    finally:
        conn.close()
