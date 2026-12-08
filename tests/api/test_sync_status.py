from datetime import datetime, timedelta, timezone

from app.api.queries import build_sync_status
from app.collector import store

NOW = datetime(2026, 12, 7, 18, 0, 0, tzinfo=timezone(timedelta(hours=-3)))


def _collector(state="ok", beat="2026-12-07T17:59:50-03:00", **extra):
    return {"state": state, "heartbeat_at": beat, "last_success_at": beat, "last_error": None,
            "counters": {"requests": 10}, "portal": {"liberado": True, "encerrado": False,
                                                    "fim_em": "2026-12-08T18:00:00-03:00"}, **extra}


def _status(states, n=3):
    return build_sync_status(states, n, poll_interval_s=30, sweep_interval_s=1800, now=NOW)


async def test_fresh_db_is_starting_with_nulls(client, conn):
    r = await client.get("/api/sync/status")
    b = r.json()
    assert r.status_code == 200
    assert b["state"] == "starting" and b["deliveries_in_db"] == 0
    assert b["heartbeat_at"] is None and b["watermark"] is None and b["last_sweep"] is None
    assert b["backfill"] == {"pending": 0, "done": 0}
    assert b["poll_interval_s"] == 30 and b["sweep_interval_s"] == 1800


async def test_sync_status_shape_and_stale_flag(client, conn):
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    await store.set_state(conn, "collector", _collector(beat=now, last_error={"at": now, "message": "boom"}))
    await store.set_state(conn, "watermark", {"updated_at": "2026-12-07T18:02:05-03:00"})
    await store.set_state(conn, "initial_load", {"started_at": "2026-12-07T17:20:00-03:00", "completed_at": None})
    await store.set_state(conn, "last_sweep", {
        "started_at": "2026-12-07T17:54:12-03:00", "finished_at": "2026-12-07T17:55:20-03:00", "ok": True,
        "portal_total": 2950, "db_total": 2950, "refetched": 0, "missing_flagged": 0})
    b = (await client.get("/api/sync/status")).json()
    assert b["state"] == "ok"
    assert b["watermark"] == "2026-12-07T18:02:05-03:00"
    assert b["initial_load"] == {"started_at": "2026-12-07T17:20:00-03:00", "completed_at": None}
    assert b["last_sweep"]["portal_total"] == 2950 and b["last_sweep"]["ok"] is True
    assert b["last_error"]["message"] == "boom"
    assert b["counters"] == {"requests": 10}
    assert b["portal"]["liberado"] is True and b["portal"]["fim_em"] == "2026-12-08T18:00:00-03:00"
    assert b["heartbeat_at"].endswith("-03:00")  # normalized to the portal offset

    # old heartbeat -> stale, whatever the collector said
    await store.set_state(conn, "collector", _collector(beat="2020-01-01T00:00:00-03:00"))
    assert (await client.get("/api/sync/status")).json()["state"] == "stale"


def test_state_logic():
    assert _status({})["state"] == "starting"
    assert _status({"collector": {"state": "starting", "heartbeat_at": None}})["state"] == "starting"
    for s in ("initial_load", "ok", "degraded", "waiting_environment", "auth_failed", "portal_closed"):
        assert _status({"collector": _collector(s)})["state"] == s
    # exactly 90 s old is still fresh; 91 s is stale and overrides portal_closed
    assert _status({"collector": _collector("ok", "2026-12-07T17:58:30-03:00")})["state"] == "ok"
    assert _status({"collector": _collector("portal_closed", "2026-12-07T17:58:29-03:00")})["state"] == "stale"
    # collector wrote its heartbeat in UTC: still compared correctly and shown at -03:00
    s = _status({"collector": _collector("ok", "2026-12-07T20:59:50+00:00")})
    assert s["state"] == "ok" and s["heartbeat_at"].isoformat() == "2026-12-07T17:59:50-03:00"
