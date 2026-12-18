import os
import re
import json
import zipfile
import shutil
import requests
import libsql_client


PRINT_TYPE_CACHE: dict[str, list[str]] = {}


def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)


def extract_product_code(category_name: str, sku: str = "") -> str:
    match = re.search(r"\b([A-Za-z]{2,6}\d{1,4})\b", str(category_name or "").strip())
    if match:
        return match.group(1).upper()
    sku_str = str(sku or "").strip()
    if sku_str:
        prefix = re.sub(r"[^A-Za-z0-9]", "", sku_str.split("-")[0].strip())
        if prefix:
            return prefix.upper()
    return "UNKNOWN"


def extract_size(sku: str, description: str) -> str:
    known_sizes = {"XS", "S", "M", "L", "XL", "XXL", "XXXL", "2XL", "3XL", "FREE"}
    sku_tail = str(sku).split("-")[-1].strip().upper() if sku else ""
    desc_tail = str(description).strip().split(" ")[-1].upper() if description else ""
    for candidate in (sku_tail, desc_tail):
        if candidate in known_sizes:
            return candidate
    return ""


def clean_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")


def detect_print_types_fallback(category_name: str, descriptions: list[str], skus: list[str]) -> list[str]:
    combined = " ".join([str(category_name or "")] + descriptions + skus).lower()
    methods: list[str] = []

    def add_method(name: str):
        if name not in methods:
            methods.append(name)

    if re.search(r"\bdtf\b", combined):
        add_method("DTF")
    if re.search(r"\bdtg\b", combined):
        add_method("DTG")
    if "embroidery" in combined or re.search(r"\bemb\b", combined):
        add_method("Embroidery")
    if "puff" in combined:
        add_method("Puff")

    is_headwear = any(w in combined for w in ("cap", "caps", "beanie", "beanies", "hat", "hats"))
    is_acid_or_heavy = any(
        w in combined for w in ("acid wash", "acid-wash", "acidwash", "hoodie", "sweatshirt", "oversized")
    )
    is_apparel_or_bag = any(
        w in combined
        for w in (
            "t-shirt", "tshirt", "tee", "v neck", "v-neck", "shirt", "polo",
            "pant", "pants", "trouser", "trousers", "jogger", "joggers",
            "bag", "bags", "tote", "backpack", "sling", "jewellery", "jewelry"
        )
    )

    if is_headwear:
        add_method("Embroidery")
        if re.search(r"\bdtf\b", combined):
            add_method("DTF")
    elif is_acid_or_heavy:
        add_method("DTF")
        add_method("DTG")
        add_method("Puff")
    elif is_apparel_or_bag:
        add_method("DTF")
        add_method("DTG")

    if not methods:
        add_method("DTF")

    return methods


def fetch_print_types_from_qikink(product_code: str) -> list[str]:
    """
    Dynamically checks Qikink's public catalog for a product_code (e.g. UV34, UC57)
    without requiring dashboard login.
    """
    code = str(product_code or "").strip().upper()
    if not code or code == "UNKNOWN":
        return []
    if code in PRINT_TYPE_CACHE:
        return PRINT_TYPE_CACHE[code]

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    }
    found: list[str] = []

    try:
        resp = requests.get(f"https://qikink.com/?s={code}", headers=headers, timeout=15)
        if resp.status_code == 200:
            text_lower = resp.text.lower()
            link_match = re.search(
                r'href="(https://qikink\.com/product/[^"]+)"', resp.text, re.IGNORECASE
            )
            if link_match:
                prod_resp = requests.get(link_match.group(1), headers=headers, timeout=15)
                if prod_resp.status_code == 200:
                    text_lower = prod_resp.text.lower()

            for pattern, label in [
                (r"\bdtf\b", "DTF"),
                (r"\bdtg\b", "DTG"),
                (r"\bembroidery\b", "Embroidery"),
                (r"\bpuff\s*print|\bpuff\b", "Puff"),
                (r"\bvinyl\b", "Vinyl"),
                (r"\bsublimation\b", "Sublimation"),
                (r"\bscreen\s*print\b", "Screen Print"),
            ]:
                if re.search(pattern, text_lower) and label not in found:
                    found.append(label)
    except Exception as e:
        print(f"Dynamic print-type lookup skipped for {code}: {e}")

    PRINT_TYPE_CACHE[code] = found
    return found


