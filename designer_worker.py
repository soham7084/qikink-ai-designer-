import io
import json
import os
import random
import re
import tempfile
import time
import urllib.parse
import requests
import cloudinary
import cloudinary.api
import cloudinary.uploader
import libsql_client
from PIL import Image
from rembg import remove
import numpy as np
from scipy import ndimage
from google import genai
from google.genai import errors, types
from huggingface_hub import InferenceClient

cloudinary.config(
    cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"],
    api_key=os.environ["CLOUDINARY_API_KEY"],
    api_secret=os.environ["CLOUDINARY_API_SECRET"],
    secure=True,
)

REVIEW_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]

HF_PROVIDERS = [
    os.environ.get("HF_PROVIDER", "fal-ai"),
    "replicate",
    "auto",
]

COMFYUI_URL = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
COMFYUI_WORKFLOW_PATH = os.environ.get("COMFYUI_WORKFLOW_PATH", "flux_schnell_gguf_api.json")
COMFYUI_PROMPT_NODE_ID = os.environ.get("COMFYUI_PROMPT_NODE_ID", "77")
COMFYUI_NEGATIVE_NODE_ID = os.environ.get("COMFYUI_NEGATIVE_NODE_ID", "81")
COMFYUI_KSAMPLER_NODE_ID = os.environ.get("COMFYUI_KSAMPLER_NODE_ID", "76")

SUPPORTED_PRINT_METHODS = ("dtf", "dtg", "puff", "embroidery")

NEGATIVE_APPAREL_ART_PROMPT = (
    "t-shirt, t-shirts, tee, shirt, hoodie, hoodies, sweatshirt, jacket, "
    "pants, trousers, joggers, shorts, garment, garments, clothing, apparel, "
    "outfit, blank garment, garment silhouette, clothing template, mockup, "
    "mockups, product mockup, flat lay, flatlay, hanger, hangers, mannequin, "
    "ghost mannequin, model, models, human, person, wearing clothes, body, "
    "torso, chest, back view of shirt, sleeve, sleeves, collar, collars, "
    "neckline, hood, pockets, hem, seams, fabric texture, fabric folds, "
    "wrinkles, cloth, studio photo, lifestyle photo, photography, 3d render, "
    "drop shadow, watermark, frame, border, background scene"
)

_METADATA_KEY_RE = re.compile(
    r"^\s*(product\s*id|code|product[_\s]*code|article|article[_\s]*type|category|"
    r"colours?|colors?|sizes?|print|print[_\s]*method|side|placements?|"
    r"scale|size[_\s]*and[_\s]*scale|contrast|contrast[_\s]*colou?rs|"
    r"template[_\s]*urls?|urls?|design[_\s]*title|human[_\s]*(?:review[_\s]*)?feedback)\s*:",
    re.IGNORECASE,
)

_GARMENT_PHRASE_PATTERNS = [
    re.compile(
        r"\b(?:printed|placed|centered|positioned|shown|displayed|featured|rendered|laid)\s+"
        r"(?:on|across|over)\s+(?:an?|the)\s+"
        r"(?:oversized\s+|heavyweight\s+|plain\s+|blank\s+|black\s+|white\s+|vintage\s+|acid[- ]wash\s+)*"
        r"(?:t-?shirts?|tees?|shirts?|hoodies?|sweatshirts?|jackets?|pants?|trousers?|joggers?|shorts?|"
        r"caps?|beanies?|hats?|totes?|tote\s+bags?|garments?|clothing|apparel|outfits?|mockups?|"
        r"hangers?|mannequins?|models?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:t-?shirts?|tees?|hoodies?|sweatshirts?|joggers?|trousers?|pants?|garments?|apparel|clothing)\s+"
        r"(?:mockup|template|silhouette|outline|photo|product\s+shot|flat\s*lay|design|print)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:worn\s+by\s+(?:a\s+)?model|on\s+(?:a\s+)?(?:hanger|mannequin|model)|"
        r"ghost\s+mannequin|product\s+mockup|flat\s*lay|clothing\s+template|"
        r"garment\s+silhouette|back\s+view\s+of\s+(?:a\s+)?(?:shirt|tee|hoodie)|"
        r"front\s+view\s+of\s+(?:a\s+)?(?:shirt|tee|hoodie))\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:long|short|dropped)?\s*sleeves?\b|\b(?:ribbed|crew|round|polo)?\s*collars?\b|"
        r"\b(?:t-?shirts?|tees?|hoodies?|sweatshirts?|trousers?|pants?|joggers?|"
        r"garments?|apparel|clothing|mockups?|hangers?|mannequins?)\b",
        re.IGNORECASE,
    ),
]


def _normalize_method_token(value: str) -> str | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if re.search(r"(?:^|[^a-z0-9])(embroidery|embroidered|satin[\s_-]+stitch|stitch)(?:$|[^a-z0-9])", text):
        return "embroidery"
    if re.search(r"(?:^|[^a-z0-9])(puff|puff[\s_-]+print|3d[\s_-]+puff|puff[\s_-]+ink)(?:$|[^a-z0-9])", text):
        return "puff"
    if re.search(r"(?:^|[^a-z0-9])(dtg|direct[\s_-]+to[\s_-]+garment)(?:$|[^a-z0-9])", text):
        return "dtg"
    if re.search(r"(?:^|[^a-z0-9])(dtf|direct[\s_-]+to[\s_-]+film)(?:$|[^a-z0-9])", text):
        return "dtf"
    return None


def parse_job_prompt(raw_prompt: str) -> tuple[str, dict]:
    """Extracts the graphic-only brief and structured metadata from a job prompt."""
    text = str(raw_prompt or "").strip()
    if not text:
        return "", {"_is_json": False}

    if text.startswith("{") and text.endswith("}"):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                brief = str(
                    payload.get("graphic_brief")
                    or payload.get("prompt")
                    or payload.get("brief")
                    or ""
                ).strip()
                meta = dict(payload)
                meta["_is_json"] = True
                return brief, meta
        except json.JSONDecodeError:
            pass

    meta = {"_is_json": False}
    brief_parts = []
    for segment in text.split("|"):
        seg = segment.strip()
        if not seg:
            continue
        if _METADATA_KEY_RE.match(seg):
            key, val = seg.split(":", 1)
            meta[key.strip().lower().replace(" ", "_")] = val.strip()
        else:
            brief_parts.append(seg)

    return ", ".join(brief_parts).strip(), meta


def detect_print_method(category: str, prompt: str, default: str = "dtf") -> str:
    """Detects the apparel print method (dtf, dtg, puff, or embroidery)."""
    _, meta = parse_job_prompt(prompt)
    for key in ("print_method", "selected_print_type", "print"):
        if meta.get(key):
            found = _normalize_method_token(meta[key])
            if found:
                return found

    for source in (category, prompt):
        found = _normalize_method_token(source)
        if found:
            return found

    return _normalize_method_token(default) or "dtf"


