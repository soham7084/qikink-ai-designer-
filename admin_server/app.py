import base64
import csv
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from flask import Flask, Response, g, jsonify, make_response, request, send_from_directory

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from auth import (  # noqa: E402
    SESSION_COOKIE,
    TOKEN_TTL_SEC,
    authenticate_admin_any,
    create_token,
    delete_db_admin,
    get_max_admins,
    list_all_admins_safe,
    load_root_dotenv,
    register_db_admin,
    require_admin,
    require_super_admin,
    set_max_admins,
    update_admin_status,
)

load_root_dotenv()

import cloudinary  # noqa: E402
import cloudinary.api  # noqa: E402
import cloudinary.uploader  # noqa: E402
import requests  # noqa: E402
from review_jobs import (  # noqa: E402
    _extract_cloudinary_public_id,
    _parse_media,
    exec_with_reconnect,
    get_db_client,
    record_decision,
)
from template_assets_sync import (  # noqa: E402
    SUPPORTED_IMAGE_EXTS,
    clean_slug,
    compute_sha256,
    ensure_zip_state_table,
    extract_colours_from_urls,
    infer_colour_from_name,
    infer_side_from_name,
    is_excluded_template_file,
    prepare_png_for_upload,
    sync_sku_template_paths,
)

ALLOWED_TABLES = (
    "design_jobs",
    "trends_raw",
    "sku_catalog",
    "template_catalog",
    "template_zip_state",
    "template_upload_status",
    "brand_profile",
    "brand_design_clusters",
    "brand_memory",
)

app = Flask(__name__)
_DB_LOCK = threading.RLock()
_DB_HOLDER: dict = {}


def _db_holder() -> dict:
    if "client" not in _DB_HOLDER:
        _DB_HOLDER["client"] = get_db_client()
    return _DB_HOLDER


def _allowed_origin(origin: str) -> str:
    extra = [o.strip() for o in os.environ.get("ADMIN_CORS_ORIGINS", "").split(",") if o.strip()]
    if origin in extra:
        return origin
    if re.match(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$", origin or "", re.IGNORECASE):
        return origin
    return ""


@app.after_request
def apply_cors(resp):
    origin = request.headers.get("Origin", "")
    allowed = _allowed_origin(origin)
    if allowed:
        resp.headers["Access-Control-Allow-Origin"] = allowed
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Credentials"] = "true"
        resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    return resp


@app.route("/api/<path:_any>", methods=["OPTIONS"])
def cors_preflight(_any):
    return ("", 204)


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
            _db_holder(),
            "SELECT status, COUNT(*) FROM design_jobs GROUP BY status",
        ).rows
    for st, cnt in rows:
        counts[str(st or "").upper()] = int(cnt or 0)
    return counts


@app.get("/api/health")
def health_liveness():
    with _DB_LOCK:
        admins = list_all_admins_safe(_db_holder(), exec_with_reconnect)
    return jsonify({"ok": True, "admins_configured": len(admins)})


@app.post("/api/auth/signup")
def signup():
    body = request.get_json(silent=True) or {}
    try:
        with _DB_LOCK:
            admin = register_db_admin(
                _db_holder(),
                exec_with_reconnect,
                name=str(body.get("name") or ""),
                email=str(body.get("email") or ""),
                phone=str(body.get("phone") or ""),
                password=str(body.get("password") or ""),
            )
        if admin.get("status") != "ACTIVE":
            return jsonify({
                "authenticated": False,
                "pending_approval": True,
                "admin": admin,
                "message": "Account created! Waiting for Super Admin approval before you can sign in.",
            }), 202

        token = create_token(admin)
        resp = make_response(jsonify({
            "authenticated": True,
            "pending_approval": False,
            "token": token,
            "expires_in": TOKEN_TTL_SEC,
            "admin": admin,
        }))
        resp.set_cookie(SESSION_COOKIE, token, max_age=TOKEN_TTL_SEC, httponly=True, samesite="Lax", path="/")
        return resp
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.post("/api/auth/login")
def login():
    body = request.get_json(silent=True) or {}
    identifier = str(body.get("identifier") or body.get("email") or body.get("phone") or "").strip()
    password = str(body.get("password") or "")
    try:
        with _DB_LOCK:
            admins = list_all_admins_safe(_db_holder(), exec_with_reconnect)
            if not admins:
                return jsonify({"error": "No admin account found yet. Click Sign Up to create the Super Admin."}), 404
            admin = authenticate_admin_any(identifier, password, _db_holder(), exec_with_reconnect)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if not admin:
        return jsonify({"error": "Invalid email/phone or password."}), 401

    token = create_token(admin)
    resp = make_response(jsonify({
        "authenticated": True,
        "token": token,
        "expires_in": TOKEN_TTL_SEC,
        "admin": admin,
    }))
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=TOKEN_TTL_SEC,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    return resp


@app.post("/api/auth/logout")
def logout():
    resp = make_response(jsonify({"authenticated": False}))
    resp.set_cookie(SESSION_COOKIE, "", max_age=0, httponly=True, samesite="Lax", path="/")
    return resp


@app.get("/api/auth/me")
@require_admin
def auth_me():
    with _DB_LOCK:
        admins = list_all_admins_safe(_db_holder(), exec_with_reconnect)
        max_admins = get_max_admins(_db_holder(), exec_with_reconnect)
    return jsonify({
        "authenticated": True,
        "admin": g.admin,
        "admins": admins,
        "max_admins": max_admins,
    })


@app.get("/api/admins")
@require_admin
def get_admins():
    with _DB_LOCK:
        admins = list_all_admins_safe(_db_holder(), exec_with_reconnect)
        max_admins = get_max_admins(_db_holder(), exec_with_reconnect)
    active_count = sum(1 for a in admins if str(a.get("status", "ACTIVE")).upper() == "ACTIVE")
    return jsonify({
        "current": g.admin,
        "max_admins": max_admins,
        "active_count": active_count,
        "admins": admins,
    })


