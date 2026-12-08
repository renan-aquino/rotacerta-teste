# ruff: noqa  -- one-off discovery script, kept as evidence of how the portal was probed (README, section 4)
"""Polite discovery probe for the RotaCerta portal.

Usage: python probe.py step1|step2   (creds from env / ../../.env; never printed)
Every request goes through call(): counts, sleeps >= 1 s, logs status+headers
(never cookie/token values) to out/log.jsonl, and persists the counter in out/count.txt.
"""
import json
import os
import pathlib
import re
import sys
import time

import httpx

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / "tools/probe/out"
FIX = ROOT / "tests/fixtures/portal"
OUT.mkdir(parents=True, exist_ok=True); FIX.mkdir(parents=True, exist_ok=True)

for line in (ROOT / ".env").read_text().splitlines():
    if "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1); os.environ.setdefault(k.strip(), v.strip().strip('"\''))
BASE = os.environ["ROTACERTA_BASE_URL"].rstrip("/")
HDR = {"X-RC-Client": "portal-web/3.4.1", "Accept": "application/json"}
CNT = OUT / "count.txt"
state = OUT / "session.json"  # token kept only in git-ignored out/

def count():
    return int(CNT.read_text()) if CNT.exists() else 0

c = httpx.Client(base_url=BASE, timeout=30, headers=HDR)
token = None
last = 0.0

def sanitize(o):
    if isinstance(o, dict):
        return {k: ("<redacted>" if k in ("access_token", "refresh_token", "token", "senha", "login", "envio_link") else sanitize(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [sanitize(x) for x in o]
    return o

def call(method, path, name=None, save=None, **kw):
    global last
    wait = 1.2 - (time.time() - last)
    if wait > 0: time.sleep(wait)
    h = dict(kw.pop("headers", {}))
    if token: h["Authorization"] = f"Bearer {token}"
    t0 = time.time()
    r = c.request(method, f"/api/_{path}", headers=h, **kw)
    last = time.time()
    CNT.write_text(str(count() + 1))
    keep = {k: v for k, v in r.headers.items() if k.lower() not in ("set-cookie", "authorization")}
    cookies = [re.split("=", s, 1)[0] + " | flags: " + "; ".join(p.strip() for p in s.split(";")[1:]) for s in r.headers.get_list("set-cookie")]
    try: body = r.json()
    except Exception: body = None
    with open(OUT / "log.jsonl", "a") as f:
        f.write(json.dumps({"ts": time.strftime("%H:%M:%S"), "m": method, "p": path, "q": str(kw.get("params")), "status": r.status_code, "ms": int((last - t0) * 1000), "headers": keep, "set_cookie_names_flags": cookies, "bytes": len(r.content)}) + "\n")
    print(f"#{count()} {method} {path} {kw.get('params') or ''} -> {r.status_code} {int((last-t0)*1000)}ms")
    if save and body is not None:
        (FIX / save).write_text(json.dumps(sanitize(body), ensure_ascii=False, indent=2))
    return r, body

def login():
    global token
    r, b = call("POST", "/auth/sessao", save="auth_login.json",
                json={"login": os.environ["ROTACERTA_USER"], "senha": os.environ["ROTACERTA_PASSWORD"]})
    if r.status_code == 200 and b: token = b.get("access_token")
    return r

def shape(b):
    return {k: (v if not isinstance(v, (list, dict)) else type(v).__name__ + (f"[{len(v)}]" if isinstance(v, list) else "")) for k, v in (b or {}).items()}

def step2():
    login()
    call("GET", "/conta/estado")
    for attempt in range(3):  # a 500 was seen once here; retry politely and record
        r, A = call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 20, "ordenar": "-atualizado_em"}, save="list_sorted_updated.json" if attempt else "error_500_sorted_updated.json")
        if r.status_code == 200: break
        time.sleep(5)
    if r.status_code != 200: sys.exit("still failing, stop")
    (OUT / "snapA.json").write_text(json.dumps({x["codigo_rastreio"]: x["atualizado_em"] for x in A["itens"]}))
    print("A top updated:", [x["atualizado_em"] for x in A["itens"][:3]], A["total"])
    call("GET", "/v2/entregas", params={"pagina": 2, "por_pagina": 20, "ordenar": "-criado_em"}, save="list_page2.json")
    call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 100}, save=None)
    r, b = call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 200})
    print("200 ->", shape(b), len((b or {}).get("itens", [])))
    r, F = call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 5, "status": "em_rota_entrega"}, save="list_filtered_status.json")
    print("status filter total", F["total"], {x["status"] for x in F["itens"]})
    since = A["itens"][min(4, len(A["itens"]) - 1)]["atualizado_em"]
    r, S = call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 20, "atualizado_desde": since, "ordenar": "-atualizado_em"}, save="list_since.json")
    print("since", since, "->", r.status_code, S and S.get("total"))
    r, S2 = call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 5, "atualizado_desde": "2026-12-07", "ordenar": "atualizado_em"}, save="list_since_dateonly_asc.json")
    print("since date-only asc ->", r.status_code, S2 and S2.get("total"), S2 and [x["atualizado_em"] for x in S2["itens"]])
    call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 5, "uf_destino": "SP"}, save=None)
    r, bb = call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 5, "busca": A["itens"][0]["nota_fiscal"]}, save=None)
    print("busca total", bb and bb.get("total"))
    last = F and None
    r, L = call("GET", "/v2/entregas", params={"pagina": 145, "por_pagina": 20, "ordenar": "criado_em"}, save=None)
    print("page145 asc", L and L.get("total_paginas"), L and len(L["itens"]))
    # details: one in progress, one delivered
    r, C = call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 3, "status": "entregue"})
    codes = [F["itens"][0]["codigo_rastreio"], C["itens"][0]["codigo_rastreio"]]
    call("GET", f"/v2/entregas/{codes[0]}", save="detail_em_rota_entrega.json")
    r, D = call("GET", f"/v2/entregas/{codes[1]}", save="detail_entregue.json")
    print("detail keys", sorted(D.keys()), "n occ", len(D.get("ocorrencias", [])))
    # token expiry: wait past expira_em, call with the expired token (natural expiry signature)
    print("waiting for access token to expire...")
    time.sleep(185)
    r, e = call("GET", "/v2/painel/resumo", save="error_token_expirado.json")
    print("expired call ->", r.status_code, e)
    r, n = call("POST", "/auth/renovar", save="auth_renovar.json")
    print("renovar ->", r.status_code, n and sorted(n.keys()), n and n.get("expira_em"))
    global token
    if r.status_code == 200: token = n["access_token"]
    # snapshot B ~4 min after A
    r, B = call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 20, "ordenar": "-atualizado_em"}, save="list_sorted_updated_B.json")
    a = json.loads((OUT / "snapA.json").read_text())
    bnow = {x["codigo_rastreio"]: x["atualizado_em"] for x in B["itens"]}
    print("B total", B["total"], "new in top20:", len(set(bnow) - set(a)), "changed:", sum(1 for k in bnow if k in a and a[k] != bnow[k]))
    print("B top", [x["atualizado_em"] for x in B["itens"][:3]])
    call("GET", "/v2/painel/resumo", save="painel_resumo_B.json")
    call("POST", "/auth/sair", save="auth_sair.json")