def _strip_garment_phrasing(prompt: str) -> str:
    brief, _ = parse_job_prompt(prompt)
    cleaned = brief or str(prompt or "").strip()
    for pat in _GARMENT_PHRASE_PATTERNS:
        cleaned = pat.sub("", cleaned)
    cleaned = re.sub(r"\s*,\s*,+", ", ", cleaned)
    cleaned = re.sub(r"\s+([,;:.])", r"\1", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"(?:^[\s,;:\-|]+|[\s,;:\-|]+$)", "", cleaned)
    return cleaned.strip()


def _latest_feedback_entry(text: str) -> str:
    """Returns the latest non-empty feedback line with any [TAG | timestamp] prefix stripped."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    latest = lines[-1]
    latest = re.sub(r"^\[[A-Z_]+(?:\s*\|\s*[^\]]+)?\]\s*", "", latest).strip()
    return latest


def extract_human_feedback(
    raw_prompt: str,
    critique_notes: str = "",
    human_feedback_col: str = "",
) -> str:
    """Extracts reviewer feedback from human_feedback column, JSON metadata, pipe prompt, or SQL critique_notes."""
    col_val = _latest_feedback_entry(human_feedback_col)
    if col_val:
        return col_val

    _, meta = parse_job_prompt(raw_prompt)
    for key in ("human_feedback", "human_review_feedback"):
        val = str(meta.get(key) or "").strip()
        if val:
            return val

    note = str(critique_notes or "").strip()
    if note:
        low = note.lower()
        ignored_prefixes = (
            "paused due to 402",
            "image api error",
            "[garment/mockup detected]",
        )
        if not any(low.startswith(p) for p in ignored_prefixes):
            return note
    return ""


def build_print_artwork_prompt(prompt: str, method: str, human_feedback: str = "") -> str:
    """Builds a standalone graphic-only prompt with zero garment/mockup phrasing."""
    norm_method = _normalize_method_token(method) or "dtf"
    clean_brief = _strip_garment_phrasing(prompt)
    clean_feedback = _strip_garment_phrasing(human_feedback) if human_feedback else ""
    if clean_feedback and clean_feedback.lower() not in clean_brief.lower():
        clean_brief = f"{clean_brief}, {clean_feedback}" if clean_brief else clean_feedback

    prefixes = {
        "embroidery": (
            "standalone flat embroidered patch emblem artwork, thick solid satin stitches, "
            "bold simplified shapes, max 4 solid thread colors, no gradients, crisp cut edge, "
            "isolated on pure solid white background, "
        ),
        "puff": (
            "standalone 2d streetwear puff-print vector graphic artwork, ultra-bold chunky flat "
            "ink shapes, high-contrast solid colors, thick uniform outlines, minimal fine detail, "
            "isolated on pure solid white background, "
        ),
        "dtg": (
            "standalone 2d flat streetwear graphic illustration, crisp print-ready ink edges, "
            "cohesive solid color palette, sharp linework, no soft haze, no background scenery, "
            "isolated on pure solid white background, "
        ),
        "dtf": (
            "standalone 2d streetwear vector graphic print artwork, sharp solid edges, "
            "high-contrast flat colors, bold outlines, no smoke or blur, no drop shadow, "
            "isolated on pure solid white background, "
        ),
    }

    suffix = (
        ", graphic artwork only, centered floating composition, "
        "maintain golden ratio (1:1.618) proportions and balanced visual hierarchy, "
        "generous pure white margin on all sides, flat 2d print-ready asset"
    )
    prefix = prefixes.get(norm_method, prefixes["dtf"])
    return f"{prefix}{clean_brief}{suffix}" if clean_brief else f"{prefix.rstrip(', ')}{suffix}"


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
            time.sleep(min(10, 1.5 * attempt))
            db_holder["client"] = get_db_client()


def is_payment_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "402" in text or "payment required" in text or "pre-paid credits" in text


def wait_for_comfyui_idle(base_url: str = COMFYUI_URL, poll_sec: float = 3.0, timeout_sec: int = 600):
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        resp = requests.get(f"{base_url}/queue", timeout=20)
        resp.raise_for_status()
        q = resp.json()
        if not q.get("queue_running") and not q.get("queue_pending"):
            return
        time.sleep(poll_sec)
    raise TimeoutError("ComfyUI queue stayed busy past timeout")


def _extract_output_images(outputs: dict) -> list[dict]:
    for node_out in outputs.values():
        if not isinstance(node_out, dict):
            continue
        images = node_out.get("images")
        if isinstance(images, list) and images:
            return images
    return []


def generate_via_comfyui(
    prompt: str,
    negative_prompt: str = NEGATIVE_APPAREL_ART_PROMPT,
    timeout_sec: int = 300,
) -> Image.Image:
    with open(COMFYUI_WORKFLOW_PATH, "r", encoding="utf-8") as f:
        workflow = json.load(f)

    if COMFYUI_PROMPT_NODE_ID in workflow and "inputs" in workflow[COMFYUI_PROMPT_NODE_ID]:
        workflow[COMFYUI_PROMPT_NODE_ID]["inputs"]["text"] = prompt

    if (
        COMFYUI_NEGATIVE_NODE_ID in workflow
        and "inputs" in workflow[COMFYUI_NEGATIVE_NODE_ID]
    ):
        workflow[COMFYUI_NEGATIVE_NODE_ID]["inputs"]["text"] = negative_prompt

    if COMFYUI_KSAMPLER_NODE_ID in workflow and "inputs" in workflow[COMFYUI_KSAMPLER_NODE_ID]:
        if "seed" in workflow[COMFYUI_KSAMPLER_NODE_ID]["inputs"]:
            workflow[COMFYUI_KSAMPLER_NODE_ID]["inputs"]["seed"] = random.randint(1, 2**31 - 1)

    wait_for_comfyui_idle(COMFYUI_URL)

    submit = requests.post(f"{COMFYUI_URL}/prompt", json={"prompt": workflow}, timeout=30)
    submit.raise_for_status()
    prompt_id = submit.json()["prompt_id"]

    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        hist_resp = requests.get(f"{COMFYUI_URL}/history/{prompt_id}", timeout=30)
        hist_resp.raise_for_status()
        history = hist_resp.json()
        entry = history.get(prompt_id)
        if entry:
            status = entry.get("status", {})
            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI error on {prompt_id}: {status.get('messages')}")
            outputs = entry.get("outputs", {})
            images = _extract_output_images(outputs)
            if images:
                info = images[0]
                qs = urllib.parse.urlencode({
                    "filename": info["filename"],
                    "subfolder": info.get("subfolder", ""),
                    "type": info.get("type", "output"),
                })
                img_resp = requests.get(f"{COMFYUI_URL}/view?{qs}", timeout=60)
                img_resp.raise_for_status()
                return Image.open(io.BytesIO(img_resp.content)).convert("RGB")
            raise RuntimeError(f"ComfyUI job {prompt_id} returned no images: {outputs}")
        time.sleep(3)

    raise TimeoutError(f"ComfyUI job {prompt_id} timed out after {timeout_sec}s")


def generate_raw_image(prompt: str, method: str, human_feedback: str = "") -> Image.Image:
    full_prompt = build_print_artwork_prompt(prompt, method, human_feedback=human_feedback)
    backend = os.environ.get("IMAGE_BACKEND", "hf_router").strip().lower()
    if backend == "comfyui_local":
        return generate_via_comfyui(full_prompt, negative_prompt=NEGATIVE_APPAREL_ART_PROMPT)

    model_id = os.environ.get("HF_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell")
    last_err = None
    seen_providers = set()

    for provider in HF_PROVIDERS:
        if not provider or provider in seen_providers:
            continue
        seen_providers.add(provider)
        try:
            client = InferenceClient(
                provider=provider,
                api_key=os.environ["HF_TOKEN"],
                timeout=120,
            )
            img = client.text_to_image(full_prompt, model=model_id)
            if isinstance(img, Image.Image):
                return img
            return Image.open(io.BytesIO(img))
        except Exception as e:
            last_err = e
            print(f"[HF:{provider}] failed for {model_id}: {e}")

    if last_err is not None:
        raise last_err
    raise RuntimeError("No Hugging Face providers succeeded or were configured.")


def review_with_retry(gemini, contents: list, config: types.GenerateContentConfig):
    last_err = None
    for model_name in REVIEW_MODELS:
        for attempt in range(1, 4):
            try:
                return gemini.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
            except errors.APIError as e:
                last_err = e
                if e.code == 404:
                    print(f"[{model_name}] 404 NOT_FOUND; trying next fallback model.")
                    break
                if e.code in (429, 500, 503, 504):
                    time.sleep(min(20, 2 ** attempt))
                    continue
                raise
    if last_err is not None:
        raise last_err
    raise RuntimeError("All Gemini review models failed without returning an API error.")


def _clean_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")


def _infer_template_side(name: str) -> str:
    s = str(name or "").lower()
    if re.search(r"(^|[_-])(left[_\s-]*pocket|left[_\s-]*leg|left[_\s-]*thigh)([_-]|$)", s):
        return "left_leg"
    if re.search(r"(^|[_-])(right[_\s-]*pocket|right[_\s-]*leg|right[_\s-]*thigh)([_-]|$)", s):
        return "right_leg"
    if re.search(r"(^|[_-])(left[_\s-]*chest|pocket)([_-]|$)", s):
        return "left_chest"
    if re.search(r"(^|[_-])(back|rear|b)([_-]|\.|$)", s):
        return "back"
    return "front"


def _is_excluded_template_name(name: str) -> bool:
    stem = _clean_slug(os.path.splitext(os.path.basename(str(name or "")))[0])
    if not stem:
        return True
    tokens = set(stem.split("_"))
    return bool(tokens & {"default", "base", "sample", "reference", "ref", "placeholder", "guide", "sizechart"})


def fetch_cloudinary_templates_for_code(code_u: str) -> list[dict]:
    """Finds product template images directly in Cloudinary templates/{PRODUCT_CODE}/."""
    prefix = f"templates/{code_u}/"
    try:
        resp = cloudinary.api.resources(type="upload", prefix=prefix, max_results=100)
        resources = resp.get("resources", []) or []
    except Exception as e:
        print(f"[{code_u}] Cloudinary template lookup failed for {prefix}: {e}")
        return []

    non_excluded = []
    all_items = []
    for item in resources:
        url = str(item.get("secure_url") or "").strip()
        pid = str(item.get("public_id") or "")
        if not url:
            continue
        basename = os.path.basename(pid) or os.path.basename(url.split("?")[0])
        entry = {
            "url": url,
            "name": basename,
            "side": _infer_template_side(basename),
        }
        all_items.append(entry)
        if not _is_excluded_template_name(basename):
            non_excluded.append(entry)

    chosen = non_excluded if non_excluded else all_items
    chosen.sort(key=lambda x: (0 if x["side"] == "front" else 1, x["name"]))
    return chosen


def resolve_placement_box(
    img_w: int,
    img_h: int,
    code_u: str,
    article_type: str,
    side: str,
    template_name: str,
    specs: dict,
) -> tuple[int, int, int, int]:
    """Returns an in-bounds (x, y, w, h) placement box scaled to the template image."""
    spec_box = specs.get(code_u, {}).get("box_coords")
    if isinstance(spec_box, (list, tuple)) and len(spec_box) == 4:
        bx, by, bw, bh = (int(v) for v in spec_box)
        if 0 <= bx < img_w and 0 <= by < img_h and bw > 0 and bh > 0:
            bw = min(bw, img_w - bx)
            bh = min(bh, img_h - by)
            return bx, by, bw, bh

    hint = f"{article_type} {template_name} {side} {code_u}".lower()
    if "beanie" in hint or code_u == "UB08":
        fx, fy, fw, fh = (0.35, 0.60, 0.30, 0.12)
    elif re.search(r"(^|[^a-z0-9])(cap|caps|hat)([^a-z0-9]|$)", hint):
        fx, fy, fw, fh = (0.32, 0.34, 0.36, 0.20)
    elif any(k in hint for k in ("jogger", "pant", "trouser", "short")) or code_u == "UJ29":
        if "right" in hint:
            fx, fy, fw, fh = (0.28, 0.30, 0.13, 0.13)
        else:
            fx, fy, fw, fh = (0.58, 0.30, 0.13, 0.13)
    elif side == "left_chest":
        fx, fy, fw, fh = (0.52, 0.28, 0.13, 0.13)
    elif side == "back":
        fx, fy, fw, fh = (0.29, 0.26, 0.37, 0.37)
    else:
        fx, fy, fw, fh = (0.305, 0.28, 0.34, 0.34)

    bx = max(0, min(img_w - 1, int(round(img_w * fx))))
    by = max(0, min(img_h - 1, int(round(img_h * fy))))
    bw = max(1, min(img_w - bx, int(round(img_w * fw))))
    bh = max(1, min(img_h - by, int(round(img_h * fh))))
    return bx, by, bw, bh


def paste_artwork_on_template(
    base: Image.Image,
    cutout: Image.Image,
    box_coords: tuple[int, int, int, int],
) -> Image.Image:
    """Pastes transparent artwork centered inside box_coords on the template image."""
    result = base.convert("RGBA").copy()
    art = cutout.convert("RGBA").copy()
    bx, by, bw, bh = box_coords
    art.thumbnail((max(1, bw), max(1, bh)), Image.Resampling.LANCZOS)
    paste_x = bx + (bw - art.width) // 2
    paste_y = by + (bh - art.height) // 2
    result.paste(art, (paste_x, paste_y), art)
    return result


def get_templates_for_category(db_holder: dict, category: str, specs: dict) -> list:
    code_u = str(category or "").upper().strip()
    rows = exec_with_reconnect(
        db_holder,
        """
        SELECT product_code, category_name, available_colours, fabric_tones,
               print_width_in, print_height_in, template_png_paths
        FROM template_catalog
        WHERE UPPER(product_code) = ?
        """,
        [code_u],
    ).rows

    cache_dir = os.path.join(tempfile.gettempdir(), "tpl_cache", code_u)
    os.makedirs(cache_dir, exist_ok=True)

    results = []
    article_hint = ""
    default_canvas = [3000, 3600]

    for _, cat_name, colours_json, tones_json, w_in, h_in, tpl_json in rows:
        article_hint = str(cat_name or article_hint)
        try:
            tpl_list = json.loads(tpl_json) if tpl_json else []
        except Exception:
            tpl_list = []

        try:
            colours = json.loads(colours_json) if colours_json else []
        except Exception:
            colours = []

        try:
            tones = json.loads(tones_json) if tones_json else []
        except Exception:
            tones = []

        canvas_px = [
            max(300, int(float(w_in or 10.0) * 300)),
            max(300, int(float(h_in or 12.0) * 300)),
        ]
        default_canvas = canvas_px

        for idx, tpath in enumerate(tpl_list):
            tpath_str = str(tpath or "").strip()
            if not tpath_str:
                continue

            local_path = tpath_str
            if tpath_str.startswith(("http://", "https://")):
                fname = os.path.basename(tpath_str.split("?")[0]) or f"{code_u.lower()}_{idx}.png"
                if not fname.lower().endswith(".png"):
                    fname = f"{fname}.png"
                local_path = os.path.join(cache_dir, fname)
                if not os.path.exists(local_path):
                    try:
                        r_img = requests.get(tpath_str, timeout=30)
                        r_img.raise_for_status()
                        with open(local_path, "wb") as f_out:
                            f_out.write(r_img.content)
                    except Exception as e:
                        print(f"[{code_u}] Failed downloading template {tpath_str}: {e}")
                        continue

            if not os.path.exists(local_path):
                continue

            base_stem = os.path.splitext(os.path.basename(local_path))[0]
            label = colours[idx] if idx < len(colours) else base_stem
            tone = tones[idx] if idx < len(tones) else "dark"
            side = _infer_template_side(base_stem)
            results.append({
                "colour": label,
                "tone": tone,
                "side": side,
                "article_type": article_hint,
                "template_name": base_stem,
                "canvas_px": canvas_px,
                "template_path": local_path,
                "template_url": tpath_str if tpath_str.startswith(("http://", "https://")) else None,
            })

    if not results:
        cloud_items = fetch_cloudinary_templates_for_code(code_u)
        if cloud_items:
            print(f"[{code_u}] Loaded {len(cloud_items)} template(s) directly from Cloudinary folder templates/{code_u}/")
        for idx, item in enumerate(cloud_items):
            tpath_str = item["url"]
            fname = os.path.basename(tpath_str.split("?")[0]) or f"{code_u.lower()}_{idx}.png"
            if not fname.lower().endswith(".png"):
                fname = f"{fname}.png"
            local_path = os.path.join(cache_dir, fname)
            if not os.path.exists(local_path):
                try:
                    r_img = requests.get(tpath_str, timeout=30)
                    r_img.raise_for_status()
                    with open(local_path, "wb") as f_out:
                        f_out.write(r_img.content)
                except Exception as e:
                    print(f"[{code_u}] Failed downloading Cloudinary template {tpath_str}: {e}")
                    continue

            if not os.path.exists(local_path):
                continue

            base_stem = os.path.splitext(os.path.basename(local_path))[0]
            results.append({
                "colour": base_stem,
                "tone": "dark",
                "side": item["side"],
                "article_type": article_hint,
                "template_name": base_stem,
                "canvas_px": default_canvas,
                "template_path": local_path,
                "template_url": tpath_str,
            })

    return results


def ensure_brand_memory_schema(db_holder: dict) -> None:
    exec_with_reconnect(
        db_holder,
        """
        CREATE TABLE IF NOT EXISTS brand_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            winning_prompt TEXT NOT NULL,
            user_rating INTEGER DEFAULT 10,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    existing_cols = {
        str(r[1]).lower()
        for r in exec_with_reconnect(db_holder, "PRAGMA table_info(brand_memory)").rows
    }
    for col_name, col_type in (
        ("article_type", "TEXT"),
        ("print_method", "TEXT"),
        ("outcome", "TEXT"),
        ("feedback_note", "TEXT"),
        ("job_id", "TEXT"),
    ):
        if col_name not in existing_cols:
            exec_with_reconnect(db_holder, f"ALTER TABLE brand_memory ADD COLUMN {col_name} {col_type}")


