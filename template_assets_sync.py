import os
import re
import json
import time
import hashlib
import zipfile
import shutil
import tempfile
import math
import cloudinary
import cloudinary.api
import cloudinary.uploader
import libsql_client
import requests
from PIL import Image

cloudinary.config(
    cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"],
    api_key=os.environ["CLOUDINARY_API_KEY"],
    api_secret=os.environ["CLOUDINARY_API_SECRET"],
    secure=True,
)

SUPPORTED_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")

# Stems/filenames inside a zip that must NOT be uploaded to Cloudinary
EXCLUDED_TEMPLATE_STEMS = {
    "default",
    "base",
    "sample",
    "reference",
    "ref",
    "placeholder",
    "guide",
    "size_chart",
    "sizechart",
}


def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)


def exec_with_reconnect(db_holder: dict, sql: str, params: list | None = None, retries: int = 4):
    params = params or []
    for attempt in range(1, retries + 1):
        try:
            return db_holder["client"].execute(sql, params)
        except Exception as e:
            msg = f"{type(e).__name__}: {e}".lower()
            is_drop = any(k in msg for k in ("serverdisconnected", "connection", "reset", "timeout", "eof"))
            if not is_drop or attempt == retries:
                raise
            try:
                db_holder["client"].close()
            except Exception:
                pass
            time.sleep(min(8, 1.5 * attempt))
            db_holder["client"] = get_db_client()


