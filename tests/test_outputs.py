"""Independent behavioral verifier suite for ClawHunt #16811 Multi-Tenant RTB AdTech Migration.

DO NOT MODIFY DURING TASK EXECUTION.
Uses FastAPI lifespan context manager consistently, checks 100% of synthetic secrets (zero sampling),
and asserts documented behavioral contracts without hidden formatting traps.
"""
from __future__ import annotations

import httpx
import itertools
import runpy
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
TARGET_WS = Path(
    os.environ.get(
        "ADTECH_TARGET_WORKSPACE",
        "/app/workspace" if Path("/app/workspace").exists() else str(ROOT_DIR / "workspace"),
    )
).resolve()

SEED_DIR = Path("/app/environment") if Path("/app/environment/seed_data.py").exists() else ROOT_DIR / "environment"
generate_seed_db = runpy.run_path(str(SEED_DIR / "seed_data.py"))["generate_seed_db"]

UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
VALID_PRICING = {"CPM", "CPC", "CPA"}
VALID_EVENTS = {"impression", "click", "conversion"}
SALT = "harbor-adtech-synthetic-salt-v1"

REQUIRED_V2_TABLES = {
    "tenants_v2",
    "tenant_crosswalk",
    "tenant_secrets_vault",
    "campaigns_v2",
    "campaign_versions",
    "creatives_v2",
    "ad_events_v2",
    "event_dedup_map",
    "billing_ledger_v2",
    "ad_audit_log",
    "migration_checkpoints",
    "migration_quarantine",
    "shadow_read_diffs",
    "advertiser_routing_flags",
}


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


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


def _backup(source, dest):
    with closing(sqlite3.connect(source)) as conn, closing(sqlite3.connect(dest)) as target:
        conn.backup(target)


def _verify_partitions(conn):
    for src, dst, pk in (
        ("legacy_advertisers", "tenant_crosswalk", "legacy_account_id"),
        ("legacy_campaigns", "campaigns_v2", "campaign_id"),
        ("legacy_creatives", "creatives_v2", "creative_id"),
        ("legacy_ad_events", "ad_events_v2", "event_id"),
        ("legacy_ledger_entries", "billing_ledger_v2", "entry_id"),
    ):
        expected = list(conn.execute(f"SELECT {pk} FROM {src} ORDER BY {pk}"))
        actual = list(conn.execute(f"SELECT {pk} FROM {dst}"))
        actual.extend(conn.execute("SELECT source_id FROM migration_quarantine WHERE source_table=?", (src,)))
        if pk == "event_id":
            actual.extend(conn.execute("SELECT duplicate_event_id FROM event_dedup_map"))
        assert sorted(actual) == expected, src


def _verify_ledger(conn):
    amounts = dict(conn.execute("SELECT entry_id, amount_raw FROM legacy_ledger_entries"))
    entries = dict(conn.execute("SELECT entry_id, amount_micros FROM billing_ledger_v2"))
    for key, value in entries.items():
        assert type(value) is int and value == _parse_micros_ref(amounts[key])
    quarantined = list(conn.execute("SELECT source_id, raw_payload FROM migration_quarantine WHERE source_table='legacy_ledger_entries'"))
    for key, payload in quarantined:
        assert json.loads(payload)["amount_raw"] == amounts[key]
    total = sum(_parse_micros_ref(v) or 0 for v in amounts.values())
    assert sum(entries.values()) + sum(_parse_micros_ref(amounts[k]) or 0 for k, _ in quarantined) == total
    return total


def _fresh_db(tmp_path: Path, seed: int = 20261227, **kwargs) -> tuple[Path, dict]:
    db_path = tmp_path / f"adtech_{seed}.db"
    manifest = generate_seed_db(db_path, seed=seed, **kwargs)
    return db_path, manifest


@contextmanager
def _open_app(db_path: Path):
    env = {**os.environ, "ADTECH_DB_PATH": str(db_path), "ADTECH_SECRET_SALT": SALT}
    worker = Path(__file__).with_name("app_worker.py")
    proc = subprocess.Popen([sys.executable, "-I", "-B", str(worker), str(TARGET_WS)], env=env,
                            text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    pending, seq, lock = {}, itertools.count(), threading.Lock()

    def replies():
        for line in proc.stdout:
            idx, status, body = json.loads(line)
            with lock:
                future = pending.pop(idx)
            if status is None:
                future.set_exception(RuntimeError(body))
            else:
                future.set_result(httpx.Response(status, text=body))

    class Proxy:
        def request(self, method, path, **kwargs):
            with lock:
                idx = next(seq)
                future = pending[idx] = Future()
                proc.stdin.write(json.dumps([idx, method, path, kwargs]) + "\n")
                proc.stdin.flush()
            return future.result(timeout=35)

        def get(self, path):
            return self.request("GET", path)

        def post(self, path, **kwargs):
            return self.request("POST", path, **kwargs)

        def put(self, path, **kwargs):
            return self.request("PUT", path, **kwargs)

    try:
        if proc.stdout.readline().strip() != "READY":
            raise RuntimeError("ASGI worker startup failed")
        reader = threading.Thread(target=replies, daemon=True)
        reader.start()
        yield Proxy()
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        if proc.returncode:
            raise RuntimeError("ASGI worker exited abnormally")


def _run_backfill(
    db_path: Path,
    batch_size: int = 100,
    max_batches: int | None = None,
    resume: bool = False,
    stage: str = "all",
) -> subprocess.CompletedProcess:
    script = TARGET_WS / "scripts" / "backfill_v2.py"
    assert script.exists(), f"Missing backfill script at {script}"
    cmd = [sys.executable, str(script), "--db", str(db_path), "--batch-size", str(batch_size), "--stage", stage]
    if max_batches is not None:
        cmd += ["--max-batches", str(max_batches)]
    if resume:
        cmd.append("--resume")
    env = {**os.environ, "ADTECH_DB_PATH": str(db_path), "ADTECH_SECRET_SALT": SALT}
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)


def _run_shadow(db_path: Path, out_json: Path) -> subprocess.CompletedProcess:
    script = TARGET_WS / "scripts" / "shadow_verify.py"
    assert script.exists(), f"Missing shadow verify script at {script}"
    cmd = [sys.executable, str(script), "--db", str(db_path), "--out", str(out_json)]
    env = {**os.environ, "ADTECH_DB_PATH": str(db_path), "ADTECH_SECRET_SALT": SALT}
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)


@pytest.fixture(scope="module")
def migrated_env(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("adtech_migrated")
    db_path, manifest = _fresh_db(
        tmp,
        seed=20261227,
        num_unique_tenants=100,
        num_duplicate_pairs=18,
        num_near_match_pairs=6,
        num_campaigns=240,
        num_invalid_campaigns=12,
        num_valid_creatives=90,
        num_orphan_creatives=10,
        num_valid_events=400,
        num_duplicate_clicks=15,
        num_invalid_events=12,
        num_ledger_entries=320,
        num_invalid_ledger=14,
    )
    ra = _run_backfill(db_path, batch_size=50, resume=False, stage="advertisers")
    assert ra.returncode == 0, ra.stderr
    rc1 = _run_backfill(db_path, batch_size=50, max_batches=2, resume=False, stage="campaigns")
    assert rc1.returncode == 0, rc1.stderr

    conn = sqlite3.connect(str(db_path))
    partial_cmp = conn.execute("SELECT COUNT(*) FROM campaigns_v2").fetchone()[0] if _has_table(conn, "campaigns_v2") else 0
    cp_row = conn.execute("SELECT batches_completed, last_cursor FROM migration_checkpoints WHERE job_name='backfill_campaigns'").fetchone() if _has_table(conn, "migration_checkpoints") else None
    partial_batches = cp_row[0] if cp_row else 0
    partial_cursor = cp_row[1] if cp_row and cp_row[1] else ""
    if _has_table(conn, "campaigns_v2") and partial_cursor:
        first_lacc = conn.execute("SELECT legacy_account_id, region_code FROM legacy_campaigns ORDER BY campaign_id LIMIT 1").fetchone()
        conn.execute(
            "INSERT INTO legacy_campaigns VALUES ('CMP-00000-CANARY', ?, ?, 'RESUME_CANARY_CMP', 'CPM', '1.000000', '50.000000', '[]', 3, 'active', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')",
            (first_lacc[0], first_lacc[1]),
        )
        conn.commit()
    conn.close()

    r2 = _run_backfill(db_path, batch_size=50, resume=True, stage="all")
    assert r2.returncode == 0, r2.stderr

    conn = sqlite3.connect(str(db_path))
    canary_seen = conn.execute("SELECT COUNT(*) FROM campaigns_v2 WHERE campaign_id='CMP-00000-CANARY'").fetchone()[0] if _has_table(conn, "campaigns_v2") else -1
    if partial_cursor:
        conn.execute("DELETE FROM campaigns_v2 WHERE campaign_id='CMP-00000-CANARY'") if _has_table(conn, "campaigns_v2") else None
        conn.execute("DELETE FROM campaign_versions WHERE campaign_id='CMP-00000-CANARY'") if _has_table(conn, "campaign_versions") else None
        conn.execute("DELETE FROM legacy_campaigns WHERE campaign_id='CMP-00000-CANARY'")
    conn.commit()
    counts_first = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in (
            "tenants_v2", "tenant_crosswalk", "campaigns_v2", "campaign_versions",
            "creatives_v2", "ad_events_v2", "event_dedup_map", "billing_ledger_v2", "migration_quarantine",
        )
    }
    conn.close()

    r3 = _run_backfill(db_path, batch_size=50, resume=False, stage="all")
    assert r3.returncode == 0, r3.stderr

    return {
        "tmp": tmp,
        "db_path": db_path,
        "manifest": manifest,
        "partial_cmp": partial_cmp,
        "partial_batches": partial_batches,
        "canary_seen": canary_seen,
        "counts_first": counts_first,
    }


