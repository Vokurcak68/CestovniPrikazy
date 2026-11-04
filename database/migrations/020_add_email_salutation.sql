-- Vlastní oslovení v e-mailech (5. pád), např. "Tome Zákazníku".
-- Pokud není vyplněno, aplikace ho odvodí automaticky z display_name.

ALTER TABLE travel.app_user
ADD COLUMN IF NOT EXISTS email_salutation text;

COMMENT ON COLUMN travel.app_user.email_salutation IS 'Vlastní oslovení v e-mailech (5. pád); prázdné = automaticky z display_name';
