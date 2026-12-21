import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import webbrowser
import zipfile
from collections import deque
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import cloudinary
import cloudinary.api
import cloudinary.uploader
import requests
from PIL import Image

from review_jobs import (
    _load_dotenv_if_missing,
    _parse_media,
    exec_with_reconnect,
    get_db_client,
    record_decision,
)

_load_dotenv_if_missing()

from template_assets_sync import (
    SUPPORTED_IMAGE_EXTS,
    clean_slug,
    infer_colour_from_name,
    infer_side_from_name,
    is_excluded_template_file,
    prepare_png_for_upload,
    sync_sku_template_paths,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONSOLE_HTML_PATH = os.path.join(BASE_DIR, "review_console.html")

_JOB_ID_RE = re.compile(r"^/api/jobs/([^/]+)/decision$")
_ACTION_MAP = {"approve": "a", "regenerate": "r", "reject": "x"}
_DB_LOCK = threading.Lock()
_DB_HOLDER: dict = {}

_SESSION_COOKIE = "qikink_admin_session"
_SESSION_TTL_SEC = 24 * 3600
_EPHEMERAL_SECRET = secrets.token_hex(32)

_PIPELINE_LOCK = threading.Lock()
_PIPELINE_STATE: dict = {
    "running": False,
    "task": None,
    "started_at": None,
    "finished_at": None,
    "exit_code": None,
    "logs": deque(maxlen=120),
}

_PIPELINE_COMMANDS = {
    "scraper": ("scraper.py", {}),
    "sku_sync": ("sku_sync.py", {}),
    "catalog_sync": ("catalog_sync.py", {}),
    "template_assets_sync": ("template_assets_sync.py", {}),
    "prompt_engineer": ("prompt_engineer.py", {}),
    "designer_worker_one": ("designer_worker.py", {"MAX_JOBS_PER_RUN": "1"}),
}


def _session_secret() -> bytes:
    raw = os.environ.get("ADMIN_SESSION_SECRET", "").strip() or _EPHEMERAL_SECRET
    return raw.encode("utf-8")


def _normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D+", "", str(phone or ""))
    return digits[-10:] if len(digits) > 10 else digits


def _hash_password(plain: str) -> str:
    salt = secrets.token_hex(16)
    iters = 200_000
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), iters)
    return f"pbkdf2_sha256${iters}${salt}${dk.hex()}"


def _verify_password_hash(plain: str, pw_hash: str) -> bool:
    if not str(pw_hash or "").startswith("pbkdf2_sha256$"):
        return False
    try:
        _, iters_s, salt, expected_hex = pw_hash.split("$", 3)
        dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), int(iters_s))
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def ensure_admin_auth_tables() -> None:
    with _DB_LOCK:
        exec_with_reconnect(
            _DB_HOLDER,
            """
            CREATE TABLE IF NOT EXISTS admin_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT DEFAULT '',
                email TEXT UNIQUE NOT NULL,
                phone TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """,
        )


def _admin_exists() -> bool:
    ensure_admin_auth_tables()
    with _DB_LOCK:
        cnt = exec_with_reconnect(_DB_HOLDER, "SELECT COUNT(*) FROM admin_users").rows[0][0]
    return int(cnt or 0) > 0


def register_first_admin(name: str, email: str, phone: str, password: str) -> dict:
    ensure_admin_auth_tables()
    clean_name = str(name or "").strip()
    clean_email = str(email or "").strip().lower()
    clean_phone = _normalize_phone(phone)
    pw = str(password or "")

    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", clean_email):
        raise ValueError("Please enter a valid Gmail / email address.")
    if len(clean_phone) < 10:
        raise ValueError("Please enter a valid phone number (at least 10 digits).")
    if len(pw) < 8:
        raise ValueError("Password must be at least 8 characters.")

    pw_hash = _hash_password(pw)
    with _DB_LOCK:
        cnt = int(exec_with_reconnect(_DB_HOLDER, "SELECT COUNT(*) FROM admin_users").rows[0][0] or 0)
        if cnt > 0:
            raise PermissionError("An admin account is already registered. Please sign in.")
        exec_with_reconnect(
            _DB_HOLDER,
            "INSERT INTO admin_users (name, email, phone, password_hash) VALUES (?, ?, ?, ?)",
            [clean_name, clean_email, clean_phone, pw_hash],
        )
    return {"name": clean_name, "email": clean_email, "phone": clean_phone}


