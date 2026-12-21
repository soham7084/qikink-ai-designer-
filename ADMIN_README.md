# Qikink AI Design Studio — Separated Admin Panel

Cleanly separated backend (`admin_server/`) and static frontend (`admin_client/`).

## 1. Configure 3 Full-Access Admins in Root `.env`

Add `ADMIN_USERS_JSON` (or `ADMIN_1_*` .. `ADMIN_3_*`) to the root `.env` file (never commit `.env` to Git):

```env
ADMIN_USERS_JSON=[{"name":"Admin 1","email":"admin1@gmail.com","phone":"9876543210","password":"ChangeMe1!"},{"name":"Admin 2","email":"admin2@gmail.com","phone":"9876543211","password":"ChangeMe2!"},{"name":"Admin 3","email":"admin3@gmail.com","phone":"9876543212","password":"ChangeMe3!"}]
```

*(Optional: you can store `password_hash` generated with `admin_server/auth.py:hash_password()` instead of `password`.)*

## 2. Start Backend (`admin_server/`)

```powershell
python admin_server/app.py
```

Runs the API at `http://127.0.0.1:8765` (loads `.env` from repo root).

## 3. Serve Frontend (`admin_client/`)

In a second terminal:

```powershell
python -m http.server 5500 --directory admin_client
```

Open **http://127.0.0.1:5500** in your browser and sign in with any of the 3 admin accounts.

## Fallback

`review_ui.py` and `review_console.html` in the repo root remain untouched as a standalone fallback.