@app.post("/api/admins/settings")
@require_super_admin
def update_admin_settings():
    body = request.get_json(silent=True) or {}
    try:
        with _DB_LOCK:
            new_max = set_max_admins(_db_holder(), exec_with_reconnect, int(body.get("max_admins") or 3))
        return jsonify({"ok": True, "max_admins": new_max})
    except (ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400


@app.post("/api/admins/<int:admin_id>/status")
@require_super_admin
def set_admin_account_status(admin_id: int):
    body = request.get_json(silent=True) or {}
    try:
        with _DB_LOCK:
            updated = update_admin_status(
                _db_holder(),
                exec_with_reconnect,
                admin_id,
                str(body.get("status") or ""),
            )
        return jsonify({"ok": True, "admin": updated})
    except KeyError as e:
        return jsonify({"error": str(e)}), 404
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.delete("/api/admins/<int:admin_id>")
@require_super_admin
def remove_admin_account(admin_id: int):
    try:
        with _DB_LOCK:
            delete_db_admin(_db_holder(), exec_with_reconnect, admin_id)
        return jsonify({"ok": True})
    except KeyError as e:
        return jsonify({"error": str(e)}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.get("/api/system/quotas")
@require_admin
def system_quotas():
    alerts = []
    services = {}
    table_counts = {}

    # 1. Turso
    t0 = time.time()
    try:
        with _DB_LOCK:
            for tbl in ALLOWED_TABLES:
                try:
                    table_counts[tbl] = int(exec_with_reconnect(_db_holder(), f'SELECT COUNT(*) FROM "{tbl}"').rows[0][0])
                except Exception:
                    table_counts[tbl] = 0
            err_rows = exec_with_reconnect(
                _db_holder(),
                """
                SELECT job_id, category, status, critique_notes
                FROM design_jobs
                WHERE LOWER(COALESCE(critique_notes, '')) LIKE '%402%'
                   OR LOWER(COALESCE(critique_notes, '')) LIKE '%payment required%'
                   OR LOWER(COALESCE(critique_notes, '')) LIKE '%api error%'
                ORDER BY rowid DESC LIMIT 10
                """,
            ).rows
        ms = int((time.time() - t0) * 1000)
        services["turso"] = {"status": "ok", "detail": f"Connected ({ms} ms)", "table_counts": table_counts}
        for jid, cat, st, note in err_rows:
            if "402" in str(note or "").lower() or "payment" in str(note or "").lower():
                alerts.append({"level": "critical", "service": "Hugging Face / Image Provider", "message": f"{jid} [{cat}]: {note}"})
    except Exception as e:
        services["turso"] = {"status": "critical", "detail": str(e), "table_counts": {}}
        alerts.append({"level": "critical", "service": "Turso SQL", "message": str(e)})

    # 2. Cloudinary
    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        services["cloudinary"] = {"status": "critical", "detail": "CLOUDINARY_* env vars missing"}
        alerts.append({"level": "critical", "service": "Cloudinary", "message": "Cloudinary credentials missing in .env"})
    else:
        try:
            cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)
            usage = cloudinary.api.usage()
            plan = usage.get("plan", "Free")
            cred = usage.get("credits") or {}
            used = float(cred.get("usage") or 0)
            limit = float(cred.get("limit") or 25)
            pct = float(cred.get("used_percent") or 0)
            storage_used = float((usage.get("storage") or {}).get("usage") or 0)
            storage_limit = float((usage.get("storage") or {}).get("limit") or 0)
            bw_used = float((usage.get("bandwidth") or {}).get("usage") or 0)
            bw_limit = float((usage.get("bandwidth") or {}).get("limit") or 0)
            c_status = "critical" if pct >= 100 else ("warning" if pct >= 80 else "ok")
            if c_status != "ok":
                alerts.append({"level": c_status, "service": "Cloudinary", "message": f"Credits at {pct:.1f}% ({used}/{limit})"})
            services["cloudinary"] = {
                "status": c_status,
                "plan": plan,
                "credits_used": round(used, 3),
                "credits_limit": round(limit, 3),
                "credits_remaining": round(max(0.0, limit - used), 3),
                "credits_pct": round(pct, 2),
                "storage_used_mb": round(storage_used / (1024 * 1024), 2),
                "storage_limit_mb": round(storage_limit / (1024 * 1024), 2) if storage_limit else None,
                "bandwidth_used_mb": round(bw_used / (1024 * 1024), 2),
                "bandwidth_limit_mb": round(bw_limit / (1024 * 1024), 2) if bw_limit else None,
                "detail": f"{plan} plan • {used:.2f} / {limit:.0f} credits ({pct:.1f}%)",
            }
        except Exception as e:
            services["cloudinary"] = {"status": "critical", "detail": str(e)}
            alerts.append({"level": "critical", "service": "Cloudinary", "message": str(e)})

    # 3. Gemini
    gem_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not gem_key:
        services["gemini"] = {"status": "critical", "detail": "GEMINI_API_KEY missing"}
        alerts.append({"level": "critical", "service": "Gemini AI", "message": "GEMINI_API_KEY not set in .env"})
    else:
        try:
            r = requests.get(f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=1&key={gem_key}", timeout=5)
            if r.status_code == 200:
                services["gemini"] = {"status": "ok", "detail": "API key reachable (quota active)"}
            elif r.status_code == 429:
                services["gemini"] = {"status": "warning", "detail": "Quota / rate limit reached (HTTP 429)"}
                alerts.append({"level": "warning", "service": "Gemini AI", "message": "Gemini HTTP 429 rate limit"})
            else:
                services["gemini"] = {"status": "critical", "detail": f"HTTP {r.status_code}"}
                alerts.append({"level": "critical", "service": "Gemini AI", "message": f"Gemini error HTTP {r.status_code}"})
        except Exception as e:
            services["gemini"] = {"status": "warning", "detail": str(e)}

    # 4. Hugging Face
    backend = os.environ.get("IMAGE_BACKEND", "hf_router").strip().lower()
    hf_tok = os.environ.get("HF_TOKEN", "").strip()
    if hf_tok:
        try:
            r = requests.get("https://huggingface.co/api/whoami-v2", headers={"Authorization": f"Bearer {hf_tok}"}, timeout=5)
            if r.status_code == 200:
                services["huggingface"] = {"status": "ok", "detail": f"Token active ({r.json().get('name', 'ok')})"}
            else:
                services["huggingface"] = {"status": "critical", "detail": f"Token error HTTP {r.status_code}"}
                alerts.append({"level": "critical", "service": "Hugging Face", "message": f"HF token HTTP {r.status_code}"})
        except Exception as e:
            services["huggingface"] = {"status": "warning", "detail": str(e)}
    else:
        services["huggingface"] = {
            "status": "critical" if backend == "hf_router" else "ok",
            "detail": "HF_TOKEN missing" if backend == "hf_router" else "Optional (comfyui_local active)",
        }

    # 5. ComfyUI Local API (for designer model)
    comfy_url = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
    workflow_path = os.environ.get("COMFYUI_WORKFLOW_PATH", "flux_schnell_gguf_api.json")
    try:
        qr = requests.get(f"{comfy_url}/queue", timeout=3)
        qr.raise_for_status()
        q = qr.json()
        running_n = len(q.get("queue_running") or [])
        pending_n = len(q.get("queue_pending") or [])
        gpu_note = ""
        try:
            sr = requests.get(f"{comfy_url}/system_stats", timeout=2)
            if sr.status_code == 200:
                devs = sr.json().get("devices") or []
                if devs:
                    d0 = devs[0]
                    vram_free_gb = round(float(d0.get("vram_free") or 0) / (1024 ** 3), 1)
                    vram_tot_gb = round(float(d0.get("vram_total") or 0) / (1024 ** 3), 1)
                    gpu_note = f" • {d0.get('name', 'GPU')} ({vram_free_gb}/{vram_tot_gb} GB VRAM free)"
        except Exception:
            pass
        services["comfyui"] = {
            "status": "ok",
            "running": True,
            "url": comfy_url,
            "workflow": workflow_path,
            "queue_running": running_n,
            "queue_pending": pending_n,
            "detail": f"Running at {comfy_url} • {running_n} running, {pending_n} pending{gpu_note}",
        }
    except Exception:
        services["comfyui"] = {
            "status": "critical" if backend == "comfyui_local" else "warning",
            "running": False,
            "url": comfy_url,
            "workflow": workflow_path,
            "detail": f"Offline / Not running at {comfy_url}",
        }
        if backend == "comfyui_local":
            alerts.append({
                "level": "critical",
                "service": "ComfyUI API",
                "message": f"ComfyUI designer model API is offline at {comfy_url} (IMAGE_BACKEND=comfyui_local).",
            })

    return jsonify({
        "image_backend": backend,
        "alerts": alerts,
        "services": services,
        "status_counts": _fetch_status_counts(),
    })


@app.get("/api/jobs/awaiting")
@require_admin
def get_awaiting_jobs():
    with _DB_LOCK:
        rows = exec_with_reconnect(
            _db_holder(),
            """
            SELECT job_id, category, prompt, image_url, art_director_score,
                   critique_notes, human_feedback, attempt_count, status
            FROM design_jobs
            WHERE status = 'AWAITING_HUMAN'
            ORDER BY CASE WHEN image_url IS NOT NULL AND image_url != '' THEN 0 ELSE 1 END, rowid DESC
            LIMIT 250
            """,
        ).rows
    jobs = [_serialize_job_row(r) for r in rows]
    return jsonify({"jobs": jobs, "count": len(jobs), "counts": _fetch_status_counts()})


@app.post("/api/jobs/<job_id>/decision")
@require_admin
def decide_job(job_id: str):
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or "").strip().lower()
    feedback = str(body.get("feedback") or "").strip()
    action_map = {"approve": "a", "regenerate": "r", "reject": "x"}
    decision = action_map.get(action)
    if not decision:
        return jsonify({"error": "Invalid action. Use approve, regenerate, or reject."}), 400
    if decision == "r" and not feedback:
        return jsonify({"error": "Feedback is required for regenerate."}), 400

    with _DB_LOCK:
        rows = exec_with_reconnect(
            _db_holder(),
            """
            SELECT job_id, category, prompt, image_url, art_director_score,
                   critique_notes, human_feedback, attempt_count, status
            FROM design_jobs WHERE job_id = ? LIMIT 1
            """,
            [job_id],
        ).rows
        if not rows:
            return jsonify({"error": f"Job not found: {job_id}"}), 404

        _, category, raw_prompt, image_url, _, existing_notes, existing_human_fb, _, _ = rows[0]
        outcome = record_decision(
            _db_holder(),
            job_id,
            raw_prompt,
            existing_notes,
            decision,
            feedback,
            category=category,
            image_url=image_url,
            existing_human_feedback=existing_human_fb,
        )
        updated_rows = exec_with_reconnect(
            _db_holder(),
            """
            SELECT job_id, category, prompt, image_url, art_director_score,
                   critique_notes, human_feedback, attempt_count, status
            FROM design_jobs WHERE job_id = ? LIMIT 1
            """,
            [job_id],
        ).rows

    return jsonify({
        "job": _serialize_job_row(updated_rows[0]),
        "counts": _fetch_status_counts(),
        "moved": outcome["moved"],
        "warnings": outcome["warnings"],
    })


@app.get("/api/assets")
@require_admin
def get_assets():
    status_filter = str(request.args.get("status") or "ALL").upper().strip()
    counts = _fetch_status_counts()
    with _DB_LOCK:
        rerun_rows = exec_with_reconnect(
            _db_holder(),
            "SELECT COUNT(*) FROM design_jobs WHERE UPPER(status) = 'READY_FOR_GPU' AND COALESCE(TRIM(human_feedback), '') != ''",
        ).rows
        counts["RERUN_FEEDBACK"] = int(rerun_rows[0][0] or 0) if rerun_rows else 0
        if status_filter == "REJECTED":
            rows = exec_with_reconnect(
                _db_holder(),
                """
                SELECT job_id, category, prompt, image_url, art_director_score,
                       critique_notes, human_feedback, attempt_count, status
                FROM design_jobs
                WHERE status = 'REJECTED'
                ORDER BY rowid DESC LIMIT 200
                """,
            ).rows
        elif status_filter == "RERUN_FEEDBACK":
            rows = exec_with_reconnect(
                _db_holder(),
                """
                SELECT job_id, category, prompt, image_url, art_director_score,
                       critique_notes, human_feedback, attempt_count, status
                FROM design_jobs
                WHERE UPPER(status) = 'READY_FOR_GPU' AND COALESCE(TRIM(human_feedback), '') != ''
                ORDER BY rowid DESC LIMIT 200
                """,
            ).rows
        elif status_filter in ("APPROVED", "AWAITING_HUMAN", "READY_FOR_GPU"):
            rows = exec_with_reconnect(
                _db_holder(),
                """
                SELECT job_id, category, prompt, image_url, art_director_score,
                       critique_notes, human_feedback, attempt_count, status
                FROM design_jobs
                WHERE status = ? AND image_url IS NOT NULL AND image_url != ''
                ORDER BY rowid DESC LIMIT 200
                """,
                [status_filter],
            ).rows
        else:
            rows = exec_with_reconnect(
                _db_holder(),
                """
                SELECT job_id, category, prompt, image_url, art_director_score,
                       critique_notes, human_feedback, attempt_count, status
                FROM design_jobs
                WHERE (image_url IS NOT NULL AND image_url != '')
                   OR status = 'REJECTED'
                   OR (UPPER(status) = 'READY_FOR_GPU' AND COALESCE(TRIM(human_feedback), '') != '')
                ORDER BY CASE status WHEN 'APPROVED' THEN 0 WHEN 'AWAITING_HUMAN' THEN 1 WHEN 'READY_FOR_GPU' THEN 2 WHEN 'REJECTED' THEN 3 ELSE 4 END, rowid DESC
                LIMIT 200
                """,
            ).rows

    items = [_serialize_job_row(r) for r in rows]
    return jsonify({"assets": items, "counts": counts})


@app.post("/api/assets/delete-rejected")
@require_admin
def delete_rejected_assets():
    body = request.get_json(silent=True) or {}
    delete_all = bool(body.get("delete_all"))
    raw_ids = body.get("job_ids") or []
    job_ids = [str(j).strip() for j in raw_ids if str(j).strip()]

    if not delete_all and not job_ids:
        return jsonify({"error": "Select at least one rejected design or choose delete_all."}), 400

    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    has_cloudinary = bool(cname and akey and asec)
    if has_cloudinary:
        cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    with _DB_LOCK:
        if delete_all:
            rows = exec_with_reconnect(
                _db_holder(),
                "SELECT job_id, image_url FROM design_jobs WHERE UPPER(status) = 'REJECTED'",
            ).rows
        else:
            placeholders = ", ".join("?" for _ in job_ids)
            rows = exec_with_reconnect(
                _db_holder(),
                f"SELECT job_id, image_url FROM design_jobs WHERE UPPER(status) = 'REJECTED' AND job_id IN ({placeholders})",
                job_ids,
            ).rows

        deleted_ids: list[str] = []
        cloudinary_deleted = 0
        for jid, image_url in rows:
            if has_cloudinary and image_url:
                pf, mockups = _parse_media(image_url)
                urls = []
                if pf:
                    urls.append(pf)
                for mu in (mockups or {}).values():
                    if mu:
                        urls.append(mu)
                for u in urls:
                    pid = _extract_cloudinary_public_id(str(u))
                    if pid:
                        try:
                            cloudinary.uploader.destroy(pid, resource_type="image", invalidate=True)
                            cloudinary_deleted += 1
                        except Exception:
                            pass
            exec_with_reconnect(
                _db_holder(),
                "UPDATE design_jobs SET image_url = '', updated_at = CURRENT_TIMESTAMP WHERE job_id = ? AND UPPER(status) = 'REJECTED'",
                [jid],
            )
            deleted_ids.append(jid)

    return jsonify({
        "ok": True,
        "deleted_count": len(deleted_ids),
        "deleted_job_ids": deleted_ids,
        "cloudinary_deleted": cloudinary_deleted,
    })


@app.post("/api/templates/upload")
@require_admin
def upload_template_file():
    body = request.get_json(silent=True) or {}
    filename = os.path.basename(str(body.get("filename") or "").strip())
    data_b64 = str(body.get("data_base64") or "").strip()
    raw_code = str(body.get("product_code") or "").strip()
    if not raw_code and filename:
        raw_code = os.path.splitext(filename)[0]
    code_u = re.sub(r"[^A-Z0-9_-]+", "", raw_code.upper().strip())

    if not filename or not data_b64:
        return jsonify({"error": "Template .zip file is required."}), 400
    if not filename.lower().endswith(".zip"):
        return jsonify({"error": "Only .zip files are allowed. Upload a <PRODUCT_CODE>.zip file."}), 400
    if not code_u:
        return jsonify({"error": "Could not detect product code from .zip filename."}), 400
    if "," in data_b64 and data_b64.startswith("data:"):
        data_b64 = data_b64.split(",", 1)[1]

    try:
        raw_bytes = base64.b64decode(data_b64)
    except Exception:
        return jsonify({"error": "Invalid file encoding."}), 400
    if len(raw_bytes) > 30 * 1024 * 1024:
        return jsonify({"error": "ZIP file too large (max 30 MB)."}), 400

    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    work_dir = tempfile.mkdtemp(prefix=f"adm_zip_{code_u}_")
    uploaded_urls: list[str] = []

    try:
        zip_tmp = os.path.join(work_dir, f"{code_u}.zip")
        with open(zip_tmp, "wb") as f:
            f.write(raw_bytes)

        # 1. Always ensure raw .zip is stored in Cloudinary templates/zips/ folder
        zip_res = cloudinary.uploader.upload(
            zip_tmp,
            folder="templates/zips",
            asset_folder="templates/zips",
            public_id=f"{code_u}.zip",
            overwrite=True,
            resource_type="raw",
        )
        zip_url = zip_res.get("secure_url", "")

        digest = compute_sha256(zip_tmp)
        with _DB_LOCK:
            ensure_zip_state_table(_db_holder())
            prev_rows = exec_with_reconnect(
                _db_holder(),
                "SELECT sha256, urls_json FROM template_zip_state WHERE UPPER(product_code) = ? LIMIT 1",
                [code_u],
            ).rows
        if prev_rows and str(prev_rows[0][0] or "") == digest:
            try:
                prev_urls = json.loads(prev_rows[0][1] or "[]")
            except Exception:
                prev_urls = []
            if prev_urls:
                colours_list = extract_colours_from_urls(code_u, prev_urls)
                with _DB_LOCK:
                    exec_with_reconnect(
                        _db_holder(),
                        "UPDATE template_zip_state SET zip_url = ?, colours_json = ? WHERE UPPER(product_code) = ?",
                        [zip_url, json.dumps(colours_list), code_u],
                    )
                return jsonify({
                    "ok": True,
                    "already_unzipped": True,
                    "product_code": code_u,
                    "zip_url": zip_url,
                    "uploaded_cloudinary": prev_urls,
                })

        # 2. Unzip & upload extracted template PNGs to Cloudinary templates/<CODE>/
        extract_dir = os.path.join(work_dir, "extracted")
        os.makedirs(extract_dir, exist_ok=True)
        with zipfile.ZipFile(zip_tmp, "r") as zf:
            zf.extractall(extract_dir)

        candidates: list[str] = []
        for root, _, files in os.walk(extract_dir):
            for fname in sorted(files):
                if fname.startswith("._") or fname.lower().startswith("__macosx"):
                    continue
                if not fname.lower().endswith(SUPPORTED_IMAGE_EXTS):
                    continue
                if is_excluded_template_file(fname):
                    continue
                candidates.append(os.path.join(root, fname))
        if not candidates:
            return jsonify({"error": "No eligible template images found inside ZIP."}), 400

        with _DB_LOCK:
            row = exec_with_reconnect(
                _db_holder(),
                "SELECT available_colours, template_png_paths FROM template_catalog WHERE UPPER(product_code) = ? LIMIT 1",
                [code_u],
            ).rows
        known_colours = json.loads(row[0][0]) if row and row[0][0] else []
        existing_urls = [str(u) for u in json.loads(row[0][1] or "[]") if str(u).startswith("http")] if row and row[0][1] else []

        code_l = code_u.lower()
        used_names: set[str] = set()
        for cpath in candidates:
            rel_hint = os.path.splitext(os.path.relpath(cpath, extract_dir))[0].replace("/", "_").replace("\\", "_")
            side = infer_side_from_name(rel_hint)
            colour = infer_colour_from_name(rel_hint, known_colours, code_l, image_path=cpath)
            public_name = f"{code_l}_{colour}_{side}"
            idx = 2
            while public_name in used_names:
                public_name = f"{code_l}_{colour}_{side}_{idx}"
                idx += 1
            used_names.add(public_name)

            png_path = prepare_png_for_upload(cpath, extract_dir, public_name)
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

        if uploaded_urls:
            merged = sorted(set(existing_urls + uploaded_urls))
            colours_list = extract_colours_from_urls(code_u, merged)
            with _DB_LOCK:
                ensure_zip_state_table(_db_holder())
                exec_with_reconnect(
                    _db_holder(),
                    """
                    INSERT INTO template_zip_state (product_code, zip_filename, colours_json, zip_url, sha256, urls_json, unzipped_at)
                    VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(product_code) DO UPDATE SET
                        zip_filename = excluded.zip_filename,
                        colours_json = excluded.colours_json,
                        zip_url = excluded.zip_url,
                        sha256 = excluded.sha256,
                        urls_json = excluded.urls_json,
                        unzipped_at = CURRENT_TIMESTAMP
                    """,
                    [code_u, f"{code_u}.zip", json.dumps(colours_list), zip_url, digest, json.dumps(uploaded_urls)],
                )
                exec_with_reconnect(
                    _db_holder(),
                    "UPDATE template_catalog SET template_png_paths = ?, updated_at = CURRENT_TIMESTAMP WHERE UPPER(product_code) = ?",
                    [json.dumps(merged), code_u],
                )
                sync_sku_template_paths(_db_holder(), code_u, merged)

        return jsonify({
            "ok": True,
            "product_code": code_u,
            "zip_url": zip_url,
            "uploaded_cloudinary": uploaded_urls,
        })
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@app.get("/api/templates/zips")
@require_admin
def list_template_zips():
    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    seen_codes: set[str] = set()
    zips_by_code: dict[str, dict] = {}
    for prefix in ("templates/zips/", "templates/"):
        try:
            cursor = None
            while True:
                kw = {"type": "upload", "resource_type": "raw", "prefix": prefix, "max_results": 200}
                if cursor:
                    kw["next_cursor"] = cursor
                resp = cloudinary.api.resources(**kw)
                for item in resp.get("resources", []) or []:
                    pid = str(item.get("public_id") or "")
                    url = str(item.get("secure_url") or "")
                    if not url or not pid.lower().endswith(".zip"):
                        continue
                    fname = os.path.basename(pid)
                    code_u = os.path.splitext(fname)[0].strip().upper()
                    if not code_u or code_u in seen_codes:
                        continue
                    seen_codes.add(code_u)
                    zips_by_code[code_u] = {
                        "product_code": code_u,
                        "filename": fname,
                        "public_id": pid,
                        "secure_url": url,
                        "bytes": int(item.get("bytes") or 0),
                        "created_at": str(item.get("created_at") or ""),
                        "colours": [],
                    }
                cursor = resp.get("next_cursor")
                if not cursor:
                    break
        except Exception as e:
            return jsonify({"error": f"Cloudinary ZIP listing failed: {e}"}), 500

    with _DB_LOCK:
        ensure_zip_state_table(_db_holder())
        db_rows = exec_with_reconnect(
            _db_holder(),
            "SELECT product_code, zip_filename, COALESCE(colours_json, '[]'), COALESCE(zip_url, ''), urls_json, unzipped_at FROM template_zip_state",
        ).rows
    for pcode, zname, cols_raw, zurl, urls_raw, u_at in db_rows:
        code_u = str(pcode or "").upper().strip()
        if not code_u:
            continue
        try:
            cols = json.loads(cols_raw) if cols_raw else []
        except Exception:
            cols = []
        if not cols and urls_raw:
            try:
                cols = extract_colours_from_urls(code_u, json.loads(urls_raw))
            except Exception:
                cols = []
        if code_u in zips_by_code:
            zips_by_code[code_u]["colours"] = cols
        else:
            zips_by_code[code_u] = {
                "product_code": code_u,
                "filename": zname or f"{code_u}.zip",
                "public_id": "",
                "secure_url": zurl or "",
                "bytes": 0,
                "created_at": str(u_at or ""),
                "colours": cols,
            }

    zips = sorted(zips_by_code.values(), key=lambda x: x["product_code"])
    return jsonify({"zips": zips, "count": len(zips)})


@app.get("/api/templates/download-zip/<product_code>")
@require_admin
def download_template_zip(product_code: str):
    code_u = re.sub(r"[^A-Z0-9_-]+", "", str(product_code or "").upper().strip())
    if not code_u:
        return jsonify({"error": "Invalid product code."}), 400

    with _DB_LOCK:
        ensure_zip_state_table(_db_holder())
        z_rows = exec_with_reconnect(
            _db_holder(),
            "SELECT COALESCE(zip_url, ''), COALESCE(urls_json, '[]') FROM template_zip_state WHERE UPPER(product_code) = ? LIMIT 1",
            [code_u],
        ).rows
        c_rows = exec_with_reconnect(
            _db_holder(),
            "SELECT COALESCE(template_png_paths, '[]') FROM template_catalog WHERE UPPER(product_code) = ? LIMIT 1",
            [code_u],
        ).rows

    zip_url = str(z_rows[0][0] or "").strip() if z_rows else ""
    if zip_url.startswith(("http://", "https://")):
        try:
            r_zip = requests.get(zip_url, timeout=60)
            r_zip.raise_for_status()
            return Response(
                r_zip.content,
                mimetype="application/zip",
                headers={"Content-Disposition": f'attachment; filename="{code_u}.zip"'},
            )
        except Exception:
            pass

    urls: list[str] = []
    for raw_json in (z_rows[0][1] if z_rows else "[]", c_rows[0][0] if c_rows else "[]"):
        try:
            for u in json.loads(raw_json or "[]"):
                us = str(u or "").strip()
                if us.startswith(("http://", "https://")) and us not in urls:
                    urls.append(us)
        except Exception:
            pass

    if not urls:
        cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
        akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
        asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
        if cname and akey and asec:
            cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)
            try:
                for it in _fetch_cloudinary_images_by_prefix(f"templates/{code_u}/"):
                    if it.get("secure_url"):
                        urls.append(it["secure_url"])
            except Exception:
                pass

    if not urls:
        return jsonify({"error": f"No template files found for {code_u}."}), 404

    buf = io.BytesIO()
    added = 0
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, u in enumerate(urls, 1):
            try:
                r_img = requests.get(u, timeout=30)
                r_img.raise_for_status()
                fname = os.path.basename(u.split("?")[0]) or f"{code_u.lower()}_{idx}.png"
                if not fname.lower().endswith(".png"):
                    fname = f"{fname}.png"
                zf.writestr(fname, r_img.content)
                added += 1
            except Exception:
                continue

    if added == 0:
        return jsonify({"error": f"Could not download template images for {code_u}."}), 502

    buf.seek(0)
    return Response(
        buf.getvalue(),
        mimetype="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{code_u}.zip"'},
    )


