-- Maximální výše dopravného, kterou schvalovatel povolí při schválení žádosti o vycestování.
-- Zobrazuje se na navázaném cestovním příkazu autorovi, schvalovateli i účetní pro kontrolu.
ALTER TABLE travel.travel_request
  ADD COLUMN IF NOT EXISTS max_transport_amount numeric(12, 2);

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname = 'travel_request_max_transport_amount_check'
  ) THEN
    ALTER TABLE travel.travel_request
      ADD CONSTRAINT travel_request_max_transport_amount_check CHECK (max_transport_amount IS NULL OR max_transport_amount >= 0);
  END IF;
END $$;

COMMENT ON COLUMN travel.travel_request.max_transport_amount IS 'Maximální dopravné v Kč schválené schvalovatelem žádosti.';
