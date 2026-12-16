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

def run_art_director():
    with open("product_specs.json", "r") as f:
        specs = json.load(f)

    category_list = list(specs.keys())

    with get_db_client() as db:
        # 1. Fetch the latest NEW trend row (or fallback to latest row if testing)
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

        # 2. Query brand_memory so the Art Director improves from past approved designs
        memory_res = db.execute(
            "SELECT category, winning_prompt FROM brand_memory ORDER BY id DESC LIMIT 6"
        )
        past_winners = [{"category": r[0], "winning_prompt": r[1]} for r in memory_res.rows]

        # 3. Call Gemini 3.5 Flash-Lite to assign 1 cohesive design task per category
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        system_prompt = f"""
        You are the Lead Apparel & Print Production Director for an Indian streetwear brand on Qikink.
        Analyze the synced Qikink catalog in 'category_specs' (including available fabric colours, tones,
        and supported printing methods) alongside the upcoming trend and past winning designs.

        For each category in {json.dumps(category_list)}, decide and output:
        1. 'placement_strategy': Choose 'front_only', 'back_only', or 'both_sides' (use 'both_sides'
           for oversized tees/hoodies by pairing a compact 3.5x3.5 inch left-chest emblem with a bold
           12x16 inch full-back graphic; use 'front_only' for caps, beanies, and tote bags).
        2. 'chosen_print_method': Pick the best method supported by Qikink for that garment & art style:
           - 'embroidery' for caps, beanies, or minimal chest logos (max 4 solid thread colours, 3mm+ lines).
           - 'puff_print' for bold retro streetwear typography or chunky minimal icons.
           - 'dtf' for vibrant opaque prints on dark cotton or blended fabrics.
           - 'dtg' for fine multi-colour illustrations on 100% light-coloured cotton.
        3. 'print_dimensions_inches': Exact physical print size (e.g., 'Front: 3.5x3.5 in | Back: 12x16 in').
        4. 'contrast_palette': Specific high-contrast ink/thread colours chosen so the artwork pops on
           EVERY available garment colour listed in 'variants' (never dark ink on dark fabric).
        5. 'prompt': Start with the exact 'prompt_rules' prefix, enforce solid 2mm+ outlines, zero soft
           smoke/gradients, and plain white background.
        """

        user_payload = {
            "target_drop_date": target_date,
            "season_or_festival": season_name,
            "viral_keywords": json.loads(viral_keywords),
            "category_specs": specs,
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
                            "category": {"type": "STRING"},
                            "design_title": {"type": "STRING"},
                            "placement_strategy": {"type": "STRING"},
                            "chosen_print_method": {"type": "STRING"},
                            "print_dimensions_inches": {"type": "STRING"},
                            "contrast_palette": {"type": "STRING"},
                            "prompt": {"type": "STRING"}
                        },
                        "required": [
                            "category", "design_title", "placement_strategy",
                            "chosen_print_method", "print_dimensions_inches",
                            "contrast_palette", "prompt"
                        ]
                    }
                }
            )
        )

        assignments = json.loads(response.text)

        # 4. Insert all category tasks into design_jobs table in Turso SQL
        for task in assignments:
            cat = task["category"]
            if cat not in specs:
                continue
            job_id = f"JOB-{uuid.uuid4().hex[:6].upper()}"
            db.execute(
                """
                INSERT INTO design_jobs (job_id, trend_id, category, prompt, status)
                VALUES (?, ?, ?, ?, 'READY_FOR_GPU')
                """,
                [job_id, trend_id, cat, task["prompt"]]
            )
            print(f"Art Director assigned [{cat}] -> {job_id}: {task['design_title']} ({task['chosen_print_method']}, {task['placement_strategy']})")

        # 5. Mark trend row as PROCESSED
        db.execute("UPDATE trends_raw SET status = 'PROCESSED' WHERE id = ?", [trend_id])
        print(f"Trend #{trend_id} marked PROCESSED.")

if __name__ == "__main__":
    run_art_director()