def load_brand_memory_for_job(
    db_holder: dict,
    code_u: str,
    article_type: str,
    method: str,
) -> tuple[list[str], list[str]]:
    """Returns (approved_notes, avoid_notes) most relevant to this product/article/method."""
    try:
        ensure_brand_memory_schema(db_holder)
        rows = exec_with_reconnect(
            db_holder,
            """
            SELECT category, article_type, print_method, outcome, feedback_note
            FROM brand_memory
            WHERE feedback_note IS NOT NULL AND TRIM(feedback_note) != ''
            ORDER BY id DESC
            LIMIT 60
            """,
        ).rows
    except Exception as e:
        print(f"[worker] Skipping brand_memory lookup ({e})")
        return [], []

    art_l = str(article_type or "").lower()
    meth_l = str(method or "").lower()
    approved_scored: list[tuple[int, str]] = []
    avoid_scored: list[tuple[int, str]] = []
    seen: set[str] = set()

    for r_code, r_art, r_meth, r_out, r_note in rows:
        note = str(r_note or "").strip()
        if not note:
            continue
        key = f"{str(r_out or '').upper()}::{note.lower()}"
        if key in seen:
            continue
        seen.add(key)

        score = 0
        if str(r_code or "").upper() == code_u:
            score += 3
        if art_l and str(r_art or "").lower() == art_l:
            score += 2
        if meth_l and str(r_meth or "").lower() == meth_l:
            score += 1

        out_u = str(r_out or "APPROVED").upper()
        if out_u in ("REJECTED", "REGENERATE"):
            avoid_scored.append((score, f"[{out_u}] {note}"))
        else:
            approved_scored.append((score, note))

    approved_scored.sort(key=lambda x: -x[0])
    avoid_scored.sort(key=lambda x: -x[0])
    return [n for _, n in approved_scored[:5]], [n for _, n in avoid_scored[:6]]


