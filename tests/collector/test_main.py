import asyncio
import logging
from datetime import datetime, timedelta, timezone

import psycopg

from app import db
from app.collector import main as main_mod
from app.collector import store
from app.collector.main import Collector
from app.config import Settings
from tests.collector.helpers import FakeClock, make_client
from tests.fake_portal.portal import FakePortal

BRT = timezone(timedelta(hours=-3))


def collector_for(conn, portal, clock=None, **settings_kw):
    settings = Settings(_env_file=None, **{"page_size": 10, "poll_interval_seconds": 30, **settings_kw})
    return Collector(settings, make_client(portal, clock or FakeClock()), conn)


def data_calls(portal, since=0):
    return [p for p in portal.paths()[since:] if p.startswith("/v2/")]


async def test_first_step_loads_then_sweeps_and_reports_ok(conn):
    portal = FakePortal()
    col = collector_for(conn, portal)
    wait = await col.step()
    assert 20 <= wait <= 33  # poll interval ± 10 %, counted from the start of the cycle
    health = await store.get_state(conn, "collector")
    assert health["state"] == "ok" and health["last_success_at"]
    assert health["portal"]["fim_em"] == portal.account["fim_em"]
    assert health["counters"]["upserted"] == len(portal.deliveries)
    assert health["counters"]["requests"] == len(portal.calls)
    assert (await store.get_state(conn, "last_sweep"))["ok"] is True  # sweep right after the initial load
    assert portal.paths()[:2] == ["/auth/sessao", "/conta/estado"]


async def test_only_known_endpoints_called(conn):
    portal = FakePortal()
    col = collector_for(conn, portal)
    await col.step()
    await col.step()
    allowed = {"/auth/sessao", "/auth/renovar", "/conta/estado", "/v2/entregas"}
    assert all(p in allowed or p.startswith("/v2/entregas/") for p in portal.paths())


async def test_waiting_environment_makes_no_data_calls(conn):
    portal = FakePortal()
    portal.account["liberado"] = False
    col = collector_for(conn, portal)
    assert await col.step() == 10
    assert (await store.get_state(conn, "collector"))["state"] == "waiting_environment"
    assert not any(p.startswith("/v2/") for p in portal.paths())


async def test_portal_closed_logs_out_once_and_stops_data_calls(conn):
    portal = FakePortal()
    portal.account["encerrado"] = True
    col = collector_for(conn, portal)
    assert await col.step() == 90  # re-check the account every 90 s while closed
    await col.step()
    assert (await store.get_state(conn, "collector"))["state"] == "portal_closed"
    assert portal.paths().count("/auth/sair") == 1
    assert not any(p.startswith("/v2/") for p in portal.paths())


async def test_fim_em_in_the_past_with_encerrado_false_still_syncs(conn, caplog):
    """fim_em is informational: only the portal's own flag (or a refusal) closes the collector."""
    portal = FakePortal()
    portal.account["fim_em"] = (datetime.now(BRT) - timedelta(days=1)).isoformat(timespec="seconds")
    col = collector_for(conn, portal)
    with caplog.at_level(logging.WARNING, logger="collector"):
        await col.step()
        col.next_account_check = 0.0
        await col.step()
    assert col.health["state"] == "ok"
    assert await store.count_deliveries(conn) == len(portal.deliveries)
    assert "/auth/sair" not in portal.paths()
    assert sum("fim_em=" in r.message and "still syncing" in r.message for r in caplog.records) == 1  # once


async def test_reopened_portal_resumes_sync(conn):
    portal = FakePortal()
    portal.account["encerrado"] = True
    col = collector_for(conn, portal)
    await col.step()
    assert col.health["state"] == "portal_closed" and not data_calls(portal)
    portal.account["encerrado"] = False  # the hiring team reopens access for the demo
    wait = await col.step()
    assert wait <= 33 and col.health["state"] == "ok"
    assert await store.count_deliveries(conn) == len(portal.deliveries)
    assert portal.paths().count("/auth/sessao") == 2  # logged out when closed, logged in again


