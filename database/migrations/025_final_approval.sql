-- Dvoustupnove schvalovani: vedouci prikaz predschvali, definitivni schvalovatel ho schvali pro Helios.
-- ALTER TYPE ... ADD VALUE nesmi bezet v jedne transakci s pouzitim nove hodnoty: spoustet bez -1 / --single-transaction.

ALTER TYPE travel.order_status ADD VALUE IF NOT EXISTS 'preapproved' AFTER 'submitted';
ALTER TYPE travel.approval_stage ADD VALUE IF NOT EXISTS 'final';

INSERT INTO travel.role(code, name, description) VALUES
  ('final_approver', 'Definitivní schvalovatel', 'Definitivně schvaluje cestovní příkazy předschválené vedoucím; teprve potom jdou do Heliosu')
ON CONFLICT (code) DO UPDATE
SET name = EXCLUDED.name,
    description = EXCLUDED.description;
