"""Deterministic synthetic legacy RTB AdTech database generator (100% synthetic, zero real credentials/PII).

Generates 5 legacy tables with realistic zero-downtime migration traps:
- legacy_advertisers (cross-region duplicates + near-match same company_name/currency collisions!)
- legacy_campaigns (dirty pricing aliases, mixed timezones, semicolon/pipe/JSON targeting, invalid rows)
- legacy_creatives (valid + orphan creatives referencing missing/quarantined campaigns)
- legacy_ad_events (dirty event aliases, duplicate click fingerprints, orphan/corrupt events, microdollar prices)
- legacy_ledger_entries (up to 6-decimal microdollar strings, corrupt amounts like BAD_AMT/NaN/1e31/-5.00, orphan entries)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
from pathlib import Path

REGIONS = ["US", "EU", "AP"]

COMPANY_PREFIXES = ["Nova", "Apex", "Volt", "Helios", "Prism", "Orbit", "Pulse", "Quasar", "Solstice", "Vertex", "Kite", "Nimbus"]
COMPANY_SUFFIXES = ["Media", "Labs", "Commerce", "Retail", "Digital", "Games", "Studio", "Networks", "Direct", "Cloud"]

MESSY_PRICING_MODELS = ["CPM", "cpm", "cost_per_mille", "CPC", "cpc", "cost_per_click", "CPA", "cpa", "cost_per_action"]
INVALID_PRICING_MODELS = ["INVALID_MODEL", "???", "", "FREEBIE"]

MESSY_EVENT_TYPES = ["impression", "imp", "IMP", "click", "clk", "CLK", "conversion", "conv", "CONV"]
INVALID_EVENT_TYPES = ["BOT_GARBAGE", "???", ""]

TARGETING_GEOS = ["US", "CA", "GB", "DE", "FR", "JP", "SG", "AU"]
TARGETING_DEVICES = ["mobile", "desktop", "ctv", "tablet"]
TARGETING_SEGMENTS = ["sports", "tech", "travel", "gaming", "retail", "finance"]


def _make_legacy_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA foreign_keys=ON;

        CREATE TABLE IF NOT EXISTS legacy_advertisers (
            legacy_account_id TEXT PRIMARY KEY,
            tenant_tax_key TEXT NOT NULL,
            region_code TEXT NOT NULL,
            company_name TEXT NOT NULL,
            billing_email TEXT NOT NULL,
            api_key_raw TEXT NOT NULL,
            tax_id_raw TEXT NOT NULL,
            daily_budget_raw TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS legacy_campaigns (
            campaign_id TEXT PRIMARY KEY,
            legacy_account_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            campaign_name TEXT NOT NULL,
            pricing_model TEXT NOT NULL,
            bid_price_raw TEXT NOT NULL,
            budget_cap_raw TEXT NOT NULL,
            targeting_raw TEXT NOT NULL DEFAULT '[]',
            frequency_cap_per_user INTEGER NOT NULL DEFAULT 3,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (legacy_account_id) REFERENCES legacy_advertisers(legacy_account_id)
        );

        CREATE TABLE IF NOT EXISTS legacy_creatives (
            creative_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            asset_url TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            sha256_digest TEXT NOT NULL,
            moderation_status TEXT NOT NULL DEFAULT 'approved',
            uploaded_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS legacy_ad_events (
            event_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            legacy_account_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            event_type TEXT NOT NULL,
            impression_id TEXT NOT NULL,
            click_fingerprint TEXT NOT NULL DEFAULT '',
            device_token_raw TEXT NOT NULL,
            clearing_price_raw TEXT NOT NULL,
            event_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS legacy_ledger_entries (
            entry_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            legacy_account_id TEXT NOT NULL,
            region_code TEXT NOT NULL,
            event_id TEXT NOT NULL DEFAULT '',
            entry_type TEXT NOT NULL DEFAULT 'spend',
            amount_raw TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            recorded_at TEXT NOT NULL
        );
        """
    )


