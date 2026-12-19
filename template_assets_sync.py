import os
import re
import json
import time
import hashlib
import zipfile
import shutil
import tempfile
import cloudinary
import cloudinary.uploader
import libsql_client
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
            sha256 TEXT NOT NULL,
            urls_json TEXT NOT NULL,
            unzipped_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )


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
        and t not in {"front", "back", "rear", "fr", "f", "b", "blank", "mockup", "template", "png", "jpg", "jpeg"}
    ]
    return "_".join(tokens) if tokens else "default"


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
    raise last_err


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
            colour = infer_colour_from_name(orig_stem, known_colours, code_l)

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

        updated_products = 0
        for product_id, product_code, colours_raw, existing_paths_raw in rows:
            code_u = str(product_code or "").strip().upper()
            if not code_u:
                continue

            zip_path = find_zip_for_code(templates_dir, code_u)
            if not zip_path:
                continue

            digest = compute_sha256(zip_path)
            prev = zip_state.get(code_u)
            existing_http = [p for p in parse_json_list(existing_paths_raw) if str(p).startswith("http")]

            if prev and prev["sha256"] == digest and prev["urls"]:
                print(f"[{code_u}] Zip unchanged (already unzipped); skipping re-upload.")
                merged_urls = sorted(set(existing_http + prev["urls"]))
            else:
                known_colours = parse_json_list(colours_raw)
                uploaded_urls = upload_zip_templates_to_cloudinary(
                    templates_dir, code_u, zip_path, known_colours
                )
                if not uploaded_urls:
                    continue

                merged_urls = sorted(set(existing_http + uploaded_urls))
                exec_with_reconnect(
                    db_holder,
                    """
                    INSERT INTO template_zip_state (product_code, zip_filename, sha256, urls_json, unzipped_at)
                    VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(product_code) DO UPDATE SET
                        zip_filename = excluded.zip_filename,
                        sha256 = excluded.sha256,
                        urls_json = excluded.urls_json,
                        unzipped_at = CURRENT_TIMESTAMP
                    """,
                    [code_u, os.path.basename(zip_path), digest, json.dumps(merged_urls)],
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

        print(f"Completed Cloudinary template asset sync for {updated_products} product code(s).")
    finally:
        try:
            db_holder["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    sync_template_assets()
