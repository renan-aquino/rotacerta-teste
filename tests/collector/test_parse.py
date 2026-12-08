import copy
import logging
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.collector import parse
from tests.fake_portal.portal import load_fixture


def test_detail_fixture_maps_all_fr04_fields():
    row, occs = parse.parse_detail(load_fixture("detail_entregue"))
    assert row["tracking_code"] == "RCKC4AOKAVBD"
    assert row["invoice_number"] == "125852"
    assert row["order_number"] == "PED-861713"
    assert (row["recipient_name"], row["recipient_city"], row["recipient_uf"]) == (
        "Farmácia da Cunha Ltda.", "João Pessoa", "PB")
    assert (row["origin_city"], row["origin_uf"]) == ("Belo Horizonte", "MG")
    assert row["weight_kg"] == Decimal("504.16")
    assert row["volumes"] == 14
    assert row["goods_value"] == Decimal("36542.46")
    assert row["freight_value"] == Decimal("1499.6")
    assert row["status"] == "entregue"
    assert row["delivery_forecast"] == date(2026, 12, 13)
    assert row["delivered_at"] == datetime.fromisoformat("2026-12-07T17:07:52-03:00")
    assert row["portal_created_at"] == datetime.fromisoformat("2026-12-07T15:43:15-03:00")
    assert row["portal_updated_at"] == datetime.fromisoformat("2026-12-07T17:07:52-03:00")
    assert row["raw"]["canal_venda"] == "marketplace"
    assert [o["type"] for o in occs] == [
        "entrega_registrada", "coleta_realizada", "saida_filial", "saiu_para_entrega", "entrega_realizada"]
    assert [o["seq"] for o in occs] == [0, 1, 2, 3, 4]
    assert occs[3]["location"] == "João Pessoa/PB"
    assert occs[0]["occurred_at"] == datetime.fromisoformat("2026-12-07T15:43:15-03:00")


def test_in_transit_fixture_has_null_delivered_at():
    row, _ = parse.parse_detail(load_fixture("detail_em_rota_entrega"))
    assert row["status"] == "em_rota_entrega"
    assert row["delivered_at"] is None


def test_status_stored_verbatim_including_unknown():
    payload = load_fixture("detail_entregue")
    payload["status"] = "Extraviada_NOVO"
    row, _ = parse.parse_detail(payload)
    assert row["status"] == "Extraviada_NOVO"


def test_unknown_field_kept_in_raw(caplog):
    parse.reset_seen_fields()
    payload = load_fixture("detail_entregue")
    payload["campo_novo"] = {"x": 1}
    payload["ocorrencias"][0]["foto_url"] = "http://x"
    with caplog.at_level(logging.WARNING):
        row, occs = parse.parse_detail(payload)
        parse.parse_detail(copy.deepcopy(payload))  # second time: no new warning
    assert row["raw"]["campo_novo"] == {"x": 1}
    assert occs[0]["raw"]["foto_url"] == "http://x"
    warnings = [r.getMessage() for r in caplog.records if "new_field" in r.getMessage()]
    assert len(warnings) == 2  # one per new key name, logged once
    assert any("key=campo_novo" in w for w in warnings)


def test_missing_optional_field_is_null():
    payload = load_fixture("detail_entregue")
    del payload["nota_fiscal"]
    del payload["origem"]
    payload["destinatario"] = None
    payload["peso_kg"] = None
    payload["valor_frete"] = "not-a-number"
    payload["previsao_entrega"] = None
    payload["ocorrencias"][1]["local"] = None
    row, occs = parse.parse_detail(payload)
    assert row["invoice_number"] is None
    assert row["origin_city"] is None and row["origin_uf"] is None
    assert row["recipient_name"] is None
    assert row["weight_kg"] is None
    assert row["freight_value"] is None
    assert row["delivery_forecast"] is None
    assert occs[1]["location"] is None


def test_missing_ocorrencias_gives_empty_history():
    payload = load_fixture("detail_entregue")
    del payload["ocorrencias"]
    _, occs = parse.parse_detail(payload)
    assert occs == []


@pytest.mark.parametrize("key", ["codigo_rastreio", "status", "atualizado_em"])
def test_missing_required_field_raises(key):
    payload = load_fixture("detail_entregue")
    payload[key] = None
    with pytest.raises(parse.InvalidPayload):
        parse.parse_detail(payload)


def test_list_item_version():
    item = load_fixture("list_since_asc")["itens"][0]
    code, updated = parse.item_version(item)
    assert code == "RC6SKG4AUQO8"
    assert updated == datetime.fromisoformat("2026-12-07T17:05:04-03:00")
