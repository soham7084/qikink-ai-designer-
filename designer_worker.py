import os
import io
import json
import requests
import cloudinary
import cloudinary.uploader
import libsql_client
from PIL import Image
from rembg import remove
from google import genai
from google.genai import types

cloudinary.config(
    cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"],
    api_key=os.environ["CLOUDINARY_API_KEY"],
    api_secret=os.environ["CLOUDINARY_API_SECRET"],
    secure=True
)


def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)


def generate_raw_image(prompt: str, method: str) -> Image.Image:
    """
    Generates a clean graphic on a plain white background via Hugging Face Inference API.
    """
    model_id = "black-forest-labs/FLUX.1-schnell"
    api_url = f"https://router.huggingface.co/hf-inference/models/{model_id}"
    headers = {
        "Authorization": f"Bearer {os.environ['HF_TOKEN']}",
        "Accept": "image/png"
    }

    if method == "embroidery":
        prefix = "flat embroidered badge emblem, thick solid stitches, max 4 solid colors, isolated on pure white background, "
    else:
        prefix = "clean 2d vector graphic design, sharp solid edges, no smoke or blur, isolated on pure white background, "

    response = requests.post(
        api_url,
        headers=headers,
        json={"inputs": prefix + prompt},
        timeout=120
    )
    response.raise_for_status()
    return Image.open(io.BytesIO(response.content))


def get_templates_for_category(db, category: str, specs: dict) -> list:
    """
    Loads template PNGs from template_catalog and templates/<CODE>/ for the given product code.
    """
    code_u = str(category or "").upper().strip()
    rows = db.execute(
        """
        SELECT product_code, category_name, available_colours, fabric_tones,
               print_width_in, print_height_in, template_png_paths
        FROM template_catalog
        WHERE UPPER(product_code) = ?
        """,
        [code_u]
    ).rows

    results = []
    for _, _, colours_json, tones_json, w_in, h_in, tpl_json in rows:
        try:
            tpl_list = json.loads(tpl_json) if tpl_json else []
        except Exception:
            tpl_list = []

        sub_dir = os.path.join("templates", code_u)
        if code_u and os.path.isdir(sub_dir):
            for fname in sorted(os.listdir(sub_dir)):
                if fname.lower().endswith(".png"):
                    rel = f"templates/{code_u}/{fname}"
                    if rel not in tpl_list:
                        tpl_list.append(rel)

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
            max(300, int(float(h_in or 12.0) * 300))
        ]

        for idx, tpath in enumerate(tpl_list):
            if not os.path.exists(tpath):
                continue
            label = colours[idx] if idx < len(colours) else os.path.splitext(os.path.basename(tpath))[0]
            tone = tones[idx] if idx < len(tones) else "dark"
            results.append({
                "colour": label,
                "tone": tone,
                "canvas_px": canvas_px,
                "template_path": tpath,
                "box_coords": specs.get(code_u, {}).get("box_coords", [800, 800, 600, 600])
            })

    return results


def run_part3_studio():
    specs = {}
    if os.path.exists("product_specs.json"):
        with open("product_specs.json", "r") as f:
            specs = json.load(f)

    with get_db_client() as db:
        jobs_res = db.execute(
            "SELECT job_id, category, prompt FROM design_jobs WHERE status = 'READY_FOR_GPU'"
        )
        if not jobs_res.rows:
            print("No READY_FOR_GPU jobs waiting in Turso SQL.")
            return

        gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

        for job_id, category, current_prompt in jobs_res.rows:
            cat_templates = get_templates_for_category(db, category, specs)
            method = "embroidery" if "embroidery" in str(category).lower() or "embroidery" in str(current_prompt).lower() else "dtf"
            canvas_px = cat_templates[0]["canvas_px"] if cat_templates else specs.get(str(category).upper(), {}).get("canvas_px", [3000, 3600])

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

                review = gemini.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=[
                        types.Part.from_bytes(data=img_bytes.getvalue(), mime_type="image/png"),
                        eval_prompt
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema={
                            "type": "OBJECT",
                            "properties": {
                                "score": {"type": "INTEGER"},
                                "notes": {"type": "STRING"},
                                "improved_prompt": {"type": "STRING"}
                            },
                            "required": ["score", "notes", "improved_prompt"]
                        }
                    )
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

            # 300 DPI transparent print PNG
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

            # Composite onto matched template PNGs in templates/<CODE>/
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
                        format="jpg"
                    )
                    mockup_urls[colour_name] = mock_upload["secure_url"]

            result_payload = json.dumps({
                "print_file": print_url,
                "mockups": mockup_urls
            })

            db.execute(
                """
                UPDATE design_jobs
                SET prompt = ?, image_url = ?, art_director_score = ?,
                    critique_notes = ?, attempt_count = ?, status = 'AWAITING_HUMAN'
                WHERE job_id = ?
                """,
                [current_prompt, result_payload, best_score, critique_notes, attempts, job_id]
            )
            print(f"Completed {job_id} -> Print uploaded; {len(mockup_urls)} mockup(s) created.")


if __name__ == "__main__":
    run_part3_studio()
