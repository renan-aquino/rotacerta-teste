"""Collector entrypoint: `python -m app.collector.main`.

Loop: account-state check (every 10 min) -> incremental cycle -> sweep (every 30 min) -> history backfill
(at most N details) -> sleep until poll interval ±10 % after the cycle started. Health is written to
`sync_state['collector']` for `/api/sync/status`. SIGTERM/SIGINT stop it gracefully: the current page
finishes (20 s grace), and since the watermark only moves after commit, even a hard kill loses nothing.

Nothing kills the loop: portal errors are classified (auth, unavailable, refused), a lost database
connection is reopened, and any other exception is logged, reported as `degraded` and retried with backoff.
"""

from __future__ import annotations

import asyncio
import logging
import random
import signal
import sys
import time
import traceback
from datetime import datetime, timezone

import psycopg

from app import db
from app.collector import parse, store
from app.collector.client import AccessRefused, AuthFailed, PortalClient, PortalError, PortalUnavailable
from app.collector.sync import SyncEngine
from app.config import Settings

log = logging.getLogger("collector")

AUTH_RETRY_S = 300.0
WAIT_ENV_S = 10.0
STOP_GRACE_S = 20.0
PULSE_S = 15.0  # heartbeat period; the API calls the collector stale after 90 s
ERROR_BACKOFF_CAP_S = 300.0
DB_ERRORS = (psycopg.OperationalError, psycopg.InterfaceError)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _describe(e: BaseException) -> str:
    """`Type: message (file:line)` on one line. Messages of our own errors never carry secrets."""
    where = ""
    tb = traceback.extract_tb(e.__traceback__) if e.__traceback__ else None
    if tb:
        where = f" ({tb[-1].filename.rsplit('/', 1)[-1]}:{tb[-1].lineno})"
    return f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}{where}"