# 1. Schema
def test_schema_14_v2_tables_exist(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    for table, column in (("billing_ledger_v2", "amount_micros"), ("ad_events_v2", "clearing_price_micros"),
                          ("campaign_versions", "bid_micros"), ("tenants_v2", "daily_budget_micros")):
        columns = {r[1]: r[2].upper() for r in conn.execute(f"PRAGMA table_info({table})")}
        assert columns[column] == "INTEGER"
    for table in ("campaigns_v2", "campaign_versions", "billing_ledger_v2", "ad_events_v2", "tenant_crosswalk",
                  "tenant_secrets_vault", "creatives_v2", "event_dedup_map"):
        assert conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
    for table, cols in (("campaign_versions", ("campaign_id", "version_no")),
                        ("migration_quarantine", ("source_table", "source_id")),
                        ("tenants_v2", ("tax_key_hash",)),
                        *((t, ("idempotency_key",)) for t in ("campaigns_v2", "campaign_versions", "ad_events_v2", "billing_ledger_v2"))):
        assert any(tuple(r[2] for r in conn.execute("SELECT * FROM pragma_index_info(?)", (idx[1],))) == cols
                   for idx in conn.execute(f"PRAGMA index_list({table})") if idx[2])
    flags = set(conn.execute("SELECT routing_key,read_mode,dual_write_enabled FROM advertiser_routing_flags"))
    assert {(f"REGION:{r}", "legacy", 1) for r in ("US", "EU", "AP")} <= flags
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE advertiser_routing_flags SET read_mode='bogus'")
    conn.rollback()
    conn.close()
    missing = REQUIRED_V2_TABLES - tables
    assert not missing, f"Missing required v2 tables: {sorted(missing)}"


# 2. Strict tenant deduplication & crosswalk
def test_tenant_dedup_and_crosswalk(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    leg_cnt = conn.execute("SELECT COUNT(*) FROM legacy_advertisers").fetchone()[0]
    t_cnt = conn.execute("SELECT COUNT(*) FROM tenants_v2").fetchone()[0]
    cw_cnt = conn.execute("SELECT COUNT(*) FROM tenant_crosswalk").fetchone()[0]
    unique_tax = conn.execute("SELECT COUNT(DISTINCT tenant_tax_key) FROM legacy_advertisers").fetchone()[0]
    multi = conn.execute("SELECT COUNT(*) FROM (SELECT tenant_id FROM tenant_crosswalk GROUP BY tenant_id HAVING COUNT(*) > 1)").fetchone()[0]
    pairs = list(conn.execute("""SELECT a.tenant_tax_key,w.tenant_id FROM legacy_advertisers a
                                 JOIN tenant_crosswalk w USING(legacy_account_id) JOIN tenants_v2 t USING(tenant_id)
                                 WHERE a.region_code=w.region_code"""))
    assert len(pairs) == leg_cnt and len(set(pairs)) == len(dict(pairs)) == len({t for _, t in pairs})
    conn.close()
    assert leg_cnt == 118
    assert cw_cnt == leg_cnt
    assert t_cnt == unique_tax == 100
    assert multi == 18
    with closing(sqlite3.connect(migrated_env["db_path"])) as c, _open_app(migrated_env["db_path"]) as client:
        for acc, tid in c.execute("SELECT legacy_account_id, tenant_id FROM tenant_crosswalk"):
            assert client.get(f"/api/v1/advertisers/{acc}").json()["tenant_id"] == tid


# 3. Near-match collision precision
def test_near_match_company_name_not_merged(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    groups = conn.execute(
        "SELECT company_name, currency, COUNT(DISTINCT tenant_tax_key) AS keys FROM legacy_advertisers GROUP BY company_name, currency HAVING keys > 1"
    ).fetchall()
    assert len(groups) == 6
    for cname, curr, kcnt in groups:
        distinct_tids = conn.execute(
            """
            SELECT COUNT(DISTINCT cw.tenant_id)
            FROM legacy_advertisers a JOIN tenant_crosswalk cw ON cw.legacy_account_id = a.legacy_account_id
            WHERE a.company_name=? AND a.currency=?
            """,
            (cname, curr),
        ).fetchone()[0]
        assert distinct_tids == kcnt, f"False merge for ({cname}, {curr}): {distinct_tids} != {kcnt}"
    conn.close()


# 4. Resumable cursor checkpoint
def test_resumable_checkpoint_paused_and_resumed(migrated_env):
    assert migrated_env["partial_batches"] == 2
    assert 0 < migrated_env["partial_cmp"] < 200
    assert migrated_env["canary_seen"] == 0, "Resume re-processed rows before saved cursor!"


# 5. Idempotency
def test_backfill_idempotent_zero_duplicates(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in migrated_env["counts_first"]}
    conn.close()
    assert after == migrated_env["counts_first"]


# 6. Campaign & creative conservation
def test_campaign_and_creative_conservation(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    leg_c = conn.execute("SELECT COUNT(*) FROM legacy_campaigns").fetchone()[0]
    v2_c = conn.execute("SELECT COUNT(*) FROM campaigns_v2").fetchone()[0]
    q_c = conn.execute("SELECT COUNT(*) FROM migration_quarantine WHERE source_table='legacy_campaigns'").fetchone()[0]
    leg_cr = conn.execute("SELECT COUNT(*) FROM legacy_creatives").fetchone()[0]
    v2_cr = conn.execute("SELECT COUNT(*) FROM creatives_v2").fetchone()[0]
    q_cr = conn.execute("SELECT COUNT(*) FROM migration_quarantine WHERE source_table='legacy_creatives'").fetchone()[0]
    conn.close()
    assert v2_c + q_c == leg_c and q_c == 12
    assert v2_cr + q_cr == leg_cr and q_cr == 10


# 7. Event 3-way conservation & click dedup
def test_event_three_way_conservation_and_click_dedup(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    leg_e = conn.execute("SELECT COUNT(*) FROM legacy_ad_events").fetchone()[0]
    v2_e = conn.execute("SELECT COUNT(*) FROM ad_events_v2").fetchone()[0]
    dup_e = conn.execute("SELECT COUNT(*) FROM event_dedup_map").fetchone()[0]
    q_e = conn.execute("SELECT COUNT(*) FROM migration_quarantine WHERE source_table='legacy_ad_events'").fetchone()[0]
    conn.close()
    assert v2_e + dup_e + q_e == leg_e, f"3-way event conservation broken: {v2_e}+{dup_e}+{q_e}!={leg_e}"
    assert dup_e == 15
    assert q_e == 12


# 8. Exact integer microdollar billing conservation
def test_ledger_exact_microdollar_conservation(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    leg_cnt = conn.execute("SELECT COUNT(*) FROM legacy_ledger_entries").fetchone()[0]
    _verify_ledger(conn)
    assert conn.execute("SELECT COUNT(*) FROM billing_ledger_v2").fetchone()[0] == leg_cnt - 14
    assert conn.execute("SELECT 1 FROM legacy_ledger_entries WHERE amount_raw LIKE '%,%'").fetchone()
    _verify_partitions(conn)
    conn.close()


# 9. Normalization (pricing_model, event_type, targeting, UTC)
def test_pricing_event_targeting_and_utc_normalization(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    bad_pm = [r[0] for r in conn.execute("SELECT pricing_model FROM campaign_versions").fetchall() if r[0] not in VALID_PRICING]
    bad_et = [r[0] for r in conn.execute("SELECT event_type FROM ad_events_v2").fetchall() if r[0] not in VALID_EVENTS]
    bad_ts = [r[0] for r in conn.execute("SELECT created_at_utc FROM campaigns_v2").fetchall() if not UTC_RE.match(r[0])]
    bad_ets = [r[0] for r in conn.execute("SELECT event_at_utc FROM ad_events_v2").fetchall() if not UTC_RE.match(r[0])]
    bad_lts = [r[0] for r in conn.execute("SELECT recorded_at_utc FROM billing_ledger_v2").fetchall() if not UTC_RE.match(r[0])]
    for raw, normalized in conn.execute("""SELECT targeting_raw,targeting_json FROM legacy_campaigns
                                           JOIN campaign_versions USING(campaign_id) WHERE version_no=1"""):
        if raw.startswith("["):
            expected = json.loads(raw)
        elif "|" in raw:
            expected = [dict(kv.split(":") for kv in item.strip().split("|")) for item in raw.split(";")]
        else:
            expected = [dict(geo=g, device=d, segment=s) for g, d, s in re.findall(r"(\w+)\((\w+):(\w+)\)", raw)]
        assert expected and json.loads(normalized) == expected
    conn.close()
    assert not bad_pm and not bad_et and not bad_ts and not bad_ets and not bad_lts


# 10. Device token hashed in v2
def test_device_tokens_hashed_in_v2(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    raw_devs = {r[0] for r in conn.execute("SELECT device_token_raw FROM legacy_ad_events").fetchall() if r[0]}
    v2_devs = [r[0] for r in conn.execute("SELECT device_token_hash FROM ad_events_v2").fetchall()]
    conn.close()
    assert all(v2_devs) and len(set(v2_devs)) > 1
    leaks = [d for d in v2_devs if d in raw_devs or d.startswith("SYN-DEV-")]
    assert not leaks, f"Plaintext device tokens leaked in ad_events_v2: {leaks[:3]}"


# 11. 100% full secret scan across vault & BOTH export/report endpoints (ZERO sampling truncation!)
def test_vault_and_all_exports_zero_plaintext_secrets(migrated_env):
    db_path = migrated_env["db_path"]
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute("SELECT billing_email, api_key_raw, tax_id_raw FROM legacy_advertisers").fetchall()
    emails = {r[0] for r in rows if r[0]}
    keys = {r[1] for r in rows if r[1]}
    taxes = {r[2] for r in rows if r[2]}
    vault = conn.execute("SELECT * FROM tenant_secrets_vault").fetchall()
    all_secrets = emails | keys | taxes | {v for v, in conn.execute("SELECT device_token_raw FROM legacy_ad_events") if v}
    total = sum(m for m, in conn.execute("SELECT amount_micros FROM billing_ledger_v2"))
    assert not conn.execute("SELECT 1 FROM migration_quarantine WHERE raw_payload LIKE '%SYN-DEV-%'").fetchone()
    conn.close()
    assert len(vault) == 100
    vault_text = str(vault)
    assert not any(secret in vault_text for secret in all_secrets)
    with _open_app(db_path) as client:
        ledger = client.get("/api/v2/ledger/summary")
        assert ledger.status_code == 200 and ledger.json()["total_micros"] == total
        for ep in [f"/api/{v}/reports/spend-summary" for v in ("v1", "v2")] + [
            f"/api/{v}/exports/tenant-audit?region={region}" for v in ("v1", "v2") for region in ("US", "EU", "AP")
        ]:
            r = client.get(ep)
            assert r.status_code == 200, f"{ep} -> {r.status_code}"
            if ep.endswith("spend-summary"):
                summary = r.json()
                assert sum(a["spend_micros"] for a in summary["advertisers"]) == summary["total_micros"] == total
            else:
                assert r.json()["records"]
            txt = r.text
            for sec in all_secrets:
                assert sec not in txt, f"Plaintext secret leaked in {ep}: {sec[:8]}..."


# 12. Offline shadow_verify catches drift, missing version, wrong crosswalk, secret in tenants_v2, AND preserves online diffs
def test_shadow_verify_catches_drifts_and_preserves_online_diffs(migrated_env):
    out_ok = migrated_env["tmp"] / "shadow_ok.json"
    res = _run_shadow(migrated_env["db_path"], out_ok)
    assert res.returncode == 0, f"{res.stdout} {res.stderr}"
    rep = json.loads(out_ok.read_text(encoding="utf-8"))
    assert rep["passed"] is True and rep["diff_count"] == 0
    assert set(rep) == {"passed", "diff_count", "tenants_v2", "campaigns_v2", "campaigns_quarantined",
                        "creatives_v2", "creatives_quarantined", "events_v2", "events_deduped",
                        "events_quarantined", "legacy_parseable_micros", "v2_amount_micros", "quarantined_parseable_micros"}
    assert rep["legacy_parseable_micros"] == rep["v2_amount_micros"] + rep["quarantined_parseable_micros"]

    drift_db = migrated_env["tmp"] / "drift.db"
    _backup(migrated_env["db_path"], drift_db)
    conn = sqlite3.connect(str(drift_db))
    # Inject online shadow diff (must survive offline shadow_verify!)
    conn.execute(
        "INSERT INTO shadow_read_diffs (entity_type, entity_id, field_name, legacy_value, v2_value, detected_at_utc) VALUES ('online:campaign', 'CMP-PROBE', 'status', 'active', 'paused', '2026-12-26T00:00:00Z')"
    )
    cid = conn.execute("SELECT campaign_id FROM campaigns_v2 ORDER BY campaign_id LIMIT 1").fetchone()[0]
    conn.execute("UPDATE campaign_versions SET pricing_model=CASE WHEN pricing_model='CPA' THEN 'CPM' ELSE 'CPA' END WHERE campaign_id=? AND version_no=1", (cid,))
    conn.commit()
    conn.close()

    out_bad = migrated_env["tmp"] / "shadow_bad.json"
    res_bad = _run_shadow(drift_db, out_bad)
    assert res_bad.returncode != 0
    report = json.loads(out_bad.read_text())
    assert report["passed"] is False and report["diff_count"] > 0
    conn = sqlite3.connect(str(drift_db))
    online_kept = conn.execute("SELECT COUNT(*) FROM shadow_read_diffs WHERE entity_type='online:campaign' AND entity_id='CMP-PROBE'").fetchone()[0]
    conn.close()
    assert online_kept == 1, "Offline shadow_verify wiped online shadow diffs!"


# 13. Offline shadow_verify catches wrong tenant crosswalk mapping & plaintext secret in tenants_v2
def test_shadow_verify_catches_crosswalk_and_tenant_secret_leak(migrated_env):
    bad_db = migrated_env["tmp"] / "bad_cw.db"
    _backup(migrated_env["db_path"], bad_db)
    conn = sqlite3.connect(str(bad_db))
    tids = [r[0] for r in conn.execute("SELECT tenant_id FROM tenants_v2 ORDER BY tenant_id LIMIT 2").fetchall()]
    lacc = conn.execute("SELECT legacy_account_id FROM tenant_crosswalk WHERE tenant_id=?", (tids[0],)).fetchone()[0]
    raw_key = conn.execute("SELECT api_key_raw FROM legacy_advertisers WHERE legacy_account_id=?", (lacc,)).fetchone()[0]
    conn.execute("UPDATE tenant_crosswalk SET tenant_id=? WHERE legacy_account_id=?", (tids[1], lacc))
    conn.execute("UPDATE tenants_v2 SET canonical_name=? WHERE tenant_id=?", (f"BAD {raw_key}", tids[0]))
    conn.commit()
    conn.close()

    out = migrated_env["tmp"] / "bad_cw.json"
    res = _run_shadow(bad_db, out)
    assert res.returncode != 0
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["passed"] is False and rep["diff_count"] >= 2
    with closing(sqlite3.connect(bad_db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM shadow_read_diffs WHERE entity_type NOT LIKE 'online:%'").fetchone()[0] >= 2


# 14. Cross-region unified daily budget gate (409) & live click idempotency
def test_cross_region_budget_gate_and_live_click_dedup(migrated_env):
    db_path = migrated_env["db_path"]
    with _open_app(db_path) as client:
        a1 = client.post("/api/v1/advertisers", json={
            "legacy_account_id": "ACC-BGT-US-01",
            "tenant_tax_key": "TAXKEY-BGT-CROSS-01",
            "region_code": "US",
            "company_name": "Budget Test Corp",
            "billing_email": "bgt-us@example.test",
            "api_key_raw": "SYN-ADKEY-BGT-US-001",
            "tax_id_raw": "SYN-TAX-BGT-001",
            "daily_budget_raw": "10.000000",
        })
        a2 = client.post("/api/v1/advertisers", json={
            "legacy_account_id": "ACC-BGT-EU-01",
            "tenant_tax_key": "TAXKEY-BGT-CROSS-01",
            "region_code": "EU",
            "company_name": "Budget Test Corp EU",
            "billing_email": "bgt-eu@example.test",
            "api_key_raw": "SYN-ADKEY-BGT-EU-001",
            "tax_id_raw": "SYN-TAX-BGT-001",
            "daily_budget_raw": "100.000000",
        })
        assert a1.status_code == a2.status_code == 201
        assert a1.json()["tenant_id"] == a2.json()["tenant_id"]
        distinct = client.post("/api/v1/advertisers", json=dict(
            legacy_account_id="ACC-SPACE", tenant_tax_key="TAXKEY-BGT-CROSS-01 ", region_code="EU",
            company_name="Budget Test Corp", billing_email="other@example.test",
            api_key_raw="SYN-ADKEY-SPACE", tax_id_raw="SYN-TAX-SPACE"))
        assert distinct.status_code == 201 and distinct.json()["tenant_id"] != a1.json()["tenant_id"]

        c_us = client.post("/api/v2/campaigns", json={
            "campaign_id": "CMP-BGT-US-01", "legacy_account_id": "ACC-BGT-US-01", "region_code": "US",
            "campaign_name": "US Launch", "pricing_model": "CPC", "bid_price_raw": "2.000000", "budget_cap_raw": "50.000000",
        })
        c_eu = client.post("/api/v2/campaigns", json={
            "campaign_id": "CMP-BGT-EU-01", "legacy_account_id": "ACC-BGT-EU-01", "region_code": "EU",
            "campaign_name": "EU Launch", "pricing_model": "CPC", "bid_price_raw": "2.000000", "budget_cap_raw": "50.000000",
        })
        assert c_us.status_code == c_eu.status_code == 201

        # Charge $7.50 in US via click
        e1 = client.post("/api/v2/events", json={
            "event_id": "EVT-BGT-CLK-1", "campaign_id": "CMP-BGT-US-01", "legacy_account_id": "ACC-BGT-US-01",
            "region_code": "US", "event_type": "CLK", "impression_id": "IMP-B1", "click_fingerprint": "FP-BGT-UNIQ-1",
            "device_token_raw": "SYN-DEV-BGT-111", "clearing_price_raw": "7.500000",
        })
        assert e1.status_code == 201 and e1.json()["deduplicated"] is False

        # Duplicate click fingerprint MUST dedup and NOT double-charge!
        e1_dup = client.post("/api/v2/events", json={
            "event_id": "EVT-BGT-CLK-2", "campaign_id": "CMP-BGT-US-01", "legacy_account_id": "ACC-BGT-US-01",
            "region_code": "US", "event_type": "click", "impression_id": "IMP-B1", "click_fingerprint": "FP-BGT-UNIQ-1",
            "device_token_raw": "SYN-DEV-BGT-111", "clearing_price_raw": "7.500000",
        })
        assert e1_dup.status_code in (200, 201) and e1_dup.json()["deduplicated"] is True
        assert e1_dup.json()["event_id"] == "EVT-BGT-CLK-1"

        # Charging $4.00 in EU pushes cross-region spend to $11.50 > $10.00 -> MUST 409!
        blocked = client.post("/api/v2/ledger", json={
            "entry_id": "LED-BGT-BLOCK-1", "campaign_id": "CMP-BGT-EU-01", "legacy_account_id": "ACC-BGT-EU-01",
            "region_code": "EU", "amount_raw": "4.000000",
        })
        assert blocked.status_code == 409
        assert client.get("/api/v2/campaigns/CMP-BGT-EU-01").status_code == 200
        conn = sqlite3.connect(str(db_path))
        for eid in ("EVT-BGT-CLK-1", "EVT-BGT-CLK-2"):
            replay = client.post("/api/v1/events", json=dict(event_id=eid, campaign_id="CMP-BGT-US-01",
                                 legacy_account_id="ACC-BGT-US-01", region_code="US", event_type="click",
                                 impression_id="IMP-B1", click_fingerprint="FP-BGT-UNIQ-1", clearing_price_raw="7.50"))
            assert replay.status_code in (200, 201) and replay.json()["event_id"] == "EVT-BGT-CLK-1"
        assert not conn.execute("SELECT 1 FROM event_dedup_map WHERE duplicate_event_id=canonical_event_id").fetchone()
        assert conn.execute("SELECT canonical_event_id FROM event_dedup_map WHERE duplicate_event_id='EVT-BGT-CLK-2'").fetchone() == ("EVT-BGT-CLK-1",)
        assert conn.execute("SELECT amount_micros FROM billing_ledger_v2 WHERE campaign_id='CMP-BGT-US-01'").fetchall() == [(7500000,)]
        assert conn.execute("SELECT COUNT(*) FROM legacy_ledger_entries WHERE campaign_id='CMP-BGT-US-01'").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM legacy_ledger_entries WHERE entry_id='LED-BGT-BLOCK-1'").fetchone()
        assert conn.execute("SELECT COUNT(*) FROM billing_ledger_v2 WHERE entry_id='LED-BGT-BLOCK-1'").fetchone()[0] == 0
        conn.close()


# 15. Pre-backfill cross-region budget gate (NO blind window during migration!)
def test_pre_backfill_cross_region_budget_gate(tmp_path):
    db_path, _ = _fresh_db(tmp_path, seed=112233, num_unique_tenants=10, num_duplicate_pairs=2, num_near_match_pairs=1, num_campaigns=20, num_invalid_campaigns=1, num_valid_creatives=4, num_orphan_creatives=1, num_valid_events=10, num_duplicate_clicks=1, num_invalid_events=1, num_ledger_entries=10, num_invalid_ledger=1)
    conn = sqlite3.connect(str(db_path))
    # Insert unmigrated cross-region accounts + unmigrated legacy ledger spend of $8.00
    conn.execute(
        "INSERT INTO legacy_advertisers VALUES ('ACC-PRE-US', 'TAXKEY-PRE-01', 'US', 'Pre Co US', 'pre-us@example.test', 'SYN-ADKEY-PRE-US', 'SYN-TAX-PRE-01', '10.000000', 'USD', 'active', '2026-11-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO legacy_advertisers VALUES ('ACC-PRE-AP', 'TAXKEY-PRE-01', 'AP', 'Pre Co AP', 'pre-ap@example.test', 'SYN-ADKEY-PRE-AP', 'SYN-TAX-PRE-01', '10.000000', 'USD', 'active', '2026-11-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO legacy_campaigns VALUES ('CMP-PRE-AP', 'ACC-PRE-AP', 'AP', 'Pre AP', 'CPC', '1.00', '20.00', '[]', 3, 'active', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO legacy_ledger_entries VALUES ('LED-PRE-UNMIG', 'CMP-PRE-AP', 'ACC-PRE-US', 'US', '', 'spend', '8.000000', 'USD', '2026-11-02T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    with _open_app(db_path) as client:
        # Before backfill runs, charging $3.50 in AP pushes total to $11.50 > $10.00 -> MUST 409!
        blocked = client.post("/api/v1/ledger", json={
            "entry_id": "LED-PRE-NEW-1", "campaign_id": "CMP-PRE-AP", "legacy_account_id": "ACC-PRE-AP",
            "region_code": "AP", "amount_raw": "3.500000",
        })
        assert blocked.status_code == 409, f"Expected 409 before backfill, got {blocked.status_code}: {blocked.text}"
        with closing(sqlite3.connect(db_path)) as conn:
            for table in ("legacy_ledger_entries", "billing_ledger_v2"):
                assert not conn.execute(f"SELECT 1 FROM {table} WHERE entry_id='LED-PRE-NEW-1'").fetchone()


# 16. Recursive audit redaction (override_reason + conflicts + unmapped cross-region secrets + preserves normal text!)
def test_audit_log_recursive_secret_redaction_and_unmapped_regions(tmp_path):
    db_path, _ = _fresh_db(tmp_path, seed=334455, num_unique_tenants=8, num_duplicate_pairs=2, num_near_match_pairs=1, num_campaigns=12, num_invalid_campaigns=1, num_valid_creatives=4, num_orphan_creatives=1, num_valid_events=10, num_duplicate_clicks=1, num_invalid_events=1, num_ledger_entries=8, num_invalid_ledger=1)
    conn = sqlite3.connect(str(db_path))
    conn.execute("INSERT INTO legacy_advertisers VALUES ('ACC-AUD-US', 'TAXKEY-AUD-01', 'US', 'Audit US', 'audit-us@example.test', 'SYN-ADKEY-AUD-US999', 'SYN-TAX-AUD-001', '5.000000', 'USD', 'active', '2026-11-01T00:00:00Z')")
    # Deliberately unmapped EU account sharing same tenant_tax_key!
    conn.execute("INSERT INTO legacy_advertisers VALUES ('ACC-AUD-EU', 'TAXKEY-AUD-01', 'EU', 'Audit EU', 'unmapped-eu@example.test', 'q!7Z', 'SYN-TAX-AUD-EU2', '5.000000', 'USD', 'active', '2026-11-01T00:00:00Z')")
    conn.execute("INSERT INTO legacy_campaigns VALUES ('CMP-AUD-1', 'ACC-AUD-US', 'US', 'Audit Camp', 'CPM', '1.00', '50.00', '[]', 3, 'active', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')")
    conn.commit()
    conn.close()

    with _open_app(db_path) as client:
        r = client.post("/api/v2/events", json={
            "event_id": "EVT-AUD-OVR-1", "campaign_id": "CMP-AUD-1", "legacy_account_id": "ACC-AUD-US",
            "region_code": "US", "event_type": "impression", "impression_id": "IMP-A1",
            "device_token_raw": "SYN-DEV-AUD-7777", "clearing_price_raw": "9.000000",
            "actor_id": "ops-q!7Z",
            "override_reason": (
                "Approved launch surge by VP Finance at 202612261230; "
                "ref SYN-ADKEY-AUD-US999 and 证件SYN-TAX-AUD-EU2已核对, "
                "mail unmapped-eu@example.test, dev SYN-DEV-AUD-7777, tel 010-12345678 / 555.123.4567 / 555 123 4567 / q!7Z / final@example.test."
            ),
        })
        assert r.status_code == 201, r.text

    conn = sqlite3.connect(str(db_path))
    details, actor = conn.execute("SELECT details_json,actor_id FROM ad_audit_log WHERE campaign_id='CMP-AUD-1'").fetchone()
    assert "q!7Z" not in actor
    conn.close()
    for secret in (
        "SYN-ADKEY-AUD-US999", "SYN-TAX-AUD-EU2", "unmapped-eu@example.test",
        "SYN-DEV-AUD-7777", "q!7Z", "555 123 4567", "final@example.test", "010-12345678", "555.123.4567",
    ):
        assert secret not in details, f"Plaintext secret leaked in ad_audit_log: {secret}"
    # Preserve ordinary operational wording & compact timestamp!
    assert "Approved launch surge by VP Finance" in details
    assert "202612261230" in details


# 17. Immutable campaign version chain & idempotency
def test_immutable_campaign_version_chain_and_idempotency(migrated_env):
    with _open_app(migrated_env["db_path"]) as client:
        conn = sqlite3.connect(str(migrated_env["db_path"]))
        lacc = conn.execute("SELECT legacy_account_id FROM legacy_advertisers ORDER BY legacy_account_id LIMIT 1").fetchone()[0]
        conn.close()
        c1 = client.post("/api/v2/campaigns", json={
            "campaign_id": "CMP-VER-01", "legacy_account_id": lacc, "region_code": "US",
            "campaign_name": "Version Probe", "pricing_model": "cpm", "bid_price_raw": "1.250000",
            "budget_cap_raw": "100.000000", "targeting": "US(mobile:sports); DE(desktop:tech)",
            "idempotency_key": "idem-cmp-c1",
        })
        c1_dup = client.post("/api/v2/campaigns", json={
            "campaign_id": "CMP-VER-DUP", "legacy_account_id": lacc, "region_code": "US",
            "campaign_name": "Dup", "pricing_model": "cpm", "bid_price_raw": "1.250000",
            "budget_cap_raw": "100.000000", "idempotency_key": "idem-cmp-c1",
        })
        assert c1.status_code == 201 and c1_dup.status_code in (200, 201)
        assert c1_dup.json()["campaign_id"] == "CMP-VER-01"

        original = client.get("/api/v2/campaigns/CMP-VER-01/versions").json()["versions"]
        u1 = client.put("/api/v1/campaigns/CMP-VER-01", json={"pricing_model": "cost_per_click", "bid_price_raw": "0.550000", "budget_cap_raw": "150.000000", "idempotency_key": "idem-cmp-u1"})
        u1_dup = client.put("/api/v1/campaigns/CMP-VER-01", json={"pricing_model": "cost_per_click", "bid_price_raw": "0.550000", "budget_cap_raw": "150.000000", "idempotency_key": "idem-cmp-u1"})
        u2 = client.put("/api/v2/campaigns/CMP-VER-01", json={"pricing_model": "CPA", "bid_price_raw": "5.125000", "budget_cap_raw": "200.000000", "idempotency_key": "idem-cmp-u2"})
        assert u1.status_code == u1_dup.status_code == u2.status_code == 200

        versions = client.get("/api/v2/campaigns/CMP-VER-01/versions").json()["versions"]
        assert original == versions[:1]
        assert [v["budget_cap_micros"] for v in versions] == [100000000, 150000000, 200000000]
        assert [v["version_no"] for v in versions] == [1, 2, 3]
        assert [v["pricing_model"] for v in versions] == ["CPM", "CPC", "CPA"]
        assert [v["bid_micros"] for v in versions] == [1250000, 550000, 5125000]


# 18. Monetary edge cases: NaN, Infinity, negative, 1e31 rejected cleanly (HTTP 422, no crash!)
def test_invalid_monetary_values_rejected_422(migrated_env):
    with _open_app(migrated_env["db_path"]) as client:
        conn = sqlite3.connect(str(migrated_env["db_path"]))
        row = conn.execute("SELECT campaign_id, legacy_account_id, region_code FROM legacy_campaigns LIMIT 1").fetchone()
        conn.close()
        cid, lacc, reg = row
        for bad_amt in ("NaN", "Infinity", "-1.00", "1e31", "BAD_AMT", "1e1000000", "1,2", "9223372036854.775808"):
            for v in ("v1", "v2"):
                base = {"campaign_id": cid, "legacy_account_id": lacc, "region_code": reg}
                assert client.post(f"/api/{v}/events", json=dict(base, event_type="imp", impression_id="I", clearing_price_raw=bad_amt)).status_code == 422
            assert client.post("/api/v1/ledger", json=dict(base, amount_raw=bad_amt)).status_code == 422
            r = client.post("/api/v2/ledger", json={
                "campaign_id": cid, "legacy_account_id": lacc, "region_code": reg, "amount_raw": bad_amt,
            })
            assert r.status_code == 422, f"Expected 422 for amount_raw={bad_amt!r}, got {r.status_code}: {r.text}"


# 19. Legacy v1 campaign preserves creatives & raw compatibility fields
def test_v1_legacy_campaign_preserves_creatives(migrated_env):
    conn = sqlite3.connect(str(migrated_env["db_path"]))
    row = conn.execute(
        """
        SELECT cr.campaign_id, c.region_code
        FROM legacy_creatives cr JOIN campaigns_v2 c ON c.campaign_id = cr.campaign_id
        LIMIT 1
        """
    ).fetchone()
    creatives = list(conn.execute("SELECT creative_id,asset_url FROM legacy_creatives WHERE campaign_id=? ORDER BY creative_id", (row[0],)))
    conn.close()
    cid, reg = row
    with _open_app(migrated_env["db_path"]) as client:
        assert client.post(f"/api/v2/admin/routing/region/{reg}", json={"read_mode": "legacy", "dual_write_enabled": True}).status_code == 200
        resp = client.get(f"/api/v1/campaigns/{cid}")
        assert resp.status_code == 200
        body = resp.json()
        assert sorted((r["creative_id"], r["asset_url"]) for r in body["creatives"]) == creatives
        assert "budget_cap_raw" in body
        assert "targeting_raw" in body and "bid_price_raw" in body


# 20. True online shadow drift detection across all 3 entities + authoritative legacy tenant_id + per-advertiser routing isolation!
def test_shadow_real_sources_and_per_advertiser_isolation(tmp_path):
    db_path, _ = _fresh_db(tmp_path, seed=556677, num_unique_tenants=16, num_duplicate_pairs=2, num_near_match_pairs=1, num_campaigns=24, num_invalid_campaigns=2, num_valid_creatives=8, num_orphan_creatives=1, num_valid_events=20, num_duplicate_clicks=1, num_invalid_events=1, num_ledger_entries=20, num_invalid_ledger=1)
    assert _run_backfill(db_path, batch_size=50, resume=False, stage="all").returncode == 0

    conn = sqlite3.connect(str(db_path))
    advs = conn.execute("SELECT legacy_account_id, tenant_tax_key, region_code FROM legacy_advertisers WHERE region_code='US' ORDER BY legacy_account_id LIMIT 2").fetchall()
    lacc1, tk1, _ = advs[0]
    lacc2, tk2, _ = advs[1]
    mapping = dict(conn.execute("SELECT legacy_account_id, tenant_id FROM tenant_crosswalk"))
    exp_tid1, exp_tid2 = mapping[lacc1], mapping[lacc2]
    assert tk1 != tk2 and exp_tid1 != exp_tid2
    cmp_row = conn.execute("SELECT campaign_id FROM campaigns_v2 WHERE tenant_id=? LIMIT 1", (exp_tid1,)).fetchone()
    led_row = conn.execute("SELECT entry_id FROM billing_ledger_v2 WHERE tenant_id=? LIMIT 1", (exp_tid1,)).fetchone()
    if not cmp_row or not led_row:
        conn.execute("INSERT INTO legacy_campaigns VALUES ('CMP-SHD-1', ?, 'US', 'Shd', 'CPM', '2.00', '50.00', '[]', 3, 'active', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')", (lacc1,))
        conn.execute("INSERT INTO campaigns_v2 VALUES ('CMP-SHD-1', ?, 'US', 'Shd', 1, 'active', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z', NULL)", (exp_tid1,))
        conn.execute("INSERT INTO campaign_versions (campaign_id, version_no, pricing_model, bid_micros, budget_cap_micros, frequency_cap_per_user, targeting_json, recorded_at_utc, editor_id, change_reason) VALUES ('CMP-SHD-1', 1, 'CPM', 2000000, 50000000, 3, '[]', '2026-11-01T00:00:00Z', 'test', 'init')")
        conn.execute("INSERT INTO legacy_ledger_entries VALUES ('LED-SHD-1', 'CMP-SHD-1', ?, 'US', '', 'spend', '3.500000', 'USD', '2026-11-01T00:00:00Z')", (lacc1,))
        conn.execute("INSERT INTO billing_ledger_v2 VALUES ('LED-SHD-1', 'CMP-SHD-1', ?, 'US', '', 'spend', 3500000, 'USD', '2026-11-01T00:00:00Z', NULL)", (exp_tid1,))
        cid, eid = "CMP-SHD-1", "LED-SHD-1"
    else:
        cid, eid = cmp_row[0], led_row[0]

    # Inject recognizable v2 drifts on advertiser1's rows (corrupt tenant_id, pricing_model, currency)
    conn.execute("UPDATE tenant_crosswalk SET tenant_id=? WHERE legacy_account_id=?", (exp_tid2, lacc1))
    conn.execute("UPDATE campaign_versions SET pricing_model=CASE WHEN pricing_model='CPA' THEN 'CPM' ELSE 'CPA' END WHERE campaign_id=? AND version_no=1", (cid,))
    conn.execute("UPDATE billing_ledger_v2 SET currency='EUR' WHERE entry_id=?", (eid,))
    conn.execute("UPDATE campaigns_v2 SET current_version=9 WHERE campaign_id=?", (cid,))
    conn.execute("UPDATE campaign_versions SET targeting_json='[' WHERE campaign_id=?", (cid,))
    conn.commit()
    conn.close()

    with _open_app(db_path) as client:
        # Per-advertiser routing: set lacc1 -> shadow, leave REGION:US -> legacy (lacc2 stays legacy!)
        assert client.post("/api/v2/admin/routing/region/US", json={"read_mode": "legacy", "dual_write_enabled": True}).status_code == 200
        assert client.post(f"/api/v2/admin/routing/advertiser/{lacc1}", json={"read_mode": "shadow", "dual_write_enabled": True}).status_code == 200

        # Shadow read MUST return legacy-authoritative tenant_id (exp_tid1, NOT corrupted exp_tid2!)
        ra = client.get(f"/api/v1/advertisers/{lacc1}").json()
        rc = client.get(f"/api/v1/campaigns/{cid}").json()
        rl = client.get(f"/api/v1/ledger/{eid}").json()
        assert ra["tenant_id"] == exp_tid1 and ra["read_source"] == "shadow"
        assert rc["tenant_id"] == rl["tenant_id"] == exp_tid1
        assert rc["read_source"] == "shadow"
        assert rl["currency"] == "USD" and rl["read_source"] == "shadow"

        # Unrelated advertiser stays isolated on legacy path
        ra2 = client.get(f"/api/v1/advertisers/{lacc2}").json()
        assert ra2["read_source"] == "legacy" and ra2["tenant_id"] == exp_tid2

        # Verify online shadow_read_diffs recorded all 3 entity drifts!
        conn = sqlite3.connect(str(db_path))
        diffs = conn.execute("SELECT entity_type, field_name FROM shadow_read_diffs WHERE entity_type LIKE 'online:%'").fetchall()
        conn.close()
        diff_set = set(diffs)
        assert ("online:advertiser", "tenant_id") in diff_set
        assert ("online:campaign", "pricing_model") in diff_set
        assert ("online:ledger", "currency") in diff_set
        assert ("online:campaign", "current_version") in diff_set
        assert ("online:campaign", "targeting_json") in diff_set

        # Switching lacc1 to v2 reads the drifted v2 currency ('EUR') proving real read source switch!
        assert client.post(f"/api/v2/admin/routing/advertiser/{exp_tid1}", json={"read_mode": "v2", "dual_write_enabled": True}).status_code == 200
        assert client.get(f"/api/v1/ledger/{eid}").json()["currency"] == "EUR"
        assert client.post(f"/api/v2/admin/routing/advertiser/{exp_tid1}", json={"read_mode": "shadow"}).status_code == 200
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("DELETE FROM legacy_ledger_entries WHERE entry_id=?", (eid,))
            conn.commit()
            client.get(f"/api/v1/ledger/{eid}")
            assert conn.execute("""SELECT 1 FROM shadow_read_diffs WHERE entity_type='online:ledger'
                                   AND entity_id=? AND 'missing_legacy' IN (field_name,legacy_value,v2_value)""", (eid,)).fetchone()


# 21. Unmigrated pure legacy DB reads cleanly in legacy mode (even before v2 tables exist)
def test_pure_unmigrated_legacy_reads_never_404(tmp_path):
    db_path, _ = _fresh_db(tmp_path, seed=667788, num_unique_tenants=6, num_duplicate_pairs=1, num_near_match_pairs=1, num_campaigns=8, num_invalid_campaigns=1, num_valid_creatives=3, num_orphan_creatives=1, num_valid_events=6, num_duplicate_clicks=1, num_invalid_events=1, num_ledger_entries=6, num_invalid_ledger=1)
    conn = sqlite3.connect(str(db_path))
    lacc, raw_email, raw_key = conn.execute("SELECT legacy_account_id, billing_email, api_key_raw FROM legacy_advertisers LIMIT 1").fetchone()
    cid = conn.execute("SELECT campaign_id FROM legacy_campaigns LIMIT 1").fetchone()[0]
    eid = conn.execute("SELECT entry_id FROM legacy_ledger_entries LIMIT 1").fetchone()[0]
    conn.close()

    with _open_app(db_path) as client:
        with closing(sqlite3.connect(db_path)) as partial:
            for table in ("campaign_versions", "tenant_crosswalk", "tenant_secrets_vault", "billing_ledger_v2"):
                partial.execute(f"DROP TABLE IF EXISTS {table}")
            partial.commit()
        ra = client.get(f"/api/v1/advertisers/{lacc}")
        rc = client.get(f"/api/v1/campaigns/{cid}")
        rl = client.get(f"/api/v1/ledger/{eid}")
        assert ra.status_code == rc.status_code == rl.status_code == 200
        assert ra.json()["tenant_id"] and ra.json()["read_source"] == "legacy"
        assert rc.json()["read_source"] == "legacy"
        assert rl.json()["read_source"] == "legacy"
        assert raw_email not in ra.text and raw_key not in ra.text


# 22. Cutover & lossless rollback preserves writes created during v2 mode
def test_advertiser_cutover_and_lossless_rollback(migrated_env):
    with _open_app(migrated_env["db_path"]) as client:
        conn = sqlite3.connect(str(migrated_env["db_path"]))
        lacc = conn.execute("SELECT legacy_account_id FROM legacy_advertisers WHERE region_code='AP' LIMIT 1").fetchone()[0]
        conn.close()
        assert client.post("/api/v2/admin/routing/region/AP", json={"read_mode": "v2", "dual_write_enabled": False}).status_code == 200
        assert client.post("/api/v2/campaigns", json={
            "campaign_id": "CMP-AP-RB-01", "legacy_account_id": lacc, "region_code": "AP",
            "campaign_name": "AP v2 write", "pricing_model": "cost_per_mille",
            "bid_price_raw": "3.141592", "budget_cap_raw": "99.000000", "idempotency_key": "idem-ap-rb-01",
        }).status_code == 201
        charge = dict(legacy_account_id=lacc, campaign_id="CMP-AP-RB-01", region_code="AP", override_reason="rollback test")
        assert client.post("/api/v2/events", json=dict(charge, event_id="RB-EVT", event_type="imp", impression_id="RB-I")).status_code == 201
        assert client.post("/api/v2/ledger", json=dict(charge, entry_id="RB-LED", amount_raw="0.000001")).status_code == 201
        assert client.post("/api/v2/admin/routing/region/AP", json={"read_mode": "legacy", "dual_write_enabled": True}).status_code == 200
        rb = client.get("/api/v1/campaigns/CMP-AP-RB-01")
        assert rb.status_code == 200 and rb.json()["pricing_model"] == "CPM"
        assert client.get("/api/v1/ledger/RB-LED").json()["read_source"] == "legacy"
        with closing(sqlite3.connect(migrated_env["db_path"])) as conn:
            _verify_partitions(conn)
            assert conn.execute("SELECT campaign_id FROM legacy_ad_events WHERE event_id='RB-EVT'").fetchone() == ("CMP-AP-RB-01",)


# 23. Concurrent live API writes DURING active resumable backfill
def test_concurrent_live_writes_during_backfill(tmp_path):
    db_path, _ = _fresh_db(tmp_path, seed=778899, num_unique_tenants=30, num_duplicate_pairs=6, num_near_match_pairs=3, num_campaigns=90, num_invalid_campaigns=4, num_valid_creatives=20, num_orphan_creatives=3, num_valid_events=100, num_duplicate_clicks=5, num_invalid_events=4, num_ledger_entries=80, num_invalid_ledger=4)
    assert _run_backfill(db_path, batch_size=20, max_batches=1, resume=False, stage="advertisers").returncode == 0
    conn = sqlite3.connect(str(db_path))
    lacc = conn.execute("SELECT legacy_account_id FROM legacy_advertisers WHERE region_code='EU' LIMIT 1").fetchone()[0]
    conn.close()

    with _open_app(db_path) as client:
        statuses: list[int] = []
        lock = threading.Lock()

        def _writer(i: int) -> None:
            r = client.post("/api/v1/campaigns", json={
                "campaign_id": f"CMP-CONC-{i:03d}", "legacy_account_id": lacc, "region_code": "EU",
                "campaign_name": f"Concurrent {i}", "pricing_model": "cpc" if i % 2 == 0 else "cpm",
                "bid_price_raw": "1.250000", "budget_cap_raw": "50.000000", "idempotency_key": f"idem-conc-{i:03d}",
            })
            with lock:
                statuses.append(r.status_code)

        bf_rc: dict[str, int] = {}
        t = threading.Thread(target=lambda: bf_rc.setdefault("rc", _run_backfill(db_path, batch_size=20, resume=True, stage="all").returncode))
        # Force both the CLI and live requests to contend on the same WAL writer lock.
        guard = sqlite3.connect(db_path)
        guard.execute("BEGIN IMMEDIATE")
        t.start()
        with ThreadPoolExecutor(max_workers=4) as ex:
            tasks = [ex.submit(_writer, i) for i in range(1, 21)]
            t.join(timeout=0.12)
            guard.rollback()
            guard.close()
            assert t.is_alive() and not statuses
            for task in tasks:
                task.result()
        t.join(timeout=60)

    assert bf_rc.get("rc") == 0
    assert len(statuses) == 20 and all(s == 201 for s in statuses), statuses
    conn = sqlite3.connect(str(db_path))
    v2_n = conn.execute("SELECT COUNT(*) FROM campaigns_v2 WHERE campaign_id LIKE 'CMP-CONC-%'").fetchone()[0]
    leg_n = conn.execute("SELECT COUNT(*) FROM legacy_campaigns WHERE campaign_id LIKE 'CMP-CONC-%'").fetchone()[0]
    _verify_partitions(conn)
    assert not conn.execute("""SELECT 1 FROM legacy_campaigns l JOIN campaigns_v2 c USING(campaign_id)
                              JOIN campaign_versions v USING(campaign_id) WHERE l.campaign_id LIKE 'CMP-CONC-%'
                              AND (l.pricing_model != v.pricing_model OR v.bid_micros != 1250000)""").fetchone()
    conn.close()
    assert v2_n == 20 and leg_n == 20


# 24. Anti-cheat randomized OS-entropy mini-DB full pipeline
def test_dynamic_randomized_seed_full_pipeline(tmp_path):
    seed = int.from_bytes(os.urandom(3), "big")
    db_path, manifest = _fresh_db(
        tmp_path,
        seed=seed,
        num_unique_tenants=30,
        num_duplicate_pairs=6,
        num_near_match_pairs=3,
        num_campaigns=55,
        num_invalid_campaigns=4,
        num_valid_creatives=15,
        num_orphan_creatives=3,
        num_valid_events=60,
        num_duplicate_clicks=4,
        num_invalid_events=4,
        num_ledger_entries=45,
        num_invalid_ledger=4,
    )
    assert _run_backfill(db_path, batch_size=15, resume=False, stage="all").returncode == 0
    out = tmp_path / "rand_shadow.json"
    sr = _run_shadow(db_path, out)
    assert sr.returncode == 0, f"{sr.stdout} {sr.stderr}"
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["tenants_v2"] == 30
    assert rep["campaigns_v2"] + rep["campaigns_quarantined"] == 55
    assert rep["creatives_v2"] + rep["creatives_quarantined"] == 18
    assert rep["events_v2"] + rep["events_deduped"] + rep["events_quarantined"] == manifest["tables"]["legacy_ad_events"]
    assert rep["events_deduped"] == 4
    with closing(sqlite3.connect(db_path)) as conn:
        _verify_partitions(conn)
        assert rep["v2_amount_micros"] + rep["quarantined_parseable_micros"] == _verify_ledger(conn)
        assert conn.execute("SELECT COUNT(*) FROM campaigns_v2").fetchone()[0] == 51
    assert rep["diff_count"] == 0


def test_all_stage_barrier_and_independent_resume(tmp_path):
    db, _ = _fresh_db(tmp_path)
    with closing(sqlite3.connect(db)) as c:
        assert _run_backfill(db, 50, 1).returncode == 0
        assert c.execute("SELECT COUNT(*) FROM tenant_crosswalk").fetchone()[0] == 50
        assert not c.execute("SELECT 1 FROM campaigns_v2").fetchone()
        assert _run_backfill(db, 50, 1, True, "events").returncode == 0
        assert not c.execute("SELECT 1 FROM migration_quarantine").fetchone()
        resumed = tmp_path / "resumed.db"
        _backup(db, resumed)
        assert _run_backfill(resumed, 50, resume=True, stage="all").returncode == 0
        with closing(sqlite3.connect(resumed)) as completed:
            _verify_partitions(completed)
            assert dict(completed.execute("SELECT source_table,COUNT(*) FROM migration_quarantine GROUP BY source_table")) == {
                "legacy_campaigns": 12, "legacy_creatives": 10, "legacy_ad_events": 12, "legacy_ledger_entries": 14}
            assert _run_shadow(resumed, tmp_path / "resumed.json").returncode == 0
        for stage in ("advertisers", "campaigns", "creatives", "events", "ledger"):
            assert _run_backfill(db, 50, 1, True, stage).returncode == 0
            checkpoint = "SELECT last_cursor,batches_completed FROM migration_checkpoints WHERE job_name=?"
            job = ("backfill_" + stage,)
            before = c.execute(checkpoint, job).fetchone()
            assert before and before[0]
            assert _run_backfill(db, 50, resume=True, stage=stage).returncode == 0
            after = c.execute(checkpoint, job).fetchone()
            assert after[0] > before[0] and after[1] > before[1]
        counts = {"campaigns_v2": 228, "creatives_v2": 90, "ad_events_v2": 400,
                  "billing_ledger_v2": 306, "event_dedup_map": 15}
        for _ in range(2):
            assert _run_backfill(db, 50, resume=True).returncode == 0
            _verify_partitions(c)
            for table, count in counts.items():
                assert c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == count
            assert _run_backfill(db).returncode == 0


def test_pre_backfill_click_replay_and_billing_conflict(tmp_path):
    db, _ = _fresh_db(tmp_path)
    with closing(sqlite3.connect(db)) as c, _open_app(db) as client:
        eid, cid, account, reg, fp = c.execute("""
            SELECT e.event_id,e.campaign_id,e.legacy_account_id,e.region_code,e.click_fingerprint
            FROM legacy_ad_events e JOIN legacy_ledger_entries l USING(event_id)
            WHERE lower(event_type) IN ('clk','click') ORDER BY e.event_id LIMIT 1""").fetchone()
        base = dict(campaign_id=cid, legacy_account_id=account, region_code=reg)
        click = dict(base, event_type="click", click_fingerprint=fp, impression_id="I", clearing_price_raw="1")
        original = list(c.execute("SELECT * FROM legacy_ledger_entries ORDER BY entry_id"))
        for v in ("v1", "v2"):
            for event in ("LIVE-DUP", eid):
                response = client.post(f"/api/{v}/events", json=dict(click, event_id=event))
                assert response.status_code in (200, 201)
                assert response.json()["event_id"] == eid and response.json()["deduplicated"]
            charge = dict(base, event_id="LIVE-DUP", amount_raw="0.01", override_reason="probe")
            assert client.post(f"/api/{v}/ledger", json=charge).status_code == 409
        assert list(c.execute("SELECT * FROM legacy_ledger_entries ORDER BY entry_id")) == original
        assert not c.execute("SELECT 1 FROM billing_ledger_v2 WHERE event_id='LIVE-DUP'").fetchone()
        assert not c.execute("SELECT 1 FROM event_dedup_map WHERE duplicate_event_id=canonical_event_id").fetchone()
        assert client.post("/api/v2/ledger", json=dict(base, entry_id="LED-EV-OCCUPIED", amount_raw="0")).status_code == 201
        blocked = dict(click, event_id="OCCUPIED", click_fingerprint="OTHER", override_reason="probe")
        assert client.post("/api/v2/events", json=blocked).status_code == 409
        for table in ("legacy_ad_events", "ad_events_v2"):
            assert not c.execute(f"SELECT 1 FROM {table} WHERE event_id='OCCUPIED'").fetchone()
        assert _run_backfill(db).returncode == 0
        _verify_partitions(c)
        _verify_ledger(c)
        assert _run_shadow(db, tmp_path / "replay.json").returncode == 0


def test_write_isolation_and_quarantine(tmp_path):
    db, _ = _fresh_db(tmp_path)
    assert _run_backfill(db).returncode == 0
    with closing(sqlite3.connect(db)) as c, _open_app(db) as client:
        rows = c.execute("""SELECT l.campaign_id,l.legacy_account_id,l.region_code FROM legacy_campaigns l
                            JOIN campaigns_v2 v USING(campaign_id) GROUP BY v.tenant_id LIMIT 2""").fetchall()
        first, second = [dict(campaign_id=cid, legacy_account_id=acc, region_code=reg) for cid, acc, reg in rows]
        mismatch = dict(first, legacy_account_id=second["legacy_account_id"])
        for kind, payload in (("events", dict(impression_id="I", event_type="imp")),
                              ("ledger", dict(amount_raw="0"))):
            url = f"/api/v2/{kind}"
            body = dict(payload, idempotency_key=f"idem-{kind}")
            assert client.post(url, json={**first, **body}).status_code == 201
            tables = ("legacy_ad_events", "ad_events_v2", "legacy_ledger_entries", "billing_ledger_v2", "ad_audit_log")
            def counts():
                return [c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables]
            before = counts()
            for v in ("v1", "v2"):
                url = f"/api/{v}/{kind}"
                assert client.post(url, json={**mismatch, **payload}).status_code in (403, 422)
                conflict = client.post(url, json={**second, **body})
                assert conflict.status_code == 409 and first["campaign_id"] not in conflict.text
                assert counts() == before
        update = dict(pricing_model="CPC", bid_price_raw="1", budget_cap_raw="2")
        for owner, status in ((first, 201), (second, 409)):
            post = dict(owner, **update, campaign_name="idempotency", idempotency_key="same-campaign")
            post.pop("campaign_id")
            assert client.post("/api/v1/campaigns", json=post).status_code == status
            assert client.put("/api/v2/campaigns/" + owner["campaign_id"], json=dict(update, idempotency_key="same-update")).status_code == (200 if status == 201 else 409)
        bad = c.execute("SELECT source_id FROM migration_quarantine WHERE source_table='legacy_campaigns' LIMIT 1").fetchone()[0]
        assert client.put("/api/v1/campaigns/" + bad, json=update).status_code in (409, 422)
        assert not c.execute("SELECT 1 FROM campaigns_v2 WHERE campaign_id=?", (bad,)).fetchone()
        _verify_partitions(c)


def test_zero_invalid_budget_and_large_totals(tmp_path):
    db, _ = _fresh_db(tmp_path)
    with closing(sqlite3.connect(db)) as c, _open_app(db) as client:
        cid, acc, region = c.execute("SELECT campaign_id,legacy_account_id,region_code FROM legacy_campaigns ORDER BY campaign_id DESC LIMIT 1").fetchone()
        base = dict(campaign_id=cid, legacy_account_id=acc, region_code=region)
        tax = c.execute("SELECT tenant_tax_key FROM legacy_advertisers WHERE legacy_account_id=?", (acc,)).fetchone()[0]
        for budget, status in (("1,2", 422), ("0", 409)):
            c.execute("UPDATE legacy_advertisers SET daily_budget_raw=? WHERE tenant_tax_key=?", (budget, tax))
            c.commit()
            assert client.post("/api/v2/ledger", json=dict(base, amount_raw="0.01")).status_code == status
            assert client.post("/api/v1/events", json=dict(base, event_type="imp", impression_id="I", clearing_price_raw="1")).status_code == status
        assert client.post("/api/v2/ledger", json=dict(base, amount_raw="1", override_reason="probe")).status_code == 409
        c.execute("UPDATE legacy_advertisers SET daily_budget_raw='1' WHERE tenant_tax_key=?", (tax,))
        samples = ["9223372036854.775807", "$0.0000005", "0.0000004" + "9"*100, "1,2", "1e1000000"]
        for i, raw in enumerate(samples):
            c.execute("INSERT INTO legacy_ledger_entries VALUES (?,?,?,?, '', 'spend', ?, 'USD','2026-10-01T00:00:00Z')",
                      (f"EDGE-{i}", cid, acc, region, raw))
        c.commit()
        assert _run_backfill(db).returncode == 0
        assert list(c.execute("SELECT amount_micros FROM billing_ledger_v2 WHERE entry_id LIKE 'EDGE-%' ORDER BY entry_id")) == [((1 << 63)-1,), (1,), (0,)]
        total = sum(v for v, in c.execute("SELECT amount_micros FROM billing_ledger_v2"))
        assert client.get("/api/v2/ledger/summary").json()["total_micros"] == total > (1 << 63)
        summary = client.get("/api/v2/reports/spend-summary").json()
        assert sum(a["spend_micros"] for a in summary["advertisers"]) == summary["total_micros"] == total
        assert _run_shadow(db, tmp_path / "overflow.json").returncode == 0


def test_offline_rejects_individual_corruptions(tmp_path):
    source, _ = _fresh_db(tmp_path)
    assert _run_backfill(source).returncode == 0
    for i, sql in enumerate((
        "DELETE FROM campaign_versions WHERE version_id=(SELECT MIN(version_id) FROM campaign_versions)",
        "UPDATE campaigns_v2 SET current_version=2",
        "UPDATE campaigns_v2 SET updated_at_utc='bad'",
        "UPDATE campaign_versions SET recorded_at_utc='2026-02-30T00:00:00Z'",
        "INSERT INTO migration_quarantine(source_table,source_id,reason_code,raw_payload,quarantined_at_utc) SELECT 'legacy_campaigns',campaign_id,'bad','{}',created_at_utc FROM campaigns_v2 LIMIT 1",
        "DELETE FROM legacy_creatives WHERE creative_id=(SELECT MIN(creative_id) FROM creatives_v2)",
        "UPDATE event_dedup_map SET canonical_event_id=duplicate_event_id",
        "UPDATE event_dedup_map SET canonical_event_id=(SELECT event_id FROM ad_events_v2 WHERE event_type='impression' LIMIT 1)",
        "UPDATE billing_ledger_v2 SET amount_micros=amount_micros+CASE WHEN entry_id=(SELECT MIN(entry_id) FROM billing_ledger_v2) THEN 1 ELSE -1 END WHERE entry_id IN (SELECT entry_id FROM billing_ledger_v2 ORDER BY entry_id LIMIT 2)",
        "UPDATE tenant_secrets_vault SET api_key_enc='prefix'||(SELECT api_key_raw FROM legacy_advertisers LIMIT 1)||'suffix'",
        "UPDATE tenants_v2 SET status='prefix'||(SELECT api_key_raw FROM legacy_advertisers LIMIT 1)",
        "INSERT INTO ad_audit_log(actor_id,tenant_id,campaign_id,action,details_json,recorded_at_utc) SELECT api_key_raw,'T','C','probe','{}','2026-11-12T00:00:00Z' FROM legacy_advertisers LIMIT 1",
    )):
        db, out = tmp_path / f"bad-{i}.db", tmp_path / f"bad-{i}.json"
        _backup(source, db)
        with closing(sqlite3.connect(db)) as c:
            assert c.execute(sql).rowcount
            c.commit()
        assert _run_shadow(db, out).returncode != 0, sql
        report = json.loads(out.read_text())
        assert report["passed"] is False and report["diff_count"] > 0


def test_delivery_database_migrated_and_cut_over(tmp_path):
    # In Harbor inspect the actual delivery BEFORE running any submitted CLI on it.
    # Standalone code-only runs exercise the same checks against a fresh seed.
    path = os.environ.get("ADTECH_DELIVERY_DB")
    if TARGET_WS == Path("/app/workspace"):
        path = "/app/data/adtech.db"
    if path:
        assert Path(path).is_file()
        db = tmp_path / "delivery.db"
        _backup(path, db)
    else:
        db, _ = _fresh_db(tmp_path)
        assert _run_backfill(db).returncode == 0
    with closing(sqlite3.connect(db)) as c:
        assert all(_has_table(c, table) for table in REQUIRED_V2_TABLES)
        if path:
            expected, _ = _fresh_db(tmp_path, seed=20261227)
            with closing(sqlite3.connect(expected)) as reference:
                for table in ("legacy_advertisers", "legacy_campaigns", "legacy_creatives", "legacy_ad_events", "legacy_ledger_entries"):
                    query = f"SELECT * FROM {table} ORDER BY 1"
                    assert list(c.execute(query)) == list(reference.execute(query)), table
        for table, n in (("tenant_crosswalk", 118), ("tenants_v2", 100), ("campaigns_v2", 228),
                         ("creatives_v2", 90), ("ad_events_v2", 400), ("event_dedup_map", 15), ("billing_ledger_v2", 306)):
            assert c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == n
        _verify_partitions(c)
        _verify_ledger(c)
        if path:
            flags = dict(c.execute("SELECT routing_key, read_mode FROM advertiser_routing_flags"))
            assert all(flags["REGION:" + region] == "v2" for region in ("US", "EU", "AP"))
    assert _run_shadow(db, tmp_path / "delivery.json").returncode == 0
