"""
Whop Content Rewards - Pure-HTTP Client, Session Auto-Refresh, Cookie Importer
& Local Interactive Browser Login (lazy Playwright import only when connecting locally).
Targets live Content Rewards REST endpoints on https://contentrewards.com/api/*.
Python 3.10+ compatible. Never logs raw auth tokens or cookie values.
"""

import base64
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import requests

import account_store
import config
import whop_used_tracker

logger = logging.getLogger("whop_client")

BASE_DIR = config.BASE_DIR
def _whop_dir() -> str:
    d = os.path.join(config.get_data_dir(), "whop")
    os.makedirs(d, exist_ok=True)
    return d
SESSION_FILE = os.path.join(_whop_dir(), "whop_creator_session.json")
SUBMISSIONS_FILE = os.path.join(_whop_dir(), "whop_submissions.json")
def _resolve_active_clipping_handle(explicit_handle: str = "") -> str:
    h = str(explicit_handle or "").strip().lstrip("@").lower()
    if h:
        return h
    acc = account_store.get_first_account_by_mode("clipping", include_secrets=False)
    if acc and acc.get("username"):
        return str(acc["username"]).strip().lstrip("@").lower()
    return ""
def _resolve_active_clipping_account_id(explicit_id: str = "") -> str:
    if explicit_id:
        return str(explicit_id).strip()
    acc = account_store.get_first_account_by_mode("clipping", include_secrets=False)
    return str((acc or {}).get("id") or "").strip()

CR_ORIGIN = "https://contentrewards.com"
CR_DISCOVER_URL = "https://contentrewards.com/c/discover"
CR_API_BASE = "https://contentrewards.com/api"
WHOP_APP_EMBED_URL = "https://whop.com/contentrewards/exp_KZckYGtrnbujDg/app/"
WHOP_APP_DISCOVER_URL = "https://b4e0vdqv6zgqeqj4pfgm.apps.whop.com/c/exp_KZckYGtrnbujDg/discover"

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SESSION_LOCK = threading.RLock()
_REFRESH_LOCK = threading.Lock()
_ACTION_CACHE_LOCK = threading.Lock()
_ACTION_HASH_CACHE: Dict[str, Tuple[float, Optional[str], str]] = {}
_LOGIN_LOCK = threading.Lock()
_LOGIN_STATE: Dict[str, Any] = {
    "status": "idle",  # idle | waiting | connected | error | cancelled
    "message": "",
    "started_at": 0,
    "finished_at": 0,
    "user": None,
}


def _atomic_write_json(file_path: str, data: Any) -> None:
    abs_path = os.path.abspath(file_path)
    dirname = os.path.dirname(abs_path)
    os.makedirs(dirname, exist_ok=True)
    tmp = os.path.join(dirname, f".tmp_{os.path.basename(abs_path)}_{os.getpid()}_{time.time_ns()}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        for attempt in range(5):
            try:
                os.replace(tmp, abs_path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.03 * (attempt + 1))
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def _decode_jwt_payload(token: str) -> Optional[Dict[str, Any]]:
    if not token or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        padded = parts[1] + ("=" * (-len(parts[1]) % 4))
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _extract_rsc_chunks(html_text: str) -> str:
    """Decodes Next.js App Router self.__next_f.push([1, "..."]) chunks into a single string."""
    if not html_text:
        return ""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html_text, re.S)
    parts: List[str] = []
    for c in chunks:
        try:
            parts.append(json.loads('"' + c + '"'))
        except Exception:
            parts.append(c.replace('\\"', '"').replace("\\n", "\n"))
    return "\n".join(parts)


