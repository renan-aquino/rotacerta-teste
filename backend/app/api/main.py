"""Read-only API: serves what the collector stored in PostgreSQL, plus the built UI at `/`.

Never imports `app.collector` and never calls the portal (tests/api/test_isolation.py enforces it).
Run: uvicorn app.api.main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from enum import Enum
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query
from fastapi import Path as PathParam
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import StringConstraints

from app.api import queries, schemas
from app.config import Settings
from app.db import SESSION_OPTIONS

log = logging.getLogger("api")

DEV_ORIGIN = "http://localhost:5173"  # Vite dev server; in production the UI is same-origin
DEFAULT_UI_DIST = Path(__file__).resolve().parents[3] / "ui" / "dist"


class Sort(str, Enum):
    updated_desc = "-updated_at"
    updated_asc = "updated_at"
    created_desc = "-created_at"
    created_asc = "created_at"


def create_app(database_url: str | None = None, ui_dist: str | Path | None = None) -> FastAPI:
    settings = Settings()
    url = database_url or settings.database_url
    dist = Path(ui_dist or os.environ.get("UI_DIST_DIR") or DEFAULT_UI_DIST)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # wait=False: the API starts even if the DB is not up yet; /healthz then reports 503.
        pool = AsyncConnectionPool(
            url, min_size=1, max_size=5, open=False, timeout=5,
            kwargs={"autocommit": True, "row_factory": dict_row, "options": SESSION_OPTIONS},
        )
        await pool.open(wait=False)
        app.state.pool = pool
        yield
        await pool.close()

    app = FastAPI(title="RotaCerta mirror API", version="1", lifespan=lifespan,
                  openapi_url="/api/openapi.json", docs_url="/api/docs", redoc_url=None)
    app.add_middleware(CORSMiddleware, allow_origins=[DEV_ORIGIN], allow_methods=["GET"], allow_headers=["*"])

    @app.get("/api/deliveries", response_model=schemas.DeliveryPage)
    async def deliveries(
        status: Annotated[str | None, Query(pattern=r"^[\w-]{1,40}$")] = None,
        q: Annotated[str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
                     Query()] = None,
        page: Annotated[int, Query(ge=1)] = 1,
        page_size: Annotated[int, Query(ge=1, le=100)] = 20,
        sort: Sort = Sort.updated_desc,
        include_missing: bool = True,
    ):
        async with app.state.pool.connection() as conn:
            return await queries.list_deliveries(
                conn, status=status, q=q, page=page, page_size=page_size, sort=sort.value,
                include_missing=include_missing)

    @app.get("/api/deliveries/{tracking_code}", response_model=schemas.DeliveryDetail)
    async def delivery(tracking_code: Annotated[str, PathParam(pattern=r"^[A-Za-z0-9]{1,32}$")]):
        async with app.state.pool.connection() as conn:
            row = await queries.get_delivery(conn, tracking_code)
        if row is None:
            raise HTTPException(404, "delivery not found")
        return row

    @app.get("/api/statuses", response_model=schemas.StatusList)
    async def statuses():
        async with app.state.pool.connection() as conn:
            return await queries.list_statuses(conn)

    @app.get("/api/sync/status", response_model=schemas.SyncStatus)
    async def sync_status():
        async with app.state.pool.connection() as conn:
            states = await queries.sync_states(conn)
            n = await queries.count_deliveries(conn)
            backfill = await queries.backfill_counts(conn)
        return queries.build_sync_status(
            states, n, poll_interval_s=settings.poll_interval_seconds,
            sweep_interval_s=settings.sweep_interval_seconds, backfill=backfill)

    @app.get("/healthz", response_model=schemas.Health)
    async def healthz():
        try:
            async with app.state.pool.connection() as conn:
                await conn.execute("SELECT 1")
        except Exception as e:  # any DB trouble means not healthy
            log.warning("healthz db unavailable err=%s", type(e).__name__)
            return JSONResponse({"status": "error", "db": "unavailable"}, status_code=503)
        return {"status": "ok", "db": "ok"}

    # ---- the built UI (SPA), registered last so it never shadows the API ----------------------
    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        if path == "api" or path.startswith("api/"):
            raise HTTPException(404, "not found")
        index = dist / "index.html"
        if not index.is_file():
            return JSONResponse({"detail": "UI not built", "hint": "API is at /api/docs"})
        target = (dist / path).resolve()
        if path and target.is_file() and target.is_relative_to(dist.resolve()):
            return FileResponse(target)
        return FileResponse(index)  # client-side routes fall back to index.html

    return app


app = create_app()