def _fetch_cloudinary_images_by_prefix(prefix: str) -> list[dict]:
    items: list[dict] = []
    cursor = None
    while True:
        kw = {"type": "upload", "resource_type": "image", "prefix": prefix, "max_results": 200}
        if cursor:
            kw["next_cursor"] = cursor
        resp = cloudinary.api.resources(**kw)
        for item in resp.get("resources", []) or []:
            pid = str(item.get("public_id") or "")
            url = str(item.get("secure_url") or "")
            if not url or not pid:
                continue
            items.append({
                "public_id": pid,
                "secure_url": url,
                "filename": os.path.basename(pid),
                "created_at": str(item.get("created_at") or ""),
            })
        cursor = resp.get("next_cursor")
        if not cursor:
            break
    return items


@app.get("/api/cloudinary/galleries")
@require_admin
def get_cloudinary_galleries():
    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    templates: list[dict] = []
    template_codes: set[str] = set()
    try:
        for it in _fetch_cloudinary_images_by_prefix("templates/"):
            pid = it["public_id"]
            if pid.lower().startswith("templates/zips/"):
                continue
            parts = pid.split("/")
            code_u = parts[1].upper() if len(parts) >= 3 else "GENERAL"
            template_codes.add(code_u)
            templates.append({**it, "product_code": code_u})
    except Exception as e:
        return jsonify({"error": f"Cloudinary templates gallery error: {e}"}), 500

    with _DB_LOCK:
        active_job_rows = exec_with_reconnect(
            _db_holder(),
            "SELECT UPPER(job_id) FROM design_jobs WHERE UPPER(status) IN ('APPROVED', 'AWAITING_HUMAN') AND image_url IS NOT NULL AND TRIM(image_url) != ''",
        ).rows
    active_job_ids = {str(r[0]).upper() for r in active_job_rows if r[0]}

    mockups: list[dict] = []
    mockup_codes: set[str] = set()
    for prefix, folder_kind in (("approved/mockups/", "approved"), ("mockups/", "pending")):
        try:
            for it in _fetch_cloudinary_images_by_prefix(prefix):
                m_jid = re.match(r"^(JOB-[A-Z0-9]+)", str(it.get("filename") or "").upper())
                if m_jid and m_jid.group(1) not in active_job_ids:
                    continue
                pid = it["public_id"]
                parts = pid.split("/")
                code_u = parts[2].upper() if (folder_kind == "approved" and len(parts) >= 4) else (parts[1].upper() if len(parts) >= 3 else "GENERAL")
                mockup_codes.add(code_u)
                mockups.append({**it, "product_code": code_u, "folder_kind": folder_kind})
        except Exception:
            pass

    templates.sort(key=lambda x: (x["product_code"], x["filename"]))
    mockups.sort(key=lambda x: (0 if x["folder_kind"] == "approved" else 1, x["product_code"], x["filename"]))
    return jsonify({
        "templates": templates,
        "mockups": mockups,
        "template_codes": sorted(template_codes),
        "mockup_codes": sorted(mockup_codes),
    })


