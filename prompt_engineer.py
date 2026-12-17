import os
import json
import uuid
import libsql_client
from google import genai
from google.genai import types


def get_db_client():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]
    return libsql_client.create_client_sync(url=url, auth_token=auth_token)


def parse_template_catalog(db) -> list:
    rows = db.execute(
        """
        SELECT product_id, product_code, category_name, available_sizes,
               available_colours, fabric_tones, available_print_types,
               print_side, print_width_in, print_height_in, template_png_paths, base_price
        FROM template_catalog
        ORDER BY product_id ASC
        """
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

        # Also check templates/<CODE>/ folder directly in case files exist on disk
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
            "base_price": r[11] or 0
        })
    return parsed_items


def run_art_director():
    with get_db_client() as db:
        catalog_items = parse_template_catalog(db)
        if not catalog_items:
            print("No items found in template_catalog. Run catalog_sync.py first.")
            return

        trend_res = db.execute(
            "SELECT id, target_drop_date, festival_or_season, viral_keywords FROM trends_raw WHERE status = 'NEW' ORDER BY id DESC LIMIT 1"
        )
        if not trend_res.rows:
            trend_res = db.execute(
                "SELECT id, target_drop_date, festival_or_season, viral_keywords FROM trends_raw ORDER BY id DESC LIMIT 1"
            )
        if not trend_res.rows:
            print("No trends found in Turso SQL. Run scraper.py first.")
            return

        trend_id, target_date, season_name, viral_keywords = trend_res.rows[0]

        memory_res = db.execute(
            "SELECT category, winning_prompt FROM brand_memory ORDER BY id DESC LIMIT 6"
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

        user_payload = {
            "target_drop_date": target_date,
            "season_or_festival": season_name,
            "viral_keywords": json.loads(viral_keywords),
            "template_catalog_items": catalog_items,
            "past_approved_winners": past_winners
        }

        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=json.dumps(user_payload),
            config=types.GenerateContentConfig(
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
                            "prompt": {"type": "STRING"}
                        },
                        "required": [
                            "product_code", "design_title", "selected_print_type",
                            "placement_side", "size_and_scale", "contrast_colours",
                            "prompt"
                        ]
                    }
                }
            )
        )

        assignments = json.loads(response.text)
        by_code = {item["product_code"].upper(): item for item in catalog_items}

        for task in assignments:
            code = str(task.get("product_code", "")).upper().strip()
            if code not in by_code:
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
            db.execute(
                """
                INSERT INTO design_jobs (job_id, trend_id, category, prompt, status)
                VALUES (?, ?, ?, ?, 'READY_FOR_GPU')
                """,
                [job_id, trend_id, code, instruction_text]
            )
            print(
                f"Art Director assigned [{code} | ID {item['product_id']}] -> {job_id}: "
                f"{task['design_title']} (Templates: {len(item['template_png_paths'])})"
            )

        db.execute("UPDATE trends_raw SET status = 'PROCESSED' WHERE id = ?", [trend_id])
        print(f"Trend #{trend_id} marked PROCESSED.")


if __name__ == "__main__":
    run_art_director()
