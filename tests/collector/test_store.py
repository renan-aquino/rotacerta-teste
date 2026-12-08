import copy
from datetime import datetime

from app.collector import parse, store
from tests.fake_portal.portal import load_fixture


async def _write(conn, payload) -> bool:
    row, occs = parse.parse_detail(payload)
    return await store.write_delivery(conn, row, occs)


async def _occ_types(conn, code):
    cur = await conn.execute("SELECT seq, type FROM occurrences WHERE tracking_code=%s ORDER BY seq", (code,))
    return [(r["seq"], r["type"]) for r in await cur.fetchall()]


async def test_schema_has_only_expected_tables(conn):
    cur = await conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1")
    assert [r["tablename"] for r in await cur.fetchall()] == ["deliveries", "occurrences", "sync_state"]


async def test_upsert_is_idempotent(conn):
    payload = load_fixture("detail_entregue")
    assert await _write(conn, payload)
    assert await _write(conn, copy.deepcopy(payload))
    cur = await conn.execute("SELECT count(*) AS n FROM deliveries")
    assert (await cur.fetchone())["n"] == 1
    cur = await conn.execute("SELECT count(*) AS n FROM occurrences")
    assert (await cur.fetchone())["n"] == 5


async def test_older_payload_never_overwrites_newer(conn):
    newer = load_fixture("detail_entregue")
    older = copy.deepcopy(newer)
    older["status"] = "em_rota_entrega"
    older["atualizado_em"] = "2026-12-07T16:46:16-03:00"
    older["ocorrencias"] = older["ocorrencias"][:4]
    assert await _write(conn, newer)
    assert not await _write(conn, older)  # guard rejects; occurrences untouched
    cur = await conn.execute("SELECT status, portal_updated_at FROM deliveries")
    row = await cur.fetchone()
    assert row["status"] == "entregue"
    assert row["portal_updated_at"] == datetime.fromisoformat("2026-12-07T17:07:52-03:00")
    assert len(await _occ_types(conn, "RCKC4AOKAVBD")) == 5


async def test_occurrences_replaced_as_full_set_in_order(conn):
    """Complete history after repeated updates: each newer version replaces the set."""
    full = load_fixture("detail_entregue")
    code = full["codigo_rastreio"]
    for n in range(1, 6):  # the delivery's life, one occurrence at a time
        version = copy.deepcopy(full)
        version["ocorrencias"] = full["ocorrencias"][:n]
        version["atualizado_em"] = full["ocorrencias"][n - 1]["ocorrido_em"]
        assert await _write(conn, version)
        assert await _occ_types(conn, code) == [(i, o["tipo"]) for i, o in enumerate(full["ocorrencias"][:n])]
    # a portal correction (same atualizado_em, edited text, one removed) is mirrored exactly
    corrected = copy.deepcopy(full)
    corrected["ocorrencias"] = [full["ocorrencias"][0], full["ocorrencias"][4]]
    assert await _write(conn, corrected)
    assert await _occ_types(conn, code) == [(0, "entrega_registrada"), (1, "entrega_realizada")]


async def test_unknown_extra_field_ingests(conn):
    payload = load_fixture("detail_entregue")
    payload["campo_novo"] = [1, 2]
    assert await _write(conn, payload)
    cur = await conn.execute("SELECT raw->'campo_novo' AS v FROM deliveries")
    assert (await cur.fetchone())["v"] == [1, 2]


async def test_null_optional_field_ingests(conn):
    payload = load_fixture("detail_em_rota_entrega")
    for key in ("nota_fiscal", "peso_kg", "valor_mercadoria", "previsao_entrega", "criado_em", "destinatario"):
        payload[key] = None
    assert await _write(conn, payload)
    cur = await conn.execute("SELECT invoice_number, weight_kg, recipient_name, portal_created_at FROM deliveries")
    assert set((await cur.fetchone()).values()) == {None}


async def test_money_is_exact_numeric(conn):
    await _write(conn, load_fixture("detail_entregue"))
    cur = await conn.execute("SELECT freight_value::text AS f, goods_value::text AS g FROM deliveries")
    row = await cur.fetchone()
    assert (row["f"], row["g"]) == ("1499.6", "36542.46")