def _normalize_cookie_item(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    name = str(raw.get("name") or "").strip()
    value = str(raw.get("value") if raw.get("value") is not None else "").strip()
    domain = str(raw.get("domain") or "").strip()
    if not name or not domain:
        return None
    path = str(raw.get("path") or "/").strip() or "/"
    if name.startswith("__Host-"):
        domain = domain.lstrip(".")
        path = "/"
        secure = True
    else:
        secure = bool(raw.get("secure", True))
    item: Dict[str, Any] = {
        "name": name,
        "value": value,
        "domain": domain,
        "path": path,
        "secure": secure,
        "httpOnly": bool(raw.get("httpOnly", False)),
    }
    exp = raw.get("expires") if raw.get("expires") is not None else raw.get("expirationDate")
    if isinstance(exp, (int, float)) and exp > 0:
        item["expires"] = float(exp)
    return item


_OAUTH_BLOCK_HOSTS = ("accounts.google.com", "appleid.apple.com", "login.live.com")


def _find_edge_executable() -> Optional[str]:
    """Finds installed Microsoft Edge executable (falling back to Chrome only if Edge is missing)."""
    env_override = (os.environ.get("WHOP_EDGE_PATH") or "").strip()
    if env_override and os.path.isfile(env_override):
        return env_override

    local_app_data = os.environ.get("LOCALAPPDATA") or ""
    edge_candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    if local_app_data:
        edge_candidates.append(os.path.join(local_app_data, r"Microsoft\Edge\Application\msedge.exe"))
    for cand in edge_candidates:
        if os.path.isfile(cand):
            return cand
    for bin_name in ("msedge", "microsoft-edge", "microsoft-edge-stable"):
        found = shutil.which(bin_name)
        if found:
            return found

    # Fallback to genuine installed Chrome only if Edge is unavailable
    chrome_candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    if local_app_data:
        chrome_candidates.append(os.path.join(local_app_data, r"Google\Chrome\Application\chrome.exe"))
    for cand in chrome_candidates:
        if os.path.isfile(cand):
            return cand
    for bin_name in ("google-chrome", "google-chrome-stable", "chromium"):
        found = shutil.which(bin_name)
        if found:
            return found
    return None


def _probe_cdp_endpoint(port: int, timeout: float = 1.2) -> Optional[Dict[str, Any]]:
    try:
        r = requests.get(f"http://127.0.0.1:{int(port)}/json/version", timeout=timeout)
        if r.status_code == 200:
            data = r.json()
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return None


def _find_free_local_port(preferred: int = 9225) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", int(preferred)))
            return int(preferred)
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _open_cdp_tab(port: int, url: str) -> None:
    encoded = quote(url, safe="")
    try:
        r = requests.put(f"http://127.0.0.1:{int(port)}/json/new?{encoded}", timeout=5)
        if r.status_code != 200:
            requests.get(f"http://127.0.0.1:{int(port)}/json/new?{encoded}", timeout=5)
    except Exception as e:
        logger.debug(f"CDP open tab warning on port {port}: {e}")


def _clear_edge_login_profiles() -> None:
    """Removes persistent browser_profile directories so the next login starts completely signed out."""
    try:
        wdir = _whop_dir()
        for entry in os.listdir(wdir):
            if entry == "browser_profile" or entry.startswith("browser_profile_"):
                full_p = os.path.join(wdir, entry)
                if os.path.isdir(full_p):
                    shutil.rmtree(full_p, ignore_errors=True)
    except Exception as e:
        logger.debug(f"Could not clear browser_profile directories: {e}")


def _clear_whop_cookies_in_cdp(port: int) -> None:
    """Best-effort clears Whop / Content Rewards cookies from a running Edge CDP port."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{int(port)}")
            ctx = browser.contexts[0] if browser.contexts else None
            if not ctx:
                return
            try:
                page = ctx.pages[0] if ctx.pages else None
                if page is not None:
                    cdp_sess = ctx.new_cdp_session(page)
                    try:
                        res = cdp_sess.send("Network.getAllCookies")
                        for c in (res.get("cookies") if isinstance(res, dict) else []) or []:
                            dom = str(c.get("domain") or "")
                            if any(d in dom.lower() for d in ("contentrewards.com", "whop.com")):
                                try:
                                    cdp_sess.send("Network.deleteCookies", {
                                        "name": c.get("name", ""),
                                        "domain": dom,
                                        "path": c.get("path") or "/",
                                    })
                                except Exception:
                                    pass
                    finally:
                        try:
                            cdp_sess.detach()
                        except Exception:
                            pass
            except Exception:
                pass
            for dom_pat in ("contentrewards.com", "whop.com"):
                try:
                    ctx.clear_cookies(domain=re.compile(dom_pat, re.I))
                except Exception:
                    pass
    except Exception as e:
        logger.debug(f"CDP cookie clear warning on port {port}: {e}")


def _read_cookies_from_cdp(port: int) -> List[Dict[str, Any]]:
    """Briefly attaches to an existing Edge CDP port to read Whop/Content Rewards cookies without closing Edge."""
    from playwright.sync_api import sync_playwright

    raw_cookies: List[Dict[str, Any]] = []
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{int(port)}")
        ctx = browser.contexts[0] if browser.contexts else None
        if not ctx:
            return []
        try:
            page = ctx.pages[0] if ctx.pages else None
            if page is not None:
                cdp_sess = ctx.new_cdp_session(page)
                try:
                    res = cdp_sess.send("Network.getAllCookies")
                    if isinstance(res, dict) and isinstance(res.get("cookies"), list):
                        raw_cookies.extend(res["cookies"])
                finally:
                    try:
                        cdp_sess.detach()
                    except Exception:
                        pass
        except Exception:
            pass
        if not raw_cookies:
            try:
                raw_cookies = list(ctx.cookies([CR_ORIGIN, "https://whop.com"]))
            except Exception:
                raw_cookies = []
    return raw_cookies


def _parse_cookie_import_text(raw_text: str) -> List[Dict[str, Any]]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty cookie/session payload.")

    # 1. JSON array or object with cookies
    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text)
            raw_list = parsed if isinstance(parsed, list) else (parsed.get("cookies") if isinstance(parsed, dict) else None)
            if isinstance(raw_list, list):
                out: List[Dict[str, Any]] = []
                for c in raw_list:
                    if isinstance(c, dict):
                        norm = _normalize_cookie_item(c)
                        if norm and norm.get("value"):
                            out.append(norm)
                if out:
                    return out
            # Optional raw access token JSON object e.g. {"access_token": "..."}
            if isinstance(parsed, dict):
                tok = str(parsed.get("access_token") or parsed.get("cr_access_token") or "").strip()
                sess_tok = str(parsed.get("cr_session") or parsed.get("session") or "").strip()
                out2: List[Dict[str, Any]] = []
                if tok:
                    out2.append({"name": "__Host-cr-access-token", "value": tok, "domain": "contentrewards.com", "path": "/", "secure": True, "httpOnly": True})
                if sess_tok:
                    out2.append({"name": "__Host-cr-session", "value": sess_tok, "domain": "contentrewards.com", "path": "/", "secure": True, "httpOnly": True})
                if out2:
                    return out2
        except json.JSONDecodeError:
            pass

    # 2. Netscape HTTP Cookie File format
    if "\t" in text or "Netscape HTTP Cookie File" in text:
        out_ns: List[Dict[str, Any]] = []
        for line in text.splitlines():
            s = line.strip()
            if not s or (s.startswith("#") and not s.startswith("#HttpOnly_")):
                continue
            http_only = False
            if s.startswith("#HttpOnly_"):
                http_only = True
                s = s[len("#HttpOnly_"):]
            cols = s.split("\t")
            if len(cols) >= 7:
                dom, _sub, path, sec_str, exp_str, name, val = cols[:7]
                if not name or not val:
                    continue
                exp_val: Optional[float] = None
                try:
                    ev = float(exp_str)
                    if ev > 0:
                        exp_val = ev
                except Exception:
                    exp_val = None
                norm = _normalize_cookie_item({
                    "name": name,
                    "value": val,
                    "domain": dom,
                    "path": path or "/",
                    "secure": sec_str.upper() == "TRUE",
                    "httpOnly": http_only,
                    "expires": exp_val,
                })
                if norm:
                    out_ns.append(norm)
        if out_ns:
            return out_ns

    # 3. Raw Cookie header string: "name=value; name2=value2"
    raw_hdr = re.sub(r"^cookie\s*:\s*", "", text, flags=re.I).strip()
    if "=" in raw_hdr:
        out_hdr: List[Dict[str, Any]] = []
        for part in raw_hdr.split(";"):
            p = part.strip()
            if not p or "=" not in p:
                continue
            name, val = p.split("=", 1)
            name = name.strip()
            val = val.strip()
            if not name or not val:
                continue
            if name.startswith("__Host-cr-"):
                dom = "contentrewards.com"
            elif name.startswith("whop") or "whop" in name.lower() or name in ("_wuid", "_wuid_link", "cf_clearance"):
                dom = "whop.com"
            else:
                dom = ".contentrewards.com"
            norm = _normalize_cookie_item({
                "name": name,
                "value": val,
                "domain": dom,
                "path": "/",
                "secure": True,
                "httpOnly": name.startswith("__Host-"),
            })
            if norm:
                out_hdr.append(norm)
        if out_hdr:
            return out_hdr

    raise ValueError("Unrecognized cookie format. Paste Cookie-Editor JSON, Netscape cookies.txt, or raw Cookie header.")


def _parse_set_cookie_headers(resp: requests.Response, default_domain: str) -> List[Dict[str, Any]]:
    """Extracts non-empty Set-Cookie values from a requests Response without clobbering existing cookies."""
    raw_headers: List[str] = []
    try:
        raw_obj = getattr(resp, "raw", None)
        hdrs = getattr(raw_obj, "headers", None) if raw_obj is not None else None
        if hdrs is not None and hasattr(hdrs, "getlist"):
            raw_headers = list(hdrs.getlist("Set-Cookie"))
        elif "Set-Cookie" in resp.headers:
            raw_headers = [resp.headers["Set-Cookie"]]
    except Exception:
        pass

    updates: List[Dict[str, Any]] = []
    for line in raw_headers:
        parts = [p.strip() for p in str(line).split(";")]
        if not parts or "=" not in parts[0]:
            continue
        name, val = parts[0].split("=", 1)
        name = name.strip()
        val = val.strip()
        if not name or not val:
            continue
        attrs: Dict[str, Any] = {
            "name": name,
            "value": val,
            "domain": default_domain,
            "path": "/",
            "secure": False,
            "httpOnly": False,
        }
        cleared = False
        for attr in parts[1:]:
            if "=" in attr:
                ak, av = attr.split("=", 1)
                ak_low = ak.strip().lower()
                av_clean = av.strip()
                if ak_low == "domain" and av_clean:
                    attrs["domain"] = av_clean
                elif ak_low == "path" and av_clean:
                    attrs["path"] = av_clean
                elif ak_low == "max-age":
                    try:
                        ma = int(av_clean)
                        if ma <= 0:
                            cleared = True
                        else:
                            attrs["expires"] = time.time() + ma
                    except Exception:
                        pass
                elif ak_low == "expires":
                    if "expires" not in attrs:
                        try:
                            exp_dt = parsedate_to_datetime(av_clean)
                            exp_ts = float(exp_dt.timestamp())
                            if exp_ts <= time.time():
                                cleared = True
                            else:
                                attrs["expires"] = exp_ts
                        except Exception:
                            pass
            else:
                al = attr.lower()
                if al == "secure":
                    attrs["secure"] = True
                elif al == "httponly":
                    attrs["httpOnly"] = True
        if cleared:
            continue
        norm = _normalize_cookie_item(attrs)
        if norm:
            updates.append(norm)
    return updates


def _normalize_payout_usd(cents: Any) -> float:
    try:
        return round(float(cents or 0) / 100.0, 2)
    except Exception:
        return 0.0


def _normalize_campaign_from_api(raw: Dict[str, Any]) -> Dict[str, Any]:
    cfg = raw.get("configuration") or {}
    content = cfg.get("content") or {}
    req_cfg = cfg.get("requirement") or {}
    metrics = raw.get("metrics") or {}
    org = raw.get("organization") or {}
    payout_models_raw = cfg.get("payoutModel") or []

    platforms: List[str] = []
    payout_models: List[Dict[str, Any]] = []
    ig_rate_cents = 0
    ig_min_payout_cents = 0
    ig_max_payout_cents = 0

    for pm in payout_models_raw:
        if not isinstance(pm, dict):
            continue
        plat = str(pm.get("platform") or "").strip().lower()
        if plat and plat not in platforms:
            platforms.append(plat)
        rate_c = int(pm.get("rate") or pm.get("rateCents") or 0)
        min_p = int(pm.get("minPayout") or pm.get("minPayoutCents") or 0)
        max_p = int(pm.get("maxPayout") or pm.get("maxPayoutCents") or 0)
        entry = {
            "platform": plat,
            "rate_cents": rate_c,
            "rate_usd": _normalize_payout_usd(rate_c),
            "min_payout_cents": min_p,
            "max_payout_cents": max_p,
            "payout_type": str(pm.get("payoutType") or raw.get("type") or "cpm").lower(),
        }
        payout_models.append(entry)
        if plat == "instagram":
            ig_rate_cents = max(ig_rate_cents, rate_c)
            ig_min_payout_cents = min_p
            ig_max_payout_cents = max_p

    if not platforms and isinstance(raw.get("platforms"), list):
        platforms = [str(p).strip().lower() for p in raw["platforms"] if p]

    cats: List[str] = []
    for c in (content.get("contentCategories") or []):
        if isinstance(c, dict) and c.get("name"):
            cats.append(str(c["name"]))
        elif isinstance(c, str):
            cats.append(c)

    ctypes: List[str] = []
    for ct in (content.get("contentTypes") or []):
        if isinstance(ct, dict) and ct.get("id"):
            ctypes.append(str(ct["id"]).lower())
        elif isinstance(ct, str):
            ctypes.append(ct.lower())

    budget_cents = int(cfg.get("budget") or raw.get("budgetCents") or 0)
    spent_cents = int(metrics.get("budgetSpentCents") or 0)
    bps = metrics.get("budgetProgressBps")
    if isinstance(bps, (int, float)):
        progress_pct = round(float(bps) / 100.0, 2)
    elif budget_cents > 0:
        progress_pct = round(100.0 * float(spent_cents) / float(budget_cents), 2)
    else:
        progress_pct = 0.0

    banner = str(raw.get("bannerUrl") or raw.get("banner") or "").strip()
    if banner and not banner.startswith("http"):
        banner = f"https://crusercontent.com/{banner.lstrip('/')}"

    return {
        "id": str(raw.get("id") or "").strip(),
        "title": str(raw.get("name") or raw.get("title") or "").strip(),
        "description": str(raw.get("description") or "").strip(),
        "status": str(raw.get("status") or "").strip().lower(),
        "type": str(raw.get("type") or raw.get("payoutType") or "cpm").strip().lower(),
        "private": bool(raw.get("private", False) or raw.get("organizationPrivate", False)),
        "requires_application": bool(raw.get("requiresApplication", False)),
        "pre_approval": bool(req_cfg.get("preApproval", False)),
        "platforms": platforms,
        "categories": cats,
        "content_types": ctypes,
        "organization_name": str(
            org.get("name")
            or raw.get("organizationName")
            or (raw.get("company") or {}).get("name")
            or raw.get("brand")
            or ""
        ).strip(),
        "organization_handle": str(org.get("profileHandle") or raw.get("organizationProfileHandle") or "").strip(),
        "organization_verified": bool(org.get("verified") or raw.get("organizationVerified") or False),
        "featured_on_discover": False,
        "budget_cents": budget_cents,
        "budget_spent_cents": spent_cents,
        "budget_progress_pct": progress_pct,
        "approved_submissions": int(metrics.get("approvedSubmissionCount") or 0),
        "creator_count": int(metrics.get("creatorCount") or 0),
        "total_views": int(metrics.get("totalViews") or 0),
        "instagram_rate_cents": ig_rate_cents,
        "instagram_rate_usd": _normalize_payout_usd(ig_rate_cents),
        "instagram_min_payout_cents": ig_min_payout_cents,
        "instagram_max_payout_cents": ig_max_payout_cents,
        "payout_models": payout_models,
        "brief_counts": raw.get("briefCounts") or {},
        "thumbnail_url": banner,
        "updated_at": str(raw.get("updatedAt") or ""),
        "created_at": str(raw.get("createdAt") or ""),
        "launch_date": str(raw.get("launchDate") or ""),
        "url": f"https://contentrewards.com/c/campaigns/{raw.get('id')}",
    }


def _normalize_campaign_from_discover_rsc(raw: Dict[str, Any]) -> Dict[str, Any]:
    platforms = [str(p).strip().lower() for p in (raw.get("platforms") or []) if p]
    budget_raw = float(raw.get("budgetTotalRaw") or 0)
    spent_raw = float(raw.get("budgetSpentRaw") or 0)
    rate_raw = float(raw.get("payoutSortRaw") or 0)
    prog = float(raw.get("progressPercentage") or 0)
    cat = raw.get("category")
    cats = [str(cat)] if cat else []
    cid = str(raw.get("id") or "").strip()
    return {
        "id": cid,
        "title": str(raw.get("title") or "").strip(),
        "description": str(raw.get("description") or "").strip(),
        "status": "active",
        "type": str(raw.get("type") or "cpm").strip().lower(),
        "private": False,
        "requires_application": bool(raw.get("requiresApplication", False)),
        "pre_approval": False,
        "platforms": platforms,
        "categories": cats,
        "content_types": ["clipping"],
        "organization_name": str(raw.get("brand") or "").strip(),
        "organization_handle": str(raw.get("organizationProfileHandle") or "").strip(),
        "organization_verified": bool(raw.get("isVerified", False)),
        "featured_on_discover": True,
        "budget_cents": int(round(budget_raw * 100)),
        "budget_spent_cents": int(round(spent_raw * 100)),
        "budget_progress_pct": round(prog, 2),
        "approved_submissions": int(raw.get("submissionCountRaw") or 0),
        "creator_count": int(raw.get("creatorCountRaw") or 0),
        "total_views": 0,
        "instagram_rate_cents": int(round(rate_raw * 100)) if "instagram" in platforms else 0,
        "instagram_rate_usd": round(rate_raw, 2) if "instagram" in platforms else 0.0,
        "instagram_min_payout_cents": 0,
        "instagram_max_payout_cents": int(raw.get("maxPayoutCents") or 0),
        "payout_models": [],
        "brief_counts": {},
        "thumbnail_url": str(raw.get("thumbnail") or ""),
        "updated_at": str(raw.get("launchedAtMs") or ""),
        "created_at": str(raw.get("launchedAtMs") or ""),
        "launch_date": str(raw.get("launchedAtMs") or ""),
        "url": f"https://contentrewards.com/c/campaigns/{cid}",
    }


def _parse_iso_ts(raw_val: Any) -> int:
    s = str(raw_val or "").strip()
    if not s:
        return 0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        return 0


def _extract_instagram_account_status(obj: Any, target_handle: str = "") -> Dict[str, Any]:
    """
    Extracts active Instagram accounts and verifies whether target_handle has Content Rewards
    OAuth verification (verificationSource == 'oauth', not revoked, truthy authAccountId).
    """
    target_low = _resolve_active_clipping_handle(target_handle)
    handles: List[str] = []
    seen = set()
    target_records: List[Dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            plat = str(node.get("platform") or node.get("provider") or node.get("type") or "").lower()
            status = str(node.get("status") or "active").lower()
            if plat == "instagram" and status not in ("deleted", "removed", "disabled"):
                uname_val = ""
                for key in ("username", "handle", "accountHandle", "profileHandle", "displayName", "name"):
                    raw_v = str(node.get(key) or "").strip().lstrip("@").lower()
                    if raw_v and re.match(r"^[a-z0-9._]{2,40}$", raw_v):
                        if not uname_val:
                            uname_val = raw_v
                        if raw_v not in seen:
                            seen.add(raw_v)
                            handles.append(raw_v)
                        if (target_low and raw_v == target_low) or (not target_low):
                            target_records.append(node)
                            if target_low:
                                break
            for v in node.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(node, list):
            for it in node:
                _walk(it)

    _walk(obj)
    account_linked = (target_low in seen) or bool(target_records)
    oauth_verified = False
    ver_source = "missing"
    if target_records:
        for rec in target_records:
            vs = str(rec.get("verificationSource") or "").strip().lower()
            revoked = bool(rec.get("revokedAt"))
            has_auth_id = bool(rec.get("authAccountId"))
            if vs == "oauth" and not revoked and has_auth_id:
                oauth_verified = True
                ver_source = "oauth"
                break
        if not oauth_verified:
            first_vs = str(target_records[0].get("verificationSource") or "bio").strip().lower()
            ver_source = first_vs or "bio"
    elif account_linked:
        ver_source = "unknown"

    return {
        "linked_instagram_accounts": handles,
        "account_linked": account_linked,
        "account_oauth_verified": oauth_verified,
        "account_verification_source": ver_source,
        "account_needs_oauth_relink": bool(account_linked and not oauth_verified),
    }


def _extract_instagram_handles_from_obj(obj: Any) -> List[str]:
    return _extract_instagram_account_status(obj)["linked_instagram_accounts"]


class WhopCreatorClient:
    def __init__(self, session_file: str = SESSION_FILE, submissions_file: str = SUBMISSIONS_FILE):
        self.session_file = session_file
        self.submissions_file = submissions_file
        self.session_data: Dict[str, Any] = {}
        self.cookies: List[Dict[str, Any]] = []
        self._last_refresh_fail_at: float = 0.0
        self._refresh_fail_cooldown_sec: float = 90.0
        self._load_session()

    def _load_session(self) -> None:
        with _SESSION_LOCK:
            if not os.path.exists(self.session_file):
                self.session_data = {"cookies": []}
                self.cookies = []
                return
            try:
                with open(self.session_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.session_data = data
                    raw_c = data.get("cookies") or []
                    self.cookies = [c for c in raw_c if isinstance(c, dict) and c.get("name") and c.get("domain")]
                else:
                    self.session_data = {"cookies": []}
                    self.cookies = []
            except Exception as e:
                logger.warning(f"Failed loading Whop session file: {e}")
                self.session_data = {"cookies": []}
                self.cookies = []

    def _save_session(self) -> None:
        with _SESSION_LOCK:
            self.session_data["cookies"] = self.cookies
            self.session_data["updated_at"] = int(time.time())
            _atomic_write_json(self.session_file, self.session_data)

    def _merge_cookies(self, new_cookies: List[Dict[str, Any]]) -> int:
        if not new_cookies:
            return 0
        with _SESSION_LOCK:
            idx_map: Dict[Tuple[str, str, str], int] = {}
            for i, c in enumerate(self.cookies):
                key = (str(c.get("name") or ""), str(c.get("domain") or "").lower(), str(c.get("path") or "/"))
                idx_map[key] = i
            updated = 0
            for nc in new_cookies:
                norm = _normalize_cookie_item(nc)
                if not norm or not norm.get("value"):
                    continue
                key = (norm["name"], norm["domain"].lower(), norm["path"])
                if key in idx_map:
                    self.cookies[idx_map[key]] = norm
                else:
                    idx_map[key] = len(self.cookies)
                    self.cookies.append(norm)
                updated += 1
            if updated > 0:
                self._save_session()
            return updated

    def _get_cookie_record(self, name: str, domain_hint: str = "contentrewards.com") -> Optional[Dict[str, Any]]:
        with _SESSION_LOCK:
            hint_low = domain_hint.lower()
            exact_match: Optional[Dict[str, Any]] = None
            fallback_match: Optional[Dict[str, Any]] = None
            for c in self.cookies:
                if c.get("name") == name and c.get("value"):
                    dom = str(c.get("domain") or "").lower().lstrip(".")
                    if hint_low in dom:
                        exact_match = c
                    elif fallback_match is None:
                        fallback_match = c
            return exact_match if exact_match is not None else fallback_match

    def _get_cookie_value(self, name: str, domain_hint: str = "contentrewards.com") -> str:
        rec = self._get_cookie_record(name, domain_hint=domain_hint)
        return str(rec.get("value") or "") if rec else ""

    def _build_requests_session(self) -> requests.Session:
        s = requests.Session()
        s.headers.update({
            "User-Agent": _DEFAULT_UA,
            "Accept-Language": "en-US,en;q=0.9",
        })
        with _SESSION_LOCK:
            for c in self.cookies:
                val = c.get("value")
                if not val:
                    continue
                try:
                    s.cookies.set(
                        c["name"],
                        str(val),
                        domain=c["domain"],
                        path=c.get("path") or "/",
                    )
                except Exception:
                    pass
        return s

    def get_cookie_expiry_info(self) -> Dict[str, Any]:
        """Returns non-secret metadata about stored cookies and JWT expiration."""
        now = time.time()
        cr_tok = self._get_cookie_value("__Host-cr-access-token", "contentrewards.com")
        cr_sess_rec = self._get_cookie_record("__Host-cr-session", "contentrewards.com")
        cr_sess = str(cr_sess_rec.get("value") or "") if cr_sess_rec else ""
        cr_refresh_at_raw = self._get_cookie_value("__Host-cr-access-token-refresh-at", "contentrewards.com")
        whop_tok = self._get_cookie_value("whop-core.access-token", "whop.com")
        cr_payload = _decode_jwt_payload(cr_tok) or {}
        whop_payload = _decode_jwt_payload(whop_tok) or {}

        cr_exp = int(cr_payload.get("exp") or 0)
        whop_exp = int(whop_payload.get("exp") or 0)
        session_cookie_exp = int(float(cr_sess_rec.get("expires") or 0)) if (cr_sess_rec and cr_sess_rec.get("expires")) else 0
        session_expires_in_sec = max(0, session_cookie_exp - int(now)) if session_cookie_exp > 0 else 0
        has_long_session = bool(cr_sess) and (session_cookie_exp == 0 or session_cookie_exp > now)

        access_token_refresh_at = 0
        if cr_refresh_at_raw and cr_refresh_at_raw.isdigit():
            raw_num = int(cr_refresh_at_raw)
            access_token_refresh_at = int(raw_num / 1000) if raw_num > 1e12 else raw_num

        is_cr_expired = bool(cr_exp > 0 and cr_exp <= now)
        is_whop_expired = bool(whop_exp > 0 and whop_exp <= now)
        has_cr_session = bool(cr_sess or cr_tok)
        has_whop_cookies = bool(whop_tok or self._get_cookie_value("whop-core.refresh-token", "whop.com"))
        can_auto_refresh = bool(has_long_session or has_whop_cookies)

        return {
            "access_token_exp": cr_exp,
            "access_token_refresh_at": access_token_refresh_at,
            "whop_token_exp": whop_exp,
            "expires_in_sec": max(0, cr_exp - int(now)) if cr_exp > 0 else 0,
            "session_cookie_exp": session_cookie_exp,
            "session_expires_in_sec": session_expires_in_sec,
            "has_long_session": has_long_session,
            "can_auto_refresh": can_auto_refresh,
            "is_jwt_expired": (is_cr_expired if cr_exp > 0 else (is_whop_expired if whop_exp > 0 else not has_cr_session)),
            "has_cr_session": has_cr_session,
            "has_whop_cookies": has_whop_cookies,
            "cookie_count": len(self.cookies),
            "user_id": str(self.session_data.get("user_id") or cr_payload.get("sub") or ""),
            "username": str(self.session_data.get("username") or ""),
            "display_name": str(self.session_data.get("display_name") or ""),
            "account_linked": bool(self.session_data.get("account_linked", False)),
            "account_oauth_verified": bool(self.session_data.get("account_oauth_verified", False)),
            "account_verification_source": str(self.session_data.get("account_verification_source") or "missing"),
            "account_needs_oauth_relink": bool(self.session_data.get("account_needs_oauth_relink", False)),
            "linked_instagram_accounts": list(self.session_data.get("linked_instagram_accounts") or []),
            "updated_at": int(self.session_data.get("updated_at") or 0),
        }

    def has_active_session(self) -> bool:
        info = self.get_cookie_expiry_info()
        return bool(info["has_cr_session"] and not info["is_jwt_expired"])

    def ensure_active_session(self, min_remaining_sec: int = 14400) -> bool:
        """
        Ensures the session is active, proactively refreshing the 24h JWT when expiring
        soon or already expired as long as the 30-day __Host-cr-session cookie is valid.
        """
        self._load_session()
        info = self.get_cookie_expiry_info()
        if self.has_active_session():
            if info.get("can_auto_refresh") and 0 < int(info.get("expires_in_sec") or 0) <= min_remaining_sec:
                self.maybe_auto_refresh_session(min_remaining_sec=min_remaining_sec)
            return True
        if info.get("is_jwt_expired") and info.get("can_auto_refresh"):
            self.maybe_auto_refresh_session(min_remaining_sec=min_remaining_sec)
        return self.has_active_session()

    def _discover_server_action_hash(
        self,
        action_name: str,
        page_url: str = CR_DISCOVER_URL,
        force_refresh: bool = False,
    ) -> Optional[str]:
        now = time.time()
        cache_key = f"{page_url}|{action_name}"
        hint_chunk = ""
        if not force_refresh:
            with _ACTION_CACHE_LOCK:
                cached = _ACTION_HASH_CACHE.get(cache_key)
                if cached:
                    c_ts, c_hash, c_chunk = cached
                    hint_chunk = c_chunk or hint_chunk
                    if c_hash and (now - c_ts) < 3600:
                        return c_hash
                    if (c_hash is None) and (now - c_ts) < 120:
                        return None
            with _SESSION_LOCK:
                disk_cache = self.session_data.get("action_hash_cache")
                entry = disk_cache.get(cache_key) if isinstance(disk_cache, dict) else None
                if isinstance(entry, dict):
                    e_hash = str(entry.get("hash") or "").strip()
                    e_chunk = str(entry.get("chunk") or "").strip()
                    e_ts = int(entry.get("ts") or 0)
                    if e_chunk and not hint_chunk:
                        hint_chunk = e_chunk
                    if e_hash and (now - e_ts) < 21600:
                        with _ACTION_CACHE_LOCK:
                            _ACTION_HASH_CACHE[cache_key] = (float(e_ts), e_hash, e_chunk)
                        return e_hash
        else:
            with _SESSION_LOCK:
                disk_cache = self.session_data.get("action_hash_cache")
                entry = disk_cache.get(cache_key) if isinstance(disk_cache, dict) else None
                if isinstance(entry, dict):
                    hint_chunk = str(entry.get("chunk") or "").strip()
            with _ACTION_CACHE_LOCK:
                cached = _ACTION_HASH_CACHE.get(cache_key)
                if cached and cached[2] and not hint_chunk:
                    hint_chunk = cached[2]

        try:
            r = requests.get(page_url, timeout=15, headers={"User-Agent": _DEFAULT_UA})
            if r.status_code != 200:
                with _ACTION_CACHE_LOCK:
                    _ACTION_HASH_CACHE[cache_key] = (time.time(), None, hint_chunk)
                logger.warning(f"Server action discovery page HTTP {r.status_code} for {action_name}")
                return None

            raw_chunks = re.findall(r'/c/_next/static/chunks/([A-Za-z0-9_\-\.]+\.js)', r.text)
            seen_ch = set()
            chunks: List[str] = []
            for ch in raw_chunks:
                if ch not in seen_ch:
                    seen_ch.add(ch)
                    chunks.append(ch)
            if hint_chunk and hint_chunk in chunks:
                chunks.remove(hint_chunk)
                chunks.insert(0, hint_chunk)

            pat = re.compile(
                r'createServerReference\)\("([a-f0-9]{30,64})",[^,]+,[^,]+,[^,]+,"'
                + re.escape(action_name)
                + r'"'
            )

            def _scan_one_chunk(ch_name: str, stop_ev: threading.Event) -> Optional[Tuple[str, str]]:
                if stop_ev.is_set():
                    return None
                try:
                    jr = requests.get(
                        f"{CR_ORIGIN}/c/_next/static/chunks/{ch_name}",
                        timeout=8,
                        headers={"User-Agent": _DEFAULT_UA},
                    )
                    if jr.status_code != 200 or stop_ev.is_set():
                        return None
                    m = pat.search(jr.text)
                    if m:
                        stop_ev.set()
                        return (m.group(1), ch_name)
                except Exception:
                    return None
                return None

            # Fast path: probe the hinted chunk first (1 request on warm cache)
            found: Optional[Tuple[str, str]] = None
            stop_event = threading.Event()
            remaining_chunks = chunks
            if hint_chunk and chunks and chunks[0] == hint_chunk:
                found = _scan_one_chunk(chunks[0], stop_event)
                remaining_chunks = chunks[1:]

            if found is None and remaining_chunks:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    futures = [pool.submit(_scan_one_chunk, ch, stop_event) for ch in remaining_chunks]
                    for fut in as_completed(futures):
                        res = fut.result()
                        if res is not None:
                            found = res
                            stop_event.set()
                            for rem_fut in futures:
                                rem_fut.cancel()
                            break

            if found is not None:
                aid, matched_chunk = found
                ts_now = time.time()
                with _ACTION_CACHE_LOCK:
                    _ACTION_HASH_CACHE[cache_key] = (ts_now, aid, matched_chunk)
                with _SESSION_LOCK:
                    if self.cookies:
                        cache_map = self.session_data.get("action_hash_cache")
                        if not isinstance(cache_map, dict):
                            cache_map = {}
                        cache_map[cache_key] = {"hash": aid, "chunk": matched_chunk, "ts": int(ts_now)}
                        self.session_data["action_hash_cache"] = cache_map
                        self._save_session()
                return aid

            with _ACTION_CACHE_LOCK:
                _ACTION_HASH_CACHE[cache_key] = (time.time(), None, "")
            logger.warning(f"Server action '{action_name}' not found across {len(chunks)} JS chunks on {page_url}")
        except Exception as e:
            with _ACTION_CACHE_LOCK:
                _ACTION_HASH_CACHE[cache_key] = (time.time(), None, hint_chunk)
            logger.warning(f"Server action discovery failed for {action_name}: {e}")
        return None

    def refresh_session(self, force: bool = False) -> bool:
        """Attempts to refresh Content Rewards session cookies via Next.js refreshSession action, SSR middleware, or Whop embed."""
        with _REFRESH_LOCK:
            if not force and self._last_refresh_fail_at > 0.0:
                if (time.time() - self._last_refresh_fail_at) < self._refresh_fail_cooldown_sec:
                    return False

            self._load_session()
            if not self.cookies:
                return False

            prev_info = self.get_cookie_expiry_info()
            prev_exp = int(prev_info.get("access_token_exp") or 0)
            refreshed = False
            updated_names: List[str] = []
            fail_reasons: List[str] = []
            s = self._build_requests_session()
            cache_key = f"{CR_DISCOVER_URL}|refreshSession"

            def _invoke_refresh_action(action_hash: str) -> requests.Response:
                return s.post(
                    CR_DISCOVER_URL,
                    data="[]",
                    headers={
                        "Accept": "text/x-component",
                        "Content-Type": "text/plain;charset=UTF-8",
                        "Next-Action": action_hash,
                        "Origin": CR_ORIGIN,
                        "Referer": CR_DISCOVER_URL,
                    },
                    timeout=15,
                )

            def _clear_action_cache() -> None:
                with _ACTION_CACHE_LOCK:
                    _ACTION_HASH_CACHE.pop(cache_key, None)
                with _SESSION_LOCK:
                    cache_map = self.session_data.get("action_hash_cache")
                    if isinstance(cache_map, dict) and cache_key in cache_map:
                        cache_map.pop(cache_key, None)
                        self._save_session()

            # Strategy 1: Content Rewards Next.js Server Action `refreshSession`
            try:
                action_hash = self._discover_server_action_hash("refreshSession", CR_DISCOVER_URL, force_refresh=False)
                if action_hash:
                    resp = _invoke_refresh_action(action_hash)
                    updates = _parse_set_cookie_headers(resp, "contentrewards.com")
                    if updates:
                        self._merge_cookies(updates)
                        updated_names.extend([u["name"] for u in updates])
                    has_tok_upd = any(u["name"] == "__Host-cr-access-token" for u in updates)
                    body_low = (resp.text or "").lower()
                    need_retry = (resp.status_code >= 400) or (not has_tok_upd and '"success":true' not in body_low)
                    if need_retry:
                        old_hash = action_hash
                        old_status = resp.status_code
                        _clear_action_cache()
                        new_hash = self._discover_server_action_hash("refreshSession", CR_DISCOVER_URL, force_refresh=True)
                        if new_hash and (new_hash != old_hash or old_status >= 400):
                            resp_r = _invoke_refresh_action(new_hash)
                            updates_r = _parse_set_cookie_headers(resp_r, "contentrewards.com")
                            if updates_r:
                                self._merge_cookies(updates_r)
                                updates = updates + updates_r
                                updated_names.extend([u["name"] for u in updates_r])
                            resp = resp_r
                    post_exp = int(self.get_cookie_expiry_info().get("access_token_exp") or 0)
                    if any(u["name"] in ("__Host-cr-access-token", "__Host-cr-session") for u in updates) and (
                        post_exp > time.time() + 60 or post_exp == 0
                    ):
                        refreshed = True
                    else:
                        fail_reasons.append(f"action_http={resp.status_code} cookies={sorted(set(updated_names))}")
                else:
                    fail_reasons.append("action_hash_missing")
            except Exception as e:
                fail_reasons.append(f"action_err={str(e)[:120]}")

            # Strategy 2: SSR middleware fallback (GET /c/discover refreshes __Host-cr-* via Set-Cookie)
            post_info_s1 = self.get_cookie_expiry_info()
            post_exp_s1 = int(post_info_s1.get("access_token_exp") or 0)
            if (not refreshed) or (post_exp_s1 <= prev_exp and prev_exp <= time.time() + 3600):
                try:
                    s_ssr = self._build_requests_session()
                    resp_ssr = s_ssr.get(CR_DISCOVER_URL, timeout=15, allow_redirects=False)
                    updates_ssr = _parse_set_cookie_headers(resp_ssr, "contentrewards.com")
                    if updates_ssr:
                        self._merge_cookies(updates_ssr)
                        updated_names.extend([u["name"] for u in updates_ssr])
                    ssr_info = self.get_cookie_expiry_info()
                    ssr_exp = int(ssr_info.get("access_token_exp") or 0)
                    if any(u["name"] == "__Host-cr-access-token" for u in updates_ssr) and ssr_exp > time.time() + 60 and (
                        ssr_exp > prev_exp or prev_exp <= time.time()
                    ):
                        refreshed = True
                    elif not refreshed:
                        fail_reasons.append(f"ssr_http={resp_ssr.status_code} cookies={sorted(set(u['name'] for u in updates_ssr))}")
                except Exception as e:
                    if not refreshed:
                        fail_reasons.append(f"ssr_err={str(e)[:120]}")

            # Strategy 3: Re-hit Whop embedded Content Rewards app if Whop cookies exist
            if not refreshed and self.get_cookie_expiry_info().get("has_whop_cookies"):
                try:
                    resp2 = s.get(WHOP_APP_DISCOVER_URL, timeout=15, allow_redirects=True)
                    updates2 = _parse_set_cookie_headers(resp2, "b4e0vdqv6zgqeqj4pfgm.apps.whop.com")
                    mirrored: List[Dict[str, Any]] = []
                    for u in updates2:
                        mirrored.append(u)
                        if u["name"].startswith("__Host-cr-") and u.get("value"):
                            m_copy = dict(u)
                            m_copy["domain"] = "contentrewards.com"
                            mirrored.append(m_copy)
                    if mirrored:
                        self._merge_cookies(mirrored)
                        updated_names.extend([u["name"] for u in mirrored])
                        if any(u["name"] in ("__Host-cr-access-token", "__Host-cr-session") for u in mirrored):
                            refreshed = True
                    else:
                        fail_reasons.append(f"whop_embed_http={resp2.status_code}_no_cookies")
                except Exception as e:
                    fail_reasons.append(f"whop_embed_err={str(e)[:120]}")

            after_info = self.get_cookie_expiry_info()
            if refreshed:
                self._last_refresh_fail_at = 0.0
                jwt_h = round(float(after_info.get("expires_in_sec") or 0) / 3600.0, 2)
                sess_h = round(float(after_info.get("session_expires_in_sec") or 0) / 3600.0, 1)
                logger.info(
                    f"Whop session auto-refreshed cookies={sorted(set(updated_names))} jwt_rem={jwt_h}h sess_rem={sess_h}h"
                )
            else:
                self._last_refresh_fail_at = time.time()
                logger.warning(f"Whop session refresh failed: {'; '.join(fail_reasons) or 'no valid cookies returned'}")

            return refreshed

    def maybe_auto_refresh_session(self, min_remaining_sec: int = 14400) -> bool:
        self._load_session()
        info = self.get_cookie_expiry_info()
        if not info.get("can_auto_refresh"):
            return False
        exp = int(info.get("access_token_exp") or 0)
        if exp > 0 and (exp - int(time.time())) > min_remaining_sec:
            return False
        return self.refresh_session(force=False)

    def _api_request(
        self,
        method: str,
        path: str,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: int = 20,
        auth: bool = True,
        retry_on_401: bool = True,
    ) -> requests.Response:
        url = path if path.startswith("http") else f"{CR_API_BASE}/{path.lstrip('/')}"
        s = self._build_requests_session()
        headers: Dict[str, str] = {
            "Accept": "application/json",
            "Origin": CR_ORIGIN,
            "Referer": CR_DISCOVER_URL,
        }
        if auth:
            tok = self._get_cookie_value("__Host-cr-access-token", "contentrewards.com")
            if tok:
                headers["Authorization"] = f"Bearer {tok}"

        resp = s.request(
            method.upper(),
            url,
            json=json_body,
            params=params,
            headers=headers,
            timeout=timeout,
        )
        updates = _parse_set_cookie_headers(resp, "contentrewards.com")
        if updates:
            self._merge_cookies(updates)

        if resp.status_code == 401 and auth and retry_on_401:
            if self.refresh_session():
                return self._api_request(
                    method,
                    path,
                    json_body=json_body,
                    params=params,
                    timeout=timeout,
                    auth=auth,
                    retry_on_401=False,
                )
        return resp

    def import_session_from_input(self, raw_text: str) -> Dict[str, Any]:
        parsed_cookies = _parse_cookie_import_text(raw_text)
        with _SESSION_LOCK:
            self._merge_cookies(parsed_cookies)
            # Extract user_id hint from JWT without logging raw token
            cr_tok = self._get_cookie_value("__Host-cr-access-token", "contentrewards.com")
            pl = _decode_jwt_payload(cr_tok) or {}
            if pl.get("sub"):
                self.session_data["user_id"] = str(pl["sub"])
                self._save_session()
        return self.verify_session(auto_refresh=True)

    def disconnect_session(self) -> Dict[str, Any]:
        with _SESSION_LOCK:
            self.cookies = []
            self.session_data = {
                "cookies": [],
                "require_fresh_browser_login": True,
                "updated_at": int(time.time()),
            }
            _atomic_write_json(self.session_file, self.session_data)
        _clear_edge_login_profiles()
        for cand_port in (9222, 9225):
            if _probe_cdp_endpoint(cand_port, timeout=0.6):
                _clear_whop_cookies_in_cdp(cand_port)
        with _LOGIN_LOCK:
            if _LOGIN_STATE.get("status") != "waiting":
                _LOGIN_STATE.update({
                    "status": "idle",
                    "message": "",
                    "started_at": 0,
                    "finished_at": 0,
                    "user": None,
                })
        return {"connected": False, "status": "disconnected"}

    def verify_session(self, auto_refresh: bool = True) -> Dict[str, Any]:
        self._load_session()
        exp_info = self.get_cookie_expiry_info()
        if auto_refresh and exp_info.get("is_jwt_expired") and exp_info.get("can_auto_refresh"):
            self.refresh_session(force=False)
            exp_info = self.get_cookie_expiry_info()
        base_out: Dict[str, Any] = {
            "connected": False,
            "user_id": exp_info.get("user_id") or "",
            "username": "",
            "display_name": "",
            "email": "",
            "linked_instagram_accounts": [],
            "account_linked": False,
            "account_oauth_verified": False,
            "account_verification_source": "missing",
            "account_needs_oauth_relink": False,
            "cookie_count": exp_info["cookie_count"],
            "access_token_exp": exp_info["access_token_exp"],
            "expires_in_sec": exp_info["expires_in_sec"],
            "session_cookie_exp": exp_info["session_cookie_exp"],
            "session_expires_in_sec": exp_info["session_expires_in_sec"],
            "has_long_session": exp_info["has_long_session"],
            "can_auto_refresh": exp_info["can_auto_refresh"],
            "is_jwt_expired": exp_info["is_jwt_expired"],
            "updated_at": exp_info["updated_at"],
            "error": None,
        }
        if not exp_info["has_cr_session"] and not exp_info["has_whop_cookies"]:
            base_out["error"] = "No Whop / Content Rewards session cookies saved."
            return base_out

        try:
            r = self._api_request("GET", "/user/users/me", timeout=15, auth=True, retry_on_401=auto_refresh)
            if r.status_code == 200:
                payload = r.json()
                user_obj = payload.get("data") if isinstance(payload, dict) else {}
                if not isinstance(user_obj, dict):
                    user_obj = {}
                uid = str(user_obj.get("id") or base_out["user_id"] or "")
                uname = str(
                    user_obj.get("userHandle")
                    or user_obj.get("whopUsername")
                    or user_obj.get("username")
                    or user_obj.get("handle")
                    or ""
                )
                dname = str(user_obj.get("name") or user_obj.get("displayName") or uname)
                email = str(user_obj.get("email") or "")
                ig_stat = _extract_instagram_account_status(user_obj)

                # Query live Content Rewards social-media-accounts endpoint with required userId param
                if uid:
                    try:
                        sr = self._api_request(
                            "GET",
                            "/user/social-media-accounts",
                            params={"userId": uid},
                            timeout=10,
                            auth=True,
                            retry_on_401=False,
                        )
                        if sr.status_code == 200:
                            ig_stat = _extract_instagram_account_status(sr.json())
                    except Exception as se:
                        logger.debug(f"social-media-accounts check note: {se}")

                if not ig_stat["linked_instagram_accounts"]:
                    for extra_ep in ("/user/social-accounts", "/user/users/me/social-accounts"):
                        try:
                            er = self._api_request("GET", extra_ep, timeout=8, auth=True, retry_on_401=False)
                            if er.status_code == 200:
                                cand_stat = _extract_instagram_account_status(er.json())
                                if cand_stat["linked_instagram_accounts"]:
                                    ig_stat = cand_stat
                                    break
                        except Exception:
                            pass

                handles = ig_stat["linked_instagram_accounts"]
                with _SESSION_LOCK:
                    if uid:
                        self.session_data["user_id"] = uid
                    if uname:
                        self.session_data["username"] = uname
                    if dname:
                        self.session_data["display_name"] = dname
                    self.session_data["linked_instagram_accounts"] = list(handles)
                    self.session_data["account_linked"] = bool(ig_stat["account_linked"])
                    self.session_data["account_oauth_verified"] = bool(ig_stat["account_oauth_verified"])
                    self.session_data["account_verification_source"] = str(ig_stat["account_verification_source"])
                    self.session_data["account_needs_oauth_relink"] = bool(ig_stat["account_needs_oauth_relink"])
                    self._save_session()

                exp_after = self.get_cookie_expiry_info()
                base_out.update({
                    "connected": True,
                    "user_id": uid,
                    "username": uname,
                    "display_name": dname,
                    "email": email,
                    "linked_instagram_accounts": handles,
                    "account_linked": bool(ig_stat["account_linked"]),
                    "account_oauth_verified": bool(ig_stat["account_oauth_verified"]),
                    "account_verification_source": str(ig_stat["account_verification_source"]),
                    "account_needs_oauth_relink": bool(ig_stat["account_needs_oauth_relink"]),
                    "access_token_exp": exp_after["access_token_exp"],
                    "expires_in_sec": exp_after["expires_in_sec"],
                    "session_cookie_exp": exp_after["session_cookie_exp"],
                    "session_expires_in_sec": exp_after["session_expires_in_sec"],
                    "has_long_session": exp_after["has_long_session"],
                    "can_auto_refresh": exp_after["can_auto_refresh"],
                    "is_jwt_expired": False,
                    "updated_at": exp_after["updated_at"],
                    "error": None,
                })
                return base_out
            if r.status_code == 401:
                base_out["error"] = "Whop / Content Rewards session expired. Click Connect Whop Browser or Paste Cookies."
                base_out["is_jwt_expired"] = True
                return base_out
            base_out["error"] = f"Unexpected auth check status HTTP {r.status_code}"
            return base_out
        except Exception as e:
            base_out["error"] = f"Session check failed: {str(e)[:180]}"
            return base_out

    def get_browser_login_status(self) -> Dict[str, Any]:
        with _LOGIN_LOCK:
            return dict(_LOGIN_STATE)

    def start_interactive_browser_login(self, timeout_sec: int = 240, force_fresh: Optional[bool] = None) -> Dict[str, Any]:
        """
        Opens or attaches to real Microsoft Edge via remote debugging port (--remote-debugging-port)
        with zero CDP attachment during Google/Apple/Microsoft OAuth so native sign-in works cleanly.
        When disconnected (or force_fresh=True), skips pre-existing debug ports and launches a
        brand-new clean Edge profile so the old account is never auto-logged back in.
        """
        self._load_session()
        need_fresh = (
            bool(force_fresh)
            if force_fresh is not None
            else (bool(self.session_data.get("require_fresh_browser_login")) or len(self.cookies) == 0)
        )
        with _LOGIN_LOCK:
            if _LOGIN_STATE.get("status") == "waiting":
                return dict(_LOGIN_STATE)
            _LOGIN_STATE.update({
                "status": "waiting",
                "message": (
                    "Launching clean Microsoft Edge session (debug port) so you can sign into the right account..."
                    if need_fresh
                    else "Launching Microsoft Edge (debug port) for Whop / Content Rewards sign-in..."
                ),
                "started_at": int(time.time()),
                "finished_at": 0,
                "user": None,
            })

        def _worker() -> None:
            edge_proc = None
            launched_by_us = False
            port = 0
            try:
                # 1. Reuse already-running Edge debug port ONLY when not forcing a fresh signed-out login
                if not need_fresh:
                    for cand_port in (9222, 9225):
                        if _probe_cdp_endpoint(cand_port):
                            port = cand_port
                            break

                if port:
                    try:
                        tabs_r = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=4)
                        tabs = tabs_r.json() if tabs_r.status_code == 200 else []
                    except Exception:
                        tabs = []
                    has_cr_tab = any(
                        isinstance(t, dict) and t.get("type") == "page" and "contentrewards.com" in str(t.get("url") or "").lower()
                        for t in (tabs if isinstance(tabs, list) else [])
                    )
                    if not has_cr_tab:
                        _open_cdp_tab(port, CR_DISCOVER_URL)
                else:
                    edge_exe = _find_edge_executable()
                    if not edge_exe:
                        with _LOGIN_LOCK:
                            _LOGIN_STATE.update({
                                "status": "error",
                                "message": "Microsoft Edge not found on this PC. Install Edge, set WHOP_EDGE_PATH, or use 'Paste Cookies'.",
                                "finished_at": int(time.time()),
                            })
                        return
                    if need_fresh:
                        _clear_edge_login_profiles()
                    port = _find_free_local_port(9225)
                    profile_dir = os.path.join(_whop_dir(), "browser_profile")
                    if need_fresh and os.path.exists(profile_dir):
                        profile_dir = os.path.join(_whop_dir(), f"browser_profile_{int(time.time())}")
                    os.makedirs(profile_dir, exist_ok=True)
                    cmd = [
                        edge_exe,
                        f"--remote-debugging-port={port}",
                        f"--user-data-dir={profile_dir}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--new-window",
                        CR_DISCOVER_URL,
                    ]
                    edge_proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    launched_by_us = True
                    ready = False
                    for _ in range(36):
                        if _probe_cdp_endpoint(port, timeout=1.0):
                            ready = True
                            break
                        if edge_proc.poll() is not None:
                            break
                        time.sleep(0.5)
                    if not ready:
                        with _LOGIN_LOCK:
                            _LOGIN_STATE.update({
                                "status": "error",
                                "message": f"Edge debug port {port} did not become ready. Use 'Paste Cookies' or retry.",
                                "finished_at": int(time.time()),
                            })
                        return

                with _LOGIN_LOCK:
                    _LOGIN_STATE["message"] = (
                        f"Microsoft Edge open on debug port {port} — sign into Whop / Content Rewards "
                        "(Google Sign-In works natively). Waiting for active session..."
                    )

                deadline = time.time() + max(60, int(timeout_sec))
                captured = False
                while time.time() < deadline:
                    try:
                        tr = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=4)
                        tabs = tr.json() if tr.status_code == 200 else []
                    except Exception:
                        if launched_by_us:
                            break
                        time.sleep(2.0)
                        continue

                    page_tabs = [t for t in (tabs if isinstance(tabs, list) else []) if isinstance(t, dict) and t.get("type") == "page"]
                    if launched_by_us and len(page_tabs) == 0:
                        break

                    urls = [str(t.get("url") or "").lower() for t in page_tabs]

                    # Zero CDP interference while user signs in with Google / Apple / Microsoft
                    if any(any(host in u for host in _OAUTH_BLOCK_HOSTS) for u in urls):
                        time.sleep(2.0)
                        continue

                    on_whop_or_cr = any(
                        ("contentrewards.com" in u) or ("whop.com" in u and "/login" not in u)
                        for u in urls
                    )
                    if on_whop_or_cr:
                        try:
                            all_c = _read_cookies_from_cdp(port)
                        except ImportError:
                            with _LOGIN_LOCK:
                                _LOGIN_STATE.update({
                                    "status": "error",
                                    "message": "Playwright is not installed on this machine. Use 'Paste Cookies / Session' instead.",
                                    "finished_at": int(time.time()),
                                })
                            return
                        except Exception as ce:
                            logger.debug(f"CDP cookie read tick warning on port {port}: {ce}")
                            all_c = []

                        relevant = [
                            _normalize_cookie_item(c)
                            for c in all_c
                            if isinstance(c, dict)
                            and any(d in str(c.get("domain") or "").lower() for d in ("contentrewards.com", "whop.com"))
                        ]
                        relevant_clean = [c for c in relevant if c and c.get("value")]
                        has_cr = any(c["name"] in ("__Host-cr-access-token", "__Host-cr-session") for c in relevant_clean)
                        if has_cr:
                            self._merge_cookies(relevant_clean)
                            ver = self.verify_session(auto_refresh=False)
                            if ver.get("connected"):
                                with _SESSION_LOCK:
                                    self.session_data["require_fresh_browser_login"] = False
                                    self._save_session()
                                captured = True
                                with _LOGIN_LOCK:
                                    _LOGIN_STATE.update({
                                        "status": "connected",
                                        "message": f"Connected as {ver.get('display_name') or ver.get('username') or ver.get('user_id')}.",
                                        "finished_at": int(time.time()),
                                        "user": ver,
                                    })
                                break

                    time.sleep(2.0)

                if not captured:
                    with _LOGIN_LOCK:
                        if _LOGIN_STATE.get("status") == "waiting":
                            _LOGIN_STATE.update({
                                "status": "cancelled",
                                "message": "Edge closed or login timed out before session was captured.",
                                "finished_at": int(time.time()),
                            })
            except Exception as e:
                with _LOGIN_LOCK:
                    _LOGIN_STATE.update({
                        "status": "error",
                        "message": f"Edge debug-port login error: {str(e)[:180]}. You can use 'Paste Cookies / Session' instead.",
                        "finished_at": int(time.time()),
                    })
            finally:
                if launched_by_us and edge_proc is not None and edge_proc.poll() is None:
                    try:
                        edge_proc.terminate()
                    except Exception:
                        pass

        t = threading.Thread(target=_worker, daemon=True, name="WhopEdgeBrowserLogin")
        t.start()
        return self.get_browser_login_status()

    def _fetch_discover_rsc_campaigns(self) -> List[Dict[str, Any]]:
        """Parses featured active campaigns directly from https://contentrewards.com/c/discover RSC payload."""
        out: List[Dict[str, Any]] = []
        seen_ids = set()
        try:
            r_html = requests.get(CR_DISCOVER_URL, timeout=25, headers={"User-Agent": _DEFAULT_UA})
            if r_html.status_code != 200:
                return out
            big = _extract_rsc_chunks(r_html.text)
            decoder = json.JSONDecoder()
            for m in re.finditer(r'\{"[^"]+":', big):
                pos = m.start()
                win = big[pos:pos + 2200]
                if '"platforms":[' not in win or '"title":' not in win:
                    continue
                try:
                    obj, _ = decoder.raw_decode(big, pos)
                    if isinstance(obj, dict) and obj.get("id") and obj.get("title") and isinstance(obj.get("platforms"), list):
                        norm = _normalize_campaign_from_discover_rsc(obj)
                        if norm["id"] and norm["id"] not in seen_ids:
                            seen_ids.add(norm["id"])
                            norm["featured_on_discover"] = True
                            out.append(norm)
                except Exception:
                    continue
        except Exception as e:
            logger.warning(f"RSC discover fetch failed: {e}")
        return out

    def fetch_discover_campaigns(self, limit: int = 100, max_pages: int = 2) -> List[Dict[str, Any]]:
        """
        Fetches featured active campaigns from /c/discover RSC and merges them with
        active Instagram campaigns from Content Rewards REST API.
        """
        by_id: Dict[str, Dict[str, Any]] = {}

        # 1. Featured active campaigns from /c/discover (includes top streamer & creator campaigns)
        for fc in self._fetch_discover_rsc_campaigns():
            cid = fc.get("id")
            if cid:
                by_id[cid] = fc

        # 2. Active Instagram campaigns via REST API
        cursor: Optional[str] = None
        for _page in range(max(1, int(max_pages))):
            params: Dict[str, Any] = {
                "limit": max(1, min(100, int(limit))),
                "status": "active",
                "platforms": "instagram",
            }
            if cursor:
                params["cursor"] = cursor
            try:
                r = self._api_request("GET", "/campaign/campaigns", params=params, timeout=20, auth=False, retry_on_401=False)
                if r.status_code != 200:
                    break
                payload = r.json()
                items = payload.get("data") if isinstance(payload, dict) else []
                if not isinstance(items, list) or not items:
                    break
                for raw in items:
                    if not isinstance(raw, dict):
                        continue
                    norm = _normalize_campaign_from_api(raw)
                    cid = norm["id"]
                    if not cid:
                        continue
                    if cid in by_id:
                        disc = by_id[cid]
                        merged = dict(norm)
                        merged["featured_on_discover"] = True
                        if not merged.get("organization_name") and disc.get("organization_name"):
                            merged["organization_name"] = disc["organization_name"]
                        if not merged.get("thumbnail_url") and disc.get("thumbnail_url"):
                            merged["thumbnail_url"] = disc["thumbnail_url"]
                        if not merged.get("categories") and disc.get("categories"):
                            merged["categories"] = disc["categories"]
                        # Preserve /c/discover tiered/geo CPM rate when REST payoutModel returns 0
                        if (
                            str(merged.get("type") or "cpm").lower() == "cpm"
                            and float(merged.get("instagram_rate_usd") or 0.0) <= 0.0
                            and float(disc.get("instagram_rate_usd") or 0.0) > 0.0
                        ):
                            merged["instagram_rate_usd"] = disc["instagram_rate_usd"]
                            merged["instagram_rate_cents"] = disc["instagram_rate_cents"]
                        by_id[cid] = merged
                    else:
                        by_id[cid] = norm
                pag = payload.get("pagination") if isinstance(payload, dict) else {}
                next_cur = pag.get("nextCursor") if isinstance(pag, dict) else None
                if not next_cur:
                    break
                cursor = str(next_cur)
            except Exception as e:
                logger.warning(f"REST campaign listing failed: {e}")
                break

        return list(by_id.values())

    def fetch_campaign_detail(self, campaign_id: str) -> Dict[str, Any]:
        """Fetches full campaign config, authed requirements/disclaimer (if connected), and RSC metadata."""
        cid = str(campaign_id or "").strip()
        if not cid:
            raise ValueError("Missing campaign_id")

        detail: Dict[str, Any] = {
            "id": cid,
            "campaign": {},
            "requirements": [],
            "requirements_raw": None,
            "has_authed_requirements": False,
            "disclaimer": None,
            "reference_materials": [],
            "description": "",
            "external_brief_urls": [],
        }

        # 1. Public REST detail
        try:
            r = self._api_request("GET", f"/campaign/campaigns/{cid}", timeout=15, auth=False, retry_on_401=False)
            if r.status_code == 200:
                data = (r.json() or {}).get("data") or {}
                if isinstance(data, dict):
                    detail["campaign"] = _normalize_campaign_from_api(data)
                    detail["description"] = detail["campaign"]["description"]
        except Exception as e:
            logger.debug(f"Campaign REST detail failed for {cid}: {e}")

        # 2. Authenticated /requirements & /disclaimers/live
        if self.cookies:
            try:
                rr = self._api_request("GET", f"/campaign/campaigns/{cid}/requirements", timeout=12, auth=True, retry_on_401=True)
                if rr.status_code == 200:
                    rdata = (rr.json() or {}).get("data")
                    detail["requirements_raw"] = rdata
                    detail["has_authed_requirements"] = True
                    if isinstance(rdata, dict):
                        for key in ("contentRules", "creatorRequirements", "requirements", "rules"):
                            val = rdata.get(key)
                            if isinstance(val, list):
                                detail["requirements"].extend(val)
                        refs = rdata.get("references") or rdata.get("referenceMaterials") or []
                        if isinstance(refs, list):
                            detail["reference_materials"].extend(refs)
                    elif isinstance(rdata, list):
                        detail["requirements"].extend(rdata)
            except Exception as e:
                logger.debug(f"Authed requirements fetch failed for {cid}: {e}")

            try:
                dr = self._api_request("GET", f"/campaign/campaigns/{cid}/disclaimers/live", timeout=10, auth=True, retry_on_401=False)
                if dr.status_code == 200:
                    detail["disclaimer"] = (dr.json() or {}).get("data")
            except Exception:
                pass

        # 3. Public RSC page for referenceMaterials / extended description / brief URLs
        # IMPORTANT: Do NOT include metrics.topClips as reference materials (those belong to other clippers!)
        try:
            pr = requests.get(f"{CR_ORIGIN}/c/campaigns/{cid}", timeout=18, headers={"User-Agent": _DEFAULT_UA})
            if pr.status_code == 200:
                big = _extract_rsc_chunks(pr.text)
                pos = big.find('"organizationName":')
                if pos != -1:
                    decoder = json.JSONDecoder()
                    cur = pos
                    for _ in range(18):
                        cur = big.rfind("{", 0, cur)
                        if cur < 0:
                            break
                        try:
                            cand, _ = decoder.raw_decode(big, cur)
                            if isinstance(cand, dict) and cand.get("id") == cid:
                                if not detail["description"] and cand.get("description"):
                                    detail["description"] = str(cand["description"])
                                refs = cand.get("referenceMaterials") or []
                                if isinstance(refs, list):
                                    detail["reference_materials"].extend(refs)
                                if not detail["campaign"]:
                                    detail["campaign"] = _normalize_campaign_from_api(cand)
                                break
                        except Exception:
                            continue
        except Exception as e:
            logger.debug(f"Campaign RSC detail failed for {cid}: {e}")

        # Extract external brief links from description + requirements text
        blob = detail["description"] + "\n" + json.dumps(detail["requirements"], ensure_ascii=False)
        urls = sorted(set(re.findall(r"https?://[^\s\"'<>\\)]+", blob)))
        brief_urls = [
            u.rstrip(".,;:")
            for u in urls
            if any(
                hint in u.lower()
                for hint in (
                    "whop.site/brief",
                    "notion.site",
                    "notion.so",
                    "docs.google.com/document",
                    "brief/",
                    "guidelines",
                    "rules",
                )
            )
            and "discord." not in u.lower()
        ]
        detail["external_brief_urls"] = brief_urls[:5]
        return detail

    def join_campaign(self, campaign_id: str) -> Dict[str, Any]:
        cid = str(campaign_id or "").strip()
        if not cid:
            return {"joined": False, "error": "Missing campaign_id"}
        if not self.cookies:
            return {"joined": False, "error": "Whop session not connected"}
        try:
            r = self._api_request("POST", f"/campaign/campaigns/{cid}/join", timeout=15, auth=True, retry_on_401=True)
            txt = r.text or ""
            if r.status_code in (200, 201, 204):
                return {"joined": True, "status_code": r.status_code}
            if r.status_code == 409 or "already" in txt.lower():
                return {"joined": True, "already_joined": True, "status_code": r.status_code}
            if r.status_code == 401:
                return {"joined": False, "error": "session_expired", "status_code": 401}
            if r.status_code in (404, 405):
                # Fallback via Next.js Server Action `joinCampaignAction`
                action_hash = self._discover_server_action_hash("joinCampaignAction", f"{CR_ORIGIN}/c/campaigns/{cid}")
                if action_hash:
                    s = self._build_requests_session()
                    ar = s.post(
                        f"{CR_ORIGIN}/c/campaigns/{cid}",
                        data=json.dumps([cid]),
                        headers={
                            "Accept": "text/x-component",
                            "Content-Type": "text/plain;charset=UTF-8",
                            "Next-Action": action_hash,
                            "Origin": CR_ORIGIN,
                            "Referer": f"{CR_ORIGIN}/c/campaigns/{cid}",
                        },
                        timeout=15,
                    )
                    if ar.status_code == 200 and '"success":true' in (ar.text or "").lower():
                        return {"joined": True, "via": "server_action"}
            return {"joined": False, "status_code": r.status_code, "error": txt[:200]}
        except Exception as e:
            return {"joined": False, "error": str(e)[:200]}

    def confirm_disclaimer_if_needed(self, campaign_id: str) -> bool:
        cid = str(campaign_id or "").strip()
        if not cid or not self.cookies:
            return False
        try:
            dr = self._api_request("GET", f"/campaign/campaigns/{cid}/disclaimers/live", timeout=10, auth=True, retry_on_401=False)
            if dr.status_code != 200:
                return False
            data = (dr.json() or {}).get("data")
            if not isinstance(data, dict):
                return False
            ver = data.get("version")
            confirmed_ver = data.get("confirmedVersion")
            if ver is not None and str(ver) != str(confirmed_ver):
                cr = self._api_request(
                    "POST",
                    f"/campaign/campaigns/{cid}/disclaimers/{ver}/confirmation",
                    timeout=10,
                    auth=True,
                    retry_on_401=False,
                )
                if cr.status_code in (200, 201, 204):
                    return True
                if cr.status_code in (404, 405):
                    cr2 = self._api_request(
                        "POST",
                        f"/campaign/campaigns/{cid}/requirements/confirm",
                        json_body={"version": ver},
                        timeout=10,
                        auth=True,
                        retry_on_401=False,
                    )
                    return cr2.status_code in (200, 201, 204)
        except Exception:
            pass
        return False

    def submit_reel(
        self,
        campaign_id: str,
        reel_url: str,
        platform: str = "instagram",
        campaign_title: str = "",
        payout_rate: float = 0.0,
        clip_id: str = "",
        filename: str = "",
        source_url: str = "",
    ) -> Dict[str, Any]:
        cid = str(campaign_id or "").strip()
        clean_url = str(reel_url or "").strip()
        if not cid:
            return {"status": "failed", "success": False, "retryable": False, "error": "Missing campaign_id"}
        if not re.match(r"^https?://(?:www\.)?instagram\.com/(?:reel|p)/[A-Za-z0-9_\-]+/?", clean_url):
            return {
                "status": "failed",
                "success": False,
                "retryable": False,
                "error": f"Invalid Instagram Reel/Post permalink: {clean_url}",
            }

        if not self.cookies:
            return {
                "status": "session_expired",
                "success": False,
                "retryable": False,
                "error": "Whop session not connected — reconnect in dashboard.",
            }

        # Ensure joined & disclaimer acknowledged before submitting
        self.join_campaign(cid)
        self.confirm_disclaimer_if_needed(cid)

        try:
            r = self._api_request(
                "POST",
                "/submission/submissions",
                json_body={"campaignId": cid, "url": clean_url},
                timeout=30,
                auth=True,
                retry_on_401=True,
            )
            status_code = r.status_code
            try:
                body = r.json()
            except Exception:
                body = {"raw": (r.text or "")[:300]}

            err_obj = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {}
            err_code = str(err_obj.get("code") or (body.get("code") if isinstance(body, dict) else "") or "").upper()
            err_msg = str(err_obj.get("message") or (body.get("message") if isinstance(body, dict) else "") or r.text or "")[:300]

            if status_code in (200, 201) and (not isinstance(body, dict) or body.get("success", True)):
                sub_data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
                sub_id = str((sub_data or {}).get("id") or "")
                entry = {
                    "timestamp": int(time.time()),
                    "campaign_id": cid,
                    "post_url": clean_url,
                    "platform": platform,
                    "account_id": _resolve_active_clipping_account_id(),
                    "status": "submitted_to_whop",
                    "whop_submission_id": sub_id,
                    "campaign": {"title": campaign_title or "", "currency": "usd"},
                    "payout_rate": float(payout_rate or 0.0),
                    "clip_id": clip_id,
                    "filename": filename,
                    "source_url": source_url,
                    "note": "Auto-submitted via Content Rewards REST API.",
                }
                self._record_submission(entry)
                whop_used_tracker.whop_used_tracker.mark_video_as_used(
                    filename=filename or f"reel_{sub_id or int(time.time())}.mp4",
                    source_url=source_url,
                    campaign_id=cid,
                    instagram_url=clean_url,
                    whop_submission_id=sub_id,
                    details={"whop_status": "submitted_to_whop", "clip_id": clip_id},
                )
                return {
                    "status": "submitted_to_whop",
                    "success": True,
                    "submission_id": sub_id,
                    "retryable": False,
                    "post_url": clean_url,
                    "campaign_id": cid,
                }

            low_msg = err_msg.lower()
            if status_code == 409 or "already submitted" in low_msg or "duplicate" in low_msg:
                entry = {
                    "timestamp": int(time.time()),
                    "campaign_id": cid,
                    "post_url": clean_url,
                    "platform": platform,
                    "account_id": _resolve_active_clipping_account_id(),
                    "status": "submitted_to_whop",
                    "campaign": {"title": campaign_title or "", "currency": "usd"},
                    "payout_rate": float(payout_rate or 0.0),
                    "note": "Already submitted on Whop.",
                }
                self._record_submission(entry)
                return {
                    "status": "submitted_to_whop",
                    "success": True,
                    "already_submitted": True,
                    "retryable": False,
                    "post_url": clean_url,
                    "campaign_id": cid,
                }

            if status_code == 401:
                self._record_submission({
                    "timestamp": int(time.time()),
                    "campaign_id": cid,
                    "post_url": clean_url,
                    "platform": platform,
                    "account_id": _resolve_active_clipping_account_id(),
                    "status": "session_expired",
                    "campaign": {"title": campaign_title or "", "currency": "usd"},
                    "payout_rate": float(payout_rate or 0.0),
                    "clip_id": clip_id,
                    "filename": filename,
                    "source_url": source_url,
                    "error": "Whop session expired — reconnect in dashboard.",
                    "account_link_required": False,
                })
                return {
                    "status": "session_expired",
                    "success": False,
                    "retryable": False,
                    "account_link_required": False,
                    "error": "Whop session expired — reconnect in dashboard.",
                }

            account_link_required = any(
                k in low_msg
                for k in (
                    "don't have a linked",
                    "not one of your linked",
                    "sign in again on @",
                    "re-link it in settings",
                    "link one in settings",
                    "oauth",
                )
            )
            retryable = (
                (not account_link_required)
                and (
                    status_code in (408, 425, 429, 500, 502, 503, 504)
                    or err_code in ("TIMEOUT", "NETWORK_ERROR", "PUBLISH_TIME_UNCONFIRMED", "RATE_LIMITED")
                    or any(k in low_msg for k in ("try again", "timed out", "publish time", "not found yet", "processing", "temporarily"))
                )
            )
            sub_status = "retryable_error" if retryable else "failed"
            self._record_submission({
                "timestamp": int(time.time()),
                "campaign_id": cid,
                "post_url": clean_url,
                "platform": platform,
                "account_id": _resolve_active_clipping_account_id(),
                "status": sub_status,
                "campaign": {"title": campaign_title or "", "currency": "usd"},
                "payout_rate": float(payout_rate or 0.0),
                "clip_id": clip_id,
                "filename": filename,
                "source_url": source_url,
                "error": err_msg,
                "error_code": err_code,
                "status_code": status_code,
                "account_link_required": account_link_required,
            })
            if account_link_required:
                try:
                    self.verify_session(auto_refresh=False)
                except Exception:
                    pass
            return {
                "status": sub_status,
                "success": False,
                "retryable": retryable,
                "account_link_required": account_link_required,
                "status_code": status_code,
                "error_code": err_code,
                "error": err_msg,
            }
        except (requests.Timeout, requests.ConnectionError) as e:
            return {
                "status": "retryable_error",
                "success": False,
                "retryable": True,
                "error": str(e)[:200],
            }
        except Exception as e:
            return {
                "status": "failed",
                "success": False,
                "retryable": False,
                "error": str(e)[:200],
            }

    def _get_local_submissions(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.submissions_file):
            return []
        try:
            with open(self.submissions_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _record_submission(self, entry: Dict[str, Any]) -> None:
        with _SESSION_LOCK:
            subs = self._get_local_submissions()
            norm_url = whop_used_tracker._normalize_url(entry.get("post_url") or "")
            updated = False
            for s in subs:
                if not isinstance(s, dict):
                    continue
                if norm_url and whop_used_tracker._normalize_url(s.get("post_url") or "") == norm_url:
                    s.update({k: v for k, v in entry.items() if v not in (None, "")})
                    updated = True
                    break
            if not updated:
                subs.append(entry)
            subs.sort(key=lambda x: int(x.get("timestamp") or 0), reverse=True)
            _atomic_write_json(self.submissions_file, subs[:300])

    def get_submissions(self, sync_live: bool = True) -> List[Dict[str, Any]]:
        local_subs = self._get_local_submissions()
        if sync_live and self.cookies:
            try:
                r = self._api_request("GET", "/submission/submissions", params={"limit": 100}, timeout=15, auth=True, retry_on_401=True)
                if r.status_code == 200:
                    payload = r.json()
                    items = payload.get("data") if isinstance(payload, dict) else []
                    if isinstance(items, list):
                        by_url: Dict[str, Dict[str, Any]] = {}
                        for ls in local_subs:
                            if isinstance(ls, dict):
                                k = whop_used_tracker._normalize_url(ls.get("post_url") or "")
                                if k:
                                    by_url[k] = dict(ls)
                        for raw in items:
                            if not isinstance(raw, dict):
                                continue
                            smp = raw.get("socialMediaPost") if isinstance(raw.get("socialMediaPost"), dict) else {}
                            post_url = str(smp.get("postUrl") or raw.get("postUrl") or raw.get("url") or "").strip()
                            k = whop_used_tracker._normalize_url(post_url)
                            views = int(smp.get("views") or raw.get("totalViews") or raw.get("views") or 0)
                            earn_cents = int(raw.get("payoutCents") or raw.get("earningsCents") or 0)
                            camp_obj = raw.get("campaign") if isinstance(raw.get("campaign"), dict) else {}
                            rec = by_url.get(k, {})
                            parsed_ts = _parse_iso_ts(raw.get("createdAt") or smp.get("postedAt"))
                            cpm_terms = raw.get("cpmTerms") if isinstance(raw.get("cpmTerms"), dict) else {}
                            rate_val = _normalize_payout_usd(cpm_terms.get("rateCents")) if cpm_terms.get("rateCents") else float(rec.get("payout_rate") or 0.0)
                            rec.update({
                                "whop_submission_id": str(raw.get("id") or rec.get("whop_submission_id") or ""),
                                "campaign_id": str(raw.get("campaignId") or camp_obj.get("id") or rec.get("campaign_id") or ""),
                                "post_url": post_url or rec.get("post_url") or "",
                                "platform": str(smp.get("platform") or raw.get("platform") or rec.get("platform") or "instagram").lower(),
                                "status": str(raw.get("reviewStatus") or raw.get("status") or rec.get("status") or "pending").lower(),
                                "views": views,
                                "earnings_usd": _normalize_payout_usd(earn_cents),
                                "payout_rate": rate_val,
                                "error": "",
                                "campaign": {
                                    "title": str(
                                        raw.get("campaignName")
                                        or camp_obj.get("name")
                                        or camp_obj.get("title")
                                        or (rec.get("campaign") or {}).get("title")
                                        or ""
                                    ),
                                    "currency": "usd",
                                },
                            })
                            if parsed_ts > 0:
                                rec["timestamp"] = parsed_ts
                            elif not rec.get("timestamp"):
                                rec["timestamp"] = int(time.time())
                            if k:
                                by_url[k] = rec
                        merged = list(by_url.values())
                        merged.sort(key=lambda x: int(x.get("timestamp") or 0), reverse=True)
                        with _SESSION_LOCK:
                            _atomic_write_json(self.submissions_file, merged[:300])
                        return merged
            except Exception as e:
                logger.debug(f"Live submissions sync skipped: {e}")

        local_subs.sort(key=lambda x: int(x.get("timestamp") or 0), reverse=True)
        return local_subs

    def remove_submission(self, post_url: str) -> bool:
        norm = whop_used_tracker._normalize_url(post_url)
        if not norm:
            return False
        with _SESSION_LOCK:
            subs = self._get_local_submissions()
            new_subs = [s for s in subs if whop_used_tracker._normalize_url(s.get("post_url") or "") != norm]
            if len(new_subs) != len(subs):
                _atomic_write_json(self.submissions_file, new_subs)
                return True
        return False


whop_client = WhopCreatorClient()
