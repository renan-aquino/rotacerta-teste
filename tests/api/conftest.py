"""API test fixtures: the real FastAPI app (lifespan included) over httpx, against the test database.

Deliveries are seeded through the collector's own parse/store code from the real detail fixtures
(tests only; the API itself never imports the collector).
"""

from __future__ import annotations

import copy

import httpx
import pytest

from app.api.main import create_app
from app.collector import parse, store
from tests.fake_portal.portal import load_fixture


async def seed(conn, base: dict, *, code: str, status: str, updated_at: str, **overrides) -> None:
    payload = copy.deepcopy(base)
    payload.update(codigo_rastreio=code, status=status, atualizado_em=updated_at)
    for key, value in overrides.items():
        if key in ("nome", "cidade", "uf"):
            payload["destinatario"][key] = value
        else:
            payload[key] = value
    row, occs = parse.parse_detail(payload)
    assert await store.write_delivery(conn, row, occs)


@pytest.fixture
async def seeded(conn):
    """5 deliveries: the two real fixtures plus 3 variants (distinct status/name/time)."""
    entregue = load_fixture("detail_entregue")        # RCKC4AOKAVBD, 5 occurrences
    em_rota = load_fixture("detail_em_rota_entrega")
    await store.write_delivery(conn, *parse.parse_detail(entregue))
    await store.write_delivery(conn, *parse.parse_detail(em_rota))
    await seed(conn, entregue, code="RCAAA0000001", status="entregue", updated_at="2026-12-07T18:00:00-03:00",
               nota_fiscal="000123", nome="Açougue São João Ltda.")
    await seed(conn, em_rota, code="RCAAA0000002", status="devolvida", updated_at="2026-12-07T18:00:00-03:00",
               nome="Loja 100%_Real")
    await seed(conn, em_rota, code="RCAAA0000003", status="status_novo_do_portal",
               updated_at="2026-12-07T09:00:00-03:00")
    return conn


@pytest.fixture
async def client(database_url, conn):
    app = create_app(database_url, ui_dist="/nonexistent")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
