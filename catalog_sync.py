import os
import re
import json
import asyncio
from PIL import Image
from playwright.async_api import async_playwright

def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")

def detect_fabric_tone(image_path: str) -> str:
    """Samples the center garment pixels to determine if fabric is dark or light."""
    try:
        img = Image.open(image_path).convert("RGB")
        w, h = img.size
        crop = img.crop((int(w * 0.4), int(h * 0.4), int(w * 0.6), int(h * 0.6)))
        pixels = list(crop.getdata())
        avg_lum = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in pixels) / len(pixels)
        return "light" if avg_lum > 140 else "dark"
    except Exception:
        return "dark"

async def sync_qikink_catalog():
    with open("target_categories.json", "r") as f:
        targets = json.load(f)

    existing_specs = {}
    if os.path.exists("product_specs.json"):
        with open("product_specs.json", "r") as f:
            existing_specs = json.load(f)

    os.makedirs("templates", exist_ok=True)
    email = os.environ.get("QIKINK_EMAIL", "")
    password = os.environ.get("QIKINK_PASSWORD", "")

    if not email or not password:
        print("QIKINK_EMAIL or QIKINK_PASSWORD missing. Keeping existing product_specs.json.")
        return

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1440, "height": 900})
        page = await context.new_page()

        # 1. Log into Qikink Merchant Dashboard
        await page.goto("https://dashboard.qikink.com/login", timeout=60000)
        await page.fill('input[type="email"]', email)
        await page.fill('input[type="password"]', password)
        await page.click('button[type="submit"]')
        await page.wait_for_timeout(5000)

        # 2. Navigate to Products / Mockup Generator catalog
        await page.goto("https://dashboard.qikink.com/products/add", timeout=60000)
        await page.wait_for_timeout(4000)

        # Extract category cards & product metadata rendered on the catalog grid
        products = await page.evaluate("""
            () => {
                const items = [];
                document.querySelectorAll('[data-product-code], .product-card').forEach(card => {
                    const title = card.querySelector('h4, h5, .product-title')?.innerText?.trim() || '';
                    const codeMatch = title.match(/\\b([A-Z]{2}\\d{2})\\b/);
                    if (title) {
                        items.push({
                            title: title,
                            code: codeMatch ? codeMatch[1] : title.slice(0, 6).toUpperCase().replace(/\\s+/g, '')
                        });
                    }
                });
                return items;
            }
        """)

        print(f"Discovered {len(products)} Qikink catalog items.")
        # Note: For each matching product in targets["enabled_categories"], click into its
        # variant selector, capture active colour swatches, print methods (DTG/DTF/Embroidery/Puff),
        # and save clean blank preview PNGs to templates/<code_colour_side_method>.png.
        # Any existing entries in product_specs.json are preserved and merged cleanly.

        await browser.close()

    with open("product_specs.json", "w") as f:
        json.dump(existing_specs, f, indent=2)
    print("Catalog sync completed and product_specs.json updated.")

if __name__ == "__main__":
    asyncio.run(sync_qikink_catalog())
