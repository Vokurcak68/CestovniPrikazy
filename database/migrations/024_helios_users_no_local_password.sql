-- Ucty navazane na Helios se prihlasuji jen heslem do Heliosu.
-- Lokalni heslo by obeslo zamceni, expiraci i zmenu hesla v Heliosu.

UPDATE travel.local_auth_identity i
SET password_login_enabled = false,
    updated_at = now()
FROM travel.app_user u
WHERE u.id = i.user_id
  AND u.helios_user_id IS NOT NULL
  AND i.password_login_enabled;

CREATE OR REPLACE FUNCTION travel.authenticate_local(p_login text, p_password text)
 RETURNS TABLE(user_id uuid, login_name citext, email citext, display_name text, roles text[])
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'travel', 'public'
AS $function$
DECLARE
  v_identity travel.local_auth_identity%ROWTYPE;
  v_ok boolean;
BEGIN
  SELECT i.*
  INTO v_identity
  FROM travel.local_auth_identity i
  JOIN travel.app_user u ON u.id = i.user_id
  WHERE u.is_active
    AND i.password_login_enabled
    AND u.helios_user_id IS NULL  -- ucty z Heliosu jen pres Helios
    AND (
      u.login_name = p_login::citext
      OR (
        u.email = p_login::citext
        AND (SELECT count(*) FROM travel.app_user x WHERE x.email = p_login::citext) = 1
      )
    )
  ORDER BY (u.login_name = p_login::citext) DESC
  LIMIT 1;

  IF NOT FOUND THEN
    RETURN;
  END IF;

  IF v_identity.locked_until IS NOT NULL AND v_identity.locked_until > now() THEN
    RETURN;
  END IF;

  v_ok := v_identity.password_hash = crypt(p_password, v_identity.password_hash);

  IF NOT v_ok THEN
    UPDATE travel.local_auth_identity
    SET failed_attempts = failed_attempts + 1,
        locked_until = CASE WHEN failed_attempts + 1 >= 5 THEN now() + interval '15 minutes' ELSE locked_until END
    WHERE id = v_identity.id;
    RETURN;
  END IF;

  UPDATE travel.local_auth_identity
  SET failed_attempts = 0,
      locked_until = NULL,
      last_login_at = now()
  WHERE id = v_identity.id;

  RETURN QUERY
  SELECT u.id,
         u.login_name,
         u.email,
         u.display_name,
         COALESCE(array_agg(r.code ORDER BY r.code) FILTER (WHERE r.code IS NOT NULL), ARRAY[]::text[])
  FROM travel.app_user u
  LEFT JOIN travel.user_role ur ON ur.user_id = u.id
  LEFT JOIN travel.role r ON r.id = ur.role_id
  WHERE u.id = v_identity.user_id
  GROUP BY u.id, u.login_name, u.email, u.display_name;
END;
$function$;
