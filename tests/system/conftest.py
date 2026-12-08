"""System-scenario fixtures. Run with:  cd backend && ../.venv/bin/pytest -m system ../tests/system -v

A separate embedded PostgreSQL in `.pgdata-qa/` (never `.pgdata/`) and the fake portal; the real portal is not touched.
"""

from __future__ import annotations

import itertools

import pytest

from tests.system.harness import DB, LOGS, ROOT, Api, Collector, Fake

_n = itertools.count(1)


def pytest_configure(config):
    config.addinivalue_line("markers", "system: process-level scenarios against the fake portal")


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/system" in str(item.fspath):
            item.add_marker(pytest.mark.system)


@pytest.fixture(scope="session")
def pg_admin():
    import pgserver  # dev-only dependency

    for old in LOGS.glob("*.log"):  # logs of a previous run would pollute the "log contains" assertions
        old.unlink()
    srv = pgserver.get_server(ROOT / ".pgdata-qa", cleanup_mode="stop")
    yield srv.get_uri()


@pytest.fixture
def new_db(pg_admin, request):
    """Factory for a fresh, empty database (no schema: the collector applies the migration itself)."""
    import psycopg

    made = []

    def make() -> DB:
        name = f"qa_{next(_n)}_{abs(hash(request.node.name)) % 10**6}"
        with psycopg.connect(pg_admin, autocommit=True) as c:
            c.execute(f"CREATE DATABASE {name}")
        made.append(name)
        return DB(pg_admin.replace("/postgres?", f"/{name}?"))

    yield make
    with psycopg.connect(pg_admin, autocommit=True) as c:
        for name in made:
            c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.fixture
def stack(new_db, request):
    """Factory: (fresh DB, fake portal, collector not yet started). Cleans every process up."""
    procs: list = []
    name = request.node.name.replace("[", "_").replace("]", "")

    def make(fake_env: dict | None = None, collector_env: dict | None = None):
        db = new_db()
        fake = Fake(name, **(fake_env or {})).start()
        col = Collector(name, db.url, fake, **(collector_env or {}))
        procs.extend([fake, col])
        return db, fake, col

    yield make
    for p in procs:
        if isinstance(p, Collector) and p.alive():
            p.proc.kill()
            p.proc.wait()
        elif isinstance(p, Fake):
            p.kill()


@pytest.fixture
def api_for():
    apis = []

    def make(db: DB, name: str = "api") -> Api:
        a = Api(name, db.url)
        apis.append(a)
        return a

    yield make
    for a in apis:
        a.stop()
