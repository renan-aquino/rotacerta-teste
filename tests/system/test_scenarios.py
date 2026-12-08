"""End-to-end scenarios S1-S13 against the fake portal (real processes, real HTTP, real Postgres).

Each test names its scenario. Fast polling (1.5 s) keeps them short, except S3/S4/S12 which use the default
30 s poll interval to prove change latency with the real setting.
"""

from __future__ import annotations

import re
import signal
import threading
import time

from tests.system.harness import ROOT, parity, wait_until

OUT = ROOT / ".run" / "qa"


def complete_load(db, col, timeout=90):
    wait_until(db.complete, timeout, what="initial load completed and every history backfilled")


def assert_parity(db, fake, name, sample=500):
    code, rep = parity(db.url, fake, OUT / f"parity-{name}.json", sample=sample)
    assert code == 0, rep
    assert rep["verdict"] == "PASS" and rep["db_total"] == rep["portal_codes_read"] > 0
    return rep


def test_s1_cold_start_full_load_parity_and_api(stack, api_for):
    """S1: empty DB -> collector -> count == portal, no dupes, every field and occurrence equal."""
    db, fake, col = stack({"FAKE_DELIVERIES": 150})
    assert db.one("SELECT to_regclass('deliveries') AS t")["t"] is None  # truly empty: no schema yet
    col.start()
    complete_load(db, col)
    total = fake.state()["deliveries"]
    assert db.count() == total == 150                                    # every delivery
    assert db.one("SELECT count(*) - count(DISTINCT tracking_code) AS d FROM deliveries")["d"] == 0   # no duplicates
    rep = assert_parity(db, fake, "s1")                                  # all 150 details compared
    assert rep["details_fetched"] == 150 and rep["field_diffs"] == []
    api = api_for(db)
    st = api.get("/api/sync/status")
    assert st["state"] == "ok" and st["initial_load"]["completed_at"] and st["deliveries_in_db"] == 150
    assert api.get("/api/deliveries?page_size=1")["total"] == 150
    text = col.text()
    assert "secret" not in text and "Bearer" not in text and "access_token" not in text  # no secrets in logs


def test_s2_restart_populated_no_reload(stack):
    """S2: restart with a populated DB -> no full reload (no detail requests), no duplicates."""
    db, fake, col = stack({"FAKE_DELIVERIES": 120})
    col.start()
    complete_load(db, col)
    assert col.term() == 0                                               # graceful SIGTERM
    details_before, n = fake.detail_requests(), db.count()
    mark = col.size()
    col.start()
    col.wait_log(r"cycle done .*end_reached=True", 30, since=mark)
    time.sleep(3)                                                        # a few more cycles
    assert fake.detail_requests() == details_before                      # nothing re-downloaded
    assert db.count() == n == 120
    assert "initial_load start" not in col.text(mark)


