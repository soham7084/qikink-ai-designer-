import os
import io
import json
import time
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


def generate_raw_image(prompt: str, method: str) -> Image.Image:
    model_id = os.environ.get("HF_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell")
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
    """
    Loads Cloudinary template URLs from template_catalog.template_png_paths for the product code
    and downloads them into a temporary cache folder for Pillow compositing.
    """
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

    cache_dir = os.path.join("/tmp/tpl_cache", code_u)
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


def run_part3_studio():
    specs = {}
    if os.path.exists("product_specs.json"):
        with open("product_specs.json", "r") as f:
            specs = json.load(f)

    db_holder = {"client": get_db_client()}
    try:
        jobs_res = exec_with_reconnect(
            db_holder,
            "SELECT job_id, category, prompt FROM design_jobs WHERE status = 'READY_FOR_GPU'",
        )
        if not jobs_res.rows:
            print("No READY_FOR_GPU jobs waiting in Turso SQL.")
            return

        gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

        for job_id, category, current_prompt in jobs_res.rows:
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

            while best_score < 9 and attempts < 3:
                attempts += 1
                print(f"[{job_id} | {category} | {method}] Attempt {attempts}/3 generating...")
                try:
                    raw_img = generate_raw_image(current_prompt, method)
                except Exception as e:
                    print(f"Generation error on attempt {attempts}: {e}")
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

            if best_image is None:
                print(f"Skipping {job_id} — image API error across all attempts.")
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
            print(f"Completed {job_id} -> Print uploaded; {len(mockup_urls)} mockup(s) created.")
    finally:
        try:
            db_holder["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    run_part3_studio()
