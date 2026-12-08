"""All API SQL. Read-only, plain psycopg, parameterized. Nothing here touches the portal."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

from psycopg import AsyncConnection

# The portal's offset. Brazil has had no DST since 2019, so a fixed offset is exact for our data.
BRT = timezone(timedelta(hours=-3))

SUMMARY_COLS = """tracking_code, invoice_number, order_number, recipient_name, recipient_city, recipient_uf,
  origin_city, origin_uf, weight_kg, volumes, goods_value, freight_value, status, delivery_forecast,
  delivered_at, portal_created_at, portal_updated_at, last_synced_at, missing_since, history_complete"""

# Whitelist: the user-supplied sort token only ever selects one of these fixed fragments.
SORTS = {
    "-updated_at": "portal_updated_at DESC, tracking_code",
    "updated_at": "portal_updated_at ASC, tracking_code",
    "-created_at": "portal_created_at DESC NULLS LAST, tracking_code",
    "created_at": "portal_created_at ASC NULLS LAST, tracking_code",
}


def _like(q: str) -> str:
    """Substring pattern with LIKE wildcards in the user's text escaped."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def list_deliveries(
    conn: AsyncConnection, *, status: str | None, q: str | None, page: int, page_size: int,
    sort: str, include_missing: bool,
) -> dict[str, Any]:
    where, params = ["true"], {}
    if status:
        where.append("status = %(status)s")
        params["status"] = status
    if q:
        where.append("(tracking_code ILIKE %(q)s OR invoice_number ILIKE %(q)s OR recipient_name ILIKE %(q)s)")
        params["q"] = _like(q)
    if not include_missing:
        where.append("missing_since IS NULL")
    clause = " AND ".join(where)

    cur = await conn.execute(f"SELECT count(*) AS n FROM deliveries WHERE {clause}", params)
    total = (await cur.fetchone())["n"]
    cur = await conn.execute(
        f"SELECT {SUMMARY_COLS} FROM deliveries WHERE {clause} "
        f"ORDER BY {SORTS[sort]} LIMIT %(limit)s OFFSET %(offset)s",
        {**params, "limit": page_size, "offset": (page - 1) * page_size},
    )
    return {"items": await cur.fetchall(), "page": page, "page_size": page_size, "total": total,
            "total_pages": math.ceil(total / page_size)}


async def get_delivery(conn: AsyncConnection, code: str) -> dict[str, Any] | None:
    cur = await conn.execute(
        f"SELECT {SUMMARY_COLS}, first_seen_at, raw FROM deliveries WHERE tracking_code = %s", (code,))
    row = await cur.fetchone()
    if row is None:
        return None
    cur = await conn.execute(
        "SELECT seq, occurred_at, type, description, location FROM occurrences "
        "WHERE tracking_code = %s ORDER BY seq", (code,))
    row["occurrences"] = await cur.fetchall()
    return row


async def list_statuses(conn: AsyncConnection) -> dict[str, Any]:
    cur = await conn.execute(
        "SELECT status, count(*)::int AS count FROM deliveries GROUP BY status ORDER BY count DESC, status")
    items = await cur.fetchall()
    return {"items": items, "total": sum(i["count"] for i in items)}


async def count_deliveries(conn: AsyncConnection) -> int:
    cur = await conn.execute("SELECT count(*) AS n FROM deliveries")
    return (await cur.fetchone())["n"]


async def backfill_counts(conn: AsyncConnection) -> dict[str, int]:
    """Rows whose occurrence history is still being fetched (pending) vs complete (done)."""
    cur = await conn.execute(
        "SELECT count(*) FILTER (WHERE NOT history_complete) AS pending, "
        "count(*) FILTER (WHERE history_complete) AS done FROM deliveries")
    return dict(await cur.fetchone())


async def sync_states(conn: AsyncConnection) -> dict[str, dict]:
    cur = await conn.execute("SELECT key, value FROM sync_state")
    return {r["key"]: r["value"] for r in await cur.fetchall()}


def parse_ts(v: Any) -> datetime | None:
    """sync_state keeps timestamps as ISO strings written by the collector; None if absent or unreadable."""
    if not isinstance(v, str):
        return None
    try:
        return datetime.fromisoformat(v).astimezone(BRT)
    except ValueError:
        return None


def build_sync_status(states: dict[str, dict], deliveries_in_db: int, *, poll_interval_s: float,
                      sweep_interval_s: float, now: datetime | None = None,
                      backfill: dict[str, int] | None = None) -> dict[str, Any]:
    """Shape sync_state into the contract. `stale` (heartbeat older than 3 polls) overrides the collector's state."""
    now = now or datetime.now(timezone.utc)
    col = states.get("collector") or {}
    heartbeat = parse_ts(col.get("heartbeat_at"))
    state = col.get("state") or "starting"
    if heartbeat is None:
        state = "starting"
    elif (now - heartbeat).total_seconds() > 3 * poll_interval_s:
        state = "stale"

    def block(d: dict | None, ts_keys: tuple[str, ...]) -> dict | None:
        if not d:
            return None
        return {k: (parse_ts(v) if k in ts_keys else v) for k, v in d.items()}

    return {
        "state": state,
        "heartbeat_at": heartbeat,
        "last_success_at": parse_ts(col.get("last_success_at")),
        "last_error": block(col.get("last_error"), ("at",)),
        "watermark": parse_ts((states.get("watermark") or {}).get("updated_at")),
        "initial_load": block(states.get("initial_load"), ("started_at", "completed_at")),
        "last_sweep": block(states.get("last_sweep"), ("started_at", "finished_at")),
        "deliveries_in_db": deliveries_in_db,
        "backfill": backfill or {"pending": 0, "done": deliveries_in_db},
        "counters": col.get("counters") or None,
        "portal": block(col.get("portal"), ("fim_em",)),
        "poll_interval_s": poll_interval_s,
        "sweep_interval_s": sweep_interval_s,
    }
