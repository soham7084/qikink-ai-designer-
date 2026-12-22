import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from functools import wraps
from flask import g, jsonify, request

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SESSION_COOKIE = "qikink_admin_token"
TOKEN_TTL_SEC = 24 * 3600
_EPHEMERAL_SECRET = secrets.token_hex(32)
_BLOCKED_ADMIN_IDS: set[int] = set()


def load_root_dotenv() -> None:
    env_path = os.path.join(ROOT_DIR, ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if key and key not in os.environ:
                os.environ[key] = val


def _secret_bytes() -> bytes:
    raw = os.environ.get("ADMIN_SESSION_SECRET", "").strip()
    if raw:
        return raw.encode("utf-8")
    seed = "|".join(
        os.environ.get(k, "").strip()
        for k in ("TURSO_AUTH_TOKEN", "CLOUDINARY_API_SECRET", "GEMINI_API_KEY")
        if os.environ.get(k, "").strip()
    )
    if seed:
        return hashlib.sha256(seed.encode("utf-8")).digest()
    return _EPHEMERAL_SECRET.encode("utf-8")


def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D+", "", str(phone or ""))
    return digits[-10:] if len(digits) > 10 else digits


def hash_password(plain: str) -> str:
    salt = secrets.token_hex(16)
    iters = 200_000
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), iters)
    return f"pbkdf2_sha256${iters}${salt}${dk.hex()}"


def verify_password(plain: str, stored: str) -> bool:
    s = str(stored or "")
    if s.startswith("pbkdf2_sha256$"):
        try:
            _, iters_s, salt, expected_hex = s.split("$", 3)
            dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), int(iters_s))
            return hmac.compare_digest(dk.hex(), expected_hex)
        except Exception:
            return False
    return bool(s) and hmac.compare_digest(plain, s)


