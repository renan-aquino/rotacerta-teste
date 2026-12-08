import math

from tests.fake_portal.portal import load_fixture

ENTREGUE = "RCKC4AOKAVBD"


async def test_filter_by_status_and_pagination(client, seeded):
    r = await client.get("/api/deliveries", params={"status": "entregue"})
    body = r.json()
    assert r.status_code == 200
    assert body["total"] == 2 and {i["status"] for i in body["items"]} == {"entregue"}

    # unknown status: empty list, not an error (open vocabulary)
    r = await client.get("/api/deliveries", params={"status": "nao_existe"})
    assert r.status_code == 200 and r.json()["items"] == [] and r.json()["total_pages"] == 0

    # boundaries: 5 rows, page_size 2 -> 3 pages (2, 2, 1); past the end is empty with the right total
    sizes = []
    for page in (1, 2, 3, 4):
        b = (await client.get("/api/deliveries", params={"page": page, "page_size": 2})).json()
        assert b["total"] == 5 and b["total_pages"] == math.ceil(5 / 2) == 3 and b["page"] == page
        sizes.append(len(b["items"]))
    assert sizes == [2, 2, 1, 0]


async def test_pages_do_not_overlap_and_sort_is_stable(client, seeded):
    codes = []
    for page in (1, 2, 3):
        codes += [i["tracking_code"] for i in
                  (await client.get("/api/deliveries", params={"page": page, "page_size": 2})).json()["items"]]
    assert len(codes) == len(set(codes)) == 5
    # -updated_at: the two 18:00 rows tie and are broken by tracking_code
    assert codes[:2] == ["RCAAA0000001", "RCAAA0000002"]
    asc = (await client.get("/api/deliveries", params={"sort": "updated_at"})).json()["items"]
    assert asc[0]["tracking_code"] == "RCAAA0000003"  # oldest 09:00


async def test_param_validation(client, seeded):
    for params in ({"page": 0}, {"page_size": 0}, {"page_size": 101}, {"sort": "bogus"},
                   {"status": "Bad Status!"}, {"q": ""}, {"q": "x" * 101}):
        assert (await client.get("/api/deliveries", params=params)).status_code == 422, params
    assert (await client.get("/api/deliveries", params={"page_size": 100})).status_code == 200


async def test_search_by_code_invoice_recipient(client, seeded):
    async def codes(q):
        return {i["tracking_code"] for i in (await client.get("/api/deliveries", params={"q": q})).json()["items"]}

    assert await codes("rckc4aokavbd") == {ENTREGUE}                 # code, case-insensitive
    assert await codes("  RCKC4  ") == {ENTREGUE}                   # trimmed, substring
    assert await codes("000123") == {"RCAAA0000001"}                # invoice
    assert await codes("farmácia da cunha") == {ENTREGUE}           # recipient, case-insensitive
    assert await codes("zzz-nothing") == set()
    # LIKE wildcards in user input are literal
    assert await codes("100%_") == {"RCAAA0000002"}
    assert await codes("%") == {"RCAAA0000002"}
    assert await codes("_") == {"RCAAA0000002"}
    # combined with status
    r = await client.get("/api/deliveries", params={"q": "RCAAA", "status": "devolvida"})
    assert [i["tracking_code"] for i in r.json()["items"]] == ["RCAAA0000002"]


async def test_include_missing_flag(client, seeded):
    await seeded.execute("UPDATE deliveries SET missing_since = now() WHERE tracking_code = 'RCAAA0000003'")
    assert (await client.get("/api/deliveries")).json()["total"] == 5
    b = (await client.get("/api/deliveries", params={"include_missing": "false"})).json()
    assert b["total"] == 4 and "RCAAA0000003" not in {i["tracking_code"] for i in b["items"]}


async def test_decimals_are_strings_and_timestamps_keep_offset(client, seeded):
    item = next(i for i in (await client.get("/api/deliveries", params={"q": ENTREGUE})).json()["items"])
    assert item["freight_value"] == "1499.6" and item["weight_kg"] == "504.16" and item["goods_value"] == "36542.46"
    assert isinstance(item["volumes"], int)
    assert item["portal_updated_at"] == "2026-12-07T17:07:52-03:00"
    assert item["delivery_forecast"] == "2026-12-13"
    assert "raw" not in item and "occurrences" not in item


