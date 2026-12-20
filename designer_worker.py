import io
import json
import os
import random
import tempfile
import time
import urllib.parse
import requests
import cloudinary
import cloudinary.uploader
import libsql_client
from PIL import Image
from rembg import remove
from google import genai
from google.genai import errors, types
from huggingface_hub import InferenceClient

cloudinary.config(
    cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"],
    api_key=os.environ["CLOUDINARY_API_KEY"],
    api_secret=os.environ["CLOUDINARY_API_SECRET"],
    secure=True,
)

REVIEW_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
]

HF_PROVIDERS = [
    os.environ.get("HF_PROVIDER", "fal-ai"),
    "replicate",
    "auto",
]

COMFYUI_URL = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
COMFYUI_WORKFLOW_PATH = os.environ.get("COMFYUI_WORKFLOW_PATH", "flux_schnell_gguf_api.json")
COMFYUI_PROMPT_NODE_ID = os.environ.get("COMFYUI_PROMPT_NODE_ID", "77")
COMFYUI_KSAMPLER_NODE_ID = os.environ.get("COMFYUI_KSAMPLER_NODE_ID", "76")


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


def is_payment_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "402" in text or "payment required" in text or "pre-paid credits" in text


def wait_for_comfyui_idle(base_url: str = COMFYUI_URL, poll_sec: float = 3.0, timeout_sec: int = 600):
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        resp = requests.get(f"{base_url}/queue", timeout=20)
        resp.raise_for_status()
        q = resp.json()
        if not q.get("queue_running") and not q.get("queue_pending"):
            return
        time.sleep(poll_sec)
    raise TimeoutError("ComfyUI queue stayed busy past timeout")


def _extract_output_images(outputs: dict) -> list[dict]:
    for node_out in outputs.values():
        if not isinstance(node_out, dict):
            continue
        images = node_out.get("images")
        if isinstance(images, list) and images:
            return images
    return []


def generate_via_comfyui(prompt: str, timeout_sec: int = 300) -> Image.Image:
    with open(COMFYUI_WORKFLOW_PATH, "r", encoding="utf-8") as f:
        workflow = json.load(f)

    if COMFYUI_PROMPT_NODE_ID in workflow and "inputs" in workflow[COMFYUI_PROMPT_NODE_ID]:
        workflow[COMFYUI_PROMPT_NODE_ID]["inputs"]["text"] = prompt

    if COMFYUI_KSAMPLER_NODE_ID in workflow and "inputs" in workflow[COMFYUI_KSAMPLER_NODE_ID]:
        if "seed" in workflow[COMFYUI_KSAMPLER_NODE_ID]["inputs"]:
            workflow[COMFYUI_KSAMPLER_NODE_ID]["inputs"]["seed"] = random.randint(1, 2**31 - 1)

    wait_for_comfyui_idle(COMFYUI_URL)

    submit = requests.post(f"{COMFYUI_URL}/prompt", json={"prompt": workflow}, timeout=30)
    submit.raise_for_status()
    prompt_id = submit.json()["prompt_id"]

    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        hist_resp = requests.get(f"{COMFYUI_URL}/history/{prompt_id}", timeout=30)
        hist_resp.raise_for_status()
        history = hist_resp.json()
        entry = history.get(prompt_id)
        if entry:
            status = entry.get("status", {})
            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI error on {prompt_id}: {status.get('messages')}")
            outputs = entry.get("outputs", {})
            images = _extract_output_images(outputs)
            if images:
                info = images[0]
                qs = urllib.parse.urlencode({
                    "filename": info["filename"],
                    "subfolder": info.get("subfolder", ""),
                    "type": info.get("type", "output"),
                })
                img_resp = requests.get(f"{COMFYUI_URL}/view?{qs}", timeout=60)
                img_resp.raise_for_status()
                return Image.open(io.BytesIO(img_resp.content)).convert("RGB")
            raise RuntimeError(f"ComfyUI job {prompt_id} returned no images: {outputs}")
        time.sleep(3)

    raise TimeoutError(f"ComfyUI job {prompt_id} timed out after {timeout_sec}s")


