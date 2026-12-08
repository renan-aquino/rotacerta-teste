import copy
from datetime import datetime, timedelta

import psycopg
import pytest

from app.collector import store
from app.collector.client import PortalUnavailable
from app.collector.sync import SyncEngine
from tests.collector.helpers import FakeClock, make_client
from tests.fake_portal.portal import FakePortal


def engine_for(conn, portal, page_size=10):
    client = make_client(portal, FakeClock())
    return SyncEngine(client, conn, page_size=page_size, overlap_seconds=120, detail_concurrency=3)


def by_updated(portal):
    return sorted(portal.deliveries.values(), key=lambda d: (d["atualizado_em"], d["codigo_rastreio"]))


def list_requests(portal):
    return [r.url.params for r in portal.calls if r.url.path.endswith("/v2/entregas")]


async def db_codes(conn):
    cur = await conn.execute("SELECT tracking_code FROM deliveries")
    return {r["tracking_code"] for r in await cur.fetchall()}


async def watermark(conn):
    wm = await store.get_state(conn, "watermark")
    return wm["updated_at"] if wm else None


async def test_initial_load_reaches_end_and_marks_completed(conn):
    portal = FakePortal()
    result = await engine_for(conn, portal).run_incremental()
    assert result["end_reached"] and result["initial_load_completed"]
    assert await db_codes(conn) == set(portal.deliveries)
    assert await watermark(conn) == by_updated(portal)[-1]["atualizado_em"]
    state = await store.get_state(conn, "initial_load")
    assert state["started_at"] and state["completed_at"]
    assert sorted(portal.detail_calls()) == sorted(portal.deliveries)  # one detail per delivery
    cur = await conn.execute("SELECT count(*) AS n FROM occurrences")
    assert (await cur.fetchone())["n"] == sum(len(d["ocorrencias"]) for d in portal.deliveries.values())


async def test_list_requests_use_por_pagina_50(conn):
    portal = FakePortal()
    await engine_for(conn, portal, page_size=50).run_incremental()
    params = list_requests(portal)
    assert params and all(p["por_pagina"] == "50" and p["ordenar"] == "atualizado_em" for p in params)
    assert "atualizado_desde" not in params[0]  # empty DB: whole feed, oldest first


async def test_keyset_paging_moves_cursor_not_page(conn):
    portal = FakePortal()
    await engine_for(conn, portal).run_incremental()
    params = list_requests(portal)
    assert all(p["pagina"] == "1" for p in params)  # distinct timestamps: never offset paging
    ordered = by_updated(portal)
    assert params[1]["atualizado_desde"] == ordered[9]["atualizado_em"]  # max of page 1


async def test_item_updated_mid_load_is_not_skipped(conn):
    portal = FakePortal()
    first_code = by_updated(portal)[0]["codigo_rastreio"]
    lists = []

    def hook(p, request):
        lists.append(request)
        if len(lists) == 2:  # page 1 already read: the portal updates one of its items
            p.advance(first_code, "coletada", "coleta_realizada", "2026-12-07T18:00:00-03:00")

    portal.list_hook = hook
    await engine_for(conn, portal).run_incremental()
    assert await db_codes(conn) == set(portal.deliveries)
    cur = await conn.execute("SELECT status FROM deliveries WHERE tracking_code=%s", (first_code,))
    assert (await cur.fetchone())["status"] == "coletada"
    assert await watermark(conn) == "2026-12-07T18:00:00-03:00"


async def test_unchanged_items_do_not_fetch_detail(conn):
    portal = FakePortal()
    await engine_for(conn, portal).run_incremental()
    portal.calls.clear()
    await engine_for(conn, portal).run_incremental()
    assert portal.detail_calls() == []


async def test_cycle_uses_watermark_minus_overlap(conn):
    portal = FakePortal()
    await store.set_state(conn, "watermark", {"updated_at": "2026-12-07T17:10:00-03:00"})
    await engine_for(conn, portal).run_incremental()
    assert list_requests(portal)[0]["atualizado_desde"] == "2026-12-07T17:08:00-03:00"
    expected = {c for c, d in portal.deliveries.items() if d["atualizado_em"] >= "2026-12-07T17:08:00-03:00"}
    assert await db_codes(conn) == expected


async def test_duplicate_page_overlap_does_not_duplicate(conn):
    portal = FakePortal()
    await engine_for(conn, portal).run_incremental()
    await engine_for(conn, portal).run_incremental()  # re-reads the 120 s overlap
    cur = await conn.execute("SELECT count(*) AS n, count(DISTINCT tracking_code) AS d FROM deliveries")
    row = await cur.fetchone()
    assert row["n"] == row["d"] == len(portal.deliveries)
    cur = await conn.execute("SELECT count(*) AS n FROM occurrences")
    assert (await cur.fetchone())["n"] == sum(len(d["ocorrencias"]) for d in portal.deliveries.values())


