-- RotaCerta mirror schema. 002_history_complete.sql adds one column.
-- Idempotent (IF NOT EXISTS): the postgres image runs every *.sql here, in name order, on an empty
-- volume via /docker-entrypoint-initdb.d, and the collector re-applies them all at every startup.

CREATE TABLE IF NOT EXISTS deliveries (
  tracking_code      text PRIMARY KEY,                 -- codigo_rastreio (dedup key)
  invoice_number     text,                             -- nota_fiscal (text: keep leading zeros)
  order_number       text,                             -- pedido_cliente
  recipient_name     text,                             -- destinatario.nome
  recipient_city     text,                             -- destinatario.cidade
  recipient_uf       text,                             -- destinatario.uf
  origin_city        text,                             -- origem.cidade
  origin_uf          text,                             -- origem.uf
  weight_kg          numeric,                          -- peso_kg
  volumes            integer,                          -- volumes
  goods_value        numeric,                          -- valor_mercadoria (BRL)
  freight_value      numeric,                          -- valor_frete (BRL)
  status             text        NOT NULL,             -- status, verbatim
  delivery_forecast  date,                             -- previsao_entrega (bare date)
  delivered_at       timestamptz,                      -- entregue_em (nullable)
  portal_created_at  timestamptz,                      -- criado_em
  portal_updated_at  timestamptz NOT NULL,             -- atualizado_em (no-regress guard)
  raw                jsonb       NOT NULL,             -- full detail payload
  first_seen_at      timestamptz NOT NULL DEFAULT now(),
  last_synced_at     timestamptz NOT NULL DEFAULT now(),
  missing_since      timestamptz                       -- set by sweep if absent from portal list; never deleted
);
CREATE INDEX IF NOT EXISTS deliveries_status_updated_idx ON deliveries (status, portal_updated_at DESC);
CREATE INDEX IF NOT EXISTS deliveries_updated_idx        ON deliveries (portal_updated_at DESC);
CREATE INDEX IF NOT EXISTS deliveries_created_idx        ON deliveries (portal_created_at DESC);

CREATE TABLE IF NOT EXISTS occurrences (
  tracking_code  text    NOT NULL REFERENCES deliveries ON DELETE CASCADE,
  seq            integer NOT NULL,                     -- 0-based position in portal's ocorrencias[]
  occurred_at    timestamptz,                          -- ocorrido_em
  type           text,                                 -- tipo (open vocabulary)
  description    text,                                 -- descricao
  location       text,                                 -- local
  raw            jsonb   NOT NULL,
  PRIMARY KEY (tracking_code, seq)
);

CREATE TABLE IF NOT EXISTS sync_state (
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);
