import argparse
import json
import os
import re
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from review_jobs import (
    _load_dotenv_if_missing,
    _parse_media,
    apply_human_feedback_to_prompt,
    exec_with_reconnect,
    get_db_client,
    record_decision,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONSOLE_HTML_PATH = os.path.join(BASE_DIR, "review_console.html")

_JOB_ID_RE = re.compile(r"^/api/jobs/([^/]+)/decision$")
_ACTION_MAP = {"approve": "a", "regenerate": "r", "reject": "x"}
_DB_LOCK = threading.Lock()
_DB_HOLDER: dict = {}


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
        key = str(status or "").upper()
        counts[key] = int(cnt or 0)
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


class ReviewHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        print(f"[review_ui] {self.address_string()} - {fmt % args}")

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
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

        if parsed.path == "/api/jobs":
            try:
                qs = parse_qs(parsed.query)
                include_all = qs.get("include_all", ["0"])[0] in ("1", "true", "yes")
                jobs = _fetch_jobs(include_all=include_all)
                counts = _fetch_status_counts()
                self._send_json(
                    HTTPStatus.OK,
                    {"jobs": jobs, "count": len(jobs), "counts": counts},
                )
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        match = _JOB_ID_RE.match(parsed.path)
        if not match:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        job_id = unquote(match.group(1)).strip()
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))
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
    parser = argparse.ArgumentParser(description="Serve Qikink AI Design Studio Human Review Console.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args()

    _load_dotenv_if_missing()
    _DB_HOLDER["client"] = get_db_client()
    server = ThreadingHTTPServer((args.host, args.port), ReviewHandler)
    url = f"http://{args.host}:{args.port}/"
    print(f"Qikink AI Design Studio Review Console running at {url}")
    print("Press Ctrl+C to stop.")

    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down review console...")
    finally:
        server.server_close()
        try:
            _DB_HOLDER["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
