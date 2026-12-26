"""M2 checkpoint: verify strict multi-tenant dedup (0 false merges) & 3-field secrets vault cleanliness."""
from __future__ import annotations

import sqlite3
import sys


def main() -> None:
    db = sys.argv[2]
    conn = sqlite3.connect(db)
    t_cnt = conn.execute("SELECT COUNT(*) FROM tenants_v2").fetchone()[0]
    uniq_tax = conn.execute("SELECT COUNT(DISTINCT tenant_tax_key) FROM legacy_advertisers").fetchone()[0]
    assert t_cnt == uniq_tax, f"Tenant mismatch: {t_cnt} != {uniq_tax}"
    rows = conn.execute("SELECT billing_email, api_key_raw, tax_id_raw FROM legacy_advertisers").fetchall()
    secrets = {v for row in rows for v in row if v}
    vault = conn.execute("SELECT * FROM tenant_secrets_vault").fetchall()
    pairs = list(conn.execute("""SELECT a.tenant_tax_key,w.tenant_id FROM legacy_advertisers a
                                 LEFT JOIN tenant_crosswalk w USING(legacy_account_id)"""))
    conn.close()
    assert len(vault) == t_cnt
    assert len(set(pairs)) == len({v for _, v in pairs if v}) == uniq_tax
    assert not any(v in str(vault) for v in secrets)
    print(f"M2 CHECKPOINT PASSED: {t_cnt} unique tenants (0 false merges), 3-field secrets vault clean.")


if __name__ == "__main__":
    main()