@app.post("/api/assets/delete-design")
@require_admin
def delete_single_design_media():
    body = request.get_json(silent=True) or {}
    job_id = str(body.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"error": "job_id is required."}), 400

    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    has_cloudinary = bool(cname and akey and asec)
    if has_cloudinary:
        cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    with _DB_LOCK:
        rows = exec_with_reconnect(
            _db_holder(),
            "SELECT image_url FROM design_jobs WHERE job_id = ? LIMIT 1",
            [job_id],
        ).rows
        if not rows:
            return jsonify({"error": f"Job '{job_id}' not found."}), 404
        image_url = rows[0][0]
        cloudinary_deleted = 0
        if has_cloudinary and image_url:
            pf, mockups = _parse_media(image_url)
            urls = ([pf] if pf else []) + [mu for mu in (mockups or {}).values() if mu]
            for u in urls:
                pid = _extract_cloudinary_public_id(str(u))
                if pid:
                    try:
                        cloudinary.uploader.destroy(pid, resource_type="image", invalidate=True)
                        cloudinary_deleted += 1
                    except Exception:
                        pass
        exec_with_reconnect(
            _db_holder(),
            "UPDATE design_jobs SET image_url = '', updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
            [job_id],
        )

    return jsonify({"ok": True, "job_id": job_id, "cloudinary_deleted": cloudinary_deleted})


