import os
import re
import pandas as pd
import libsql_client
from PIL import Image

def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)

def extract_code(category_name: str) -> str:
    match = re.search(r"\b([A-Z]{2}\d{2})\b", str(category_name))
    return match.group(1) if match else ""

def detect_tone(image_path: str) -> str:
    try:
        img = Image.open(image_path).convert("RGB")
        w, h = img.size
        crop = img.crop((int(w * 0.4), int(h * 0.4), int(w * 0.6), int(h * 0.6)))
        pixels = list(crop.getdata())
        lum = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in pixels) / len(pixels)
        return "light" if lum > 140 else "dark"
    except Exception:
        return "dark"

def find_matching_template(sku: str, code: str, colour: str) -> str:
    if not os.path.isdir("templates"):
        return ""
    files = os.listdir("templates")
    sku_clean = sku.lower().strip()
    col_clean = re.sub(r"[^a-z0-9]+", "_", colour.lower()).strip("_")
    code_clean = code.lower()

    # 1. Exact SKU filename match (e.g. MVnTs-Bk-S.png)
    for f in files:
        if os.path.splitext(f)[0].lower() == sku_clean:
            return f"templates/{f}"
    # 2. Product code + colour match (e.g. uv54_navy_blue.png)
    for f in files:
        fl = f.lower()
        if code_clean and code_clean in fl and col_clean and col_clean in fl:
            return f"templates/{f}"
    return ""

def sync_sku_table():
    csv_path = "data/qikink_skus.csv"
    xlsx_path = "data/qikink_skus.xlsx"

    if os.path.exists(csv_path):
        df = pd.read_csv(csv_path)
    elif os.path.exists(xlsx_path):
        df = pd.read_excel(xlsx_path)
    else:
        print("No SKU sheet found in data/. Upload qikink_skus.csv or qikink_skus.xlsx.")
        return

    with get_db_client() as db:
        for _, row in df.iterrows():
            sku = str(row.get("SKU", "")).strip()
            if not sku or sku == "nan":
                continue

            gender = str(row.get("Gender Name", "")).strip()
            category_name = str(row.get("Category Name", "")).strip()
            colour_name = str(row.get("Color Name", "")).strip()
            product_desc = str(row.get("Product Description", "")).strip()
            base_price = float(row.get("Base Price", 0) or 0)
            dimensions = str(row.get("Product Dimensions", "")).strip()
            weight = str(row.get("Shipping Weight", "")).strip()
            tax_rate = float(row.get("Tax Rate %", 5) or 5)

            code = extract_code(category_name)
            tpl_path = find_matching_template(sku, code, colour_name)
            tone = detect_tone(tpl_path) if tpl_path else ("light" if colour_name.lower() in ("white", "beige", "yellow", "light grey", "cream") else "dark")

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
    print(f"Synced {len(df)} SKU rows into Turso SQL sku_catalog.")

if __name__ == "__main__":
    sync_sku_table()
