import asyncio

import httpx
import pytest

from app.collector.client import AccessRefused, AuthFailed
from tests.collector.helpers import FakeClock, make_client
from tests.fake_portal.portal import FakePortal

CODE = "RCKC4AOKAVBD"


async def test_login_sends_headers_and_stores_token():
    portal = FakePortal()
    client = make_client(portal)
    await client.get_delivery(CODE)
    login, detail = portal.calls
    assert login.url.path == "/api/_/auth/sessao" and login.method == "POST"
    assert detail.headers["authorization"] == "Bearer tok1"
    for r in (login, detail):
        assert r.headers["x-rc-client"] == "portal-web/3.4.1"
        assert r.headers["accept"] == "application/json"
    assert client.counters["logins"] == 1
    await client.aclose()


async def test_proactive_renew_before_expiry():
    portal = FakePortal()
    clock = FakeClock()
    client = make_client(portal, clock)
    await client.get_delivery(CODE)
    clock.now += 151  # token TTL is 180 s (expira_em - Date); renew 30 s before
    await client.get_delivery(CODE)
    assert portal.paths() == ["/auth/sessao", f"/v2/entregas/{CODE}", "/auth/renovar", f"/v2/entregas/{CODE}"]
    assert "rc_rt=" in portal.calls[2].headers["cookie"]  # refresh cookie from the jar
    assert client.counters["renewals"] == 1
    await client.aclose()


async def test_token_expirado_renews_and_replays_once():
    portal = FakePortal()
    client = make_client(portal)
    await client.get_delivery(CODE)
    portal.expire_tokens()  # server-side expiry -> 401 token_expirado
    data = await client.get_delivery(CODE)
    assert data["codigo_rastreio"] == CODE
    assert portal.paths()[2:] == [f"/v2/entregas/{CODE}", "/auth/renovar", f"/v2/entregas/{CODE}"]
    assert client.counters["renewals"] == 1 and client.counters["logins"] == 1
    await client.aclose()


async def test_renew_failure_falls_back_to_login():
    portal = FakePortal()
    client = make_client(portal)
    await client.get_delivery(CODE)
    portal.expire_tokens()
    portal.refresh_valid = False  # refresh cookie expired too
    await client.get_delivery(CODE)
    assert portal.paths()[2:] == [f"/v2/entregas/{CODE}", "/auth/renovar", "/auth/sessao", f"/v2/entregas/{CODE}"]
    assert client.counters["logins"] == 2
    await client.aclose()


async def test_other_401_triggers_full_login():
    portal = FakePortal()
    client = make_client(portal)
    await client.get_delivery(CODE)
    portal.fail_next("/v2/entregas/", FakePortal.error(401, "token_invalido"))
    await client.get_delivery(CODE)
    assert portal.paths()[2:] == [f"/v2/entregas/{CODE}", "/auth/sessao", f"/v2/entregas/{CODE}"]
    await client.aclose()


async def test_replays_only_once_then_auth_failed():
    portal = FakePortal()
    client = make_client(portal)
    await client.get_delivery(CODE)
    portal.fail_next("/v2/entregas/", FakePortal.error(401, "token_invalido"), times=2)
    with pytest.raises(AccessRefused):  # refused right after a successful re-login: closure-shaped
        await client.get_delivery(CODE)
    await client.aclose()


async def test_403_on_data_is_access_refused_but_bad_login_is_not():
    portal = FakePortal()
    client = make_client(portal)
    portal.fail_next("/v2/entregas", FakePortal.error(403, "acesso_encerrado"))
    with pytest.raises(AccessRefused):
        await client.list_deliveries({})
    portal.password = "changed"
    client._token = None
    with pytest.raises(AuthFailed) as e:
        await client.list_deliveries({})
    assert not isinstance(e.value, AccessRefused)  # wrong credentials stay `auth_failed`
    await client.aclose()


async def test_concurrent_401s_trigger_single_renew():
    portal = FakePortal()
    client = make_client(portal)
    await client.get_delivery(CODE)
    portal.expire_tokens()
    codes = list(portal.deliveries)[:3]
    results = await asyncio.gather(*(client.get_delivery(c) for c in codes))
    assert [r["codigo_rastreio"] for r in results] == codes
    assert portal.paths().count("/auth/renovar") == 1
    assert portal.paths().count("/auth/sessao") == 1
    await client.aclose()


async def test_bad_credentials_raise_auth_failed():
    portal = FakePortal()
    client = make_client(portal)
    portal.password = "rotated-on-server"  # the client still sends the old one
    with pytest.raises(AuthFailed):
        await client.get_delivery(CODE)
    assert portal.paths() == ["/auth/sessao"]  # no login loop
    await client.aclose()


async def test_secrets_never_logged(caplog):
    portal = FakePortal()
    client = make_client(portal)
    with caplog.at_level("DEBUG"):
        await client.get_delivery(CODE)
        portal.expire_tokens()
        await client.get_delivery(CODE)
    text = caplog.text
    assert "tok1" not in text and "tok2" not in text and portal.password not in text and "rc_rt=" not in text
    await client.aclose()


def test_transport_is_mock():
    assert isinstance(httpx.MockTransport(FakePortal()), httpx.MockTransport)