async def test_changed_delivery_refetches_detail_with_complete_history(conn):
    portal = FakePortal()
    await engine_for(conn, portal).run_incremental()
    code = "RCKC4AOKAVBD"
    portal.deliveries[code]["ocorrencias"] = portal.deliveries[code]["ocorrencias"][:3]
    portal.deliveries[code]["status"] = "em_transferencia"
    portal.deliveries[code]["atualizado_em"] = "2026-12-07T17:30:00-03:00"
    for at, (status, tipo) in zip(["2026-12-07T17:31:00-03:00", "2026-12-07T17:32:00-03:00"],
                                  [("em_rota_entrega", "saiu_para_entrega"), ("entregue", "entrega_realizada")]):
        await engine_for(conn, portal).run_incremental()
        portal.calls.clear()
        portal.advance(code, status, tipo, at)
    await engine_for(conn, portal).run_incremental()
    assert portal.detail_calls() == [code]
    cur = await conn.execute("SELECT type, occurred_at FROM occurrences WHERE tracking_code=%s ORDER BY seq", (code,))
    rows = await cur.fetchall()
    assert [r["type"] for r in rows] == [o["tipo"] for o in portal.deliveries[code]["ocorrencias"]]
    assert len(rows) == 5
    cur = await conn.execute("SELECT status FROM deliveries WHERE tracking_code=%s", (code,))
    assert (await cur.fetchone())["status"] == "entregue"


async def test_watermark_not_advanced_when_detail_fails(conn):
    portal = FakePortal()
    ordered = by_updated(portal)
    bad = ordered[14]["codigo_rastreio"]  # on page 2
    portal.fail_next(f"/v2/entregas/{bad}", FakePortal.error(500), times=6)
    with pytest.raises(PortalUnavailable):
        await engine_for(conn, portal).run_incremental()
    assert await watermark(conn) == ordered[9]["atualizado_em"]  # end of page 1 only
    assert bad not in await db_codes(conn)


async def test_watermark_not_advanced_when_commit_fails(conn, monkeypatch):
    portal = FakePortal()
    ordered = by_updated(portal)
    bad = ordered[12]["codigo_rastreio"]
    real_write = store.write_delivery

    async def failing_write(c, row, occs):
        if row["tracking_code"] == bad:
            raise psycopg.OperationalError("simulated commit failure")
        return await real_write(c, row, occs)

    monkeypatch.setattr(store, "write_delivery", failing_write)
    with pytest.raises(psycopg.OperationalError):
        await engine_for(conn, portal).run_incremental()
    assert await watermark(conn) == ordered[9]["atualizado_em"]
    assert bad not in await db_codes(conn)


async def test_restart_resumes_from_watermark(conn):
    portal = FakePortal()
    ordered = by_updated(portal)
    bad = ordered[25]["codigo_rastreio"]  # page 3
    portal.fail_next(f"/v2/entregas/{bad}", FakePortal.error(503), times=6)
    with pytest.raises(PortalUnavailable):
        await engine_for(conn, portal).run_incremental()
    first_run = [c for c in portal.detail_calls() if c != bad]
    portal.calls.clear()
    result = await engine_for(conn, portal).run_incremental()  # "restart": new client + engine
    assert result["end_reached"]
    assert await db_codes(conn) == set(portal.deliveries)
    second_run = portal.detail_calls()
    assert not set(first_run) & set(second_run)  # nothing already written is fetched again
    assert list_requests(portal)[0]["atualizado_desde"] == (
        # inclusive keyset: page 2 = ordered[9..18] (re-reads page 1's max), so the watermark is ordered[18]
        datetime.fromisoformat(ordered[18]["atualizado_em"]) - timedelta(seconds=120)).isoformat()


async def test_detail_404_flags_missing_and_continues(conn):
    portal = FakePortal()
    await engine_for(conn, portal).run_incremental()
    code = by_updated(portal)[0]["codigo_rastreio"]
    portal.advance(code, "coletada", "coleta_realizada", "2026-12-07T18:00:00-03:00")
    portal.fail_next(f"/v2/entregas/{code}", FakePortal.error(404, "nao_encontrado"))
    result = await engine_for(conn, portal).run_incremental()
    assert result["end_reached"]
    cur = await conn.execute("SELECT missing_since FROM deliveries WHERE tracking_code=%s", (code,))
    assert (await cur.fetchone())["missing_since"] is not None


async def test_invalid_list_item_is_skipped(conn):
    portal = FakePortal()
    broken = copy.deepcopy(next(iter(portal.deliveries.values())))
    broken["codigo_rastreio"] = "RCBROKEN0001"
    broken["status"] = None
    portal.deliveries["RCBROKEN0001"] = broken
    result = await engine_for(conn, portal).run_incremental()
    assert result["end_reached"]
    assert "RCBROKEN0001" not in await db_codes(conn)
    assert len(await db_codes(conn)) == len(portal.deliveries) - 1


