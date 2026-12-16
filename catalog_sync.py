import os
import re
import json
import asyncio
from io import BytesIO
import requests
import libsql_client
from PIL import Image
from playwright.async_api import async_playwright

SKIP_KEYWORDS = ("mockup", "preview", "logo", "icon", "avatar", "banner", "cart", "checkout")

def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)

def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")

def detect_fabric_tone(image_path: str) -> str:
    try:
        img = Image.open(image_path).convert("RGB")
        w, h = img.size
        crop = img.crop((int(w * 0.4), int(h * 0.4), int(w * 0.6), int(h * 0.6)))
        pixels = list(crop.getdata())
        avg_lum = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in pixels) / len(pixels)
        return "light" if avg_lum > 140 else "dark"
    except Exception:
        return "dark"

def infer_metadata_from_filename(filename: str, specs: dict) -> dict:
    stem = os.path.splitext(filename)[0].lower()
    parts = stem.split("_")
    code = parts[0].upper() if parts else "UNK"
    method = parts[-1] if len(parts) >= 4 and parts[-1] in ("dtf", "dtg", "emb", "embroidery", "puff") else "dtf"
    if method == "emb":
        method = "embroidery"
    side = parts[-2] if len(parts) >= 3 and parts[-2] in ("front", "back", "both", "left_leg", "sleeve") else "front"
    colour = "_".join(parts[1:-2]) if len(parts) > 3 else (parts[1] if len(parts) > 1 else "default")

    matched_cat = "tee_front"
    w_in, h_in = 10.0, 12.0
    for cat_key, cfg in specs.items():
        if str(cfg.get("qikink_code", "")).upper() == code:
            matched_cat = cat_key
            cw, ch = cfg.get("canvas_px", [3000, 3600])
            w_in = round(cw / 300.0, 1)
            h_in = round(ch / 300.0, 1)
            break

    return {
        "product_code": code,
        "category": matched_cat,
        "colour_name": colour,
        "print_side": side,
        "print_method": method,
        "print_width_in": w_in,
        "print_height_in": h_in,
    }

def is_likely_blank_product(label: str, src: str) -> bool:
    combined = f"{label} {src}".lower()
    if any(word in combined for word in SKIP_KEYWORDS):
        return False
    return True

def save_blank_png(url: str, dest_path: str, cookies_dict: dict) -> bool:
    try:
        resp = requests.get(url, cookies=cookies_dict, timeout=25)
        resp.raise_for_status()
        img = Image.open(BytesIO(resp.content))
        if img.width < 150 or img.height < 150:
            return False
        img.save(dest_path, format="PNG")
        return True
    except Exception:
        return False

def register_existing_templates_in_db(db, specs: dict):
    os.makedirs("templates", exist_ok=True)
    files = sorted(f for f in os.listdir("templates") if f.lower().endswith(".png"))
    for fname in files:
        rel_path = f"templates/{fname}"
        meta = infer_metadata_from_filename(fname, specs)
        tone = detect_fabric_tone(rel_path)
        db.execute(
            """
            INSERT INTO template_catalog (
                product_code, category, colour_name, fabric_tone,
                print_side, print_method, print_width_in, print_height_in,
                local_png_path, stock_status, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', CURRENT_TIMESTAMP)
            ON CONFLICT(local_png_path) DO UPDATE SET
                fabric_tone = excluded.fabric_tone,
                stock_status = 'ACTIVE',
                updated_at = CURRENT_TIMESTAMP
            """,
            [
                meta["product_code"], meta["category"], meta["colour_name"], tone,
                meta["print_side"], meta["print_method"], meta["print_width_in"],
                meta["print_height_in"], rel_path
            ]
        )
    print(f"Synced {len(files)} blank template PNG(s) into template_catalog table.")

async def sync_qikink_catalog():
    specs = {}
    if os.path.exists("product_specs.json"):
        with open("product_specs.json", "r") as f:
            specs = json.load(f)

    os.makedirs("templates", exist_ok=True)
    email = os.environ.get("QIKINK_EMAIL", "").strip()
    password = os.environ.get("QIKINK_PASSWORD", "").strip()
    saved_count = 0

    if email and password:
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled"]
                )
                context = await browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                )
                page = await context.new_page()

                await page.goto("https://dashboard.qikink.com/login", wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(3000)

                user_input = page.locator(
                    'input[type="email"], input[name*="email" i], input[name*="user" i], input[type="text"]'
                ).first
                await user_input.wait_for(state="visible", timeout=15000)
                await user_input.fill(email)

                pass_input = page.locator('input[type="password"]').first
                await pass_input.fill(password)

                submit_btn = page.locator('button[type="submit"], button:has-text("Login"), button:has-text("Sign In")').first
                await submit_btn.click()
                await page.wait_for_timeout(4000)

                await page.goto("https://dashboard.qikink.com/products/add", wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(3000)

                cookies_dict = {c["name"]: c["value"] for c in await context.cookies()}
                candidates = await page.evaluate("""
                    () => {
                        const out = [];
                        document.querySelectorAll('img').forEach((img, idx) => {
                            const rect = img.getBoundingClientRect();
                            const cardText = img.closest('[class*="product"], [class*="card"], li, article')?.innerText || '';
                            const label = `${img.alt || ''} ${img.title || ''} ${cardText}`.trim();
                            const src = img.currentSrc || img.src || '';
                            if (rect.width >= 150 && rect.height >= 150 && src && !src.startsWith('data:image/svg')) {
                                out.push({ idx, label, src });
                            }
                        });
                        return out;
                    }
                """)

                for item in candidates:
                    if not is_likely_blank_product(item["label"], item["src"]):
                        continue
                    code_match = re.search(r"\b([A-Z]{2}\d{2})\b", item["label"])
                    code = code_match.group(1).lower() if code_match else f"blank{item['idx']}"
                    colour_slug = slugify(item["label"].split("\n")[0])[:24] or f"item_{item['idx']}"
                    fname = f"{code}_{colour_slug}_front_dtf.png"
                    dest = os.path.join("templates", fname)
                    if not os.path.exists(dest) and save_blank_png(item["src"], dest, cookies_dict):
                        saved_count += 1

                print(f"Saved {saved_count} new blank product PNG(s) into templates/.")
                await browser.close()
        except Exception as e:
            print(f"Blank template auto-download skipped ({type(e).__name__}): keeping existing templates/.")

    with get_db_client() as db:
        register_existing_templates_in_db(db, specs)

if __name__ == "__main__":
    asyncio.run(sync_qikink_catalog())