async def test_data_access_refused_closes_then_rechecks(conn):
    """A 403 from a data endpoint is closure-shaped: stop, re-check the account in 90 s, resume if it is open."""
    portal = FakePortal()
    portal.fail_next("/v2/entregas", FakePortal.error(403, "acesso_encerrado"))
    col = collector_for(conn, portal)
    assert await col.step() == 90
    assert col.health["state"] == "portal_closed"
    n = len(portal.paths())
    await col.step()  # account still open: syncs again
    assert portal.paths()[n:][:2] == ["/auth/sessao", "/conta/estado"] and col.health["state"] == "ok"


async def test_unexpected_exception_in_a_cycle_does_not_kill_the_loop(conn):
    """A bug or malformed answer -> degraded + backoff, then the next cycle works."""
    portal = FakePortal()
    col = collector_for(conn, portal)
    real, calls = col.engine.run_incremental, []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise KeyError("por_pagina")
        return await real()

    col.engine.run_incremental = flaky
    wait = await col.step()
    assert 54 <= wait <= 66  # poll × 2
    health = await store.get_state(conn, "collector")
    assert health["state"] == "degraded" and "KeyError" in health["last_error"]["message"]
    assert "KeyError: 'por_pagina' (test_main.py:" in health["last_error"]["message"]  # type, message, where
    await col.step()
    assert col.health["state"] == "ok" and col.unexpected_errors == 0


async def test_run_loop_survives_a_crashing_step(conn, monkeypatch):
    monkeypatch.setattr(main_mod, "ERROR_BACKOFF_CAP_S", 0.01)
    col = collector_for(conn, FakePortal())
    steps = []

    async def bad_step():
        steps.append(1)
        if len(steps) == 3:
            col.stop.set()
        raise RuntimeError("boom")

    col.step = bad_step
    await asyncio.wait_for(col.run(), 5)
    assert len(steps) == 3


async def test_db_connection_drop_mid_cycle_recovers(conn, database_url):
    """The DB session dies during a cycle -> reconnect, re-take the advisory lock, continue."""
    own = await db.connect(database_url)
    assert await store.try_advisory_lock(own)
    portal = FakePortal()
    settings = Settings(_env_file=None, page_size=10, poll_interval_seconds=30, database_url=database_url)
    col = Collector(settings, make_client(portal, FakeClock()), own, holds_lock=True)
    lists = []

    def kill_session(p, request):
        lists.append(1)
        if len(lists) == 2:  # mid initial load
            with psycopg.connect(database_url, autocommit=True) as admin:
                admin.execute("SELECT pg_terminate_backend(%s)", (own.info.backend_pid,))

    portal.list_hook = kill_session
    wait = await col.step()
    assert 54 <= wait <= 66 and col.health["state"] == "degraded"
    assert "database" in col.health["last_error"]["message"]
    assert col.conn is not None and col.conn is not own and not col.conn.closed
    cur = await conn.execute("SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND pid = %s",
                             (col.conn.info.backend_pid,))
    assert (await cur.fetchone())["n"] == 1  # lock re-acquired on the new session
    await col.step()
    assert col.health["state"] == "ok"
    assert await store.count_deliveries(conn) == len(portal.deliveries)
    await col.conn.close()


async def test_step_with_database_down_backs_off_without_raising(conn, monkeypatch):
    col = collector_for(conn, FakePortal(), database_url="postgresql://nobody@127.0.0.1:1/none")
    await col.conn.close()

    async def refuse(url):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(db, "connect", refuse)
    assert 54 <= await col.step() <= 66
    assert 108 <= await col.step() <= 132  # backoff doubles


async def test_startup_connect_retries_then_succeeds(monkeypatch, database_url):
    attempts = []
    real = db.connect

    async def flaky(url):
        attempts.append(1)
        if len(attempts) < 3:
            raise psycopg.OperationalError("the database system is starting up")
        return await real(url)

    monkeypatch.setattr(db, "connect", flaky)
    monkeypatch.setattr(asyncio, "sleep", lambda s: real_sleep(0))
    c = await main_mod.connect_with_retry(database_url, 60)
    assert c is not None and len(attempts) == 3
    await c.close()


