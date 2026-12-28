# DrugShield AI

DrugShield AI is a **local, simulation-only decision-support prototype**. It analyzes messages, image attachments, and QR payloads created in fictional **WhatsApp-**, **Telegram-**, and **Instagram-style** chat simulators, and routes flagged conversations into an authenticated command centre dashboard for human review. It does not connect to live social-media accounts or collect real-user conversations.

---

## Key Features

* **Three Independent Chat Simulators:**
  * **WhatsApp Simulator** (`http://127.0.0.1:8090`) — toggle Sender/Target vs. Analyst/You with the **`👤` / `💬`** composer button or **`Alt + S`**.
  * **Telegram Simulator** (`http://127.0.0.1:8001`) — toggle Sender/Target vs. Analyst/You with the **`👤` / `💬`** composer button or **`Alt + S`**.
  * **Instagram Simulator** (`http://127.0.0.1:8080`) — switch Sender/Target vs. Undercover Buyer using the **`Sending as`** dropdown below the chat.
* **Cumulative 4-Flag Threshold (Cross-Platform Isolated):**
  * Each conversation is tracked independently under `channel:conversation_id` with thread-safe SQLite (`WAL` mode + locks).
  * Benign filler messages do **not** reset the flagged count, and all three platforms can trigger simultaneously without blocking or colliding with each other.
  * Analyst/outgoing messages (`sender_id` starting with `analyst:`) never count toward the target's threshold.
* **Smart Buyer Bot (Multi-Turn Negotiation & 5s Delays):**
  * After 4 flagged messages (text and/or decoded QR payloads), the bot waits **5 seconds**, picks one flagged substance from those messages, and asks the seller for the total price for a quantity (e.g., `3g of weed`).
  * If the seller clarifies or replies without a price, the bot specifies the requested item and asks again after **5 seconds**.
  * Extracts quoted amounts (`3k`, `2.5k per gram`, `rs 4,200/-`, `₹1,800`, plain amounts `100`–`500000`, multiplying *per-gram* rates automatically).
  * Waits **5 seconds**, sends `Got it bro, sending INR <amount> through UPI.`, then waits **5 seconds** and sends the receipt link displaying that exact negotiated amount (on both the receipt card and downloadable `.txt` receipt).
* **QR Code, VPA & Image Analysis:**
  * Accepts JPEG, PNG, and WebP image uploads (up to 5 per message).
  * Decodes QR payloads (deduplicated) with `zxing-cpp`/OpenCV, runs keyword matching against normalized QR text even when no caption is provided, extracts candidate UPI/VPAs (`vpa_candidates`) into the threat DB and graph export, and scores images with `models/registry/image_analysis.joblib`.
* **Command Centre Dashboard (`http://127.0.0.1:8000`):**
  * Authenticated reviewer portal with live **Deploy / Live Location Map** pop-up and immediate alert chime when the receipt link is opened.
  * Includes an **Open Case Queue** button inside the deploy pop-up, live case metrics/charts, interactive 3D entity relationship graph, **Reset Environment** button, and **User management** for admins.
  * Each chat uses a fictional **Simulated locality** field to map cases to Bangalore North, East, South, or West.

---

## One-Time Setup

Use **Python 3.11+** and **Node.js 18+**.

```powershell
cd D:\Major_project\DrugShield_AI

# 1. Install Python dependencies (recommended: inside a virtual environment)
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

# 2. Create local environment file
Copy-Item .env.example .env

# 3. Install Node dependencies for all three simulators
cd D:\Major_project\DrugShield_AI\simulations\whatsapp  ; npm install
cd D:\Major_project\DrugShield_AI\simulations\telegram  ; npm install
cd D:\Major_project\DrugShield_AI\simulations\instagram ; npm install
cd D:\Major_project\DrugShield_AI
```

### Configure secrets & dashboard login

The API fails closed if `DRUGSHIELD_AUTH_SECRET`, `DRUGSHIELD_DATA_ENCRYPTION_KEY`, or user accounts are missing.

1. Generate strong local secrets in PowerShell and place them in `.env` (never commit `.env`):

   ```powershell
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
   ```

2. Configure a dashboard login account using **either** option:
   * **Recommended (hashed password in `.env`):**

     ```powershell
     python -m src.security.manage_users admin1 admin
     ```

     Copy the printed JSON object into the `DRUGSHIELD_USERS_JSON=[...]` array in `.env` (in Compose, wrap the whole JSON value in single quotes).
   * **Local development shortcut (`credentials.json`, already gitignored):**
     Create `D:\Major_project\DrugShield_AI\credentials.json`:

     ```json
     {
       "users": [
         {
           "username": "admin",
           "password": "<your-local-password>",
           "roles": ["admin", "reviewer"]
         }
       ]
     }
     ```

     The backend reads `credentials.json` on each login request. Never commit plain-text passwords or expose this outside local development.

