"""All collector SQL: delivery upsert with no-regress guard, occurrence replace-set, sync_state.

The statements that matter for correctness:
- the detail upsert only applies when the incoming `atualizado_em` is >= the stored one; it sets
  `history_complete = true`;
- occurrences are replaced as a full set, in the same transaction, only if the upsert applied;
- the list upsert (fill / catch-up) applies only when the incoming `atualizado_em` is strictly newer,
  writes the typed columns, never touches occurrences, and sets `history_complete = false` so the
  backfill fetches the detail later.
"""

from __future__ import annotations

from collections.abc import Iterable

import psycopg
from psycopg.types.json import Jsonb

DELIVERY_COLUMNS = [
    "tracking_code", "invoice_number", "order_number", "recipient_name", "recipient_city", "recipient_uf",
    "origin_city", "origin_uf", "weight_kg", "volumes", "goods_value", "freight_value", "status",
    "delivery_forecast", "delivered_at", "portal_created_at", "portal_updated_at", "raw",
]
_cols = ", ".join(DELIVERY_COLUMNS)
_vals = ", ".join(f"%({c})s" for c in DELIVERY_COLUMNS)
_sets = ", ".join(f"{c} = excluded.{c}" for c in DELIVERY_COLUMNS[1:])

UPSERT_DELIVERY = f"""
INSERT INTO deliveries ({_cols}) VALUES ({_vals})
ON CONFLICT (tracking_code) DO UPDATE SET {_sets}, history_complete = true, last_synced_at = now(),
  missing_since = NULL
WHERE excluded.portal_updated_at >= deliveries.portal_updated_at
RETURNING tracking_code
"""

# `>` (not `>=`): a list item with the same stamp as the stored row carries nothing new, and must not
# mark a complete history as incomplete.
UPSERT_FROM_LIST = f"""
INSERT INTO deliveries ({_cols}, history_complete) VALUES ({_vals}, false)
ON CONFLICT (tracking_code) DO UPDATE SET {_sets}, history_complete = false, last_synced_at = now(),
  missing_since = NULL
WHERE excluded.portal_updated_at > deliveries.portal_updated_at
RETURNING tracking_code
"""

INSERT_OCCURRENCE = """
INSERT INTO occurrences (tracking_code, seq, occurred_at, type, description, location, raw)
VALUES (%(tracking_code)s, %(seq)s, %(occurred_at)s, %(type)s, %(description)s, %(location)s, %(raw)s)
"""


async def write_delivery(conn: psycopg.AsyncConnection, row: dict, occurrences: list[dict]) -> bool:
    """Upsert one delivery and replace its occurrences atomically.

    Returns False when the no-regress guard rejected the payload (stored version is newer).
    """
    params = {**row, "raw": Jsonb(row["raw"])}
    code = row["tracking_code"]
    async with conn.transaction():
        cur = await conn.execute(UPSERT_DELIVERY, params)
        if await cur.fetchone() is None:
            return False
        await conn.execute("DELETE FROM occurrences WHERE tracking_code = %s", (code,))
        if occurrences:
            async with conn.cursor() as c:
                await c.executemany(
                    INSERT_OCCURRENCE, [{**o, "tracking_code": code, "raw": Jsonb(o["raw"])} for o in occurrences]
                )
    return True


async def write_from_list(conn: psycopg.AsyncConnection, rows: list[dict]) -> int:
    """Fill / catch-up: upsert a page of list items in one transaction. Returns rows written.

    Occurrences are left alone: a new row has none yet, an updated row keeps its (now partial) history
    until the backfill replaces it with the detail's full set.
    """
    written = 0
    async with conn.transaction():
        for row in rows:
            cur = await conn.execute(UPSERT_FROM_LIST, {**row, "raw": Jsonb(row["raw"])})
            written += await cur.fetchone() is not None
    return written


async def incomplete_codes(conn: psycopg.AsyncConnection, limit: int, exclude: Iterable[str] = ()) -> list[dict]:
    """Backfill queue: rows whose history is not loaded yet, newest `atualizado_em` first."""
    cur = await conn.execute(
        "SELECT tracking_code, portal_updated_at, raw FROM deliveries "
        "WHERE NOT history_complete AND missing_since IS NULL AND NOT (tracking_code = ANY(%s)) "
        "ORDER BY portal_updated_at DESC, tracking_code LIMIT %s",
        (list(exclude), limit),
    )
    return await cur.fetchall()


async def backfill_counts(conn: psycopg.AsyncConnection) -> dict[str, int]:
    cur = await conn.execute(
        "SELECT count(*) FILTER (WHERE NOT history_complete) AS pending, "
        "count(*) FILTER (WHERE history_complete) AS done FROM deliveries")
    return dict(await cur.fetchone())


async def stored_versions(conn: psycopg.AsyncConnection, codes: Iterable[str]) -> dict[str, dict]:
    """{code: {"portal_updated_at", "raw"}} for the codes that exist in the DB."""
    cur = await conn.execute(
        "SELECT tracking_code, portal_updated_at, raw FROM deliveries WHERE tracking_code = ANY(%s)",
        (list(codes),),
    )
    return {r["tracking_code"]: r for r in await cur.fetchall()}


async def flag_missing(conn: psycopg.AsyncConnection, codes: Iterable[str]) -> int:
    """Mark codes as absent from the portal (never deletes). Returns rows newly flagged."""
    cur = await conn.execute(
        "UPDATE deliveries SET missing_since = now() WHERE tracking_code = ANY(%s) AND missing_since IS NULL",
        (list(codes),),
    )
    return cur.rowcount


async def flag_missing_except(conn: psycopg.AsyncConnection, seen: Iterable[str]) -> int:
    """Sweep: flag every stored delivery the full portal listing did not contain."""
    cur = await conn.execute(
        "UPDATE deliveries SET missing_since = now() "
        "WHERE missing_since IS NULL AND NOT (tracking_code = ANY(%s))",
        (list(seen),),
    )
    return cur.rowcount


async def count_deliveries(conn: psycopg.AsyncConnection) -> int:
    cur = await conn.execute("SELECT count(*) AS n FROM deliveries")
    return (await cur.fetchone())["n"]


async def get_state(conn: psycopg.AsyncConnection, key: str) -> dict | None:
    cur = await conn.execute("SELECT value FROM sync_state WHERE key = %s", (key,))
    row = await cur.fetchone()
    return row["value"] if row else None


async def set_state(conn: psycopg.AsyncConnection, key: str, value: dict) -> None:
    await conn.execute(
        "INSERT INTO sync_state (key, value, updated_at) VALUES (%s, %s, now()) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = now()",
        (key, Jsonb(value)),
    )


async def try_advisory_lock(conn: psycopg.AsyncConnection) -> bool:
    """Session-level lock so only one collector runs against this database."""
    cur = await conn.execute("SELECT pg_try_advisory_lock(hashtext('rotacerta-collector')) AS ok")
    return (await cur.fetchone())["ok"]
