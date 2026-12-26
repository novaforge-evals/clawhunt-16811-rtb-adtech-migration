"""M5 checkpoint: execute full 30-test verifier suite against migrated workspace."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> None:
    ws = sys.argv[1]
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory() as td:
        reward = Path(td) / "reward.txt"
        r = subprocess.run(
            ["bash", str(root / "tests" / "verifier.sh"), "--workspace", ws, "--reward", str(reward)],
            env={**os.environ, "PYTHON_BIN": sys.executable},
            capture_output=True, text=True,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert reward.read_text(encoding="utf-8").strip() == "1.0"
        print("M5 CHECKPOINT PASSED: full 30-test verifier suite exited 0, reward 1.0.")


if __name__ == "__main__":
    main()
