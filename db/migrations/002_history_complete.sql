-- List-first fill + detail backfill. Additive and idempotent: safe on a populated database.
-- history_complete = false: the row was written from a list item (every typed column is current) but its
-- occurrence history has not been fetched from the detail endpoint yet. Every detail write sets it to true.
-- Existing rows were all written from details, so the default (true) is exactly right for them.
-- With a constant default, PostgreSQL >= 11 adds the column without rewriting the table.

ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS history_complete boolean NOT NULL DEFAULT true;

-- The backfill reads "incomplete rows, newest first"; this partial index is empty in steady state.
CREATE INDEX IF NOT EXISTS deliveries_backfill_idx
  ON deliveries (portal_updated_at DESC) WHERE NOT history_complete;
