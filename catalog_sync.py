import os
import re
import json
import asyncio
import libsql_client
from PIL import Image
from playwright.async_api import async_playwright

def get_db_client():
    raw_url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    auth_token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if not raw_url or not auth_token:
        return None
    url = raw_url.replace("libsql://", "https://")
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
    method = parts[-1] if len(parts) >= 4 and parts[-1] in ("dtf", "dtg", "emb", "embroidery", "puff", "sublimation") else "dtf"
    if method == "emb":
        method = "embroidery"
    side = parts[-2] if len(parts) >= 3 and parts[-2] in ("front", "back", "both", "left_leg", "left_pocket", "right_pocket", "left_sleeve", "sleeve") else "front"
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

def is_valid_blank_png(path: str) -> bool:
    try:
        img = Image.open(path)
        return img.width >= 150 and img.height >= 150
    except Exception:
        return False

def register_existing_templates_in_db(db, specs: dict):
    os.makedirs("templates", exist_ok=True)
    files = sorted(f for f in os.listdir("templates") if f.lower().endswith(".png"))
    if db is None:
        print(f"Found {len(files)} template PNG(s); Turso env vars not set in Stage 0.")
        return
    try:
        with db:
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
    except Exception as e:
        print(f"Turso template_catalog sync skipped ({type(e).__name__}: {e}).")

async def find_login_context(page):
    """Checks the main page and all frames for a visible login input."""
    selector = (
        'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'
    )
    for frame in [page.main_frame] + [f for f in page.frames if f != page.main_frame]:
        try:
            inputs = frame.locator(selector)
            count = await inputs.count()
            visible_info = []
            for i in range(min(count, 10)):
                el = inputs.nth(i)
                if await el.is_visible():
                    t = await el.get_attribute("type") or ""
                    n = await el.get_attribute("name") or ""
                    p = await el.get_attribute("placeholder") or ""
                    visible_info.append(f"[type={t}, name={n}, placeholder={p}]")
            if visible_info:
                print(f"Frame ({frame.url}) visible inputs: {', '.join(visible_info)}")
                return frame
        except Exception:
            continue
    return None

async def perform_login(page, email: str, password: str) -> bool:
    ctx = await find_login_context(page)
    if ctx is None:
        print("No visible input fields found on login page.")
        return False

    user_loc = ctx.locator(
        'input[type="email"], input[name*="email" i], input[name*="user" i], '
        'input[placeholder*="email" i], input[placeholder*="user" i], '
        'input:not([type="password"]):not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'
    ).first
    await user_loc.wait_for(state="visible", timeout=15000)
    await user_loc.fill(email)

    pass_loc = ctx.locator('input[type="password"]').first
    if await pass_loc.count() > 0 and await pass_loc.is_visible():
        await pass_loc.fill(password)

    submit_loc = ctx.locator(
        'button[type="submit"], input[type="submit"], '
        'button:has-text("Login"), button:has-text("Sign In"), button:has-text("Log In")'
    ).first
    if await submit_loc.count() > 0:
        await submit_loc.click()
    else:
        await user_loc.press("Enter")

    await page.wait_for_timeout(4000)
    print(f"Post-login URL: {page.url}")
    return True

async def capture_fpd_views(page, product_code: str = "qikink", colour_slug: str = "default", method_slug: str = "dtf") -> int:
    saved = 0
    stage = page.locator(".fpd-product-stage, canvas.upper-canvas, canvas").first
    try:
        await stage.wait_for(state="visible", timeout=15000)
    except Exception:
        print("No visible canvas/stage found on current Qikink page.")
        return 0

    view_items = page.locator(".fpd-views-list .fpd-view-item, [class*='view'] button, [class*='view'] div").filter(
        has_text=re.compile(r"^(Front|Back|Left Pocket|Right Pocket|Left Sleeve)$", re.I)
    )
    view_count = await view_items.count()

    if view_count == 0:
        dest = os.path.join("templates", f"{product_code}_{colour_slug}_front_{method_slug}.png")
        if not os.path.exists(dest):
            await stage.screenshot(path=dest)
            if is_valid_blank_png(dest):
                saved += 1
            elif os.path.exists(dest):
                os.remove(dest)
        return saved

    for idx in range(view_count):
        try:
            item = view_items.nth(idx)
            label_text = (await item.inner_text()).strip()
            side_slug = slugify(label_text) or f"view_{idx}"
            await item.click()
            await page.wait_for_timeout(800)

            dest = os.path.join("templates", f"{product_code}_{colour_slug}_{side_slug}_{method_slug}.png")
            if not os.path.exists(dest):
                await stage.screenshot(path=dest)
                if is_valid_blank_png(dest):
                    saved += 1
                elif os.path.exists(dest):
                    os.remove(dest)
        except Exception:
            continue

    return saved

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
        step_name = "init"
        try:
            async with async_playwright() as p:
                step_name = "launch_browser"
                browser = await p.chromium.launch(
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled"]
                )
                context = await browser.new_context(
                    viewport={"width": 1594, "height": 1028},
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                )
                page = await context.new_page()

                step_name = "open_login"
                await page.goto("https://dashboard.qikink.com/login", wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(4000)
                print(f"Login page URL: {page.url} | Title: {await page.title()}")

                step_name = "fill_login"
                logged_in = await perform_login(page, email, password)
                if not logged_in:
                    raise RuntimeError("Login inputs not accessible")

                step_name = "open_products_add"
                await page.goto("https://dashboard.qikink.com/products/add", wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(3000)
                print(f"Catalog page URL: {page.url}")

                step_name = "capture_views"
                title_el = page.locator("text=/\\b[A-Z]{2}\\d{2}\\b/").first
                title_txt = (await title_el.inner_text()) if await title_el.count() > 0 else ""
                code_match = re.search(r"\b([A-Z]{2}\d{2})\b", title_txt)
                p_code = code_match.group(1).lower() if code_match else "blank"
                saved_count += await capture_fpd_views(page, product_code=p_code)

                print(f"Captured {saved_count} blank product view PNG(s) into templates/.")
                await browser.close()
        except Exception as e:
            print(f"FPD template capture skipped at [{step_name}] ({type(e).__name__}: {e}): keeping existing templates/.")

    db = get_db_client()
    register_existing_templates_in_db(db, specs)

if __name__ == "__main__":
    asyncio.run(sync_qikink_catalog())
