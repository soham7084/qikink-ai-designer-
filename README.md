# Qikink AI Design Studio

Automated **standalone streetwear print-artwork** pipeline for **Qikink** apparel (`DTF`, `DTG`, `Puff`, and `Embroidery`).

The system discovers Indian streetwear trends, syncs your Qikink SKU/product catalog, generates **standalone print-ready graphics** (no garments, mockups, models, or hangers in generated art), verifies quality with Gemini, cuts out transparent 300 DPI PNGs, pastes them onto blank product templates in Cloudinary, and provides a **Human Review Console** with a **self-learning `brand_memory` loop**.

---

## Architecture & Pipeline

```mermaid
flowchart TD
    A["1. scraper.py (Google Trends + calendar_rules.json)"] -->|"trends_raw (NEW)"| B["Turso SQL"]
    C["2. sku_sync.py + catalog_sync.py (sku_exports/*.xlsx)"] -->|"sku_catalog & template_catalog"| B
    D["3. template_assets_sync.py (templates/*.zip)"] -->|"templates/{CODE}/"| E["Cloudinary"]
    E -->|"URLs"| B
    B -->|"catalog + trends + brand_memory"| F["4. prompt_engineer.py (Gemini Art Director)"]
    F -->|"READY_FOR_GPU (JSON brief)"| B
    B -->|"claim 1 job (LIMIT 1)"| G["5. designer_worker.py (ComfyUI FLUX / HF Router)"]
    G -->|"Gemini review (<=4 if garment/mockup)"| G
    G -->|"rembg cutout + template paste"| E
    E -->|"designs/{CODE}/ & mockups/{CODE}/"| B
    B -->|"AWAITING_HUMAN"| H["6. Human Review (review_ui.py / review_jobs.py)"]
    H -->|"Approve -> approved/designs & approved/mockups"| E
    H -->|"Approve / Regenerate / Reject -> brand_memory"| B
    B -.->|"self-learning winners & mistakes"| F
    B -.->|"self-learning rules in eval_prompt"| G
```

---

## Key Features

- **Per-Color Template Detection & Color-Customized Prompting**
  - `template_assets_sync.py` (and Admin Panel `.zip` upload) detects each extracted garment template's pixel color (`detect_colour_from_image()`), names files `{code_l}_{colour}_{side}.png` in Cloudinary `templates/<CODE>/`, and records `colours_json` + `sha256` in `template_zip_state` (skipping already-unzipped archives automatically).
  - `prompt_engineer.py` expands each product into per-color `(product_code, target_colour)` variants with `fabric_tone` (`light` vs `dark`) so Gemini customizes `contrast_colours` and `graphic_brief` for each garment color.
  - `designer_worker.py` filters `cat_templates` by `target_colour` so generated artwork is pasted only onto matching-color front/back templates.
- **Separated Admin Control Center (`admin_server/` + `admin_client/`)**
  - Password-authenticated multi-admin portal (Super Admin approval & `max_admins` control) with sliced HTML pages, shared layout partials (`sidebar.html`, `topbar.html`, `footer.html`), and 8 tabs: **System & Quotas**, **Design Jobs** (master ON/OFF switch with graceful stop after active job, serial queue + `Run Next` priority, live progress), **Review Queue**, **Assets & Decisions** (drag-and-drop `.zip` upload, Cloudinary ZIPs, Clean Templates gallery, PNG-only delete for rejected designs preserving DB remarks), **Mockups Gallery**, **Brand & Labels** (Brand Name & Logo in Cloudinary `brand_info/`, multi-slogan `brand_profile`, `brand_design_clusters`, `inspirations/` reference uploader, and Interactive Clothing Label Studio saving to `labels/`), **Turso Tables & CSV** (table-name search, per-column content search, full-table CSV export including `brand_profile`, `brand_design_clusters`, `template_upload_status`), and **Admins**. See [ADMIN_README.md](ADMIN_README.md).
