# Espelho local do portal RotaCerta (coletor + PostgreSQL + interface web)

📖 **Documentação completa (em inglês):** <https://rotacerta-docs.vercel.app/>: guia de início, arquitetura, motor de sincronização, resiliência, referência da API, solução de problemas e decisões técnicas.

## 1. Visão geral

O portal RotaCerta (Portal do Embarcador) não tem API pública nem documentação. Esta solução roda na minha máquina e tem três partes:

- **Coletor** (Python, assíncrono): entra no portal, preenche todas as entregas (cerca de 2.950) a partir da lista em ~2 min, completa o histórico de ocorrências em segundo plano e, desde o início, busca só o que mudou a cada ~30 s, com uma varredura de reconciliação de 30 em 30 min como rede de segurança.
- **PostgreSQL 16**: uma linha por entrega (`codigo_rastreio` é a chave), histórico completo de ocorrências e o JSON original do portal.
- **API de leitura + interface web** (FastAPI + React/TypeScript): lista com filtro por status, busca e paginação; detalhe com a linha do tempo de ocorrências; um selo mostra a saúde e a idade dos dados. A interface lê **só o nosso banco**, nunca o portal.

```
                 ┌──────────────────────────── máquina local ────────────────────────────┐
 Portal real     │  ┌───────────┐  upsert + histórico   ┌──────────────┐   SQL   ┌───────┐ │  navegador
 (HTTPS, 40 req  │  │ coletor   │ ────────────────────▶ │ PostgreSQL16 │ ◀────── │  API  │ │ ◀────────
  por minuto) ◀──┼──│ login/token, throttle, retry,     │ deliveries   │         │FastAPI│ │ http://localhost:8000
                 │  │ breaker, watermark, varredura     │ occurrences  │         │ + UI  │ │ (UI em /, API em /api)
                 │  └───────────┘                       │ sync_state   │         └───────┘ │
                 │        └─ batimento (heartbeat) em sync_state ─────────▶ /api/sync/status│
                 └─────────────────────────────────────────────────────────────────────────┘
```

Estado honesto do que foi provado, em uma frase: a carga inicial real terminou e a paridade com o portal real (lista inteira e amostra de 20 detalhes) deu **0 diferenças**; os cenários de falha foram provados contra um portal falso, nunca contra o real; e os dois caminhos de execução, Docker Compose e nativo, foram testados e funcionam (ver seção 2).

## 2. Como executar do zero

### Pré-requisitos
- Docker com Docker Compose v2 (caminho principal), **ou** Python 3.10+ e Node 20.19+ (caminho nativo, abaixo).
- Um login do portal (variáveis `ROTACERTA_USER` e `ROTACERTA_PASSWORD`). Nada de credencial vai no código nem no git.

### Com Docker Compose
```bash
cp .env.example .env          # depois edite .env: preencha ROTACERTA_USER e ROTACERTA_PASSWORD
docker compose up --build     # sobe db, coletor e API; a carga inicial começa sozinha
```
- Interface: <http://localhost:8000/> (porta publicada só em `127.0.0.1`; a API serve a UI; as rotas usam `HashRouter`, por exemplo `http://localhost:8000/#/entregas/<CODIGO>`).
- Documentação da API: <http://localhost:8000/api/docs> · estado da sincronização: <http://localhost:8000/api/sync/status> · saúde: <http://localhost:8000/healthz>.
- **Logs do coletor:** `docker compose logs -f collector` (uma linha por evento; cada página da carga mostra `total=` com quantas entregas ainda faltam, como barra de progresso).
- O `cp .env.example .env` é obrigatório antes do `docker compose up`.

