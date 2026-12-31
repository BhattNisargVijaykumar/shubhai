# ShubhAI — WhatsApp AI Receptionist (MVP)

WhatsApp AI receptionist and lead-capture backend for Indian marriage halls, party lawns, and event venues, built by **KramaSoft Systems**.

## Features
- **Multilingual AI Receptionist** using Google Gemini (`google-genai`) — replies strictly in the customer's language/script (English, Hindi, Hinglish, or Gujarati).
- **Grounded in Venue Facts** — loads `venue_config.json` and refuses to invent prices, discounts, or confirm bookings without owner approval.
- **Structured Lead Extraction** — captures `event_type`, `event_date`, and `guest_count` into SQLite (WAL mode, parameterized queries only).
- **One-Time Owner Alert** — sends a WhatsApp summary alert to `OWNER_WHATSAPP_NUMBER` once both `event_date` and `guest_count` are captured.
- **Hardened Webhook Handling**:
  - `X-Hub-Signature-256` HMAC-SHA256 verification (`hmac.compare_digest`).
  - Immediate HTTP `200` ACK with FastAPI `BackgroundTasks`.
  - SQLite-backed deduplication on Meta `message.id`.
  - Delivery/read status callback filtering.
  - Per-phone in-memory rate limiter (15 msgs/min) & 1,000-character message cap.
  - Security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`).
  - API key protection (`X-API-Key`) on `GET /leads`.
  - Masked phone numbers in logs (`****1234`).

## Project Structure
```text
ShubhAI/
├── app/
│   ├── __init__.py
│   ├── main.py         # FastAPI app, lifespan DB init, middleware, routes
│   ├── config.py       # pydantic-settings config + production fail-fast checks
│   ├── security.py     # HMAC verification, API key check, rate limiter, sanitization
│   ├── database.py     # SQLite schema & CRUD (leads, messages, processed_message_ids)
│   ├── whatsapp.py     # Async Meta WhatsApp Cloud API client (retries + timeouts)
│   └── ai_engine.py    # Gemini structured JSON engine + prompt injection guardrails
├── tests/
│   └── test_webhook.py # Automated pytest suite
├── venue_config.json   # Sample Ahmedabad party lawn config (update placeholders!)
├── .env.example        # Environment variable template (no real secrets)
├── .gitignore
├── requirements.txt
└── README.md
```

## 1. Local Setup

Create a virtual environment, install dependencies, and configure `.env`:

```powershell
# Windows (PowerShell)
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` with your real Meta & Gemini credentials, and replace the `[PLACEHOLDER: ...]` entries in `venue_config.json` with your venue's actual details.

### Run the Server

```powershell
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Verify it's running:
- Health check: `GET http://localhost:8000/health` → `{"status": "ok"}`
- Leads endpoint: `GET http://localhost:8000/leads` with header `X-API-Key: <ADMIN_API_KEY>`

### Run Automated Tests

```powershell
pytest -v
```

## 2. Expose Local Server via Tunnel (for Meta Webhooks)

Meta requires a public **HTTPS** webhook URL.

### Option A: Cloudflare Tunnel (Quick Tunnel)
```powershell
cloudflared tunnel --url http://localhost:8000
```
Copy the generated `https://xxxx.trycloudflare.com` URL.

### Option B: ngrok
```powershell
ngrok http 8000
```
Copy the generated `https://xxxx.ngrok-free.app` URL.

## 3. Configure Meta WhatsApp Webhook

1. Open [Meta for Developers](https://developers.facebook.com/) → your App → **WhatsApp** → **Configuration**.
2. Under **Webhook**, click **Edit**:
   - **Callback URL**: `https://<your-tunnel-domain>/webhook`
   - **Verify Token**: exact same value as `VERIFY_TOKEN` in your `.env`
3. Click **Verify and Save** (Meta sends `GET /webhook` to validate the handshake).
4. Under **Webhook fields**, subscribe to **`messages`**.
5. Copy your **App Secret** (**App Settings → Basic**) into `META_APP_SECRET` in `.env` so every `POST /webhook` request passes `X-Hub-Signature-256` verification.
6. Set `GRAPH_API_VERSION=v26.0` (or override in `.env` if needed).

> **Tip:** Set `DEV_SKIP_SIGNATURE=true` only for local `curl` tests while `APP_ENV=development`. In `APP_ENV=production`, the app refuses to start if `DEV_SKIP_SIGNATURE=true` or if any required secret is missing.

## 4. Production Notes
- Always run with `APP_ENV=production` and `DEV_SKIP_SIGNATURE=false`.
- Terminate TLS at your reverse proxy (Caddy/Nginx/Cloudflare/PaaS) and store `.env` secrets securely.
- Back up the SQLite database (`shubhai.db`) regularly, or migrate `app/database.py` to Postgres when scaling beyond a single instance.