def generate_raw_image(prompt: str, method: str) -> Image.Image:
    if method == "embroidery":
        prefix = (
            "flat embroidered badge emblem, thick solid stitches, max 4 solid colors, "
            "isolated on pure white background, "
        )
    else:
        prefix = (
            "clean 2d vector graphic design, sharp solid edges, no smoke or blur, "
            "isolated on pure white background, "
        )

    full_prompt = prefix + prompt
    backend = os.environ.get("IMAGE_BACKEND", "hf_router").strip().lower()
    if backend == "comfyui_local":
        return generate_via_comfyui(full_prompt)

    model_id = os.environ.get("HF_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell")
    last_err = None
    seen_providers = set()

    for provider in HF_PROVIDERS:
        if not provider or provider in seen_providers:
            continue
        seen_providers.add(provider)
        try:
            client = InferenceClient(
                provider=provider,
                api_key=os.environ["HF_TOKEN"],
                timeout=120,
            )
            img = client.text_to_image(full_prompt, model=model_id)
            if isinstance(img, Image.Image):
                return img
            return Image.open(io.BytesIO(img))
        except Exception as e:
            last_err = e
            print(f"[HF:{provider}] failed for {model_id}: {e}")

    raise last_err


def review_with_retry(gemini, contents: list, config: types.GenerateContentConfig):
    last_err = None
    for model_name in REVIEW_MODELS:
        for attempt in range(1, 4):
            try:
                return gemini.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
            except errors.APIError as e:
                last_err = e
                if e.code in (429, 500, 503, 504):
                    time.sleep(min(20, 2 ** attempt))
                    continue
                raise
    raise last_err


def get_templates_for_category(db_holder: dict, category: str, specs: dict) -> list:
    code_u = str(category or "").upper().strip()
    rows = exec_with_reconnect(
        db_holder,
        """
        SELECT product_code, category_name, available_colours, fabric_tones,
               print_width_in, print_height_in, template_png_paths
        FROM template_catalog
        WHERE UPPER(product_code) = ?
        """,
        [code_u],
    ).rows

    cache_dir = os.path.join(tempfile.gettempdir(), "tpl_cache", code_u)
    os.makedirs(cache_dir, exist_ok=True)

    results = []
    for _, _, colours_json, tones_json, w_in, h_in, tpl_json in rows:
        try:
            tpl_list = json.loads(tpl_json) if tpl_json else []
        except Exception:
            tpl_list = []

        try:
            colours = json.loads(colours_json) if colours_json else []
        except Exception:
            colours = []

        try:
            tones = json.loads(tones_json) if tones_json else []
        except Exception:
            tones = []

        canvas_px = [
            max(300, int(float(w_in or 10.0) * 300)),
            max(300, int(float(h_in or 12.0) * 300)),
        ]

        for idx, tpath in enumerate(tpl_list):
            tpath_str = str(tpath or "").strip()
            if not tpath_str:
                continue

            local_path = tpath_str
            if tpath_str.startswith(("http://", "https://")):
                fname = os.path.basename(tpath_str.split("?")[0]) or f"{code_u.lower()}_{idx}.png"
                if not fname.lower().endswith(".png"):
                    fname = f"{fname}.png"
                local_path = os.path.join(cache_dir, fname)
                if not os.path.exists(local_path):
                    try:
                        r_img = requests.get(tpath_str, timeout=30)
                        r_img.raise_for_status()
                        with open(local_path, "wb") as f_out:
                            f_out.write(r_img.content)
                    except Exception as e:
                        print(f"[{code_u}] Failed downloading template {tpath_str}: {e}")
                        continue

            if not os.path.exists(local_path):
                continue

            label = colours[idx] if idx < len(colours) else os.path.splitext(os.path.basename(local_path))[0]
            tone = tones[idx] if idx < len(tones) else "dark"
            results.append({
                "colour": label,
                "tone": tone,
                "canvas_px": canvas_px,
                "template_path": local_path,
                "box_coords": specs.get(code_u, {}).get("box_coords", [800, 800, 600, 600]),
            })

    return results


