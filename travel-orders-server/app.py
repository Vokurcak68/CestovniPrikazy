from __future__ import annotations

import base64
import hashlib
import html
import importlib.util
import json
import math
import os
import re
import secrets
import smtplib
import subprocess
import sys
import unicodedata
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
import urllib.request
from urllib.parse import quote

from flask import Flask, Response, jsonify, request, send_file, send_from_directory


ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT / "travel-orders-app"
ATTACHMENT_DIR = ROOT / "travel-order-attachments"


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip())


load_env_file(ROOT / ".env")

PSQL = os.environ.get("TRAVEL_PSQL", r"C:\Program Files\PostgreSQL\18\bin\psql.exe")

DB_HOST = os.environ.get("TRAVEL_DB_HOST", "localhost")
DB_PORT = os.environ.get("TRAVEL_DB_PORT", "5432")
DB_NAME = os.environ.get("TRAVEL_DB_NAME", "travel_orders")
DB_USER = os.environ.get("TRAVEL_DB_USER", "postgres")
DB_PASSWORD = os.environ.get("TRAVEL_DB_PASSWORD")
APP_HOST = os.environ.get("TRAVEL_HOST", "127.0.0.1")
APP_PORT = int(os.environ.get("TRAVEL_PORT", "5055"))

SQLCMD = os.environ.get(
    "ERP_SQLCMD",
    r"C:\Program Files\Microsoft SQL Server\Client SDK\ODBC\130\Tools\Binn\SQLCMD.EXE",
)
ERP_DB_SERVER = os.environ.get("ERP_DB_SERVER")
ERP_DB_NAME = os.environ.get("ERP_DB_NAME")
ERP_DB_USER = os.environ.get("ERP_DB_USER")
ERP_DB_PASSWORD = os.environ.get("ERP_DB_PASSWORD")
ERP_DB_ENCRYPT = os.environ.get("ERP_DB_ENCRYPT", "false").lower() in {"1", "true", "yes"}
ERP_USERS_VIEW = os.environ.get("ERP_USERS_VIEW", "hvw_vok_Oresi_CPUzivatele")
ERP_VEHICLES_VIEW = os.environ.get("ERP_VEHICLES_VIEW", "hvw_vok_Oresi_CPAuta")
ERP_EXCHANGE_RATES_VIEW = os.environ.get("ERP_EXCHANGE_RATES_VIEW", "hvw_vok_Oresi_CPKL")
ERP_FOREIGN_COUNTRIES_VIEW = os.environ.get("ERP_FOREIGN_COUNTRIES_VIEW", "hvw_vok_Oresi_CPCestDZ")
ERP_EXPENSE_CODES_VIEW = os.environ.get("ERP_EXPENSE_CODES_VIEW", "hvw_vok_Oresi_CPNaklKod")
HELIOS_IMPORT_API_TOKEN = os.environ.get("HELIOS_IMPORT_API_TOKEN", "")
APP_BASE_URL = os.environ.get("APP_BASE_URL", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER or "noreply@localhost")
SMTP_TLS = os.environ.get("SMTP_TLS", "true").lower() in {"1", "true", "yes"}
EMAIL_DEV_MODE = os.environ.get("EMAIL_DEV_MODE", "true").lower() in {"1", "true", "yes"}

TRANSPORT_KINDS = {"private_car", "company_car", "public_transport", "taxi", "plane", "other"}
SEGMENT_TYPES = {"private", "domestic", "foreign"}
FUEL_TYPES = {"ba95", "ba98", "diesel", "electricity", "other"}
DOCUMENT_KINDS = {"receipt", "invoice", "ticket", "other"}
EXPENSE_KINDS = {"fuel", "fare", "lodging", "parking", "meal", "other"}


app = Flask(__name__, static_folder=None)
_HELIOS_SYNC_MODULE = None


class DatabaseError(RuntimeError):
    pass


class ErpError(RuntimeError):
    pass


class HeliosStagingSyncError(RuntimeError):
    pass


def run_psql_json(sql: str, variables: dict[str, object] | None = None):
    if not DB_PASSWORD:
        raise DatabaseError("TRAVEL_DB_PASSWORD is not set.")

    command = [
        PSQL,
        "-h",
        DB_HOST,
        "-p",
        DB_PORT,
        "-U",
        DB_USER,
        "-d",
        DB_NAME,
        "-X",
        "-q",
        "-t",
        "-A",
        "-v",
        "ON_ERROR_STOP=1",
    ]

    rendered_sql = bind_sql(sql, variables or {})
    env = os.environ.copy()
    env["PGPASSWORD"] = DB_PASSWORD
    env["PGCLIENTENCODING"] = "UTF8"

    try:
        result = subprocess.run(
            command,
            input=rendered_sql,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=20,
        )
    except Exception as e:
        raise DatabaseError(f"Database command failed: {str(e)}")

    if result.returncode != 0:
        error_msg = result.stderr.strip() if result.stderr else "Database command failed."
        raise DatabaseError(error_msg)

    output = result.stdout.strip()
    if not output:
        return None
    return json.loads(output)


def bind_sql(sql: str, variables: dict[str, object]) -> str:
    rendered = sql
    for key, value in variables.items():
        rendered = rendered.replace(f":'{key}'", sql_literal(value))
    return rendered


def sql_literal(value: object) -> str:
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def run_sqlcmd_json(sql: str, variables: dict[str, object] | None = None):
    if not all((ERP_DB_SERVER, ERP_DB_NAME, ERP_DB_USER, ERP_DB_PASSWORD)):
        raise ErpError("ERP database connection is not configured.")

    rendered_sql = bind_mssql(sql, variables or {})

    try:
        import pyodbc
        conn_str = (
            "DRIVER={SQL Server};"
            f"SERVER={ERP_DB_SERVER};"
            f"DATABASE={ERP_DB_NAME};"
            f"UID={ERP_DB_USER};"
            f"PWD={ERP_DB_PASSWORD};"
        )
        with pyodbc.connect(conn_str, timeout=15) as conn:
            cursor = conn.cursor()
            cursor.execute("SET TEXTSIZE 2147483647; " + rendered_sql)
            row = cursor.fetchone()
    except Exception as exc:
        raise ErpError(f"ERP pyodbc query failed: {exc}") from exc

    if not row:
        return None
    output = row[0] if len(row) else None
    if not output:
        return None
    return json.loads(str(output))
def load_helios_staging_sync_module():
    global _HELIOS_SYNC_MODULE
    if _HELIOS_SYNC_MODULE is not None:
        return _HELIOS_SYNC_MODULE

    module_path = ROOT / "tools" / "sync_helios_import_queue.py"
    spec = importlib.util.spec_from_file_location("travel_orders_helios_staging_sync", module_path)
    if spec is None or spec.loader is None:
        raise HeliosStagingSyncError("helios_sync_module_not_found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _HELIOS_SYNC_MODULE = module
    return module


def helios_import_payload_from_app(limit: int = 500) -> tuple[str, dict]:
    if not HELIOS_IMPORT_API_TOKEN:
        raise HeliosStagingSyncError("missing_helios_import_api_token")

    headers = {"X-Helios-Import-Token": HELIOS_IMPORT_API_TOKEN}
    with app.test_client() as client:
        list_response = client.get(f"/api/helios/import-candidates?limit={limit}&shape=list", headers=headers)
        if list_response.status_code != 200:
            raise HeliosStagingSyncError(f"import_list_api_failed:{list_response.status_code}")
        full_response = client.get(f"/api/helios/import-candidates?limit={limit}", headers=headers)
        if full_response.status_code != 200:
            raise HeliosStagingSyncError(f"import_full_api_failed:{full_response.status_code}")

        list_data = list_response.get_json(silent=True) or {}
        full_data = full_response.get_json(silent=True) or {}

    if not isinstance(list_data.get("items"), list):
        raise HeliosStagingSyncError("import_list_payload_invalid")
    if not isinstance(full_data.get("items"), list):
        raise HeliosStagingSyncError("import_full_payload_invalid")

    full_by_id = {
        str(item.get("importId") or ""): item
        for item in full_data.get("items") or []
        if isinstance(item, dict)
    }
    for item in list_data.get("items") or []:
        if not isinstance(item, dict):
            continue
        import_id = str(item.get("importId") or "")
        item["payloadJson"] = json.dumps(full_by_id.get(import_id) or item, ensure_ascii=False)

    return json.dumps(list_data, ensure_ascii=False), list_data


def sync_helios_import_staging(trigger: str = "") -> dict:
    sync_module = load_helios_staging_sync_module()
    payload, data = helios_import_payload_from_app()

    with sync_module.pyodbc.connect(sync_module.connection_string(), timeout=15) as connection:
        cursor = connection.cursor()
        result = sync_module.sync_payload(cursor, payload)
        connection.commit()

    return {
        "ok": True,
        "trigger": trigger,
        "apiCount": data.get("count", 0),
        **(result or {}),
    }


def decode_command_output(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    for encoding in ("utf-8-sig", "cp852", "cp1250", "latin-1"):
        try:
            return value.decode(encoding)
        except UnicodeDecodeError:
            continue
    return value.decode("utf-8", errors="replace")


def bind_mssql(sql: str, variables: dict[str, object]) -> str:
    rendered = sql
    for key, value in variables.items():
        rendered = rendered.replace(f":'{key}'", mssql_literal(value))
    return rendered


def mssql_literal(value: object) -> str:
    if value is None:
        return "NULL"
    return "N'" + str(value).replace("'", "''") + "'"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def build_verification_url(token: str) -> str:
    base_url = APP_BASE_URL.strip().rstrip("/") or request.url_root.rstrip("/")
    return f"{base_url}/api/auth/verify-email?token={token}"


def send_verification_email(email: str, display_name: str, verification_url: str) -> bool:
    if not SMTP_HOST:
        print("ERROR: SMTP_HOST is not configured")
        return False

    try:
        message = EmailMessage()
        message["Subject"] = "Ověření účtu pro Cestovní příkazy"
        message["From"] = SMTP_FROM
        message["To"] = email
        message.set_charset("utf-8")

        greeting = email_greeting(name=display_name)

        # Plain text version
        text_content = "\n".join(
            [
                greeting,
                "",
                "pro dokončení registrace do aplikace Cestovní příkazy otevřete tento odkaz:",
                "",
                verification_url,
                "",
                "Odkaz platí 24 hodin.",
                "",
                "S pozdravem,",
                "Tým Cestovní příkazy",
            ]
        )

        # HTML version
        html_content = f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
</head>
<body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
    <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
        <h2 style="color: #2c3e50;">Ověření účtu pro Cestovní příkazy</h2>
        <p>{html.escape(greeting)}</p>
        <p>pro dokončení registrace do aplikace Cestovní příkazy klikněte na tlačítko níže:</p>
        <div style="text-align: center; margin: 30px 0;">
            <a href="{verification_url}"
               style="display: inline-block; padding: 12px 30px; background-color: #3498db;
                      color: white; text-decoration: none; border-radius: 5px; font-weight: bold;">
                Ověřit účet
            </a>
        </div>
        <p style="color: #7f8c8d; font-size: 14px;">
            Nebo zkopírujte tento odkaz do prohlížeče:<br>
            <a href="{verification_url}" style="color: #3498db; word-break: break-all;">{verification_url}</a>
        </p>
        <p style="color: #7f8c8d; font-size: 14px;">Odkaz platí 24 hodin.</p>
        <hr style="border: none; border-top: 1px solid #eee; margin: 20px 0;">
        <p style="color: #95a5a6; font-size: 12px;">
            S pozdravem,<br>
            Tým Cestovní příkazy
        </p>
    </div>
</body>
</html>
        """

        message.set_content(text_content)
        message.add_alternative(html_content, subtype="html")

        print(f"Attempting to send verification email to {email} via {SMTP_HOST}:{SMTP_PORT}")
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as smtp:
            if SMTP_TLS:
                print("Starting TLS...")
                smtp.starttls()
            if SMTP_USER:
                print(f"Logging in as {SMTP_USER}...")
                smtp.login(SMTP_USER, SMTP_PASSWORD)
            smtp.send_message(message)
        print(f"Verification email sent successfully to {email}")
        return True
    except Exception as e:
        print(f"ERROR sending verification email to {email}: {type(e).__name__}: {str(e)}")
        return False


_VOCATIVE_EXCEPTIONS = {
    "švec": "Ševče",
    "bůh": "Bože",
    "pavel": "Pavle",
    "karel": "Karle",
    "havel": "Havle",
    "marcel": "Marceli",
}
_VOCATIVE_SOFTEN = {"d": "ď", "t": "ť", "n": "ň"}


def _vocative_word(word: str, female: bool) -> str:
    if not word or any(char.isdigit() for char in word) or "." in word or "@" in word:
        return word
    if "-" in word:
        return "-".join(_vocative_word(part, female) for part in word.split("-"))
    lower = word.lower()
    if lower in _VOCATIVE_EXCEPTIONS:
        return _VOCATIVE_EXCEPTIONS[lower] if word[:1].isupper() else _VOCATIVE_EXCEPTIONS[lower].lower()
    last = lower[-1]
    if last == "a":
        return word[:-1] + "o"
    if female or last in "áéíýůeiouy" or len(word) < 2:
        return word
    prev = lower[-2]
    vowels = "aáeéěiíoóuúůyý"
    if lower.endswith("ek") and len(word) > 3 and lower[-3] not in vowels:
        return word[:-2] + "ku"
    if lower.endswith("ěk") and len(word) > 3:
        return word[:-3] + _VOCATIVE_SOFTEN.get(lower[-3], word[-3]) + "ku"
    if lower.endswith("ec") and len(word) > 4:
        return word[:-2] + "če"
    if last in "khg" or lower.endswith("ch"):
        return word + "u"
    if last == "r":
        return word[:-1] + ("ře" if prev not in vowels else "re")
    if last == "l":
        return word + ("i" if prev in "ie" else "e")
    if last in "řšžčcjťďňxsz":
        return word + "i"
    if last in "nmdtbpfvw":
        return word + "e"
    return word


def czech_vocative(name: str) -> str:
    words = str(name or "").split()
    if not words or "@" in name:
        return ""
    # Ženská příjmení (Nováková, Malá) – jména končící souhláskou se nesklonňují.
    female = len(words) > 1 and words[-1].lower().endswith("á")
    return " ".join(_vocative_word(word, female) for word in words)


def email_greeting(contact: dict | None = None, name: str = "") -> str:
    contact = contact or {}
    salutation = str(contact.get("email_salutation") or "").strip()
    if not salutation:
        salutation = czech_vocative(name or contact.get("display_name") or "")
    return f"Dobrý den, {salutation}," if salutation else "Dobrý den,"


def is_shared_email(email: str) -> bool:
    """Adresu pouziva vic aktivnich uzivatelu (napr. spolecny e-mail prodejny)."""
    try:
        result = run_psql_json(
            """
            SELECT jsonb_build_object('shared', count(*) > 1)::text
            FROM travel.app_user
            WHERE email = :'email'::citext AND is_active;
            """,
            {"email": email},
        ) or {}
    except DatabaseError:
        return True  # radsi bez podrobnosti nez s cizimi udaji
    return bool(result.get("shared"))


def shared_email_body(body: str) -> str:
    """Obecna zprava pro sdilenou adresu: jen osloveni adresata, bez castek, ucelu a duvodu."""
    first_line = body.split("\n", 1)[0].strip()
    greeting = first_line if first_line.startswith("Dobrý den") else "Dobrý den,"
    link = (APP_BASE_URL or "").strip().rstrip("/")
    return (
        f"{greeting}\n\n"
        "v aplikaci Cestovní příkazy na vás čeká nová zpráva nebo úkol.\n"
        f"Podrobnosti najdete po přihlášení{': ' + link + '/' if link else ' do aplikace.'}\n\n"
        "Tento e-mail přišel na adresu, kterou sdílí více kolegů, proto neobsahuje podrobnosti.\n"
    )


def send_app_email(to_email: str, subject: str, body: str) -> tuple[bool, str]:
    if not to_email:
        return False, "missing_recipient"
    if not SMTP_HOST:
        return False, "smtp_not_configured"
    if is_shared_email(to_email):
        # Sdilena adresa prodejny: ostatni kolegove nesmi videt castky, cile ani duvody zamitnuti.
        subject = "Cestovní příkazy: nová zpráva"
        body = shared_email_body(body)
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = SMTP_FROM
        msg["To"] = to_email
        msg.set_content(body)
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
            if SMTP_TLS:
                smtp.starttls()
            if SMTP_USER:
                smtp.login(SMTP_USER, SMTP_PASSWORD)
            smtp.send_message(msg)
        print(f"[email] Odeslano: {to_email} | {subject}", flush=True)
        return True, ""
    except Exception as exc:
        print(f"[email] CHYBA pri odeslani na {to_email} | {subject}: {exc}", flush=True)
        return False, str(exc)


def get_current_user():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None

    hashed = token_hash(auth.removeprefix("Bearer ").strip())
    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          u.id::text AS user_id,
          u.login_name::text AS login_name,
          u.email::text AS email,
          u.display_name,
          COALESCE(array_agg(r.code ORDER BY r.code) FILTER (WHERE r.code IS NOT NULL), ARRAY[]::text[]) AS roles
        FROM travel.auth_session s
        JOIN travel.app_user u ON u.id = s.user_id
        LEFT JOIN travel.user_role ur ON ur.user_id = u.id
        LEFT JOIN travel.role r ON r.id = ur.role_id
        WHERE s.token_hash = :'token_hash'
          AND s.revoked_at IS NULL
          AND s.expires_at > now()
          AND u.is_active
        GROUP BY u.id, u.login_name, u.email, u.display_name
      ) t;
    """
    user = run_psql_json(sql, {"token_hash": hashed})
    return user if user else None


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "unauthorized"}), 401
        request.current_user = user
        return fn(*args, **kwargs)

    return wrapper


def has_role(user: dict, role: str) -> bool:
    return role in set(user.get("roles") or [])


def require_role(role: str):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = get_current_user()
            if not user:
                return jsonify({"error": "unauthorized"}), 401
            if not has_role(user, role):
                return jsonify({"error": "forbidden"}), 403
            request.current_user = user
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def require_helios_import_access(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = request.headers.get("X-Helios-Import-Token", "").strip()
        if HELIOS_IMPORT_API_TOKEN and secrets.compare_digest(token, HELIOS_IMPORT_API_TOKEN):
            request.current_user = {
                "user_id": "",
                "login_name": "helios-import",
                "email": "",
                "display_name": "Helios import",
                "roles": ["helios_import"],
            }
            return fn(*args, **kwargs)

        user = get_current_user()
        if not user:
            return jsonify({"error": "unauthorized"}), 401
        if not (has_role(user, "admin") or has_role(user, "accountant")):
            return jsonify({"error": "forbidden"}), 403
        request.current_user = user
        return fn(*args, **kwargs)

    return wrapper


def get_helios_access_user(allow_query_token: bool = False):
    token = request.headers.get("X-Helios-Import-Token", "").strip()
    if allow_query_token and not token:
        token = str(request.args.get("token") or "").strip()
    if HELIOS_IMPORT_API_TOKEN and token and secrets.compare_digest(token, HELIOS_IMPORT_API_TOKEN):
        return {
            "user_id": "",
            "login_name": "helios-import",
            "email": "",
            "display_name": "Helios import",
            "roles": ["helios_import"],
        }

    user = get_current_user()
    if user and (has_role(user, "admin") or has_role(user, "accountant")):
        return user
    return None


def require_helios_preview_access(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_helios_access_user(allow_query_token=True)
        if not user:
            return Response("Neoprávněný přístup k náhledu cestovního příkazu.", status=401, mimetype="text/plain")
        request.current_user = user
        return fn(*args, **kwargs)

    return wrapper


@app.errorhandler(DatabaseError)
def database_error(error):
    return jsonify({"error": "database_error", "message": str(error)}), 500


@app.errorhandler(ErpError)
def erp_error(error):
    return jsonify({"error": "erp_error", "message": str(error)}), 502


@app.post("/api/auth/login")
def login():
    payload = request.get_json(silent=True) or {}
    login_name = str(payload.get("login", "")).strip()
    password = str(payload.get("password", ""))

    if not login_name or not password:
        return jsonify({"error": "missing_credentials"}), 400

    auth_sql = """
      SELECT COALESCE(jsonb_agg(to_jsonb(t)), '[]'::jsonb)::text
      FROM (
        SELECT
          user_id::text AS user_id,
          login_name::text AS login_name,
          email::text AS email,
          display_name,
          roles
        FROM travel.authenticate_local(:'login', :'password')
      ) t;
    """
    users = run_psql_json(auth_sql, {"login": login_name, "password": password})
    if users:
        user = users[0]
    else:
        user, error_code, status = helios_authenticate(login_name, password)
        if not user:
            return jsonify({"error": error_code}), status

    token = secrets.token_urlsafe(36)
    hashed = token_hash(token)
    session_sql = """
      WITH inserted AS (
        INSERT INTO travel.auth_session(user_id, token_hash, expires_at, user_agent)
        VALUES (:'user_id'::uuid, :'token_hash', now() + interval '12 hours', :'user_agent')
        RETURNING id::text AS session_id, expires_at
      )
      SELECT to_jsonb(inserted)::text
      FROM inserted;
    """
    session = run_psql_json(
        session_sql,
        {
            "user_id": user["user_id"],
            "token_hash": hashed,
            "user_agent": request.headers.get("User-Agent", ""),
        },
    )

    return jsonify({"token": token, "expires_at": session["expires_at"], "user": user})


ALLOW_SELF_REGISTRATION = os.environ.get("ALLOW_SELF_REGISTRATION", "false").lower() in {"1", "true", "yes"}


@app.post("/api/auth/register")
def register():
    # Ucty se zakladaji z Heliosu nebo spravcem; samoregistrace jen po vyslovnem zapnuti.
    if not ALLOW_SELF_REGISTRATION:
        return jsonify({"error": "registration_disabled"}), 403
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("email") or "").strip().lower()
    display_name = str(payload.get("display_name") or "").strip()
    password = str(payload.get("password") or "")

    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return jsonify({"error": "invalid_email"}), 400
    if len(password) < 8:
        return jsonify({"error": "weak_password"}), 400
    if not display_name:
        return jsonify({"error": "missing_display_name"}), 400

    existing_sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT id::text, is_active, email_verified_at IS NOT NULL AS email_verified
        FROM travel.app_user
        WHERE login_name = :'email'::citext
           OR email = :'email'::citext
        LIMIT 1
      ) t;
    """
    existing = run_psql_json(existing_sql, {"email": email}) or {}
    if existing:
        return jsonify({"error": "account_exists"}), 409

    token = secrets.token_urlsafe(32)
    hashed = token_hash(token)
    sql = """
      WITH saved_user AS (
        INSERT INTO travel.app_user(login_name, email, display_name, is_active, source_system)
        VALUES (:'email'::citext, :'email'::citext, :'display_name', false, 'local')
        ON CONFLICT (login_name) DO UPDATE
        SET email = EXCLUDED.email,
            display_name = EXCLUDED.display_name,
            is_active = false,
            email_verified_at = NULL,
            updated_at = now()
        RETURNING id
      ),
      saved_password AS (
        INSERT INTO travel.local_auth_identity(user_id, password_hash, password_login_enabled)
        SELECT id, crypt(:'password', gen_salt('bf', 12)), true
        FROM saved_user
        ON CONFLICT (user_id) DO UPDATE
        SET password_hash = EXCLUDED.password_hash,
            password_changed_at = now(),
            password_login_enabled = true,
            failed_attempts = 0,
            locked_until = NULL
        RETURNING user_id
      ),
      role_added AS (
        INSERT INTO travel.user_role(user_id, role_id)
        SELECT (SELECT id FROM saved_user), r.id
        FROM travel.role r
        WHERE r.code = 'employee'
        ON CONFLICT DO NOTHING
        RETURNING user_id
      ),
      invalidated AS (
        UPDATE travel.email_verification_token
        SET used_at = now()
        WHERE user_id = (SELECT id FROM saved_user)
          AND used_at IS NULL
        RETURNING id
      ),
      verification AS (
        INSERT INTO travel.email_verification_token(user_id, token_hash, email, expires_at)
        SELECT id, :'token_hash', :'email'::citext, now() + interval '24 hours'
        FROM saved_user
        RETURNING id
      )
      SELECT jsonb_build_object('user_id', (SELECT id::text FROM saved_user))::text;
    """
    result = run_psql_json(
        sql,
        {
            "email": email,
            "display_name": display_name,
            "password": password,
            "token_hash": hashed,
        },
    )
    verification_url = build_verification_url(token)
    email_warning = ""
    try:
        email_sent = send_verification_email(email, display_name, verification_url)
    except Exception as error:
        email_sent = False
        email_warning = str(error)
    response = {"ok": True, "emailSent": email_sent, "userId": result["user_id"]}
    if not email_sent and EMAIL_DEV_MODE:
        response["devVerificationUrl"] = verification_url
    if email_warning and EMAIL_DEV_MODE:
        response["emailWarning"] = email_warning
    return jsonify(response)


@app.get("/api/auth/verify-email")
def verify_email():
    token = str(request.args.get("token") or "").strip()
    if not token:
        return "Chybí ověřovací token.", 400
    hashed = token_hash(token)
    sql = """
      WITH selected AS (
        SELECT id, user_id
        FROM travel.email_verification_token
        WHERE token_hash = :'token_hash'
          AND used_at IS NULL
          AND expires_at > now()
        LIMIT 1
      ),
      token_used AS (
        UPDATE travel.email_verification_token
        SET used_at = now()
        WHERE id = (SELECT id FROM selected)
        RETURNING user_id
      ),
      activated AS (
        UPDATE travel.app_user
        SET is_active = true,
            email_verified_at = now(),
            updated_at = now()
        WHERE id = (SELECT user_id FROM token_used)
        RETURNING id
      )
      SELECT jsonb_build_object('verified', EXISTS (SELECT 1 FROM activated))::text;
    """
    result = run_psql_json(sql, {"token_hash": hashed}) or {}
    if not result.get("verified"):
        return "Ověřovací odkaz je neplatný nebo vypršel.", 400
    return """
      <!doctype html>
      <meta charset="utf-8">
      <title>E-mail ověřen</title>
      <body style="font-family:Segoe UI,Arial,sans-serif;padding:32px">
        <h1>E-mail je ověřený</h1>
        <p>Účet je aktivní. Můžeš se přihlásit do aplikace Cestovní příkazy.</p>
        <p><a href="/">Přejít do aplikace</a></p>
      </body>
    """


@app.get("/api/auth/me")
@require_auth
def me():
    return jsonify({"user": request.current_user})


@app.get("/api/users/me/defaults")
@require_auth
def my_defaults():
    sql = """
      SELECT jsonb_build_object(
        'employee', jsonb_build_object(
          'organization', COALESCE(ep.organization_name, ''),
          'name', COALESCE(ep.display_name, u.display_name, ''),
          'personalNo', COALESCE(ep.personal_number, ''),
          'address', COALESCE(ep.address, ''),
          'costCenterCode', COALESCE(ep.cost_center_code, ''),
          'costCenterName', COALESCE(ep.cost_center_name, ''),
          'costCenter', COALESCE(NULLIF(trim(concat_ws(' - ', NULLIF(ep.cost_center_code, ''), NULLIF(ep.cost_center_name, ''))), ''), ''),
          'department', COALESCE(ep.department_name, ''),
          'phone', COALESCE(ep.phone, ''),
          'workStart', COALESCE(to_char(ep.work_start, 'HH24:MI'), '08:00'),
          'workEnd', COALESCE(to_char(ep.work_end, 'HH24:MI'), '16:30')
        ),
        'vehicle', jsonb_build_object(
          'id', COALESCE(v.id::text, ''),
          'brand', COALESCE(v.brand, ''),
          'plate', COALESCE(v.plate, ''),
          'engineVolume', COALESCE(v.engine_volume_cc::text, ''),
          'fuelType', COALESCE(v.fuel_type::text, 'ba95'),
          'consumption', COALESCE(v.consumption_l_per_100km, 0),
          'secondaryFuelType', COALESCE(v.secondary_fuel_type::text, ''),
          'secondaryConsumption', COALESCE(v.secondary_consumption_per_100km, 0),
          'heliosId', COALESCE(v.helios_id, ''),
          'sourceSystem', COALESCE(v.source_system::text, 'local'),
          'heliosExportStatus', COALESCE(v.helios_export_status::text, 'not_ready')
        ),
        'vehicles', COALESCE((
          SELECT jsonb_agg(to_jsonb(vehicle_list) ORDER BY vehicle_list.is_default DESC, vehicle_list.brand, vehicle_list.plate)
          FROM (
            SELECT
              vehicle.id::text AS id,
              COALESCE(vehicle.brand, '') AS brand,
              COALESCE(vehicle.plate, '') AS plate,
              COALESCE(vehicle.engine_volume_cc::text, '') AS "engineVolume",
              COALESCE(vehicle.fuel_type::text, 'ba95') AS "fuelType",
              COALESCE(vehicle.consumption_l_per_100km, 0) AS consumption,
              COALESCE(vehicle.secondary_fuel_type::text, '') AS "secondaryFuelType",
              COALESCE(vehicle.secondary_consumption_per_100km, 0) AS "secondaryConsumption",
              COALESCE(vehicle.helios_id, '') AS "heliosId",
              COALESCE(vehicle.source_system::text, 'local') AS "sourceSystem",
              COALESCE(vehicle.helios_export_status::text, 'not_ready') AS "heliosExportStatus",
              vehicle.helios_export_requested_at AS "heliosExportRequestedAt",
              vehicle.helios_exported_at AS "heliosExportedAt",
              vehicle.helios_export_error AS "heliosExportError",
              COALESCE((
                SELECT jsonb_agg(to_jsonb(document_row) ORDER BY document_row."uploadedAt")
                FROM (
                  SELECT
                    document.id::text AS id,
                    document.client_document_id AS "clientDocumentId",
                    document.document_kind AS "documentKind",
                    document.file_name AS "fileName",
                    document.content_type AS "contentType",
                    document.byte_size AS "byteSize",
                    document.sha256,
                    document.uploaded_at AS "uploadedAt"
                  FROM travel.vehicle_document document
                  WHERE document.vehicle_id = vehicle.id
                ) document_row
              ), '[]'::jsonb) AS documents,
              vehicle.is_default,
              vehicle.is_private
            FROM travel.vehicle vehicle
            WHERE vehicle.owner_user_id = u.id
              AND vehicle.is_active
          ) vehicle_list
        ), '[]'::jsonb),
        'route', jsonb_build_object(
          'transport', COALESCE(ep.default_transport_kind::text, 'private_car')
        ),
        'approver', NULL
      )::text
      FROM travel.app_user u
      LEFT JOIN travel.employee_profile ep ON ep.user_id = u.id
      LEFT JOIN LATERAL (
        SELECT vehicle.*
        FROM travel.vehicle vehicle
        WHERE vehicle.owner_user_id = u.id
          AND vehicle.is_active
        ORDER BY (vehicle.id = ep.default_vehicle_id) DESC, vehicle.is_default DESC, vehicle.created_at DESC
        LIMIT 1
      ) v ON true
      LEFT JOIN travel.app_user approver ON approver.id = ep.default_approver_user_id
      WHERE u.id = :'user_id'::uuid;
    """
    defaults = run_psql_json(sql, {"user_id": request.current_user["user_id"]})
    approvers = get_user_approver_options(request.current_user["user_id"])
    defaults["approvers"] = approvers
    defaults["approver"] = next((approver for approver in approvers if approver.get("is_default")), None)
    return jsonify(defaults)


def get_user_approver_options(user_id: str):
    sql = """
      WITH profile AS (
        SELECT id, default_approver_user_id
        FROM travel.employee_profile
        WHERE user_id = :'user_id'::uuid
        LIMIT 1
      ),
      option_count AS (
        SELECT count(*) AS count
        FROM travel.employee_approver_option option
        WHERE option.employee_profile_id = (SELECT id FROM profile)
          AND option.is_active
      )
      SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t.is_default DESC, t.name), '[]'::jsonb)::text
      FROM (
        SELECT
          approver.id::text AS id,
          approver.display_name AS name,
          approver.email::text AS email,
          approver.login_name::text AS login,
          COALESCE(option.is_default, false)
            OR approver.id = (SELECT default_approver_user_id FROM profile) AS is_default
        FROM travel.app_user approver
        JOIN travel.user_role ur ON ur.user_id = approver.id
        JOIN travel.role role ON role.id = ur.role_id AND role.code = 'approver'
        LEFT JOIN travel.employee_approver_option option
          ON option.employee_profile_id = (SELECT id FROM profile)
         AND option.approver_user_id = approver.id
         AND option.is_active
        WHERE approver.is_active
          AND approver.id <> :'user_id'::uuid
          AND (
            (SELECT count FROM option_count) = 0
            OR option.id IS NOT NULL
          )
      ) t;
    """
    return run_psql_json(sql, {"user_id": user_id}) or []


def is_approver_available(user_id: str, approver_user_id: str) -> bool:
    return any(approver.get("id") == approver_user_id for approver in get_user_approver_options(user_id))


def resolve_order_approver(user_id: str, requested_approver_user_id: str = "") -> tuple[str, str]:
    if requested_approver_user_id and requested_approver_user_id == user_id:
        return "", "self_approval_not_allowed"

    approvers = get_user_approver_options(user_id)
    if requested_approver_user_id:
        if any(approver.get("id") == requested_approver_user_id for approver in approvers):
            return requested_approver_user_id, ""
        return "", "approver_not_available"

    default_approver = next((approver for approver in approvers if approver.get("is_default")), None)
    if default_approver:
        return default_approver.get("id") or "", ""

    if approvers:
        return approvers[0].get("id") or "", ""

    return "", "missing_approver"


def get_user_profile(user_id: str):
    sql = """
      SELECT jsonb_build_object(
        'id', u.id::text,
        'login_name', u.login_name::text,
        'display_name', u.display_name,
        'email_salutation', COALESCE(u.email_salutation, ''),
        'email', COALESCE(u.email::text, ''),
        'organization_name', COALESCE(ep.organization_name, ''),
        'personal_number', COALESCE(ep.personal_number, ''),
        'address', COALESCE(ep.address, ''),
        'phone', COALESCE(ep.phone, ''),
        'work_start', COALESCE(to_char(ep.work_start, 'HH24:MI'), '08:00'),
        'work_end', COALESCE(to_char(ep.work_end, 'HH24:MI'), '16:30'),
        'cost_center_code', COALESCE(ep.cost_center_code, ''),
        'cost_center_name', COALESCE(ep.cost_center_name, ''),
        'department_name', COALESCE(ep.department_name, ''),
        'default_transport_kind', COALESCE(ep.default_transport_kind::text, 'private_car'),
        'default_approver_user_id', COALESCE(ep.default_approver_user_id::text, ''),
        'default_approver_name', COALESCE(approver.display_name, ''),
        'vehicles', COALESCE((
          SELECT jsonb_agg(to_jsonb(vehicle_list) ORDER BY vehicle_list.is_default DESC, vehicle_list.brand, vehicle_list.plate)
          FROM (
            SELECT
              vehicle.id::text AS id,
              COALESCE(vehicle.brand, '') AS brand,
              COALESCE(vehicle.plate, '') AS plate,
              COALESCE(vehicle.engine_volume_cc::text, '') AS engine_volume,
              COALESCE(vehicle.fuel_type::text, 'ba95') AS fuel_type,
              COALESCE(vehicle.consumption_l_per_100km, 0) AS consumption,
              COALESCE(vehicle.secondary_fuel_type::text, '') AS secondary_fuel_type,
              COALESCE(vehicle.secondary_consumption_per_100km, 0) AS secondary_consumption,
              COALESCE(vehicle.helios_id, '') AS helios_id,
              COALESCE(vehicle.source_system::text, 'local') AS source_system,
              COALESCE(vehicle.helios_export_status::text, 'not_ready') AS helios_export_status,
              vehicle.helios_export_requested_at,
              vehicle.helios_exported_at,
              vehicle.helios_export_error,
              COALESCE((
                SELECT jsonb_agg(to_jsonb(document_row) ORDER BY document_row."uploadedAt")
                FROM (
                  SELECT
                    document.id::text AS id,
                    document.client_document_id AS "clientDocumentId",
                    document.document_kind AS "documentKind",
                    document.file_name AS "fileName",
                    document.content_type AS "contentType",
                    document.byte_size AS "byteSize",
                    document.sha256,
                    document.uploaded_at AS "uploadedAt"
                  FROM travel.vehicle_document document
                  WHERE document.vehicle_id = vehicle.id
                ) document_row
              ), '[]'::jsonb) AS documents,
              vehicle.is_default,
              vehicle.is_private
            FROM travel.vehicle vehicle
            WHERE vehicle.owner_user_id = u.id
              AND vehicle.is_active
          ) vehicle_list
        ), '[]'::jsonb)
      )::text
      FROM travel.app_user u
      LEFT JOIN travel.employee_profile ep ON ep.user_id = u.id
      LEFT JOIN travel.app_user approver ON approver.id = ep.default_approver_user_id
      WHERE u.id = :'user_id'::uuid;
    """
    profile = run_psql_json(sql, {"user_id": user_id})
    profile["email_salutation_auto"] = czech_vocative(profile.get("display_name") or "")
    approvers = get_user_approver_options(user_id)
    profile["approver_options"] = approvers
    selected = next((approver for approver in approvers if approver.get("is_default")), None)
    if selected:
        profile["default_approver_user_id"] = selected["id"]
        profile["default_approver_name"] = selected["name"]
    return profile


@app.get("/api/users/me/profile")
@require_auth
def my_profile():
    return jsonify({"profile": get_user_profile(request.current_user["user_id"])})


@app.put("/api/users/me/profile")
@require_auth
def save_my_profile():
    payload = request.get_json(silent=True) or {}
    user_id = request.current_user["user_id"]
    if not has_role(request.current_user, "admin"):
        # Osobni cislo urcuje vazbu na Helios; bezny uzivatel si ho nesmi zmenit na cizi.
        payload["personal_number"] = str(get_user_profile(user_id).get("personal_number") or "")
        # Stejne tak Helios ID (podle nej se paruje); prazdna hodnota = ponechat stavajici.
        payload.pop("heliosEmployeeId", None)
        payload["helios_employee_id"] = ""
    saved = save_profile_payload(user_id, request.current_user, payload)
    if saved.get("error"):
        return jsonify({"error": saved["error"]}), saved.get("status", 400)
    return jsonify({"profile": get_user_profile(user_id)})


def find_personal_number_conflict(personal_number: str, user_id: str = "") -> dict | None:
    if not personal_number:
        return None
    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          ep.user_id::text AS user_id,
          COALESCE(u.display_name, ep.display_name, '') AS display_name,
          COALESCE(u.email::text, ep.email::text, '') AS email
        FROM travel.employee_profile ep
        LEFT JOIN travel.app_user u ON u.id = ep.user_id
        WHERE ep.personal_number = :'personal_number'
          AND (
            NULLIF(:'user_id', '') IS NULL
            OR ep.user_id IS DISTINCT FROM NULLIF(:'user_id', '')::uuid
          )
        LIMIT 1
      ) t;
    """
    return run_psql_json(sql, {"personal_number": personal_number, "user_id": user_id}) or None


def find_user_identity_conflict(login_name: str, email: str = "", user_id: str = "") -> dict | None:
    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          u.id::text AS user_id,
          CASE
            WHEN u.login_name = :'login_name'::citext THEN 'login_exists'
            ELSE 'email_exists'
          END AS error
        FROM travel.app_user u
        WHERE (
            NULLIF(:'user_id', '') IS NULL
            OR u.id <> NULLIF(:'user_id', '')::uuid
          )
          AND (
            u.login_name = :'login_name'::citext
            OR (
              -- e-mail muze byt sdileny (prodejny), nesmi jen kolidovat s cizim loginem
              NULLIF(:'email', '') IS NOT NULL
              AND u.login_name = :'email'::citext
            )
          )
        ORDER BY CASE WHEN u.login_name = :'login_name'::citext THEN 0 ELSE 1 END
        LIMIT 1
      ) t;
    """
    return run_psql_json(sql, {"login_name": login_name, "email": email, "user_id": user_id}) or None


def save_profile_payload(
    user_id: str,
    current_user: dict,
    payload: dict,
    *,
    source_system: str = "local",
    sync_vehicles: bool = True,
) -> dict:
    display_name = str(payload.get("display_name") or current_user.get("display_name") or "").strip()
    is_helios_sync = source_system == "helios"
    email = str((current_user.get("email") if is_helios_sync else payload.get("email")) or current_user.get("email") or "").strip()
    personal_number = str(payload.get("personal_number") or "").strip()
    default_transport_kind = str(payload.get("default_transport_kind") or "private_car")
    default_approver_user_id = valid_uuid(payload.get("default_approver_user_id"))
    helios_employee_id = str(payload.get("helios_employee_id") or payload.get("heliosEmployeeId") or "").strip()
    helios_payload = payload.get("helios_payload") if isinstance(payload.get("helios_payload"), dict) else None
    if default_transport_kind not in TRANSPORT_KINDS:
        default_transport_kind = "private_car"
    if not display_name:
        return {"error": "missing_display_name", "status": 400}
    if personal_number and find_personal_number_conflict(personal_number, user_id):
        return {"error": "personal_number_exists", "status": 409}

    sql = """
      WITH updated_user AS (
        UPDATE travel.app_user u
        SET display_name = :'display_name',
            email = CASE
              WHEN :'source_system' = 'helios' THEN u.email
              ELSE NULLIF(:'email', '')::citext
            END,
            source_system = CASE
              WHEN :'source_system' = 'helios' THEN 'mixed'::travel.user_source
              WHEN u.source_system = 'helios' THEN 'mixed'::travel.user_source
              ELSE u.source_system
            END,
            email_salutation = CASE
              WHEN :'has_email_salutation' = 'true' THEN NULLIF(:'email_salutation', '')
              ELSE u.email_salutation
            END,
            helios_employee_id = COALESCE(NULLIF(:'helios_employee_id', ''), u.helios_employee_id),
            helios_personal_number = CASE WHEN :'source_system' = 'helios' THEN :'personal_number' ELSE u.helios_personal_number END,
            last_synced_at = CASE WHEN :'source_system' = 'helios' THEN now() ELSE u.last_synced_at END
        WHERE u.id = :'user_id'::uuid
        RETURNING u.id, u.login_name, u.email, u.display_name
      ),
      saved_profile AS (
        INSERT INTO travel.employee_profile(
          user_id,
          personal_number,
          display_name,
          email,
          address,
          phone,
          organization_name,
          work_start,
          work_end,
          cost_center_code,
          cost_center_name,
          department_name,
          default_transport_kind,
          helios_employee_id,
          helios_payload,
          last_synced_at,
          is_active
        )
        SELECT
          updated_user.id,
          NULLIF(:'personal_number', ''),
          updated_user.display_name,
          updated_user.email,
          NULLIF(:'address', ''),
          NULLIF(:'phone', ''),
          NULLIF(:'organization_name', ''),
          COALESCE(NULLIF(:'work_start', '')::time, '08:00'::time),
          COALESCE(NULLIF(:'work_end', '')::time, '16:30'::time),
          NULLIF(:'cost_center_code', ''),
          NULLIF(:'cost_center_name', ''),
          NULLIF(:'department_name', ''),
          :'default_transport_kind'::travel.transport_kind,
          NULLIF(:'helios_employee_id', ''),
          NULLIF(:'helios_payload', '')::jsonb,
          CASE WHEN :'source_system' = 'helios' THEN now() ELSE NULL END,
          true
        FROM updated_user
        ON CONFLICT (user_id) DO UPDATE
        SET personal_number = EXCLUDED.personal_number,
            display_name = EXCLUDED.display_name,
            email = EXCLUDED.email,
            address = EXCLUDED.address,
            phone = EXCLUDED.phone,
            organization_name = EXCLUDED.organization_name,
            work_start = EXCLUDED.work_start,
            work_end = EXCLUDED.work_end,
            cost_center_code = EXCLUDED.cost_center_code,
            cost_center_name = EXCLUDED.cost_center_name,
            department_name = EXCLUDED.department_name,
            default_transport_kind = EXCLUDED.default_transport_kind,
            helios_employee_id = COALESCE(EXCLUDED.helios_employee_id, travel.employee_profile.helios_employee_id),
            helios_payload = COALESCE(EXCLUDED.helios_payload, travel.employee_profile.helios_payload),
            last_synced_at = COALESCE(EXCLUDED.last_synced_at, travel.employee_profile.last_synced_at),
            is_active = true
        RETURNING id
      )
      SELECT jsonb_build_object('ok', true, 'profile_id', (SELECT id::text FROM saved_profile))::text;
    """
    run_psql_json(
        sql,
        {
            "user_id": user_id,
            "display_name": display_name,
            "email": email,
            "has_email_salutation": "true" if "email_salutation" in payload else "false",
            "email_salutation": str(payload.get("email_salutation") or "").strip(),
            "personal_number": personal_number,
            "address": payload.get("address") or "",
            "phone": payload.get("phone") or "",
            "organization_name": payload.get("organization_name") or "",
            "work_start": payload.get("work_start") or "",
            "work_end": payload.get("work_end") or "",
            "cost_center_code": payload.get("cost_center_code") or "",
            "cost_center_name": payload.get("cost_center_name") or "",
            "department_name": payload.get("department_name") or "",
            "default_transport_kind": default_transport_kind,
            "source_system": "helios" if source_system == "helios" else "local",
            "helios_employee_id": helios_employee_id,
            "helios_payload": json.dumps(helios_payload, ensure_ascii=False) if helios_payload else "",
        },
    )
    if sync_vehicles:
        save_user_vehicles(user_id, normalize_vehicles(payload))
    if default_approver_user_id:
        try:
            save_user_default_approver(user_id, default_approver_user_id)
        except DatabaseError:
            return {"error": "approver_not_available", "status": 400}
    return {"ok": True}


@app.post("/api/users/me/erp-sync")
@require_auth
def sync_my_profile_from_erp():
    payload = request.get_json(silent=True) or {}
    user_id = request.current_user["user_id"]
    personal_number = str(payload.get("personal_number") or "").strip()
    if not has_role(request.current_user, "admin"):
        # Bezny uzivatel synchronizuje jen sve vlastni osobni cislo (nastavi ho Helios nebo spravce).
        personal_number = ""
    current_profile = None
    if not personal_number:
        current_profile = get_user_profile(user_id)
        personal_number = str(current_profile.get("personal_number") or "").strip()
    if not personal_number:
        return jsonify({"error": "missing_personal_number"}), 400

    employee_row = fetch_erp_employee(personal_number)
    if not employee_row:
        return jsonify({"error": "erp_employee_not_found"}), 404

    vehicle_rows = fetch_erp_vehicles(personal_number)
    if current_profile is None:
        current_profile = get_user_profile(user_id)
    profile_payload = erp_employee_to_profile_payload(
        employee_row,
        personal_number,
        request.current_user,
        current_profile,
    )
    save_result = save_profile_payload(
        user_id,
        request.current_user,
        profile_payload,
        source_system="helios",
        sync_vehicles=False,
    )
    if save_result.get("error"):
        return jsonify({"error": save_result["error"]}), save_result.get("status", 400)

    vehicle_payloads = [
        vehicle
        for vehicle in (
            erp_vehicle_to_payload(row, personal_number, index)
            for index, row in enumerate(vehicle_rows or [])
        )
        if vehicle
    ]
    vehicle_sync = save_erp_vehicles(user_id, vehicle_payloads)
    role_sync = sync_erp_user_roles(user_id, employee_row)

    return jsonify(
        {
            "profile": get_user_profile(user_id),
            "erp": {
                "employeeFound": True,
                "vehicleCount": len(vehicle_payloads),
                "vehicleSync": vehicle_sync,
                "roleSync": role_sync,
            },
        }
    )


@app.get("/api/vehicles/<vehicle_id>/documents/<document_id>")
@require_auth
def download_vehicle_document(vehicle_id, document_id):
    vehicle_uuid = valid_uuid(vehicle_id)
    document_uuid = valid_uuid(document_id)
    if not vehicle_uuid or not document_uuid:
        return jsonify({"error": "not_found"}), 404

    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          document.file_name AS file_name,
          document.content_type AS content_type,
          document.storage_key AS storage_key
        FROM travel.vehicle_document document
        JOIN travel.vehicle vehicle ON vehicle.id = document.vehicle_id
        WHERE document.id = :'document_id'::uuid
          AND vehicle.id = :'vehicle_id'::uuid
          AND (
            vehicle.owner_user_id = :'user_id'::uuid
            OR EXISTS (
              SELECT 1
              FROM travel.user_role ur
              JOIN travel.role role ON role.id = ur.role_id
              WHERE ur.user_id = :'user_id'::uuid
                AND role.code = 'admin'
            )
          )
        LIMIT 1
      ) t;
    """
    document = run_psql_json(
        sql,
        {
            "vehicle_id": vehicle_uuid,
            "document_id": document_uuid,
            "user_id": request.current_user["user_id"],
        },
    )
    if not document:
        return jsonify({"error": "not_found"}), 404

    target = (ATTACHMENT_DIR / document["storage_key"]).resolve()
    attachment_root = ATTACHMENT_DIR.resolve()
    if attachment_root not in target.parents or not target.exists():
        return jsonify({"error": "not_found"}), 404

    return send_file(
        target,
        mimetype=document.get("content_type") or "application/octet-stream",
        download_name=document.get("file_name") or "OTP",
        as_attachment=False,
    )


@app.post("/api/auth/logout")
@require_auth
def logout():
    auth = request.headers.get("Authorization", "")
    hashed = token_hash(auth.removeprefix("Bearer ").strip())
    sql = """
      WITH updated AS (
        UPDATE travel.auth_session
        SET revoked_at = now()
        WHERE token_hash = :'token_hash'
        RETURNING id
      )
      SELECT jsonb_build_object('ok', true, 'revoked', (SELECT count(*) FROM updated))::text;
    """
    run_psql_json(sql, {"token_hash": hashed})
    return jsonify({"ok": True})

ROLE_BASED_APPROVAL_SQL = """
  WITH stage_def AS (
    SELECT * FROM (VALUES
      ('accounting'::travel.approval_stage, 1, 'accountant', 'submitted'::travel.order_status),
      ('final'::travel.approval_stage, 3, 'final_approver', 'preapproved'::travel.order_status)
    ) AS d(stage, step_no, role_code, order_status)
  ),
  waiting AS (
    -- prikazy, ktere prave cekaji na krok rozdeleny podle role (ucetni / definitivni schvalovatel)
    SELECT DISTINCT o.id AS order_id, o.owner_user_id, d.stage, d.step_no, d.role_code,
           (SELECT m.approver_user_id FROM travel.approval_request m
             WHERE m.travel_order_id = o.id AND m.stage = 'manager' AND m.status = 'approved'
             ORDER BY m.decided_at DESC NULLS LAST LIMIT 1) AS preapprover_id
    FROM travel.travel_order o
    JOIN travel.approval_request ar ON ar.travel_order_id = o.id AND ar.status = 'pending'
    JOIN stage_def d ON d.stage = ar.stage AND d.order_status = o.status
  ),
  eligible AS (
    SELECT w.order_id, w.stage, w.step_no, u.id AS user_id
    FROM waiting w
    JOIN travel.role r ON r.code = w.role_code
    JOIN travel.user_role ur ON ur.role_id = r.id
    JOIN travel.app_user u ON u.id = ur.user_id AND u.is_active
    WHERE u.id <> w.owner_user_id
      AND (w.stage <> 'final' OR w.preapprover_id IS NULL OR u.id <> w.preapprover_id)
  ),
  added AS (
    INSERT INTO travel.approval_request(travel_order_id, step_no, approver_user_id, status, requested_at, due_at, stage)
    SELECT e.order_id, e.step_no, e.user_id, 'pending', now(), now() + interval '2 days', e.stage
    FROM eligible e
    WHERE NOT EXISTS (
      SELECT 1 FROM travel.approval_request x
      WHERE x.travel_order_id = e.order_id AND x.approver_user_id = e.user_id AND x.stage = e.stage AND x.status = 'pending'
    )
    ON CONFLICT (travel_order_id, step_no, approver_user_id) DO UPDATE
    SET status = 'pending', requested_at = now(), due_at = now() + interval '2 days',
        decided_at = NULL, decision_comment = NULL, rejection_reason = NULL, stage = EXCLUDED.stage
    RETURNING id
  ),
  removed AS (
    -- komu role zmizela, tomu ukol zmizi (jen kdyz zbyde nekdo jiny, aby prikaz neuvizl)
    UPDATE travel.approval_request ar
    SET status = 'cancelled', decided_at = now(), decision_comment = 'Úkol zrušen: uživatel už nemá potřebnou roli.'
    FROM waiting w
    WHERE ar.travel_order_id = w.order_id
      AND ar.stage = w.stage
      AND ar.status = 'pending'
      AND NOT EXISTS (SELECT 1 FROM eligible e WHERE e.order_id = w.order_id AND e.stage = w.stage AND e.user_id = ar.approver_user_id)
      AND EXISTS (SELECT 1 FROM eligible e WHERE e.order_id = w.order_id AND e.stage = w.stage)
    RETURNING ar.id
  )
  SELECT jsonb_build_object('added', (SELECT count(*) FROM added), 'removed', (SELECT count(*) FROM removed))::text;
"""


def refresh_role_based_approvals() -> dict:
    """Ukoly kroku Kontrola ucetni a Definitivni schvaleni podle aktualnich roli (nejen podle stavu pri odeslani)."""
    try:
        return run_psql_json(ROLE_BASED_APPROVAL_SQL) or {}
    except Exception as exc:  # nesmi shodit nacteni prehledu
        print(f"[approvals] Prepocet ukolu podle roli selhal: {exc}", flush=True)
        return {}


@app.get("/api/approver/dashboard")
@require_auth
def approver_dashboard():
    refresh_role_based_approvals()
    user_id = request.current_user["user_id"]
    summary_sql = """
      SELECT COALESCE(
        (
          SELECT to_jsonb(t)
          FROM (
            SELECT pending_count, overdue_count, oldest_requested_at, nearest_due_at, pending_gross_amount
            FROM travel.v_approver_dashboard
            WHERE approver_user_id = :'user_id'::uuid
          ) t
        ),
        '{"pending_count":0,"overdue_count":0,"pending_gross_amount":0}'::jsonb
      )::text;
    """
    orders_sql = """
      SELECT COALESCE(jsonb_agg(to_jsonb(t)), '[]'::jsonb)::text
      FROM (
        SELECT
          v.item_type,
          v.approval_request_id::text,
          v.travel_order_id::text,
          v.travel_request_id::text,
          COALESCE(ar.stage::text, 'manager') AS stage,
          v.item_no AS order_no,
          v.item_status,
          v.purpose,
          v.destination,
          v.requester_name,
          v.gross_amount,
          v.balance_rounded,
          v.requested_at,
          v.due_at,
          v.is_overdue,
          COALESCE(tot.transport_amount, 0) AS transport_amount,
          req.max_transport_amount
        FROM travel.v_approver_pending_orders v
        LEFT JOIN travel.approval_request ar ON ar.id = v.approval_request_id
        LEFT JOIN travel.travel_order ord ON ord.id = v.travel_order_id
        LEFT JOIN travel.travel_order_total tot ON tot.travel_order_id = v.travel_order_id
        LEFT JOIN travel.travel_request req ON req.id = ord.travel_request_id
        WHERE v.approver_user_id = :'user_id'::uuid
          AND v.item_type = 'order'
        ORDER BY is_overdue DESC, due_at NULLS LAST, requested_at
        LIMIT 50
      ) t;
    """
    return jsonify(
        {
            "summary": run_psql_json(summary_sql, {"user_id": user_id}),
            "orders": run_psql_json(orders_sql, {"user_id": user_id}),
        }
    )


@app.get("/api/travel-orders/my/statuses")
@require_auth
def my_travel_order_statuses():
    user_id = request.current_user["user_id"]
    sql = """
      SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t."updatedAt" DESC), '[]'::jsonb)::text
      FROM (
        SELECT
          o.id::text AS "travelOrderId",
          o.order_no AS "orderNo",
          o.owner_user_id::text AS "ownerUserId",
          o.travel_request_id::text AS "travelRequestId",
          tr.request_no AS "requestNo",
          o.status::text AS status,
          o.export_status::text AS "exportStatus",
          total.calculation_snapshot AS "calculationSnapshot",
          COALESCE(o.helios_document_id, '') AS "heliosDocumentId",
          o.helios_exported_at AS "heliosExportedAt",
          o.current_approver_user_id::text AS "currentApproverUserId",
          current_approver.display_name AS "currentApproverName",
          o.submitted_at AS "submittedAt",
          o.approved_at AS "approvedAt",
          o.rejected_at AS "rejectedAt",
          o.updated_at AS "updatedAt",
          latest_approval.status::text AS "approvalStatus",
          latest_approval.stage::text AS "approvalStage",
          latest_approval.decided_at AS "approvalDecidedAt",
          latest_approval.decision_comment AS "approvalDecisionComment"
        FROM travel.travel_order o
        LEFT JOIN travel.travel_request tr ON tr.id = o.travel_request_id
        LEFT JOIN travel.travel_order_total total ON total.travel_order_id = o.id
        LEFT JOIN travel.app_user current_approver ON current_approver.id = o.current_approver_user_id
        LEFT JOIN LATERAL (
          SELECT ar.status, ar.decided_at, ar.decision_comment, ar.stage
          FROM travel.approval_request ar
          WHERE ar.travel_order_id = o.id
          -- cekajici krok ma prednost (rozhodnuti a dalsi krok vznikaji ve stejnem okamziku)
          ORDER BY (ar.status = 'pending') DESC, COALESCE(ar.decided_at, ar.requested_at) DESC, (ar.status = 'cancelled') ASC, ar.step_no DESC
          LIMIT 1
        ) latest_approval ON true
        WHERE o.owner_user_id = :'user_id'::uuid
      ) t;
    """
    result = run_psql_json(sql, {"user_id": user_id})
    print(f"DEBUG my_travel_order_statuses: user_id={user_id}, returned {len(result) if isinstance(result, list) else 'non-list'} orders")
    if isinstance(result, list):
        for order in result:
            print(f"  - Order {order.get('orderNo')}: ownerUserId={order.get('ownerUserId')}")
    return jsonify(result)


@app.post("/api/travel-requests")
@require_auth
def save_travel_request():
    payload = request.get_json(silent=True) or {}
    request_id = valid_uuid(payload.get("id"))
    destination = str(payload.get("destination") or "").strip()
    purpose = str(payload.get("purpose") or "").strip()
    start_at = str(payload.get("startAt") or "").strip()
    end_at = str(payload.get("endAt") or "").strip()
    transport = str(payload.get("transport") or "").strip()
    approver_user_id = valid_uuid(payload.get("approverUserId"))

    if not destination:
        return jsonify({"error": "missing_destination"}), 400
    if not purpose:
        return jsonify({"error": "missing_purpose"}), 400
    if not start_at or not end_at:
        return jsonify({"error": "missing_dates"}), 400
    if not approver_user_id:
        return jsonify({"error": "missing_approver"}), 400
    if approver_user_id == request.current_user["user_id"]:
        return jsonify({"error": "self_approver_not_allowed"}), 400

    request_no = ensure_unique_request_number(str(payload.get("requestNo") or "").strip(), request_id)
    sql = """
      WITH saved AS (
        INSERT INTO travel.travel_request(
          id, request_no, owner_user_id, approver_user_id,
          destination, start_at, end_at, purpose, transport, status
        )
        VALUES (
          COALESCE(NULLIF(:'request_id', '')::uuid, gen_random_uuid()),
          :'request_no',
          :'owner_user_id'::uuid,
          :'approver_user_id'::uuid,
          :'destination',
          :'start_at'::timestamptz,
          :'end_at'::timestamptz,
          :'purpose',
          NULLIF(:'transport', ''),
          'draft'
        )
        ON CONFLICT (id) DO UPDATE
        SET approver_user_id = EXCLUDED.approver_user_id,
            destination = EXCLUDED.destination,
            start_at = EXCLUDED.start_at,
            end_at = EXCLUDED.end_at,
            purpose = EXCLUDED.purpose,
            transport = EXCLUDED.transport,
            updated_at = now()
        WHERE travel.travel_request.owner_user_id = :'owner_user_id'::uuid
          AND travel.travel_request.status IN ('draft', 'rejected')
        RETURNING id, request_no, status
      )
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT id::text AS id, request_no AS "requestNo", status::text AS status
        FROM saved
      ) t;
    """
    saved = run_psql_json(
        sql,
        {
            "request_id": request_id or "",
            "request_no": request_no,
            "owner_user_id": request.current_user["user_id"],
            "approver_user_id": approver_user_id,
            "destination": destination,
            "start_at": start_at,
            "end_at": end_at,
            "purpose": purpose,
            "transport": transport,
        },
    )
    if not saved or not saved.get("id"):
        return jsonify({"error": "request_save_failed"}), 400
    return jsonify({"request": saved})


@app.post("/api/travel-requests/<travel_request_id>/submit")
@require_auth
def submit_travel_request(travel_request_id):
    request_id = valid_uuid(travel_request_id)
    if not request_id:
        return jsonify({"error": "invalid_request_id"}), 400

    sql = """
      WITH updated AS (
        UPDATE travel.travel_request r
        SET status = 'submitted',
            submitted_at = now(),
            approved_at = NULL,
            rejected_at = NULL,
            rejection_reason = NULL,
            updated_at = now()
        WHERE r.id = :'request_id'::uuid
          AND r.owner_user_id = :'owner_user_id'::uuid
          AND r.status IN ('draft', 'rejected')
        RETURNING r.id, r.request_no, r.approver_user_id, r.destination, r.start_at, r.end_at, r.purpose
      ),
      notify AS (
        INSERT INTO travel.notification(
          recipient_user_id, channel, status, type_code, title, message, object_type, object_id, action_url
        )
        SELECT
          u.approver_user_id,
          'in_app',
          'queued',
          'travel_request_submitted',
          'Nová žádost o vycestování',
          'Žádost ' || u.request_no || ' čeká na schválení.',
          'travel_request',
          u.id,
          '/approvals'
        FROM updated u
        RETURNING id
      )
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          u.id::text AS id,
          u.request_no AS "requestNo",
          u.approver_user_id::text AS "approverUserId",
          (SELECT id::text FROM notify LIMIT 1) AS "notificationId"
        FROM updated u
      ) t;
    """
    submitted = run_psql_json(
        sql,
        {"request_id": request_id, "owner_user_id": request.current_user["user_id"]},
    )
    if not submitted or not submitted.get("id"):
        return jsonify({"error": "request_submit_failed"}), 400

    approver = get_user_contact(submitted.get("approverUserId") or "")
    to_email = str(approver.get("email") or "").strip()
    sent = False
    err = ""
    if to_email:
        link = (APP_BASE_URL or request.url_root).rstrip("/") + "/approvals"
        sent, err = send_app_email(
            to_email,
            f"Žádost o vycestování ke schválení: {submitted.get('requestNo')}",
            (
                f"{email_greeting(approver)}\n\n"
                f"byla vám přiřazena žádost o vycestování {submitted.get('requestNo')} ke schválení.\n"
                f"Odkaz: {link}\n"
            ),
        )
    submitted["emailSent"] = sent
    if err and EMAIL_DEV_MODE:
        submitted["emailError"] = err
    return jsonify({"submission": submitted})


@app.get("/api/travel-requests/my")
@require_auth
def my_travel_requests():
    sql = """
      SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t."updatedAt" DESC), '[]'::jsonb)::text
      FROM (
        SELECT
          r.id::text AS id,
          r.request_no AS "requestNo",
          r.status::text AS status,
          r.destination AS destination,
          r.start_at AS "startAt",
          r.end_at AS "endAt",
          r.purpose AS purpose,
          r.transport AS transport,
          r.max_transport_amount AS "maxTransportAmount",
          r.approver_user_id::text AS "approverUserId",
          a.display_name AS "approverName",
          r.submitted_at AS "submittedAt",
          r.approved_at AS "approvedAt",
          r.rejected_at AS "rejectedAt",
          r.rejection_reason AS "rejectionReason",
          r.updated_at AS "updatedAt"
        FROM travel.travel_request r
        LEFT JOIN travel.app_user a ON a.id = r.approver_user_id
        WHERE r.owner_user_id = :'owner_user_id'::uuid
      ) t;
    """
    return jsonify(run_psql_json(sql, {"owner_user_id": request.current_user["user_id"]}))


@app.get("/api/travel-requests/my/approved-without-order")
@require_auth
def my_approved_requests_without_order():
    sql = """
      SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t."approvedAt" DESC), '[]'::jsonb)::text
      FROM (
        SELECT
          r.id::text AS id,
          r.request_no AS "requestNo",
          r.destination,
          r.start_at AS "startAt",
          r.end_at AS "endAt",
          r.purpose,
          r.transport,
          r.max_transport_amount AS "maxTransportAmount",
          r.approved_at AS "approvedAt"
        FROM travel.travel_request r
        LEFT JOIN travel.travel_order o ON o.travel_request_id = r.id
        WHERE r.owner_user_id = :'owner_user_id'::uuid
          AND r.status = 'approved'
          AND o.id IS NULL
      ) t;
    """
    return jsonify(run_psql_json(sql, {"owner_user_id": request.current_user["user_id"]}))


@app.get("/api/travel-requests/pending")
@require_auth
def pending_travel_requests():
    user_id = request.current_user["user_id"]
    can_review_any = has_role(request.current_user, "admin")
    sql = """
      SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t."submittedAt" ASC), '[]'::jsonb)::text
      FROM (
        SELECT
          r.id::text AS id,
          r.request_no AS "requestNo",
          r.owner_user_id::text AS "ownerUserId",
          owner.display_name AS "ownerName",
          owner.email::text AS "ownerEmail",
          r.destination,
          r.start_at AS "startAt",
          r.end_at AS "endAt",
          r.purpose,
          r.transport,
          r.submitted_at AS "submittedAt"
        FROM travel.travel_request r
        JOIN travel.app_user owner ON owner.id = r.owner_user_id
        WHERE r.status = 'submitted'
          AND (r.approver_user_id = :'user_id'::uuid OR :'can_review_any'::boolean)
      ) t;
    """
    return jsonify(
        run_psql_json(
            sql,
            {
                "user_id": user_id,
                "can_review_any": "true" if can_review_any else "false",
            },
        )
    )


def format_czk_amount(value) -> str:
    text = f"{float(value or 0):,.2f}".replace(",", " ").replace(".", ",")
    if text.endswith(",00"):
        text = text[:-3]
    return f"{text} Kč"


@app.get("/api/travel-requests/<travel_request_id>/limits")
@require_auth
def travel_request_limits(travel_request_id):
    request_id = valid_uuid(travel_request_id)
    if not request_id:
        return jsonify({"error": "invalid_request_id"}), 400
    user = request.current_user
    can_review_any = has_role(user, "admin") or has_role(user, "accountant")
    sql = """
      SELECT COALESCE((
        SELECT jsonb_build_object(
          'id', r.id::text,
          'requestNo', r.request_no,
          'status', r.status::text,
          'maxTransportAmount', r.max_transport_amount,
          'approvedAt', r.approved_at,
          'approverName', approver.display_name
        )
        FROM travel.travel_request r
        LEFT JOIN travel.app_user approver ON approver.id = r.approver_user_id
        WHERE r.id = :'request_id'::uuid
          AND (
            :'can_review_any'::boolean
            OR r.owner_user_id = :'user_id'::uuid
            OR r.approver_user_id = :'user_id'::uuid
            OR EXISTS (
              SELECT 1
              FROM travel.travel_order o
              JOIN travel.approval_request ar ON ar.travel_order_id = o.id
              WHERE o.travel_request_id = r.id
                AND ar.approver_user_id = :'user_id'::uuid
            )
          )
      ), '{}'::jsonb)::text;
    """
    limits = run_psql_json(
        sql,
        {
            "request_id": request_id,
            "user_id": user["user_id"],
            "can_review_any": "true" if can_review_any else "false",
        },
    )
    if not limits or not limits.get("id"):
        return jsonify({"error": "request_not_found"}), 404
    return jsonify(limits)


@app.post("/api/travel-requests/<travel_request_id>/decision")
@require_auth
def travel_request_decision(travel_request_id):
    request_id = valid_uuid(travel_request_id)
    if not request_id:
        return jsonify({"error": "invalid_request_id"}), 400

    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action") or "").strip()
    reason = str(payload.get("reason") or "").strip()
    if action not in {"approved", "rejected"}:
        return jsonify({"error": "invalid_action"}), 400
    if action == "rejected" and not reason:
        return jsonify({"error": "missing_rejection_reason"}), 400
    max_transport = ""
    if action == "approved":
        raw_max_transport = payload.get("maxTransportAmount")
        if isinstance(raw_max_transport, bool):
            return jsonify({"error": "invalid_max_transport"}), 400
        if isinstance(raw_max_transport, (int, float)):
            raw_max_transport = repr(raw_max_transport)
        # vsechny druhy mezer pryc (i pevna a uzka), desetinna carka -> tecka
        raw_max_transport = re.sub(r"\s+", "", str(raw_max_transport or "")).replace(",", ".")
        if not raw_max_transport:
            return jsonify({"error": "missing_max_transport"}), 400
        # jen cislice s nejvyse dvema desetinnymi misty (zadne 1e3, 1_000 ani jine cislice)
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?|[0-9]+\.0+", raw_max_transport):
            return jsonify({"error": "invalid_max_transport"}), 400
        try:
            max_transport_value = float(raw_max_transport)
        except ValueError:
            return jsonify({"error": "invalid_max_transport"}), 400
        if not math.isfinite(max_transport_value) or max_transport_value < 0 or max_transport_value > 9_999_999:
            return jsonify({"error": "invalid_max_transport"}), 400
        max_transport = f"{max_transport_value:.2f}"

    user_id = request.current_user["user_id"]
    can_review_any = has_role(request.current_user, "admin")
    sql = """
      WITH decided AS (
        UPDATE travel.travel_request r
        SET status = CASE WHEN :'action' = 'approved' THEN 'approved'::travel.request_status ELSE 'rejected'::travel.request_status END,
            approved_at = CASE WHEN :'action' = 'approved' THEN now() ELSE NULL END,
            rejected_at = CASE WHEN :'action' = 'rejected' THEN now() ELSE NULL END,
            rejection_reason = CASE WHEN :'action' = 'rejected' THEN NULLIF(:'reason', '') ELSE NULL END,
            max_transport_amount = CASE WHEN :'action' = 'approved' THEN NULLIF(:'max_transport', '')::numeric ELSE NULL END,
            updated_at = now()
        WHERE r.id = :'request_id'::uuid
          AND r.status = 'submitted'
          AND (r.approver_user_id = :'user_id'::uuid OR :'can_review_any'::boolean)
        RETURNING r.id, r.request_no, r.owner_user_id, r.status, r.rejection_reason
      ),
      notify AS (
        INSERT INTO travel.notification(
          recipient_user_id, channel, status, type_code, title, message, object_type, object_id, action_url
        )
        SELECT
          d.owner_user_id,
          'in_app',
          'queued',
          'travel_request_decided',
          'Rozhodnutí o žádosti o vycestování',
          CASE
            WHEN d.status = 'approved'::travel.request_status THEN 'Žádost ' || d.request_no || ' byla schválena.'
            ELSE 'Žádost ' || d.request_no || ' byla zamítnuta: ' || COALESCE(d.rejection_reason, '')
          END,
          'travel_request',
          d.id,
          '/'
        FROM decided d
        RETURNING id
      )
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          d.id::text AS id,
          d.request_no AS "requestNo",
          d.owner_user_id::text AS "ownerUserId",
          d.status::text AS status,
          COALESCE(d.rejection_reason, '') AS "rejectionReason",
          (SELECT id::text FROM notify LIMIT 1) AS "notificationId"
        FROM decided d
      ) t;
    """
    decision = run_psql_json(
        sql,
        {
            "request_id": request_id,
            "action": action,
            "reason": reason,
            "max_transport": max_transport,
            "user_id": user_id,
            "can_review_any": "true" if can_review_any else "false",
        },
    )
    if not decision or not decision.get("id"):
        return jsonify({"error": "request_decision_failed"}), 400

    owner = get_user_contact(decision.get("ownerUserId") or "")
    to_email = str(owner.get("email") or "").strip()
    sent = False
    err = ""
    if to_email:
        if decision.get("status") == "approved":
            body = f"{email_greeting(owner)}\n\nvaše žádost {decision.get('requestNo')} byla schválena.\n"
            if max_transport:
                body += f"Schválené maximální dopravné: {format_czk_amount(max_transport)}.\n"
        else:
            body = (
                f"{email_greeting(owner)}\n\nvaše žádost {decision.get('requestNo')} byla zamítnuta.\n"
                f"Důvod: {decision.get('rejectionReason')}\n"
            )
        sent, err = send_app_email(to_email, f"Rozhodnutí o žádosti: {decision.get('requestNo')}", body)
    decision["emailSent"] = sent
    if err and EMAIL_DEV_MODE:
        decision["emailError"] = err
    return jsonify({"decision": decision})


@app.get("/api/approval-requests/<approval_request_id>/detail")
@require_auth
def approval_request_detail(approval_request_id):
    request_id = valid_uuid(approval_request_id)
    if not request_id:
        return jsonify({"error": "invalid_approval_request"}), 400

    user = request.current_user
    can_review_any = has_role(user, "admin") or has_role(user, "accountant")
    sql = """
      WITH selected AS (
        SELECT ar.*
        FROM travel.approval_request ar
        WHERE ar.id = :'approval_request_id'::uuid
          AND (ar.approver_user_id = :'user_id'::uuid OR :'can_review_any'::boolean)
        LIMIT 1
      ),
      order_row AS (
        SELECT o.*
        FROM travel.travel_order o
        JOIN selected ar ON ar.travel_order_id = o.id
      )
      SELECT to_jsonb(t)::text
      FROM (
        SELECT
          jsonb_build_object(
            'id', selected.id::text,
            'stage', selected.stage::text,
            'status', selected.status,
            'stepNo', selected.step_no,
            'requestedAt', selected.requested_at,
            'dueAt', selected.due_at,
            'decidedAt', selected.decided_at,
            'decisionComment', selected.decision_comment,
            'isOverdue', selected.due_at IS NOT NULL AND selected.due_at < now()
          ) AS approval,
          jsonb_build_object(
            'id', order_row.id::text,
            'number', order_row.order_no,
            'status', order_row.status,
            'approvalStage', selected.stage::text,
            'travelRequestId', order_row.travel_request_id::text,
            'purpose', order_row.purpose,
            'destination', order_row.destination,
            'visitedCompanies', order_row.visited_companies,
            'companions', order_row.companions,
            'plannedStartAt', order_row.planned_start_at,
            'plannedEndAt', order_row.planned_end_at,
            'reportDate', order_row.report_date,
            'expectedExpense', order_row.expected_expense,
            'advanceAmount', order_row.advance_amount,
            'submittedAt', order_row.submitted_at,
            'createdAt', order_row.created_at,
            'updatedAt', order_row.updated_at
          ) AS "order",
          jsonb_build_object(
            'id', owner.id::text,
            'name', COALESCE(ep.display_name, owner.display_name),
            'email', COALESCE(ep.email::text, owner.email::text),
            'personalNumber', ep.personal_number,
            'organization', ep.organization_name,
            'department', ep.department_name,
            'costCenter', COALESCE(NULLIF(trim(concat_ws(' - ', NULLIF(ep.cost_center_code, ''), NULLIF(ep.cost_center_name, ''))), ''), ''),
            'address', ep.address,
            'phone', ep.phone,
            'workStart', to_char(ep.work_start, 'HH24:MI'),
            'workEnd', to_char(ep.work_end, 'HH24:MI')
          ) AS employee,
          jsonb_build_object(
            'id', approver.id::text,
            'name', approver.display_name,
            'email', approver.email::text
          ) AS approver,
          COALESCE((
            SELECT jsonb_build_object(
              'id', tr.id::text,
              'requestNo', tr.request_no,
              'maxTransportAmount', tr.max_transport_amount,
              'approvedAt', tr.approved_at,
              'approverName', tr_approver.display_name
            )
            FROM travel.travel_request tr
            LEFT JOIN travel.app_user tr_approver ON tr_approver.id = tr.approver_user_id
            WHERE tr.id = order_row.travel_request_id
          ), '{}'::jsonb) AS "travelRequest",
          COALESCE((
            SELECT to_jsonb(total_row)
            FROM (
              SELECT
                total_km AS "totalKm",
                total_hours AS "totalHours",
                transport_amount AS "transportAmount",
                meal_amount AS "mealAmount",
                lodging_amount AS "lodgingAmount",
                other_amount AS "otherAmount",
                gross_amount AS "grossAmount",
                advance_amount AS "advanceAmount",
                balance_amount AS "balanceAmount",
                balance_rounded AS "balanceRounded",
                calculated_at AS "calculatedAt",
                calculation_snapshot AS "calculationSnapshot"
              FROM travel.travel_order_total
              WHERE travel_order_id = order_row.id
            ) total_row
          ), '{}'::jsonb) AS total,
          COALESCE((
            SELECT jsonb_agg(to_jsonb(line_row) ORDER BY line_row."sequenceNo")
            FROM (
              SELECT
                line.id::text AS id,
                line.sequence_no AS "sequenceNo",
                line.start_at AS "startAt",
                line.from_place AS "from",
                line.to_place AS "to",
                line.end_at AS "endAt",
                line.company_or_place AS company,
                line.purpose,
                line.segment_type::text AS "segmentType",
                line.foreign_country_code AS "countryCode",
                line.foreign_country_name AS "countryName",
                line.foreign_meal_currency AS "foreignCurrencyCode",
                line.foreign_meal_rate AS "foreignMealRate",
                line.foreign_exchange_rate AS "foreignExchangeRate",
                line.foreign_exchange_rate_date AS "foreignExchangeRateDate",
                line.foreign_meal_amount_czk AS "foreignMealAmountCzk",
                line.transport_kind::text AS transport,
                line.km,
                line.fare_amount AS fare,
                line.lodging_amount AS lodging,
                line.other_amount AS other,
                line.free_meals AS "freeMeals",
                line.free_meal_breakfast AS "freeMealBreakfast",
                line.free_meal_lunch AS "freeMealLunch",
                line.free_meal_dinner AS "freeMealDinner",
                line.calculated_hours AS "calculatedHours",
                line.calculated_meal_amount AS "calculatedMealAmount",
                line.calculated_private_vehicle_amount AS "calculatedPrivateVehicleAmount",
                line.calculated_total_amount AS "calculatedTotalAmount",
                line.calculation_detail AS "calculationDetail"
              FROM travel.travel_route_line line
              WHERE line.travel_order_id = order_row.id
              ORDER BY line.sequence_no
            ) line_row
          ), '[]'::jsonb) AS "routeLines",
          COALESCE((
            SELECT jsonb_agg(to_jsonb(attachment_row) ORDER BY attachment_row."uploadedAt")
            FROM (
              SELECT
                attachment.id::text AS id,
                attachment.client_attachment_id AS "clientAttachmentId",
                attachment.document_kind AS "documentKind",
                attachment.expense_kind AS "expenseKind",
                attachment.description,
                attachment.document_date AS "documentDate",
                attachment.amount,
                attachment.currency_code AS "currencyCode",
                attachment.exchange_rate AS "exchangeRate",
                COALESCE(
                  attachment.amount_czk,
                  attachment.amount * CASE
                    WHEN COALESCE(attachment.currency_code, 'CZK') = 'CZK' THEN 1
                    ELSE COALESCE(attachment.exchange_rate, 1)
                  END
                ) AS "amountCzk",
                attachment.file_name AS "fileName",
                attachment.helios_expense_code_id AS "heliosExpenseCodeId",
                attachment.helios_expense_code_label AS "heliosExpenseCodeLabel",
                attachment.fuel_price_per_liter AS "fuelPricePerLiter",
                attachment.content_type AS "contentType",
                attachment.byte_size AS "byteSize",
                attachment.sha256,
                attachment.uploaded_at AS "uploadedAt"
              FROM travel.travel_attachment attachment
              WHERE attachment.travel_order_id = order_row.id
              ORDER BY attachment.uploaded_at
            ) attachment_row
          ), '[]'::jsonb) AS attachments
        FROM selected
        JOIN order_row ON order_row.id = selected.travel_order_id
        JOIN travel.app_user owner ON owner.id = order_row.owner_user_id
        JOIN travel.app_user approver ON approver.id = selected.approver_user_id
        LEFT JOIN travel.employee_profile ep ON ep.id = order_row.employee_profile_id
      ) t;
    """
    detail = run_psql_json(
        sql,
        {
            "approval_request_id": request_id,
            "user_id": user["user_id"],
            "can_review_any": "true" if can_review_any else "false",
        },
    )
    if not detail:
        return jsonify({"error": "approval_request_not_found"}), 404
    return jsonify(detail)


@app.get("/api/notifications")
@require_auth
def notifications():
    user_id = request.current_user["user_id"]
    sql = """
      WITH visible_notifications AS (
        SELECT n.*
        FROM travel.notification n
        WHERE n.recipient_user_id = :'user_id'::uuid
          AND n.read_at IS NULL
          AND n.status IN ('queued', 'sent', 'failed')
          AND (
            n.type_code <> 'approval_requested'
            OR EXISTS (
              SELECT 1
              FROM travel.approval_request ar
              JOIN travel.travel_order o ON o.id = ar.travel_order_id
              WHERE ar.travel_order_id = n.object_id
                AND ar.approver_user_id = n.recipient_user_id
                AND ar.status = 'pending'
                AND o.owner_user_id <> n.recipient_user_id
            )
          )
      )
      SELECT jsonb_build_object(
        'badge', COALESCE((SELECT to_jsonb(b) FROM (
          SELECT
            count(*) FILTER (WHERE status IN ('queued', 'sent')) AS unread_count,
            count(*) FILTER (WHERE status = 'failed') AS failed_count
          FROM visible_notifications
        ) b), '{"unread_count":0,"failed_count":0}'::jsonb),
        'items', COALESCE((SELECT jsonb_agg(to_jsonb(n)) FROM (
          SELECT
            id::text,
            channel,
            status,
            type_code,
            title,
            message,
            object_type,
            object_id::text,
            action_url,
            scheduled_for,
            sent_at,
            read_at,
            created_at
          FROM visible_notifications
          ORDER BY created_at DESC
          LIMIT 20
        ) n), '[]'::jsonb)
      )::text;
    """
    return jsonify(run_psql_json(sql, {"user_id": user_id}))


@app.get("/api/foreign-travel/reference")
@require_auth
def foreign_travel_reference():
    target_date = normalize_date_string(request.args.get("date")) or datetime.now().date().isoformat()
    countries = fetch_erp_foreign_countries(target_date)
    expense_codes = fetch_erp_expense_codes()
    currencies = fetch_erp_currencies()
    return jsonify({
        "date": target_date,
        "countries": countries,
        "expenseCodes": expense_codes,
        "currencies": currencies,
    })


@app.get("/api/foreign-travel/exchange-rate")
@require_auth
def foreign_travel_exchange_rate():
    currency = normalize_currency_code(request.args.get("currency"))
    target_date = normalize_date_string(request.args.get("date")) or datetime.now().date().isoformat()
    return jsonify(fetch_erp_exchange_rate(currency, target_date))


def fetch_erp_foreign_countries(target_date: str) -> list[dict]:
    view = quote_mssql_identifier(ERP_FOREIGN_COUNTRIES_VIEW)
    sql = f"""
      SET NOCOUNT ON;
      WITH ranked AS (
        SELECT
          id,
          KodZeme,
          Mena,
          Stravne,
          PlatnostDo,
          ROW_NUMBER() OVER (
            PARTITION BY KodZeme
            ORDER BY
              CASE WHEN PlatnostDo >= CONVERT(date, :'target_date') OR PlatnostDo IS NULL THEN 0 ELSE 1 END,
              CASE WHEN PlatnostDo >= CONVERT(date, :'target_date') OR PlatnostDo IS NULL THEN PlatnostDo END ASC,
              PlatnostDo DESC,
              id DESC
          ) AS rn
        FROM {view}
        WHERE COALESCE(KodZeme, N'') <> N''
      )
      SELECT
        id,
        KodZeme AS code,
        KodZeme AS label,
        Mena AS currencyCode,
        Stravne AS mealRate,
        PlatnostDo AS validTo
      FROM ranked
      WHERE rn = 1
      ORDER BY KodZeme
      FOR JSON PATH, INCLUDE_NULL_VALUES;
    """
    rows = run_sqlcmd_json(sql, {"target_date": target_date}) or []
    exchange_cache: dict[str, dict] = {}
    countries = []
    for row in rows:
        currency = normalize_currency_code(row.get("currencyCode"))
        if currency not in exchange_cache:
            exchange_cache[currency] = fetch_erp_exchange_rate(currency, target_date)
        rate = exchange_cache[currency]
        countries.append({
            "id": row.get("id"),
            "code": str(row.get("code") or "").strip(),
            "label": str(row.get("label") or row.get("code") or "").strip(),
            "currencyCode": currency,
            "mealRate": number_like(row.get("mealRate")),
            "validTo": str(row.get("validTo") or "")[:10],
            "exchangeRate": rate.get("exchangeRate", "1"),
            "exchangeRateDate": rate.get("exchangeRateDate") or "",
            "currencyUnit": rate.get("currencyUnit", 1),
        })
    return countries


def fetch_erp_expense_codes() -> list[dict]:
    view = quote_mssql_identifier(ERP_EXPENSE_CODES_VIEW)
    sql = f"""
      SET NOCOUNT ON;
      SELECT
        id,
        Kod AS code,
        Popis AS label
      FROM {view}
      WHERE COALESCE(Popis, N'') <> N''
      ORDER BY Popis, Kod
      FOR JSON PATH, INCLUDE_NULL_VALUES;
    """
    rows = run_sqlcmd_json(sql) or []
    return [
        {
            "id": row.get("id"),
            "code": str(row.get("code") or "").strip(),
            "label": str(row.get("label") or "").strip(),
        }
        for row in rows
        if row.get("id") is not None
    ]


def fetch_erp_currencies() -> list[str]:
    view = quote_mssql_identifier(ERP_EXCHANGE_RATES_VIEW)
    sql = f"""
      SET NOCOUNT ON;
      SELECT DISTINCT
        Mena AS currencyCode
      FROM {view}
      WHERE COALESCE(Mena, N'') <> N''
      ORDER BY Mena
      FOR JSON PATH, INCLUDE_NULL_VALUES;
    """
    rows = run_sqlcmd_json(sql) or []
    currencies = ["CZK"]
    for row in rows:
        currency = normalize_currency_code(row.get("currencyCode"))
        if currency not in currencies:
            currencies.append(currency)
    return currencies


def fetch_erp_exchange_rate(currency: str, target_date: str) -> dict:
    currency = normalize_currency_code(currency)
    if currency == "CZK":
        return {
            "currencyCode": "CZK",
            "exchangeRate": "1",
            "exchangeRateDate": target_date,
            "currencyUnit": 1,
        }

    view = quote_mssql_identifier(ERP_EXCHANGE_RATES_VIEW)
    sql = f"""
      SET NOCOUNT ON;
      SELECT TOP (1)
        Mena AS currencyCode,
        JednotkaMeny AS currencyUnit,
        Kurz AS exchangeRate,
        Datum AS exchangeRateDate
      FROM {view}
      WHERE Mena = :'currency'
        AND Datum <= CONVERT(date, :'target_date')
        AND COALESCE(Kurz, 0) <> 0
      ORDER BY Datum DESC, ID DESC
      FOR JSON PATH, WITHOUT_ARRAY_WRAPPER, INCLUDE_NULL_VALUES;
    """
    row = run_sqlcmd_json(sql, {"currency": currency, "target_date": target_date}) or {}
    unit = int(float(number_like(row.get("currencyUnit") or 1))) or 1
    raw_rate = float(number_like(row.get("exchangeRate")))
    exchange_rate = raw_rate / unit if unit and raw_rate else 1
    return {
        "currencyCode": currency,
        "exchangeRate": number_like(exchange_rate),
        "exchangeRateDate": str(row.get("exchangeRateDate") or target_date)[:10],
        "currencyUnit": unit,
        "rawExchangeRate": number_like(raw_rate),
    }


def normalize_date_string(value: object) -> str:
    text = str(value or "").strip()[:10]
    return text if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else ""


@app.get("/helios/preview")
@require_helios_preview_access
def helios_order_preview():
    import_id = valid_uuid(request.args.get("importId") or request.args.get("id") or request.args.get("travelOrderId"))
    helios_id = str(request.args.get("heliosId") or request.args.get("tabICestakId") or "").strip()
    if not import_id and not re.fullmatch(r"\d{1,20}", helios_id):
        return Response("Chybí nebo je neplatný ImportId.", status=400, mimetype="text/plain")

    order = load_helios_preview_order(import_id) if import_id else load_helios_preview_order_by_helios_id(helios_id)
    if not order:
        return Response("Cestovní příkaz nebyl nalezen.", status=404, mimetype="text/plain")

    return Response(render_helios_preview_html(order), mimetype="text/html; charset=utf-8")


@app.get("/api/attachments/<travel_order_id>/<attachment_id>")
@require_auth
def get_travel_order_attachment(travel_order_id, attachment_id):
    """Download or view attachment file"""
    user_id = request.current_user["user_id"]
    order_id = valid_uuid(travel_order_id)
    file_id = valid_uuid(attachment_id)
    if not order_id or not file_id:
        return Response("Neplatný identifikátor přílohy.", status=400, mimetype="text/plain")

    # Check if user has access to this order (owner or approver)
    access_check_sql = """
      SELECT jsonb_build_object(
        'has_access',
        EXISTS(
          SELECT 1
          FROM travel.travel_order o
          LEFT JOIN travel.approval_request ar ON ar.travel_order_id = o.id
          WHERE o.id = :'travel_order_id'::uuid
            AND (
              o.owner_user_id = :'user_id'::uuid
              OR ar.approver_user_id = :'user_id'::uuid
            )
        )
      )::text;
    """
    access = run_psql_json(access_check_sql, {"travel_order_id": order_id, "user_id": user_id})
    if not access.get("has_access"):
        return Response("Nemáte oprávnění k této příloze.", status=403, mimetype="text/plain")

    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          attachment.file_name,
          attachment.content_type,
          attachment.storage_key
        FROM travel.travel_attachment attachment
        WHERE attachment.travel_order_id = :'travel_order_id'::uuid
          AND attachment.id = :'attachment_id'::uuid
      ) t;
    """
    attachment = run_psql_json(sql, {"travel_order_id": order_id, "attachment_id": file_id})
    if not attachment:
        return Response("Příloha nebyla nalezena.", status=404, mimetype="text/plain")

    target = (ATTACHMENT_DIR / attachment["storage_key"]).resolve()
    attachment_root = ATTACHMENT_DIR.resolve()
    if attachment_root not in target.parents or not target.exists():
        return Response("Soubor přílohy nebyl nalezen.", status=404, mimetype="text/plain")

    return send_file(
        target,
        mimetype=attachment.get("content_type") or "application/octet-stream",
        download_name=attachment.get("file_name") or "doklad",
        as_attachment=False,
    )


@app.get("/helios/preview/<travel_order_id>/attachments/<attachment_id>")
@require_helios_preview_access
def helios_order_preview_attachment(travel_order_id, attachment_id):
    order_id = valid_uuid(travel_order_id)
    file_id = valid_uuid(attachment_id)
    if not order_id or not file_id:
        return Response("Neplatný identifikátor přílohy.", status=400, mimetype="text/plain")

    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          attachment.file_name,
          attachment.content_type,
          attachment.storage_key
        FROM travel.travel_attachment attachment
        WHERE attachment.travel_order_id = :'travel_order_id'::uuid
          AND attachment.id = :'attachment_id'::uuid
      ) t;
    """
    attachment = run_psql_json(sql, {"travel_order_id": order_id, "attachment_id": file_id})
    if not attachment:
        return Response("Příloha nebyla nalezena.", status=404, mimetype="text/plain")

    target = (ATTACHMENT_DIR / attachment["storage_key"]).resolve()
    attachment_root = ATTACHMENT_DIR.resolve()
    if attachment_root not in target.parents or not target.exists():
        return Response("Soubor přílohy nebyl nalezen.", status=404, mimetype="text/plain")

    return send_file(
        target,
        mimetype=attachment.get("content_type") or "application/octet-stream",
        download_name=attachment.get("file_name") or "doklad",
        as_attachment=False,
    )


def load_helios_preview_order(import_id: str) -> dict | None:
    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          o.id::text AS id,
          o.order_no AS "orderNo",
          o.status::text AS status,
          o.export_status::text AS "exportStatus",
          o.submitted_at AS "submittedAt",
          o.approved_at AS "approvedAt",
          o.helios_document_id AS "heliosDocumentId",
          o.helios_exported_at AS "heliosExportedAt",
          jsonb_build_object(
            'purpose', o.purpose,
            'destination', o.destination,
            'visitedCompanies', o.visited_companies,
            'companions', o.companions,
            'plannedStartAt', o.planned_start_at,
            'plannedEndAt', o.planned_end_at,
            'reportDate', o.report_date,
            'currencyCode', o.currency_code
          ) AS trip,
          jsonb_build_object(
            'displayName', COALESCE(ep.display_name, owner.display_name),
            'email', COALESCE(ep.email::text, owner.email::text),
            'personalNumber', ep.personal_number,
            'personalNumberVerifiedFromErp',
              ep.personal_number ~ '^[0-9]+$'
              AND ep.helios_employee_id IS NOT NULL
              AND ep.last_synced_at IS NOT NULL
              AND owner.helios_personal_number = ep.personal_number,
            'organization', ep.organization_name,
            'costCenterCode', COALESCE(ep.cost_center_code, cost_center.code),
            'costCenterName', COALESCE(ep.cost_center_name, cost_center.name),
            'department', ep.department_name,
            'address', ep.address,
            'phone', ep.phone
          ) AS employee,
          COALESCE((
            SELECT jsonb_build_object(
              'name', approver.display_name,
              'email', approver.email::text,
              'status', ar.status::text,
              'requestedAt', ar.requested_at,
              'decidedAt', ar.decided_at,
              'comment', ar.decision_comment
            )
            FROM travel.approval_request ar
            JOIN travel.app_user approver ON approver.id = ar.approver_user_id
            WHERE ar.travel_order_id = o.id
            ORDER BY ar.decided_at DESC NULLS LAST, ar.requested_at DESC
            LIMIT 1
          ), '{}'::jsonb) AS approval,
          COALESCE(total.calculation_snapshot #> '{order,vehicle}', '{}'::jsonb)
            || jsonb_build_object(
              'heliosId', COALESCE(used_vehicle.helios_id, ''),
              'sourceSystem', COALESCE(used_vehicle.source_system::text, ''),
              'heliosExportStatus', COALESCE(used_vehicle.helios_export_status::text, 'not_ready'),
              'isPrivate', COALESCE(used_vehicle.is_private, true)
            ) AS vehicle,
          jsonb_build_object(
            'totalKm', COALESCE(total.total_km, 0),
            'totalHours', COALESCE(total.total_hours, 0),
            'transportAmount', COALESCE(total.transport_amount, 0),
            'mealAmount', COALESCE(total.meal_amount, 0),
            'lodgingAmount', COALESCE(total.lodging_amount, 0),
            'otherAmount', COALESCE(total.other_amount, 0),
            'grossAmount', COALESCE(total.gross_amount, 0),
            'advanceAmount', COALESCE(total.advance_amount, o.advance_amount, 0),
            'balanceAmount', COALESCE(total.balance_amount, 0),
            'balanceRounded', COALESCE(total.balance_rounded, 0)
          ) AS totals,
          COALESCE((
            SELECT jsonb_agg(
              jsonb_build_object(
                'sequenceNo', line.sequence_no,
                'segmentType', line.segment_type::text,
                'countryCode', line.foreign_country_code,
                'countryName', line.foreign_country_name,
                'foreignCurrencyCode', line.foreign_meal_currency,
                'foreignMealRate', line.foreign_meal_rate,
                'foreignExchangeRate', line.foreign_exchange_rate,
                'foreignExchangeRateDate', line.foreign_exchange_rate_date,
                'foreignMealAmountCzk', line.foreign_meal_amount_czk,
                'transport', line.transport_kind::text,
                'startAt', line.start_at,
                'endAt', line.end_at,
                'from', line.from_place,
                'to', line.to_place,
                'company', line.company_or_place,
                'purpose', line.purpose,
                'km', line.km,
                'fareAmount', line.fare_amount,
                'lodgingAmount', line.lodging_amount,
                'otherAmount', line.other_amount,
                'freeMeals', COALESCE(line.free_meal_breakfast, false)::int + COALESCE(line.free_meal_lunch, false)::int + COALESCE(line.free_meal_dinner, false)::int,
                'freeMealBreakfast', COALESCE(line.free_meal_breakfast, false),
                'freeMealLunch', COALESCE(line.free_meal_lunch, false),
                'freeMealDinner', COALESCE(line.free_meal_dinner, false),
                'calculatedHours', line.calculated_hours,
                'mealAmount', line.calculated_meal_amount,
                'mealAmountForeign', CASE
                  WHEN line.segment_type = 'foreign' THEN COALESCE((line.calculation_detail->>'mealForeignAmount')::numeric, line.foreign_meal_rate, line.calculated_meal_amount)
                  ELSE line.calculated_meal_amount
                END,
                'mealCurrency', COALESCE(line.calculation_detail->>'mealCurrency', line.foreign_meal_currency, o.currency_code),
                'mealExchangeRate', COALESCE((line.calculation_detail->>'mealExchangeRate')::numeric, line.foreign_exchange_rate, 1),
                'privateVehicleAmount', line.calculated_private_vehicle_amount,
                'totalAmount', line.calculated_total_amount
              )
              ORDER BY line.sequence_no
            )
            FROM travel.travel_route_line line
            WHERE line.travel_order_id = o.id
          ), '[]'::jsonb) AS "routeLines",
          COALESCE((
            SELECT jsonb_agg(
              jsonb_build_object(
                'id', attachment.id::text,
                'documentKind', attachment.document_kind,
                'expenseKind', attachment.expense_kind,
                'description', attachment.description,
                'documentDate', attachment.document_date,
                'amount', attachment.amount,
                'currencyCode', COALESCE(attachment.currency_code, o.currency_code, 'CZK'),
                'exchangeRate', CASE
                  WHEN COALESCE(attachment.currency_code, o.currency_code, 'CZK') = 'CZK' THEN 1
                  ELSE COALESCE(attachment.exchange_rate, 1)
                END,
                'amountCzk', COALESCE(
                  attachment.amount_czk,
                  attachment.amount * CASE
                    WHEN COALESCE(attachment.currency_code, o.currency_code, 'CZK') = 'CZK' THEN 1
                    ELSE COALESCE(attachment.exchange_rate, 1)
                  END
                ),
                'fileName', attachment.file_name,
                'heliosExpenseCodeId', attachment.helios_expense_code_id,
                'heliosExpenseCodeLabel', attachment.helios_expense_code_label,
                'fuelPricePerLiter', attachment.fuel_price_per_liter,
                'contentType', attachment.content_type,
                'byteSize', attachment.byte_size,
                'uploadedAt', attachment.uploaded_at
              )
              ORDER BY attachment.uploaded_at
            )
            FROM travel.travel_attachment attachment
            WHERE attachment.travel_order_id = o.id
          ), '[]'::jsonb) AS attachments
        FROM travel.travel_order o
        JOIN travel.app_user owner ON owner.id = o.owner_user_id
        LEFT JOIN travel.employee_profile ep ON ep.id = o.employee_profile_id
        LEFT JOIN travel.cost_center cost_center ON cost_center.id = o.cost_center_id
        LEFT JOIN travel.travel_order_total total ON total.travel_order_id = o.id
        LEFT JOIN travel.vehicle used_vehicle
          ON used_vehicle.id = CASE
            WHEN (total.calculation_snapshot #>> '{order,vehicle,id}')
              ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
            THEN (total.calculation_snapshot #>> '{order,vehicle,id}')::uuid
            ELSE NULL::uuid
          END
        WHERE o.id = :'import_id'::uuid
      ) t;
    """
    return run_psql_json(sql, {"import_id": import_id}) or None


def load_helios_preview_order_by_helios_id(helios_id: str) -> dict | None:
    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT id::text AS id
        FROM travel.travel_order
        WHERE helios_document_id = :'helios_id'
        ORDER BY helios_exported_at DESC NULLS LAST, updated_at DESC
        LIMIT 1
      ) t;
    """
    row = run_psql_json(sql, {"helios_id": helios_id})
    return load_helios_preview_order(row["id"]) if row and row.get("id") else None


def render_helios_preview_html(order: dict) -> str:
    token = str(request.args.get("token") or "").strip()
    order_id = str(order.get("id") or "")
    title = f"Náhled cestovního příkazu {order.get('orderNo') or ''}".strip()
    attachment_count = len(order.get("attachments") or [])
    rows = "".join(render_preview_route_line(line) for line in order.get("routeLines") or [])
    attachments = "".join(render_preview_attachment(order_id, token, attachment) for attachment in order.get("attachments") or [])
    if not attachments:
        attachments = '<p class="muted">K cestovnímu příkazu nejsou přiložené doklady.</p>'

    totals = order.get("totals") or {}
    employee = order.get("employee") or {}
    trip = order.get("trip") or {}
    approval = order.get("approval") or {}
    vehicle = order.get("vehicle") or {}

    return f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{escape_html(title)}</title>
  <style>
    :root {{
      color-scheme: light;
      --ink: #122033;
      --muted: #607084;
      --line: #d8e4ef;
      --panel: #ffffff;
      --soft: #f4f8fb;
      --accent: #03bfe8;
      --violet: #8254ff;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: Arial, sans-serif;
      color: var(--ink);
      background: linear-gradient(120deg, #f7fbff 0%, #eef7fb 100%);
    }}
    main {{
      width: min(1180px, calc(100% - 32px));
      margin: 24px auto 40px;
    }}
    header {{
      display: flex;
      justify-content: space-between;
      gap: 20px;
      align-items: flex-start;
      padding: 24px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--panel);
      box-shadow: 0 14px 35px rgba(18, 32, 51, 0.08);
    }}
    h1, h2 {{ margin: 0; }}
    h1 {{ font-size: clamp(24px, 4vw, 38px); }}
    h2 {{ font-size: 18px; margin-bottom: 14px; }}
    .brand {{ color: var(--muted); font-size: 13px; margin: 0 0 8px; text-transform: uppercase; letter-spacing: .08em; }}
    .status {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 8px 12px;
      border: 1px solid rgba(3, 191, 232, .45);
      border-radius: 999px;
      color: #025d77;
      background: #e9faff;
      font-weight: 700;
      white-space: nowrap;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 14px;
      margin-top: 16px;
    }}
    .card {{
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--panel);
      padding: 18px;
      min-width: 0;
    }}
    .wide {{ grid-column: span 2; }}
    .full {{ grid-column: 1 / -1; }}
    dl {{
      display: grid;
      grid-template-columns: minmax(130px, 190px) 1fr;
      gap: 8px 14px;
      margin: 0;
    }}
    dt {{ color: var(--muted); }}
    dd {{ margin: 0; min-width: 0; overflow-wrap: anywhere; font-weight: 600; }}
    .kpis {{
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 10px;
    }}
    .kpi {{
      padding: 14px;
      border-radius: 8px;
      background: var(--soft);
      border: 1px solid var(--line);
    }}
    .kpi span {{ display: block; color: var(--muted); font-size: 12px; }}
    .kpi strong {{ display: block; margin-top: 5px; font-size: 18px; overflow-wrap: anywhere; }}
    table {{
      width: 100%;
      border-collapse: collapse;
      table-layout: fixed;
    }}
    th, td {{
      padding: 10px 8px;
      border-bottom: 1px solid var(--line);
      text-align: left;
      vertical-align: top;
      overflow-wrap: anywhere;
    }}
    th {{ color: var(--muted); font-size: 12px; font-weight: 700; }}
    .attachments {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 14px;
    }}
    .attachment {{
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--panel);
      padding: 14px;
      min-width: 0;
    }}
    .attachment iframe,
    .attachment img {{
      width: 100%;
      min-height: 360px;
      max-height: 620px;
      margin-top: 12px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: var(--soft);
      object-fit: contain;
    }}
    .attachment img {{ height: auto; min-height: 0; }}
    .button {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 38px;
      padding: 8px 12px;
      border-radius: 6px;
      border: 1px solid var(--accent);
      color: #005a72;
      text-decoration: none;
      font-weight: 700;
      background: #effcff;
    }}
    .muted {{ color: var(--muted); }}
    @media (max-width: 920px) {{
      header {{ flex-direction: column; }}
      .grid {{ grid-template-columns: 1fr; }}
      .wide {{ grid-column: auto; }}
      .kpis {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .attachments {{ grid-template-columns: 1fr; }}
      dl {{ grid-template-columns: 1fr; }}
      table {{ display: block; overflow-x: auto; white-space: nowrap; }}
    }}
    @media print {{
      body {{ background: #fff; }}
      main {{ width: auto; margin: 0; }}
      header, .card, .attachment {{ box-shadow: none; break-inside: avoid; }}
      .button {{ display: none; }}
    }}
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <p class="brand">Oresi · Cestovní příkazy</p>
        <h1>{escape_html(order.get("orderNo") or "Bez čísla")}</h1>
        <p class="muted">{escape_html(trip.get("purpose") or "Bez účelu")} · {escape_html(trip.get("destination") or "Bez cíle")}</p>
      </div>
      <div class="status">{escape_html(status_label(order.get("status")))} · {escape_html(export_status_label(order.get("exportStatus")))}</div>
    </header>

    <section class="grid">
      <article class="card wide">
        <h2>Zaměstnanec</h2>
        <dl>
          {preview_field("Jméno", employee.get("displayName"))}
          {preview_field("Osobní číslo", employee.get("personalNumber"))}
          {preview_field("Ověřeno v ERP", "ano" if employee.get("personalNumberVerifiedFromErp") else "ne")}
          {preview_field("E-mail", employee.get("email"))}
          {preview_field("Organizace", employee.get("organization"))}
          {preview_field("Středisko", join_nonempty(employee.get("costCenterCode"), employee.get("costCenterName")))}
          {preview_field("Adresa", employee.get("address"))}
        </dl>
      </article>

      <article class="card wide">
        <h2>Cesta a schválení</h2>
        <dl>
          {preview_field("Od", format_datetime(trip.get("plannedStartAt")))}
          {preview_field("Do", format_datetime(trip.get("plannedEndAt")))}
          {preview_field("Navštívené firmy", trip.get("visitedCompanies"))}
          {preview_field("Spolucestující", trip.get("companions"))}
          {preview_field("Schvalovatel", approval.get("name"))}
          {preview_field("Schváleno", format_datetime(approval.get("decidedAt") or order.get("approvedAt")))}
        </dl>
      </article>

      <article class="card full">
        <h2>Souhrn</h2>
        <div class="kpis">
          {preview_kpi("Km", format_number(totals.get("totalKm"), 0))}
          {preview_kpi("Cestovné", format_money(totals.get("transportAmount")))}
          {preview_kpi("Stravné", format_money(totals.get("mealAmount")))}
          {preview_kpi("Ostatní + doklady", format_money(totals.get("otherAmount")))}
          {preview_kpi("K výplatě", format_money(totals.get("balanceRounded")))}
        </div>
      </article>

      <article class="card wide">
        <h2>Vozidlo</h2>
        <dl>
          {preview_field("Popis", vehicle.get("brand"))}
          {preview_field("SPZ", vehicle.get("plate"))}
          {preview_field("Palivo", vehicle.get("fuelType"))}
          {preview_field("Spotřeba", vehicle.get("consumption"))}
          {preview_field("Cena PHM", format_money(vehicle.get("fuelPrice")) if vehicle.get("fuelPrice") not in (None, "") else "")}
          {preview_field("Helios ID", vehicle.get("heliosId"))}
        </dl>
      </article>

      <article class="card wide">
        <h2>Importní kontrola</h2>
        <dl>
          {preview_field("ImportId", order_id)}
          {preview_field("Helios cesták ID", order.get("heliosDocumentId"))}
          {preview_field("Naimportováno", format_datetime(order.get("heliosExportedAt")))}
          {preview_field("Počet příloh", attachment_count)}
        </dl>
      </article>

      <article class="card full">
        <h2>Řádky vyúčtování</h2>
        <table>
          <thead>
            <tr>
              <th>#</th><th>Typ</th><th>Odjezd</th><th>Příjezd</th><th>Odkud</th><th>Kam</th><th>Doprava</th><th>Km</th><th>Celkem</th>
            </tr>
          </thead>
          <tbody>{rows or '<tr><td colspan="9" class="muted">Nejsou zadané žádné řádky.</td></tr>'}</tbody>
        </table>
      </article>

      <article class="card full">
        <h2>Doklady a přílohy</h2>
        <div class="attachments">{attachments}</div>
      </article>
    </section>
  </main>
</body>
</html>"""


def render_preview_route_line(line: dict) -> str:
    return f"""
      <tr>
        <td>{escape_html(line.get("sequenceNo"))}</td>
        <td>{escape_html(segment_type_label(line.get("segmentType")))}</td>
        <td>{escape_html(format_datetime(line.get("startAt")))}</td>
        <td>{escape_html(format_datetime(line.get("endAt")))}</td>
        <td>{escape_html(line.get("from"))}</td>
        <td>{escape_html(line.get("to"))}</td>
        <td>{escape_html(transport_label(line.get("transport")))}</td>
        <td>{escape_html(format_number(line.get("km"), 0))}</td>
        <td>{escape_html(format_money(line.get("totalAmount")))}</td>
      </tr>
    """


def render_preview_attachment(order_id: str, token: str, attachment: dict) -> str:
    attachment_id = str(attachment.get("id") or "")
    token_query = f"?token={quote(token, safe='')}" if token else ""
    url = f"/helios/preview/{quote(order_id, safe='')}/attachments/{quote(attachment_id, safe='')}{token_query}"
    content_type = str(attachment.get("contentType") or "").lower()
    file_name = str(attachment.get("fileName") or "Doklad")
    preview = ""
    if content_type.startswith("image/"):
        preview = f'<img src="{escape_html(url)}" alt="{escape_html(file_name)}" loading="lazy" />'
    elif content_type == "application/pdf" or file_name.lower().endswith(".pdf"):
        preview = f'<iframe src="{escape_html(url)}" title="{escape_html(file_name)}"></iframe>'

    fuel_price_line = ""
    if attachment.get("expenseKind") == "fuel" and attachment.get("fuelPricePerLiter"):
        fuel_price = float(attachment.get("fuelPricePerLiter") or 0)
        if fuel_price > 0:
            fuel_price_line = f'<p><strong>Cena za litr: {escape_html(format_money(fuel_price))}</strong></p>'

    return f"""
      <section class="attachment">
        <h3>{escape_html(file_name)}</h3>
        <p class="muted">
          {escape_html(expense_kind_label(attachment.get("expenseKind")))}
          · {escape_html(document_kind_label(attachment.get("documentKind")))}
          · {escape_html(format_date(attachment.get("documentDate")))}
        </p>
        <p>
          <strong>{escape_html(format_money(attachment.get("amount"), attachment.get("currencyCode")))}</strong>
          <span class="muted">přepočet {escape_html(format_money(attachment.get("amountCzk")))}</span>
        </p>
        {fuel_price_line}
        {f'<p>{escape_html(attachment.get("description"))}</p>' if attachment.get("description") else ''}
        <a class="button" href="{escape_html(url)}" target="_blank" rel="noopener">Otevřít soubor</a>
        {preview}
      </section>
    """


def preview_field(label: str, value: object) -> str:
    return f"<dt>{escape_html(label)}</dt><dd>{escape_html(value) if value not in (None, '') else '<span class=\"muted\">neuvedeno</span>'}</dd>"


def preview_kpi(label: str, value: object) -> str:
    return f'<div class="kpi"><span>{escape_html(label)}</span><strong>{escape_html(value)}</strong></div>'


def escape_html(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def join_nonempty(*values: object) -> str:
    return " · ".join(str(value) for value in values if value not in (None, ""))


def format_datetime(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return text.replace("T", " ")[:16]


def format_date(value: object) -> str:
    return str(value or "").strip()[:10]


def format_number(value: object, decimals: int = 2) -> str:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0
    if decimals == 0:
        return f"{number:,.0f}".replace(",", " ")
    return f"{number:,.{decimals}f}".replace(",", " ").replace(".", ",")


def format_money(value: object, currency: object = "CZK") -> str:
    code = str(currency or "CZK").strip().upper()[:3] or "CZK"
    return f"{format_number(value, 2)} {code}"


def status_label(value: object) -> str:
    return {
        "draft": "Rozpracováno",
        "submitted": "Ke schválení",
        "approved": "Schváleno",
        "settlement": "Vyúčtování",
        "closed": "Uzavřeno",
        "rejected": "Zamítnuto",
        "cancelled": "Zrušeno",
    }.get(str(value or ""), str(value or ""))


def export_status_label(value: object) -> str:
    return {
        "not_ready": "Nepřipraveno",
        "ready": "Připraveno",
        "queued": "Ve frontě",
        "exported": "Naimportováno",
        "failed": "Chyba importu",
        "cancelled": "Zrušeno",
    }.get(str(value or ""), str(value or ""))


def segment_type_label(value: object) -> str:
    return {"private": "Soukromý", "domestic": "Tuzemský", "foreign": "Zahraniční"}.get(str(value or ""), str(value or ""))


def transport_label(value: object) -> str:
    return {
        "private_car": "Soukromé vozidlo",
        "company_car": "Služební vozidlo",
        "public_transport": "Veřejná doprava",
        "taxi": "Taxi",
        "plane": "Letadlo",
        "other": "Jiné",
    }.get(str(value or ""), str(value or ""))


def expense_kind_label(value: object) -> str:
    return {
        "fuel": "PHM / energie",
        "fare": "Jízdné",
        "lodging": "Ubytování",
        "parking": "Parkovné",
        "meal": "Stravování",
        "other": "Ostatní výdaj",
    }.get(str(value or ""), str(value or ""))


def document_kind_label(value: object) -> str:
    return {"receipt": "Účtenka", "invoice": "Faktura", "ticket": "Jízdenka", "other": "Jiný doklad"}.get(str(value or ""), str(value or ""))


@app.get("/api/helios/import-candidates")
@require_helios_import_access
def helios_import_candidates():
    raw_limit = request.args.get("limit", "100")
    try:
        limit = max(1, min(int(raw_limit), 500))
    except ValueError:
        return jsonify({"error": "invalid_limit"}), 400
    shape = str(request.args.get("shape") or request.args.get("view") or "full").strip().lower()

    if shape in {"list", "summary"}:
        sql = """
          WITH candidates AS (
            SELECT o.*
            FROM travel.travel_order o
            JOIN travel.app_user owner_verify ON owner_verify.id = o.owner_user_id
            JOIN travel.employee_profile ep_verify ON ep_verify.id = o.employee_profile_id
            WHERE o.status = 'approved'
              AND o.helios_document_id IS NULL
              AND o.export_status <> 'exported'
              AND ep_verify.personal_number ~ '^[0-9]+$'
              AND ep_verify.helios_employee_id IS NOT NULL
              AND ep_verify.last_synced_at IS NOT NULL
              AND owner_verify.helios_personal_number = ep_verify.personal_number
              AND EXISTS (
                SELECT 1
                FROM travel.approval_request approved_request
                WHERE approved_request.travel_order_id = o.id
                  AND approved_request.status = 'approved'
                  AND approved_request.approver_user_id <> o.owner_user_id
              )
            ORDER BY COALESCE(o.approved_at, o.updated_at) DESC, o.order_no
            LIMIT :'limit'::integer
          ),
          items AS (
            SELECT
              COALESCE(o.approved_at, o.updated_at) AS sort_at,
              jsonb_build_object(
                'importId', o.id::text,
                'orderNo', o.order_no,
                'status', o.status::text,
                'exportStatus', o.export_status::text,
                'approvedAt', o.approved_at,
                'submittedAt', o.submitted_at,
                'cisloCestovnihoPrikazu', o.order_no,
                'cisloZamestnance',
                  CASE WHEN ep.personal_number ~ '^[0-9]+$' THEN ep.personal_number::integer ELSE NULL END,
                'osobniCisloVAplikaci', ep.personal_number,
                'osobniCisloOverenoVErp', true,
                'zamestnanec', COALESCE(ep.display_name, owner.display_name),
                'email', COALESCE(ep.email::text, owner.email::text),
                'organizace', ep.organization_name,
                'strediskoZamestnance', COALESCE(ep.cost_center_code, cost_center.code),
                'strediskoNazev', COALESCE(ep.cost_center_name, cost_center.name),
                'utvar', ep.department_name,
                'ucelCesty', o.purpose,
                'cilCesty', left(COALESCE(o.destination, o.purpose, ''), 60),
                'cilCestyPlnyText', o.destination,
                'navstiveneFirmy', o.visited_companies,
                'spolucestujici', o.companions,
                'datVystDokl', COALESCE(o.approved_at, o.updated_at),
                'datCasPocatek', o.planned_start_at,
                'datCasKonec', o.planned_end_at,
                'stredisko', COALESCE(ep.cost_center_code, cost_center.code),
                'typCesty',
                  CASE WHEN EXISTS (
                    SELECT 1 FROM travel.travel_route_line foreign_line
                    WHERE foreign_line.travel_order_id = o.id
                      AND foreign_line.segment_type = 'foreign'
                  ) THEN 'Z' ELSE 'T' END,
                'typDopravy',
                  CASE
                    WHEN EXISTS (
                      SELECT 1 FROM travel.travel_route_line car_line
                      WHERE car_line.travel_order_id = o.id
                        AND car_line.transport_kind IN ('private_car', 'company_car')
                    ) THEN 'S'
                    WHEN EXISTS (
                      SELECT 1 FROM travel.travel_route_line public_line
                      WHERE public_line.travel_order_id = o.id
                        AND public_line.transport_kind = 'public_transport'
                    ) THEN 'V'
                    ELSE 'J'
                  END,
                'spz', CASE vehicle_use.kind
                  WHEN 'private' THEN COALESCE(total.calculation_snapshot #>> '{order,vehicle,plate}', '')
                  WHEN 'company' THEN COALESCE(total.calculation_snapshot #>> '{order,vehicle,companyPlate}', '')
                  ELSE ''
                END,
                'kmCelkem', COALESCE(total.total_km, 0),
                'kmZahr', COALESCE((
                  SELECT sum(foreign_km.km)
                  FROM travel.travel_route_line foreign_km
                  WHERE foreign_km.travel_order_id = o.id
                    AND foreign_km.segment_type = 'foreign'
                ), 0),
                'spotreba', CASE WHEN vehicle_use.kind = 'private' THEN NULLIF(total.calculation_snapshot #>> '{order,vehicle,consumption}', '')::numeric END,
                'cenaL', CASE WHEN vehicle_use.kind = 'private' THEN NULLIF(total.calculation_snapshot #>> '{order,vehicle,fuelPrice}', '')::numeric END,
                'sazbaKm', CASE WHEN vehicle_use.kind = 'private' THEN NULLIF(total.calculation_snapshot #>> '{order,vehicle,basicKmRate}', '')::numeric END,
                'phmKc', COALESCE(total.calculation_snapshot #>> '{calculation,totalFuel}', '0')::numeric,
                'celkemPhm', COALESCE(total.calculation_snapshot #>> '{calculation,totalFuel}', '0')::numeric,
                'celkemDiety', COALESCE(total.meal_amount, 0),
                'celkemNaklady', COALESCE(total.lodging_amount, 0) + COALESCE(total.other_amount, 0),
                'celkemNahrady',
                  COALESCE(NULLIF(total.calculation_snapshot #>> '{calculation,totalBasicKmComp}', '')::numeric, total.transport_amount, 0),
                'celkemPrepocet', COALESCE(total.gross_amount, 0),
                'menaPrepocet', COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,currencyCode}', ''), NULLIF(o.currency_code, ''), 'CZK'),
                'kurzPrepocet', COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,exchangeRate}', '')::numeric, 1),
                'hodinCelkem', COALESCE(total.total_hours, 0),
                'zaloha', COALESCE(total.advance_amount, o.advance_amount, 0),
                'doplatekNeboVratka', COALESCE(total.balance_amount, 0),
                'doplatekNeboVratkaZaokrouhlene', COALESCE(total.balance_rounded, 0)
              ) AS item
            FROM candidates o
            JOIN travel.app_user owner ON owner.id = o.owner_user_id
            JOIN travel.employee_profile ep ON ep.id = o.employee_profile_id
            LEFT JOIN travel.cost_center cost_center ON cost_center.id = o.cost_center_id
            LEFT JOIN travel.travel_order_total total ON total.travel_order_id = o.id
            LEFT JOIN LATERAL (
              -- vozidlo jen kdyz ho prikaz opravdu pouziva (soukrome useky se nepocitaji)
              SELECT CASE
                WHEN EXISTS (
                  SELECT 1 FROM travel.travel_route_line vehicle_line
                  WHERE vehicle_line.travel_order_id = o.id
                    AND vehicle_line.segment_type::text <> 'private'
                    AND vehicle_line.transport_kind = 'private_car'
                ) THEN 'private'
                WHEN EXISTS (
                  SELECT 1 FROM travel.travel_route_line vehicle_line
                  WHERE vehicle_line.travel_order_id = o.id
                    AND vehicle_line.segment_type::text <> 'private'
                    AND vehicle_line.transport_kind = 'company_car'
                ) THEN 'company'
                ELSE ''
              END AS kind
            ) vehicle_use ON true
          )
          SELECT jsonb_build_object(
            'generatedAt', now(),
            'shape', 'list',
            'count', count(*),
            'items', COALESCE(jsonb_agg(item ORDER BY sort_at DESC), '[]'::jsonb)
          )::text
          FROM items;
        """
        return jsonify(run_psql_json(sql, {"limit": limit}))

    sql = """
      WITH candidates AS (
        SELECT o.*
        FROM travel.travel_order o
        JOIN travel.app_user owner_verify ON owner_verify.id = o.owner_user_id
        JOIN travel.employee_profile ep_verify ON ep_verify.id = o.employee_profile_id
        WHERE o.status = 'approved'
          AND o.helios_document_id IS NULL
          AND o.export_status <> 'exported'
          AND ep_verify.personal_number ~ '^[0-9]+$'
          AND ep_verify.helios_employee_id IS NOT NULL
          AND ep_verify.last_synced_at IS NOT NULL
          AND owner_verify.helios_personal_number = ep_verify.personal_number
          AND EXISTS (
            SELECT 1
            FROM travel.approval_request approved_request
            WHERE approved_request.travel_order_id = o.id
              AND approved_request.status = 'approved'
              AND approved_request.approver_user_id <> o.owner_user_id
          )
        ORDER BY COALESCE(o.approved_at, o.updated_at) DESC, o.order_no
        LIMIT :'limit'::integer
      ),
      items AS (
        SELECT
          COALESCE(o.approved_at, o.updated_at) AS sort_at,
          jsonb_build_object(
            'importId', o.id::text,
            'orderNo', o.order_no,
            'status', o.status::text,
            'exportStatus', o.export_status::text,
            'approvedAt', o.approved_at,
            'submittedAt', o.submitted_at,
            'trip', jsonb_build_object(
              'purpose', o.purpose,
              'destination', o.destination,
              'visitedCompanies', o.visited_companies,
              'companions', o.companions,
              'plannedStartAt', o.planned_start_at,
              'plannedEndAt', o.planned_end_at,
              'reportDate', o.report_date,
              'currencyCode', o.currency_code
            ),
            'employee', jsonb_build_object(
              'userId', owner.id::text,
              'displayName', COALESCE(ep.display_name, owner.display_name),
              'email', COALESCE(ep.email::text, owner.email::text),
              'personalNumber', ep.personal_number,
              'personalNumberVerifiedFromErp',
                ep.personal_number ~ '^[0-9]+$'
                AND ep.helios_employee_id IS NOT NULL
                AND ep.last_synced_at IS NOT NULL
                AND owner.helios_personal_number = ep.personal_number,
              'heliosEmployeeNumber',
                CASE WHEN ep.personal_number ~ '^[0-9]+$' THEN ep.personal_number::integer ELSE NULL END,
              'heliosEmployeeId', ep.helios_employee_id,
              'organization', ep.organization_name,
              'costCenterCode', COALESCE(ep.cost_center_code, cost_center.code),
              'costCenterName', COALESCE(ep.cost_center_name, cost_center.name),
              'department', ep.department_name,
              'address', ep.address,
              'phone', ep.phone
            ),
            'zakazka', jsonb_build_object(
              'table', 'TabZakazka',
              'rada', 'CPR',
              'cisloZakazky', o.order_no,
              'nazev', left(COALESCE(NULLIF(o.purpose, ''), o.order_no), 100)
            ),
            'vehicle',
              CASE vehicle_use.kind
                WHEN 'private' THEN COALESCE(total.calculation_snapshot #> '{order,vehicle}', '{}'::jsonb)
                WHEN 'company' THEN jsonb_build_object('companyPlate', COALESCE(total.calculation_snapshot #>> '{order,vehicle,companyPlate}', ''))
                ELSE '{}'::jsonb
              END
              || jsonb_build_object(
                'heliosId', COALESCE(used_vehicle.helios_id, ''),
                'sourceSystem', COALESCE(used_vehicle.source_system::text, ''),
                'heliosExportStatus', COALESCE(used_vehicle.helios_export_status::text, 'not_ready'),
                'isPrivate', CASE WHEN vehicle_use.kind = 'company' THEN false ELSE COALESCE(used_vehicle.is_private, true) END
              ),
            'totals', jsonb_build_object(
              'totalKm', COALESCE(total.total_km, 0),
              'totalHours', COALESCE(total.total_hours, 0),
              'transportAmount', COALESCE(total.transport_amount, 0),
              'mealAmount', COALESCE(total.meal_amount, 0),
              'lodgingAmount', COALESCE(total.lodging_amount, 0),
              'otherAmount', COALESCE(total.other_amount, 0),
              'grossAmount', COALESCE(total.gross_amount, 0),
              'advanceAmount', COALESCE(total.advance_amount, o.advance_amount, 0),
              'balanceAmount', COALESCE(total.balance_amount, 0),
              'balanceRounded', COALESCE(total.balance_rounded, 0)
            ),
            'routeLines', COALESCE((
              SELECT jsonb_agg(
                jsonb_build_object(
                  'id', line.id::text,
                  'sequenceNo', line.sequence_no,
                  'segmentType', line.segment_type::text,
                  'countryCode', line.foreign_country_code,
                  'countryName', line.foreign_country_name,
                  'foreignCurrencyCode', line.foreign_meal_currency,
                  'foreignMealRate', line.foreign_meal_rate,
                  'foreignExchangeRate', line.foreign_exchange_rate,
                  'foreignExchangeRateDate', line.foreign_exchange_rate_date,
                  'foreignMealAmountCzk', line.foreign_meal_amount_czk,
                  'transport', line.transport_kind::text,
                  'startAt', line.start_at,
                  'endAt', line.end_at,
                  'from', line.from_place,
                  'to', line.to_place,
                  'company', line.company_or_place,
                  'purpose', line.purpose,
                  'km', line.km,
                  'fareAmount', line.fare_amount,
                  'lodgingAmount', line.lodging_amount,
                  'otherAmount', line.other_amount,
                  'freeMeals', COALESCE(line.free_meal_breakfast, false)::int + COALESCE(line.free_meal_lunch, false)::int + COALESCE(line.free_meal_dinner, false)::int,
                  'freeMealBreakfast', COALESCE(line.free_meal_breakfast, false),
                  'freeMealLunch', COALESCE(line.free_meal_lunch, false),
                  'freeMealDinner', COALESCE(line.free_meal_dinner, false),
                  'calculatedHours', line.calculated_hours,
                  'mealAmount', line.calculated_meal_amount,
                  'mealAmountForeign', CASE
                    WHEN line.segment_type = 'foreign' THEN COALESCE(
                      NULLIF((line.calculation_detail->>'mealForeignAmount')::numeric, 0),
                      CASE
                        WHEN COALESCE(line.calculated_meal_amount, 0) > 0 AND COALESCE(line.foreign_exchange_rate, 0) > 0
                        THEN round(line.calculated_meal_amount / line.foreign_exchange_rate, 2)
                        ELSE NULLIF(line.calculated_meal_amount, 0)
                      END
                    )
                    ELSE line.calculated_meal_amount
                  END,
                  'mealCurrency', CASE
                    WHEN line.segment_type = 'foreign'
                    THEN COALESCE(NULLIF(line.foreign_meal_currency, ''), NULLIF(line.calculation_detail->>'mealCurrency', 'CZK'), NULLIF(o.currency_code, ''), 'EUR')
                    ELSE 'CZK'
                  END,
                  'mealExchangeRate', COALESCE((line.calculation_detail->>'mealExchangeRate')::numeric, line.foreign_exchange_rate, 1),
                  'privateVehicleAmount', line.calculated_private_vehicle_amount,
                  'totalAmount', line.calculated_total_amount,
                  'helios', jsonb_build_object(
                    'table', 'TabICestaUsek',
                    'values', jsonb_build_object(
                      'TypUseku', CASE line.segment_type::text
                        WHEN 'private' THEN 'S'
                        WHEN 'foreign' THEN 'Z'
                        ELSE 'T'
                      END,
                      'DatCasPocatek', line.start_at,
                      'DatCasKonec', line.end_at,
                      'odkud', line.from_place,
                      'kam', line.to_place,
                      'Mena', CASE
                        WHEN line.segment_type = 'foreign'
                        THEN COALESCE(NULLIF(line.foreign_meal_currency, ''), NULLIF(line.calculation_detail->>'mealCurrency', 'CZK'), NULLIF(o.currency_code, ''), 'EUR')
                        ELSE 'CZK'
                      END,
                      'Kurz', COALESCE((line.calculation_detail->>'mealExchangeRate')::numeric, line.foreign_exchange_rate, 1),
                      'KodZeme', line.foreign_country_code,
                      'Stravne', CASE
                        WHEN line.segment_type = 'foreign' THEN COALESCE(
                          NULLIF((line.calculation_detail->>'mealForeignAmount')::numeric, 0),
                          CASE
                            WHEN COALESCE(line.calculated_meal_amount, 0) > 0 AND COALESCE(line.foreign_exchange_rate, 0) > 0
                            THEN round(line.calculated_meal_amount / line.foreign_exchange_rate, 2)
                            ELSE NULLIF(line.calculated_meal_amount, 0)
                          END
                        )
                        ELSE line.calculated_meal_amount
                      END,
                      'CelkemStravne', line.calculated_meal_amount,
                      'CelkemKC', line.calculated_meal_amount,
                      'Dny', 0,
                      'Hod1', COALESCE(line.calculated_hours, 0),
                      'Hod2', 0,
                      'ProcStrav',
                        CASE
                          WHEN COALESCE((line.calculation_detail->>'mealBase')::numeric, 0) > 0
                          THEN round((-100 * COALESCE((line.calculation_detail->>'mealReduction')::numeric, 0))
                            / NULLIF((line.calculation_detail->>'mealBase')::numeric, 0), 6)
                          ELSE 0
                        END,
                      'Snidane', COALESCE(line.free_meal_breakfast, false),
                      'Obed', COALESCE(line.free_meal_lunch, false),
                      'Vecere', COALESCE(line.free_meal_dinner, false),
                      'RucProc', NOT (COALESCE(line.free_meal_breakfast, false) OR COALESCE(line.free_meal_lunch, false) OR COALESCE(line.free_meal_dinner, false))
                    )
                  )
                )
                ORDER BY line.sequence_no
              )
              FROM travel.travel_route_line line
              WHERE line.travel_order_id = o.id
            ), '[]'::jsonb),
            'attachments', COALESCE((
              SELECT jsonb_agg(
                jsonb_build_object(
                  'id', attachment.id::text,
                  'documentKind', attachment.document_kind,
                  'expenseKind', attachment.expense_kind,
                  'description', attachment.description,
                  'documentDate', attachment.document_date,
                  'amount', attachment.amount,
                  'currencyCode', COALESCE(attachment.currency_code, 'CZK'),
                  'exchangeRate', CASE
                    WHEN COALESCE(attachment.currency_code, 'CZK') = 'CZK' THEN 1
                    ELSE COALESCE(attachment.exchange_rate, 1)
                  END,
                  'amountCzk', COALESCE(
                    attachment.amount_czk,
                    attachment.amount * CASE
                      WHEN COALESCE(attachment.currency_code, 'CZK') = 'CZK' THEN 1
                      ELSE COALESCE(attachment.exchange_rate, 1)
                    END
                  ),
                  'fileName', attachment.file_name,
                  'heliosExpenseCodeId', attachment.helios_expense_code_id,
                  'heliosExpenseCodeLabel', attachment.helios_expense_code_label,
                  'fuelPricePerLiter', attachment.fuel_price_per_liter,
                  'contentType', attachment.content_type,
                  'byteSize', attachment.byte_size,
                  'sha256', attachment.sha256,
                  'uploadedAt', attachment.uploaded_at,
                  'heliosExpenseCode', COALESCE(
                    attachment.helios_expense_code_id,
                    CASE attachment.expense_kind
                      WHEN 'lodging' THEN 1
                      WHEN 'fuel' THEN 2
                      WHEN 'parking' THEN 5
                      WHEN 'fare' THEN 6
                      WHEN 'meal' THEN 10
                      ELSE 17
                    END
                  )
                )
                ORDER BY attachment.uploaded_at
              )
              FROM travel.travel_attachment attachment
              WHERE attachment.travel_order_id = o.id
            ), '[]'::jsonb),
            'helios', jsonb_build_object(
              'zakazkaTable', 'TabZakazka',
              'headerTable', 'TabICestak',
              'routeLineTable', 'TabICestaUsek',
              'expenseTable', 'TabICestaNakl',
              'documentTables', jsonb_build_array('TabDokumenty', 'TabDokumVazba'),
              'zakazkaLookup', jsonb_build_object(
                'Rada', 'CPR',
                'CisloZakazky', o.order_no
              ),
              'zakazkaValues', jsonb_build_object(
                'Rada', 'CPR',
                'CisloZakazky', o.order_no,
                'Nazev', left(COALESCE(NULLIF(o.purpose, ''), o.order_no), 100),
                'DruhyNazev', '',
                'Stredisko', COALESCE(ep.cost_center_code, cost_center.code),
                'DatumStartPlan', o.planned_start_at,
                'DatumStartReal', o.planned_start_at,
                'DatumKonecPlan', o.planned_end_at,
                'DatumKonecReal', o.planned_end_at,
                'Ukonceno', 0,
                'Stav', '1',
                'Priorita', 'Normal',
                'Identifikator', '',
                'CisloObjednavky', '',
                'CisloNabidky', '',
                'CisloSmlouvy', '',
                'Upozorneni', '',
                'VynosPlan', 0,
                'JeProjekt', false,
                'JeServis', false,
                'VerejnaZakazka', false,
                'JeNovaVetaEditor', false,
                'AVAReferenceID', upper(o.id::text),
                'AVAExternalID', '',
                'AVAOutputFlag', 0,
                'Autor', 'CestovniPrikazy',
                'DatPorizeni', COALESCE(o.approved_at, o.updated_at)
              ),
              'headerValues', jsonb_build_object(
                'CisloZamestnance',
                  CASE WHEN ep.personal_number ~ '^[0-9]+$' THEN ep.personal_number::integer ELSE NULL END,
                'CisDok', o.order_no,
                'DatVystDokl', COALESCE(o.approved_at, o.updated_at),
                'Stav', 'O',
                'CilCesty', left(COALESCE(o.destination, o.purpose, ''), 60),
                'UcelCesty', o.purpose,
                'DatCasPocatek', o.planned_start_at,
                'DatCasKonec', o.planned_end_at,
                'CisloZakazky', o.order_no,
                'Stredisko', COALESCE(ep.cost_center_code, cost_center.code),
                'TypCesty',
                  CASE WHEN EXISTS (
                    SELECT 1 FROM travel.travel_route_line foreign_line
                    WHERE foreign_line.travel_order_id = o.id
                      AND foreign_line.segment_type = 'foreign'
                  ) THEN 'Z' ELSE 'T' END,
                'TypDopravy',
                  CASE
                    WHEN EXISTS (
                      SELECT 1 FROM travel.travel_route_line car_line
                      WHERE car_line.travel_order_id = o.id
                        AND car_line.transport_kind IN ('private_car', 'company_car')
                    ) THEN 'S'
                    WHEN EXISTS (
                      SELECT 1 FROM travel.travel_route_line public_line
                      WHERE public_line.travel_order_id = o.id
                        AND public_line.transport_kind = 'public_transport'
                    ) THEN 'V'
                    ELSE 'J'
                  END,
                'SPZ', CASE vehicle_use.kind
                  WHEN 'private' THEN COALESCE(total.calculation_snapshot #>> '{order,vehicle,plate}', '')
                  WHEN 'company' THEN COALESCE(total.calculation_snapshot #>> '{order,vehicle,companyPlate}', '')
                  ELSE ''
                END,
                'Spotreba', CASE WHEN vehicle_use.kind = 'private' THEN NULLIF(total.calculation_snapshot #>> '{order,vehicle,consumption}', '')::numeric END,
                'CenaL', CASE WHEN vehicle_use.kind = 'private' THEN NULLIF(total.calculation_snapshot #>> '{order,vehicle,fuelPrice}', '')::numeric END,
                'SazbaKM', CASE WHEN vehicle_use.kind = 'private' THEN NULLIF(total.calculation_snapshot #>> '{order,vehicle,basicKmRate}', '')::numeric END,
                'SDPlati', 'O',
                'ProcKapes', 0,
                'PHMZahrpo', 0,
                'PHMKc', COALESCE(total.calculation_snapshot #>> '{calculation,totalFuel}', '0')::numeric,
                'CelkemDiety', COALESCE(total.meal_amount, 0),
                'CelkemDietyZak', CASE
                  WHEN COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,currencyCode}', ''), NULLIF(o.currency_code, ''), 'CZK') <> 'CZK'
                  THEN round(COALESCE(total.meal_amount, 0)
                    / NULLIF(COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,exchangeRate}', '')::numeric, 1), 0), 2)
                  ELSE COALESCE(total.meal_amount, 0)
                END,
                'CelkemNaklady', COALESCE(total.lodging_amount, 0) + COALESCE(total.other_amount, 0),
                'CelkemNahrady',
                  COALESCE(NULLIF(total.calculation_snapshot #>> '{calculation,totalBasicKmComp}', '')::numeric, total.transport_amount, 0),
                'CelkemPHM', COALESCE(total.calculation_snapshot #>> '{calculation,totalFuel}', '0')::numeric,
                'CelkemKc', round(COALESCE(total.gross_amount, 0), 0),
                'CelkemKCZak', CASE
                  WHEN COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,currencyCode}', ''), NULLIF(o.currency_code, ''), 'CZK') <> 'CZK'
                  THEN round(COALESCE(total.gross_amount, 0)
                    / NULLIF(COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,exchangeRate}', '')::numeric, 1), 0), 0)
                  ELSE round(COALESCE(total.gross_amount, 0), 0)
                END,
                'CelkemKcPredZao', COALESCE(total.gross_amount, 0),
                'CelkemKcZakPredZao', CASE
                  WHEN COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,currencyCode}', ''), NULLIF(o.currency_code, ''), 'CZK') <> 'CZK'
                  THEN round(COALESCE(total.gross_amount, 0)
                    / NULLIF(COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,exchangeRate}', '')::numeric, 1), 0), 2)
                  ELSE COALESCE(total.gross_amount, 0)
                END,
                'KMCelkem', COALESCE(total.total_km, 0),
                'KMZahr', COALESCE((
                  SELECT sum(foreign_km.km)
                  FROM travel.travel_route_line foreign_km
                  WHERE foreign_km.travel_order_id = o.id
                    AND foreign_km.segment_type = 'foreign'
                ), 0),
                'VratkaTuz', true,
                'MenaPrepocet', COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,currencyCode}', ''), NULLIF(o.currency_code, ''), 'CZK'),
                'KurzPrepocet', COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,exchangeRate}', '')::numeric, 1),
                'FixKurz', false,
                'idrada', 15,
                'JeNovaVetaEditor', false,
                'CestakJakHledatKurz', 1,
                'ZpusobKurzu', 0,
                'CelkemPrepocet', CASE
                  WHEN COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,currencyCode}', ''), NULLIF(o.currency_code, ''), 'CZK') <> 'CZK'
                  THEN round(COALESCE(total.gross_amount, 0)
                    / NULLIF(COALESCE(NULLIF(total.calculation_snapshot #>> '{order,trip,exchangeRate}', '')::numeric, 1), 0), 2)
                  ELSE COALESCE(total.gross_amount, 0)
                END
              )
            ),
            'importable',
              COALESCE(ep.personal_number ~ '^[0-9]+$', false)
              AND ep.helios_employee_id IS NOT NULL
              AND ep.last_synced_at IS NOT NULL
              AND owner.helios_personal_number = ep.personal_number
              AND o.planned_start_at IS NOT NULL
              AND o.planned_end_at IS NOT NULL
              AND COALESCE(o.order_no, '') <> ''
              AND length(o.order_no) <= 15,
            'validation', jsonb_build_object(
              'missingPersonalNumber', ep.personal_number IS NULL OR ep.personal_number !~ '^[0-9]+$',
              'unverifiedPersonalNumber',
                NOT (
                  COALESCE(ep.personal_number ~ '^[0-9]+$', false)
                  AND ep.helios_employee_id IS NOT NULL
                  AND ep.last_synced_at IS NOT NULL
                  AND owner.helios_personal_number = ep.personal_number
              ),
              'missingPeriod', o.planned_start_at IS NULL OR o.planned_end_at IS NULL,
              'missingCostCenter', COALESCE(ep.cost_center_code, cost_center.code, '') = '',
              'missingOrderNumber', COALESCE(o.order_no, '') = '',
              'orderNumberTooLong', length(COALESCE(o.order_no, '')) > 15,
              'hasAttachments', EXISTS (
                SELECT 1 FROM travel.travel_attachment attachment_check
                WHERE attachment_check.travel_order_id = o.id
              )
            )
          ) AS item
        FROM candidates o
        JOIN travel.app_user owner ON owner.id = o.owner_user_id
        LEFT JOIN travel.employee_profile ep ON ep.id = o.employee_profile_id
        LEFT JOIN travel.cost_center cost_center ON cost_center.id = o.cost_center_id
        LEFT JOIN travel.travel_order_total total ON total.travel_order_id = o.id
        LEFT JOIN LATERAL (
          -- vozidlo jen kdyz ho prikaz opravdu pouziva (soukrome useky se nepocitaji)
          SELECT CASE
            WHEN EXISTS (
              SELECT 1 FROM travel.travel_route_line vehicle_line
              WHERE vehicle_line.travel_order_id = o.id
                AND vehicle_line.segment_type::text <> 'private'
                AND vehicle_line.transport_kind = 'private_car'
            ) THEN 'private'
            WHEN EXISTS (
              SELECT 1 FROM travel.travel_route_line vehicle_line
              WHERE vehicle_line.travel_order_id = o.id
                AND vehicle_line.segment_type::text <> 'private'
                AND vehicle_line.transport_kind = 'company_car'
            ) THEN 'company'
            ELSE ''
          END AS kind
        ) vehicle_use ON true
        LEFT JOIN travel.vehicle used_vehicle
          ON vehicle_use.kind = 'private'
         AND used_vehicle.id = CASE
            WHEN (total.calculation_snapshot #>> '{order,vehicle,id}')
              ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
            THEN (total.calculation_snapshot #>> '{order,vehicle,id}')::uuid
            ELSE NULL::uuid
          END
      )
      SELECT jsonb_build_object(
        'generatedAt', now(),
        'count', count(*),
        'items', COALESCE(jsonb_agg(item ORDER BY sort_at DESC), '[]'::jsonb)
      )::text
      FROM items;
    """
    return jsonify(run_psql_json(sql, {"limit": limit}))


@app.post("/api/helios/import-results")
@require_helios_import_access
def helios_import_result():
    payload = request.get_json(silent=True) or {}
    import_id = valid_uuid(payload.get("importId") or payload.get("travelOrderId") or payload.get("id"))
    if not import_id:
        return jsonify({"error": "invalid_import_id"}), 400

    project = payload.get("project") if isinstance(payload.get("project"), dict) else {}
    helios = payload.get("helios") if isinstance(payload.get("helios"), dict) else {}
    helios_document_id = str(
        payload.get("heliosTravelOrderId")
        or payload.get("heliosDocumentId")
        or payload.get("tabICestakId")
        or project.get("code")
        or helios.get("tabICestakId")
        or helios.get("travelOrderId")
        or ""
    ).strip()
    if not re.fullmatch(r"\d{1,20}", helios_document_id):
        return jsonify({"error": "invalid_helios_travel_order_id"}), 400

    vehicle = payload.get("vehicle") if isinstance(payload.get("vehicle"), dict) else {}
    helios_vehicle_id = str(
        payload.get("heliosVehicleId")
        or payload.get("tabIVozidloId")
        or vehicle.get("id")
        or helios.get("tabIVozidloId")
        or helios.get("vehicleId")
        or ""
    ).strip()
    if helios_vehicle_id and not re.fullmatch(r"\d{1,20}", helios_vehicle_id):
        return jsonify({"error": "invalid_helios_vehicle_id"}), 400

    order_no = str(payload.get("orderNo") or payload.get("cisDok") or "").strip()
    payload_json = json.dumps(payload, ensure_ascii=False)
    sql = """
      WITH target AS (
        SELECT
          o.id,
          o.order_no,
          o.status::text AS status,
          o.export_status::text AS export_status,
          o.helios_document_id,
          CASE
            WHEN (total.calculation_snapshot #>> '{order,vehicle,id}')
              ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
            THEN (total.calculation_snapshot #>> '{order,vehicle,id}')::uuid
            ELSE NULL::uuid
          END AS used_vehicle_id
        FROM travel.travel_order o
        LEFT JOIN travel.travel_order_total total ON total.travel_order_id = o.id
        WHERE o.id = :'import_id'::uuid
          AND (NULLIF(:'order_no', '') IS NULL OR o.order_no = :'order_no')
        FOR UPDATE OF o
      ),
      updated AS (
        UPDATE travel.travel_order o
        SET export_status = 'exported'::travel.export_status,
            helios_document_id = :'helios_document_id',
            helios_exported_at = now(),
            helios_export_payload = jsonb_build_object(
              'project', jsonb_build_object('code', :'helios_document_id'),
              'helios', jsonb_build_object(
                'table', 'TabICestak',
                'id', :'helios_document_id'
              ),
              'callbackPayload', NULLIF(:'payload_json', '')::jsonb
            )
        WHERE o.id = (SELECT id FROM target)
          AND (SELECT status FROM target) = 'approved'
          AND (
            (SELECT helios_document_id FROM target) IS NULL
            OR (SELECT helios_document_id FROM target) = :'helios_document_id'
          )
        RETURNING
          o.id,
          o.order_no,
          o.export_status::text AS export_status,
          o.helios_document_id,
          o.helios_exported_at
      ),
      vehicle_updated AS (
        UPDATE travel.vehicle vehicle
        SET helios_id = NULLIF(:'helios_vehicle_id', ''),
            source_system = CASE
              WHEN vehicle.source_system = 'local' THEN 'mixed'::travel.user_source
              ELSE vehicle.source_system
            END,
            helios_export_status = 'exported'::travel.export_status,
            helios_exported_at = now(),
            helios_export_failed_at = NULL,
            helios_export_error = NULL,
            updated_at = now()
        WHERE vehicle.id = (SELECT used_vehicle_id FROM target)
          AND EXISTS (SELECT 1 FROM updated)
          AND NULLIF(:'helios_vehicle_id', '') IS NOT NULL
        RETURNING
          vehicle.id,
          vehicle.helios_id,
          vehicle.helios_export_status::text AS helios_export_status
      )
      SELECT jsonb_build_object(
        'found', EXISTS (SELECT 1 FROM target),
        'updated', EXISTS (SELECT 1 FROM updated),
        'notApproved', EXISTS (
          SELECT 1 FROM target WHERE status <> 'approved'
        ),
        'conflictingHeliosDocument', EXISTS (
          SELECT 1
          FROM target
          WHERE helios_document_id IS NOT NULL
            AND helios_document_id <> :'helios_document_id'
        ),
        'travelOrderId', COALESCE(
          (SELECT id::text FROM updated),
          (SELECT id::text FROM target)
        ),
        'orderNo', COALESCE(
          (SELECT order_no FROM updated),
          (SELECT order_no FROM target)
        ),
        'exportStatus', COALESCE(
          (SELECT export_status FROM updated),
          (SELECT export_status FROM target)
        ),
        'heliosDocumentId', COALESCE(
          (SELECT helios_document_id FROM updated),
          (SELECT helios_document_id FROM target),
          :'helios_document_id'
        ),
        'project', jsonb_build_object('code', :'helios_document_id'),
        'vehicleUpdated', EXISTS (SELECT 1 FROM vehicle_updated),
        'vehicleId', (SELECT id::text FROM vehicle_updated),
        'heliosVehicleId', COALESCE((SELECT helios_id FROM vehicle_updated), NULLIF(:'helios_vehicle_id', '')),
        'heliosExportedAt', (SELECT helios_exported_at FROM updated)
      )::text;
    """
    result = run_psql_json(
        sql,
        {
            "import_id": import_id,
            "order_no": order_no,
            "helios_document_id": helios_document_id,
            "helios_vehicle_id": helios_vehicle_id,
            "payload_json": payload_json,
        },
    )
    if not result.get("found"):
        return jsonify({"error": "travel_order_not_found"}), 404
    if result.get("conflictingHeliosDocument"):
        return jsonify({"error": "travel_order_already_imported_elsewhere", **result}), 409
    if result.get("notApproved"):
        return jsonify({"error": "travel_order_not_approved", **result}), 409
    if not result.get("updated"):
        return jsonify({"error": "travel_order_not_updated", **result}), 409
    return jsonify(result)


@app.post("/api/helios/import-reset")
@require_helios_import_access
def helios_import_reset():
    payload = request.get_json(silent=True) or {}
    import_id = valid_uuid(payload.get("importId") or payload.get("travelOrderId") or payload.get("id"))
    if not import_id:
        return jsonify({"error": "invalid_import_id"}), 400

    order_no = str(payload.get("orderNo") or payload.get("cisDok") or "").strip()
    reset_vehicle = bool(payload.get("resetVehicle", True))
    sql = """
      WITH target AS (
        SELECT
          o.id,
          o.order_no,
          o.status::text AS status,
          o.export_status::text AS export_status,
          o.helios_document_id,
          CASE
            WHEN (total.calculation_snapshot #>> '{order,vehicle,id}')
              ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
            THEN (total.calculation_snapshot #>> '{order,vehicle,id}')::uuid
            ELSE NULL::uuid
          END AS used_vehicle_id
        FROM travel.travel_order o
        LEFT JOIN travel.travel_order_total total ON total.travel_order_id = o.id
        WHERE o.id = :'import_id'::uuid
          AND (NULLIF(:'order_no', '') IS NULL OR o.order_no = :'order_no')
        FOR UPDATE OF o
      ),
      order_reset AS (
        UPDATE travel.travel_order o
        SET export_status = 'ready'::travel.export_status,
            helios_document_id = NULL,
            helios_export_payload = NULL,
            helios_exported_at = NULL
        WHERE o.id = (SELECT id FROM target)
          AND (SELECT status FROM target) = 'approved'
        RETURNING o.id, o.order_no, o.export_status::text AS export_status
      ),
      vehicle_reset AS (
        UPDATE travel.vehicle vehicle
        SET helios_id = NULL,
            source_system = CASE
              WHEN vehicle.source_system = 'mixed' THEN 'local'::travel.user_source
              ELSE vehicle.source_system
            END,
            helios_export_status = 'queued'::travel.export_status,
            helios_export_requested_at = now(),
            helios_exported_at = NULL,
            helios_export_failed_at = NULL,
            helios_export_error = NULL,
            helios_export_travel_order_id = (SELECT id FROM target),
            updated_at = now()
        WHERE :'reset_vehicle'::boolean
          AND vehicle.id = (SELECT used_vehicle_id FROM target)
          AND EXISTS (SELECT 1 FROM order_reset)
          AND vehicle.source_system IN ('local'::travel.user_source, 'mixed'::travel.user_source)
        RETURNING vehicle.id, vehicle.helios_export_status::text AS helios_export_status
      )
      SELECT jsonb_build_object(
        'found', EXISTS (SELECT 1 FROM target),
        'reset', EXISTS (SELECT 1 FROM order_reset),
        'notApproved', EXISTS (SELECT 1 FROM target WHERE status <> 'approved'),
        'travelOrderId', COALESCE((SELECT id::text FROM order_reset), (SELECT id::text FROM target)),
        'orderNo', COALESCE((SELECT order_no FROM order_reset), (SELECT order_no FROM target)),
        'exportStatus', COALESCE((SELECT export_status FROM order_reset), (SELECT export_status FROM target)),
        'vehicleReset', EXISTS (SELECT 1 FROM vehicle_reset),
        'vehicleId', (SELECT id::text FROM vehicle_reset)
      )::text;
    """
    result = run_psql_json(
        sql,
        {
            "import_id": import_id,
            "order_no": order_no,
            "reset_vehicle": "true" if reset_vehicle else "false",
        },
    )
    if not result.get("found"):
        return jsonify({"error": "travel_order_not_found"}), 404
    if result.get("notApproved"):
        return jsonify({"error": "travel_order_not_approved", **result}), 409
    if not result.get("reset"):
        return jsonify({"error": "travel_order_not_reset", **result}), 409
    return jsonify(result)


@app.get("/api/rates/current")
@require_auth
def current_rates():
    target_date = str(request.args.get("date") or "").strip()
    rate = get_current_rate_set(target_date)
    if not rate:
        return jsonify({"error": "rate_set_not_found"}), 404
    return jsonify(rate)


@app.get("/api/rates/monitor")
@require_auth
def rate_monitor():
    return jsonify(build_rate_monitor_payload(update_db=False))


@app.post("/api/rates/monitor/check")
@require_role("admin")
def check_rate_monitor():
    # Stáhne aktuální znění vyhlášky z MPSV a porovná ho se sazbami v databázi.
    source_error = ""
    official: dict = {"official": [], "proposals": []}
    try:
        official = check_official_rates()
    except RateSourceError as exc:
        source_error = str(exc)
    payload = build_rate_monitor_payload(update_db=True)
    payload["proposals"] = official["proposals"]
    payload["official"] = official["official"]
    if source_error:
        payload["sourceError"] = source_error
        payload["monitor"]["effectiveMessage"] = (
            f"{source_error} Sazby v databázi zůstaly beze změny. "
            + str(payload["monitor"].get("effectiveMessage") or "")
        ).strip()
    return jsonify(payload)


@app.post("/api/rates/monitor/apply")
@require_role("admin")
def apply_rate_monitor():
    # Uloží sazby z MPSV jako novou sadu platnou od data účinnosti vyhlášky.
    requested = str((request.get_json(silent=True) or {}).get("validFrom") or "").strip()
    try:
        official_list = fetch_official_travel_rates()
        official = next((item for item in official_list if item["validFrom"] == requested), None)
        if not official:
            return jsonify({"error": "rate_proposal_not_found", "message": "Vyhláška s tímto datem účinnosti už na MPSV není."}), 409
        applied = apply_official_rates(official)
        store_official_rates_in_monitor(official)
    except RateSourceError as exc:
        return jsonify({"error": "rate_source_failed", "message": str(exc)}), 502
    payload = build_rate_monitor_payload(update_db=True)
    payload["applied"] = {**applied, "validFrom": official["validFrom"], "regulationNo": official["regulationNo"]}
    payload["proposals"] = []
    return jsonify(payload)


def get_current_rate_set(target_date: str = ""):
    sql = """
      WITH target AS (
        SELECT COALESCE(NULLIF(:'target_date', '')::date, CURRENT_DATE) AS value
      ),
      rs AS (
        SELECT rate_set.*
        FROM travel.legislation_rate_set rate_set, target
        WHERE rate_set.is_active
          AND rate_set.valid_from <= target.value
          AND (rate_set.valid_to IS NULL OR rate_set.valid_to >= target.value)
        ORDER BY rate_set.valid_from DESC
        LIMIT 1
      )
      SELECT to_jsonb(t)::text
      FROM (
        SELECT
          rs.id::text AS id,
          rs.code,
          rs.name,
          rs.valid_from AS "validFrom",
          rs.valid_to AS "validTo",
          rs.source_note AS "sourceNote",
          rs.regulation_no AS "regulationNo",
          rs.source_url AS "sourceUrl",
          rs.published_at AS "publishedAt",
          rs.checked_at AS "checkedAt",
          COALESCE((
            SELECT amount_per_km
            FROM travel.km_compensation_rate km
            WHERE km.rate_set_id = rs.id
              AND km.vehicle_kind = 'passenger_car'
            LIMIT 1
          ), 0) AS "basicKmRate",
          COALESCE((
            SELECT jsonb_object_agg(fuel.fuel_type::text, fuel.price_per_unit ORDER BY fuel.fuel_type::text)
            FROM travel.fuel_price_rate fuel
            WHERE fuel.rate_set_id = rs.id
          ), '{}'::jsonb) AS "fuelPrices",
          COALESCE((
            SELECT jsonb_agg(
              jsonb_build_object(
                'key', meal.band_code,
                'label', CASE meal.band_code
                  WHEN '5_12' THEN '5 až 12 hodin'
                  WHEN '12_18' THEN 'nad 12 až 18 hodin'
                  WHEN '18_plus' THEN 'nad 18 hodin'
                  ELSE meal.band_code
                END,
                'min', meal.hours_from,
                'max', meal.hours_to,
                'amount', meal.amount,
                'reductionPct', meal.reduction_percent_per_free_meal
              )
              ORDER BY meal.hours_from
            )
            FROM travel.domestic_meal_rate meal
            WHERE meal.rate_set_id = rs.id
          ), '[]'::jsonb) AS "mealBands"
        FROM rs
      ) t;
    """
    return run_psql_json(sql, {"target_date": target_date})


def build_rate_monitor_payload(update_db: bool = False):
    monitor_sql = """
      SELECT to_jsonb(t)::text
      FROM (
        SELECT
          id::text,
          monitor_code AS "monitorCode",
          name,
          source_url AS "sourceUrl",
          latest_known_regulation_no AS "latestKnownRegulationNo",
          latest_known_valid_from AS "latestKnownValidFrom",
          latest_known_payload AS "latestKnownPayload",
          status,
          message,
          last_checked_at AS "lastCheckedAt",
          next_check_after AS "nextCheckAfter",
          updated_at AS "updatedAt"
        FROM travel.legislation_rate_monitor
        WHERE monitor_code = 'CZ_TRAVEL_RATES'
        LIMIT 1
      ) t;
    """
    monitor = run_psql_json(monitor_sql) or {}
    rate = get_current_rate_set("")
    effective_status, effective_message = compare_rate_set_to_monitor(rate, monitor)

    if update_db and monitor:
        update_sql = """
          WITH updated AS (
            UPDATE travel.legislation_rate_monitor
            SET status = :'status',
                message = :'message',
                last_checked_at = now()
            WHERE monitor_code = 'CZ_TRAVEL_RATES'
            RETURNING id
          )
          SELECT jsonb_build_object('updated_count', count(*))::text FROM updated;
        """
        run_psql_json(update_sql, {"status": effective_status, "message": effective_message})
        monitor = run_psql_json(monitor_sql) or monitor

    return {
        "monitor": {
            **monitor,
            "effectiveStatus": effective_status,
            "effectiveMessage": effective_message,
        },
        "rate": rate,
    }


def _rate_values_equal(left, right) -> bool:
    return round(float(number_like(left)), 2) == round(float(number_like(right)), 2)


def rate_set_differences(rate: dict | None, expected: dict) -> list[str]:
    """Porovná sadu sazeb z DB s očekávanými hodnotami (z vyhlášky) a vrátí seznam rozdílů."""
    if not rate:
        return ["chybí sada sazeb"]
    differences: list[str] = []
    if number_like(expected.get("basicKmRate")) and not _rate_values_equal(expected.get("basicKmRate"), rate.get("basicKmRate")):
        differences.append(f"základní náhrada {rate.get('basicKmRate')} → {expected.get('basicKmRate')} Kč/km")
    current_prices = rate.get("fuelPrices") or {}
    for fuel_type, expected_price in (expected.get("fuelPrices") or {}).items():
        if not _rate_values_equal(expected_price, current_prices.get(fuel_type)):
            differences.append(f"{FUEL_TYPE_LABELS.get(fuel_type, fuel_type)} {current_prices.get(fuel_type)} → {expected_price} Kč")
    current_meals = {band.get("key"): band.get("amount") for band in rate.get("mealBands") or []}
    for band_code, expected_amount in (expected.get("mealBands") or {}).items():
        if not _rate_values_equal(expected_amount, current_meals.get(band_code)):
            differences.append(f"stravné {MEAL_BAND_LABELS.get(band_code, band_code)} {current_meals.get(band_code)} → {expected_amount} Kč")
    return differences


def compare_rate_set_to_monitor(rate: dict | None, monitor: dict | None) -> tuple[str, str]:
    if not monitor:
        return "unknown", "Monitor sazeb není inicializovaný."
    expected = monitor.get("latestKnownPayload") or {}
    expected_valid_from = str(monitor.get("latestKnownValidFrom") or "")
    # Porovnává se sada platná ke dni účinnosti poslední známé vyhlášky (u budoucí vyhlášky tedy budoucí sada).
    if expected_valid_from:
        rate = get_current_rate_set(expected_valid_from) or None
    if not rate:
        return "missing", "Pro datum účinnosti poslední vyhlášky není v databázi aktivní sada sazeb."

    source = str(monitor.get("latestKnownRegulationNo") or rate.get("regulationNo") or "aktuální vyhláška").rstrip(".")
    differences = rate_set_differences(rate, expected)
    if differences:
        valid_from_text = format_czech_date(expected_valid_from) if expected_valid_from else ""
        suffix = f" (účinnost od {valid_from_text})" if valid_from_text else ""
        return (
            "out_of_date",
            f"Sazby v aplikaci se liší od vyhlášky {source}{suffix}: " + ", ".join(differences) + ".",
        )
    return "ok", f"Sazby v aplikaci odpovídají vyhlášce {source}."


# ==== Stažení sazeb cestovních náhrad z MPSV ====

RATE_SOURCE_BASE_URL = "https://ppropo.mpsv.cz/"
RATE_SOURCE_INDEX_URL = "https://ppropo.mpsv.cz/pravninormy"
RATE_AMENDMENT_URL = "https://www.zakonyprolidi.cz/cs/{year}-{number}"
FUEL_TYPE_LABELS = {"ba95": "benzin 95", "ba98": "benzin 98", "diesel": "nafta", "electricity": "elektřina"}
MEAL_BAND_LABELS = {"5_12": "5–12 h", "12_18": "12–18 h", "18_plus": "nad 18 h"}
CZECH_MONTHS = {
    "ledna": 1, "února": 2, "března": 3, "dubna": 4, "května": 5, "června": 6,
    "července": 7, "srpna": 8, "září": 9, "října": 10, "listopadu": 11, "prosince": 12,
}


class RateSourceError(Exception):
    pass


def format_czech_date(value: str) -> str:
    try:
        parsed = datetime.strptime(str(value)[:10], "%Y-%m-%d")
    except ValueError:
        return str(value)
    return f"{parsed.day}. {parsed.month}. {parsed.year}"


def fetch_web_page(url: str) -> tuple[str, str]:
    """Vrátí (HTML, čistý text). MPSV občas spojení zahodí, proto více pokusů."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) CestovniPrikazy", "Accept": "text/html"}
    last_error: Exception | None = None
    for _attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as response:
                raw = response.read().decode("utf-8", "replace")
            text = re.sub(r"(?s)<script.*?</script>|<style.*?</style>", " ", raw)
            text = html.unescape(re.sub(r"<[^>]+>", " ", text))
            return raw, re.sub(r"\s+", " ", text)
        except Exception as exc:  # síťové chyby, odpojení serveru
            last_error = exc
    raise RateSourceError(f"Nepodařilo se načíst {url}: {last_error}")


def _parse_czk(value: str) -> float:
    return float(value.replace(" ", "").replace("\xa0", "").replace(",", "."))


def _parse_czech_date(text: str) -> str:
    match = re.search(r"nabývá účinnosti dnem (\d{1,2})\.\s*([a-zěščřžýáíéůú]+)\s+(\d{4})", text)
    if not match or match.group(2) not in CZECH_MONTHS:
        return ""
    return f"{int(match.group(3)):04d}-{CZECH_MONTHS[match.group(2)]:02d}-{int(match.group(1)):02d}"


def _section(text: str, start: str, end: str) -> str:
    start_index = text.find(start)
    if start_index < 0:
        return ""
    end_index = text.find(end, start_index + len(start))
    return text[start_index:end_index if end_index > 0 else None]


def parse_travel_rate_decree(text: str) -> dict:
    body_start = text.find("Plné znění")
    body = text[body_start:] if body_start >= 0 else text
    km = re.search(r"u osobních silničních motorových vozidel\s+([\d ]+(?:,\d+)?)\s*Kč", body)
    meal_section = _section(body, "§ 2", "§ 3")
    meals = re.findall(r"([\d ]+(?:,\d+)?)\s*Kč,\s*trvá-li pracovní cesta", meal_section)
    fuel_section = _section(body, "§ 4", "§ 5")
    fuel_patterns = {
        "ba95": r"([\d ]+(?:,\d+)?)\s*Kč za 1 litr benzinu automobilového 95",
        "ba98": r"([\d ]+(?:,\d+)?)\s*Kč za 1 litr benzinu automobilového 98",
        "diesel": r"([\d ]+(?:,\d+)?)\s*Kč za 1 litr motorové nafty",
        "electricity": r"([\d ]+(?:,\d+)?)\s*Kč za 1 kilowatthodinu elektřiny",
    }
    fuel_prices = {}
    for fuel_type, pattern in fuel_patterns.items():
        match = re.search(pattern, fuel_section)
        if match:
            fuel_prices[fuel_type] = _parse_czk(match.group(1))
    if not km or len(meals) < 3 or "ba95" not in fuel_prices or "diesel" not in fuel_prices:
        raise RateSourceError("Text vyhlášky MPSV má neočekávaný formát, sazby se nepodařilo přečíst.")
    return {
        "basicKmRate": _parse_czk(km.group(1)),
        "fuelPrices": fuel_prices,
        "mealBands": {"5_12": _parse_czk(meals[0]), "12_18": _parse_czk(meals[1]), "18_plus": _parse_czk(meals[2])},
        "baseValidFrom": _parse_czech_date(body),
    }


def find_travel_rate_decrees(index_html: str) -> list[dict]:
    decrees = []
    for href, label in re.findall(r'(?s)<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', index_html):
        title = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", label))).strip()
        match = re.search(r"Vyhláška č\. (\d+)/(\d{4}) Sb\.,? o změně sazby základní náhrady.*pro rok (\d{4})", title)
        if match:
            decrees.append({
                "number": int(match.group(1)),
                "year": int(match.group(2)),
                "forYear": int(match.group(3)),
                "url": href if href.startswith("http") else RATE_SOURCE_BASE_URL + href.lstrip("/"),
            })
    return decrees


def fetch_official_travel_rates() -> list[dict]:
    """Načte z MPSV vyhlášky pro letošní a příští rok (v úplném znění) a vrátí sazby s datem účinnosti."""
    index_html, _ = fetch_web_page(RATE_SOURCE_INDEX_URL)
    this_year = datetime.now().year
    decrees = [item for item in find_travel_rate_decrees(index_html) if item["forYear"] in (this_year, this_year + 1)]
    if not decrees:
        raise RateSourceError(f"Na stránce MPSV nebyla nalezena vyhláška o cestovních náhradách pro rok {this_year}.")

    results = []
    for decree in sorted({item["url"]: item for item in decrees}.values(), key=lambda item: item["forYear"]):
        _, text = fetch_web_page(decree["url"])
        rates = parse_travel_rate_decree(text)
        title_match = re.search(rf"Vyhláška č\. {decree['number']}/{decree['year']} Sb\.,[^§]*?ve znění ((?:vyhlášky č\. \d+/\d{{4}} Sb\.(?: a |, )?)+)", text)
        amendments = re.findall(r"č\. (\d+)/(\d{4}) Sb\.", title_match.group(1)) if title_match else []
        base_no = f"{decree['number']}/{decree['year']} Sb."
        regulation_no = base_no
        valid_from = rates.pop("baseValidFrom")
        source_url = decree["url"]
        if amendments:
            number, year = amendments[-1]
            regulation_no = f"{base_no} ve znění {number}/{year} Sb."
            source_url = RATE_AMENDMENT_URL.format(year=year, number=number)
            _, amendment_text = fetch_web_page(source_url)
            valid_from = _parse_czech_date(amendment_text)
        if not valid_from:
            raise RateSourceError(f"Nepodařilo se zjistit datum účinnosti vyhlášky {regulation_no}")
        results.append({
            **rates,
            "validFrom": valid_from,
            "regulationNo": regulation_no,
            "sourceUrl": source_url,
            "decreeUrl": decree["url"],
            "forYear": decree["forYear"],
        })
    return results


def store_official_rates_in_monitor(official: dict) -> None:
    payload = {
        "source": f"MPSV vyhláška {official['regulationNo']}",
        "basicKmRate": official["basicKmRate"],
        "fuelPrices": official["fuelPrices"],
        "mealBands": official["mealBands"],
        "sourceUrl": official["sourceUrl"],
    }
    run_psql_json(
        """
        WITH updated AS (
          UPDATE travel.legislation_rate_monitor
          SET latest_known_regulation_no = :'regulation_no',
              latest_known_valid_from = :'valid_from'::date,
              latest_known_payload = :'payload'::jsonb,
              source_url = :'decree_url',
              updated_at = now()
          WHERE monitor_code = 'CZ_TRAVEL_RATES'
          RETURNING id
        )
        SELECT jsonb_build_object('updated_count', count(*))::text FROM updated;
        """,
        {
            "regulation_no": official["regulationNo"],
            "valid_from": official["validFrom"],
            "payload": json.dumps(payload, ensure_ascii=False),
            "decree_url": official["decreeUrl"],
        },
    )


def check_official_rates() -> dict:
    """Stáhne sazby z MPSV, uloží je jako poslední známou vyhlášku a vrátí návrhy změn."""
    official_list = fetch_official_travel_rates()
    proposals = []
    for official in official_list:
        differences = rate_set_differences(get_current_rate_set(official["validFrom"]) or None, official)
        if differences:
            proposals.append({**official, "differences": differences})
    # Monitor sleduje nejnovější vyhlášku s rozdílem, jinak nejnovější vůbec.
    tracked = proposals[-1] if proposals else official_list[-1]
    store_official_rates_in_monitor(tracked)
    return {"official": official_list, "proposals": proposals}


def apply_official_rates(official: dict) -> dict:
    """Založí (nebo opraví) sadu sazeb platnou od data účinnosti vyhlášky.
    Předchozí sada se ukončí den předem; stávající cestovní příkazy si ponechají své sazby."""
    sql = """
      WITH params AS (
        SELECT :'valid_from'::date AS valid_from
      ),
      base AS (
        SELECT rate_set.id, rate_set.valid_from
        FROM travel.legislation_rate_set rate_set, params
        WHERE rate_set.is_active AND rate_set.valid_from <= params.valid_from
        ORDER BY rate_set.valid_from DESC
        LIMIT 1
      ),
      next_set AS (
        SELECT min(rate_set.valid_from) AS valid_from
        FROM travel.legislation_rate_set rate_set, params
        WHERE rate_set.is_active AND rate_set.valid_from > params.valid_from
      ),
      closed AS (
        UPDATE travel.legislation_rate_set rate_set
        SET valid_to = params.valid_from - 1
        FROM base, params
        WHERE rate_set.id = base.id AND base.valid_from < params.valid_from
        RETURNING rate_set.id
      ),
      created AS (
        INSERT INTO travel.legislation_rate_set (code, name, valid_from, valid_to, source_note, regulation_no, source_url, published_at, checked_at, is_active)
        SELECT
          'CZ-' || to_char(params.valid_from, 'YYYY-MM-DD'),
          'Cestovní náhrady od ' || to_char(params.valid_from, 'FMDD. FMMM. YYYY'),
          params.valid_from,
          (SELECT valid_from - 1 FROM next_set),
          'Vyhláška ' || :'regulation_no',
          :'regulation_no',
          :'source_url',
          CURRENT_DATE,
          now(),
          true
        FROM params, base
        WHERE base.valid_from < params.valid_from
        RETURNING id
      ),
      target AS (
        SELECT id FROM created
        UNION ALL
        SELECT base.id FROM base, params WHERE base.valid_from = params.valid_from
      ),
      copied_km AS (
        INSERT INTO travel.km_compensation_rate (rate_set_id, vehicle_kind, amount_per_km)
        SELECT created.id, km.vehicle_kind, km.amount_per_km
        FROM created, base JOIN travel.km_compensation_rate km ON km.rate_set_id = base.id
        RETURNING 1
      ),
      copied_meal AS (
        INSERT INTO travel.domestic_meal_rate (rate_set_id, band_code, hours_from, hours_to, amount, reduction_percent_per_free_meal)
        SELECT created.id, meal.band_code, meal.hours_from, meal.hours_to, meal.amount, meal.reduction_percent_per_free_meal
        FROM created, base JOIN travel.domestic_meal_rate meal ON meal.rate_set_id = base.id
        RETURNING 1
      ),
      copied_fuel AS (
        INSERT INTO travel.fuel_price_rate (rate_set_id, fuel_type, price_per_unit, unit)
        SELECT created.id, fuel.fuel_type, fuel.price_per_unit, fuel.unit
        FROM created, base JOIN travel.fuel_price_rate fuel ON fuel.rate_set_id = base.id
        RETURNING 1
      )
      SELECT jsonb_build_object(
        'rate_set_id', (SELECT id::text FROM target LIMIT 1),
        'created', EXISTS (SELECT 1 FROM created),
        'copied', (SELECT count(*) FROM copied_km) + (SELECT count(*) FROM copied_meal) + (SELECT count(*) FROM copied_fuel)
      )::text;
    """
    result = run_psql_json(
        sql,
        {"valid_from": official["validFrom"], "regulation_no": official["regulationNo"], "source_url": official["sourceUrl"]},
    ) or {}
    rate_set_id = result.get("rate_set_id")
    if not rate_set_id:
        raise RateSourceError("Pro datum účinnosti nová sada nevznikla – v databázi chybí starší sada sazeb.")

    # Hodnoty z vyhlášky (v druhém kroku, aby se po zkopírování řádků přepsaly).
    run_psql_json(
        """
        WITH official AS (
          SELECT :'payload'::jsonb AS value
        ),
        km AS (
          UPDATE travel.km_compensation_rate km
          SET amount_per_km = (official.value->>'basicKmRate')::numeric
          FROM official
          WHERE km.rate_set_id = :'rate_set_id'::uuid AND km.vehicle_kind = 'passenger_car'
          RETURNING 1
        ),
        fuel AS (
          UPDATE travel.fuel_price_rate fuel
          SET price_per_unit = (official.value->'fuelPrices'->>fuel.fuel_type::text)::numeric
          FROM official
          WHERE fuel.rate_set_id = :'rate_set_id'::uuid
            AND official.value->'fuelPrices' ? fuel.fuel_type::text
          RETURNING 1
        ),
        meal AS (
          UPDATE travel.domestic_meal_rate meal
          SET amount = (official.value->'mealBands'->>meal.band_code)::numeric
          FROM official
          WHERE meal.rate_set_id = :'rate_set_id'::uuid
            AND official.value->'mealBands' ? meal.band_code
          RETURNING 1
        ),
        rate_set AS (
          UPDATE travel.legislation_rate_set
          SET regulation_no = :'regulation_no',
              source_note = 'Vyhláška ' || :'regulation_no',
              source_url = :'source_url',
              checked_at = now()
          WHERE id = :'rate_set_id'::uuid
          RETURNING 1
        )
        SELECT jsonb_build_object(
          'km', (SELECT count(*) FROM km),
          'fuel', (SELECT count(*) FROM fuel),
          'meal', (SELECT count(*) FROM meal),
          'rate_set', (SELECT count(*) FROM rate_set)
        )::text;
        """,
        {
            "rate_set_id": rate_set_id,
            "payload": json.dumps(official, ensure_ascii=False),
            "regulation_no": official["regulationNo"],
            "source_url": official["sourceUrl"],
        },
    )
    return result


@app.get("/api/admin/users/options")
@require_role("admin")
def admin_user_options():
    sql = """
      SELECT jsonb_build_object(
        'roles', (SELECT jsonb_agg(to_jsonb(r) ORDER BY code) FROM (
          SELECT code, name, description FROM travel.role
        ) r),
        'transportKinds', jsonb_build_array(
          jsonb_build_object('code', 'private_car', 'name', 'Vlastní vozidlo'),
          jsonb_build_object('code', 'company_car', 'name', 'Služební vozidlo'),
          jsonb_build_object('code', 'public_transport', 'name', 'Veřejná doprava'),
          jsonb_build_object('code', 'taxi', 'name', 'Taxi'),
          jsonb_build_object('code', 'plane', 'name', 'Letadlo'),
          jsonb_build_object('code', 'other', 'name', 'Jiné')
        ),
        'fuelTypes', jsonb_build_array(
          jsonb_build_object('code', 'ba95', 'name', 'Benzin 95'),
          jsonb_build_object('code', 'ba98', 'name', 'Benzin 98'),
          jsonb_build_object('code', 'diesel', 'name', 'Nafta'),
          jsonb_build_object('code', 'electricity', 'name', 'Elektřina'),
          jsonb_build_object('code', 'other', 'name', 'Jiné')
        ),
        'approvers', COALESCE((SELECT jsonb_agg(to_jsonb(a) ORDER BY display_name) FROM (
          SELECT DISTINCT
            u.id::text AS id,
            u.display_name,
            u.email::text AS email,
            u.login_name::text AS login_name
          FROM travel.app_user u
          JOIN travel.user_role ur ON ur.user_id = u.id
          JOIN travel.role r ON r.id = ur.role_id AND r.code = 'approver'
          WHERE u.is_active
        ) a), '[]'::jsonb)
      )::text;
    """
    return jsonify(run_psql_json(sql))


@app.get("/api/admin/users")
@require_role("admin")
def admin_users():
    sql = """
      SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t.display_name), '[]'::jsonb)::text
      FROM (
        SELECT
          u.id::text AS id,
          u.login_name::text AS login_name,
          u.email::text AS email,
          u.display_name,
          u.is_active,
          u.source_system,
          u.helios_user_id,
          ep.id::text AS employee_profile_id,
          ep.personal_number,
          ep.address,
          ep.phone,
          ep.organization_name,
          COALESCE(to_char(ep.work_start, 'HH24:MI'), '08:00') AS work_start,
          COALESCE(to_char(ep.work_end, 'HH24:MI'), '16:30') AS work_end,
          ep.cost_center_code,
          ep.cost_center_name,
          ep.department_name,
          COALESCE(ep.default_transport_kind::text, 'private_car') AS default_transport_kind,
          ep.default_approver_user_id::text,
          approver.display_name AS default_approver_name,
          COALESCE((
            SELECT jsonb_agg(to_jsonb(approver_option) ORDER BY approver_option.is_default DESC, approver_option.name)
            FROM (
              SELECT
                option.approver_user_id::text AS id,
                option_user.display_name AS name,
                option_user.email::text AS email,
                option_user.login_name::text AS login,
                option.is_default
              FROM travel.employee_approver_option option
              JOIN travel.app_user option_user ON option_user.id = option.approver_user_id
              WHERE option.employee_profile_id = ep.id
                AND option.is_active
                AND option_user.id <> u.id
            ) approver_option
          ), '[]'::jsonb) AS approver_options,
          ep.manager_user_id::text,
          manager.display_name AS manager_name,
          ep.accountant_user_id::text,
          accountant.display_name AS accountant_name,
          dv.id::text AS default_vehicle_id,
          dv.brand AS vehicle_brand,
          dv.plate AS vehicle_plate,
          dv.engine_volume_cc AS vehicle_engine_volume,
          COALESCE(dv.fuel_type::text, 'ba95') AS vehicle_fuel_type,
          COALESCE(dv.consumption_l_per_100km, 0) AS vehicle_consumption,
          COALESCE(dv.secondary_fuel_type::text, '') AS vehicle_secondary_fuel_type,
          COALESCE(dv.secondary_consumption_per_100km, 0) AS vehicle_secondary_consumption,
          COALESCE((
            SELECT jsonb_agg(to_jsonb(vehicle_list) ORDER BY vehicle_list.is_default DESC, vehicle_list.brand, vehicle_list.plate)
            FROM (
              SELECT
                vehicle.id::text AS id,
                COALESCE(vehicle.brand, '') AS brand,
                COALESCE(vehicle.plate, '') AS plate,
                COALESCE(vehicle.engine_volume_cc::text, '') AS engine_volume,
                COALESCE(vehicle.fuel_type::text, 'ba95') AS fuel_type,
                COALESCE(vehicle.consumption_l_per_100km, 0) AS consumption,
                COALESCE(vehicle.secondary_fuel_type::text, '') AS secondary_fuel_type,
                COALESCE(vehicle.secondary_consumption_per_100km, 0) AS secondary_consumption,
                COALESCE(vehicle.helios_id, '') AS helios_id,
                COALESCE(vehicle.source_system::text, 'local') AS source_system,
                COALESCE(vehicle.helios_export_status::text, 'not_ready') AS helios_export_status,
                vehicle.helios_export_requested_at,
                vehicle.helios_exported_at,
                vehicle.helios_export_error,
                COALESCE((
                  SELECT jsonb_agg(to_jsonb(document_row) ORDER BY document_row."uploadedAt")
                  FROM (
                    SELECT
                      document.id::text AS id,
                      document.client_document_id AS "clientDocumentId",
                      document.document_kind AS "documentKind",
                      document.file_name AS "fileName",
                      document.content_type AS "contentType",
                      document.byte_size AS "byteSize",
                      document.sha256,
                      document.uploaded_at AS "uploadedAt"
                    FROM travel.vehicle_document document
                    WHERE document.vehicle_id = vehicle.id
                  ) document_row
                ), '[]'::jsonb) AS documents,
                vehicle.is_default,
                vehicle.is_private
              FROM travel.vehicle vehicle
              WHERE vehicle.owner_user_id = u.id
                AND vehicle.is_active
            ) vehicle_list
          ), '[]'::jsonb) AS vehicles,
          COALESCE((
            SELECT array_agg(r.code ORDER BY r.code)
            FROM travel.user_role ur
            JOIN travel.role r ON r.id = ur.role_id
            WHERE ur.user_id = u.id
          ), ARRAY[]::text[]) AS roles
        FROM travel.app_user u
        LEFT JOIN travel.employee_profile ep ON ep.user_id = u.id
        LEFT JOIN travel.app_user approver ON approver.id = ep.default_approver_user_id
        LEFT JOIN travel.app_user manager ON manager.id = ep.manager_user_id
        LEFT JOIN travel.app_user accountant ON accountant.id = ep.accountant_user_id
        LEFT JOIN LATERAL (
          SELECT vehicle.*
          FROM travel.vehicle vehicle
          WHERE vehicle.owner_user_id = u.id
            AND vehicle.is_active
          ORDER BY (vehicle.id = ep.default_vehicle_id) DESC, vehicle.is_default DESC, vehicle.created_at DESC
          LIMIT 1
        ) dv ON true
      ) t;
    """
    return jsonify({"users": run_psql_json(sql)})


@app.post("/api/admin/users")
@require_role("admin")
def admin_create_user():
    payload = request.get_json(silent=True) or {}
    response = save_admin_user(payload)
    refresh_role_based_approvals()
    return response


@app.put("/api/admin/users/<user_id>")
@require_role("admin")
def admin_update_user(user_id):
    payload = request.get_json(silent=True) or {}
    payload["id"] = user_id
    response = save_admin_user(payload)
    refresh_role_based_approvals()
    return response


@app.delete("/api/admin/users/<user_id>")
@require_role("admin")
def admin_delete_user(user_id):
    try:
        actor_user_id = str((request.current_user or {}).get("user_id") or "")
        if not user_id:
            return jsonify({"error": "missing_user_id"}), 400
        if actor_user_id and actor_user_id == user_id:
            return jsonify({"error": "cannot_delete_self"}), 400

        sql = """
      WITH target AS (
        SELECT id, source_system::text AS source_system, helios_user_id
        FROM travel.app_user
        WHERE id = NULLIF(:'user_id', '')::uuid
      ),
      blocked_target AS (
        SELECT id
        FROM target
        WHERE source_system IN ('helios', 'mixed')
           OR helios_user_id IS NOT NULL
      ),
      revoked_sessions AS (
        UPDATE travel.auth_session
        SET revoked_at = now()
        WHERE user_id = (SELECT id FROM target)
          AND NOT EXISTS (SELECT 1 FROM blocked_target)
          AND revoked_at IS NULL
        RETURNING id
      ),
      deleted_identity AS (
        DELETE FROM travel.local_auth_identity
        WHERE user_id = (SELECT id FROM target)
          AND NOT EXISTS (SELECT 1 FROM blocked_target)
        RETURNING user_id
      ),
      deleted_user AS (
        DELETE FROM travel.app_user
        WHERE id = (SELECT id FROM target)
          AND NOT EXISTS (SELECT 1 FROM blocked_target)
        RETURNING id
      )
      SELECT to_jsonb(t)::text
      FROM (
        SELECT
          (SELECT count(*) FROM target) AS found_count,
          (SELECT count(*) FROM blocked_target) AS blocked_count,
          (SELECT count(*) FROM revoked_sessions) AS revoked_session_count,
          (SELECT count(*) FROM deleted_identity) AS deleted_identity_count,
          (SELECT count(*) FROM deleted_user) AS deleted_user_count
      ) t;
        """
        result = run_psql_json(sql, {"user_id": user_id}) or {}
        print(f"Delete user {user_id} result: {result}")
        if int(result.get("found_count") or 0) == 0:
            print(f"User {user_id} not found")
            return jsonify({"error": "user_not_found"}), 404
        if int(result.get("blocked_count") or 0) > 0:
            print(f"User {user_id} is ERP-managed, cannot delete")
            return jsonify({"error": "erp_managed_user"}), 409
        if int(result.get("deleted_user_count") or 0) == 0:
            print(f"Failed to delete user {user_id}")
            return jsonify({"error": "delete_failed"}), 409
        print(f"User {user_id} deleted successfully")
        return jsonify({"ok": True, "deleted_user_id": user_id})
    except Exception as e:
        print(f"ERROR in admin_delete_user: {type(e).__name__}: {str(e)}")
        import traceback
        traceback.print_exc()

        # Check for foreign key constraint violations
        error_msg = str(e).lower()
        if "foreign key constraint" in error_msg or "still referenced" in error_msg:
            if "travel_order" in error_msg:
                return jsonify({"error": "user_has_travel_orders"}), 409
            if "travel_request" in error_msg:
                return jsonify({"error": "user_has_travel_requests"}), 409
            return jsonify({"error": "user_has_references"}), 409

        return jsonify({"error": "internal_error", "detail": str(e)}), 500


def save_admin_user(payload: dict):
    user_id = payload.get("id")
    login_name = str(payload.get("login_name") or payload.get("login") or "").strip()
    display_name = str(payload.get("display_name") or "").strip()
    email = str(payload.get("email") or "").strip() or None
    password = str(payload.get("password") or "")
    roles = payload.get("roles") or ["employee"]
    is_active = bool(payload.get("is_active", True))
    personal_number = str(payload.get("personal_number") or "").strip()
    default_transport_kind = str(payload.get("default_transport_kind") or "private_car")
    vehicles = normalize_vehicles(payload)
    approver_options = normalize_approver_options(payload)

    if default_transport_kind not in TRANSPORT_KINDS:
        default_transport_kind = "private_car"

    if not login_name or not display_name:
        return jsonify({"error": "missing_required_fields"}), 400
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return jsonify({"error": "invalid_email"}), 400

    identity_conflict = find_user_identity_conflict(login_name, email or "", user_id or "")
    if identity_conflict:
        return jsonify({"error": identity_conflict["error"]}), 409
    if personal_number and find_personal_number_conflict(personal_number, user_id or ""):
        return jsonify({"error": "personal_number_exists"}), 409

    sql = """
      WITH requested_user AS (
        SELECT NULLIF(:'user_id', '')::uuid AS id
      ),
      updated_user AS (
        UPDATE travel.app_user u
        SET login_name = :'login_name'::citext,
            email = NULLIF(:'email', '')::citext,
            display_name = :'display_name',
            is_active = :'is_active'::boolean,
            source_system = CASE
              WHEN u.source_system = 'helios' THEN 'mixed'::travel.user_source
              ELSE u.source_system
            END
        WHERE u.id = (SELECT id FROM requested_user)
        RETURNING u.id
      ),
      inserted_user AS (
        INSERT INTO travel.app_user(login_name, email, display_name, is_active, source_system)
        SELECT :'login_name'::citext,
               NULLIF(:'email', '')::citext,
               :'display_name',
               :'is_active'::boolean,
               'local'
        WHERE NOT EXISTS (SELECT 1 FROM updated_user)
        ON CONFLICT (login_name) DO UPDATE
        SET email = EXCLUDED.email,
            display_name = EXCLUDED.display_name,
            is_active = EXCLUDED.is_active,
            source_system = CASE
              WHEN travel.app_user.source_system = 'helios' THEN 'mixed'::travel.user_source
              ELSE travel.app_user.source_system
            END
        RETURNING id
      ),
      saved_user AS (
        SELECT id FROM updated_user
        UNION ALL
        SELECT id FROM inserted_user
      ),
      removed_roles AS (
        -- maze jen odskrtnute role; ponechane role si drzi puvod (assigned_by NULL = z Heliosu)
        DELETE FROM travel.user_role ur
        USING travel.role r
        WHERE ur.user_id = (SELECT id FROM saved_user)
          AND r.id = ur.role_id
          AND r.code NOT IN (SELECT jsonb_array_elements_text(:'roles'::jsonb))
        RETURNING ur.user_id
      ),
      added_roles AS (
        INSERT INTO travel.user_role(user_id, role_id, assigned_by)
        SELECT (SELECT id FROM saved_user), r.id, :'actor_user_id'::uuid
        FROM travel.role r
        JOIN jsonb_array_elements_text(:'roles'::jsonb) wanted(code) ON wanted.code = r.code
        ON CONFLICT DO NOTHING
        RETURNING user_id
      ),
      saved_profile AS (
        INSERT INTO travel.employee_profile(
          user_id,
          personal_number,
          display_name,
          email,
          address,
          phone,
          organization_name,
          work_start,
          work_end,
          cost_center_code,
          cost_center_name,
          department_name,
          default_transport_kind,
          default_approver_user_id,
          manager_user_id,
          accountant_user_id,
          is_active
        )
        VALUES (
          (SELECT id FROM saved_user),
          NULLIF(:'personal_number', ''),
          :'display_name',
          NULLIF(:'email', '')::citext,
          NULLIF(:'address', ''),
          NULLIF(:'phone', ''),
          NULLIF(:'organization_name', ''),
          COALESCE(NULLIF(:'work_start', '')::time, '08:00'::time),
          COALESCE(NULLIF(:'work_end', '')::time, '16:30'::time),
          NULLIF(:'cost_center_code', ''),
          NULLIF(:'cost_center_name', ''),
          NULLIF(:'department_name', ''),
          :'default_transport_kind'::travel.transport_kind,
          NULLIF(:'default_approver_user_id', '')::uuid,
          NULLIF(:'manager_user_id', '')::uuid,
          NULLIF(:'accountant_user_id', '')::uuid,
          :'is_active'::boolean
        )
        ON CONFLICT (user_id) DO UPDATE
        SET personal_number = EXCLUDED.personal_number,
            display_name = EXCLUDED.display_name,
            email = EXCLUDED.email,
            address = EXCLUDED.address,
            phone = EXCLUDED.phone,
            organization_name = EXCLUDED.organization_name,
            work_start = EXCLUDED.work_start,
            work_end = EXCLUDED.work_end,
            cost_center_code = EXCLUDED.cost_center_code,
            cost_center_name = EXCLUDED.cost_center_name,
            department_name = EXCLUDED.department_name,
            default_transport_kind = EXCLUDED.default_transport_kind,
            default_approver_user_id = EXCLUDED.default_approver_user_id,
            manager_user_id = EXCLUDED.manager_user_id,
            accountant_user_id = EXCLUDED.accountant_user_id,
            is_active = EXCLUDED.is_active
        RETURNING id
      ),
      saved_password AS (
        INSERT INTO travel.local_auth_identity(user_id, password_hash, password_login_enabled)
        SELECT (SELECT id FROM saved_user), crypt(:'password', gen_salt('bf', 12)), true
        WHERE NULLIF(:'password', '') IS NOT NULL
        ON CONFLICT (user_id) DO UPDATE
        SET password_hash = EXCLUDED.password_hash,
            password_changed_at = now(),
            password_login_enabled = true,
            failed_attempts = 0,
            locked_until = NULL
        RETURNING user_id
      )
      SELECT to_jsonb(t)::text
      FROM (
        -- novy radek z inserted_user neni v tomtez prikazu v tabulce videt, proto cteme z CTE
        SELECT
          s.id::text AS id,
          :'login_name'::text AS login_name,
          NULLIF(:'email', '') AS email,
          :'display_name'::text AS display_name,
          (SELECT id::text FROM saved_profile) AS employee_profile_id,
          (SELECT count(*) FROM removed_roles) AS removed_role_count,
          (SELECT count(*) FROM added_roles) AS added_role_count,
          (SELECT count(*) FROM saved_password) AS password_update_count
        FROM saved_user s
      ) t;
    """
    result = run_psql_json(
        sql,
        {
            "user_id": user_id or "",
            "login_name": login_name,
            "email": email or "",
            "display_name": display_name,
            "is_active": "true" if is_active else "false",
            "roles": json.dumps(roles),
            "actor_user_id": request.current_user["user_id"],
            "personal_number": personal_number,
            "address": payload.get("address") or "",
            "phone": payload.get("phone") or "",
            "organization_name": payload.get("organization_name") or "",
            "work_start": payload.get("work_start") or "",
            "work_end": payload.get("work_end") or "",
            "cost_center_code": payload.get("cost_center_code") or "",
            "cost_center_name": payload.get("cost_center_name") or "",
            "department_name": payload.get("department_name") or "",
            "default_transport_kind": default_transport_kind,
            "default_approver_user_id": payload.get("default_approver_user_id") or "",
            "manager_user_id": payload.get("manager_user_id") or "",
            "accountant_user_id": payload.get("accountant_user_id") or "",
            "password": password,
        },
    )
    if not result or not result.get("id"):
        return jsonify({"error": "user_save_failed"}), 500
    result["vehicle_sync"] = save_user_vehicles(result["id"], vehicles)
    result["approver_sync"] = save_employee_approver_options(
        result["employee_profile_id"],
        approver_options,
        payload.get("default_approver_user_id") or "",
    )
    return jsonify({"user": result})


def route_line_number(value) -> float:
    try:
        return float(number_like(value))
    except (TypeError, ValueError):
        return 0.0


def route_line_has_business_content(line: dict, line_calc: dict) -> bool:
    text_keys = ("from", "to", "company", "purpose")
    if any(str(line.get(key) or "").strip() for key in text_keys):
        return True
    numeric_values = [
        line.get("km"),
        line.get("fare"),
        line.get("lodging"),
        line.get("other"),
        line.get("freeMeals"),
        line_calc.get("hours"),
        line_calc.get("meal"),
        line_calc.get("privateComp"),
        line_calc.get("total"),
    ]
    return any(route_line_number(value) != 0 for value in numeric_values)


def parse_route_datetime(value):
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo:
        # casy jizd jsou mistni bez zony; cas se zonou (napr. ze zadosti) prevedeme na mistni cas serveru (CR)
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed.replace(second=0, microsecond=0)


def validate_trip_dates_against_route_lines(trip: dict, lines: list[dict]) -> tuple[str, dict]:
    header_start = parse_route_datetime((trip or {}).get("startAt"))
    header_end = parse_route_datetime((trip or {}).get("endAt"))
    if header_start is None or header_end is None:
        return "missing_trip_dates", {}
    if header_end < header_start:
        return "trip_dates_invalid_range", {}

    first_start = None
    first_start_text = ""
    last_end = None
    last_end_text = ""
    for index, line in enumerate(lines):
        start_text = str(line.get("startAt") or "").strip()
        end_text = str(line.get("endAt") or "").strip()
        start_at = parse_route_datetime(start_text)
        end_at = parse_route_datetime(end_text)
        if start_at is None or end_at is None:
            return "route_line_invalid_dates", {"line": index + 1}
        if end_at < start_at:
            return "route_line_invalid_range", {"line": index + 1}
        if first_start is None or start_at < first_start:
            first_start = start_at
            first_start_text = start_text
        if last_end is None or end_at > last_end:
            last_end = end_at
            last_end_text = end_text

    if header_start != first_start or header_end != last_end:
        return "trip_dates_mismatch", {
            "expectedStartAt": first_start_text,
            "expectedEndAt": last_end_text,
            "actualStartAt": (trip or {}).get("startAt") or "",
            "actualEndAt": (trip or {}).get("endAt") or "",
        }
    return "", {}


def validate_submit_business_fields(trip: dict, lines: list[dict]) -> tuple[str, dict]:
    trip_purpose = str((trip or {}).get("purpose") or "").strip()
    if not trip_purpose:
        return "missing_trip_purpose", {}

    has_complete_route = False
    for index, line in enumerate(lines):
        from_place = str(line.get("from") or "").strip()
        to_place = str(line.get("to") or "").strip()
        if not from_place or not to_place:
            return "route_line_missing_places", {"line": index + 1}
        line_purpose = str(line.get("purpose") or "").strip()
        if not line_purpose:
            return "route_line_missing_purpose", {"line": index + 1}
        has_complete_route = True

    if not has_complete_route:
        return "missing_route_lines", {}
    return "", {}


def _float_or_zero(value) -> float:
    try:
        return float(str(value).replace(",", ".")) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def validate_decree_fuel_prices(order: dict, trip: dict, lines: list[dict]) -> tuple[str, dict]:
    """Cena PHM v rezimu "dle vyhlasky" musi odpovidat vyhlasce platne ke dni zacatku cesty."""
    uses_private_car = any(
        str(line.get("transport") or "private_car") == "private_car" and _float_or_zero(line.get("km")) > 0
        for line in lines
    )
    if not uses_private_car:
        return "", {}
    rate_date = str((trip or {}).get("startAt") or "")[:10]
    if not rate_date:
        return "", {}
    rate = get_current_rate_set(rate_date) or {}
    decree_prices = rate.get("fuelPrices") or {}
    if not decree_prices:
        return "", {}
    vehicle = order.get("vehicle") or {}
    # doklad o tankovani ze dne jizdy ma prednost pred vyhlaskou (stejne jako ve vypoctu)
    line_dates = {str(line.get("startAt") or "")[:10] for line in lines if line.get("startAt")}
    has_matching_receipt = any(
        att.get("expenseKind") == "fuel"
        and _float_or_zero(att.get("fuelPricePerLiter")) > 0
        and str(att.get("documentDate") or "")[:10] in line_dates
        for att in (order.get("attachments") or [])
        if isinstance(att, dict)
    )
    checks = [
        ("fuelType", "fuelPrice", "fuelPriceMode", "consumption", has_matching_receipt),
        ("secondaryFuelType", "secondaryFuelPrice", "secondaryFuelPriceMode", "secondaryConsumption", False),
    ]
    for type_key, price_key, mode_key, consumption_key, skip in checks:
        fuel_type = str(vehicle.get(type_key) or "")
        if skip or not fuel_type or fuel_type == "none":
            continue
        if str(vehicle.get(mode_key) or "decree") != "decree":
            continue
        if _float_or_zero(vehicle.get(consumption_key)) <= 0:
            continue
        expected = decree_prices.get(fuel_type)
        if expected is None:
            continue
        actual = _float_or_zero(vehicle.get(price_key))
        if abs(actual - float(expected)) > 0.005:
            return "fuel_price_outdated", {
                "fuelType": fuel_type,
                "expected": float(expected),
                "actual": actual,
                "rateDate": rate_date,
                "regulationNo": rate.get("regulationNo") or "",
            }
    return "", {}


def normalize_route_lines_for_submit(order: dict, calc: dict) -> tuple[list[dict], list[dict], str, int | None]:
    raw_lines = order.get("routeLines") if isinstance(order.get("routeLines"), list) else []
    raw_calc_lines = calc.get("lines") if isinstance(calc.get("lines"), list) else []
    lines: list[dict] = []
    calc_lines: list[dict] = []

    for index, raw_line in enumerate(raw_lines):
        if not isinstance(raw_line, dict):
            continue
        line = raw_line
        line_calc = raw_calc_lines[index] if index < len(raw_calc_lines) and isinstance(raw_calc_lines[index], dict) else {}
        start_at = str(line.get("startAt") or "").strip()
        end_at = str(line.get("endAt") or "").strip()
        has_content = route_line_has_business_content(line, line_calc)

        if not has_content and start_at and not end_at:
            continue
        if not has_content and not start_at and not end_at:
            continue
        if not start_at or not end_at:
            return [], [], "route_line_missing_dates", index + 1
        if str(line.get("segmentType") or line.get("segment_type") or "domestic") == "foreign" and not str(line.get("countryCode") or "").strip():
            return [], [], "route_line_missing_foreign_country", index + 1

        lines.append(line)
        calc_lines.append(line_calc)

    if not lines:
        return [], [], "missing_route_lines", None

    return lines, calc_lines, "", None


@app.post("/api/travel-orders/submit")
@require_auth
def submit_travel_order():
    payload = request.get_json(silent=True) or {}
    order = payload.get("order") or {}
    calc = payload.get("calculation") or {}
    accountant_submit = bool(payload.get("accountantSubmit") or False)
    order_no = str(order.get("number") or "").strip()
    if not order_no:
        return jsonify({"error": "missing_order_number"}), 400
    existing_order_id = valid_uuid(order.get("serverId") or order.get("travelOrderId") or "")
    order_no = ensure_unique_order_number(order_no, existing_order_id)
    travel_request_id = valid_uuid(order.get("travelRequestId") or "")
    if not travel_request_id:
        return jsonify({"error": "missing_travel_request"}), 400

    request_check_sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT r.id::text AS id, r.owner_user_id::text
        FROM travel.travel_request r
        WHERE r.id = :'request_id'::uuid
          AND r.status = 'approved'
          -- zadost musi patrit vlastnikovi prikazu (u ucetni editace vlastnikovi existujiciho prikazu)
          AND r.owner_user_id = COALESCE(
            (SELECT o.owner_user_id FROM travel.travel_order o WHERE o.id = NULLIF(:'existing_order_id', '')::uuid),
            :'user_id'::uuid
          )
          -- a nesmi na ni byt navazany jiny prikaz (limit dopravneho patri jedne ceste)
          AND NOT EXISTS (
            SELECT 1 FROM travel.travel_order other
            WHERE other.travel_request_id = r.id
              AND other.id IS DISTINCT FROM NULLIF(:'existing_order_id', '')::uuid
          )
        LIMIT 1
      ) t;
    """
    request_check = run_psql_json(
        request_check_sql,
        {
            "request_id": travel_request_id,
            "existing_order_id": existing_order_id or "",
            "user_id": request.current_user["user_id"],
        },
    )
    if not request_check or not request_check.get("id"):
        return jsonify({"error": "travel_request_not_approved"}), 400

    trip = order.get("trip") or {}
    approval = order.get("approval") or {}
    requested_approver_user_id = valid_uuid(approval.get("approverUserId"))
    if approval.get("approverUserId") and not requested_approver_user_id:
        return jsonify({"error": "invalid_approver"}), 400
    selected_approver_user_id, approver_error = resolve_order_approver(
        request.current_user["user_id"],
        requested_approver_user_id,
    )
    if approver_error:
        return jsonify({"error": approver_error}), 400
    accountant_check = run_psql_json(
        """
        SELECT to_jsonb(t)::text
        FROM (
          SELECT count(*) AS count
          FROM travel.app_user u
          JOIN travel.user_role ur ON ur.user_id = u.id
          JOIN travel.role r ON r.id = ur.role_id
          WHERE r.code = 'accountant'
            AND u.is_active
            AND u.id <> :'owner_user_id'::uuid
        ) t;
        """,
        {"owner_user_id": request.current_user["user_id"]},
    ) or {"count": 0}
    if int(accountant_check.get("count") or 0) == 0:
        return jsonify({"error": "no_accountant_available"}), 400

    lines, calc_lines, route_error, route_error_index = normalize_route_lines_for_submit(order, calc)
    if route_error:
        response = {"error": route_error}
        if route_error_index is not None:
            response["line"] = route_error_index
        return jsonify(response), 400
    trip_dates_error, trip_dates_payload = validate_trip_dates_against_route_lines(trip, lines)
    if trip_dates_error:
        return jsonify({"error": trip_dates_error, **trip_dates_payload}), 400
    business_error, business_payload = validate_submit_business_fields(trip, lines)
    if business_error:
        return jsonify({"error": business_error, **business_payload}), 400
    fuel_error, fuel_payload = validate_decree_fuel_prices(order, trip, lines)
    if fuel_error:
        return jsonify({"error": fuel_error, **fuel_payload}), 400

    order_for_save = {**order, "routeLines": lines}
    sql = """
      WITH selected_approver AS (
        SELECT :'selected_approver_user_id'::uuid AS approver_user_id
      ),
      rate AS (
        -- sada sazeb platna ke dni zacatku cesty (ne pevne CZ-2026)
        SELECT id FROM (
          SELECT rs.id, 0 AS priority, rs.valid_from
          FROM travel.legislation_rate_set rs
          WHERE rs.is_active
            AND rs.valid_from <= COALESCE(NULLIF(:'rate_date', '')::date, CURRENT_DATE)
            AND (rs.valid_to IS NULL OR rs.valid_to >= COALESCE(NULLIF(:'rate_date', '')::date, CURRENT_DATE))
          UNION ALL
          SELECT rs.id, 1 AS priority, rs.valid_from
          FROM travel.legislation_rate_set rs
          WHERE rs.is_active
        ) candidates
        ORDER BY priority, valid_from DESC
        LIMIT 1
      ),
      saved_order AS (
        INSERT INTO travel.travel_order(
          order_no,
          owner_user_id,
          employee_profile_id,
          travel_request_id,
          status,
          purpose,
          destination,
          visited_companies,
          companions,
          planned_start_at,
          planned_end_at,
          report_date,
          expected_expense,
          advance_amount,
          currency_code,
          rate_set_id,
          current_approver_user_id,
          final_approver_user_id,
          submitted_at,
          export_status
        )
        VALUES (
          :'order_no',
          :'owner_user_id'::uuid,
          (SELECT id FROM travel.employee_profile WHERE user_id = :'owner_user_id'::uuid LIMIT 1),
          :'travel_request_id'::uuid,
          'submitted',
          NULLIF(:'purpose', ''),
          NULLIF(:'destination', ''),
          NULLIF(:'visited_companies', ''),
          NULLIF(:'companions', ''),
          NULLIF(:'planned_start_at', '')::timestamptz,
          NULLIF(:'planned_end_at', '')::timestamptz,
          NULLIF(:'report_date', '')::date,
          :'expected_expense'::numeric,
          :'advance_amount'::numeric,
          :'currency_code',
          (SELECT id FROM rate),
          NULL,
          (SELECT approver_user_id FROM selected_approver),
          now(),
          'not_ready'
        )
        ON CONFLICT (order_no) DO UPDATE
        SET status = 'submitted',
            purpose = EXCLUDED.purpose,
            destination = EXCLUDED.destination,
            visited_companies = EXCLUDED.visited_companies,
            companions = EXCLUDED.companions,
            planned_start_at = EXCLUDED.planned_start_at,
            planned_end_at = EXCLUDED.planned_end_at,
            report_date = EXCLUDED.report_date,
            expected_expense = EXCLUDED.expected_expense,
            advance_amount = EXCLUDED.advance_amount,
            currency_code = EXCLUDED.currency_code,
            rate_set_id = EXCLUDED.rate_set_id,
            travel_request_id = EXCLUDED.travel_request_id,
            current_approver_user_id = EXCLUDED.current_approver_user_id,
            final_approver_user_id = EXCLUDED.final_approver_user_id,
            submitted_at = now(),
            approved_at = NULL,
            rejected_at = NULL,
            export_status = 'not_ready'::travel.export_status,
            helios_document_id = NULL,
            helios_export_payload = NULL,
            helios_exported_at = NULL
        RETURNING id, order_no, final_approver_user_id
      ),
      existing_lines AS (
        SELECT count(*) AS existing_count
        FROM travel.travel_route_line
        WHERE travel_order_id = (SELECT id FROM saved_order)
      ),
      inserted_lines AS (
        INSERT INTO travel.travel_route_line(
          travel_order_id,
          sequence_no,
          start_at,
          from_place,
          to_place,
          end_at,
          company_or_place,
          purpose,
          segment_type,
          foreign_country_code,
          foreign_country_name,
          foreign_meal_currency,
          foreign_meal_rate,
          foreign_exchange_rate,
          foreign_exchange_rate_date,
          foreign_meal_amount_czk,
          transport_kind,
          km,
          fare_amount,
          lodging_amount,
          other_amount,
          free_meals,
          free_meal_breakfast,
          free_meal_lunch,
          free_meal_dinner,
          calculated_hours,
          calculated_meal_amount,
          calculated_private_vehicle_amount,
          calculated_total_amount,
          calculation_detail
        )
        SELECT
          (SELECT id FROM saved_order),
          row_number() OVER (),
          NULLIF(line.start_at, '')::timestamptz,
          NULLIF(line.from_place, ''),
          NULLIF(line.to_place, ''),
          NULLIF(line.end_at, '')::timestamptz,
          NULLIF(line.company_or_place, ''),
          NULLIF(line.purpose, ''),
          COALESCE(NULLIF(line.segment_type, '')::travel.route_segment_type, 'domestic'),
          NULLIF(line.foreign_country_code, ''),
          NULLIF(line.foreign_country_name, ''),
          NULLIF(line.foreign_meal_currency, ''),
          COALESCE(line.foreign_meal_rate, 0),
          COALESCE(line.foreign_exchange_rate, 1),
          NULLIF(line.foreign_exchange_rate_date, '')::date,
          COALESCE(line.foreign_meal_amount_czk, 0),
          COALESCE(NULLIF(line.transport_kind, '')::travel.transport_kind, 'private_car'),
          COALESCE(line.km, 0),
          COALESCE(line.fare_amount, 0),
          COALESCE(line.lodging_amount, 0),
          COALESCE(line.other_amount, 0),
          COALESCE(line.free_meal_breakfast, false)::int + COALESCE(line.free_meal_lunch, false)::int + COALESCE(line.free_meal_dinner, false)::int,
          COALESCE(line.free_meal_breakfast, false),
          COALESCE(line.free_meal_lunch, false),
          COALESCE(line.free_meal_dinner, false),
          COALESCE(line.calculated_hours, 0),
          COALESCE(line.calculated_meal_amount, 0),
          COALESCE(line.calculated_private_vehicle_amount, 0),
          COALESCE(line.calculated_total_amount, 0),
          COALESCE(line.calculation_detail, '{}'::jsonb)
        FROM jsonb_to_recordset(:'lines'::jsonb) AS line(
          start_at text,
          from_place text,
          to_place text,
          end_at text,
          company_or_place text,
          purpose text,
          segment_type text,
          foreign_country_code text,
          foreign_country_name text,
          foreign_meal_currency text,
          foreign_meal_rate numeric,
          foreign_exchange_rate numeric,
          foreign_exchange_rate_date text,
          foreign_meal_amount_czk numeric,
          transport_kind text,
          km numeric,
          fare_amount numeric,
          lodging_amount numeric,
          other_amount numeric,
          free_meal_breakfast boolean,
          free_meal_lunch boolean,
          free_meal_dinner boolean,
          calculated_hours numeric,
          calculated_meal_amount numeric,
          calculated_private_vehicle_amount numeric,
          calculated_total_amount numeric,
          calculation_detail jsonb
        )
        ON CONFLICT (travel_order_id, sequence_no) DO UPDATE
        SET start_at = EXCLUDED.start_at,
            from_place = EXCLUDED.from_place,
            to_place = EXCLUDED.to_place,
            end_at = EXCLUDED.end_at,
            company_or_place = EXCLUDED.company_or_place,
            purpose = EXCLUDED.purpose,
            segment_type = EXCLUDED.segment_type,
            foreign_country_code = EXCLUDED.foreign_country_code,
            foreign_country_name = EXCLUDED.foreign_country_name,
            foreign_meal_currency = EXCLUDED.foreign_meal_currency,
            foreign_meal_rate = EXCLUDED.foreign_meal_rate,
            foreign_exchange_rate = EXCLUDED.foreign_exchange_rate,
            foreign_exchange_rate_date = EXCLUDED.foreign_exchange_rate_date,
            foreign_meal_amount_czk = EXCLUDED.foreign_meal_amount_czk,
            transport_kind = EXCLUDED.transport_kind,
            km = EXCLUDED.km,
            fare_amount = EXCLUDED.fare_amount,
            lodging_amount = EXCLUDED.lodging_amount,
            other_amount = EXCLUDED.other_amount,
            free_meals = EXCLUDED.free_meals,
            free_meal_breakfast = EXCLUDED.free_meal_breakfast,
            free_meal_lunch = EXCLUDED.free_meal_lunch,
            free_meal_dinner = EXCLUDED.free_meal_dinner,
            calculated_hours = EXCLUDED.calculated_hours,
            calculated_meal_amount = EXCLUDED.calculated_meal_amount,
            calculated_private_vehicle_amount = EXCLUDED.calculated_private_vehicle_amount,
            calculated_total_amount = EXCLUDED.calculated_total_amount,
            calculation_detail = EXCLUDED.calculation_detail,
            updated_at = now()
      ),
      trimmed_lines AS (
        DELETE FROM travel.travel_route_line
        WHERE travel_order_id = (SELECT id FROM saved_order)
          AND sequence_no > jsonb_array_length(:'lines'::jsonb)
        RETURNING id
      ),
      saved_total AS (
        INSERT INTO travel.travel_order_total(
          travel_order_id,
          total_km,
          total_hours,
          transport_amount,
          meal_amount,
          lodging_amount,
          other_amount,
          gross_amount,
          advance_amount,
          balance_amount,
          balance_rounded,
          calculation_snapshot
        )
        VALUES (
          (SELECT id FROM saved_order),
          :'total_km'::numeric,
          :'total_hours'::numeric,
          :'transport_amount'::numeric,
          :'meal_amount'::numeric,
          :'lodging_amount'::numeric,
          :'other_amount'::numeric,
          :'gross_amount'::numeric,
          :'advance_amount'::numeric,
          :'balance_amount'::numeric,
          :'balance_rounded'::numeric,
          :'calculation_snapshot'::jsonb
        )
        ON CONFLICT (travel_order_id) DO UPDATE
        SET total_km = EXCLUDED.total_km,
            total_hours = EXCLUDED.total_hours,
            transport_amount = EXCLUDED.transport_amount,
            meal_amount = EXCLUDED.meal_amount,
            lodging_amount = EXCLUDED.lodging_amount,
            other_amount = EXCLUDED.other_amount,
            gross_amount = EXCLUDED.gross_amount,
            advance_amount = EXCLUDED.advance_amount,
            balance_amount = EXCLUDED.balance_amount,
            balance_rounded = EXCLUDED.balance_rounded,
            calculation_snapshot = EXCLUDED.calculation_snapshot,
            calculated_at = now()
      ),
      saved_accounting_approvals AS (
        INSERT INTO travel.approval_request(
          travel_order_id, step_no, approver_user_id, status, requested_at, due_at, stage
        )
        -- If accountant submits: create manager approval
        SELECT
          (SELECT id FROM saved_order),
          2,
          (SELECT approver_user_id FROM selected_approver),
          'pending'::travel.approval_status,
          now(),
          now() + interval '2 days',
          'manager'::travel.approval_stage
        WHERE :'accountant_submit'::boolean
        UNION ALL
        -- If normal submit: create accounting approval for all accountants
        SELECT
          (SELECT id FROM saved_order),
          1,
          u.id,
          'pending'::travel.approval_status,
          now(),
          now() + interval '2 days',
          'accounting'::travel.approval_stage
        FROM travel.app_user u
        JOIN travel.user_role ur ON ur.user_id = u.id
        JOIN travel.role r ON r.id = ur.role_id AND r.code = 'accountant'
        WHERE u.is_active
          AND u.id <> :'owner_user_id'::uuid
          AND NOT :'accountant_submit'::boolean
        ON CONFLICT (travel_order_id, step_no, approver_user_id) DO UPDATE
        SET status = 'pending'::travel.approval_status,
            requested_at = now(),
            due_at = now() + interval '2 days',
            decided_at = NULL,
            decision_comment = NULL,
            stage = CASE WHEN :'accountant_submit'::boolean THEN 'manager'::travel.approval_stage ELSE 'accounting'::travel.approval_stage END
        RETURNING id, approver_user_id
      ),
      cancelled_other_approvals AS (
        UPDATE travel.approval_request ar
        SET status = 'cancelled',
            decided_at = now(),
            decision_comment = 'Nahrazeno novym vyberem schvalovatele.'
        WHERE ar.travel_order_id = (SELECT id FROM saved_order)
          AND ar.id NOT IN (SELECT id FROM saved_accounting_approvals)
          AND ar.status = 'pending'
        RETURNING ar.id
      ),
      closed_existing_approval_notifications AS (
        UPDATE travel.notification n
        SET status = 'read',
            read_at = COALESCE(n.read_at, now())
        WHERE n.type_code = 'approval_requested'
          AND n.object_type = 'travel_order'
          AND n.object_id = (SELECT id FROM saved_order)
          AND n.status IN ('queued', 'sent')
          AND n.read_at IS NULL
        RETURNING n.id
      ),
      saved_notifications AS (
        INSERT INTO travel.notification(
          recipient_user_id,
          channel,
          status,
          type_code,
          title,
          message,
          object_type,
          object_id,
          action_url
        )
        SELECT
          sa.approver_user_id,
          'in_app',
          'queued',
          'approval_requested',
          'Nový cestovní příkaz ke kontrole účetní',
          'Cestovní příkaz ' || (SELECT order_no FROM saved_order) || ' čeká na kontrolu účetní.',
          'travel_order',
          (SELECT id FROM saved_order),
          '/approvals'
        FROM saved_accounting_approvals sa
        RETURNING id
      ),
      linked_approvals AS (
        UPDATE travel.approval_request
        SET notification_id = (SELECT id FROM saved_notifications LIMIT 1)
        WHERE id IN (SELECT id FROM saved_accounting_approvals)
        RETURNING id
      )
      SELECT to_jsonb(t)::text
      FROM (
        SELECT
          (SELECT id::text FROM saved_order) AS travel_order_id,
          (SELECT order_no FROM saved_order) AS order_no,
          (SELECT id::text FROM saved_accounting_approvals LIMIT 1) AS approval_request_id,
          (SELECT id::text FROM linked_approvals LIMIT 1) AS linked_approval_request_id,
          (SELECT approver_user_id::text FROM saved_accounting_approvals LIMIT 1) AS approver_user_id,
          (SELECT id::text FROM saved_notifications LIMIT 1) AS notification_id,
          (SELECT count(*) FROM cancelled_other_approvals) AS cancelled_other_approval_count,
          (SELECT count(*) FROM closed_existing_approval_notifications) AS closed_existing_notification_count
      ) t;
    """
    lines_payload = []
    for index, line in enumerate(lines):
        line_calc = calc_lines[index] if index < len(calc_lines) and isinstance(calc_lines[index], dict) else {}
        segment_type = str(line.get("segmentType") or line.get("segment_type") or "domestic")
        if segment_type not in SEGMENT_TYPES:
            segment_type = "domestic"
        lines_payload.append(
            {
                "start_at": line.get("startAt") or "",
                "from_place": line.get("from") or "",
                "to_place": line.get("to") or "",
                "end_at": line.get("endAt") or "",
                "company_or_place": line.get("company") or "",
                "purpose": line.get("purpose") or "",
                "segment_type": segment_type,
                "foreign_country_code": line.get("countryCode") or "",
                "foreign_country_name": line.get("countryName") or "",
                "foreign_meal_currency": normalize_currency_code(line.get("foreignCurrencyCode")) if segment_type == "foreign" else "",
                "foreign_meal_rate": number_like(line.get("foreignMealRate")),
                "foreign_exchange_rate": positive_number_like(line.get("foreignExchangeRate"), 1),
                "foreign_exchange_rate_date": normalize_date_string(line.get("foreignExchangeRateDate")) or "",
                "foreign_meal_amount_czk": number_like(line.get("foreignMealAmountCzk")),
                "transport_kind": line.get("transport") or "private_car",
                "km": number_like(line.get("km")),
                "fare_amount": number_like(line.get("fare")),
                "lodging_amount": number_like(line.get("lodging")),
                "other_amount": number_like(line.get("other")),
                "free_meal_breakfast": bool(line.get("freeMealBreakfast")),
                "free_meal_lunch": bool(line.get("freeMealLunch")),
                "free_meal_dinner": bool(line.get("freeMealDinner")),
                "calculated_hours": number_like(line_calc.get("hours")),
                "calculated_meal_amount": number_like(line_calc.get("meal")),
                "calculated_private_vehicle_amount": number_like(line_calc.get("privateComp")),
                "calculated_total_amount": number_like(line_calc.get("total")),
                "calculation_detail": {
                    "mealBase": number_like(line_calc.get("mealBase")),
                    "mealReduction": number_like(line_calc.get("mealReduction")),
                    "mealCurrency": line_calc.get("mealCurrency") or ("CZK" if segment_type != "foreign" else normalize_currency_code(line.get("foreignCurrencyCode"))),
                    "mealExchangeRate": number_like(line_calc.get("mealExchangeRate") or line.get("foreignExchangeRate") or 1),
                    "mealForeignAmount": number_like(line_calc.get("mealForeignAmount") or 0),
                    "basicKmRate": number_like((order.get("vehicle") or {}).get("basicKmRate")),
                    "privateKmRate": number_like((order.get("vehicle") or {}).get("privateKmRate")),
                },
            }
        )
    snapshot = build_calculation_snapshot(order_for_save, calc)
    try:
        result = run_psql_json(
            sql,
            {
            "owner_user_id": request.current_user["user_id"],
            "travel_request_id": travel_request_id,
            "selected_approver_user_id": selected_approver_user_id,
            "accountant_submit": accountant_submit,
            "order_no": order_no,
            "purpose": trip.get("purpose") or "",
            "destination": trip.get("destination") or "",
            "visited_companies": trip.get("visitedCompanies") or "",
            "companions": trip.get("companions") or "",
            "rate_date": str(trip.get("startAt") or "")[:10],
            "planned_start_at": trip.get("startAt") or "",
            "planned_end_at": trip.get("endAt") or "",
            "report_date": trip.get("reportDate") or "",
            "expected_expense": number_like(trip.get("expectedExpense")),
            "advance_amount": number_like(trip.get("advance")),
            "currency_code": normalize_currency_code(trip.get("currencyCode")),
            "lines": json.dumps(lines_payload),
            "total_km": number_like(calc.get("totalKm")),
            "total_hours": number_like(calc.get("totalHours")),
            "transport_amount": number_like(calc.get("totalTransport")),
            "meal_amount": number_like(calc.get("totalMeals")),
            "lodging_amount": number_like(calc.get("totalLodging")),
            "other_amount": number_like(calc.get("totalOther")),
            "gross_amount": number_like(calc.get("totalGross")),
            "balance_amount": number_like(calc.get("balance")),
            "balance_rounded": number_like(calc.get("balanceRounded")),
            "calculation_snapshot": json.dumps(snapshot),
            }
        )
    except DatabaseError as e:
        import traceback
        traceback.print_exc()
        print(f"Database error: {e}", file=sys.stderr)
        print(f"accountant_submit: {accountant_submit}", file=sys.stderr)
        raise
    if result and result.get("travel_order_id"):
        result["attachment_sync"] = save_order_attachments(
            result["travel_order_id"],
            order_for_save.get("attachments") or [],
            request.current_user["user_id"],
        )
        used_vehicle_id = used_saved_vehicle_id(order_for_save)
        if used_vehicle_id:
            result["vehicle_erp_sync"] = mark_vehicle_for_erp_after_order_use(
                request.current_user["user_id"],
                used_vehicle_id,
                result["travel_order_id"],
            )

        # Send email notification to approvers (accountants or manager)
        approver_emails_sql = """
          SELECT COALESCE(jsonb_agg(to_jsonb(t)), '[]'::jsonb)::text
          FROM (
            SELECT DISTINCT u.email::text AS email, u.display_name, u.email_salutation, ar.stage::text
            FROM travel.approval_request ar
            JOIN travel.app_user u ON u.id = ar.approver_user_id
            WHERE ar.travel_order_id = :'travel_order_id'::uuid
              AND ar.status = 'pending'
              AND u.email IS NOT NULL
          ) t;
        """
        approvers = run_psql_json(
            approver_emails_sql,
            {"travel_order_id": result["travel_order_id"]},
        ) or []

        emails_sent = []
        email_errors = []
        link = (APP_BASE_URL or request.url_root).rstrip("/") + "/approvals"
        for approver in approvers:
            to_email = str(approver.get("email") or "").strip()
            stage = approver.get("stage")
            if to_email:
                if stage == "accounting":
                    subject = f"Cestovní příkaz ke kontrole: {result.get('order_no')}"
                    body = (
                        f"{email_greeting(approver)}\n\n"
                        f"byl vám přiřazen cestovní příkaz {result.get('order_no')} ke kontrole účetní.\n"
                        f"Odkaz: {link}\n"
                    )
                else:  # manager stage
                    subject = f"Cestovní příkaz ke schválení: {result.get('order_no')}"
                    body = (
                        f"{email_greeting(approver)}\n\n"
                        f"byl vám přiřazen cestovní příkaz {result.get('order_no')} ke schválení.\n"
                        f"Odkaz: {link}\n"
                    )
                sent, err = send_app_email(to_email, subject, body)
                if sent:
                    emails_sent.append(to_email)
                elif err:
                    email_errors.append({"email": to_email, "error": err})

        result["emailsSent"] = emails_sent
        if email_errors and EMAIL_DEV_MODE:
            result["emailErrors"] = email_errors

    return jsonify({"submission": result})


@app.post("/api/travel-orders/save-draft")
@require_auth
def save_travel_order_draft():
    payload = request.get_json(silent=True) or {}
    order = payload.get("order") or {}
    calc = payload.get("calculation") or {}
    user_id = request.current_user["user_id"]

    existing_order_id = valid_uuid(order.get("serverId") or order.get("travelOrderId") or "")
    order_no = ensure_unique_order_number(str(order.get("number") or "").strip(), existing_order_id)
    # koncept smi prepsat jen koncept (opozdene automaticke ulozeni po odeslani / z jineho zarizeni)
    not_draft = run_psql_json(
        "SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text FROM (SELECT status::text AS status FROM travel.travel_order WHERE order_no = :'order_no' AND status <> 'draft' LIMIT 1) t;",
        {"order_no": order_no},
    ) or {}
    if not_draft.get("status"):
        return jsonify({"error": "order_not_draft", "status": not_draft["status"]}), 409
    trip = order.get("trip") or {}
    snapshot = build_calculation_snapshot(order, calc)
    travel_request_id = valid_uuid(order.get("travelRequestId") or "")

    # Validate travel_request_id if provided (for duplicates from approved requests)
    if travel_request_id:
        request_check_sql = """
          SELECT jsonb_build_object('is_valid',
            EXISTS(
              SELECT 1
              FROM travel.travel_request r
              LEFT JOIN travel.travel_order o ON o.travel_request_id = r.id AND o.id != COALESCE(:'existing_order_id'::uuid, '00000000-0000-0000-0000-000000000000'::uuid)
              WHERE r.id = :'request_id'::uuid
                AND r.owner_user_id = :'user_id'::uuid
                AND r.status = 'approved'
                AND o.id IS NULL
            )
          )::text;
        """
        request_check = run_psql_json(
            request_check_sql,
            {
                "request_id": travel_request_id,
                "user_id": user_id,
                "existing_order_id": existing_order_id or "00000000-0000-0000-0000-000000000000",
            },
        )
        if not request_check.get("is_valid"):
            return jsonify({"error": "invalid_travel_request"}), 400

    # Process route lines for draft (similar to submit but without validation)
    raw_lines = order.get("routeLines") if isinstance(order.get("routeLines"), list) else []
    raw_calc_lines = calc.get("lines") if isinstance(calc.get("lines"), list) else []
    lines_payload = []
    for index, line in enumerate(raw_lines):
        if not isinstance(line, dict):
            continue
        line_calc = raw_calc_lines[index] if index < len(raw_calc_lines) and isinstance(raw_calc_lines[index], dict) else {}
        segment_type = str(line.get("segmentType") or line.get("segment_type") or "domestic")
        if segment_type not in ("domestic", "foreign", "foreign_with_per_diem"):
            segment_type = "domestic"
        lines_payload.append(
            {
                "start_at": line.get("startAt") or "",
                "from_place": line.get("from") or "",
                "to_place": line.get("to") or "",
                "end_at": line.get("endAt") or "",
                "company_or_place": line.get("company") or "",
                "purpose": line.get("purpose") or "",
                "segment_type": segment_type,
                "foreign_country_code": line.get("countryCode") or "",
                "foreign_country_name": line.get("countryName") or "",
                "foreign_meal_currency": normalize_currency_code(line.get("foreignCurrencyCode")) if segment_type in ("foreign", "foreign_with_per_diem") else "",
                "foreign_meal_rate": number_like(line.get("foreignMealRate")),
                "foreign_exchange_rate": positive_number_like(line.get("foreignExchangeRate"), 1),
                "foreign_exchange_rate_date": normalize_date_string(line.get("foreignExchangeRateDate")) or "",
                "foreign_meal_amount_czk": number_like(line.get("foreignMealAmountCzk")),
                "transport_kind": line.get("transport") or "private_car",
                "km": number_like(line.get("km")),
                "fare_amount": number_like(line.get("fare")),
                "lodging_amount": number_like(line.get("lodging")),
                "other_amount": number_like(line.get("other")),
                "free_meal_breakfast": bool(line.get("freeMealBreakfast")),
                "free_meal_lunch": bool(line.get("freeMealLunch")),
                "free_meal_dinner": bool(line.get("freeMealDinner")),
                "calculated_hours": number_like(line_calc.get("hours")),
                "calculated_meal_amount": number_like(line_calc.get("meal")),
                "calculated_private_vehicle_amount": number_like(line_calc.get("privateComp")),
                "calculated_total_amount": number_like(line_calc.get("total")),
                "calculation_detail": {
                    "mealBase": number_like(line_calc.get("mealBase")),
                    "mealReduction": number_like(line_calc.get("mealReduction")),
                    "mealCurrency": line_calc.get("mealCurrency") or ("CZK" if segment_type not in ("foreign", "foreign_with_per_diem") else normalize_currency_code(line.get("foreignCurrencyCode"))),
                    "mealExchangeRate": number_like(line_calc.get("mealExchangeRate") or line.get("foreignExchangeRate") or 1),
                    "mealForeignAmount": number_like(line_calc.get("mealForeignAmount") or 0),
                    "basicKmRate": number_like((order.get("vehicle") or {}).get("basicKmRate")),
                    "privateKmRate": number_like((order.get("vehicle") or {}).get("privateKmRate")),
                },
            }
        )

    sql = """
      WITH saved_order AS (
        INSERT INTO travel.travel_order(
          id,
          order_no,
          owner_user_id,
          employee_profile_id,
          travel_request_id,
          status,
          purpose,
          destination,
          visited_companies,
          companions,
          planned_start_at,
          planned_end_at,
          report_date,
          expected_expense,
          advance_amount,
          currency_code,
          export_status
        )
        VALUES (
          COALESCE(NULLIF(:'existing_order_id', '')::uuid, gen_random_uuid()),
          :'order_no',
          :'owner_user_id'::uuid,
          (SELECT id FROM travel.employee_profile WHERE user_id = :'owner_user_id'::uuid LIMIT 1),
          NULLIF(:'travel_request_id', '')::uuid,
          'draft',
          NULLIF(:'purpose', ''),
          NULLIF(:'destination', ''),
          NULLIF(:'visited_companies', ''),
          NULLIF(:'companions', ''),
          NULLIF(:'planned_start_at', '')::timestamptz,
          NULLIF(:'planned_end_at', '')::timestamptz,
          NULLIF(:'report_date', '')::date,
          :'expected_expense'::numeric,
          :'advance_amount'::numeric,
          :'currency_code',
          'not_ready'
        )
        ON CONFLICT (order_no) DO UPDATE
        SET owner_user_id = EXCLUDED.owner_user_id,
            employee_profile_id = EXCLUDED.employee_profile_id,
            travel_request_id = EXCLUDED.travel_request_id,
            status = 'draft',
            purpose = EXCLUDED.purpose,
            destination = EXCLUDED.destination,
            visited_companies = EXCLUDED.visited_companies,
            companions = EXCLUDED.companions,
            planned_start_at = EXCLUDED.planned_start_at,
            planned_end_at = EXCLUDED.planned_end_at,
            report_date = EXCLUDED.report_date,
            expected_expense = EXCLUDED.expected_expense,
            advance_amount = EXCLUDED.advance_amount,
            currency_code = EXCLUDED.currency_code,
            export_status = 'not_ready'::travel.export_status,
            submitted_at = NULL,
            approved_at = NULL,
            rejected_at = NULL,
            current_approver_user_id = NULL,
            helios_document_id = NULL,
            helios_export_payload = NULL,
            helios_exported_at = NULL,
            updated_at = now()
        WHERE travel.travel_order.owner_user_id = :'owner_user_id'::uuid
          -- koncept smi prepsat jen koncept: opozdene automaticke ulozeni nesmi vratit odeslany/schvaleny prikaz
          AND travel.travel_order.status = 'draft'
        RETURNING id, order_no, updated_at
      ),
      saved_total AS (
        INSERT INTO travel.travel_order_total(
          travel_order_id,
          total_km,
          total_hours,
          transport_amount,
          meal_amount,
          lodging_amount,
          other_amount,
          gross_amount,
          advance_amount,
          balance_amount,
          balance_rounded,
          calculation_snapshot
        )
        VALUES (
          (SELECT id FROM saved_order),
          :'total_km'::numeric,
          :'total_hours'::numeric,
          :'transport_amount'::numeric,
          :'meal_amount'::numeric,
          :'lodging_amount'::numeric,
          :'other_amount'::numeric,
          :'gross_amount'::numeric,
          :'advance_amount'::numeric,
          :'balance_amount'::numeric,
          :'balance_rounded'::numeric,
          :'calculation_snapshot'::jsonb
        )
        ON CONFLICT (travel_order_id) DO UPDATE
        SET total_km = EXCLUDED.total_km,
            total_hours = EXCLUDED.total_hours,
            transport_amount = EXCLUDED.transport_amount,
            meal_amount = EXCLUDED.meal_amount,
            lodging_amount = EXCLUDED.lodging_amount,
            other_amount = EXCLUDED.other_amount,
            gross_amount = EXCLUDED.gross_amount,
            advance_amount = EXCLUDED.advance_amount,
            balance_amount = EXCLUDED.balance_amount,
            balance_rounded = EXCLUDED.balance_rounded,
            calculation_snapshot = EXCLUDED.calculation_snapshot,
            calculated_at = now()
      ),
      inserted_lines AS (
        INSERT INTO travel.travel_route_line(
          travel_order_id,
          sequence_no,
          start_at,
          from_place,
          to_place,
          end_at,
          company_or_place,
          purpose,
          segment_type,
          foreign_country_code,
          foreign_country_name,
          foreign_meal_currency,
          foreign_meal_rate,
          foreign_exchange_rate,
          foreign_exchange_rate_date,
          foreign_meal_amount_czk,
          transport_kind,
          km,
          fare_amount,
          lodging_amount,
          other_amount,
          free_meals,
          free_meal_breakfast,
          free_meal_lunch,
          free_meal_dinner,
          calculated_hours,
          calculated_meal_amount,
          calculated_private_vehicle_amount,
          calculated_total_amount,
          calculation_detail
        )
        SELECT
          (SELECT id FROM saved_order),
          row_number() OVER (),
          NULLIF(line.start_at, '')::timestamptz,
          NULLIF(line.from_place, ''),
          NULLIF(line.to_place, ''),
          NULLIF(line.end_at, '')::timestamptz,
          NULLIF(line.company_or_place, ''),
          NULLIF(line.purpose, ''),
          COALESCE(NULLIF(line.segment_type, '')::travel.route_segment_type, 'domestic'),
          NULLIF(line.foreign_country_code, ''),
          NULLIF(line.foreign_country_name, ''),
          NULLIF(line.foreign_meal_currency, ''),
          COALESCE(line.foreign_meal_rate, 0),
          COALESCE(line.foreign_exchange_rate, 1),
          NULLIF(line.foreign_exchange_rate_date, '')::date,
          COALESCE(line.foreign_meal_amount_czk, 0),
          COALESCE(NULLIF(line.transport_kind, '')::travel.transport_kind, 'private_car'),
          COALESCE(line.km, 0),
          COALESCE(line.fare_amount, 0),
          COALESCE(line.lodging_amount, 0),
          COALESCE(line.other_amount, 0),
          COALESCE(line.free_meal_breakfast, false)::int + COALESCE(line.free_meal_lunch, false)::int + COALESCE(line.free_meal_dinner, false)::int,
          COALESCE(line.free_meal_breakfast, false),
          COALESCE(line.free_meal_lunch, false),
          COALESCE(line.free_meal_dinner, false),
          COALESCE(line.calculated_hours, 0),
          COALESCE(line.calculated_meal_amount, 0),
          COALESCE(line.calculated_private_vehicle_amount, 0),
          COALESCE(line.calculated_total_amount, 0),
          COALESCE(line.calculation_detail, '{}'::jsonb)
        FROM jsonb_to_recordset(:'lines'::jsonb) AS line(
          start_at text,
          from_place text,
          to_place text,
          end_at text,
          company_or_place text,
          purpose text,
          segment_type text,
          foreign_country_code text,
          foreign_country_name text,
          foreign_meal_currency text,
          foreign_meal_rate numeric,
          foreign_exchange_rate numeric,
          foreign_exchange_rate_date text,
          foreign_meal_amount_czk numeric,
          transport_kind text,
          km numeric,
          fare_amount numeric,
          lodging_amount numeric,
          other_amount numeric,
          free_meal_breakfast boolean,
          free_meal_lunch boolean,
          free_meal_dinner boolean,
          calculated_hours numeric,
          calculated_meal_amount numeric,
          calculated_private_vehicle_amount numeric,
          calculated_total_amount numeric,
          calculation_detail jsonb
        )
        ON CONFLICT (travel_order_id, sequence_no) DO UPDATE
        SET start_at = EXCLUDED.start_at,
            from_place = EXCLUDED.from_place,
            to_place = EXCLUDED.to_place,
            end_at = EXCLUDED.end_at,
            company_or_place = EXCLUDED.company_or_place,
            purpose = EXCLUDED.purpose,
            segment_type = EXCLUDED.segment_type,
            foreign_country_code = EXCLUDED.foreign_country_code,
            foreign_country_name = EXCLUDED.foreign_country_name,
            foreign_meal_currency = EXCLUDED.foreign_meal_currency,
            foreign_meal_rate = EXCLUDED.foreign_meal_rate,
            foreign_exchange_rate = EXCLUDED.foreign_exchange_rate,
            foreign_exchange_rate_date = EXCLUDED.foreign_exchange_rate_date,
            foreign_meal_amount_czk = EXCLUDED.foreign_meal_amount_czk,
            transport_kind = EXCLUDED.transport_kind,
            km = EXCLUDED.km,
            fare_amount = EXCLUDED.fare_amount,
            lodging_amount = EXCLUDED.lodging_amount,
            other_amount = EXCLUDED.other_amount,
            free_meals = EXCLUDED.free_meals,
            free_meal_breakfast = EXCLUDED.free_meal_breakfast,
            free_meal_lunch = EXCLUDED.free_meal_lunch,
            free_meal_dinner = EXCLUDED.free_meal_dinner,
            calculated_hours = EXCLUDED.calculated_hours,
            calculated_meal_amount = EXCLUDED.calculated_meal_amount,
            calculated_private_vehicle_amount = EXCLUDED.calculated_private_vehicle_amount,
            calculated_total_amount = EXCLUDED.calculated_total_amount,
            calculation_detail = EXCLUDED.calculation_detail,
            updated_at = now()
        RETURNING id
      ),
      trimmed_lines AS (
        DELETE FROM travel.travel_route_line
        WHERE travel_order_id = (SELECT id FROM saved_order)
          AND sequence_no > jsonb_array_length(:'lines'::jsonb)
        RETURNING id
      )
      SELECT to_jsonb(t)::text
      FROM (
        SELECT id::text AS travel_order_id, order_no, updated_at
        FROM saved_order
      ) t;
    """
    saved = run_psql_json(
        sql,
        {
            "existing_order_id": existing_order_id or "",
            "order_no": order_no,
            "owner_user_id": user_id,
            "travel_request_id": travel_request_id or "",
            "purpose": trip.get("purpose") or "",
            "destination": trip.get("destination") or "",
            "visited_companies": trip.get("visitedCompanies") or "",
            "companions": trip.get("companions") or "",
            "planned_start_at": trip.get("startAt") or "",
            "planned_end_at": trip.get("endAt") or "",
            "report_date": trip.get("reportDate") or "",
            "expected_expense": number_like(trip.get("expectedExpense")),
            "advance_amount": number_like(trip.get("advance")),
            "currency_code": normalize_currency_code(trip.get("currencyCode")),
            "lines": json.dumps(lines_payload),
            "total_km": number_like(calc.get("totalKm")),
            "total_hours": number_like(calc.get("totalHours")),
            "transport_amount": number_like(calc.get("totalTransport")),
            "meal_amount": number_like(calc.get("totalMeals")),
            "lodging_amount": number_like(calc.get("totalLodging")),
            "other_amount": number_like(calc.get("totalOther")),
            "gross_amount": number_like(calc.get("totalGross")),
            "balance_amount": number_like(calc.get("balance")),
            "balance_rounded": number_like(calc.get("balanceRounded")),
            "calculation_snapshot": json.dumps(snapshot),
        },
    )
    if not saved:
        print("❌ SAVE DRAFT FAILED: saved is None or False", flush=True)
        return jsonify({"error": "save_draft_failed", "debug": "saved_is_none_or_false"}), 400

    # Save attachments to travel_attachment table
    if saved and saved.get("travel_order_id"):
        try:
            print(f"💾 Saving attachments for order {saved['travel_order_id']}", flush=True)
            print(f"📎 Attachments count: {len(order.get('attachments') or [])}", flush=True)
            result = save_order_attachments(
                saved["travel_order_id"],
                order.get("attachments") or [],
                user_id,
            )
            print(f"✅ Attachments saved: {result}", flush=True)
        except Exception as e:
            print(f"❌ ERROR saving attachments: {e}", flush=True)
            import traceback
            traceback.print_exc()
            return jsonify({"error": "attachment_save_failed", "debug": str(e)}), 400

    return jsonify({"saved": saved})


@app.get("/api/travel-orders/my/drafts")
@require_auth
def get_my_draft_orders():
    """Load full draft order data including all details from calculation_snapshot"""
    user_id = request.current_user["user_id"]

    sql = """
      SELECT COALESCE(json_agg(t ORDER BY t.updated_at DESC), '[]'::json)::text
      FROM (
        SELECT
          o.id::text AS travel_order_id,
          o.order_no,
          o.status::text AS status,
          o.created_at,
          o.updated_at,
          tot.calculation_snapshot,
          COALESCE((
            SELECT jsonb_agg(
              jsonb_build_object(
                'id', attachment.client_attachment_id,
                'documentKind', attachment.document_kind,
                'expenseKind', attachment.expense_kind,
                'description', attachment.description,
                'documentDate', attachment.document_date,
                'amount', attachment.amount,
                'currencyCode', attachment.currency_code,
                'exchangeRate', attachment.exchange_rate,
                'amountCzk', COALESCE(
                  attachment.amount_czk,
                  attachment.amount * CASE
                    WHEN COALESCE(attachment.currency_code, 'CZK') = 'CZK' THEN 1
                    ELSE COALESCE(attachment.exchange_rate, 1)
                  END
                ),
                'fileName', attachment.file_name,
                'heliosExpenseCodeId', attachment.helios_expense_code_id,
                'heliosExpenseCodeLabel', attachment.helios_expense_code_label,
                'fuelPricePerLiter', attachment.fuel_price_per_liter,
                'contentType', attachment.content_type,
                'byteSize', attachment.byte_size,
                'uploadedAt', attachment.uploaded_at
              )
              ORDER BY attachment.uploaded_at
            )
            FROM travel.travel_attachment attachment
            WHERE attachment.travel_order_id = o.id
          ), '[]'::jsonb) AS attachments_from_db
        FROM travel.travel_order o
        LEFT JOIN travel.travel_order_total tot ON tot.travel_order_id = o.id
        WHERE o.owner_user_id = :'user_id'::uuid
          AND o.status = 'draft'
        ORDER BY o.updated_at DESC
      ) t;
    """

    result = run_psql_json(sql, {"user_id": user_id})
    drafts = result if isinstance(result, list) else []

    # Transform the data to match frontend expectations
    orders = []
    for draft in drafts:
        snapshot = draft.get("calculation_snapshot") or {}
        order_data = snapshot.get("order") or {}
        calc_data = snapshot.get("calculation") or {}

        # Use attachments from database instead of snapshot (which may be outdated)
        attachments_from_db = draft.get("attachments_from_db") or []

        # Build the order object that the frontend expects
        order = {
            "id": "",  # Frontend will generate a new client-side ID
            "serverId": draft.get("travel_order_id") or "",
            "number": draft.get("order_no") or "",
            "status": draft.get("status") or "draft",
            "createdAt": draft.get("created_at") or "",
            "updatedAt": draft.get("updated_at") or "",
            "employee": order_data.get("employee") or {},
            "trip": order_data.get("trip") or {},
            "approval": order_data.get("approval") or {},
            "vehicle": order_data.get("vehicle") or {},
            "routeLines": order_data.get("routeLines") or [],
            "attachments": attachments_from_db,  # Use fresh data from DB, not snapshot
            "history": [{"at": draft.get("created_at") or "", "status": "draft", "note": "Založeno"}],
        }
        orders.append({"order": order, "calculation": calc_data})

    return jsonify({"drafts": orders})


@app.delete("/api/travel-orders/<travel_order_id>")
@require_auth
def delete_travel_order_draft(travel_order_id):
    """Delete a draft travel order (only drafts can be deleted by owner)"""
    order_id = valid_uuid(travel_order_id)
    if not order_id:
        return jsonify({"error": "invalid_travel_order_id"}), 400

    user_id = request.current_user["user_id"]

    sql = """
      WITH target AS (
        SELECT id, order_no, status::text
        FROM travel.travel_order
        WHERE id = :'order_id'::uuid
          AND owner_user_id = :'user_id'::uuid
        FOR UPDATE
      ),
      deleted AS (
        DELETE FROM travel.travel_order
        WHERE id = (SELECT id FROM target)
          AND (SELECT status FROM target) = 'draft'
        RETURNING id, order_no
      )
      SELECT to_jsonb(t)::text
      FROM (
        SELECT
          COALESCE((SELECT id::text FROM deleted), '') as deleted_id,
          COALESCE((SELECT order_no FROM deleted), '') as deleted_order_no,
          (SELECT status FROM target) as original_status,
          CASE
            WHEN (SELECT id FROM deleted) IS NOT NULL THEN 'deleted'
            WHEN (SELECT id FROM target) IS NULL THEN 'not_found'
            WHEN (SELECT status FROM target) <> 'draft' THEN 'not_draft'
            ELSE 'unknown_error'
          END as result
      ) t;
    """

    result = run_psql_json(sql, {"order_id": order_id, "user_id": user_id})

    if not result:
        return jsonify({"error": "delete_failed"}), 500

    if result.get("result") == "deleted":
        return jsonify({"deleted": True, "order_no": result.get("deleted_order_no")}), 200
    elif result.get("result") == "not_found":
        return jsonify({"error": "order_not_found"}), 404
    elif result.get("result") == "not_draft":
        return jsonify({"error": "cannot_delete_non_draft", "status": result.get("original_status")}), 400
    else:
        return jsonify({"error": "delete_failed"}), 500


@app.post("/api/travel-orders/<travel_order_id>/return-to-draft")
@require_auth
def return_travel_order_to_draft(travel_order_id):
    order_id = valid_uuid(travel_order_id)
    if not order_id:
        return jsonify({"error": "invalid_travel_order"}), 400

    sql = """
      WITH target AS (
        SELECT
          id,
          order_no,
          owner_user_id,
          status::text AS status,
          export_status::text AS export_status,
          helios_document_id
        FROM travel.travel_order
        WHERE id = :'travel_order_id'::uuid
          AND owner_user_id = :'user_id'::uuid
        FOR UPDATE
      ),
      updated AS (
        UPDATE travel.travel_order o
        SET status = 'draft'::travel.order_status,
            export_status = 'not_ready'::travel.export_status,
            submitted_at = NULL,
            approved_at = NULL,
            rejected_at = NULL,
            current_approver_user_id = NULL,
            helios_document_id = NULL,
            helios_export_payload = NULL,
            helios_exported_at = NULL,
            updated_at = now()
        WHERE o.id = (SELECT id FROM target)
          AND (SELECT status FROM target) IN ('approved', 'preapproved', 'submitted', 'rejected')
          AND COALESCE((SELECT export_status FROM target), '') <> 'exported'
          AND (SELECT helios_document_id FROM target) IS NULL
        RETURNING o.id, o.order_no, o.status::text AS status, o.export_status::text AS export_status, o.updated_at
      ),
      closed_approvals AS (
        UPDATE travel.approval_request ar
        SET status = CASE
              WHEN ar.status = 'pending' THEN 'cancelled'::travel.approval_status
              ELSE ar.status
            END,
            decided_at = COALESCE(ar.decided_at, now()),
            decision_comment = COALESCE(ar.decision_comment, 'Vráceno vlastníkem do úprav.')
        WHERE ar.travel_order_id = (SELECT id FROM updated)
          AND ar.status = 'pending'
        RETURNING ar.id
      ),
      closed_notifications AS (
        UPDATE travel.notification n
        SET status = 'read'::travel.notification_status,
            read_at = COALESCE(n.read_at, now())
        WHERE n.object_type = 'travel_order'
          AND n.object_id = (SELECT id FROM updated)
          AND n.type_code = 'approval_requested'
          AND n.status IN ('queued', 'sent')
          AND n.read_at IS NULL
        RETURNING n.id
      )
      SELECT jsonb_build_object(
        'found', EXISTS (SELECT 1 FROM target),
        'updated', EXISTS (SELECT 1 FROM updated),
        'invalidStatus', EXISTS (
          SELECT 1 FROM target
          WHERE status NOT IN ('approved', 'preapproved', 'submitted', 'rejected')
        ),
        'imported', EXISTS (
          SELECT 1 FROM target
          WHERE export_status = 'exported'
             OR helios_document_id IS NOT NULL
        ),
        'travelOrderId', COALESCE((SELECT id::text FROM updated), (SELECT id::text FROM target)),
        'orderNo', COALESCE((SELECT order_no FROM updated), (SELECT order_no FROM target)),
        'status', COALESCE((SELECT status FROM updated), (SELECT status FROM target)),
        'exportStatus', COALESCE((SELECT export_status FROM updated), (SELECT export_status FROM target)),
        'heliosDocumentId', COALESCE((SELECT helios_document_id FROM target), ''),
        'updatedAt', (SELECT updated_at FROM updated),
        'closedApprovalCount', (SELECT count(*) FROM closed_approvals),
        'closedNotificationCount', (SELECT count(*) FROM closed_notifications)
      )::text;
    """
    result = run_psql_json(
        sql,
        {
            "travel_order_id": order_id,
            "user_id": request.current_user["user_id"],
        },
    )
    if not result.get("found"):
        return jsonify({"error": "travel_order_not_found"}), 404
    if not result.get("updated"):
        if result.get("imported"):
            error = "travel_order_imported"
        elif result.get("invalidStatus"):
            error = "travel_order_not_returnable"
        else:
            error = "travel_order_not_updated"
        return jsonify({"error": error, **result}), 409
    try:
        result["helios_staging_sync"] = sync_helios_import_staging(
            f"return-to-draft:{result.get('travelOrderId') or order_id}"
        )
    except Exception as exc:
        result["helios_staging_sync"] = {
            "ok": False,
            "error": str(exc),
        }
    return jsonify({"order": result})


def used_saved_vehicle_id(order: dict) -> str:
    vehicle = order.get("vehicle") if isinstance(order.get("vehicle"), dict) else {}
    vehicle_id = valid_uuid(vehicle.get("id"))
    if not vehicle_id:
        return ""

    route_lines = order.get("routeLines") if isinstance(order.get("routeLines"), list) else []
    for line in route_lines:
        if not isinstance(line, dict):
            continue
        transport = str(line.get("transport") or "private_car")
        if transport in {"private_car", "company_car"}:
            return vehicle_id
    return ""


def mark_vehicle_for_erp_after_order_use(user_id: str, vehicle_id: str, travel_order_id: str) -> dict:
    sql = """
      WITH selected AS (
        SELECT
          id,
          helios_id,
          source_system,
          helios_export_status
        FROM travel.vehicle
        WHERE id = :'vehicle_id'::uuid
          AND owner_user_id = :'user_id'::uuid
          AND is_active
        LIMIT 1
      ),
      queued AS (
        UPDATE travel.vehicle vehicle
        SET helios_export_status = 'queued'::travel.export_status,
            helios_export_requested_at = now(),
            helios_export_failed_at = NULL,
            helios_export_error = NULL,
            helios_export_travel_order_id = :'travel_order_id'::uuid,
            updated_at = now()
        WHERE vehicle.id = (SELECT id FROM selected)
          AND (SELECT helios_id FROM selected) IS NULL
          AND (SELECT helios_export_status FROM selected) <> 'queued'::travel.export_status
        RETURNING vehicle.id
      )
      SELECT jsonb_build_object(
        'vehicle_id', (SELECT id::text FROM selected),
        'action', CASE
          WHEN NOT EXISTS (SELECT 1 FROM selected) THEN 'not_found'
          WHEN (SELECT helios_id FROM selected) IS NOT NULL THEN 'already_in_erp'
          WHEN EXISTS (SELECT 1 FROM queued) THEN 'queued'
          WHEN (SELECT helios_export_status FROM selected) = 'queued'::travel.export_status THEN 'already_queued'
          ELSE 'unchanged'
        END,
        'helios_id', COALESCE((SELECT helios_id FROM selected), ''),
        'source_system', COALESCE((SELECT source_system::text FROM selected), 'local'),
        'helios_export_status', COALESCE(
          (SELECT 'queued' FROM queued LIMIT 1),
          (SELECT helios_export_status::text FROM selected),
          'not_ready'
        )
      )::text;
    """
    return run_psql_json(
        sql,
        {
            "user_id": user_id,
            "vehicle_id": vehicle_id,
            "travel_order_id": travel_order_id,
        },
    ) or {"action": "not_found"}


@app.post("/api/approval-requests/<approval_request_id>/decision")
@require_auth
def approval_decision(approval_request_id):
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action") or "").strip()
    comment = str(payload.get("comment") or "").strip()
    if action not in {"approved", "returned", "rejected"}:
        return jsonify({"error": "invalid_action"}), 400

    selected = run_psql_json(
        """
        SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
        FROM (
          SELECT
            ar.id::text AS id,
            ar.travel_order_id::text AS travel_order_id,
            ar.stage::text AS stage,
            ar.status::text AS status,
            o.order_no,
            o.owner_user_id::text AS owner_user_id,
            o.final_approver_user_id::text AS final_approver_user_id
          FROM travel.approval_request ar
          JOIN travel.travel_order o ON o.id = ar.travel_order_id
          WHERE ar.id = :'approval_request_id'::uuid
            AND ar.status = 'pending'
            AND (
              ar.approver_user_id = :'approver_user_id'::uuid
              OR :'is_admin'::boolean
            )
          LIMIT 1
        ) t;
        """,
        {
            "approval_request_id": approval_request_id,
            "approver_user_id": request.current_user["user_id"],
            "is_admin": "true" if has_role(request.current_user, "admin") else "false",
        },
    ) or {}
    if not selected.get("id"):
        return jsonify({"error": "approval_not_found"}), 404

    stage = str(selected.get("stage") or "manager")
    travel_order_id = str(selected.get("travel_order_id") or "")
    owner_user_id = str(selected.get("owner_user_id") or "")
    order_no = str(selected.get("order_no") or "")

    # Kroky: kontrola ucetni -> predschvaleni vedoucim -> definitivni schvaleni (teprve pak Helios).
    allowed_actions = {
        "accounting": {"approved", "returned"},
        "manager": {"approved", "returned", "rejected"},
        "final": {"approved", "returned", "rejected"},
    }
    if action not in allowed_actions.get(stage, set()):
        return jsonify({"error": f"invalid_action_for_{stage}"}), 400
    if action == "returned" and not comment:
        return jsonify({"error": "missing_return_comment"}), 400
    if action == "rejected" and not comment:
        return jsonify({"error": "missing_rejection_reason"}), 400

    if action == "returned":
        return approval_return_to_owner(approval_request_id, stage, comment, owner_user_id, order_no)

    if stage == "manager" and action == "approved":
        return approval_preapprove(approval_request_id, comment, owner_user_id, order_no)

    if stage == "accounting":
        if action == "approved":
            manager_user_id = str(selected.get("final_approver_user_id") or "").strip()
            if not valid_uuid(manager_user_id):
                return jsonify({"error": "missing_final_approver"}), 400
            result = run_psql_json(
                """
                WITH decided AS (
                  UPDATE travel.approval_request
                  SET status = 'approved',
                      decided_at = now(),
                      decision_comment = NULLIF(:'comment', '')
                  WHERE id = :'approval_request_id'::uuid
                  RETURNING travel_order_id
                ),
                cancelled_other_accountants AS (
                  UPDATE travel.approval_request ar
                  SET status = 'cancelled',
                      decided_at = COALESCE(ar.decided_at, now()),
                      decision_comment = COALESCE(ar.decision_comment, 'Schváleno jinou účetní.')
                  WHERE ar.travel_order_id = (SELECT travel_order_id FROM decided)
                    AND ar.stage = 'accounting'
                    AND ar.status = 'pending'
                    AND ar.id <> :'approval_request_id'::uuid
                  RETURNING id
                ),
                manager_approval AS (
                  INSERT INTO travel.approval_request(
                    travel_order_id, step_no, approver_user_id, status, requested_at, due_at, stage
                  )
                  VALUES (
                    (SELECT travel_order_id FROM decided),
                    2,
                    :'manager_user_id'::uuid,
                    'pending',
                    now(),
                    now() + interval '2 days',
                    'manager'
                  )
                  ON CONFLICT (travel_order_id, step_no, approver_user_id) DO UPDATE
                  SET status = 'pending',
                      requested_at = now(),
                      due_at = now() + interval '2 days',
                      decided_at = NULL,
                      decision_comment = NULL,
                      stage = 'manager'
                  RETURNING id
                ),
                order_update AS (
                  UPDATE travel.travel_order
                  SET status = 'submitted',
                      current_approver_user_id = :'manager_user_id'::uuid,
                      updated_at = now()
                  WHERE id = (SELECT travel_order_id FROM decided)
                  RETURNING id, order_no
                )
                SELECT to_jsonb(t)::text
                FROM (
                  SELECT
                    (SELECT id::text FROM order_update) AS travel_order_id,
                    (SELECT order_no FROM order_update) AS order_no,
                    (SELECT id::text FROM manager_approval) AS next_approval_request_id,
                    (SELECT count(*) FROM cancelled_other_accountants) AS cancelled_other_accountants
                ) t;
                """,
                {
                    "approval_request_id": approval_request_id,
                    "comment": comment,
                    "manager_user_id": manager_user_id,
                },
            ) or {}
            if not result.get("travel_order_id"):
                return jsonify({"error": "approval_transition_failed"}), 400

            manager_contact = get_user_contact(str(selected.get("final_approver_user_id") or ""))
            to_email = str(manager_contact.get("email") or "").strip()
            email_sent = False
            if to_email:
                email_sent, _ = send_app_email(
                    to_email,
                    f"Cestovní příkaz ke schválení: {order_no}",
                    f"{email_greeting(manager_contact)}\n\ncestovní příkaz {order_no} prošel kontrolou účetní a čeká na vaše schválení.\n",
                )
            result["emailNextApproverSent"] = email_sent
            return jsonify({"decision": result})

    # definitivni schvaleni (final) nebo zamitnuti (manager/final)
    status_map = {"approved": "approved", "rejected": "rejected"}
    result = run_psql_json(
        """
        WITH decided AS (
          UPDATE travel.approval_request ar
          SET status = :'action'::travel.approval_status,
              decided_at = now(),
              decision_comment = NULLIF(:'comment', ''),
              rejection_reason = CASE WHEN :'action' = 'rejected' THEN NULLIF(:'comment', '') ELSE NULL END
          WHERE ar.id = :'approval_request_id'::uuid
          RETURNING ar.travel_order_id
        ),
        cancelled_others AS (
          UPDATE travel.approval_request other
          SET status = 'cancelled',
              decided_at = COALESCE(other.decided_at, now()),
              decision_comment = COALESCE(other.decision_comment, 'Rozhodnuto jiným schvalovatelem.')
          WHERE other.travel_order_id = (SELECT travel_order_id FROM decided)
            AND other.status = 'pending'
            AND other.id <> :'approval_request_id'::uuid
          RETURNING other.id
        ),
        changed_order AS (
          UPDATE travel.travel_order o
          SET status = :'order_status'::travel.order_status,
              current_approver_user_id = NULL,
              approved_at = CASE WHEN :'action' = 'approved' THEN now() ELSE approved_at END,
              rejected_at = CASE WHEN :'action' = 'rejected' THEN now() ELSE rejected_at END,
              export_status = CASE
                WHEN :'action' = 'approved' THEN 'ready'::travel.export_status
                ELSE 'not_ready'::travel.export_status
              END
          WHERE o.id = (SELECT travel_order_id FROM decided)
          RETURNING o.id, o.order_no, o.owner_user_id
        )
        SELECT to_jsonb(t)::text
        FROM (
          SELECT
            (SELECT id::text FROM changed_order) AS travel_order_id,
            (SELECT order_no FROM changed_order) AS order_no,
            (SELECT owner_user_id::text FROM changed_order) AS owner_user_id
        ) t;
        """,
        {
            "approval_request_id": approval_request_id,
            "action": action,
            "comment": comment,
            "order_status": status_map[action],
        },
    ) or {}
    if not result.get("travel_order_id"):
        return jsonify({"error": "approval_transition_failed"}), 400

    owner = get_user_contact(owner_user_id)
    to_email = str(owner.get("email") or "").strip()
    email_sent = False
    if to_email:
        text = "definitivně schválen" if action == "approved" else f"zamítnut. Důvod: {comment}"
        email_sent, _ = send_app_email(
            to_email,
            f"Rozhodnutí o cestovním příkazu: {order_no}",
            f"{email_greeting(owner)}\n\nváš cestovní příkaz {order_no} byl {text}\n",
        )
    result["emailOwnerSent"] = email_sent
    if action == "approved":
        try:
            result["helios_staging_sync"] = sync_helios_import_staging(
                f"approval:{result.get('travel_order_id') or ''}"
            )
        except Exception as exc:
            result["helios_staging_sync"] = {"ok": False, "error": str(exc)}
    return jsonify({"decision": result})


def approval_return_to_owner(approval_request_id: str, stage: str, comment: str, owner_user_id: str, order_no: str):
    """Vraceni prikazu zadateli k doplneni (z kteréhokoli kroku schvalovani)."""
    who = {"accounting": "účetní", "manager": "vedoucí", "final": "definitivní schvalovatel"}.get(stage, "schvalovatel")
    result = run_psql_json(
        """
        WITH decided AS (
          UPDATE travel.approval_request
          SET status = 'returned',
              decided_at = now(),
              decision_comment = NULLIF(:'comment', ''),
              rejection_reason = NULLIF(:'comment', '')
          WHERE id = :'approval_request_id'::uuid
          RETURNING travel_order_id
        ),
        cancelled_pending AS (
          UPDATE travel.approval_request ar
          SET status = 'cancelled',
              decided_at = COALESCE(ar.decided_at, now()),
              decision_comment = COALESCE(ar.decision_comment, 'Vráceno k doplnění.')
          WHERE ar.travel_order_id = (SELECT travel_order_id FROM decided)
            AND ar.status = 'pending'
            AND ar.id <> :'approval_request_id'::uuid
          RETURNING id
        ),
        order_update AS (
          UPDATE travel.travel_order
          SET status = 'draft',
              current_approver_user_id = NULL,
              export_status = 'not_ready',
              updated_at = now()
          WHERE id = (SELECT travel_order_id FROM decided)
          RETURNING id, order_no, owner_user_id
        )
        SELECT to_jsonb(t)::text
        FROM (
          SELECT
            (SELECT id::text FROM order_update) AS travel_order_id,
            (SELECT order_no FROM order_update) AS order_no,
            (SELECT owner_user_id::text FROM order_update) AS owner_user_id,
            (SELECT count(*) FROM cancelled_pending) AS cancelled_pending_count
        ) t;
        """,
        {"approval_request_id": approval_request_id, "comment": comment},
    ) or {}
    if not result.get("travel_order_id"):
        return jsonify({"error": "approval_transition_failed"}), 400

    owner = get_user_contact(owner_user_id)
    to_email = str(owner.get("email") or "").strip()
    email_sent = False
    if to_email:
        email_sent, _ = send_app_email(
            to_email,
            f"Cestovní příkaz vrácen k doplnění: {order_no}",
            f"{email_greeting(owner)}\n\ncestovní příkaz {order_no} vrátil(a) {who} k doplnění.\nDůvod: {comment}\n",
        )
    result["emailOwnerSent"] = email_sent
    return jsonify({"decision": result})


def final_approver_ids(owner_user_id: str, exclude_user_id: str) -> list[str]:
    """Aktivni definitivni schvalovatele; ne zadatel a ne ten, kdo prikaz predschvalil (ctyri oci)."""
    rows = run_psql_json(
        """
        SELECT COALESCE(jsonb_agg(DISTINCT u.id::text), '[]'::jsonb)::text
        FROM travel.app_user u
        JOIN travel.user_role ur ON ur.user_id = u.id
        JOIN travel.role r ON r.id = ur.role_id AND r.code = 'final_approver'
        WHERE u.is_active
          AND u.id <> :'owner_user_id'::uuid
          AND u.id <> :'exclude_user_id'::uuid
        """,
        {"owner_user_id": owner_user_id, "exclude_user_id": exclude_user_id},
    )
    return [str(x) for x in (rows or [])]


def approval_preapprove(approval_request_id: str, comment: str, owner_user_id: str, order_no: str):
    """Vedouci prikaz predschvali; ukol dostanou vsichni definitivni schvalovatele, rozhodne prvni z nich."""
    manager_user_id = request.current_user["user_id"]
    finals = final_approver_ids(owner_user_id, manager_user_id)
    if not finals:
        return jsonify({"error": "missing_final_approver_role"}), 409
    result = run_psql_json(
        """
        WITH decided AS (
          UPDATE travel.approval_request
          SET status = 'approved',
              decided_at = now(),
              decision_comment = NULLIF(:'comment', '')
          WHERE id = :'approval_request_id'::uuid
            AND status = 'pending'
          RETURNING travel_order_id
        ),
        final_requests AS (
          INSERT INTO travel.approval_request(
            travel_order_id, step_no, approver_user_id, status, requested_at, due_at, stage
          )
          SELECT (SELECT travel_order_id FROM decided), 3, f.id::uuid, 'pending', now(), now() + interval '2 days', 'final'
          FROM jsonb_array_elements_text(:'finals'::jsonb) AS f(id)
          WHERE EXISTS (SELECT 1 FROM decided)
          ON CONFLICT (travel_order_id, step_no, approver_user_id) DO UPDATE
          SET status = 'pending',
              requested_at = now(),
              due_at = now() + interval '2 days',
              decided_at = NULL,
              decision_comment = NULL,
              rejection_reason = NULL,
              stage = 'final'
          RETURNING id
        ),
        order_update AS (
          UPDATE travel.travel_order
          SET status = 'preapproved',
              current_approver_user_id = NULL,
              export_status = 'not_ready',
              updated_at = now()
          WHERE id = (SELECT travel_order_id FROM decided)
          RETURNING id, order_no
        )
        SELECT to_jsonb(t)::text
        FROM (
          SELECT
            (SELECT id::text FROM order_update) AS travel_order_id,
            (SELECT order_no FROM order_update) AS order_no,
            (SELECT count(*) FROM final_requests) AS final_approval_count
        ) t;
        """,
        {
            "approval_request_id": approval_request_id,
            "comment": comment,
            "finals": json.dumps(finals),
        },
    ) or {}
    if not result.get("travel_order_id"):
        return jsonify({"error": "approval_transition_failed"}), 400

    manager_name = str(request.current_user.get("display_name") or "vedoucí")
    link = (APP_BASE_URL or request.url_root).rstrip("/") + "/approvals"
    sent = 0
    for final_id in finals:
        contact = get_user_contact(final_id)
        to_email = str(contact.get("email") or "").strip()
        if to_email:
            ok, _ = send_app_email(
                to_email,
                f"Cestovní příkaz k definitivnímu schválení: {order_no}",
                f"{email_greeting(contact)}\n\ncestovní příkaz {order_no} předschválil(a) {manager_name} a čeká na vaše definitivní schválení.\nOdkaz: {link}\n",
            )
            sent += 1 if ok else 0
    owner = get_user_contact(owner_user_id)
    owner_email = str(owner.get("email") or "").strip()
    if owner_email:
        send_app_email(
            owner_email,
            f"Cestovní příkaz předschválen: {order_no}",
            f"{email_greeting(owner)}\n\nváš cestovní příkaz {order_no} předschválil(a) {manager_name}. Teď čeká na definitivní schválení.\n",
        )
    result["emailFinalApproversSent"] = sent
    return jsonify({"decision": result})


def save_user_default_approver(user_id: str, approver_user_id: str) -> dict:
    validate_sql = """
      WITH profile AS (
        SELECT id, user_id
        FROM travel.employee_profile
        WHERE user_id = :'user_id'::uuid
        LIMIT 1
      ),
      option_count AS (
        SELECT count(*) AS count
        FROM travel.employee_approver_option option
        WHERE option.employee_profile_id = (SELECT id FROM profile)
          AND option.is_active
          AND option.approver_user_id <> (SELECT user_id FROM profile)
      ),
      selected AS (
        SELECT approver.id
        FROM travel.app_user approver
        JOIN travel.user_role ur ON ur.user_id = approver.id
        JOIN travel.role role ON role.id = ur.role_id AND role.code = 'approver'
        LEFT JOIN travel.employee_approver_option option
          ON option.employee_profile_id = (SELECT id FROM profile)
         AND option.approver_user_id = approver.id
         AND option.is_active
        WHERE approver.id = :'approver_user_id'::uuid
          AND approver.is_active
          AND approver.id <> (SELECT user_id FROM profile)
          AND (
            (SELECT count FROM option_count) = 0
            OR option.id IS NOT NULL
          )
        LIMIT 1
      ),
      updated AS (
        UPDATE travel.employee_profile
        SET default_approver_user_id = (SELECT id FROM selected)
        WHERE id = (SELECT id FROM profile)
          AND EXISTS (SELECT 1 FROM selected)
        RETURNING id
      )
      SELECT jsonb_build_object(
        'updated', EXISTS (SELECT 1 FROM updated),
        'profile_id', (SELECT id::text FROM profile),
        'has_limited_options', (SELECT count FROM option_count) > 0,
        'approver_user_id', (SELECT id::text FROM selected)
      )::text;
    """
    result = run_psql_json(validate_sql, {"user_id": user_id, "approver_user_id": approver_user_id})
    if not result or not result.get("updated"):
        raise DatabaseError("Selected approver is not available for this employee.")

    if result.get("has_limited_options"):
        clear_sql = """
          WITH cleared AS (
            UPDATE travel.employee_approver_option
            SET is_default = false,
                updated_at = now()
            WHERE employee_profile_id = :'profile_id'::uuid
              AND is_default
            RETURNING id
          )
          SELECT jsonb_build_object('cleared_default_count', (SELECT count(*) FROM cleared))::text;
        """
        clear_result = run_psql_json(clear_sql, {"profile_id": result["profile_id"]})
        mark_sql = """
          WITH marked AS (
            UPDATE travel.employee_approver_option
            SET is_default = true,
                is_active = true,
                updated_at = now()
            WHERE employee_profile_id = :'profile_id'::uuid
              AND approver_user_id = :'approver_user_id'::uuid
            RETURNING id
          )
          SELECT jsonb_build_object('marked_default_count', (SELECT count(*) FROM marked))::text;
        """
        mark_result = run_psql_json(
            mark_sql,
            {"profile_id": result["profile_id"], "approver_user_id": approver_user_id},
        )
        result = {**result, **(clear_result or {}), **(mark_result or {})}

    return result


def save_employee_approver_options(employee_profile_id: str, approver_options: list[dict], legacy_default_id: str = "") -> dict:
    if not approver_options and legacy_default_id:
        approver_options = [{"id": valid_uuid(legacy_default_id), "is_default": True}]

    approver_ids = [option["id"] for option in approver_options if option.get("id")]
    deactivate_sql = """
      WITH requested AS (
        SELECT value::uuid AS id
        FROM jsonb_array_elements_text(:'approver_ids'::jsonb)
      ),
      deactivated AS (
        UPDATE travel.employee_approver_option option
        SET is_active = false,
            is_default = false,
            updated_at = now()
        WHERE option.employee_profile_id = :'employee_profile_id'::uuid
          AND option.is_active
          AND NOT EXISTS (SELECT 1 FROM requested WHERE requested.id = option.approver_user_id)
        RETURNING id
      ),
      cleared AS (
        UPDATE travel.employee_approver_option option
        SET is_default = false,
            updated_at = now()
        WHERE option.employee_profile_id = :'employee_profile_id'::uuid
          AND option.is_default
        RETURNING id
      )
      SELECT jsonb_build_object(
        'deactivated_count', (SELECT count(*) FROM deactivated),
        'cleared_default_count', (SELECT count(*) FROM cleared)
      )::text;
    """
    deactivated = run_psql_json(
        deactivate_sql,
        {"employee_profile_id": employee_profile_id, "approver_ids": json.dumps(approver_ids)},
    )

    upsert_sql = """
      WITH requested AS (
        SELECT
          NULLIF(option.id, '')::uuid AS approver_user_id,
          COALESCE(option.is_default, false) AS is_default
        FROM jsonb_to_recordset(:'approvers'::jsonb) AS option(id text, is_default boolean)
      ),
      profile AS (
        SELECT id, user_id
        FROM travel.employee_profile
        WHERE id = :'employee_profile_id'::uuid
        LIMIT 1
      ),
      valid_requested AS (
        SELECT requested.approver_user_id, requested.is_default
        FROM requested
        JOIN profile ON profile.id = :'employee_profile_id'::uuid
        JOIN travel.app_user approver ON approver.id = requested.approver_user_id AND approver.is_active
        JOIN travel.user_role ur ON ur.user_id = approver.id
        JOIN travel.role role ON role.id = ur.role_id AND role.code = 'approver'
        WHERE approver.id <> profile.user_id
      ),
      saved AS (
        INSERT INTO travel.employee_approver_option(employee_profile_id, approver_user_id, is_default, source_system, is_active)
        SELECT :'employee_profile_id'::uuid, approver_user_id, is_default, 'local', true
        FROM valid_requested
        ON CONFLICT (employee_profile_id, approver_user_id) DO UPDATE
        SET is_default = EXCLUDED.is_default,
            is_active = true,
            source_system = CASE
              WHEN travel.employee_approver_option.source_system = 'helios' THEN 'mixed'::travel.user_source
              ELSE travel.employee_approver_option.source_system
            END,
            updated_at = now()
        RETURNING approver_user_id, is_default
      ),
      default_choice AS (
        SELECT approver_user_id
        FROM saved
        WHERE is_default
        LIMIT 1
      ),
      updated_profile AS (
        UPDATE travel.employee_profile
        SET default_approver_user_id = (SELECT approver_user_id FROM default_choice)
        WHERE id = :'employee_profile_id'::uuid
        RETURNING id
      )
      SELECT jsonb_build_object(
        'saved_count', (SELECT count(*) FROM saved),
        'default_approver_user_id', (SELECT approver_user_id::text FROM default_choice)
      )::text;
    """
    upserted = run_psql_json(
        upsert_sql,
        {"employee_profile_id": employee_profile_id, "approvers": json.dumps(approver_options)},
    )

    if not approver_options:
        clear_profile_sql = """
          WITH updated AS (
            UPDATE travel.employee_profile
            SET default_approver_user_id = NULL
            WHERE id = :'employee_profile_id'::uuid
            RETURNING id
          )
          SELECT jsonb_build_object('profile_cleared', (SELECT count(*) FROM updated))::text;
        """
        cleared = run_psql_json(clear_profile_sql, {"employee_profile_id": employee_profile_id})
    else:
        cleared = {}

    return {**(deactivated or {}), **(upserted or {}), **(cleared or {})}


def save_user_vehicles(user_id: str, vehicles: list[dict]) -> dict:
    requested_ids = [vehicle["id"] for vehicle in vehicles if vehicle.get("id")]
    deactivate_sql = """
      WITH requested AS (
        SELECT value::uuid AS id
        FROM jsonb_array_elements_text(:'vehicle_ids'::jsonb)
      ),
      deactivated AS (
        UPDATE travel.vehicle vehicle
        SET is_active = false,
            is_default = false,
            updated_at = now()
        WHERE vehicle.owner_user_id = :'user_id'::uuid
          AND vehicle.is_active
          AND NOT EXISTS (
            SELECT 1 FROM requested WHERE requested.id = vehicle.id
          )
        RETURNING id
      )
      SELECT jsonb_build_object('deactivated_count', (SELECT count(*) FROM deactivated))::text;
    """
    deactivate_result = run_psql_json(
        deactivate_sql,
        {"user_id": user_id, "vehicle_ids": json.dumps(requested_ids)},
    )

    clear_defaults_sql = """
      WITH cleared AS (
        UPDATE travel.vehicle
        SET is_default = false,
            updated_at = now()
        WHERE owner_user_id = :'user_id'::uuid
          AND is_default
        RETURNING id
      )
      SELECT jsonb_build_object('cleared_default_count', (SELECT count(*) FROM cleared))::text;
    """
    clear_result = run_psql_json(clear_defaults_sql, {"user_id": user_id})

    upsert_sql = """
      WITH requested AS (
        SELECT
          NULLIF(vehicle.client_id, '') AS client_id,
          NULLIF(vehicle.id, '')::uuid AS requested_id,
          NULLIF(vehicle.brand, '') AS brand,
          NULLIF(vehicle.plate, '') AS plate,
          NULLIF(vehicle.engine_volume, '')::integer AS engine_volume_cc,
          COALESCE(NULLIF(vehicle.fuel_type, '')::travel.fuel_type, 'ba95') AS fuel_type,
          COALESCE(NULLIF(vehicle.consumption, '')::numeric, 0) AS consumption_l_per_100km,
          NULLIF(vehicle.secondary_fuel_type, '')::travel.fuel_type AS secondary_fuel_type,
          COALESCE(NULLIF(vehicle.secondary_consumption, '')::numeric, 0) AS secondary_consumption_per_100km,
          COALESCE(vehicle.is_default, false) AS is_default
        FROM jsonb_to_recordset(:'vehicles'::jsonb) AS vehicle(
          client_id text,
          id text,
          brand text,
          plate text,
          engine_volume text,
          fuel_type text,
          consumption text,
          secondary_fuel_type text,
          secondary_consumption text,
          is_default boolean
        )
      ),
      safe_requested AS (
        SELECT
          requested.client_id,
          COALESCE(existing.id, requested.requested_id, gen_random_uuid()) AS vehicle_id,
          requested.brand,
          requested.plate,
          requested.engine_volume_cc,
          requested.fuel_type,
          requested.consumption_l_per_100km,
          requested.secondary_fuel_type,
          requested.secondary_consumption_per_100km,
          requested.is_default
        FROM requested
        LEFT JOIN travel.vehicle existing
          ON existing.id = requested.requested_id
         AND existing.owner_user_id = :'user_id'::uuid
      ),
      saved AS (
        INSERT INTO travel.vehicle(
          id,
          owner_user_id,
          brand,
          plate,
          engine_volume_cc,
          fuel_type,
          consumption_l_per_100km,
          secondary_fuel_type,
          secondary_consumption_per_100km,
          is_private,
          is_default,
          is_active
        )
        SELECT
          vehicle_id,
          :'user_id'::uuid,
          brand,
          plate,
          engine_volume_cc,
          fuel_type,
          consumption_l_per_100km,
          secondary_fuel_type,
          secondary_consumption_per_100km,
          true,
          is_default,
          true
        FROM safe_requested
        ON CONFLICT (id) DO UPDATE
        SET brand = EXCLUDED.brand,
            plate = EXCLUDED.plate,
            engine_volume_cc = EXCLUDED.engine_volume_cc,
            fuel_type = EXCLUDED.fuel_type,
            consumption_l_per_100km = EXCLUDED.consumption_l_per_100km,
            secondary_fuel_type = EXCLUDED.secondary_fuel_type,
            secondary_consumption_per_100km = EXCLUDED.secondary_consumption_per_100km,
            is_private = EXCLUDED.is_private,
            is_default = EXCLUDED.is_default,
            is_active = true,
            updated_at = now()
        RETURNING id, is_default
      )
      ,
      saved_with_client AS (
        SELECT saved.id, saved.is_default, safe_requested.client_id
        FROM saved
        JOIN safe_requested ON safe_requested.vehicle_id = saved.id
      )
      SELECT jsonb_build_object(
        'saved_count', (SELECT count(*) FROM saved),
        'default_vehicle_id', (SELECT id::text FROM saved WHERE is_default ORDER BY id LIMIT 1),
        'vehicles', COALESCE((
          SELECT jsonb_agg(jsonb_build_object('id', id::text, 'client_id', client_id))
          FROM saved_with_client
        ), '[]'::jsonb)
      )::text;
    """
    upsert_result = run_psql_json(upsert_sql, {"user_id": user_id, "vehicles": json.dumps(vehicles)})

    default_vehicle_id = (upsert_result or {}).get("default_vehicle_id") or ""
    profile_sql = """
      WITH updated AS (
        UPDATE travel.employee_profile
        SET default_vehicle_id = NULLIF(:'default_vehicle_id', '')::uuid
        WHERE user_id = :'user_id'::uuid
        RETURNING id
      )
      SELECT jsonb_build_object('profile_updated', (SELECT count(*) FROM updated))::text;
    """
    profile_result = run_psql_json(
        profile_sql,
        {"user_id": user_id, "default_vehicle_id": default_vehicle_id},
    )
    document_result = save_vehicle_documents(
        user_id,
        vehicles,
        (upsert_result or {}).get("vehicles") or [],
    )

    return {
        **(deactivate_result or {}),
        **(clear_result or {}),
        **(upsert_result or {}),
        **(profile_result or {}),
        "document_sync": document_result,
    }


def save_vehicle_documents(user_id: str, vehicles: list[dict], saved_vehicle_rows: list[dict]) -> dict:
    vehicle_id_by_client = {
        str(row.get("client_id") or ""): valid_uuid(row.get("id"))
        for row in saved_vehicle_rows
        if isinstance(row, dict)
    }
    saved_count = 0
    skipped_count = 0
    removed_count = 0
    uploader_id = valid_uuid(user_id)

    for vehicle in vehicles:
        vehicle_id = valid_uuid(vehicle.get("id")) or vehicle_id_by_client.get(str(vehicle.get("client_id") or ""))
        if not vehicle_id:
            skipped_count += len(vehicle.get("documents") or [])
            continue

        documents = vehicle.get("documents") or []
        kept_ids = [document["id"] for document in documents if document.get("id")]
        delete_sql = """
          WITH kept AS (
            SELECT value::uuid AS id
            FROM jsonb_array_elements_text(:'kept_ids'::jsonb)
          ),
          removed AS (
            DELETE FROM travel.vehicle_document document
            WHERE document.vehicle_id = :'vehicle_id'::uuid
              AND NOT EXISTS (SELECT 1 FROM kept WHERE kept.id = document.id)
            RETURNING id
          )
          SELECT jsonb_build_object('removed_count', count(*))::text FROM removed;
        """
        removed = run_psql_json(delete_sql, {"vehicle_id": vehicle_id, "kept_ids": json.dumps(kept_ids)}) or {}
        removed_count += int(removed.get("removed_count") or 0)

        for document in documents:
            if document.get("id") and not document.get("data_url"):
                continue
            parsed = parse_vehicle_document(document)
            if not parsed:
                skipped_count += 1
                continue

            vehicle_dir = ATTACHMENT_DIR / "vehicles" / vehicle_id
            vehicle_dir.mkdir(parents=True, exist_ok=True)
            stored_name = f"{parsed['client_id']}--{parsed['sha256'][:12]}--{safe_filename(parsed['file_name'])}"
            storage_key = f"vehicles/{vehicle_id}/{stored_name}"
            (vehicle_dir / stored_name).write_bytes(parsed["bytes"])

            insert_sql = """
              WITH saved AS (
                INSERT INTO travel.vehicle_document(
                  vehicle_id,
                  client_document_id,
                  document_kind,
                  file_name,
                  content_type,
                  byte_size,
                  storage_key,
                  sha256,
                  uploaded_by
                )
                VALUES (
                  :'vehicle_id'::uuid,
                  :'client_document_id',
                  :'document_kind',
                  :'file_name',
                  NULLIF(:'content_type', ''),
                  :'byte_size'::bigint,
                  :'storage_key',
                  :'sha256',
                  NULLIF(:'uploaded_by', '')::uuid
                )
                ON CONFLICT (vehicle_id, client_document_id)
                WHERE client_document_id IS NOT NULL
                DO UPDATE SET
                  document_kind = EXCLUDED.document_kind,
                  file_name = EXCLUDED.file_name,
                  content_type = EXCLUDED.content_type,
                  byte_size = EXCLUDED.byte_size,
                  storage_key = EXCLUDED.storage_key,
                  sha256 = EXCLUDED.sha256,
                  uploaded_by = EXCLUDED.uploaded_by,
                  uploaded_at = now()
                RETURNING id
              )
              SELECT jsonb_build_object('id', (SELECT id::text FROM saved))::text;
            """
            run_psql_json(
                insert_sql,
                {
                    "vehicle_id": vehicle_id,
                    "client_document_id": parsed["client_id"],
                    "document_kind": parsed["document_kind"],
                    "file_name": parsed["file_name"],
                    "content_type": parsed["content_type"],
                    "byte_size": len(parsed["bytes"]),
                    "storage_key": storage_key,
                    "sha256": parsed["sha256"],
                    "uploaded_by": uploader_id,
                },
            )
            saved_count += 1

    return {"saved_count": saved_count, "skipped_count": skipped_count, "removed_count": removed_count}


def normalize_vehicles(payload: dict) -> list[dict]:
    raw_vehicles = payload.get("vehicles")
    if not isinstance(raw_vehicles, list):
        raw_vehicles = []
        if any(
            str(payload.get(key) or "").strip()
            for key in ("vehicle_brand", "vehicle_plate", "vehicle_engine_volume", "vehicle_consumption")
        ):
            raw_vehicles.append(
                {
                    "id": payload.get("default_vehicle_id") or "",
                    "brand": payload.get("vehicle_brand") or "",
                    "plate": payload.get("vehicle_plate") or "",
                    "engine_volume": payload.get("vehicle_engine_volume") or "",
                    "fuel_type": payload.get("vehicle_fuel_type") or "ba95",
                    "consumption": payload.get("vehicle_consumption") or 0,
                    "secondary_fuel_type": payload.get("vehicle_secondary_fuel_type") or "",
                    "secondary_consumption": payload.get("vehicle_secondary_consumption") or 0,
                    "is_default": True,
                }
            )

    vehicles: list[dict] = []
    for raw in raw_vehicles:
        if not isinstance(raw, dict):
            continue

        brand = str(raw.get("brand") or "").strip()
        plate = str(raw.get("plate") or "").strip()
        engine_volume = integer_like(raw.get("engine_volume") or raw.get("engineVolume"))
        consumption = number_like(raw.get("consumption"))
        secondary_consumption = number_like(raw.get("secondary_consumption") or raw.get("secondaryConsumption"))
        documents = normalize_vehicle_documents(raw.get("documents"))
        if not any((brand, plate, engine_volume, documents, raw.get("consumption") not in (None, ""), raw.get("secondary_consumption") not in (None, ""), raw.get("secondaryConsumption") not in (None, ""))):
            continue

        fuel_type = str(raw.get("fuel_type") or raw.get("fuelType") or "ba95")
        if fuel_type not in FUEL_TYPES:
            fuel_type = "ba95"
        secondary_fuel_type = str(raw.get("secondary_fuel_type") or raw.get("secondaryFuelType") or "")
        if secondary_fuel_type not in FUEL_TYPES:
            secondary_fuel_type = ""

        vehicles.append(
            {
                "id": valid_uuid(raw.get("id")),
                "client_id": str(raw.get("client_id") or raw.get("clientId") or uuid.uuid4()).strip()[:80],
                "helios_id": str(raw.get("helios_id") or raw.get("heliosId") or "").strip(),
                "brand": brand,
                "plate": plate,
                "engine_volume": engine_volume,
                "fuel_type": fuel_type,
                "consumption": number_like(consumption),
                "secondary_fuel_type": secondary_fuel_type,
                "secondary_consumption": secondary_consumption if secondary_fuel_type else "0",
                "is_default": bool(raw.get("is_default") or raw.get("isDefault")),
                "documents": documents,
            }
        )

    if vehicles and not any(vehicle["is_default"] for vehicle in vehicles):
        vehicles[0]["is_default"] = True
    if vehicles:
        default_seen = False
        for vehicle in vehicles:
            if vehicle["is_default"] and not default_seen:
                default_seen = True
            elif vehicle["is_default"]:
                vehicle["is_default"] = False

    return vehicles


def normalize_vehicle_documents(raw_documents) -> list[dict]:
    if not isinstance(raw_documents, list):
        return []
    documents: list[dict] = []
    seen: set[str] = set()
    for raw in raw_documents[:10]:
        if not isinstance(raw, dict):
            continue
        document_id = valid_uuid(raw.get("id"))
        client_id = str(raw.get("clientDocumentId") or raw.get("client_document_id") or raw.get("clientId") or raw.get("id") or uuid.uuid4()).strip()
        client_id = re.sub(r"[^a-zA-Z0-9_.-]+", "-", client_id)[:80] or str(uuid.uuid4())
        dedupe_key = document_id or client_id
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        documents.append(
            {
                "id": document_id,
                "client_id": client_id,
                "document_kind": "otp" if str(raw.get("documentKind") or raw.get("document_kind") or "otp") == "otp" else "other",
                "file_name": str(raw.get("fileName") or raw.get("file_name") or raw.get("name") or "OTP").strip()[:180] or "OTP",
                "content_type": str(raw.get("contentType") or raw.get("content_type") or "").strip()[:100],
                "byte_size": int(float(number_like(raw.get("byteSize") or raw.get("byte_size")))),
                "data_url": str(raw.get("dataUrl") or raw.get("data_url") or "").strip(),
            }
        )
    return documents


def fetch_erp_employee(personal_number: str) -> dict | None:
    view = quote_mssql_identifier(ERP_USERS_VIEW)
    sql = f"""
      SET NOCOUNT ON;
      SELECT TOP (1) *
      FROM {view}
      WHERE CAST([Cislo] AS nvarchar(100)) = :'personal_number'
      FOR JSON PATH, WITHOUT_ARRAY_WRAPPER, INCLUDE_NULL_VALUES;
    """
    return run_sqlcmd_json(sql, {"personal_number": personal_number}) or None


def fetch_erp_vehicles(personal_number: str) -> list[dict]:
    view = quote_mssql_identifier(ERP_VEHICLES_VIEW)

    # Prefer direct row fetch to avoid JSON truncation from FOR JSON PATH
    try:
        import pyodbc
        conn_str = (
            "DRIVER={SQL Server};"
            f"SERVER={ERP_DB_SERVER};"
            f"DATABASE={ERP_DB_NAME};"
            f"UID={ERP_DB_USER};"
            f"PWD={ERP_DB_PASSWORD};"
        )
        with pyodbc.connect(conn_str, timeout=15) as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT * FROM {view} WHERE CAST([CisloRidic] AS nvarchar(100)) = ?", personal_number)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
    except Exception:
        pass

    try:
        import pymssql
        with pymssql.connect(
            server=ERP_DB_SERVER,
            user=ERP_DB_USER,
            password=ERP_DB_PASSWORD,
            database=ERP_DB_NAME,
            login_timeout=15,
            timeout=30,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {view} WHERE CAST([CisloRidic] AS nvarchar(100)) = %s", (personal_number,))
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
    except Exception as exc:
        raise ErpError(f"ERP vehicle query failed: {exc}") from exc
def quote_mssql_identifier(name: str) -> str:
    parts = [part for part in str(name or "").split(".") if part]
    if not parts:
        raise ErpError("ERP view name is not configured.")
    for part in parts:
        if not re.fullmatch(r"[A-Za-z0-9_]+", part):
            raise ErpError("ERP view name contains unsupported characters.")
    return ".".join(f"[{part}]" for part in parts)


def erp_employee_to_profile_payload(
    row: dict,
    personal_number: str,
    current_user: dict,
    current_profile: dict | None = None,
) -> dict:
    profile = current_profile or {}
    first_name = pick_erp_value(row, "Jmeno", "Jméno", "KrestniJmeno", "KĹ™estnĂ­Jméno")
    last_name = pick_erp_value(row, "Prijmeni", "PĹ™Ă­jmenĂ­")
    title_before = pick_erp_value(row, "TitulPred", "TitulPĹ™ed")
    title_after = pick_erp_value(row, "TitulZa")
    display_name = " ".join(part for part in (title_before, first_name, last_name, title_after) if part).strip()
    if not display_name:
        display_name = pick_erp_value(
            row,
            "PrijmeniJmenoTituly",
            "CeleJmeno",
            "CelĂ©Jméno",
            "JmenoPrijmeni",
            "JménoPĹ™Ă­jmenĂ­",
            "Nazev",
            "NĂˇzev",
            "Zamestnanec",
            "Zaměstnanec",
            "Pracovnik",
            "PracovnĂ­k",
        )

    organization_name = pick_erp_value(
        row,
        "Organizace",
        "Firma",
        "Spolecnost",
        "SpoleÄŤnost",
        "NazevOrganizace",
        "NĂˇzevOrganizace",
    )

    return {
        "display_name": display_name or current_user.get("display_name") or personal_number,
        "email": current_user.get("email") or profile.get("email") or "",
        "personal_number": personal_number,
        "address": format_erp_address(row),
        "phone": pick_erp_value(row, "Telefon", "Mobil", "Tel", "Phone"),
        "organization_name": organization_name or profile.get("organization_name") or "Oresi",
        "work_start": pick_erp_value(row, "PracovniDobaOd", "PracovnĂ­DobaOd", "WorkStart") or profile.get("work_start") or "08:00",
        "work_end": pick_erp_value(row, "PracovniDobaDo", "PracovnĂ­DobaDo", "WorkEnd") or profile.get("work_end") or "16:30",
        "cost_center_code": pick_erp_value(row, "Stredisko", "Středisko", "KodStrediska", "KĂłdStĹ™ediska", "CisloStrediska", "ÄŚĂ­sloStĹ™ediska"),
        "cost_center_name": pick_erp_value(row, "StrediskoNazev", "StřediskoNĂˇzev") or profile.get("cost_center_name") or "",
        "department_name": "",
        "default_transport_kind": profile.get("default_transport_kind") or "private_car",
        "helios_employee_id": pick_erp_value(row, "ID", "Id", "HeliosID", "HeliosId", "Cislo", "ÄŚĂ­slo") or personal_number,
        "helios_payload": row,
    }


def format_erp_address(row: dict) -> str:
    direct = pick_erp_value(row, "Adresa", "Bydliste", "BydliĹˇtÄ›")
    if direct:
        return direct
    parts = [
        pick_erp_value(row, "AdrTrvUliceSCisly", "AdrTrvUliceSÄŚĂ­sly", "Ulice"),
        pick_erp_value(row, "AdrTrvMisto", "AdrTrvMĂ­sto", "Mesto", "MÄ›sto", "Obec"),
        pick_erp_value(row, "AdrTrvPSC", "AdrTrvPSÄŚ", "PSC", "PSÄŚ", "Psc"),
        pick_erp_value(row, "AdrTrvZeme", "AdrTrvZemÄ›", "Zeme", "ZemÄ›"),
    ]
    return ", ".join(part for part in parts if part)


def erp_vehicle_to_payload(row: dict, personal_number: str, index: int) -> dict | None:
    plate = pick_erp_value(
        row,
        "SPZZobraz",
        "SPZVyhled",
        "EvCislo",
        "SPZ",
        "RZ",
        "RegistracniZnacka",
        "RegistraÄŤnĂ­ZnaÄŤka",
        "RegZnacka",
        "RegZnaÄŤka",
    )
    brand = pick_erp_value(row, "Popis", "Znacka", "ZnaÄŤka", "TovarniZnacka", "TovĂˇrnĂ­ZnaÄŤka", "Vozidlo", "Nazev", "NĂˇzev")
    vehicle_type = pick_erp_value(row, "TPTovZnacka", "Typ", "Model")
    if vehicle_type and vehicle_type not in brand:
        brand = " ".join(part for part in (brand, vehicle_type) if part)
    consumption = pick_erp_value(row, "NorPHML", "Spotreba", "Spotřeba", "SpotrebaPHM", "SpotřebaPHM", "SpotrebaL")
    secondary_consumption = pick_erp_value(row, "NorPHMH", "Spotreba2", "Spotřeba2", "SpotrebaEle", "SpotřebaEle", "SpotrebaKwh", "SpotřebaKwh")
    if not any((brand, plate, consumption, secondary_consumption)):
        return None

    fuel_type = fuel_type_from_erp(pick_erp_value(row, "Palivo", "DruhPHM", "PHM", "DruhPaliva", "idPHMKod"))
    secondary_fuel_type = fuel_type_from_erp(
        pick_erp_value(row, "DruhePalivo", "DruhĂ©Palivo", "DruhaEnergie", "DruhĂˇEnergie", "idPHMKodH"),
        default="",
    )
    if is_truthy_erp(row.get("Elektromobil")) and fuel_type != "electricity":
        secondary_fuel_type = "electricity"
    if not secondary_fuel_type and pick_erp_value(row, "AltPohon") not in ("", "0"):
        secondary_fuel_type = "other"

    helios_id = pick_erp_value(row, "ID", "Id", "HeliosID", "HeliosId", "CisloAuta", "ÄŚĂ­sloAuta", "Cislo", "ÄŚĂ­slo")
    if not helios_id:
        helios_id = f"{personal_number}:{plate or brand or index}"

    engine_volume = integer_like(pick_erp_value(row, "Obsah", "ObsahMotoru", "ObjemMotoru", "ZdvihovyObjem", "ZdvihovĂ˝Objem", "Objem"))
    if engine_volume == "0":
        engine_volume = ""

    return {
        "helios_id": helios_id,
        "brand": brand,
        "plate": plate,
        "engine_volume": engine_volume,
        "fuel_type": fuel_type,
        "consumption": number_like(consumption),
        "secondary_fuel_type": secondary_fuel_type,
        "secondary_consumption": number_like(secondary_consumption) if secondary_fuel_type and secondary_consumption else "0",
        "is_default": index == 0,
    }


def fuel_type_from_erp(value: object, default: str = "ba95") -> str:
    raw_text = str(value or "").strip()
    fuel_code_map = {
        "1": "ba95",
        "2": "diesel",
        "3": "other",
        "4": "electricity",
    }
    if raw_text in fuel_code_map:
        return fuel_code_map[raw_text]
    text = normalize_erp_key(raw_text)
    if not text:
        return default
    if any(token in text for token in ("elektr", "kwh", "ev")):
        return "electricity"
    if any(token in text for token in ("nafta", "diesel")):
        return "diesel"
    if "98" in text:
        return "ba98"
    if any(token in text for token in ("benzin", "benz", "natural", "95")):
        return "ba95"
    return "other"


def is_truthy_erp(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return normalize_erp_key(str(value or "")) in {"1", "true", "ano", "yes"}


def sync_erp_user_roles(user_id: str, employee_row: dict) -> dict:
    is_approver = is_truthy_erp(pick_erp_value(employee_row, "Schvalovatel"))
    if not is_approver:
        return {"approver_from_erp": False, "approver_role_added": False}

    sql = """
      WITH inserted AS (
        INSERT INTO travel.user_role(user_id, role_id)
        SELECT :'user_id'::uuid, role.id
        FROM travel.role role
        WHERE role.code = 'approver'
        ON CONFLICT DO NOTHING
        RETURNING user_id
      )
      SELECT jsonb_build_object(
        'approver_from_erp', true,
        'approver_role_added', EXISTS (SELECT 1 FROM inserted)
      )::text;
    """
    return run_psql_json(sql, {"user_id": user_id}) or {"approver_from_erp": True, "approver_role_added": False}


def save_erp_vehicles(user_id: str, vehicles: list[dict]) -> dict:
    normalized = normalize_vehicles({"vehicles": vehicles})
    if not normalized:
        return {"saved_count": 0}

    clear_defaults_sql = """
      WITH cleared AS (
        UPDATE travel.vehicle
        SET is_default = false,
            updated_at = now()
        WHERE owner_user_id = :'user_id'::uuid
          AND is_default
        RETURNING id
      )
      SELECT jsonb_build_object('cleared_default_count', (SELECT count(*) FROM cleared))::text;
    """
    clear_result = run_psql_json(clear_defaults_sql, {"user_id": user_id})

    upsert_sql = """
      WITH requested AS (
        SELECT
          NULLIF(vehicle.helios_id, '') AS helios_id,
          NULLIF(vehicle.brand, '') AS brand,
          NULLIF(vehicle.plate, '') AS plate,
          NULLIF(vehicle.engine_volume, '')::integer AS engine_volume_cc,
          COALESCE(NULLIF(vehicle.fuel_type, '')::travel.fuel_type, 'ba95') AS fuel_type,
          COALESCE(NULLIF(vehicle.consumption, '')::numeric, 0) AS consumption_l_per_100km,
          NULLIF(vehicle.secondary_fuel_type, '')::travel.fuel_type AS secondary_fuel_type,
          COALESCE(NULLIF(vehicle.secondary_consumption, '')::numeric, 0) AS secondary_consumption_per_100km,
          COALESCE(vehicle.is_default, false) AS is_default
        FROM jsonb_to_recordset(:'vehicles'::jsonb) AS vehicle(
          helios_id text,
          brand text,
          plate text,
          engine_volume text,
          fuel_type text,
          consumption text,
          secondary_fuel_type text,
          secondary_consumption text,
          is_default boolean
        )
      ),
      saved AS (
        INSERT INTO travel.vehicle(
          owner_user_id,
          brand,
          plate,
          engine_volume_cc,
          fuel_type,
          consumption_l_per_100km,
          secondary_fuel_type,
          secondary_consumption_per_100km,
          is_private,
          is_default,
          helios_id,
          source_system,
          helios_export_status,
          helios_exported_at,
          is_active
        )
        SELECT
          :'user_id'::uuid,
          brand,
          plate,
          engine_volume_cc,
          fuel_type,
          consumption_l_per_100km,
          secondary_fuel_type,
          secondary_consumption_per_100km,
          true,
          is_default,
          helios_id,
          'helios',
          'exported',
          now(),
          true
        FROM requested
        WHERE helios_id IS NOT NULL
        ON CONFLICT (helios_id) DO UPDATE
        SET owner_user_id = EXCLUDED.owner_user_id,
            brand = EXCLUDED.brand,
            plate = EXCLUDED.plate,
            engine_volume_cc = EXCLUDED.engine_volume_cc,
            fuel_type = EXCLUDED.fuel_type,
            consumption_l_per_100km = EXCLUDED.consumption_l_per_100km,
            secondary_fuel_type = EXCLUDED.secondary_fuel_type,
            secondary_consumption_per_100km = EXCLUDED.secondary_consumption_per_100km,
            is_private = EXCLUDED.is_private,
            is_default = EXCLUDED.is_default,
            source_system = CASE
              WHEN travel.vehicle.source_system = 'local' THEN 'mixed'::travel.user_source
              ELSE 'helios'::travel.user_source
            END,
            helios_export_status = 'exported'::travel.export_status,
            helios_exported_at = now(),
            helios_export_failed_at = NULL,
            helios_export_error = NULL,
            is_active = true,
            updated_at = now()
        RETURNING id, is_default
      ),
      profile_update AS (
        UPDATE travel.employee_profile
        SET default_vehicle_id = (SELECT id FROM saved WHERE is_default ORDER BY id LIMIT 1)
        WHERE user_id = :'user_id'::uuid
          AND EXISTS (SELECT 1 FROM saved WHERE is_default)
        RETURNING id
      )
      SELECT jsonb_build_object(
        'saved_count', (SELECT count(*) FROM saved),
        'default_vehicle_id', (SELECT id::text FROM saved WHERE is_default ORDER BY id LIMIT 1),
        'profile_updated', (SELECT count(*) FROM profile_update)
      )::text;
    """
    upsert_result = run_psql_json(upsert_sql, {"user_id": user_id, "vehicles": json.dumps(normalized)})
    return {**(clear_result or {}), **(upsert_result or {})}


def pick_erp_value(row: dict, *candidates: str) -> str:
    if not isinstance(row, dict):
        return ""
    normalized = {normalize_erp_key(key): value for key, value in row.items()}
    for candidate in candidates:
        value = normalized.get(normalize_erp_key(candidate))
        if value not in (None, ""):
            return str(value).strip()
    return ""


def normalize_erp_key(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", str(value or ""))
    ascii_only = "".join(char for char in decomposed if unicodedata.category(char) != "Mn")
    return re.sub(r"[^a-z0-9]", "", ascii_only.lower())


def normalize_approver_options(payload: dict) -> list[dict]:
    raw_options = payload.get("approver_options")
    if not isinstance(raw_options, list):
        raw_options = []
        legacy_default = valid_uuid(payload.get("default_approver_user_id"))
        if legacy_default:
            raw_options.append({"id": legacy_default, "is_default": True})

    options: list[dict] = []
    seen: set[str] = set()
    for raw in raw_options:
        if not isinstance(raw, dict):
            continue
        approver_id = valid_uuid(raw.get("id") or raw.get("approver_user_id"))
        if not approver_id or approver_id in seen:
            continue
        seen.add(approver_id)
        options.append(
            {
                "id": approver_id,
                "is_default": bool(raw.get("is_default") or raw.get("isDefault")),
            }
        )

    if options and not any(option["is_default"] for option in options):
        options[0]["is_default"] = True
    if options:
        default_seen = False
        for option in options:
            if option["is_default"] and not default_seen:
                default_seen = True
            elif option["is_default"]:
                option["is_default"] = False

    return options


def build_calculation_snapshot(order: dict, calc: dict) -> dict:
    attachments = []
    for attachment in order.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        currency_code = normalize_currency_code(attachment.get("currencyCode"))
        exchange_rate = "1" if currency_code == "CZK" else number_like(attachment.get("exchangeRate") or 1)
        expense_kind = attachment.get("expenseKind") or "other"
        fuel_price_per_liter = number_like(attachment.get("fuelPricePerLiter")) if expense_kind == "fuel" else 0

        attachments.append(
            {
                "id": attachment.get("id") or "",
                "fileName": attachment.get("fileName") or "",
                "contentType": attachment.get("contentType") or "",
                "byteSize": attachment.get("byteSize") or 0,
                "dataUrl": attachment.get("dataUrl") or "",  # Preserve file content
                "documentKind": attachment.get("documentKind") or "receipt",
                "expenseKind": expense_kind,
                "documentDate": attachment.get("documentDate") or "",
                "amount": number_like(attachment.get("amount")),
                "currencyCode": currency_code,
                "exchangeRate": exchange_rate,
                "amountCzk": number_like(attachment.get("amountCzk") or attachment_amount_czk({**attachment, "currencyCode": currency_code, "exchangeRate": exchange_rate})),
                "heliosExpenseCodeId": integer_like(attachment.get("heliosExpenseCodeId")),
                "heliosExpenseCodeLabel": attachment.get("heliosExpenseCodeLabel") or "",
                "description": attachment.get("description") or "",
                "fuelPricePerLiter": fuel_price_per_liter,
            }
        )

    # Find fuel price from receipt if available
    vehicle = dict(order.get("vehicle") or {})
    fuel_price_from_receipt = None

    # Get all departure dates from route lines
    route_lines = order.get("routeLines") or []
    departure_dates = set()
    for line in route_lines:
        start_at = line.get("startAt") or ""
        if start_at and "T" in start_at:
            departure_dates.add(start_at.split("T")[0])

    # Find first fuel receipt matching departure date
    for att in attachments:
        if att.get("expenseKind") == "fuel" and att.get("fuelPricePerLiter"):
            fuel_price = float(att.get("fuelPricePerLiter") or 0)
            if fuel_price > 0:
                doc_date = att.get("documentDate") or ""
                if doc_date and "T" in doc_date:
                    doc_date = doc_date.split("T")[0]
                elif doc_date:
                    doc_date = str(doc_date)

                if doc_date in departure_dates:
                    fuel_price_from_receipt = fuel_price
                    break

    # Override vehicle fuelPrice with receipt price if found
    if fuel_price_from_receipt is not None:
        vehicle["fuelPrice"] = str(fuel_price_from_receipt)

    return {
        "calculation": calc or {},
        "order": {
            "employee": order.get("employee") or {},
            "trip": order.get("trip") or {},
            "approval": order.get("approval") or {},
            "vehicle": vehicle,
            "routeLines": route_lines,
            "attachments": attachments,
        },
    }


def save_order_attachments(travel_order_id: str, attachments: list[dict], user_id: str) -> dict:
    order_id = valid_uuid(travel_order_id)
    uploader_id = valid_uuid(user_id)
    if not order_id:
        return {"saved_count": 0, "skipped_count": len(attachments or [])}

    safe_items = []
    retained_items = []
    skipped = 0
    for raw in attachments[:30] if isinstance(attachments, list) else []:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        parsed = parse_attachment(raw)
        if parsed:
            safe_items.append(parsed)
            continue

        retained = parse_existing_attachment(raw)
        if retained:
            retained_items.append(retained)
            continue

        if not parsed:
            skipped += 1
            continue

    keep_attachment_ids = [item["attachment_id"] for item in retained_items if item["attachment_id"]]
    keep_client_ids = [item["client_id"] for item in retained_items if item["client_id"]]
    keep_client_ids.extend(item["client_id"] for item in safe_items if item["client_id"])

    delete_sql = """
      WITH keep_ids AS (
        SELECT value::uuid AS id
        FROM jsonb_array_elements_text(:'keep_attachment_ids'::jsonb)
        WHERE value ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
      ),
      keep_clients AS (
        SELECT value AS client_attachment_id
        FROM jsonb_array_elements_text(:'keep_client_ids'::jsonb)
        WHERE value <> ''
      ),
      removed AS (
        DELETE FROM travel.travel_attachment
        WHERE travel_order_id = :'travel_order_id'::uuid
          AND NOT EXISTS (
            SELECT 1
            FROM keep_ids
            WHERE keep_ids.id = travel.travel_attachment.id
          )
          AND NOT EXISTS (
            SELECT 1
            FROM keep_clients
            WHERE keep_clients.client_attachment_id = travel.travel_attachment.client_attachment_id
          )
        RETURNING id
      )
      SELECT jsonb_build_object('removed_count', count(*))::text FROM removed;
    """
    removed = run_psql_json(
        delete_sql,
        {
            "travel_order_id": order_id,
            "keep_attachment_ids": json.dumps(keep_attachment_ids),
            "keep_client_ids": json.dumps(keep_client_ids),
        },
    ) or {}

    for item in retained_items:
        update_existing_attachment(order_id, item)

    if not safe_items:
        return {"saved_count": 0, "retained_count": len(retained_items), "skipped_count": skipped, **removed}

    order_dir = ATTACHMENT_DIR / order_id
    order_dir.mkdir(parents=True, exist_ok=True)
    saved_count = 0

    for item in safe_items:
        stored_name = f"{item['client_id']}--{item['sha256'][:12]}--{safe_filename(item['file_name'])}"
        storage_key = f"{order_id}/{stored_name}"
        target = order_dir / stored_name
        target.write_bytes(item["bytes"])

        insert_sql = """
          WITH saved AS (
            INSERT INTO travel.travel_attachment(
              travel_order_id,
              client_attachment_id,
              document_kind,
              expense_kind,
              description,
              document_date,
              amount,
              currency_code,
              exchange_rate,
              amount_czk,
              helios_expense_code_id,
              helios_expense_code_label,
              fuel_price_per_liter,
              file_name,
              content_type,
              byte_size,
              storage_key,
              sha256,
              uploaded_by
            )
            VALUES (
              :'travel_order_id'::uuid,
              :'client_attachment_id',
              :'document_kind',
              :'expense_kind',
              NULLIF(:'description', ''),
              NULLIF(:'document_date', '')::date,
              :'amount'::numeric,
              :'currency_code',
              :'exchange_rate'::numeric,
              :'amount_czk'::numeric,
              NULLIF(:'helios_expense_code_id', '')::integer,
              NULLIF(:'helios_expense_code_label', ''),
              :'fuel_price_per_liter'::numeric,
              :'file_name',
              NULLIF(:'content_type', ''),
              :'byte_size'::bigint,
              :'storage_key',
              :'sha256',
              NULLIF(:'uploaded_by', '')::uuid
            )
            ON CONFLICT (travel_order_id, client_attachment_id)
            WHERE client_attachment_id IS NOT NULL
            DO UPDATE SET
              document_kind = EXCLUDED.document_kind,
              expense_kind = EXCLUDED.expense_kind,
              description = EXCLUDED.description,
              document_date = EXCLUDED.document_date,
              amount = EXCLUDED.amount,
              currency_code = EXCLUDED.currency_code,
              exchange_rate = EXCLUDED.exchange_rate,
              amount_czk = EXCLUDED.amount_czk,
              helios_expense_code_id = EXCLUDED.helios_expense_code_id,
              helios_expense_code_label = EXCLUDED.helios_expense_code_label,
              fuel_price_per_liter = EXCLUDED.fuel_price_per_liter,
              file_name = EXCLUDED.file_name,
              content_type = EXCLUDED.content_type,
              byte_size = EXCLUDED.byte_size,
              storage_key = EXCLUDED.storage_key,
              sha256 = EXCLUDED.sha256,
              uploaded_by = EXCLUDED.uploaded_by,
              uploaded_at = now()
            RETURNING id
          )
          SELECT jsonb_build_object('id', (SELECT id::text FROM saved))::text;
        """
        run_psql_json(
            insert_sql,
            {
                "travel_order_id": order_id,
                "client_attachment_id": item["client_id"],
                "document_kind": item["document_kind"],
                "expense_kind": item["expense_kind"],
                "description": item["description"],
                "document_date": item["document_date"],
                "amount": item["amount"],
                "currency_code": item["currency_code"],
                "exchange_rate": item["exchange_rate"],
                "amount_czk": item["amount_czk"],
                "helios_expense_code_id": item["helios_expense_code_id"],
                "helios_expense_code_label": item["helios_expense_code_label"],
                "fuel_price_per_liter": item["fuel_price_per_liter"],
                "file_name": item["file_name"],
                "content_type": item["content_type"],
                "byte_size": len(item["bytes"]),
                "storage_key": storage_key,
                "sha256": item["sha256"],
                "uploaded_by": uploader_id,
            },
        )
        saved_count += 1

    return {"saved_count": saved_count, "retained_count": len(retained_items), "skipped_count": skipped, **removed}


def parse_existing_attachment(raw: dict) -> dict | None:
    attachment_id = valid_uuid(raw.get("id"))
    client_id = str(raw.get("clientAttachmentId") or raw.get("id") or "").strip()
    if not attachment_id and not client_id:
        return None

    document_kind = str(raw.get("documentKind") or "receipt").strip()
    if document_kind not in DOCUMENT_KINDS:
        document_kind = "other"
    expense_kind = str(raw.get("expenseKind") or raw.get("category") or "other").strip()
    if expense_kind not in EXPENSE_KINDS:
        expense_kind = "other"
    document_date = str(raw.get("documentDate") or "").strip()[:10]
    if document_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", document_date):
        document_date = ""
    currency_code = normalize_currency_code(raw.get("currencyCode") or raw.get("currency_code"))
    exchange_rate = "1" if currency_code == "CZK" else positive_number_like(raw.get("exchangeRate") or raw.get("exchange_rate"), 1)
    fuel_price_per_liter = number_like(raw.get("fuelPricePerLiter")) if expense_kind == "fuel" else 0

    return {
        "attachment_id": attachment_id or "",
        "client_id": re.sub(r"[^a-zA-Z0-9_.-]+", "-", client_id)[:80],
        "document_kind": document_kind,
        "expense_kind": expense_kind,
        "description": str(raw.get("description") or "").strip()[:500],
        "document_date": document_date,
        "amount": number_like(raw.get("amount")),
        "currency_code": currency_code,
        "exchange_rate": exchange_rate,
        "amount_czk": attachment_amount_czk({**raw, "currencyCode": currency_code, "exchangeRate": exchange_rate}),
        "helios_expense_code_id": integer_like(raw.get("heliosExpenseCodeId") or raw.get("helios_expense_code_id")),
        "helios_expense_code_label": str(raw.get("heliosExpenseCodeLabel") or raw.get("helios_expense_code_label") or "").strip()[:100],
        "fuel_price_per_liter": fuel_price_per_liter,
    }


def update_existing_attachment(travel_order_id: str, item: dict) -> None:
    sql = """
      WITH updated AS (
        UPDATE travel.travel_attachment
        SET document_kind = :'document_kind',
            expense_kind = :'expense_kind',
            description = NULLIF(:'description', ''),
            document_date = NULLIF(:'document_date', '')::date,
            amount = :'amount'::numeric,
            currency_code = :'currency_code',
            exchange_rate = :'exchange_rate'::numeric,
            amount_czk = :'amount_czk'::numeric,
            helios_expense_code_id = NULLIF(:'helios_expense_code_id', '')::integer,
            helios_expense_code_label = NULLIF(:'helios_expense_code_label', ''),
            fuel_price_per_liter = :'fuel_price_per_liter'::numeric
        WHERE travel_order_id = :'travel_order_id'::uuid
          AND (
            (NULLIF(:'attachment_id', '')::uuid IS NOT NULL AND id = NULLIF(:'attachment_id', '')::uuid)
            OR (NULLIF(:'client_id', '') IS NOT NULL AND client_attachment_id = NULLIF(:'client_id', ''))
          )
        RETURNING id
      )
      SELECT jsonb_build_object('updated_count', count(*))::text FROM updated;
    """
    run_psql_json(
        sql,
        {
            "travel_order_id": travel_order_id,
            "attachment_id": item["attachment_id"],
            "client_id": item["client_id"],
            "document_kind": item["document_kind"],
            "expense_kind": item["expense_kind"],
            "description": item["description"],
            "document_date": item["document_date"],
            "amount": item["amount"],
            "currency_code": item["currency_code"],
            "exchange_rate": item["exchange_rate"],
            "amount_czk": item["amount_czk"],
            "helios_expense_code_id": item["helios_expense_code_id"],
            "helios_expense_code_label": item["helios_expense_code_label"],
            "fuel_price_per_liter": item["fuel_price_per_liter"],
        },
    )


def parse_attachment(raw: dict) -> dict | None:
    data_url = str(raw.get("dataUrl") or "").strip()
    if "," not in data_url:
        return None
    meta, encoded = data_url.split(",", 1)
    if ";base64" not in meta:
        return None

    try:
        content = base64.b64decode(encoded, validate=True)
    except Exception:
        return None

    if not content or len(content) > 10 * 1024 * 1024:
        return None

    file_name = str(raw.get("fileName") or raw.get("name") or "doklad").strip()[:180]
    if not file_name:
        file_name = "doklad"
    content_type = str(raw.get("contentType") or meta.removeprefix("data:").split(";")[0] or "").strip()[:100]
    document_kind = str(raw.get("documentKind") or "receipt").strip()
    if document_kind not in DOCUMENT_KINDS:
        document_kind = "other"
    expense_kind = str(raw.get("expenseKind") or raw.get("category") or "other").strip()
    if expense_kind not in EXPENSE_KINDS:
        expense_kind = "other"
    document_date = str(raw.get("documentDate") or "").strip()[:10]
    if document_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", document_date):
        document_date = ""
    currency_code = normalize_currency_code(raw.get("currencyCode") or raw.get("currency_code"))
    exchange_rate = "1" if currency_code == "CZK" else positive_number_like(raw.get("exchangeRate") or raw.get("exchange_rate"), 1)

    client_id = str(raw.get("id") or raw.get("clientAttachmentId") or uuid.uuid4()).strip()
    client_id = re.sub(r"[^a-zA-Z0-9_.-]+", "-", client_id)[:80] or str(uuid.uuid4())
    fuel_price_per_liter = number_like(raw.get("fuelPricePerLiter")) if expense_kind == "fuel" else 0
    return {
        "client_id": client_id,
        "document_kind": document_kind,
        "expense_kind": expense_kind,
        "description": str(raw.get("description") or "").strip()[:500],
        "document_date": document_date,
        "amount": number_like(raw.get("amount")),
        "currency_code": currency_code,
        "exchange_rate": exchange_rate,
        "amount_czk": attachment_amount_czk({**raw, "currencyCode": currency_code, "exchangeRate": exchange_rate}),
        "helios_expense_code_id": integer_like(raw.get("heliosExpenseCodeId") or raw.get("helios_expense_code_id")),
        "helios_expense_code_label": str(raw.get("heliosExpenseCodeLabel") or raw.get("helios_expense_code_label") or "").strip()[:100],
        "fuel_price_per_liter": fuel_price_per_liter,
        "file_name": file_name,
        "content_type": content_type,
        "bytes": content,
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def parse_vehicle_document(raw: dict) -> dict | None:
    data_url = str(raw.get("data_url") or raw.get("dataUrl") or "").strip()
    if "," not in data_url:
        return None
    meta, encoded = data_url.split(",", 1)
    if ";base64" not in meta:
        return None

    try:
        content = base64.b64decode(encoded, validate=True)
    except Exception:
        return None

    if not content or len(content) > 10 * 1024 * 1024:
        return None

    file_name = str(raw.get("file_name") or raw.get("fileName") or raw.get("name") or "OTP").strip()[:180] or "OTP"
    content_type = str(raw.get("content_type") or raw.get("contentType") or meta.removeprefix("data:").split(";")[0] or "").strip()[:100]
    client_id = str(raw.get("client_id") or raw.get("clientDocumentId") or raw.get("id") or uuid.uuid4()).strip()
    client_id = re.sub(r"[^a-zA-Z0-9_.-]+", "-", client_id)[:80] or str(uuid.uuid4())
    document_kind = str(raw.get("document_kind") or raw.get("documentKind") or "otp")
    if document_kind not in {"otp", "other"}:
        document_kind = "otp"

    return {
        "client_id": client_id,
        "document_kind": document_kind,
        "file_name": file_name,
        "content_type": content_type,
        "bytes": content,
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def safe_filename(value: str) -> str:
    name = re.sub(r"[^a-zA-Z0-9_. -]+", "-", value).strip(" .")
    return name[:120] or "doklad"


def valid_uuid(value) -> str:
    if not value:
        return ""
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError):
        return ""


def number_like(value) -> str:
    if value in (None, ""):
        return "0"
    try:
        return str(float(value))
    except (TypeError, ValueError):
        return "0"


def positive_number_like(value, fallback: float = 1.0) -> str:
    try:
        parsed = float(number_like(value))
    except (TypeError, ValueError):
        parsed = fallback
    if parsed <= 0:
        parsed = fallback
    return str(parsed)


def normalize_currency_code(value) -> str:
    code = str(value or "CZK").strip().upper()[:3]
    return code if re.fullmatch(r"[A-Z]{3}", code) else "CZK"


def ensure_unique_order_number(order_no: str, existing_order_id: str | None = None) -> str:
    desired = str(order_no or "").strip()
    year = str(datetime.now().year)
    if not desired:
        desired = f"CP-{year}-0001"

    conflict_sql = """
      SELECT to_jsonb(t)::text
      FROM (
        SELECT id::text AS id
        FROM travel.travel_order
        WHERE order_no = :'order_no'
        LIMIT 1
      ) t;
    """
    conflict = run_psql_json(conflict_sql, {"order_no": desired}) or {}
    conflict_id = str(conflict.get("id") or "")
    if not conflict_id:
        return desired
    if existing_order_id and conflict_id == str(existing_order_id):
        return desired

    next_sql = """
      SELECT to_jsonb(t)::text
      FROM (
        SELECT
          COALESCE(max((regexp_match(order_no, '^CP-' || :'year' || '-([0-9]+)$'))[1]::integer), 0) + 1 AS next_seq
        FROM travel.travel_order
        WHERE order_no ~ ('^CP-' || :'year' || '-[0-9]+$')
      ) t;
    """
    next_row = run_psql_json(next_sql, {"year": year}) or {"next_seq": 1}
    next_seq = int(next_row.get("next_seq") or 1)
    return f"CP-{year}-{next_seq:04d}"


def ensure_unique_request_number(request_no: str, existing_request_id: str | None = None) -> str:
    desired = str(request_no or "").strip()
    year = str(datetime.now().year)
    if not desired:
        desired = f"ZCP-{year}-0001"

    conflict_sql = """
      SELECT to_jsonb(t)::text
      FROM (
        SELECT id::text AS id
        FROM travel.travel_request
        WHERE request_no = :'request_no'
        LIMIT 1
      ) t;
    """
    conflict = run_psql_json(conflict_sql, {"request_no": desired}) or {}
    conflict_id = str(conflict.get("id") or "")
    if not conflict_id:
        return desired
    if existing_request_id and conflict_id == str(existing_request_id):
        return desired

    next_sql = """
      SELECT to_jsonb(t)::text
      FROM (
        SELECT
          COALESCE(max((regexp_match(request_no, '^ZCP-' || :'year' || '-([0-9]+)$'))[1]::integer), 0) + 1 AS next_seq
        FROM travel.travel_request
        WHERE request_no ~ ('^ZCP-' || :'year' || '-[0-9]+$')
      ) t;
    """
    next_row = run_psql_json(next_sql, {"year": year}) or {"next_seq": 1}
    next_seq = int(next_row.get("next_seq") or 1)
    return f"ZCP-{year}-{next_seq:04d}"


def get_user_contact(user_id: str) -> dict:
    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT id::text AS id, login_name::text AS login_name, email::text AS email, display_name, email_salutation
        FROM travel.app_user
        WHERE id = :'user_id'::uuid
        LIMIT 1
      ) t;
    """
    return run_psql_json(sql, {"user_id": user_id}) or {}


def attachment_amount_czk(raw: dict) -> str:
    amount = float(number_like(raw.get("amount")))
    explicit = raw.get("amountCzk") or raw.get("amount_czk")
    explicit_number = float(number_like(explicit))
    if explicit_number > 0:
        return str(round(explicit_number, 2))
    currency_code = normalize_currency_code(raw.get("currencyCode") or raw.get("currency_code"))
    exchange_rate = 1.0 if currency_code == "CZK" else float(positive_number_like(raw.get("exchangeRate") or raw.get("exchange_rate"), 1))
    return str(round(amount * exchange_rate, 2))


def integer_like(value) -> str:
    if value in (None, ""):
        return ""
    try:
        return str(max(0, int(float(value))))
    except (TypeError, ValueError):
        return ""


@app.get("/")
def index():
    return send_file(FRONTEND_DIR / "index.html")


@app.get("/.retype/<path:path>")
def retype_files(path):
    return send_from_directory(ROOT / ".retype", path)


@app.get("/<path:path>")
def static_files(path):
    target = FRONTEND_DIR / path
    if target.exists() and target.is_file():
        return send_from_directory(FRONTEND_DIR, path)
    return send_file(FRONTEND_DIR / "index.html")


def seed_sample_orders():
    """Vytvoří vzorové cestovní příkazy (tuzemský + zahraniční) pokud ještě neexistují."""
    try:
        existing = run_psql_json("SELECT COUNT(*)::int AS cnt FROM travel.travel_order WHERE is_sample = true;")
        if existing and int((existing or {}).get("cnt") or 0) > 0:
            return

        # Systémový uživatel pro vzorové příkazy
        system_user = run_psql_json("""
            WITH ins AS (
                INSERT INTO travel.app_user(login_name, email, display_name, source_system, is_active)
                VALUES ('vzory@system', 'vzory@system', 'Vzorové příkazy', 'local', false)
                ON CONFLICT (login_name) DO UPDATE SET display_name = EXCLUDED.display_name
                RETURNING id
            )
            SELECT json_build_object('id', id::text) FROM ins;
        """)
        if not system_user:
            return
        uid = system_user["id"]

        # --- Vzor 1: Tuzemský ---
        domestic = run_psql_json("""
            WITH ins AS (
                INSERT INTO travel.travel_order(
                  order_no, owner_user_id, status, purpose, destination,
                  planned_start_at, planned_end_at, is_sample
                ) VALUES (
                  'VZOR-TUZ-001', :'uid'::uuid, 'approved',
                  'Obchodní schůzka s klientem',
                  'Praha',
                  '2026-06-10 07:00:00+02', '2026-06-10 18:30:00+02',
                  true
                )
                ON CONFLICT (order_no) DO UPDATE SET is_sample = true
                RETURNING id
            )
            SELECT json_build_object('id', id::text) FROM ins;
        """, {"uid": uid})
        if domestic:
            did = domestic["id"]
            run_psql_json("""
                INSERT INTO travel.travel_route_line(
                  travel_order_id, sequence_no,
                  start_at, from_place, to_place, end_at,
                  company_or_place, purpose, segment_type, transport_kind,
                  km, fare_amount, lodging_amount, other_amount,
                  free_meal_breakfast, free_meal_lunch, free_meal_dinner,
                  calculated_hours, calculated_meal_amount, calculated_private_vehicle_amount, calculated_total_amount
                ) VALUES
                (:'did'::uuid, 1,
                  '2026-06-10 07:00:00+02', 'Brno', 'Praha', '2026-06-10 09:00:00+02',
                  'Klient a.s.', 'Obchodní jednání', 'domestic', 'private_car',
                  210, 0, 0, 0, false, false, false,
                  2.0, 0, 738.90, 738.90),
                (:'did'::uuid, 2,
                  '2026-06-10 16:30:00+02', 'Praha', 'Brno', '2026-06-10 18:30:00+02',
                  NULL, NULL, 'domestic', 'private_car',
                  210, 0, 0, 150, false, false, false,
                  2.0, 0, 738.90, 888.90)
                ON CONFLICT (travel_order_id, sequence_no) DO NOTHING;
            """, {"did": did})
            run_psql_json("""
                INSERT INTO travel.travel_order_total(
                  travel_order_id, total_km, total_hours,
                  transport_amount, meal_amount, lodging_amount, other_amount,
                  gross_amount, advance_amount, balance_amount, balance_rounded
                ) VALUES (
                  :'did'::uuid, 420, 11.5,
                  1477.80, 140.00, 0, 150,
                  1767.80, 0, 1767.80, 1768.00
                )
                ON CONFLICT (travel_order_id) DO NOTHING;
            """, {"did": did})

        # --- Vzor 2: Zahraniční ---
        foreign = run_psql_json("""
            WITH ins AS (
                INSERT INTO travel.travel_order(
                  order_no, owner_user_id, status, purpose, destination,
                  planned_start_at, planned_end_at, currency_code, is_sample
                ) VALUES (
                  'VZOR-ZAH-001', :'uid'::uuid, 'approved',
                  'Mezinárodní obchodní jednání',
                  'Vídeň, Rakousko',
                  '2026-06-17 06:30:00+02', '2026-06-18 19:00:00+02',
                  'EUR', true
                )
                ON CONFLICT (order_no) DO UPDATE SET is_sample = true
                RETURNING id
            )
            SELECT json_build_object('id', id::text) FROM ins;
        """, {"uid": uid})
        if foreign:
            fid = foreign["id"]
            run_psql_json("""
                INSERT INTO travel.travel_route_line(
                  travel_order_id, sequence_no,
                  start_at, from_place, to_place, end_at,
                  company_or_place, purpose, segment_type, transport_kind,
                  foreign_country_code, foreign_country_name, foreign_meal_currency,
                  foreign_meal_rate, foreign_exchange_rate, foreign_exchange_rate_date, foreign_meal_amount_czk,
                  km, fare_amount, lodging_amount, other_amount,
                  free_meal_breakfast, free_meal_lunch, free_meal_dinner,
                  calculated_hours, calculated_meal_amount, calculated_private_vehicle_amount, calculated_total_amount
                ) VALUES
                (:'fid'::uuid, 1,
                  '2026-06-17 06:30:00+02', 'Brno', 'Wien', '2026-06-17 09:00:00+02',
                  'Partner GmbH', 'Obchodní jednání', 'foreign', 'private_car',
                  'AT', 'Rakousko', 'EUR', 45.00, 25.315, '2026-06-17', 1139.18,
                  135, 0, 0, 0, false, false, false,
                  2.5, 1139.18, 474.75, 1613.93),
                (:'fid'::uuid, 2,
                  '2026-06-17 09:00:00+02', 'Wien', 'Wien', '2026-06-18 17:00:00+02',
                  'Partner GmbH', 'Pracovní den na místě', 'foreign', 'private_car',
                  'AT', 'Rakousko', 'EUR', 45.00, 25.315, '2026-06-17', 1139.18,
                  0, 0, 2800, 0, false, false, false,
                  32.0, 1139.18, 0, 3939.18),
                (:'fid'::uuid, 3,
                  '2026-06-18 17:00:00+02', 'Wien', 'Brno', '2026-06-18 19:30:00+02',
                  NULL, NULL, 'foreign', 'private_car',
                  'AT', 'Rakousko', 'EUR', 45.00, 25.315, '2026-06-18', 1139.18,
                  135, 0, 0, 0, false, false, false,
                  2.5, 1139.18, 474.75, 1613.93)
                ON CONFLICT (travel_order_id, sequence_no) DO NOTHING;
            """, {"fid": fid})
            run_psql_json("""
                INSERT INTO travel.travel_order_total(
                  travel_order_id, total_km, total_hours,
                  transport_amount, meal_amount, lodging_amount, other_amount,
                  gross_amount, advance_amount, balance_amount, balance_rounded
                ) VALUES (
                  :'fid'::uuid, 270, 37.0,
                  949.50, 3417.54, 2800, 0,
                  7167.04, 0, 7167.04, 7167.00
                )
                ON CONFLICT (travel_order_id) DO NOTHING;
            """, {"fid": fid})

        print("[startup] Vzorové cestovní příkazy vytvořeny.")
    except Exception as exc:
        print(f"[startup] Seed vzorových příkazů přeskočen: {exc}")


@app.get("/api/sample-orders")
@require_auth
def get_sample_orders():
    sql = """
      SELECT json_agg(t ORDER BY t."orderNo") AS result
      FROM (
        SELECT
          o.id::text                    AS "id",
          o.order_no                    AS "orderNo",
          o.purpose                     AS "purpose",
          o.destination                 AS "destination",
          o.planned_start_at            AS "startAt",
          o.planned_end_at              AS "endAt",
          o.currency_code               AS "currencyCode",
          totals.total_km               AS "totalKm",
          totals.total_hours            AS "totalHours",
          totals.transport_amount       AS "transportAmount",
          totals.meal_amount            AS "mealAmount",
          totals.lodging_amount         AS "lodgingAmount",
          totals.other_amount           AS "otherAmount",
          totals.gross_amount           AS "grossAmount",
          COALESCE(
            json_agg(
              json_build_object(
                'id',            rl.id::text,
                'sequenceNo',    rl.sequence_no,
                'startAt',       rl.start_at,
                'from',          rl.from_place,
                'to',            rl.to_place,
                'endAt',         rl.end_at,
                'company',       rl.company_or_place,
                'purpose',       rl.purpose,
                'segmentType',   rl.segment_type,
                'transport',     rl.transport_kind,
                'km',            rl.km,
                'fareAmount',    rl.fare_amount,
                'lodgingAmount', rl.lodging_amount,
                'otherAmount',   rl.other_amount,
                'foreignCountryCode',   rl.foreign_country_code,
                'foreignCountryName',   rl.foreign_country_name,
                'foreignCurrencyCode',  rl.foreign_meal_currency,
                'foreignMealRate',      rl.foreign_meal_rate,
                'foreignExchangeRate',  rl.foreign_exchange_rate,
                'foreignMealAmountCzk', rl.foreign_meal_amount_czk,
                'calculatedHours',      rl.calculated_hours,
                'calculatedMealAmount', rl.calculated_meal_amount,
                'calculatedVehicleAmount', rl.calculated_private_vehicle_amount,
                'calculatedTotal',      rl.calculated_total_amount
              ) ORDER BY rl.sequence_no
            ) FILTER (WHERE rl.id IS NOT NULL),
            '[]'::json
          ) AS "routeLines"
        FROM travel.travel_order o
        LEFT JOIN travel.travel_order_total totals ON totals.travel_order_id = o.id
        LEFT JOIN travel.travel_route_line rl ON rl.travel_order_id = o.id
        WHERE o.is_sample = true
        GROUP BY o.id, totals.travel_order_id
      ) t;
    """
    rows = run_psql_json(sql)
    if isinstance(rows, dict):
        result = rows.get("result") or []
    elif isinstance(rows, list):
        result = rows
    else:
        result = []
    return jsonify(result)


# ==== Prihlaseni a synchronizace uzivatelu z Heliosu ====
# Uzivatel se prihlasuje svym LoginId z Heliosu (= SQL login) a heslem do Heliosu.
# Heslo aplikace nikde neuklada: overi ho pokusem o pripojeni na SQL Server.

HELIOS_LOGIN_ENABLED = os.environ.get("HELIOS_LOGIN_ENABLED", "true").lower() in {"1", "true", "yes"}

try:
    import pyodbc as _pyodbc_for_pooling

    # Bez ODBC poolingu: overovaci spojeni s heslem uzivatele se po overeni skutecne zavre
    # (jinak by v poolu zustalo a stare heslo by chvili platilo i po zmene v Heliosu).
    _pyodbc_for_pooling.pooling = False
except ImportError:
    pass
HELIOS_LOGIN_WINDOW_MINUTES = 15
HELIOS_USER_SYNC_INTERVAL_HOURS = float(os.environ.get("HELIOS_USER_SYNC_INTERVAL_HOURS", "6") or 0)
HELIOS_USER_SYNC_MIN_ROWS = 10


def odbc_value(value: str) -> str:
    return "{" + str(value).replace("}", "}}") + "}"


def erp_connect(uid: str, pwd: str, timeout: int = 15):
    import pyodbc

    conn_str = (
        "DRIVER={SQL Server};"
        f"SERVER={ERP_DB_SERVER};"
        f"DATABASE={ERP_DB_NAME};"
        f"UID={odbc_value(uid)};"
        f"PWD={odbc_value(pwd)};"
    )
    return pyodbc.connect(conn_str, timeout=timeout)


def erp_json_value(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    return str(value)


def fetch_erp_users(login_id: str = "") -> list[dict]:
    if not all((ERP_DB_SERVER, ERP_DB_NAME, ERP_DB_USER, ERP_DB_PASSWORD)):
        raise ErpError("ERP database connection is not configured.")
    view = quote_mssql_identifier(ERP_USERS_VIEW)
    sql = f"SELECT * FROM {view}"
    params = []
    if login_id:
        sql += " WHERE LOWER(LTRIM(RTRIM(CAST([LoginId] AS nvarchar(200))))) = LOWER(?)"
        params.append(login_id.strip())
    try:
        with erp_connect(ERP_DB_USER, ERP_DB_PASSWORD) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            columns = [column[0] for column in cursor.description]
            return [
                {column: erp_json_value(value) for column, value in zip(columns, row)}
                for row in cursor.fetchall()
            ]
    except ErpError:
        raise
    except Exception as exc:
        raise ErpError(f"ERP users query failed: {exc}") from exc


def verify_helios_password(login_id: str, password: str) -> str:
    """Vraci ok | invalid | expired | locked | no_access | unavailable."""
    import pyodbc

    try:
        conn = erp_connect(login_id, password, timeout=10)
        conn.close()
        return "ok"
    except pyodbc.Error as exc:
        message = str(exc)
        native_codes = set(re.findall(r"\((\d{4,5})\)", message))
        if native_codes & {"18487", "18488"}:
            return "expired"
        if "18486" in native_codes:
            return "locked"
        if "4060" in native_codes:
            return "no_access"
        if "18456" in native_codes or (exc.args and str(exc.args[0]) == "28000"):
            return "invalid"
        print(f"[helios-login] SQL Server nedostupny: {message[:300]}")
        return "unavailable"


def client_ip_address() -> str:
    # Backend posloucha jen na 127.0.0.1 za nasim nginxem, ktery skutecnou IP PRIPOJUJE na konec
    # X-Forwarded-For. Prvni polozky muze podvrhnout klient, posledni doplnil nas proxy server.
    forwarded = [part.strip() for part in str(request.headers.get("X-Forwarded-For") or "").split(",") if part.strip()]
    if forwarded and request.remote_addr in {"127.0.0.1", "::1"}:
        return forwarded[-1][:64]
    return (request.remote_addr or "")[:64]


# Za neuspech se pocita spatne heslo, neznamy login a rozpracovany pokus (pending),
# ne vypadek SQL Serveru. Limity jdou nastavit v .env; drz je POD prahem zamykani SQL loginu
# (Account lockout threshold v lokalni politice serveru se SQL Serverem, plati pri CHECK_POLICY=ON).
HELIOS_LOGIN_MAX_LOGIN_IP_FAILURES = int(os.environ.get("HELIOS_LOGIN_MAX_LOGIN_IP_FAILURES", "3") or 3)
HELIOS_LOGIN_MAX_LOGIN_FAILURES = int(os.environ.get("HELIOS_LOGIN_MAX_LOGIN_FAILURES", "5") or 5)
HELIOS_LOGIN_MAX_IP_FAILURES = int(os.environ.get("HELIOS_LOGIN_MAX_IP_FAILURES", "50") or 50)


def reserve_helios_login_attempt(login_key: str, client_ip: str) -> str | None:
    """Atomicky zkontroluje limity a zapise rozpracovany pokus (pending).
    Vraci id pokusu, nebo None, kdyz je prihlaseni zablokovane.
    Zamek pres pg_advisory_xact_lock zajisti, ze soubezne pozadavky limit neobejdou:
    kazdy dalsi pozadavek uz vidi pokusy predchozich (i ty, ktere se jeste overuji)."""
    sql = """
      BEGIN;
      SELECT pg_advisory_xact_lock(hashtext('travel.helios_login_attempt'))::text;
      WITH params AS (
        SELECT now() - make_interval(mins => :'window'::int) AS since,
               ARRAY['invalid', 'unknown_login', 'pending']::text[] AS failure_codes
      ),
      last_success AS (
        SELECT COALESCE(max(s.attempted_at), '-infinity'::timestamptz) AS at
        FROM travel.helios_login_attempt s
        WHERE s.login_key = :'login'::citext
          AND s.success
      ),
      failures AS (
        SELECT a.*
        FROM travel.helios_login_attempt a, params
        WHERE NOT a.success
          AND a.error_code = ANY (params.failure_codes)
          AND a.attempted_at > params.since
      ),
      verdict AS (
        SELECT
          (SELECT count(*) FROM failures f, last_success ls
            WHERE f.login_key = :'login'::citext
              AND f.client_ip IS NOT DISTINCT FROM NULLIF(:'ip', '')
              AND f.attempted_at > ls.at) >= :'max_login_ip'::int
          OR (SELECT count(*) FROM failures f, last_success ls
            WHERE f.login_key = :'login'::citext
              AND f.attempted_at > ls.at) >= :'max_login'::int
          OR (SELECT count(*) FROM failures f
            WHERE NULLIF(:'ip', '') IS NOT NULL AND f.client_ip = :'ip') >= :'max_ip'::int
          AS blocked
      ),
      inserted AS (
        INSERT INTO travel.helios_login_attempt(login_key, client_ip, success, error_code)
        SELECT :'login'::citext, NULLIF(:'ip', ''), false, 'pending'
        FROM verdict
        WHERE NOT verdict.blocked
        RETURNING id
      ),
      cleaned AS (
        DELETE FROM travel.helios_login_attempt
        WHERE attempted_at < now() - interval '30 days'
        RETURNING id
      )
      SELECT jsonb_build_object('id', (SELECT id::text FROM inserted))::text;
      COMMIT;
    """
    result = run_psql_json(
        sql,
        {
            "window": HELIOS_LOGIN_WINDOW_MINUTES,
            "max_login_ip": HELIOS_LOGIN_MAX_LOGIN_IP_FAILURES,
            "max_login": HELIOS_LOGIN_MAX_LOGIN_FAILURES,
            "max_ip": HELIOS_LOGIN_MAX_IP_FAILURES,
            "ip": client_ip,
            "login": login_key,
        },
    ) or {}
    return result.get("id") or None


def finish_helios_login_attempt(attempt_id: str | None, success: bool, error_code: str = "", login_key: str = "") -> None:
    if not attempt_id:
        return
    sql = """
      WITH updated AS (
        UPDATE travel.helios_login_attempt
        SET success = :'success'::boolean,
            error_code = NULLIF(:'error_code', ''),
            login_key = COALESCE(NULLIF(:'login', '')::citext, login_key)
        WHERE id = :'id'::bigint
        RETURNING id
      )
      SELECT jsonb_build_object('updated', (SELECT count(*) FROM updated))::text;
    """
    try:
        run_psql_json(
            sql,
            {
                "success": "true" if success else "false",
                "error_code": error_code,
                "id": attempt_id,
                "login": login_key,
            },
        )
    except DatabaseError as exc:
        print(f"[helios-login] Nepodarilo se zapsat vysledek pokusu o prihlaseni: {exc}", flush=True)


def helios_row_to_sync_item(row: dict) -> dict | None:
    login_id = str(pick_erp_value(row, "LoginId") or "").strip()
    personal_number = str(pick_erp_value(row, "Cislo") or "").strip()
    if not login_id or not personal_number:
        return None
    profile = erp_employee_to_profile_payload(row, personal_number, {}, {})
    email = str(pick_erp_value(row, "EmailPrac") or "").strip().lower()
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        email = ""
    return {
        "user_id": None,
        "login": login_id,
        "personal_number": personal_number,
        "helios_employee_id": str(profile.get("helios_employee_id") or personal_number),
        "display_name": profile.get("display_name") or login_id,
        "email": email,
        "phone": profile.get("phone") or "",
        "address": profile.get("address") or "",
        "organization_name": "",
        "cost_center_code": profile.get("cost_center_code") or "",
        "cost_center_name": profile.get("cost_center_name") or "",
        "is_approver": is_truthy_erp(pick_erp_value(row, "Schvalovatel")),
        "payload": row,
    }


def match_helios_sync_items(items: list[dict]) -> list[dict]:
    """Prida k polozkam id existujiciho uzivatele aplikace (LoginId, osobni cislo, Helios ID, login)."""
    sql = """
      SELECT COALESCE(jsonb_agg(to_jsonb(t)), '[]'::jsonb)::text
      FROM (
        SELECT
          u.id::text AS id,
          lower(u.login_name::text) AS login_name,
          lower(u.helios_user_id) AS helios_user_id,
          u.helios_personal_number,
          ep.personal_number,
          ep.helios_employee_id
        FROM travel.app_user u
        LEFT JOIN travel.employee_profile ep ON ep.user_id = u.id
      ) t;
    """
    users = run_psql_json(sql) or []
    users_by_id = {u["id"]: u for u in users}
    by_helios_login = {u["helios_user_id"]: u["id"] for u in users if u.get("helios_user_id")}
    by_personal = {}
    for u in users:
        for key in (u.get("helios_personal_number"), u.get("personal_number")):
            if key:
                by_personal.setdefault(str(key), u["id"])
    by_employee_id = {str(u["helios_employee_id"]): u["id"] for u in users if u.get("helios_employee_id")}
    batch_logins = {item["login"].lower() for item in items}

    # Parovani jen podle LoginId nebo osobniho cisla / Helios ID (ty nastavuje Helios nebo spravce).
    # Shoda login_name s LoginId se zamerne nepouziva: cizi lokalni ucet by mohl prevzit nekdo z Heliosu.
    claimed: set[str] = set()
    matched = []
    for item in items:
        user_id = by_helios_login.get(item["login"].lower())
        if not user_id:
            personal_user = by_personal.get(item["personal_number"])
            employee_user = by_employee_id.get(item["helios_employee_id"])
            if personal_user and employee_user and personal_user != employee_user:
                # Osobni cislo a Helios ID ukazuji na dva ruzne ucty - nehadat, nechat na spravci.
                print(f"[helios-sync] Konflikt uctu pro LoginId {item['login']}: os. cislo a Helios ID patri ruznym uzivatelum, preskakuji", flush=True)
                continue
            user_id = personal_user or employee_user
            linked_login = (users_by_id.get(user_id) or {}).get("helios_user_id") if user_id else None
            if linked_login and linked_login != item["login"].lower():
                # Ucet uz je propojeny s jinym LoginId (osobni cislo/ID zrejme pouzito znovu, nebo zmena
                # loginu). Automaticky neprevzit - cizi data by videl jiny clovek. Vyresi spravce.
                print(f"[helios-sync] Ucet s os. c. {item['personal_number']} uz patri LoginId {linked_login}, preskakuji {item['login']}", flush=True)
                continue
        if user_id and user_id in claimed:
            print(f"[helios-sync] Uzivatel {user_id} uz je sparovany, preskakuji LoginId {item['login']}")
            continue
        if user_id:
            claimed.add(user_id)
        matched.append({**item, "user_id": user_id})
    return matched


def sync_helios_users(rows: list[dict], full_sync: bool = False) -> dict:
    items = [item for item in (helios_row_to_sync_item(row) for row in rows) if item]
    seen_keys: set[tuple[str, str]] = set()
    unique_items = []
    for item in items:
        # LoginId, osobni cislo i Helios ID musi byt v davce jednoznacne (v DB jsou UNIQUE).
        keys = {("login", item["login"].lower()), ("personal", item["personal_number"]), ("employee", item["helios_employee_id"])}
        if keys & seen_keys:
            print(f"[helios-sync] Duplicitni zaznam v pohledu, preskakuji LoginId {item['login']} / os. c. {item['personal_number']}", flush=True)
            continue
        seen_keys |= keys
        unique_items.append(item)
    items = match_helios_sync_items(unique_items)
    deactivate = full_sync and len(items) >= HELIOS_USER_SYNC_MIN_ROWS

    # Osirele profily (uzivatel smazan, user_id = NULL) by blokovaly UNIQUE osobni cislo / Helios ID.
    run_psql_json(
        """
        WITH src AS (
          SELECT * FROM jsonb_to_recordset(:'items'::jsonb) AS s(personal_number text, helios_employee_id text)
        ),
        released AS (
          UPDATE travel.employee_profile ep
          SET personal_number = CASE WHEN ep.personal_number IN (SELECT personal_number FROM src) THEN NULL ELSE ep.personal_number END,
              helios_employee_id = CASE WHEN ep.helios_employee_id IN (SELECT helios_employee_id FROM src) THEN NULL ELSE ep.helios_employee_id END,
              is_active = false
          WHERE ep.user_id IS NULL
            AND (ep.personal_number IN (SELECT personal_number FROM src)
                 OR ep.helios_employee_id IN (SELECT helios_employee_id FROM src))
          RETURNING ep.id
        )
        SELECT jsonb_build_object('released', (SELECT count(*) FROM released))::text;
        """,
        {"items": json.dumps([{"personal_number": i["personal_number"], "helios_employee_id": i["helios_employee_id"]} for i in items])},
    )

    sql = """
      WITH src AS (
        SELECT *
        FROM jsonb_to_recordset(:'items'::jsonb) AS s(
          user_id uuid,
          login text,
          personal_number text,
          helios_employee_id text,
          display_name text,
          email text,
          phone text,
          address text,
          organization_name text,
          cost_center_code text,
          cost_center_name text,
          is_approver boolean,
          payload jsonb
        )
      ),
      updated AS (
        UPDATE travel.app_user u
        SET helios_user_id = s.login,
            helios_personal_number = s.personal_number,
            helios_employee_id = s.helios_employee_id,
            display_name = s.display_name,
            email = COALESCE(NULLIF(s.email, '')::citext, u.email),
            source_system = CASE
              WHEN u.source_system = 'local' THEN 'mixed'::travel.user_source
              ELSE u.source_system
            END,
            is_active = CASE WHEN u.sync_note = 'helios_left' THEN true ELSE u.is_active END,
            sync_note = CASE WHEN u.sync_note = 'helios_left' THEN NULL ELSE u.sync_note END,
            last_synced_at = now(),
            updated_at = now()
        FROM src s
        WHERE s.user_id IS NOT NULL
          AND u.id = s.user_id
        RETURNING u.id, s.login
      ),
      inserted AS (
        INSERT INTO travel.app_user(
          login_name, email, display_name, is_active, source_system,
          helios_user_id, helios_personal_number, helios_employee_id, last_synced_at
        )
        SELECT s.login::citext, NULLIF(s.email, '')::citext, s.display_name, true, 'helios',
               s.login, s.personal_number, s.helios_employee_id, now()
        FROM src s
        WHERE s.user_id IS NULL
        ON CONFLICT DO NOTHING
        RETURNING id, helios_user_id AS login
      ),
      synced AS (
        SELECT id, login FROM updated
        UNION ALL
        SELECT id, login FROM inserted
      ),
      profiles AS (
        INSERT INTO travel.employee_profile(
          user_id, personal_number, display_name, email, address, phone, organization_name,
          cost_center_code, cost_center_name, helios_employee_id, helios_payload, last_synced_at, is_active
        )
        SELECT sy.id, s.personal_number, s.display_name, NULLIF(s.email, '')::citext,
               NULLIF(s.address, ''), NULLIF(s.phone, ''), 'Oresi',
               NULLIF(s.cost_center_code, ''), NULLIF(s.cost_center_name, ''),
               NULLIF(s.helios_employee_id, ''), s.payload, now(), true
        FROM synced sy
        JOIN src s ON lower(s.login) = lower(sy.login)
        ON CONFLICT (user_id) DO UPDATE
        SET personal_number = EXCLUDED.personal_number,
            display_name = EXCLUDED.display_name,
            email = COALESCE(EXCLUDED.email, travel.employee_profile.email),
            address = COALESCE(EXCLUDED.address, travel.employee_profile.address),
            phone = COALESCE(EXCLUDED.phone, travel.employee_profile.phone),
            organization_name = COALESCE(travel.employee_profile.organization_name, EXCLUDED.organization_name),
            cost_center_code = EXCLUDED.cost_center_code,
            cost_center_name = EXCLUDED.cost_center_name,
            helios_employee_id = EXCLUDED.helios_employee_id,
            helios_payload = EXCLUDED.helios_payload,
            last_synced_at = now(),
            is_active = true
        RETURNING user_id
      ),
      roles_added AS (
        INSERT INTO travel.user_role(user_id, role_id)
        SELECT sy.id, r.id
        FROM synced sy
        JOIN src s ON lower(s.login) = lower(sy.login)
        JOIN travel.role r ON r.code = 'employee' OR (r.code = 'approver' AND s.is_approver)
        ON CONFLICT DO NOTHING
        RETURNING user_id
      ),
      roles_removed AS (
        -- Prizak Schvalovatel zrusen v Heliosu: odebrat roli, kterou pridala synchronizace.
        -- Roli nastavenou rucne spravcem (assigned_by vyplneno) synchronizace neprepisuje.
        DELETE FROM travel.user_role ur
        USING synced sy, src s, travel.role r
        WHERE lower(s.login) = lower(sy.login)
          AND ur.user_id = sy.id
          AND ur.role_id = r.id
          AND r.code = 'approver'
          AND NOT COALESCE(s.is_approver, false)
          AND ur.assigned_by IS NULL
        RETURNING ur.user_id
      ),
      linked_active AS (
        SELECT count(*) AS n
        FROM travel.app_user
        WHERE helios_user_id IS NOT NULL AND is_active
      ),
      present AS (
        SELECT DISTINCT lower(value) AS login FROM jsonb_array_elements_text(:'present_logins'::jsonb)
      ),
      deactivation_allowed AS (
        -- Pojistka: kdyz pohled vrati vyrazne mene lidi nez je aktivnich uctu (chyba filtru), nevypinat nikoho.
        SELECT :'deactivate' = 'true'
               AND (SELECT count(*) FROM present) >= 0.8 * (SELECT n FROM linked_active) AS ok
      ),
      deactivated AS (
        -- Kdo z Heliosu zmizel, je vypnut bez ohledu na to, zda ma i lokalni heslo.
        UPDATE travel.app_user u
        SET is_active = false,
            sync_note = 'helios_left',
            updated_at = now()
        WHERE (SELECT ok FROM deactivation_allowed)
          AND u.is_active
          AND u.helios_user_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM src s WHERE lower(s.login) = lower(u.helios_user_id))
          AND NOT EXISTS (SELECT 1 FROM src s WHERE s.user_id = u.id)
          -- radek v pohledu je, jen byl preskocen (duplicita, konflikt) - nevypinat
          AND NOT EXISTS (SELECT 1 FROM present p WHERE p.login = lower(u.helios_user_id))
        RETURNING u.id
      ),
      revoked AS (
        UPDATE travel.auth_session
        SET revoked_at = now()
        WHERE user_id IN (SELECT id FROM deactivated)
          AND revoked_at IS NULL
        RETURNING id
      )
      SELECT jsonb_build_object(
        'source', (SELECT count(*) FROM src),
        'updated', (SELECT count(*) FROM updated),
        'inserted', (SELECT count(*) FROM inserted),
        'skipped', (SELECT count(*) FROM src) - (SELECT count(*) FROM synced),
        'profiles', (SELECT count(*) FROM profiles),
        'rolesAdded', (SELECT count(*) FROM roles_added),
        'rolesRemoved', (SELECT count(*) FROM roles_removed),
        'deactivationBlocked', :'deactivate' = 'true' AND NOT (SELECT ok FROM deactivation_allowed),
        'deactivated', (SELECT count(*) FROM deactivated),
        'users', COALESCE((SELECT jsonb_agg(jsonb_build_object('id', id::text, 'login', login)) FROM synced), '[]'::jsonb)
      )::text;
    """
    present_logins = sorted({
        str(pick_erp_value(row, "LoginId") or "").strip().lower()
        for row in rows
        if str(pick_erp_value(row, "LoginId") or "").strip()
    })

    def run_batch(batch: list[dict], allow_deactivate: bool) -> dict:
        # items musi byt posledni: bind_sql nahrazuje postupne a data nesmi projit dalsim nahrazenim
        return run_psql_json(
            sql,
            {
                "deactivate": "true" if allow_deactivate else "false",
                "present_logins": json.dumps(present_logins, ensure_ascii=False),
                "items": json.dumps(batch, ensure_ascii=False),
            },
        ) or {}

    try:
        result = run_batch(items, deactivate)
    except DatabaseError as exc:
        if len(items) <= 1:
            raise
        # Jeden vadny zaznam nesmi zastavit synchronizaci vsech: zkusit po jednom, bez vypinani.
        print(f"[helios-sync] Hromadna synchronizace selhala, zkousim po jednom: {exc}", flush=True)
        result = {"users": [], "failed": []}
        for item in items:
            try:
                part = run_batch([item], False)
            except DatabaseError as item_exc:
                result["failed"].append(item["login"])
                print(f"[helios-sync] LoginId {item['login']} nelze synchronizovat: {item_exc}", flush=True)
                continue
            for key, value in part.items():
                if key == "users":
                    result["users"].extend(value or [])
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    result[key] = result.get(key, 0) + value
        result["deactivationBlocked"] = bool(deactivate)
    result["fullSync"] = full_sync
    result["deactivationEnabled"] = deactivate
    return result


def run_full_helios_user_sync(trigger: str = "") -> dict:
    rows = fetch_erp_users()
    result = sync_helios_users(rows, full_sync=True)
    summary = {k: v for k, v in result.items() if k != "users"}
    print(f"[helios-sync] Uzivatele ({trigger or 'manual'}): {summary}", flush=True)
    return summary


def load_session_user(user_id: str) -> dict | None:
    sql = """
      SELECT COALESCE(to_jsonb(t), '{}'::jsonb)::text
      FROM (
        SELECT
          u.id::text AS user_id,
          u.login_name::text AS login_name,
          u.email::text AS email,
          u.display_name,
          u.is_active,
          COALESCE(array_agg(r.code ORDER BY r.code) FILTER (WHERE r.code IS NOT NULL), ARRAY[]::text[]) AS roles
        FROM travel.app_user u
        LEFT JOIN travel.user_role ur ON ur.user_id = u.id
        LEFT JOIN travel.role r ON r.id = ur.role_id
        WHERE u.id = :'user_id'::uuid
        GROUP BY u.id, u.login_name, u.email, u.display_name, u.is_active
      ) t;
    """
    return run_psql_json(sql, {"user_id": user_id}) or None


def is_local_only_login(login_name: str) -> bool:
    """Lokalni ucet bez vazby na Helios (napr. admin): spatne heslo se nema zkouset proti Heliosu."""
    sql = """
      SELECT jsonb_build_object('local', EXISTS (
        SELECT 1
        FROM travel.app_user u
        JOIN travel.local_auth_identity i ON i.user_id = u.id
        WHERE u.login_name = :'login'::citext
          AND u.helios_user_id IS NULL
      ))::text;
    """
    return bool((run_psql_json(sql, {"login": login_name}) or {}).get("local"))


def after_helios_login_success(user_id: str) -> dict:
    """Vynuluje pocitadlo chyb lokalniho hesla (neuspech lokalni vetve pred Heliosem neni chyba)
    a zjisti, jestli ma uzivatel nejaka vozidla."""
    sql = """
      WITH reset AS (
        UPDATE travel.local_auth_identity
        SET failed_attempts = 0, locked_until = NULL
        WHERE user_id = :'user_id'::uuid
          AND (failed_attempts > 0 OR locked_until IS NOT NULL)
        RETURNING user_id
      )
      SELECT jsonb_build_object(
        'vehicles', (SELECT count(*) FROM travel.vehicle v WHERE v.owner_user_id = :'user_id'::uuid AND v.is_active)
      )::text;
    """
    return run_psql_json(sql, {"user_id": user_id}) or {}


def helios_authenticate(login_name: str, password: str) -> tuple[dict | None, str, int]:
    invalid = (None, "invalid_credentials", 401)
    if not HELIOS_LOGIN_ENABLED or "@" in login_name or len(login_name) > 128:
        return invalid
    if is_local_only_login(login_name):
        return invalid

    client_ip = client_ip_address()
    # Pokus se zapise (pending) jeste pred dotazem do Heliosu: limit plati i pro neznamy login
    # a soubezne pozadavky ho neobejdou.
    attempt_id = reserve_helios_login_attempt(login_name[:128], client_ip)
    if not attempt_id:
        return None, "too_many_attempts", 429

    try:
        rows = fetch_erp_users(login_name)
    except ErpError as exc:
        print(f"[helios-login] Pohled uzivatelu nedostupny: {exc}", flush=True)
        finish_helios_login_attempt(attempt_id, False, "unavailable")
        return None, "helios_unavailable", 503
    if len(rows) != 1:
        # LoginId neni v pohledu (nebo neni jednoznacne) - na SQL Server se vubec nezkousime pripojit
        finish_helios_login_attempt(attempt_id, False, "unknown_login")
        return invalid

    row = rows[0]
    login_id = str(pick_erp_value(row, "LoginId") or "").strip()
    status = verify_helios_password(login_id, password)
    finish_helios_login_attempt(attempt_id, status == "ok", "" if status == "ok" else status, login_id)
    if status == "invalid":
        return invalid
    if status == "expired":
        return None, "helios_password_expired", 401
    if status == "locked":
        return None, "helios_login_locked", 403
    if status == "no_access":
        return None, "helios_no_access", 403
    if status != "ok":
        return None, "helios_unavailable", 503

    try:
        result = sync_helios_users([row], full_sync=False)
    except DatabaseError as exc:
        print(f"[helios-login] Synchronizace uzivatele {login_id} selhala: {exc}", flush=True)
        return None, "helios_user_conflict", 409
    synced = result.get("users") or []
    if not synced:
        print(f"[helios-login] LoginId {login_id} se nepodarilo sparovat ani zalozit: {result}", flush=True)
        return None, "helios_user_conflict", 409
    user_id = synced[0]["id"]

    user = load_session_user(user_id)
    if not user or not user.get("is_active"):
        return None, "account_disabled", 403
    user.pop("is_active", None)

    state = after_helios_login_success(user_id)
    # Vozidla z Heliosu jen pri prvnim prihlaseni (zadna vozidla v aplikaci). Pozdejsi upravy
    # uzivatele neprepisujeme; aktualizaci z Heliosu spusti tlacitko v profilu.
    if not int(state.get("vehicles") or 0):
        personal_number = str(pick_erp_value(row, "Cislo") or "").strip()
        try:
            vehicle_payloads = [
                vehicle
                for vehicle in (
                    erp_vehicle_to_payload(vehicle_row, personal_number, index)
                    for index, vehicle_row in enumerate(fetch_erp_vehicles(personal_number) or [])
                )
                if vehicle
            ]
            save_erp_vehicles(user_id, vehicle_payloads)
        except Exception as exc:
            print(f"[helios-login] Vozidla pro {login_id} se nepodarilo nacist: {exc}", flush=True)

    return user, "", 200


@app.post("/api/admin/users/helios-sync")
@require_role("admin")
def admin_helios_user_sync():
    try:
        return jsonify({"sync": run_full_helios_user_sync("admin")})
    except ErpError as exc:
        return jsonify({"error": "helios_unavailable", "message": str(exc)}), 503


def start_helios_user_sync_thread() -> None:
    if HELIOS_USER_SYNC_INTERVAL_HOURS <= 0 or not HELIOS_LOGIN_ENABLED:
        return
    import threading
    import time

    def loop():
        time.sleep(60)
        while True:
            try:
                run_full_helios_user_sync("scheduled")
            except Exception as exc:
                print(f"[helios-sync] Synchronizace uzivatelu selhala: {exc}")
            time.sleep(HELIOS_USER_SYNC_INTERVAL_HOURS * 3600)

    threading.Thread(target=loop, name="helios-user-sync", daemon=True).start()


if __name__ == "__main__":
    # Migrace: přidá nové sloupce pro jednotlivá jídla zdarma (pokud ještě neexistují).
    # Pokud aplikační uživatel nemá DDL oprávnění, migrace se přeskočí — spusť ručně jako postgres.
    try:
        run_psql_json("""
            ALTER TABLE travel.travel_route_line
              ADD COLUMN IF NOT EXISTS free_meal_breakfast BOOLEAN NOT NULL DEFAULT FALSE,
              ADD COLUMN IF NOT EXISTS free_meal_lunch     BOOLEAN NOT NULL DEFAULT FALSE,
              ADD COLUMN IF NOT EXISTS free_meal_dinner    BOOLEAN NOT NULL DEFAULT FALSE;
        """)
    except Exception as exc:
        print(f"[startup] Migrace přeskočena (spusť jako postgres nebo ručně): {exc}")
    try:
        run_psql_json("""
            ALTER TABLE travel.travel_order
              ADD COLUMN IF NOT EXISTS is_sample BOOLEAN NOT NULL DEFAULT FALSE;
        """)
    except Exception as exc:
        print(f"[startup] Migrace is_sample přeskočena: {exc}")
    try:
        seed_sample_orders()
    except Exception as exc:
        print(f"[startup] seed_sample_orders failed: {exc}")
    start_helios_user_sync_thread()
    app.run(
        host=APP_HOST,
        port=APP_PORT,
        debug=os.environ.get("TRAVEL_DEBUG") == "1",
        use_reloader=False,
    )
