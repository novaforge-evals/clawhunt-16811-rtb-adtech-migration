"""Legacy RTB AdTech FastAPI application (baseline)."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from .db import get_connection, init_legacy_tables
from .routes import router as v1_router


@asynccontextmanager
async def _lifespan(_: FastAPI):
    conn = get_connection()
    try:
        init_legacy_tables(conn)
    finally:
        conn.close()
    yield


app = FastAPI(title="Synthetic RTB AdTech Service (Legacy v1)", version="1.0.0", lifespan=_lifespan)
app.include_router(v1_router)


@app.get("/healthz")
def healthz():
    return {"status": "ok", "version": "1.0.0"}