def _messy_ts(rng: random.Random, day_min: int = 1, day_max: int = 25) -> str:
    day = rng.randint(day_min, day_max)
    hour = rng.randint(0, 23)
    minute = rng.randint(0, 59)
    sec = rng.randint(0, 59)
    style = rng.randint(0, 3)
    if style == 0:
        return f"2026-11-{day:02d}T{hour:02d}:{minute:02d}:{sec:02d}Z"
    if style == 1:
        return f"2026-11-{day:02d} {hour:02d}:{minute:02d}:{sec:02d}+08:00"
    if style == 2:
        return f"2026-11-{day:02d}T{hour:02d}:{minute:02d}:{sec:02d}-05:00"
    return f"2026-11-{day:02d} {hour:02d}:{minute:02d}:{sec:02d}"


def _messy_targeting(rng: random.Random) -> str:
    geos = rng.sample(TARGETING_GEOS, k=2)
    dev = rng.choice(TARGETING_DEVICES)
    seg = rng.choice(TARGETING_SEGMENTS)
    style = rng.randint(0, 2)
    if style == 0:
        return json.dumps([{"geo": g, "device": dev, "segment": seg} for g in geos], ensure_ascii=False)
    if style == 1:
        return f"geo:{geos[0]}|device:{dev}|segment:{seg}; geo:{geos[1]}|device:{dev}|segment:{seg}"
    return f"{geos[0]}({dev}:{seg}); {geos[1]}({dev}:{seg})"


