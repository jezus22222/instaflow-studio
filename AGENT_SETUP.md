# AI-Agent Installation & Configuration Playbook (`AGENT_SETUP.md`)

Follow these exact deterministic steps when asked by a user to install, configure, or launch **InstaFlow Studio**.

## Step 1: Inspect Host Environment
Run the built-in preflight script:
```bash
python3 scripts/setup.py --check --json
```
*(Use `python` on Windows if `python3` is not aliased.)*

Inspect the returned JSON:
- `docker.available` & `docker_compose.available`
- `ffmpeg.available` (required only for **local Python** mode; Docker bundles FFmpeg automatically)
- `telemetry.ram_total_mb` & `telemetry.cpu_count`
- `recommended_profile`: `"lite"` (`< 3800 MB` RAM) or `"full"` (`>= 3800 MB` RAM)

## Step 2: Recommend Mode & Ask Only for Missing Credentials
Recommend:
- **Docker `lite`** (`docker compose up -d --build`) for any minimal Linux/cloud VM (`1–2 GB RAM`), OR
- **Docker `full`** (`docker compose --profile full up -d --build`) if the user explicitly wants Playwright Pinterest scraping or InsightFace swaps on `>= 4 GB RAM`, OR
- **Local Python** (`python start_dashboard.py`) if Docker is unavailable and Python 3.11+ + FFmpeg are present.

Ask the user for ONLY what is needed (never invent or guess tokens):
1. **Instagram connection method**:
   - **Direct Meta Graph API**: `access_token` (and optional `ig_user_id`, `graph_api_base`)
   - **OR Composio**: `composio_api_key`, `composio_user_id`, `composio_account_id` (`ca_...`)
2. **Desired modes for this account**: `ugc`, `clipping`, or `ugc,clipping` (default).
3. **Optional `GEMINI_API_KEY`**: enables AI highlight curation, topic ideas, viral captions, and Gemini UGC image generation.
4. **Optional Watchlist channels**: e.g. `twitch:<handle>` or `youtube:@<handle>`.
5. **Security on public VMs**: ask for a `DASHBOARD_PASSWORD` if binding port `8000` on a public internet IP.

## Step 3: Configure Non-Interactively in One Command
Do NOT hand-edit `data/accounts.json` or `.env`. Use `scripts/setup.py`:

### Example A — Direct Meta Graph API + 24/7 Twitch Clipper
```bash
python3 scripts/setup.py \
  --non-interactive --json --verify \
  --provider graph_api \
  --access-token "$USER_IG_TOKEN" \
  --modes "ugc,clipping" \
  --niche "Gaming Highlights" \
  --gemini-key "$USER_GEMINI_KEY" \
  --dashboard-password "$USER_DASHBOARD_PASSWORD" \
  --watch "twitch:somechannel"
```

### Example B — Composio Provider
```bash
python3 scripts/setup.py \
  --non-interactive --json --verify \
  --provider composio \
  --composio-api-key "$USER_COMPOSIO_KEY" \
  --composio-user-id "$USER_COMPOSIO_UID" \
  --composio-account-id "$USER_CA_ID" \
  --modes "ugc,clipping"
```

Check JSON output:
- `"status": "ok"`
- `"verified": true` (or report `"verify_error"` clearly to the user if token permissions/expiry failed).

## Step 4: Launch the Service
- **Docker (`lite`)**:
  ```bash
  docker compose up -d --build
  ```
- **Docker (`full`)**:
  ```bash
  docker compose --profile full up -d --build
  ```
- **Local Python**:
  ```bash
  pip install -r requirements.txt
  python start_dashboard.py
  ```

## Step 5: Verify Running Health & Account Connection
Poll `/api/health` until HTTP 200 and `"status": "ok"`:
```bash
curl -fsS http://127.0.0.1:8000/api/health
```
Verify the connected account works live (pass `-u "admin:$DASHBOARD_PASSWORD"` if `DASHBOARD_PASSWORD` was set):
```bash
curl -fsS -X POST "http://127.0.0.1:8000/api/accounts/<ACCOUNT_ID>/test"
```

Report the dashboard URL (`http://localhost:8000` or `http://<VM_IP>:8000`), active profile (`lite`/`full`), connected Instagram `@username`, and configured watchlist channels.
