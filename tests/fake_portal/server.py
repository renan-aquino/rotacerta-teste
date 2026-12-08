"""Runnable fake portal: real HTTP on a port, fixtures behind it, faults and mutations by env or admin API.

    PYTHONPATH=. .venv/bin/python -m tests.fake_portal.server --port 8765     (FAKE_DELIVERIES=300 to pad)
    ROTACERTA_BASE_URL=http://127.0.0.1:8765 ROTACERTA_USER=u ROTACERTA_PASSWORD=secret  (the fake's password)

It reuses tests/fake_portal/portal.py (same paths, auth, token expiry, list filters, headers). All fault
injection in this project targets this fake, never the real portal.

Env (initial values; `POST /_admin/faults` changes them at runtime, `GET /_admin/state` shows them):
  FAULT_429_EVERY=N          every Nth data request answers 429 + Retry-After (FAULT_429_RETRY_AFTER, default 3 s)
  FAULT_5XX_RATE=p           probability (0..1) that a data request answers 500/503
  FAULT_LATENCY_MS=x         every request is delayed by x ms (use > 20000 to provoke client timeouts)
  FAULT_EXPIRE_SESSION_AFTER=n  every n data requests the access token is invalidated (401 token_expirado)
  FAULT_REFRESH_INVALID=1    /auth/renovar is refused too, so the client must log in again
  FAULT_DOWN=1               every request answers 503 (portal down); killing the process also works
  FAKE_RATE_LIMIT=40 FAKE_RATE_WINDOW=60   real-portal-like window (X-RateLimit-* headers, 429 when exceeded); 0 = off
  FAKE_DELIVERIES=N          pad the 49 fixture deliveries up to N (clones with new codes, spread over past days)
  FAKE_PASSWORD=secret
Admin (mutations, JSON bodies): POST /_admin/advance {code,status,tipo}; /_admin/new_delivery {code?};
  /_admin/add_occurrence {code,tipo}; /_admin/unknown_field {code,field,value}; /_admin/regress {code,seconds};
  /_admin/account {liberado?,encerrado?}; /_admin/reset.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import itertools
import os
import random
import time
from datetime import datetime, timedelta, timezone

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from tests.fake_portal.portal import PREFIX, FakePortal, fixture_deliveries

TZ = timezone(timedelta(hours=-3))


_last_now = [datetime.min.replace(tzinfo=TZ)]


def _now() -> datetime:
    """Portal clock: wall time (1 s precision) that never goes backwards, even if the host clock is stepped back
    (WSL does that): `atualizado_em` must only grow, or the no-regress guard rightly refuses the newer data."""
    _last_now[0] = max(_last_now[0], datetime.now(TZ).replace(microsecond=0))
    return _last_now[0]


def padded_deliveries(n: int) -> dict[str, dict]:
    base = fixture_deliveries()
    templates = list(base.values())
    for i in range(max(0, n - len(base))):
        d = copy.deepcopy(templates[i % len(templates)])
        code = f"RCFAKE{i:06d}"
        created = datetime.fromisoformat("2026-10-01T08:00:00-03:00") + timedelta(minutes=7 * i)
        done = created + timedelta(hours=3)
        d["codigo_rastreio"] = code
        d["criado_em"], d["atualizado_em"] = created.isoformat(), done.isoformat()
        for k, occ in enumerate(d["ocorrencias"]):
            occ["ocorrido_em"] = (created + timedelta(minutes=40 * k)).isoformat()
        d["ocorrencias"][-1]["ocorrido_em"] = done.isoformat()
        d["ultima_ocorrencia"] = dict(d["ocorrencias"][-1])
        if d.get("entregue_em"):
            d["entregue_em"] = done.isoformat()
        base[code] = d
    return base


class Faults:
    def __init__(self) -> None:
        e = os.environ.get
        self.every_429 = int(e("FAULT_429_EVERY", "0"))
        self.retry_after = float(e("FAULT_429_RETRY_AFTER", "3"))
        self.rate_5xx = float(e("FAULT_5XX_RATE", "0"))
        self.latency_ms = float(e("FAULT_LATENCY_MS", "0"))
        self.expire_after = int(e("FAULT_EXPIRE_SESSION_AFTER", "0"))
        self.refresh_invalid = e("FAULT_REFRESH_INVALID", "0") == "1"
        self.down = e("FAULT_DOWN", "0") == "1"
        self.rate_limit = int(e("FAKE_RATE_LIMIT", "0"))
        self.rate_window = float(e("FAKE_RATE_WINDOW", "60"))

    def as_dict(self) -> dict:
        return dict(vars(self))


class HttpFakePortal(FakePortal):
    """Same behaviour, adapted to a plain-http server and to several simultaneous clients."""

    def _issue_token(self, set_cookie: bool) -> httpx.Response:
        before = self.valid_tokens
        resp = super()._issue_token(set_cookie)
        self.valid_tokens |= before  # another client logging in must not log this one out
        cookie = resp.headers.get("set-cookie")
        if cookie:  # the real cookie is Secure; an http:// test server would make httpx drop it
            resp.headers["set-cookie"] = cookie.replace("; Secure", "")
        return resp


def create_app() -> FastAPI:
    portal = HttpFakePortal(padded_deliveries(int(os.environ.get("FAKE_DELIVERIES", "0"))))
    portal.password = os.environ.get("FAKE_PASSWORD", "secret")
    faults = Faults()
    stats = {"requests": 0, "data_requests": 0, "429": 0, "5xx": 0, "expired": 0, "by_path": {}}
    timeline: list[tuple[float, str]] = []  # (monotonic seconds, "ok" | "429" | "5xx") for data requests
    window = {"start": time.monotonic(), "used": 0}
    data_seq = itertools.count(1)
    rng = random.Random(42)
    app = FastAPI(title="fake RotaCerta portal")

    def err(status: int, erro: str, headers: dict | None = None) -> Response:
        return JSONResponse({"erro": erro, "mensagem": "fault injected"}, status_code=status, headers=headers)

    @app.api_route(PREFIX + "/{rest:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def portal_route(rest: str, request: Request) -> Response:
        stats["requests"] += 1
        key = f"{request.method} /{'v2/entregas/{code}' if rest.startswith('v2/entregas/') else rest}"
        stats["by_path"][key] = stats["by_path"].get(key, 0) + 1
        if faults.latency_ms:
            await asyncio.sleep(faults.latency_ms / 1000)
        if faults.down:
            return err(503, "servico_indisponivel")
        portal.now = _now()
        portal.refresh_valid = not faults.refresh_invalid
        is_data = rest.startswith("v2/")
        if is_data:
            n = next(data_seq)
            stats["data_requests"] += 1
            if faults.expire_after and n % faults.expire_after == 0:
                portal.expire_tokens()
                stats["expired"] += 1
            if faults.rate_limit:
                now = time.monotonic()
                if now - window["start"] >= faults.rate_window:
                    window.update(start=now, used=0)
                reset = max(1, round(faults.rate_window - (now - window["start"])))
                window["used"] += 1
                if window["used"] > faults.rate_limit:
                    stats["429"] += 1
                    timeline.append((time.monotonic(), "429"))
                    return err(429, "limite_excedido", {"Retry-After": str(reset), "X-RateLimit-Remaining": "0",
                                                        "X-RateLimit-Limit": str(faults.rate_limit),
                                                        "X-RateLimit-Reset": str(reset)})
                portal.rate_headers = {"X-RateLimit-Limit": str(faults.rate_limit),
                                       "X-RateLimit-Remaining": str(faults.rate_limit - window["used"]),
                                       "X-RateLimit-Reset": str(reset)}
            if faults.every_429 and n % faults.every_429 == 0:
                stats["429"] += 1
                timeline.append((time.monotonic(), "429"))
                return err(429, "limite_excedido", {"Retry-After": f"{faults.retry_after:g}"})
            if faults.rate_5xx and rng.random() < faults.rate_5xx:
                stats["5xx"] += 1
                timeline.append((time.monotonic(), "5xx"))
                return err(rng.choice([500, 503]), "erro_interno")
        if is_data:
            timeline.append((time.monotonic(), "ok"))
            del timeline[:-5000]
        req = httpx.Request(request.method, str(request.url), headers=request.headers.raw, content=await request.body())
        resp = portal(req)
        out = Response(resp.content, status_code=resp.status_code)
        for k, v in resp.headers.multi_items():
            if k.lower() not in ("content-length", "content-encoding"):
                out.headers.append(k, v)
        return out

    # ---- admin ----------------------------------------------------------------------------------
    @app.get("/_admin/state")
    async def state() -> dict:
        by_status: dict[str, int] = {}
        for d in portal.deliveries.values():
            by_status[d["status"]] = by_status.get(d["status"], 0) + 1
        return {"deliveries": len(portal.deliveries), "by_status": by_status, "faults": faults.as_dict(),
                "stats": stats,
                "timeline": [(round(t, 3), k) for t, k in timeline[-2000:]], "now": round(time.monotonic(), 3)}

    @app.post("/_admin/faults")
    async def set_faults(body: dict) -> dict:
        for k, v in body.items():
            if not hasattr(faults, k):
                return JSONResponse({"erro": f"unknown fault {k}"}, status_code=400)
            setattr(faults, k, type(getattr(faults, k))(v))
        return faults.as_dict()

    @app.post("/_admin/advance")
    async def advance(body: dict) -> dict:
        at = _now().isoformat()
        portal.advance(body["code"], body["status"], body.get("tipo", body["status"]), at)
        if body["status"] in ("entregue",):
            portal.deliveries[body["code"]]["entregue_em"] = at
        return {"ok": True, "atualizado_em": at}

    @app.post("/_admin/add_occurrence")
    async def add_occurrence(body: dict) -> dict:
        d = portal.deliveries[body["code"]]
        portal.advance(body["code"], d["status"], body.get("tipo", "tentativa_entrega"), _now().isoformat())
        return {"ok": True, "occurrences": len(d["ocorrencias"])}

    @app.post("/_admin/new_delivery")
    async def new_delivery(body: dict) -> dict:
        d = copy.deepcopy(next(iter(fixture_deliveries().values())))
        now = _now().isoformat()
        code = body.get("code") or f"RCNEW{int(time.time()) % 10**7:07d}"
        occ = {"tipo": "entrega_registrada", "descricao": "Entrega registrada no sistema da transportadora",
               "local": "Unidade Contagem/MG", "ocorrido_em": now}
        d.update(codigo_rastreio=code, status="aguardando_coleta", entregue_em=None, criado_em=now,
                 atualizado_em=now, ocorrencias=[occ], ultima_ocorrencia=dict(occ))
        portal.deliveries[code] = d
        return {"ok": True, "code": code}

    @app.post("/_admin/unknown_field")
    async def unknown_field(body: dict) -> dict:
        d = portal.deliveries[body["code"]]
        d[body["field"]] = body.get("value")
        d["atualizado_em"] = _now().isoformat()
        for occ in d["ocorrencias"][-1:]:
            occ[body["field"] + "_occ"] = body.get("value")
        return {"ok": True}

    @app.post("/_admin/regress")
    async def regress(body: dict) -> dict:
        """Serve an OLDER version of a delivery (atualizado_em moved back): the no-regress guard must hold."""
        d = portal.deliveries[body["code"]]
        ts = datetime.fromisoformat(d["atualizado_em"]) - timedelta(seconds=body.get("seconds", 3600))
        d["atualizado_em"] = ts.isoformat()
        d["status"] = body.get("status", "aguardando_coleta")
        return {"ok": True, "atualizado_em": d["atualizado_em"]}

    @app.post("/_admin/account")
    async def account(body: dict) -> dict:
        portal.account.update(body)
        return portal.account

    return app


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("FAKE_PORT", "8765")))
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    uvicorn.run(create_app(), host=a.host, port=a.port, log_level="warning", date_header=False)


if __name__ == "__main__":
    main()
