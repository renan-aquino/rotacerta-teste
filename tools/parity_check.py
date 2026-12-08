"""Parity check: portal vs local DB.

    PYTHONPATH=backend .venv/bin/python tools/parity_check.py                  # --list-only (default)
    PYTHONPATH=backend .venv/bin/python tools/parity_check.py --sample 20      # + 20 details, occurrences too

Settings (portal URL, credentials, DATABASE_URL) come from the environment / .env, like the collector.
It reuses app.collector.PortalClient, so session renewal, 429/5xx handling and the throttle are the same.
Default rate is 0.5 req/s (the real portal allows 40 req/min per account, shared with the collector).

--list-only : pages the whole list (about total/50 requests); compares count per status, missing/extra codes and
              every typed column of every delivery against the list item (+ `raw` and the last occurrence).
--sample N  : also fetches N details (seeded random) and compares every field and the whole occurrence list
              (count, order, content).
In flight : a diff on a delivery whose portal `atualizado_em` is newer than the DB's `last_synced_at` (or a code
            the DB has never seen that is newer than the DB's last sync) may just be a change the collector has
            not picked up yet. Those are re-checked once after --recheck-seconds; only what still differs counts.
History not loaded yet: rows with `history_complete = false` were filled from the list and wait for the
            backfill. Their typed fields and `raw` are still compared; their occurrences are not (counted in
            `history_incomplete`). Run it after `/api/sync/status` shows `backfill.pending = 0` for full parity.
Exit code: 0 = parity, 1 = diffs, 2 = could not run. JSON report -> parity-reports/ (names reduced to initials).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import re
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

# backend/ must be on sys.path first, so these imports cannot sit at the top
import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

from app.collector.client import NotFound, PortalClient, PortalError  # noqa: E402
from app.config import Settings  # noqa: E402

log = logging.getLogger("parity")

# portal path -> (db column, kind)
FIELDS: list[tuple[str, str, str]] = [
    ("codigo_rastreio", "tracking_code", "text"), ("nota_fiscal", "invoice_number", "text"),
    ("pedido_cliente", "order_number", "text"), ("destinatario.nome", "recipient_name", "text"),
    ("destinatario.cidade", "recipient_city", "text"), ("destinatario.uf", "recipient_uf", "text"),
    ("origem.cidade", "origin_city", "text"), ("origem.uf", "origin_uf", "text"),
    ("peso_kg", "weight_kg", "num"), ("volumes", "volumes", "int"), ("valor_mercadoria", "goods_value", "num"),
    ("valor_frete", "freight_value", "num"), ("status", "status", "text"),
    ("previsao_entrega", "delivery_forecast", "date"), ("entregue_em", "delivered_at", "ts"),
    ("criado_em", "portal_created_at", "ts"), ("atualizado_em", "portal_updated_at", "ts"),
]
OCC_FIELDS = [("tipo", "type", "text"), ("descricao", "description", "text"), ("local", "location", "text"),
              ("ocorrido_em", "occurred_at", "ts")]
NAME_FIELDS = {"destinatario.nome", "recipient_name"}


def initials(name: object) -> object:
    """'Loja Santos Ltda.' -> 'L. S. L.' (reports must not carry names)."""
    if not isinstance(name, str):
        return name
    return " ".join(w[0].upper() + "." for w in re.split(r"\s+", name.strip()) if w)


def dig(item: dict, path: str):
    for part in path.split("."):
        item = item.get(part) if isinstance(item, dict) else None
    return item


def norm(value, kind: str):
    """Portal value or DB value -> comparable. None stays None."""
    if value is None:
        return None
    if kind == "text":
        return str(value)
    if kind == "num":
        return Decimal(str(value)).normalize()
    if kind == "int":
        return int(value)
    if kind == "date":
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        return date.fromisoformat(str(value)[:10])
    if kind == "ts":
        return value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))  # noqa: FURB162 (py3.10 rejects "Z")
    raise ValueError(kind)


def show(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value) if isinstance(value, Decimal) else value


def compare_fields(code: str, portal: dict, row: dict) -> list[dict]:
    diffs = []
    for path, col, kind in FIELDS:
        try:
            a, b = norm(dig(portal, path), kind), norm(row[col], kind)
        except (ValueError, ArithmeticError) as e:
            diffs.append({"code": code, "field": path, "portal": "unparseable", "db": str(e)[:60]})
            continue
        if a != b:
            pv, dv = show(dig(portal, path)), show(row[col])
            if path in NAME_FIELDS:
                pv, dv = initials(pv), initials(dv)
            diffs.append({"code": code, "field": path, "portal": pv, "db": dv})
    stored_raw = {k: v for k, v in (row["raw"] or {}).items() if k != "ocorrencias"}
    portal_raw = {k: v for k, v in portal.items() if k != "ocorrencias"}
    if stored_raw != portal_raw:
        keys = sorted(k for k in stored_raw.keys() | portal_raw.keys() if stored_raw.get(k) != portal_raw.get(k))
        diffs.append({"code": code, "field": "raw", "portal": "keys differ: " + ",".join(keys), "db": ""})
    return diffs


def compare_occurrences(code: str, portal_occs: list[dict], db_occs: list[dict]) -> list[dict]:
    diffs = []
    if len(portal_occs) != len(db_occs):
        diffs.append({"code": code, "field": "ocorrencias.count", "portal": len(portal_occs), "db": len(db_occs)})
    for i, (p, d) in enumerate(zip(portal_occs, db_occs)):
        for path, col, kind in OCC_FIELDS:
            if norm(p.get(path), kind) != norm(d[col], kind):
                diffs.append({"code": code, "field": f"ocorrencias[{i}].{path}", "portal": show(p.get(path)),
                              "db": show(d[col])})
    return diffs


def compare_last_occurrence(code: str, item: dict, db_occs: list[dict]) -> list[dict]:
    last, db_last = item.get("ultima_ocorrencia"), db_occs[-1] if db_occs else None
    if last is None or db_last is None:
        return [] if last is None and db_last is None else [
            {"code": code, "field": "ultima_ocorrencia", "portal": "present" if last else "none",
             "db": "present" if db_last else "none"}]
    return [{"code": code, "field": f"ultima_ocorrencia.{path}", "portal": show(last.get(path)),
             "db": show(db_last[col])}
            for path, col, kind in OCC_FIELDS if norm(last.get(path), kind) != norm(db_last[col], kind)]


class Checker:
    def __init__(self, settings: Settings, max_rps: float) -> None:
        self.s = settings
        self.client = PortalClient(
            settings.rotacerta_base_url, settings.rotacerta_user.get_secret_value(),
            settings.rotacerta_password.get_secret_value(), max_rps=max_rps, max_attempts=settings.max_attempts,
            backoff_cap=settings.backoff_cap_seconds, breaker_threshold=settings.breaker_threshold,
            breaker_open_seconds=settings.breaker_open_seconds)
        self.db = psycopg.connect(settings.database_url, row_factory=dict_row, autocommit=True,
                                  options="-c default_transaction_read_only=on")  # this tool never writes

    # ---- readers ----------------------------------------------------------------------------
    async def read_portal_list(self) -> tuple[dict[str, dict], int, int]:
        """{code: list item}, portal-reported total, pages. Ascending `criado_em`: new deliveries land at the end."""
        items: dict[str, dict] = {}
        page, total, pages_total = 1, 0, 1
        while page <= pages_total:
            data = await self.client.list_deliveries({"ordenar": "criado_em", "por_pagina": 50, "pagina": page})
            total, pages_total = int(data.get("total") or 0), int(data.get("total_paginas") or 0)
            for it in data.get("itens") or []:
                items[it["codigo_rastreio"]] = it
            log.info("portal list page %d/%d items=%d", page, pages_total, len(items))
            page += 1
        return items, total, pages_total

    def read_db(self) -> dict[str, dict]:
        rows = self.db.execute("SELECT * FROM deliveries").fetchall()
        return {r["tracking_code"]: r for r in rows}

    def db_occurrences(self, code: str) -> list[dict]:
        return self.db.execute("SELECT * FROM occurrences WHERE tracking_code = %s ORDER BY seq", (code,)).fetchall()

    # ---- comparison ---------------------------------------------------------------------------
    def check_code(self, code: str, portal: dict, row: dict, with_occurrences: bool) -> list[dict]:
        diffs = compare_fields(code, portal, row)
        if not row.get("history_complete", True):
            return diffs  # occurrences not loaded yet (backfill pending): nothing to compare
        occs = self.db_occurrences(code)
        if with_occurrences:
            diffs += compare_occurrences(code, portal.get("ocorrencias") or [], occs)
        else:
            diffs += compare_last_occurrence(code, portal, occs)
        return diffs

    async def run(self, sample: int, recheck_seconds: float, seed: int) -> dict:
        started = time.monotonic()
        report: dict = {"generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                        "mode": f"sample={sample}" if sample else "list-only",
                        "portal_host": urlparse(self.s.rotacerta_base_url).netloc}
        portal, total, pages = await self.read_portal_list()
        rows = self.read_db()
        last_sync = max((r["last_synced_at"] for r in rows.values()), default=None)
        report["portal_total_reported"], report["portal_codes_read"], report["list_pages"] = total, len(portal), pages
        report["db_total"] = len(rows)
        report["history_incomplete"] = sum(1 for r in rows.values() if not r.get("history_complete", True))
        report["list_total_matches_codes_read"] = total == len(portal)

        chosen = random.Random(seed).sample(sorted(set(portal) & set(rows)), min(sample, len(portal))) if sample else []
        details: dict[str, dict] = {}
        for code in chosen:
            try:
                details[code] = await self.client.get_delivery(code)
            except NotFound:
                details[code] = {}
        report["details_fetched"] = len(details)

        missing = sorted(set(portal) - set(rows))
        extra = sorted(set(rows) - set(portal))
        diffs: list[dict] = []
        suspects: set[str] = set()  # codes that may be in flight
        for code in sorted(set(portal) & set(rows)):
            src = details.get(code) or portal[code]
            d = self.check_code(code, src, rows[code], with_occurrences=code in details and bool(details[code]))
            if d:
                diffs += d
                if self._in_flight(portal[code], rows[code], last_sync):
                    suspects.add(code)
        for code in missing:
            if self._newer_than_sync(portal[code], last_sync):
                suspects.add(code)

        initial_in_flight = sorted(suspects)
        resolved: list[str] = []
        if suspects and recheck_seconds >= 0:  # negative = skip the re-check
            log.info("%d in-flight candidates; re-checking after %.0fs", len(suspects), recheck_seconds)
            await asyncio.sleep(recheck_seconds)
            rows = self.read_db()
            for code in sorted(suspects):
                fresh = await self.client.get_delivery(code)  # detail: also covers occurrences
                portal[code] = {k: v for k, v in fresh.items() if k != "ocorrencias"}
                details[code] = fresh
            missing = sorted(c for c in missing if c not in rows)
            for code in sorted(suspects):
                diffs = [d for d in diffs if d["code"] != code]
                if code in rows:
                    again = self.check_code(code, details[code], rows[code], with_occurrences=True)
                    diffs += again
                    if not again:
                        resolved.append(code)
                # a code still missing from the DB stays in `missing`

        portal_counts = Counter(i["status"] for i in portal.values())
        db_counts = Counter(r["status"] for r in rows.values())
        statuses = sorted(set(portal_counts) | set(db_counts))
        count_table = {s: {"portal": portal_counts[s], "db": db_counts[s], "diff": db_counts[s] - portal_counts[s]}
                       for s in statuses}
        extra = sorted(set(rows) - set(portal))
        flagged = sorted(c for c in extra if rows[c]["missing_since"] is not None)
        report.update({
            "counts_per_status": count_table,
            "counts_match": all(v["diff"] == 0 for v in count_table.values()) and not missing and not extra,
            "missing_in_db": missing, "extra_in_db": extra, "extra_flagged_missing_since": flagged,
            "field_diffs": diffs, "diff_deliveries": len({d["code"] for d in diffs}),
            "in_flight_initial": initial_in_flight, "in_flight_resolved": resolved,
            "requests": self.client.counters["requests"], "client_counters": dict(self.client.counters),
            "seconds": round(time.monotonic() - started, 1), "sample_codes": chosen,
        })
        report["verdict"] = "PASS" if not (missing or extra or diffs or not report["counts_match"]) else "DIFFS"
        return report

    # The portal timestamps have 1 s precision and its clock may differ slightly from ours: allow a few seconds.
    SLACK = timedelta(seconds=5)

    def _newer_than_sync(self, item: dict, last_sync: datetime | None) -> bool:
        return last_sync is not None and datetime.fromisoformat(item["atualizado_em"]) > last_sync - self.SLACK

    def _in_flight(self, item: dict, row: dict, last_sync: datetime | None) -> bool:
        return datetime.fromisoformat(item["atualizado_em"]) > row["last_synced_at"] - self.SLACK

    async def close(self) -> None:
        await self.client.aclose()
        self.db.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list-only", action="store_true", help="(default) list pages only")
    ap.add_argument("--sample", type=int, default=0, metavar="N", help="also fetch N details and compare occurrences")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--max-rps", type=float, default=0.5, help="request rate (default 0.5 = 30/min)")
    ap.add_argument("--recheck-seconds", type=float, default=45.0, help="wait before re-checking in-flight diffs")
    ap.add_argument("--out", type=Path, default=None, help="JSON report path (default parity-reports/parity-<ts>.json)")
    a = ap.parse_args()
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()

    async def go() -> dict:
        chk = Checker(settings, a.max_rps)
        try:
            return await chk.run(a.sample, a.recheck_seconds, a.seed)
        finally:
            await chk.close()

    try:
        report = asyncio.run(go())
    except (PortalError, psycopg.Error, OSError) as e:
        print(f"parity_check could not run: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    out = a.out or ROOT / "parity-reports" / f"parity-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(f"verdict={report['verdict']} portal={report['portal_codes_read']} db={report['db_total']} "
          f"history_incomplete={report['history_incomplete']} "
          f"missing={len(report['missing_in_db'])} extra={len(report['extra_in_db'])} "
          f"diff_deliveries={report['diff_deliveries']} in_flight_resolved={len(report['in_flight_resolved'])} "
          f"requests={report['requests']} report={out}")
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
