import os
import re
import json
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


def find_templates_for_code(product_code: str) -> list:
    if not os.path.isdir("templates"):
        return []
    code_l = product_code.lower()
    return sorted(
        f"templates/{fname}"
        for fname in os.listdir("templates")
        if fname.lower().endswith(".png") and code_l in fname.lower()
    )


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
            for found_tpl in find_templates_for_code(resolved_code):
                item["templates"].add(found_tpl)

        # Preserve existing product_id values if already assigned, or assign new sequential IDs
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
                    json.dumps(sorted(info["templates"])),
                    base_price,
                ],
            )
            print(
                f"Synced product_id={prod_id} | code={prod_code} | "
                f"sizes={info['sizes']} | colours={info['colours']}"
            )

        print(f"Completed template_catalog sync for {len(grouped)} product codes.")


if __name__ == "__main__":
    sync_template_catalog_from_sku()
