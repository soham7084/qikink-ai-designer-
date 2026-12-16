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

        # 3. Call Gemini 3.5 Flash-Lite to assign 1 cohesive design task per category in product_specs.json
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        system_prompt = f"""
        You are the Lead Art Director for an Indian streetwear & fashion brand selling via Qikink.
        Using the upcoming season, viral keywords, and past winning designs, create a cohesive collection
        with exactly one design for each category in this list: {json.dumps(category_list)}.
        
        STRICT RULES:
        1. Start each 'prompt' with the exact 'prompt_rules' prefix from product_specs.json for that category.
        2. Front & Back Coordination: If both 'tee_front' and 'tee_back' are present, they belong to the SAME t-shirt. Make 'tee_front' a compact left-chest emblem/logo and 'tee_back' the matching large full-back centerpiece using the exact same theme and colour palette.
        3. Embroidery Rule: If a category has "print_method": "embroidery", restrict the design to thick bold shapes (3mm+ line width), maximum 3-4 solid thread colours, and zero tiny text, thin outlines, or shading.
        4. Fabric Contrast Rule: Check the "variants" tones ("dark" vs "light") for each category and choose vibrant, high-contrast ink/thread colours that stand out clearly on every listed colour variant (avoid pure black ink if dark garments are listed).
        5. Enforce 100% solid opaque edges on a plain white background, and zero copyrighted characters, movie logos, or celebrity faces.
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
                            "prompt": {"type": "STRING"}
                        },
                        "required": ["category", "design_title", "prompt"]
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
            print(f"Art Director assigned [{cat}] -> {job_id}: {task['design_title']}")

        # 5. Mark trend row as PROCESSED
        db.execute("UPDATE trends_raw SET status = 'PROCESSED' WHERE id = ?", [trend_id])
        print(f"Trend #{trend_id} marked PROCESSED.")

if __name__ == "__main__":
    run_art_director()