- **Brand Identity, Cluster Rotation & Logo Preservation (`prompt_engineer.py` + `designer_worker.py`)**
  - Both Gemini Art Directors load brand identity (`brand_profile`, multi-slogans, clothing categories), `brand_design_clusters`, and reference images from Cloudinary `brand_info/` and `inspirations/`.
  - `prompt_engineer.py` rotates through `brand_design_clusters` one by one across generated variants and assigns `include_brand_logo` on a **2-with-logo / 1-without-logo** cycle.
  - When `include_brand_logo` is enabled, both Art Directors enforce exact preservation of the **`DEX//`** logo's spelling, characters (`D E X / /`), and geometric stencil design; when disabled (1 of 3), the logo and `inspirations/` are used purely for aesthetic inspiration.
- **Standalone Apparel Print-Artwork Only (`DTF`, `DTG`, `Puff`, `Embroidery`)**
  - `prompt_engineer.py` strictly separates `article_type`, `print_method`, `placements` (validated per article: `front`, `back`, `both`, `left_chest`, `left_leg`, etc.), and `graphic_brief` with zero garment or mockup phrasing.
  - `designer_worker.py` uses `detect_print_method()`, `build_print_artwork_prompt()`, and `NEGATIVE_APPAREL_ART_PROMPT` (blocking t-shirts, hoodies, pants/trousers, garments, models, hangers, mockups, sleeves, and collars).
  - Gemini Vision Art Director (`eval_prompt`) automatically enforces `score <= 4` if any garment, mockup, or model appears in the generated image.
- **Local ComfyUI + Cloud HF Fallback**
  - Supports `IMAGE_BACKEND=comfyui_local` (`flux_schnell_gguf_api.json` — injects positive prompt into node `77`, `NEGATIVE_APPAREL_ART_PROMPT` into node `81`, and randomizes seed on node `76`) or `IMAGE_BACKEND=hf_router` (`fal-ai`, `replicate`, `auto`).
  - Serial one-at-a-time job claiming (`LIMIT 1`, `IN_PROGRESS` atomic claim), stale-job recovery, and fail-fast stop on `402 Payment Required`.
- **Transparent Cutouts & Scaled Template Pasting**
  - Uses `rembg` + alpha thresholding (`> 180`), crops to bounding box, scales to print canvas at `300 DPI`, and pastes centered onto product templates fetched from `template_catalog` or directly from Cloudinary `templates/{PRODUCT_CODE}/`.
- **Human Review Web Console & CLI**
  - **Web Console** (`review_ui.py` + `review_console.html`) shows **only `AWAITING_HUMAN` items**. Once reviewed, items disappear from the console queue immediately.
  - **Feedback Appending**: Every decision appends timestamped notes to the `human_feedback` column in `design_jobs` (preserving prior history) and steers the next regeneration pass.
  - **Qikink-Ready Folder Routing**: Approving a design moves its print PNG and mockups into `approved/designs/{CODE}/` and `approved/mockups/{CODE}/` in Cloudinary.
- **Self-Learning `brand_memory`**
  - Every `APPROVED`, `REGENERATE`, and `REJECTED` decision (along with `article_type`, `print_method`, and `feedback_note`) is saved to `brand_memory` in Turso and fed back into both `prompt_engineer.py` and `designer_worker.py` so future designs repeat winners and avoid past mistakes.

---

## Project Structure

