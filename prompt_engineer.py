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

def load_available_inventory(db, specs: dict) -> dict:
    rows = db.execute(
        """
        SELECT product_code, category, colour_name, fabric_tone,
               print_side, print_method, print_width_in, print_height_in, local_png_path
        FROM template_catalog
        WHERE stock_status = 'ACTIVE'
        ORDER BY category, id ASC
        """
    ).rows

    inventory = {}
    for code, cat, colour, tone, side, method, w_in, h_in, path in rows:
        inventory.setdefault(cat, {
            "product_code": code,
            "print_side": side,
            "print_method": method,
            "print_dimensions_in": f"{w_in}x{h_in} in",
            "variants": []
        })
        inventory[cat]["variants"].append({
            "colour": colour,
            "tone": tone,
            "template_path": path
        })

    # Fallback to product_specs.json if template_catalog is empty
    if not inventory:
        for cat, cfg in specs.items():
            cw, ch = cfg.get("canvas_px", [3000, 3600])
            vars_list = []
            for cname, vinfo in cfg.get("variants", {}).items():
                vars_list.append({
                    "colour": cname,
                    "tone": vinfo.get("tone", "dark"),
                    "template_path": vinfo.get("template", "")
                })
            inventory[cat] = {
                "product_code": cfg.get("qikink_code", "GEN"),
                "print_side": cfg.get("print_side", "front"),
                "print_method": cfg.get("print_method", "dtf"),
                "print_dimensions_in": f"{round(cw/300,1)}x{round(ch/300,1)} in",
                "variants": vars_list
            }
    return inventory

def run_art_director():
    specs = {}
    if os.path.exists("product_specs.json"):
        with open("product_specs.json", "r") as f:
            specs = json.load(f)

    with get_db_client() as db:
        inventory = load_available_inventory(db, specs)
        available_categories = list(inventory.keys())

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
        system_prompt = f"""
        You are the Lead Art Director for an Indian streetwear & fashion brand on Qikink.
        Using 'available_inventory' (which lists the exact templates, colours, dark/light tones,
        print sides, dimensions, and print methods currently available), create one tailored design
        instruction for each category in {json.dumps(available_categories)}.

        INSTRUCTIONS YOU MUST PROVIDE PER ITEM:
        1. 'placement_side': Specify 'front', 'back', or 'both_sides' matching the item's template metadata.
        2. 'print_size_guide': State exact print size & scale (e.g., '3.5x3.5 in left-chest emblem' or '12x16 in full-back focal graphic').
        3. 'chosen_print_method': Specify 'embroidery', 'puff_print', 'dtf', or 'dtg' suited to the item and artwork.
        4. 'contrast_colours': Pick ink/thread colours that stand out clearly across ALL 'variants' tones ('dark' and 'light').
        5. 'prompt': Detailed image prompt starting with 'stwr_vctr, ' using solid 2mm+ edges, no soft smoke/blur/gradients, and isolated on a plain white background.
        """

        user_payload = {
            "target_drop_date": target_date,
            "season_or_festival": season_name,
            "viral_keywords": json.loads(viral_keywords),
            "available_inventory": inventory,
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
                            "placement_side": {"type": "STRING"},
                            "print_size_guide": {"type": "STRING"},
                            "chosen_print_method": {"type": "STRING"},
                            "contrast_colours": {"type": "STRING"},
                            "prompt": {"type": "STRING"}
                        },
                        "required": [
                            "category", "design_title", "placement_side",
                            "print_size_guide", "chosen_print_method",
                            "contrast_colours", "prompt"
                        ]
                    }
                }
            )
        )

        assignments = json.loads(response.text)

        for task in assignments:
            cat = task["category"]
            if cat not in inventory:
                continue
            job_id = f"JOB-{uuid.uuid4().hex[:6].upper()}"
            full_instruction = (
                f"{task['prompt']} | Side: {task['placement_side']} | "
                f"Size: {task['print_size_guide']} | Method: {task['chosen_print_method']} | "
                f"Contrast: {task['contrast_colours']}"
            )
            db.execute(
                """
                INSERT INTO design_jobs (job_id, trend_id, category, prompt, status)
                VALUES (?, ?, ?, ?, 'READY_FOR_GPU')
                """,
                [job_id, trend_id, cat, full_instruction]
            )
            print(f"Art Director assigned [{cat}] -> {job_id}: {task['design_title']} ({task['placement_side']}, {task['chosen_print_method']})")

        db.execute("UPDATE trends_raw SET status = 'PROCESSED' WHERE id = ?", [trend_id])
        print(f"Trend #{trend_id} marked PROCESSED.")

if __name__ == "__main__":
    run_art_director()