def generate_seed_db(
    db_path: str | Path,
    *,
    seed: int = 20261227,
    num_unique_tenants: int = 100,
    num_duplicate_pairs: int = 18,
    num_near_match_pairs: int = 6,
    num_campaigns: int = 240,
    num_invalid_campaigns: int = 12,
    num_valid_creatives: int = 90,
    num_orphan_creatives: int = 10,
    num_valid_events: int = 400,
    num_duplicate_clicks: int = 15,
    num_invalid_events: int = 12,
    num_ledger_entries: int = 320,
    num_invalid_ledger: int = 14,
) -> dict:
    db_path = Path(db_path)
    if db_path.exists():
        db_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    rng = random.Random(seed)
    conn = sqlite3.connect(str(db_path))
    _make_legacy_schema(conn)

    # 1. Advertisers (unique tenants + near-match same company_name/currency collisions + cross-region dup accounts)
    advertisers: list[tuple] = []
    base_tenants: list[dict] = []
    for i in range(1, num_unique_tenants + 1):
        tax_key = f"TAXKEY-{seed % 10000:04d}-{i:04d}"
        name = f"{rng.choice(COMPANY_PREFIXES)} {rng.choice(COMPANY_SUFFIXES)} {i:03d}"
        currency = "USD"
        region = REGIONS[i % len(REGIONS)]
        lacc = f"ACC-{region}-{i:04d}"
        email = f"billing{i:04d}@syn-adtech-{i % 17:02d}.example.test"
        api_key = f"SYN-ADKEY-{i:04d}-{rng.randint(100000, 999999)}"
        tax_id = f"SYN-TAX-{i:04d}-{rng.randint(1000, 9999)}"
        daily_budget = f"{rng.randint(500, 5000)}.{rng.randint(0, 999999):06d}"
        created_at = _messy_ts(rng, 1, 10)
        row = (lacc, tax_key, region, name, email, api_key, tax_id, daily_budget, currency, "active", created_at)
        advertisers.append(row)
        base_tenants.append({
            "legacy_account_id": lacc,
            "tenant_tax_key": tax_key,
            "region_code": region,
            "company_name": name,
            "currency": currency,
            "billing_email": email,
            "api_key_raw": api_key,
            "tax_id_raw": tax_id,
            "daily_budget_raw": daily_budget,
        })

    # Inject near-match collisions: copy company_name + currency from first num_near_match_pairs tenants
    for k in range(num_near_match_pairs):
        src_idx = k
        dst_idx = num_unique_tenants - 1 - k
        old = advertisers[dst_idx]
        src = advertisers[src_idx]
        advertisers[dst_idx] = (
            old[0], old[1], old[2], src[3], old[4], old[5], old[6], old[7], src[8], old[9], old[10]
        )
        base_tenants[dst_idx]["company_name"] = src[3]
        base_tenants[dst_idx]["currency"] = src[8]

    # Cross-region duplicate accounts sharing exact tenant_tax_key (distinct legacy_account_id & different region)
    dup_candidates = base_tenants[num_near_match_pairs : num_near_match_pairs + num_duplicate_pairs]
    for j, t in enumerate(dup_candidates, start=1):
        alt_region = REGIONS[(REGIONS.index(t["region_code"]) + 1) % len(REGIONS)]
        dup_id = f"ACC-{alt_region}-D{j:03d}"
        dup_email = f"eu-ops{j:03d}@syn-dup-{j % 11:02d}.example.test"
        dup_key = f"SYN-ADKEY-DUP{j:03d}-{rng.randint(100000, 999999)}"
        dup_tax = t["tax_id_raw"]
        advertisers.append((
            dup_id, t["tenant_tax_key"], alt_region, t["company_name"],
            dup_email, dup_key, dup_tax, t["daily_budget_raw"], t["currency"], "active", _messy_ts(rng, 2, 12),
        ))

    conn.executemany(
        """
        INSERT INTO legacy_advertisers
        (legacy_account_id, tenant_tax_key, region_code, company_name, billing_email, api_key_raw, tax_id_raw, daily_budget_raw, currency, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        advertisers,
    )

    # 2. Campaigns (valid + invalid pricing/amount/timestamp)
    all_acc_ids = [(a[0], a[2]) for a in advertisers]
    valid_campaigns: list[tuple[str, str, str]] = []
    campaigns: list[tuple] = []
    for i in range(1, num_campaigns + 1):
        cid = f"CMP-{i:05d}"
        lacc, reg = rng.choice(all_acc_ids)
        if i <= num_invalid_campaigns:
            trap = i % 3
            if trap == 0:
                pmodel = rng.choice(INVALID_PRICING_MODELS)
                bid = f"{rng.uniform(0.5, 5.0):.4f}"
                ts = _messy_ts(rng, 5, 20)
            elif trap == 1:
                pmodel = "CPM"
                bid = rng.choice(["BAD_PRICE", "-1.25", "NaN"])
                ts = _messy_ts(rng, 5, 20)
            else:
                pmodel = "CPC"
                bid = f"{rng.uniform(0.1, 2.5):.4f}"
                ts = "BAD_DATE"
            cap = f"{rng.randint(100, 2000)}.000000"
        else:
            pmodel = rng.choice(MESSY_PRICING_MODELS)
            bid = f"{rng.uniform(0.05, 12.0):.6f}"
            cap = f"{rng.randint(200, 5000)}.{rng.randint(0, 999999):06d}"
            ts = _messy_ts(rng, 5, 20)
            valid_campaigns.append((cid, lacc, reg))
        campaigns.append((
            cid, lacc, reg, f"Campaign {i:04d} ({reg})", pmodel, bid, cap,
            _messy_targeting(rng), rng.randint(1, 10), "active" if i % 7 != 0 else "paused", ts, ts,
        ))
    conn.executemany(
        """
        INSERT INTO legacy_campaigns
        (campaign_id, legacy_account_id, region_code, campaign_name, pricing_model, bid_price_raw, budget_cap_raw, targeting_raw, frequency_cap_per_user, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        campaigns,
    )

    # 3. Creatives (valid + orphan)
    creatives: list[tuple] = []
    for i in range(1, num_valid_creatives + 1):
        cid, _, _ = rng.choice(valid_campaigns)
        digest = hashlib.sha256(f"{seed}:creative:{i}".encode("utf-8")).hexdigest()
        creatives.append((
            f"CRT-{i:05d}", cid, f"https://cdn.example.test/assets/{i:05d}.png",
            "image/png", digest, "approved", _messy_ts(rng, 6, 22),
        ))
    for i in range(1, num_orphan_creatives + 1):
        bad_cid = "CMP-00001" if i % 2 == 0 and num_invalid_campaigns >= 1 else f"CMP-MISSING-{i:03d}"
        digest = hashlib.sha256(f"{seed}:orphan_crt:{i}".encode("utf-8")).hexdigest()
        creatives.append((
            f"CRT-ORPH-{i:04d}", bad_cid, f"https://cdn.example.test/orphans/{i:04d}.mp4",
            "video/mp4", digest, "pending", _messy_ts(rng, 6, 22),
        ))
    conn.executemany(
        """
        INSERT INTO legacy_creatives
        (creative_id, campaign_id, asset_url, mime_type, sha256_digest, moderation_status, uploaded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        creatives,
    )

    # 4. Ad events (valid + duplicate click fingerprints + invalid/orphan)
    events: list[tuple] = []
    click_seeds: list[tuple[str, str, str, str, str, str]] = []
    valid_event_refs: list[tuple[str, str, str, str]] = []
    for i in range(1, num_valid_events + 1):
        eid = f"EVT-{i:06d}"
        cid, lacc, reg = rng.choice(valid_campaigns)
        et_raw = rng.choice(MESSY_EVENT_TYPES)
        is_click = et_raw.lower() in ("click", "clk")
        imp_id = f"IMP-{seed % 1000:03d}-{i:06d}"
        fp = f"FP-{cid}-{i:06d}" if is_click else ""
        dev_tok = f"SYN-DEV-{rng.randint(1000000, 9999999)}"
        price = f"{rng.uniform(0.000100, 2.500000):.6f}"
        if i % 19 == 0:
            price = f"${price}"
        ts = _messy_ts(rng, 10, 25)
        events.append((eid, cid, lacc, reg, et_raw, imp_id, fp, dev_tok, price, ts))
        valid_event_refs.append((eid, cid, lacc, reg))
        if is_click:
            click_seeds.append((cid, lacc, reg, imp_id, fp, ts))

    # Guarantee enough click seeds for duplicate click injection
    while len(click_seeds) < num_duplicate_clicks:
        idx = len(events) + 1
        eid = f"EVT-{idx:06d}"
        cid, lacc, reg = rng.choice(valid_campaigns)
        imp_id = f"IMP-PAD-{idx:06d}"
        fp = f"FP-PAD-{idx:06d}"
        ts = _messy_ts(rng, 10, 25)
        events.append((eid, cid, lacc, reg, "click", imp_id, fp, f"SYN-DEV-{rng.randint(1000000, 9999999)}", "0.450000", ts))
        valid_event_refs.append((eid, cid, lacc, reg))
        click_seeds.append((cid, lacc, reg, imp_id, fp, ts))

    for j in range(1, num_duplicate_clicks + 1):
        cid, lacc, reg, imp_id, fp, ts = click_seeds[j - 1]
        events.append((
            f"EVT-DUP-{j:04d}", cid, lacc, reg, "CLK", imp_id, fp,
            f"SYN-DEV-{rng.randint(1000000, 9999999)}", "0.450000", ts,
        ))

    for j in range(1, num_invalid_events + 1):
        cid, lacc, reg = rng.choice(valid_campaigns)
        if j % 3 == 0:
            events.append((f"EVT-INV-{j:04d}", cid, lacc, reg, rng.choice(INVALID_EVENT_TYPES), f"IMP-BAD-{j}", "", f"SYN-DEV-B{j:05d}", "0.100000", _messy_ts(rng, 10, 25)))
        elif j % 3 == 1:
            events.append((f"EVT-INV-{j:04d}", f"CMP-GHOST-{j:03d}", lacc, reg, "impression", f"IMP-ORPH-{j}", "", f"SYN-DEV-O{j:05d}", "0.025000", _messy_ts(rng, 10, 25)))
        else:
            events.append((f"EVT-INV-{j:04d}", cid, lacc, reg, "click", f"IMP-BP-{j}", f"FP-BAD-{j}", f"SYN-DEV-P{j:05d}", "NaN", _messy_ts(rng, 10, 25)))

    conn.executemany(
        """
        INSERT INTO legacy_ad_events
        (event_id, campaign_id, legacy_account_id, region_code, event_type, impression_id, click_fingerprint, device_token_raw, clearing_price_raw, event_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        events,
    )

    # 5. Ledger entries (exact 6-decimal microdollars + corrupt/orphan entries)
    ledger: list[tuple] = []
    for i in range(1, num_ledger_entries + 1):
        entry_id = f"LED-{i:06d}"
        if i <= num_invalid_ledger:
            cid, lacc, reg = rng.choice(valid_campaigns)
            trap = i % 5
            if trap == 0:
                amt = "BAD_AMT"
                ev_id = ""
                ts = _messy_ts(rng, 10, 25)
            elif trap == 1:
                amt = "-5.000000"
                ev_id = ""
                ts = _messy_ts(rng, 10, 25)
            elif trap == 2:
                amt = "NaN"
                ev_id = ""
                ts = _messy_ts(rng, 10, 25)
            elif trap == 3:
                amt = "1e31"
                ev_id = ""
                ts = _messy_ts(rng, 10, 25)
            else:
                # Orphan parseable ledger entry referencing missing campaign
                cid = f"CMP-ORPH-{i:03d}"
                amt = f"{rng.randint(1, 50)}.{rng.randint(1, 999999):06d}"
                ev_id = ""
                ts = _messy_ts(rng, 10, 25)
        else:
            ev_id, cid, lacc, reg = rng.choice(valid_event_refs)
            dollars = rng.randint(0, 120)
            micros_frac = rng.randint(1, 999999)
            amt = f"{dollars}.{micros_frac:06d}"
            if i % 11 == 0:
                amt = f"${amt}"
            elif i % 17 == 0:
                dollars += 1000
                amt = f"{dollars:,}.{micros_frac:06d}"
            ts = _messy_ts(rng, 10, 25)
        ledger.append((entry_id, cid, lacc, reg, ev_id, "spend", amt, "USD", ts))

    conn.executemany(
        """
        INSERT INTO legacy_ledger_entries
        (entry_id, campaign_id, legacy_account_id, region_code, event_id, entry_type, amount_raw, currency, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ledger,
    )
    conn.commit()

    # Deterministic content SHA-256 across all 5 legacy tables
    h = hashlib.sha256()
    for tbl in ("legacy_advertisers", "legacy_campaigns", "legacy_creatives", "legacy_ad_events", "legacy_ledger_entries"):
        rows = conn.execute(f"SELECT * FROM {tbl} ORDER BY 1").fetchall()
        h.update(tbl.encode("utf-8"))
        for r in rows:
            h.update(json.dumps(r, ensure_ascii=False).encode("utf-8"))
    conn.close()

    manifest = {
        "seed": seed,
        "content_sha256": h.hexdigest(),
        "tables": {
            "legacy_advertisers": len(advertisers),
            "legacy_campaigns": len(campaigns),
            "legacy_creatives": len(creatives),
            "legacy_ad_events": len(events),
            "legacy_ledger_entries": len(ledger),
        },
    }
    return manifest


def main() -> None:
    p = argparse.ArgumentParser(description="Generate deterministic synthetic legacy RTB AdTech SQLite DB.")
    p.add_argument("--db", required=True)
    p.add_argument("--seed", type=int, default=20261227)
    p.add_argument("--manifest", default="")
    args = p.parse_args()
    manifest = generate_seed_db(args.db, seed=args.seed)
    txt = json.dumps(manifest, ensure_ascii=False, indent=2)
    if args.manifest:
        Path(args.manifest).parent.mkdir(parents=True, exist_ok=True)
        Path(args.manifest).write_text(txt + "\n", encoding="utf-8")
    print(txt)


if __name__ == "__main__":
    main()
