<div align="center">

<img src="assets/banner.svg" alt="InstaFlow Studio Banner" width="100%" />

<br />

[![Docker Ready](https://img.shields.io/badge/Docker-Lite%20%7C%20Full-2496ED?style=for-the-badge&logo=docker&logoColor=white)](#choose-your-deployment)
[![Min VM](https://img.shields.io/badge/Min%20VM-1%20vCPU%20%2F%201%20GB%20RAM-10B981?style=for-the-badge)](#choose-your-deployment)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](#local-python-setup)
[![AI Agent Ready](https://img.shields.io/badge/AI%20Agent-1--Prompt%20Setup-A855F7?style=for-the-badge)](#-one-prompt-ai-agent-setup)
[![License: MIT](https://img.shields.io/badge/License-MIT-F59E0B?style=for-the-badge)](LICENSE)

**Plug in any Instagram account in 60 seconds for AI UGC Reel publishing, 24/7 live-stream auto-clipping, or both — on a \$0–\$5/mo 1 GB RAM VM or locally.**

[60-Second Docker Start](#-60-second-docker-quickstart) · [AI-Agent Setup](#-one-prompt-ai-agent-setup) · [Plug In Instagram](#-plug-in-any-instagram-account) · [Architecture](#-architecture)

</div>

---

## Why InstaFlow Studio?

Most Instagram automation tools are either expensive closed SaaS subscriptions, brittle single-account scripts, or heavyweight ML rigs that crash on anything smaller than a GPU desktop.

**InstaFlow Studio** packs a complete multi-account creator studio and 24/7 viral clipping engine into a single self-hosted FastAPI + Docker container that automatically adapts to **1 vCPU / 1 GB RAM VMs** (`lite`) and scales up to **full browser/face-swap workflows** (`full`).

### Two Core Modes — Mix & Match Per Account

| Mode | What It Does | Best For |
| :--- | :--- | :--- |
| **🎨 UGC Posting Studio** | Upload photos/videos or generate 9:16 UGC scenes with **Google Gemini Image AI**, preserve an account's character reference face, compile static photos into **9:16 Photo/Motion Reels** with rotating royalty-free Mixkit music, and generate AI captions + hashtags. | Theme pages, creator personas, brand UGC, daily photo-to-reel carousels. |
| **✂️ 24/7 Stream & Video Clipper** | Paste any **YouTube, Twitch, or Kick** URL—or add channels to the **24/7 Watchlist**. Captures rolling live HLS windows (120–360s), skips subscriber/members-only streams automatically, scores second-by-second audio/visual/speech virality, burns **Whisper** karaoke captions + headline banners, picks the top batch winner, and publishes on an anti-spam **1h / 2h / 4h** schedule. | Gaming clips, podcast highlights, esports, live reaction channels. |

---

## Architecture

```mermaid
flowchart LR
    UI["Web Studio UI (index.html)"] --> API["FastAPI Server (dashboard_app.py)"]
    API --> ACC["Multi-Account Store (data/accounts.json)"]
    API --> UGC["UGC Studio & FFmpeg Reel Compiler"]
    API --> SUPO["SupoClip Viral Clipper + Whisper + FFmpeg"]
    WATCH["24/7 Stream Watcher (watch_agent.py)"] --> SUPO
    WATCH --> QUEUE["Per-Account 1h/2h/4h Anti-Spam Queue"]
    UGC --> IG["Unified Instagram Client"]
    QUEUE --> IG
    IG --> GRAPH["Direct Meta Graph API (v21.0)"]
    IG --> COMP["Composio OAuth API"]
```

---

## Choose Your Deployment

| Variant | Minimum Machine | Image / Dependencies | Included Features | Launch Command |
| :--- | :--- | :--- | :--- | :--- |
| **🐳 Docker `lite` (Recommended)** | **1 vCPU, 1 GB RAM**, 10 GB disk | `python:3.11-slim` + FFmpeg + Whisper `tiny` + Gemini API | Multi-account IG, UGC upload & 9:16 Reel compiler, Gemini AI UGC, SupoClip on-demand + 24/7 Twitch/YouTube watcher | `docker compose up -d --build` |
| **🐳 Docker `full`** | **2+ vCPU, 4 GB RAM**, 20 GB disk | `lite` + Chromium (Playwright) + OpenCV + InsightFace | Everything in `lite` **plus** headless Pinterest sourcing & local InsightFace face-only swaps | `docker compose --profile full up -d --build` |
| **💻 Local Python** | Windows / macOS / Linux + **FFmpeg** | Host Python 3.11+ venv | Full native dashboard (`http://127.0.0.1:8000`) | `python start_dashboard.py` |

> [!TIP]
> Running on an **Oracle Cloud Free Tier (1 GB RAM micro)**, **Hetzner CX22**, **DigitalOcean \$6 Droplet**, or **AWS t3.micro**? Use the default `lite` Docker service — it automatically detects Docker cgroup memory/CPU limits and switches Whisper to `tiny` (`int8`) and FFmpeg to `ultrafast` so you never hit OOM.

---

## 🤖 One-Prompt AI-Agent Setup

Want an AI coding agent (**Antigravity, Claude Code, Cursor, Codex, Hermes**) to install and wire everything for you? Copy and paste this prompt inside the cloned repo:

```text
Read AGENT_SETUP.md and run `python scripts/setup.py --check --json`.
Recommend the best setup (Docker lite, Docker full, or local Python) for this machine,
ask me only for my Instagram credentials and optional Gemini API key,
run `scripts/setup.py --non-interactive --json` to configure the account,
start the service, and verify http://127.0.0.1:8000/api/health and account sync.
```

See [AGENT_SETUP.md](AGENT_SETUP.md) for the exact deterministic CLI playbook and [llms.txt](llms.txt) for the machine-readable repository map.

---

## 🐳 60-Second Docker Quickstart

```bash
# 1. Clone the repository
git clone https://github.com/jezus22222/instaflow-studio.git
cd instaflow-studio

# 2. Optional: configure .env and/or connect your first IG account via CLI
cp .env.example .env
# Or run the interactive wizard:
python3 scripts/setup.py

# 3. Start InstaFlow Studio (lite profile, 1 GB RAM safe)
docker compose up -d --build

# 4. Open the dashboard
# http://localhost:8000  (or http://<YOUR-VM-IP>:8000)
```

To upgrade to the `full` profile (Playwright Pinterest scraping + InsightFace):

```bash
docker compose --profile full up -d --build
```

All accounts, generated Reels, reference images, cookies, and watcher queues persist cleanly inside `./data` (mounted to `/app/data`).

---

## 💻 Local Python Setup (No Docker)

Prerequisites: **Python 3.11+** and **FFmpeg** (`ffmpeg` + `ffprobe` on `PATH`).

```bash
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .venv\Scripts\Activate.ps1

pip install -r requirements.txt
cp .env.example .env
python scripts/setup.py
python start_dashboard.py
```

---

## 📱 Plug In Any Instagram Account

InstaFlow Studio supports **unlimited Instagram accounts** side-by-side. Connect accounts via **UI (`+ Connect IG`)**, **`scripts/setup.py`**, or **`.env`** auto-bootstrap on first boot.

### Option A: Direct Meta / Instagram Graph API (No Middleman)

1. Convert your Instagram account to **Professional (Creator or Business)**.
2. Generate an Instagram Graph API / Instagram Login **Access Token** with permissions:
   - `instagram_basic` (or `instagram_business_basic`)
   - `instagram_content_publish` (or `instagram_business_content_publish`)
   - `instagram_manage_insights` & `instagram_manage_comments` (optional, for post metrics & engager tracking)
3. Open **Connect IG** in the dashboard (or pass `--provider graph_api --access-token ...` to `scripts/setup.py`):
   - Paste your **Access Token**
   - Leave **IG User ID** blank to auto-discover it via `/me`, or enter it explicitly
   - Choose `graph.instagram.com/v21.0` (Instagram Login token) or `graph.facebook.com/v21.0` (Facebook Page-linked token)
   - Toggle **UGC Posting Studio** and/or **24/7 Stream & Video Clipping**

### Option B: Composio OAuth

1. Add `COMPOSIO_API_KEY` and `COMPOSIO_USER_ID` in **Settings** (or `.env`).
2. Connect an Instagram account in Composio.
3. Click **Connect IG &rarr; Composio OAuth &rarr; Discover** to import connected `ca_*` accounts in one click.

---

## 🔒 Security & Production VM Notes

- **Dashboard Authentication**: Set `DASHBOARD_PASSWORD=your_strong_password` in `.env` whenever exposing port `8000` on a public VM. All routes except `/api/health` and `/public-media/*` require HTTP Basic Auth or `X-API-Key`.
- **Self-Hosted Media URLs (`PUBLIC_BASE_URL`)**: Instagram's Graph API fetches uploaded Reels/images from an HTTPS URL. Set `PUBLIC_BASE_URL=https://your-domain.com` (behind Caddy/Nginx TLS) to serve temporary 15-minute signed `/public-media/{token}` URLs directly from your VM without touching third-party temporary hosts.
- **Privacy Check**: Run `python scripts/privacy_check.py` anytime to verify zero leaked tokens, keys, or personal data in your workspace.

---

## Project Layout

```text
instaflow-studio/
├── dashboard_app.py        # FastAPI server, auth middleware & multi-account API
├── index.html              # Single-file dark studio UI (UGC + Clipper + Accounts)
├── config.py               # .env loader, atomic JSON, path guards & cgroup telemetry
├── account_store.py        # Persistent multi-account registry (data/accounts.json)
├── instagram_client.py     # Unified Direct Graph API + Composio IG publisher
├── influencer_pipeline.py  # Gemini UGC gen, FFmpeg 9:16 Reels, optional InsightFace
├── supoclip_agent.py       # Viral audio/visual detector, Whisper karaoke & 9:16 render
├── watch_agent.py          # 24/7 Twitch/YouTube monitor & 1h/2h/4h publish queue
├── ai_assistant.py         # Niche & persona-aware Gemini ideas & captions
├── start_dashboard.py      # Cross-platform launcher
├── scripts/
│   ├── setup.py            # Human & AI-agent setup wizard (--check, --non-interactive)
│   └── privacy_check.py    # Pre-commit secret & PII hygiene scanner
├── audio_library/          # 5 Mixkit Free License background tracks + catalog.json
├── tests/                  # Offline unit & integration test suite
├── Dockerfile              # Multi-stage `lite` (1GB VM) and `full` images
├── docker-compose.yml      # Ready-to-run Docker Compose setup
├── AGENT_SETUP.md          # Deterministic AI-agent installation guide
└── llms.txt                # Concise LLM/agent repository index
```

## Contributing & License

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md). Released under the [MIT License](LICENSE).