def retry(*a, **k):
    for i in range(4):
        r, b = call(*a, **k)
        if r.status_code < 500: return r, b
        time.sleep(4)
    return r, b

def step3():
    login()
    r, P2 = retry("GET", "/v2/entregas", params={"pagina": 2, "por_pagina": 20, "ordenar": "-criado_em"}, save="list_page2.json")
    retry("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 5, "uf_destino": "SP"}, save="list_filtered_uf.json")
    retry("GET", "/v2/painel/resumo", save="painel_resumo_B.json")
    a = json.loads((OUT / "snapA.json").read_text())
    r, S = retry("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 50, "atualizado_desde": "2026-12-07T17:05:00-03:00", "ordenar": "atualizado_em"}, save="list_since_asc.json")
    print("since total", S["total"], "returned", len(S["itens"]))
    upd = [x for x in S["itens"] if x["codigo_rastreio"] in a]
    print("items seen in snapshot A:", len(upd), "with changed atualizado_em:", sum(1 for x in upd if x["atualizado_em"] != a[x["codigo_rastreio"]]))
    for x in S["itens"]:
        if x["codigo_rastreio"] in a and x["atualizado_em"] != a[x["codigo_rastreio"]]:
            print("CHANGED", x["codigo_rastreio"], a[x["codigo_rastreio"]], "->", x["atualizado_em"], x["status"], "criado", x["criado_em"])
    t = S["itens"][0]["atualizado_em"]
    r, E = retry("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 5, "atualizado_desde": t, "ordenar": "atualizado_em"})
    print("boundary: since=oldest returned first == oldest?", E["itens"][0]["atualizado_em"] == t, E["total"])
    call("POST", "/auth/sair")

if __name__ == "__main__":
    step = sys.argv[1]
    if step == "step2": step2()
    if step == "step3": step3()
    if step == "step1":
        login()
        call("GET", "/conta/estado", save="conta_estado.json")
        call("GET", "/v2/painel/resumo", save="painel_resumo.json")
        r, b = call("GET", "/v2/entregas", params={"pagina": 1, "por_pagina": 20, "ordenar": "-criado_em"}, save="list_page1.json")
        print({k: (v if not isinstance(v, list) else f"list[{len(v)}]") for k, v in (b or {}).items()})
        print(sorted((b["itens"][0] if b and b.get("itens") else {}).keys()))