async def test_sweep_refetches_drift_and_flags_missing(conn):
    portal = FakePortal()
    await engine_for(conn, portal).run_incremental()
    ordered = by_updated(portal)
    edited = ordered[5]["codigo_rastreio"]
    portal.deliveries[edited]["nota_fiscal"] = "999999"  # edit without bumping atualizado_em
    gone = ordered[6]["codigo_rastreio"]
    del portal.deliveries[gone]
    late = copy.deepcopy(ordered[7])  # appeared with an old atualizado_em: the incremental feed misses it
    late["codigo_rastreio"] = "RCLATEARRIV1"
    portal.deliveries["RCLATEARRIV1"] = late
    portal.calls.clear()

    engine = engine_for(conn, portal)
    await engine.run_incremental()
    assert "RCLATEARRIV1" not in await db_codes(conn)
    result = await engine.run_sweep()
    assert result["ok"] and result["missing_flagged"] == 1
    assert sorted(portal.detail_calls()) == sorted([edited, "RCLATEARRIV1"])
    assert result["refetched"] == 2
    assert all(p["ordenar"] == "criado_em" for p in list_requests(portal)[-5:])
    cur = await conn.execute("SELECT invoice_number FROM deliveries WHERE tracking_code=%s", (edited,))
    assert (await cur.fetchone())["invoice_number"] == "999999"
    cur = await conn.execute("SELECT tracking_code FROM deliveries WHERE missing_since IS NOT NULL")
    assert [r["tracking_code"] for r in await cur.fetchall()] == [gone]  # flagged, never deleted
    state = await store.get_state(conn, "last_sweep")
    assert state["portal_total"] == len(portal.deliveries) and state["db_total"] == len(portal.deliveries) + 1


async def test_failed_sweep_flags_nothing(conn):
    portal = FakePortal()
    await engine_for(conn, portal).run_incremental()
    del portal.deliveries[by_updated(portal)[0]["codigo_rastreio"]]
    portal.fail_next("/v2/entregas", FakePortal.error(500), times=6)
    engine = engine_for(conn, portal)
    with pytest.raises(PortalUnavailable):
        await engine.run_sweep()
    cur = await conn.execute("SELECT count(*) AS n FROM deliveries WHERE missing_since IS NOT NULL")
    assert (await cur.fetchone())["n"] == 0
    assert (await store.get_state(conn, "last_sweep"))["ok"] is False


async def test_sweep_interrupted_by_stop_returns_cleanly_and_flags_nothing(conn):
    """Regression (found by system scenario S2): SIGTERM during a sweep used to raise CancelledError out of main()."""
    portal = FakePortal()
    engine = engine_for(conn, portal)
    await engine.run_incremental()
    engine._should_stop = lambda: True
    result = await engine.run_sweep()  # must not raise
    assert result["ok"] is False and result["missing_flagged"] == 0
    assert (await store.get_state(conn, "last_sweep"))["ok"] is False


# ---- list-first fill + history backfill ------------------------------------------------------
def fill_engine(conn, portal, page_size=10):
    client = make_client(portal, FakeClock())
    return SyncEngine(client, conn, page_size=page_size, overlap_seconds=120, detail_concurrency=3, fill_threshold=5)


async def complete_flags(conn):
    cur = await conn.execute("SELECT tracking_code, history_complete FROM deliveries")
    return {r["tracking_code"]: r["history_complete"] for r in await cur.fetchall()}


async def occurrence_types(conn, code):
    cur = await conn.execute("SELECT type FROM occurrences WHERE tracking_code=%s ORDER BY seq", (code,))
    return [r["type"] for r in await cur.fetchall()]


async def test_fill_writes_every_row_from_the_list_before_any_detail(conn):
    portal = FakePortal()
    result = await fill_engine(conn, portal).run_incremental()
    assert result["mode"] == "fill" and result["end_reached"] and result["initial_load_completed"]
    assert portal.detail_calls() == []  # rows only: ~total/50 list requests on the real portal
    assert await complete_flags(conn) == {c: False for c in portal.deliveries}
    cur = await conn.execute("SELECT count(*) AS n FROM occurrences")
    assert (await cur.fetchone())["n"] == 0  # no provisional occurrence: the replace-set stays the only writer
    cur = await conn.execute("SELECT * FROM deliveries WHERE tracking_code = 'RCKC4AOKAVBD'")
    row = await cur.fetchone()
    detail = portal.deliveries["RCKC4AOKAVBD"]
    assert (row["status"], row["invoice_number"], str(row["goods_value"])) == (
        detail["status"], detail["nota_fiscal"], str(detail["valor_mercadoria"]))  # every stored field from the list
    assert await watermark(conn) == by_updated(portal)[-1]["atualizado_em"]