def ensure_design_jobs_priority_column(db_holder: dict) -> None:
    try:
        cols = {
            str(r[1]).lower()
            for r in exec_with_reconnect(db_holder, "PRAGMA table_info(design_jobs)").rows
        }
        if "priority" not in cols:
            exec_with_reconnect(
                db_holder,
                "ALTER TABLE design_jobs ADD COLUMN priority INTEGER DEFAULT 0",
            )
        if "updated_at" not in cols:
            exec_with_reconnect(
                db_holder,
                "ALTER TABLE design_jobs ADD COLUMN updated_at TEXT",
            )
    except Exception as e:
        print(f"[worker] Skipping design_jobs column check ({e})")


def claim_next_job(db_holder: dict, target_job_id: str | None = None):
    """Claims exactly one READY_FOR_GPU job (prioritized first, then serial rowid) and marks it IN_PROGRESS."""
    ensure_design_jobs_priority_column(db_holder)
    target_id = str(target_job_id or os.environ.get("TARGET_JOB_ID", "")).strip()
    if target_id:
        rows = exec_with_reconnect(
            db_holder,
            """
            SELECT job_id, category, prompt, critique_notes, human_feedback
            FROM design_jobs
            WHERE job_id = ? AND status = 'READY_FOR_GPU'
            LIMIT 1
            """,
            [target_id],
        ).rows
    else:
        rows = exec_with_reconnect(
            db_holder,
            """
            SELECT job_id, category, prompt, critique_notes, human_feedback
            FROM design_jobs
            WHERE status = 'READY_FOR_GPU'
            ORDER BY
                CASE WHEN COALESCE(priority, 0) > 0 THEN 0 ELSE 1 END ASC,
                COALESCE(priority, 0) ASC,
                rowid ASC
            LIMIT 1
            """,
        ).rows
    if not rows:
        return None

    job_id, category, prompt, critique_notes, human_feedback = rows[0]
    exec_with_reconnect(
        db_holder,
        """
        UPDATE design_jobs
        SET status = 'IN_PROGRESS', priority = 0, updated_at = CURRENT_TIMESTAMP
        WHERE job_id = ? AND status = 'READY_FOR_GPU'
        """,
        [job_id],
    )
    check = exec_with_reconnect(
        db_holder,
        "SELECT status FROM design_jobs WHERE job_id = ?",
        [job_id],
    ).rows
    if not check or check[0][0] != "IN_PROGRESS":
        return None
    return job_id, category, prompt, critique_notes, human_feedback


