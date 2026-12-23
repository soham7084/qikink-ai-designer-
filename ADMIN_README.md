# Qikink AI Design Studio — Separated Admin Panel

Cleanly separated Python Flask backend (`admin_server/`) and sliced static frontend (`admin_client/`).

## 1. Architecture (`admin_server/` & `admin_client/`)

```text
admin_server/
├── app.py              # Flask API: auth, quotas, pipeline runner, review, assets/ZIPs, tables/CSV
├── auth.py             # Password hashing, HMAC-SHA256 24h session tokens, Super Admin & max_admins
└── requirements.txt    # Backend dependencies

admin_client/
├── index.html          # Sign In / Sign Up entry (redirects to pages/quotas.html when authenticated)
├── partials/
│   ├── sidebar.html    # Collapsible left navigation sidebar
│   ├── topbar.html     # Sticky top tab bar + Review Queue badge + Refresh
│   └── footer.html     # Common footer
├── pages/
│   ├── quotas.html     # System & Quotas (ComfyUI, Cloudinary, Turso, Gemini, HF, INR & credit trackers)
│   ├── pipeline.html   # Design Jobs (Master ON/OFF switch, serial queue, Run Next priority, live progress)
│   ├── review.html     # Review Queue (AWAITING_HUMAN split/grid view, Approve / Regenerate / Reject)
│   ├── assets.html     # Assets & Decisions (Drag-and-drop ZIP upload, Cloudinary ZIPs, Clean Templates gallery, PNG-only delete)
│   ├── mockups.html    # Mockups Gallery (AI-designed garment mockups, product filter & delete)
│   ├── brand.html      # Brand & Labels (Logo in brand_info/, brand_profile, brand_design_clusters, inspirations/, Label Studio)
│   ├── tables.html     # Turso Tables & CSV (Table name search, column content search, full CSV export)
│   └── admins.html     # Admins (Super Admin max_admins limit & pending admin approval/revocation)
└── assets/
    ├── css/common.css  # Shared glassmorphic dark theme & bordered full-content table styles
    └── js/
        ├── common.js   # Shared apiFetch, auth guard, partial stitching (initLayout), toasts & alerts
        ├── login.js    # Sign In / Sign Up handlers
        └── quotas.js, pipeline.js, review.js, assets.js, mockups.js, brand.js, tables.js, admins.js
```

## 2. Admin Accounts & Super Admin Control

- First user to sign up via **http://127.0.0.1:5500** becomes the **Super Admin** (stored in Turso `admin_users` with hashed password).
- Additional sign-ups enter `PENDING` status until approved by the Super Admin in the **Admins** tab.
- Only the Super Admin can configure `max_admins` (stored in Turso `admin_settings`), approve/revoke, or delete admin accounts.
- Optional env-configured admins are also supported via `ADMIN_USERS_JSON` in root `.env` (never commit `.env`).

## 3. Start Backend (`admin_server/`)

```powershell
python admin_server/app.py
```

Runs the API at `http://127.0.0.1:8765` (loads `.env` from repo root).

## 4. Serve Frontend (`admin_client/`)

In a second terminal:

```powershell
python -m http.server 5500 --directory admin_client
```

Open **http://127.0.0.1:5500** in your browser.

## 5. Free 24/7 Linux VM Deployment (Oracle Cloud / GCP `e2-micro`)

`admin_server/app.py` also serves `admin_client/` on the same URL, and `admin_client/assets/js/common.js` automatically uses `window.location.origin` when hosted on a server URL (or `localStorage.getItem("qikink_api_base")` if hosted separately).

1. On your Ubuntu VM, run `deploy/setup_vm.sh`.
2. Add your `.env` in `/opt/qikink-ai-designer/.env` and start `qikink-admin` (`deploy/qikink-admin.service`).
3. Put Nginx on port 80 -> `http://127.0.0.1:8765`:
   ```nginx
   server {
       listen 80;
       client_max_body_size 35M;
       location / {
           proxy_pass http://127.0.0.1:8765;
           proxy_set_header Host $host;
           proxy_set_header X-Real-IP $remote_addr;
       }
   }
   ```
4. Access your live admin panel + API at **`http://<VM_PUBLIC_IP>`** (or attach a domain + `certbot --nginx` for HTTPS).
5. **Update anytime:** `cd /opt/qikink-ai-designer && git pull origin main && sudo systemctl restart qikink-admin`.
