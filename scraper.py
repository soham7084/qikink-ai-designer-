import os
import json
from datetime import datetime, timedelta
from pytrends.request import TrendReq
import libsql_client

def get_active_season(rules_path="calendar_rules.json"):
    with open(rules_path, "r") as f:
        rules = json.load(f)
    # Shift +18 days ahead to cover Qikink production (2-3 days) + Pan-India transit (4-6 days)
    target_md = (datetime.now() + timedelta(days=18)).strftime("%m-%d")
    for rule in rules:
        if rule["window_start"] <= target_md <= rule["window_end"]:
            return rule
    return {
        "name": "Everyday Streetwear Drop",
        "seed_keywords": ["oversized t shirt", "streetwear india", "minimalist graphic tee"]
    }

def scrape_india_trends(seed_keywords):
    try:
        pytrends = TrendReq(hl="en-IN", tz=330)
        pytrends.build_payload(seed_keywords[:4], timeframe="now 7-d", geo="IN")
        related = pytrends.related_queries()
        rising = []
        for kw in seed_keywords[:4]:
            df = related.get(kw, {}).get("rising")
            if df is not None and not df.empty:
                rising.extend(df["query"].head(3).tolist())
        return list(set(rising))[:8] if rising else seed_keywords
    except Exception as e:
        print(f"Google Trends fallback triggered: {e}")
        return seed_keywords

def save_to_turso(season_name, keywords_list):
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://")
    auth_token = os.environ["TURSO_AUTH_TOKEN"]

    today_str = datetime.now().strftime("%Y-%m-%d")
    target_drop_str = (datetime.now() + timedelta(days=18)).strftime("%Y-%m-%d")
    keywords_json = json.dumps(keywords_list)

    with libsql_client.create_client_sync(url=url, auth_token=auth_token) as client:
        existing = client.execute(
            "SELECT id FROM trends_raw WHERE scraped_date = ? AND festival_or_season = ?",
            [today_str, season_name]
        )
        if existing.rows:
            print("Trend entry already logged today. Skipping duplicate.")
            return

        client.execute(
            """
            INSERT INTO trends_raw (scraped_date, target_drop_date, festival_or_season, viral_keywords, status)
            VALUES (?, ?, ?, ?, 'NEW')
            """,
            [today_str, target_drop_str, season_name, keywords_json]
        )
        print(f"Inserted into Turso SQL: {season_name} -> {keywords_json}")

if __name__ == "__main__":
    season = get_active_season()
    viral_terms = scrape_india_trends(season["seed_keywords"])
    save_to_turso(season["name"], viral_terms)