def test_s3_s4_s12_live_changes_within_poll_interval(stack):
    """S3/S4/S12 with the DEFAULT 30 s poll: status change, new delivery, new occurrence, terminal status."""
    db, fake, col = stack({"FAKE_DELIVERIES": 60}, {"POLL_INTERVAL_SECONDS": 30})
    col.start()
    complete_load(db, col)
    rows = {r["status"]: r["tracking_code"] for r in db.all("SELECT status, tracking_code FROM deliveries")}
    to_delivered, to_returned, extra_occ = rows["em_rota_entrega"], rows["coletada"], rows["em_transferencia"]
    before = {c: db.occurrences(c) for c in (to_delivered, to_returned, extra_occ)}
    n_before = db.count()
    t0 = time.monotonic()
    fake.admin("advance", {"code": to_delivered, "status": "entregue", "tipo": "entrega_realizada"})
    fake.admin("advance", {"code": to_returned, "status": "devolvida", "tipo": "devolucao"})   # S12: verbatim
    fake.admin("add_occurrence", {"code": extra_occ, "tipo": "tentativa_entrega"})
    new = fake.admin("new_delivery", {"code": "RCQANEW00001"})["code"]
    seen: dict[str, float] = {}

    def check():
        d = db.delivery(to_delivered)
        if d and d["status"] == "entregue" and "delivered" not in seen:
            seen["delivered"] = time.monotonic() - t0
        if db.delivery(new) and "new" not in seen:
            seen["new"] = time.monotonic() - t0
        r = db.delivery(to_returned)
        if r and r["status"] == "devolvida" and "returned" not in seen:
            seen["returned"] = time.monotonic() - t0
        if db.occurrences(extra_occ) == before[extra_occ] + 1 and "occ" not in seen:
            seen["occ"] = time.monotonic() - t0
        return len(seen) == 4

    wait_until(check, 45, 0.25, "all four live changes in the DB")
    assert max(seen.values()) <= 30 * 1.1 + 5, seen                      # within one poll interval (+ cycle time)
    d = db.delivery(to_delivered)
    assert d["delivered_at"] is not None and db.occurrences(to_delivered) == before[to_delivered] + 1   # history grows
    assert db.delivery(to_returned)["status"] == "devolvida"             # status verbatim, kept
    assert db.count() == n_before + 1                                    # new delivery inserted, nothing duplicated
    assert col.text().count("initial_load start") == 1                   # no reload
    assert_parity(db, fake, "s3", sample=500)
    print("LATENCIES", seen)


def test_s5_kill9_mid_initial_load_resumes_no_gaps(stack):
    """S5: kill -9 mid fill, then kill -9 mid backfill -> each restart resumes; no dupes, no gaps, every history
    fetched about once (resumed, not restarted from zero)."""
    db, fake, col = stack({"FAKE_DELIVERIES": 300, "FAULT_LATENCY_MS": 700})
    col.start()
    wait_until(lambda: db.count() >= 80, 60, 0.02, "80 rows stored")
    col.kill9()                                                          # mid fill (list pages are slow)
    stored = db.count()
    assert 80 <= stored < 300 and not db.loaded()
    fake.admin("faults", {"latency_ms": 0})
    col.start()
    wait_until(lambda: db.loaded() and 50 <= 300 - (db.pending_history() or 300) < 250, 60, 0.02,
               "fill done and backfill under way")
    col.kill9()                                                          # mid backfill
    done = 300 - db.pending_history()
    assert 0 < db.pending_history() < 300
    details_before = fake.detail_requests()
    col.start()
    complete_load(db, col, 90)
    assert db.count() == 300
    assert db.one("SELECT count(*) - count(DISTINCT tracking_code) AS d FROM deliveries")["d"] == 0
    assert fake.detail_requests() - details_before <= 300 - done + 5    # resumed, not restarted from zero
    assert fake.detail_requests() <= 300 + 10                            # each history fetched about once
    rep = assert_parity(db, fake, "s5", sample=300)                      # no partial deliveries, occurrences complete
    assert rep["missing_in_db"] == [] and rep["history_incomplete"] == 0


def test_s6_429_retry_after_respected(stack):
    """S6: 429 + Retry-After -> pause >= Retry-After, rate lowered, resume, no loss."""
    db, fake, col = stack({"FAKE_DELIVERIES": 140, "FAULT_429_EVERY": 40, "FAULT_429_RETRY_AFTER": 3})
    col.start()
    complete_load(db, col, 120)
    tl = fake.state()["timeline"]
    t429 = [t for t, k in tl if k == "429"]
    assert len(t429) >= 3
    for t in t429:  # after a 429, only requests already in flight (<= concurrency + the list call) may arrive
        early = [x for x, k in tl if t + 0.5 < x < t + 3 - 0.3 and k != "429"]
        assert early == [], f"requests during Retry-After window after 429 at {t}: {early}"
    text = col.text()
    assert "rate_limited 429" in text and "new_rate=" in text
    assert db.state("collector")["counters"]["rate_limited"] >= 3
    assert_parity(db, fake, "s6", sample=500)


