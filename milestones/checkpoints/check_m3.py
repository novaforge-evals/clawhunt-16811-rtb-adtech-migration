"""M3 checkpoint: verify campaigns, creatives, 3-way events (click dedup) & exact integer microdollar ledger conservation."""
from __future__ import annotations

import json
import sqlite3
import sys


def _parse_micros(raw: object) -> int | None:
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


def main() -> None:
    db = sys.argv[1]
    conn = sqlite3.connect(db)
    lc = conn.execute("SELECT COUNT(*) FROM legacy_campaigns").fetchone()[0]
    vc = conn.execute("SELECT COUNT(*) FROM campaigns_v2").fetchone()[0]
    qc = conn.execute("SELECT COUNT(*) FROM migration_quarantine WHERE source_table='legacy_campaigns'").fetchone()[0]
    lcr = conn.execute("SELECT COUNT(*) FROM legacy_creatives").fetchone()[0]
    vcr = conn.execute("SELECT COUNT(*) FROM creatives_v2").fetchone()[0]
    qcr = conn.execute("SELECT COUNT(*) FROM migration_quarantine WHERE source_table='legacy_creatives'").fetchone()[0]
    le = conn.execute("SELECT COUNT(*) FROM legacy_ad_events").fetchone()[0]
    ve = conn.execute("SELECT COUNT(*) FROM ad_events_v2").fetchone()[0]
    de = conn.execute("SELECT COUNT(*) FROM event_dedup_map").fetchone()[0]
    qe = conn.execute("SELECT COUNT(*) FROM migration_quarantine WHERE source_table='legacy_ad_events'").fetchone()[0]
    exp_m = sum(m for (raw,) in conn.execute("SELECT amount_raw FROM legacy_ledger_entries").fetchall() if (m := _parse_micros(raw)) is not None)
    vm = sum(v for (v,) in conn.execute("SELECT amount_micros FROM billing_ledger_v2"))
    qm = sum(
        m
        for (txt,) in conn.execute("SELECT raw_payload FROM migration_quarantine WHERE source_table='legacy_ledger_entries'").fetchall()
        if (m := _parse_micros(json.loads(txt).get("amount_raw"))) is not None
    )
    conn.close()
    assert vc + qc == lc and vcr + qcr == lcr and ve + de + qe == le and vm + qm == exp_m
    print(f"M3 CHECKPOINT PASSED: cmp={vc}+{qc}/{lc}, crt={vcr}+{qcr}/{lcr}, evt={ve}+{de}+{qe}/{le}, micros={vm}+{qm}=={exp_m}.")


if __name__ == "__main__":
    main()
