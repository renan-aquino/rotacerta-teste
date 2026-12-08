"""Database connection helpers (shared). Plain psycopg 3, no ORM."""

import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

# repo layout: backend/app/db.py -> <root>/db/migrations; the Docker image sets MIGRATIONS_DIR
MIGRATIONS_DIR = Path(os.environ.get("MIGRATIONS_DIR", Path(__file__).resolve().parents[2] / "db" / "migrations"))

# Every session speaks the portal's timezone, so timestamps come back as -03:00.
SESSION_OPTIONS = "-c TimeZone=America/Sao_Paulo"


async def connect(url: str) -> psycopg.AsyncConnection:
    """Autocommit connection; callers open explicit transactions where atomicity matters."""
    return await psycopg.AsyncConnection.connect(
        url, autocommit=True, row_factory=dict_row, options=SESSION_OPTIONS
    )


def migration_sql() -> list[str]:
    """Contents of every migration file, in name order (tiny files, read once at startup)."""
    return [p.read_text(encoding="utf-8") for p in sorted(MIGRATIONS_DIR.glob("*.sql"))]


async def apply_schema(conn: psycopg.AsyncConnection) -> None:
    """Apply the migrations. They are idempotent (IF NOT EXISTS), so this is safe on every start."""
    for sql in migration_sql():
        await conn.execute(sql)