async def test_startup_connect_gives_up_after_the_deadline(monkeypatch):
    async def refuse(url):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(db, "connect", refuse)
    assert await main_mod.connect_with_retry("postgresql://x@127.0.0.1:1/x", 0.5) is None


real_sleep = asyncio.sleep


async def test_fill_first_step_writes_all_rows_then_backfills_within_budget(conn):
    """From zero, rows come from the list (no details), no redundant sweep; each later cycle = poll first,
    then at most `backfill_per_cycle` details."""
    portal = FakePortal()
    col = collector_for(conn, portal, fill_threshold=5, backfill_per_cycle=7)
    await col.step()
    assert await store.count_deliveries(conn) == len(portal.deliveries)
    assert len(portal.detail_calls()) == 7  # the first backfill slice, after the fill reached the end
    assert await store.get_state(conn, "last_sweep") is None  # the fill already read the whole list
    for _ in range(10):
        n = len(portal.paths())
        await col.step()
        cycle = data_calls(portal, n)
        lists = [p for p in cycle if p == "/v2/entregas"]
        assert cycle[:len(lists)] == lists  # the poll always goes first (here: the 300 s overlap = 2 pages of 10)
        assert len(cycle) - len(lists) <= 7, cycle  # budget: at most N details per cycle
    assert (await store.backfill_counts(conn))["pending"] == 0


async def test_sustained_outage_reports_degraded_then_recovers(conn):
    portal = FakePortal()
    clock = FakeClock()
    col = collector_for(conn, portal, clock)
    col.client._uniform = lambda lo, hi: 0.0
    await col.step()
    portal.fail_next("/v2/entregas", FakePortal.error(503, "servico_indisponivel"), times=10)
    await col.step()  # 6 attempts fail
    await col.step()  # 4 more: breaker opens
    health = await store.get_state(conn, "collector")
    assert health["state"] == "degraded" and health["breaker"] == "open"
    assert "portal unavailable" in health["last_error"]["message"]
    clock.now += 30
    await col.step()
    assert (await store.get_state(conn, "collector"))["state"] == "ok"


async def test_state_does_not_flash_ok_while_breaker_is_open(conn):
    """Regression (found by system scenario S10): every probe cycle used to set state=ok before failing again."""
    portal = FakePortal()
    clock = FakeClock()
    col = collector_for(conn, portal, clock)
    col.client._uniform = lambda lo, hi: 0.0
    await col.step()
    portal.fail_next("/v2/entregas", FakePortal.error(503, "servico_indisponivel"), times=10)
    await col.step()
    await col.step()
    assert col.health["state"] == "degraded"
    states = []
    original = col.set_state

    async def spy(state):
        states.append(state)
        await original(state)

    col.set_state = spy
    await col.step()  # breaker still open: refused locally
    assert "ok" not in states and col.health["state"] == "degraded"


async def test_heartbeat_pulses_while_a_long_page_is_in_flight(conn, monkeypatch):
    """A page can take ~90 s under the real 40 req/min limit; the heartbeat must not wait for it."""
    import app.collector.main as main_mod

    monkeypatch.setattr(main_mod, "PULSE_S", 0.01)
    portal = FakePortal()
    col = collector_for(conn, portal)
    beats = []
    original = col.heartbeat

    async def counting_heartbeat():
        beats.append(1)
        await original()

    col.heartbeat = counting_heartbeat

    async def slow_step():
        await asyncio.sleep(0.2)  # one long page, no heartbeat of its own
        col.stop.set()
        return 0.0

    col.step = slow_step
    await asyncio.wait_for(col.run(), 5)
    assert len(beats) >= 5


async def test_stop_signal_ends_run_loop(conn):
    portal = FakePortal()
    col = collector_for(conn, portal)
    runner = asyncio.create_task(col.run())
    await asyncio.sleep(0.05)
    col.stop.set()
    await asyncio.wait_for(runner, 5)
    assert (await store.get_state(conn, "collector"))["heartbeat_at"]