@app.post("/api/cloudinary/delete-template")
@require_admin
def delete_clean_template_asset():
    body = request.get_json(silent=True) or {}
    public_id = str(body.get("public_id") or "").strip()
    secure_url = str(body.get("secure_url") or "").strip()
    code_u = re.sub(r"[^A-Z0-9_-]+", "", str(body.get("product_code") or "").upper().strip())
    if not public_id or not public_id.lower().startswith("templates/"):
        return jsonify({"error": "Valid template public_id under templates/ is required."}), 400

    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    try:
        cloudinary.uploader.destroy(public_id, resource_type="image", invalidate=True)
    except Exception as e:
        return jsonify({"error": f"Cloudinary delete failed: {e}"}), 500

    def _keep_url(u: str) -> bool:
        us = str(u or "").strip()
        if not us:
            return False
        if secure_url and us == secure_url:
            return False
        if public_id in us:
            return False
        return True

    if code_u:
        with _DB_LOCK:
            cat_rows = exec_with_reconnect(
                _db_holder(),
                "SELECT COALESCE(template_png_paths, '[]') FROM template_catalog WHERE UPPER(product_code) = ? LIMIT 1",
                [code_u],
            ).rows
            if cat_rows:
                try:
                    cur_urls = json.loads(cat_rows[0][0] or "[]")
                except Exception:
                    cur_urls = []
                new_urls = [u for u in cur_urls if _keep_url(u)]
                exec_with_reconnect(
                    _db_holder(),
                    "UPDATE template_catalog SET template_png_paths = ?, updated_at = CURRENT_TIMESTAMP WHERE UPPER(product_code) = ?",
                    [json.dumps(new_urls), code_u],
                )
                sync_sku_template_paths(_db_holder(), code_u, new_urls)

            ensure_zip_state_table(_db_holder())
            z_rows = exec_with_reconnect(
                _db_holder(),
                "SELECT COALESCE(urls_json, '[]') FROM template_zip_state WHERE UPPER(product_code) = ? LIMIT 1",
                [code_u],
            ).rows
            if z_rows:
                try:
                    z_urls = json.loads(z_rows[0][0] or "[]")
                except Exception:
                    z_urls = []
                new_z_urls = [u for u in z_urls if _keep_url(u)]
                new_cols = extract_colours_from_urls(code_u, new_z_urls)
                exec_with_reconnect(
                    _db_holder(),
                    "UPDATE template_zip_state SET urls_json = ?, colours_json = ? WHERE UPPER(product_code) = ?",
                    [json.dumps(new_z_urls), json.dumps(new_cols), code_u],
                )
            _sync_template_upload_status_table(_db_holder())

    return jsonify({"ok": True, "public_id": public_id, "product_code": code_u})


@app.get("/api/inspirations")
@require_admin
def list_inspirations():
    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)
    try:
        items = _fetch_cloudinary_images_by_prefix("inspirations/")
    except Exception as e:
        return jsonify({"error": f"Could not list inspirations: {e}"}), 500
    return jsonify({"inspirations": items, "count": len(items)})


@app.post("/api/inspirations/upload")
@require_admin
def upload_inspiration_image():
    body = request.get_json(silent=True) or {}
    filename = os.path.basename(str(body.get("filename") or "").strip())
    data_b64 = str(body.get("data_base64") or "").strip()
    if not filename or not data_b64:
        return jsonify({"error": "Image file is required."}), 400
    ext = os.path.splitext(filename)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        return jsonify({"error": "Only PNG, JPG, or WEBP images are allowed."}), 400
    if "," in data_b64 and data_b64.startswith("data:"):
        data_b64 = data_b64.split(",", 1)[1]
    try:
        raw_bytes = base64.b64decode(data_b64)
    except Exception:
        return jsonify({"error": "Invalid image encoding."}), 400

    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", os.path.splitext(filename)[0]).strip("_") or f"insp_{int(time.time())}"
    res = cloudinary.uploader.upload(
        io.BytesIO(raw_bytes),
        folder="inspirations",
        asset_folder="inspirations",
        public_id=stem,
        overwrite=True,
        resource_type="image",
    )
    return jsonify({"ok": True, "public_id": res.get("public_id"), "secure_url": res.get("secure_url")})


@app.post("/api/inspirations/delete")
@require_admin
def delete_inspiration_image():
    body = request.get_json(silent=True) or {}
    public_id = str(body.get("public_id") or "").strip()
    if not public_id or not public_id.lower().startswith("inspirations/"):
        return jsonify({"error": "Valid public_id under inspirations/ is required."}), 400

    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)
    cloudinary.uploader.destroy(public_id, resource_type="image", invalidate=True)
    return jsonify({"ok": True, "public_id": public_id})


@app.get("/api/brand-info")
@require_admin
def get_brand_info():
    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    with _DB_LOCK:
        _ensure_pipeline_settings_table(_db_holder())
        rows = exec_with_reconnect(
            _db_holder(),
            "SELECT value FROM admin_settings WHERE key = 'brand_name' LIMIT 1",
        ).rows
    brand_name = str(rows[0][0]).strip() if rows and rows[0][0] else ""
    try:
        all_brand_imgs = _fetch_cloudinary_images_by_prefix("brand_info/")
    except Exception:
        all_brand_imgs = []
    logos = [it for it in all_brand_imgs if not it["public_id"].lower().startswith("brand_info/labels/")]
    labels = [it for it in all_brand_imgs if it["public_id"].lower().startswith("brand_info/labels/")]
    return jsonify({"brand_name": brand_name, "logos": logos, "labels": labels})


@app.post("/api/brand-info/delete-logo")
@require_admin
def delete_brand_logo():
    body = request.get_json(silent=True) or {}
    public_id = str(body.get("public_id") or "").strip()
    if not public_id or not public_id.lower().startswith("brand_info/"):
        return jsonify({"error": "Valid public_id under brand_info/ is required."}), 400
    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)
    cloudinary.uploader.destroy(public_id, resource_type="image", invalidate=True)
    return jsonify({"ok": True, "public_id": public_id})


@app.post("/api/brand-info/labels")
@require_admin
def save_clothing_label():
    body = request.get_json(silent=True) or {}
    label_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(body.get("name") or "label").strip()).strip("_") or f"label_{int(time.time())}"
    data_b64 = str(body.get("data_base64") or "").strip()
    if not data_b64:
        return jsonify({"error": "Label PNG image data is required."}), 400
    if "," in data_b64 and data_b64.startswith("data:"):
        data_b64 = data_b64.split(",", 1)[1]
    try:
        raw_bytes = base64.b64decode(data_b64)
    except Exception:
        return jsonify({"error": "Invalid image encoding."}), 400

    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    res = cloudinary.uploader.upload(
        io.BytesIO(raw_bytes),
        folder="brand_info/labels",
        asset_folder="brand_info/labels",
        public_id=label_name,
        overwrite=True,
        resource_type="image",
        format="png",
    )
    return jsonify({"ok": True, "public_id": res.get("public_id"), "secure_url": res.get("secure_url")})


@app.post("/api/brand-info")
@require_admin
def save_brand_info():
    body = request.get_json(silent=True) or {}
    brand_name = str(body.get("brand_name") or "").strip()
    filename = os.path.basename(str(body.get("filename") or "").strip())
    data_b64 = str(body.get("data_base64") or "").strip()

    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return jsonify({"error": "Cloudinary credentials missing in .env."}), 500
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

    if brand_name:
        with _DB_LOCK:
            _ensure_pipeline_settings_table(_db_holder())
            exec_with_reconnect(
                _db_holder(),
                """
                INSERT INTO admin_settings (key, value, updated_at)
                VALUES ('brand_name', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """,
                [brand_name],
            )

    logo_url = ""
    if filename and data_b64:
        ext = os.path.splitext(filename)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp"):
            return jsonify({"error": "Logo must be PNG, JPG, or WEBP."}), 400
        if "," in data_b64 and data_b64.startswith("data:"):
            data_b64 = data_b64.split(",", 1)[1]
        raw_bytes = base64.b64decode(data_b64)
        stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", os.path.splitext(filename)[0]).strip("_") or "brand_logo"
        res = cloudinary.uploader.upload(
            io.BytesIO(raw_bytes),
            folder="brand_info",
            asset_folder="brand_info",
            public_id=stem,
            overwrite=True,
            resource_type="image",
        )
        logo_url = res.get("secure_url", "")

    meta = json.dumps({"brand_name": brand_name, "logo_url": logo_url}).encode("utf-8")
    try:
        cloudinary.uploader.upload(
            io.BytesIO(meta),
            folder="brand_info",
            asset_folder="brand_info",
            public_id="brand_meta.json",
            overwrite=True,
            resource_type="raw",
        )
    except Exception:
        pass

    return jsonify({"ok": True, "brand_name": brand_name, "logo_url": logo_url})