def _find_admin_by_credentials(email: str, phone: str, password: str) -> dict | None:
    ensure_admin_auth_tables()
    in_email = str(email or "").strip().lower()
    in_phone = _normalize_phone(phone)
    if not in_email and not in_phone:
        return None

    with _DB_LOCK:
        rows = exec_with_reconnect(
            _DB_HOLDER,
            "SELECT id, name, email, phone, password_hash FROM admin_users ORDER BY id ASC LIMIT 5",
        ).rows

    for aid, name, db_email, db_phone, pw_hash in rows:
        email_ok = not in_email or hmac.compare_digest(in_email, str(db_email).lower())
        phone_ok = not in_phone or hmac.compare_digest(in_phone, _normalize_phone(db_phone))
        if email_ok and phone_ok and _verify_password_hash(str(password or ""), pw_hash):
            return {"id": aid, "name": name, "email": db_email, "phone": db_phone}
    return None


def create_session_token(identity: str) -> str:
    exp = int(time.time()) + _SESSION_TTL_SEC
    payload = base64.urlsafe_b64encode(json.dumps({"sub": identity, "exp": exp}).encode("utf-8")).decode("ascii")
    sig = hmac.new(_session_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token: str) -> str | None:
    try:
        payload_b64, sig = str(token or "").split(".", 1)
        expected_sig = hmac.new(_session_secret(), payload_b64.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return str(data.get("sub") or "")
    except Exception:
        return None


def _ensure_cloudinary_config() -> bool:
    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return False
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)
    return True


