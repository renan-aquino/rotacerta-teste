import asyncio

import httpx
import pytest

from app.collector.client import NotFound, PortalUnavailable
from tests.collector.helpers import FakeClock, make_client
from tests.fake_portal.portal import FakePortal

CODE = "RCKC4AOKAVBD"
DETAIL = f"/v2/entregas/{CODE}"


async def test_requests_are_spaced_by_throttle():
    portal = FakePortal()
    clock = FakeClock()
    client = make_client(portal, clock, max_rps=2.0)
    for _ in range(5):
        await client.get_delivery(CODE)
    gaps = [b - a for a, b in zip(portal.call_times, portal.call_times[1:])]
    assert len(portal.call_times) == 6  # login + 5
    assert all(g >= 0.5 - 1e-9 for g in gaps), gaps
    assert client.counters["requests"] == 6
    await client.aclose()


async def test_low_remaining_pauses_until_reset():
    portal = FakePortal()
    portal.rate_headers["X-RateLimit-Remaining"] = "3"
    portal.rate_headers["X-RateLimit-Reset"] = "4"
    clock = FakeClock()
    client = make_client(portal, clock)
    await client.get_delivery(CODE)
    await client.get_delivery(CODE)
    assert portal.call_times[2] - portal.call_times[1] >= 4.0
    await client.aclose()


async def test_429_honours_retry_after_and_halves_rate():
    portal = FakePortal()
    portal.fail_next(DETAIL, lambda r: httpx.Response(429, json={"erro": "muitas_requisicoes"},
                                                      headers={"Retry-After": "7"}))
    clock = FakeClock()
    client = make_client(portal, clock)
    data = await client.get_delivery(CODE)
    assert data["codigo_rastreio"] == CODE
    assert portal.call_times[2] - portal.call_times[1] >= 7.0
    assert client.counters["rate_limited"] == 1
    assert client.limiter.rate == 1.0  # halved from 2 rps
    assert client.counters["retries"] == 0  # 429 waits do not use the 5xx budget
    clock.now += 301  # 5 clean minutes -> configured rate restored
    await client.get_delivery(CODE)
    assert client.limiter.rate == 2.0
    await client.aclose()


async def test_429_without_retry_after_uses_reset_header():
    portal = FakePortal()
    portal.fail_next(DETAIL, lambda r: httpx.Response(429, json={}, headers={"X-RateLimit-Reset": "3"}))
    clock = FakeClock()
    client = make_client(portal, clock)
    await client.get_delivery(CODE)
    assert portal.call_times[2] - portal.call_times[1] >= 4.0  # Reset + 1 s
    await client.aclose()


async def test_5xx_retried_with_backoff():
    portal = FakePortal()
    portal.fail_next(DETAIL, FakePortal.error(500), times=1)
    portal.fail_next(DETAIL, FakePortal.error(503, "servico_indisponivel"), times=1)
    clock = FakeClock()
    client = make_client(portal, clock)
    data = await client.get_delivery(CODE)
    assert data["codigo_rastreio"] == CODE
    assert client.counters["retries"] == 2
    assert portal.paths().count(DETAIL) == 3
    await client.aclose()


async def test_backoff_is_full_jitter_capped_at_20s():
    portal = FakePortal()
    portal.fail_next(DETAIL, FakePortal.error(502), times=5)
    bounds = []
    client = make_client(portal, FakeClock())
    client._uniform = lambda lo, hi: bounds.append((lo, hi)) or hi  # take the max of each range
    await client.get_delivery(CODE)
    assert bounds == [(0, 2), (0, 4), (0, 8), (0, 16), (0, 20)]
    await client.aclose()


async def test_timeout_retried():
    portal = FakePortal()
    portal.fail_next(DETAIL, lambda r: httpx.ReadTimeout("read timed out", request=r))
    client = make_client(portal, FakeClock())
    data = await client.get_delivery(CODE)
    assert data["codigo_rastreio"] == CODE
    assert client.counters["retries"] == 1
    await client.aclose()


async def test_html_503_maintenance_is_retried():
    portal = FakePortal()
    portal.fail_next(DETAIL, lambda r: httpx.Response(503, text="<html>manutencao</html>",
                                                      headers={"Content-Type": "text/html"}))
    client = make_client(portal, FakeClock())
    assert (await client.get_delivery(CODE))["codigo_rastreio"] == CODE
    await client.aclose()


async def test_404_not_retried():
    portal = FakePortal()
    client = make_client(portal, FakeClock())
    with pytest.raises(NotFound):
        await client.get_delivery("RCNAOEXISTE1")
    assert portal.paths().count("/v2/entregas/RCNAOEXISTE1") == 1
    await client.aclose()


async def test_attempts_exhausted_raise_portal_unavailable():
    portal = FakePortal()
    portal.fail_next(DETAIL, FakePortal.error(500), times=6)
    client = make_client(portal, FakeClock())
    with pytest.raises(PortalUnavailable):
        await client.get_delivery(CODE)
    assert portal.paths().count(DETAIL) == 6
    await client.aclose()


async def test_breaker_opens_then_half_open_recovers():
    portal = FakePortal()
    clock = FakeClock()
    client = make_client(portal, clock)
    client._uniform = lambda lo, hi: 0.0  # no backoff time, so the clock moves only where the test says
    await client.get_delivery(CODE)  # logged in, healthy
    portal.fail_next(DETAIL, FakePortal.error(503, "servico_indisponivel"), times=100)
    with pytest.raises(PortalUnavailable):
        await client.get_delivery(CODE)  # 6 failed attempts
    with pytest.raises(PortalUnavailable):
        await client.get_delivery(CODE)  # 4 more -> 10 consecutive -> open
    assert client.breaker.state == "open"
    sent = len(portal.calls)
    with pytest.raises(PortalUnavailable):
        await client.get_delivery(CODE)  # open: rejected locally, nothing sent
    assert len(portal.calls) == sent

    clock.now += 30  # half-open: one probe; it fails -> re-open with doubled wait
    with pytest.raises(PortalUnavailable):
        await client.get_delivery(CODE)
    assert len(portal.calls) == sent + 1
    assert client.breaker.state == "open" and client.breaker.open_seconds == 60

    portal._faults.clear()  # portal recovers
    clock.now += 60
    data = await client.get_delivery(CODE)
    assert data["codigo_rastreio"] == CODE
    assert client.breaker.state == "closed" and client.breaker.open_seconds == 30
    await client.aclose()


async def test_cancelled_half_open_probe_does_not_block_the_next_one():
    """A probe cancelled mid-flight (shutdown) used to leave the breaker refusing every later probe."""
    portal = FakePortal()
    clock = FakeClock()
    client = make_client(portal, clock)
    client.breaker._open()
    clock.now += 30
    gate = asyncio.Event()

    async def stuck_acquire():
        await gate.wait()

    real_acquire, client.limiter.acquire = client.limiter.acquire, stuck_acquire
    probe = asyncio.create_task(client.list_deliveries({}))
    await asyncio.sleep(0)
    assert client.breaker.state == "half_open"
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe
    client.limiter.acquire = real_acquire
    await client.list_deliveries({})  # the next probe goes out and closes the breaker
    assert client.breaker.state == "closed"
    await client.aclose()