| File / Folder | Purpose |
|---|---|
| `scraper.py` | Scrapes India Google Trends (`pytrends`) using `calendar_rules.json` (+18 day production/shipping offset) into `trends_raw`. |
| `sku_sync.py` | Parses the latest CSV/XLSX in `sku_exports/`, filters fashion/apparel SKUs, and upserts `sku_catalog`. |
| `catalog_sync.py` | Aggregates `sku_catalog` by `product_code` into `template_catalog` (colours, tones, print types, print dimensions). |
| `template_assets_sync.py` | Unzips `templates/<CODE>.zip` files, detects garment colors from pixels, uploads `{code_l}_{colour}_{side}.png` to Cloudinary `templates/<CODE>/`, and updates `template_zip_state`, `template_catalog`, & `sku_catalog`. |
| `prompt_engineer.py` | Art Director AI (Gemini) that converts `trends_raw` + per-color `template_catalog` + `brand_memory` into color-customized JSON jobs in `design_jobs` (`READY_FOR_GPU`). |
| `designer_worker.py` | Generates standalone artwork, runs Gemini verification loop, cuts out transparent PNGs, pastes onto matching-color templates, uploads to Cloudinary, and marks `AWAITING_HUMAN` (supports graceful pipeline ON/OFF switch and priority ordering). |
| `review_jobs.py` | Interactive CLI reviewer (`a` approve, `r` regenerate, `x` reject, `s` skip, `q` quit), plus shared Turso/Cloudinary approval & `brand_memory` helpers. |
| `admin_server/` | Flask backend API (`127.0.0.1:8765`) powering authentication, quotas, pipeline job runner, review actions, ZIP upload/listing, and Turso table/CSV endpoints. |
| `admin_client/` | Sliced static HTML5/Bootstrap 5 Admin Panel (`127.0.0.1:5500`) with shared partials (`sidebar`, `topbar`, `footer`) and per-tab pages. |
| `flux_schnell_gguf_api.json` | ComfyUI API workflow (node `77` prompt, node `81` negative prompt, node `76` KSampler seed). |
| `product_specs.json` | Optional per-product print method, canvas size, and mockup `box_coords` overrides. |
| `calendar_rules.json` | Seasonal/festival drop windows and seed keywords for `scraper.py`. |
| `target_categories.json` | Enabled apparel categories and default print-side strategy. |
| `.github/workflows/trend_scraper.yml` | Weekly GitHub Actions pipeline (Monday 03:30 UTC / 09:00 IST) + manual `workflow_dispatch`. |

---

## Cloudinary Folder Layout

```text
templates/
  zips/<PRODUCT_CODE>.zip          # Raw uploaded template archives
  <PRODUCT_CODE>/<code_colour_side>.png  # Extracted color-detected blank product templates
designs/
  <PRODUCT_CODE>/<JOB_ID>.png      # Pending / unapproved 300 DPI transparent print PNGs
mockups/
  <PRODUCT_CODE>/<JOB_ID>_*.jpg    # Pending / unapproved pasted garment mockups
approved/
  designs/<PRODUCT_CODE>/<JOB_ID>.png     # Qikink-ready print file (moved on Approve)
  mockups/<PRODUCT_CODE>/<JOB_ID>_*.jpg   # Qikink-ready preview mockups (moved on Approve)
```

> **What gets uploaded to Qikink:** Only jobs with `status = 'APPROVED'` in Turso — use `approved/designs/<CODE>/<JOB_ID>.png` as the print production file and `approved/mockups/<CODE>/...jpg` for product listing previews.

---

## Turso SQL Tables

- `trends_raw` — scraped trend keywords and drop dates (`NEW` → `PROCESSED`)
- `sku_catalog` — individual SKU variants from `sku_exports/`
- `template_catalog` — per-product-code specs, print types, and template URLs
- `template_zip_state` — SHA-256, `colours_json`, `zip_url`, and extracted template URLs for uploaded `.zip` archives (prevents re-unzipping unchanged archives)
- `admin_users` & `admin_settings` — Admin Panel accounts (Super Admin + approved admins), `max_admins` limit, and `design_pipeline_enabled` ON/OFF switch state
- `brand_profile` & `brand_design_clusters` — brand motto/slogans, target audience, clothing categories, print methods, palette notes, and structured design inspiration clusters (`title`, `value`)
- `template_upload_status` — per-product-code upload tracking (`Uploaded` vs `Pending`)
- `design_jobs` — job queue (`READY_FOR_GPU` → `IN_PROGRESS` → `AWAITING_HUMAN` → `APPROVED` / `REJECTED`), `image_url`, `art_director_score`, `critique_notes`, `human_feedback`
- `brand_memory` — self-learning history of `APPROVED`, `REGENERATE`, and `REJECTED` feedback notes by `category`, `article_type`, and `print_method`

