"""Test helpers: a fake monotonic clock and a client factory wired to the fake portal."""

from __future__ import annotations

import asyncio

import httpx

from app.collector.client import PortalClient
from tests.fake_portal.portal import FakePortal

BASE = "https://portal.test"


class FakeClock:
    """Monotonic clock that only moves when someone sleeps. Records every sleep."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(seconds, 0)
        await asyncio.sleep(0)


def make_client(portal: FakePortal, clock: FakeClock | None = None, **kw) -> PortalClient:
    """Client against the fake portal. With a FakeClock, throttle/backoff waits are instant."""
    clock = clock or FakeClock()
    portal.clock = clock  # lets the portal record when each request arrived (portal.call_times)
    kw.setdefault("max_rps", 2.0)
    return PortalClient(
        BASE, "user", portal.password,
        transport=httpx.MockTransport(portal),
        clock=clock, sleep=clock.sleep, **kw,
    )