async def test_write_clears_missing_since_and_versions(conn):
    payload = load_fixture("detail_entregue")
    await _write(conn, payload)
    assert await store.flag_missing(conn, ["RCKC4AOKAVBD"]) == 1
    versions = await store.stored_versions(conn, ["RCKC4AOKAVBD", "NOPE"])
    assert set(versions) == {"RCKC4AOKAVBD"}
    assert versions["RCKC4AOKAVBD"]["raw"]["canal_venda"] == "marketplace"
    await _write(conn, payload)
    cur = await conn.execute("SELECT missing_since FROM deliveries")
    assert (await cur.fetchone())["missing_since"] is None


async def test_sync_state_roundtrip(conn):
    assert await store.get_state(conn, "watermark") is None
    await store.set_state(conn, "watermark", {"updated_at": "2026-12-07T17:10:38-03:00"})
    await store.set_state(conn, "watermark", {"updated_at": "2026-12-07T17:11:00-03:00"})
    assert await store.get_state(conn, "watermark") == {"updated_at": "2026-12-07T17:11:00-03:00"}


async def test_list_write_never_regresses_nor_reopens_a_complete_history(conn):
    detail = load_fixture("detail_entregue")
    assert await _write(conn, detail)
    item = {k: v for k, v in detail.items() if k != "ocorrencias"}
    same = parse.parse_list_item(item)
    older = parse.parse_list_item({**item, "status": "em_rota_entrega", "atualizado_em": "2026-12-07T16:00:00-03:00"})
    assert await store.write_from_list(conn, [same, older]) == 0  # same stamp: nothing new; older: guard
    cur = await conn.execute("SELECT status, history_complete FROM deliveries")
    assert dict(await cur.fetchone()) == {"status": "entregue", "history_complete": True}
    newer = parse.parse_list_item({**item, "status": "ocorrencia", "atualizado_em": "2026-12-09T10:00:00-03:00"})
    assert await store.write_from_list(conn, [newer]) == 1
    cur = await conn.execute("SELECT status, history_complete FROM deliveries")
    assert dict(await cur.fetchone()) == {"status": "ocorrencia", "history_complete": False}
    assert len(await _occ_types(conn, detail["codigo_rastreio"])) == 5  # old history kept until the backfill


async def test_detail_write_marks_history_complete(conn):
    item = {k: v for k, v in load_fixture("detail_entregue").items() if k != "ocorrencias"}
    await store.write_from_list(conn, [parse.parse_list_item(item)])
    assert (await store.backfill_counts(conn)) == {"pending": 1, "done": 0}
    assert await _write(conn, load_fixture("detail_entregue"))
    assert (await store.backfill_counts(conn)) == {"pending": 0, "done": 1}


def test_migration_002_on_a_populated_001_database_keeps_rows_complete(database_url):
    """The live DB was created by 001 only: applying every migration must be additive and mark rows complete."""
    import psycopg
    from psycopg.conninfo import make_conninfo

    from app.db import MIGRATIONS_DIR

    admin = make_conninfo(database_url, dbname="postgres")
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute("DROP DATABASE IF EXISTS rc_mig_test WITH (FORCE)")
        c.execute("CREATE DATABASE rc_mig_test")
    url = make_conninfo(database_url, dbname="rc_mig_test")
    try:
        with psycopg.connect(url, autocommit=True) as c:
            c.execute((MIGRATIONS_DIR / "001_init.sql").read_text())
            for i in range(3):
                c.execute("INSERT INTO deliveries (tracking_code, status, portal_updated_at, raw) "
                          "VALUES (%s, 'entregue', now(), '{}')", (f"RCOLD{i}",))
                c.execute("INSERT INTO occurrences (tracking_code, seq, raw) VALUES (%s, 0, '{}')", (f"RCOLD{i}",))
            for _ in range(2):  # the collector re-applies every migration at each start
                for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                    c.execute(path.read_text())
            rows = c.execute("SELECT history_complete FROM deliveries").fetchall()
            assert [r[0] for r in rows] == [True, True, True]
            assert c.execute("SELECT count(*) FROM occurrences").fetchone()[0] == 3
    finally:
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute("DROP DATABASE IF EXISTS rc_mig_test WITH (FORCE)")
