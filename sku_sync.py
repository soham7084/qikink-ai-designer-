import os
import re
import glob
import pandas as pd
import libsql_client
from PIL import Image

EXPORT_DIR = "sku_exports"

FASHION_KEYWORDS = (
    # Tops & outerwear
    "t-shirt", "tshirt", "tee", "shirt", "v neck", "v-neck", "polo", "oversized",
    "acid wash", "acid-wash", "hoodie", "sweatshirt", "jacket", "sweater", "cardigan",
    "crop top", "tank", "kurta", "top",
    # Bottoms
    "pant", "pants", "trouser", "trousers", "jogger", "joggers", "jean", "jeans",
    "short", "shorts", "legging", "leggings",
    # Headwear & foot/leg wear
    "cap", "caps", "beanie", "beanies", "hat", "hats", "sock", "socks",
    # Jewellery
    "jewellery", "jewelry", "necklace", "bracelet", "earring", "ring", "pendant", "chain",
    # Bags
    "bag", "bags", "tote", "backpack", "sling", "duffle", "duffel", "pouch",
)

NON_FASHION_KEYWORDS = (
    "mug", "coaster", "mousepad", "mouse pad", "frame", "poster", "sipper",
    "bottle", "keychain", "key chain", "notebook", "diary", "sticker", "badge",
    "magnet", "phone case", "mobile cover", "cushion", "pillow",
)


def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)


def extract_code(category_name: str, sku: str = "") -> str:
    """
    1. Extracts product code from category_name (e.g., 'V Neck T-Shirt | UV34' -> 'UV34').
    2. Falls back to SKU prefix before '-' (e.g., 'BRnHs-Bk-0_12' -> 'BRNHS').
    """
    cat_str = str(category_name or "").strip()
    match = re.search(r"\b([A-Za-z]{2,6}\d{1,4})\b", cat_str)
    if match:
        return match.group(1).upper()

    sku_str = str(sku or "").strip()
    if sku_str:
        prefix = sku_str.split("-")[0].strip()
        cleaned = re.sub(r"[^A-Za-z0-9]", "", prefix)
        if cleaned:
            return cleaned.upper()

    return "UNKNOWN"


def is_fashion_or_bag_item(category_name: str, product_desc: str, sku: str) -> bool:
    combined = f"{category_name} {product_desc} {sku}".lower()
    if any(nf in combined for nf in NON_FASHION_KEYWORDS):
        return False
    return any(fw in combined for fw in FASHION_KEYWORDS)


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
    base = os.path.basename(path)
    m = re.search(r"(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)", base)
    date_part = f"{m.group(1)}{m.group(2)}{m.group(3)}" if m else "00000000"
    return (date_part, os.path.getmtime(path), base)


def normalize_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.columns = [re.sub(r"\s+", " ", str(c or "").strip().lower()) for c in df.columns]

    if "sku" not in df.columns:
        for idx in range(min(5, len(df))):
            row_vals = [re.sub(r"\s+", " ", str(v or "").strip().lower()) for v in df.iloc[idx].tolist()]
            if "sku" in row_vals:
                df.columns = [v if v else f"col_{i}" for i, v in enumerate(row_vals)]
                df = df.iloc[idx + 1 :].reset_index(drop=True)
                break

    return df


def read_table_file(path: str) -> pd.DataFrame:
    if path.lower().endswith((".xlsx", ".xls")):
        df = pd.read_excel(path)
    else:
        df = pd.read_csv(path)
    return normalize_dataframe(df)


def pick_field(row: pd.Series, keys: list[str], default: str = "") -> str:
    for k in keys:
        if k in row and pd.notna(row[k]):
            val = str(row[k]).strip()
            if val and val.lower() != "nan":
                return val
    return default


def pick_float(row: pd.Series, keys: list[str], default: float = 0.0) -> float:
    raw = pick_field(row, keys, "")
    if not raw:
        return default
    cleaned = re.sub(r"[^0-9.-]", "", raw)
    try:
        return float(cleaned)
    except Exception:
        return default


def get_sorted_export_files(folder: str = EXPORT_DIR) -> list[str]:
    os.makedirs(folder, exist_ok=True)
    files = []
    for ext in ("*.csv", "*.xlsx", "*.xls"):
        files.extend(glob.glob(os.path.join(folder, ext)))
    return sorted(files, key=file_sort_key)


def count_row_changes(new_df: pd.DataFrame, prev_df: pd.DataFrame | None) -> tuple[int, int]:
    if prev_df is None or prev_df.empty or "sku" not in new_df.columns:
        return len(new_df), 0

    new_map = {}
    for _, r in new_df.iterrows():
        s = pick_field(r, ["sku", "sku code", "variant sku"])
        if s:
            new_map[s] = r.to_dict()

    prev_map = {}
    if "sku" in prev_df.columns:
        for _, r in prev_df.iterrows():
            s = pick_field(r, ["sku", "sku code", "variant sku"])
            if s:
                prev_map[s] = r.to_dict()

    changed = sum(1 for s, row_dict in new_map.items() if s not in prev_map or prev_map[s] != row_dict)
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
    print(f"Detected columns in {latest_file}: {list(new_df.columns)}")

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
        skipped_empty_sku = 0
        skipped_non_fashion = 0

        for _, row in new_df.iterrows():
            sku = pick_field(row, ["sku", "sku code", "variant sku"])
            if not sku:
                skipped_empty_sku += 1
                continue

            gender = pick_field(row, ["gender name", "gender"])
            category_name = pick_field(row, ["category name", "category", "product category"])
            colour_name = pick_field(row, ["color name", "colour name", "color", "colour"])
            product_desc = pick_field(row, ["product description", "description", "product name", "title"])

            if not is_fashion_or_bag_item(category_name, product_desc, sku):
                skipped_non_fashion += 1
                continue

            base_price = pick_float(row, ["base price", "price", "cost price"], 0.0)
            dimensions = pick_field(row, ["product dimensions", "dimensions", "size dimensions"])
            weight = pick_field(row, ["shipping weight", "weight"])
            tax_rate = pick_float(row, ["tax rate %", "tax rate", "gst %", "gst"], 5.0)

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

    print(
        f"Synced {synced_count} fashion/bag SKU rows into sku_catalog "
        f"(skipped non-fashion: {skipped_non_fashion}, skipped empty SKU: {skipped_empty_sku})."
    )

    for old_path in previous_files:
        try:
            os.remove(old_path)
            print(f"Deleted previous export file: {old_path}")
        except Exception as e:
            print(f"Failed to delete {old_path}: {e}")


if __name__ == "__main__":
    sync_sku_table()
