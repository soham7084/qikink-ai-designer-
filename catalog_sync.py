import os
import re
import json
import zipfile
import shutil
import libsql_client


def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)


def extract_product_code(category_name: str, sku: str = "") -> str:
    match = re.search(r"\b([A-Z]{2,4}\d{1,3})\b", str(category_name).upper())
    if match:
        return match.group(1)
    prefix = str(sku).split("-")[0].strip().upper()
    return prefix if prefix else "UNKNOWN"


def extract_size(sku: str, description: str) -> str:
    known_sizes = {"XS", "S", "M", "L", "XL", "XXL", "XXXL", "2XL", "3XL", "FREE"}
    sku_tail = str(sku).split("-")[-1].strip().upper() if sku else ""
    desc_tail = str(description).strip().split(" ")[-1].upper() if description else ""
    for candidate in (sku_tail, desc_tail):
        if candidate in known_sizes:
            return candidate
    return ""


def clean_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")


def unpack_template_zips(templates_dir: str = "templates") -> dict:
    """
    Finds any templates/<CODE>.zip files (e.g. templates/UV57.zip),
    unzips them into templates/<CODE>/, renames PNGs cleanly with the code prefix,
    and returns a mapping { "UV57": ["templates/UV57/uv57_...png", ...] }.
    """
    os.makedirs(templates_dir, exist_ok=True)
    extracted_by_code = {}

    for fname in sorted(os.listdir(templates_dir)):
        if not fname.lower().endswith(".zip"):
            continue

        code = os.path.splitext(fname)[0].strip().upper()
        zip_path = os.path.join(templates_dir, fname)
        target_folder = os.path.join(templates_dir, code)
        temp_extract_dir = os.path.join(templates_dir, f"_tmp_{code}")

        if os.path.exists(temp_extract_dir):
            shutil.rmtree(temp_extract_dir, ignore_errors=True)
        os.makedirs(temp_extract_dir, exist_ok=True)
        os.makedirs(target_folder, exist_ok=True)

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(temp_extract_dir)

            saved_pngs = []
            idx = 1
            for root, _, files in os.walk(temp_extract_dir):
                for f in sorted(files):
                    if f.startswith("._") or f.lower().startswith("__macosx"):
                        continue
                    if not f.lower().endswith(".png"):
                        continue
                    src_file = os.path.join(root, f)
                    stem_clean = clean_slug(os.path.splitext(f)[0])
                    code_l = code.lower()
                    if not stem_clean.startswith(f"{code_l}_"):
                        new_name = f"{code_l}_{stem_clean or f'template_{idx}'}.png"
                    else:
                        new_name = f"{stem_clean}.png"
                    dest_file = os.path.join(target_folder, new_name)
                    shutil.copy2(src_file, dest_file)
                    saved_pngs.append(f"templates/{code}/{new_name}")
                    idx += 1

            extracted_by_code[code] = saved_pngs
            print(f"Unzipped {fname} -> {len(saved_pngs)} PNG(s) in templates/{code}/")
        except Exception as e:
            print(f"Failed to unzip {fname}: {e}")
        finally:
            shutil.rmtree(temp_extract_dir, ignore_errors=True)

    return extracted_by_code


def find_templates_for_code(product_code: str, zip_map: dict) -> list:
    code_u = product_code.upper()
    found = set(zip_map.get(code_u, []))

    if os.path.isdir("templates"):
        code_l = code_u.lower()
        # Check subfolder templates/<CODE>/
        sub_dir = os.path.join("templates", code_u)
        if os.path.isdir(sub_dir):
            for fname in sorted(os.listdir(sub_dir)):
                if fname.lower().endswith(".png"):
                    found.add(f"templates/{code_u}/{fname}")
        # Check loose PNGs in templates/
        for fname in sorted(os.listdir("templates")):
            if fname.lower().endswith(".png") and code_l in fname.lower():
                found.add(f"templates/{fname}")

    return sorted(found)


def parse_dimensions_inches(dims_text: str) -> tuple[float, float]:
    nums = re.findall(r"\d+(?:\.\d+)?", str(dims_text or ""))
    if len(nums) >= 2:
        return float(nums[0]), float(nums[1])
    return 10.0, 12.0


def sync_template_catalog_from_sku():
    zip_map = unpack_template_zips("templates")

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

            if price is not None and float(price) > 0:
                item["prices"].append(float(price))

            if tpl_path:
                item["templates"].add(str(tpl_path).strip())
            for found_tpl in find_templates_for_code(resolved_code, zip_map):
                item["templates"].add(found_tpl)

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

            w_in, h_in = parse_dimensions_inches(info["dims"])
            base_price = min(info["prices"]) if info["prices"] else 0.0
            tpl_list = sorted(info["templates"])

            db.execute(
                """
                INSERT INTO template_catalog (
                    product_id, product_code, category_name, available_sizes,
                    available_colours, fabric_tones, print_width_in, print_height_in,
                    template_png_paths, base_price, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(product_code) DO UPDATE SET
                    product_id = excluded.product_id,
                    category_name = excluded.category_name,
                    available_sizes = excluded.available_sizes,
                    available_colours = excluded.available_colours,
                    fabric_tones = excluded.fabric_tones,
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
                    w_in,
                    h_in,
                    json.dumps(tpl_list),
                    base_price,
                ],
            )
            print(
                f"Synced product_id={prod_id} | code={prod_code} | "
                f"templates={len(tpl_list)} | colours={info['colours']}"
            )

        print(f"Completed template_catalog sync for {len(grouped)} product codes.")


if __name__ == "__main__":
    sync_template_catalog_from_sku()