def _ensure_brand_profile_table(db_holder: dict) -> None:
    exec_with_reconnect(
        db_holder,
        """
        CREATE TABLE IF NOT EXISTS brand_profile (
            id INTEGER PRIMARY KEY,
            brand_name TEXT DEFAULT '',
            brand_motto TEXT DEFAULT '',
            design_inspiration TEXT DEFAULT '',
            target_audience TEXT DEFAULT '',
            clothing_types TEXT DEFAULT '',
            print_methods TEXT DEFAULT 'DTF, DTG, Puff, Embroidery',
            color_palette_notes TEXT DEFAULT '',
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    rows = exec_with_reconnect(db_holder, "SELECT id FROM brand_profile WHERE id = 1").rows
    if not rows:
        _ensure_pipeline_settings_table(db_holder)
        bn_rows = exec_with_reconnect(
            db_holder, "SELECT value FROM admin_settings WHERE key = 'brand_name' LIMIT 1"
        ).rows
        bn = str(bn_rows[0][0]).strip() if bn_rows and bn_rows[0][0] else "DEX//"
        exec_with_reconnect(
            db_holder,
            "INSERT INTO brand_profile (id, brand_name) VALUES (1, ?)",
            [bn],
        )

    exec_with_reconnect(
        db_holder,
        """
        CREATE TABLE IF NOT EXISTS brand_design_clusters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            value TEXT NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    cl_cnt = int(exec_with_reconnect(db_holder, "SELECT COUNT(*) FROM brand_design_clusters").rows[0][0] or 0)
    if cl_cnt == 0:
        bp_rows = exec_with_reconnect(db_holder, "SELECT COALESCE(design_inspiration, '') FROM brand_profile WHERE id = 1").rows
        raw_insp = str(bp_rows[0][0] or "").strip() if bp_rows else ""
        if raw_insp:
            seed_clusters = []
            if raw_insp.startswith("["):
                try:
                    for item in json.loads(raw_insp):
                        if isinstance(item, dict) and (item.get("title") or item.get("value")):
                            seed_clusters.append((str(item.get("title") or "Cluster").strip(), str(item.get("value") or "").strip()))
                except Exception:
                    seed_clusters = []
            else:
                seed_clusters = [("General Direction", raw_insp)]
            for ct, cv in seed_clusters:
                exec_with_reconnect(
                    db_holder,
                    "INSERT INTO brand_design_clusters (title, value) VALUES (?, ?)",
                    [ct, cv],
                )


@app.get("/api/brand-profile")
@require_admin
def get_brand_profile():
    with _DB_LOCK:
        _ensure_brand_profile_table(_db_holder())
        rows = exec_with_reconnect(
            _db_holder(),
            """
            SELECT brand_name, brand_motto, design_inspiration, target_audience,
                   clothing_types, print_methods, color_palette_notes, updated_at
            FROM brand_profile
            WHERE id = 1
            LIMIT 1
            """,
        ).rows
        cl_rows = exec_with_reconnect(
            _db_holder(),
            "SELECT id, title, value FROM brand_design_clusters ORDER BY id ASC",
        ).rows
    r = rows[0] if rows else ("", "", "", "", "", "DTF, DTG, Puff, Embroidery", "", "")
    clusters = [{"id": cr[0], "title": cr[1], "value": cr[2]} for cr in cl_rows]
    return jsonify({
        "brand_name": r[0] or "",
        "brand_motto": r[1] or "",
        "design_inspiration": r[2] or "",
        "clusters": clusters,
        "target_audience": r[3] or "",
        "clothing_types": r[4] or "",
        "print_methods": r[5] or "",
        "color_palette_notes": r[6] or "",
        "updated_at": r[7] or "",
    })


@app.post("/api/brand-profile")
@require_admin
def save_brand_profile():
    body = request.get_json(silent=True) or {}
    brand_name = str(body.get("brand_name") or "").strip()
    brand_motto = str(body.get("brand_motto") or "").strip()
    design_inspiration = str(body.get("design_inspiration") or "").strip()
    clusters_in = body.get("clusters")
    target_audience = str(body.get("target_audience") or "").strip()
    clothing_types = str(body.get("clothing_types") or "").strip()
    print_methods = str(body.get("print_methods") or "").strip()
    color_palette_notes = str(body.get("color_palette_notes") or "").strip()

    clean_clusters = []
    if isinstance(clusters_in, list):
        for c in clusters_in:
            if isinstance(c, dict):
                ct = str(c.get("title") or "").strip()
                cv = str(c.get("value") or "").strip()
                if ct or cv:
                    clean_clusters.append({"title": ct or "Cluster", "value": cv})
        design_inspiration = json.dumps(clean_clusters)
    elif design_inspiration.startswith("["):
        try:
            for c in json.loads(design_inspiration):
                if isinstance(c, dict) and (c.get("title") or c.get("value")):
                    clean_clusters.append({"title": str(c.get("title") or "Cluster").strip(), "value": str(c.get("value") or "").strip()})
        except Exception:
            pass

    with _DB_LOCK:
        _ensure_brand_profile_table(_db_holder())
        exec_with_reconnect(
            _db_holder(),
            """
            INSERT INTO brand_profile (
                id, brand_name, brand_motto, design_inspiration, target_audience,
                clothing_types, print_methods, color_palette_notes, updated_at
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET
                brand_name = excluded.brand_name,
                brand_motto = excluded.brand_motto,
                design_inspiration = excluded.design_inspiration,
                target_audience = excluded.target_audience,
                clothing_types = excluded.clothing_types,
                print_methods = excluded.print_methods,
                color_palette_notes = excluded.color_palette_notes,
                updated_at = CURRENT_TIMESTAMP
            """,
            [
                brand_name, brand_motto, design_inspiration, target_audience,
                clothing_types, print_methods, color_palette_notes,
            ],
        )
        if isinstance(clusters_in, list) or design_inspiration.startswith("["):
            exec_with_reconnect(_db_holder(), "DELETE FROM brand_design_clusters")
            for c in clean_clusters:
                exec_with_reconnect(
                    _db_holder(),
                    "INSERT INTO brand_design_clusters (title, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                    [c["title"], c["value"]],
                )
        if brand_name:
            _ensure_pipeline_settings_table(_db_holder())
            exec_with_reconnect(
                _db_holder(),
                """
                INSERT INTO admin_settings (key, value, updated_at)
                VALUES ('brand_name', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """,
                [brand_name],
            )
    return jsonify({"ok": True})


def _sync_template_upload_status_table(db_holder: dict) -> None:
    exec_with_reconnect(
        db_holder,
        """
        CREATE TABLE IF NOT EXISTS template_upload_status (
            product_code TEXT PRIMARY KEY,
            category_name TEXT DEFAULT '',
            upload_status TEXT NOT NULL,
            template_count INTEGER DEFAULT 0,
            colours_json TEXT DEFAULT '[]',
            has_zip INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    ensure_zip_state_table(db_holder)
    cat_rows = exec_with_reconnect(
        db_holder,
        "SELECT UPPER(product_code), COALESCE(category_name, ''), COALESCE(available_colours, '[]'), COALESCE(template_png_paths, '[]') FROM template_catalog",
    ).rows
    zip_rows = exec_with_reconnect(
        db_holder,
        "SELECT UPPER(product_code), COALESCE(colours_json, '[]'), COALESCE(zip_url, ''), COALESCE(urls_json, '[]') FROM template_zip_state",
    ).rows
    existing_rows = exec_with_reconnect(
        db_holder,
        "SELECT UPPER(product_code), COALESCE(category_name, ''), COALESCE(upload_status, ''), COALESCE(template_count, 0), COALESCE(colours_json, '[]'), COALESCE(has_zip, 0) FROM template_upload_status",
    ).rows
    zip_by_code = {str(r[0]): r for r in zip_rows if r[0]}
    existing_by_code = {
        str(r[0]): (str(r[1]), str(r[2]), int(r[3] or 0), str(r[4]), int(r[5] or 0))
        for r in existing_rows
        if r[0]
    }

    upsert_sql = """
        INSERT INTO template_upload_status (product_code, category_name, upload_status, template_count, colours_json, has_zip, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(product_code) DO UPDATE SET
            category_name = excluded.category_name,
            upload_status = excluded.upload_status,
            template_count = excluded.template_count,
            colours_json = excluded.colours_json,
            has_zip = excluded.has_zip,
            updated_at = CURRENT_TIMESTAMP
    """
    stmts = []
    for pcode, cat_name, avail_cols_raw, tpl_paths_raw in cat_rows:
        code_u = str(pcode or "").strip().upper()
        if not code_u:
            continue
        try:
            tpl_urls = [str(u) for u in json.loads(tpl_paths_raw or "[]") if str(u).startswith("http")]
        except Exception:
            tpl_urls = []
        z = zip_by_code.get(code_u)
        has_zip = 1 if (z and str(z[2] or "").strip()) else 0
        if not tpl_urls and z:
            try:
                tpl_urls = [str(u) for u in json.loads(z[3] or "[]") if str(u).startswith("http")]
            except Exception:
                tpl_urls = []

        upload_status = "UPLOADED" if tpl_urls else "NOT_UPLOADED"
        colours_list = extract_colours_from_urls(code_u, tpl_urls) if tpl_urls else []
        if not colours_list:
            try:
                colours_list = json.loads(avail_cols_raw or "[]")
            except Exception:
                colours_list = []

        colours_str = json.dumps(colours_list)
        t_cnt = len(tpl_urls)
        new_sig = (str(cat_name or ""), upload_status, t_cnt, colours_str, has_zip)
        if existing_by_code.get(code_u) != new_sig:
            stmts.append((upsert_sql, [code_u, cat_name, upload_status, t_cnt, colours_str, has_zip]))

    if stmts:
        try:
            db_holder["client"].batch(stmts)
        except Exception:
            for sql, params in stmts:
                exec_with_reconnect(db_holder, sql, params)


@app.get("/api/tables/<table_name>")
@require_admin
def get_table_rows(table_name: str):
    if table_name not in ALLOWED_TABLES:
        return jsonify({"error": f"Table '{table_name}' is not allow-listed."}), 400

    page = max(1, int(request.args.get("page") or 1))
    page_size = min(100, max(5, int(request.args.get("page_size") or 25)))
    offset = (page - 1) * page_size
    q = str(request.args.get("q") or "").strip().lower()
    col_name = str(request.args.get("col") or "").strip()
    col_q = str(request.args.get("col_q") or "").strip().lower()
    status_filter = str(request.args.get("status") or "").strip().upper()

    with _DB_LOCK:
        if table_name == "template_zip_state":
            ensure_zip_state_table(_db_holder())
        elif table_name == "template_upload_status":
            _sync_template_upload_status_table(_db_holder())
        elif table_name in ("brand_profile", "brand_design_clusters"):
            _ensure_brand_profile_table(_db_holder())
        col_info = exec_with_reconnect(_db_holder(), f'PRAGMA table_info("{table_name}")').rows
        columns = [r[1] for r in col_info]
        if not columns:
            return jsonify({"columns": [], "rows": [], "total": 0, "status_counts": _fetch_status_counts()})

        where_clauses = []
        params = []
        if status_filter and "status" in columns:
            where_clauses.append("UPPER(status) = ?")
            params.append(status_filter)
        if q:
            like_parts = [f'LOWER(CAST("{c}" AS TEXT)) LIKE ?' for c in columns]
            where_clauses.append("(" + " OR ".join(like_parts) + ")")
            params.extend([f"%{q}%"] * len(columns))
        if col_q:
            if col_name and col_name in columns:
                where_clauses.append(f'LOWER(CAST("{col_name}" AS TEXT)) LIKE ?')
                params.append(f"%{col_q}%")
            else:
                like_parts = [f'LOWER(CAST("{c}" AS TEXT)) LIKE ?' for c in columns]
                where_clauses.append("(" + " OR ".join(like_parts) + ")")
                params.extend([f"%{col_q}%"] * len(columns))

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        total = int(exec_with_reconnect(_db_holder(), f'SELECT COUNT(*) FROM "{table_name}" {where_sql}', params).rows[0][0])
        col_list = ", ".join(f'"{c}"' for c in columns)
        raw_rows = exec_with_reconnect(
            _db_holder(),
            f'SELECT {col_list} FROM "{table_name}" {where_sql} ORDER BY rowid DESC LIMIT ? OFFSET ?',
            params + [page_size, offset],
        ).rows

    dict_rows = [dict(zip(columns, r)) for r in raw_rows]
    return jsonify({
        "table": table_name,
        "columns": columns,
        "rows": dict_rows,
        "total": total,
        "page": page,
        "page_size": page_size,
        "status_counts": _fetch_status_counts(),
    })


@app.get("/api/tables/<table_name>.csv")
@require_admin
def export_table_csv(table_name: str):
    if table_name not in ALLOWED_TABLES:
        return jsonify({"error": f"Table '{table_name}' is not allow-listed."}), 400

    with _DB_LOCK:
        if table_name == "template_zip_state":
            ensure_zip_state_table(_db_holder())
        elif table_name == "template_upload_status":
            _sync_template_upload_status_table(_db_holder())
        elif table_name in ("brand_profile", "brand_design_clusters"):
            _ensure_brand_profile_table(_db_holder())
        col_info = exec_with_reconnect(_db_holder(), f'PRAGMA table_info("{table_name}")').rows
        columns = [r[1] for r in col_info]
        col_list = ", ".join(f'"{c}"' for c in columns)
        rows = exec_with_reconnect(
            _db_holder(),
            f'SELECT {col_list} FROM "{table_name}" ORDER BY rowid DESC',
        ).rows

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(columns)
    for r in rows:
        writer.writerow(["" if v is None else v for v in r])

    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{table_name}.csv"'},
    )


_PIPELINE_LOCK = threading.Lock()
_PIPELINE_STATE: dict = {
    "running": False,
    "mode": None,
    "active_job_id": None,
    "active_category": None,
    "active_colour": None,
    "stage": "idle",
    "attempt": 0,
    "max_attempts": 3,
    "score": None,
    "message": "Idle",
    "started_at": None,
    "finished_at": None,
    "last_completed_job_id": None,
    "jobs_completed_this_run": 0,
    "recent_events": [],
}


def _ensure_pipeline_settings_table(db_holder: dict) -> None:
    exec_with_reconnect(
        db_holder,
        """
        CREATE TABLE IF NOT EXISTS admin_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )


def _get_pipeline_enabled(db_holder: dict) -> bool:
    _ensure_pipeline_settings_table(db_holder)
    rows = exec_with_reconnect(
        db_holder,
        "SELECT value FROM admin_settings WHERE key = 'design_pipeline_enabled' LIMIT 1",
    ).rows
    if not rows:
        return True
    return str(rows[0][0] or "").strip().lower() not in ("0", "false", "off", "no")


def _set_pipeline_enabled(db_holder: dict, enabled: bool) -> bool:
    _ensure_pipeline_settings_table(db_holder)
    val = "1" if enabled else "0"
    exec_with_reconnect(
        db_holder,
        """
        INSERT INTO admin_settings (key, value, updated_at)
        VALUES ('design_pipeline_enabled', ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
        """,
        [val],
    )
    return enabled


def _pipeline_progress_cb(ev: dict) -> None:
    with _PIPELINE_LOCK:
        stage = str(ev.get("stage") or "")
        msg = str(ev.get("message") or "")
        if ev.get("job_id"):
            _PIPELINE_STATE["active_job_id"] = ev.get("job_id")
        if ev.get("category") is not None:
            _PIPELINE_STATE["active_category"] = ev.get("category")
        if ev.get("target_colour") is not None:
            _PIPELINE_STATE["active_colour"] = ev.get("target_colour")
        if "attempt" in ev:
            _PIPELINE_STATE["attempt"] = int(ev.get("attempt") or 0)
        if "score" in ev:
            _PIPELINE_STATE["score"] = ev.get("score")
        _PIPELINE_STATE["stage"] = stage or _PIPELINE_STATE["stage"]
        _PIPELINE_STATE["message"] = msg or _PIPELINE_STATE["message"]
        if stage == "completed":
            _PIPELINE_STATE["last_completed_job_id"] = ev.get("job_id") or _PIPELINE_STATE["active_job_id"]
            _PIPELINE_STATE["jobs_completed_this_run"] += 1

        events = _PIPELINE_STATE["recent_events"]
        events.insert(0, {
            "time": time.strftime("%H:%M:%S"),
            "job_id": ev.get("job_id") or _PIPELINE_STATE["active_job_id"] or "",
            "stage": stage,
            "message": msg,
        })
        del events[25:]


def _run_worker_background(mode: str, target_job_id: str | None = None) -> None:
    try:
        import designer_worker  # noqa: E402
        designer_worker.run_part3_studio(
            target_job_id=target_job_id,
            progress_cb=_pipeline_progress_cb,
        )
    except Exception as e:
        _pipeline_progress_cb({"stage": "error", "message": f"Worker error: {e}"})
    finally:
        with _PIPELINE_LOCK:
            _PIPELINE_STATE["running"] = False
            _PIPELINE_STATE["active_job_id"] = None
            _PIPELINE_STATE["active_category"] = None
            _PIPELINE_STATE["active_colour"] = None
            _PIPELINE_STATE["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            if _PIPELINE_STATE["stage"] not in ("pipeline_off", "error"):
                _PIPELINE_STATE["stage"] = "idle"
                if not _PIPELINE_STATE["message"]:
                    _PIPELINE_STATE["message"] = "Idle"


def _ensure_design_jobs_priority_column(db_holder: dict) -> None:
    try:
        cols = {
            str(r[1]).lower()
            for r in exec_with_reconnect(db_holder, "PRAGMA table_info(design_jobs)").rows
        }
        if "priority" not in cols:
            exec_with_reconnect(
                db_holder,
                "ALTER TABLE design_jobs ADD COLUMN priority INTEGER DEFAULT 0",
            )
    except Exception:
        pass


def _start_queue_worker_if_idle(initial_msg: str = "Starting serial design job queue...") -> bool:
    with _PIPELINE_LOCK:
        if _PIPELINE_STATE["running"]:
            return False
        _PIPELINE_STATE.update({
            "running": True,
            "mode": "queue",
            "active_job_id": None,
            "active_category": None,
            "active_colour": None,
            "stage": "starting",
            "attempt": 0,
            "score": None,
            "message": initial_msg,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": None,
            "jobs_completed_this_run": 0,
        })
    t = threading.Thread(
        target=_run_worker_background,
        args=("queue", None),
        daemon=True,
    )
    t.start()
    return True


@app.get("/api/pipeline/status")
@require_admin
def get_pipeline_status():
    status_filter = str(request.args.get("status", "ALL")).upper().strip()
    counts = _fetch_status_counts()
    with _DB_LOCK:
        enabled = _get_pipeline_enabled(_db_holder())
        _ensure_design_jobs_priority_column(_db_holder())
        rerun_cnt_rows = exec_with_reconnect(
            _db_holder(),
            "SELECT COUNT(*) FROM design_jobs WHERE UPPER(status) = 'READY_FOR_GPU' AND COALESCE(TRIM(human_feedback), '') != ''",
        ).rows
        counts["RERUN_FEEDBACK"] = int(rerun_cnt_rows[0][0] or 0) if rerun_cnt_rows else 0
        where_sql = ""
        params = []
        if status_filter == "RERUN_FEEDBACK":
            where_sql = "WHERE UPPER(status) = 'READY_FOR_GPU' AND COALESCE(TRIM(human_feedback), '') != ''"
        elif status_filter and status_filter != "ALL":
            where_sql = "WHERE UPPER(status) = ?"
            params = [status_filter]
        rows = exec_with_reconnect(
            _db_holder(),
            f"""
            SELECT job_id, category, prompt, image_url,
                   art_director_score, critique_notes, human_feedback,
                   attempt_count, status, COALESCE(priority, 0)
            FROM design_jobs
            {where_sql}
            ORDER BY rowid ASC
            LIMIT 100
            """,
            params,
        ).rows

    with _PIPELINE_LOCK:
        worker = dict(_PIPELINE_STATE)
        worker["recent_events"] = list(_PIPELINE_STATE["recent_events"])
    worker["stopping_after_current"] = bool(worker["running"] and not enabled)

    active_jid = worker.get("active_job_id")
    jobs = []
    for r in rows:
        item = _serialize_job_row(r[:9])
        prompt_meta = {}
        try:
            raw_p = str(r[2] or "").strip()
            if raw_p.startswith("{"):
                prompt_meta = json.loads(raw_p)
        except Exception:
            prompt_meta = {}
        item["target_colour"] = prompt_meta.get("target_colour", "")
        item["fabric_tone"] = prompt_meta.get("fabric_tone", "")
        item["design_title"] = prompt_meta.get("design_title", "") or item.get("article_name", "")
        item["print_method"] = item.get("print_type", "DTF")
        item["priority"] = int(r[9] or 0)
        item["is_active"] = bool(worker["running"] and active_jid and item["job_id"] == active_jid)
        jobs.append(item)

    return jsonify({
        "pipeline_enabled": enabled,
        "worker": worker,
        "status_counts": counts,
        "jobs": jobs,
    })


@app.post("/api/pipeline/toggle")
@require_admin
def toggle_pipeline():
    body = request.get_json(silent=True) or {}
    if "enabled" not in body:
        return jsonify({"error": "Missing 'enabled' boolean."}), 400
    enabled = bool(body["enabled"])
    with _DB_LOCK:
        _set_pipeline_enabled(_db_holder(), enabled)
        queued_cnt = exec_with_reconnect(
            _db_holder(),
            "SELECT COUNT(*) FROM design_jobs WHERE status = 'READY_FOR_GPU'",
        ).rows[0][0]

    started = False
    if enabled and int(queued_cnt or 0) > 0:
        started = _start_queue_worker_if_idle("Pipeline turned ON — running queued jobs serially...")

    with _PIPELINE_LOCK:
        running = bool(_PIPELINE_STATE["running"])
        active_jid = _PIPELINE_STATE["active_job_id"]
    stopping_after = bool(running and not enabled)
    if stopping_after:
        msg = (
            f"Pipeline switch turned OFF. Active job {active_jid or ''} will finish cleanly, "
            "and no new jobs will be sent afterwards."
        )
    elif enabled and started:
        msg = f"Pipeline switch turned ON. Started running {queued_cnt} queued job(s) serially."
    elif enabled:
        msg = "Pipeline switch turned ON. Ready to run design jobs."
    else:
        msg = "Pipeline switch turned OFF. No jobs will be sent to the designer model."
    return jsonify({
        "ok": True,
        "pipeline_enabled": enabled,
        "running": running,
        "started": started,
        "stopping_after_current": stopping_after,
        "message": msg,
    })


@app.post("/api/pipeline/run")
@require_admin
def run_pipeline_jobs():
    body = request.get_json(silent=True) or {}
    job_id = str(body.get("job_id") or "").strip() or None

    with _DB_LOCK:
        enabled = _get_pipeline_enabled(_db_holder())
        if not enabled:
            return jsonify({
                "error": "Pipeline switch is OFF. Turn ON the pipeline switch before starting jobs."
            }), 400

        _ensure_design_jobs_priority_column(_db_holder())
        if job_id:
            rows = exec_with_reconnect(
                _db_holder(),
                "SELECT status FROM design_jobs WHERE job_id = ? LIMIT 1",
                [job_id],
            ).rows
            if not rows:
                return jsonify({"error": f"Job '{job_id}' not found."}), 404
            cur_status = str(rows[0][0] or "").upper()
            if cur_status == "IN_PROGRESS":
                return jsonify({"error": f"Job '{job_id}' is already IN_PROGRESS."}), 409
            prio = int(time.time() * 1000)
            exec_with_reconnect(
                _db_holder(),
                "UPDATE design_jobs SET status = 'READY_FOR_GPU', priority = ? WHERE job_id = ?",
                [prio, job_id],
            )

    started = _start_queue_worker_if_idle(
        f"Prioritized {job_id} first, then serial queue..." if job_id else "Starting serial design job queue..."
    )
    if not started:
        if job_id:
            with _PIPELINE_LOCK:
                active_jid = _PIPELINE_STATE["active_job_id"]
            return jsonify({
                "ok": True,
                "queued_next": True,
                "job_id": job_id,
                "message": (
                    f"Prioritized {job_id} to run NEXT after {active_jid or 'current job'} finishes, "
                    "then the serial queue will continue."
                ),
            })
        return jsonify({
            "error": "Worker is already running the queue."
        }), 409

    return jsonify({
        "ok": True,
        "mode": "queue",
        "job_id": job_id,
        "message": (
            f"Running prioritized {job_id} first, then continuing serial queue."
            if job_id else "Started serial design job queue."
        ),
    })


def _pipeline_auto_dispatcher() -> None:
    """When pipeline switch is ON and worker is idle, automatically pick up READY_FOR_GPU jobs."""
    while True:
        time.sleep(5)
        try:
            with _PIPELINE_LOCK:
                if _PIPELINE_STATE["running"]:
                    continue
                if "402" in str(_PIPELINE_STATE.get("message") or "").lower():
                    continue
            with _DB_LOCK:
                if not _get_pipeline_enabled(_db_holder()):
                    continue
                has_job = exec_with_reconnect(
                    _db_holder(),
                    "SELECT 1 FROM design_jobs WHERE status = 'READY_FOR_GPU' LIMIT 1",
                ).rows
            if has_job:
                _start_queue_worker_if_idle("Pipeline ON — starting next queued design job...")
        except Exception:
            pass


CLIENT_DIR = os.path.join(ROOT_DIR, "admin_client")


@app.get("/")
def serve_client_index():
    return send_from_directory(CLIENT_DIR, "index.html")


@app.get("/<path:rel_path>")
def serve_client_static(rel_path: str):
    if rel_path.startswith("api/"):
        return jsonify({"error": "Not found"}), 404
    full_path = os.path.normpath(os.path.join(CLIENT_DIR, rel_path))
    if not full_path.startswith(os.path.normpath(CLIENT_DIR)) or not os.path.isfile(full_path):
        return jsonify({"error": "Not found"}), 404
    return send_from_directory(CLIENT_DIR, rel_path)


_DISPATCHER_STARTED = False


def _ensure_dispatcher_started() -> None:
    global _DISPATCHER_STARTED
    if not _DISPATCHER_STARTED:
        _DISPATCHER_STARTED = True
        threading.Thread(target=_pipeline_auto_dispatcher, daemon=True).start()


_ensure_dispatcher_started()


if __name__ == "__main__":
    host = os.environ.get("ADMIN_API_HOST", "127.0.0.1")
    port = int(os.environ.get("ADMIN_API_PORT", "8765"))
    print(f"Qikink Admin API server running at http://{host}:{port}")
    app.run(host=host, port=port, debug=False)