def infer_side_from_name(raw_stem: str) -> str:
    s = raw_stem.lower()
    if re.search(r"(^|[_-])(back|rear|b)([_-]|$)", s):
        return "back"
    if re.search(r"(^|[_-])(front|fr|f)([_-]|$)", s):
        return "front"
    return "front"


def infer_colour_from_name(raw_stem: str, known_colours: list[str], code_l: str) -> str:
    s_clean = clean_slug(raw_stem)
    sorted_cols = sorted((clean_slug(c) for c in known_colours if clean_slug(c)), key=len, reverse=True)
    for col_slug in sorted_cols:
        if re.search(rf"(^|_){re.escape(col_slug)}(_|$)", s_clean):
            return col_slug

    tokens = [
        t for t in s_clean.split("_")
        if t and t != code_l and t not in {"front", "back", "rear", "fr", "f", "b", "blank", "mockup", "template", "png"}
    ]
    return "_".join(tokens) if tokens else "default"


def unpack_and_name_template_zips(templates_dir: str, colours_by_code: dict[str, list[str]]) -> dict[str, list[str]]:
    """
    Unzips templates/<CODE>.zip into templates/<CODE>/ and names extracted PNGs:
      <product_code>_<colour>_<side>.png
    """
    os.makedirs(templates_dir, exist_ok=True)
    extracted_by_code: dict[str, list[str]] = {}

    for fname in sorted(os.listdir(templates_dir)):
        if not fname.lower().endswith(".zip"):
            continue

        code_u = os.path.splitext(fname)[0].strip().upper()
        code_l = code_u.lower()
        zip_path = os.path.join(templates_dir, fname)
        target_folder = os.path.join(templates_dir, code_u)
        temp_extract_dir = os.path.join(templates_dir, f"_tmp_{code_u}")

        if os.path.exists(temp_extract_dir):
            shutil.rmtree(temp_extract_dir, ignore_errors=True)
        os.makedirs(temp_extract_dir, exist_ok=True)
        os.makedirs(target_folder, exist_ok=True)

        known_colours = colours_by_code.get(code_u, [])
        saved_pngs: list[str] = []
        used_names: set[str] = set()

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(temp_extract_dir)

            for root, _, files in os.walk(temp_extract_dir):
                for f in sorted(files):
                    if f.startswith("._") or f.lower().startswith("__macosx"):
                        continue
                    if not f.lower().endswith(".png"):
                        continue
                    src_file = os.path.join(root, f)
                    orig_stem = os.path.splitext(f)[0]
                    side = infer_side_from_name(orig_stem)
                    colour = infer_colour_from_name(orig_stem, known_colours, code_l)

                    base_target = f"{code_l}_{colour}_{side}.png"
                    final_name = base_target
                    counter = 2
                    while final_name in used_names:
                        final_name = f"{code_l}_{colour}_{counter}_{side}.png"
                        counter += 1
                    used_names.add(final_name)

                    dest_file = os.path.join(target_folder, final_name)
                    shutil.copy2(src_file, dest_file)
                    saved_pngs.append(f"templates/{code_u}/{final_name}".replace("\\", "/"))

            extracted_by_code[code_u] = sorted(saved_pngs)
            print(f"Unzipped {fname} -> {len(saved_pngs)} PNG(s) in templates/{code_u}/")
        except Exception as e:
            print(f"Failed to unzip {fname}: {e}")
        finally:
            shutil.rmtree(temp_extract_dir, ignore_errors=True)

    return extracted_by_code


def find_templates_for_code(product_code: str, zip_map: dict[str, list[str]]) -> list[str]:
    code_u = product_code.upper()
    found = set(zip_map.get(code_u, []))

    if os.path.isdir("templates"):
        code_l = code_u.lower()
        sub_dir = os.path.join("templates", code_u)
        if os.path.isdir(sub_dir):
            for fname in sorted(os.listdir(sub_dir)):
                if fname.lower().endswith(".png"):
                    found.add(f"templates/{code_u}/{fname}".replace("\\", "/"))
        for fname in sorted(os.listdir("templates")):
            if fname.lower().endswith(".png") and code_l in fname.lower():
                found.add(f"templates/{fname}".replace("\\", "/"))

    return sorted(found)


def parse_dimensions_inches(dims_text: str) -> tuple[float, float]:
    nums = re.findall(r"\d+(?:\.\d+)?", str(dims_text or ""))
    if len(nums) >= 2:
        return float(nums[0]), float(nums[1])
    return 10.0, 12.0


