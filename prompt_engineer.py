import os
import json
import time
import uuid
import libsql_client
from google import genai
from google.genai import errors, types

MODELS_TO_TRY = [
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
]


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
            msg = f"{type(e).__name__}: {e}"
            is_conn_drop = any(
                k in msg.lower()
                for k in ("serverdisconnected", "connection", "broken pipe", "reset", "timeout", "eof")
            )
            if not is_conn_drop or attempt == retries:
                raise
            print(f"[Turso] {msg} on attempt {attempt}/{retries}; reconnecting...")
            try:
                db_holder["client"].close()
            except Exception:
                pass
            time.sleep(min(10, 1.5 * attempt))
            db_holder["client"] = get_db_client()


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
        tpl_paths = safe_list(r[10])

        sub_dir = os.path.join("templates", code_u)
        if code_u and os.path.isdir(sub_dir):
            for fname in sorted(os.listdir(sub_dir)):
                if fname.lower().endswith(".png"):
                    rel = f"templates/{code_u}/{fname}"
                    if rel not in tpl_paths:
                        tpl_paths.append(rel)

        parsed_items.append({
            "product_id": r[0],
            "product_code": code_u,
            "category_name": r[2],
            "available_sizes": safe_list(r[3]),
            "available_colours": safe_list(r[4]),
            "fabric_tones": safe_list(r[5]),
            "available_print_types": safe_list(r[6]) or ["DTF"],
            "print_side": r[7] or "both",
            "print_width_in": r[8] or 10.0,
            "print_height_in": r[9] or 12.0,
            "template_png_paths": tpl_paths,
            "base_price": r[11] or 0,
        })
    return parsed_items


def generate_with_retry(client, contents: str, config: types.GenerateContentConfig):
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
    raise last_err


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
            "SELECT DISTINCT UPPER(category) FROM design_jobs WHERE trend_id = ?",
            [trend_id],
        ).rows
        already_assigned = {str(r[0]).upper() for r in existing_jobs if r[0]}

        memory_res = exec_with_reconnect(
            db_holder,
            "SELECT category, winning_prompt FROM brand_memory ORDER BY id DESC LIMIT 6",
        )
        past_winners = [{"category": r[0], "winning_prompt": r[1]} for r in memory_res.rows]

        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        system_prompt = """
        You are the Lead Apparel & Print Art Director for an Indian fashion & streetwear brand on Qikink.
        Parse 'template_catalog_items' carefully. Each item includes its product_id, product_code
        (e.g., UV57, UC22), category_name, available_sizes, available_colours, fabric_tones,
        available_print_types, print_side, print_width_in x print_height_in, and template_png_paths.

        For EVERY item in 'template_catalog_items', output a design instruction with:
        1. 'product_code': Exact product_code from the catalog item.
        2. 'design_title': Short title for the design.
        3. 'selected_print_type': One method chosen from that item's 'available_print_types'.
        4. 'placement_side': 'front', 'back', or 'both_sides' suited to the item.
        5. 'size_and_scale': Exact print size within print_width_in x print_height_in across available_sizes.
        6. 'contrast_colours': High-contrast ink/thread colours suited to all available_colours and fabric_tones.
        7. 'prompt': Detailed image generation prompt with clean solid edges, bold lines, no soft blur/smoke/gradients, and plain white background.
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
                        "design_title": {"type": "STRING"},
                        "selected_print_type": {"type": "STRING"},
                        "placement_side": {"type": "STRING"},
                        "size_and_scale": {"type": "STRING"},
                        "contrast_colours": {"type": "STRING"},
                        "prompt": {"type": "STRING"},
                    },
                    "required": [
                        "product_code", "design_title", "selected_print_type",
                        "placement_side", "size_and_scale", "contrast_colours",
                        "prompt",
                    ],
                },
            },
        )

        pending_items = [c for c in catalog_items if c["product_code"] not in already_assigned]
        by_code = {item["product_code"].upper(): item for item in pending_items}
        batch_size = 15
        inserted_jobs = len(already_assigned)

        for start in range(0, len(pending_items), batch_size):
            batch_items = pending_items[start:start + batch_size]
            user_payload = {
                "target_drop_date": target_date,
                "season_or_festival": season_name,
                "viral_keywords": json.loads(viral_keywords),
                "template_catalog_items": batch_items,
                "past_approved_winners": past_winners,
            }

            response = generate_with_retry(client, json.dumps(user_payload), config)
            assignments = json.loads(response.text)

            # Refresh DB client once per batch so keep-alive sockets don't go stale
            try:
                db_holder["client"].close()
            except Exception:
                pass
            db_holder["client"] = get_db_client()

            for task in assignments:
                code = str(task.get("product_code", "")).upper().strip()
                if code not in by_code or code in already_assigned:
                    continue
                item = by_code[code]
                job_id = f"JOB-{uuid.uuid4().hex[:6].upper()}"
                tpl_summary = ", ".join(item["template_png_paths"]) if item["template_png_paths"] else "none"

                instruction_text = (
                    f"{task['prompt']} | Product ID: {item['product_id']} | Code: {code} | "
                    f"Article: {item['category_name']} | Colours: {', '.join(item['available_colours'])} | "
                    f"Sizes: {', '.join(item['available_sizes'])} | Print: {task['selected_print_type']} | "
                    f"Side: {task['placement_side']} | Scale: {task['size_and_scale']} | "
                    f"Contrast: {task['contrast_colours']} | Template PNGs: {tpl_summary}"
                )
                exec_with_reconnect(
                    db_holder,
                    """
                    INSERT INTO design_jobs (job_id, trend_id, category, prompt, status)
                    VALUES (?, ?, ?, ?, 'READY_FOR_GPU')
                    """,
                    [job_id, trend_id, code, instruction_text],
                )
                already_assigned.add(code)
                inserted_jobs += 1
                print(
                    f"Art Director assigned [{code} | ID {item['product_id']}] -> {job_id}: "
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
