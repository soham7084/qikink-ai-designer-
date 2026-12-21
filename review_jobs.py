import argparse
import json
import os
import re
import time
import webbrowser
from datetime import datetime
import cloudinary
import cloudinary.uploader
import libsql_client


def _load_dotenv_if_missing(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if key and key not in os.environ:
                os.environ[key] = val


def _configure_cloudinary() -> bool:
    cloud_name = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    api_key = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    api_secret = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cloud_name and api_key and api_secret):
        return False
    cloudinary.config(
        cloud_name=cloud_name,
        api_key=api_key,
        api_secret=api_secret,
        secure=True,
    )
    return True


def _timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _clean_code(category: str) -> str:
    return re.sub(r"[^A-Z0-9_-]+", "_", str(category or "").upper().strip()).strip("_") or "GENERAL"


def _extract_cloudinary_public_id(url: str) -> str | None:
    m = re.search(r"/upload/(?:v\d+/)?(.+?)\.[a-z0-9]+(?:\?.*)?$", str(url or "").strip(), re.IGNORECASE)
    return m.group(1) if m else None


def _extract_job_memory_fields(raw_prompt: str, category: str) -> tuple[str, str, str]:
    """Returns (clean_graphic_brief, article_type, print_method) for brand_memory."""
    text = str(raw_prompt or "").strip()
    article_type = ""
    print_method = ""
    brief = text

    if text.startswith("{") and text.endswith("}"):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                brief = str(
                    payload.get("graphic_brief")
                    or payload.get("prompt")
                    or payload.get("brief")
                    or ""
                ).strip()
                article_type = str(payload.get("article_type") or "").strip().lower()
                print_method = str(payload.get("print_method") or "").strip().lower()
        except json.JSONDecodeError:
            pass
    elif "|" in text:
        parts = []
        for seg in text.split("|"):
            s = seg.strip()
            low = s.lower()
            if low.startswith("article:") or low.startswith("article_type:"):
                article_type = s.split(":", 1)[1].strip().lower()
            elif low.startswith("print:") or low.startswith("print_method:"):
                print_method = s.split(":", 1)[1].strip().lower()
            elif re.match(
                r"^\s*(product\s*id|code|colours?|colors?|sizes?|side|placements?|"
                r"scale|contrast|template\s*urls?|human\s*(?:review\s*)?feedback)\s*:",
                s,
                re.IGNORECASE,
            ):
                continue
            elif s:
                parts.append(s)
        brief = ", ".join(parts).strip()

    if not article_type:
        article_type = _clean_code(category).lower()
    if not print_method:
        print_method = "dtf"
    return brief[:2000], article_type, print_method


def ensure_brand_memory_schema(db_holder: dict) -> None:
    """Ensures brand_memory has self-learning columns without breaking existing rows."""
    exec_with_reconnect(
        db_holder,
        """
        CREATE TABLE IF NOT EXISTS brand_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            winning_prompt TEXT NOT NULL,
            user_rating INTEGER DEFAULT 10,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    existing_cols = {
        str(r[1]).lower()
        for r in exec_with_reconnect(db_holder, "PRAGMA table_info(brand_memory)").rows
    }
    additions = [
        ("article_type", "TEXT"),
        ("print_method", "TEXT"),
        ("outcome", "TEXT"),
        ("feedback_note", "TEXT"),
        ("job_id", "TEXT"),
    ]
    for col_name, col_type in additions:
        if col_name not in existing_cols:
            exec_with_reconnect(
                db_holder,
                f"ALTER TABLE brand_memory ADD COLUMN {col_name} {col_type}",
            )


def record_brand_memory(
    db_holder: dict,
    job_id: str,
    category: str,
    raw_prompt: str,
    outcome: str,
    feedback_note: str = "",
    user_rating: int = 10,
) -> None:
    """Saves an APPROVED / REGENERATE / REJECTED lesson into brand_memory for future designs."""
    try:
        ensure_brand_memory_schema(db_holder)
        brief, article_type, print_method = _extract_job_memory_fields(raw_prompt, category)
        code_u = _clean_code(category)
        clean_note = str(feedback_note or "").strip()
        exec_with_reconnect(
            db_holder,
            """
            INSERT INTO brand_memory (
                category, winning_prompt, user_rating,
                article_type, print_method, outcome, feedback_note, job_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                code_u,
                brief or str(raw_prompt or "")[:500],
                int(user_rating),
                article_type,
                print_method,
                outcome.upper(),
                clean_note,
                job_id,
            ],
        )
        print(f"   brand_memory saved: {outcome.upper()} [{code_u} | {article_type} | {print_method}]")
    except Exception as e:
        print(f"   warning: could not record brand_memory for {job_id}: {e}")


