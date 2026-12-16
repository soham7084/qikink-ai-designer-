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

def generate_raw_image(prompt: str, method: str) -> Image.Image:
    """
    Uses Hugging Face Inference API with an active model to avoid 410 Gone errors.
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
    rows = db.execute(
        """
        SELECT colour_name, fabric_tone, print_width_in, print_height_in, local_png_path
        FROM template_catalog
        WHERE category = ? AND stock_status = 'ACTIVE'
        """,
        [category]
    ).rows
    if rows:
        return [
            {
                "colour": r[0],
                "tone": r[1],
                "canvas_px": [int(r[2] * 300), int(r[3] * 300)],
                "template_path": r[4],
                "box_coords": specs.get(category, {}).get("box_coords", [800, 800, 600, 600])
            }
            for r in rows
        ]
    return []

def run_part3_studio():
    specs = {}
    if os.path.exists("product_specs.json"):
        with open("product_specs.json", "r") as f:
            specs = json.load(f)

    db_url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    db = libsql_client.create_client_sync(url=db_url, auth_token=os.environ["TURSO_AUTH_TOKEN"])

    jobs_res = db.execute(
        "SELECT job_id, category, prompt FROM design_jobs WHERE status = 'READY_FOR_GPU'"
    )
    if not jobs_res.rows:
        print("No READY_FOR_GPU jobs waiting in Turso SQL.")
        return

    gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    for job_id, category, current_prompt in jobs_res.rows:
        cat_templates = get_templates_for_category(db, category, specs)
        method = "embroidery" if "embroidery" in category or "embroidery" in current_prompt.lower() else "dtf"
        canvas_px = cat_templates[0]["canvas_px"] if cat_templates else specs.get(category, {}).get("canvas_px", [3000, 3600])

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

        # Composite onto any available template PNGs in templates/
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
        print(f"Completed {job_id} -> Print uploaded to Cloudinary; {len(mockup_urls)} mockup(s) created.")

    db.close()

if __name__ == "__main__":
    run_part3_studio()
