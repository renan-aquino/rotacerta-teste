"""Process-level helpers for the system scenarios: fake portal, collector, API and parity tool as real processes.

Everything runs against a SEPARATE embedded PostgreSQL (`.pgdata-qa/`), never the real `.pgdata/`, and against the
fake portal, never the real portal. Logs go to `.run/qa/logs/`.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
LOGS = ROOT / ".run" / "qa" / "logs"
CWD = ROOT / ".run" / "qa" / "cwd"  # empty dir: the collector must not pick up the real .env
FAKE_PASSWORD = "secret"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(fn, timeout: float, interval: float = 0.2, what: str = "condition"):
    end = time.monotonic() + timeout
    while True:
        value = fn()
        if value:
            return value
        if time.monotonic() > end:
            raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}")
        time.sleep(interval)


def _spawn(cmd: list[str], env: dict, logname: str, cwd: Path = CWD) -> tuple[subprocess.Popen, Path]:
    LOGS.mkdir(parents=True, exist_ok=True)
    CWD.mkdir(parents=True, exist_ok=True)
    path = LOGS / logname
    f = open(path, "ab")  # noqa: SIM115 - handed to the child
    f.write(f"\n===== start {time.strftime('%H:%M:%S')} =====\n".encode())
    f.flush()
    proc = subprocess.Popen(cmd, env={**os.environ, **env}, stdout=f, stderr=subprocess.STDOUT, cwd=cwd)
    return proc, path


class Fake:
    """The fake portal as a subprocess, restartable on the same port."""

    def __init__(self, name: str, **env: str) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.name, self.env = name, {k: str(v) for k, v in env.items()}
        self.proc: subprocess.Popen | None = None

    def start(self) -> Fake:
        self.proc, _ = _spawn([sys.executable, "-m", "tests.fake_portal.server", "--port", str(self.port)],
                              {**self.env, "PYTHONPATH": str(ROOT), "FAKE_PASSWORD": FAKE_PASSWORD},
                              f"{self.name}-fake.log", cwd=ROOT)
        wait_until(self._up, 20, what="fake portal up")
        return self

    def _up(self) -> bool:
        try:
            return httpx.get(f"{self.url}/_admin/state", timeout=1).status_code == 200
        except httpx.HTTPError:
            return False

    def kill(self) -> None:
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    def admin(self, path: str, body: dict | None = None) -> dict:
        r = httpx.post(f"{self.url}/_admin/{path}", json=body or {}, timeout=10)
        r.raise_for_status()
        return r.json()

    def state(self) -> dict:
        return httpx.get(f"{self.url}/_admin/state", timeout=10).json()

    def detail_requests(self) -> int:
        return self.state()["stats"]["by_path"].get("GET /v2/entregas/{code}", 0)


class Collector:
    def __init__(self, name: str, db_url: str, fake: Fake, **env: str) -> None:
        self.name = name
        self.env = {
            "DATABASE_URL": db_url, "ROTACERTA_BASE_URL": fake.url, "ROTACERTA_USER": "qa",
            "ROTACERTA_PASSWORD": FAKE_PASSWORD, "PORTAL_MAX_RPS": "50", "POLL_INTERVAL_SECONDS": "1.5",
            "SWEEP_INTERVAL_SECONDS": "3600", "BACKOFF_CAP_SECONDS": "2", "BREAKER_THRESHOLD": "4",
            "BREAKER_OPEN_SECONDS": "3", "BACKFILL_PER_CYCLE": "40", "PYTHONPATH": str(ROOT / "backend"),
        } | {k: str(v) for k, v in env.items()}
        self.proc: subprocess.Popen | None = None
        self.log = LOGS / f"{name}-collector.log"

    def start(self) -> Collector:
        self.proc, self.log = _spawn([sys.executable, "-m", "app.collector.main"], self.env,
                                     f"{self.name}-collector.log")
        return self

    def kill9(self) -> None:
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait()

    def term(self, timeout: float = 40) -> int:
        self.proc.send_signal(signal.SIGTERM)
        return self.proc.wait(timeout)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def text(self, since: int = 0) -> str:
        return self.log.read_bytes()[since:].decode(errors="replace")

    def size(self) -> int:
        return self.log.stat().st_size

    def wait_log(self, pattern: str, timeout: float = 60, since: int = 0) -> re.Match:
        return wait_until(lambda: re.search(pattern, self.text(since)), timeout, what=f"log /{pattern}/")


class Api:
    def __init__(self, name: str, db_url: str, **env: str) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc, _ = _spawn(
            [sys.executable, "-m", "uvicorn", "app.api.main:app", "--port", str(self.port), "--log-level", "warning"],
            {"DATABASE_URL": db_url, "PYTHONPATH": str(ROOT / "backend"), "POLL_INTERVAL_SECONDS": "1.5", **env},
            f"{name}-api.log")
        wait_until(lambda: self.get("/healthz", quiet=True) is not None, 20, what="api up")

    def get(self, path: str, quiet: bool = False):
        try:
            return httpx.get(self.url + path, timeout=5).json()
        except (httpx.HTTPError, ValueError):
            if quiet:
                return None
            raise

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(10)


class DB:
    def __init__(self, url: str) -> None:
        self.url = url
        self.conn = psycopg.connect(url, autocommit=True, row_factory=dict_row)

    def one(self, sql: str, *args):
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql: str, *args):
        return self.conn.execute(sql, args).fetchall()

    def count(self) -> int:
        try:
            return self.one("SELECT count(*) AS n FROM deliveries")["n"]
        except psycopg.errors.UndefinedTable:
            return 0

    def state(self, key: str) -> dict | None:
        try:
            row = self.one("SELECT value FROM sync_state WHERE key = %s", key)
        except psycopg.errors.UndefinedTable:  # the collector has not applied the migration yet
            return None
        return row["value"] if row else None

    def loaded(self) -> bool:
        s = self.state("initial_load")
        return bool(s and s.get("completed_at"))

    def pending_history(self) -> int | None:
        """Rows filled from the list whose occurrence history the backfill has not fetched yet."""
        try:
            return self.one("SELECT count(*) AS n FROM deliveries WHERE NOT history_complete")["n"]
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
            return None

    def complete(self) -> bool:
        """Initial load done and every history backfilled: the mirror is a full copy."""
        return self.loaded() and self.pending_history() == 0

    def delivery(self, code: str) -> dict | None:
        return self.one("SELECT * FROM deliveries WHERE tracking_code = %s", code)

    def occurrences(self, code: str) -> int:
        return self.one("SELECT count(*) AS n FROM occurrences WHERE tracking_code = %s", code)["n"]


def parity(db_url: str, fake: Fake, out: Path, sample: int = 0, recheck: float = 3.0) -> tuple[int, dict]:
    """Run tools/parity_check.py as a subprocess against the fake. Returns (exit code, report)."""
    env = {**os.environ, "DATABASE_URL": db_url, "ROTACERTA_BASE_URL": fake.url, "ROTACERTA_USER": "qa",
           "ROTACERTA_PASSWORD": FAKE_PASSWORD, "PYTHONPATH": str(ROOT / "backend")}
    cmd = [sys.executable, str(ROOT / "tools" / "parity_check.py"), "--max-rps", "50", "--recheck-seconds",
           str(recheck), "--out", str(out)]
    if sample:
        cmd += ["--sample", str(sample)]
    r = subprocess.run(cmd, env=env, cwd=CWD, capture_output=True, text=True, timeout=300)
    return r.returncode, json.loads(out.read_text()) if out.exists() else {"stdout": r.stdout, "stderr": r.stderr}
