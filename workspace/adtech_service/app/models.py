"""Pydantic request schemas for legacy RTB AdTech API."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class LegacyAdvertiserCreate(BaseModel):
    legacy_account_id: str
    tenant_tax_key: str
    region_code: str = Field(pattern="^(US|EU|AP)$")
    company_name: str
    billing_email: str
    api_key_raw: str
    tax_id_raw: str
    daily_budget_raw: str = "1000.000000"
    currency: str = "USD"
    status: str = "active"
    created_at: str | None = None


class LegacyCampaignCreate(BaseModel):
    campaign_id: str | None = None
    legacy_account_id: str
    region_code: str = Field(pattern="^(US|EU|AP)$")
    campaign_name: str
    pricing_model: str
    bid_price_raw: str
    budget_cap_raw: str
    targeting: Any = Field(default_factory=list)
    frequency_cap_per_user: int = 3
    status: str = "active"
    created_at: str | None = None
    editor_id: str = "system"
    change_reason: str = "initial"
    idempotency_key: str | None = None


class LegacyCampaignUpdate(BaseModel):
    pricing_model: str
    bid_price_raw: str
    budget_cap_raw: str
    targeting: Any = None
    frequency_cap_per_user: int | None = None
    status: str | None = None
    updated_at: str | None = None
    editor_id: str = "ops"
    change_reason: str = "amendment"
    idempotency_key: str | None = None


class LegacyEventCreate(BaseModel):
    event_id: str | None = None
    campaign_id: str
    legacy_account_id: str
    region_code: str = Field(pattern="^(US|EU|AP)$")
    event_type: str
    impression_id: str
    click_fingerprint: str = ""
    device_token_raw: str = "SYN-DEV-0000000"
    clearing_price_raw: str = "0.000000"
    event_at: str | None = None
    actor_id: str = "rtb-edge"
    override_reason: str | None = None
    idempotency_key: str | None = None


class LegacyLedgerCreate(BaseModel):
    entry_id: str | None = None
    campaign_id: str
    legacy_account_id: str
    region_code: str = Field(pattern="^(US|EU|AP)$")
    event_id: str = ""
    entry_type: str = "spend"
    amount_raw: str
    currency: str = "USD"
    recorded_at: str | None = None
    actor_id: str = "billing-edge"
    override_reason: str | None = None
    idempotency_key: str | None = None