async def test_detail_has_all_fields_and_ordered_occurrences(client, seeded):
    r = await client.get(f"/api/deliveries/{ENTREGUE}")
    assert r.status_code == 200
    d = r.json()
    assert d["tracking_code"] == ENTREGUE and d["status"] == "entregue" and d["freight_value"] == "1499.6"
    assert d["delivered_at"] == "2026-12-07T17:07:52-03:00"
    assert [o["seq"] for o in d["occurrences"]] == [0, 1, 2, 3, 4]
    times = [o["occurred_at"] for o in d["occurrences"]]
    assert times == sorted(times)
    assert d["occurrences"][-1]["type"] == "entrega_realizada"
    assert d["raw"] == load_fixture("detail_entregue")
    assert d["first_seen_at"] and d["last_synced_at"] and d["missing_since"] is None


async def test_detail_orders_by_seq_not_insertion(client, seeded):
    # physically move seq 0 to the end of the heap: only ORDER BY seq can still return it first
    await seeded.execute("DELETE FROM occurrences WHERE tracking_code = %s AND seq = 0 RETURNING 1", (ENTREGUE,))
    await seeded.execute(
        "INSERT INTO occurrences (tracking_code, seq, raw) VALUES (%s, 0, '{}')", (ENTREGUE,))
    d = (await client.get(f"/api/deliveries/{ENTREGUE}")).json()
    assert [o["seq"] for o in d["occurrences"]] == [0, 1, 2, 3, 4]


async def test_detail_404_and_bad_code(client, seeded):
    r = await client.get("/api/deliveries/RCDOESNOTEXIST")
    assert r.status_code == 404 and r.json() == {"detail": "delivery not found"}
    assert (await client.get("/api/deliveries/bad-code!")).status_code == 422
    assert (await client.get("/api/deliveries/" + "A" * 33)).status_code == 422


async def test_statuses_counts_sorted(client, seeded):
    b = (await client.get("/api/statuses")).json()
    assert b["total"] == 5
    assert b["items"][0] == {"status": "entregue", "count": 2}
    assert [i["status"] for i in b["items"][1:]] == ["devolvida", "em_rota_entrega", "status_novo_do_portal"]
    assert b["items"][1]["count"] == 1


async def test_empty_database(client, conn):
    b = (await client.get("/api/deliveries")).json()
    assert b == {"items": [], "page": 1, "page_size": 20, "total": 0, "total_pages": 0}
    assert (await client.get("/api/statuses")).json() == {"items": [], "total": 0}


async def test_history_complete_exposed_on_list_and_detail(client, seeded):
    """A row filled from the list says so until the backfill writes its detail."""
    from app.collector import parse, store

    item = {k: v for k, v in load_fixture("detail_em_rota_entrega").items() if k != "ocorrencias"}
    item.update(codigo_rastreio="RCLISTONLY01", atualizado_em="2026-12-07T19:00:00-03:00")
    await store.write_from_list(seeded, [parse.parse_list_item(item)])
    items = {i["tracking_code"]: i for i in (await client.get("/api/deliveries")).json()["items"]}
    assert items["RCLISTONLY01"]["history_complete"] is False and items[ENTREGUE]["history_complete"] is True
    d = (await client.get("/api/deliveries/RCLISTONLY01")).json()
    assert d["history_complete"] is False and d["occurrences"] == [] and d["status"] == item["status"]
    assert (await client.get(f"/api/deliveries/{ENTREGUE}")).json()["history_complete"] is True
    s = (await client.get("/api/sync/status")).json()
    assert s["backfill"] == {"pending": 1, "done": 5} and s["deliveries_in_db"] == 6


async def test_status_filter_accepts_future_status_shapes(client, seeded):
    """A status with digits, uppercase or a dash is stored verbatim, so it must be filterable."""
    for status in ("Status-2", "em_rota_entrega"):
        assert (await client.get("/api/deliveries", params={"status": status})).status_code == 200