Roles:
* `simulator` — submit simulation events.
* `reviewer` — view station-assigned cases, evidence, attachments, graph, and record review decisions.
* `admin` — all reviewer actions plus model status, metrics, and **User management** (create/enable/disable reviewers, assign stations, reset passwords).

---

## Running the Project

### Option A — Start everything in one command (recommended)

Starts the FastAPI dashboard backend (`:8000`) and spawns WhatsApp (`:8090`), Telegram (`:8001`), and Instagram (`:8080`) in the background:

```powershell
cd D:\Major_project\DrugShield_AI
python main.py
```

### Option B — Start each service in its own terminal (for live logs)

**Terminal 1 — Dashboard & API (`:8000`):**
```powershell
cd D:\Major_project\DrugShield_AI
uvicorn src.api.app:app --host 127.0.0.1 --port 8000
```

**Terminal 2 — WhatsApp Simulator (`:8090`):**
```powershell
cd D:\Major_project\DrugShield_AI
npm run start:whatsapp
```

**Terminal 3 — Telegram Simulator (`:8001`):**
```powershell
cd D:\Major_project\DrugShield_AI
npm run start:telegram
```

**Terminal 4 — Instagram Simulator (`:8080`):**
```powershell
cd D:\Major_project\DrugShield_AI
npm run start:instagram
```

### Local URLs

| Service | URL | Notes |
| --- | --- | --- |
| **Dashboard (Command Centre)** | `http://127.0.0.1:8000` | Sign in with your configured account |
| **API Docs (Swagger)** | `http://127.0.0.1:8000/docs` | Disabled when `DRUGSHIELD_ENV=production` |
| **WhatsApp Simulator** | `http://127.0.0.1:8090` | Sender toggle: `👤` / `💬` or `Alt + S` |
| **Telegram Simulator** | `http://127.0.0.1:8001` | Sender toggle: `👤` / `💬` or `Alt + S` |
| **Instagram Simulator** | `http://127.0.0.1:8080` | Sender toggle: `Sending as` dropdown |

---

## Simulation Flow & Testing

1. Open the dashboard (`http://127.0.0.1:8000`), sign in, and click once inside the tab if needed so the browser unlocks audio alerts.
2. Open any simulator (WhatsApp, Telegram, or Instagram), select the **Target/Dealer** sender side, and send **4 flagged messages** (for example: `weed`, `coke`, `mcat`, `ganja`, `lsd`, `ice`, Hinglish terms like `maal`/`ghass`, or a drug-labeled UPI QR image like `upi_qr_dealer.png`).
3. Wait **5 seconds**: the Smart Buyer Bot selects one flagged substance and asks the rate for `2g` / `3g` / `5g`.
4. Reply with a price (e.g., `4500` or `2.5k per gram`).
5. Wait **5 seconds** for the UPI confirmation message, then **5 seconds** for the receipt link containing the exact negotiated amount.
6. Click the receipt link — the dashboard triggers the **Deploy / Live Location Map** pop-up with an immediate alert chime and an **Open Case Queue** button.

To reset simulation databases, in-memory bot sessions, and temporary uploads:
* Click **Reset Environment** in the dashboard header, **or**
* Run `npm run reset` (calls `python scripts/reset_simulations.py`).

### Optional: build check for Instagram

```powershell
cd D:\Major_project\DrugShield_AI\simulations\instagram
npm run build
```

---

## Common Troubleshooting

* **`Message was not sent because backend analysis failed: Cannot reach DrugShield API...` (or `Failed to fetch`):**
  Make sure the FastAPI backend is actually running on port `8000` (`python main.py` or `uvicorn src.api.app:app --host 127.0.0.1 --port 8000`), `.env` exists, and hard-refresh the simulator tab (`Ctrl + Shift + R`).
* **`Origin is not allowed` on dashboard login:**
  Confirm `http://localhost:8000` and `http://127.0.0.1:8000` (plus `8001`, `8080`, `8090`) are listed in `DRUGSHIELD_CORS_ORIGINS` in `.env`, then restart the API server. *(In `DRUGSHIELD_ENV=development`, `config/settings.py` also ensures all standard local loopback simulator origins are included automatically.)*
* **`Error: Cannot find module 'express'`:**
  Run `npm install` inside `simulations\whatsapp` or `simulations\telegram`.
* **`RuntimeError: DRUGSHIELD_AUTH_SECRET must contain at least 32 characters`:**
  Copy `.env.example` to `.env` before starting `uvicorn` or `python main.py`.
* **Updates not appearing after code changes:**
  Stop and restart the Python server (`Ctrl + C`, then rerun), and hard-refresh your browser (`Ctrl + Shift + R`).
* **No alert sound after a browser refresh:**
  Modern browsers block autoplay audio until you interact with the tab once — click anywhere inside the dashboard tab after refresh to unlock audio.

---

## API Contract & Key Endpoints

