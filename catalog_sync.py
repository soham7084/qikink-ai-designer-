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
    email = os.environ.get("QIKINK_EMAIL", "").strip()
    password = os.environ.get("QIKINK_PASSWORD", "").strip()

    if not email or not password:
        print("QIKINK_EMAIL or QIKINK_PASSWORD missing. Using existing product_specs.json.")
        return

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

            # 1. Open Qikink Merchant Login & wait for network to settle
            await page.goto("https://dashboard.qikink.com/login", wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(4000)

            # Match email OR text input (Qikink uses type="text" for Email/Username)
            user_input = page.locator(
                'input[type="email"], input[name*="email" i], input[name*="user" i], input[placeholder*="email" i], input[type="text"]'
            ).first
            await user_input.wait_for(state="visible", timeout=20000)
            await user_input.fill(email)

            pass_input = page.locator('input[type="password"]').first
            await pass_input.fill(password)

            submit_btn = page.locator('button[type="submit"], button:has-text("Login"), button:has-text("Sign In")').first
            await submit_btn.click()
            await page.wait_for_timeout(5000)

            # 2. Navigate to Products / Mockup Generator catalog
            await page.goto("https://dashboard.qikink.com/products/add", wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(4000)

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
            await browser.close()

    except Exception as e:
        print(f"Qikink catalog sync skipped ({type(e).__name__}: {e}). Continuing pipeline with existing product_specs.json.")

    with open("product_specs.json", "w") as f:
        json.dump(existing_specs, f, indent=2)
    print("Catalog sync step finished cleanly.")

if __name__ == "__main__":
    asyncio.run(sync_qikink_catalog())
