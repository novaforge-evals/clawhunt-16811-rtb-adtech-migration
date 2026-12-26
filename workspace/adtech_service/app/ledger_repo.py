"""Legacy ledger repository (intentionally uses naive binary float accumulation)."""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any


def get_ledger_entry_legacy(conn: sqlite3.Connection, entry_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM legacy_ledger_entries WHERE entry_id = ?", (entry_id,)).fetchone()
    return dict(row) if row else None


def create_ledger_entry_legacy(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    entry_id = payload.get("entry_id") or f"LED-LIVE-{uuid.uuid4().hex[:8].upper()}"
    ts = payload.get("recorded_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        """
        INSERT INTO legacy_ledger_entries
        (entry_id, campaign_id, legacy_account_id, region_code, event_id, entry_type, amount_raw, currency, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry_id, payload["campaign_id"], payload["legacy_account_id"], payload["region_code"],
            payload.get("event_id", ""), payload.get("entry_type", "spend"),
            payload["amount_raw"], payload.get("currency", "USD"), ts,
        ),
    )
    conn.commit()
    return get_ledger_entry_legacy(conn, entry_id) or {}


def ledger_totals_naive_float(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute("SELECT amount_raw FROM legacy_ledger_entries").fetchall()
    total = 0.0
    unparseable = 0
    for r in rows:
        raw = str(r["amount_raw"]).strip().replace(",", "").lstrip("$")
        try:
            total += float(raw)
        except ValueError:
            unparseable += 1
    return {"source": "legacy_naive_float", "entry_count": len(rows), "unparseable_count": unparseable, "total_float": total}
