"""
Unified Instagram Graph API & Composio client + ephemeral public media stager.
Supports direct Meta Graph API (Instagram Login or Facebook Login) as well as Composio REST v3.1.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from typing import Any, Dict, List, Optional

import requests

COMPOSIO_V31_TOOLS = "https://backend.composio.dev/api/v3.1/tools/execute"
COMPOSIO_V3_ACCOUNTS = "https://backend.composio.dev/api/v3/connected_accounts"

_TOKEN_LOCK = threading.Lock()
_PUBLIC_MEDIA_TOKENS: Dict[str, Dict[str, Any]] = {}


def _composio_credentials(account: Optional[Dict[str, Any]] = None) -> tuple[str, str]:
    api_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    user_id = (
        str((account or {}).get("composio_user_id") or "").strip()
        or os.environ.get("COMPOSIO_USER_ID", "").strip()
    )
    return api_key, user_id


def composio_execute_tool(
    tool_name: str,
    payload: Dict[str, Any],
    api_key: Optional[str] = None,
    timeout: int = 90,
    retries: int = 3,
) -> Dict[str, Any]:
    key = (api_key or os.environ.get("COMPOSIO_API_KEY", "")).strip()
    if not key:
        raise RuntimeError("COMPOSIO_API_KEY is not configured.")
    url = f"{COMPOSIO_V31_TOOLS}/{tool_name}"
    headers = {"x-api-key": key, "Content-Type": "application/json"}
    last_err: Optional[str] = None
    cur_timeout = timeout

    for attempt in range(1, retries + 1):
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=cur_timeout)
            if r.status_code in (502, 503, 504):
                last_err = f"HTTP {r.status_code}"
                time.sleep(2 * attempt)
                cur_timeout += 20
                continue
            try:
                return r.json()
            except ValueError:
                last_err = f"Non-JSON response (HTTP {r.status_code}): {r.text[:160]}"
                if attempt < retries:
                    time.sleep(2 * attempt)
                    continue
                return {"successful": False, "error": last_err}
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_err = str(exc)
            if attempt < retries:
                time.sleep(2 * attempt)
                cur_timeout += 20
                continue
    raise RuntimeError(f"Composio tool {tool_name} failed after {retries} attempts: {last_err}")


def list_composio_instagram_accounts(
    api_key: Optional[str] = None,
    user_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Queries Composio v3 connected accounts for Instagram connections."""
    key = (api_key or os.environ.get("COMPOSIO_API_KEY", "")).strip()
    uid = (user_id or os.environ.get("COMPOSIO_USER_ID", "")).strip()
    if not key:
        raise ValueError("COMPOSIO_API_KEY is required to discover Composio accounts.")

    params: Dict[str, Any] = {"limit": 50}
    if uid:
        params["user_ids"] = uid

    r = requests.get(
        COMPOSIO_V3_ACCOUNTS,
        headers={"x-api-key": key, "Accept": "application/json"},
        params=params,
        timeout=15,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Composio discovery returned HTTP {r.status_code}: {r.text[:180]}")

    payload = r.json()
    items = payload.get("items") or payload.get("data") or (payload if isinstance(payload, list) else [])
    results: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        toolkit_obj = item.get("toolkit")
        toolkit_slug = ""
        if isinstance(toolkit_obj, dict):
            toolkit_slug = str(toolkit_obj.get("slug") or toolkit_obj.get("name") or "").lower()
        elif isinstance(toolkit_obj, str):
            toolkit_slug = toolkit_obj.lower()
        else:
            toolkit_slug = str(item.get("appName") or item.get("appUniqueId") or "").lower()
        if toolkit_slug and "instagram" not in toolkit_slug:
            continue
        cid = str(item.get("id") or item.get("nanoid") or "").strip()
        if not cid:
            continue
        results.append(
            {
                "connected_account_id": cid,
                "status": str(item.get("status") or "UNKNOWN"),
                "toolkit": toolkit_slug or "instagram",
                "user_id": str(item.get("user_id") or item.get("entityId") or uid),
            }
        )
    return results


def _graph_headers(account: Dict[str, Any]) -> Dict[str, str]:
    token = str(account.get("access_token") or "").strip()
    if not token:
        raise RuntimeError("Instagram Graph API access_token is missing for this account.")
    return {"Authorization": f"Bearer {token}"}


def _graph_base(account: Dict[str, Any]) -> str:
    return str(account.get("graph_api_base") or "https://graph.instagram.com/v21.0").strip().rstrip("/")


def _graph_request(
    method: str,
    url: str,
    account: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    data: Optional[Dict[str, Any]] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    headers = _graph_headers(account)
    r = requests.request(method, url, headers=headers, params=params, data=data, timeout=timeout)
    try:
        body = r.json()
    except ValueError:
        raise RuntimeError(f"Instagram Graph API non-JSON response (HTTP {r.status_code}): {r.text[:180]}")
    if r.status_code >= 400 or "error" in body:
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise RuntimeError(f"Instagram Graph API error ({r.status_code}): {msg}")
    return body


def get_user_info(account: Dict[str, Any], timeout: int = 12) -> Dict[str, Any]:
    provider = account.get("provider", "graph_api")
    if provider == "composio":
        api_key, user_id = _composio_credentials(account)
        cid = str(account.get("connected_account_id") or "").strip()
        if not api_key or not user_id or not cid:
            raise RuntimeError("Missing COMPOSIO_API_KEY, COMPOSIO_USER_ID, or connected_account_id.")
        res = composio_execute_tool(
            "INSTAGRAM_GET_USER_INFO",
            {"connected_account_id": cid, "user_id": user_id, "arguments": {}},
            api_key=api_key,
            timeout=timeout,
            retries=2,
        )
        if not res.get("successful") and res.get("error"):
            raise RuntimeError(str(res["error"]))
        return dict(res.get("data") or {})

    base = _graph_base(account)
    target_id = str(account.get("ig_user_id") or "").strip() or "me"
    fields_full = "id,user_id,username,name,biography,profile_picture_url,followers_count,follows_count,media_count"
    fields_fb = "id,username,name,biography,profile_picture_url,followers_count,follows_count,media_count"
    try:
        data = _graph_request("GET", f"{base}/{target_id}", account, params={"fields": fields_full}, timeout=timeout)
    except RuntimeError:
        data = _graph_request("GET", f"{base}/{target_id}", account, params={"fields": fields_fb}, timeout=timeout)
    if data.get("user_id") and not account.get("ig_user_id"):
        data["id"] = str(data["user_id"])
    return data


def get_user_media(account: Dict[str, Any], limit: int = 15, timeout: int = 15) -> List[Dict[str, Any]]:
    provider = account.get("provider", "graph_api")
    ig_user_id = str(account.get("ig_user_id") or "").strip()

    if provider == "composio":
        api_key, user_id = _composio_credentials(account)
        cid = str(account.get("connected_account_id") or "").strip()
        if not api_key or not user_id or not cid or not ig_user_id:
            return []
        r = requests.post(
            f"{COMPOSIO_V31_TOOLS}/INSTAGRAM_GET_IG_USER_MEDIA",
            headers={"x-api-key": api_key, "Content-Type": "application/json"},
            json={
                "connected_account_id": cid,
                "user_id": user_id,
                "arguments": {"ig_user_id": ig_user_id, "limit": limit},
            },
            timeout=timeout,
        ).json()
        return list((r.get("data") or {}).get("data") or [])

    base = _graph_base(account)
    node = ig_user_id or "me"
    body = _graph_request(
        "GET",
        f"{base}/{node}/media",
        account,
        params={
            "fields": "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,like_count,comments_count",
            "limit": limit,
        },
        timeout=timeout,
    )
    return list(body.get("data") or [])


def get_media_insights(account: Dict[str, Any], media_id: str, timeout: int = 6) -> Dict[str, int]:
    metrics = {"views": 0, "reach": 0, "likes": 0, "comments": 0, "shares": 0}
    if not media_id:
        return metrics
    provider = account.get("provider", "graph_api")
    try:
        if provider == "composio":
            api_key, user_id = _composio_credentials(account)
            cid = str(account.get("connected_account_id") or "").strip()
            if not api_key or not user_id or not cid:
                return metrics
            r = requests.post(
                f"{COMPOSIO_V31_TOOLS}/INSTAGRAM_GET_IG_MEDIA_INSIGHTS",
                headers={"x-api-key": api_key, "Content-Type": "application/json"},
                json={
                    "connected_account_id": cid,
                    "user_id": user_id,
                    "arguments": {"ig_media_id": str(media_id), "metric": "views,reach,likes,comments,shares"},
                },
                timeout=timeout,
            ).json()
            idata = (r.get("data") or {}).get("data") or []
        else:
            base = _graph_base(account)
            body = _graph_request(
                "GET",
                f"{base}/{media_id}/insights",
                account,
                params={"metric": "views,reach,likes,comments,shares"},
                timeout=timeout,
            )
            idata = body.get("data") or []

        for item in idata:
            name = item.get("name")
            vals = item.get("values") or []
            if vals and name in metrics:
                metrics[name] = int(vals[0].get("value") or 0)
    except Exception:
        pass
    return metrics


def get_media_comments(account: Dict[str, Any], media_id: str, timeout: int = 8) -> List[Dict[str, Any]]:
    if not media_id:
        return []
    provider = account.get("provider", "graph_api")
    if provider == "composio":
        api_key, user_id = _composio_credentials(account)
        cid = str(account.get("connected_account_id") or "").strip()
        if not api_key or not user_id or not cid:
            return []
        r = requests.post(
            f"{COMPOSIO_V31_TOOLS}/INSTAGRAM_GET_IG_MEDIA_COMMENTS",
            headers={"x-api-key": api_key, "Content-Type": "application/json"},
            json={
                "connected_account_id": cid,
                "user_id": user_id,
                "arguments": {"ig_media_id": str(media_id)},
            },
            timeout=timeout,
        ).json()
        return list((r.get("data") or {}).get("data") or [])

    base = _graph_base(account)
    body = _graph_request(
        "GET",
        f"{base}/{media_id}/comments",
        account,
        params={"fields": "id,text,username,timestamp"},
        timeout=timeout,
    )
    return list(body.get("data") or [])


def get_post_permalink(account: Dict[str, Any], media_id: str) -> Optional[str]:
    if not media_id:
        return None
    if account.get("provider", "graph_api") == "graph_api":
        try:
            base = _graph_base(account)
            body = _graph_request("GET", f"{base}/{media_id}", account, params={"fields": "permalink"}, timeout=10)
            if body.get("permalink"):
                return str(body["permalink"])
        except Exception:
            pass
    for attempt in range(3):
        try:
            posts = get_user_media(account, limit=10, timeout=12)
            for item in posts:
                if str(item.get("id")) == str(media_id) and item.get("permalink"):
                    return str(item["permalink"])
        except Exception:
            pass
        if attempt < 2:
            time.sleep(2)
    return None


def publish_media(
    account: Dict[str, Any],
    media_url: str,
    media_type: str = "VIDEO",
    caption: str = "",
    share_to_feed: bool = True,
) -> Dict[str, str]:
    """
    Publishes an image post or Reel (VIDEO) to the configured Instagram account
    via either Direct Meta Graph API or Composio REST API.
    """
    m_type = "IMAGE" if str(media_type).upper() == "IMAGE" else "VIDEO"
    ig_user_id = str(account.get("ig_user_id") or "").strip()
    username = str(account.get("username") or "").strip().lstrip("@")
    provider = account.get("provider", "graph_api")

    if provider == "graph_api":
        base = _graph_base(account)
        if not ig_user_id:
            info = get_user_info(account)
            ig_user_id = str(info.get("user_id") or info.get("id") or "").strip()
            if not ig_user_id:
                raise RuntimeError("Could not determine ig_user_id from Graph API.")

        form: Dict[str, Any] = {}
        if m_type == "IMAGE":
            form["image_url"] = media_url
        else:
            form["video_url"] = media_url
            form["media_type"] = "REELS"
            form["share_to_feed"] = "true" if share_to_feed else "false"
        if caption and caption.strip():
            form["caption"] = caption.strip()

        container = _graph_request("POST", f"{base}/{ig_user_id}/media", account, data=form, timeout=60)
        creation_id = str(container.get("id") or "").strip()
        if not creation_id:
            raise RuntimeError(f"Graph API did not return container ID: {container}")

        max_polls = 24 if m_type == "VIDEO" else 8
        for _ in range(max_polls):
            time.sleep(5 if m_type == "VIDEO" else 2)
            st = _graph_request(
                "GET",
                f"{base}/{creation_id}",
                account,
                params={"fields": "status_code,status"},
                timeout=15,
            )
            code = str(st.get("status_code") or "").upper()
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Instagram container processing failed: {st}")

        pub = _graph_request(
            "POST",
            f"{base}/{ig_user_id}/media_publish",
            account,
            data={"creation_id": creation_id},
            timeout=45,
        )
        published_id = str(pub.get("id") or "").strip()
        if not published_id:
            raise RuntimeError(f"Graph API publish failed: {pub}")
    else:
        api_key, user_id = _composio_credentials(account)
        cid = str(account.get("connected_account_id") or "").strip()
        if not api_key or not user_id or not cid:
            raise RuntimeError("Missing COMPOSIO_API_KEY, COMPOSIO_USER_ID, or connected_account_id.")
        if not ig_user_id:
            info = get_user_info(account)
            ig_user_id = str(info.get("id") or "").strip()
        if not ig_user_id:
            raise RuntimeError("Missing ig_user_id for Composio Instagram account.")

        args: Dict[str, Any] = {"ig_user_id": ig_user_id}
        if m_type == "IMAGE":
            args["image_url"] = media_url
        else:
            args["video_url"] = media_url
            args["media_type"] = "REELS"
            args["share_to_feed"] = bool(share_to_feed)
        if caption and caption.strip():
            args["caption"] = caption.strip()

        cdata = composio_execute_tool(
            "INSTAGRAM_POST_IG_USER_MEDIA",
            {"connected_account_id": cid, "user_id": user_id, "arguments": args},
            api_key=api_key,
            timeout=90,
            retries=3,
        )
        if not cdata.get("successful") or not (cdata.get("data") or {}).get("id"):
            raise RuntimeError(f"Container creation failed: {cdata.get('error') or cdata}")
        creation_id = str(cdata["data"]["id"])
        time.sleep(12 if m_type == "VIDEO" else 4)

        published_id = ""
        last_err: Optional[str] = None
        for _ in range(8):
            try:
                pdata = composio_execute_tool(
                    "INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH",
                    {
                        "connected_account_id": cid,
                        "user_id": user_id,
                        "arguments": {"ig_user_id": ig_user_id, "creation_id": creation_id},
                    },
                    api_key=api_key,
                    timeout=45,
                    retries=2,
                )
                if pdata.get("successful") and (pdata.get("data") or {}).get("id"):
                    published_id = str(pdata["data"]["id"])
                    break
                last_err = str(pdata.get("error") or pdata)
            except Exception as pe:
                last_err = str(pe)
            time.sleep(7)
        if not published_id:
            raise RuntimeError(f"Instagram publishing failed or timed out: {last_err}")

    time.sleep(2)
    permalink = get_post_permalink(account, published_id)
    if not permalink:
        permalink = f"https://www.instagram.com/{username}/" if username else "https://www.instagram.com/"
    return {"published_id": published_id, "permalink": permalink}


def stage_media_public_url(file_path: str, is_video: bool = True) -> str:
    """
    Produces a public HTTPS URL for Instagram Graph API ingestion.
    1. If PUBLIC_BASE_URL is configured, serves directly from this instance via short-lived token.
    2. Otherwise uploads to ephemeral anonymous CDN hosts (uguu.se -> litterbox 1h -> x0.at).
    """
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"Media file not found: {file_path}")

    public_base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if public_base.startswith("http://") or public_base.startswith("https://"):
        token = secrets.token_urlsafe(24)
        now = time.time()
        with _TOKEN_LOCK:
            expired = [k for k, v in _PUBLIC_MEDIA_TOKENS.items() if v["expires_at"] < now]
            for k in expired:
                _PUBLIC_MEDIA_TOKENS.pop(k, None)
            _PUBLIC_MEDIA_TOKENS[token] = {
                "path": os.path.abspath(file_path),
                "expires_at": now + 900.0,
                "is_video": bool(is_video),
            }
        return f"{public_base}/public-media/{token}"

    mime = "video/mp4" if is_video else "image/jpeg"
    fname = os.path.basename(file_path)
    last_err: Optional[str] = None

    try:
        with open(file_path, "rb") as f:
            res = requests.post("https://uguu.se/upload", files={"files[]": (fname, f, mime)}, timeout=60)
        if res.status_code == 200:
            u = str(((res.json().get("files") or [{}])[0]).get("url") or "").strip()
            if u.startswith("http"):
                return u
        last_err = res.text.strip()[:160]
    except Exception as exc:
        last_err = str(exc)

    try:
        with open(file_path, "rb") as f:
            res = requests.post(
                "https://litterbox.catbox.moe/resources/internals/api.php",
                data={"reqtype": "fileupload", "time": "1h"},
                files={"fileToUpload": (fname, f, mime)},
                timeout=60,
            )
        u = res.text.strip()
        if u.startswith("http"):
            return u
        last_err = u[:160]
    except Exception as exc:
        last_err = str(exc)

    try:
        with open(file_path, "rb") as f:
            res = requests.post(
                "https://x0.at",
                headers={"User-Agent": "curl/8.4.0"},
                files={"file": (fname, f, mime)},
                timeout=60,
            )
        u = res.text.strip()
        if res.status_code == 200 and u.startswith("http"):
            return u
        last_err = u[:160]
    except Exception as exc:
        last_err = str(exc)

    raise RuntimeError(f"Public media staging failed across all hosts: {last_err}")


def resolve_public_media_token(token: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    with _TOKEN_LOCK:
        entry = _PUBLIC_MEDIA_TOKENS.get(token)
        if not entry or entry["expires_at"] < now:
            _PUBLIC_MEDIA_TOKENS.pop(token, None)
            return None
        if not os.path.isfile(entry["path"]):
            return None
        return dict(entry)
