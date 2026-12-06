#!/usr/bin/env python3
"""
InstaFlow Studio — Interactive & AI-Agent Setup Wizard.
Supports `--check --json` for environment preflight and `--non-interactive --json`
for single-command setup by humans or autonomous coding agents.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import config  # noqa: E402
import account_store  # noqa: E402
import instagram_client  # noqa: E402
import watch_agent  # noqa: E402


def _cmd_exists(cmd: List[str]) -> tuple[bool, str]:
    exe = shutil.which(cmd[0])
    if not exe:
        return False, ""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        return proc.returncode == 0, (out[0] if out else exe)
    except Exception:
        return True, exe


def check_environment() -> Dict[str, Any]:
    tel = config.get_system_telemetry()
    has_docker, docker_ver = _cmd_exists(["docker", "--version"])
    has_compose, compose_ver = _cmd_exists(["docker", "compose", "version"])
    has_ffmpeg, ffmpeg_ver = _cmd_exists(["ffmpeg", "-version"])
    has_ffprobe, _ = _cmd_exists(["ffprobe", "-version"])

    ram_mb = tel.get("ram_total_mb")
    recommended_profile = "full" if (ram_mb is not None and ram_mb >= 3800) else "lite"

    return {
        "status": "ok",
        "python_version": sys.version.split()[0],
        "docker": {"available": has_docker, "version": docker_ver},
        "docker_compose": {"available": has_compose, "version": compose_ver},
        "ffmpeg": {"available": has_ffmpeg, "version": ffmpeg_ver},
        "ffprobe": {"available": has_ffprobe},
        "telemetry": tel,
        "recommended_profile": recommended_profile,
        "recommended_command": (
            "docker compose --profile full up -d --build"
            if (has_docker and has_compose and recommended_profile == "full")
            else ("docker compose up -d --build" if (has_docker and has_compose) else "python start_dashboard.py")
        ),
    }


def _prompt(label: str, default: str = "", secret: bool = False) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        if secret:
            import getpass
            val = getpass.getpass(f"{label}{suffix}: ").strip()
        else:
            val = input(f"{label}{suffix}: ").strip()
        return val or default
    except EOFError:
        return default


def run_setup(args: argparse.Namespace) -> Dict[str, Any]:
    if args.data_dir:
        abs_data = os.path.abspath(args.data_dir)
        os.environ["DATA_DIR"] = abs_data
        config.DATA_DIR = abs_data
        watch_agent.WATCHLIST_FILE = os.path.join(abs_data, "watchlist.json")
        watch_agent.WATCHLIST_STATE_FILE = os.path.join(abs_data, "watchlist_state.json")
    config.ensure_data_dirs()

    env_path = os.path.abspath(args.env_file) if args.env_file else os.path.join(REPO_ROOT, ".env")
    config.load_dotenv(env_path)

    interactive = not args.non_interactive
    provider = (args.provider or "").strip().lower()
    if interactive and not provider:
        provider = _prompt("Instagram provider (graph_api or composio)", "graph_api").lower()
    if provider not in ("graph_api", "composio"):
        provider = "composio" if (args.composio_account_id or args.composio_api_key) and not args.access_token else "graph_api"

    gemini_key = (args.gemini_key or "").strip()
    if interactive and not gemini_key:
        gemini_key = _prompt("Gemini API Key (optional, Enter to skip)", secret=True)

    dashboard_pw = (args.dashboard_password or "").strip()
    if interactive and not dashboard_pw:
        dashboard_pw = _prompt("Dashboard Password (optional, Enter for open local access)", secret=True)

    public_url = (args.public_url or "").strip().rstrip("/")
    env_updates: Dict[str, str] = {}
    if gemini_key:
        env_updates["GEMINI_API_KEY"] = gemini_key
    if dashboard_pw:
        env_updates["DASHBOARD_PASSWORD"] = dashboard_pw
    if public_url:
        env_updates["PUBLIC_BASE_URL"] = public_url

    access_token = (args.access_token or "").strip()
    ig_user_id = (args.ig_user_id or "").strip()
    graph_base = (args.graph_base or "https://graph.instagram.com/v21.0").strip()
    comp_key = (args.composio_api_key or "").strip()
    comp_uid = (args.composio_user_id or "").strip()
    comp_acc_id = (args.composio_account_id or "").strip()

    if provider == "graph_api":
        if interactive and not access_token:
            access_token = _prompt("Instagram Graph API Access Token", secret=True)
        if interactive and not ig_user_id:
            ig_user_id = _prompt("Instagram User ID (optional, auto-discovered if blank)", "")
    else:
        if interactive and not comp_key:
            comp_key = _prompt("Composio API Key", secret=True)
        if interactive and not comp_uid:
            comp_uid = _prompt("Composio User ID", "default")
        if interactive and not comp_acc_id:
            comp_acc_id = _prompt("Composio Connected Account ID (ca_...)", "")
        if comp_key:
            env_updates["COMPOSIO_API_KEY"] = comp_key
        if comp_uid:
            env_updates["COMPOSIO_USER_ID"] = comp_uid

    if env_updates:
        config.update_env_vars(env_updates, env_path=env_path)

    username = (args.username or "").strip().lstrip("@")
    name = (args.name or "").strip()
    niche = (args.niche or "Creator & Reels").strip()
    modes_raw = args.modes or "ugc,clipping"
    modes = [m.strip().lower() for m in modes_raw.split(",") if m.strip().lower() in ("ugc", "clipping")] or ["ugc", "clipping"]
    hashtags = (args.hashtags or "").strip()
    persona = (args.persona or "").strip()

    if interactive and not username:
        username = _prompt("Instagram @username (optional, auto-discovered if connected)", "").lstrip("@")
    if interactive and not args.niche:
        niche = _prompt("Account niche", niche)

    saved_account: Optional[Dict[str, Any]] = None
    verified_info: Optional[Dict[str, Any]] = None
    verify_error: Optional[str] = None

    has_acc_input = bool(access_token or comp_acc_id or username or ig_user_id)
    if has_acc_input:
        acc_payload: Dict[str, Any] = {
            "provider": provider,
            "access_token": access_token,
            "graph_api_base": graph_base,
            "connected_account_id": comp_acc_id,
            "composio_user_id": comp_uid,
            "ig_user_id": ig_user_id,
            "username": username,
            "name": name or (f"@{username}" if username else "Instagram Creator"),
            "niche": niche,
            "modes": modes,
            "constant_hashtags": hashtags,
            "persona_description": persona,
        }

        if args.verify:
            try:
                temp_rec = account_store.normalize_account_record(acc_payload)
                info = instagram_client.get_user_info(temp_rec, timeout=12)
                verified_info = info
                if info.get("username"):
                    acc_payload["username"] = str(info["username"]).lstrip("@")
                if info.get("name"):
                    acc_payload["name"] = str(info["name"])
                if info.get("user_id") or info.get("id"):
                    acc_payload["ig_user_id"] = str(info.get("user_id") or info.get("id"))
                for k in ("followers_count", "follows_count", "media_count"):
                    if info.get(k) is not None:
                        acc_payload[k] = int(info[k])
                if info.get("profile_picture_url"):
                    acc_payload["profile_picture_url"] = str(info["profile_picture_url"])
                if info.get("biography"):
                    acc_payload["biography"] = str(info["biography"])
            except Exception as exc:
                verify_error = str(exc)

        saved_account = account_store.sanitize_account_for_api(account_store.upsert_account(acc_payload))

    added_watches: List[Dict[str, Any]] = []
    watch_errors: List[str] = []
    for spec in (args.watch or []):
        raw_spec = str(spec).strip()
        if ":" in raw_spec and not raw_spec.startswith("http"):
            plat, handle = raw_spec.split(":", 1)
        elif "twitch.tv" in raw_spec.lower():
            plat, handle = "twitch", raw_spec
        elif "youtube.com" in raw_spec.lower() or "youtu.be" in raw_spec.lower():
            plat, handle = "youtube", raw_spec
        else:
            plat, handle = "twitch", raw_spec
        try:
            w_item = watch_agent.add_watch_account(
                platform=plat.strip().lower(),
                handle_or_url=handle.strip(),
                target_account_id=(saved_account or {}).get("id", ""),
                constant_hashtags=hashtags,
            )
            added_watches.append(w_item)
        except Exception as exc:
            watch_errors.append(f"{raw_spec}: {exc}")

    return {
        "status": "ok",
        "env_file": env_path,
        "data_dir": config.get_data_dir(),
        "account": saved_account,
        "verified": bool(verified_info),
        "verify_error": verify_error,
        "watches_added": added_watches,
        "watch_errors": watch_errors,
        "next_steps": check_environment()["recommended_command"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="InstaFlow Studio Setup Wizard (Human & AI-Agent Friendly)")
    parser.add_argument("--check", action="store_true", help="Inspect host environment, Docker, FFmpeg, RAM/CPU and recommend profile.")
    parser.add_argument("--non-interactive", action="store_true", help="Do not prompt for stdin; use CLI flags / defaults.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    parser.add_argument("--env-file", default="", help="Override target .env path.")
    parser.add_argument("--data-dir", default="", help="Override DATA_DIR.")
    parser.add_argument("--provider", default="", choices=["", "graph_api", "composio"], help="Instagram connection provider.")
    parser.add_argument("--access-token", default="", help="Meta/Instagram Graph API access token.")
    parser.add_argument("--ig-user-id", default="", help="Instagram Business/Creator numeric User ID.")
    parser.add_argument("--graph-base", default="https://graph.instagram.com/v21.0", help="Graph API base URL.")
    parser.add_argument("--composio-api-key", default="", help="Composio API key.")
    parser.add_argument("--composio-user-id", default="", help="Composio user/entity ID.")
    parser.add_argument("--composio-account-id", default="", help="Composio connected account ID.")
    parser.add_argument("--gemini-key", default="", help="Google Gemini API key.")
    parser.add_argument("--dashboard-password", default="", help="Optional dashboard Basic Auth password.")
    parser.add_argument("--public-url", default="", help="Optional public HTTPS base URL for direct media ingestion.")
    parser.add_argument("--username", default="", help="Instagram @handle.")
    parser.add_argument("--name", default="", help="Account display name.")
    parser.add_argument("--niche", default="Creator & Reels", help="Content niche.")
    parser.add_argument("--modes", default="ugc,clipping", help="Comma-separated modes: ugc,clipping.")
    parser.add_argument("--hashtags", default="", help="Constant hashtags prepended to captions.")
    parser.add_argument("--persona", default="", help="Optional AI UGC persona description.")
    parser.add_argument("--watch", action="append", default=[], help="Stream/channel to watch (e.g. twitch:creator or youtube:@channel). Repeatable.")
    parser.add_argument("--verify", action="store_true", help="Verify Instagram credentials against live API.")

    args = parser.parse_args()
    if args.check:
        res = check_environment()
    else:
        res = run_setup(args)

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
