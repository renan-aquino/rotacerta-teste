"""SyncEngine: the incremental loop (which is also the initial load), the history backfill and the sweep.

In short:
- incremental: keyset paging on `atualizado_desde=cursor&ordenar=atualizado_em`; one transaction per write;
  watermark committed after each page, never before its deliveries are written. Two modes, chosen from the
  first page's `total` (how many items are at or after the cursor):
    live      (<= fill_threshold): fetch the detail of every new/changed delivery and write it with its full
              history (`history_complete = true`). This is the steady state.
    fill      (> fill_threshold: empty DB or a long time offline): write the rows straight from the list
              items (every typed column, `history_complete = false`); no detail calls. ~60 list requests
              fill ~3,000 deliveries.
- backfill: after a poll that reached the end of the feed, fetch at most N details for rows with
  `history_complete = false`, newest `atualizado_em` first. Bounded per cycle, so it never starves the poll.
- sweep: page the whole list by `criado_em` ascending, re-fetch anything that drifted, flag (never delete)
  codes the portal no longer lists. Never touches the watermark.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import psycopg

from app.collector import parse, store
from app.collector.client import NotFound, PortalClient

log = logging.getLogger("sync")


def _as_int(v, default: int) -> int:
    """Envelope numbers (`por_pagina`, `total`...) read defensively: a malformed value must not crash a cycle."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class SyncEngine:
    def __init__(
        self,
        client: PortalClient,
        conn: psycopg.AsyncConnection,
        *,
        page_size: int = 50,
        overlap_seconds: int = 300,
        detail_concurrency: int = 3,
        fill_threshold: int = 100,
        on_page: Callable[[], Awaitable[None]] | None = None,
        should_stop: Callable[[], bool] = lambda: False,
    ) -> None:
        self.client, self.conn = client, conn
        self.page_size = page_size
        self.overlap = timedelta(seconds=overlap_seconds)
        self.fill_threshold = fill_threshold
        self._sem = asyncio.Semaphore(detail_concurrency)
        self.db_lock = asyncio.Lock()  # one connection: writes are serialized
        self._on_page = on_page
        self._should_stop = should_stop
        self.counters = {"upserted": 0, "details": 0, "filled": 0, "backfilled": 0, "skipped_invalid": 0}
        self._invalid_details: set[str] = set()  # the backfill skips these until the next restart

    # ---- incremental (= initial load) ------------------------------------------------------
    async def run_incremental(self) -> dict:
        initial = await store.get_state(self.conn, "initial_load")
        if initial is None:
            initial = {"started_at": _now_iso(), "completed_at": None}
            await store.set_state(self.conn, "initial_load", initial)
            log.info("initial_load start (empty watermark: reading the whole feed oldest-first)")
        loading = initial.get("completed_at") is None

        wm = await store.get_state(self.conn, "watermark")
        watermark = parse.parse_ts(wm.get("updated_at")) if wm else None
        cursor = watermark - self.overlap if watermark else None
        page, pages, items_seen, details_before = 1, 0, 0, self.counters["details"]
        filled_before = self.counters["filled"]
        started, req_before = time.monotonic(), self.client.counters["requests"]
        end_reached = False
        mode = None  # "live" | "fill", decided on the first page

        while not self._should_stop():
            params = {"ordenar": "atualizado_em", "por_pagina": self.page_size, "pagina": page}
            if cursor is not None:
                params["atualizado_desde"] = cursor.isoformat(timespec="seconds")
            data = await self.client.list_deliveries(params)
            items = data.get("itens") or []
            pages += 1
            items_seen += len(items)
            if mode is None:
                behind = _as_int(data.get("total"), 0)
                mode = "fill" if behind > self.fill_threshold else "live"
                if mode == "fill":
                    log.info("fill mode: %d items at or after the cursor (> %d): rows come from the list now, "
                             "histories from the backfill", behind, self.fill_threshold)

            versions = self._versions(items)
            need = await self._changed(versions)
            if mode == "fill":
                await self._write_from_list(need)
            else:
                await self._fetch_and_write(need)  # raises if any detail failed -> watermark stays

            page_max = max((v[1] for v in versions.values()), default=None)
            if page_max is not None and (watermark is None or page_max > watermark):
                watermark = page_max
                raw_max = next(i["atualizado_em"] for i in items
                               if isinstance(i, dict) and parse.parse_ts(i.get("atualizado_em")) == page_max)
                await store.set_state(self.conn, "watermark", {"updated_at": raw_max})
            elapsed = max(time.monotonic() - started, 1e-6)
            reqs = self.client.counters["requests"] - req_before
            log.info("page n=%d mode=%s items=%d %s=%d cursor=%s watermark=%s total=%s requests=%d rps=%.2f",
                     pages, mode, len(items), "from_list" if mode == "fill" else "need_detail", len(need),
                     params.get("atualizado_desde", "-"), watermark.isoformat() if watermark else "-",
                     data.get("total"), reqs, reqs / elapsed)
            if self._on_page:
                await self._on_page()

            if len(items) < _as_int(data.get("por_pagina"), self.page_size):
                end_reached = True
                break
            if page_max is not None and (cursor is None or page_max > cursor):
                cursor, page = page_max, 1  # keyset step
            else:
                page += 1  # the whole page shares one timestamp: walk the tie group

        completed_now = False
        if end_reached and loading:
            initial["completed_at"] = _now_iso()
            initial["mode"] = mode
            await store.set_state(self.conn, "initial_load", initial)
            completed_now = True
            log.info("initial_load done mode=%s deliveries=%d requests_total=%d",
                     mode, await store.count_deliveries(self.conn), self.client.counters["requests"])
        details = self.counters["details"] - details_before
        log.info("cycle done mode=%s pages=%d items=%d details=%d from_list=%d end_reached=%s requests=%d "
                 "seconds=%.1f", mode, pages, items_seen, details, self.counters["filled"] - filled_before,
                 end_reached, self.client.counters["requests"] - req_before, time.monotonic() - started)
        return {"end_reached": end_reached, "initial_load_completed": completed_now,
                "pages": pages, "details": details, "mode": mode}

    # ---- history backfill -----------------------------------------------------------------
    async def run_backfill(self, limit: int) -> dict:
        """Fetch the detail of at most `limit` rows still marked `history_complete = false`, newest first."""
        if limit <= 0 or self._should_stop():
            return {"fetched": 0}
        rows = await store.incomplete_codes(self.conn, limit, exclude=self._invalid_details)
        if not rows:
            return {"fetched": 0}
        before, req_before = self.counters["backfilled"], self.client.counters["requests"]
        try:
            await self._fetch_and_write([(r["tracking_code"], r["portal_updated_at"], r["raw"]) for r in rows],
                                        backfill=True)
        finally:
            counts = await store.backfill_counts(self.conn)
            log.info("backfill details=%d written=%d pending=%d done=%d requests=%d", len(rows),
                     self.counters["backfilled"] - before, counts["pending"], counts["done"],
                     self.client.counters["requests"] - req_before)
            if counts["pending"] == 0:
                log.info("backfill complete: every delivery has its full occurrence history")
        return {"fetched": len(rows), "pending": counts["pending"]}

    # ---- reconciliation sweep --------------------------------------------------------------
    async def run_sweep(self) -> dict:
        result = {"started_at": _now_iso(), "finished_at": None, "ok": False, "portal_total": None,
                  "db_total": None, "refetched": 0, "missing_flagged": 0}
        log.info("sweep start")
        seen: set[str] = set()
        page = 1
        try:
            while not self._should_stop():
                data = await self.client.list_deliveries(
                    {"ordenar": "criado_em", "por_pagina": self.page_size, "pagina": page})
                items = data.get("itens") or []
                result["portal_total"] = data.get("total")
                versions = self._versions(items)
                seen.update(versions)
                # an item skipped as invalid is still listed by the portal: never flag it missing
                seen.update(i["codigo_rastreio"] for i in items
                            if isinstance(i, dict) and isinstance(i.get("codigo_rastreio"), str))
                stored = await store.stored_versions(self.conn, versions)
                need = [i for i in versions.values() if self._drifted(i, stored.get(i[0]))]
                await self._fetch_and_write(need)
                result["refetched"] += len(need)
                if need:
                    log.info("sweep page=%d refetched=%d", page, len(need))
                if self._on_page:
                    await self._on_page()
                if len(items) < _as_int(data.get("por_pagina"), self.page_size) or page >= _as_int(
                        data.get("total_paginas"), 0):
                    break
                page += 1
            else:  # stop requested: leave quietly (finally records ok=False); nothing is flagged on a partial listing
                log.info("sweep interrupted by stop request")
                return result
            result["missing_flagged"] = await store.flag_missing_except(self.conn, seen)
            result["ok"] = True
        finally:
            result["finished_at"] = _now_iso()
            result["db_total"] = await store.count_deliveries(self.conn)
            await store.set_state(self.conn, "last_sweep", result)
            log.info("sweep %s portal_total=%s db_total=%s refetched=%d missing_flagged=%d",
                     "done" if result["ok"] else "aborted", result["portal_total"], result["db_total"],
                     result["refetched"], result["missing_flagged"])
        return result

    # ---- shared helpers -----------------------------------------------------------------------
    def _versions(self, items: list) -> dict[str, tuple[str, datetime, dict]]:
        """{code: (code, atualizado_em, list item)}; unreadable items are logged and skipped."""
        out = {}
        for item in items:
            try:
                code, updated = parse.item_version(item)
            except (parse.InvalidPayload, AttributeError) as e:
                self.counters["skipped_invalid"] += 1
                log.warning("skip invalid list item: %s", e)
                continue
            out[code] = (code, updated, item)
        return out

    async def _changed(self, versions: dict) -> list[tuple[str, datetime, dict]]:
        stored = await store.stored_versions(self.conn, versions)
        return [v for code, v in versions.items()
                if code not in stored or stored[code]["portal_updated_at"] != v[1]]

    @staticmethod
    def _drifted(v: tuple[str, datetime, dict], stored: dict | None) -> bool:
        if stored is None or stored["portal_updated_at"] != v[1]:
            return True
        raw = {k: x for k, x in stored["raw"].items() if k != "ocorrencias"}
        return raw != v[2]  # catches edits that did not bump atualizado_em

    async def _write_from_list(self, need: list[tuple[str, datetime, dict]]) -> None:
        """Fill mode: write the page's new/changed rows from their list items (one transaction, no requests)."""
        rows = []
        for code, _, item in need:
            try:
                rows.append(parse.parse_list_item(item))
            except parse.InvalidPayload as e:
                self.counters["skipped_invalid"] += 1
                log.warning("skip invalid list item code=%s: %s", code, e)
        async with self.db_lock:
            self.counters["filled"] += await store.write_from_list(self.conn, rows)

    async def _fetch_and_write(self, need: list[tuple[str, datetime, dict]], backfill: bool = False) -> None:
        """Fetch details (bounded concurrency, shared throttle) and write each one as it arrives.

        Every task runs to the end so successful deliveries are kept; then the first error is raised.
        """
        results = await asyncio.gather(*(self._one(code, item, backfill) for code, _, item in need),
                                       return_exceptions=True)
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors:
            log.error("page incomplete: %d of %d details failed; watermark not advanced; first=%s",
                      len(errors), len(need), errors[0])
            raise errors[0]

    async def _one(self, code: str, item: dict, backfill: bool = False) -> None:
        async with self._sem:
            try:
                detail = await self.client.get_delivery(code)
            except NotFound:
                log.warning("detail 404 code=%s (vanished from portal): flagging missing_since", code)
                async with self.db_lock:
                    await store.flag_missing(self.conn, [code])
                return
        self.counters["details"] += 1
        try:
            row, occurrences = parse.parse_detail(detail)
        except parse.InvalidPayload as e:
            self.counters["skipped_invalid"] += 1
            self._invalid_details.add(code)
            log.warning("skip invalid detail code=%s: %s", code, e)
            return
        if row["portal_updated_at"] == parse.parse_ts(item.get("atualizado_em")):
            stripped = {k: v for k, v in detail.items() if k != "ocorrencias"}
            if stripped != item:  # list and detail should agree; the sweep's drift check relies on it
                diff = sorted(k for k in stripped.keys() | item.keys() if stripped.get(k) != item.get(k))
                log.warning("list_detail_mismatch code=%s keys=%s", code, ",".join(diff))
        async with self.db_lock:
            applied = await store.write_delivery(self.conn, row, occurrences)
        if applied:
            self.counters["upserted"] += 1
            self.counters["backfilled"] += backfill
            log.log(logging.DEBUG if backfill else logging.INFO, "upserted code=%s status=%s occurrences=%d%s",
                    code, row["status"], len(occurrences), " (backfill)" if backfill else "")
        else:
            log.info("skipped older payload code=%s (no-regress guard)", code)