def test_s7_5xx_burst_retries_then_complete(stack):
    """S7a: 30 % random 500/503 during the load -> retries with backoff, load completes, nothing lost."""
    db, fake, col = stack({"FAKE_DELIVERIES": 100, "FAULT_5XX_RATE": 0.3})
    col.start()
    complete_load(db, col, 150)
    assert "retry GET" in col.text() and fake.state()["stats"]["5xx"] > 10
    fake.admin("faults", {"rate_5xx": 0})
    assert_parity(db, fake, "s7a", sample=500)


def test_s7_timeout_then_recovery(stack):
    """S7b: portal slower than the 20 s read timeout -> timeout retries logged; recovers when latency ends."""
    db, fake, col = stack({"FAKE_DELIVERIES": 60})
    col.start()
    complete_load(db, col)
    mark = col.size()
    fake.admin("faults", {"latency_ms": 22000})
    col.wait_log(r"cause=timeout", 45, since=mark)
    fake.admin("faults", {"latency_ms": 0})
    code = next(r["tracking_code"] for r in db.all("SELECT tracking_code FROM deliveries LIMIT 1"))
    fake.admin("add_occurrence", {"code": code, "tipo": "x"})
    n = db.occurrences(code)
    wait_until(lambda: db.occurrences(code) == n + 1 or db.occurrences(code) > n, 60, 0.5, "recovery after timeouts")
    assert col.alive()
    assert_parity(db, fake, "s7b", sample=60)


def test_s8_session_expiry_single_flight_renew(stack):
    """S8: token invalidated every 15 data requests -> one renew per expiry, replay, no error surfaced."""
    db, fake, col = stack({"FAKE_DELIVERIES": 120, "FAULT_EXPIRE_SESSION_AFTER": 15})
    col.start()
    complete_load(db, col)
    st = fake.state()["stats"]
    assert st["expired"] >= 5
    by = st["by_path"]
    assert by.get("POST /auth/sessao", 0) == 1                           # logged in once
    assert 1 <= by.get("POST /auth/renovar", 0) <= st["expired"]         # single-flight: <= 1 renew per expiry
    assert "session rejected (401 token_expirado); renewing" in col.text()
    assert db.state("collector")["last_error"] is None                   # nothing surfaced
    assert_parity(db, fake, "s8", sample=500)


def test_s8_refresh_refused_falls_back_to_login(stack):
    """S8b: renew refused (refresh cookie dead) -> full re-login, request replayed, load completes."""
    db, fake, col = stack({"FAKE_DELIVERIES": 80, "FAULT_EXPIRE_SESSION_AFTER": 15, "FAULT_REFRESH_INVALID": 1})
    col.start()
    complete_load(db, col)
    assert fake.state()["stats"]["by_path"]["POST /auth/sessao"] >= 3
    assert "falling back to full login" in col.text()
    assert db.state("collector")["last_error"] is None
    assert_parity(db, fake, "s8b", sample=500)


def test_s9_unknown_and_null_fields_do_not_break_ingestion(stack):
    """S9: unknown top-level and occurrence field, and a null optional field -> ingested, kept in raw."""
    db, fake, col = stack({"FAKE_DELIVERIES": 60})
    col.start()
    complete_load(db, col)
    a, b = [r["tracking_code"] for r in db.all("SELECT tracking_code FROM deliveries ORDER BY tracking_code LIMIT 2")]
    mark = col.size()
    fake.admin("unknown_field", {"code": a, "field": "campo_novo_xyz", "value": {"x": [1, 2]}})
    fake.admin("unknown_field", {"code": b, "field": "peso_kg", "value": None})
    wait_until(lambda: db.delivery(a)["raw"].get("campo_novo_xyz") and "peso_kg" in db.delivery(b)["raw"]
               and db.delivery(b)["weight_kg"] is None, 30, 0.3, "unknown/null payloads ingested")
    assert db.delivery(a)["raw"]["campo_novo_xyz"] == {"x": [1, 2]}
    assert "new_field key=campo_novo_xyz" in col.text(mark)
    assert col.alive() and "Traceback" not in col.text()
    n = db.occurrences(a)
    fake.admin("add_occurrence", {"code": a, "tipo": "after_unknown"})  # ingestion keeps working afterwards
    wait_until(lambda: db.occurrences(a) > n, 30, 0.3, "next change after the unknown field")