def recover_stale_jobs(db_holder: dict, stale_minutes: int = 30) -> None:
    if stale_minutes <= 0:
        return
    try:
        ensure_design_jobs_priority_column(db_holder)
        exec_with_reconnect(
            db_holder,
            """
            UPDATE design_jobs
            SET status = 'READY_FOR_GPU', updated_at = CURRENT_TIMESTAMP
            WHERE status = 'IN_PROGRESS'
              AND (updated_at IS NULL OR datetime(updated_at) <= datetime('now', ?))
            """,
            [f"-{stale_minutes} minutes"],
        )
    except Exception as e:
        print(f"[worker] Skipping stale job recovery ({e})")


def is_design_pipeline_enabled(db_holder: dict) -> bool:
    """Return False only if admin_settings explicitly sets design_pipeline_enabled to 0/false/off."""
    try:
        rows = exec_with_reconnect(
            db_holder,
            "SELECT value FROM admin_settings WHERE key = 'design_pipeline_enabled' LIMIT 1",
        ).rows
        if not rows:
            return True
        val = str(rows[0][0] or "").strip().lower()
        return val not in ("0", "false", "off", "no")
    except Exception:
        return True


def load_brand_profile(db_holder: dict) -> dict:
    try:
        rows = exec_with_reconnect(
            db_holder,
            """
            SELECT brand_name, brand_motto, design_inspiration, target_audience,
                   clothing_types, color_palette_notes
            FROM brand_profile
            WHERE id = 1
            LIMIT 1
            """,
        ).rows
        if rows:
            r = rows[0]
            raw_motto = str(r[1] or "").strip()
            slogans = []
            if raw_motto.startswith("["):
                try:
                    slogans = [str(s).strip() for s in json.loads(raw_motto) if str(s).strip()]
                except Exception:
                    slogans = []
            elif raw_motto:
                slogans = [s.strip() for s in raw_motto.splitlines() if s.strip()]
            raw_insp = str(r[2] or "").strip()
            clusters = []
            try:
                c_rows = exec_with_reconnect(
                    db_holder,
                    "SELECT title, value FROM brand_design_clusters ORDER BY id ASC",
                ).rows
                for cr in c_rows or []:
                    t_val, v_val = str(cr[0] or "").strip(), str(cr[1] or "").strip()
                    if t_val or v_val:
                        clusters.append({"title": t_val, "value": v_val})
            except Exception:
                clusters = []
            if not clusters and raw_insp.startswith("["):
                try:
                    for c in json.loads(raw_insp):
                        if isinstance(c, dict) and (c.get("title") or c.get("value")):
                            clusters.append({"title": str(c.get("title") or "").strip(), "value": str(c.get("value") or "").strip()})
                except Exception:
                    clusters = []
            insp_summary = " | ".join(f"{c['title']}: {c['value']}" for c in clusters) if clusters else raw_insp
            return {
                "brand_name": str(r[0] or "").strip(),
                "brand_motto": " | ".join(slogans) if slogans else raw_motto,
                "brand_slogans": slogans,
                "design_inspiration": insp_summary,
                "design_clusters": clusters,
                "target_audience": str(r[3] or "").strip(),
                "clothing_types": str(r[4] or "").strip(),
                "color_palette_notes": str(r[5] or "").strip(),
            }
    except Exception:
        pass
    return {}


def load_brand_name(db_holder: dict) -> str:
    try:
        rows = exec_with_reconnect(
            db_holder,
            "SELECT value FROM admin_settings WHERE key = 'brand_name' LIMIT 1",
        ).rows
        if rows and rows[0][0]:
            return str(rows[0][0]).strip()
    except Exception:
        pass
    return ""