---

## Environment Variables (`.env`)

Create a `.env` file in the project root (never commit `.env`, `*.gguf`, or `*.safetensors`):

```env
TURSO_DATABASE_URL=libsql://your-db.turso.io
TURSO_AUTH_TOKEN=...
GEMINI_API_KEY=...
CLOUDINARY_CLOUD_NAME=...
CLOUDINARY_API_KEY=...
CLOUDINARY_API_SECRET=...

# Image generation backend: comfyui_local or hf_router
IMAGE_BACKEND=comfyui_local
COMFYUI_URL=http://127.0.0.1:8188
COMFYUI_WORKFLOW_PATH=flux_schnell_gguf_api.json
COMFYUI_PROMPT_NODE_ID=77
COMFYUI_NEGATIVE_NODE_ID=81
COMFYUI_KSAMPLER_NODE_ID=76

# Used when IMAGE_BACKEND=hf_router
HF_TOKEN=...
HF_PROVIDER=fal-ai
HF_IMAGE_MODEL=black-forest-labs/FLUX.1-schnell

# Optional worker controls
MAX_JOBS_PER_RUN=0
JOB_PAUSE_SEC=1.0
STALE_JOB_MINUTES=30
```

---

## Setup & Running Locally (Windows PowerShell)

### 1. Install Dependencies
```powershell
pip install -r requirements.txt
```

### 2. Load `.env` into Current PowerShell Session
```powershell
Get-Content .env | ForEach-Object {
  if ($_ -match '^\s*([^#=]+)=(.*)$') {
    [Environment]::SetEnvironmentVariable($matches[1].Trim(), $matches[2].Trim(), 'Process')
  }
}
```

### 3. Run Pipeline Stages
```powershell
python scraper.py
python sku_sync.py
python catalog_sync.py
python template_assets_sync.py
python prompt_engineer.py
```

### 4. Run the Designer Worker
Ensure ComfyUI is running at `http://127.0.0.1:8188` (if `IMAGE_BACKEND=comfyui_local`):
```powershell
# Process 1 job (safe test)
$env:MAX_JOBS_PER_RUN="1"
python designer_worker.py

# Or process one specific job ID
$env:TARGET_JOB_ID="JOB-DAFB26"
$env:MAX_JOBS_PER_RUN="1"
python designer_worker.py
```

### 5. Human Review (Web Console or CLI)
`review_ui.py` and `review_jobs.py` load `.env` automatically:

```powershell
# Web Console (opens http://127.0.0.1:8765/)
python review_ui.py --port 8765

# CLI Reviewer
python review_jobs.py
python review_jobs.py --list
python review_jobs.py --job JOB-DAFB26 --open
```

---

## Automation & Deployment Notes

- **GitHub Actions** ([.github/workflows/trend_scraper.yml](file:///c:/Projects/qikink-ai-designer-/.github/workflows/trend_scraper.yml)) runs Parts 1–3 automatically every Monday at `03:30 UTC` (`09:00 IST`) using `IMAGE_BACKEND=hf_router` and `MAX_JOBS_PER_RUN=3`.
- **Cloud hosting**: Turso, Cloudinary, GitHub Actions, and Gemini API all have free tiers. `review_ui.py` + `review_console.html` can be hosted on a free web service (e.g. Render Free — add authentication before exposing publicly), while `FLUX.1-schnell` + `rembg` generation requires a GPU (local ComfyUI, Kaggle, or Colab) or paid HF inference credits.