def test_s10_portal_down_breaker_degraded_then_auto_recovery(stack, api_for):
    """S10: portal process killed -> breaker opens, probes, API serves stale data as degraded; auto recovery."""
    db, fake, col = stack({"FAKE_DELIVERIES": 60})
    col.start()
    complete_load(db, col)
    api = api_for(db)
    n = db.count()
    mark = col.size()
    fake.kill()
    col.wait_log(r"breaker open for=", 60, since=mark)
    wait_until(lambda: (api.get("/api/sync/status") or {}).get("state") == "degraded", 30, 0.5, "API reports degraded")
    assert api.get("/api/deliveries?page_size=1")["total"] == n          # stale data still served from the DB
    col.wait_log(r"breaker half_open", 30, since=mark)                   # low-frequency probes while down
    assert col.alive()
    fake.start()                                                         # same port, fixtures only
    col.wait_log(r"breaker closed", 60, since=mark)
    wait_until(lambda: (api.get("/api/sync/status") or {}).get("state") == "ok", 30, 0.5, "auto recovery")
    assert db.count() == n


def test_s11_older_payload_never_overwrites_newer(stack):
    """S11: the portal serves an OLDER version (sweep sees it) -> no-regress guard keeps the newer DB state."""
    db, fake, col = stack({"FAKE_DELIVERIES": 40}, {"SWEEP_INTERVAL_SECONDS": 4})
    col.start()
    complete_load(db, col)
    code = db.one("SELECT tracking_code FROM deliveries WHERE status = 'entregue' LIMIT 1")["tracking_code"]
    before = db.delivery(code)
    mark = col.size()
    fake.admin("regress", {"code": code, "seconds": 7200, "status": "aguardando_coleta"})
    col.wait_log(rf"skipped older payload code={code}", 40, since=mark)
    after = db.delivery(code)
    assert (after["status"], after["portal_updated_at"]) == (before["status"], before["portal_updated_at"])
    assert db.occurrences(code) == len(before["raw"]["ocorrencias"])


def test_s12_terminal_statuses_kept_and_listed(stack, api_for):
    """S12: entregue / cancelada (+ devolvida in S3) stay in the DB with delivered_at, still listed and filterable."""
    db, fake, col = stack({"FAKE_DELIVERIES": 80})
    col.start()
    complete_load(db, col)
    api = api_for(db)
    st = {s["status"]: s["count"] for s in api.get("/api/statuses")["items"]}
    assert st.get("entregue", 0) > 0 and st.get("cancelada", 0) > 0
    assert db.one("SELECT count(*) AS n FROM deliveries WHERE status='entregue' AND delivered_at IS NULL")["n"] == 0
    assert api.get("/api/deliveries?status=cancelada&page_size=100")["total"] == st["cancelada"]
    assert api.get("/api/deliveries?status=entregue&page_size=1")["total"] == st["entregue"]


def test_parity_tool_detects_diffs(stack):
    """The parity tool itself: a real, persistent diff gives exit 1 and names the field."""
    db, fake, col = stack({"FAKE_DELIVERIES": 40})
    col.start()
    complete_load(db, col)
    col.term()                                                           # collector off: the DB goes stale on purpose
    code = db.one("SELECT tracking_code FROM deliveries WHERE status='coletada' LIMIT 1")["tracking_code"]
    fake.admin("advance", {"code": code, "status": "em_transferencia", "tipo": "saida_filial"})
    exit_code, rep = parity(db.url, fake, OUT / "parity-negative.json", sample=40, recheck=2)
    assert exit_code == 1 and rep["verdict"] == "DIFFS"
    assert code in rep["in_flight_initial"] and code not in rep["in_flight_resolved"], rep  # still different later
    assert any(d["code"] == code and d["field"] == "status" for d in rep["field_diffs"])
    assert rep["counts_per_status"]["em_transferencia"]["diff"] == -1
    db.conn.execute("DELETE FROM deliveries WHERE tracking_code = (SELECT max(tracking_code) FROM deliveries)")
    exit_code, rep = parity(db.url, fake, OUT / "parity-negative2.json", recheck=-1)
    assert exit_code == 1 and len(rep["missing_in_db"]) == 1