def load_inspiration_parts(max_images: int = 4) -> list:
    """Load reference images from Cloudinary brand_info/ and inspirations/ for Art Director review."""
    parts = []
    for prefix, limit in (("brand_info/", 2), ("inspirations/", max_images)):
        try:
            resp = cloudinary.api.resources(
                type="upload", resource_type="image", prefix=prefix, max_results=limit
            )
            for item in (resp.get("resources") or [])[:limit]:
                url = str(item.get("secure_url") or "").strip()
                if not url:
                    continue
                r = requests.get(url, timeout=20)
                r.raise_for_status()
                img = Image.open(io.BytesIO(r.content)).convert("RGB")
                img.thumbnail((640, 640), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=85)
                parts.append(types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg"))
        except Exception as e:
            print(f"[{prefix}] Could not load images: {e}")
    return parts


def run_part3_studio(target_job_id: str | None = None, progress_cb=None):
    def _notify(stage: str, message: str, **extra):
        if callable(progress_cb):
            try:
                progress_cb({"stage": stage, "message": message, **extra})
            except Exception:
                pass

    specs = {}
    if os.path.exists("product_specs.json"):
        with open("product_specs.json", "r") as f:
            specs = json.load(f)

    max_jobs = int(os.environ.get("MAX_JOBS_PER_RUN", "0"))
    pause_sec = float(os.environ.get("JOB_PAUSE_SEC", "1.0"))
    stale_minutes = int(os.environ.get("STALE_JOB_MINUTES", "30"))

    db_holder = {"client": get_db_client()}
    try:
        gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        brand_profile = load_brand_profile(db_holder)
        brand_name = brand_profile.get("brand_name") or load_brand_name(db_holder)
        inspiration_parts = load_inspiration_parts(max_images=4)
        if inspiration_parts or brand_name:
            print(f"[brand_info] Loaded brand='{brand_name}', {len(inspiration_parts)} brand/inspiration reference(s) for Art Director.")
        processed = 0
        recover_stale_jobs(db_holder, stale_minutes=stale_minutes)

        while True:
            if not is_design_pipeline_enabled(db_holder):
                print("[pipeline] Design pipeline switch is OFF. Stopping cleanly before claiming any new job.")
                _notify("pipeline_off", "Pipeline switch is OFF. Stopped cleanly.")
                break

            if max_jobs > 0 and processed >= max_jobs:
                print(f"Reached MAX_JOBS_PER_RUN={max_jobs}; stopping queue.")
                _notify("idle", f"Reached MAX_JOBS_PER_RUN={max_jobs}.")
                break

            claimed = claim_next_job(db_holder, target_job_id=target_job_id)
            if not claimed:
                print("No more READY_FOR_GPU jobs waiting in Turso SQL.")
                _notify("idle", "No more READY_FOR_GPU jobs waiting.")
                break

            job_id, category, raw_prompt, existing_notes, existing_human_fb = claimed
            current_brief, job_meta = parse_job_prompt(raw_prompt)
            human_feedback = extract_human_feedback(raw_prompt, existing_notes, existing_human_fb)
            print(f"\n--- Claimed single job: {job_id} [{category}] ---")
            _notify(
                "claimed",
                f"Claimed {job_id} [{category}]",
                job_id=job_id,
                category=str(category or ""),
                target_colour=str(job_meta.get("target_colour") or ""),
            )
            if human_feedback:
                print(f"[{job_id}] Applying human review feedback: {human_feedback}")

            cat_templates = get_templates_for_category(db_holder, category, specs)
            target_colour = _clean_slug(str(job_meta.get("target_colour") or ""))
            if cat_templates and target_colour and target_colour != "default":
                matched_templates = [
                    t for t in cat_templates
                    if target_colour in _clean_slug(t.get("colour", ""))
                    or f"_{target_colour}_" in _clean_slug(t.get("template_name", ""))
                ]
                if matched_templates:
                    cat_templates = matched_templates
                    print(f"[{job_id}] Filtered templates to target colour '{target_colour}' ({len(cat_templates)} file(s)).")
            spec_method = specs.get(str(category).upper(), {}).get("print_method", "dtf")
            method = detect_print_method(category, raw_prompt, default=spec_method)
            code_u_mem = str(category or "").upper().strip()
            article_mem = str(job_meta.get("article_type") or (cat_templates[0].get("article_type") if cat_templates else "") or "")
            learned_approved, learned_avoid = load_brand_memory_for_job(
                db_holder, code_u_mem, article_mem, method
            )
            if learned_approved or learned_avoid:
                print(
                    f"[{job_id}] Applying brand_memory: "
                    f"{len(learned_approved)} approved preference(s), {len(learned_avoid)} rule(s) to avoid."
                )
            canvas_px = (
                cat_templates[0]["canvas_px"]
                if cat_templates
                else specs.get(str(category).upper(), {}).get("canvas_px", [3000, 3600])
            )

            best_image = None
            best_score = 0
            critique_notes = ""
            attempts = 0
            hit_402 = False

            while best_score < 9 and attempts < 3:
                attempts += 1
                print(f"[{job_id} | {category} | {method}] Attempt {attempts}/3 generating...")
                _notify(
                    "generating",
                    f"Generating {method.upper()} artwork (Attempt {attempts}/3)",
                    job_id=job_id,
                    attempt=attempts,
                )
                try:
                    raw_img = generate_raw_image(current_brief, method, human_feedback=human_feedback)
                except Exception as e:
                    print(f"Generation error on attempt {attempts}: {e}")
                    if is_payment_error(e):
                        hit_402 = True
                        break
                    continue

                img_bytes = io.BytesIO()
                raw_img.save(img_bytes, format="PNG")
                _notify(
                    "reviewing",
                    f"Art Director reviewing artwork (Attempt {attempts}/3)",
                    job_id=job_id,
                    attempt=attempts,
                )

                feedback_block = (
                    f"\n                HUMAN REVIEWER FEEDBACK TO CHECK:\n                {human_feedback}\n"
                    if human_feedback
                    else ""
                )
                memory_lines = []
                if learned_approved:
                    memory_lines.append("PAST APPROVED BRAND PREFERENCES TO HONOR:")
                    memory_lines.extend(f"- {m}" for m in learned_approved)
                if learned_avoid:
                    memory_lines.append("PAST REJECTED / REGENERATE MISTAKES — STRICTLY AVOID (score <= 5 if repeated):")
                    memory_lines.extend(f"- {m}" for m in learned_avoid)
                memory_block = ("\n                " + "\n                ".join(memory_lines) + "\n") if memory_lines else ""
                clusters = brand_profile.get("design_clusters") or []
                active_cluster = job_meta.get("design_cluster")
                if not active_cluster and clusters:
                    active_cluster = clusters[processed % len(clusters)]
                include_logo = job_meta.get("include_brand_logo")
                if include_logo is None:
                    include_logo = (processed % 3) != 2
                logo_text = brand_name or "DEX//"
                profile_lines = []
                if brand_name:
                    profile_lines.append(f"Brand Name: {brand_name}")
                if brand_profile.get("brand_motto"):
                    profile_lines.append(f"Brand Motto: {brand_profile['brand_motto']}")
                if active_cluster and (active_cluster.get("title") or active_cluster.get("value")):
                    profile_lines.append(
                        f"Assigned Design Cluster for this job: {active_cluster.get('title', '')} — {active_cluster.get('value', '')}"
                    )
                elif brand_profile.get("design_inspiration"):
                    profile_lines.append(f"Design Inspiration: {brand_profile['design_inspiration']}")
                if brand_profile.get("target_audience"):
                    profile_lines.append(f"Target Audience: {brand_profile['target_audience']}")
                if brand_profile.get("clothing_types"):
                    profile_lines.append(f"Clothing Categories: {brand_profile['clothing_types']}")
                if brand_profile.get("color_palette_notes"):
                    profile_lines.append(f"Palette Notes: {brand_profile['color_palette_notes']}")
                profile_txt = ("\n                " + "\n                ".join(profile_lines) + "\n") if profile_lines else "\n"
                if include_logo:
                    logo_rule_block = (
                        f"\n                MANDATORY BRAND LOGO PRESERVATION (THIS JOB REQUIRES THE LOGO):\n"
                        f"                - The artwork MUST include the exact brand logo \"{logo_text}\" cleanly integrated so it looks sharp and represents the brand properly.\n"
                        f"                - NEVER allow any change to the logo's spelling, words, characters, or design (exact characters: \"{' '.join(list(logo_text))}\").\n"
                        f"                - All characters of \"{logo_text}\" MUST have uniform, crisp, high-contrast visibility (NEVER half-dark/half-faded or broken).\n"
                        f"                - If \"{logo_text}\" is missing, misspelled, distorted, unevenly colored, or missing any character (such as \"//\"), score <= 5 and in 'improved_prompt' explicitly command rendering the exact text \"{logo_text}\" in uniform bold geometric stencil lettering matching the attached brand_info/ logo.\n"
                    )
                else:
                    logo_rule_block = (
                        f"\n                LOGO-FREE DESIGN SLOT (1 OF 3): Use the brand_info/ logo and inspirations/ purely for aesthetic inspiration; this design should NOT include the \"{logo_text}\" logo text/mark.\n"
                    )
                inspiration_block = (
                    "\n                BRAND IDENTITY & INSPIRATION BENCHMARK (CRITICAL):"
                    + profile_txt
                    + "                The additional reference images attached are from the brand's Cloudinary 'brand_info/' (logo) and 'inspirations/' folders.\n"
                    "                Compare the generated artwork against them. Award 9 or 10 ONLY if it matches that same\n"
                    "                premium streetwear polish, bold geometric/typography attitude, and strong visual hierarchy; score <= 6 if it looks\n"
                    "                cheap, generic, or clip-art-like, and write an improved_prompt toward the brand & inspiration standard.\n"
                    + logo_rule_block
                    if (inspiration_parts or profile_lines)
                    else logo_rule_block
                )
                eval_prompt = f"""
                You are the Art Director verifying a standalone streetwear {method.upper()} print-artwork graphic for {category}.
                CRITICAL AUTOMATIC REJECTION:
                Set contains_garment_or_mockup = true and score <= 4 if ANY garment, clothing item, t-shirt,
                hoodie, sweatshirt, pants, trousers, joggers, shorts, sleeve, collar, hood, pocket, hanger,
                mannequin, human model, person, body, fabric fold, or product mockup appears anywhere in the image.
                The image MUST contain ONLY the isolated flat graphic artwork floating on a pure plain white background.
{feedback_block}{memory_block}{inspiration_block}
                Score 1 to 10. Award 9 or 10 ONLY if:
                1. contains_garment_or_mockup is false (zero garment/mockup/model/hanger silhouette).
                2. Edges are crisp and solid (no blurry glow, soft mist, or faint noise).
                3. Shapes/lines are clear, print-ready, maintain balanced golden ratio (1:1.618) proportions, and are centered on a plain white background with clean margins.
                4. TEXT & SPELLING INTEGRITY (CRITICAL): Inspect EVERY word, slogan, and number letter-by-letter. ZERO garbled, nonsense, or misspelled words (e.g., 'LARDIES' or mangled letters). If ANY text is garbled or misspelled, score <= 4 and fix the exact wording in 'improved_prompt'.
                5. Any human reviewer feedback and past brand_memory rules above are satisfied (no repeated past mistakes).
                6. The design reflects the brand's motto, identity, target audience, and design inspiration above.
                In 'notes', explicitly explain your rating out of 10 in terms of how well the artwork matches the brand's motto, information, and visual quality standard (along with any technical/print issues).
                If score < 9, provide an improved_prompt describing ONLY the standalone graphic artwork
                with zero garment, clothing, mockup, model, hanger, sleeve, or collar wording.
                """

                try:
                    review = review_with_retry(
                        gemini,
                        [
                            types.Part.from_bytes(data=img_bytes.getvalue(), mime_type="image/png"),
                            *inspiration_parts,
                            eval_prompt,
                        ],
                        types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema={
                                "type": "OBJECT",
                                "properties": {
                                    "score": {"type": "INTEGER"},
                                    "contains_garment_or_mockup": {"type": "BOOLEAN"},
                                    "notes": {"type": "STRING"},
                                    "improved_prompt": {"type": "STRING"},
                                },
                                "required": [
                                    "score",
                                    "contains_garment_or_mockup",
                                    "notes",
                                    "improved_prompt",
                                ],
                            },
                        ),
                    )
                except Exception as rev_err:
                    print(f"[{job_id}] Review error on attempt {attempts}: {rev_err}")
                    continue
                verdict = json.loads(review.text)
                score = int(verdict["score"])
                has_garment = bool(verdict.get("contains_garment_or_mockup", False))
                if has_garment and score > 4:
                    score = 4
                critique_notes = verdict["notes"]
                if has_garment:
                    critique_notes = f"[GARMENT/MOCKUP DETECTED] {critique_notes}"
                print(f"Art Director Verification Score: {score}/10 — {critique_notes}")
                _notify(
                    "scored",
                    f"Art Director Score: {score}/10 (Attempt {attempts}/3)",
                    job_id=job_id,
                    attempt=attempts,
                    score=score,
                )

                if score >= best_score:
                    best_score = score
                    best_image = raw_img

                if score < 9:
                    revised = _strip_garment_phrasing(verdict["improved_prompt"])
                    if revised:
                        current_brief = revised

            if hit_402:
                exec_with_reconnect(
                    db_holder,
                    """
                    UPDATE design_jobs
                    SET status = 'READY_FOR_GPU', critique_notes = ?
                    WHERE job_id = ?
                    """,
                    ["Paused due to 402 Payment Required from image provider", job_id],
                )
                print("Stopping sequential queue immediately due to 402 Payment Required.")
                break

            if best_image is None:
                exec_with_reconnect(
                    db_holder,
                    """
                    UPDATE design_jobs
                    SET status = 'READY_FOR_GPU', attempt_count = ?, critique_notes = ?
                    WHERE job_id = ?
                    """,
                    [attempts, "Image API error across all attempts", job_id],
                )
                print(f"Released {job_id} back to READY_FOR_GPU after API errors.")
                continue

            _notify("cutout", "Removing background & preparing 300 DPI PNG", job_id=job_id)
            rgba = best_image.convert("RGBA")
            arr = np.array(rgba, dtype=np.uint8)
            rgb = arr[:, :, :3].astype(np.int16)
            lum = rgb.mean(axis=2)
            sat = rgb.max(axis=2) - rgb.min(axis=2)
            border_mask = np.zeros(lum.shape, dtype=bool)
            border_mask[0, :] = True
            border_mask[-1, :] = True
            border_mask[:, 0] = True
            border_mask[:, -1] = True
            is_white = (lum >= 225) & (sat <= 28)
            white_border_ratio = float(is_white[border_mask].mean())

            if white_border_ratio >= 0.70:
                labeled, _ = ndimage.label(is_white)
                border_labels = set(np.unique(labeled[border_mask])) - {0}
                outer_bg = np.isin(labeled, list(border_labels))
                near_edge = ndimage.binary_dilation(outer_bg, iterations=1) & ~outer_bg
                alpha_arr = np.full(lum.shape, 255, dtype=np.uint8)
                alpha_arr[outer_bg] = 0
                soft_mask = near_edge & (lum >= 200) & (sat <= 32)
                alpha_arr[soft_mask] = np.clip((240.0 - lum[soft_mask]) / 40.0 * 255.0, 0, 255).astype(np.uint8)
                arr[:, :, 3] = alpha_arr
                cutout = Image.fromarray(arr, mode="RGBA")
            else:
                cutout = remove(rgba)
                alpha = cutout.getchannel("A").point(lambda a: 255 if a > 180 else 0)
                cutout.putalpha(alpha)

            bbox = cutout.getbbox()
            if bbox:
                cutout = cutout.crop(bbox)

            max_w, max_h = canvas_px
            cutout.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)

            png_buf = io.BytesIO()
            cutout.save(png_buf, format="PNG", dpi=(300, 300))
            png_buf.seek(0)

            _notify("uploading", "Uploading print PNG & pasting mockups", job_id=job_id)

            code_u = re.sub(r"[^A-Z0-9_-]+", "_", str(category or "").upper().strip()).strip("_") or "GENERAL"
            design_folder = f"designs/{code_u}"
            print_upload = cloudinary.uploader.upload(
                png_buf,
                folder=design_folder,
                asset_folder=design_folder,
                public_id=job_id,
                overwrite=True,
                resource_type="image",
                format="png",
            )
            print_url = print_upload["secure_url"]
            print(f"[{job_id}] Uploaded design ({design_folder}/{job_id}): {print_url}")

            mockup_urls = {}
            mockup_folder = f"mockups/{code_u}"
            if not cat_templates:
                print(
                    f"[{code_u}] No template image found in template_catalog or Cloudinary "
                    f"folder templates/{code_u}/; mockup skipped."
                )

            for idx, item in enumerate(cat_templates):
                tpath = item["template_path"]
                colour_name = str(item["colour"] or f"template_{idx}").strip()
                side = item.get("side", "front")
                template_name = item.get("template_name", colour_name)
                if tpath and os.path.exists(tpath):
                    base = Image.open(tpath).convert("RGBA")
                    box_coords = resolve_placement_box(
                        base.width,
                        base.height,
                        code_u,
                        item.get("article_type", job_meta.get("article_type", "")),
                        side,
                        template_name,
                        specs,
                    )
                    composited = paste_artwork_on_template(base, cutout, box_coords)

                    mock_buf = io.BytesIO()
                    composited.convert("RGB").save(mock_buf, format="JPEG", quality=92)
                    mock_buf.seek(0)
                    safe_key = _clean_slug(f"{colour_name}_{side}") or f"mockup_{idx}"
                    mock_pid = f"{job_id}_{safe_key}"
                    mock_upload = cloudinary.uploader.upload(
                        mock_buf,
                        folder=mockup_folder,
                        asset_folder=mockup_folder,
                        public_id=mock_pid,
                        overwrite=True,
                        resource_type="image",
                        format="jpg",
                    )
                    mockup_label = f"{colour_name}_{side}" if f"_{side}" not in colour_name.lower() else colour_name
                    mockup_urls[mockup_label] = mock_upload["secure_url"]
                    print(
                        f"[{job_id}] Pasted mockup ({mockup_folder}/{mock_pid}, box={box_coords}): "
                        f"{mock_upload['secure_url']}"
                    )

            result_payload = json.dumps({
                "print_file": print_url,
                "mockups": mockup_urls,
            })

            if job_meta.get("_is_json"):
                updated_meta = {k: v for k, v in job_meta.items() if k != "_is_json"}
                updated_meta["print_method"] = method
                updated_meta["graphic_brief"] = current_brief
                if human_feedback:
                    updated_meta["last_human_feedback"] = human_feedback
                    updated_meta.pop("human_feedback", None)
                saved_prompt = json.dumps(updated_meta)
            else:
                saved_prompt = current_brief

            # Update DB and confirm completion BEFORE looping to the next job
            exec_with_reconnect(
                db_holder,
                """
                UPDATE design_jobs
                SET prompt = ?, image_url = ?, art_director_score = ?,
                    critique_notes = ?, attempt_count = ?, status = 'AWAITING_HUMAN',
                    updated_at = CURRENT_TIMESTAMP
                WHERE job_id = ?
                """,
                [saved_prompt, result_payload, best_score, critique_notes, attempts, job_id],
            )
            processed += 1
            print(f"Completed & updated {job_id} -> AWAITING_HUMAN ({len(mockup_urls)} mockup(s)).")
            _notify(
                "completed",
                f"Completed {job_id} -> AWAITING_HUMAN ({len(mockup_urls)} mockup(s))",
                job_id=job_id,
                score=best_score,
                mockups=len(mockup_urls),
            )

            if target_job_id:
                break

            if pause_sec > 0:
                time.sleep(pause_sec)
    finally:
        try:
            db_holder["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    run_part3_studio()
