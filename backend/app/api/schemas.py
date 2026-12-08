"""Response models: field names, nullability, decimals as strings (the UI relies on these shapes)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, field_serializer


class _Decimals(BaseModel):
    """Decimals go out as JSON strings holding the exact stored value (no float rounding)."""

    @field_serializer("weight_kg", "goods_value", "freight_value", check_fields=False)
    def _dec(self, v: Decimal | None) -> str | None:
        return None if v is None else str(v)


class DeliverySummary(_Decimals):
    tracking_code: str
    invoice_number: str | None
    order_number: str | None
    recipient_name: str | None
    recipient_city: str | None
    recipient_uf: str | None
    origin_city: str | None
    origin_uf: str | None
    weight_kg: Decimal | None
    volumes: int | None
    goods_value: Decimal | None
    freight_value: Decimal | None
    status: str
    delivery_forecast: date | None
    delivered_at: datetime | None
    portal_created_at: datetime | None
    portal_updated_at: datetime
    last_synced_at: datetime
    missing_since: datetime | None
    history_complete: bool  # false: row filled from the list, occurrence history still being fetched


class DeliveryPage(BaseModel):
    items: list[DeliverySummary]
    page: int
    page_size: int
    total: int
    total_pages: int


class Occurrence(BaseModel):
    seq: int
    occurred_at: datetime | None
    type: str | None
    description: str | None
    location: str | None


class DeliveryDetail(DeliverySummary):
    first_seen_at: datetime
    occurrences: list[Occurrence]
    raw: dict[str, Any]


class StatusCount(BaseModel):
    status: str
    count: int


class StatusList(BaseModel):
    items: list[StatusCount]
    total: int


class LastError(BaseModel):
    at: datetime | None = None
    message: str | None = None


class InitialLoad(BaseModel):
    started_at: datetime | None = None
    completed_at: datetime | None = None


class LastSweep(BaseModel):
    started_at: datetime | None = None
    finished_at: datetime | None = None
    ok: bool | None = None
    portal_total: int | None = None
    db_total: int | None = None
    refetched: int | None = None
    missing_flagged: int | None = None


class PortalInfo(BaseModel):
    liberado: bool | None = None
    encerrado: bool | None = None
    fim_em: datetime | None = None


class Backfill(BaseModel):
    pending: int  # deliveries whose occurrence history is not loaded yet
    done: int


class SyncStatus(BaseModel):
    state: str
    heartbeat_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: LastError | None = None
    watermark: datetime | None = None
    initial_load: InitialLoad | None = None
    last_sweep: LastSweep | None = None
    deliveries_in_db: int
    backfill: Backfill
    counters: dict[str, int] | None = None
    portal: PortalInfo | None = None
    poll_interval_s: float
    sweep_interval_s: float


class Health(BaseModel):
    status: str
    db: str
