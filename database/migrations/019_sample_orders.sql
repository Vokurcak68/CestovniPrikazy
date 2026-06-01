-- Migrace 019: Vzorové cestovní příkazy
-- Přidá příznak is_sample na travel_order a systémového uživatele pro vzory.

ALTER TABLE travel.travel_order
  ADD COLUMN IF NOT EXISTS is_sample BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS ix_travel_order_is_sample
  ON travel.travel_order(is_sample) WHERE is_sample = true;