def ensure_zip_state_table(db_holder: dict):
    exec_with_reconnect(
        db_holder,
        """
        CREATE TABLE IF NOT EXISTS template_zip_state (
            product_code TEXT PRIMARY KEY,
            zip_filename TEXT NOT NULL,
            colours_json TEXT DEFAULT '[]',
            zip_url TEXT DEFAULT '',
            sha256 TEXT NOT NULL,
            urls_json TEXT NOT NULL,
            unzipped_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    existing_cols = {
        str(r[1]).lower()
        for r in exec_with_reconnect(db_holder, "PRAGMA table_info(template_zip_state)").rows
    }
    for col_name, col_def in (("colours_json", "TEXT DEFAULT '[]'"), ("zip_url", "TEXT DEFAULT ''")):
        if col_name not in existing_cols:
            exec_with_reconnect(db_holder, f"ALTER TABLE template_zip_state ADD COLUMN {col_name} {col_def}")


def extract_colours_from_urls(code_u: str, urls: list[str]) -> list[str]:
    """Extract sorted unique garment colours from {code_l}_{colour}_{side}.png URLs."""
    code_l = str(code_u or "").lower().strip()
    colours: set[str] = set()
    for url in urls or []:
        fname = os.path.basename(str(url).split("?")[0]).lower()
        stem = os.path.splitext(fname)[0]
        parts = [p for p in re.split(r"[_\-\s]+", stem) if p]
        if parts and parts[0] == code_l:
            parts = parts[1:]
        if parts and parts[-1] in ("front", "back", "side", "left", "right", "sleeve", "hood", "pocket"):
            parts = parts[:-1]
        if parts:
            colours.add("_".join(parts))
    return sorted(colours)


def compute_sha256(file_path: str) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")


def parse_json_list(val) -> list:
    if isinstance(val, list):
        return val
    if not val:
        return []
    try:
        parsed = json.loads(val)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def is_excluded_template_file(filename: str) -> bool:
    stem = clean_slug(os.path.splitext(filename)[0])
    if not stem:
        return True
    if stem in EXCLUDED_TEMPLATE_STEMS:
        return True
    extra = {
        clean_slug(x)
        for x in os.environ.get("SKIP_TEMPLATE_FILES", "").split(",")
        if clean_slug(x)
    }
    if stem in extra:
        return True
    return any(stem.endswith(f"_{k}") or stem.startswith(f"{k}_") for k in ("default", "sample", "reference"))


def infer_side_from_name(raw_stem: str) -> str:
    s = raw_stem.lower()
    if re.search(r"(^|[_-])(back|rear|b)([_-]|$)", s):
        return "back"
    if re.search(r"(^|[_-])(front|fr|f)([_-]|$)", s):
        return "front"
    return "front"


APPAREL_COLOUR_PALETTE: dict[str, tuple[int, int, int]] = {
    "black": (20, 20, 24),
    "jet_black": (15, 15, 18),
    "charcoal": (58, 60, 66),
    "white": (245, 245, 245),
    "off_white": (232, 228, 218),
    "beige": (214, 198, 170),
    "cream": (238, 230, 208),
    "grey": (135, 138, 142),
    "grey_melange": (165, 167, 170),
    "navy_blue": (26, 36, 66),
    "navy": (26, 36, 66),
    "royal_blue": (35, 76, 168),
    "sky_blue": (120, 178, 224),
    "olive": (84, 92, 54),
    "bottle_green": (24, 68, 44),
    "forest_green": (34, 82, 52),
    "mint": (160, 212, 184),
    "maroon": (102, 28, 38),
    "wine": (94, 26, 44),
    "red": (192, 36, 42),
    "coral": (232, 102, 92),
    "orange": (228, 106, 38),
    "mustard": (212, 158, 42),
    "yellow": (238, 204, 64),
    "lavender": (176, 158, 206),
    "purple": (96, 52, 136),
    "pink": (228, 156, 178),
    "baby_pink": (238, 186, 200),
    "brown": (108, 72, 52),
    "coffee": (82, 54, 40),
}


def _median_rgb_of_garment(image_path: str) -> tuple[int, int, int] | None:
    try:
        with Image.open(image_path) as im:
            rgba = im.convert("RGBA").resize((160, 160), Image.Resampling.BILINEAR)
            w, h = rgba.size
            px = list(rgba.getdata())

            # Estimate studio background color from outer corners
            corners = []
            for y in range(0, 14):
                for x in range(0, 14):
                    for cx, cy in ((x, y), (w - 1 - x, y), (x, h - 1 - y), (w - 1 - x, h - 1 - y)):
                        r, g, b, a = px[cy * w + cx]
                        if a > 200:
                            corners.append((r, g, b))
            bg = None
            if corners:
                corners_r = sorted(c[0] for c in corners)
                corners_g = sorted(c[1] for c in corners)
                corners_b = sorted(c[2] for c in corners)
                m = len(corners) // 2
                bg = (corners_r[m], corners_g[m], corners_b[m])

            # Sample central garment region, filtering transparent/background pixels
            fg_r, fg_g, fg_b = [], [], []
            all_r, all_g, all_b = [], [], []
            for y in range(int(h * 0.25), int(h * 0.78)):
                for x in range(int(w * 0.28), int(w * 0.72)):
                    r, g, b, a = px[y * w + x]
                    if a < 180:
                        continue
                    all_r.append(r)
                    all_g.append(g)
                    all_b.append(b)
                    if bg is None or (abs(r - bg[0]) + abs(g - bg[1]) + abs(b - bg[2])) > 14:
                        fg_r.append(r)
                        fg_g.append(g)
                        fg_b.append(b)

            use_r = fg_r if len(fg_r) >= 40 else all_r
            use_g = fg_g if len(fg_g) >= 40 else all_g
            use_b = fg_b if len(fg_b) >= 40 else all_b
            if not use_r:
                return None
            use_r.sort()
            use_g.sort()
            use_b.sort()
            mid = len(use_r) // 2
            return use_r[mid], use_g[mid], use_b[mid]
    except Exception:
        return None


def detect_colour_from_image(image_path: str, known_colours: list[str] | None = None) -> str:
    """Detects the garment colour from the template image pixels, preferring known_colours."""
    rgb = _median_rgb_of_garment(image_path)
    if rgb is None:
        return "default"

    r, g, b = rgb
    candidates: dict[str, tuple[int, int, int]] = {}
    for kc in known_colours or []:
        slug = clean_slug(kc)
        if slug in APPAREL_COLOUR_PALETTE:
            candidates[slug] = APPAREL_COLOUR_PALETTE[slug]

    pool = candidates if candidates else APPAREL_COLOUR_PALETTE
    best_name = "default"
    best_dist = float("inf")
    for name, (pr, pg, pb) in pool.items():
        dist = math.sqrt((r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2)
        if dist < best_dist:
            best_dist = dist
            best_name = name
    return best_name


def infer_colour_from_name(
    raw_stem: str,
    known_colours: list[str],
    code_l: str,
    image_path: str | None = None,
) -> str:
    s_clean = clean_slug(raw_stem)
    sorted_cols = sorted((clean_slug(c) for c in known_colours if clean_slug(c)), key=len, reverse=True)
    for col_slug in sorted_cols:
        if re.search(rf"(^|_){re.escape(col_slug)}(_|$)", s_clean):
            return col_slug

    for col_slug in sorted(APPAREL_COLOUR_PALETTE.keys(), key=len, reverse=True):
        if re.search(rf"(^|_){re.escape(col_slug)}(_|$)", s_clean):
            return col_slug

    if image_path and os.path.exists(image_path):
        detected = detect_colour_from_image(image_path, known_colours)
        if detected != "default":
            return detected

    tokens = [
        t
        for t in s_clean.split("_")
        if t
        and t != code_l
        and t not in {"front", "back", "rear", "fr", "f", "b", "blank", "mockup", "template", "png", "jpg", "jpeg"}
    ]
    return "_".join(tokens) if tokens else "default"


def list_cloudinary_zips() -> dict[str, str]:
    """Lists raw .zip files stored in Cloudinary templates/zips/ (and templates/) keyed by PRODUCT_CODE."""
    zips: dict[str, str] = {}
    for prefix in ("templates/zips/", "templates/"):
        try:
            cursor = None
            while True:
                kw = {"type": "upload", "resource_type": "raw", "prefix": prefix, "max_results": 200}
                if cursor:
                    kw["next_cursor"] = cursor
                resp = cloudinary.api.resources(**kw)
                for item in resp.get("resources", []) or []:
                    pid = str(item.get("public_id") or "")
                    url = str(item.get("secure_url") or "")
                    if not url or not pid.lower().endswith(".zip"):
                        continue
                    code_u = os.path.splitext(os.path.basename(pid))[0].strip().upper()
                    if code_u and code_u not in zips:
                        zips[code_u] = url
                cursor = resp.get("next_cursor")
                if not cursor:
                    break
        except Exception as e:
            print(f"[cloudinary] Could not list raw zips under {prefix}: {e}")
    return zips


def find_zip_for_code(templates_dir: str, code_u: str) -> str | None:
    if not os.path.isdir(templates_dir):
        return None
    for fname in sorted(os.listdir(templates_dir)):
        if not fname.lower().endswith(".zip"):
            continue
        if os.path.splitext(fname)[0].strip().upper() == code_u:
            return os.path.join(templates_dir, fname)
    return None


def upload_with_retry(file_path: str, folder: str, public_id: str, retries: int = 3):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            return cloudinary.uploader.upload(
                file_path,
                folder=folder,
                public_id=public_id,
                overwrite=True,
                resource_type="image",
                format="png",
            )
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * attempt)
    if last_err is not None:
        raise last_err
    raise RuntimeError(f"Upload failed for {public_id} with retries={retries}")


def prepare_png_for_upload(src_file: str, work_dir: str, public_name: str) -> str:
    if src_file.lower().endswith(".png"):
        return src_file
    out_path = os.path.join(work_dir, f"{public_name}.png")
    with Image.open(src_file) as im:
        im.convert("RGBA").save(out_path, format="PNG")
    return out_path


def upload_zip_templates_to_cloudinary(
    templates_dir: str,
    code_u: str,
    zip_path: str,
    known_colours: list[str],
) -> list[str]:
    code_l = code_u.lower()
    temp_dir = tempfile.mkdtemp(prefix=f"tpl_{code_u}_")
    urls: list[str] = []
    used_names: set[str] = set()

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(temp_dir)

        matched_files = []
        skipped_default = 0
        for root, _, files in os.walk(temp_dir):
            for f in sorted(files):
                if f.startswith("._") or f.lower().startswith("__macosx"):
                    continue
                if not f.lower().endswith(SUPPORTED_IMAGE_EXTS):
                    continue
                if is_excluded_template_file(f):
                    skipped_default += 1
                    continue
                matched_files.append(os.path.join(root, f))

        if skipped_default:
            print(f"[{code_u}] Skipped {skipped_default} default/excluded template file(s).")

        if not matched_files:
            print(f"[{code_u}] No eligible front/back image files found in {zip_path}.")
            return []

        for src_file in matched_files:
            orig_stem = os.path.splitext(os.path.basename(src_file))[0]
            side = infer_side_from_name(orig_stem)
            colour = infer_colour_from_name(orig_stem, known_colours, code_l, image_path=src_file)

            base_name = f"{code_l}_{colour}_{side}"
            public_name = base_name
            counter = 2
            while public_name in used_names:
                public_name = f"{base_name}_{counter}"
                counter += 1
            used_names.add(public_name)

            upload_path = prepare_png_for_upload(src_file, temp_dir, public_name)
            try:
                res = upload_with_retry(
                    upload_path,
                    folder=f"templates/{code_u}",
                    public_id=public_name,
                )
                secure_url = res.get("secure_url")
                if secure_url:
                    urls.append(secure_url)
            except Exception as e:
                print(f"[{code_u}] Failed uploading {os.path.basename(src_file)}: {e}")

        print(f"Uploaded {len(urls)} template PNG(s) for {code_u} to Cloudinary folder templates/{code_u}/")
    except Exception as e:
        print(f"Failed processing {zip_path} for {code_u}: {e}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    return sorted(set(urls))


def sync_sku_template_paths(db_holder: dict, code_u: str, urls: list[str]):
    """
    Writes front/back Cloudinary URLs into sku_catalog.template_png_path for every SKU
    under code_u, preferring a colour-matched URL when available.
    """
    if not urls:
        return

    sku_rows = exec_with_reconnect(
        db_holder,
        "SELECT sku, colour_name FROM sku_catalog WHERE UPPER(product_code) = ?",
        [code_u],
    ).rows

    front_urls = [u for u in urls if "_front" in u.lower()]
    back_urls = [u for u in urls if "_back" in u.lower()]
    default_pair = json.dumps({
        "front": front_urls[0] if front_urls else urls[0],
        "back": back_urls[0] if back_urls else (urls[1] if len(urls) > 1 else urls[0]),
        "all": urls,
    })

    for sku, colour_name in sku_rows:
        col_slug = clean_slug(colour_name)
        matched = [u for u in urls if col_slug and f"_{col_slug}_" in u.lower()]
        if matched:
            m_front = [u for u in matched if "_front" in u.lower()]
            m_back = [u for u in matched if "_back" in u.lower()]
            payload = json.dumps({
                "front": m_front[0] if m_front else matched[0],
                "back": m_back[0] if m_back else (matched[1] if len(matched) > 1 else matched[0]),
                "all": matched,
            })
        else:
            payload = default_pair

        exec_with_reconnect(
            db_holder,
            "UPDATE sku_catalog SET template_png_path = ?, updated_at = CURRENT_TIMESTAMP WHERE sku = ?",
            [payload, sku],
        )


def sync_template_assets(templates_dir: str = "templates"):
    db_holder = {"client": get_db_client()}
    try:
        ensure_zip_state_table(db_holder)

        rows = exec_with_reconnect(
            db_holder,
            """
            SELECT product_id, product_code, available_colours, template_png_paths
            FROM template_catalog
            ORDER BY product_id ASC
            """,
        ).rows

        if not rows:
            print("template_catalog is empty. Run catalog_sync.py first.")
            return

        state_rows = exec_with_reconnect(
            db_holder,
            "SELECT product_code, sha256, urls_json FROM template_zip_state",
        ).rows
        zip_state = {
            str(r[0]).upper(): {"sha256": r[1], "urls": parse_json_list(r[2])}
            for r in state_rows
            if r[0]
        }

        cloud_zips = list_cloudinary_zips()
        if cloud_zips:
            print(f"Found {len(cloud_zips)} template ZIP(s) in Cloudinary templates/ folder.")

        updated_products = 0
        for product_id, product_code, colours_raw, existing_paths_raw in rows:
            code_u = str(product_code or "").strip().upper()
            if not code_u:
                continue

            tmp_dl_dir = None
            zip_path = None
            cloud_zip_url = cloud_zips.get(code_u)
            if cloud_zip_url:
                try:
                    tmp_dl_dir = tempfile.mkdtemp(prefix=f"cl_zip_{code_u}_")
                    dl_path = os.path.join(tmp_dl_dir, f"{code_u}.zip")
                    r_zip = requests.get(cloud_zip_url, timeout=60)
                    r_zip.raise_for_status()
                    with open(dl_path, "wb") as f_z:
                        f_z.write(r_zip.content)
                    zip_path = dl_path
                except Exception as e:
                    print(f"[{code_u}] Failed downloading Cloudinary ZIP {cloud_zip_url}: {e}")
                    zip_path = None

            if not zip_path:
                zip_path = find_zip_for_code(templates_dir, code_u)
            if not zip_path:
                if tmp_dl_dir:
                    shutil.rmtree(tmp_dl_dir, ignore_errors=True)
                continue

            try:
                digest = compute_sha256(zip_path)
                prev = zip_state.get(code_u)
                existing_http = [p for p in parse_json_list(existing_paths_raw) if str(p).startswith("http")]

                if prev and prev["sha256"] == digest and prev["urls"]:
                    print(f"[{code_u}] Zip unchanged (already unzipped); skipping re-upload.")
                    merged_urls = sorted(set(existing_http + prev["urls"]))
                    colours_list = extract_colours_from_urls(code_u, merged_urls)
                    exec_with_reconnect(
                        db_holder,
                        """
                        UPDATE template_zip_state
                        SET colours_json = ?,
                            zip_url = CASE WHEN COALESCE(zip_url, '') = '' THEN ? ELSE zip_url END
                        WHERE UPPER(product_code) = ?
                        """,
                        [json.dumps(colours_list), cloud_zip_url or "", code_u],
                    )
                else:
                    known_colours = parse_json_list(colours_raw)
                    uploaded_urls = upload_zip_templates_to_cloudinary(
                        templates_dir, code_u, zip_path, known_colours
                    )
                    if not uploaded_urls:
                        continue

                    merged_urls = sorted(set(existing_http + uploaded_urls))
                    colours_list = extract_colours_from_urls(code_u, merged_urls)
                    exec_with_reconnect(
                        db_holder,
                        """
                        INSERT INTO template_zip_state (product_code, zip_filename, colours_json, zip_url, sha256, urls_json, unzipped_at)
                        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(product_code) DO UPDATE SET
                            zip_filename = excluded.zip_filename,
                            colours_json = excluded.colours_json,
                            zip_url = excluded.zip_url,
                            sha256 = excluded.sha256,
                            urls_json = excluded.urls_json,
                            unzipped_at = CURRENT_TIMESTAMP
                        """,
                        [code_u, os.path.basename(zip_path), json.dumps(colours_list), cloud_zip_url or "", digest, json.dumps(merged_urls)],
                    )

                exec_with_reconnect(
                    db_holder,
                    """
                    UPDATE template_catalog
                    SET template_png_paths = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE UPPER(product_code) = ?
                    """,
                    [json.dumps(merged_urls), code_u],
                )
                sync_sku_template_paths(db_holder, code_u, merged_urls)
                updated_products += 1
                print(
                    f"Synced URLs for [{code_u} | ID {product_id}] -> "
                    f"template_catalog & sku_catalog ({len(merged_urls)} URL(s))."
                )
            finally:
                if tmp_dl_dir:
                    shutil.rmtree(tmp_dl_dir, ignore_errors=True)

        print(f"Completed Cloudinary template asset sync for {updated_products} product code(s).")
    finally:
        try:
            db_holder["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    sync_template_assets()
