import httpx

from app.api.main import create_app


async def test_healthz_ok(client):
    r = await client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok", "db": "ok"}


async def test_healthz_503_when_db_down():
    app = create_app("postgresql://x:x@127.0.0.1:1/none", ui_dist="/nonexistent")
    async with app.router.lifespan_context(app):  # the API still starts without a DB
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/healthz")
    assert r.status_code == 503 and r.json() == {"status": "error", "db": "unavailable"}


async def test_openapi_matches_contract(client):
    spec = (await client.get("/api/openapi.json")).json()
    assert set(spec["paths"]) == {"/api/deliveries", "/api/deliveries/{tracking_code}", "/api/statuses",
                                  "/api/sync/status", "/healthz"}
    params = {p["name"] for p in spec["paths"]["/api/deliveries"]["get"]["parameters"]}
    assert params == {"status", "q", "page", "page_size", "sort", "include_missing"}
    assert (await client.get("/api/docs")).status_code == 200
    summary = spec["components"]["schemas"]["DeliverySummary"]["properties"]
    assert summary["freight_value"]["anyOf"][0]["type"] == "string"


async def test_cors_only_for_vite_dev_origin(client):
    ok = await client.get("/healthz", headers={"Origin": "http://localhost:5173"})
    assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
    other = await client.get("/healthz", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in other.headers


async def test_ui_not_built_returns_json_note(client):
    r = await client.get("/")
    assert r.status_code == 200 and r.json()["detail"] == "UI not built"
    assert (await client.get("/api/nope")).status_code == 404


async def test_spa_fallback_and_static_files(database_url, conn, tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html>app</html>")
    (tmp_path / "assets" / "a.js").write_text("console.log(1)")
    (tmp_path.parent / "secret.txt").write_text("secret")
    app = create_app(database_url, ui_dist=tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            assert (await c.get("/")).text == "<html>app</html>"
            assert (await c.get("/deliveries/RCX")).text == "<html>app</html>"  # client-side route
            assert (await c.get("/assets/a.js")).text == "console.log(1)"
            assert "secret" not in (await c.get("/..%2fsecret.txt")).text
            assert "secret" not in (await c.get("/assets/../../secret.txt")).text
            assert (await c.get("/api/nope")).status_code == 404  # not swallowed by the SPA
            assert (await c.get("/healthz")).json()["status"] == "ok"
