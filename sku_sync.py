import os
import re
import asyncio
import pandas as pd
import libsql_client
from PIL import Image
from playwright.async_api import async_playwright


def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)


def extract_code(category_name: str, sku: str = "") -> str:
    match = re.search(r"\b([A-Z]{2,4}\d{1,3})\b", str(category_name or "").upper())
    if match:
        return match.group(1)
    prefix = str(sku or "").split("-")[0].strip().upper()
    return prefix if prefix else "UNKNOWN"


def detect_tone(image_path: str, colour_name: str) -> str:
    if image_path and os.path.exists(image_path):
        try:
            img = Image.open(image_path).convert("RGB")
            w, h = img.size
            crop = img.crop((int(w * 0.4), int(h * 0.4), int(w * 0.6), int(h * 0.6)))
            pixels = list(crop.getdata())
            lum = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in pixels) / len(pixels)
            return "light" if lum > 140 else "dark"
        except Exception:
            pass
    c = str(colour_name or "").lower()
    if any(k in c for k in ("white", "beige", "cream", "yellow", "light", "pastel", "off white", "off-white")):
        return "light"
    return "dark"


def find_matching_template(sku: str, code: str, colour: str) -> str:
    if not os.path.isdir("templates"):
        return ""
    sku_clean = str(sku or "").lower().strip()
    col_clean = re.sub(r"[^a-z0-9]+", "_", str(colour or "").lower()).strip("_")
    code_clean = str(code or "").lower().strip()

    for root, _, files in os.walk("templates"):
        for f in sorted(files):
            if not f.lower().endswith(".png"):
                continue
            rel = os.path.join(root, f).replace("\\", "/")
            stem = os.path.splitext(f)[0].lower()
            if sku_clean and stem == sku_clean:
                return rel
            if code_clean and code_clean in rel.lower() and col_clean and col_clean in rel.lower():
                return rel
    return ""


async def download_latest_sku_csv(dest_csv: str = "data/qikink_skus.csv") -> str | None:
    email = os.environ.get("QIKINK_EMAIL", "").strip()
    password = os.environ.get("QIKINK_PASSWORD", "").strip()
    if not email or not password:
        print("QIKINK_EMAIL or QIKINK_PASSWORD not set; falling back to existing data/ file.")
        return None

    os.makedirs(os.path.dirname(dest_csv), exist_ok=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = await browser.new_context(
            accept_downloads=True,
            viewport={"width": 1440, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        page = await context.new_page()

        await page.goto("https://dashboard.qikink.com/login", wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)

        user_input = page.locator(
            'input[type="email"], input[name*="email" i], input[name*="user" i], input[type="text"]'
        ).first
        await user_input.wait_for(state="visible", timeout=20000)
        await user_input.fill(email)

        pass_input = page.locator('input[type="password"]').first
        await pass_input.fill(password)

        submit_btn = page.locator('button[type="submit"], button:has-text("Login"), button:has-text("Sign In")').first
        await submit_btn.click()
        await page.wait_for_timeout(4000)

        await page.goto("https://dashboard.qikink.com/products/show_sku", wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)

        export_btn = page.locator(
            'button:has-text("Export"), a:has-text("Export"), input[type="button"][value*="Export" i], input[type="submit"][value*="Export" i]'
        ).first
        await export_btn.wait_for(state="visible", timeout=20000)

        async with page.expect_download(timeout=30000) as download_info:
            await export_btn.click()

        download = await download_info.value
        suggested = (download.suggested_filename or "").lower()
        target_path = "data/qikink_skus.xlsx" if suggested.endswith((".xlsx", ".xls")) else dest_csv
        await download.save_as(target_path)
        await browser.close()

        print(f"Downloaded latest SKU export from Qikink to {target_path}.")
        return target_path


def load_sku_dataframe() -> pd.DataFrame | None:
    downloaded = None
    try:
        downloaded = asyncio.run(download_latest_sku_csv("data/qikink_skus.csv"))
    except Exception as e:
        print(f"Automated Qikink export download failed ({type(e).__name__}: {e}).")

    candidates = [p for p in (downloaded, "data/qikink_skus.csv", "data/qikink_skus.xlsx") if p and os.path.exists(p)]
    for path in candidates:
        try:
            if path.lower().endswith((".xlsx", ".xls")):
                return pd.read_excel(path)
            return pd.read_csv(path)
        except Exception as e:
            print(f"Could not read {path}: {e}")
    return None


def sync_sku_table():
    df = load_sku_dataframe()
    if df is None or df.empty:
        print("No SKU data available from Qikink Export or local data/ folder.")
        return

    with get_db_client() as db:
        synced_count = 0
        for _, row in df.iterrows():
            sku = str(row.get("SKU", "")).strip()
            if not sku or sku.lower() == "nan":
                continue

            gender = str(row.get("Gender Name", "")).strip()
            category_name = str(row.get("Category Name", "")).strip()
            colour_name = str(row.get("Color Name", "")).strip()
            product_desc = str(row.get("Product Description", "")).strip()
            base_price = float(row.get("Base Price", 0) or 0)
            dimensions = str(row.get("Product Dimensions", "")).strip()
            weight = str(row.get("Shipping Weight", "")).strip()
            tax_rate = float(row.get("Tax Rate %", 5) or 5)

            code = extract_code(category_name, sku)
            tpl_path = find_matching_template(sku, code, colour_name)
            tone = detect_tone(tpl_path, colour_name)

            db.execute(
                """
                INSERT INTO sku_catalog (
                    sku, gender, category_name, product_code, colour_name,
                    fabric_tone, product_description, base_price, product_dimensions,
                    shipping_weight, tax_rate, template_png_path, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(sku) DO UPDATE SET
                    gender = excluded.gender,
                    category_name = excluded.category_name,
                    product_code = excluded.product_code,
                    colour_name = excluded.colour_name,
                    fabric_tone = excluded.fabric_tone,
                    product_description = excluded.product_description,
                    base_price = excluded.base_price,
                    product_dimensions = excluded.product_dimensions,
                    shipping_weight = excluded.shipping_weight,
                    tax_rate = excluded.tax_rate,
                    template_png_path = excluded.template_png_path,
                    updated_at = CURRENT_TIMESTAMP
                """,
                [
                    sku, gender, category_name, code, colour_name,
                    tone, product_desc, base_price, dimensions,
                    weight, tax_rate, tpl_path
                ]
            )
            synced_count += 1

    print(f"Synced {synced_count} SKU rows into Turso SQL sku_catalog.")


if __name__ == "__main__":
    sync_sku_table()
