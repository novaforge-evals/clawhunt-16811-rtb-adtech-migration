"""M4 checkpoint: verify offline shadow_verify.py returns diff_count=0 on migrated DB."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> None:
    ws, db = sys.argv[1], sys.argv[2]
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        out = Path(tf.name)
    try:
        r = subprocess.run(
            [sys.executable, str(Path(ws) / "scripts" / "shadow_verify.py"), "--db", db, "--out", str(out)],
            env={**os.environ, "ADTECH_DB_PATH": db, "ADTECH_SECRET_SALT": "harbor-adtech-synthetic-salt-v1"},
            capture_output=True, text=True, check=True,
        )
        rep = json.loads(out.read_text(encoding="utf-8"))
        assert rep["passed"] is True and rep["diff_count"] == 0, r.stdout
        print(f"M4 CHECKPOINT PASSED: shadow_verify diff_count=0 across {rep['campaigns_v2'] + rep['campaigns_quarantined']} campaigns.")
    finally:
        out.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