async def test_backfill_takes_newest_first_and_completes_history(conn):
    portal = FakePortal()
    engine = fill_engine(conn, portal)
    await engine.run_incremental()
    result = await engine.run_backfill(10)
    newest = [d["codigo_rastreio"] for d in reversed(by_updated(portal))][:10]
    assert sorted(portal.detail_calls()) == sorted(newest) and result["fetched"] == 10
    flags = await complete_flags(conn)
    assert all(flags[c] for c in newest) and sum(flags.values()) == 10
    for code in newest:
        assert await occurrence_types(conn, code) == [o["tipo"] for o in portal.deliveries[code]["ocorrencias"]]


async def test_backfill_eventually_completes_every_row(conn):
    portal = FakePortal()
    engine = fill_engine(conn, portal)
    await engine.run_incremental()
    for _ in range(20):
        if (await engine.run_backfill(8))["fetched"] == 0:
            break
    assert all((await complete_flags(conn)).values())
    assert sorted(portal.detail_calls()) == sorted(portal.deliveries)  # each detail exactly once
    cur = await conn.execute("SELECT count(*) AS n FROM occurrences")
    assert (await cur.fetchone())["n"] == sum(len(d["ocorrencias"]) for d in portal.deliveries.values())


async def test_change_during_backfill_gets_its_detail_in_the_next_poll(conn):
    portal = FakePortal()
    engine = fill_engine(conn, portal)
    await engine.run_incremental()
    oldest = by_updated(portal)[0]["codigo_rastreio"]  # last in the backfill queue
    portal.advance(oldest, "em_rota_entrega", "saiu_para_entrega", "2026-12-07T18:00:00-03:00")
    portal.calls.clear()
    result = await engine.run_incremental()  # live mode: only the overlap is behind the cursor
    assert result["mode"] == "live" and portal.detail_calls() == [oldest]
    assert (await complete_flags(conn))[oldest] is True
    assert await occurrence_types(conn, oldest) == [o["tipo"] for o in portal.deliveries[oldest]["ocorrencias"]]


async def test_fill_watermark_not_advanced_when_list_write_fails(conn, monkeypatch):
    portal = FakePortal()
    ordered = by_updated(portal)
    real_write, pages = store.write_from_list, []

    async def failing(c, rows):
        pages.append(1)
        if len(pages) == 2:
            raise psycopg.OperationalError("simulated commit failure")
        return await real_write(c, rows)

    monkeypatch.setattr(store, "write_from_list", failing)
    with pytest.raises(psycopg.OperationalError):
        await fill_engine(conn, portal).run_incremental()
    assert await watermark(conn) == ordered[9]["atualizado_em"]  # page 1 only
    assert await db_codes(conn) == {d["codigo_rastreio"] for d in ordered[:10]}


async def test_catch_up_after_long_offline_uses_the_list_and_reopens_history(conn):
    """A loaded DB that was offline: changed rows are refreshed from the list and queued for the backfill."""
    portal = FakePortal()
    await engine_for(conn, portal).run_incremental()  # complete histories
    ordered = by_updated(portal)
    for i, d in enumerate(ordered[:8]):
        portal.advance(d["codigo_rastreio"], "entregue", "entrega_realizada", f"2026-12-08T09:00:0{i}-03:00")
    portal.calls.clear()
    engine = fill_engine(conn, portal)
    await store.set_state(conn, "watermark", {"updated_at": "2026-12-01T00:00:00-03:00"})  # "days offline"
    result = await engine.run_incremental()
    assert result["mode"] == "fill" and portal.detail_calls() == []
    flags = await complete_flags(conn)
    changed = {d["codigo_rastreio"] for d in ordered[:8]}
    assert {c for c, ok in flags.items() if not ok} == changed  # unchanged rows keep their complete history
    code = ordered[0]["codigo_rastreio"]
    cur = await conn.execute("SELECT status FROM deliveries WHERE tracking_code=%s", (code,))
    assert (await cur.fetchone())["status"] == "entregue"  # current state is visible right away
    assert len(await occurrence_types(conn, code)) == len(portal.deliveries[code]["ocorrencias"]) - 1  # old history
    await engine.run_backfill(20)
    assert all((await complete_flags(conn)).values())


async def test_sweep_does_not_flag_invalid_listed_items_missing(conn):
    """An item the parser skips is still listed by the portal."""
    portal = FakePortal()
    await engine_for(conn, portal).run_incremental()
    code = by_updated(portal)[3]["codigo_rastreio"]
    portal.deliveries[code]["atualizado_em"] = "not-a-date"
    result = await engine_for(conn, portal).run_sweep()
    assert result["ok"] and result["missing_flagged"] == 0
