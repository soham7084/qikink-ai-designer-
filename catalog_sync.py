import os
import re
import json
import zipfile
import shutil
import requests
from bs4 import BeautifulSoup
import libsql_client


PRINT_TYPE_CACHE: dict[str, list[str]] = {}

PRINT_TYPE_NORMALIZATION = {
    "dtg": "DTG",
    "dtf": "DTF",
    "puff": "Puff",
    "puff print": "Puff",
    "vinyl": "Vinyl",
    "embroidery": "Embroidery",
    "aop": "AOP",
    "all over print": "AOP",
    "sublimation": "Sublimation",
    "screen print": "Screen Print",
    "engraving": "Engraving",
}

CATEGORY_PRINT_RULES: list[tuple[tuple[str, ...], list[str]]] = [
    (("aop tube top", "tube top", "all over print", "aop "), ["AOP", "Sublimation"]),
    (("makeup pouch", "cosmetic pouch", "pouch"), ["DTF", "Sublimation", "AOP"]),
    (("acid wash", "acid-wash", "vintage wash"), ["DTF", "DTG", "Puff"]),
    (("oversized t-shirt", "oversized tee", "oversized"), ["DTF", "DTG", "Puff"]),
    (("hoodie", "sweatshirt", "fleece"), ["DTF", "DTG", "Puff", "Embroidery"]),
    (("polo", "v neck", "v-neck", "t-shirt", "tshirt", "tee", "shirt"), ["DTF", "DTG"]),
    (("jogger", "joggers", "trouser", "trousers", "pant", "pants", "shorts"), ["DTF", "DTG"]),
    (("cap", "caps", "beanie", "beanies", "hat", "hats"), ["Embroidery"]),
    (("tote", "backpack", "sling", "duffle", "bag", "bags"), ["DTF", "Sublimation", "AOP"]),
    (("jewellery", "jewelry", "necklace", "bracelet", "earring", "ring", "pendant"), ["Engraving", "DTF"]),
]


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


def extract_article_type(category_name: str, descriptions: list[str] | None = None) -> str:
    raw = (
        str(category_name or "").split("|")[0].split("-")[0]
        if "|" in str(category_name or "")
        else str(category_name or "")
    )
    cleaned = re.sub(r"\b[A-Za-z]{2,6}\d{1,4}\b", "", raw)
    cleaned = re.sub(r"[^a-zA-Z0-9\s]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    if cleaned:
        return cleaned
    if descriptions:
        return re.sub(r"\s+", " ", str(descriptions[0]).lower()).strip()[:60]
    return "apparel"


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


def detect_print_types_from_category(category_name: str, descriptions: list[str], skus: list[str]) -> list[str]:
    article = extract_article_type(category_name, descriptions)
    combined = " ".join(
        [article, str(category_name or "").lower()]
        + [d.lower() for d in descriptions]
        + [s.lower() for s in skus]
    )
    methods: list[str] = []
    for keywords, mapped_methods in CATEGORY_PRINT_RULES:
        if any(kw in combined for kw in keywords):
            for m in mapped_methods:
                if m not in methods:
                    methods.append(m)
            break
    return methods or ["DTF", "DTG"]


def _normalize_print_label(raw_text: str) -> str | None:
    cleaned = re.sub(r"\s+", " ", str(raw_text or "").strip().lower())
    if not cleaned:
        return None
    if cleaned in PRINT_TYPE_NORMALIZATION:
        return PRINT_TYPE_NORMALIZATION[cleaned]
    for key, label in PRINT_TYPE_NORMALIZATION.items():
        if re.search(rf"\b{re.escape(key)}\b", cleaned):
            return label
    return cleaned.title()


def _extract_printing_options_from_html(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    heading = None
    for h in soup.find_all(["h1", "h2", "h3", "h4"]):
        if "printing options" in h.get_text(" ", strip=True).lower():
            heading = h
            break
    if not heading:
        return []

    container = heading.parent.find("div", class_=lambda c: c and "gap-3" in c) if heading.parent else None
    if not container:
        container = heading.find_next("div", class_=lambda c: c and "gap-3" in c)
    if not container:
        return []

    options: list[str] = []
    for btn in container.find_all("button"):
        norm = _normalize_print_label(btn.get_text(" ", strip=True))
        if norm and norm not in options:
            options.append(norm)
    return options


def _candidate_qikink_urls(product_code: str, category_name: str, descriptions: list[str]) -> list[str]:
    code_slug = re.sub(r"[^a-z0-9]+", "-", str(product_code or "").lower()).strip("-")
    article = extract_article_type(category_name, descriptions)
    article_slug = re.sub(r"[^a-z0-9]+", "-", article).strip("-")

    urls: list[str] = []
    if article_slug and code_slug:
        urls.append(f"https://qikink.com/custom/t-shirts/{article_slug}-{code_slug}/")
        urls.append(f"https://qikink.com/custom/{article_slug}-{code_slug}/")
    if code_slug:
        urls.append(f"https://qikink.com/?s={code_slug}")
    if article_slug:
        urls.append(f"https://qikink.com/?s={requests.utils.quote(article)}")
    return urls


def fetch_print_types_by_category(
    category_name: str,
    descriptions: list[str],
    skus: list[str],
    product_code: str = "",
) -> list[str]:
    article = extract_article_type(category_name, descriptions)
    cache_key = f"{str(product_code).upper()}::{article}"
    if cache_key in PRINT_TYPE_CACHE:
        return PRINT_TYPE_CACHE[cache_key]

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    }

    for url in _candidate_qikink_urls(product_code, category_name, descriptions):
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code != 200:
                continue

            options = _extract_printing_options_from_html(resp.text)
            if options:
                PRINT_TYPE_CACHE[cache_key] = options
                return options

            soup = BeautifulSoup(resp.text, "html.parser")
            code_l = str(product_code or "").lower()
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if "/custom/" in href and (not code_l or code_l in href.lower()):
                    target = href if href.startswith("http") else f"https://qikink.com{href}"
                    p_resp = requests.get(target, headers=headers, timeout=15)
                    if p_resp.status_code == 200:
                        p_opts = _extract_printing_options_from_html(p_resp.text)
                        if p_opts:
                            PRINT_TYPE_CACHE[cache_key] = p_opts
                            return p_opts
        except Exception:
            continue

    fallback = detect_print_types_from_category(category_name, descriptions, skus)
    PRINT_TYPE_CACHE[cache_key] = fallback
    return fallback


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
        t
        for t in s_clean.split("_")
        if t
        and t != code_l
        and t not in {"front", "back", "rear", "fr", "f", "b", "blank", "mockup", "template", "png"}
    ]
    return "_".join(tokens) if tokens else "default"


