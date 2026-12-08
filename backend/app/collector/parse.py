"""Portal JSON -> row dicts. Tolerant by design.

- Only `codigo_rastreio`, `status`, `atualizado_em` are required; without them -> InvalidPayload.
- Every other field: missing, null or malformed -> None (NULL in the DB).
- Unknown keys never fail: they stay in `raw`, and each new key name is logged once.
- Status is copied verbatim. Money/weight use Decimal(str(x)), never float math.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

log = logging.getLogger("parse")

DELIVERY_KEYS = {
    "codigo_rastreio", "nota_fiscal", "pedido_cliente", "destinatario", "origem", "peso_kg", "volumes",
    "valor_mercadoria", "valor_frete", "status", "previsao_entrega", "entregue_em", "criado_em",
    "atualizado_em", "ocorrencias",
    "ultima_ocorrencia", "canal_venda",  # known extras: kept only in raw
}
OCCURRENCE_KEYS = {"tipo", "descricao", "local", "ocorrido_em"}

_seen_unknown: set[str] = set()


class InvalidPayload(ValueError):
    """A required field is missing or unreadable; the item is skipped and logged."""


def reset_seen_fields() -> None:
    _seen_unknown.clear()


def _note_unknown(payload: dict, known: set[str], where: str) -> None:
    for key in payload.keys() - known:
        name = f"{where}.{key}"
        if name not in _seen_unknown:
            _seen_unknown.add(name)
            log.warning("new_field key=%s where=%s (kept in raw)", key, where)


def _text(v: Any) -> str | None:
    if v is None or isinstance(v, (dict, list)):
        return None
    return str(v)


def _decimal(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _int(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_ts(v: Any) -> datetime | None:
    """ISO-8601 with offset (portal sends -03:00). Naive or invalid -> None."""
    if not isinstance(v, str):
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def _date(v: Any) -> date | None:
    if not isinstance(v, str):
        return None
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        return None


def _sub(payload: dict, key: str) -> dict:
    v = payload.get(key)
    return v if isinstance(v, dict) else {}


def item_version(item: dict) -> tuple[str, datetime]:
    """(tracking code, atualizado_em) of a list item or detail; raises InvalidPayload."""
    code = item.get("codigo_rastreio")
    updated = parse_ts(item.get("atualizado_em"))
    if not isinstance(code, str) or not code or updated is None:
        raise InvalidPayload(f"missing codigo_rastreio/atualizado_em in item code={code!r}")
    return code, updated


def parse_detail(payload: dict) -> tuple[dict, list[dict]]:
    """Detail payload -> (delivery row, occurrence rows in portal order)."""
    code, updated = item_version(payload)
    status = payload.get("status")
    if not isinstance(status, str) or not status:
        raise InvalidPayload(f"missing status code={code}")
    _note_unknown(payload, DELIVERY_KEYS, "entrega")

    dest, orig = _sub(payload, "destinatario"), _sub(payload, "origem")
    row = {
        "tracking_code": code,
        "invoice_number": _text(payload.get("nota_fiscal")),
        "order_number": _text(payload.get("pedido_cliente")),
        "recipient_name": _text(dest.get("nome")),
        "recipient_city": _text(dest.get("cidade")),
        "recipient_uf": _text(dest.get("uf")),
        "origin_city": _text(orig.get("cidade")),
        "origin_uf": _text(orig.get("uf")),
        "weight_kg": _decimal(payload.get("peso_kg")),
        "volumes": _int(payload.get("volumes")),
        "goods_value": _decimal(payload.get("valor_mercadoria")),
        "freight_value": _decimal(payload.get("valor_frete")),
        "status": status,
        "delivery_forecast": _date(payload.get("previsao_entrega")),
        "delivered_at": parse_ts(payload.get("entregue_em")),
        "portal_created_at": parse_ts(payload.get("criado_em")),
        "portal_updated_at": updated,
        "raw": payload,
    }

    occurrences = []
    raw_occs = payload.get("ocorrencias")
    for seq, occ in enumerate(raw_occs if isinstance(raw_occs, list) else []):
        if not isinstance(occ, dict):
            occ = {"valor": occ}
        _note_unknown(occ, OCCURRENCE_KEYS, "ocorrencia")
        occurrences.append({
            "seq": seq,
            "occurred_at": parse_ts(occ.get("ocorrido_em")),
            "type": _text(occ.get("tipo")),
            "description": _text(occ.get("descricao")),
            "location": _text(occ.get("local")),
            "raw": occ,
        })
    return row, occurrences


def parse_list_item(item: dict) -> dict:
    """List item -> delivery row (fill / catch-up).

    A list item is the detail minus `ocorrencias` (verified: 0 mismatches over ~2,900 real deliveries), so
    it fills every typed column. The occurrence history comes later from the detail.
    """
    row, _ = parse_detail({k: v for k, v in item.items() if k != "ocorrencias"})
    return row
