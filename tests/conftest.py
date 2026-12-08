"""Shared test fixtures.

Database: a *separate* embedded PostgreSQL (pgserver) under `.pgdata-test/`, never the real
`.pgdata/`. Set TEST_DATABASE_URL to use another server (e.g. in Docker/CI).
"""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest

from app import db

ROOT = Path(__file__).resolve().parents[1]
TEST_DB = "rc_test"


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    import pgserver  # dev-only dependency

    srv = pgserver.get_server(ROOT / ".pgdata-test", cleanup_mode="stop")
    admin = srv.get_uri()
    with psycopg.connect(admin, autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB,)).fetchone():
            c.execute(f"CREATE DATABASE {TEST_DB}")
    return admin.replace("/postgres?", f"/{TEST_DB}?")


@pytest.fixture
async def conn(database_url):
    c = await db.connect(database_url)
    await db.apply_schema(c)
    await c.execute("TRUNCATE occurrences, deliveries, sync_state")
    yield c
    await c.close()