def unpack_and_name_template_zips(templates_dir: str, colours_by_code: dict[str, list[str]]) -> dict[str, list[str]]:
    os.makedirs(templates_dir, exist_ok=True)
    extracted_paths: dict[str, list[str]] = {}

    for fname in sorted(os.listdir(templates_dir)):
        if not fname.lower().endswith(".zip"):
            continue

        code_u = os.path.splitext(fname)[0].strip().upper()
        code_l = code_u.lower()
        zip_path = os.path.join(templates_dir, fname)
        code_dir = os.path.join(templates_dir, code_u)
        temp_dir = os.path.join(templates_dir, f"_tmp_{code_u}")

        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        os.makedirs(temp_dir, exist_ok=True)
        os.makedirs(code_dir, exist_ok=True)

        known_colours = colours_by_code.get(code_u, [])
        saved_pngs: list[str] = []
        used_names: set[str] = set()

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(temp_dir)

            for root, _, files in os.walk(temp_dir):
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

                    dest_file = os.path.join(code_dir, final_name)
                    shutil.copy2(src_file, dest_file)
                    saved_pngs.append(f"templates/{code_u}/{final_name}".replace("\\", "/"))

            extracted_paths[code_u] = sorted(saved_pngs)
            print(f"Unzipped {fname} -> {len(saved_pngs)} PNG(s) in templates/{code_u}/")
        except Exception as e:
            print(f"Failed to unzip {fname}: {e}")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    return extracted_paths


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
            print("sku_catalog is empty. Run sku_sync.py first.")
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
            prod_id = code_to_id.get(prod_code)
            if prod_id is None:
                prod_id = next_id
                code_to_id[prod_code] = prod_id
                next_id += 1

            for found_tpl in find_templates_for_code(prod_code, zip_map):
                info["templates"].add(found_tpl)

            print_types = fetch_print_types_by_category(
                info["category_name"],
                info["descriptions"],
                info["skus"],
                product_code=prod_code,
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
                f"article='{extract_article_type(info['category_name'], info['descriptions'])}' | "
                f"print_types={print_types}"
            )

        print(f"Completed template_catalog sync for {len(grouped)} product codes.")


if __name__ == "__main__":
    sync_template_catalog_from_sku()
