"""Start the local embedded PostgreSQL (pgserver) and print a DATABASE_URL for it.

Native development only (no Docker). Data lives in `.pgdata/` at the repo root and is the real
local mirror: never delete it. The server keeps running after this script exits.

    .venv/bin/python scripts/dev_db.py            # prints postgresql://...rotacerta?host=...
    export DATABASE_URL=$(.venv/bin/python scripts/dev_db.py)
"""

import os
import sys
from pathlib import Path

import pgserver
import psycopg

ROOT = Path(__file__).resolve().parents[1]
DB_NAME = os.environ.get("DB_NAME", "rotacerta")  # PGDATA_DIR / DB_NAME: QA runs use a separate server


def main() -> None:
    data_dir = ROOT / os.environ.get("PGDATA_DIR", ".pgdata")
    srv = pgserver.get_server(data_dir, cleanup_mode=None)  # None: leave it running
    admin = srv.get_uri()
    with psycopg.connect(admin, autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,)).fetchone():
            c.execute(f"CREATE DATABASE {DB_NAME}")
            print(f"created database {DB_NAME}", file=sys.stderr)
    print(admin.replace("/postgres?", f"/{DB_NAME}?"))


if __name__ == "__main__":
    main()
