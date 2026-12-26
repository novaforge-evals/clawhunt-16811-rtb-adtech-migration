"""Normalized /api/v2 routes with immutable versions, click idempotency, budget gate, de-identified exports & per-advertiser routing."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from . import legacy_repo, migration_repo
from .db import get_connection
from .models import (
    LegacyCampaignCreate,
    LegacyCampaignUpdate,
    LegacyEventCreate,
    LegacyLedgerCreate,
)

router = APIRouter(prefix="/api/v2", tags=["adtech-v2"])


class RoutingUpdate(BaseModel):
    read_mode: str = Field(pattern="^(legacy|shadow|v2)$")
    dual_write_enabled: bool = True


@router.get("/advertisers/{id_or_tenant}")
def read_advertiser_v2(id_or_tenant: str):
    conn = get_connection()
    try:
        adv = migration_repo.resolve_advertiser_v2(conn, id_or_tenant)
        if not adv:
            raise HTTPException(status_code=404, detail="Advertiser not found")
        return adv
    finally:
        conn.close()


@router.get("/campaigns/{campaign_id}")
def read_campaign_v2(campaign_id: str):
    conn = get_connection()
    try:
        cmp = migration_repo.get_campaign_v2(conn, campaign_id)
        if not cmp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return cmp
    finally:
        conn.close()


@router.get("/campaigns/{campaign_id}/versions")
def read_campaign_versions(campaign_id: str):
    conn = get_connection()
    try:
        if not migration_repo.get_campaign_v2(conn, campaign_id):
            raise HTTPException(status_code=404, detail="Campaign not found")
        return {"campaign_id": campaign_id, "versions": migration_repo.get_campaign_versions(conn, campaign_id)}
    finally:
        conn.close()


@router.post("/campaigns", status_code=201)
def create_campaign_v2(body: LegacyCampaignCreate):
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
def update_campaign_v2(campaign_id: str, body: LegacyCampaignUpdate):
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
def create_event_v2(body: LegacyEventCreate):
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


@router.post("/ledger", status_code=201)
def create_ledger_v2(body: LegacyLedgerCreate):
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
def read_spend_summary_v2():
    conn = get_connection()
    try:
        return migration_repo.spend_summary_deidentified(conn)
    finally:
        conn.close()


@router.get("/exports/tenant-audit")
def export_tenant_audit_v2(region: str = Query("US", pattern="^(US|EU|AP|us|eu|ap)$")):
    conn = get_connection()
    try:
        return migration_repo.export_tenant_audit_deidentified(conn, region)
    finally:
        conn.close()


@router.get("/ledger/summary")
def read_ledger_summary_v2():
    conn = get_connection()
    try:
        return migration_repo.get_ledger_summary_v2(conn)
    finally:
        conn.close()


@router.get("/admin/routing")
def get_routing():
    conn = get_connection()
    try:
        return {"flags": migration_repo.list_routing_flags(conn)}
    finally:
        conn.close()


@router.post("/admin/routing/region/{region_code}")
def update_region_routing(region_code: str, body: RoutingUpdate):
    reg = region_code.upper()
    if reg not in ("US", "EU", "AP"):
        raise HTTPException(status_code=422, detail=f"Unknown region: {reg}")
    conn = get_connection()
    try:
        return migration_repo.set_routing_flag(conn, f"REGION:{reg}", body.read_mode, body.dual_write_enabled)
    finally:
        conn.close()


@router.post("/admin/routing/advertiser/{id_or_tenant}")
def update_advertiser_routing(id_or_tenant: str, body: RoutingUpdate):
    conn = get_connection()
    try:
        leg = legacy_repo.get_advertiser(conn, id_or_tenant)
        tid = migration_repo.derive_tenant_id(leg["tenant_tax_key"]) if leg else id_or_tenant
        return migration_repo.set_routing_flag(conn, tid, body.read_mode, body.dual_write_enabled)
    finally:
        conn.close()
