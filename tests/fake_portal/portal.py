"""In-memory fake of the RotaCerta portal API, built from the real sanitized fixtures.

Used as an `httpx.MockTransport` handler: `httpx.MockTransport(FakePortal())`.
It implements the behaviour observed on the real portal:
- POST /auth/sessao, /auth/renovar (needs rc_rt cookie), /auth/sair; GET /conta/estado
- GET /v2/entregas with pagina, por_pagina (clamped to 50), atualizado_desde (>=), ordenar
- GET /v2/entregas/{code} = list item + ocorrencias
- 401 {"erro":"token_expirado"} when the bearer token is stale
Faults are injected per request with `fail_next(...)`; every request is recorded in `calls`.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import httpx

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "portal"
PREFIX = "/api/_"
CLIENT_HEADER = "portal-web/3.4.1"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def fixture_deliveries() -> dict[str, dict]:
    """Every distinct real delivery found in the list/detail fixtures, as detail payloads.

    Detail fixtures are used as-is. List items without a detail fixture get
    `ocorrencias = [ultima_ocorrencia]` (the only occurrence the list shows), which keeps
    the real shape. When a code appears in several fixtures the newest version wins.
    """
    out: dict[str, dict] = {}
    for path in sorted(FIXTURES.glob("list_*.json")):
        for item in json.loads(path.read_text(encoding="utf-8"))["itens"]:
            code = item["codigo_rastreio"]
            if code not in out or item["atualizado_em"] > out[code]["atualizado_em"]:
                detail = copy.deepcopy(item)
                detail["ocorrencias"] = [copy.deepcopy(item["ultima_ocorrencia"])]
                out[code] = detail
    for name in ("detail_entregue", "detail_em_rota_entrega"):
        detail = load_fixture(name)
        out[detail["codigo_rastreio"]] = detail
    return out


def _json(status: int, body: object, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers or {})


class FakePortal:
    def __init__(self, deliveries: dict[str, dict] | None = None) -> None:
        self.deliveries = deliveries if deliveries is not None else fixture_deliveries()
        # The portal's "now"; drives token expiry and the Date header.
        self.now = datetime.fromisoformat("2026-12-07T17:12:02-03:00")
        self.token_seq = 0
        self.valid_tokens: set[str] = set()
        self.refresh_valid = True
        self.password = "secret"
        self.account = load_fixture("conta_estado")
        # The fixture's fim_em is a fixed date (2026-12-08 18:00); keep the fake "open for another day" whatever
        # day the tests or the failure demo run on. Tests that need another value set it explicitly.
        self.account["fim_em"] = (datetime.now(timezone(timedelta(hours=-3))) + timedelta(days=1)).isoformat(
            timespec="seconds")
        self.calls: list[httpx.Request] = []
        self.clock: Callable[[], float] | None = None  # optional; fills call_times
        self.call_times: list[float] = []
        self._faults: list[tuple[Callable[[httpx.Request], bool], Callable[[httpx.Request], httpx.Response]]] = []
        self.rate_headers = {"X-RateLimit-Limit": "40", "X-RateLimit-Remaining": "39", "X-RateLimit-Reset": "3"}
        self.list_hook: Callable[[FakePortal, httpx.Request], None] | None = None

    # ---- fault injection -------------------------------------------------
    def fail_next(self, path_contains: str, response: Callable[[httpx.Request], httpx.Response], times: int = 1):
        """Answer the next `times` requests whose path contains `path_contains` with `response`."""
        for _ in range(times):
            self._faults.append((lambda r, p=path_contains: p in r.url.path, response))

    @staticmethod
    def error(status: int, erro: str = "erro_interno") -> Callable[[httpx.Request], httpx.Response]:
        return lambda r: _json(status, {"erro": erro, "mensagem": "x"})

    # ---- data mutation helpers --------------------------------------------
    def advance(self, code: str, status: str, tipo: str, at: str) -> None:
        """Simulate a status change: new occurrence appended, atualizado_em bumped."""
        d = self.deliveries[code]
        occ = {"tipo": tipo, "descricao": f"evento {tipo}", "local": "Unidade X/SP", "ocorrido_em": at}
        d["ocorrencias"].append(occ)
        d["ultima_ocorrencia"] = dict(occ)
        d["status"] = status
        d["atualizado_em"] = at

    # ---- transport handler ---------------------------------------------------
    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.clock:
            self.call_times.append(self.clock())
        for i, (match, resp) in enumerate(self._faults):
            if match(request):
                del self._faults[i]
                r = resp(request)
                if isinstance(r, Exception):
                    raise r
                return r
        path = request.url.path
        assert path.startswith(PREFIX), path
        path = path[len(PREFIX):]
        resp = self._route(request, path)
        resp.headers["Date"] = format_datetime(self.now)
        if path.startswith("/v2/"):
            resp.headers.update(self.rate_headers)
        return resp

    def _route(self, request: httpx.Request, path: str) -> httpx.Response:
        if path == "/auth/sessao" and request.method == "POST":
            body = json.loads(request.content or b"{}")
            if body.get("senha") != self.password:
                return _json(401, {"erro": "credenciais_invalidas", "mensagem": "x"})
            return self._issue_token(set_cookie=True)
        if path == "/auth/renovar" and request.method == "POST":
            if not self.refresh_valid or "rc_rt=" not in request.headers.get("cookie", ""):
                return _json(401, {"erro": "sessao_invalida", "mensagem": "x"})
            return self._issue_token(set_cookie=True)
        if path == "/auth/sair":
            return _json(200, load_fixture("auth_sair"))
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if token not in self.valid_tokens:
            return _json(401, load_fixture("error_token_expirado"))
        if path == "/conta/estado":
            return _json(200, self.account)
        if path == "/v2/entregas":
            if self.list_hook:
                self.list_hook(self, request)
            return self._list(request)
        if path.startswith("/v2/entregas/"):
            code = path.rsplit("/", 1)[1]
            if code not in self.deliveries:
                return _json(404, {"erro": "nao_encontrado", "mensagem": "x"})
            return _json(200, self.deliveries[code])
        return _json(404, {"erro": "nao_encontrado", "mensagem": "x"})

    def _issue_token(self, set_cookie: bool) -> httpx.Response:
        self.token_seq += 1
        token = f"tok{self.token_seq}"
        self.valid_tokens = {token}  # older tokens stop working (like expiry)
        body = {"access_token": token, "expira_em": (self.now + timedelta(minutes=3)).isoformat(), "liberado": True}
        cookie = "rc_rt=refresh; Path=/api/_/auth; HttpOnly; Secure; SameSite=lax"  # like the real portal
        headers = {"Set-Cookie": cookie} if set_cookie else {}
        return _json(200, body, headers)

    def expire_tokens(self) -> None:
        self.valid_tokens = set()

    def _list(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params
        items = [{k: v for k, v in d.items() if k != "ocorrencias"} for d in self.deliveries.values()]
        if "atualizado_desde" in q:
            since = datetime.fromisoformat(q["atualizado_desde"])
            items = [i for i in items if datetime.fromisoformat(i["atualizado_em"]) >= since]
        order = q.get("ordenar", "-criado_em")
        key = order.lstrip("-")
        items.sort(key=lambda i: (datetime.fromisoformat(i[key]), i["codigo_rastreio"]),
                   reverse=order.startswith("-"))
        per = min(int(q.get("por_pagina", 20)), 50)
        page = int(q.get("pagina", 1))
        total = len(items)
        body = {
            "itens": items[(page - 1) * per: page * per],
            "pagina": page,
            "por_pagina": per,
            "total": total,
            "total_paginas": (total + per - 1) // per,
        }
        return _json(200, body)

    # ---- assertions helpers ----------------------------------------------------
    def paths(self) -> list[str]:
        return [r.url.path[len(PREFIX):] for r in self.calls]

    def detail_calls(self) -> list[str]:
        return [p.rsplit("/", 1)[1] for p in self.paths() if p.startswith("/v2/entregas/")]
