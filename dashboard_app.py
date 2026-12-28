"""
InstaFlow Studio - FastAPI Backend & Multi-Account Automation Server
Supports any number of connected Instagram accounts (Meta Graph API or Composio),
each configured for UGC posting, 24/7 continuous stream/video clipping, or both.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

import account_store
import ai_assistant
import config
import influencer_pipeline
import instagram_client
import supoclip_agent
import watch_agent
import whop_campaign_agent
import whop_client
import whop_used_tracker

BASE_DIR = config.BASE_DIR
MAX_UPLOAD_BYTES = 250 * 1024 * 1024  # 250 MB

_STATE_LOCK = threading.RLock()
generation_state_by_account: Dict[str, Dict[str, Any]] = {}
_POST_MEDIA_URLS: Dict[str, str] = {}
PIN_METADATA_CACHE: Dict[str, str] = {}
_ANALYTICS_CACHE: Dict[str, Dict[str, Any]] = {}
_ANALYTICS_CACHE_TTL_SEC = 300.0


def _carousel_tray_file() -> str:
    return os.path.join(config.get_data_dir(), "carousel_tray.json")


def _load_carousel_store() -> Dict[str, List[Dict[str, Any]]]:
    data = config.load_json_safe(_carousel_tray_file(), default={})
    if isinstance(data, dict):
        return {str(k): (v if isinstance(v, list) else []) for k, v in data.items()}
    return {}


def _get_carousel_slides(account_id: str) -> List[Dict[str, Any]]:
    store = _load_carousel_store()
    slides = list(store.get(account_id) or [])
    valid = [s for s in slides if isinstance(s, dict) and s.get("path") and os.path.isfile(s["path"])]
    if len(valid) != len(slides):
        store[account_id] = valid
        config.atomic_save_json(_carousel_tray_file(), store)
    return valid


def _save_carousel_slides(account_id: str, slides: List[Dict[str, Any]]) -> None:
    store = _load_carousel_store()
    store[account_id] = slides[:10]
    config.atomic_save_json(_carousel_tray_file(), store)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.load_dotenv()
    config.ensure_data_dirs()
    account_store.bootstrap_accounts_from_env()
    try:
        watch_agent.start_background_watcher()
    except Exception as exc:
        print(f"[Watcher] Startup note: {exc}")
    yield


app = FastAPI(title="InstaFlow Studio", lifespan=lifespan)


@app.middleware("http")
async def _optional_auth_middleware(request: Request, call_next):
    pw = os.environ.get("DASHBOARD_PASSWORD", "").strip()
    api_key = os.environ.get("DASHBOARD_API_KEY", "").strip()
    if not pw and not api_key:
        return await call_next(request)

    path = request.url.path
    if path in ("/api/health", "/favicon.ico") or path.startswith("/public-media/"):
        return await call_next(request)

    authorized = False
    hdr_key = request.headers.get("x-api-key", "").strip()
    if hdr_key and ((api_key and secrets.compare_digest(hdr_key, api_key)) or (pw and secrets.compare_digest(hdr_key, pw))):
        authorized = True

    auth_hdr = request.headers.get("authorization", "").strip()
    if not authorized and auth_hdr.lower().startswith("basic ") and pw:
        try:
            decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8", errors="replace")
            _user, _, supplied_pw = decoded.partition(":")
            if secrets.compare_digest(supplied_pw, pw):
                authorized = True
        except Exception:
            authorized = False
    elif not authorized and auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if (api_key and secrets.compare_digest(tok, api_key)) or (pw and secrets.compare_digest(tok, pw)):
            authorized = True

    if not authorized:
        headers = {"WWW-Authenticate": 'Basic realm="InstaFlow Studio"'}
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Authentication required"}, status_code=401, headers=headers)
        return Response(content="Authentication required", status_code=401, headers=headers)

    return await call_next(request)


# ==================== File Paths & State Helpers ====================

def _deleted_posts_file() -> str:
    return os.path.join(config.get_data_dir(), "deleted_posts.json")


def _followers_history_file() -> str:
    return os.path.join(config.get_data_dir(), "followers_history.json")


def _media_map_file() -> str:
    return os.path.join(config.get_data_dir(), "media_source_map.json")


def _latest_account_media(account_id: str, preferred_type: Optional[str] = None) -> tuple[Optional[str], str]:
    media_dir = account_store.get_account_media_dir(account_id)
    if not os.path.isdir(media_dir):
        return None, "VIDEO"
    files = [
        os.path.join(media_dir, fn)
        for fn in os.listdir(media_dir)
        if os.path.isfile(os.path.join(media_dir, fn))
        and os.path.splitext(fn)[1].lower() in config.ALLOWED_MEDIA_EXTS
        and not fn.startswith(".tmp_")
    ]
    if not files:
        return None, "VIDEO"
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    if preferred_type == "IMAGE":
        imgs = [p for p in files if os.path.splitext(p)[1].lower() in config.ALLOWED_IMAGE_EXTS]
        if imgs:
            return imgs[0], "IMAGE"
    elif preferred_type == "VIDEO":
        vids = [p for p in files if os.path.splitext(p)[1].lower() in config.ALLOWED_VIDEO_EXTS]
        if vids:
            return vids[0], "VIDEO"
    chosen = files[0]
    m_type = "IMAGE" if os.path.splitext(chosen)[1].lower() in config.ALLOWED_IMAGE_EXTS else "VIDEO"
    return chosen, m_type


def _make_media_url(file_path: Optional[str], account_id: Optional[str] = None) -> Optional[str]:
    if not file_path or not os.path.isfile(file_path):
        return None
    mtime = int(os.path.getmtime(file_path))
    data_dir = os.path.realpath(config.get_data_dir())
    real_fp = os.path.realpath(file_path)
    if os.path.commonpath([data_dir, real_fp]) == data_dir:
        rel = os.path.relpath(real_fp, data_dir).replace("\\", "/")
        if rel.startswith("media/"):
            return f"/media/{rel}?v={mtime}"
        if rel.startswith("supoclip_clips/"):
            return f"/media/{os.path.basename(real_fp)}?v={mtime}"
    if account_id:
        slug = config.sanitize_slug(account_id, fallback="default")
        return f"/media/media/{slug}/{os.path.basename(real_fp)}?v={mtime}"
    return f"/media/{os.path.basename(real_fp)}?v={mtime}"


def get_account_state(account_id: Optional[str] = None) -> Dict[str, Any]:
    acc_id = account_id
    if not acc_id:
        first = account_store.get_first_account_by_mode(None, include_secrets=False)
        acc_id = first["id"] if first else "__default__"

    with _STATE_LOCK:
        st = generation_state_by_account.get(acc_id)
        if st is None:
            latest, m_type = _latest_account_media(acc_id) if acc_id != "__default__" else (None, "VIDEO")
            st = {
                "status": "idle",
                "progress": 0,
                "message": "Ready",
                "error_type": None,
                "last_media": latest,
                "media_type": m_type,
                "media_url": _make_media_url(latest, acc_id),
                "last_prompt": "",
                "source_pin_url": get_media_source(latest) if latest else None,
            }
            generation_state_by_account[acc_id] = st
        return st


def record_media_source(media_path_or_name: str, pin_url: str) -> None:
    if not media_path_or_name or not pin_url:
        return
    mfile = _media_map_file()
    mapping = config.load_json_safe(mfile, default={})
    if not isinstance(mapping, dict):
        mapping = {}
    base_name = os.path.basename(media_path_or_name)
    if base_name:
        mapping[base_name] = pin_url
    try:
        config.atomic_save_json(mfile, mapping)
    except Exception:
        pass


def get_media_source(media_path_or_name: Optional[str] = None) -> Optional[str]:
    if not media_path_or_name:
        return None
    mapping = config.load_json_safe(_media_map_file(), default={})
    if not isinstance(mapping, dict):
        return None
    return mapping.get(os.path.basename(media_path_or_name))


def _resolve_safe_media_path(filename_or_rel: str) -> Optional[str]:
    clean = str(filename_or_rel or "").split("?")[0].strip().lstrip("/")
    if not clean or "\x00" in clean:
        return None
    data_dir = config.get_data_dir()
    candidates = [
        config.safe_resolve_under(data_dir, clean),
        config.safe_resolve_under(os.path.join(data_dir, "supoclip_clips"), os.path.basename(clean)),
        config.safe_resolve_under(os.path.join(data_dir, "media"), clean),
        config.safe_resolve_under(os.path.join(data_dir, "references"), clean),
    ]
    for target in candidates:
        if target and os.path.isfile(target):
            ext = os.path.splitext(target)[1].lower()
            if ext in config.ALLOWED_MEDIA_EXTS:
                return target
    return None


@app.get("/media/{filename:path}")
def serve_media_file(filename: str):
    target = _resolve_safe_media_path(filename)
    if not target:
        raise HTTPException(status_code=404, detail="Media not found")
    ext = os.path.splitext(target)[1].lower()
    if ext in (".mp4", ".mov"):
        media_type = "video/mp4"
    elif ext == ".png":
        media_type = "image/png"
    elif ext == ".webp":
        media_type = "image/webp"
    else:
        media_type = "image/jpeg"
    return FileResponse(target, media_type=media_type)


@app.get("/influencer_reference/{account_id}/{filename}")
def serve_reference_image(account_id: str, filename: str):
    ref_dir = account_store.get_account_ref_dir(account_id)
    target = config.safe_resolve_under(ref_dir, os.path.basename(filename))
    if not target or not os.path.isfile(target) or os.path.splitext(target)[1].lower() not in config.ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=404, detail="Reference image not found")
    return FileResponse(target)


@app.get("/public-media/{token}")
def serve_public_media_token(token: str):
    entry = instagram_client.resolve_public_media_token(token)
    if not entry:
        raise HTTPException(status_code=404, detail="Expired or invalid media token")
    media_type = "video/mp4" if entry.get("is_video") else "image/jpeg"
    return FileResponse(entry["path"], media_type=media_type)


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


# ==================== Health & Telemetry Endpoints ====================

@app.get("/api/health")
def health_check():
    accounts = account_store.list_accounts(include_secrets=False)
    caps = influencer_pipeline.get_capabilities()
    return {
        "status": "ok",
        "service": "instaflow-studio",
        "profile": os.environ.get("INSTAFLOW_PROFILE", "lite"),
        "accounts_count": len(accounts),
        "capabilities": caps,
        "watcher_active": bool(watch_agent._LOCAL_THREAD_STARTED),
        "telemetry": config.get_system_telemetry(),
    }


@app.get("/api/system/telemetry")
def system_telemetry():
    return {
        "status": "ok",
        "capabilities": influencer_pipeline.get_capabilities(),
        "telemetry": config.get_system_telemetry(),
    }


# ==================== Dynamic Multi-Account Endpoints ====================

class AccountCreateRequest(BaseModel):
    id: Optional[str] = None
    provider: str = "graph_api"
    access_token: Optional[str] = ""
    graph_api_base: Optional[str] = "https://graph.instagram.com/v21.0"
    connected_account_id: Optional[str] = ""
    composio_user_id: Optional[str] = ""
    ig_user_id: Optional[str] = ""
    username: Optional[str] = ""
    name: Optional[str] = ""
    niche: Optional[str] = "Creator & Reels"
    badge_color: Optional[str] = "purple"
    modes: Optional[List[str]] = ["ugc", "clipping"]
    persona_description: Optional[str] = ""
    default_swap_prompt: Optional[str] = ""
    constant_hashtags: Optional[str] = ""
    default_prompts: Optional[List[str]] = []
    default_captions: Optional[List[str]] = []
    auto_discover: bool = True


class AccountUpdateRequest(BaseModel):
    provider: Optional[str] = None
    access_token: Optional[str] = None
    clear_access_token: Optional[bool] = False
    graph_api_base: Optional[str] = None
    connected_account_id: Optional[str] = None
    composio_user_id: Optional[str] = None
    ig_user_id: Optional[str] = None
    username: Optional[str] = None
    name: Optional[str] = None
    niche: Optional[str] = None
    badge_color: Optional[str] = None
    modes: Optional[List[str]] = None
    persona_description: Optional[str] = None
    default_swap_prompt: Optional[str] = None
    constant_hashtags: Optional[str] = None
    default_prompts: Optional[List[str]] = None
    default_captions: Optional[List[str]] = None


def _refresh_single_account(acc: Dict[str, Any]) -> Dict[str, Any]:
    sanitized = account_store.sanitize_account_for_api(acc)
    has_creds = (
        (acc.get("provider") == "graph_api" and bool(acc.get("access_token")))
        or (acc.get("provider") == "composio" and bool(acc.get("connected_account_id")))
    )
    if not has_creds:
        return {**sanitized, "connection_status": "unconfigured"}
    try:
        info = instagram_client.get_user_info(acc, timeout=10)
        patch: Dict[str, Any] = {}
        for k in ("username", "name", "biography", "profile_picture_url"):
            if info.get(k):
                patch[k] = str(info[k])
        for k in ("followers_count", "follows_count", "media_count"):
            if info.get(k) is not None:
                patch[k] = int(info[k])
        live_uid = str(info.get("user_id") or info.get("id") or "").strip()
        if live_uid and not acc.get("ig_user_id"):
            patch["ig_user_id"] = live_uid
        if patch:
            updated = account_store.update_account(acc["id"], patch)
            if updated:
                sanitized = account_store.sanitize_account_for_api(updated)
        if "followers_count" in patch:
            try:
                sync_follower_delta(acc["id"], int(patch["followers_count"]))
            except Exception:
                pass
        return {**sanitized, "connection_status": "connected"}
    except Exception as exc:
        return {**sanitized, "connection_status": "error", "error": str(exc)[:200]}


@app.get("/api/accounts")
def get_accounts(refresh: bool = True):
    accounts = account_store.list_accounts(include_secrets=True)
    if not accounts:
        return []
    if not refresh:
        return [account_store.sanitize_account_for_api(a) for a in accounts]
    results: List[Dict[str, Any]] = []
    for acc in accounts:
        results.append(_refresh_single_account(acc))
    return results


@app.post("/api/accounts")
def create_account(req: AccountCreateRequest):
    payload = req.model_dump()
    auto_discover = bool(payload.pop("auto_discover", True))
    if payload.get("provider") == "graph_api" and not (payload.get("access_token") or "").strip():
        if not (payload.get("username") or "").strip():
            raise HTTPException(status_code=400, detail="Provide an Instagram Graph API access token (or username for local draft mode).")
    if payload.get("provider") == "composio" and not (payload.get("connected_account_id") or "").strip():
        raise HTTPException(status_code=400, detail="Provide a Composio connected_account_id.")

    temp_rec = account_store.normalize_account_record(payload)
    discovered_warning = None
    if auto_discover and (
        (temp_rec.get("provider") == "graph_api" and temp_rec.get("access_token"))
        or (temp_rec.get("provider") == "composio" and temp_rec.get("connected_account_id"))
    ):
        try:
            info = instagram_client.get_user_info(temp_rec, timeout=12)
            if info.get("username") and not payload.get("username"):
                payload["username"] = str(info["username"]).lstrip("@")
            if info.get("name") and not payload.get("name"):
                payload["name"] = str(info["name"])
            if info.get("biography"):
                payload["biography"] = str(info["biography"])
            if info.get("profile_picture_url"):
                payload["profile_picture_url"] = str(info["profile_picture_url"])
            for k in ("followers_count", "follows_count", "media_count"):
                if info.get(k) is not None:
                    payload[k] = int(info[k])
            live_uid = str(info.get("user_id") or info.get("id") or "").strip()
            if live_uid and not payload.get("ig_user_id"):
                payload["ig_user_id"] = live_uid
        except Exception as exc:
            discovered_warning = str(exc)[:200]

    saved = account_store.upsert_account(payload)
    get_account_state(saved["id"])
    return {
        "status": "ok",
        "account": account_store.sanitize_account_for_api(saved),
        "discovery_warning": discovered_warning,
    }


@app.patch("/api/accounts/{account_id}")
def patch_account(account_id: str, req: AccountUpdateRequest):
    patch = {k: v for k, v in req.model_dump().items() if v is not None}
    updated = account_store.update_account(account_id, patch)
    if not updated:
        raise HTTPException(status_code=404, detail="Account not found")
    return {"status": "ok", "account": account_store.sanitize_account_for_api(updated)}


@app.delete("/api/accounts/{account_id}")
def remove_account(account_id: str):
    if not account_store.delete_account(account_id):
        raise HTTPException(status_code=404, detail="Account not found")
    with _STATE_LOCK:
        generation_state_by_account.pop(account_id, None)
    return {"status": "deleted", "id": account_id}


@app.post("/api/accounts/{account_id}/test")
def test_account_connection(account_id: str):
    acc = account_store.get_account(account_id, include_secrets=True)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    try:
        info = instagram_client.get_user_info(acc, timeout=12)
        patch: Dict[str, Any] = {}
        for k in ("username", "name", "biography", "profile_picture_url"):
            if info.get(k):
                patch[k] = str(info[k])
        for k in ("followers_count", "follows_count", "media_count"):
            if info.get(k) is not None:
                patch[k] = int(info[k])
        live_uid = str(info.get("user_id") or info.get("id") or "").strip()
        if live_uid:
            patch["ig_user_id"] = live_uid
        updated = account_store.update_account(acc["id"], patch) or acc
        return {
            "status": "connected",
            "account": account_store.sanitize_account_for_api(updated),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Connection test failed: {str(exc)[:220]}")


@app.get("/api/composio/discover")
def discover_composio_accounts(user_id: Optional[str] = None):
    api_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="Set COMPOSIO_API_KEY in Settings first.")
    try:
        items = instagram_client.list_composio_instagram_accounts(api_key=api_key, user_id=user_id)
        return {"status": "ok", "accounts": items}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:220])


# ==================== Settings Endpoints ====================

def _mask_secret(val: str) -> str:
    if not val:
        return "Not configured"
    if len(val) <= 10:
        return "****"
    return f"{val[:6]}...{val[-4:]}"


class SettingsUpdateRequest(BaseModel):
    gemini_api_key: Optional[str] = None
    composio_api_key: Optional[str] = None
    composio_user_id: Optional[str] = None
    public_base_url: Optional[str] = None
    gemini_model: Optional[str] = None
    dashboard_password: Optional[str] = None


@app.get("/api/settings")
def get_settings():
    g_key = influencer_pipeline.get_gemini_api_key()
    c_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    c_uid = os.environ.get("COMPOSIO_USER_ID", "").strip()
    pub_url = os.environ.get("PUBLIC_BASE_URL", "").strip()
    g_model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
    has_pw = bool(os.environ.get("DASHBOARD_PASSWORD", "").strip())
    return {
        "has_gemini_key": bool(g_key and len(g_key) > 8),
        "masked_gemini_key": _mask_secret(g_key),
        "has_composio_key": bool(c_key and len(c_key) > 6),
        "masked_composio_key": _mask_secret(c_key),
        "composio_user_id": c_uid,
        "public_base_url": pub_url,
        "gemini_model": g_model,
        "dashboard_auth_enabled": has_pw,
    }


@app.post("/api/settings")
def update_settings(req: SettingsUpdateRequest):
    updates: Dict[str, str] = {}
    if req.gemini_api_key is not None and req.gemini_api_key.strip():
        updates["GEMINI_API_KEY"] = req.gemini_api_key.strip()
    if req.composio_api_key is not None and req.composio_api_key.strip():
        updates["COMPOSIO_API_KEY"] = req.composio_api_key.strip()
    if req.composio_user_id is not None:
        updates["COMPOSIO_USER_ID"] = req.composio_user_id.strip()
    if req.public_base_url is not None:
        updates["PUBLIC_BASE_URL"] = req.public_base_url.strip().rstrip("/")
    if req.gemini_model is not None and req.gemini_model.strip():
        updates["GEMINI_MODEL"] = req.gemini_model.strip()
    if req.dashboard_password is not None:
        updates["DASHBOARD_PASSWORD"] = req.dashboard_password.strip()
    try:
        if updates:
            config.update_env_vars(updates)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    return {"status": "success", "settings": get_settings()}


class GeminiKeyRequest(BaseModel):
    api_key: str


@app.get("/api/settings/gemini-key")
def get_gemini_key():
    key = influencer_pipeline.get_gemini_api_key()
    has_key = bool(key and len(key) > 10)
    return {"has_key": has_key, "masked_key": _mask_secret(key), "is_default_free_tier": False}


@app.post("/api/settings/gemini-key")
def set_gemini_key(req: GeminiKeyRequest):
    new_key = req.api_key.strip()
    if not new_key or len(new_key) < 10:
        raise HTTPException(status_code=400, detail="Invalid API key provided.")
    try:
        config.update_env_vars({"GEMINI_API_KEY": new_key})
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    return {"status": "success", "message": "Gemini API key updated successfully!", "masked_key": _mask_secret(new_key)}


# ==================== Posts & Deletion Sync Endpoints ====================

def load_deleted_posts() -> List[Dict[str, Any]]:
    data = config.load_json_safe(_deleted_posts_file(), default=[])
    return data if isinstance(data, list) else []


def get_deleted_post_identifiers() -> set[str]:
    ids: set[str] = set()
    for r in load_deleted_posts():
        if not isinstance(r, dict):
            continue
        if r.get("media_id"):
            ids.add(str(r["media_id"]).strip())
        if r.get("permalink"):
            clean = str(r["permalink"]).split("?")[0].strip().rstrip("/")
            ids.add(clean)
            shortcode = clean.split("/")[-1]
            if shortcode:
                ids.add(shortcode)
    return ids


def record_deleted_post(account_id: str, media_id: str, permalink: str = "", reason: str = "deleted_by_user") -> None:
    records = load_deleted_posts()
    clean_permalink = permalink.split("?")[0].strip().rstrip("/") if permalink else ""
    for r in records:
        if str(r.get("media_id")) == str(media_id) or (clean_permalink and r.get("permalink") == clean_permalink):
            return
    records.append(
        {
            "account_id": account_id,
            "media_id": str(media_id),
            "permalink": clean_permalink,
            "reason": reason,
            "deleted_at": int(time.time()),
        }
    )
    config.atomic_save_json(_deleted_posts_file(), records)


def remove_deleted_post(media_id: str, permalink: str = "") -> None:
    records = load_deleted_posts()
    clean_permalink = permalink.split("?")[0].strip().rstrip("/") if permalink else ""
    filtered = [
        r
        for r in records
        if str(r.get("media_id")) != str(media_id) and (not clean_permalink or r.get("permalink") != clean_permalink)
    ]
    config.atomic_save_json(_deleted_posts_file(), filtered)


class DeletePostRequest(BaseModel):
    account_id: str
    media_id: str
    permalink: Optional[str] = None
    action: Optional[str] = "confirm_deleted"


@app.post("/api/posts/delete")
def delete_post(req: DeletePostRequest):
    if not account_store.get_account(req.account_id):
        raise HTTPException(status_code=404, detail="Account not found")
    action = req.action or "confirm_deleted"
    if action == "restore":
        remove_deleted_post(req.media_id, req.permalink or "")
        return {"status": "success", "message": f"Post {req.media_id} restored to dashboard view.", "media_id": req.media_id}
    if action == "hide_local":
        record_deleted_post(req.account_id, req.media_id, req.permalink or "", reason="hidden_by_user")
        return {"status": "success", "message": f"Post {req.media_id} hidden from dashboard view.", "media_id": req.media_id}
    record_deleted_post(req.account_id, req.media_id, req.permalink or "", reason="deleted_on_instagram")
    return {"status": "success", "message": f"Post {req.media_id} synchronized.", "media_id": req.media_id}


@app.get("/api/posts/{account_id}/check-status")
def check_post_status(account_id: str, media_id: str):
    acc = account_store.get_account(account_id, include_secrets=True)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    try:
        raw_posts = instagram_client.get_user_media(acc, limit=25, timeout=10)
        found = next((p for p in raw_posts if str(p.get("id", "")).strip() == str(media_id).strip()), None)
        return {
            "media_id": media_id,
            "live_on_instagram": found is not None,
            "permalink": found.get("permalink") if found else None,
            "status": "live" if found else "deleted_on_instagram",
        }
    except Exception as e:
        return {"media_id": media_id, "live_on_instagram": True, "error": str(e)}


@app.get("/api/posts/video-thumb/{media_id}")
def get_post_video_thumbnail(media_id: str, account_id: Optional[str] = None):
    safe_mid = re.sub(r"[^A-Za-z0-9_-]", "", str(media_id or ""))
    if not safe_mid:
        raise HTTPException(status_code=400, detail="Invalid media_id")

    cache_jpg = os.path.join(supoclip_agent.SUPOCLIP_WORKSPACE_DIR, f"ig_thumb_{safe_mid}.jpg")
    if os.path.isfile(cache_jpg) and os.path.getsize(cache_jpg) > 512:
        return FileResponse(cache_jpg, media_type="image/jpeg")

    media_url = _POST_MEDIA_URLS.get(safe_mid)
    if not media_url and account_id:
        acc = account_store.get_account(account_id, include_secrets=True)
        if acc:
            try:
                for item in instagram_client.get_user_media(acc, limit=20, timeout=12):
                    pid = str(item.get("id") or "").strip()
                    if pid and item.get("media_url"):
                        _POST_MEDIA_URLS[pid] = item["media_url"]
                media_url = _POST_MEDIA_URLS.get(safe_mid)
            except Exception:
                pass

    if not media_url:
        raise HTTPException(status_code=404, detail="Video URL not available for thumbnail")

    tmp_jpg = f"{cache_jpg}.{os.getpid()}.tmp.jpg"
    try:
        from PIL import Image
        import numpy as np

        for try_sec in ("0.5", "1.6"):
            p = subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-ss", try_sec, "-i", media_url,
                    "-frames:v", "1", "-vf", "scale=360:640", "-q:v", "3",
                    tmp_jpg,
                ],
                capture_output=True,
                timeout=20,
            )
            if p.returncode == 0 and os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 512:
                with Image.open(tmp_jpg) as im:
                    arr = np.asarray(im.convert("L"), dtype=np.float32)
                    if float(arr.mean()) >= 18.0 and float(arr.std()) >= 8.0:
                        os.replace(tmp_jpg, cache_jpg)
                        return FileResponse(cache_jpg, media_type="image/jpeg")
        if os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 512:
            os.replace(tmp_jpg, cache_jpg)
            return FileResponse(cache_jpg, media_type="image/jpeg")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Thumbnail extraction failed: {e}")
    finally:
        if os.path.isfile(tmp_jpg):
            try:
                os.remove(tmp_jpg)
            except Exception:
                pass
    raise HTTPException(status_code=404, detail="Could not extract non-blank thumbnail")


@app.get("/api/posts/{account_id}")
def get_posts(account_id: str, limit: int = 15, include_hidden: bool = False):
    acc = account_store.get_account(account_id, include_secrets=True)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    try:
        raw_posts = instagram_client.get_user_media(acc, limit=max(1, min(30, limit)), timeout=15)
        deleted_ids = get_deleted_post_identifiers() if not include_hidden else set()

        filtered = []
        for p in raw_posts:
            pid = str(p.get("id", "")).strip()
            plink = (p.get("permalink") or "").split("?")[0].strip().rstrip("/")
            pshort = plink.split("/")[-1] if plink else ""
            if not include_hidden:
                if pid in deleted_ids or (plink and plink in deleted_ids) or (pshort and pshort in deleted_ids):
                    continue
            filtered.append(p)

        posts = filtered[:limit]

        def enrich(p: Dict[str, Any]) -> Dict[str, Any]:
            mid = str(p.get("id") or "").strip()
            metrics = instagram_client.get_media_insights(acc, mid) if mid else {"views": 0, "reach": 0, "likes": 0, "comments": 0, "shares": 0, "saved": 0}
            if p.get("like_count") is not None and metrics.get("likes", 0) == 0:
                metrics["likes"] = int(p.get("like_count") or 0)
            if p.get("comments_count") is not None and metrics.get("comments", 0) == 0:
                metrics["comments"] = int(p.get("comments_count") or 0)
            views_n = int(metrics.get("views") or 0)
            reach_n = int(metrics.get("reach") or 0)
            denom = reach_n if reach_n > 0 else views_n
            if denom > 0:
                eng = int(metrics.get("likes") or 0) + int(metrics.get("comments") or 0) + int(metrics.get("shares") or 0) + int(metrics.get("saved") or 0)
                metrics["er_pct"] = round((eng / denom) * 100.0, 2)
            out_item = {**p, "metrics": metrics}
            if mid and p.get("media_url"):
                _POST_MEDIA_URLS[mid] = p["media_url"]
                if p.get("media_type") == "VIDEO" and not p.get("thumbnail_url"):
                    out_item["video_thumb_url"] = f"/api/posts/video-thumb/{mid}?account_id={acc['id']}"
            return out_item

        if not posts:
            return []
        with ThreadPoolExecutor(max_workers=min(8, len(posts))) as pool:
            return list(pool.map(enrich, posts))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)[:220])


# ==================== Creator Analytics Engine (30-Day Funnel & Cadence) ====================

def _parse_user_insight_totals(raw: Dict[str, Any]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    items = (raw.get("data") or {})
    if isinstance(items, dict):
        items = items.get("data") or []
    if not isinstance(items, list):
        return out
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        tv = it.get("total_value")
        if isinstance(tv, dict) and tv.get("value") is not None:
            out[name] = int(tv.get("value") or 0)
        elif isinstance(it.get("values"), list) and it["values"]:
            out[name] = sum(int(v.get("value") or 0) for v in it["values"] if isinstance(v, dict))
    return out


def _parse_demographic_breakdown(raw: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = raw.get("data") or []
    if isinstance(items, dict):
        items = items.get("data") or []
    if not isinstance(items, list):
        return []
    rows: List[Dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        tv = it.get("total_value") or {}
        bds = tv.get("breakdowns") or []
        for bd in bds:
            if not isinstance(bd, dict):
                continue
            for res in (bd.get("results") or []):
                if not isinstance(res, dict):
                    continue
                dims = res.get("dimension_values") or []
                label = " / ".join(str(d) for d in dims if d) or "Unknown"
                val = int(res.get("value") or 0)
                if val > 0:
                    rows.append({"label": label, "value": val})
    total = sum(r["value"] for r in rows) or 1
    rows.sort(key=lambda r: r["value"], reverse=True)
    for r in rows:
        r["pct"] = round((r["value"] / total) * 100.0, 1)
    return rows


@app.get("/api/analytics/{account_id}")
def get_account_analytics(account_id: str, refresh: bool = False):
    acc = account_store.get_account(account_id, include_secrets=True)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")

    now_ts = time.time()
    cached = _ANALYTICS_CACHE.get(acc["id"])
    if not refresh and cached and (now_ts - cached.get("ts", 0)) < _ANALYTICS_CACHE_TTL_SEC:
        return cached["payload"]

    until_ts = int(now_ts)
    since_ts = until_ts - (30 * 86400)

    funnel_raw = instagram_client.get_user_insights(
        acc,
        metric="views,reach,profile_views,accounts_engaged,total_interactions",
        period="day",
        metric_type="total_value",
        since=since_ts,
        until=until_ts,
    )
    funnel_vals = _parse_user_insight_totals(funnel_raw)

    follow_type_raw = instagram_client.get_user_insights(
        acc,
        metric="reach",
        period="day",
        metric_type="total_value",
        breakdown="follow_type",
        since=since_ts,
        until=until_ts,
    )
    follow_type_rows = _parse_demographic_breakdown(follow_type_raw)
    non_follower_pct = None
    for row in follow_type_rows:
        if "NON_FOLLOWER" in row["label"].upper():
            non_follower_pct = row["pct"]
            break

    recent_posts: List[Dict[str, Any]] = []
    try:
        recent_posts = get_posts(acc["id"], limit=20, include_hidden=False)
    except Exception:
        recent_posts = []

    views_list: List[float] = []
    er_list: List[float] = []
    total_saves = 0
    total_shares = 0
    total_likes = 0
    total_comments = 0
    by_type: Dict[str, int] = {"VIDEO": 0, "IMAGE": 0, "CAROUSEL_ALBUM": 0}
    post_timestamps = []
    posts_last_30d = 0

    from datetime import datetime as _dt, timezone as _tz

    now_dt = _dt.now(_tz.utc)
    for p in recent_posts:
        m = p.get("metrics") or {}
        mt = str(p.get("media_type") or "IMAGE").upper()
        by_type[mt] = by_type.get(mt, 0) + 1
        views_list.append(float(m.get("views") or 0))
        total_saves += int(m.get("saved") or 0)
        total_shares += int(m.get("shares") or 0)
        total_likes += int(m.get("likes") or 0)
        total_comments += int(m.get("comments") or 0)
        if m.get("er_pct") is not None:
            er_list.append(float(m["er_pct"]))
        ts_str = p.get("timestamp")
        if ts_str:
            try:
                dt_obj = _dt.fromisoformat(str(ts_str).replace("Z", "+00:00"))
                post_timestamps.append(dt_obj)
                if (now_dt - dt_obj).days <= 30:
                    posts_last_30d += 1
            except Exception:
                pass

    def _median(vals: List[float]) -> Optional[float]:
        if not vals:
            return None
        s = sorted(vals)
        mid = len(s) // 2
        return round(s[mid], 2) if len(s) % 2 == 1 else round((s[mid - 1] + s[mid]) / 2.0, 2)

    post_timestamps.sort(reverse=True)
    days_since_last_post = round((now_dt - post_timestamps[0]).total_seconds() / 86400.0, 1) if post_timestamps else None
    gap_days = [
        (post_timestamps[i] - post_timestamps[i + 1]).total_seconds() / 86400.0
        for i in range(len(post_timestamps) - 1)
        if (post_timestamps[i] - post_timestamps[i + 1]).total_seconds() >= 0
    ]

    median_views = _median(views_list)
    median_gap_days = _median(gap_days)
    avg_er_pct = round(sum(er_list) / len(er_list), 2) if er_list else 0.0

    health_alerts: List[str] = []
    if days_since_last_post is not None and days_since_last_post > 5.0:
        health_alerts.append(f"Posting gap is {days_since_last_post} days. Target a steady 3-5x/week cadence.")
    if len(recent_posts) >= 5 and total_saves == 0:
        health_alerts.append("0 saves across recent posts. Try 3-6 slide Carousels to boost saves and swipe re-serves.")
    if by_type.get("CAROUSEL_ALBUM", 0) == 0 and len(recent_posts) >= 4:
        health_alerts.append("No Carousels published recently — Carousels often drive 2-3x higher save rates.")

    reach_30d = int(funnel_vals.get("reach") or 0)
    profile_views_30d = int(funnel_vals.get("profile_views") or 0)
    pv_rate_pct = round((profile_views_30d / reach_30d) * 100.0, 2) if reach_30d > 0 else 0.0

    payload = {
        "account_id": acc["id"],
        "username": acc.get("username") or acc["id"],
        "window_days": 30,
        "funnel": {
            "views": int(funnel_vals.get("views") or sum(views_list)),
            "reach": reach_30d,
            "profile_views": profile_views_30d,
            "profile_visit_rate_pct": pv_rate_pct,
            "accounts_engaged": int(funnel_vals.get("accounts_engaged") or 0),
            "total_interactions": int(funnel_vals.get("total_interactions") or (total_likes + total_comments + total_shares + total_saves)),
            "non_follower_reach_pct": non_follower_pct,
            "follow_type_breakdown": follow_type_rows,
        },
        "ledger": {
            "posts_sampled": len(recent_posts),
            "posts_last_30d": posts_last_30d,
            "median_views": median_views,
            "total_likes": total_likes,
            "total_comments": total_comments,
            "total_saves": total_saves,
            "total_shares": total_shares,
            "avg_er_pct": avg_er_pct,
            "days_since_last_post": days_since_last_post,
            "median_gap_days": median_gap_days,
            "media_mix": by_type,
        },
        "recommended_window": "Mon / Thu / Fri 12:00-15:00 UTC",
        "health_alerts": health_alerts,
        "updated_at": int(now_ts),
    }
    _ANALYTICS_CACHE[acc["id"]] = {"ts": now_ts, "payload": payload}
    return payload


# ==================== Followers Tracking Endpoints ====================

def load_followers_history() -> Dict[str, Any]:
    data = config.load_json_safe(_followers_history_file(), default={})
    return data if isinstance(data, dict) else {}


def sync_follower_delta(account_id: str, current_count: int, engagers: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    store = load_followers_history()
    acc_state = store.get(account_id) or {"last_count": current_count, "followers": []}
    entries = list(acc_state.get("followers") or [])
    last_count = int(acc_state.get("last_count") if acc_state.get("last_count") is not None else current_count)
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    if engagers:
        existing_handles = {str(e.get("username", "")).lower() for e in entries if e.get("username")}
        for eng in engagers:
            uname = str(eng.get("username") or "").strip().lstrip("@")
            if uname and uname.lower() not in existing_handles:
                entries.insert(
                    0,
                    {
                        "id": f"eng_{int(time.time()*1000)}_{len(entries)}",
                        "username": uname,
                        "display_name": f"@{uname}",
                        "source": "engager",
                        "note": eng.get("note") or "Recent post commenter / engager",
                        "timestamp": eng.get("timestamp") or now_iso,
                    },
                )
                existing_handles.add(uname.lower())

    delta = max(0, current_count - last_count)
    if delta > 0:
        for i in range(delta):
            num = last_count + i + 1
            entries.insert(
                0,
                {
                    "id": f"delta_{int(time.time()*1000)}_{num}",
                    "username": "",
                    "display_name": f"Follower #{num}",
                    "source": "graph_delta",
                    "note": "Detected via Instagram Graph API follower count increase",
                    "timestamp": now_iso,
                },
            )

    if not entries and current_count > 0:
        for i in range(min(current_count, 10)):
            num = current_count - i
            entries.append(
                {
                    "id": f"seed_{account_id}_{num}",
                    "username": "",
                    "display_name": f"Follower #{num}",
                    "source": "graph_snapshot",
                    "note": "Tracked via Instagram Graph API follower count",
                    "timestamp": now_iso,
                }
            )

    acc_state["last_count"] = current_count
    acc_state["followers"] = entries[:50]
    store[account_id] = acc_state
    try:
        config.atomic_save_json(_followers_history_file(), store)
    except Exception:
        pass
    return {"followers_count": current_count, "delta": delta, "followers": entries[:10]}


class FollowerCreateRequest(BaseModel):
    username: str
    note: Optional[str] = ""


@app.get("/api/followers/{account_id}")
def get_recent_followers(account_id: str, sync: bool = False):
    acc = account_store.get_account(account_id, include_secrets=True)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    current_count = int(acc.get("followers_count") or 0)
    engagers: List[Dict[str, Any]] = []

    if sync or current_count == 0:
        try:
            u_data = instagram_client.get_user_info(acc, timeout=10)
            if u_data.get("followers_count") is not None:
                current_count = int(u_data["followers_count"])
                account_store.update_account(acc["id"], {"followers_count": current_count})
        except Exception:
            pass

    if sync:
        try:
            media_items = instagram_client.get_user_media(acc, limit=3, timeout=10)
            own_uname = (acc.get("username") or "").lower()
            for m in media_items[:3]:
                mid = str(m.get("id") or "")
                if not mid:
                    continue
                for c in instagram_client.get_media_comments(acc, mid, timeout=8):
                    uname = c.get("username") or (c.get("from") or {}).get("username") or ""
                    if uname and uname.lower() != own_uname:
                        engagers.append(
                            {
                                "username": uname,
                                "note": f'Commented: "{(c.get("text") or "")[:40]}"',
                                "timestamp": c.get("timestamp"),
                            }
                        )
        except Exception:
            pass

    state = sync_follower_delta(acc["id"], current_count, engagers=engagers)
    return {
        "account_id": acc["id"],
        "username": acc.get("username"),
        "followers_count": state["followers_count"],
        "delta": state["delta"],
        "followers": state["followers"],
    }


@app.post("/api/followers/{account_id}")
def add_follower_entry(account_id: str, req: FollowerCreateRequest):
    acc = account_store.get_account(account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    clean_uname = req.username.strip().lstrip("@")
    if not clean_uname:
        raise HTTPException(status_code=400, detail="Username is required")

    store = load_followers_history()
    current_count = int(acc.get("followers_count") or 0)
    acc_state = store.get(acc["id"]) or {"last_count": current_count, "followers": []}
    entries = [e for e in (acc_state.get("followers") or []) if str(e.get("username") or "").lower() != clean_uname.lower()]
    entries.insert(
        0,
        {
            "id": f"manual_{int(time.time()*1000)}",
            "username": clean_uname,
            "display_name": f"@{clean_uname}",
            "source": "manual",
            "note": (req.note or "").strip() or "Added follower handle",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )
    acc_state["followers"] = entries[:50]
    store[acc["id"]] = acc_state
    config.atomic_save_json(_followers_history_file(), store)
    return {"status": "success", "account_id": acc["id"], "followers_count": current_count, "followers": entries[:10]}


@app.delete("/api/followers/{account_id}/{entry_id}")
def delete_follower_entry(account_id: str, entry_id: str):
    acc = account_store.get_account(account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    store = load_followers_history()
    acc_state = store.get(acc["id"]) or {"last_count": 0, "followers": []}
    entries = [e for e in (acc_state.get("followers") or []) if str(e.get("id")) != str(entry_id)]
    acc_state["followers"] = entries
    store[acc["id"]] = acc_state
    config.atomic_save_json(_followers_history_file(), store)
    return {"status": "success", "followers": entries[:10]}


# ==================== Reference Face, Pinterest & Audio Endpoints ====================

@app.get("/api/influencer/reference")
def get_influencer_reference(account_id: Optional[str] = None):
    acc = account_store.get_account(account_id, include_secrets=False) if account_id else account_store.get_first_account_by_mode("ugc", include_secrets=False)
    acc_id = acc["id"] if acc else "default"
    ref_path = influencer_pipeline.get_reference_image(acc_id)
    all_refs = influencer_pipeline.list_reference_images(acc_id)
    if ref_path and os.path.isfile(ref_path):
        fname = os.path.basename(ref_path)
        return {
            "has_reference": True,
            "account_id": acc_id,
            "filename": fname,
            "url": f"/influencer_reference/{config.sanitize_slug(acc_id)}/{fname}?t={int(time.time())}",
            "all_references": all_refs,
        }
    return {"has_reference": False, "account_id": acc_id, "filename": None, "url": None, "all_references": []}


@app.post("/api/influencer/upload-reference")
async def upload_influencer_reference(
    file: UploadFile = File(...),
    account_id: str = Form("default"),
):
    safe_name = config.sanitize_filename(file.filename or "reference.jpg", fallback="reference")
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in config.ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=400, detail=f"Unsupported image extension '{ext}'. Allowed: jpg, jpeg, png, webp.")

    content = await file.read()
    if not content or len(content) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Reference image must be between 1 byte and 25 MB.")

    ref_dir = account_store.get_account_ref_dir(account_id)
    dest_name = f"ref_{int(time.time())}_{safe_name}"
    dest_path = config.safe_resolve_under(ref_dir, dest_name)
    if not dest_path:
        raise HTTPException(status_code=400, detail="Invalid upload filename.")

    with open(dest_path, "wb") as f:
        f.write(content)

    slug = config.sanitize_slug(account_id)
    return {
        "status": "success",
        "account_id": account_id,
        "filename": dest_name,
        "url": f"/influencer_reference/{slug}/{dest_name}?t={int(time.time())}",
    }


class PinterestSearchRequest(BaseModel):
    query: str
    limit: Optional[int] = 12


@app.post("/api/influencer/pinterest-search")
def pinterest_search(req: PinterestSearchRequest):
    caps = influencer_pipeline.get_capabilities()
    if not caps["playwright"]:
        raise HTTPException(
            status_code=501,
            detail="Pinterest scraping requires the 'full' Docker profile (Playwright). Use local upload or Gemini AI generation in 'lite' mode.",
        )
    try:
        req_limit = max(int(req.limit or 12), 10)
        pins = influencer_pipeline.search_pinterest(req.query, limit=req_limit)
        pins = [p for p in pins if not influencer_pipeline.is_pin_used(p.get("url") if isinstance(p, dict) else p)]
        for p in pins:
            if isinstance(p, dict) and p.get("url"):
                PIN_METADATA_CACHE[p["url"]] = p.get("alt", "")
        return {"status": "success", "pins": pins}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Pinterest search failed: {str(e)[:200]}")


@app.get("/api/ugc/audio-tracks")
def list_ugc_audio_tracks():
    tracks = influencer_pipeline.list_audio_library()
    return {
        "status": "ok",
        "tracks": [
            {
                "file": t.get("file"),
                "title": t.get("title"),
                "artist": t.get("artist", ""),
                "style": t.get("style", ""),
                "license": t.get("license", ""),
            }
            for t in tracks
        ],
        "recent_history": influencer_pipeline._load_audio_history()[-10:],
    }


@app.get("/api/ugc/pin-proxy")
@app.get("/api/influencer/pin-proxy")
def proxy_pinterest_image(url: str):
    """SSRF-safe HTTPS proxy strictly allowlisted to *.pinimg.com preview images."""
    try:
        data, ctype = influencer_pipeline.fetch_pinterest_proxy_bytes(url)
        return Response(content=data, media_type=ctype, headers={"Cache-Control": "public, max-age=3600"})
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Image proxy error: {str(exc)[:140]}")


# ==================== Multi-Slide Carousel Studio, Vision QC & Preview Editor ====================

class CarouselAddRequest(BaseModel):
    account_id: str
    filename: Optional[str] = None
    pin_url: Optional[str] = None


class CarouselRemoveRequest(BaseModel):
    account_id: str
    filename: Optional[str] = None
    index: Optional[int] = None


class CarouselClearRequest(BaseModel):
    account_id: str


class CarouselPropositionsRequest(BaseModel):
    account_id: Optional[str] = None
    topic: str = ""
    slides_per_carousel: int = 4
    num_propositions: int = 3


class QCCheckRequest(BaseModel):
    account_id: str
    filename: Optional[str] = None


class ModifyPreviewRequest(BaseModel):
    account_id: str
    edit_prompt: str
    filename: Optional[str] = None
    engine: str = "gemini_flash"
    include_reference: bool = True


class RevertPreviewRequest(BaseModel):
    account_id: str


class PublishCarouselRequest(BaseModel):
    account_id: str
    caption: Optional[str] = ""
    clear_after_publish: bool = True


@app.get("/api/ugc/carousel")
def get_carousel_tray(account_id: str):
    acc = account_store.get_account(account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    slides = _get_carousel_slides(acc["id"])
    public_slides = [
        {
            "filename": s.get("filename"),
            "media_type": s.get("media_type", "IMAGE"),
            "media_url": _make_media_url(s["path"], acc["id"]),
            "added_at": s.get("added_at"),
            "qc_report": s.get("qc_report"),
        }
        for s in slides
    ]
    return {"status": "ok", "account_id": acc["id"], "slides": public_slides, "count": len(public_slides)}


@app.post("/api/ugc/carousel/add")
def add_carousel_slide(req: CarouselAddRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    state = get_account_state(acc["id"])
    src: Optional[str] = None
    if req.filename:
        src = _resolve_safe_media_path(req.filename) or config.safe_resolve_under(
            account_store.get_account_media_dir(acc["id"]), os.path.basename(req.filename.split("?")[0])
        )
    if not src or not os.path.isfile(src):
        cand = state.get("last_media")
        if cand and os.path.isfile(cand):
            src = cand
    if not src or not os.path.isfile(src):
        raise HTTPException(status_code=400, detail="No valid media available to add to carousel.")

    ext = os.path.splitext(src)[1].lower()
    if ext not in config.ALLOWED_MEDIA_EXTS:
        raise HTTPException(status_code=400, detail="Unsupported carousel slide extension.")

    slides = _get_carousel_slides(acc["id"])
    if len(slides) >= 10:
        raise HTTPException(status_code=400, detail="Instagram Carousels allow a maximum of 10 slides.")

    media_dir = account_store.get_account_media_dir(acc["id"])
    slide_name = f"carousel_slide_{int(time.time() * 1000)}{ext}"
    slide_dest = os.path.join(media_dir, slide_name)
    shutil.copy2(src, slide_dest)

    m_type = "IMAGE" if ext in config.ALLOWED_IMAGE_EXTS else "VIDEO"
    entry = {
        "filename": slide_name,
        "path": slide_dest,
        "media_type": m_type,
        "pin_url": req.pin_url or state.get("source_pin_url") or "",
        "qc_report": state.get("qc_report"),
        "added_at": int(time.time()),
    }
    slides.append(entry)
    _save_carousel_slides(acc["id"], slides)
    state["carousel_count"] = len(slides)
    return {
        "status": "added",
        "count": len(slides),
        "slides": [
            {
                "filename": s["filename"],
                "media_type": s.get("media_type", "IMAGE"),
                "media_url": _make_media_url(s["path"], acc["id"]),
                "added_at": s.get("added_at"),
                "qc_report": s.get("qc_report"),
            }
            for s in slides
        ],
    }


@app.post("/api/ugc/carousel/remove")
def remove_carousel_slide(req: CarouselRemoveRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    slides = _get_carousel_slides(acc["id"])
    if req.filename:
        target = os.path.basename(req.filename.split("?")[0])
        slides = [s for s in slides if s.get("filename") != target]
    elif req.index is not None and 0 <= int(req.index) < len(slides):
        slides.pop(int(req.index))
    _save_carousel_slides(acc["id"], slides)
    state = get_account_state(acc["id"])
    state["carousel_count"] = len(slides)
    return {
        "status": "removed",
        "count": len(slides),
        "slides": [
            {
                "filename": s["filename"],
                "media_type": s.get("media_type", "IMAGE"),
                "media_url": _make_media_url(s["path"], acc["id"]),
                "added_at": s.get("added_at"),
            }
            for s in slides
        ],
    }


@app.post("/api/ugc/carousel/clear")
def clear_carousel_tray(req: CarouselClearRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    _save_carousel_slides(acc["id"], [])
    get_account_state(acc["id"])["carousel_count"] = 0
    return {"status": "cleared", "slides": [], "count": 0}


@app.post("/api/ugc/carousel/propositions")
def create_carousel_propositions(req: CarouselPropositionsRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False) if req.account_id else None
    props = ai_assistant.generate_carousel_propositions(
        topic=req.topic,
        niche=(acc or {}).get("niche") or "",
        persona_description=(acc or {}).get("persona_description") or "",
        slides_per_carousel=req.slides_per_carousel,
        num_propositions=req.num_propositions,
    )
    return {"status": "ok", "propositions": props}


@app.post("/api/ugc/qc-check")
@app.post("/api/influencer/qc-check")
def run_ugc_qc_check(req: QCCheckRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    state = get_account_state(acc["id"])
    target: Optional[str] = None
    if req.filename:
        target = _resolve_safe_media_path(req.filename) or config.safe_resolve_under(
            account_store.get_account_media_dir(acc["id"]), os.path.basename(req.filename.split("?")[0])
        )
    if not target or not os.path.isfile(target):
        cand = state.get("last_media")
        if cand and os.path.isfile(cand):
            target = cand
    if not target or not os.path.isfile(target):
        raise HTTPException(status_code=400, detail="No rendered preview media found to audit with Vision QC.")
    ref_image = influencer_pipeline.get_reference_image(acc["id"])
    report = ai_assistant.run_forensic_vision_qc(target, reference_path=ref_image)
    report["filename"] = os.path.basename(target)
    state["qc_report"] = report
    return {"status": "ok", "qc_report": report}


@app.post("/api/ugc/modify-preview")
def modify_ugc_preview(req: ModifyPreviewRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    edit_txt = (req.edit_prompt or "").strip()
    if not edit_txt:
        raise HTTPException(status_code=400, detail="Please enter an edit instruction.")
    state = get_account_state(acc["id"])
    src: Optional[str] = None
    if req.filename:
        src = _resolve_safe_media_path(req.filename) or config.safe_resolve_under(
            account_store.get_account_media_dir(acc["id"]), os.path.basename(req.filename.split("?")[0])
        )
    if not src or not os.path.isfile(src):
        cand = state.get("last_media")
        if cand and os.path.isfile(cand):
            src = cand
    if not src or not os.path.isfile(src) or os.path.splitext(src)[1].lower() not in config.ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=400, detail="Preview modification requires a current image preview.")

    media_dir = account_store.get_account_media_dir(acc["id"])
    ts = int(time.time() * 1000)
    bak_path = os.path.join(media_dir, f"edit_bak_{ts}.jpg")
    shutil.copy2(src, bak_path)

    out_path = os.path.join(media_dir, f"post_edited_{ts}.jpg")
    ref_img = influencer_pipeline.get_reference_image(acc["id"]) if req.include_reference else None
    tier = "pro" if "pro" in (req.engine or "").lower() else "flash"
    try:
        influencer_pipeline.modify_ugc_image(
            source_img_path=src,
            edit_prompt=edit_txt,
            ref_img_path=ref_img,
            model_tier=tier,
            output_path=out_path,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Preview edit failed: {str(exc)[:220]}")

    history = list(state.get("edit_history") or [])
    history.append({"backup_path": bak_path, "prev_qc_report": state.get("qc_report"), "ts": ts})
    state["edit_history"] = history[-6:]
    state["edit_history_count"] = len(state["edit_history"])
    state["last_media"] = out_path
    state["media_type"] = "IMAGE"
    state["media_url"] = _make_media_url(out_path, acc["id"])
    state["qc_report"] = None
    return {
        "status": "completed",
        "media_type": "IMAGE",
        "media_url": state["media_url"],
        "filename": os.path.basename(out_path),
        "edit_history_count": state["edit_history_count"],
    }


@app.post("/api/ugc/revert-preview")
def revert_ugc_preview(req: RevertPreviewRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    state = get_account_state(acc["id"])
    history = list(state.get("edit_history") or [])
    if not history:
        raise HTTPException(status_code=400, detail="No previous preview edit to undo.")
    snap = history.pop()
    state["edit_history"] = history
    state["edit_history_count"] = len(history)
    bak_path = snap.get("backup_path")
    if not bak_path or not os.path.isfile(bak_path):
        raise HTTPException(status_code=404, detail="Previous preview backup file is no longer available.")
    state["last_media"] = bak_path
    state["media_type"] = "IMAGE"
    state["media_url"] = _make_media_url(bak_path, acc["id"])
    state["qc_report"] = snap.get("prev_qc_report")
    return {
        "status": "reverted",
        "media_type": "IMAGE",
        "media_url": state["media_url"],
        "filename": os.path.basename(bak_path),
        "edit_history_count": state["edit_history_count"],
    }


@app.post("/api/pipeline/publish-carousel")
def publish_carousel_post(req: PublishCarouselRequest):
    acc = account_store.get_account(req.account_id, include_secrets=True)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found.")
    slides = _get_carousel_slides(acc["id"])
    if len(slides) < 2:
        raise HTTPException(status_code=400, detail="Add at least 2 slides to the Carousel tray before publishing.")

    staged_items: List[Dict[str, str]] = []
    try:
        for sl in slides:
            is_vid = sl.get("media_type") == "VIDEO"
            pub_url = instagram_client.stage_media_public_url(sl["path"], is_video=is_vid)
            staged_items.append({"url": pub_url, "media_type": "VIDEO" if is_vid else "IMAGE"})

        cap_txt = (req.caption or "").strip()
        if acc.get("constant_hashtags"):
            cap_txt = watch_agent.apply_constant_hashtags_to_caption(cap_txt, acc["constant_hashtags"])

        pub_res = instagram_client.publish_carousel(account=acc, media_items=staged_items, caption=cap_txt)
        for sl in slides:
            if sl.get("pin_url"):
                influencer_pipeline.mark_pin_as_posted(sl["pin_url"], acc["id"])
        if req.clear_after_publish:
            _save_carousel_slides(acc["id"], [])
            get_account_state(acc["id"])["carousel_count"] = 0

        return {
            "status": "published",
            "id": pub_res["published_id"],
            "account": acc.get("username") or acc["id"],
            "account_id": acc["id"],
            "media_type": "CAROUSEL_ALBUM",
            "slide_count": pub_res["slide_count"],
            "permalink": pub_res["permalink"],
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:250])


# ==================== UGC Creation & AI Generation Endpoints ====================

@app.post("/api/ugc/upload")
async def upload_ugc_media(
    file: UploadFile = File(...),
    account_id: str = Form(...),
    mode: str = Form("photo_reel"),
    audio_file: str = Form(""),
    duration: int = Form(6),
):
    acc = account_store.get_account(account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")

    safe_name = config.sanitize_filename(file.filename or "upload.jpg", fallback="ugc")
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in config.ALLOWED_MEDIA_EXTS:
        raise HTTPException(status_code=400, detail=f"Unsupported file extension '{ext}'.")

    content = await file.read()
    if not content or len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="File size must be between 1 byte and 250 MB.")

    media_dir = account_store.get_account_media_dir(acc["id"])
    ts = int(time.time())
    raw_name = f"src_{ts}_{safe_name}"
    raw_path = config.safe_resolve_under(media_dir, raw_name)
    if not raw_path:
        raise HTTPException(status_code=400, detail="Invalid filename.")

    with open(raw_path, "wb") as f:
        f.write(content)

    state = get_account_state(acc["id"])
    is_img = ext in config.ALLOWED_IMAGE_EXTS
    audio_path = influencer_pipeline.resolve_audio_path(audio_file or None)
    out_path: Optional[str] = None

    try:
        if is_img:
            if mode == "normal_post":
                out_path = os.path.join(media_dir, f"post_{ts}.jpg")
                from PIL import Image

                with Image.open(raw_path) as im:
                    im.convert("RGB").save(out_path, format="JPEG", quality=93)
                m_type = "IMAGE"
            elif mode == "motion_reel":
                out_path = os.path.join(media_dir, f"reel_{ts}.mp4")
                influencer_pipeline.compile_motion_reel(raw_path, audio_path=audio_path, duration=duration, output_path=out_path)
                m_type = "VIDEO"
            else:
                out_path = os.path.join(media_dir, f"reel_{ts}.mp4")
                influencer_pipeline.compile_photo_reel(raw_path, audio_path=audio_path, duration=duration, output_path=out_path)
                m_type = "VIDEO"
        else:
            out_path = os.path.join(media_dir, f"reel_{ts}.mp4")
            replace_audio = (mode == "video_with_music")
            influencer_pipeline.normalize_vertical_video(
                raw_path,
                audio_path=audio_path if replace_audio else None,
                output_path=out_path,
                replace_audio=replace_audio,
            )
            m_type = "VIDEO"
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Media compilation failed: {str(exc)[:220]}")
    finally:
        if os.path.isfile(raw_path) and raw_path != out_path:
            try:
                os.remove(raw_path)
            except Exception:
                pass

    media_url = _make_media_url(out_path, acc["id"])
    state.update(
        {
            "status": "completed",
            "progress": 100,
            "message": f"{m_type.title()} ready for preview & publish!",
            "error_type": None,
            "last_media": out_path,
            "media_type": m_type,
            "media_url": media_url,
            "source_pin_url": None,
        }
    )
    return {
        "status": "completed",
        "account_id": acc["id"],
        "media_type": m_type,
        "media_url": media_url,
        "filename": os.path.basename(out_path),
    }


@app.post("/api/ugc/upload-target")
async def upload_ugc_target_photo(file: UploadFile = File(...), account_id: str = Form(...)):
    """Uploads an optional target pose/outfit inspiration photo for AI character transfer."""
    acc = account_store.get_account(account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    safe_name = config.sanitize_filename(file.filename or "target.jpg", fallback="target")
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in config.ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=400, detail="Target photo must be jpg, jpeg, png, or webp.")
    content = await file.read()
    if not content or len(content) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Target image must be under 25 MB.")
    media_dir = account_store.get_account_media_dir(acc["id"])
    dest_name = f"target_{int(time.time())}_{safe_name}"
    dest_path = config.safe_resolve_under(media_dir, dest_name)
    if not dest_path:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    with open(dest_path, "wb") as f:
        f.write(content)
    return {
        "status": "ok",
        "target_filename": dest_name,
        "url": _make_media_url(dest_path, acc["id"]),
    }


class UGCGenerateRequest(BaseModel):
    account_id: str
    mode: str = "photo_reel"  # normal_post | photo_reel | motion_reel
    topic: Optional[str] = ""
    target_url: Optional[str] = None
    target_filename: Optional[str] = None
    engine: Optional[str] = "gemini_flash"  # gemini_flash | gemini_pro | insightface
    custom_prompt: Optional[str] = None
    audio_file: Optional[str] = None
    duration: int = 6


def _run_ugc_worker(req: UGCGenerateRequest) -> None:
    acc = account_store.get_account(req.account_id, include_secrets=False)
    if not acc:
        return
    state = get_account_state(acc["id"])
    state["status"] = "running"
    state["progress"] = 10
    state["error_type"] = None
    state["last_prompt"] = (req.topic or req.custom_prompt or "").strip()
    state["source_pin_url"] = req.target_url
    state["message"] = "Preparing UGC generation pipeline..."

    media_dir = account_store.get_account_media_dir(acc["id"])
    ts = int(time.time())
    temp_target: Optional[str] = None
    cleanup_target = False

    try:
        if req.target_filename:
            cand = config.safe_resolve_under(media_dir, os.path.basename(req.target_filename))
            if cand and os.path.isfile(cand):
                temp_target = cand

        if not temp_target and req.target_url:
            state["progress"] = 20
            state["message"] = "Downloading selected reference photo..."
            temp_target = os.path.join(supoclip_agent.SUPOCLIP_WORKSPACE_DIR, f"temp_pin_{ts}.jpg")
            cleanup_target = True
            influencer_pipeline.download_image(req.target_url, temp_target)

        ref_image = influencer_pipeline.get_reference_image(acc["id"])
        engine = (req.engine or "gemini_flash").strip().lower()
        generated_img = os.path.join(media_dir, f"post_{ts}.jpg")

        if engine == "insightface":
            if not temp_target or not os.path.isfile(temp_target):
                raise ValueError("InsightFace requires a target photo (upload one or pick from Pinterest search).")
            state["progress"] = 45
            state["message"] = "Running local InsightFace character swap..."
            influencer_pipeline.execute_face_swap(
                target_img_path=temp_target,
                ref_img_path=ref_image,
                output_path=generated_img,
                account_id=acc["id"],
            )
        else:
            state["progress"] = 45
            state["message"] = "Generating photorealistic 9:16 UGC frame with Gemini AI..."
            tier = "pro" if "pro" in engine else "flash"
            influencer_pipeline.generate_ugc_image(
                topic=req.topic or "",
                persona_description=acc.get("persona_description") or "",
                ref_img_path=ref_image,
                target_img_path=temp_target,
                custom_prompt=req.custom_prompt or acc.get("default_swap_prompt") or "",
                model_tier=tier,
                output_path=generated_img,
            )

        audio_path = influencer_pipeline.resolve_audio_path(req.audio_file or None)
        if req.mode == "normal_post":
            final_path = generated_img
            m_type = "IMAGE"
        elif req.mode == "motion_reel":
            state["progress"] = 80
            state["message"] = "Compiling 9:16 Ken Burns Motion Reel + music..."
            final_path = os.path.join(media_dir, f"reel_{ts}.mp4")
            influencer_pipeline.compile_motion_reel(generated_img, audio_path=audio_path, duration=req.duration, output_path=final_path)
            m_type = "VIDEO"
        else:
            state["progress"] = 80
            state["message"] = "Compiling 9:16 Photo Reel + music..."
            final_path = os.path.join(media_dir, f"reel_{ts}.mp4")
            influencer_pipeline.compile_photo_reel(generated_img, audio_path=audio_path, duration=req.duration, output_path=final_path)
            m_type = "VIDEO"

        if req.target_url:
            record_media_source(final_path, req.target_url)

        state.update(
            {
                "status": "completed",
                "progress": 100,
                "message": f"{m_type.title()} ready for preview and publishing!",
                "last_media": final_path,
                "media_type": m_type,
                "media_url": _make_media_url(final_path, acc["id"]),
                "source_pin_url": req.target_url,
            }
        )
    except Exception as exc:
        msg = str(exc)
        state["status"] = "failed"
        state["progress"] = 0
        state["error_type"] = "quota_exceeded" if ("quota" in msg.lower() or "resource_exhausted" in msg.lower()) else "general"
        state["message"] = f"Generation error: {msg[:240]}"
    finally:
        if cleanup_target and temp_target and os.path.isfile(temp_target):
            try:
                os.remove(temp_target)
            except Exception:
                pass


@app.post("/api/ugc/generate")
@app.post("/api/influencer/generate")
def start_ugc_generation(req: UGCGenerateRequest, background_tasks: BackgroundTasks):
    if not account_store.get_account(req.account_id, include_secrets=False):
        raise HTTPException(status_code=404, detail="Account not found")
    state = get_account_state(req.account_id)
    if state.get("status") == "running":
        return JSONResponse({"status": "busy", "message": "Generation already in progress."}, status_code=400)
    background_tasks.add_task(_run_ugc_worker, req)
    return {"status": "started", "mode": req.mode, "engine": req.engine or "gemini_flash"}


# ==================== AI Assistant & Pipeline Status / Publish ====================

class AICaptionRequest(BaseModel):
    account_id: str
    prompt: Optional[str] = ""
    filename: Optional[str] = None
    use_vision: bool = True


@app.get("/api/ai/idea")
def ai_idea(account_id: str):
    acc = account_store.get_account(account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    idea = ai_assistant.generate_idea(
        niche=acc.get("niche") or "",
        persona_description=acc.get("persona_description") or "",
    )
    return {"idea": idea}


@app.post("/api/ai/caption")
def ai_caption(req: AICaptionRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    img_path: Optional[str] = None
    if req.use_vision:
        if req.filename:
            img_path = _resolve_safe_media_path(req.filename) or config.safe_resolve_under(
                account_store.get_account_media_dir(acc["id"]), os.path.basename(req.filename.split("?")[0])
            )
        if not img_path or not os.path.isfile(img_path):
            cand = get_account_state(acc["id"]).get("last_media")
            if cand and os.path.isfile(cand):
                img_path = cand
    res = ai_assistant.generate_caption_with_meta(
        prompt=req.prompt or "",
        username=acc.get("username") or "",
        niche=acc.get("niche") or "",
        constant_hashtags=acc.get("constant_hashtags") or "",
        image_path=img_path,
    )
    return {
        "caption": res["caption"],
        "vision_grounded": bool(res.get("vision_grounded")),
        "validation": res.get("validation") or {},
    }


@app.get("/api/pipeline/status")
def get_pipeline_status(account_id: Optional[str] = None):
    acc = account_store.get_account(account_id, include_secrets=False) if account_id else account_store.get_first_account_by_mode(None, include_secrets=False)
    eff_id = acc["id"] if acc else "__default__"
    state = get_account_state(eff_id)
    latest = state.get("last_media")
    m_type = state.get("media_type", "VIDEO")

    if (not latest or not os.path.isfile(latest)) and acc:
        latest, m_type = _latest_account_media(acc["id"])
        state["last_media"] = latest
        state["media_type"] = m_type

    has_media = bool(latest and os.path.isfile(latest))
    media_url = _make_media_url(latest, eff_id) if has_media else None
    source_pin = state.get("source_pin_url") or (get_media_source(latest) if latest else None)
    state["source_pin_url"] = source_pin

    return {
        "status": state["status"],
        "progress": state["progress"],
        "message": state["message"],
        "error_type": state.get("error_type"),
        "has_media": has_media,
        "has_video": has_media and m_type == "VIDEO",
        "media_type": m_type,
        "media_url": media_url,
        "video_url": media_url if m_type == "VIDEO" else None,
        "last_prompt": state.get("last_prompt", ""),
        "account_id": eff_id,
        "source_pin_url": source_pin,
    }


class PublishRequest(BaseModel):
    account_id: str
    caption: Optional[str] = ""
    media_path: Optional[str] = None
    media_type: Optional[str] = None
    pin_url: Optional[str] = None
    clip_id: Optional[str] = None
    filename: Optional[str] = None


def _resolve_publish_media(req: PublishRequest, state: Dict[str, Any], acc_id: str) -> Optional[str]:
    if req.filename:
        resolved = _resolve_safe_media_path(req.filename)
        if resolved:
            return resolved
        acc_media = config.safe_resolve_under(account_store.get_account_media_dir(acc_id), os.path.basename(req.filename.split("?")[0]))
        if acc_media and os.path.isfile(acc_media) and os.path.splitext(acc_media)[1].lower() in config.ALLOWED_MEDIA_EXTS:
            return acc_media
    if req.clip_id:
        clip_entry = supoclip_agent.get_clip_by_id(req.clip_id)
        if clip_entry and clip_entry.get("filename"):
            cand = config.safe_resolve_under(supoclip_agent.SUPOCLIP_CLIPS_DIR, os.path.basename(clip_entry["filename"]))
            if cand and os.path.isfile(cand):
                return cand
    if req.media_path:
        # Strictly validate any client-supplied media_path resides under DATA_DIR and is an allowed media type
        resolved_path = config.safe_resolve_under(config.get_data_dir(), req.media_path)
        if not resolved_path or not os.path.isfile(resolved_path) or os.path.splitext(resolved_path)[1].lower() not in config.ALLOWED_MEDIA_EXTS:
            raise HTTPException(status_code=400, detail="Invalid media_path: file must reside inside DATA_DIR with an allowed media extension.")
        return resolved_path
    cand_state = state.get("last_media")
    if cand_state and os.path.isfile(cand_state):
        return cand_state
    latest, _ = _latest_account_media(acc_id)
    return latest


@app.post("/api/pipeline/publish")
def publish_post(req: PublishRequest):
    acc = account_store.get_account(req.account_id, include_secrets=True)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found.")
    state = get_account_state(acc["id"])
    media_file = _resolve_publish_media(req, state, acc["id"])
    if not media_file or not os.path.isfile(media_file):
        raise HTTPException(status_code=400, detail="Media file not found.")

    m_type = (req.media_type or "").upper()
    if m_type not in ("IMAGE", "VIDEO"):
        m_type = "IMAGE" if os.path.splitext(media_file)[1].lower() in config.ALLOWED_IMAGE_EXTS else "VIDEO"

    sanitized_media_file = media_file
    temp_sanitized: Optional[str] = None
    if m_type == "VIDEO":
        temp_sanitized = os.path.join(supoclip_agent.SUPOCLIP_WORKSPACE_DIR, f"temp_publish_{int(time.time())}.mp4")
        try:
            v_info = supoclip_agent.probe_video_info(media_file)
            v_fps = float(v_info.get("fps") or 30.0)
        except Exception:
            v_fps = 30.0
        fps_args = ["-r", "30", "-vsync", "cfr"] if v_fps < 29.5 else ["-vsync", "cfr"]
        try:
            good_sec = supoclip_agent.find_first_non_blank_sec(media_file, 0.0, 4.0)
        except Exception:
            good_sec = 0.0
        seek_args = ["-ss", f"{good_sec:.2f}"] if good_sec > 0.02 else []
        norm_cmd = [
            "ffmpeg", "-y", *seek_args, "-i", media_file,
            "-map_metadata", "-1", "-map_chapters", "-1",
            *fps_args,
            "-c:v", "libx264", "-crf", "23", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-profile:v", "main", "-level", "4.1",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-movflags", "+faststart",
            temp_sanitized,
        ]
        try:
            subprocess.run(norm_cmd, check=True, capture_output=True)
            if os.path.isfile(temp_sanitized) and os.path.getsize(temp_sanitized) > 0:
                sanitized_media_file = temp_sanitized
        except Exception:
            sanitized_media_file = media_file

    try:
        uploaded_url = instagram_client.stage_media_public_url(sanitized_media_file, is_video=(m_type == "VIDEO"))
        cap_txt = (req.caption or "").strip()
        if acc.get("constant_hashtags"):
            cap_txt = watch_agent.apply_constant_hashtags_to_caption(cap_txt, acc["constant_hashtags"])

        pub_res = instagram_client.publish_media(
            account=acc,
            media_url=uploaded_url,
            media_type=m_type,
            caption=cap_txt,
            share_to_feed=True,
        )
        published_id = pub_res["published_id"]
        permalink = pub_res["permalink"]

        supoclip_updated = None
        if req.clip_id or "supoclip_" in os.path.basename(media_file):
            supoclip_updated = supoclip_agent.mark_clip_published(
                clip_id=req.clip_id,
                filename=os.path.basename(media_file),
                permalink=permalink,
            )

        source_pin = req.pin_url or state.get("source_pin_url") or get_media_source(media_file)
        if source_pin:
            influencer_pipeline.mark_pin_as_posted(source_pin, acc["id"])
            record_media_source(media_file, source_pin)
            state["source_pin_url"] = None

        return {
            "status": "published",
            "id": published_id,
            "account": acc.get("username") or acc["id"],
            "account_id": acc["id"],
            "media_type": m_type,
            "url": uploaded_url,
            "source_pin_url": source_pin,
            "permalink": permalink,
            "clip": supoclip_updated,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:250])
    finally:
        if temp_sanitized and os.path.isfile(temp_sanitized):
            try:
                os.remove(temp_sanitized)
            except Exception:
                pass


class EnqueueRequest(BaseModel):
    account_id: str
    caption: Optional[str] = ""
    filename: Optional[str] = None
    title: Optional[str] = "Studio Reel"


@app.post("/api/pipeline/enqueue")
def enqueue_pipeline_media(req: EnqueueRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    state = get_account_state(acc["id"])
    media_file = _resolve_safe_media_path(req.filename) if req.filename else state.get("last_media")
    if not media_file or not os.path.isfile(media_file):
        raise HTTPException(status_code=400, detail="No media file ready to enqueue.")
    if os.path.splitext(media_file)[1].lower() not in config.ALLOWED_VIDEO_EXTS:
        raise HTTPException(status_code=400, detail="Only video Reels can be queued into the auto-publish schedule. Convert image to Photo Reel first.")
    res = watch_agent.enqueue_manual_media(
        target_account_id=acc["id"],
        file_path=media_file,
        caption=(req.caption or "").strip(),
        title=(req.title or "Studio Reel").strip(),
    )
    return {"status": "ok", **res}


# ================= SupoClip Clipping Agent Endpoints =================

class SupoClipGenerateRequest(BaseModel):
    url: str
    account_id: Optional[str] = None
    count: int = 3
    clip_duration: int = 30
    layout: str = "blur_gaming"
    topic_focus: Optional[str] = ""
    add_hook_overlay: bool = True
    add_captions: bool = True
    replace_existing: bool = True


class SupoClipProbeRequest(BaseModel):
    url: str


class SupoClipSelectRequest(BaseModel):
    filename: str
    account_id: Optional[str] = None
    caption: Optional[str] = ""


@app.post("/api/supoclip/probe")
def probe_supoclip_source(req: SupoClipProbeRequest):
    try:
        meta = supoclip_agent.fetch_source_metadata(req.url)
        subject, keywords = supoclip_agent._infer_subject_and_keywords(
            meta.get("title", ""),
            "",
            tags=meta.get("tags"),
            uploader=meta.get("uploader", ""),
        )
        return {"status": "ok", "source": meta, "detected_subject": subject, "keywords": keywords}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)[:220])


@app.post("/api/supoclip/generate")
def generate_supoclips(req: SupoClipGenerateRequest):
    acc = account_store.get_account(req.account_id, include_secrets=False) if req.account_id else account_store.get_first_account_by_mode("clipping", include_secrets=False)
    target_acc_id = acc["id"] if acc else ""
    target_uname = acc.get("username", "") if acc else ""
    try:
        res = supoclip_agent.generate_clips_from_url(
            url=req.url,
            count=max(1, min(10, int(req.count))),
            clip_duration=max(10, min(90, int(req.clip_duration))),
            layout=req.layout or "blur_gaming",
            topic_focus=(req.topic_focus or "").strip(),
            add_hook_overlay=bool(req.add_hook_overlay),
            add_captions=bool(req.add_captions),
            replace_existing=bool(req.replace_existing),
            target_account_id=target_acc_id,
            target_username=target_uname,
        )
        clips = res.get("clips") or []
        if clips and target_acc_id:
            first_path = config.safe_resolve_under(supoclip_agent.SUPOCLIP_CLIPS_DIR, os.path.basename(clips[0]["filename"]))
            if first_path and os.path.isfile(first_path):
                st = get_account_state(target_acc_id)
                st["last_media"] = first_path
                st["media_type"] = "VIDEO"
                st["media_url"] = _make_media_url(first_path, target_acc_id)
                st["status"] = "idle"
        return res
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)[:240])


@app.get("/api/supoclip/clips")
def list_supoclips(limit: int = 40, account_id: Optional[str] = None):
    return {"status": "ok", "clips": supoclip_agent.get_recent_clips(limit=limit, account_id=account_id)}


@app.delete("/api/supoclip/clips")
def clear_supoclips():
    return {"status": "cleared", "removed": supoclip_agent.clear_all_clips()}


@app.delete("/api/supoclip/clips/{clip_id}")
def delete_single_supoclip(clip_id: str):
    if not supoclip_agent.delete_clip(clip_id):
        raise HTTPException(status_code=404, detail="Clip not found")
    return {"status": "deleted", "clip_id": clip_id}


@app.post("/api/supoclip/select-clip")
def select_supoclip(req: SupoClipSelectRequest):
    clean = os.path.basename((req.filename or "").split("?")[0])
    target_path = config.safe_resolve_under(supoclip_agent.SUPOCLIP_CLIPS_DIR, clean)
    if not target_path or not os.path.isfile(target_path):
        raise HTTPException(status_code=404, detail="Clip file not found")

    acc = account_store.get_account(req.account_id, include_secrets=False) if req.account_id else account_store.get_first_account_by_mode("clipping", include_secrets=False)
    if acc:
        st = get_account_state(acc["id"])
        st["last_media"] = target_path
        st["media_type"] = "VIDEO"
        st["media_url"] = _make_media_url(target_path, acc["id"])
        st["status"] = "idle"
    return {"status": "ok", "filename": clean, "media_url": f"/media/{clean}?v={int(time.time())}"}


# ================= 24/7 Live & Channel Watchlist Endpoints =================

class WatchlistAddRequest(BaseModel):
    platform: str = "twitch"
    handle_or_url: str
    target_account_id: Optional[str] = ""
    watch_live: bool = True
    watch_videos: bool = True
    auto_publish: bool = True
    clips_per_trigger: int = 5
    batch_size: Optional[int] = None
    clip_duration: int = 30
    layout: str = "blur_gaming"
    topic_focus: Optional[str] = ""
    constant_hashtags: Optional[str] = ""
    cooldown_minutes: int = 0


class WatchlistUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    target_account_id: Optional[str] = None
    watch_live: Optional[bool] = None
    watch_videos: Optional[bool] = None
    auto_publish: Optional[bool] = None
    clips_per_trigger: Optional[int] = None
    batch_size: Optional[int] = None
    clip_duration: Optional[int] = None
    cooldown_minutes: Optional[int] = None
    constant_hashtags: Optional[str] = None


class WatchModeRequest(BaseModel):
    execution_mode: str = "local"
    poll_interval_sec: int = 45
    live_watch_seconds: int = 360
    constant_hashtags: Optional[str] = None


class WatchScanRequest(BaseModel):
    force_clip_latest: bool = False
    background: bool = False


class WatchPublishPauseRequest(BaseModel):
    paused: bool


class WatchPublishIntervalRequest(BaseModel):
    interval_sec: int


class YouTubeCookiesRequest(BaseModel):
    cookies_text: str


@app.get("/api/supoclip/watchlist")
def get_supoclip_watchlist(probe: bool = False, account_id: Optional[str] = None):
    cfg = watch_agent.load_watchlist_config()
    st = watch_agent.probe_all_channels_live() if probe else watch_agent.load_watchlist_state()
    all_watched = cfg.get("accounts") or []
    for acc in all_watched:
        watch_agent._ensure_channel_state(st, acc)

    filtered_watched = (
        [a for a in all_watched if not a.get("target_account_id") or a.get("target_account_id") == account_id]
        if account_id
        else all_watched
    )
    q_items = st.get("publish_queue") or []
    if account_id:
        q_items = [q for q in q_items if not q.get("target_account_id") or q.get("target_account_id") == account_id]
    recent_ev = st.get("recent_events") or []
    if account_id:
        recent_ev = [e for e in recent_ev if not e.get("target_account_id") or e.get("target_account_id") == account_id]

    return {
        "status": "ok",
        "execution_mode": "local",
        "poll_interval_sec": cfg.get("poll_interval_sec", 45),
        "live_watch_seconds": cfg.get("live_watch_seconds", 360),
        "constant_hashtags": cfg.get("constant_hashtags", ""),
        "has_youtube_cookies": bool(supoclip_agent._cookie_file_path()),
        "accounts": filtered_watched,
        "channels_state": st.get("channels") or {},
        "recent_events": recent_ev,
        "publish_queue": q_items,
        "last_ig_published_at": watch_agent._get_last_ig_published_at(st, account_id),
        "publish_interval_sec": watch_agent.get_publish_interval_seconds(cfg),
        "publish_paused": bool(cfg.get("publish_paused", False)),
        "last_poll_at": st.get("last_poll_at"),
        "telemetry": config.get_system_telemetry(),
    }


@app.post("/api/supoclip/watchlist/refresh-live")
def refresh_supoclip_watchlist_live(account_id: Optional[str] = None):
    cfg = watch_agent.load_watchlist_config()
    st = watch_agent.probe_all_channels_live()
    q_items = st.get("publish_queue") or []
    recent_ev = st.get("recent_events") or []
    if account_id:
        q_items = [q for q in q_items if not q.get("target_account_id") or q.get("target_account_id") == account_id]
        recent_ev = [e for e in recent_ev if not e.get("target_account_id") or e.get("target_account_id") == account_id]
    return {
        "status": "ok",
        "channels_state": st.get("channels") or {},
        "recent_events": recent_ev,
        "publish_queue": q_items,
        "last_ig_published_at": watch_agent._get_last_ig_published_at(st, account_id),
        "publish_interval_sec": watch_agent.get_publish_interval_seconds(cfg),
        "publish_paused": bool(cfg.get("publish_paused", False)),
        "last_poll_at": st.get("last_poll_at"),
        "telemetry": config.get_system_telemetry(),
    }


@app.post("/api/supoclip/watchlist")
def add_supoclip_watchlist_account(req: WatchlistAddRequest):
    try:
        item = watch_agent.add_watch_account(
            platform=req.platform,
            handle_or_url=req.handle_or_url,
            watch_live=req.watch_live,
            watch_videos=req.watch_videos,
            auto_publish=req.auto_publish,
            clips_per_trigger=req.clips_per_trigger,
            batch_size=req.batch_size,
            clip_duration=req.clip_duration,
            layout=req.layout,
            topic_focus=req.topic_focus or "",
            cooldown_minutes=req.cooldown_minutes,
            constant_hashtags=req.constant_hashtags or "",
            target_account_id=req.target_account_id or "",
        )
        return {"status": "ok", "account": item}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)[:220])


@app.patch("/api/supoclip/watchlist/{item_id}")
def update_supoclip_watchlist_account(item_id: str, req: WatchlistUpdateRequest):
    cfg = watch_agent.load_watchlist_config()
    updated = None
    for acc in cfg.get("accounts") or []:
        if acc.get("id") == item_id:
            for field in (
                "enabled", "target_account_id", "watch_live", "watch_videos",
                "auto_publish", "clips_per_trigger", "batch_size", "clip_duration", "cooldown_minutes",
            ):
                val = getattr(req, field)
                if val is not None:
                    acc[field] = val
            if req.constant_hashtags is not None:
                acc["constant_hashtags"] = watch_agent._format_constant_hashtags(req.constant_hashtags)
            if req.batch_size is not None:
                acc["clips_per_trigger"] = acc["batch_size"]
            elif req.clips_per_trigger is not None:
                acc["batch_size"] = acc["clips_per_trigger"]
            updated = acc
            break
    if not updated:
        raise HTTPException(status_code=404, detail="Watched account not found")
    watch_agent.save_watchlist_config(cfg)
    return {"status": "ok", "account": updated}


@app.delete("/api/supoclip/watchlist/{item_id}")
def delete_supoclip_watchlist_account(item_id: str):
    cfg = watch_agent.load_watchlist_config()
    before_len = len(cfg.get("accounts") or [])
    cfg["accounts"] = [a for a in (cfg.get("accounts") or []) if a.get("id") != item_id]
    if len(cfg["accounts"]) == before_len:
        raise HTTPException(status_code=404, detail="Watched account not found")
    watch_agent.save_watchlist_config(cfg)
    st = watch_agent.load_watchlist_state()
    st.get("channels", {}).pop(item_id, None)
    watch_agent.save_watchlist_state(st)
    return {"status": "deleted", "id": item_id}


@app.post("/api/supoclip/watchlist/mode")
def set_supoclip_watch_mode(req: WatchModeRequest):
    cfg = watch_agent.load_watchlist_config()
    cfg["execution_mode"] = "local"
    cfg["poll_interval_sec"] = max(20, min(300, int(req.poll_interval_sec)))
    cfg["live_watch_seconds"] = max(45, min(360, int(req.live_watch_seconds)))
    if req.constant_hashtags is not None:
        cfg["constant_hashtags"] = watch_agent._format_constant_hashtags(req.constant_hashtags)
    watch_agent.save_watchlist_config(cfg)
    return {
        "status": "ok",
        "execution_mode": "local",
        "live_watch_seconds": cfg["live_watch_seconds"],
        "constant_hashtags": cfg.get("constant_hashtags", ""),
    }


@app.post("/api/supoclip/watchlist/publish-pause")
def set_supoclip_watchlist_publish_pause(req: WatchPublishPauseRequest):
    res = watch_agent.set_publish_paused(bool(req.paused))
    if not req.paused:
        threading.Thread(target=watch_agent.process_publish_queue, daemon=True).start()
    return res


@app.post("/api/supoclip/watchlist/publish-interval")
def set_supoclip_watchlist_publish_interval(req: WatchPublishIntervalRequest):
    try:
        res = watch_agent.set_publish_interval_seconds(int(req.interval_sec))
        if not watch_agent.is_publish_paused():
            threading.Thread(target=watch_agent.process_publish_queue, daemon=True).start()
        return res
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))


@app.post("/api/supoclip/watchlist/queue/{queue_id}/publish-now")
def publish_queued_watchlist_clip(queue_id: str):
    if watch_agent.is_publish_paused():
        raise HTTPException(status_code=409, detail="Publishing is paused. Click Resume Publishing first.")
    try:
        return watch_agent.process_publish_queue(force_queue_id=queue_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)[:220])


@app.delete("/api/supoclip/watchlist/queue/{queue_id}")
def delete_queued_watchlist_clip(queue_id: str):
    if watch_agent.remove_from_publish_queue(queue_id):
        return {"status": "deleted", "removed": True, "queue_id": queue_id}
    raise HTTPException(status_code=404, detail="Queued clip not found")


@app.post("/api/supoclip/watchlist/{item_id}/scan")
def scan_supoclip_watchlist_item(item_id: str, req: WatchScanRequest):
    if req.background:
        threading.Thread(
            target=watch_agent.run_watchlist_cycle,
            kwargs={"target_item_id": item_id, "force_clip_latest": bool(req.force_clip_latest)},
            daemon=True,
        ).start()
        return {"status": "started", "item_id": item_id}
    return watch_agent.run_watchlist_cycle(target_item_id=item_id, force_clip_latest=bool(req.force_clip_latest))


@app.post("/api/supoclip/watchlist/youtube-cookies")
def save_youtube_cookies(req: YouTubeCookiesRequest):
    txt = (req.cookies_text or "").strip()
    if len(txt) < 20 or "# Netscape HTTP Cookie File" not in txt:
        raise HTTPException(status_code=400, detail="Paste valid Netscape-format youtube_cookies.txt content.")
    ck_path = os.path.join(config.get_data_dir(), "youtube_cookies.txt")
    with open(ck_path, "w", encoding="utf-8") as f:
        f.write(txt + "\n")
    return {"status": "saved"}


# ================= Whop Content Rewards Autopilot & Bounty Hunter Endpoints =================

class WhopImportCookiesRequest(BaseModel):
    cookies_text: str


class WhopConfigUpdateRequest(BaseModel):
    autopilot_enabled: Optional[bool] = None
    target_account_id: Optional[str] = None
    account_followers: Optional[int] = None
    min_cpm_usd: Optional[float] = None
    max_budget_spent_pct: Optional[float] = None
    allow_pool_campaigns: Optional[bool] = None
    allow_application_campaigns: Optional[bool] = None
    live_watch_seconds: Optional[int] = None
    clip_batch_size: Optional[int] = None
    clip_duration: Optional[int] = None
    layout: Optional[str] = None
    extra_hashtags: Optional[str] = None


class WhopClipNowRequest(BaseModel):
    campaign_id: Optional[str] = None


class WhopManualSubmitRequest(BaseModel):
    campaign_id: str
    post_url: str
    campaign_title: Optional[str] = ""
    payout_rate: Optional[float] = 0.0


@app.get("/api/whop/auth/status")
def whop_auth_status(verify: bool = False):
    whop_client.whop_client._load_session()
    if verify:
        return whop_client.whop_client.verify_session(auto_refresh=True)
    return whop_client.whop_client.get_cookie_expiry_info()


@app.post("/api/whop/auth/import-cookies")
def whop_auth_import_cookies(req: WhopImportCookiesRequest):
    res = whop_client.whop_client.import_cookies_text(req.cookies_text)
    if not res.get("connected"):
        raise HTTPException(status_code=400, detail=res.get("error") or "Could not verify imported Whop cookies.")
    return res


@app.post("/api/whop/auth/refresh")
def whop_auth_refresh():
    return whop_client.whop_client.verify_session(auto_refresh=True)


@app.post("/api/whop/auth/disconnect")
def whop_auth_disconnect():
    return whop_client.whop_client.disconnect()


@app.get("/api/whop/status")
def whop_status(verify_session: bool = False):
    snap = whop_campaign_agent.get_status_snapshot(include_session_verify=verify_session)
    snap["used_videos_count"] = len(whop_used_tracker.whop_used_tracker.get_used_videos())
    return snap


@app.post("/api/whop/campaigns/refresh")
def whop_refresh_campaigns(background_tasks: BackgroundTasks, background: bool = False):
    if background:
        background_tasks.add_task(whop_campaign_agent.refresh_and_audit_campaigns, True, True)
        return {"status": "started"}
    return whop_campaign_agent.refresh_and_audit_campaigns(fetch_briefs=True, use_gemini=True)


@app.get("/api/whop/campaigns/{campaign_id}")
def whop_campaign_detail(campaign_id: str):
    st = whop_campaign_agent.load_state()
    camp = next((c for c in (st.get("campaigns") or []) if c.get("id") == campaign_id), None)
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return {"status": "ok", "campaign": camp}


@app.post("/api/whop/campaigns/{campaign_id}/activate")
def whop_activate_campaign(campaign_id: str):
    res = whop_campaign_agent.activate_campaign(campaign_id, pin=True)
    if res.get("status") != "ok":
        raise HTTPException(status_code=400, detail=res.get("error") or "Could not activate campaign")
    return res


@app.post("/api/whop/campaigns/next")
def whop_next_campaign():
    return whop_campaign_agent.switch_to_next_campaign()


@app.post("/api/whop/campaigns/{campaign_id}/blacklist")
def whop_blacklist_campaign(campaign_id: str):
    return whop_campaign_agent.toggle_blacklist(campaign_id)


@app.post("/api/whop/campaigns/clip-now")
def whop_clip_now(req: WhopClipNowRequest, background_tasks: BackgroundTasks):
    background_tasks.add_task(
        whop_campaign_agent.run_whop_autopilot_cycle,
        force_now=True,
        target_campaign_id=req.campaign_id,
    )
    return {"status": "started", "campaign_id": req.campaign_id}


@app.post("/api/whop/config")
def whop_update_config(req: WhopConfigUpdateRequest):
    cfg = whop_campaign_agent.load_config()
    patch = req.model_dump(exclude_none=True)
    cfg.update(patch)
    saved = whop_campaign_agent.save_config(cfg)
    return {"status": "ok", "config": saved}


@app.get("/api/whop/submissions")
def whop_list_submissions():
    subs = whop_client.whop_client.get_submissions()
    st = whop_campaign_agent.load_state()
    return {
        "status": "ok",
        "submissions": subs[:50],
        "pending_retries": st.get("pending_submission_retries") or [],
    }


@app.post("/api/whop/submissions/submit")
def whop_manual_submit(req: WhopManualSubmitRequest):
    res = whop_client.whop_client.submit_clip(
        campaign_id=req.campaign_id,
        post_url=req.post_url,
        campaign_title=req.campaign_title or "",
        payout_rate=float(req.payout_rate or 0.0),
    )
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error") or "Whop clip submission failed")
    return res


@app.get("/", response_class=HTMLResponse)
def index():
    html_path = os.path.join(BASE_DIR, "index.html")
    if os.path.isfile(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>InstaFlow Studio starting... Please ensure index.html exists.</h1>"


if __name__ == "__main__":
    if sys.platform == "win32":
        import asyncio
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