class Collector:
    def __init__(self, settings: Settings, client: PortalClient, conn: psycopg.AsyncConnection | None,
                 holds_lock: bool = False) -> None:
        self.s, self.client, self.conn = settings, client, conn
        self.holds_lock = holds_lock  # re-take the single-collector lock after a reconnect
        self.stop = asyncio.Event()
        self.exit_code = 0
        self.engine = SyncEngine(
            client, conn, page_size=settings.page_size, overlap_seconds=settings.watermark_overlap_seconds,
            detail_concurrency=settings.detail_concurrency, fill_threshold=settings.fill_threshold,
            on_page=self.heartbeat, should_stop=self.stop.is_set,
        )
        self.health: dict = {"state": "starting", "since": _now(), "heartbeat_at": None, "last_success_at": None,
                             "last_error": None, "counters": {}, "portal": None, "breaker": "closed"}
        self.next_account_check = 0.0
        self.next_sweep = 0.0
        self.logged_out = False
        self.fim_em_warned = False
        self.unexpected_errors = 0  # consecutive non-portal failures, for the backoff

    # ---- health ---------------------------------------------------------------------------------
    async def heartbeat(self) -> None:
        self.health["heartbeat_at"] = _now()
        self.health["breaker"] = self.client.breaker.state
        e = self.engine.counters
        self.health["counters"] = {**self.client.counters, "upserted": e["upserted"], "details": e["details"],
                                   "filled": e["filled"], "backfilled": e["backfilled"]}
        if self.conn is None or self.conn.closed:
            return  # database down: health stays in memory until the reconnect
        await store.set_state(self.conn, "collector", self.health)

    async def set_state(self, state: str) -> None:
        if state != self.health["state"]:
            log.info("state %s -> %s", self.health["state"], state)
            self.health.update(state=state, since=_now())
        await self.heartbeat()

    async def record_error(self, message: str, level: int = logging.ERROR) -> None:
        log.log(level, "cycle failed: %s", message)
        self.health["last_error"] = {"at": _now(), "message": message[:300]}
        await self.heartbeat()

    def error_backoff(self, poll: float) -> float:
        """poll × 2, × 4, ... capped: a persistent bug or DB outage must not spin."""
        self.unexpected_errors += 1
        return min(poll * 2 ** self.unexpected_errors, ERROR_BACKOFF_CAP_S)

    # ---- database connection --------------------------------------------------------------------
    async def reconnect(self) -> bool:
        """Open a new DB connection (old one is dropped). False if the database is still unreachable."""
        if self.conn is not None and not self.conn.closed:
            try:
                await self.conn.close()
            except Exception:  # noqa: BLE001 - already broken; we only want it gone
                pass
        self.conn = self.engine.conn = None
        try:
            conn = await db.connect(self.s.database_url)
        except DB_ERRORS as e:
            log.warning("database still unreachable: %s", _describe(e))
            return False
        if self.holds_lock and not await store.try_advisory_lock(conn):
            # our session ended, so the lock was released and another collector took it: let it work
            log.error("another collector took the database lock while we were disconnected; exiting")
            await conn.close()
            self.exit_code = 1
            self.stop.set()
            return False
        self.conn = self.engine.conn = conn
        log.warning("database connection re-established")
        return True

    # ---- one scheduling step; returns seconds to wait before the next ------------------------
    async def step(self) -> float:
        poll = self.s.poll_interval_seconds * random.uniform(0.9, 1.1)
        if self.conn is None or self.conn.closed:
            if not await self.reconnect():
                return self.error_backoff(poll)
        try:
            wait = await self._cycle(poll)
            self.unexpected_errors = 0
            return wait
        except AccessRefused as e:  # login works but data is refused: closure-shaped
            return await self.closed(f"data access refused ({e})")
        except AuthFailed as e:
            self.next_account_check = 0.0
            await self.record_error(f"auth: {e}")
            await self.set_state("auth_failed")
            return AUTH_RETRY_S
        except PortalUnavailable as e:
            await self.record_error(f"portal unavailable: {e}", logging.WARNING)
            if self.client.breaker.state != "closed":
                await self.set_state("degraded")
                return max(poll, self.client.breaker.open_seconds)
            return poll
        except PortalError as e:  # 400/422: unexpected; re-check the account on the next step
            self.next_account_check = 0.0
            await self.record_error(str(e))
            return poll
        except DB_ERRORS as e:
            log.error("database error: %s; reconnecting on the next step", _describe(e))
            self.health["last_error"] = {"at": _now(), "message": f"database: {_describe(e)}"[:300]}
            self.health.update(state="degraded", since=_now())
            await self.reconnect()
            return self.error_backoff(poll)
        except Exception as e:  # a bug or a malformed answer: never kill the loop
            log.error("unexpected error in cycle: %s", _describe(e))
            try:
                await self.record_error(f"unexpected: {_describe(e)}")
                await self.set_state("degraded")
            except Exception as e2:  # noqa: BLE001 - reporting must not raise either
                log.warning("could not record the error: %s", _describe(e2))
            return self.error_backoff(poll)

    async def _cycle(self, poll: float) -> float:
        started = time.monotonic()
        if time.monotonic() >= self.next_account_check:
            wait = await self.check_account()
            if wait is not None:
                return wait
        if self.client.breaker.state == "closed":  # while the portal is known to be down, stay "degraded"
            initial = await store.get_state(self.conn, "initial_load")
            await self.set_state("ok" if initial and initial.get("completed_at") else "initial_load")
        result = await self.engine.run_incremental()
        if result["end_reached"]:
            self.health["last_success_at"] = _now()
        if result["initial_load_completed"] and result["mode"] == "fill":
            # the fill itself just read the whole list: a sweep now would repeat ~60 requests for nothing
            self.next_sweep = time.monotonic() + self.s.sweep_interval_seconds
        elif result["initial_load_completed"] or (result["end_reached"] and time.monotonic() >= self.next_sweep):
            await self.engine.run_sweep()
            self.next_sweep = time.monotonic() + self.s.sweep_interval_seconds
        await self.set_state("ok" if result["end_reached"] or self.health["state"] == "ok" else "initial_load")
        if result["end_reached"]:  # the poll is caught up: spend the leftover budget on histories
            await self.engine.run_backfill(self.s.backfill_per_cycle)
            await self.heartbeat()
        # the next poll is due one interval after this one started, not after the backfill ended
        return max(poll - (time.monotonic() - started), 1.0)

    async def closed(self, why: str) -> float:
        """Portal access is closed: stop data calls, log out once, re-check the account periodically."""
        log.warning("portal access closed (%s): stopping data calls; re-checking every %.0fs",
                    why, self.s.closed_recheck_seconds)
        if not self.logged_out:
            await self.client.logout()
            self.logged_out = True
        self.next_account_check = 0.0
        await self.set_state("portal_closed")
        return self.s.closed_recheck_seconds

    async def check_account(self) -> float | None:
        """Returns a wait in seconds if the portal is not usable right now, else None.

        Only the portal's own `encerrado` flag (or a data endpoint refusing us, see step()) closes the
        collector. `fim_em` is informational: the portal may reopen access without changing it, and our
        local clock is not the portal's decision.
        """
        st = await self.client.account_state()
        self.health["portal"] = {k: st.get(k) for k in ("liberado", "encerrado", "fim_em")}
        self.next_account_check = time.monotonic() + self.s.account_check_seconds
        if st.get("encerrado") is True:
            return await self.closed("encerrado=true")
        fim = parse.parse_ts(st.get("fim_em"))
        if fim and datetime.now(timezone.utc) > fim and not self.fim_em_warned:
            self.fim_em_warned = True
            log.warning("fim_em=%s has passed but the portal says encerrado=false: still syncing", st.get("fim_em"))
        if st.get("liberado") is False:
            self.next_account_check = 0.0
            await self.set_state("waiting_environment")
            return WAIT_ENV_S
        if self.logged_out:
            log.info("portal access reopened: resuming sync")
        self.logged_out = False
        log.info("account ok liberado=%s encerrado=%s fim_em=%s", st.get("liberado"), st.get("encerrado"),
                 st.get("fim_em"))
        return None

    # ---- main loop ------------------------------------------------------------------------------
    async def run(self) -> None:
        await self.heartbeat()
        pulse = asyncio.create_task(self.pulse())
        try:
            while not self.stop.is_set():
                task = asyncio.create_task(self.step())
                stopper = asyncio.create_task(self.stop.wait())
                done, _ = await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
                stopper.cancel()
                if task not in done:
                    log.info("stop requested: letting the current page finish (max %.0fs)", STOP_GRACE_S)
                    try:
                        await asyncio.wait_for(task, STOP_GRACE_S)
                    except asyncio.TimeoutError:
                        log.warning("in-flight work cancelled; it will be redone from the watermark")
                    break
                try:
                    wait = task.result()
                except Exception as e:  # step() catches everything; this is the last safety net
                    log.error("step crashed: %s", _describe(e))
                    wait = self.error_backoff(self.s.poll_interval_seconds)
                await self.idle(wait)
        finally:
            pulse.cancel()

    async def pulse(self) -> None:
        """Refresh the heartbeat every PULSE_S, even in the middle of a long page or a long wait.

        Takes the engine's DB lock so the heartbeat never lands inside a delivery transaction.
        """
        while True:
            await asyncio.sleep(PULSE_S)
            try:
                async with self.engine.db_lock:
                    await self.heartbeat()
            except Exception as e:  # noqa: BLE001 - a failed heartbeat must not end the pulse task
                log.warning("heartbeat write failed: %s", _describe(e))

    async def idle(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=level, stream=sys.stdout,
        format="%(asctime)s %(levelname)-7s %(name)-9s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO line per request would double the log


async def connect_with_retry(url: str, total_s: float) -> psycopg.AsyncConnection | None:
    """The database may still be starting (compose, reboot): retry with backoff for up to `total_s`."""
    deadline, delay = time.monotonic() + total_s, 1.0
    while True:
        try:
            return await db.connect(url)
        except DB_ERRORS as e:
            if time.monotonic() + delay > deadline:
                log.error("database unreachable for %.0fs, giving up: %s", total_s, _describe(e))
                return None
            log.warning("database not reachable yet (%s); retrying in %.0fs", _describe(e), delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10.0)


async def amain() -> int:
    s = Settings()
    setup_logging(s.log_level)
    if not s.rotacerta_user.get_secret_value() or not s.rotacerta_password.get_secret_value():
        log.error("ROTACERTA_USER / ROTACERTA_PASSWORD are not set (see .env.example)")
        return 2
    conn = await connect_with_retry(s.database_url, s.db_connect_timeout_seconds)
    if conn is None:
        return 1
    await db.apply_schema(conn)
    if not await store.try_advisory_lock(conn):
        log.error("another collector holds the lock on this database; exiting")
        return 1
    client = PortalClient(
        s.rotacerta_base_url, s.rotacerta_user.get_secret_value(), s.rotacerta_password.get_secret_value(),
        max_rps=s.portal_max_rps, max_attempts=s.max_attempts, backoff_cap=s.backoff_cap_seconds,
        breaker_threshold=s.breaker_threshold, breaker_open_seconds=s.breaker_open_seconds,
    )
    collector = Collector(s, client, conn, holds_lock=True)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, collector.stop.set)
    log.info("collector start portal=%s max_rps=%.1f detail_concurrency=%d poll=%.0fs sweep=%.0fs "
             "backfill_per_cycle=%d deliveries_in_db=%d", s.rotacerta_base_url, s.portal_max_rps,
             s.detail_concurrency, s.poll_interval_seconds, s.sweep_interval_seconds, s.backfill_per_cycle,
             await store.count_deliveries(conn))
    try:
        await collector.run()
    finally:
        try:
            await collector.heartbeat()
        except Exception as e:  # noqa: BLE001 - the DB may be the reason we are stopping
            log.warning("final heartbeat failed: %s", _describe(e))
        log.info("collector stopped requests=%d upserted=%d", client.counters["requests"],
                 collector.engine.counters["upserted"])
        await client.aclose()
        if collector.conn is not None:
            await collector.conn.close()
    return collector.exit_code


def main() -> None:
    sys.exit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