def test_parity_tool_in_flight_change_resolves_after_recheck(stack):
    """A change the collector has not synced yet is 'in flight'; once the collector catches up the re-check passes."""
    db, fake, col = stack({"FAKE_DELIVERIES": 40})
    col.start()
    complete_load(db, col)
    code = db.one("SELECT tracking_code FROM deliveries WHERE status='coletada' LIMIT 1")["tracking_code"]
    col.proc.send_signal(signal.SIGSTOP)                                 # the collector is "behind"
    fake.admin("advance", {"code": code, "status": "em_transferencia", "tipo": "saida_filial"})
    result: dict = {}
    t = threading.Thread(target=lambda: result.update(r=parity(db.url, fake, OUT / "parity-inflight.json",
                                                               sample=40, recheck=10)))
    t.start()
    time.sleep(3)
    col.proc.send_signal(signal.SIGCONT)                                 # it catches up during the wait
    t.join(60)
    exit_code, rep = result["r"]
    assert code in rep["in_flight_initial"] and code in rep["in_flight_resolved"]
    assert exit_code == 0 and rep["verdict"] == "PASS" and rep["field_diffs"] == []


def test_s13_from_zero_list_first_fill_then_backfill_with_live_changes(stack, api_for):
    """S13: from zero, every row comes from the list before any detail; a change made during the backfill
    shows up with its full history within about one poll; each cycle respects the backfill budget; the backfill
    finishes and parity (occurrences included) passes."""
    poll, budget = 3, 20
    db, fake, col = stack({"FAKE_DELIVERIES": 400},
                          {"POLL_INTERVAL_SECONDS": poll, "BACKFILL_PER_CYCLE": budget, "PORTAL_MAX_RPS": 20})
    t0 = time.monotonic()
    col.start()
    wait_until(lambda: db.count() == 400, 60, 0.05, "every row filled from the list")
    t_rows = time.monotonic() - t0
    fill = col.wait_log(r"cycle done mode=fill pages=(\d+) items=\d+ details=(\d+) from_list=(\d+)", 10)
    assert fill.group(2) == "0" and fill.group(3) == "400"               # rows first, no detail during the fill
    assert db.loaded() and db.pending_history() > 300                    # histories still to come
    api = api_for(db)
    st = api.get("/api/sync/status")
    assert st["state"] == "ok" and st["backfill"]["pending"] > 300

    code = db.one("SELECT tracking_code FROM deliveries WHERE NOT history_complete "
                  "ORDER BY portal_updated_at ASC LIMIT 1")["tracking_code"]  # last in the backfill queue
    t1 = time.monotonic()
    fake.admin("advance", {"code": code, "status": "em_rota_entrega", "tipo": "saiu_para_entrega"})
    wait_until(lambda: (d := db.delivery(code)) and d["status"] == "em_rota_entrega" and d["history_complete"]
               and db.occurrences(code) == len(d["raw"]["ocorrencias"]), 30, 0.1, "live change with full history")
    t_change = time.monotonic() - t1
    assert t_change <= poll * 1.1 + 3, t_change                          # about one poll, backfill or not
    assert db.pending_history() > 0                                      # ... while the backfill is still running
    assert api.get(f"/api/deliveries/{code}")["history_complete"] is True

    complete_load(db, col, 120)
    sizes = [int(n) for n in re.findall(r"backfill details=(\d+)", col.text())]
    assert sizes and max(sizes) <= budget                                # never more than N details per cycle
    assert api.get("/api/sync/status")["backfill"] == {"pending": 0, "done": 400}
    rep = assert_parity(db, fake, "s13", sample=200)
    assert rep["history_incomplete"] == 0
    print(f"S13 rows_all={t_rows:.1f}s change_visible={t_change:.1f}s backfill_cycles={len(sizes)}")
