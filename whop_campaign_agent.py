"""
Whop Content Rewards - Autonomous Campaign Discovery, Deep Policy/Rule Auditor,
Single-Active-Campaign Engine, Source Resolver & Post-Publish Auto-Submit Retrier.
Python 3.10+ compatible.
"""

import concurrent.futures
import html as html_lib
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

import account_store
import config
import supoclip_agent
import whop_client
import whop_used_tracker

logger = logging.getLogger("whop_campaign_agent")

BASE_DIR = config.BASE_DIR
def _whop_dir() -> str:
    d = os.path.join(config.get_data_dir(), "whop")
    os.makedirs(d, exist_ok=True)
    return d
WHOP_CONFIG_FILE = os.path.join(_whop_dir(), "whop_agent_config.json")
WHOP_STATE_FILE = os.path.join(_whop_dir(), "whop_agent_state.json")
WHOP_RULES_CACHE_FILE = os.path.join(_whop_dir(), "whop_rules_cache.json")
def _get_target_account(cfg: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    c = cfg or {}
    tid = str(c.get("target_account_id") or "").strip()
    if tid:
        acc = account_store.get_account(tid, include_secrets=False)
        if acc:
            return acc
    return account_store.get_first_account_by_mode("clipping", include_secrets=False)

_AGENT_LOCK = threading.RLock()
_AUTOPILOT_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
_GEMINI_SEM = threading.Semaphore(2)
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# HARD BLOCK: pornography / adult / NSFW / cam-site / OnlyFans / 18+ explicit
# NOTE: Intentionally does NOT block gambling, casino, poker, blackjack, betting, or trading.
_ADULT_NSFW_RE = re.compile(
    r"\b("
    r"porn[a-z]*|xvideos|xnxx|xhamster|redtube|brazzers|bangbros|brandi\s*love|"
    r"nsfw|xxx|hentai|onlyfans|fansly|manyvids|chaturbate|stripchat|stripper|playboy|"
    r"cam\s*(?:girl|girls|model|models|site|sites|show|shows)|camsite|yourfavcamsite|"
    r"sinparty|livegirls|hotgirls|hotmodels|escort|escorts|"
    r"erotic|erotica|fetish|bdsm|strip\s*club|nudity|nude[s]?|nude\s*model|"
    r"adult\s*(?:star|actress|actor|model|entertainer|content|site|platform|video|industry)|"
    r"sex\s*(?:work|worker|tape|chat|cam)|18\+\s*(?:only|adult|cam|models?|content)|explicit\s*adult"
    r")\b",
    re.IGNORECASE,
)

# UGC-only / non-clipping campaign title fallback
_UGC_ONLY_TITLE_RE = re.compile(r"\b(?:only\s+ugc|ugc\s+only|face\s+ugc)\b", re.IGNORECASE)

# Non-English-only campaign filter
_NON_ENGLISH_TITLE_RE = re.compile(
    r"(\[non[\s\-]?english\]|en\s+fran[cç]ais|france\b|عربي|arabic|espa[nñ]ol|"
    r"por\s+cada\s+1000|kliping\s+kampanja|hablando|portugu[eê]s|deutsch|russian|русск|"
    r"italiano|polski|t[uü]rk[cç]e|hindi|bahasa|korean|japanese|chinese|mandarin)",
    re.IGNORECASE,
)

# Slideshow / photo carousel only (cannot be served by video clipper)
_SLIDESHOW_ONLY_RE = re.compile(r"\[\s*slideshows?\s*\]|\bslideshows?\s+only\b|\bphoto\s+carousels?\s+only\b", re.IGNORECASE)

# Account-exclusivity / new-account / archive-required hard reject patterns
_NEW_OR_DEDICATED_ACCOUNT_RE = re.compile(
    r"("
    r"(?:must|required\s+to|need\s+to|have\s+to|only)\s+(?:use|be|make|create|post\s+from|post\s+on)\s+(?:a\s+)?(?:brand[\s\-]?new|new|fresh|dedicated)\s+(?:ig|instagram|tiktok|social|clipping)?\s*(?:account|page|profile)|"
    r"(?:brand[\s\-]?new|fresh|dedicated)\s+(?:ig|instagram|tiktok|social|clipping)?\s*(?:account|page|profile)\s+(?:is\s+)?(?:required|mandatory|only)|"
    r"(?:account|page|profile)\s+must\s+(?:be\s+)?(?:brand[\s\-]?new|fresh|dedicated)|"
    r"dedicated\s+(?:account|page|profile|channel)\s+(?:only|for\s+this|solely|exclusively)|"
    r"only\s+post\s+(?:this|our|clips?\s+from\s+this|content\s+from\s+this)\s+(?:campaign|brand|creator|streamer)|"
    r"(?:cannot|can't|do\s+not|don't|never)\s+post\s+(?:any\s+)?other\s+(?:content|campaigns?|creators?|videos?)|"
    r"no\s+other\s+(?:campaigns?|creators?|content)\s+(?:allowed\s+)?on\s+(?:the\s+)?(?:same\s+)?account|"
    r"(?:archive|delete|remove)\s+(?:all\s+)?(?:your\s+)?(?:existing|old|previous)\s+(?:posts?|videos?|reels?)|"
    r"must\s+change\s+(?:your\s+)?(?:profile\s+picture|pfp|bio|username)\s+to"
    r")",
    re.IGNORECASE,
)

# Agency promo handles to NEVER treat as clippable creator source channels
_AGENCY_PROMO_HANDLES = {
    "reachclipping",
    "contentrewards",
    "clipfarm",
    "clip-farm",
    "whop",
    "clippedin",
    "contentrewardspartner",
}


def _atomic_write_json(path: str, data: Any) -> None:
    abs_path = os.path.abspath(path)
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


def _load_gemini_key() -> str:
    env_k = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_k:
        return env_k
    env_path = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for raw in f:
                    ln = raw.strip()
                    if ln.startswith("GEMINI_API_KEY="):
                        val = ln.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            return val
        except Exception:
            pass
    return ""


def _default_config() -> Dict[str, Any]:
    return {
        "autopilot_enabled": True,
        "execution_mode": "local",
        "target_account_id": "",
        "min_cpm_usd": 0.50,
        "max_budget_spent_pct": 94.0,
        "allow_pool_campaigns": True,
        "allow_application_campaigns": False,
        "block_adult_nsfw": True,  # Always enforced regardless
        "require_mixed_account_allowed": True,  # Always enforced regardless
        "live_watch_seconds": 360,
        "campaign_refresh_interval_sec": 3600,
        "clip_batch_size": 5,
        "clip_duration": 30,
        "layout": "blur_gaming",
        "extra_hashtags": "",
        "pinned_campaign_id": None,
        "blacklisted_campaign_ids": [],
        "account_followers": 0,
    }


def load_config() -> Dict[str, Any]:
    with _AGENT_LOCK:
        cfg = _default_config()
        if os.path.exists(WHOP_CONFIG_FILE):
            try:
                with open(WHOP_CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    cfg.update(data)
            except Exception:
                pass
        cfg["block_adult_nsfw"] = True
        cfg["require_mixed_account_allowed"] = True
        if not isinstance(cfg.get("blacklisted_campaign_ids"), list):
            cfg["blacklisted_campaign_ids"] = []
        cfg["min_cpm_usd"] = max(0.0, float(cfg.get("min_cpm_usd") or 0.0))
        cfg["max_budget_spent_pct"] = max(10.0, min(99.5, float(cfg.get("max_budget_spent_pct") or 94.0)))
        cfg["live_watch_seconds"] = max(60, min(360, int(cfg.get("live_watch_seconds") or 360)))
        cfg["clip_batch_size"] = max(1, min(10, int(cfg.get("clip_batch_size") or 5)))
        cfg["clip_duration"] = max(15, min(60, int(cfg.get("clip_duration") or 30)))
        return cfg


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    with _AGENT_LOCK:
        merged = _default_config()
        if isinstance(cfg, dict):
            merged.update(cfg)
        merged["block_adult_nsfw"] = True
        merged["require_mixed_account_allowed"] = True
        _atomic_write_json(WHOP_CONFIG_FILE, merged)
        return merged


def _default_state() -> Dict[str, Any]:
    return {
        "active_campaign_id": None,
        "active_campaign_selected_at": 0,
        "last_campaigns_refresh_at": 0,
        "consecutive_empty_cycles": 0,
        "campaigns": [],
        "pending_submission_retries": [],
        "recent_submissions": [],
        "clipping_progress": {
            "is_clipping": False,
            "stage": "idle",
            "detail": "",
            "campaign_id": None,
            "campaign_title": "",
            "source_url": "",
            "batch_done": 0,
            "batch_target": 5,
            "started_at": 0,
            "last_error": None,
        },
        "last_cycle_at": 0,
        "last_cycle_result": None,
    }


def load_state() -> Dict[str, Any]:
    with _AGENT_LOCK:
        st = _default_state()
        if os.path.exists(WHOP_STATE_FILE):
            try:
                with open(WHOP_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    st.update(data)
            except Exception:
                pass
        if not isinstance(st.get("campaigns"), list):
            st["campaigns"] = []
        if not isinstance(st.get("pending_submission_retries"), list):
            st["pending_submission_retries"] = []
        if not isinstance(st.get("recent_submissions"), list):
            st["recent_submissions"] = []
        if not isinstance(st.get("clipping_progress"), dict):
            st["clipping_progress"] = _default_state()["clipping_progress"]
        return st


def save_state(st: Dict[str, Any]) -> None:
    with _AGENT_LOCK:
        _atomic_write_json(WHOP_STATE_FILE, st)


def _load_rules_cache() -> Dict[str, Any]:
    with _AGENT_LOCK:
        if not os.path.exists(WHOP_RULES_CACHE_FILE):
            return {}
        try:
            with open(WHOP_RULES_CACHE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}


def _save_rules_cache(cache: Dict[str, Any]) -> None:
    with _AGENT_LOCK:
        # Keep bounded
        if len(cache) > 400:
            items = sorted(cache.items(), key=lambda kv: int((kv[1] or {}).get("cached_at") or 0), reverse=True)[:300]
            cache = dict(items)
        _atomic_write_json(WHOP_RULES_CACHE_FILE, cache)


def is_whop_agent_mode_active() -> bool:
    """Returns True when the Whop Clipping Agent autopilot mode is active."""
    if os.path.exists(WHOP_CONFIG_FILE):
        cfg = load_config()
        return bool(cfg.get("autopilot_enabled", True))
    return False


def _is_safe_public_url(url: str) -> bool:
    """SSRF guard: allows only public http/https hostnames (blocks loopback, private, link-local IPs)."""
    try:
        parsed = urlparse(str(url or "").strip())
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").strip().lower()
        if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            return False
        if host.endswith(".local") or host.endswith(".internal"):
            return False
        infos = socket.getaddrinfo(host, None)
        if not infos:
            return False
        for info in infos:
            ip_str = info[4][0]
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                return False
        return True
    except Exception:
        return False


def _strip_html_to_text(raw_html: str) -> str:
    txt = re.sub(r"<script[^>]*>.*?</script>|<style[^>]*>.*?</style>|<noscript[^>]*>.*?</noscript>", " ", raw_html, flags=re.S | re.I)
    txt = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h[1-6]>|</tr>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html_lib.unescape(txt)
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n", txt)
    return txt.strip()


def _extract_source_urls_from_text(text: str) -> Tuple[List[Dict[str, str]], List[str], List[str]]:
    """Extracts Twitch/YouTube/Kick channels, VOD URLs (with ?t= offsets), and official direct MP4 URLs."""
    channels: List[Dict[str, str]] = []
    vod_urls: List[str] = []
    direct_videos: List[str] = []
    seen_ch = set()
    seen_vod = set()
    seen_vid = set()

    if not text:
        return channels, vod_urls, direct_videos

    all_urls = re.findall(r"https?://[^\s\"'<>\\)]+", text)
    for raw_u in all_urls:
        u = raw_u.rstrip(".,;:!?]")
        low = u.lower()
        try:
            parsed = urlparse(u)
            host = (parsed.hostname or "").lower()
            path = (parsed.path or "").strip("/")
        except Exception:
            continue

        # Skip discord / agency social promo links
        if any(bad in host for bad in ("discord.gg", "discord.com", "instagram.com", "tiktok.com", "twitter.com", "x.com", "facebook.com")):
            continue

        # Direct MP4/video asset URLs (official CDN assets)
        if re.search(r"\.(?:mp4|mov|mkv|webm)(?:\?|$)", low):
            if "thumb" not in low and u not in seen_vid:
                seen_vid.add(u)
                direct_videos.append(u)
            continue

        # Twitch VOD URLs (preserve ?t=)
        if "twitch.tv" in host and "/videos/" in low:
            if u not in seen_vod:
                seen_vod.add(u)
                vod_urls.append(u)
            continue

        # Twitch Channel URLs
        if "twitch.tv" in host and path and "/" not in path:
            handle = path.lower()
            if handle not in _AGENCY_PROMO_HANDLES and handle not in ("videos", "directory", "downloads", "jobs", "settings"):
                key = ("twitch", handle)
                if key not in seen_ch:
                    seen_ch.add(key)
                    channels.append({"platform": "twitch", "handle_or_url": f"https://www.twitch.tv/{handle}"})
            continue

        # YouTube Video / Shorts / Live URLs
        if ("youtube.com" in host and ("/watch" in low or "/live/" in low)) or "youtu.be" in host:
            if u not in seen_vod:
                seen_vod.add(u)
                vod_urls.append(u)
            continue

        # YouTube Channel URLs (skip clipping agency handles)
        if "youtube.com" in host and (path.startswith("@") or path.startswith("channel/") or path.startswith("c/")):
            h_clean = path.lstrip("@").split("/")[0].lower()
            if h_clean not in _AGENCY_PROMO_HANDLES and ("clipping" not in h_clean):
                key = ("youtube", u)
                if key not in seen_ch:
                    seen_ch.add(key)
                    channels.append({"platform": "youtube", "handle_or_url": u})
            continue

        # Kick channel / VOD URLs
        if "kick.com" in host and path:
            if "/video/" in low:
                if u not in seen_vod:
                    seen_vod.add(u)
                    vod_urls.append(u)
            else:
                handle = path.split("/")[0].lower()
                if handle not in _AGENCY_PROMO_HANDLES and handle not in ("browse", "categories", "terms", "privacy"):
                    key = ("kick", handle)
                    if key not in seen_ch:
                        seen_ch.add(key)
                        channels.append({"platform": "kick", "handle_or_url": f"https://kick.com/{handle}"})

    # Textual mentions like "on twitch @Irubyana" or "twitch: irubyana"
    for m in re.finditer(r"(?:on\s+)?twitch(?:\s+channel|\s+vods?|\s*[:\-])?\s+@([A-Za-z0-9_]{3,30})", text, re.I):
        h = m.group(1).lower()
        if h not in _AGENCY_PROMO_HANDLES and ("twitch", h) not in seen_ch:
            seen_ch.add(("twitch", h))
            channels.append({"platform": "twitch", "handle_or_url": f"https://www.twitch.tv/{h}"})

    for m in re.finditer(r"(?:on\s+)?kick(?:\s+channel|\s*[:\-])?\s+@([A-Za-z0-9_]{3,30})", text, re.I):
        h = m.group(1).lower()
        if h not in _AGENCY_PROMO_HANDLES and ("kick", h) not in seen_ch:
            seen_ch.add(("kick", h))
            channels.append({"platform": "kick", "handle_or_url": f"https://kick.com/{h}"})

    return channels, vod_urls, direct_videos


def fetch_external_brief_text(url: str, timeout: int = 10, max_bytes: int = 200_000) -> Dict[str, Any]:
    """Fetches a linked campaign brief/rules page safely (SSRF-guarded)."""
    clean_url = str(url or "").strip()
    if "docs.google.com/document/d/" in clean_url and "/export" not in clean_url:
        m = re.search(r"/document/d/([A-Za-z0-9_\-]+)", clean_url)
        if m:
            clean_url = f"https://docs.google.com/document/d/{m.group(1)}/export?format=txt"

    if not _is_safe_public_url(clean_url):
        return {"url": clean_url, "ok": False, "text": "", "extracted_urls": [], "error": "Blocked unsafe URL"}

    try:
        r = requests.get(
            clean_url,
            timeout=timeout,
            headers={"User-Agent": _DEFAULT_UA},
            stream=True,
            allow_redirects=True,
        )
        if r.status_code != 200:
            return {"url": clean_url, "ok": False, "text": "", "extracted_urls": [], "error": f"HTTP {r.status_code}"}
        chunks: List[bytes] = []
        total = 0
        for chunk in r.iter_content(chunk_size=16384):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total >= max_bytes:
                break
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        ct = (r.headers.get("content-type") or "").lower()
        extracted_urls = sorted(set(re.findall(r"https?://[^\s\"'<>\\)]+", raw)))[:40]
        plain = raw if "text/plain" in ct else _strip_html_to_text(raw)
        return {
            "url": clean_url,
            "ok": True,
            "text": plain[:14000],
            "extracted_urls": extracted_urls,
            "error": None,
        }
    except Exception as e:
        return {"url": clean_url, "ok": False, "text": "", "extracted_urls": [], "error": str(e)[:120]}


def _extract_deterministic_tags_and_mentions(text: str) -> Tuple[List[str], List[str], int]:
    hashtags: List[str] = []
    seen_h = set()
    for m in re.findall(r"#[A-Za-z][A-Za-z0-9_]{1,35}", text or ""):
        low = m.lower()
        if low not in seen_h:
            seen_h.add(low)
            hashtags.append(m)

    mentions: List[str] = []
    seen_m = set()
    for m in re.finditer(r"(?:tag|mention|credit|@)\s*(@[A-Za-z0-9_.]{2,30})", text or "", re.I):
        tok = m.group(1)
        low = tok.lower()
        if low not in seen_m and low.lstrip("@") not in ("gmail", "yahoo", "outlook"):
            seen_m.add(low)
            mentions.append(tok)

    min_followers = 0
    m_fol = re.search(r"(?:minimum|at\s+least|min\.?)\s+([\d,]+)\s+followers", text or "", re.I)
    if m_fol:
        try:
            min_followers = int(m_fol.group(1).replace(",", ""))
        except Exception:
            min_followers = 0
    return hashtags[:10], mentions[:6], min_followers


def _audit_with_gemini(
    camp: Dict[str, Any],
    combined_text: str,
    extracted_urls: List[str],
) -> Optional[Dict[str, Any]]:
    gemini_key = _load_gemini_key()
    if not gemini_key:
        return None
    prompt = (
        "You are a strict compliance auditor for an automated Instagram Reels clipping account (the connected Instagram account).\n"
        "Analyze the campaign title, brand, description, requirements, and brief text below.\n"
        "CRITICAL POLICY RULES:\n"
        "1. Gambling, casino, poker, blackjack, sports betting, crypto, trading, gaming, podcasts, brands ARE ALLOWED.\n"
        "2. Pornography, adult content, NSFW, cam sites (e.g. SinParty, YourFavCamSite, Chaturbate), OnlyFans, Fansly, erotic/18+ content are STRICTLY FORBIDDEN (is_adult_or_nsfw=true).\n"
        "3. We run ONE existing mixed-content Instagram account (the connected Instagram account). If the campaign MANDATES a brand-new/fresh account, a dedicated single-brand/creator page, archiving/deleting existing posts, changing profile pic/bio/username exclusively for this campaign, OR forbids posting other creators/campaigns on the same account -> set requires_new_or_dedicated_account=true AND allows_existing_mixed_account=false.\n"
        "4. Note: OPTIONAL recommendations/tips like 'if you don't already have a page with 100+ followers, we strongly recommend creating a fresh/dedicated account' are NOT mandatory bans -> keep requires_new_or_dedicated_account=false and allows_existing_mixed_account=true. Only set requires_new_or_dedicated_account=true if the brief MANDATES a brand-new/dedicated account, archiving/deleting existing posts, or forbids posting other creators/campaigns.\n"
        "5. For source_channels/source_vod_urls, ONLY include official creator/brand footage sources (Twitch/YouTube/Kick channels or VODs with ?t= preserved). NEVER include the clipping agency's own promo accounts (like reachclipping, contentrewards, clipfarm) or Discord links.\n"
        "6. Set allow_hook_banner=false ONLY if rules explicitly forbid text overlays/banners/captions on the video.\n\n"
        f"Campaign Title: {camp.get('title')}\n"
        f"Brand/Org: {camp.get('organization_name')} ({camp.get('organization_handle')})\n"
        f"Categories: {camp.get('categories')}\n"
        f"URLs found in brief: {json.dumps(extracted_urls[:30])}\n"
        f"Combined Campaign Text:\n{combined_text[:12000]}\n\n"
        "Return strict JSON matching this exact schema:\n"
        "{"
        '"is_adult_or_nsfw": false, '
        '"requires_new_or_dedicated_account": false, '
        '"allows_existing_mixed_account": true, '
        '"account_rule_quote": "", '
        '"requires_original_filming_only": false, '
        '"is_non_english_only": false, '
        '"min_followers_required": 0, '
        '"required_hashtags": [], '
        '"required_mentions": [], '
        '"required_keywords": [], '
        '"forbidden_rules": [], '
        '"allow_hook_banner": true, '
        '"min_duration_sec": 15, '
        '"max_duration_sec": 60, '
        '"submission_window_minutes": 30, '
        '"source_channels": [{"platform": "twitch", "handle_or_url": ""}], '
        '"source_vod_urls": [], '
        '"source_direct_videos": [], '
        '"clip_style_notes": ""'
        "}"
    )
    try:
        url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-lite-latest:generateContent"
        r = None
        with _GEMINI_SEM:
            for attempt in range(2):
                r = requests.post(
                    url,
                    headers={"x-goog-api-key": gemini_key, "Content-Type": "application/json"},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
                    },
                    timeout=20,
                )
                if r.status_code == 429 and attempt == 0:
                    time.sleep(2.5)
                    continue
                break
        if r is None or r.status_code != 200:
            code = r.status_code if r is not None else "none"
            logger.info(f"Gemini audit HTTP {code} for {camp.get('id')}")
            return None
        txt = (((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [{}])[0].get("text", "")
        if not txt:
            return None
        parsed = json.loads(txt)
        return parsed if isinstance(parsed, dict) else None
    except Exception as e:
        logger.debug(f"Gemini campaign audit skipped for {camp.get('id')}: {e}")
        return None


def _is_non_clipping_campaign(camp: Dict[str, Any]) -> Optional[str]:
    cts = [str(x).strip().lower() for x in (camp.get("content_types") or []) if x]
    if cts and ("clipping" not in cts and "reposting" not in cts):
        return f"Not a video clipping campaign (content types: {', '.join(cts)})"
    title = str(camp.get("title") or "")
    if _UGC_ONLY_TITLE_RE.search(title) and "clipping" not in title.lower():
        return "UGC filming-only campaign (not video clipping)"
    return None


def _has_host_runnable_sources(rules: Dict[str, Any]) -> bool:
    """
    Returns True if the campaign has at least one footage source runnable natively on this host.
    On Linux without youtube_cookies.txt, YouTube sources cannot be downloaded so Twitch/Kick/direct MP4 are required.
    """
    yt_allowed = (os.name == "nt") or bool(supoclip_agent._cookie_file_path())
    for ch in (rules.get("source_channels") or []):
        plat = str(ch.get("platform") or "").lower()
        h = str(ch.get("handle_or_url") or "")
        if not h:
            continue
        if plat in ("twitch", "kick"):
            return True
        if plat == "youtube" and yt_allowed:
            return True
    for vu in (rules.get("source_vod_urls") or []):
        s = str(vu or "").lower()
        if not s:
            continue
        if ("youtube.com" in s or "youtu.be" in s) and not yt_allowed:
            continue
        return True
    for mp4 in (rules.get("source_direct_videos") or []):
        if mp4:
            return True
    return False


def _compute_qualification_score(camp: Dict[str, Any], rules: Dict[str, Any]) -> float:
    score = 0.0
    has_sources = bool(
        (rules.get("source_channels") or [])
        or (rules.get("source_vod_urls") or [])
        or (rules.get("source_direct_videos") or [])
    )
    if has_sources:
        score += 55.0
        if _has_host_runnable_sources(rules):
            score += 20.0

    if camp.get("featured_on_discover"):
        score += 15.0

    ctype = str(camp.get("type") or "cpm").lower()
    rate_usd = float(camp.get("instagram_rate_usd") or 0.0)
    if ctype == "pool":
        budget_usd = float(camp.get("budget_cents") or 0) / 100.0
        score += 22.0 if budget_usd >= 5000 else 12.0
    else:
        score += 25.0 * min(4.0, max(0.0, rate_usd))

    prog = max(0.0, min(100.0, float(camp.get("budget_progress_pct") or 0.0)))
    score += 20.0 * (1.0 - prog / 100.0)

    if camp.get("organization_verified"):
        score += 10.0

    cat_blob = " ".join(str(x) for x in (camp.get("categories") or []) + (camp.get("content_types") or [])).lower()
    title_low = str(camp.get("title") or "").lower()
    if any(k in cat_blob or k in title_low for k in ("streamer", "gaming", "twitch", "podcast", "kick", "clipping", "gta")):
        score += 12.0
    return round(score, 2)


def _merge_unique_str_list(base: List[str], extra: List[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for it in list(base or []) + list(extra or []):
        s = str(it or "").strip()
        if not s:
            continue
        k = s.lower()
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _merge_source_channels(base: List[Dict[str, str]], extra: List[Dict[str, str]]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    seen = set()
    for it in list(base or []) + list(extra or []):
        if not isinstance(it, dict):
            continue
        plat = str(it.get("platform") or "").strip().lower()
        h = str(it.get("handle_or_url") or "").strip()
        if plat not in ("twitch", "youtube", "kick") or not h:
            continue
        h_low = h.lower()
        if any(ag in h_low for ag in _AGENCY_PROMO_HANDLES):
            continue
        key = (plat, h_low.rstrip("/"))
        if key not in seen:
            seen.add(key)
            out.append({"platform": plat, "handle_or_url": h})
    return out


def audit_campaign_qualification(
    camp: Dict[str, Any],
    detail: Optional[Dict[str, Any]] = None,
    account_followers: int = 0,
    cfg: Optional[Dict[str, Any]] = None,
    use_cache: bool = True,
    fetch_briefs: bool = True,
    use_gemini: bool = True,
    rules_cache: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Deeply audits a single campaign against all hard gates (NSFW/porn, IG support,
    non-clipping UGC/slideshow/sound/logo, budget, English, new/dedicated account bans)
    plus optional Gemini brief analysis & source extraction.
    """
    c_cfg = cfg if isinstance(cfg, dict) else load_config()
    det = detail or {}
    merged_camp = dict(camp)
    det_c = det.get("campaign") if isinstance(det.get("campaign"), dict) else {}
    if det_c:
        for fk in ("content_types", "organization_name", "organization_handle", "payout_models", "categories", "thumbnail_url"):
            if det_c.get(fk) and not merged_camp.get(fk):
                merged_camp[fk] = det_c[fk]
        if det_c.get("organization_verified"):
            merged_camp["organization_verified"] = True
        if det_c.get("pre_approval"):
            merged_camp["pre_approval"] = True
        if det_c.get("requires_application"):
            merged_camp["requires_application"] = True
        if int(det_c.get("budget_cents") or 0) > 0:
            merged_camp["budget_cents"] = det_c["budget_cents"]
        if det_c.get("budget_progress_pct") is not None and float(det_c.get("budget_progress_pct") or 0.0) > 0:
            merged_camp["budget_progress_pct"] = det_c["budget_progress_pct"]
        if det_c.get("content_types"):
            merged_camp["content_types"] = det_c["content_types"]
        best_rate = max(float(camp.get("instagram_rate_usd") or 0.0), float(det_c.get("instagram_rate_usd") or 0.0))
        merged_camp["instagram_rate_usd"] = round(best_rate, 2)
        if best_rate > 0 and int(merged_camp.get("instagram_rate_cents") or 0) <= 0:
            merged_camp["instagram_rate_cents"] = int(round(best_rate * 100))

    cid = str(merged_camp.get("id") or "")
    has_authed_req = bool(det.get("has_authed_requirements"))
    cache_key = f"v3|{cid}|{merged_camp.get('updated_at', '')}|{int(has_authed_req)}"

    if use_cache and cid:
        with _AGENT_LOCK:
            cache = rules_cache if rules_cache is not None else _load_rules_cache()
            cached = cache.get(cache_key)
        if isinstance(cached, dict) and cached.get("rules"):
            rules = dict(cached["rules"])
            return _finalize_audit_verdict(merged_camp, rules, c_cfg, account_followers, cached_hit=True)

    desc = str(det.get("description") or merged_camp.get("description") or "")
    req_list = det.get("requirements") or []
    req_txt = "\n".join(json.dumps(x, ensure_ascii=False) if isinstance(x, (dict, list)) else str(x) for x in req_list)
    ref_mats = det.get("reference_materials") or []
    ref_urls = []
    for rm in ref_mats:
        if isinstance(rm, dict):
            u = str(rm.get("url") or rm.get("videoUrl") or rm.get("src") or "").strip()
            if u:
                ref_urls.append(u)
        elif isinstance(rm, str) and rm.startswith("http"):
            ref_urls.append(rm)

    brief_urls = list(det.get("external_brief_urls") or [])
    if not brief_urls:
        found_u = re.findall(r"https?://[^\s\"'<>\\)]+", desc)
        brief_urls = [
            u.rstrip(".,;:")
            for u in found_u
            if any(h in u.lower() for h in ("whop.site/brief", "notion.site", "docs.google.com/document", "brief/"))
            and "discord." not in u.lower()
        ][:3]

    brief_texts: List[str] = []
    brief_extracted_urls: List[str] = []
    if fetch_briefs:
        for bu in brief_urls[:2]:
            bf = fetch_external_brief_text(bu)
            if bf.get("ok") and bf.get("text"):
                brief_texts.append(f"--- External Brief ({bu}) ---\n{bf['text']}")
                brief_extracted_urls.extend(bf.get("extracted_urls") or [])

    combined_text = "\n\n".join(
        part for part in (
            f"Title: {merged_camp.get('title', '')}",
            f"Brand: {merged_camp.get('organization_name', '')} ({merged_camp.get('organization_handle', '')})",
            f"Categories: {', '.join(merged_camp.get('categories') or [])}",
            f"Description:\n{desc}",
            f"Requirements:\n{req_txt}" if req_txt else "",
            "\n\n".join(brief_texts),
        ) if part.strip()
    )

    # Extract official sources deterministically (never from other clippers' topClips!)
    det_channels, det_vods, det_direct = _extract_source_urls_from_text(
        combined_text + "\n" + "\n".join(ref_urls) + "\n" + "\n".join(brief_extracted_urls)
    )
    det_tags, det_mentions, det_min_fol = _extract_deterministic_tags_and_mentions(combined_text)

    # Deterministic NSFW / account / slideshow / language flags
    det_adult = bool(_ADULT_NSFW_RE.search(f"{merged_camp.get('title', '')} {merged_camp.get('organization_name', '')} {' '.join(merged_camp.get('categories') or [])} {combined_text}"))
    det_slideshow = bool(_SLIDESHOW_ONLY_RE.search(merged_camp.get("title", "")))
    det_non_en = bool(_NON_ENGLISH_TITLE_RE.search(merged_camp.get("title", "")))
    det_non_clip = bool(_is_non_clipping_campaign(merged_camp))
    m_acct = _NEW_OR_DEDICATED_ACCOUNT_RE.search(combined_text)
    det_dedicated = bool(m_acct)
    det_acct_quote = m_acct.group(0)[:200] if m_acct else ""

    rules: Dict[str, Any] = {
        "is_adult_or_nsfw": det_adult,
        "requires_new_or_dedicated_account": det_dedicated,
        "allows_existing_mixed_account": not det_dedicated,
        "account_rule_quote": det_acct_quote,
        "requires_original_filming_only": False,
        "is_non_english_only": det_non_en,
        "is_slideshow_only": det_slideshow,
        "min_followers_required": det_min_fol,
        "required_hashtags": det_tags,
        "required_mentions": det_mentions,
        "required_keywords": [],
        "forbidden_rules": [],
        "allow_hook_banner": not bool(re.search(r"(?:no|don'?t\s+add|forbid)\s+(?:text\s+overlays?|banners?|watermarks?)", combined_text, re.I)),
        "min_duration_sec": 15,
        "max_duration_sec": 60,
        "submission_window_minutes": 30,
        "source_channels": det_channels,
        "source_vod_urls": det_vods,
        "source_direct_videos": det_direct,
        "external_brief_urls": brief_urls,
        "clip_style_notes": "",
        "audited_by": "deterministic",
    }

    # Duration bounds regex fallback
    m_dur = re.search(r"\b(\d{1,2})\s*[\-–to]+\s*(\d{2,3})\s*(?:sec|seconds|s)\b", combined_text, re.I)
    if m_dur:
        d_min, d_max = int(m_dur.group(1)), int(m_dur.group(2))
        if 8 <= d_min < d_max <= 180:
            rules["min_duration_sec"] = d_min
            rules["max_duration_sec"] = min(90, d_max)

    # Submission window regex fallback
    m_win = re.search(r"within\s+(\d{1,3})\s*min(?:ute)?s?\s+of\s+posting", combined_text, re.I)
    if m_win:
        rules["submission_window_minutes"] = max(5, min(1440, int(m_win.group(1))))

    # Skip Gemini call if deterministically blocked on obvious hard gates (saves quota)
    if use_gemini and not (det_adult or det_slideshow or det_non_en or det_non_clip):
        ai = _audit_with_gemini(merged_camp, combined_text, ref_urls + brief_extracted_urls)
        if ai:
            rules["is_adult_or_nsfw"] = bool(det_adult or ai.get("is_adult_or_nsfw"))
            rules["requires_new_or_dedicated_account"] = bool(det_dedicated or ai.get("requires_new_or_dedicated_account"))
            rules["allows_existing_mixed_account"] = bool(
                (not rules["requires_new_or_dedicated_account"]) and ai.get("allows_existing_mixed_account", True)
            )
            if ai.get("account_rule_quote"):
                rules["account_rule_quote"] = str(ai["account_rule_quote"])[:240]
            rules["requires_original_filming_only"] = bool(ai.get("requires_original_filming_only", False))
            rules["is_non_english_only"] = bool(det_non_en or ai.get("is_non_english_only", False))
            try:
                ai_fol = int(ai.get("min_followers_required") or 0)
                rules["min_followers_required"] = max(det_min_fol, max(0, ai_fol))
            except Exception:
                pass
            rules["required_hashtags"] = _merge_unique_str_list(rules["required_hashtags"], ai.get("required_hashtags") or [])
            rules["required_mentions"] = _merge_unique_str_list(rules["required_mentions"], ai.get("required_mentions") or [])
            rules["required_keywords"] = _merge_unique_str_list([], ai.get("required_keywords") or [])
            rules["forbidden_rules"] = _merge_unique_str_list([], ai.get("forbidden_rules") or [])
            rules["allow_hook_banner"] = bool(ai.get("allow_hook_banner", rules["allow_hook_banner"]))
            try:
                mn = int(ai.get("min_duration_sec") or rules["min_duration_sec"])
                mx = int(ai.get("max_duration_sec") or rules["max_duration_sec"])
                if 8 <= mn < mx <= 120:
                    rules["min_duration_sec"] = mn
                    rules["max_duration_sec"] = min(90, mx)
            except Exception:
                pass
            try:
                sw = int(ai.get("submission_window_minutes") or rules["submission_window_minutes"])
                if 5 <= sw <= 1440:
                    rules["submission_window_minutes"] = sw
            except Exception:
                pass
            rules["source_channels"] = _merge_source_channels(rules["source_channels"], ai.get("source_channels") or [])
            rules["source_vod_urls"] = _merge_unique_str_list(rules["source_vod_urls"], ai.get("source_vod_urls") or [])
            # Only keep official direct mp4s (filter out any promo/non-http)
            ai_direct = [
                u for u in (ai.get("source_direct_videos") or [])
                if isinstance(u, str) and u.startswith("http") and re.search(r"\.(?:mp4|mov|mkv|webm)", u, re.I)
            ]
            rules["source_direct_videos"] = _merge_unique_str_list(rules["source_direct_videos"], ai_direct)
            rules["clip_style_notes"] = str(ai.get("clip_style_notes") or "")[:400]
            rules["audited_by"] = "gemini+deterministic"

    if use_cache and cid:
        if rules_cache is not None:
            with _AGENT_LOCK:
                rules_cache[cache_key] = {"rules": rules, "cached_at": int(time.time())}
        else:
            cache = _load_rules_cache()
            cache[cache_key] = {"rules": rules, "cached_at": int(time.time())}
            _save_rules_cache(cache)

    return _finalize_audit_verdict(merged_camp, rules, c_cfg, account_followers, cached_hit=False)


def _finalize_audit_verdict(
    camp: Dict[str, Any],
    rules: Dict[str, Any],
    cfg: Dict[str, Any],
    account_followers: int,
    cached_hit: bool = False,
) -> Dict[str, Any]:
    reasons: List[str] = []
    cid = str(camp.get("id") or "")
    blacklisted = cid in set(cfg.get("blacklisted_campaign_ids") or [])

    if blacklisted:
        reasons.append("Blacklisted by user")
    if camp.get("status") != "active":
        reasons.append(f"Status is {camp.get('status') or 'inactive'}")
    if camp.get("private"):
        reasons.append("Private campaign")
    if "instagram" not in [str(p).lower() for p in (camp.get("platforms") or [])]:
        reasons.append("Instagram Reels not supported")
    if camp.get("requires_application") and not cfg.get("allow_application_campaigns"):
        reasons.append("Requires application approval")
    if camp.get("pre_approval"):
        reasons.append("Requires draft pre-approval before posting")
    if float(camp.get("budget_progress_pct") or 0.0) >= float(cfg.get("max_budget_spent_pct") or 94.0):
        reasons.append(f"Budget nearly exhausted ({camp.get('budget_progress_pct')}%)")

    ctype = str(camp.get("type") or "cpm").lower()
    if ctype == "pool" and not cfg.get("allow_pool_campaigns", True):
        reasons.append("Pool campaigns disabled in filter")
    elif ctype == "cpm" and float(camp.get("instagram_rate_usd") or 0.0) < float(cfg.get("min_cpm_usd") or 0.0):
        reasons.append(f"CPM ${camp.get('instagram_rate_usd', 0):.2f} below minimum ${cfg.get('min_cpm_usd', 0):.2f}")

    # Non-negotiable policy blocks
    if rules.get("is_adult_or_nsfw"):
        reasons.append("HARD BLOCK: Adult / NSFW / Pornographic content")
    if rules.get("requires_new_or_dedicated_account") or not rules.get("allows_existing_mixed_account", True):
        q = str(rules.get("account_rule_quote") or "").strip()
        reasons.append(f"Requires new/dedicated account or bans other posts{': ' + q if q else ''}")
    if rules.get("is_slideshow_only"):
        reasons.append("Slideshow-only campaign (not video clipping)")
    if rules.get("is_non_english_only"):
        reasons.append("Non-English-only campaign")
    non_clip_reason = _is_non_clipping_campaign(camp)
    if non_clip_reason:
        reasons.append(non_clip_reason)

    has_sources = bool(
        (rules.get("source_channels") or [])
        or (rules.get("source_vod_urls") or [])
        or (rules.get("source_direct_videos") or [])
    )
    has_runnable = _has_host_runnable_sources(rules)
    if rules.get("requires_original_filming_only") and not has_sources:
        reasons.append("Requires original filming with no clippable sources")
    min_fol = int(rules.get("min_followers_required") or 0)
    if min_fol > int(account_followers or 0):
        reasons.append(f"Requires >= {min_fol} followers (account has {account_followers})")

    qualified = (len(reasons) == 0)
    score = _compute_qualification_score(camp, rules) if qualified else 0.0
    source_count = (
        len(rules.get("source_channels") or [])
        + len(rules.get("source_vod_urls") or [])
        + len(rules.get("source_direct_videos") or [])
    )

    out = dict(camp)
    if isinstance(out.get("description"), str) and len(out["description"]) > 1000:
        out["description"] = out["description"][:1000]
    out.update({
        "qualified": qualified,
        "blacklisted": blacklisted,
        "reject_reasons": reasons,
        "score": score,
        "source_count": source_count,
        "has_sources": has_sources,
        "has_host_runnable_sources": has_runnable,
        "rules": rules,
        "cached_audit": cached_hit,
    })
    return out


def refresh_and_audit_campaigns(
    max_deep_audit: int = 65,
    fetch_briefs: bool = True,
    use_gemini: bool = True,
) -> Dict[str, Any]:
    """Fetches live Content Rewards campaigns, deeply audits promising IG clipping campaigns in parallel, saves state."""
    if not _REFRESH_LOCK.acquire(blocking=False):
        st_cur = load_state()
        return {
            "status": "busy",
            "total": len(st_cur.get("campaigns") or []),
            "qualified": sum(1 for c in (st_cur.get("campaigns") or []) if c.get("qualified")),
            "active_campaign_id": st_cur.get("active_campaign_id"),
            "message": "Campaign refresh already in progress.",
        }

    t0 = time.time()
    try:
        cfg = load_config()
        st = load_state()
        raw_camps = whop_client.whop_client.fetch_discover_campaigns(limit=100, max_pages=2)
        account_followers = int(cfg.get("account_followers") or ((_get_target_account(cfg) or {}).get("followers_count") or 0))
        min_cpm = float(cfg.get("min_cpm_usd") or 0.0)
        max_prog = float(cfg.get("max_budget_spent_pct") or 94.0)

        def _pre_priority(c: Dict[str, Any]) -> Tuple[int, int, int, int, float]:
            is_active_ig = 1 if (
                c.get("status") == "active"
                and "instagram" in (c.get("platforms") or [])
                and not c.get("requires_application")
                and not c.get("pre_approval")
            ) else 0
            is_clip = 1 if _is_non_clipping_campaign(c) is None else 0
            blob = f"{c.get('title', '')} {c.get('description', '')} {' '.join(c.get('categories') or [])}".lower()
            has_brief_or_streamer = 1 if (
                str(c.get("type") or "").lower() == "pool"
                or any(k in blob for k in ("whop.site/brief", "notion.site", "docs.google.com/document", "twitch", "kick.com", "streamer", "vod"))
            ) else 0
            is_feat = 1 if c.get("featured_on_discover") else 0
            rate = float(c.get("instagram_rate_usd") or 0.0)
            prog = float(c.get("budget_progress_pct") or 0.0)
            return (is_active_ig, is_clip, has_brief_or_streamer, is_feat, rate * 10.0 + (100.0 - prog) * 0.2)

        raw_camps.sort(key=_pre_priority, reverse=True)
        deep_candidates: List[Dict[str, Any]] = []
        light_candidates: List[Dict[str, Any]] = []

        for c in raw_camps:
            ctype = str(c.get("type") or "cpm").lower()
            rate_ok = (ctype == "pool" and bool(cfg.get("allow_pool_campaigns", True))) or (
                ctype == "cpm" and float(c.get("instagram_rate_usd") or 0.0) >= min_cpm
            )
            needs_deep = (
                len(deep_candidates) < max_deep_audit
                and c.get("status") == "active"
                and "instagram" in (c.get("platforms") or [])
                and not c.get("requires_application")
                and not c.get("pre_approval")
                and _is_non_clipping_campaign(c) is None
                and rate_ok
                and not _ADULT_NSFW_RE.search(f"{c.get('title', '')} {c.get('organization_name', '')} {c.get('description', '')}")
                and not _SLIDESHOW_ONLY_RE.search(c.get("title", ""))
                and not _NON_ENGLISH_TITLE_RE.search(c.get("title", ""))
                and float(c.get("budget_progress_pct") or 0.0) < max_prog
            )
            if needs_deep:
                deep_candidates.append(c)
            else:
                light_candidates.append(c)

        shared_cache = _load_rules_cache()
        audited: List[Dict[str, Any]] = []

        def _deep_one(camp_item: Dict[str, Any]) -> Dict[str, Any]:
            detail = None
            try:
                detail = whop_client.whop_client.fetch_campaign_detail(camp_item["id"])
            except Exception as e:
                logger.debug(f"Detail fetch failed for {camp_item['id']}: {e}")
            return audit_campaign_qualification(
                camp_item,
                detail=detail,
                account_followers=account_followers,
                cfg=cfg,
                use_cache=True,
                fetch_briefs=fetch_briefs,
                use_gemini=use_gemini,
                rules_cache=shared_cache,
            )

        if deep_candidates:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                for verdict in ex.map(_deep_one, deep_candidates):
                    audited.append(verdict)

        for c in light_candidates:
            verdict = audit_campaign_qualification(
                c,
                detail=None,
                account_followers=account_followers,
                cfg=cfg,
                use_cache=True,
                fetch_briefs=False,
                use_gemini=False,
                rules_cache=shared_cache,
            )
            audited.append(verdict)

        _save_rules_cache(shared_cache)

        audited.sort(
            key=lambda x: (
                1 if x.get("qualified") else 0,
                1 if x.get("has_host_runnable_sources") else 0,
                1 if x.get("has_sources") else 0,
                float(x.get("score") or 0.0),
            ),
            reverse=True,
        )
        st["campaigns"] = audited
        st["last_campaigns_refresh_at"] = int(time.time())
        save_state(st)

        active = select_active_campaign(cfg, st)
        qualified_cnt = sum(1 for c in audited if c.get("qualified"))
        with_src_cnt = sum(1 for c in audited if c.get("qualified") and c.get("has_sources"))
        runnable_cnt = sum(1 for c in audited if c.get("qualified") and c.get("has_host_runnable_sources"))
        elapsed = round(time.time() - t0, 1)
        logger.info(
            f"[WhopAudit] Refreshed {len(audited)} campaigns in {elapsed}s "
            f"(qualified={qualified_cnt}, with_sources={with_src_cnt}, host_runnable={runnable_cnt}, "
            f"active={active.get('title') if active else None})"
        )
        return {
            "status": "ok",
            "total": len(audited),
            "qualified": qualified_cnt,
            "with_sources": with_src_cnt,
            "host_runnable": runnable_cnt,
            "rejected": len(audited) - qualified_cnt,
            "elapsed_sec": elapsed,
            "active_campaign_id": active.get("id") if active else None,
            "active_campaign_title": active.get("title") if active else None,
        }
    finally:
        _REFRESH_LOCK.release()


def select_active_campaign(
    cfg: Optional[Dict[str, Any]] = None,
    st: Optional[Dict[str, Any]] = None,
    join_if_needed: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    Maintains the SINGLE active campaign invariant (strictly 1 campaign running at a time).
    Respects pinned_campaign_id if valid; otherwise keeps current active campaign until
    it becomes unqualified/exhausted/blacklisted/empty for 3 consecutive cycles, then rotates.
    """
    c_cfg = cfg if isinstance(cfg, dict) else load_config()
    c_st = st if isinstance(st, dict) else load_state()
    camps = c_st.get("campaigns") or []
    by_id = {c["id"]: c for c in camps if isinstance(c, dict) and c.get("id")}
    blacklisted = set(c_cfg.get("blacklisted_campaign_ids") or [])

    def _is_runnable(c: Optional[Dict[str, Any]]) -> bool:
        if not c or c.get("id") in blacklisted:
            return False
        if not c.get("qualified"):
            return False
        if c.get("status") != "active":
            return False
        if float(c.get("budget_progress_pct") or 0.0) >= float(c_cfg.get("max_budget_spent_pct") or 94.0):
            return False
        return True

    selected: Optional[Dict[str, Any]] = None
    pinned_id = c_cfg.get("pinned_campaign_id")
    if pinned_id and pinned_id in by_id and _is_runnable(by_id[pinned_id]):
        selected = by_id[pinned_id]

    cur_id = c_st.get("active_campaign_id")
    if not selected and cur_id and cur_id in by_id:
        cur_c = by_id[cur_id]
        if _is_runnable(cur_c) and int(c_st.get("consecutive_empty_cycles") or 0) < 3:
            selected = cur_c

    if not selected:
        # Prefer qualified campaigns with host-runnable sources first (Twitch/Kick/MP4 on VM w/o YT cookies)
        candidates = [c for c in camps if _is_runnable(c)]
        candidates.sort(
            key=lambda x: (
                1 if x.get("has_host_runnable_sources") else 0,
                1 if x.get("has_sources") else 0,
                float(x.get("score") or 0.0),
            ),
            reverse=True,
        )
        if candidates:
            selected = candidates[0]

    prev_id = c_st.get("active_campaign_id")
    new_id = selected.get("id") if selected else None
    if new_id != prev_id:
        c_st["active_campaign_id"] = new_id
        c_st["active_campaign_selected_at"] = int(time.time()) if new_id else 0
        c_st["consecutive_empty_cycles"] = 0
        save_state(c_st)
        if new_id and join_if_needed and whop_client.whop_client.ensure_active_session():
            try:
                whop_client.whop_client.join_campaign(new_id)
            except Exception as e:
                logger.debug(f"Auto-join active campaign {new_id} note: {e}")

    return selected


def activate_campaign(campaign_id: str, pin: bool = True) -> Dict[str, Any]:
    cid = str(campaign_id or "").strip()
    cfg = load_config()
    st = load_state()
    target = next((c for c in (st.get("campaigns") or []) if c.get("id") == cid), None)
    if not target:
        raise ValueError("Campaign not found in discovered list.")
    if (target.get("rules") or {}).get("is_adult_or_nsfw"):
        raise ValueError("Cannot activate an adult/NSFW/pornographic campaign.")
    if (target.get("rules") or {}).get("requires_new_or_dedicated_account"):
        raise ValueError("Campaign requires a new/dedicated account or bans other content.")
    if cid in (cfg.get("blacklisted_campaign_ids") or []):
        cfg["blacklisted_campaign_ids"] = [x for x in cfg["blacklisted_campaign_ids"] if x != cid]
    if pin:
        cfg["pinned_campaign_id"] = cid
    save_config(cfg)
    st["active_campaign_id"] = cid
    st["active_campaign_selected_at"] = int(time.time())
    st["consecutive_empty_cycles"] = 0
    save_state(st)

    join_res = None
    if whop_client.whop_client.ensure_active_session():
        join_res = whop_client.whop_client.join_campaign(cid)
    return {"status": "ok", "active_campaign_id": cid, "title": target.get("title"), "join": join_res}


def switch_to_next_campaign() -> Dict[str, Any]:
    cfg = load_config()
    st = load_state()
    cur_id = st.get("active_campaign_id")
    blacklisted = set(cfg.get("blacklisted_campaign_ids") or [])
    qualified = [
        c for c in (st.get("campaigns") or [])
        if c.get("qualified") and c.get("id") not in blacklisted and c.get("id") != cur_id
    ]
    qualified.sort(
        key=lambda x: (
            1 if x.get("has_host_runnable_sources") else 0,
            1 if x.get("has_sources") else 0,
            float(x.get("score") or 0.0),
        ),
        reverse=True,
    )
    if not qualified:
        return {"status": "no_other_campaign", "active_campaign_id": cur_id}
    nxt = qualified[0]
    cfg["pinned_campaign_id"] = nxt["id"]
    save_config(cfg)
    st["active_campaign_id"] = nxt["id"]
    st["active_campaign_selected_at"] = int(time.time())
    st["consecutive_empty_cycles"] = 0
    save_state(st)
    if whop_client.whop_client.ensure_active_session():
        whop_client.whop_client.join_campaign(nxt["id"])
    return {"status": "ok", "active_campaign_id": nxt["id"], "title": nxt.get("title")}


def toggle_blacklist(campaign_id: str) -> Dict[str, Any]:
    cid = str(campaign_id or "").strip()
    cfg = load_config()
    bl = list(cfg.get("blacklisted_campaign_ids") or [])
    if cid in bl:
        bl.remove(cid)
        is_bl = False
    else:
        bl.append(cid)
        is_bl = True
        if cfg.get("pinned_campaign_id") == cid:
            cfg["pinned_campaign_id"] = None
    cfg["blacklisted_campaign_ids"] = bl
    save_config(cfg)

    st = load_state()
    for c in st.get("campaigns") or []:
        if c.get("id") == cid:
            c["blacklisted"] = is_bl
            if is_bl:
                c["qualified"] = False
                if "Blacklisted by user" not in (c.get("reject_reasons") or []):
                    c.setdefault("reject_reasons", []).insert(0, "Blacklisted by user")
            else:
                # Re-evaluate without cache
                refreshed = _finalize_audit_verdict(c, c.get("rules") or {}, cfg, int(cfg.get("account_followers") or ((_get_target_account(cfg) or {}).get("followers_count") or 0)))
                c.update(refreshed)
            break
    if is_bl and st.get("active_campaign_id") == cid:
        st["active_campaign_id"] = None
    save_state(st)
    active = select_active_campaign(cfg, st)
    return {
        "status": "ok",
        "campaign_id": cid,
        "blacklisted": is_bl,
        "active_campaign_id": active.get("id") if active else None,
    }


def build_campaign_compliant_caption(
    base_caption: str,
    rules: Optional[Dict[str, Any]] = None,
    extra_hashtags: str = "",
    clip_hook: str = "",
    clip_title: str = "",
) -> str:
    """Guarantees every required @mention, #hashtag, and at least one required keyword appears cleanly."""
    r = rules or {}
    cap = (base_caption or "").strip()
    if not cap:
        cap = (clip_hook or clip_title or "Insane moment!").strip()

    low_cap = cap.lower()

    # 1. Ensure required keyword present
    req_keywords = [str(k).strip() for k in (r.get("required_keywords") or []) if str(k).strip()]
    if req_keywords and not any(k.lower() in low_cap for k in req_keywords):
        cap = f"{cap}\n{req_keywords[0]}"
        low_cap = cap.lower()

    # 2. Ensure required @mentions present
    mentions_to_add: List[str] = []
    for m in (r.get("required_mentions") or []):
        tok = str(m or "").strip()
        if not tok:
            continue
        if not tok.startswith("@"):
            tok = "@" + tok
        if tok.lower() not in low_cap:
            mentions_to_add.append(tok)
    if mentions_to_add:
        cap = f"{cap}\n{' '.join(mentions_to_add)}"
        low_cap = cap.lower()

    # 3. Ensure required #hashtags + optional extra hashtags (deduplicated)
    existing_tags = {t.lower() for t in re.findall(r"#[A-Za-z0-9_]+", cap)}
    tags_to_add: List[str] = []
    raw_extra = re.split(r"[\s,;]+", (extra_hashtags or "").strip()) if extra_hashtags else []
    for raw_t in list(r.get("required_hashtags") or []) + raw_extra:
        clean = re.sub(r"[^\w]", "", str(raw_t or "").lstrip("#").strip())
        if not clean:
            continue
        tok = f"#{clean}"
        if tok.lower() not in existing_tags:
            existing_tags.add(tok.lower())
            tags_to_add.append(tok)

    if tags_to_add:
        cap = f"{cap}\n\n{' '.join(tags_to_add)}"
    return re.sub(r"\n{3,}", "\n\n", cap).strip()


def resolve_fresh_source_for_campaign(campaign: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Finds the highest-priority fresh, unused, non-subscriber-only source for the active campaign:
      1. Live Twitch/YouTube stream from source_channels
      2. Explicit VOD URLs from source_vod_urls (preserving ?t= offsets)
      3. Latest non-sub-only VOD/video from source_channels
      4. Official direct MP4 assets from source_direct_videos
    """
    import watch_agent

    rules = campaign.get("rules") or {}
    channels = list(rules.get("source_channels") or [])
    vod_urls = list(rules.get("source_vod_urls") or [])
    direct_videos = list(rules.get("source_direct_videos") or [])

    # 1. Check live channels first
    for ch in channels:
        plat = str(ch.get("platform") or "").lower()
        handle_url = str(ch.get("handle_or_url") or "")
        if plat not in ("twitch", "youtube") or not handle_url:
            continue
        try:
            acc_stub: Dict[str, Any] = {"platform": plat, "handle": handle_url, "url": handle_url, "channel_id": handle_url.rstrip("/").split("/")[-1]}
            if plat == "youtube":
                if os.name != "nt" and not supoclip_agent._cookie_file_path():
                    continue
                res = watch_agent._resolve_youtube_channel(handle_url)
                acc_stub["channel_id"] = res.get("channel_id") or acc_stub["channel_id"]
                acc_stub["display_name"] = res.get("display_name") or acc_stub["channel_id"]
            else:
                res = watch_agent._resolve_twitch_channel(handle_url)
                acc_stub["channel_id"] = res.get("channel_id") or acc_stub["channel_id"].lower()
                acc_stub["display_name"] = res.get("display_name") or acc_stub["channel_id"]
            info = watch_agent.probe_channel_live_status(acc_stub, include_videos=False)
            if info.get("is_online") and info.get("live_url"):
                if plat == "twitch" and watch_agent._is_twitch_live_subscriber_only(acc_stub["channel_id"]):
                    continue
                return {
                    "type": "live",
                    "platform": plat,
                    "url": info["live_url"],
                    "title": info.get("live_title") or f"{acc_stub['display_name']} Live",
                    "start_offset_sec": 0.0,
                    "is_live": True,
                }
        except Exception as e:
            logger.debug(f"Live probe skipped for {handle_url}: {e}")

    # 2. Explicit VOD URLs (with ?t= offsets preserved)
    for vu in vod_urls:
        if not vu or whop_used_tracker.whop_used_tracker.is_source_url_used(vu):
            continue
        if "twitch.tv/videos/" in vu.lower():
            m_vid = re.search(r"/videos/(\d+)", vu)
            if m_vid and watch_agent._is_twitch_vod_subscriber_only(m_vid.group(1)):
                continue
        if "youtube.com" in vu.lower() or "youtu.be" in vu.lower():
            if os.name != "nt" and not supoclip_agent._cookie_file_path():
                continue
        offset = supoclip_agent._parse_url_start_offset(vu) if hasattr(supoclip_agent, "_parse_url_start_offset") else 0.0
        return {
            "type": "vod",
            "platform": supoclip_agent.detect_source_platform(vu),
            "url": vu,
            "title": campaign.get("title") or "Campaign VOD",
            "start_offset_sec": offset,
            "is_live": False,
        }

    # 3. Latest VODs/videos from source_channels
    for ch in channels:
        plat = str(ch.get("platform") or "").lower()
        handle_url = str(ch.get("handle_or_url") or "")
        if plat not in ("twitch", "youtube") or not handle_url:
            continue
        try:
            if plat == "youtube" and os.name != "nt" and not supoclip_agent._cookie_file_path():
                continue
            acc_stub = {"platform": plat, "handle": handle_url, "url": handle_url, "channel_id": handle_url.rstrip("/").split("/")[-1]}
            if plat == "youtube":
                res = watch_agent._resolve_youtube_channel(handle_url)
                acc_stub["channel_id"] = res.get("channel_id") or acc_stub["channel_id"]
                acc_stub["display_name"] = res.get("display_name") or acc_stub["channel_id"]
            else:
                res = watch_agent._resolve_twitch_channel(handle_url)
                acc_stub["channel_id"] = res.get("channel_id") or acc_stub["channel_id"].lower()
                acc_stub["display_name"] = res.get("display_name") or acc_stub["channel_id"]
            info = watch_agent.probe_channel_live_status(acc_stub, include_videos=True)
            for v in (info.get("videos") or []):
                v_url = str(v.get("url") or "")
                v_id = str(v.get("id") or "")
                if not v_url or whop_used_tracker.whop_used_tracker.is_source_url_used(v_url):
                    continue
                if plat == "twitch" and watch_agent._is_twitch_vod_subscriber_only(v_id):
                    continue
                if plat == "youtube" and watch_agent._is_youtube_video_members_only(v_id):
                    continue
                return {
                    "type": "vod",
                    "platform": plat,
                    "url": v_url,
                    "title": v.get("title") or f"{acc_stub['display_name']} VOD",
                    "start_offset_sec": 0.0,
                    "is_live": False,
                }
        except Exception as e:
            logger.debug(f"VOD probe skipped for {handle_url}: {e}")

    # 4. Official direct MP4 campaign assets
    for mp4_u in direct_videos:
        if mp4_u and not whop_used_tracker.whop_used_tracker.is_source_url_used(mp4_u):
            return {
                "type": "direct_mp4",
                "platform": "direct",
                "url": mp4_u,
                "title": campaign.get("title") or "Campaign Asset",
                "start_offset_sec": 0.0,
                "is_live": False,
            }

    return None


def handle_post_publish_whop_submission(
    campaign_id: str,
    permalink: str,
    campaign_title: str = "",
    payout_rate: float = 0.0,
    clip_id: str = "",
    filename: str = "",
    source_url: str = "",
    submission_window_min: int = 30,
) -> Dict[str, Any]:
    """Immediately submits a published Reel to Whop and queues transient retries inside the 30m window."""
    now_ts = int(time.time())
    res = whop_client.whop_client.submit_reel(
        campaign_id=campaign_id,
        reel_url=permalink,
        platform="instagram",
        campaign_title=campaign_title,
        payout_rate=payout_rate,
        clip_id=clip_id,
        filename=filename,
        source_url=source_url,
    )

    st = load_state()
    rec = {
        "timestamp": now_ts,
        "campaign_id": campaign_id,
        "campaign_title": campaign_title,
        "permalink": permalink,
        "status": res.get("status"),
        "submission_id": res.get("submission_id", ""),
        "error": res.get("error"),
        "retryable": bool(res.get("retryable")),
    }
    st["recent_submissions"] = [rec] + [
        x for x in (st.get("recent_submissions") or [])
        if x.get("permalink") != permalink
    ][:49]

    if res.get("retryable"):
        deadline_sec = max(5, min(25, int(submission_window_min or 30) - 5)) * 60
        retries = list(st.get("pending_submission_retries") or [])
        if not any(r.get("permalink") == permalink and r.get("campaign_id") == campaign_id for r in retries):
            retries.append({
                "campaign_id": campaign_id,
                "campaign_title": campaign_title,
                "permalink": permalink,
                "payout_rate": float(payout_rate or 0.0),
                "clip_id": clip_id,
                "filename": filename,
                "source_url": source_url,
                "published_at": now_ts,
                "deadline_at": now_ts + deadline_sec,
                "attempts": 1,
                "next_retry_at": now_ts + 45,
                "last_error": res.get("error"),
            })
        st["pending_submission_retries"] = retries

    save_state(st)
    return res


def process_pending_submission_retries() -> Dict[str, Any]:
    """Retries failed-transient Whop submissions every 45s while still safely inside the 30m window."""
    st = load_state()
    retries = list(st.get("pending_submission_retries") or [])
    if not retries:
        return {"processed": 0, "remaining": 0}

    now_ts = int(time.time())
    remaining: List[Dict[str, Any]] = []
    processed = 0
    succeeded = 0
    expired = 0

    for item in retries:
        deadline = int(item.get("deadline_at") or 0)
        if deadline > 0 and now_ts >= deadline:
            expired += 1
            st["recent_submissions"] = [{
                "timestamp": now_ts,
                "campaign_id": item.get("campaign_id"),
                "campaign_title": item.get("campaign_title", ""),
                "permalink": item.get("permalink"),
                "status": "expired_window",
                "error": "Exceeded Whop submission retry deadline before succeeding.",
                "retryable": False,
            }] + [x for x in (st.get("recent_submissions") or []) if x.get("permalink") != item.get("permalink")][:49]
            continue

        if now_ts < int(item.get("next_retry_at") or 0):
            remaining.append(item)
            continue

        processed += 1
        res = whop_client.whop_client.submit_reel(
            campaign_id=item["campaign_id"],
            reel_url=item["permalink"],
            platform="instagram",
            campaign_title=item.get("campaign_title", ""),
            payout_rate=float(item.get("payout_rate") or 0.0),
            clip_id=item.get("clip_id", ""),
            filename=item.get("filename", ""),
            source_url=item.get("source_url", ""),
        )
        if res.get("success"):
            succeeded += 1
            st["recent_submissions"] = [{
                "timestamp": now_ts,
                "campaign_id": item.get("campaign_id"),
                "campaign_title": item.get("campaign_title", ""),
                "permalink": item.get("permalink"),
                "status": "submitted_to_whop",
                "submission_id": res.get("submission_id", ""),
                "error": None,
                "retryable": False,
            }] + [x for x in (st.get("recent_submissions") or []) if x.get("permalink") != item.get("permalink")][:49]
        elif res.get("retryable"):
            item["attempts"] = int(item.get("attempts") or 1) + 1
            item["next_retry_at"] = now_ts + 45
            item["last_error"] = res.get("error")
            remaining.append(item)
        else:
            st["recent_submissions"] = [{
                "timestamp": now_ts,
                "campaign_id": item.get("campaign_id"),
                "campaign_title": item.get("campaign_title", ""),
                "permalink": item.get("permalink"),
                "status": res.get("status") or "failed",
                "error": res.get("error"),
                "retryable": False,
            }] + [x for x in (st.get("recent_submissions") or []) if x.get("permalink") != item.get("permalink")][:49]

    st["pending_submission_retries"] = remaining
    save_state(st)
    return {"processed": processed, "succeeded": succeeded, "expired": expired, "remaining": len(remaining)}


def is_account_submission_ready(recheck_if_stale_sec: int = 300) -> Tuple[bool, str, str]:
    """
    Returns (ready, stage, detail) verifying BOTH:
      1. Whop/Content Rewards session is connected and unexpired.
      2. your connected Instagram account is linked with Instagram OAuth (verificationSource=='oauth').
    Re-queries live API at most every recheck_if_stale_sec so re-linking in Settings auto-resumes the VM.
    """
    whop_client.whop_client._load_session()
    if not whop_client.whop_client.ensure_active_session(min_remaining_sec=14400):
        return (
            False,
            "waiting_for_whop_login",
            "Reconnect Whop in dashboard to begin 24/7 clipping & auto-submit.",
        )

    exp = whop_client.whop_client.get_cookie_expiry_info()
    if not exp.get("account_oauth_verified"):
        last_upd = int(exp.get("updated_at") or 0)
        if recheck_if_stale_sec >= 0 and (time.time() - last_upd) >= recheck_if_stale_sec:
            ver = whop_client.whop_client.verify_session(auto_refresh=True)
            if not ver.get("connected"):
                return (
                    False,
                    "waiting_for_whop_login",
                    "Whop session expired — reconnect in dashboard to begin 24/7 clipping & auto-submit.",
                )
            exp = whop_client.whop_client.get_cookie_expiry_info()

    if exp.get("account_oauth_verified"):
        return (True, "ready", "")

    if exp.get("account_linked"):
        vs = str(exp.get("account_verification_source") or "bio")
        return (
            False,
            "needs_ig_oauth_relink",
            f"Action Required: Re-link your connected Instagram account with Instagram Sign-In in Content Rewards Settings > Accounts (current link uses legacy '{vs}' verification, which Whop rejects with HTTP 422). Publishing paused to avoid wasted Reels.",
        )

    return (
        False,
        "needs_ig_link",
        "Action Required: Link your connected Instagram account in Content Rewards Settings > Accounts before publishing.",
    )


def run_whop_autopilot_cycle(
    force_now: bool = False,
    target_campaign_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Runs ONE complete autonomous Whop clipping cycle:
      1. Refreshes & audits campaigns if due.
      2. Keeps strictly 1 active campaign (or activates target_campaign_id).
      3. Resolves a fresh non-sub-only source (live -> VOD w/ ?t= -> channel VOD -> direct MP4).
      4. Runs SupoClip viral detector & 9:16 renderer respecting campaign rules.
      5. Picks #1 winner, applies compliant @mentions/#hashtags, deletes unchosen clips.
      6. Enqueues winner in watch_agent's 1h/2h/4h/8h/12h publish queue tagged with whop_campaign_id.
    """
    import watch_agent

    if not _AUTOPILOT_LOCK.acquire(blocking=False):
        return {"status": "busy", "message": "Whop clipping cycle already in progress."}

    src = None
    cid = ""
    try:
        cfg = load_config()
        if not force_now and not cfg.get("autopilot_enabled", True):
            return {"status": "paused", "message": "Whop autopilot is paused."}

        st = load_state()
        now_ts = int(time.time())
        refresh_iv = max(600, int(cfg.get("campaign_refresh_interval_sec") or 3600))
        if (not st.get("campaigns")) or (now_ts - int(st.get("last_campaigns_refresh_at") or 0)) >= refresh_iv:
            try:
                refresh_and_audit_campaigns(fetch_briefs=True, use_gemini=True)
                st = load_state()
            except Exception as re_err:
                logger.warning(f"Campaign refresh warning: {re_err}")

        if target_campaign_id:
            activate_campaign(target_campaign_id, pin=True)
            st = load_state()

        active = select_active_campaign(cfg, st, join_if_needed=True)
        if not active:
            res_none = {"status": "no_qualified_campaign", "timestamp": int(time.time())}
            st["last_cycle_at"] = int(time.time())
            st["last_cycle_result"] = res_none
            save_state(st)
            return res_none

        if not force_now:
            ready, wait_stage, wait_detail = is_account_submission_ready(recheck_if_stale_sec=300)
            if not ready:
                res_wait = {
                    "status": wait_stage,
                    "detail": wait_detail,
                    "active_campaign_id": active["id"],
                    "active_campaign_title": active.get("title"),
                    "timestamp": int(time.time()),
                }
                prev_status = (st.get("last_cycle_result") or {}).get("status")
                st["clipping_progress"] = {
                    "is_clipping": False,
                    "stage": wait_stage,
                    "detail": wait_detail,
                    "campaign_id": active["id"],
                    "campaign_title": active.get("title") or "",
                    "source_url": "",
                    "batch_done": 0,
                    "batch_target": int(cfg.get("clip_batch_size") or 5),
                    "started_at": 0,
                    "last_error": None,
                }
                st["last_cycle_at"] = res_wait["timestamp"]
                st["last_cycle_result"] = res_wait
                save_state(st)
                if prev_status != wait_stage:
                    logger.info(
                        f"[WhopAutopilot] Holding auto-clipping ({wait_stage}): {wait_detail}"
                    )
                return res_wait

        cid = active["id"]
        rules = active.get("rules") or {}
        src = resolve_fresh_source_for_campaign(active)
        if not src:
            st["consecutive_empty_cycles"] = int(st.get("consecutive_empty_cycles") or 0) + 1
            res_empty = {
                "status": "no_fresh_source",
                "campaign_id": cid,
                "campaign_title": active.get("title"),
                "consecutive_empty_cycles": st["consecutive_empty_cycles"],
                "timestamp": int(time.time()),
            }
            st["last_cycle_at"] = int(time.time())
            st["last_cycle_result"] = res_empty
            save_state(st)
            if st["consecutive_empty_cycles"] >= 3 and not cfg.get("pinned_campaign_id"):
                select_active_campaign(cfg, st, join_if_needed=True)
            return res_empty

        # Begin clipping cycle
        batch_target = int(cfg.get("clip_batch_size") or 5)
        if src.get("type") == "direct_mp4":
            batch_target = 1
        min_dur = int(rules.get("min_duration_sec") or 15)
        max_dur = int(rules.get("max_duration_sec") or 60)
        target_dur = max(min_dur, min(max_dur, int(cfg.get("clip_duration") or 30)))
        add_hook = bool(rules.get("allow_hook_banner", True))
        t0 = time.time()

        st["clipping_progress"] = {
            "is_clipping": True,
            "stage": "capturing",
            "detail": f"Fetching {src['type']} source for {active.get('title', '')[:40]}...",
            "campaign_id": cid,
            "campaign_title": active.get("title") or "",
            "source_url": src["url"],
            "batch_done": 0,
            "batch_target": batch_target,
            "started_at": int(t0),
            "last_error": None,
        }
        save_state(st)

        def _prog_cb(stage: str, done_n: int, total_n: int, payload: Optional[Dict] = None) -> None:
            st_p = load_state()
            cp = st_p.get("clipping_progress") or {}
            cp["is_clipping"] = True
            cp["stage"] = stage
            cp["batch_done"] = done_n
            cp["batch_target"] = total_n
            if stage == "capturing":
                cp["detail"] = f"Capturing source stream/VOD ({active.get('title', '')[:32]})..."
            elif stage == "sec_scan":
                pl = payload or {}
                cp["detail"] = f"Scanning sec-by-sec ({pl.get('sec_scanned', 0)}s, peak Z={pl.get('peak_z', 0):.2f}σ)..."
            elif stage == "clip_done":
                cp["detail"] = f"Rendered viral clip {done_n}/{total_n}"
            st_p["clipping_progress"] = cp
            save_state(st_p)

        gen_res = supoclip_agent.generate_clips_from_url(
            url=src["url"],
            count=batch_target,
            clip_duration=target_dur,
            layout=cfg.get("layout") or "blur_gaming",
            topic_focus=rules.get("clip_style_notes") or active.get("title") or "",
            add_hook_overlay=add_hook,
            add_captions=True,
            replace_existing=False,
            live_watch_seconds=int(cfg.get("live_watch_seconds") or 360),
            progress_cb=_prog_cb,
            viral_only=bool(src.get("is_live")),
            source_title_override=src.get("title") or active.get("title") or "",
            start_offset_sec=float(src.get("start_offset_sec") or 0.0),
            min_clip_duration=min_dur,
            max_clip_duration=max_dur,
            campaign_context={
                "campaign_id": cid,
                "campaign_title": active.get("title") or "",
                "style_notes": rules.get("clip_style_notes") or "",
                "forbidden_rules": rules.get("forbidden_rules") or [],
            },
        )
        clips = gen_res.get("clips") or []
        if not clips:
            st = load_state()
            st["consecutive_empty_cycles"] = int(st.get("consecutive_empty_cycles") or 0) + 1
            st["clipping_progress"]["is_clipping"] = False
            st["clipping_progress"]["stage"] = "idle"
            st["clipping_progress"]["detail"] = "No viral moments found in this window."
            save_state(st)
            return {"status": "no_viral_moments", "campaign_id": cid, "source_url": src["url"]}

        acc_stub = {
            "id": f"whop_{cid}",
            "display_name": active.get("title") or "Whop Campaign",
            "handle": active.get("organization_handle") or "",
            "platform": src.get("platform") or "twitch",
            "url": src["url"],
            "constant_hashtags": cfg.get("extra_hashtags") or "",
            "target_account_id": str((_get_target_account(cfg) or {}).get("id") or cfg.get("target_account_id") or ""),
        }
        best_clip, pick_reason = watch_agent.select_best_clip_from_batch(clips, acc_stub)
        compliant_caption = build_campaign_compliant_caption(
            best_clip.get("caption") or "",
            rules=rules,
            extra_hashtags=cfg.get("extra_hashtags") or "",
            clip_hook=best_clip.get("hook") or "",
            clip_title=best_clip.get("title") or "",
        )
        best_clip["caption"] = compliant_caption

        # Enqueue into anti-spam publish queue with Whop campaign metadata for instant post-publish auto-submit
        w_st = watch_agent.load_watchlist_state()
        c_path = os.path.join(supoclip_agent.SUPOCLIP_CLIPS_DIR, os.path.basename(best_clip["filename"]))
        pub_res = watch_agent.enqueue_or_publish_clip(
            w_st,
            best_clip,
            pick_reason,
            acc_stub,
            trig={"url": src["url"], "title": src.get("title") or active.get("title") or ""},
            c_path=c_path,
            whop_campaign_id=cid,
            whop_campaign_title=active.get("title") or "",
            whop_payout_rate=float(active.get("instagram_rate_usd") or 0.0),
            whop_source_url=src["url"],
            whop_submission_window_min=int(rules.get("submission_window_minutes") or 30),
        )

        # Delete unchosen batch clips to conserve VM disk
        best_id = best_clip.get("clip_id")
        removed = 0
        for cand in clips:
            c_id = cand.get("clip_id")
            if c_id and c_id != best_id:
                try:
                    if supoclip_agent.delete_clip(c_id):
                        removed += 1
                except Exception:
                    pass

        # Mark non-live VOD/direct asset as used so we advance cleanly to fresh sources next cycle
        if not src.get("is_live"):
            whop_used_tracker.whop_used_tracker.mark_video_as_used(
                filename=best_clip.get("filename") or "",
                source_url=src["url"],
                campaign_id=cid,
                instagram_url=(pub_res or {}).get("permalink") or "",
                details={"queued": bool((pub_res or {}).get("queued"))},
            )

        out = {
            "status": "ok",
            "campaign_id": cid,
            "campaign_title": active.get("title"),
            "source_url": src["url"],
            "clips_generated": len(clips),
            "unchosen_removed": removed,
            "best_clip_id": best_id,
            "publish_result": pub_res,
            "elapsed_sec": round(time.time() - t0, 1),
            "timestamp": int(time.time()),
        }
        st = load_state()
        st["consecutive_empty_cycles"] = 0
        st["last_cycle_at"] = out["timestamp"]
        st["last_cycle_result"] = out
        st["clipping_progress"] = {
            "is_clipping": False,
            "stage": "idle",
            "detail": f"Done ({out['elapsed_sec']}s) — winner queued/published.",
            "campaign_id": cid,
            "campaign_title": active.get("title") or "",
            "source_url": src["url"],
            "batch_done": len(clips),
            "batch_target": batch_target,
            "started_at": int(t0),
            "last_error": None,
        }
        save_state(st)
        return out
    except Exception as e:
        err_msg = str(e)[:240]
        logger.warning(f"Whop autopilot cycle error: {err_msg}")
        st = load_state()
        if isinstance(src, dict) and src.get("url") and not src.get("is_live"):
            fail_map = st.get("failed_source_counts")
            if not isinstance(fail_map, dict):
                fail_map = {}
            s_url = str(src["url"])
            fail_cnt = int(fail_map.get(s_url) or 0) + 1
            fail_map[s_url] = fail_cnt
            st["failed_source_counts"] = fail_map
            if fail_cnt >= 2:
                try:
                    whop_used_tracker.whop_used_tracker.mark_video_as_used(
                        filename="",
                        source_url=s_url,
                        campaign_id=cid,
                        details={"skipped_failed_vod": True, "error": err_msg},
                    )
                except Exception:
                    pass
                st["consecutive_empty_cycles"] = int(st.get("consecutive_empty_cycles") or 0) + 1
                logger.info(f"[WhopAutopilot] Skipping broken VOD after {fail_cnt} failures: {s_url}")
        st["clipping_progress"]["is_clipping"] = False
        st["clipping_progress"]["stage"] = "error"
        st["clipping_progress"]["last_error"] = err_msg
        st["last_cycle_at"] = int(time.time())
        st["last_cycle_result"] = {"status": "error", "error": err_msg, "timestamp": int(time.time())}
        save_state(st)
        return {"status": "error", "error": err_msg}
    finally:
        _AUTOPILOT_LOCK.release()


def get_status_snapshot(include_session_verify: bool = False) -> Dict[str, Any]:
    cfg = load_config()
    st = load_state()
    camps = st.get("campaigns") or []
    active_id = st.get("active_campaign_id")
    active = next((c for c in camps if c.get("id") == active_id), None)
    whop_client.whop_client._load_session()
    if include_session_verify:
        sess_info = whop_client.whop_client.verify_session(auto_refresh=True)
    else:
        exp = whop_client.whop_client.get_cookie_expiry_info()
        if exp.get("is_jwt_expired") and exp.get("can_auto_refresh"):
            whop_client.whop_client.maybe_auto_refresh_session(min_remaining_sec=14400)
            exp = whop_client.whop_client.get_cookie_expiry_info()
        sess_info = {
            "connected": bool(exp.get("has_cr_session") and not exp.get("is_jwt_expired")),
            "user_id": exp.get("user_id") or "",
            "username": exp.get("username") or "",
            "display_name": exp.get("display_name") or "",
            "account_linked": bool(exp.get("account_linked", False)),
            "account_oauth_verified": bool(exp.get("account_oauth_verified", False)),
            "account_verification_source": str(exp.get("account_verification_source") or "missing"),
            "account_needs_oauth_relink": bool(exp.get("account_needs_oauth_relink", False)),
            "linked_instagram_accounts": list(exp.get("linked_instagram_accounts") or []),
            "cookie_count": exp.get("cookie_count") or 0,
            "access_token_exp": exp.get("access_token_exp") or 0,
            "expires_in_sec": exp.get("expires_in_sec") or 0,
            "session_cookie_exp": exp.get("session_cookie_exp") or 0,
            "session_expires_in_sec": exp.get("session_expires_in_sec") or 0,
            "has_long_session": bool(exp.get("has_long_session", False)),
            "can_auto_refresh": bool(exp.get("can_auto_refresh", False)),
            "is_jwt_expired": bool(exp.get("is_jwt_expired")),
            "updated_at": exp.get("updated_at") or 0,
        }
    return {
        "status": "ok",
        "config": cfg,
        "session_status": sess_info,
        "active_campaign": active,
        "active_campaign_id": active_id,
        "campaigns_total": len(camps),
        "campaigns_qualified": sum(1 for c in camps if c.get("qualified")),
        "campaigns_rejected": sum(1 for c in camps if not c.get("qualified") and not c.get("blacklisted")),
        "campaigns_blacklisted": sum(1 for c in camps if c.get("blacklisted")),
        "campaigns": camps,
        "last_campaigns_refresh_at": st.get("last_campaigns_refresh_at") or 0,
        "clipping_progress": st.get("clipping_progress") or {},
        "pending_submission_retries": st.get("pending_submission_retries") or [],
        "recent_submissions": (st.get("recent_submissions") or [])[:20],
        "last_cycle_at": st.get("last_cycle_at") or 0,
        "last_cycle_result": st.get("last_cycle_result"),
    }