def append_critique_note(existing_notes: str | None, tag: str, note: str = "") -> str:
    """Appends a timestamped human review entry without overwriting prior notes."""
    prev = str(existing_notes or "").strip()
    clean_note = str(note or "").strip()
    label = f"[{tag.upper()} | {_timestamp()}]"
    entry = f"{label} {clean_note}" if clean_note else label
    return f"{prev}\n{entry}" if prev else entry


def move_approved_assets_to_cloudinary(
    job_id: str,
    category: str,
    image_url: str | None,
) -> tuple[str | None, list[str], list[str]]:
    """
    Moves a job's design PNG and mockup JPGs into:
      approved/designs/{PRODUCT_CODE}/{job_id}.png
      approved/mockups/{PRODUCT_CODE}/{mockup_public_id}.jpg
    Returns (updated_image_url_json, moved_paths, warnings).
    """
    if not image_url:
        return image_url, [], ["No media URLs found to move."]
    if not _configure_cloudinary():
        return image_url, [], ["Cloudinary env vars missing; left assets in original folders."]

    try:
        payload = json.loads(image_url)
        if not isinstance(payload, dict):
            return image_url, [], ["image_url is not JSON; left assets in original folders."]
    except Exception:
        return image_url, [], ["image_url is not JSON; left assets in original folders."]

    code_u = _clean_code(category)
    moved: list[str] = []
    warnings: list[str] = []
    old_pids_to_delete: list[str] = []

    pf = str(payload.get("print_file") or "").strip()
    if pf and f"/approved/designs/{code_u}/" not in pf:
        target_folder = f"approved/designs/{code_u}"
        try:
            old_pid = _extract_cloudinary_public_id(pf)
            res = cloudinary.uploader.upload(
                pf,
                folder=target_folder,
                asset_folder=target_folder,
                public_id=job_id,
                overwrite=True,
                resource_type="image",
                format="png",
            )
            payload["print_file"] = res["secure_url"]
            moved.append(f"{target_folder}/{job_id}.png")
            new_pid = res.get("public_id")
            if old_pid and old_pid != new_pid:
                old_pids_to_delete.append(old_pid)
        except Exception as e:
            warnings.append(f"Could not move design PNG ({pf}): {e}")

    mockups = payload.get("mockups") or {}
    if isinstance(mockups, dict):
        new_mockups = {}
        target_folder = f"approved/mockups/{code_u}"
        for label, murl in mockups.items():
            murl_s = str(murl or "").strip()
            if murl_s and f"/approved/mockups/{code_u}/" not in murl_s:
                old_pid = _extract_cloudinary_public_id(murl_s)
                slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "mockup"
                pid_base = os.path.basename(old_pid) if old_pid else f"{job_id}_{slug}"
                try:
                    res = cloudinary.uploader.upload(
                        murl_s,
                        folder=target_folder,
                        asset_folder=target_folder,
                        public_id=pid_base,
                        overwrite=True,
                        resource_type="image",
                        format="jpg",
                    )
                    new_mockups[label] = res["secure_url"]
                    moved.append(f"{target_folder}/{pid_base}.jpg")
                    new_pid = res.get("public_id")
                    if old_pid and old_pid != new_pid:
                        old_pids_to_delete.append(old_pid)
                except Exception as e:
                    warnings.append(f"Could not move mockup {label} ({murl_s}): {e}")
                    new_mockups[label] = murl_s
            else:
                new_mockups[label] = murl_s
        payload["mockups"] = new_mockups

    for old_pid in old_pids_to_delete:
        try:
            cloudinary.uploader.destroy(old_pid, resource_type="image", invalidate=True)
        except Exception as e:
            warnings.append(f"Moved, but could not remove old copy {old_pid}: {e}")

    return json.dumps(payload), moved, warnings


def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)


def exec_with_reconnect(db_holder: dict, sql: str, params: list | None = None, retries: int = 4):
    params = params or []
    for attempt in range(1, retries + 1):
        try:
            return db_holder["client"].execute(sql, params)
        except Exception as e:
            msg = f"{type(e).__name__}: {e}".lower()
            is_drop = any(k in msg for k in ("serverdisconnected", "connection", "reset", "timeout", "eof"))
            if not is_drop or attempt == retries:
                raise
            try:
                db_holder["client"].close()
            except Exception:
                pass
            time.sleep(min(10, 1.5 * attempt))
            db_holder["client"] = get_db_client()


