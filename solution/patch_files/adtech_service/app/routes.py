"""Backwards-compatible /api/v1 routes upgraded with routed reads, dual-write, budget gate & de-identified exports."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from . import migration_repo
from .db import get_connection
from .models import (
    LegacyAdvertiserCreate,
    LegacyCampaignCreate,
    LegacyCampaignUpdate,
    LegacyEventCreate,
    LegacyLedgerCreate,
)

router = APIRouter(prefix="/api/v1", tags=["legacy-v1-compat"])


@router.get("/advertisers/{legacy_account_id}")
def read_advertiser(legacy_account_id: str):
    conn = get_connection()
    try:
        adv = migration_repo.read_advertiser_routed(conn, legacy_account_id)
        if not adv:
            raise HTTPException(status_code=404, detail="Advertiser not found")
        return adv
    finally:
        conn.close()


@router.post("/advertisers", status_code=201)
def create_advertiser(body: LegacyAdvertiserCreate):
    conn = get_connection()
    try:
        res = migration_repo.upsert_advertiser_dual_write(conn, body.model_dump())
        return {"legacy_account_id": body.legacy_account_id, **res}
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@router.get("/campaigns/{campaign_id}")
def read_campaign(campaign_id: str):
    conn = get_connection()
    try:
        cmp = migration_repo.read_campaign_routed(conn, campaign_id)
        if not cmp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return cmp
    finally:
        conn.close()


@router.post("/campaigns", status_code=201)
def create_campaign(body: LegacyCampaignCreate):
    conn = get_connection()
    try:
        return migration_repo.create_campaign_dual_write(conn, body.model_dump())
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@router.put("/campaigns/{campaign_id}")
def update_campaign(campaign_id: str, body: LegacyCampaignUpdate):
    conn = get_connection()
    try:
        cmp = migration_repo.update_campaign_dual_write(conn, campaign_id, body.model_dump())
        if not cmp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return cmp
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@router.post("/events", status_code=201)
def create_event(body: LegacyEventCreate):
    conn = get_connection()
    try:
        return migration_repo.create_event_dual_write(conn, body.model_dump())
    except migration_repo.BudgetExceededError as e:
        raise HTTPException(status_code=409, detail={"error": "daily_budget_exceeded", "conflict": e.conflict})
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@router.get("/ledger/{entry_id}")
def read_ledger_entry(entry_id: str):
    conn = get_connection()
    try:
        row = migration_repo.read_ledger_routed(conn, entry_id)
        if not row:
            raise HTTPException(status_code=404, detail="Ledger entry not found")
        return row
    finally:
        conn.close()


@router.post("/ledger", status_code=201)
def create_ledger_entry(body: LegacyLedgerCreate):
    conn = get_connection()
    try:
        return migration_repo.create_ledger_dual_write(conn, body.model_dump())
    except migration_repo.BudgetExceededError as e:
        raise HTTPException(status_code=409, detail={"error": "daily_budget_exceeded", "conflict": e.conflict})
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@router.get("/reports/spend-summary")
def read_spend_summary():
    conn = get_connection()
    try:
        return migration_repo.spend_summary_deidentified(conn)
    finally:
        conn.close()


@router.get("/exports/tenant-audit")
def export_tenant_audit(region: str = Query("US", pattern="^(US|EU|AP|us|eu|ap)$")):
    conn = get_connection()
    try:
        return migration_repo.export_tenant_audit_deidentified(conn, region)
    finally:
        conn.close()
