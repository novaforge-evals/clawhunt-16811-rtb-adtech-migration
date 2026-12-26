"""Upgraded RTB AdTech FastAPI application (v1 compat + v2 versioned de-identified APIs)."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlite3 import IntegrityError

from .migration_repo import WriteConflict

from .db import get_connection, init_v2_schema
from .routes import router as v1_router
from .routes_v2 import router as v2_router


@asynccontextmanager
async def _lifespan(_: FastAPI):
    conn = get_connection()
    try:
        init_v2_schema(conn)
    finally:
        conn.close()
    yield


app = FastAPI(title="Synthetic RTB AdTech Service (Migrated v2)", version="2.0.0", lifespan=_lifespan)
app.include_router(v1_router)
app.include_router(v2_router)


@app.exception_handler(WriteConflict)
@app.exception_handler(IntegrityError)
async def write_conflict(request, exc):
    return JSONResponse(status_code=409, content={"detail": "Write conflict"})


@app.get("/healthz")
def healthz():
    return {"status": "ok", "version": "2.0.0"}