def apply_human_feedback_to_prompt(raw_prompt: str, feedback: str) -> str:
    """Stores latest human feedback and appends it to feedback_history in JSON or pipe prompts."""
    text = str(raw_prompt or "").strip()
    fb = str(feedback or "").strip()
    if not fb:
        return text

    if text.startswith("{") and text.endswith("}"):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                history = payload.get("feedback_history")
                if not isinstance(history, list):
                    history = []
                history.append({"at": _timestamp(), "note": fb})
                payload["feedback_history"] = history
                payload["human_feedback"] = fb
                return json.dumps(payload)
        except json.JSONDecodeError:
            pass

    segments = [
        seg.strip()
        for seg in text.split("|")
        if seg.strip() and not re.match(r"^\s*human[_\s]*(?:review[_\s]*)?feedback\s*:", seg, re.IGNORECASE)
    ]
    segments.append(f"Human review feedback: {fb}")
    return " | ".join(segments)


def fetch_awaiting_jobs(db_holder: dict, job_id: str | None = None) -> list:
    if job_id:
        sql = """
            SELECT job_id, category, prompt, image_url, art_director_score,
                   critique_notes, human_feedback, attempt_count
            FROM design_jobs
            WHERE status = 'AWAITING_HUMAN' AND job_id = ?
            ORDER BY rowid ASC
        """
        return exec_with_reconnect(db_holder, sql, [job_id]).rows

    sql = """
        SELECT job_id, category, prompt, image_url, art_director_score,
               critique_notes, human_feedback, attempt_count
        FROM design_jobs
        WHERE status = 'AWAITING_HUMAN'
        ORDER BY rowid ASC
    """
    return exec_with_reconnect(db_holder, sql).rows


def _parse_media(image_url: str | None) -> tuple[str | None, dict]:
    if not image_url:
        return None, {}
    try:
        payload = json.loads(image_url)
        if isinstance(payload, dict):
            return payload.get("print_file"), payload.get("mockups") or {}
    except Exception:
        pass
    return str(image_url), {}


def _parse_prompt_preview(raw_prompt: str | None) -> tuple[dict | None, str]:
    text = str(raw_prompt or "").strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                return payload, str(payload.get("graphic_brief") or "")
        except json.JSONDecodeError:
            pass
    return None, text


def display_job(row, auto_open: bool = False) -> None:
    job_id, category, raw_prompt, image_url, score, notes, human_fb, attempts = row
    print_file, mockups = _parse_media(image_url)
    meta, brief = _parse_prompt_preview(raw_prompt)

    print("\n" + "=" * 72)
    print(f"Job ID:   {job_id}  [{category}]  |  AI Score: {score}/10  |  Attempts: {attempts}")
    if meta:
        print(
            f"Details:  article={meta.get('article_type', '-')}"
            f" | print_method={meta.get('print_method', '-')}"
            f" | placements={meta.get('placement_summary') or meta.get('placements', '-')}"
        )
    print(f"Brief:    {brief}")
    if notes:
        print(f"AI Notes: {notes}")
    if human_fb:
        print(f"Human FB: {human_fb}")
    print(f"Print PNG: {print_file or '(none)'}")
    if mockups:
        print("Mockups:")
        for label, url in mockups.items():
            print(f"  - {label}: {url}")
    else:
        print("Mockups:  (none)")
    print("=" * 72)

    if auto_open:
        if print_file:
            webbrowser.open(print_file)
        for url in mockups.values():
            webbrowser.open(url)


