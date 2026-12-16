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

# Configure Cloudinary (Free, no-card image hosting)
cloudinary.config(
    cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"],
    api_key=os.environ["CLOUDINARY_API_KEY"],
    api_secret=os.environ["CLOUDINARY_API_SECRET"],
    secure=True
)

def generate_raw_image(prompt: str, spec: dict) -> Image.Image:
    """
    STAGE 1 (FREE / NO-CARD): Uses Hugging Face Serverless Inference API.
    SCALING LATER: Swap only this function to call your custom LoRAs.
    """
    api_url = "https://router.huggingface.co/hf-inference/models/stabilityai/stable-diffusion-xl-base-1.0"
    headers = {"Authorization": f"Bearer {os.environ['HF_TOKEN']}"}

    method = spec.get("print_method", "dtf_dtg")
    if method == "embroidery":
        style_prefix = "flat embroidered patch badge emblem, thick satin stitch lines, maximum 4 solid thread colors, isolated on pure white background, "
    else:
        style_prefix = "clean 2d vector apparel graphic, bold solid colors, sharp edges, isolated on pure white background, "

    full_prompt = style_prefix + prompt

    response = requests.post(api_url, headers=headers, json={"inputs": full_prompt}, timeout=120)
    response.raise_for_status()
    return Image.open(io.BytesIO(response.content))

def run_part3_studio():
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
        if category not in specs:
            continue
        spec = specs[category]
        method = spec.get("print_method", "dtf_dtg")

        best_image = None
        best_score = 0
        critique_notes = ""
        attempts = 0

        # THE 9/10 ART DIRECTOR QUALITY LOOP (Max 3 tries per item)
        while best_score < 9 and attempts < 3:
            attempts += 1
            print(f"[{job_id} | {category} | {method}] Attempt {attempts}/3 generating...")
            try:
                raw_img = generate_raw_image(current_prompt, spec)
            except Exception as e:
                print(f"Generation error on attempt {attempts}: {e}")
                continue

            img_bytes = io.BytesIO()
            raw_img.save(img_bytes, format="PNG")

            if method == "embroidery":
                method_rules = """
                - Must be suitable for machine EMBROIDERY: thick bold shapes (3mm+ width), maximum 4 solid thread colours, no thin lines, no tiny text, and zero colour gradients.
                """
            else:
                method_rules = """
                - Must be suitable for DTF/DTG PRINTING: 100% solid sharp edges (no soft smoke, blurry glow, or semi-transparent fade) and clean separation from the plain white background.
                """

            eval_prompt = f"""
            Inspect this {category} design for Qikink production ({method}).
            Score 1 to 10 strictly. Award 9 or 10 ONLY if:
            {method_rules}
            - Any text is spelled accurately and visually balanced.
            If score < 9, write an improved prompt fixing the exact flaws.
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
            print(f"Art Director Score: {score}/10 — {critique_notes}")

            if score >= best_score:
                best_score = score
                best_image = raw_img

            if score < 9:
                current_prompt = verdict["improved_prompt"]

        if best_image is None:
            print(f"Skipping {job_id} — image API temporarily busy.")
            continue

        # PRINT-PREP: Remove background, harden alpha pixels, scale to 300 DPI
        cutout = remove(best_image.convert("RGBA"))
        bbox = cutout.getbbox()
        if bbox:
            cutout = cutout.crop(bbox)

        px = cutout.load()
        for y in range(cutout.height):
            for x in range(cutout.width):
                r, g, b, a = px[x, y]
                px[x, y] = (r, g, b, 255 if a > 180 else 0)

        max_w, max_h = spec["canvas_px"]
        cutout.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)

        png_buf = io.BytesIO()
        cutout.save(png_buf, format="PNG", dpi=(300, 300))
        png_buf.seek(0)

        # Upload 300 DPI Print/Embroidery Source File to Cloudinary
        print_upload = cloudinary.uploader.upload(
            png_buf, public_id=f"qikink/prints/{job_id}", resource_type="image", format="png"
        )
        print_url = print_upload["secure_url"]

        # MULTI-COLOUR MOCKUP COMPOSITING: Paste onto every available colour variant
        mockup_urls = {}
        variants = spec.get("variants", {})

        for colour_name, var_info in variants.items():
            template_path = var_info.get("template", "")
            if os.path.exists(template_path):
                base = Image.open(template_path).convert("RGBA")
                art = cutout.copy()
                bx, by, bw, bh = spec["box_coords"]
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

        # Store JSON bundle of print file + all colour variant mockups in Turso SQL
        result_payload = json.dumps({
            "print_file": print_url,
            "mockups": mockup_urls if mockup_urls else {"default": print_url}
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
        print(f"Completed {job_id} ({len(mockup_urls)} colour mockups) -> Score: {best_score}/10")

    db.close()

if __name__ == "__main__":
    run_part3_studio()