def load_admin_accounts() -> list[dict]:
    """
    Loads up to 3 full-access admin accounts from .env:
      - ADMIN_USERS_JSON='[{"name":"...","email":"...","phone":"...","password_hash":"..."}]'
      - or ADMIN_1_EMAIL / ADMIN_1_PHONE / ADMIN_1_PASSWORD (up to ADMIN_3_*)
    Never hardcodes credentials in source code.
    """
    load_root_dotenv()
    accounts: list[dict] = []

    raw_json = os.environ.get("ADMIN_USERS_JSON", "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                for idx, item in enumerate(parsed[:3], start=1):
                    if not isinstance(item, dict):
                        continue
                    pw_val = str(item.get("password_hash") or item.get("password") or "").strip()
                    email = str(item.get("email") or "").strip().lower()
                    phone = normalize_phone(item.get("phone") or "")
                    if not pw_val or (not email and not phone):
                        continue
                    accounts.append({
                        "id": idx,
                        "name": str(item.get("name") or f"Admin {idx}").strip(),
                        "email": email,
                        "phone": phone,
                        "secret": pw_val,
                        "is_hashed": pw_val.startswith("pbkdf2_sha256$"),
                    })
        except json.JSONDecodeError:
            pass

    if not accounts:
        for idx in (1, 2, 3):
            email = os.environ.get(f"ADMIN_{idx}_EMAIL", "").strip().lower()
            phone = normalize_phone(os.environ.get(f"ADMIN_{idx}_PHONE", ""))
            pw_val = (
                os.environ.get(f"ADMIN_{idx}_PASSWORD_HASH", "").strip()
                or os.environ.get(f"ADMIN_{idx}_PASSWORD", "").strip()
            )
            name = os.environ.get(f"ADMIN_{idx}_NAME", f"Admin {idx}").strip()
            if pw_val and (email or phone):
                accounts.append({
                    "id": idx,
                    "name": name,
                    "email": email,
                    "phone": phone,
                    "secret": pw_val,
                    "is_hashed": pw_val.startswith("pbkdf2_sha256$"),
                })

    return accounts


def list_admins_safe() -> list[dict]:
    return [
        {
            "id": a["id"],
            "name": a["name"],
            "email": a["email"],
            "phone": a["phone"],
            "role": "Full Admin",
            "password_mode": "PBKDF2 Hash" if a["is_hashed"] else "Env Secret",
        }
        for a in load_admin_accounts()
    ]


def authenticate_admin(identifier: str, password: str) -> dict | None:
    accounts = load_admin_accounts()
    if not accounts:
        return None
    raw_id = str(identifier or "").strip()
    in_email = raw_id.lower()
    in_phone = normalize_phone(raw_id)

    for acc in accounts:
        email_match = bool(acc["email"] and in_email and hmac.compare_digest(in_email, acc["email"]))
        phone_match = bool(acc["phone"] and in_phone and hmac.compare_digest(in_phone, acc["phone"]))
        if (email_match or phone_match) and verify_password(str(password or ""), acc["secret"]):
            return {
                "id": acc["id"],
                "name": acc["name"],
                "email": acc["email"],
                "phone": acc["phone"],
                "role": "Full Admin",
            }
    return None


def create_token(admin_info: dict) -> str:
    payload = {
        "sub": admin_info.get("email") or admin_info.get("phone"),
        "id": admin_info.get("id"),
        "name": admin_info.get("name"),
        "email": admin_info.get("email"),
        "phone": admin_info.get("phone"),
        "exp": int(time.time()) + TOKEN_TTL_SEC,
    }
    b64 = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    sig = hmac.new(_secret_bytes(), b64.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_token(token: str) -> dict | None:
    try:
        b64, sig = str(token or "").split(".", 1)
        expected = hmac.new(_secret_bytes(), b64.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return data
    except Exception:
        return None


def extract_request_token() -> str:
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return str(request.cookies.get(SESSION_COOKIE) or "").strip()


DEFAULT_MAX_ADMINS = 3


def ensure_admin_table(db_holder: dict, exec_fn) -> None:
    exec_fn(
        db_holder,
        """
        CREATE TABLE IF NOT EXISTS admin_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT DEFAULT '',
            email TEXT UNIQUE NOT NULL,
            phone TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT DEFAULT 'ADMIN',
            status TEXT DEFAULT 'ACTIVE',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    cols = {str(r[1]).lower() for r in exec_fn(db_holder, "PRAGMA table_info(admin_users)").rows}
    if "role" not in cols:
        exec_fn(db_holder, "ALTER TABLE admin_users ADD COLUMN role TEXT DEFAULT 'ADMIN'")
    if "status" not in cols:
        exec_fn(db_holder, "ALTER TABLE admin_users ADD COLUMN status TEXT DEFAULT 'ACTIVE'")

    exec_fn(
        db_holder,
        """
        CREATE TABLE IF NOT EXISTS admin_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    # Ensure the earliest admin is SUPER_ADMIN if none is marked yet
    has_super = int(
        exec_fn(db_holder, "SELECT COUNT(*) FROM admin_users WHERE UPPER(COALESCE(role,'')) = 'SUPER_ADMIN'").rows[0][0]
        or 0
    )
    if has_super == 0:
        first = exec_fn(db_holder, "SELECT id FROM admin_users ORDER BY id ASC LIMIT 1").rows
        if first:
            exec_fn(
                db_holder,
                "UPDATE admin_users SET role = 'SUPER_ADMIN', status = 'ACTIVE' WHERE id = ?",
                [first[0][0]],
            )


def get_max_admins(db_holder: dict, exec_fn) -> int:
    ensure_admin_table(db_holder, exec_fn)
    rows = exec_fn(db_holder, "SELECT value FROM admin_settings WHERE key = 'max_admins' LIMIT 1").rows
    if rows:
        try:
            return max(1, min(20, int(rows[0][0])))
        except Exception:
            pass
    return DEFAULT_MAX_ADMINS


def set_max_admins(db_holder: dict, exec_fn, value: int) -> int:
    ensure_admin_table(db_holder, exec_fn)
    val = int(value)
    if val < 1 or val > 20:
        raise ValueError("Max admins must be between 1 and 20.")
    exec_fn(
        db_holder,
        """
        INSERT INTO admin_settings (key, value, updated_at)
        VALUES ('max_admins', ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
        """,
        [str(val)],
    )
    return val


def register_db_admin(db_holder: dict, exec_fn, name: str, email: str, phone: str, password: str) -> dict:
    ensure_admin_table(db_holder, exec_fn)
    clean_name = str(name or "").strip()
    clean_email = str(email or "").strip().lower()
    clean_phone = normalize_phone(phone)
    pw = str(password or "")

    if not clean_name:
        raise ValueError("Name is required.")
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", clean_email):
        raise ValueError("Please enter a valid Gmail / email address.")
    if len(clean_phone) < 10:
        raise ValueError("Please enter a valid phone number (at least 10 digits).")
    if len(pw) < 8:
        raise ValueError("Password must be at least 8 characters.")

    total_cnt = int(exec_fn(db_holder, "SELECT COUNT(*) FROM admin_users").rows[0][0] or 0)
    active_cnt = int(
        exec_fn(db_holder, "SELECT COUNT(*) FROM admin_users WHERE UPPER(COALESCE(status,'ACTIVE')) = 'ACTIVE'").rows[0][0]
        or 0
    )
    max_admins = get_max_admins(db_holder, exec_fn)

    if total_cnt > 0 and active_cnt >= max_admins:
        raise PermissionError(
            f"Admin limit ({max_admins}) reached. Ask the Super Admin to increase the limit."
        )

    dup = exec_fn(
        db_holder,
        "SELECT id FROM admin_users WHERE LOWER(email) = ? OR phone = ? LIMIT 1",
        [clean_email, clean_phone],
    ).rows
    if dup:
        raise ValueError("An admin account with this email or phone already exists.")

    role = "SUPER_ADMIN" if total_cnt == 0 else "ADMIN"
    status = "ACTIVE" if total_cnt == 0 else "PENDING"
    pw_hash = hash_password(pw)
    exec_fn(
        db_holder,
        "INSERT INTO admin_users (name, email, phone, password_hash, role, status) VALUES (?, ?, ?, ?, ?, ?)",
        [clean_name, clean_email, clean_phone, pw_hash, role, status],
    )
    row = exec_fn(
        db_holder,
        "SELECT id, name, email, phone, role, status FROM admin_users WHERE LOWER(email) = ? LIMIT 1",
        [clean_email],
    ).rows[0]
    return {"id": row[0], "name": row[1], "email": row[2], "phone": row[3], "role": row[4], "status": row[5]}


def list_all_admins_safe(db_holder: dict | None = None, exec_fn=None) -> list[dict]:
    items = []
    seen = set()
    if db_holder is not None and exec_fn is not None:
        try:
            ensure_admin_table(db_holder, exec_fn)
            rows = exec_fn(
                db_holder,
                "SELECT id, name, email, phone, COALESCE(role,'ADMIN'), COALESCE(status,'ACTIVE') FROM admin_users ORDER BY id ASC",
            ).rows
            for aid, name, email, phone, role, status in rows:
                key = (str(email).lower(), normalize_phone(phone))
                seen.add(key)
                items.append({
                    "id": aid,
                    "name": name or f"Admin {aid}",
                    "email": email,
                    "phone": phone,
                    "role": str(role or "ADMIN").upper(),
                    "status": str(status or "ACTIVE").upper(),
                    "password_mode": "Turso PBKDF2",
                })
        except Exception:
            pass
    for a in list_admins_safe():
        key = (a["email"], a["phone"])
        if key not in seen:
            items.append({**a, "role": "ADMIN", "status": "ACTIVE"})
    return items


def update_admin_status(db_holder: dict, exec_fn, admin_id: int, new_status: str) -> dict:
    ensure_admin_table(db_holder, exec_fn)
    st = str(new_status or "").upper().strip()
    if st not in ("ACTIVE", "REVOKED"):
        raise ValueError("Status must be ACTIVE or REVOKED.")
    rows = exec_fn(
        db_holder,
        "SELECT id, name, email, phone, COALESCE(role,'ADMIN'), COALESCE(status,'ACTIVE') FROM admin_users WHERE id = ? LIMIT 1",
        [admin_id],
    ).rows
    if not rows:
        raise KeyError("Admin not found.")
    _, name, email, phone, role, _ = rows[0]
    if str(role).upper() == "SUPER_ADMIN":
        raise ValueError("Super Admin status cannot be modified.")
    if st == "ACTIVE":
        active_cnt = int(
            exec_fn(db_holder, "SELECT COUNT(*) FROM admin_users WHERE UPPER(COALESCE(status,'ACTIVE')) = 'ACTIVE'").rows[0][0]
            or 0
        )
        max_admins = get_max_admins(db_holder, exec_fn)
        if active_cnt >= max_admins:
            raise PermissionError(f"Active admin limit ({max_admins}) reached. Increase Max Admins first.")
    exec_fn(db_holder, "UPDATE admin_users SET status = ? WHERE id = ?", [st, admin_id])
    if st == "ACTIVE":
        _BLOCKED_ADMIN_IDS.discard(int(admin_id))
    else:
        _BLOCKED_ADMIN_IDS.add(int(admin_id))
    return {"id": admin_id, "name": name, "email": email, "phone": phone, "role": role, "status": st}


def delete_db_admin(db_holder: dict, exec_fn, admin_id: int) -> None:
    ensure_admin_table(db_holder, exec_fn)
    rows = exec_fn(db_holder, "SELECT COALESCE(role,'ADMIN') FROM admin_users WHERE id = ? LIMIT 1", [admin_id]).rows
    if not rows:
        raise KeyError("Admin not found.")
    if str(rows[0][0]).upper() == "SUPER_ADMIN":
        raise ValueError("Super Admin account cannot be deleted.")
    exec_fn(db_holder, "DELETE FROM admin_users WHERE id = ?", [admin_id])
    _BLOCKED_ADMIN_IDS.add(int(admin_id))


def authenticate_admin_any(identifier: str, password: str, db_holder: dict | None = None, exec_fn=None) -> dict | None:
    if db_holder is not None and exec_fn is not None:
        ensure_admin_table(db_holder, exec_fn)
        raw_id = str(identifier or "").strip()
        in_email = raw_id.lower()
        in_phone = normalize_phone(raw_id)
        rows = exec_fn(
            db_holder,
            "SELECT id, name, email, phone, password_hash, COALESCE(role,'ADMIN'), COALESCE(status,'ACTIVE') FROM admin_users ORDER BY id ASC",
        ).rows
        for aid, name, email, phone, pw_hash, role, status in rows:
            email_ok = bool(email and in_email and hmac.compare_digest(in_email, str(email).lower()))
            phone_ok = bool(phone and in_phone and hmac.compare_digest(in_phone, normalize_phone(phone)))
            if (email_ok or phone_ok) and verify_password(str(password or ""), pw_hash):
                st_u = str(status or "ACTIVE").upper()
                if st_u == "PENDING":
                    raise PermissionError("Your account is pending Super Admin approval.")
                if st_u != "ACTIVE":
                    raise PermissionError("Your admin access has been revoked by the Super Admin.")
                return {
                    "id": aid,
                    "name": name or f"Admin {aid}",
                    "email": email,
                    "phone": phone,
                    "role": str(role or "ADMIN").upper(),
                    "status": st_u,
                }
    found = authenticate_admin(identifier, password)
    if found:
        return {**found, "role": "ADMIN", "status": "ACTIVE"}
    return None


def create_token(admin_info: dict) -> str:
    payload = {
        "sub": admin_info.get("email") or admin_info.get("phone"),
        "id": admin_info.get("id"),
        "name": admin_info.get("name"),
        "email": admin_info.get("email"),
        "phone": admin_info.get("phone"),
        "role": admin_info.get("role", "ADMIN"),
        "exp": int(time.time()) + TOKEN_TTL_SEC,
    }
    b64 = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    sig = hmac.new(_secret_bytes(), b64.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_token(token: str) -> dict | None:
    try:
        b64, sig = str(token or "").split(".", 1)
        expected = hmac.new(_secret_bytes(), b64.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(base64.urlsafe64decode(b64.encode("ascii")) if False else base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return data
    except Exception:
        return None


def extract_request_token() -> str:
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return str(request.cookies.get(SESSION_COOKIE) or "").strip()


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = extract_request_token()
        claims = verify_token(token)
        if not claims:
            return jsonify({"error": "Authentication required."}), 401
        if claims.get("id") in _BLOCKED_ADMIN_IDS:
            return jsonify({"error": "Your admin access has been revoked."}), 401
        g.admin = claims
        return fn(*args, **kwargs)

    return wrapper


def require_super_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = extract_request_token()
        claims = verify_token(token)
        if not claims:
            return jsonify({"error": "Authentication required."}), 401
        if str(claims.get("role") or "").upper() != "SUPER_ADMIN":
            return jsonify({"error": "Only the Super Admin can manage admin limits or permissions."}), 403
        g.admin = claims
        return fn(*args, **kwargs)

    return wrapper
