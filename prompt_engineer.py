import os
import io
import json
import re
import time
import uuid
import requests
import cloudinary
import cloudinary.api
import libsql_client
from PIL import Image
from google import genai
from google.genai import errors, types

MODELS_TO_TRY = [
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
]

ALLOWED_PRINT_METHODS = ("dtf", "dtg", "puff", "embroidery")

ARTICLE_VALID_PLACEMENTS = {
    "oversized_tshirt": ["front", "back", "both", "left_chest"],
    "tshirt": ["front", "back", "both", "left_chest"],
    "polo_tshirt": ["front", "back", "both", "left_chest"],
    "hoodie": ["front", "back", "both", "left_chest"],
    "sweatshirt": ["front", "back", "both", "left_chest"],
    "joggers": ["left_leg", "right_leg", "both_legs", "front", "back"],
    "pants": ["left_leg", "right_leg", "both_legs", "front", "back"],
    "shorts": ["left_leg", "right_leg", "both_legs", "front", "back"],
    "cap": ["front", "side", "back"],
    "beanie": ["front", "side"],
    "tote_bag": ["front", "back", "both"],
}

NON_APPAREL_KEYWORDS = (
    "jewellery",
    "jewelry",
    "necklace",
    "bracelet",
    "earring",
    "pendant",
    "ring",
    "makeup pouch",
    "cosmetic pouch",
    "pouch",
    "mug",
    "coaster",
    "phone case",
    "keychain",
    "notebook",
    "poster",
    "sticker",
    "bottle",
    "pillow",
    "cushion",
    "mousepad",
)