### Alternativa nativa (sem Docker)
A partir da raiz do repositório:
```bash
python3 -m venv .venv && .venv/bin/pip install -e "backend[dev]"        # dependências com versão fixa
cp .env.example .env                                                   # preencha ROTACERTA_USER / ROTACERTA_PASSWORD
(cd ui && npm ci && npm run build)                                     # gera ui/dist, servido pela API em /

export DATABASE_URL="$(.venv/bin/python scripts/dev_db.py)"            # PostgreSQL 16 embutido (pgserver) em .pgdata/
mkdir -p .run
PYTHONPATH=backend nohup .venv/bin/python -m app.collector.main > .run/collector.log 2>&1 & echo $! > .run/collector.pid   # coletor (lê o .env)
PYTHONPATH=backend .venv/bin/python -m uvicorn app.api.main:app --port 8000                  # API + UI
tail -f .run/collector.log                                             # logs do coletor (em outro terminal)
```
Parada limpa do coletor: `kill -TERM "$(cat .run/collector.pid)"` (retoma da marca-d'água na próxima subida). Só um coletor roda por banco (trava de aconselhamento do Postgres).

### Aviso operacional: os dados ficam no banco local
O `fim_em` do portal é **2026-12-08 18:00 (-03)**. O coletor trata esse horário só como informação: ele só para quando o próprio portal diz `encerrado=true` ou recusa os dados (403, ou 401 logo depois de um login novo). Nesse caso o estado vira `portal_closed`, o coletor confere a conta a cada 90 s e **volta a sincronizar sozinho** se o acesso for reaberto (por exemplo, para a demonstração). Enquanto o portal estiver fechado, o banco local é a **única cópia** dos dados e a interface continua funcionando sem o portal. Portanto **`docker compose down -v` (apaga o volume `pgdata`) e apagar a pasta `.pgdata/` (caminho nativo) destroem os dados**. Para um backup no caminho nativo: `pg_dump "$DATABASE_URL" > backup.sql`, usando o binário que vem com o pgserver (`.venv/lib/python3.*/site-packages/pgserver/pginstall/bin/pg_dump`).

O coletor aplica todos os `db/migrations/*.sql` (001 e depois 002) ao subir. Eles são idempotentes e aditivos (`IF NOT EXISTS`), então um banco criado antes da 002 ganha a coluna `history_complete` (todas as linhas existentes como `true`) na próxima subida do coletor.

### Tempo da carga inicial (preenchimento pela lista + histórico em segundo plano)
O portal permite **40 requisições por minuto por conta**. A primeira versão buscava o detalhe de cada entrega já na carga: ~3.450 requisições, **94 min medidos**, e uma mudança feita durante a carga só aparecia no fim. Isso foi corrigido (decisão 8 na seção 3). O item da lista traz todos os campos da entrega: comparei ~2.900 detalhes reais com a lista e encontrei 0 diferenças. Só o histórico completo de ocorrências exige o detalhe. Por isso, partindo do zero:
1. **~2 min:** cerca de 60 páginas da lista gravam **todas** as entregas com status e campos atuais. Cada uma fica marcada com `history_complete = false`.
2. **Ao vivo desde então:** o ciclo de ~30 s continua igual. Uma entrega nova ou alterada tem o detalhe buscado **na hora**, com histórico completo. Uma mudança provocada durante a demonstração aparece em ~1 min (o atraso de publicação do portal mais um ciclo), mesmo com o histórico ainda em carga.
3. **Histórico em segundo plano:** depois de cada ciclo, no máximo 12 detalhes das entregas ainda incompletas, da mais recente para a mais antiga. Isso mantém o coletor em ~75 % da cota (~29 req/min) e leva **cerca de 2 h** para ~2.950 entregas (`BACKFILL_PER_CYCLE=16` faz em ~95 min, usando ~90 % da cota). O progresso aparece no selo da interface ("históricos: N pendentes"), em `/api/sync/status` → `backfill.pending` e no log (`backfill details=12 … pending=…`). No detalhe de uma entrega ainda incompleta aparece "Histórico completo sendo carregado…".

O mesmo vale para um coletor que ficou dias desligado: se há mais de 100 itens para trás, ele atualiza as linhas pela lista e completa os históricos depois.

## 3. Arquitetura e decisões técnicas (e por quê)

| # | Decisão | Por quê |
|---|---|---|
| 001 | Python 3.12, FastAPI, httpx assíncrono, **psycopg 3 com SQL puro** (sem ORM), PostgreSQL 16, React + TypeScript (Vite), Docker Compose | O difícil do problema são dois comandos SQL (upsert que nunca regride, troca do conjunto de ocorrências); em SQL puro eu consigo ler em voz alta na entrevista. Menos camadas para explicar |
| 002 | **Paginação por cursor** em `atualizado_desde` + `ordenar=atualizado_em`, sempre página 1; carga inicial e atualização incremental são **o mesmo laço**; varredura de reconciliação separada | Paginação por offset pula linhas quando algo muda durante a leitura. Com o cursor, retomar após queda é simplesmente recomeçar da marca-d'água |
| 003 | Ocorrências guardadas como **conjunto substituído por entrega** (`PK (tracking_code, seq)`), na mesma transação do upsert | O portal não dá id de ocorrência; chave natural não representa correção nem remoção. Assim o banco é espelho exato do histórico mais recente |
| 004 | Throttle (token bucket 2 req/s) + guarda pelo cabeçalho `X-RateLimit-Remaining` + tratamento de 429 + 6 tentativas com *backoff* com jitter + disjuntor + renovação de sessão com *single-flight* | Ser bom cliente e sobreviver a ~15–23 % de 5xx aleatórios, sem saber de antemão o tamanho da janela do limite |
| 005 | Colunas tipadas (`numeric`, `timestamptz`, `date`) **mais** o JSON original em `raw jsonb` | Campo novo no portal não quebra a ingestão nem se perde; valores monetários exatos |
| 006 | A interface lê **apenas o PostgreSQL** (teste garante que `app.api` não importa `app.collector`) | Funciona com o portal fora do ar e depois do fechamento; abrir a UI não gera tráfego no portal |
| 007 | Um único pacote `backend/app` com dois pontos de entrada e uma imagem Docker | Menos peças para explicar; só `config.py` e `db.py` são compartilhados |
| 008 | **Preenchimento pela lista + histórico em segundo plano**: com mais de 100 itens atrás do cursor, as linhas vêm do item da lista (`history_complete = false`); depois de cada ciclo, no máximo 12 detalhes completam os históricos, do mais novo para o mais antigo | A carga pelo detalhe levava 94 min e escondia mudanças ao vivo; a lista traz todos os campos (0 diferenças em ~2.900). Mesmo cursor e mesma marca-d'água: retomar depois de `kill -9` continua trivial |

Estrutura: `backend/app/collector/{client,parse,store,sync,main}.py`, `backend/app/api/{main,queries,schemas}.py`, `db/migrations/{001_init,002_history_complete}.sql`, `ui/src/`, `tests/`, `tools/parity_check.py`.

Invariantes que o código garante: uma linha por código de rastreio; o estado mais recente vence (nunca regride para `atualizado_em` mais antigo); histórico de ocorrências completo; status gravado como veio; escritas idempotentes; marca-d'água só avança **depois** do commit; campo desconhecido não derruba a ingestão.

## 4. Como descobri o funcionamento do portal

O portal é uma SPA em React, então um `curl` na página devolve uma casca vazia; a informação está no *bundle* JavaScript. Baixei o `/assets/index-*.js` (700 KB) uma vez e li em vez de adivinhar. O *wrapper* de `fetch` mostrou que toda chamada vai para `/api/_<caminho>` com o cabeçalho `X-RC-Client: portal-web/3.4.1` e um `Authorization: Bearer`; mostrou também a máquina de estados de autenticação (login em `POST /auth/sessao`; 401 com erro `token_expirado` dispara `POST /auth/renovar` e uma repetição; 503 `text/html` é manutenção). A tela de lista monta a consulta com `pagina, por_pagina, busca, status, uf_destino, atualizado_desde, ordenar`, e foi daí que veio a pista do filtro `atualizado_desde`.

Escrevi uma sonda pequena (`tools/probe/probe.py`: espera ≥ 1,2 s entre chamadas, conta as requisições e nunca registra tokens) e repliquei o que a interface faz. **O bundle só dava pistas, e a API real contradisse duas delas**: eu tinha lido "sessão só por cookie" e que `/auth/sessao` era uma "checagem de sessão". Na verdade a autenticação é um cookie de renovação (8 h) **mais** um token Bearer de **3 minutos**, e `/auth/sessao` é o próprio login. Também achei, só na API viva: `por_pagina` é limitado silenciosamente a 50; a lista só traz `ultima_ocorrencia` (o histórico completo está no detalhe); uns 20 % das chamadas de dados falham com 500/503 aleatórios mesmo com pedido válido; e os dados estão vivos (mudanças a cada minuto). Comparei dois retratos com ~4 min de intervalo e os contadores de `/painel/resumo` para entender o movimento. Na descoberta usei **35 requisições**. Duas conclusões minhas da descoberta estavam erradas e foram corrigidas na carga real: a janela do limite não é de 2–4 s e sim de **~60 s** (40 req/min), o que só apareceu quando passei de 35 requisições.

| Achado | Evidência / confiança |
|---|---|
| Login `POST /api/_/auth/sessao` → `access_token` (3 min) + cookie `rc_rt` (8 h); renovação `POST /auth/renovar`; expirou = 401 `token_expirado` | resposta real; confirmado |
| Lista `GET /v2/entregas` com `pagina`, `por_pagina` (máx. 50), `status`, `busca`, `atualizado_desde` (inclusivo, 1 s de precisão), `ordenar` | bundle + API; confirmado |
| Detalhe `GET /v2/entregas/{codigo}` = item da lista + `ocorrencias[]` (sem id de ocorrência) | fixtures reais; confirmado |
| Limite 40 req/min por conta; cabeçalhos `X-RateLimit-Limit/Remaining/Reset`; janela ~60 s | carga real (`Reset=52` com `Remaining=5`); confirmado. 429 e `Retry-After` nunca observados (não provoquei, por regra) |
| 5xx aleatórios (`erro_interno`, `servico_indisponivel`) em 15–23 % das chamadas; repetir resolve | logs reais; confirmado |
| Status: `aguardando_coleta, coletada, em_transferencia, em_rota_entrega, entregue, ocorrencia, devolvida, cancelada` | `painel/resumo` e dados reais (`ocorrencia` existe de fato) |
| Uma mudança só aparece na lista 30–90 s depois do `atualizado_em` carimbado | medição passiva no portal real; confirmado |
| `GET /conta/estado` traz `fim_em` = 2026-12-08 18:00 -03 e `encerrado` | resposta real; confirmado. O coletor só para com `encerrado=true` ou recusa real dos dados; `fim_em` é informativo |

## 5. Como a solução lida com cada problema

**Sessão** (`backend/app/collector/client.py`: `_ensure_token`, `_renew`, `_login`, `_recover_session`). Login uma vez, renovação proativa 30 s antes de o token de 3 min expirar e reativa em 401 `token_expirado` (renova e repete a chamada uma única vez). Se a renovação falha ou vem outro 401, faz login completo e repete uma vez. Há *single-flight* (um `asyncio.Lock` com contador de geração do token), então chamadas concorrentes não disparam várias renovações. Credencial errada não entra em laço: espera 5 min. Na carga real houve 34 renovações, 1 login e 4 `token_expirado` espontâneos, todos tratados.

**Limite de requisições** (`client.py`: `RateLimiter`, `_apply_rate_headers`, `_on_429`). Balde de tokens de 2 req/s com concorrência 3 para detalhes, e, principalmente, obediência ao servidor: se `X-RateLimit-Remaining ≤ 5`, tudo pausa até `Reset`. Esse mecanismo é o que segura a taxa em ~0,75 req/s na prática (40/min). Em 429 espera `Retry-After` (ou `Reset + 1 s`, ou 10 s) e reduz a taxa pela metade, voltando após 5 min limpos. Resultado real: **0 respostas 429** em ~3.570 requisições, com 64 pausas da guarda. O tratamento de 429 só foi exercitado contra o portal falso.

**Falhas, lentidão e indisponibilidade** (`client.py`: `_request`, `CircuitBreaker`; `main.py`: `Collector.step`). *Timeouts* (conexão 5 s, leitura 20 s); 500/502/503/504, timeouts e quedas de conexão têm até **6 tentativas** com *backoff* de jitter completo. Se uma requisição esgota as tentativas, a marca-d'água não avança e o ciclo seguinte repete. Com **10 falhas seguidas** o **disjuntor** abre por 30 s, depois faz uma sonda (meio-aberto); cada falha dobra a espera até 5 min. Enquanto está aberto, o estado fica `degraded` (selo na interface; os dados antigos continuam sendo servidos) e volta a `ok` sozinho quando a sonda funciona. Na carga real: ~550 retentativas (~15 %), todas resolvidas, nenhuma esgotada, disjuntor sempre fechado. Queda total do portal, 429, sessão expirada e `kill -9` foram provados no portal falso (cenários S5–S10).

**Duplicidade** (`backend/app/collector/store.py`: `UPSERT_DELIVERY`, `write_delivery`; `db/migrations/001_init.sql`). `tracking_code` é chave primária; o `INSERT ... ON CONFLICT DO UPDATE` só se aplica se `excluded.portal_updated_at >= deliveries.portal_updated_at` (um payload antigo nunca sobrescreve um novo). As ocorrências são apagadas e reinseridas na mesma transação e **só se o upsert valeu**. Escrever a mesma coisa duas vezes dá o mesmo resultado. Medido no banco real: 2.953 linhas = 2.953 códigos distintos.

**Carga a partir do zero** (`sync.py`: modo `fill` de `run_incremental`, `run_backfill`; `store.py`: `UPSERT_FROM_LIST`; `db/migrations/002_history_complete.sql`). Se a primeira página do ciclo informa mais de 100 itens atrás do cursor, o ciclo grava as linhas direto dos itens da lista (mesma guarda de não regressão, mas com `>` estrito, para não "reabrir" um histórico completo) e não mexe nas ocorrências. Depois de cada ciclo que chegou ao fim do feed, o *backfill* busca no máximo 12 detalhes de linhas com `history_complete = false`, da mais recente para a mais antiga, e grava pelo caminho normal do detalhe. Esse caminho troca o conjunto de ocorrências e marca `history_complete = true`. A sondagem sempre roda antes, então o *backfill* nunca a atrasa. A fila é só um predicado no banco, então `kill -9` em qualquer ponto é seguro.

**Atualização incremental e varredura** (`backend/app/collector/sync.py`: `run_incremental`, `run_sweep`). A cada ciclo (~30 s ±10 %), pede `atualizado_desde = marca-d'água − 300 s`, `ordenar=atualizado_em`, 50 por página, sempre página 1, e avança o cursor para o maior `atualizado_em` da página. O detalhe só é buscado para entregas novas ou cujo `atualizado_em` difere do banco. A marca-d'água é gravada **depois do commit** da página, então uma queda no meio apenas refaz a página. A carga inicial é o mesmo laço, partindo sem cursor. A sobreposição foi de 120 s para **300 s** depois que a medição mostrou que o portal publica mudanças 30–90 s atrasado (o custo são alguns itens de lista a mais por ciclo, sem requisições de detalhe extras). A **varredura de reconciliação** roda ao subir o coletor e a cada 30 min (depois de um preenchimento pela lista, ela espera um intervalo, porque a lista inteira acabou de ser lida): percorre `ordenar=criado_em` (estável diante de atualizações e inserções), rebusca qualquer entrega cujo item da lista difere do que guardamos, e marca `missing_since` nos códigos ausentes, **sem nunca apagar**. Depois da carga real: `portal_total=2948 db_total=2948 refetched=5 missing_flagged=0`.

**Portal fechado** (`main.py`: `check_account`, `closed`; `client.py`: `AccessRefused`). Só o portal decide: `encerrado=true`, um 403 nos dados ou um 401 logo depois de renovar ou relogar levam a `portal_closed`. Nesse estado o coletor faz logout uma vez, confere `/conta/estado` a cada 90 s e retoma sozinho quando o acesso volta. Se `fim_em` passou e `encerrado=false`, ele registra um aviso uma única vez e continua sincronizando.

**Erros que não são do portal** (`main.py`: `step`, `reconnect`, `connect_with_retry`). Na subida, a conexão com o banco é tentada de novo com espera crescente por até 60 s. Se a conexão cai no meio de um ciclo (`OperationalError`/`InterfaceError`), o coletor registra o erro, fica `degraded`, reabre a conexão, retoma a trava de coletor único e continua. A página interrompida é refeita a partir da marca-d'água. Qualquer outra exceção (bug, resposta malformada) vira uma linha de log com tipo, mensagem e `arquivo:linha`, estado `degraded` e espera de poll × 2ⁿ (máx. 5 min). O laço só termina com SIGTERM/SIGINT.

**Frescor medido.** Uma mudança aparece no banco local ~**1 min** depois de carimbada no portal (mediana 50 s, máx. 95 s em 21 mudanças observadas passivamente). Isso é o atraso de publicação do próprio portal (30–90 s) mais, no máximo, o ciclo de 30 s do coletor; a interface ainda consulta a API a cada 15 s. O selo mostra a última sincronização.

## 6. Como testar

```bash
cd backend
../.venv/bin/pytest -q                                   # unitários + componente + API: 110 passam (system fica de fora)
../.venv/bin/pytest -q ../tests/collector/test_main.py   # um arquivo só (o pytest.ini da raiz fornece a configuração)
../.venv/bin/ruff check . ../tests ../scripts ../tools            # lint
cd ../ui && npm run build && npm test                    # type-check + build; 8 testes vitest
cd ../backend && ../.venv/bin/pytest -m system ../tests/system -v   # 16 cenários de sistema (portal falso), ~5 min
```
- Os testes usam fixtures reais e sanitizadas (`tests/fixtures/portal/`) e um PostgreSQL embutido separado (`.pgdata-test/`), nunca o banco real.
- **Portal falso com falhas** (`tests/fake_portal/server.py`; nunca injetamos falha no portal real). Subir e provocar:
  ```bash
  PYTHONPATH=. FAKE_DELIVERIES=300 .venv/bin/python -m tests.fake_portal.server --port 8765
  # aponte o coletor para ele: ROTACERTA_BASE_URL=http://127.0.0.1:8765 ROTACERTA_USER=u ROTACERTA_PASSWORD=secret
  curl -X POST localhost:8765/_admin/faults -H 'content-type: application/json' -d '{"down":true}'     # portal fora do ar
  curl -X POST localhost:8765/_admin/faults -H 'content-type: application/json' -d '{"rate_5xx":0.3}'   # 30 % de 5xx
  curl -X POST localhost:8765/_admin/new_delivery -H 'content-type: application/json' -d '{}'          # nova entrega
  ```
  Chaves aceitas: `every_429`, `retry_after`, `rate_5xx`, `latency_ms`, `expire_after`, `refresh_invalid`, `down`. Os cenários S1–S13 estão em `tests/system/test_scenarios.py` (todos passam; S13 = carga do zero pela lista + histórico em segundo plano com mudança ao vivo).
- **Paridade portal × banco** (`tools/parity_check.py`): compara contagem por status, códigos faltando/sobrando e **todas** as colunas de cada entrega; com `--sample N` busca N detalhes e compara a lista de ocorrências (quantidade, ordem, conteúdo). Mudanças "em voo" (o portal mudou depois da última sincronização) são rechecadas uma vez.
  ```bash
  PYTHONPATH=backend .venv/bin/python tools/parity_check.py --list-only     # só a lista (~70 requisições, ~3 min)
  PYTHONPATH=backend .venv/bin/python tools/parity_check.py --sample 20     # + 20 detalhes (~100 requisições)
  ```
  Usa o mesmo cliente do coletor (mesma renovação de sessão e mesmo limite), a 0,5 req/s, e divide a cota de 40/min com o coletor.

### Resultados reais (portal de verdade)
| Item | Resultado |
|---|---|
| Carga inicial (primeira versão, detalhe por entrega) | 17:40 → 19:14 (-03), `deliveries=2947`, 3.447 requisições na carga; 3.574 na execução toda |
| Taxa e erros | ~0,75 req/s; ~15 % de 5xx transitórios (550 retentativas), todos recuperados; **0 × 429**; 4 `token_expirado` tratados |
| Varredura pós-carga | `portal_total=2948 == db_total=2948`, 0 marcadas como ausentes |
| Paridade, só lista | **PASS**: 2.949 = 2.949, 0 diferenças em todas as colunas |
| Paridade, amostra de 20 detalhes | **PASS**: 0 diferenças, inclusive nas listas de ocorrências |
| Mudança ao vivo | refletida em ~1 min (portal publica com 30–90 s de atraso + ciclo ≤ 30 s) |
| Falhas (429, 5xx, timeout, sessão, queda, `kill -9`, campo desconhecido) e carga do zero pela lista | 16 cenários de sistema passam no portal falso |

## 7. O que ficou de fora e o que eu faria com mais tempo

- **Do zero, o histórico completo leva ~2 h.** Os campos de todas as entregas ficam prontos em ~2 min e as mudanças ao vivo em ~1 min, mas as ocorrências antigas chegam aos poucos, para respeitar a cota. Com mais cota, bastaria subir `BACKFILL_PER_CYCLE`.
- **Paridade de ocorrências só em 20 entregas reais.** A lista inteira bate em todas as colunas, mas comparar o histórico de todas as ~2.950 entregas custaria ~75 min de cota; no portal falso comparo todos os detalhes.
- **Falhas provadas só no portal falso.** Por regra, não provoquei 429, queda ou latência no portal real; no real só vi 5xx espontâneos e `token_expirado`. O formato real do 429 e do `Retry-After` continua desconhecido (o código aceita vários formatos).
- **Busca sem acento.** A busca é `ILIKE` em código, nota fiscal e destinatário: ignora maiúsculas, mas **não** acentos ("Sao" não acha "São"). Faria com `unaccent` e um índice `pg_trgm`.
- **Atualização por polling.** A interface consulta a API a cada 15 s e o coletor o portal a cada ~30 s; empurrar mudanças (SSE alimentado por `LISTEN/NOTIFY`) seria melhor.
- **Remoções.** Nunca observei entrega sumir; a varredura só marca `missing_since` (não apaga). Falta um filtro na interface para esse caso.
- **Edições que não alteram `atualizado_em`** nunca foram observadas; se existirem, ficam defasadas até 30 min (próxima varredura).
- Sem Alembic (dois arquivos SQL idempotentes e aditivos), sem autenticação na nossa interface (app local), sem backup automático (`pg_dump` agendado), sem CI, sem métricas Prometheus e sem teste Playwright (a interface foi verificada manualmente e com 8 testes vitest).
- Comportamento real de **sessões simultâneas** (login novo invalida o token anterior?) não foi verificado no portal real; a ferramenta de paridade usa sessão própria.

## 8. Uso de IA

Usei IA (Claude Code, com agentes por fase: descoberta, arquitetura, coletor, API, UI, QA, documentação) para planejar, escrever código e testes e revisar. O que importa: a IA errou várias vezes e eu/os testes pegamos. Exemplos: as dicas do bundle contradisseram a API viva; o primeiro desenho paginava por offset (pula linhas); a janela do limite foi lida como 2–4 s; o coletor quebrava com traceback ao parar na varredura; o estado do selo piscava `ok` durante uma queda; faltava `.dockerignore`. A revisão independente final achou mais três: o coletor se desligava sozinho quando o relógio local passava de `fim_em` (mesmo com o portal aberto); a carga do zero escondia mudanças ao vivo por ~90 min (resolvido com o preenchimento pela lista, decisão 8); e uma queda do banco derrubava o processo. Mantive durante o desenvolvimento um registro de cada correção (o que foi pedido, o que a IA produziu, o problema, como notei e a correção); posso detalhar cada caso na conversa.

## 9. Segurança

- Nenhuma credencial no código, nas fixtures, nos logs ou na documentação: `ROTACERTA_USER`, `ROTACERTA_PASSWORD` e `ROTACERTA_BASE_URL` vêm de variáveis de ambiente ou do `.env` (no `.gitignore`); `.env.example` traz só nomes e valores neutros. Os campos de senha são `SecretStr`; tokens e cookies não são registrados (verificado: `grep -ciE "bearer|rc_rt|senha|access_token|password"` no log real = 0). O `.dockerignore` impede que `.env` entre na imagem.
- Troque `POSTGRES_PASSWORD` em `.env`; o Postgres não publica porta no host, e a API publica 8000 **só em 127.0.0.1** (a interface mostra nomes de destinatários sem autenticação).
- Boa cidadania com o portal: ≤ 40 req/min por conta, `Retry-After` respeitado, sem enumeração de IDs, sem testes de falha contra o portal real. A API local é somente leitura e não chama o portal.
- Dados pessoais (nomes de destinatários) existem só no banco local; os relatórios de paridade (`parity-reports/`, fora do git) guardam contagens, códigos e iniciais.
