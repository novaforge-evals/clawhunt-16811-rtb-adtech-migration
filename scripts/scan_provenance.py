"""Scan deliverable repository for secrets, API keys, host absolute paths, SPDX coverage, and workspace sync."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]

BAD_PATTERNS = [
    ("clawhunt_key", re.compile(r"cph_[A-Za-z0-9]{20,}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("openai_key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("private_key_pem", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("host_users_path", re.compile(r"/" + r"Users/[A-Za-z0-9._-]+/")),
    ("host_macos_tmp_path", re.compile(r"/" + r"private/var/folders/")),
    ("placeholder_sha_digest", re.compile(r"sha256:0{32,}")),
]

IGNORE_DIRS = {".git", ".pytest_cache", ".mypy_cache"}
IGNORE_EXTS = {".db", ".db-wal", ".db-shm", ".png", ".gz", ".zip"}


def dir_manifest(base: Path) -> dict[str, str]:
    out = {}
    if not base.exists():
        return out
    for p in sorted(base.rglob("*")):
        if any(part in IGNORE_DIRS for part in p.parts) or not p.is_file():
            continue
        out[str(p.relative_to(base))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def scan(root: Path) -> dict:
    assert (root / "LICENSE").exists(), "Missing LICENSE"
    assert (root / "PROVENANCE.md").exists(), "Missing PROVENANCE.md"
    prov_txt = (root / "PROVENANCE.md").read_text(encoding="utf-8")
    assert "AI" in prov_txt and ("training" in prov_txt.lower() or "训练" in prov_txt), "Missing AI training grant"

    hits: list[dict] = []
    scanned_files = 0
    for p in sorted(root.rglob("*")):
        relative = p.relative_to(root)
        if ".git" in relative.parts:
            continue
        if p.suffix in {".pyc", ".pyo"} or p.name == "__pycache__":
            hits.append({"file": str(relative), "rule": "bytecode_residue"})
            continue
        if any(part in IGNORE_DIRS for part in relative.parts):
            continue
        if not p.is_file() or p.suffix in IGNORE_EXTS:
            continue
        if p.resolve() == Path(__file__).resolve() or p == root / "artifacts" / "provenance_scan.json":
            continue
        try:
            content = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        scanned_files += 1
        for label, pat in BAD_PATTERNS:
            for m in pat.finditer(content):
                hits.append({"file": str(p.relative_to(root)), "rule": label})

    df = (root / "environment" / "Dockerfile").read_text(encoding="utf-8")
    dockerfile_leaks = [ln.strip() for ln in df.splitlines() if ln.strip().upper().startswith("COPY ") and ("solution" in ln.lower() or "tests" in ln.lower())]
    baseline = dir_manifest(root / "workspace")
    ws_sync_ok = len(baseline) == 9 and baseline == dir_manifest(root / "environment" / "workspace")

    lock_file = root / "environment" / "requirements.lock"
    pkgs = [
        ln.strip().split("==", 1)[0].lower()
        for ln in lock_file.read_text(encoding="utf-8").splitlines()
        if ln.strip() and "==" in ln and not ln.startswith("#")
    ] if lock_file.exists() else []
    undocumented_pkgs = [pkg for pkg in pkgs if pkg not in prov_txt.lower()]

    return {
        "scanned_files": scanned_files,
        "issue_hits": len(hits),
        "hits": hits,
        "dockerfile_answer_leaks": dockerfile_leaks,
        "workspace_env_sync": ws_sync_ok,
        "lockfile_packages": len(pkgs),
        "undocumented_packages": undocumented_pkgs,
        "passed": len(hits) == 0 and len(dockerfile_leaks) == 0 and ws_sync_ok and len(undocumented_pkgs) == 0,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", default=str(ROOT_DIR / "artifacts" / "provenance_scan.json"))
    a = p.parse_args()
    res = scan(ROOT_DIR)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not res["passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
