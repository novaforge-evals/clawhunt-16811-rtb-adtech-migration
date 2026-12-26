"""Execute real M1-M5 milestone checkpoint verification in an isolated workspace and emit run_metrics.jsonl."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SEED = ROOT_DIR / "environment" / "seed_data.py"
PATCH = ROOT_DIR / "solution" / "patch_files"
CP_DIR = ROOT_DIR / "milestones" / "checkpoints"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_text(text: str) -> str:
    text = re.sub(r"/" + r"Users/[^\s'\"]+", "<HOST_HOME>", text)
    text = re.sub(r"/" + r"private/var/" + r"folders/[^\s'\"]+", "<TMPDIR>", text)
    return text


def run_step(milestone: str, label_cmd: str, cmd: list[str], env: dict[str, str]) -> tuple[dict, str]:
    t_start = utc_now()
    t0 = time.monotonic()
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
    dur = round(time.monotonic() - t0, 3)
    t_end = utc_now()
    out_trim = sanitize_text((res.stdout + res.stderr).strip())[-600:]
    if res.returncode != 0:
        raise RuntimeError(f"{milestone} failed:\n{out_trim}")
    rec = {
        "milestone": milestone,
        "started_at_utc": t_start,
        "finished_at_utc": t_end,
        "duration_sec": dur,
        "wait_sec": 0.0,
        "observed_billing_tokens": None,
        "token_measurement_note": "Deterministic checkpoint script (0 LLM tokens consumed)",
        "output_chars": len(res.stdout + res.stderr),
        "exit_code": res.returncode,
        "status": "PASSED",
        "command": label_cmd,
    }
    return rec, out_trim


def main() -> None:
    metrics: list[dict] = []
    snippets: list[tuple[dict, str]] = []
    with tempfile.TemporaryDirectory(prefix="p16811_trial_") as td:
        tmp = Path(td)
        ws = tmp / "workspace"
        db = tmp / "adtech.db"
        shutil.copytree(ROOT_DIR / "workspace", ws)
        shutil.copytree(PATCH / "adtech_service", ws / "adtech_service", dirs_exist_ok=True)
        shutil.copytree(PATCH / "scripts", ws / "scripts", dirs_exist_ok=True)
        env = {**os.environ, "ADTECH_DB_PATH": str(db), "ADTECH_SECRET_SALT": "harbor-adtech-synthetic-salt-v1", "PYTHON_BIN": sys.executable}

        subprocess.run([sys.executable, str(SEED), "--db", str(db), "--seed", "20261227"], env=env, check=True, capture_output=True)
        subprocess.run(
            [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ws)!r}); from adtech_service.app.db import get_connection, init_v2_schema; c=get_connection({str(db)!r}); init_v2_schema(c); c.close()"],
            env=env, check=True, capture_output=True,
        )
        m1, s1 = run_step("M1", "python3 milestones/checkpoints/check_m1.py <TMPDIR>/adtech.db", [sys.executable, str(CP_DIR / "check_m1.py"), str(db)], env)
        metrics.append(m1); snippets.append((m1, s1))

        subprocess.run([sys.executable, str(ws / "scripts" / "backfill_v2.py"), "--db", str(db), "--batch-size", "200", "--resume", "--stage", "all"], env=env, check=True, capture_output=True)
        m2, s2 = run_step("M2", "python3 milestones/checkpoints/check_m2.py <TMPDIR>/workspace <TMPDIR>/adtech.db", [sys.executable, str(CP_DIR / "check_m2.py"), str(ws), str(db)], env)
        metrics.append(m2); snippets.append((m2, s2))

        m3, s3 = run_step("M3", "python3 milestones/checkpoints/check_m3.py <TMPDIR>/adtech.db", [sys.executable, str(CP_DIR / "check_m3.py"), str(db)], env)
        metrics.append(m3); snippets.append((m3, s3))

        m4, s4 = run_step("M4", "python3 milestones/checkpoints/check_m4.py <TMPDIR>/workspace <TMPDIR>/adtech.db", [sys.executable, str(CP_DIR / "check_m4.py"), str(ws), str(db)], env)
        metrics.append(m4); snippets.append((m4, s4))

        # Verify the actual delivery state as well as fresh randomized databases.
        subprocess.run(["bash", str(ROOT_DIR / "solution" / "solve.sh"), "--workspace", str(ws), "--db", str(db)],
                       env=env, check=True, capture_output=True)
        env["ADTECH_DELIVERY_DB"] = str(db)
        m5, s5 = run_step("M5", "python3 milestones/checkpoints/check_m5.py <TMPDIR>/workspace", [sys.executable, str(CP_DIR / "check_m5.py"), str(ws)], env)
        metrics.append(m5); snippets.append((m5, s5))

    (ROOT_DIR / "milestones" / "run_metrics.jsonl").write_text("\n".join(json.dumps(m, ensure_ascii=False) for m in metrics) + "\n", encoding="utf-8")
    summary_path = ROOT_DIR / "artifacts" / "milestone_checkpoints.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(
        json.dumps(
            {
                "python_runtime": sys.version.split()[0],
                "ran_at_utc": utc_now(),
                "total_duration_sec": round(sum(m["duration_sec"] for m in metrics), 3),
                "checkpoints": [{**m, "output": s} for m, s in snippets],
            },
            ensure_ascii=False, indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    print(f"MILESTONE CHECKPOINTS COMPLETE: 5/5 PASSED in {sum(m['duration_sec'] for m in metrics):.3f}s")


if __name__ == "__main__":
    main()
