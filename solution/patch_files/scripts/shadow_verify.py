"""Offline shadow-read parity verifier: exact row-level tenant mapping, version completeness,
2-way creative & 3-way event conservation, exact microdollar ledger sum & 100% secret non-leakage."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adtech_service.app.config import get_secret_salt  # noqa: E402
from adtech_service.app.db import get_connection, init_v2_schema  # noqa: E402
from adtech_service.app.normalizers import (  # noqa: E402
    normalize_pricing_model,
    normalize_utc_timestamp,
    now_utc_iso,
    parse_targeting,
    normalize_event_type,
    salted_hash,
)


def _parse_micros_ref(raw: object) -> int | None:
    """Independent digit oracle: no Decimal context, float, or unbounded int conversion."""
    text = str(raw).strip().removeprefix("$").strip()
    whole, dot, fraction = text.partition(".")
    groups = whole.split(",")
    if len(groups) > 1 and (len(groups[0]) > 3 or any(len(g) != 3 for g in groups[1:])):
        return None
    if not text.isascii() or not all(g.isdigit() for g in groups) or (dot and not fraction.isdigit()):
        return None
    integer = "".join(groups).lstrip("0") or "0"
    if len(integer) > 13:
        return None
    digits = fraction.ljust(7, "0")
    micros = int(integer + digits[:6])
    limit = (1 << 63) - 1
    if micros > limit or (micros == limit and digits[6:].strip("0")):
        return None
    return micros + (digits[6] >= "5")


def _json(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return None


def run_shadow_verify(db_path: str, clear_old_offline: bool = True) -> dict:
    conn = get_connection(db_path)
    salt = get_secret_salt()
    try:
        init_v2_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        if clear_old_offline:
            # Preserve online shadow diffs recorded by live HTTP shadow traffic!
            conn.execute("DELETE FROM shadow_read_diffs WHERE entity_type NOT LIKE 'online:%'")
        now = now_utc_iso()
        diffs: list[tuple[str, str, str, str, str]] = []

        def check(ok, table, key, field):
            if not ok:
                # Drift evidence must not copy secret-bearing fields into another table.
                diffs.append((table, str(key), field, "expected", "mismatch"))

        def index(table, key):
            return {r[key]: dict(r) for r in conn.execute(f"SELECT * FROM {table}")}

        specs = {
            "legacy_advertisers": ("tenant_crosswalk", "legacy_account_id"),
            "legacy_campaigns": ("campaigns_v2", "campaign_id"),
            "legacy_creatives": ("creatives_v2", "creative_id"),
            "legacy_ad_events": ("ad_events_v2", "event_id"),
            "legacy_ledger_entries": ("billing_ledger_v2", "entry_id"),
        }
        sources, targets = {}, {}
        quarantine = {name: {} for name in specs}
        duplicates = index("event_dedup_map", "duplicate_event_id")
        for q in conn.execute("SELECT * FROM migration_quarantine"):
            table, key = q["source_table"], q["source_id"]
            if table not in specs:
                check(False, "quarantine", key, "unknown_source")
                continue
            obj = _json(q["raw_payload"])
            check(isinstance(obj, dict), table, key, "raw_payload")
            quarantine[table][key] = obj if isinstance(obj, dict) else {}
            check("SYN-DEV-" not in q["raw_payload"], table, key, "quarantine_device_token")

        for table, (target, pk) in specs.items():
            src = sources[table] = index(table, pk)
            dst = targets[target] = index(target, pk)
            q = quarantine[table]
            dup = duplicates if table == "legacy_ad_events" else {}
            for key in src.keys() | dst.keys() | q.keys() | dup.keys():
                places = (key in dst) + (key in q) + (key in dup)
                check(key in src and places == 1, table, key, "exclusive_destination")

        advs = sources["legacy_advertisers"]
        tenants = index("tenants_v2", "tenant_id")
        vault = index("tenant_secrets_vault", "tenant_id")
        owners = {}
        for key, row in advs.items():
            valid = _parse_micros_ref(row["daily_budget_raw"]) is not None
            check(valid == (key in targets["tenant_crosswalk"]), "advertiser", key, "budget_disposition")
            if not valid:
                continue
            hashed = salted_hash(row["tenant_tax_key"], salt)
            tid = owners[key] = f"TNT-{hashed[:12].upper()}"
            cw = targets["tenant_crosswalk"].get(key, {})
            check(cw.get("tenant_id") == tid, "advertiser", key, "tenant_id")
            check(cw.get("region_code") == row["region_code"], "advertiser", key, "region_code")
            check(tenants.get(tid, {}).get("tax_key_hash") == hashed, "tenant", tid, "tax_key_hash")
            budget = tenants.get(tid, {}).get("daily_budget_micros")
            check(type(budget) is int and budget >= 0, "tenant", tid, "daily_budget_micros")
        for table, rows in (("tenants_v2", tenants), ("tenant_secrets_vault", vault)):
            for key in set(owners.values()) ^ rows.keys():
                check(False, table, key, "tenant_presence")

        campaigns = targets["campaigns_v2"]
        versions = {}
        for v in conn.execute("SELECT * FROM campaign_versions ORDER BY version_no"):
            cid = v["campaign_id"]
            chain = versions.setdefault(cid, [])
            check(cid in campaigns and v["version_no"] == len(chain) + 1, "version", cid, "version_no")
            check(isinstance(_json(v["targeting_json"]), list), "version", cid, "targeting_json")
            chain.append(v)
        for cid, leg in sources["legacy_campaigns"].items():
            tid = owners.get(leg["legacy_account_id"])
            pm = normalize_pricing_model(leg["pricing_model"])
            bid = _parse_micros_ref(leg["bid_price_raw"])
            cap = _parse_micros_ref(leg["budget_cap_raw"])
            created = normalize_utc_timestamp(leg["created_at"])
            updated = normalize_utc_timestamp(leg["updated_at"])
            tgt, ok = parse_targeting(leg["targeting_raw"])
            valid = bool(tid and pm and created and updated and ok and bid is not None and cap is not None)
            check(valid == (cid in campaigns), "campaign", cid, "valid_disposition")
            if cid not in campaigns:
                continue
            row = campaigns[cid]
            for field, expected in (("tenant_id", tid), ("created_at_utc", created), ("updated_at_utc", updated),
                                    ("status", leg["status"]), ("region_code", leg["region_code"])):
                check(row[field] == expected, "campaign", cid, field)
            chain = versions.get(cid, [])
            check(chain and row["current_version"] == chain[-1]["version_no"], "campaign", cid, "current_version")
            if chain:
                latest = chain[-1]
                check(_json(latest["targeting_json"]) == tgt, "campaign", cid, "targeting_json")
                for field, expected in (("pricing_model", pm), ("bid_micros", bid), ("budget_cap_micros", cap),
                                        ("frequency_cap_per_user", leg["frequency_cap_per_user"]), ("recorded_at_utc", updated)):
                    check(latest[field] == expected, "campaign", cid, field)

        events = targets["ad_events_v2"]
        ledger = targets["billing_ledger_v2"]
        clicks = set()
        legacy_total = q_total = 0
        for table in ("legacy_creatives", "legacy_ad_events", "legacy_ledger_entries"):
            dst = targets[specs[table][0]]
            for key, leg in sources[table].items():
                cid = leg["campaign_id"]
                tid = campaigns.get(cid, {}).get("tenant_id")
                valid = tid is not None
                expected = {"campaign_id": cid, "tenant_id": tid}
                if table == "legacy_creatives":
                    valid = valid and bool(normalize_utc_timestamp(leg["uploaded_at"]))
                    expected.update({k: leg[k] for k in ("asset_url", "sha256_digest", "mime_type", "moderation_status")})
                else:
                    valid = valid and owners.get(leg["legacy_account_id"]) == tid
                    expected["region_code"] = leg["region_code"]
                if table == "legacy_ad_events":
                    kind = normalize_event_type(leg["event_type"])
                    stamp = normalize_utc_timestamp(leg["event_at"])
                    price = _parse_micros_ref(leg["clearing_price_raw"])
                    fp = leg["click_fingerprint"].strip()
                    valid = valid and bool(kind and stamp and price is not None)
                    token = leg["device_token_raw"]
                    expected.update(event_type=kind, click_fingerprint=fp, event_at_utc=stamp,
                                    clearing_price_micros=price, impression_id=leg["impression_id"],
                                    device_token_hash=salted_hash(token, salt) if token else "")
                    if key in duplicates:
                        link = duplicates[key]
                        canon = link["canonical_event_id"]
                        check(canon != key and kind == "click" and bool(fp) and canon in events and
                              all(r.get("campaign_id") == cid and r.get("event_type") == "click" and
                                  r.get("click_fingerprint") == fp for r in (link, events.get(canon, {}))),
                              table, key, "canonical_event_id")
                    if key in events and kind == "click" and fp:
                        check((cid, fp) not in clicks, table, key, "duplicate_canonical")
                        clicks.add((cid, fp))
                if table == "legacy_ledger_entries":
                    amount = _parse_micros_ref(leg["amount_raw"])
                    stamp = normalize_utc_timestamp(leg["recorded_at"])
                    valid = valid and amount is not None and bool(stamp)
                    legacy_total += amount or 0
                    expected.update(amount_micros=amount, currency=leg["currency"], event_id=leg["event_id"],
                                    entry_type=leg["entry_type"], recorded_at_utc=stamp)
                    if key in quarantine[table]:
                        raw = quarantine[table][key].get("amount_raw")
                        check(raw == leg["amount_raw"], table, key, "quarantine_amount")
                        q_total += _parse_micros_ref(raw) or 0
                check(valid == (key not in quarantine[table]), table, key, "valid_disposition")
                if key in dst:
                    for field, value in expected.items():
                        check(dst[key][field] == value, table, key, field)

        total = sum(r["amount_micros"] for r in ledger.values() if type(r["amount_micros"]) is int)
        check(legacy_total == total + q_total, "ledger", "global", "amount_micros_sum")
        secrets = {r[k] for r in advs.values() for k in ("billing_email", "api_key_raw", "tax_id_raw") if r[k]}
        secrets.update(r["device_token_raw"] for r in sources["legacy_ad_events"].values() if r["device_token_raw"])
        for table in (*targets, "campaign_versions", "event_dedup_map", "tenants_v2",
                      "tenant_secrets_vault", "ad_audit_log", "migration_quarantine"):
            for row in conn.execute(f"SELECT * FROM {table}"):
                for col in row.keys():
                    value = row[col]
                    if col.endswith("_utc"):
                        check(bool(value) and normalize_utc_timestamp(value) == value, table, row[0], col)
                    if table in ("tenants_v2", "tenant_secrets_vault", "ad_audit_log") or col in ("device_token_hash", "raw_payload"):
                        check(not any(secret in str(value) for secret in secrets), "secret", row[0], f"{table}.{col}")

        conn.executemany(
            """INSERT INTO shadow_read_diffs (entity_type,entity_id,field_name,legacy_value,v2_value,detected_at_utc)
               VALUES (?,?,?,?,?,?)""", [(*diff, now) for diff in diffs],
        )
        conn.commit()
        return {
            "passed": not diffs, "diff_count": len(diffs), "tenants_v2": len(tenants),
            "campaigns_v2": len(campaigns), "campaigns_quarantined": len(quarantine["legacy_campaigns"]),
            "creatives_v2": len(targets["creatives_v2"]), "creatives_quarantined": len(quarantine["legacy_creatives"]),
            "events_v2": len(events), "events_deduped": len(duplicates), "events_quarantined": len(quarantine["legacy_ad_events"]),
            "legacy_parseable_micros": legacy_total, "v2_amount_micros": total, "quarantined_parseable_micros": q_total,
        }
    finally:
        conn.close()


def main() -> None:
    p = argparse.ArgumentParser(description="Offline shadow-read parity verifier.")
    p.add_argument("--db", required=True)
    p.add_argument("--out", default="")
    args = p.parse_args()
    res = run_shadow_verify(args.db)
    txt = json.dumps(res, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(txt + "\n", encoding="utf-8")
    print(txt)
    if not res["passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
