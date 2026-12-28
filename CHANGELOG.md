# Changelog

All notable changes to **InstaFlow Studio** are documented here.

## [2.0.0] - 2026-12-28

### Added
- **Multi-Slide Instagram Carousel Studio & Publisher**
  - Per-account persistent Carousel tray (`GET/POST /api/ugc/carousel*`) supporting 2–10 slides.
  - Native `CAROUSEL` container orchestration in `instagram_client.publish_carousel()` for both **Direct Meta Graph API v21.0** and **Composio REST v3.1**.
  - AI-generated cohesive multi-slide storylines (`POST /api/ugc/carousel/propositions`).
- **Forensic Vision QC Gate (`ai_assistant.run_forensic_vision_qc`)**
  - 5-point Gemini Vision audit (`garbled_text_or_signs`, `broken_phone_ui`, `wardrobe_or_prop_glitches`, `anatomy_or_hands`, `identity_drift`) comparing generated previews against the account's character reference.
  - Exposed via `POST /api/ugc/qc-check` and live score/issue cards in the Studio UI.
- **Vision-Grounded Anti-Slop Caption Engine (`ai_assistant.generate_caption_with_meta`)**
  - Inspects image previews or FFmpeg-extracted video frames with Gemini Vision so captions only describe visible details.
  - `validate_and_clean_caption()` strips leaked meta prefixes (`SEO:`, `Caption:`, `Alt text:`) and spam/TikTok hashtags (`#fyp`, `#explorepage`, `#viralreels`, etc.).
- **Interactive AI Preview Editor & 1-Click Revert**
  - In-place natural-language image refinement (`POST /api/ugc/modify-preview`) via Gemini image editing with automatic backup snapshots and 1-click undo (`POST /api/ugc/revert-preview`).
- **30-Day Creator Analytics Engine (`GET /api/analytics/{account_id}`)**
  - Account-level 30-day funnel metrics (views, reach, profile visits, non-follower reach %), post ledger stats (median views, ER%, saves, shares, media mix), cadence gap detection, and automated health alerts.
- **Whop Content Rewards Autopilot & Bounty Hunter**
  - Generalized multi-account `whop_client.py`, `whop_campaign_agent.py`, and `whop_used_tracker.py` storing all runtime state cleanly under `DATA_DIR/whop/`.
  - Automated campaign discovery, deterministic + Gemini compliance auditing (blocks NSFW, account-exclusivity, non-English, and slideshow-only rules), SSRF-safe external brief reader, timestamp-aware (`?t=`) VOD deduplication, and post-publish auto-submit with retry queue.
- **SupoClip v2.0 Upgrades**
  - Direct MP4/MOV/MKV/WEBM URL ingestion with strict SSRF public-IP validation and 250 MB safety cap.
  - Twitch VOD & YouTube `?t=` / `&start=` offset parser (`_parse_url_start_offset`) and campaign duration constraints.
  - Twitch muxed stream preference to avoid split-stream stalls.
- **Persisted Non-Repeating Audio Rotation & SSRF-Safe Pinterest Proxy**
  - Persisted Mixkit track rotation history in `DATA_DIR/used_audio_history.json`.
  - Allowlisted HTTPS `*.pinimg.com` thumbnail proxy (`GET /api/ugc/pin-proxy`).

### Security & Hygiene
- Expanded `scripts/privacy_check.py` to block accidental commits of media binaries (`.mp4`, `.jpg`, `.webp`, `.pdf`), Whop session/cookie files, and runtime state JSONs.
- Added `SECURITY.md`, GitHub Issue/PR templates, and comprehensive v2.0 offline unit tests (`tests/test_v2_features.py`).

## [1.0.0] - 2026-12-06
- Initial public release of Dockerized multi-account InstaFlow Studio (`lite` 1 GB VM & `full` profiles), Direct Meta Graph API + Composio publishing, AI UGC Reel compiler, SupoClip + 24/7 Twitch/YouTube Watchlist, and `AGENT_SETUP.md`.
