import os
import re
import glob
import pandas as pd
import libsql_client
from PIL import Image

EXPORT_DIR = "sku_exports"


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


def file_sort_key(path: str):
    """Sorts by YYYY-MM-DD (or YYYYMMDD) in filename first, then modification time."""
    base = os.path.basename(path)
    m = re.search(r"(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)", base)
    date_part = f"{m.group(1)}{m.group(2)}{m.group(3)}" if m else "00000000"
    return (date_part, os.path.getmtime(path), base)


def read_table_file(path: str) -> pd.DataFrame:
    if path.lower().endswith((".xlsx", ".xls")):
        return pd.read_excel(path)
    return pd.read_csv(path)


def get_sorted_export_files(folder: str = EXPORT_DIR) -> list[str]:
    os.makedirs(folder, exist_ok=True)
    files = []
    for ext in ("*.csv", "*.xlsx", "*.xls"):
        files.extend(glob.glob(os.path.join(folder, ext)))
    return sorted(files, key=file_sort_key)


def count_row_changes(new_df: pd.DataFrame, prev_df: pd.DataFrame | None) -> tuple[int, int]:
    """Returns (added_or_updated_rows, removed_skus)."""
    if prev_df is None or prev_df.empty:
        return len(new_df), 0

    new_map = {}
    for _, r in new_df.iterrows():
        s = str(r.get("SKU", "")).strip()
        if s and s.lower() != "nan":
            new_map[s] = r.to_dict()

    prev_map = {}
    for _, r in prev_df.iterrows():
        s = str(r.get("SKU", "")).strip()
        if s and s.lower() != "nan":
            prev_map[s] = r.to_dict()

    changed = 0
    for s, row_dict in new_map.items():
        if s not in prev_map or prev_map[s] != row_dict:
            changed += 1

    removed = len(set(prev_map.keys()) - set(new_map.keys()))
    return changed, removed


def sync_sku_table():
    export_files = get_sorted_export_files(EXPORT_DIR)
    if not export_files:
        print(f"No CSV/Excel files found in {EXPORT_DIR}/. Upload a dated CSV like {EXPORT_DIR}/skus_2026-12-17.csv.")
        return

    latest_file = export_files[-1]
    previous_files = export_files[:-1]

    new_df = read_table_file(latest_file)
    prev_df = None
    if previous_files:
        try:
            prev_df = read_table_file(previous_files[-1])
        except Exception as e:
            print(f"Could not read previous export {previous_files[-1]}: {e}")

    changed_count, removed_count = count_row_changes(new_df, prev_df)
    print(f"Using latest export: {latest_file} (changed/new rows: {changed_count}, removed SKUs: {removed_count})")

    with get_db_client() as db:
        synced_count = 0
        for _, row in new_df.iterrows():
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

    # Delete older CSV files after successful sync
    for old_path in previous_files:
        try:
            os.remove(old_path)
            print(f"Deleted previous export file: {old_path}")
        except Exception as e:
            print(f"Failed to delete {old_path}: {e}")


if __name__ == "__main__":
    sync_sku_table()