def record_decision(
    db_holder: dict,
    job_id: str,
    raw_prompt: str,
    existing_notes: str | None,
    decision: str,
    note: str = "",
    category: str = "",
    image_url: str | None = None,
    existing_human_feedback: str | None = None,
) -> dict:
    clean_note = note.strip()
    moved: list[str] = []
    warnings: list[str] = []

    if decision == "a":
        updated_image_url = image_url
        if image_url:
            updated_image_url, moved, warnings = move_approved_assets_to_cloudinary(
                job_id, category, image_url
            )
        final_feedback = append_critique_note(
            existing_human_feedback,
            "APPROVED",
            clean_note or "Approved by human reviewer (Qikink ready)",
        )
        updated_prompt = apply_human_feedback_to_prompt(raw_prompt, clean_note) if clean_note else raw_prompt
        if image_url is not None:
            exec_with_reconnect(
                db_holder,
                """
                UPDATE design_jobs
                SET status = 'APPROVED',
                    human_feedback = ?,
                    prompt = ?,
                    image_url = ?
                WHERE job_id = ?
                """,
                [final_feedback, updated_prompt, updated_image_url, job_id],
            )
        else:
            exec_with_reconnect(
                db_holder,
                """
                UPDATE design_jobs
                SET status = 'APPROVED',
                    human_feedback = ?,
                    prompt = ?
                WHERE job_id = ?
                """,
                [final_feedback, updated_prompt, job_id],
            )
        print(f"[{job_id}] -> APPROVED ({len(moved)} asset(s) moved to approved/)")
        for m in moved:
            print(f"   moved -> {m}")
        for w in warnings:
            print(f"   warning: {w}")
        record_brand_memory(
            db_holder,
            job_id=job_id,
            category=category,
            raw_prompt=raw_prompt,
            outcome="APPROVED",
            feedback_note=clean_note,
            user_rating=10,
        )
    elif decision == "r":
        updated_prompt = apply_human_feedback_to_prompt(raw_prompt, clean_note)
        final_feedback = append_critique_note(existing_human_feedback, "REGENERATE", clean_note)
        exec_with_reconnect(
            db_holder,
            """
            UPDATE design_jobs
            SET status = 'READY_FOR_GPU',
                human_feedback = ?,
                prompt = ?
            WHERE job_id = ?
            """,
            [final_feedback, updated_prompt, job_id],
        )
        print(f"[{job_id}] -> READY_FOR_GPU (feedback appended to human_feedback & prompt)")
        record_brand_memory(
            db_holder,
            job_id=job_id,
            category=category,
            raw_prompt=raw_prompt,
            outcome="REGENERATE",
            feedback_note=clean_note,
            user_rating=4,
        )
    elif decision == "x":
        final_feedback = append_critique_note(
            existing_human_feedback,
            "REJECTED",
            clean_note or "Rejected by human reviewer",
        )
        updated_prompt = apply_human_feedback_to_prompt(raw_prompt, clean_note) if clean_note else raw_prompt
        exec_with_reconnect(
            db_holder,
            """
            UPDATE design_jobs
            SET status = 'REJECTED',
                human_feedback = ?,
                prompt = ?
            WHERE job_id = ?
            """,
            [final_feedback, updated_prompt, job_id],
        )
        print(f"[{job_id}] -> REJECTED")
        record_brand_memory(
            db_holder,
            job_id=job_id,
            category=category,
            raw_prompt=raw_prompt,
            outcome="REJECTED",
            feedback_note=clean_note,
            user_rating=1,
        )

    return {"moved": moved, "warnings": warnings}


def main() -> None:
    parser = argparse.ArgumentParser(description="Review AWAITING_HUMAN design jobs from Turso SQL.")
    parser.add_argument("--job", help="Review a specific JOB-XXXXXX id")
    parser.add_argument("--list", action="store_true", help="List AWAITING_HUMAN jobs and exit")
    parser.add_argument("--open", action="store_true", help="Open print and mockup URLs in browser")
    args = parser.parse_args()

    _load_dotenv_if_missing()
    db_holder = {"client": get_db_client()}
    try:
        rows = fetch_awaiting_jobs(db_holder, job_id=args.job)
        if not rows:
            print("No AWAITING_HUMAN jobs found.")
            return

        if args.list:
            for row in rows:
                display_job(row, auto_open=args.open)
            return

        for row in rows:
            job_id, category, raw_prompt, image_url, _, existing_notes, existing_human_fb, _ = row
            display_job(row, auto_open=args.open)

            while True:
                choice = input("Action [a=approve, r=regenerate, x=reject, s=skip, q=quit]: ").strip().lower()
                if choice == "q":
                    print("Stopped review session.")
                    return
                if choice == "s":
                    print(f"[{job_id}] skipped.")
                    break
                if choice == "a":
                    note = input("Optional approval note (appended to human_feedback): ")
                    record_decision(
                        db_holder, job_id, raw_prompt, existing_notes, "a", note,
                        category=category, image_url=image_url,
                        existing_human_feedback=existing_human_fb,
                    )
                    break
                if choice == "r":
                    feedback = input("Feedback to steer next AI pass: ").strip()
                    if not feedback:
                        print("Feedback is required for regenerate ('r').")
                        continue
                    record_decision(
                        db_holder, job_id, raw_prompt, existing_notes, "r", feedback,
                        category=category, image_url=image_url,
                        existing_human_feedback=existing_human_fb,
                    )
                    break
                if choice == "x":
                    reason = input("Optional rejection reason (appended to human_feedback): ")
                    record_decision(
                        db_holder, job_id, raw_prompt, existing_notes, "x", reason,
                        category=category, image_url=image_url,
                        existing_human_feedback=existing_human_fb,
                    )
                    break
                print("Invalid option. Enter a, r, x, s, or q.")
    finally:
        try:
            db_holder["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