def claim_next_job(db_holder: dict):
    """Claims exactly one READY_FOR_GPU job and marks it IN_PROGRESS."""
    rows = exec_with_reconnect(
        db_holder,
        """
        SELECT job_id, category, prompt
        FROM design_jobs
        WHERE status = 'READY_FOR_GPU'
        ORDER BY rowid ASC
        LIMIT 1
        """,
    ).rows
    if not rows:
        return None

    job_id, category, prompt = rows[0]
    exec_with_reconnect(
        db_holder,
        """
        UPDATE design_jobs
        SET status = 'IN_PROGRESS'
        WHERE job_id = ? AND status = 'READY_FOR_GPU'
        """,
        [job_id],
    )
    check = exec_with_reconnect(
        db_holder,
        "SELECT status FROM design_jobs WHERE job_id = ?",
        [job_id],
    ).rows
    if not check or check[0][0] != "IN_PROGRESS":
        return None
    return job_id, category, prompt


def recover_stale_jobs(db_holder: dict, stale_minutes: int = 30) -> None:
    if stale_minutes <= 0:
        return
    try:
        exec_with_reconnect(
            db_holder,
            """
            UPDATE design_jobs
            SET status = 'READY_FOR_GPU'
            WHERE status = 'IN_PROGRESS'
              AND updated_at IS NOT NULL
              AND datetime(updated_at) <= datetime('now', ?)
            """,
            [f"-{stale_minutes} minutes"],
        )
    except Exception as e:
        print(f"[worker] Skipping stale job recovery ({e})")


