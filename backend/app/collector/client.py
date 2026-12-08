"""PortalClient: the only door to the RotaCerta portal.

Every request goes through the same path, in this order:
  1. session: valid Bearer token (login / proactive renew, single-flight)
  2. circuit breaker: refuse locally while the portal is known to be down
  3. throttle: global token bucket (2 req/s, burst 1), paused by server rate-limit headers / 429
  4. send with timeouts, count it
  5. classify the answer: ok | 429 wait | 401 renew+replay once | 404 | transient -> backoff+retry
Secrets (password, tokens, cookies) are never logged.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from app.collector.parse import parse_ts

log = logging.getLogger("client")

CLIENT_HEADERS = {"X-RC-Client": "portal-web/3.4.1", "Accept": "application/json"}
TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0)
RETRYABLE = {500, 502, 503, 504}
RENEW_MARGIN_S = 30.0
MAX_429_WAITS = 10


class PortalError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class PortalUnavailable(PortalError):
    """Retries exhausted or circuit open: the portal is not answering right now."""


class AuthFailed(PortalError):
    """Login rejected, or a request still got 401 after renewing the session."""


class AccessRefused(AuthFailed):
    """A data endpoint refuses a valid session: 403, or 401 again right after renew/re-login.

    This is what a closed access period looks like from the outside.
    """


class NotFound(PortalError):
    pass


class RateLimiter:
    """Token bucket with burst 1: request starts are spaced >= 1/rate apart, for all coroutines.

    AIMD: `slow_down()` halves the rate on 429 (floor 0.5 rps); it is restored after 5 clean minutes.
    `pause_until()` holds every request until a moment given by the server (Reset / Retry-After).
    """

    def __init__(self, rate: float, clock: Callable[[], float], sleep: Callable[[float], Awaitable]) -> None:
        self.max_rate = rate
        self.rate = rate
        self._clock, self._sleep = clock, sleep
        self._next = 0.0
        self._slowed_at: float | None = None
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            if self._slowed_at is not None and self._clock() - self._slowed_at >= 300:
                self.rate, self._slowed_at = self.max_rate, None
                log.info("rate restored rps=%.2f", self.rate)
            while (wait := self._next - self._clock()) > 0:
                await self._sleep(wait)
            self._next = self._clock() + 1.0 / self.rate

    def pause_until(self, t: float) -> None:
        self._next = max(self._next, t)

    def slow_down(self) -> None:
        self.rate = max(0.5, self.rate / 2)
        self._slowed_at = self._clock()


class CircuitBreaker:
    """closed -> (N consecutive failed attempts) -> open -> (wait) -> half_open -> one probe.

    Probe success closes it; probe failure re-opens it with a doubled wait (cap 5 min).
    """

    def __init__(self, threshold: int, open_seconds: float, clock: Callable[[], float]) -> None:
        self.threshold, self.base_open = threshold, open_seconds
        self.open_seconds = open_seconds
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self._probe_in_flight = False
        self._clock = clock

    def before_request(self) -> None:
        if self.state == "open":
            remaining = self.open_seconds - (self._clock() - self.opened_at)
            if remaining > 0:
                raise PortalUnavailable(f"circuit open, next probe in {remaining:.0f}s")
            self.state, self._probe_in_flight = "half_open", False
            log.warning("breaker half_open (sending one probe)")
        if self.state == "half_open":
            if self._probe_in_flight:
                raise PortalUnavailable("circuit half-open, probe in flight")
            self._probe_in_flight = True

    def release_probe(self) -> None:
        self._probe_in_flight = False

    def record_success(self) -> None:
        if self.state != "closed":
            log.warning("breaker closed (portal answering again)")
        self.state, self.failures, self.open_seconds = "closed", 0, self.base_open
        self._probe_in_flight = False

    def record_failure(self) -> None:
        self.failures += 1
        if self.state == "half_open":
            self.open_seconds = min(300.0, self.open_seconds * 2)
            self._open()
        elif self.state == "closed" and self.failures >= self.threshold:
            self._open()

    def _open(self) -> None:
        self.state, self.opened_at, self._probe_in_flight = "open", self._clock(), False
        log.warning("breaker open for=%.0fs consecutive_failures=%d", self.open_seconds, self.failures)


def _erro(resp: httpx.Response) -> str:
    """The portal's error code (`{"erro": ...}`), or a short description for non-JSON bodies."""
    try:
        body = resp.json()
        return str(body.get("erro", "")) if isinstance(body, dict) else ""
    except ValueError:
        ctype = resp.headers.get("content-type", "")
        return "maintenance_html" if "html" in ctype else "non_json"


