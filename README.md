<div align="center">

<img src="assets/banner.svg" alt="InstaFlow Studio v2.0 Banner" width="100%" />

<br />

[![CI & Privacy Scan](https://github.com/jezus22222/instaflow-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/jezus22222/instaflow-studio/actions/workflows/ci.yml)
[![Docker Ready](https://img.shields.io/badge/Docker-Lite%20%7C%20Full-2496ED?style=for-the-badge&logo=docker&logoColor=white)](#choose-your-deployment)
[![Min VM](https://img.shields.io/badge/Min%20VM-1%20vCPU%20%2F%201%20GB%20RAM-10B981?style=for-the-badge)](#choose-your-deployment)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](#local-python-setup)
[![AI Agent Ready](https://img.shields.io/badge/AI%20Agent-1--Prompt%20Setup-A855F7?style=for-the-badge)](#-one-prompt-ai-agent-setup)
[![License: MIT](https://img.shields.io/badge/License-MIT-F59E0B?style=for-the-badge)](LICENSE)

**Self-hosted multi-account Instagram automation OS — AI UGC &amp; Multi-Slide Carousels, Gemini Vision Forensic QC, 24/7 Twitch/YouTube/Kick Stream Auto-Clipper, Whop Content Rewards Autopilot, and 30-Day Analytics in one Docker container.**

[60-Second Docker Start](#-60-second-docker-quickstart) · [What's New in v2.0](#-whats-new-in-v20) · [AI-Agent Setup](#-one-prompt-ai-agent-setup) · [Architecture](#-architecture) · [Plug In Instagram](#-plug-in-any-instagram-account)

</div>

---

## ⚡ Why InstaFlow Studio?

Running a modern creator network or clipping operation usually means stitching together **4–5 expensive SaaS tools** (\$180+/mo) that lock your data behind seat limits, rate caps, and opaque queues.

**InstaFlow Studio v2.0** replaces the entire stack with a single open-source **FastAPI + FFmpeg + Whisper + Gemini** container that runs comfortably on a **\$0–\$5/mo 1 vCPU / 1 GB RAM cloud VM** (`lite`) and scales up to full browser/face-reference workflows (`full`).

| Capability | Typical Paid SaaS Stack | **InstaFlow Studio v2.0 (Self-Hosted)** |
| :--- | :--- | :--- |
| **AI Stream Auto-Clipping + Karaoke Captions** | \$29–\$99/mo (credit caps) | **Unlimited** — local Whisper + FFmpeg 9:16 + viral Z-score detector |
| **Multi-Account Reels &amp; Carousels Scheduler** | \$25–\$80/mo per seat | **Unlimited accounts** — Direct Meta Graph API v21.0 or Composio |
| **AI UGC Studio + In-Place Preview Editor** | \$39–\$79/mo | **Bring your own Gemini key** — generation, edits + 1-click undo |
| **Forensic Vision QC &amp; Anti-Slop Captions** | Not included | **Built-in** — 5-point artifact gate + vision-grounded captions |
| **Whop Content Rewards Bounty Autopilot** | Custom agency scripts | **Built-in** — rule auditor, VOD dedup, post-publish auto-submit |
| **30-Day Funnel Analytics &amp; Cadence Alerts** | \$20–\$50/mo | **Built-in** — views, reach, saves, ER%, non-follower %, alerts |
| **Hosting Cost** | **\$150–\$300+/mo** | **\$0–\$5/mo** (Oracle Free Tier / Hetzner / local PC) |

---

## 🔥 What's New in v2.0

- **🖼️ Multi-Slide Carousel Studio &amp; Publisher** — Build 2–10 slide Instagram Carousels with AI-generated cohesive storylines (`POST /api/ugc/carousel/propositions`) and publish natively via Meta Graph API (`CAROUSEL`) or Composio.
- **🛡️ Forensic Vision QC Gate** — Before publishing, audit any generated image or video frame (optionally side-by-side against your character reference) across **5 AI failure modes** (`garbled_text_or_signs`, `broken_phone_ui`, `wardrobe_or_prop_glitches`, `anatomy_or_hands`, `identity_drift`) with a `0–100` score and pass/review/fail verdict.
- **👁️ Vision-Grounded Anti-Slop Captions** — Gemini Vision actually *looks* at your image or extracted video frame so captions never hallucinate locations/props, while `validate_and_clean_caption()` automatically strips leaked `SEO:`/`Caption:` labels and spam tags (`#fyp`, `#explorepage`, `#viralreels`).
- **✏️ Interactive AI Preview Editor + 1-Click Revert** — Refine lighting, outfits, or props in-place with natural-language instructions while automatic snapshots let you undo any edit instantly.
- **💰 Whop Content Rewards Autopilot** — Connect a Whop Creator session, discover &amp; audit paid clipping campaigns (deterministic + Gemini compliance checks blocking NSFW/account-exclusivity rules), deduplicate source VODs with `?t=` timestamp precision, clip via SupoClip, and auto-submit published Reel permalinks with automatic retry queues.
- **📊 30-Day Creator Analytics Engine** — Track 30-day funnel views, reach, profile visit rate, non-follower reach %, median views, engagement rate, media mix (Reels vs Carousels vs Photos), and actionable growth alerts per account.
- **🎬 Direct MP4 &amp; Timestamp-Aware SupoClip** — Clip straight from direct `.mp4/.mov/.webm` URLs (SSRF-guarded, 250 MB cap) and honor Twitch VOD / YouTube `?t=` start offsets alongside live HLS capture.
- **🎵 Non-Repeating Audio Mastering** — Persisted rotation across 5 Mixkit Free License tracks with clean FFmpeg fade-out mastering.

---

## 🧩 Four Core Engines — Mix &amp; Match Per Account

| Engine | What It Does | Best For |
| :--- | :--- | :--- |
| **🎨 AI UGC &amp; Carousels** | Upload photos/videos or generate 9:16 UGC scenes with **Google Gemini**, refine previews in-place with 1-click revert, build **2–10 slide Carousels**, or compile static photos into **9:16 Photo/Motion Reels** with rotating royalty-free music. | Theme pages, creator personas, brand UGC, high-save carousels. |
| **🛡️ Vision QC &amp; Captions** | 5-point Gemini Vision forensic quality audit + multimodal vision-grounded captioning with automatic anti-slop &amp; banned-hashtag stripping. | Keeping AI &amp; creator feeds authentic and spam-free. |
| **✂️ 24/7 Stream Clipper** | Paste any **YouTube, Twitch, Kick, or Direct MP4** URL—or add channels to the **24/7 Watchlist**. Captures rolling live HLS windows (120–360s), auto-skips subscriber/members-only streams, scores second-by-second audio/visual/speech virality, burns **Whisper** karaoke captions + headline banners, and publishes on an anti-spam **1h / 2h / 4h** schedule. | Gaming clips, podcasts, esports, live reaction channels. |
| **💰 Whop Bounty Autopilot** | Discovers &amp; audits paid Whop Content Rewards campaigns, enforces compliance rules &amp; required `@mentions`/`#hashtags`, prevents VOD/Reel duplicates, and auto-submits published IG permalinks with retry handling. | Monetized clipping pages running paid creator bounties. |

---

## 🏗️ Architecture

<div align="center">
<img src="assets/pipeline.svg" alt="InstaFlow Studio v2.0 Pipeline Architecture" width="100%" />
</div>

```mermaid
flowchart LR
    UI["Dark Studio UI (index.html)"] --> API["FastAPI Server (dashboard_app.py)"]
    API --> ACC["Multi-Account Store (data/accounts.json)"]
    API --> UGC["UGC Studio, Carousels & Preview Editor"]
    API --> QC["Gemini Vision QC & Anti-Slop Captions"]
    API --> SUPO["SupoClip Viral Clipper + Whisper + FFmpeg"]
    API --> WHOP["Whop Bounty Auditor & Auto-Submitter"]
    WATCH["24/7 Stream Watcher (watch_agent.py)"] --> SUPO
    WHOP --> SUPO
    WATCH --> QUEUE["Per-Account 1h/2h/4h Anti-Spam Queue"]
    UGC --> IG["Unified Instagram Client"]
    QUEUE --> IG
    IG --> GRAPH["Direct Meta Graph API v21.0"]
    IG --> COMP["Composio OAuth v3.1"]
    IG --> ANALYTICS["30-Day Creator Analytics & Alerts"]
```

---

## 🐳 Choose Your Deployment

| Variant | Minimum Machine | Image / Dependencies | Included Features | Launch Command |
| :--- | :--- | :--- | :--- | :--- |
| **🐳 Docker `lite` (Recommended)** | **1 vCPU, 1 GB RAM**, 10 GB disk | `python:3.11-slim` + FFmpeg + Whisper `tiny` + Gemini API | Multi-account IG, UGC &amp; Carousels, Vision QC, 9:16 Reel compiler, SupoClip + 24/7 Watcher, Whop Autopilot, Analytics | `docker compose up -d --build` |
| **🐳 Docker `full`** | **2+ vCPU, 4 GB RAM**, 20 GB disk | `lite` + Chromium (Playwright) + OpenCV + InsightFace | Everything in `lite` **plus** headless Pinterest sourcing &amp; local InsightFace swaps | `docker compose --profile full up -d --build` |
| **💻 Local Python** | Windows / macOS / Linux + **FFmpeg** | Host Python 3.11+ venv | Full native studio at `http://127.0.0.1:8000` | `python start_dashboard.py` |

> [!TIP]
> Running on an **Oracle Cloud Free Tier (1 GB RAM micro)**, **Hetzner CX22**, **DigitalOcean \$6 Droplet**, or **AWS t3.micro**? Use the default `lite` Docker service — `config.py` automatically detects Docker cgroup memory/CPU limits and switches Whisper to `tiny` (`int8`) and FFmpeg to `ultrafast` so you never hit OOM.

---

## 🤖 One-Prompt AI-Agent Setup

Want an AI coding agent (**Antigravity, Claude Code, Cursor, Codex**) to install, configure, and verify everything automatically? Paste this inside the cloned repo:

```text
Read AGENT_SETUP.md and run `python scripts/setup.py --check --json`.
Recommend the best setup (Docker lite, Docker full, or local Python) for this machine,
ask me only for my Instagram credentials and optional Gemini API key,
run `scripts/setup.py --non-interactive --json` to configure the account,
start the service, and verify http://127.0.0.1:8000/api/health and account sync.
```

See [AGENT_SETUP.md](AGENT_SETUP.md) for the deterministic CLI playbook and [llms.txt](llms.txt) for the concise agent repository index.

---

## 🚀 60-Second Docker Quickstart

```bash
# 1. Clone the repository
git clone https://github.com/jezus22222/instaflow-studio.git
cd instaflow-studio

# 2. Configure .env (or launch the interactive setup wizard)
cp .env.example .env
python3 scripts/setup.py

# 3. Start InstaFlow Studio (lite profile, 1 GB RAM safe)
docker compose up -d --build

# 4. Open the dashboard
# http://localhost:8000  (or http://<YOUR-VM-IP>:8000)
```

To enable the `full` profile (Playwright Pinterest scraping + InsightFace):

```bash
docker compose --profile full up -d --build
```

All accounts, generated Reels, carousels, reference images, Whop state, cookies, and watcher queues persist cleanly inside `./data` (mounted to `/app/data`) and are strictly gitignored.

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

Connect **unlimited Instagram accounts** side-by-side via the UI (**`+ Connect IG`**), **`scripts/setup.py`**, or **`.env`** auto-bootstrap on first boot.

### Option A: Direct Meta / Instagram Graph API (Zero Middleman)

1. Switch your Instagram account to **Professional (Creator or Business)**.
2. Generate an Instagram Graph API / Instagram Login **Access Token** with:
   - `instagram_basic` (or `instagram_business_basic`)
   - `instagram_content_publish` (or `instagram_business_content_publish`)
   - `instagram_manage_insights` &amp; `instagram_manage_comments` *(optional, for 30-day analytics &amp; engager tracking)*
3. Click **`+ Connect IG`** in the dashboard (or run `scripts/setup.py --provider graph_api --access-token ...`):
   - Paste your **Access Token** (stored locally in `data/accounts.json`, redacted in API responses)
   - Leave **IG User ID** blank to auto-discover it via `/me`, or enter it explicitly
   - Choose `graph.instagram.com/v21.0` (Instagram Login) or `graph.facebook.com/v21.0` (Page-linked)
   - Toggle **UGC &amp; Carousels**, **24/7 Clipper**, or both

### Option B: Composio OAuth

1. Add `COMPOSIO_API_KEY` and `COMPOSIO_USER_ID` in **Settings** (or `.env`).
2. Connect an Instagram account in Composio.
3. Click **`+ Connect IG → Composio OAuth → Discover`** to import connected accounts in one click.

---

## 🔒 Security, Privacy &amp; Production Hardening

- **Optional Auth Middleware**: Set `DASHBOARD_PASSWORD` (or `DASHBOARD_API_KEY`) in `.env` whenever binding port `8000` publicly. Protects all endpoints except `/api/health` and signed `/public-media/*` tokens.
- **Zero-Third-Party Media Staging (`PUBLIC_BASE_URL`)**: Set `PUBLIC_BASE_URL=https://your-domain.com` behind Caddy/Nginx TLS to serve 15-minute signed `/public-media/{token}` URLs straight to Instagram's servers.
- **SSRF &amp; Path-Traversal Guards**: Strict `os.path.commonpath` file-boundary resolution (`config.safe_resolve_under`), allowlisted `*.pinimg.com` thumbnail proxy, public-IP verification on direct MP4 downloads &amp; external campaign briefs, and atomic JSON/env writes.
- **Automated Secret &amp; Media Hygiene Gate**: CI runs `python scripts/privacy_check.py` on every push to guarantee zero leaked `.env` files, API keys, session cookies, reference photos, or rendered videos. See [SECURITY.md](SECURITY.md).

---

## 📁 Project Structure

```text
instaflow-studio/
├── dashboard_app.py        # FastAPI server, auth middleware, UGC/Carousel/QC/Analytics/Clipper/Whop APIs
├── index.html              # Single-file dark studio UI (UGC & Carousels + Clipper + Whop + Analytics)
├── config.py               # .env loader, atomic JSON, path guards & Docker cgroup telemetry
├── account_store.py        # Multi-account registry (data/accounts.json) with secret redaction
├── instagram_client.py     # Unified Direct Meta Graph API v21.0 + Composio client (Reels, Photos, Carousels, Insights)
├── ai_assistant.py         # Vision QC auditor, vision-grounded anti-slop captions & carousel planner
├── influencer_pipeline.py  # Gemini UGC gen & preview editor, 9:16 FFmpeg Reels, non-repeating Mixkit audio
├── supoclip_agent.py       # Viral highlight detector, Whisper karaoke captions, Direct MP4 & live HLS renderer
├── watch_agent.py          # 24/7 Twitch/YouTube monitor, 1h/2h/4h anti-spam queue & Whop post-publish hook
├── whop_client.py          # Whop Content Rewards session manager, cookie importer & clip submitter
├── whop_campaign_agent.py  # Autonomous campaign discovery, compliance auditor & source resolver
├── whop_used_tracker.py    # Thread-safe VOD (?t= aware) & Reel deduplication tracker
├── scripts/
│   ├── setup.py            # Human & AI-agent setup CLI (--check, --non-interactive, --verify)
│   └── privacy_check.py    # Pre-commit & CI secret, cookie, and media leak scanner
├── audio_library/          # 5 Mixkit Free License background tracks + catalog.json
├── assets/                 # Hero banner & pipeline architecture SVGs
├── tests/                  # Offline unit & integration test suite (v1 + v2 coverage)
├── Dockerfile              # Multi-stage `lite` (1GB VM) and `full` images
├── docker-compose.yml      # Ready-to-run Docker Compose setup
├── AGENT_SETUP.md          # Deterministic AI-agent installation guide
├── CHANGELOG.md            # Release history (v1.0 → v2.0)
├── SECURITY.md             # Security architecture & disclosure policy
└── llms.txt                # Concise LLM/agent repository index
```

---

## 🤝 Contributing &amp; License

Contributions, feature ideas, and PRs are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
If InstaFlow Studio saves you time or SaaS bills, consider giving the repo a **⭐ Star**!

Released under the [MIT License](LICENSE).