_METADATA_KEY_RE = re.compile(
    r"^\s*(product\s*id|code|product[_\s]*code|article|article[_\s]*type|category|"
    r"colours?|colors?|sizes?|print|print[_\s]*method|side|placements?|"
    r"scale|size[_\s]*and[_\s]*scale|contrast|contrast[_\s]*colou?rs|"
    r"template[_\s]*urls?|urls?|design[_\s]*title)\s*:",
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


def is_apparel_item(category_name: str) -> bool:
    low = str(category_name or "").lower()
    if any(re.search(rf"\b{re.escape(kw)}\b", low) for kw in NON_APPAREL_KEYWORDS):
        return False
    return True


def infer_article_type(category_name: str) -> str:
    low = str(category_name or "").lower()
    if "oversized" in low or "acid wash" in low or "acid-wash" in low:
        return "oversized_tshirt"
    if "hoodie" in low:
        return "hoodie"
    if "sweatshirt" in low or "fleece" in low:
        return "sweatshirt"
    if "polo" in low:
        return "polo_tshirt"
    if "jogger" in low:
        return "joggers"
    if "trouser" in low or re.search(r"\bpants?\b", low):
        return "pants"
    if "short" in low:
        return "shorts"
    if "beanie" in low:
        return "beanie"
    if re.search(r"\b(cap|caps|hat|hats)\b", low):
        return "cap"
    if "tote" in low:
        return "tote_bag"
    if "t-shirt" in low or "tshirt" in low or re.search(r"\btee\b", low) or "shirt" in low:
        return "tshirt"
    return re.sub(r"[^a-z0-9]+", "_", low.split("|")[0]).strip("_") or "apparel"


def _normalize_print_method_token(raw_method: str) -> str | None:
    low = str(raw_method or "").strip().lower()
    if not low:
        return None
    if re.search(r"(?:^|[^a-z0-9])(embroidery|embroidered|satin[\s_-]+stitch)(?:$|[^a-z0-9])", low):
        return "embroidery"
    if re.search(r"(?:^|[^a-z0-9])(puff|puff[\s_-]+print|3d[\s_-]+puff)(?:$|[^a-z0-9])", low):
        return "puff"
    if re.search(r"(?:^|[^a-z0-9])(dtg|direct[\s_-]+to[\s_-]+garment)(?:$|[^a-z0-9])", low):
        return "dtg"
    if re.search(r"(?:^|[^a-z0-9])(dtf|direct[\s_-]+to[\s_-]+film)(?:$|[^a-z0-9])", low):
        return "dtf"
    return None


def filter_supported_print_types(raw_types: list) -> list[str]:
    result = []
    for t in raw_types or []:
        norm = _normalize_print_method_token(str(t))
        if norm and norm not in result:
            result.append(norm)
    return result or ["dtf"]


def normalize_print_method(raw_method: str, available_types: list[str]) -> str:
    allowed = filter_supported_print_types(available_types)
    chosen = _normalize_print_method_token(raw_method)
    if chosen and chosen in allowed:
        return chosen
    if chosen and chosen in ALLOWED_PRINT_METHODS:
        return chosen
    return allowed[0]


def normalize_placements(raw_placements, article_type: str, default_side: str = "front") -> list[str]:
    valid_zones = ARTICLE_VALID_PLACEMENTS.get(article_type, ["front", "back", "both"])
    items = raw_placements if isinstance(raw_placements, list) else [raw_placements]
    cleaned = []
    for item in items:
        token = re.sub(r"[^a-z0-9]+", "_", str(item or "").strip().lower()).strip("_")
        if token in ("both_sides", "front_and_back", "front_back"):
            token = "both"
        elif token in ("left_chest_pocket", "pocket", "chest"):
            token = "left_chest"
        elif token in ("left_thigh", "thigh_left"):
            token = "left_leg"
        elif token in ("right_thigh", "thigh_right"):
            token = "right_leg"
        if token in valid_zones and token not in cleaned:
            cleaned.append(token)

    if not cleaned:
        fallback = re.sub(r"[^a-z0-9]+", "_", str(default_side or "front").strip().lower()).strip("_")
        if fallback == "both_sides":
            fallback = "both"
        cleaned = [fallback if fallback in valid_zones else valid_zones[0]]

    return cleaned


def sanitize_graphic_brief(brief: str) -> str:
    """Strips metadata fragments and any garment/mockup phrasing from a graphic brief."""
    kept = []
    for segment in str(brief or "").split("|"):
        seg = segment.strip()
        if seg and not _METADATA_KEY_RE.match(seg):
            kept.append(seg)
    text = ", ".join(kept) if kept else str(brief or "")
    for pat in _GARMENT_PHRASE_PATTERNS:
        text = pat.sub("", text)
    text = re.sub(r"\s*,\s*,+", ", ", text)
    text = re.sub(r"\s+([,;:.])", r"\1", text)
    text = re.sub(r"\s{2,}", " ", text)
    text = re.sub(r"(?:^[\s,;:\-|]+|[\s,;:\-|]+$)", "", text)
    return text.strip()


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
            print(f"[Turso] {msg} on attempt {attempt}/{retries}; reconnecting...")
            try:
                db_holder["client"].close()
            except Exception:
                pass
            time.sleep(min(10, 1.5 * attempt))
            db_holder["client"] = get_db_client()


LIGHT_FABRIC_COLOURS = {
    "white", "cream", "off_white", "offwhite", "ivory", "beige", "sand", "khaki",
    "light_grey", "ash_grey", "heather_grey", "yellow", "mustard", "butter",
    "baby_blue", "sky_blue", "mint", "lavender", "pastel_pink", "pink", "peach",
    "orange", "coral", "lime",
}


def _infer_tone_for_colour(colour: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(colour or "").lower()).strip("_")
    if slug in LIGHT_FABRIC_COLOURS or any(k in slug for k in ("white", "cream", "ivory", "beige", "pastel", "light_", "mint", "sky")):
        return "light"
    return "dark"


def infer_colour_and_tone_from_urls(
    code_u: str,
    tpl_urls: list[str],
    available_colours: list[str],
    fabric_tones: list[str],
) -> list[dict]:
    """Group template URLs by garment colour (e.g. ub08_black_front.png -> 'black')."""
    code_l = code_u.lower()
    grouped: dict[str, list[str]] = {}

    for url in tpl_urls:
        fname = os.path.basename(str(url).split("?")[0]).lower()
        stem = os.path.splitext(fname)[0]
        parts = [p for p in re.split(r"[_\-\s]+", stem) if p]
        if parts and parts[0] == code_l:
            parts = parts[1:]
        if parts and parts[-1] in ("front", "back", "side", "left", "right", "sleeve", "hood", "pocket"):
            parts = parts[:-1]
        colour = "_".join(parts) if parts else "default"
        grouped.setdefault(colour, []).append(str(url))

    if not grouped:
        if available_colours:
            out = []
            for idx, col in enumerate(available_colours):
                col_slug = re.sub(r"[^a-z0-9]+", "_", str(col).lower()).strip("_") or "default"
                tone = str(fabric_tones[idx]).lower() if idx < len(fabric_tones) else _infer_tone_for_colour(col_slug)
                out.append({"target_colour": col_slug, "fabric_tone": tone, "template_urls": []})
            return out
        return [{"target_colour": "default", "fabric_tone": "dark", "template_urls": []}]

    tone_by_col = {}
    for idx, col in enumerate(available_colours):
        col_slug = re.sub(r"[^a-z0-9]+", "_", str(col).lower()).strip("_")
        if col_slug and idx < len(fabric_tones):
            tone_by_col[col_slug] = str(fabric_tones[idx]).lower()

    results = []
    for col in sorted(grouped.keys()):
        tone = tone_by_col.get(col) or _infer_tone_for_colour(col)
        results.append({
            "target_colour": col,
            "fabric_tone": tone,
            "template_urls": grouped[col],
        })
    return results


def parse_template_catalog(db_holder: dict) -> list:
    rows = exec_with_reconnect(
        db_holder,
        """
        SELECT product_id, product_code, category_name, available_sizes,
               available_colours, fabric_tones, available_print_types,
               print_side, print_width_in, print_height_in, template_png_paths, base_price
        FROM template_catalog
        ORDER BY product_id ASC
        """,
    ).rows

    parsed_items = []
    for r in rows:
        def safe_list(val):
            if isinstance(val, list):
                return val
            try:
                res = json.loads(val) if val else []
                return res if isinstance(res, list) else []
            except Exception:
                return []

        code_u = str(r[1] or "").upper()
        category_name = str(r[2] or "").strip()
        if not is_apparel_item(category_name):
            print(f"[skip non-apparel] {code_u} ({category_name})")
            continue

        article_type = infer_article_type(category_name)
        valid_placements = ARTICLE_VALID_PLACEMENTS.get(article_type, ["front", "back", "both"])
        supported_prints = filter_supported_print_types(safe_list(r[6]))
        # Use only the Cloudinary URLs saved by template_assets_sync.py
        tpl_urls = [str(u).strip() for u in safe_list(r[10]) if str(u).strip()]

        parsed_items.append({
            "product_id": r[0],
            "product_code": code_u,
            "category_name": category_name,
            "article_type": article_type,
            "available_sizes": safe_list(r[3]),
            "available_colours": safe_list(r[4]),
            "fabric_tones": safe_list(r[5]),
            "available_print_types": supported_prints,
            "valid_placements": valid_placements,
            "print_side": r[7] or valid_placements[0],
            "print_width_in": r[8] or 10.0,
            "print_height_in": r[9] or 12.0,
            "template_png_paths": tpl_urls,
            "base_price": r[11] or 0,
        })
    return parsed_items


def load_brand_profile(db_holder: dict) -> dict:
    """Load brand motto, inspiration, audience, clothing categories, and palette notes from brand_profile."""
    try:
        rows = exec_with_reconnect(
            db_holder,
            """
            SELECT brand_name, brand_motto, design_inspiration, target_audience,
                   clothing_types, print_methods, color_palette_notes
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
                "print_methods": str(r[5] or "").strip(),
                "color_palette_notes": str(r[6] or "").strip(),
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


def load_inspiration_parts(max_images: int = 6) -> list:
    """Load reference images from Cloudinary brand_info/ and inspirations/ as Gemini Parts."""
    cname = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    akey = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    asec = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cname and akey and asec):
        return []
    cloudinary.config(cloud_name=cname, api_key=akey, api_secret=asec, secure=True)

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
                img.thumbnail((768, 768), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=85)
                parts.append(types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg"))
        except Exception as e:
            print(f"[{prefix}] Could not load images: {e}")
    return parts


def generate_with_retry(client, contents, config: types.GenerateContentConfig):
    last_err = None
    for model_name in MODELS_TO_TRY:
        for attempt in range(1, 5):
            try:
                return client.models.generate_content(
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
                    sleep_s = min(30, 2 ** attempt)
                    print(
                        f"[{model_name}] HTTP {e.code} on attempt {attempt}/4; "
                        f"retrying in {sleep_s}s..."
                    )
                    time.sleep(sleep_s)
                    continue
                raise
        print(f"[{model_name}] exhausted retries; trying next fallback model.")
    if last_err is not None:
        raise last_err
    raise RuntimeError("All Gemini models failed without returning an API error.")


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


def load_brand_memory(db_holder: dict) -> tuple[list[dict], list[dict]]:
    ensure_brand_memory_schema(db_holder)
    rows = exec_with_reconnect(
        db_holder,
        """
        SELECT category, winning_prompt, user_rating, article_type, print_method, outcome, feedback_note
        FROM brand_memory
        ORDER BY id DESC
        LIMIT 40
        """,
    ).rows

    winners: list[dict] = []
    mistakes: list[dict] = []
    for category, winning_prompt, rating, article_type, print_method, outcome, feedback_note in rows:
        out_u = str(outcome or "APPROVED").upper()
        entry = {
            "category": category,
            "article_type": article_type or "",
            "print_method": print_method or "",
            "graphic_brief": winning_prompt,
            "feedback_note": feedback_note or "",
            "outcome": out_u,
            "user_rating": rating,
        }
        if out_u in ("REJECTED", "REGENERATE"):
            if len(mistakes) < 20:
                mistakes.append(entry)
        else:
            if len(winners) < 15:
                winners.append(entry)
    return winners, mistakes


def run_art_director():
    db_holder = {"client": get_db_client()}
    try:
        catalog_items = parse_template_catalog(db_holder)
        if not catalog_items:
            print("No items found in template_catalog. Run catalog_sync.py first.")
            return

        trend_res = exec_with_reconnect(
            db_holder,
            "SELECT id, target_drop_date, festival_or_season, viral_keywords FROM trends_raw WHERE status = 'NEW' ORDER BY id DESC LIMIT 1",
        )
        if not trend_res.rows:
            trend_res = exec_with_reconnect(
                db_holder,
                "SELECT id, target_drop_date, festival_or_season, viral_keywords FROM trends_raw ORDER BY id DESC LIMIT 1",
            )
        if not trend_res.rows:
            print("No trends found in Turso SQL. Run scraper.py first.")
            return

        trend_id, target_date, season_name, viral_keywords = trend_res.rows[0]

        existing_jobs = exec_with_reconnect(
            db_holder,
            "SELECT UPPER(category), prompt FROM design_jobs WHERE trend_id = ?",
            [trend_id],
        ).rows
        already_assigned: set[tuple[str, str]] = set()
        for cat_val, prompt_raw in existing_jobs:
            if not cat_val:
                continue
            t_col = "default"
            try:
                p_obj = json.loads(prompt_raw) if isinstance(prompt_raw, str) and prompt_raw.strip().startswith("{") else {}
                if isinstance(p_obj, dict) and p_obj.get("target_colour"):
                    t_col = str(p_obj["target_colour"]).lower().strip()
            except Exception:
                pass
            already_assigned.add((str(cat_val).upper(), t_col))

        past_winners, past_mistakes = load_brand_memory(db_holder)
        brand_profile = load_brand_profile(db_holder)
        brand_name = brand_profile.get("brand_name") or load_brand_name(db_holder)
        inspiration_parts = load_inspiration_parts(max_images=6)
        print(
            f"Loaded brand_memory: {len(past_winners)} approved preference(s), "
            f"{len(past_mistakes)} rejection/correction rule(s), "
            f"{len(inspiration_parts)} brand_info/inspiration image(s)"
            + (f" [brand={brand_name}]" if brand_name else "")
        )

        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        system_prompt = """
        You are the Lead Streetwear Print-Artwork Art Director for an Indian apparel brand on Qikink.
        Parse 'template_catalog_items' carefully. Each item includes product_id, product_code
        (e.g., UV57, UC22), category_name, article_type, available_sizes, available_colours,
        fabric_tones, available_print_types (subset of dtf, dtg, puff, embroidery), valid_placements,
        print_side, print_width_in x print_height_in, and template_png_paths (Cloudinary URLs).

        SELF-LEARNING BRAND MEMORY (CRITICAL):
        - Review 'past_approved_winners': match the winning visual style, contrast, typography clarity,
          and every user preference recorded in their 'feedback_note', especially when designing the same
          product_code, article_type, or print_method.
        - Review 'past_mistakes_to_avoid': NEVER repeat ANY flaw, rejected motif, contrast issue, typo
          risk, or cause listed in a REJECTED or REGENERATE 'feedback_note', especially for similar
          product_code, article_type, or print_method items.

        Strictly separate garment/production metadata from the image-generation brief.
        CRITICAL PER-COLOUR CUSTOMIZATION:
        Each item in 'template_catalog_items' represents ONE specific (product_code, target_colour)
        variant with its 'fabric_tone' ('light' or 'dark') and that colour's front/back 'template_png_paths'.
        You MUST customize 'contrast_colours' and 'graphic_brief' specifically for that 'target_colour'
        and 'fabric_tone':
        - On 'dark' fabrics (e.g., black, navy, charcoal, maroon, forest_green): use bright, high-luminance
          ink/thread palettes (off-white, cream, electric cyan, acid lime, burnt orange, gold, crimson) that
          pop cleanly on dark fabric without muddy dark-on-dark regions.
        - On 'light' fabrics (e.g., white, cream, beige, sky_blue, pastel_pink): use rich, deep, saturated
          ink/thread palettes (jet black, deep navy, forest green, burgundy, cobalt, charcoal) that hold crisp
          contrast on light fabric without washed-out white-on-white areas.
        - Vary motifs, typography treatments, or accent palettes across colours of the same product_code so
          each colourway feels intentionally tailored rather than an identical copy.
        - GOLDEN RATIO COMPOSITION (MANDATORY): Every 'graphic_brief' MUST explicitly maintain the
          golden ratio (1:1.618) in its layout, element scaling, spacing, and visual focal hierarchy.
        - BRAND INSPIRATION, PROFILE & LOGO IDENTITY (CRITICAL): Read 'brand_profile' in the payload
          ('brand_name', 'brand_motto', 'design_inspiration', 'design_clusters', 'target_audience',
          'clothing_types', 'color_palette_notes') AND study the attached reference images from Cloudinary
          'brand_info/' (brand logo) and 'inspirations/'. Align every 'graphic_brief' and 'contrast_colours'
          with the brand motto, design inspiration, target audience, logo's bold geometric/stencil typography,
          and the inspiration references' composition density, line weight, and studio polish.
          Every 'graphic_brief' MUST match that high-end streetwear standard (never generic or cheap
          clip-art) while creating original artwork tailored to each product and colour.
        - CLUSTER-BY-CLUSTER ROTATION (MANDATORY): Each item in 'template_catalog_items' may include
          an 'assigned_design_cluster' ({title, value}) taken one-by-one in rotation from the brand's
          Design Clusters. When 'assigned_design_cluster' is present on an item, you MUST base that item's
          'graphic_brief', visual theme, typography, and mood specifically on THAT assigned cluster's
          title and direction so every cluster is represented one by one across the drop.
        - LOGO INCLUSION & EXACT CHARACTER RULE (CRITICAL — 2 OF 3 WITH LOGO, 1 OF 3 WITHOUT):
          Each item in 'template_catalog_items' includes 'include_brand_logo' (true or false; 2 out of
          every 3 designs have true, 1 out of every 3 has false):
          * When 'include_brand_logo' is true: You MUST include the exact brand logo from 'brand_name'
            (e.g., "DEX//") prominently and tastefully in the 'graphic_brief' so it looks great and
            represents the brand properly. You MUST preserve the EXACT spelling, words, characters, and
            geometric stencil design of the logo ("D", "E", "X", "/", "/" — NEVER change, alter,
            misspell, drop the double slash "//", or invent variations of the logo characters).
          * When 'include_brand_logo' is false: Take full aesthetic inspiration from the brand logo
            and 'inspirations/', but design this graphic WITHOUT the brand logo text/mark.

        For EVERY (product_code, target_colour) variant in 'template_catalog_items', output:
        1. 'product_code': Exact product_code from the catalog item.
        2. 'target_colour': Exact target_colour from the catalog item (e.g., 'black', 'white', 'beige').
        3. 'fabric_tone': Exact fabric_tone ('light' or 'dark') from the catalog item.
        4. 'design_title': Short title for the graphic.
        5. 'article_type': Exact apparel article_type from the catalog item (e.g., oversized_tshirt, hoodie, sweatshirt, joggers, cap, beanie).
        6. 'print_method': Exactly one lowercase method chosen from that item's 'available_print_types' ('dtf', 'dtg', 'puff', or 'embroidery').
        7. 'placements': JSON array of one or more zones chosen strictly from that item's 'valid_placements' (e.g., ['front'], ['back'], ['both'], or ['left_leg']).
        8. 'size_and_scale': Exact print dimensions within print_width_in x print_height_in across available_sizes.
        9. 'contrast_colours': High-contrast ink/thread colours tailored specifically to 'target_colour' and 'fabric_tone'.
        10. 'graphic_brief': Standalone graphic-only artwork brief for the image generator, customized for 'target_colour'.
           MUST contain ZERO garment/apparel/mockup words or phrases (NO t-shirt, tee, hoodie, sweatshirt,
           pants, trousers, joggers, shorts, garment, clothing, apparel, sleeve, collar, hood, pocket,
           hanger, mannequin, model, person, flat lay, or mockup).
           Describe ONLY the visual art motif, typography, layout, flat solid color palette, crisp solid
           edges, bold lines, no soft blur/smoke/gradients, centered on a pure plain white background.
        """

        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            response_schema={
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "product_code": {"type": "STRING"},
                        "target_colour": {"type": "STRING"},
                        "fabric_tone": {"type": "STRING", "enum": ["light", "dark"]},
                        "design_title": {"type": "STRING"},
                        "article_type": {"type": "STRING"},
                        "print_method": {
                            "type": "STRING",
                            "enum": ["dtf", "dtg", "puff", "embroidery"],
                        },
                        "placements": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                        },
                        "size_and_scale": {"type": "STRING"},
                        "contrast_colours": {"type": "STRING"},
                        "graphic_brief": {"type": "STRING"},
                    },
                    "required": [
                        "product_code",
                        "target_colour",
                        "fabric_tone",
                        "design_title",
                        "article_type",
                        "print_method",
                        "placements",
                        "size_and_scale",
                        "contrast_colours",
                        "graphic_brief",
                    ],
                },
            },
        )

        pending_items = []
        for c in catalog_items:
            code_u = c["product_code"].upper()
            colour_groups = infer_colour_and_tone_from_urls(
                code_u,
                c["template_png_paths"],
                c["available_colours"],
                c["fabric_tones"],
            )
            for grp in colour_groups:
                t_col = grp["target_colour"].lower()
                if (code_u, t_col) in already_assigned:
                    continue
                variant = dict(c)
                variant["target_colour"] = t_col
                variant["fabric_tone"] = grp["fabric_tone"]
                variant["template_png_paths"] = grp["template_urls"]
                variant["available_colours"] = [t_col]
                variant["fabric_tones"] = [grp["fabric_tone"]]
                pending_items.append(variant)

        clusters = brand_profile.get("design_clusters") or []
        for idx, variant in enumerate(pending_items):
            slot_idx = len(already_assigned) + idx
            if clusters:
                variant["assigned_design_cluster"] = clusters[slot_idx % len(clusters)]
            variant["include_brand_logo"] = (slot_idx % 3) != 2

        by_key = {(item["product_code"].upper(), item["target_colour"].lower()): item for item in pending_items}
        batch_size = 15
        inserted_jobs = len(already_assigned)

        for start in range(0, len(pending_items), batch_size):
            batch_items = pending_items[start:start + batch_size]
            user_payload = {
                "brand_name": brand_name,
                "brand_profile": brand_profile,
                "target_drop_date": target_date,
                "season_or_festival": season_name,
                "viral_keywords": json.loads(viral_keywords),
                "template_catalog_items": batch_items,
                "past_approved_winners": past_winners,
                "past_mistakes_to_avoid": past_mistakes,
            }

            req_contents = [*inspiration_parts, json.dumps(user_payload)] if inspiration_parts else json.dumps(user_payload)
            response = generate_with_retry(client, req_contents, config)
            assignments = json.loads(response.text)

            try:
                db_holder["client"].close()
            except Exception:
                pass
            db_holder["client"] = get_db_client()

            for task in assignments:
                code = str(task.get("product_code", "")).upper().strip()
                t_col = re.sub(r"[^a-z0-9]+", "_", str(task.get("target_colour", "default")).lower()).strip("_") or "default"
                key = (code, t_col)
                if key not in by_key:
                    fallback = [k for k in by_key if k[0] == code and k not in already_assigned]
                    if not fallback:
                        continue
                    key = fallback[0]
                    t_col = key[1]
                if key in already_assigned:
                    continue
                item = by_key[key]
                job_id = f"JOB-{uuid.uuid4().hex[:6].upper()}"
                article_type = item["article_type"]
                print_method = normalize_print_method(
                    task.get("print_method", ""),
                    item["available_print_types"],
                )
                placements = normalize_placements(
                    task.get("placements", []),
                    article_type,
                    default_side=item["print_side"],
                )
                placement_summary = "both" if "both" in placements else ", ".join(placements)
                graphic_brief = sanitize_graphic_brief(task.get("graphic_brief", ""))
                if "golden ratio" not in graphic_brief.lower():
                    graphic_brief = (
                        f"{graphic_brief}, maintain golden ratio (1:1.618) proportions and balanced focal hierarchy"
                        if graphic_brief
                        else "maintain golden ratio (1:1.618) proportions and balanced focal hierarchy"
                    )

                job_payload = {
                    "product_id": item["product_id"],
                    "product_code": code,
                    "target_colour": item["target_colour"],
                    "fabric_tone": item["fabric_tone"],
                    "design_title": task["design_title"],
                    "article_type": article_type,
                    "print_method": print_method,
                    "placements": placements,
                    "placement_summary": placement_summary,
                    "size_and_scale": task["size_and_scale"],
                    "contrast_colours": task["contrast_colours"],
                    "design_cluster": item.get("assigned_design_cluster"),
                    "include_brand_logo": bool(item.get("include_brand_logo", True)),
                    "available_colours": item["available_colours"],
                    "available_sizes": item["available_sizes"],
                    "template_urls": item["template_png_paths"],
                    "graphic_brief": graphic_brief,
                }
                exec_with_reconnect(
                    db_holder,
                    """
                    INSERT INTO design_jobs (job_id, trend_id, category, prompt, status)
                    VALUES (?, ?, ?, ?, 'READY_FOR_GPU')
                    """,
                    [job_id, trend_id, code, json.dumps(job_payload)],
                )
                already_assigned.add(key)
                inserted_jobs += 1
                print(
                    f"Art Director assigned [{code} | colour={item['target_colour']} ({item['fabric_tone']}) | "
                    f"ID {item['product_id']} | {article_type} | {print_method} | {placement_summary}] -> {job_id}: "
                    f"{task['design_title']} (Templates: {len(item['template_png_paths'])})"
                )

            time.sleep(1.5)

        if inserted_jobs > 0:
            exec_with_reconnect(
                db_holder,
                "UPDATE trends_raw SET status = 'PROCESSED' WHERE id = ?",
                [trend_id],
            )
            print(f"Trend #{trend_id} marked PROCESSED ({inserted_jobs} jobs total).")
        else:
            print(f"No matching jobs inserted; Trend #{trend_id} left as-is.")
    finally:
        try:
            db_holder["client"].close()
        except Exception:
            pass


if __name__ == "__main__":
    run_art_director()