def _extract_tag(prompt_text: str, label: str) -> str:
    m = re.search(rf"{re.escape(label)}\s*:\s*([^|]+)", str(prompt_text or ""), re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _serialize_job_row(row) -> dict:
    job_id, category, raw_prompt, image_url, score, notes, human_feedback, attempts, status = row
    print_file, mockups = _parse_media(image_url)
    text = str(raw_prompt or "").strip()

    meta = None
    graphic_brief = text
    if text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                meta = parsed
                graphic_brief = str(parsed.get("graphic_brief") or parsed.get("prompt") or "")
        except json.JSONDecodeError:
            pass

    product_code = str(category or (meta or {}).get("product_code") or _extract_tag(text, "Code") or "APPAREL").upper()
    if meta:
        article_type = str(meta.get("article_type") or "")
        article_name = str(meta.get("design_title") or article_type.replace("_", " ").title() or f"{product_code} Design")
        print_type = str(meta.get("print_method") or "dtf").upper()
        placement_side = str(meta.get("placement_summary") or ", ".join(meta.get("placements") or []) or "front")
    else:
        article_type = ""
        article_name = _extract_tag(text, "Article") or f"{product_code} Design"
        print_type = (_extract_tag(text, "Print") or "DTF").upper()
        placement_side = _extract_tag(text, "Side") or "front"

    return {
        "job_id": job_id,
        "category": category,
        "product_code": product_code,
        "article_type": article_type,
        "article_name": article_name,
        "print_type": print_type,
        "placement_side": placement_side,
        "art_director_score": int(score or 0),
        "attempt_count": int(attempts or 0),
        "status": status or "AWAITING_HUMAN",
        "prompt": text,
        "graphic_brief": graphic_brief,
        "critique_notes": str(notes or ""),
        "human_feedback": str(human_feedback or ""),
        "print_file": print_file or "",
        "mockups": mockups or {},
        "has_media": bool(print_file or mockups),
    }


def _fetch_status_counts() -> dict:
    counts = {
        "AWAITING_HUMAN": 0,
        "APPROVED": 0,
        "READY_FOR_GPU": 0,
        "IN_PROGRESS": 0,
        "REJECTED": 0,
    }
    with _DB_LOCK:
        rows = exec_with_reconnect(
            _DB_HOLDER,
            "SELECT status, COUNT(*) FROM design_jobs GROUP BY status",
        ).rows
    for status, cnt in rows:
        counts[str(status or "").upper()] = int(cnt or 0)
    return counts


def _fetch_jobs(include_all: bool = False) -> list[dict]:
    with _DB_LOCK:
        if include_all:
            sql = """
                SELECT job_id, category, prompt, image_url, art_director_score,
                       critique_notes, human_feedback, attempt_count, status
                FROM design_jobs
                ORDER BY
                    CASE status
                        WHEN 'AWAITING_HUMAN' THEN 0
                        WHEN 'IN_PROGRESS' THEN 1
                        WHEN 'APPROVED' THEN 2
                        WHEN 'REJECTED' THEN 3
                        ELSE 4
                    END,
                    CASE WHEN image_url IS NOT NULL AND image_url != '' THEN 0 ELSE 1 END,
                    rowid DESC
                LIMIT 250
            """
        else:
            sql = """
                SELECT job_id, category, prompt, image_url, art_director_score,
                       critique_notes, human_feedback, attempt_count, status
                FROM design_jobs
                WHERE status = 'AWAITING_HUMAN'
                ORDER BY
                    CASE WHEN image_url IS NOT NULL AND image_url != '' THEN 0 ELSE 1 END,
                    rowid DESC
                LIMIT 250
            """
        rows = exec_with_reconnect(_DB_HOLDER, sql).rows
    return [_serialize_job_row(r) for r in rows]


def _apply_decision(job_id: str, action: str, feedback: str) -> tuple[dict, str, dict]:
    decision = _ACTION_MAP.get(action)
    if not decision:
        raise ValueError(f"Unsupported action: {action!r}")

    clean_fb = str(feedback or "").strip()
    if decision == "r" and not clean_fb:
        raise ValueError("Feedback is required when regenerating a job.")

    with _DB_LOCK:
        rows = exec_with_reconnect(
            _DB_HOLDER,
            """
            SELECT job_id, category, prompt, image_url, art_director_score,
                   critique_notes, human_feedback, attempt_count, status
            FROM design_jobs
            WHERE job_id = ?
            LIMIT 1
            """,
            [job_id],
        ).rows
        if not rows:
            raise KeyError(f"Job not found: {job_id}")

        _, category, raw_prompt, image_url, _, existing_notes, existing_human_fb, _, _ = rows[0]
        outcome = record_decision(
            _DB_HOLDER,
            job_id,
            raw_prompt,
            existing_notes,
            decision,
            clean_fb,
            category=category,
            image_url=image_url,
            existing_human_feedback=existing_human_fb,
        )

        updated_rows = exec_with_reconnect(
            _DB_HOLDER,
            """
            SELECT job_id, category, prompt, image_url, art_director_score,
                   critique_notes, human_feedback, attempt_count, status
            FROM design_jobs
            WHERE job_id = ?
            LIMIT 1
            """,
            [job_id],
        ).rows

    updated_job = _serialize_job_row(updated_rows[0])
    safe_fb = clean_fb.replace("'", "''")
    safe_id = job_id.replace("'", "''")
    if decision == "a":
        moved_info = f", image_url = <moved {len(outcome['moved'])} asset(s) to approved/>" if outcome["moved"] else ""
        sql_log = (
            f"UPDATE design_jobs SET status = 'APPROVED', "
            f"human_feedback = COALESCE(human_feedback || '\\n', '') || '[APPROVED] {safe_fb}'{moved_info} "
            f"WHERE job_id = '{safe_id}';"
        )
    elif decision == "r":
        sql_log = (
            f"UPDATE design_jobs SET status = 'READY_FOR_GPU', "
            f"human_feedback = COALESCE(human_feedback || '\\n', '') || '[REGENERATE] {safe_fb}', "
            f"prompt = <updated with human_feedback & history> WHERE job_id = '{safe_id}';"
        )
    else:
        sql_log = (
            f"UPDATE design_jobs SET status = 'REJECTED', "
            f"human_feedback = COALESCE(human_feedback || '\\n', '') || '[REJECTED] {safe_fb}' "
            f"WHERE job_id = '{safe_id}';"
        )
    return updated_job, sql_log, outcome


def _check_all_services() -> dict:
    alerts: list[dict] = []
    services: dict = {}
    table_counts: dict = {}
    recent_errors: list[dict] = []

    # 1. Turso SQL
    t0 = time.time()
    try:
        with _DB_LOCK:
            for tbl in ("design_jobs", "template_catalog", "sku_catalog", "brand_memory", "trends_raw"):
                try:
                    table_counts[tbl] = int(exec_with_reconnect(_DB_HOLDER, f'SELECT COUNT(*) FROM "{tbl}"').rows[0][0])
                except Exception:
                    table_counts[tbl] = 0
            err_rows = exec_with_reconnect(
                _DB_HOLDER,
                """
                SELECT job_id, category, status, critique_notes
                FROM design_jobs
                WHERE LOWER(COALESCE(critique_notes, '')) LIKE '%402%'
                   OR LOWER(COALESCE(critique_notes, '')) LIKE '%payment required%'
                   OR LOWER(COALESCE(critique_notes, '')) LIKE '%api error%'
                   OR status = 'IN_PROGRESS'
                ORDER BY rowid DESC
                LIMIT 10
                """,
            ).rows
        latency_ms = int((time.time() - t0) * 1000)
        services["turso"] = {"status": "ok", "detail": f"Connected ({latency_ms} ms)"}
        for jid, cat, st, note in err_rows:
            recent_errors.append({"job_id": jid, "category": cat, "status": st, "note": note})
            if "402" in str(note or "").lower() or "payment" in str(note or "").lower():
                alerts.append({
                    "level": "critical",
                    "service": "Image Provider (402)",
                    "message": f"{jid} paused: {note}",
                })
    except Exception as e:
        services["turso"] = {"status": "critical", "detail": str(e)}
        alerts.append({"level": "critical", "service": "Turso SQL", "message": f"Database unreachable: {e}"})

    # 2. Cloudinary Subscription & Credits
    if not _ensure_cloudinary_config():
        services["cloudinary"] = {"status": "critical", "detail": "CLOUDINARY_* env vars missing"}
        alerts.append({"level": "critical", "service": "Cloudinary", "message": "Cloudinary credentials missing in .env."})
    else:
        try:
            usage = cloudinary.api.usage()
            plan = usage.get("plan", "Free")
            credits_info = usage.get("credits") or {}
            used_pct = float(credits_info.get("used_percent") or 0.0)
            used_val = credits_info.get("usage", 0)
            limit_val = credits_info.get("limit", 0)
            storage_mb = round(float((usage.get("storage") or {}).get("usage", 0)) / (1024 * 1024), 2)
            bw_mb = round(float((usage.get("bandwidth") or {}).get("usage", 0)) / (1024 * 1024), 2)

            if used_pct >= 100:
                c_status = "critical"
                alerts.append({
                    "level": "critical",
                    "service": "Cloudinary",
                    "message": f"Cloudinary credits exhausted ({used_pct:.1f}% of {limit_val} credits used on {plan} plan).",
                })
            elif used_pct >= 80:
                c_status = "warning"
                alerts.append({
                    "level": "warning",
                    "service": "Cloudinary",
                    "message": f"Cloudinary credits high ({used_pct:.1f}% used on {plan} plan).",
                })
            else:
                c_status = "ok"

            services["cloudinary"] = {
                "status": c_status,
                "plan": plan,
                "credits_used": used_val,
                "credits_limit": limit_val,
                "credits_pct": round(used_pct, 1),
                "storage_mb": storage_mb,
                "bandwidth_mb": bw_mb,
                "detail": f"{plan} plan • {used_pct:.1f}% credits used ({used_val}/{limit_val}) • {storage_mb} MB stored",
            }
        except Exception as e:
            msg = str(e)
            services["cloudinary"] = {"status": "critical", "detail": msg}
            alerts.append({"level": "critical", "service": "Cloudinary", "message": f"Cloudinary API error / plan issue: {msg}"})

    # 3. Gemini API Key
    gem_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not gem_key:
        services["gemini"] = {"status": "critical", "detail": "GEMINI_API_KEY missing"}
        alerts.append({"level": "critical", "service": "Gemini AI", "message": "GEMINI_API_KEY is not set in .env."})
    else:
        try:
            r = requests.get(
                f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=1&key={gem_key}",
                timeout=5,
            )
            if r.status_code == 200:
                services["gemini"] = {"status": "ok", "detail": "API key valid (quota active)"}
            elif r.status_code == 429:
                services["gemini"] = {"status": "warning", "detail": "Rate limit / quota reached (HTTP 429)"}
                alerts.append({"level": "warning", "service": "Gemini AI", "message": "Gemini API quota / rate limit reached (HTTP 429)."})
            else:
                services["gemini"] = {"status": "critical", "detail": f"HTTP {r.status_code}: {r.text[:120]}"}
                alerts.append({"level": "critical", "service": "Gemini AI", "message": f"Gemini auth/billing error (HTTP {r.status_code})."})
        except Exception as e:
            services["gemini"] = {"status": "warning", "detail": f"Check failed: {e}"}

    # 4. Hugging Face Token (if configured or active backend)
    backend = os.environ.get("IMAGE_BACKEND", "hf_router").strip().lower()
    hf_tok = os.environ.get("HF_TOKEN", "").strip()
    if hf_tok:
        try:
            r = requests.get(
                "https://huggingface.co/api/whoami-v2",
                headers={"Authorization": f"Bearer {hf_tok}"},
                timeout=5,
            )
            if r.status_code == 200:
                user_name = r.json().get("name", "ok")
                services["huggingface"] = {"status": "ok", "detail": f"Signed in as {user_name}"}
            else:
                services["huggingface"] = {"status": "critical", "detail": f"Token error HTTP {r.status_code}"}
                alerts.append({"level": "critical", "service": "Hugging Face", "message": f"HF_TOKEN invalid or expired (HTTP {r.status_code})."})
        except Exception as e:
            services["huggingface"] = {"status": "warning", "detail": f"Check failed: {e}"}
    elif backend == "hf_router":
        services["huggingface"] = {"status": "critical", "detail": "HF_TOKEN missing while IMAGE_BACKEND=hf_router"}
        alerts.append({"level": "critical", "service": "Hugging Face", "message": "HF_TOKEN is missing while IMAGE_BACKEND=hf_router."})
    else:
        services["huggingface"] = {"status": "ok", "detail": "Optional (using comfyui_local)"}

    # 5. ComfyUI Local
    comfy_url = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
    try:
        r = requests.get(f"{comfy_url}/queue", timeout=3)
        r.raise_for_status()
        q = r.json()
        running = len(q.get("queue_running") or [])
        pending = len(q.get("queue_pending") or [])
        services["comfyui"] = {"status": "ok", "detail": f"Online ({running} running, {pending} pending)"}
    except Exception:
        if backend == "comfyui_local":
            services["comfyui"] = {"status": "warning", "detail": f"Offline at {comfy_url}"}
            alerts.append({"level": "warning", "service": "ComfyUI", "message": f"Local ComfyUI is not running at {comfy_url}."})
        else:
            services["comfyui"] = {"status": "ok", "detail": "Offline (using hf_router)"}

    overall = "ok"
    if any(a["level"] == "critical" for a in alerts):
        overall = "critical"
    elif alerts:
        overall = "warning"

    return {
        "overall": overall,
        "image_backend": backend,
        "alerts": alerts,
        "services": services,
        "table_counts": table_counts,
        "recent_errors": recent_errors,
    }


def _fetch_templates_overview() -> list[dict]:
    with _DB_LOCK:
        rows = exec_with_reconnect(
            _DB_HOLDER,
            """
            SELECT product_id, product_code, category_name, available_colours,
                   available_print_types, print_side, print_width_in, print_height_in, template_png_paths
            FROM template_catalog
            ORDER BY product_code ASC
            """,
        ).rows
    items = []
    for pid, code, cat, cols, prints, side, w_in, h_in, tpls in rows:
        try:
            tpl_list = json.loads(tpls) if tpls else []
        except Exception:
            tpl_list = []
        try:
            col_list = json.loads(cols) if cols else []
        except Exception:
            col_list = []
        try:
            print_list = json.loads(prints) if prints else []
        except Exception:
            print_list = []
        items.append({
            "product_id": pid,
            "product_code": str(code or "").upper(),
            "category_name": cat or "",
            "available_colours": col_list,
            "available_print_types": print_list,
            "print_side": side or "front",
            "print_size": f"{w_in or 10}x{h_in or 12} in",
            "template_urls": tpl_list,
            "template_count": len(tpl_list),
        })
    return items


def _handle_template_upload(body: dict) -> dict:
    code_u = re.sub(r"[^A-Z0-9_-]+", "", str(body.get("product_code") or "").upper().strip())
    filename = os.path.basename(str(body.get("filename") or "").strip())
    data_b64 = str(body.get("data_base64") or "").strip()
    side_override = str(body.get("side") or "").strip().lower()
    colour_override = clean_slug(str(body.get("colour") or "").strip())

    if not code_u:
        raise ValueError("product_code is required (e.g. UJ35).")
    if not filename or not data_b64:
        raise ValueError("filename and file data are required.")
    if "," in data_b64 and data_b64.startswith("data:"):
        data_b64 = data_b64.split(",", 1)[1]

    raw_bytes = base64.b64decode(data_b64)
    if len(raw_bytes) > 30 * 1024 * 1024:
        raise ValueError("File too large (max 30 MB).")
    if not _ensure_cloudinary_config():
        raise RuntimeError("Cloudinary credentials missing in .env.")

    with _DB_LOCK:
        row = exec_with_reconnect(
            _DB_HOLDER,
            "SELECT available_colours, template_png_paths FROM template_catalog WHERE UPPER(product_code) = ? LIMIT 1",
            [code_u],
        ).rows
    known_colours = []
    existing_urls: list[str] = []
    if row:
        try:
            known_colours = json.loads(row[0][0]) if row[0][0] else []
        except Exception:
            known_colours = []
        try:
            existing_urls = [str(u) for u in json.loads(row[0][1] or "[]") if str(u).startswith("http")]
        except Exception:
            existing_urls = []

    work_dir = tempfile.mkdtemp(prefix=f"adm_tpl_{code_u}_")
    uploaded_urls: list[str] = []
    try:
        src_path = os.path.join(work_dir, filename)
        with open(src_path, "wb") as f:
            f.write(raw_bytes)

        candidates: list[str] = []
        if filename.lower().endswith(".zip"):
            with zipfile.ZipFile(src_path, "r") as zf:
                zf.extractall(work_dir)
            for root, _, files in os.walk(work_dir):
                for fname in sorted(files):
                    if fname.startswith("._") or fname.lower().startswith("__macosx"):
                        continue
                    if not fname.lower().endswith(SUPPORTED_IMAGE_EXTS):
                        continue
                    if is_excluded_template_file(fname):
                        continue
                    candidates.append(os.path.join(root, fname))
            if not candidates:
                raise ValueError("No eligible PNG/JPG/WEBP template files found inside ZIP.")
        elif filename.lower().endswith(SUPPORTED_IMAGE_EXTS):
            candidates.append(src_path)
        else:
            raise ValueError("Unsupported file type. Upload a .zip, .png, .jpg, or .webp file.")

        code_l = code_u.lower()
        used_names: set[str] = set()
        for cpath in candidates:
            orig_stem = os.path.splitext(os.path.basename(cpath))[0]
            side = side_override if side_override in ("front", "back", "left_leg", "right_leg", "side") else infer_side_from_name(orig_stem)
            colour = colour_override or infer_colour_from_name(orig_stem, known_colours, code_l)
            public_name = f"{code_l}_{colour}_{side}"
            idx = 2
            while public_name in used_names:
                public_name = f"{code_l}_{colour}_{side}_{idx}"
                idx += 1
            used_names.add(public_name)

            png_path = prepare_png_for_upload(cpath, work_dir, public_name)
            folder = f"templates/{code_u}"
            res = cloudinary.uploader.upload(
                png_path,
                folder=folder,
                asset_folder=folder,
                public_id=public_name,
                overwrite=True,
                resource_type="image",
                format="png",
            )
            if res.get("secure_url"):
                uploaded_urls.append(res["secure_url"])

        merged = sorted(set(existing_urls + uploaded_urls))
        with _DB_LOCK:
            exec_with_reconnect(
                _DB_HOLDER,
                """
                UPDATE template_catalog
                SET template_png_paths = ?, updated_at = CURRENT_TIMESTAMP
                WHERE UPPER(product_code) = ?
                """,
                [json.dumps(merged), code_u],
            )
            sync_sku_template_paths(_DB_HOLDER, code_u, merged)

        return {"product_code": code_u, "uploaded": uploaded_urls, "total_templates": len(merged)}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _fetch_brand_memory() -> list[dict]:
    try:
        with _DB_LOCK:
            rows = exec_with_reconnect(
                _DB_HOLDER,
                """
                SELECT id, category, article_type, print_method, outcome, feedback_note, winning_prompt, user_rating, created_at
                FROM brand_memory
                ORDER BY id DESC
                LIMIT 60
                """,
            ).rows
        return [
            {
                "id": r[0],
                "category": r[1],
                "article_type": r[2] or "",
                "print_method": r[3] or "",
                "outcome": r[4] or "APPROVED",
                "feedback_note": r[5] or "",
                "winning_prompt": r[6] or "",
                "user_rating": r[7],
                "created_at": r[8] or "",
            }
            for r in rows
        ]
    except Exception:
        return []


def _start_pipeline_task(task_name: str) -> dict:
    if task_name not in _PIPELINE_COMMANDS:
        raise ValueError(f"Unknown task: {task_name}")

    script_name, extra_env = _PIPELINE_COMMANDS[task_name]
    with _PIPELINE_LOCK:
        if _PIPELINE_STATE["running"]:
            raise RuntimeError(f"Pipeline task '{_PIPELINE_STATE['task']}' is already running.")
        _PIPELINE_STATE["running"] = True
        _PIPELINE_STATE["task"] = task_name
        _PIPELINE_STATE["started_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _PIPELINE_STATE["finished_at"] = None
        _PIPELINE_STATE["exit_code"] = None
        _PIPELINE_STATE["logs"].clear()
        _PIPELINE_STATE["logs"].append(f"Starting {script_name}...")

    def _runner():
        env = os.environ.copy()
        env.update(extra_env)
        try:
            proc = subprocess.Popen(
                ["python", "-u", script_name],
                cwd=BASE_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.stdout:
                for line in proc.stdout:
                    with _PIPELINE_LOCK:
                        _PIPELINE_STATE["logs"].append(line.rstrip())
            code = proc.wait()
        except Exception as e:
            with _PIPELINE_LOCK:
                _PIPELINE_STATE["logs"].append(f"ERROR: {e}")
            code = 1
        with _PIPELINE_LOCK:
            _PIPELINE_STATE["running"] = False
            _PIPELINE_STATE["exit_code"] = code
            _PIPELINE_STATE["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _PIPELINE_STATE["logs"].append(f"Finished with exit code {code}.")

    threading.Thread(target=_runner, daemon=True).start()
    return _get_pipeline_status()


def _get_pipeline_status() -> dict:
    with _PIPELINE_LOCK:
        return {
            "running": _PIPELINE_STATE["running"],
            "task": _PIPELINE_STATE["task"],
            "started_at": _PIPELINE_STATE["started_at"],
            "finished_at": _PIPELINE_STATE["finished_at"],
            "exit_code": _PIPELINE_STATE["exit_code"],
            "logs": list(_PIPELINE_STATE["logs"]),
        }


class ReviewHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        print(f"[admin_ui] {self.address_string()} - {fmt % args}")

    def _read_json_body(self, max_bytes: int = 45 * 1024 * 1024) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > max_bytes:
            raise ValueError("Request body too large.")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _current_user(self) -> str | None:
        cookie_hdr = self.headers.get("Cookie", "")
        if not cookie_hdr:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_hdr)
        except Exception:
            return None
        morsel = cookie.get(_SESSION_COOKIE)
        if not morsel:
            return None
        return verify_session_token(morsel.value)

    def _send_json(self, code: int, payload: dict, set_cookie: str | None = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path: str) -> None:
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _require_auth(self) -> str | None:
        user = self._current_user()
        if not user:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Authentication required."})
            return None
        return user

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html", "/review_console.html"):
            if not os.path.exists(CONSOLE_HTML_PATH):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "review_console.html not found"})
                return
            self._send_html(CONSOLE_HTML_PATH)
            return

        if parsed.path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "mode": "local_backend"})
            return

        if parsed.path == "/api/auth/me":
            user = self._current_user()
            self._send_json(
                HTTPStatus.OK,
                {
                    "authenticated": bool(user),
                    "user": user or "",
                    "setup_required": not _admin_exists(),
                },
            )
            return

        if not self._require_auth():
            return

        if parsed.path == "/api/jobs":
            try:
                qs = parse_qs(parsed.query)
                include_all = qs.get("include_all", ["0"])[0] in ("1", "true", "yes")
                jobs = _fetch_jobs(include_all=include_all)
                counts = _fetch_status_counts()
                self._send_json(HTTPStatus.OK, {"jobs": jobs, "count": len(jobs), "counts": counts})
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            return

        if parsed.path == "/api/health/services":
            try:
                self._send_json(HTTPStatus.OK, _check_all_services())
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            return

        if parsed.path == "/api/templates":
            try:
                items = _fetch_templates_overview()
                self._send_json(HTTPStatus.OK, {"templates": items, "count": len(items)})
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            return

        if parsed.path == "/api/memory":
            try:
                mem = _fetch_brand_memory()
                self._send_json(HTTPStatus.OK, {"memory": mem, "count": len(mem)})
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            return

        if parsed.path == "/api/pipeline/status":
            self._send_json(HTTPStatus.OK, _get_pipeline_status())
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)

        if parsed.path == "/api/auth/signup":
            try:
                body = self._read_json_body(max_bytes=16384)
                admin = register_first_admin(
                    name=str(body.get("name") or ""),
                    email=str(body.get("email") or ""),
                    phone=str(body.get("phone") or ""),
                    password=str(body.get("password") or ""),
                )
                self._send_json(HTTPStatus.OK, {"registered": True, "email": admin["email"]})
            except PermissionError as e:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(e)})
            except ValueError as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            return

        if parsed.path == "/api/auth/login":
            try:
                if not _admin_exists():
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "No admin registered yet. Please complete Sign Up first."})
                    return
                body = self._read_json_body(max_bytes=16384)
                email = str(body.get("email") or "")
                phone = str(body.get("phone") or "")
                password = str(body.get("password") or "")
                admin = _find_admin_by_credentials(email, phone, password)
                if not admin:
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid Gmail, phone number, or password."})
                    return
                identity = str(admin["email"])
                token = create_session_token(identity)
                cookie = f"{_SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={_SESSION_TTL_SEC}"
                self._send_json(HTTPStatus.OK, {"authenticated": True, "user": identity}, set_cookie=cookie)
            except Exception as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            return

        if parsed.path == "/api/auth/logout":
            cookie = f"{_SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            self._send_json(HTTPStatus.OK, {"authenticated": False}, set_cookie=cookie)
            return

        if not self._require_auth():
            return

        if parsed.path == "/api/templates/upload":
            try:
                body = self._read_json_body()
                res = _handle_template_upload(body)
                self._send_json(HTTPStatus.OK, res)
            except ValueError as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            return

        if parsed.path == "/api/pipeline/run":
            try:
                body = self._read_json_body(max_bytes=16384)
                task_name = str(body.get("task") or "").strip()
                status = _start_pipeline_task(task_name)
                self._send_json(HTTPStatus.OK, status)
            except ValueError as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except RuntimeError as e:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(e)})
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            return

        if parsed.path == "/api/jobs/recover-stale":
            try:
                with _DB_LOCK:
                    exec_with_reconnect(
                        _DB_HOLDER,
                        """
                        UPDATE design_jobs
                        SET status = 'READY_FOR_GPU'
                        WHERE status = 'IN_PROGRESS'
                           OR LOWER(COALESCE(critique_notes, '')) LIKE '%402%'
                        """,
                    )
                self._send_json(HTTPStatus.OK, {"ok": True, "counts": _fetch_status_counts()})
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            return

        match = _JOB_ID_RE.match(parsed.path)
        if not match:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        job_id = unquote(match.group(1)).strip()
        try:
            body = self._read_json_body(max_bytes=65536)
            action = str(body.get("action") or "").strip().lower()
            feedback = str(body.get("feedback") or "")
        except Exception as e:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON body: {e}"})
            return

        try:
            updated_job, sql_log, outcome = _apply_decision(job_id, action, feedback)
            counts = _fetch_status_counts()
            self._send_json(
                HTTPStatus.OK,
                {
                    "job": updated_job,
                    "removed_from_queue": True,
                    "counts": counts,
                    "sql": sql_log,
                    "moved": outcome["moved"],
                    "warnings": outcome["warnings"],
                },
            )
        except ValueError as e:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
        except KeyError as e:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(e)})
        except Exception as e:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve Qikink AI Design Studio Admin Control Console.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")), help="Bind port")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args()

    _load_dotenv_if_missing()
    _DB_HOLDER["client"] = get_db_client()
    server = ThreadingHTTPServer((args.host, args.port), ReviewHandler)
    url = f"http://{args.host}:{args.port}/"
    print(f"Qikink AI Admin Console running at {url}")
    print("Press Ctrl+C to stop.")

    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down admin console...")
    finally:
        server.server_close()
        try:
            _DB_HOLDER["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
