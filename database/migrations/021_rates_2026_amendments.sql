-- Novely vyhlášky 573/2025 Sb. v roce 2026:
--   78/2026 Sb.  – účinnost 1. 6. 2026: nafta 34,10 → 44,50 Kč/l
--   175/2026 Sb. – účinnost 1. 10. 2026: benzin 95 34,70 → 41,80 Kč/l
-- Ostatní sazby (5,90 Kč/km, stravné 155/236/370 Kč, benzin 98, elektřina) beze změny.
-- Zdroj: https://ppropo.mpsv.cz/Vyhlaska_573_2025 (úplné znění),
--        https://www.zakonyprolidi.cz/cs/2026-78, https://www.zakonyprolidi.cz/cs/2026-175

BEGIN;

UPDATE travel.legislation_rate_set
SET valid_to = DATE '2026-05-31'
WHERE code = 'CZ-2026';

WITH base AS (
  SELECT id FROM travel.legislation_rate_set WHERE code = 'CZ-2026'
),
new_sets AS (
  INSERT INTO travel.legislation_rate_set (code, name, valid_from, valid_to, source_note, regulation_no, source_url, published_at, checked_at, is_active)
  VALUES
    ('CZ-2026-06', 'Cestovní náhrady 2026 (od 1. 6. 2026)', DATE '2026-06-01', DATE '2026-09-30',
     'Vyhláška 573/2025 Sb. ve znění vyhlášky 78/2026 Sb.', '573/2025 Sb. ve znění 78/2026 Sb.',
     'https://www.zakonyprolidi.cz/cs/2026-78', DATE '2026-05-28', now(), true),
    ('CZ-2026-10', 'Cestovní náhrady 2026 (od 1. 10. 2026)', DATE '2026-10-01', NULL,
     'Vyhláška 573/2025 Sb. ve znění vyhlášek 78/2026 Sb. a 175/2026 Sb.', '573/2025 Sb. ve znění 175/2026 Sb.',
     'https://ppropo.mpsv.cz/Vyhlaska_573_2025', DATE '2026-09-29', now(), true)
  ON CONFLICT (code) DO NOTHING
  RETURNING id, code
),
km AS (
  INSERT INTO travel.km_compensation_rate (rate_set_id, vehicle_kind, amount_per_km)
  SELECT new_sets.id, km.vehicle_kind, km.amount_per_km
  FROM new_sets, base
  JOIN travel.km_compensation_rate km ON km.rate_set_id = base.id
  RETURNING 1
),
meal AS (
  INSERT INTO travel.domestic_meal_rate (rate_set_id, band_code, hours_from, hours_to, amount, reduction_percent_per_free_meal)
  SELECT new_sets.id, meal.band_code, meal.hours_from, meal.hours_to, meal.amount, meal.reduction_percent_per_free_meal
  FROM new_sets, base
  JOIN travel.domestic_meal_rate meal ON meal.rate_set_id = base.id
  RETURNING 1
)
INSERT INTO travel.fuel_price_rate (rate_set_id, fuel_type, price_per_unit, unit)
SELECT
  new_sets.id,
  fuel.fuel_type,
  CASE
    WHEN fuel.fuel_type::text = 'diesel' THEN 44.50
    WHEN fuel.fuel_type::text = 'ba95' AND new_sets.code = 'CZ-2026-10' THEN 41.80
    ELSE fuel.price_per_unit
  END,
  fuel.unit
FROM new_sets, base
JOIN travel.fuel_price_rate fuel ON fuel.rate_set_id = base.id;

UPDATE travel.legislation_rate_monitor
SET latest_known_regulation_no = '573/2025 Sb. ve znění 175/2026 Sb.',
    latest_known_valid_from = DATE '2026-10-01',
    latest_known_payload = jsonb_build_object(
      'source', 'MPSV vyhláška 573/2025 Sb. ve znění 78/2026 Sb. a 175/2026 Sb.',
      'basicKmRate', 5.90,
      'fuelPrices', jsonb_build_object('ba95', 41.80, 'ba98', 39.00, 'diesel', 44.50, 'electricity', 7.20)
    ),
    updated_at = now()
WHERE monitor_code = 'CZ_TRAVEL_RATES';

COMMIT;
