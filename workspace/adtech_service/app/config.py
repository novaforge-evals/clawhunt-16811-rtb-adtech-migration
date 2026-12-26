"""Runtime configuration for RTB AdTech service."""
from __future__ import annotations

import os
from pathlib import Path


def get_db_path() -> str:
    env_path = os.environ.get("ADTECH_DB_PATH")
    if env_path:
        return env_path
    if Path("/app/data/adtech.db").exists():
        return "/app/data/adtech.db"
    return str(Path(__file__).resolve().parents[3] / "data" / "adtech.db")


def get_secret_salt() -> str:
    return os.environ.get("ADTECH_SECRET_SALT", "harbor-adtech-synthetic-salt-v1")
