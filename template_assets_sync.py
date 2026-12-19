import os
import re
import json
import time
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
        stem = os.path.splitext(fname)[0].strip().upper()
        if stem == code_u:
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
            members = [
                n for n in zf.namelist()
                if not n.startswith("__MACOSX") and not n.endswith("/")
            ]
            print(f"[{code_u}] Zip members ({len(members)}): {members[:20]}")
            zf.extractall(temp_dir)

        matched_files = []
        for root, _, files in os.walk(temp_dir):
            for f in sorted(files):
                if f.startswith("._") or f.lower().startswith("__macosx"):
                    continue
                if f.lower().endswith(SUPPORTED_IMAGE_EXTS):
                    matched_files.append(os.path.join(root, f))

        if not matched_files:
            print(f"[{code_u}] No supported image files ({SUPPORTED_IMAGE_EXTS}) found inside {zip_path}.")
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
                print(f"[{code_u}] Failed uploading {os.path.basename(src_file)} as {public_name}: {e}")

        print(f"Uploaded {len(urls)} template PNG(s) for {code_u} to Cloudinary folder templates/{code_u}/")
    except Exception as e:
        print(f"Failed processing {zip_path} for {code_u}: {e}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    return sorted(set(urls))


def sync_template_assets(templates_dir: str = "templates"):
    db_holder = {"client": get_db_client()}
    try:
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

        catalog_codes = {str(r[1] or "").strip().upper() for r in rows if r[1]}
        if os.path.isdir(templates_dir):
            zip_codes = {
                os.path.splitext(f)[0].strip().upper()
                for f in os.listdir(templates_dir)
                if f.lower().endswith(".zip")
            }
            unmatched = sorted(zip_codes - catalog_codes)
            if unmatched:
                print(f"Warning: zip files not found in template_catalog: {unmatched}")

        updated_products = 0
        for product_id, product_code, colours_raw, existing_paths_raw in rows:
            code_u = str(product_code or "").strip().upper()
            if not code_u:
                continue

            zip_path = find_zip_for_code(templates_dir, code_u)
            if not zip_path:
                continue

            known_colours = parse_json_list(colours_raw)
            uploaded_urls = upload_zip_templates_to_cloudinary(
                templates_dir, code_u, zip_path, known_colours
            )
            if not uploaded_urls:
                continue

            existing_paths = [p for p in parse_json_list(existing_paths_raw) if str(p).startswith("http")]
            merged_urls = sorted(set(existing_paths + uploaded_urls))

            exec_with_reconnect(
                db_holder,
                """
                UPDATE template_catalog
                SET template_png_paths = ?, updated_at = CURRENT_TIMESTAMP
                WHERE UPPER(product_code) = ?
                """,
                [json.dumps(merged_urls), code_u],
            )
            updated_products += 1
            print(f"Updated template_catalog [{code_u} | ID {product_id}] with {len(merged_urls)} Cloudinary URL(s).")

        print(f"Completed Cloudinary template asset sync for {updated_products} product code(s).")
    finally:
        try:
            db_holder["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    sync_template_assets()
