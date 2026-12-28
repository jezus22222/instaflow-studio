# Security Policy

## Built-In Security Architecture

InstaFlow Studio is designed for safe self-hosting on both local machines and public cloud VMs:

1. **Optional Dashboard Authentication**: Set `DASHBOARD_PASSWORD` or `DASHBOARD_API_KEY` in `.env` to enforce HTTP Basic Auth / `X-API-Key` across all routes (using constant-time `secrets.compare_digest`).
2. **Secret Redaction**: Access tokens, API keys, and Whop session cookies are persisted strictly inside `.env` or `DATA_DIR/` (gitignored) and are redacted before returning payloads to the UI/API.
3. **Path-Traversal Protection**: All media, reference, and upload paths are resolved through `config.safe_resolve_under()` using `os.path.realpath` + `os.path.commonpath`.
4. **SSRF Defenses**:
   - Direct MP4 clipping (`supoclip_agent._is_safe_public_media_url`) and external Whop campaign brief fetching (`whop_campaign_agent._is_safe_public_url`) reject loopback, link-local, RFC1918 private, and non-HTTP(S) addresses.
   - Pinterest thumbnail proxying (`GET /api/ugc/pin-proxy`) is strictly allowlisted to HTTPS `*.pinimg.com` hosts with a 10 MB cap.
5. **Pre-Commit & CI Privacy Gate**: Run `python scripts/privacy_check.py` before opening any pull request to verify zero leaked credentials, cookies, personal handles, or media binaries.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.
Instead, use GitHub's **Private Vulnerability Reporting** ("Security → Report a vulnerability") or contact the repository maintainer directly with reproduction steps.