def _seconds_header(value: str | None) -> float | None:
    """Retry-After / Reset: delta seconds, an epoch, or an HTTP-date -> seconds from now."""
    if not value:
        return None
    try:
        n = float(value)
        return n - time.time() if n > 1e9 else n
    except ValueError:
        pass
    try:
        return (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        return None


class PortalClient:
    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_rps: float = 2.0,
        max_attempts: int = 6,
        backoff_cap: float = 20.0,
        breaker_threshold: int = 10,
        breaker_open_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable] = asyncio.sleep,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/api/_", headers=CLIENT_HEADERS, timeout=TIMEOUT, transport=transport
        )
        self._user, self._password = user, password
        self._clock, self._sleep = clock, sleep
        self._uniform = random.uniform
        self.max_attempts, self.backoff_cap = max_attempts, backoff_cap
        self.limiter = RateLimiter(max_rps, clock, sleep)
        self.breaker = CircuitBreaker(breaker_threshold, breaker_open_seconds, clock)
        self.counters = {"requests": 0, "retries": 0, "rate_limited": 0, "renewals": 0, "logins": 0}
        self.last_error: str | None = None
        self._token: str | None = None
        self._token_gen = 0
        self._renew_at = 0.0
        self._auth_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---- public API: the only endpoints the collector uses ------- -------------------------
    async def account_state(self) -> dict:
        return await self._call("GET", "/conta/estado")

    async def list_deliveries(self, params: dict) -> dict:
        return await self._call("GET", "/v2/entregas", params=params)

    async def get_delivery(self, code: str) -> dict:
        return await self._call("GET", f"/v2/entregas/{code}")

    async def logout(self) -> None:
        try:
            await self._call("POST", "/auth/sair", auth=False)
        except PortalError as e:
            log.warning("logout failed: %s", e)
        self._token = None

    # ---- session ------------------------------------------------------------------------------
    async def _ensure_token(self) -> None:
        if self._token and self._clock() < self._renew_at:
            return
        async with self._auth_lock:  # single-flight: whoever waits here reuses the new token
            if self._token and self._clock() < self._renew_at:
                return
            if self._token:
                await self._renew()
            else:
                await self._login()

    async def _recover_session(self, failed_gen: int, erro: str) -> None:
        async with self._auth_lock:
            if self._token_gen != failed_gen:
                return  # another coroutine already renewed while we waited
            log.warning("session rejected (401 %s); %s", erro or "?",
                        "renewing" if erro == "token_expirado" else "logging in again")
            if erro == "token_expirado":
                await self._renew()
            else:
                await self._login()

    async def _renew(self) -> None:
        try:
            data, headers = await self._request("POST", "/auth/renovar", auth=False)
        except PortalUnavailable:
            raise
        except PortalError as e:
            log.warning("token renew failed (%s); falling back to full login", e)
            await self._login()
            return
        self._store_token(data, headers)
        self.counters["renewals"] += 1
        log.info("token renewed valid_for=%.0fs", self._renew_at - self._clock() + RENEW_MARGIN_S)

    async def _login(self) -> None:
        try:
            data, headers = await self._request(
                "POST", "/auth/sessao", json={"login": self._user, "senha": self._password}, auth=False
            )
        except PortalUnavailable:
            raise
        except PortalError as e:
            raise AuthFailed(f"login rejected ({e})", e.status) from None
        self._store_token(data, headers)
        self.counters["logins"] += 1
        log.info("login ok valid_for=%.0fs liberado=%s", self._renew_at - self._clock() + RENEW_MARGIN_S,
                 data.get("liberado"))

    def _store_token(self, data: dict, headers: httpx.Headers) -> None:
        token = data.get("access_token")
        if not token:
            raise AuthFailed("auth response without access_token")
        # TTL measured against the server's own Date header, so local clock skew does not matter.
        expires = parse_ts(data.get("expira_em"))
        try:
            server_now = parsedate_to_datetime(headers["date"])
        except (KeyError, TypeError, ValueError):
            server_now = datetime.now(timezone.utc)
        ttl = (expires - server_now).total_seconds() if expires else 180.0
        if not 0 < ttl <= 8 * 3600:
            ttl = 180.0
        self._token = token
        self._token_gen += 1
        self._renew_at = self._clock() + max(ttl - RENEW_MARGIN_S, 5.0)

    # ---- request pipeline ---------------------------------------------------------------------
    async def _call(self, method: str, path: str, **kw) -> dict:
        data, _ = await self._request(method, path, **kw)
        return data

    async def _request(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None,
                       auth: bool = True) -> tuple[dict, httpx.Headers]:
        """One logical request. What each answer leads to:

        | answer                          | action                                                      |
        |---------------------------------|-------------------------------------------------------------|
        | 2xx/3xx with JSON               | breaker success, return                                     |
        | 429                             | wait Retry-After (or Reset), halve the rate, same request   |
        | 500/502/503/504, timeout, conn. | breaker failure, backoff U(0, min(cap, 2^n)), up to N tries |
        | 401 (first time, authed call)   | renew (token_expirado) or re-login, replay once             |
        | 401 again / 403                 | AccessRefused (closure-shaped)                              |
        | 401 on /auth/*                  | AuthFailed                                                  |
        | 404                             | NotFound                                                    |
        | other 4xx                       | PortalError                                                 |
        POSTs to /auth/* are retried on 5xx/timeout too. A renew is not strictly idempotent (the refresh
        cookie rotates), but the worst case is a refused renew, which falls back to a full login.
        """
        failures = waits_429 = 0
        replayed = False
        while True:
            if auth:
                await self._ensure_token()
            self.breaker.before_request()
            gen = self._token_gen
            problem = None
            try:
                await self.limiter.acquire()
                self.counters["requests"] += 1
                headers = {"Authorization": f"Bearer {self._token}"} if auth else None
                resp = await self._http.request(method, path, params=params, json=json, headers=headers)
            except httpx.TimeoutException:
                problem = "timeout"
            except httpx.TransportError as e:
                problem = f"connection_error {type(e).__name__}"
            except asyncio.CancelledError:
                self.breaker.release_probe()  # a cancelled half-open probe must not block the next one
                raise

            if problem is None:
                self._apply_rate_headers(resp)
                status = resp.status_code
                if status < 400:
                    try:
                        data = resp.json()
                    except ValueError:
                        data, problem = None, f"{status} invalid_json"
                    if problem is None:
                        self.breaker.record_success()
                        return data, resp.headers
                elif status == 429:
                    self.breaker.record_success()  # the portal is up, just asking us to slow down
                    waits_429 += 1
                    if waits_429 > MAX_429_WAITS:
                        raise PortalUnavailable(f"{method} {path} still 429 after {MAX_429_WAITS} waits", 429)
                    self._on_429(resp, path)
                    continue
                elif status in RETRYABLE:
                    problem = f"{status} {_erro(resp)}"
                else:
                    self.breaker.record_success()
                    erro = _erro(resp)
                    if status == 401 and auth and not replayed:
                        replayed = True
                        await self._recover_session(gen, erro)
                        continue
                    msg = f"{method} {path} {status} {erro}".strip()
                    if status == 403 or (status == 401 and auth):  # 401 here = still refused after the replay
                        raise AccessRefused(msg, status)
                    if status == 401:
                        raise AuthFailed(msg, status)
                    if status == 404:
                        raise NotFound(msg, status)
                    raise PortalError(msg, status)

            # transient failure: count, maybe open the breaker, back off with full jitter
            self.breaker.record_failure()
            failures += 1
            self.last_error = f"{method} {path} {problem} (attempt {failures}/{self.max_attempts})"
            if failures >= self.max_attempts:
                log.error("giving up %s %s after %d attempts cause=%s", method, path, failures, problem)
                raise PortalUnavailable(f"{method} {path} failed {failures}x, last: {problem}")
            self.counters["retries"] += 1
            delay = self._uniform(0, min(self.backoff_cap, 2.0 ** failures))
            log.warning("retry %s %s attempt=%d/%d cause=%s sleep=%.1fs",
                        method, path, failures + 1, self.max_attempts, problem, delay)
            await self._sleep(delay)

    def _apply_rate_headers(self, resp: httpx.Response) -> None:
        try:
            remaining = int(resp.headers["x-ratelimit-remaining"])
        except (KeyError, ValueError):
            return
        if remaining <= 5:
            wait = _seconds_header(resp.headers.get("x-ratelimit-reset"))
            wait = min(max(wait if wait is not None else 1.0, 0.0), 60.0)
            log.warning("rate_limit pause=%.1fs remaining=%d", wait, remaining)
            self.limiter.pause_until(self._clock() + wait)

    def _on_429(self, resp: httpx.Response, path: str) -> None:
        wait = _seconds_header(resp.headers.get("retry-after"))
        if wait is None:
            reset = _seconds_header(resp.headers.get("x-ratelimit-reset"))
            wait = reset + 1.0 if reset is not None else 10.0
        wait = min(max(wait, 0.0), 120.0)
        self.counters["rate_limited"] += 1
        self.limiter.slow_down()
        self.limiter.pause_until(self._clock() + wait)
        self.last_error = f"429 on {path}"
        log.warning("rate_limited 429 path=%s wait=%.1fs new_rate=%.2frps", path, wait, self.limiter.rate)