`POST /api/v1/simulation-events` accepts `multipart/form-data`:
* `event_json`: JSON with `schema_version` (`1`), `channel` (`instagram`, `telegram`, or `whatsapp`), `message_id`, `conversation_id`, `sender_id`, `sender_display_name`, `recipient_id`, `recipient_display_name`, optional ISO `timestamp`, `text`, and optional `simulated_locality`.
* `files`: zero to five JPEG, PNG, or WebP images (size controlled by `MAX_ATTACHMENT_BYTES`).

```json
{
  "schema_version": 1,
  "channel": "instagram",
  "message_id": "message-001",
  "conversation_id": "conversation-001",
  "sender_id": "participant-a",
  "sender_display_name": "Fictional sender",
  "recipient_id": "analyst:conversation-001",
  "recipient_display_name": "You",
  "timestamp": "2026-12-27T12:00:00Z",
  "text": "Message text",
  "simulated_locality": "Jayanagar"
}
```

Duplicate `(channel, conversation_id, message_id)` submissions return HTTP `409`.

Key routes:
* `GET /api/v1/health` / `GET /api/v1/ready` — API health and DB/encryption readiness
* `POST /api/v1/auth/token`, `POST /api/v1/auth/logout`, `GET /api/v1/auth/me` — HttpOnly cookie authentication
* `GET /api/v1/models` — model artifact and metrics status (`admin`)
* `POST /api/v1/simulation-events` — ingest, analyze, and evaluate threshold/Smart Buyer Bot hooks
* `POST /api/v1/simulation-state/reset` — reset threshold/session state for one `channel` (`instagram`, `telegram`, `whatsapp`) and `conversation_id`
* `POST /api/v1/simulation/reset` — full simulation environment reset
* `GET /api/v1/cases`, `GET /api/v1/cases/{case_id}`, `POST /api/v1/cases/{case_id}/review` — case queue and append-only human review decisions (`accept`, `further_review`, `dismiss`)
* `GET /api/v1/cases/{case_id}/attachments/{attachment_id}` — retrieve encrypted evidence images
* `GET /api/v1/graph` — aggregated participants, messages, attachments, and candidate VPA links
* `GET /api/v1/dispatch/alerts`, `GET /api/v1/honeypot/logs`, `WS /api/v1/ws/dispatch` — live dashboard alerts and scenario activity
* `GET /api/v1/invoice/{tracking_token}` — simulated payment receipt displaying the negotiated amount
* `GET /api/v1/cases/{token_or_id}/report` — printable evidence docket

---

## Docker, Maintenance & Evaluation

Run the hardened local container (after configuring `.env`):
```powershell
docker compose up --build
```
The container binds only to `127.0.0.1:8000` with a read-only root filesystem, unprivileged user, dropped Linux capabilities, and a Docker named volume for runtime state.

Retention & backups:
```powershell
python scripts/retention_cleanup.py
python scripts/backup_runtime.py
# Or inside Docker:
docker compose exec api python scripts/retention_cleanup.py
docker compose exec api python scripts/backup_runtime.py
```

Hinglish classifier evaluation (`data/evaluation/hinglish_simulation_messages.csv`):
```powershell
python ml/evaluate_nlp_classifier.py
```

Train the supplied image baseline from local dataset ZIPs:
```powershell
python ml/train_image_classifier.py --drug-zip "PATH_TO_DRUG_DETECTION.zip" --pill-zip "PATH_TO_PILLS.zip"
```

---

## Current Scope & Limitations

* **Text classifier & keyword matcher:** The CardiffNLP-based text classifier predicts drug-related topic (not intent), and `data/evaluation/hinglish_simulation_messages.csv` is an empty template. If the reviewed slang CSV is absent (`lexicon_status: missing_reviewed_dataset`), the keyword matcher still flags configured terms in message text and decoded QR payloads.
* **Image models:** `image_analysis.joblib` was trained on a small dataset; visual outputs are evidence candidates only. `IMAGE_DRUG_REVIEW_THRESHOLD` defaults to `0.95` in `.env.example`, so image probabilities below `0.95` do not independently trigger review unless paired with flagged text/QR terms.
* **QR & attachments:** QR decoding and VPA extraction work on JPEG, PNG, and WebP images. Plain-text OCR outside QR codes is intentionally not wired, and non-image uploads (PDF/audio/docs) are rejected with HTTP `415`.
* **Thresholds & review:** All scores and triggers are uncalibrated development settings for simulation only; human review is required for every case. Review decisions are append-only and do not automatically retrain models.

---

## Safety & Deployment Boundary

* The API encrypts event payloads, analysis output, reports, review notes, and uploaded images at rest and omits message contents from request logs.
* Browser geolocation permission cannot be silently bypassed or masked by standard web pages; this prototype uses fictional **Simulated locality** values for station routing rather than covert device tracking.
* This repository remains a **local simulation decision-support prototype**, not a production law-enforcement deployment. Do not expose the Node simulator services (`8090`, `8001`, `8080`) or development server beyond `localhost` / loopback without TLS, managed secrets, off-host backups, durable monitoring, and a full security/privacy review. See `docs/SECURITY_OPERATIONS.md` for operational details.