def run_part3_studio():
    specs = {}
    if os.path.exists("product_specs.json"):
        with open("product_specs.json", "r") as f:
            specs = json.load(f)

    max_jobs = int(os.environ.get("MAX_JOBS_PER_RUN", "0"))
    pause_sec = float(os.environ.get("JOB_PAUSE_SEC", "1.0"))
    stale_minutes = int(os.environ.get("STALE_JOB_MINUTES", "30"))

    db_holder = {"client": get_db_client()}
    try:
        gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        processed = 0
        recover_stale_jobs(db_holder, stale_minutes=stale_minutes)

        while True:
            if max_jobs > 0 and processed >= max_jobs:
                print(f"Reached MAX_JOBS_PER_RUN={max_jobs}; stopping queue.")
                break

            claimed = claim_next_job(db_holder)
            if not claimed:
                print("No more READY_FOR_GPU jobs waiting in Turso SQL.")
                break

            job_id, category, current_prompt = claimed
            print(f"\n--- Claimed single job: {job_id} [{category}] ---")

            cat_templates = get_templates_for_category(db_holder, category, specs)
            method = (
                "embroidery"
                if "embroidery" in str(category).lower() or "embroidery" in str(current_prompt).lower()
                else "dtf"
            )
            canvas_px = (
                cat_templates[0]["canvas_px"]
                if cat_templates
                else specs.get(str(category).upper(), {}).get("canvas_px", [3000, 3600])
            )

            best_image = None
            best_score = 0
            critique_notes = ""
            attempts = 0
            hit_402 = False

            while best_score < 9 and attempts < 3:
                attempts += 1
                print(f"[{job_id} | {category} | {method}] Attempt {attempts}/3 generating...")
                try:
                    raw_img = generate_raw_image(current_prompt, method)
                except Exception as e:
                    print(f"Generation error on attempt {attempts}: {e}")
                    if is_payment_error(e):
                        hit_402 = True
                        break
                    continue

                img_bytes = io.BytesIO()
                raw_img.save(img_bytes, format="PNG")

                eval_prompt = f"""
                You are the Art Director verifying a {category} graphic ({method}) for print production.
                Score 1 to 10. Award 9 or 10 ONLY if:
                1. Edges are crisp and solid (no blurry glow, soft mist, or faint noise).
                2. Shapes/lines are clear and clean on a plain white background.
                3. Any text is readable and spelled correctly.
                If score < 9, provide a revised prompt fixing the issues.
                """

                review = review_with_retry(
                    gemini,
                    [
                        types.Part.from_bytes(data=img_bytes.getvalue(), mime_type="image/png"),
                        eval_prompt,
                    ],
                    types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema={
                            "type": "OBJECT",
                            "properties": {
                                "score": {"type": "INTEGER"},
                                "notes": {"type": "STRING"},
                                "improved_prompt": {"type": "STRING"},
                            },
                            "required": ["score", "notes", "improved_prompt"],
                        },
                    ),
                )
                verdict = json.loads(review.text)
                score = verdict["score"]
                critique_notes = verdict["notes"]
                print(f"Art Director Verification Score: {score}/10 — {critique_notes}")

                if score >= best_score:
                    best_score = score
                    best_image = raw_img

                if score < 9:
                    current_prompt = verdict["improved_prompt"]

            if hit_402:
                exec_with_reconnect(
                    db_holder,
                    """
                    UPDATE design_jobs
                    SET status = 'READY_FOR_GPU', critique_notes = ?
                    WHERE job_id = ?
                    """,
                    ["Paused due to 402 Payment Required from image provider", job_id],
                )
                print("Stopping sequential queue immediately due to 402 Payment Required.")
                break

            if best_image is None:
                exec_with_reconnect(
                    db_holder,
                    """
                    UPDATE design_jobs
                    SET status = 'READY_FOR_GPU', attempt_count = ?, critique_notes = ?
                    WHERE job_id = ?
                    """,
                    [attempts, "Image API error across all attempts", job_id],
                )
                print(f"Released {job_id} back to READY_FOR_GPU after API errors.")
                continue

            cutout = remove(best_image.convert("RGBA"))
            bbox = cutout.getbbox()
            if bbox:
                cutout = cutout.crop(bbox)

            px = cutout.load()
            for y in range(cutout.height):
                for x in range(cutout.width):
                    r, g, b, a = px[x, y]
                    px[x, y] = (r, g, b, 255 if a > 180 else 0)

            max_w, max_h = canvas_px
            cutout.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)

            png_buf = io.BytesIO()
            cutout.save(png_buf, format="PNG", dpi=(300, 300))
            png_buf.seek(0)

            print_upload = cloudinary.uploader.upload(
                png_buf, public_id=f"qikink/prints/{job_id}", resource_type="image", format="png"
            )
            print_url = print_upload["secure_url"]

            mockup_urls = {}
            for item in cat_templates:
                tpath = item["template_path"]
                colour_name = item["colour"]
                if tpath and os.path.exists(tpath):
                    base = Image.open(tpath).convert("RGBA")
                    art = cutout.copy()
                    bx, by, bw, bh = item["box_coords"]
                    art.thumbnail((bw, bh), Image.Resampling.LANCZOS)
                    paste_x = bx + (bw - art.width) // 2
                    base.paste(art, (paste_x, by), art)

                    mock_buf = io.BytesIO()
                    base.convert("RGB").save(mock_buf, format="JPEG", quality=90)
                    mock_buf.seek(0)
                    mock_upload = cloudinary.uploader.upload(
                        mock_buf,
                        public_id=f"qikink/mockups/{job_id}_{colour_name}",
                        resource_type="image",
                        format="jpg",
                    )
                    mockup_urls[colour_name] = mock_upload["secure_url"]

            result_payload = json.dumps({
                "print_file": print_url,
                "mockups": mockup_urls,
            })

            # Update DB and confirm completion BEFORE looping to the next job
            exec_with_reconnect(
                db_holder,
                """
                UPDATE design_jobs
                SET prompt = ?, image_url = ?, art_director_score = ?,
                    critique_notes = ?, attempt_count = ?, status = 'AWAITING_HUMAN'
                WHERE job_id = ?
                """,
                [current_prompt, result_payload, best_score, critique_notes, attempts, job_id],
            )
            processed += 1
            print(f"Completed & updated {job_id} -> AWAITING_HUMAN ({len(mockup_urls)} mockup(s)).")

            if pause_sec > 0:
                time.sleep(pause_sec)
    finally:
        try:
            db_holder["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    run_part3_studio()
