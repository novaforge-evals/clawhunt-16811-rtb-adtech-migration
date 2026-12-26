"""Cross-region unified daily budget gate (works cleanly both before and after backfill)."""
from __future__ import annotations

import sqlite3
from typing import Any

from .normalizers import parse_amount_micros


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)).fetchone() is not None


def first_valid_budget(conn: sqlite3.Connection, tax_key: str) -> int:
    """Use source insertion order, independent of region and cursor order."""
    for (raw,) in conn.execute(
        "SELECT daily_budget_raw FROM legacy_advertisers WHERE tenant_tax_key=? ORDER BY rowid", (tax_key,)
    ):
        amount = parse_amount_micros(raw)
        if amount is not None:
            return amount
    raise ValueError("No valid tenant budget")


def compute_tenant_spend_micros(
    conn: sqlite3.Connection,
    tenant_tax_key: str,
    tenant_id: str | None = None,
) -> tuple[int, list[str]]:
    """Sum exact integer microdollars across ALL regions sharing tenant_tax_key.

    Unions billing_ledger_v2 and unmigrated legacy_ledger_entries (deduped by entry_id)
    so the budget gate has zero blind window during partial migration or pre-backfill traffic.
    """
    acc_rows = conn.execute(
        "SELECT legacy_account_id FROM legacy_advertisers WHERE tenant_tax_key = ?",
        (tenant_tax_key,),
    ).fetchall()
    acc_ids = [r["legacy_account_id"] for r in acc_rows]
    seen_entries: set[str] = set()
    total_micros = 0

    if tenant_id and _has_table(conn, "billing_ledger_v2"):
        for r in conn.execute(
            "SELECT entry_id, amount_micros FROM billing_ledger_v2 WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall():
            seen_entries.add(r["entry_id"])
            total_micros += int(r["amount_micros"])

    if acc_ids:
        placeholders = ",".join("?" for _ in acc_ids)
        for r in conn.execute(
            f"SELECT entry_id, amount_raw FROM legacy_ledger_entries WHERE legacy_account_id IN ({placeholders})",
            acc_ids,
        ).fetchall():
            eid = r["entry_id"]
            if eid in seen_entries:
                continue
            m = parse_amount_micros(r["amount_raw"])
            if m is not None:
                seen_entries.add(eid)
                total_micros += m

    return total_micros, acc_ids


def check_budget_limit(
    *,
    current_spend_micros: int,
    charge_micros: int,
    daily_budget_micros: int,
    tenant_id: str,
    campaign_id: str,
    region_code: str,
) -> dict[str, Any] | None:
    if charge_micros <= 0:
        return None
    projected = current_spend_micros + charge_micros
    if projected > daily_budget_micros:
        return {
            "tenant_id": tenant_id,
            "campaign_id": campaign_id,
            "region_code": region_code,
            "current_spend_micros": current_spend_micros,
            "charge_micros": charge_micros,
            "projected_spend_micros": projected,
            "daily_budget_micros": daily_budget_micros,
            "reason": f"Cross-region daily budget exceeded for campaign {campaign_id} ({projected} > {daily_budget_micros} micros)",
        }
    return None
