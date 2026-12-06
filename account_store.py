"""
Dynamic multi-account Instagram registry persisted in DATA_DIR/accounts.json.
Supports both direct Meta/Instagram Graph API tokens and Composio connections,
with zero hardcoded personal accounts.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

import config

_LOCK = threading.RLock()

VALID_PROVIDERS = ("graph_api", "composio")
VALID_MODES = ("ugc", "clipping")
VALID_BADGE_COLORS = ("purple", "pink", "emerald", "sky", "amber")


def _accounts_file() -> str:
    return os.path.join(config.get_data_dir(), "accounts.json")


def get_account_media_dir(account_id: str) -> str:
    slug = config.sanitize_slug(account_id, fallback="default")
    path = os.path.join(config.get_data_dir(), "media", slug)
    os.makedirs(path, exist_ok=True)
    return path


def get_account_ref_dir(account_id: str) -> str:
    slug = config.sanitize_slug(account_id, fallback="default")
    path = os.path.join(config.get_data_dir(), "references", slug)
    os.makedirs(path, exist_ok=True)
    return path


def _read_raw_accounts() -> List[Dict[str, Any]]:
    path = _accounts_file()
    data = config.load_json_safe(path, default=[])
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict) and item.get("id")]
    if isinstance(data, dict) and isinstance(data.get("accounts"), list):
        return [item for item in data["accounts"] if isinstance(item, dict) and item.get("id")]
    return []


def _write_raw_accounts(accounts: List[Dict[str, Any]]) -> None:
    config.atomic_save_json(_accounts_file(), accounts)


def sanitize_account_for_api(acc: Dict[str, Any]) -> Dict[str, Any]:
    """Redacts raw access_token before returning account payloads to the UI/API."""
    out = dict(acc)
    token = str(out.pop("access_token", "") or "").strip()
    out["has_access_token"] = bool(token)
    if len(token) > 10:
        out["masked_token"] = f"{token[:4]}...{token[-4:]}"
    elif token:
        out["masked_token"] = "****"
    else:
        out["masked_token"] = ""
    return out


def _normalize_modes(raw_modes: Any) -> List[str]:
    if isinstance(raw_modes, str):
        parts = [p.strip().lower() for p in raw_modes.split(",") if p.strip()]
    elif isinstance(raw_modes, (list, tuple, set)):
        parts = [str(p).strip().lower() for p in raw_modes if str(p).strip()]
    else:
        parts = []
    cleaned = []
    for p in parts:
        if p in VALID_MODES and p not in cleaned:
            cleaned.append(p)
    return cleaned or ["ugc", "clipping"]


def _normalize_str_list(val: Any) -> List[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [ln.strip() for ln in val.splitlines() if ln.strip()]
    return []


def normalize_account_record(
    data: Dict[str, Any],
    existing: Optional[Dict[str, Any]] = None,
    existing_ids: Optional[set[str]] = None,
) -> Dict[str, Any]:
    base = dict(existing or {})
    provider = str(data.get("provider") or base.get("provider") or "graph_api").strip().lower()
    if provider not in VALID_PROVIDERS:
        provider = "graph_api"

    username = str(data.get("username") if "username" in data else base.get("username", "")).strip().lstrip("@")
    raw_id = str(data.get("id") or base.get("id") or "").strip()
    if not raw_id:
        hint = username or str(data.get("name") or data.get("connected_account_id") or "").strip()
        slug = config.sanitize_slug(hint, fallback="")
        if slug:
            raw_id = f"acc_{slug}"
        else:
            raw_id = f"acc_{uuid.uuid4().hex[:8]}"
        if existing_ids and raw_id in existing_ids:
            raw_id = f"{raw_id}_{uuid.uuid4().hex[:4]}"
    else:
        raw_id = config.sanitize_slug(raw_id, fallback=f"acc_{uuid.uuid4().hex[:8]}")

    badge = str(data.get("badge_color") or base.get("badge_color") or "purple").strip().lower()
    if badge not in VALID_BADGE_COLORS:
        badge = "purple"

    graph_base = str(
        data.get("graph_api_base")
        if "graph_api_base" in data
        else base.get("graph_api_base") or "https://graph.instagram.com/v21.0"
    ).strip().rstrip("/")
    if not graph_base.startswith("https://"):
        graph_base = "https://graph.instagram.com/v21.0"

    if data.get("clear_access_token"):
        token = ""
    elif "access_token" in data and str(data.get("access_token") or "").strip():
        token = str(data["access_token"]).strip()
    else:
        token = str(base.get("access_token") or "").strip()

    modes = _normalize_modes(data["modes"] if "modes" in data else base.get("modes"))

    name = str(data.get("name") if "name" in data else base.get("name") or "").strip()
    if not name:
        name = f"@{username}" if username else "Instagram Creator"

    rec: Dict[str, Any] = {
        "id": raw_id,
        "provider": provider,
        "access_token": token,
        "graph_api_base": graph_base,
        "connected_account_id": str(
            data.get("connected_account_id")
            if "connected_account_id" in data
            else base.get("connected_account_id") or ""
        ).strip(),
        "composio_user_id": str(
            data.get("composio_user_id")
            if "composio_user_id" in data
            else base.get("composio_user_id") or ""
        ).strip(),
        "ig_user_id": str(
            data.get("ig_user_id") if "ig_user_id" in data else base.get("ig_user_id") or ""
        ).strip(),
        "username": username,
        "name": name,
        "niche": str(data.get("niche") if "niche" in data else base.get("niche") or "Creator & Reels").strip(),
        "badge_color": badge,
        "modes": modes,
        "persona_description": str(
            data.get("persona_description")
            if "persona_description" in data
            else base.get("persona_description") or ""
        ).strip(),
        "default_swap_prompt": str(
            data.get("default_swap_prompt")
            if "default_swap_prompt" in data
            else base.get("default_swap_prompt") or ""
        ).strip(),
        "constant_hashtags": str(
            data.get("constant_hashtags")
            if "constant_hashtags" in data
            else base.get("constant_hashtags") or ""
        ).strip(),
        "default_prompts": _normalize_str_list(
            data["default_prompts"] if "default_prompts" in data else base.get("default_prompts", [])
        ),
        "default_captions": _normalize_str_list(
            data["default_captions"] if "default_captions" in data else base.get("default_captions", [])
        ),
        "followers_count": int(data.get("followers_count") if data.get("followers_count") is not None else (base.get("followers_count") or 0)),
        "follows_count": int(data.get("follows_count") if data.get("follows_count") is not None else (base.get("follows_count") or 0)),
        "media_count": int(data.get("media_count") if data.get("media_count") is not None else (base.get("media_count") or 0)),
        "profile_picture_url": str(
            data.get("profile_picture_url")
            if "profile_picture_url" in data
            else base.get("profile_picture_url") or ""
        ).strip(),
        "biography": str(
            data.get("biography") if "biography" in data else base.get("biography") or ""
        ).strip(),
        "created_at": int(base.get("created_at") or time.time()),
        "updated_at": int(time.time()),
    }
    return rec


def list_accounts(include_secrets: bool = False) -> List[Dict[str, Any]]:
    with _LOCK:
        accounts = _read_raw_accounts()
        if include_secrets:
            return [dict(a) for a in accounts]
        return [sanitize_account_for_api(a) for a in accounts]


def get_account(account_id: Optional[str], include_secrets: bool = True) -> Optional[Dict[str, Any]]:
    if not account_id:
        return None
    with _LOCK:
        for acc in _read_raw_accounts():
            if acc.get("id") == account_id or (
                acc.get("connected_account_id") and acc.get("connected_account_id") == account_id
            ):
                return dict(acc) if include_secrets else sanitize_account_for_api(acc)
    return None


def get_first_account_by_mode(mode: Optional[str] = None, include_secrets: bool = True) -> Optional[Dict[str, Any]]:
    with _LOCK:
        accounts = _read_raw_accounts()
        if not accounts:
            return None
        if mode:
            for acc in accounts:
                if mode in (acc.get("modes") or []):
                    return dict(acc) if include_secrets else sanitize_account_for_api(acc)
        acc = accounts[0]
        return dict(acc) if include_secrets else sanitize_account_for_api(acc)


def upsert_account(data: Dict[str, Any]) -> Dict[str, Any]:
    with _LOCK:
        accounts = _read_raw_accounts()
        existing_ids = {a["id"] for a in accounts if a.get("id")}
        req_id = str(data.get("id") or "").strip()
        idx = next((i for i, a in enumerate(accounts) if req_id and a.get("id") == req_id), None)
        existing = accounts[idx] if idx is not None else None
        rec = normalize_account_record(data, existing=existing, existing_ids=existing_ids)
        if idx is not None:
            accounts[idx] = rec
        else:
            accounts.append(rec)
        _write_raw_accounts(accounts)
        get_account_media_dir(rec["id"])
        get_account_ref_dir(rec["id"])
        return dict(rec)


def update_account(account_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    with _LOCK:
        accounts = _read_raw_accounts()
        idx = next(
            (
                i
                for i, a in enumerate(accounts)
                if a.get("id") == account_id or a.get("connected_account_id") == account_id
            ),
            None,
        )
        if idx is None:
            return None
        merged_patch = dict(patch)
        merged_patch["id"] = accounts[idx]["id"]
        rec = normalize_account_record(merged_patch, existing=accounts[idx])
        accounts[idx] = rec
        _write_raw_accounts(accounts)
        return dict(rec)


def delete_account(account_id: str) -> bool:
    with _LOCK:
        accounts = _read_raw_accounts()
        kept = [
            a
            for a in accounts
            if a.get("id") != account_id and a.get("connected_account_id") != account_id
        ]
        if len(kept) == len(accounts):
            return False
        _write_raw_accounts(kept)
        return True


def bootstrap_accounts_from_env() -> int:
    """
    If no accounts are saved yet in DATA_DIR/accounts.json, seeds accounts from
    INSTAGRAM_ACCOUNTS_JSON or single-account IG_* environment variables.
    Returns number of accounts created.
    """
    with _LOCK:
        if _read_raw_accounts():
            return 0

        created = 0
        raw_json = os.environ.get("INSTAGRAM_ACCOUNTS_JSON", "").strip()
        if raw_json:
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, dict):
                            upsert_account(item)
                            created += 1
                    return created
            except Exception:
                pass

        token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
        comp_id = os.environ.get("COMPOSIO_CONNECTED_ACCOUNT_ID", "").strip()
        ig_uid = os.environ.get("IG_USER_ID", "").strip()
        uname = os.environ.get("IG_USERNAME", "").strip().lstrip("@")
        if token or comp_id or (ig_uid and uname):
            provider = os.environ.get("IG_PROVIDER", "").strip().lower()
            if provider not in VALID_PROVIDERS:
                provider = "composio" if (comp_id and not token) else "graph_api"
            upsert_account(
                {
                    "provider": provider,
                    "access_token": token,
                    "graph_api_base": os.environ.get("IG_GRAPH_API_BASE", "https://graph.instagram.com/v21.0"),
                    "connected_account_id": comp_id,
                    "composio_user_id": os.environ.get("COMPOSIO_USER_ID", "").strip(),
                    "ig_user_id": ig_uid,
                    "username": uname,
                    "name": os.environ.get("IG_NAME", "").strip(),
                    "niche": os.environ.get("IG_NICHE", "Creator & Reels").strip(),
                    "badge_color": os.environ.get("IG_BADGE_COLOR", "purple").strip(),
                    "modes": os.environ.get("IG_MODES", "ugc,clipping"),
                    "constant_hashtags": os.environ.get("IG_CONSTANT_HASHTAGS", "").strip(),
                    "persona_description": os.environ.get("IG_PERSONA_DESCRIPTION", "").strip(),
                }
            )
            created = 1
        return created