def sync_template_catalog_from_sku():
    with get_db_client() as db:
        rows = db.execute(
            """
            SELECT sku, category_name, product_code, colour_name, fabric_tone,
                   product_description, base_price, product_dimensions, template_png_path
            FROM sku_catalog
            """
        ).rows

        if not rows:
            print("sku_catalog is empty. Run SKU sync first.")
            return

        grouped = {}
        for sku, cat_name, code, colour, tone, desc, price, dims, tpl_path in rows:
            resolved_code = (code or extract_product_code(cat_name, sku)).strip().upper()
            if not resolved_code:
                continue

            item = grouped.setdefault(
                resolved_code,
                {
                    "category_name": (cat_name or resolved_code).strip(),
                    "sizes": [],
                    "colours": [],
                    "tones": [],
                    "descriptions": [],
                    "skus": [],
                    "prices": [],
                    "dims": dims or "",
                    "templates": set(),
                },
            )

            size_val = extract_size(sku, desc)
            if size_val and size_val not in item["sizes"]:
                item["sizes"].append(size_val)

            clean_colour = str(colour or "").strip()
            if clean_colour and clean_colour not in item["colours"]:
                item["colours"].append(clean_colour)

            clean_tone = str(tone or "").strip().lower()
            if clean_tone and clean_tone not in item["tones"]:
                item["tones"].append(clean_tone)

            if desc and str(desc).strip() not in item["descriptions"]:
                item["descriptions"].append(str(desc).strip())

            if sku and str(sku).strip() not in item["skus"]:
                item["skus"].append(str(sku).strip())

            if price is not None and float(price) > 0:
                item["prices"].append(float(price))

            if tpl_path:
                item["templates"].add(str(tpl_path).strip())

        colours_by_code = {code: info["colours"] for code, info in grouped.items()}
        zip_map = unpack_and_name_template_zips("templates", colours_by_code)

        existing_rows = db.execute(
            "SELECT product_id, product_code FROM template_catalog ORDER BY product_id ASC"
        ).rows
        code_to_id = {str(r[1]).upper(): int(r[0]) for r in existing_rows if r[1]}
        next_id = (max(code_to_id.values()) + 1) if code_to_id else 1

        for prod_code, info in grouped.items():
            if prod_code in code_to_id:
                prod_id = code_to_id[prod_code]
            else:
                prod_id = next_id
                code_to_id[prod_code] = prod_id
                next_id += 1

            for found_tpl in find_templates_for_code(prod_code, zip_map):
                info["templates"].add(found_tpl)

            live_types = fetch_print_types_from_qikink(prod_code)
            print_types = live_types or detect_print_types_fallback(
                info["category_name"], info["descriptions"], info["skus"]
            )

            w_in, h_in = parse_dimensions_inches(info["dims"])
            base_price = min(info["prices"]) if info["prices"] else 0.0
            tpl_list = sorted(info["templates"])

            db.execute(
                """
                INSERT INTO template_catalog (
                    product_id, product_code, category_name, available_sizes,
                    available_colours, fabric_tones, available_print_types,
                    print_width_in, print_height_in, template_png_paths,
                    base_price, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(product_code) DO UPDATE SET
                    product_id = excluded.product_id,
                    category_name = excluded.category_name,
                    available_sizes = excluded.available_sizes,
                    available_colours = excluded.available_colours,
                    fabric_tones = excluded.fabric_tones,
                    available_print_types = excluded.available_print_types,
                    print_width_in = excluded.print_width_in,
                    print_height_in = excluded.print_height_in,
                    template_png_paths = excluded.template_png_paths,
                    base_price = excluded.base_price,
                    updated_at = CURRENT_TIMESTAMP
                """,
                [
                    prod_id,
                    prod_code,
                    info["category_name"],
                    json.dumps(info["sizes"]),
                    json.dumps(info["colours"]),
                    json.dumps(info["tones"]),
                    json.dumps(print_types),
                    w_in,
                    h_in,
                    json.dumps(tpl_list),
                    base_price,
                ],
            )
            print(
                f"Synced product_id={prod_id} | code={prod_code} | "
                f"print_types={print_types} | templates={len(tpl_list)}"
            )

        print(f"Completed template_catalog sync for {len(grouped)} product codes.")


if __name__ == "__main__":
    sync_template_catalog_from_sku()
