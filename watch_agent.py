"""
24/7 Multi-Account Twitch & YouTube Watchlist + Auto-Clip & Publish Agent.
Runs natively inside Docker containers or local Python environments, routing each
watched channel to any configured Instagram account.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple

import requests

import account_store
import config
import instagram_client
import supoclip_agent

logger = logging.getLogger("supoclip_watcher")

BASE_DIR = config.BASE_DIR
WATCHLIST_FILE = os.path.join(config.get_data_dir(), "watchlist.json")
WATCHLIST_STATE_FILE = os.path.join(config.get_data_dir(), "watchlist_state.json")

TWITCH_CLIENT_ID = os.environ.get("TWITCH_CLIENT_ID", "kimne78kx3ncx6brgo4mv6wki5h1ko").strip() or "kimne78kx3ncx6brgo4mv6wki5h1ko"
BATCH_SIZE_DEFAULT = 5
PUBLISH_INTERVAL_SECONDS = 3600
ALLOWED_PUBLISH_INTERVALS = (3600, 7200, 14400)
MIN_WINNER_PUBLISH_SCORE = supoclip_agent.DEFAULT_MIN_VIRAL_SCORE

_YT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
_YT_COOKIES = {
    "CONSENT": "YES+cb.20210328-17-p0.en+FX+678",
    "SOCS": "CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_LyaBg",
}

_WATCH_LOCK = threading.RLock()
_RUN_SCAN_LOCK = threading.Lock()
_QUEUE_LOCK = threading.Lock()
_LIVE_IG_LOCK = threading.Lock()
_LIVE_IG_MEDIA_CACHE_BY_ACCOUNT: Dict[str, Dict] = {}
_LOCAL_THREAD_STARTED = False
_STOP_EVENT = threading.Event()


def _load_env_map() -> Dict[str, str]:
    config.load_dotenv()
    return {
        "COMPOSIO_API_KEY": os.environ.get("COMPOSIO_API_KEY", "").strip(),
        "COMPOSIO_USER_ID": os.environ.get("COMPOSIO_USER_ID", "").strip(),
        "GEMINI_API_KEY": os.environ.get("GEMINI_API_KEY", "").strip(),
    }


def _atomic_write_json(path: str, data) -> None:
    config.atomic_save_json(path, data)


def _default_config() -> Dict:
    return {
        "execution_mode": "local",
        "poll_interval_sec": 45,
        "live_watch_seconds": 360,
        "constant_hashtags": "",
        "publish_paused": False,
        "publish_interval_sec": PUBLISH_INTERVAL_SECONDS,
        "accounts": [],
    }


def _format_constant_hashtags(raw_tags: str) -> str:
    """Parses space/comma-separated hashtags into deduplicated '#Tag' tokens preserving order and case."""
    if not raw_tags:
        return ""
    tokens = re.split(r"[\s,;]+", str(raw_tags).strip())
    out: List[str] = []
    seen_low = set()
    for tok in tokens:
        clean = tok.lstrip("#").strip()
        clean = re.sub(r"[^\w]", "", clean)
        if not clean:
            continue
        low = clean.lower()
        if low in seen_low:
            continue
        seen_low.add(low)
        out.append(f"#{clean}")
    return " ".join(out)


def apply_constant_hashtags_to_caption(caption: str, constant_hashtags: str) -> str:
    """Prepends normalized constant hashtags to the top of caption while deduplicating matching generated #tags."""
    const_str = _format_constant_hashtags(constant_hashtags)
    cap = (caption or "").strip()
    if not const_str:
        return cap
    if not cap:
        return const_str

    const_set = {t.lower() for t in const_str.split()}
    new_lines: List[str] = []
    for ln in cap.splitlines():
        kept = [w for w in ln.split(" ") if not (w.startswith("#") and w.rstrip(".,!?;:").lower() in const_set)]
        joined = " ".join(w for w in kept if w != "").strip()
        if joined or not ln.strip():
            new_lines.append(joined)
    cleaned_cap = re.sub(r"\n{3,}", "\n\n", "\n".join(new_lines)).strip()
    return f"{const_str}\n{cleaned_cap}".strip() if cleaned_cap else const_str


def load_watchlist_config() -> Dict:
    with _WATCH_LOCK:
        if not os.path.exists(WATCHLIST_FILE):
            return _default_config()
        try:
            with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    cfg = _default_config()
                    cfg.update(data)
                    if int(cfg.get("live_watch_seconds") or 0) == 75:
                        cfg["live_watch_seconds"] = 360
                    cfg["constant_hashtags"] = _format_constant_hashtags(cfg.get("constant_hashtags") or "")
                    cfg["publish_paused"] = bool(cfg.get("publish_paused", False))
                    raw_iv = int(cfg.get("publish_interval_sec") or PUBLISH_INTERVAL_SECONDS)
                    cfg["publish_interval_sec"] = raw_iv if raw_iv in ALLOWED_PUBLISH_INTERVALS else PUBLISH_INTERVAL_SECONDS
                    if not isinstance(cfg.get("accounts"), list):
                        cfg["accounts"] = []
                    for acc in cfg["accounts"]:
                        if isinstance(acc, dict):
                            bsz = int(acc.get("batch_size") or acc.get("clips_per_trigger") or BATCH_SIZE_DEFAULT)
                            bsz = max(1, min(10, bsz))
                            acc["batch_size"] = bsz
                            acc["clips_per_trigger"] = bsz
                            mv = int(acc.get("min_viral_score") or 0)
                            acc["min_viral_score"] = MIN_WINNER_PUBLISH_SCORE if mv in (0, 78) else mv
                            acc["constant_hashtags"] = _format_constant_hashtags(acc.get("constant_hashtags") or "")
                    return cfg
        except Exception:
            pass
        return _default_config()


def save_watchlist_config(cfg: Dict) -> None:
    with _WATCH_LOCK:
        _atomic_write_json(WATCHLIST_FILE, cfg)


def is_publish_paused(cfg: Optional[Dict] = None) -> bool:
    """Returns True when Reel publishing is manually stopped while clips continue accumulating."""
    c = cfg if isinstance(cfg, dict) else load_watchlist_config()
    return bool(c.get("publish_paused", False))


def get_publish_interval_seconds(cfg: Optional[Dict] = None) -> int:
    """Returns configured Instagram anti-spam queue interval in seconds (3600=1h, 7200=2h, or 14400=4h)."""
    c = cfg if isinstance(cfg, dict) else load_watchlist_config()
    try:
        val = int(c.get("publish_interval_sec") or PUBLISH_INTERVAL_SECONDS)
    except Exception:
        val = PUBLISH_INTERVAL_SECONDS
    return val if val in ALLOWED_PUBLISH_INTERVALS else PUBLISH_INTERVAL_SECONDS


def set_publish_interval_seconds(interval_sec: int) -> Dict:
    """Persists queue timer interval (1h / 2h / 4h) and recomputes scheduled slots."""
    iv = int(interval_sec)
    if iv not in ALLOWED_PUBLISH_INTERVALS:
        raise ValueError(f"Unsupported publish interval {interval_sec}s; allowed values are {ALLOWED_PUBLISH_INTERVALS}")
    cfg = load_watchlist_config()
    cfg["publish_interval_sec"] = iv
    save_watchlist_config(cfg)
    with _QUEUE_LOCK:
        st = load_watchlist_state()
        _recompute_queue_schedule(st, interval_sec=iv)
        save_watchlist_state(st)
    return {
        "status": "ok",
        "publish_interval_sec": iv,
        "publish_interval_hours": iv // 3600,
    }


def set_publish_paused(paused: bool) -> Dict:
    """Persists publish_paused flag without interrupting active stream captures."""
    cfg = load_watchlist_config()
    cfg["publish_paused"] = bool(paused)
    save_watchlist_config(cfg)
    return {
        "status": "ok",
        "publish_paused": bool(cfg["publish_paused"]),
    }


def _stamp_state_snapshot(st: Dict) -> Dict:
    st.setdefault("channels", {})
    st.setdefault("recent_events", [])
    st.setdefault("publish_queue", [])
    st.setdefault("published_ledger", [])
    st.setdefault("last_ig_published_at", 0)
    st.setdefault("last_ig_published_at_by_account", {})
    st["_loaded_last_ig_published_at"] = int(st.get("last_ig_published_at") or 0)
    st["_loaded_queue_sig"] = json.dumps(st.get("publish_queue") or [], sort_keys=True)
    return st


def load_watchlist_state() -> Dict:
    with _WATCH_LOCK:
        if not os.path.exists(WATCHLIST_STATE_FILE):
            return _stamp_state_snapshot({
                "channels": {},
                "recent_events": [],
                "publish_queue": [],
                "published_ledger": [],
                "last_ig_published_at": 0,
                "last_ig_published_at_by_account": {},
                "last_poll_at": None,
                "worker_started_at": time.time(),
            })
        try:
            with open(WATCHLIST_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return _stamp_state_snapshot(data)
        except Exception:
            pass
        return _stamp_state_snapshot({
            "channels": {},
            "recent_events": [],
            "publish_queue": [],
            "published_ledger": [],
            "last_ig_published_at": 0,
            "last_ig_published_at_by_account": {},
            "last_poll_at": None,
        })


def _ensure_channel_state(st: Dict, acc: Dict) -> Dict:
    acc_id = acc["id"]
    bsz = max(1, min(10, int(acc.get("batch_size") or acc.get("clips_per_trigger") or BATCH_SIZE_DEFAULT)))
    ch = st.setdefault("channels", {}).setdefault(acc_id, {})
    ch.setdefault("seen_ids", list(acc.get("seed_ids") or []))
    ch.setdefault("last_checked_at", None)
    is_live = bool(ch.get("is_online", ch.get("last_live_status", False)))
    ch["is_online"] = is_live
    ch["last_live_status"] = is_live
    ch.setdefault("live_title", "")
    ch.setdefault("live_url", "")
    ch.setdefault("live_viewers", None)
    ch.setdefault("is_clipping", False)
    ch.setdefault("clipping_stage", "idle")
    ch.setdefault("clipping_detail", "")
    ch.setdefault("clipping_started_at", None)
    ch["batch_target"] = int(ch.get("batch_target") or bsz)
    ch.setdefault("batch_clips_done", 0)
    ch.setdefault("current_batch_clips", [])
    ch.setdefault("viral_telemetry", None)
    raw_mv = int(ch.get("min_viral_score") or acc.get("min_viral_score") or 0)
    ch["min_viral_score"] = MIN_WINNER_PUBLISH_SCORE if raw_mv in (0, 78) else raw_mv
    ch.setdefault("clips_done_total", 0)
    ch.setdefault("batches_completed", 0)
    ch.setdefault("published_total", 0)
    ch.setdefault("last_best_clip", None)
    ch.setdefault("last_live_clipped_at", 0)
    ch.setdefault("last_clipped_at", 0)
    ch.setdefault("last_error", None)
    return ch


def _merge_published_ledger(mem_list: List[Dict], disk_list: List[Dict], removed_keys: Optional[set] = None) -> List[Dict]:
    """Merges in-memory and on-disk published ledger entries, preferring 'published' over 'in_flight'."""
    removed = set(removed_keys or ())
    merged: Dict[str, Dict] = {}
    for src in list(disk_list or []) + list(mem_list or []):
        if not isinstance(src, dict):
            continue
        status = str(src.get("status") or "published")
        cid = str(src.get("clip_id") or "").strip()
        fname = str(src.get("filename") or "").strip()
        vhash = str(src.get("video_hash") or "").strip()
        pub_id = str(src.get("published_id") or "").strip()
        if status == "in_flight" and any(k and k in removed for k in (cid, fname, vhash)):
            continue
        key = cid or vhash or fname or (f"ig:{pub_id}" if pub_id else "")
        if not key:
            continue
        existing = merged.get(key)
        if existing is None:
            merged[key] = dict(src)
        elif existing.get("status") != "published" and status == "published":
            merged[key] = dict(src)
        elif existing.get("status") == status and int(src.get("timestamp") or 0) > int(existing.get("timestamp") or 0):
            merged[key] = dict(src)
    out = sorted(merged.values(), key=lambda x: int(x.get("timestamp") or 0), reverse=True)
    return out[:200]


def save_watchlist_state(st: Dict) -> None:
    with _WATCH_LOCK:
        disk_st: Dict = {}
        if os.path.exists(WATCHLIST_STATE_FILE):
            try:
                with open(WATCHLIST_STATE_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        disk_st = loaded
            except Exception:
                disk_st = {}

        cur_q_sig = json.dumps(st.get("publish_queue") or [], sort_keys=True)
        loaded_q_sig = st.get("_loaded_queue_sig")
        if loaded_q_sig is not None and cur_q_sig == loaded_q_sig and "publish_queue" in disk_st:
            st["publish_queue"] = list(disk_st.get("publish_queue") or [])

        cur_pub = int(st.get("last_ig_published_at") or 0)
        loaded_pub = st.get("_loaded_last_ig_published_at")
        if loaded_pub is not None and cur_pub == int(loaded_pub or 0):
            st["last_ig_published_at"] = max(cur_pub, int(disk_st.get("last_ig_published_at") or 0))

        merged_by_acc = dict(disk_st.get("last_ig_published_at_by_account") or {})
        for k, v in (st.get("last_ig_published_at_by_account") or {}).items():
            merged_by_acc[k] = max(int(merged_by_acc.get(k) or 0), int(v or 0))
        st["last_ig_published_at_by_account"] = merged_by_acc

        removed_keys = set(st.get("_removed_ledger_keys") or ())
        st["published_ledger"] = _merge_published_ledger(
            st.get("published_ledger") or [],
            disk_st.get("published_ledger") or [],
            removed_keys=removed_keys,
        )

        merged_events: List[Dict] = []
        seen_ev = set()
        for ev in list(st.get("recent_events") or []) + list(disk_st.get("recent_events") or []):
            if not isinstance(ev, dict):
                continue
            ekey = (ev.get("timestamp"), ev.get("account_name"), ev.get("best_clip_hook") or ev.get("batch_progress"), ev.get("trigger_type"))
            if ekey in seen_ev:
                continue
            seen_ev.add(ekey)
            merged_events.append(ev)
        merged_events.sort(key=lambda e: int(e.get("timestamp") or 0), reverse=True)
        st["recent_events"] = merged_events[:40]

        to_write = {
            k: v for k, v in st.items()
            if not str(k).startswith("_loaded_") and not str(k).startswith("_removed_")
        }
        _atomic_write_json(WATCHLIST_STATE_FILE, to_write)
        st.pop("_removed_ledger_keys", None)
        st["_loaded_last_ig_published_at"] = int(st.get("last_ig_published_at") or 0)
        st["_loaded_queue_sig"] = json.dumps(st.get("publish_queue") or [], sort_keys=True)


def _twitch_gql(query: str, variables: Optional[Dict] = None) -> Dict:
    payload: Dict = {"query": query}
    if variables:
        payload["variables"] = variables
    r = requests.post(
        "https://gql.twitch.tv/gql",
        headers={"Client-ID": TWITCH_CLIENT_ID, "Content-Type": "application/json"},
        json=payload,
        timeout=12,
    )
    r.raise_for_status()
    return r.json()


def _resolve_twitch_channel(handle_or_url: str) -> Dict:
    raw = (handle_or_url or "").strip().rstrip("/")
    m = re.search(r"twitch\.tv/([a-zA-Z0-9_]+)", raw, re.I)
    login = (m.group(1) if m else raw.lstrip("@")).strip().lower()
    if not login or not re.match(r"^[a-z0-9_]{2,32}$", login):
        raise ValueError(f"Invalid Twitch channel name or URL: {handle_or_url}")
    display_name = login
    seen_ids: List[str] = []
    is_online = False
    live_title = ""
    live_viewers = None
    try:
        q = (
            "query($login:String!){user(login:$login){id login displayName "
            "stream{id title viewersCount} "
            "videos(first:5,type:ARCHIVE){edges{node{id title createdAt lengthSeconds}}}}}"
        )
        data = _twitch_gql(q, {"login": login}).get("data", {}).get("user")
        if not data:
            raise ValueError(f"Twitch channel '{login}' not found.")
        display_name = data.get("displayName") or login
        stream = data.get("stream")
        if isinstance(stream, dict):
            is_online = True
            live_title = str(stream.get("title") or "").strip()
            live_viewers = stream.get("viewersCount")
        for edge in ((data.get("videos") or {}).get("edges") or []):
            vid = (edge.get("node") or {}).get("id")
            if vid:
                seen_ids.append(f"vod_{vid}")
    except ValueError:
        raise
    except Exception as e:
        logger.warning(f"[Watcher] Twitch lookup warning for {login}: {e}")

    return {
        "platform": "twitch",
        "handle": login,
        "display_name": display_name,
        "channel_id": login,
        "url": f"https://www.twitch.tv/{login}",
        "initial_seen_ids": seen_ids,
        "is_online": is_online,
        "live_title": live_title,
        "live_viewers": live_viewers,
    }


def _resolve_youtube_channel(handle_or_url: str) -> Dict:
    raw = re.sub(r"/(live|streams|videos|shorts|featured)/?$", "", (handle_or_url or "").strip().rstrip("/"), flags=re.I)
    if not raw:
        raise ValueError("Please provide a YouTube @handle, channel URL, or UC channel ID.")
    if re.match(r"^UC[a-zA-Z0-9_-]{20,}$", raw):
        page_url = f"https://www.youtube.com/channel/{raw}"
        cid_hint = raw
    elif raw.startswith("http://") or raw.startswith("https://"):
        page_url = raw
        m_uc = re.search(r"/channel/(UC[a-zA-Z0-9_-]{20,})", raw)
        cid_hint = m_uc.group(1) if m_uc else None
    else:
        handle = raw if raw.startswith("@") else f"@{raw}"
        page_url = f"https://www.youtube.com/{handle}"
        cid_hint = None

    channel_id = cid_hint
    display_name = raw
    canonical_handle = raw.lstrip("@")
    try:
        res = requests.get(page_url, headers=_YT_HEADERS, cookies=_YT_COOKIES, timeout=12)
        html = res.text or ""
        if not channel_id:
            for pat in (
                r'"externalId":"(UC[a-zA-Z0-9_-]{20,})"',
                r'"channelId":"(UC[a-zA-Z0-9_-]{20,})"',
                r'<meta itemprop="identifier" content="(UC[a-zA-Z0-9_-]{20,})"',
            ):
                m = re.search(pat, html)
                if m:
                    channel_id = m.group(1)
                    break
        m_title = (
            re.search(r'"playerOverlayVideoDetailsRenderer":\{"title":\{[^}]+\},"subtitle":\{"runs":\[\{"text":"((?:\\.|[^"\\])+)"\}', html)
            or re.search(r'"ownerChannelName":"((?:\\.|[^"\\])+)"', html)
            or re.search(r'"author":"((?:\\.|[^"\\])+)"', html)
            or re.search(r'<link itemprop="name" content="([^"]+)"', html)
            or re.search(r'<meta property="og:title" content="([^"]+)"', html)
            or re.search(r"<title>([^<]+)</title>", html)
        )
        if m_title:
            raw_dn = m_title.group(1)
            if "\\" in raw_dn:
                try:
                    raw_dn = json.loads(f'"{raw_dn}"')
                except Exception:
                    pass
            display_name = raw_dn.replace(" - YouTube", "").strip()
        m_h = re.search(r"/@([a-zA-Z0-9._-]+)", page_url) or re.search(r'"canonicalBaseUrl":"/@([^"]+)"', html)
        if m_h:
            canonical_handle = m_h.group(1)
    except Exception as e:
        logger.warning(f"[Watcher] YouTube page fetch note for {raw}: {e}")

    if not channel_id:
        raise ValueError(f"Could not resolve YouTube channel ID for '{handle_or_url}'. Paste the full @handle URL or UC... channel ID.")

    seen_ids: List[str] = []
    try:
        rss_r = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}", headers=_YT_HEADERS, timeout=10)
        if rss_r.status_code == 200:
            root = ET.fromstring(rss_r.text)
            ns = {"yt": "http://www.youtube.com/xml/schemas/2015"}
            for entry in root.findall("{http://www.w3.org/2005/Atom}entry")[:8]:
                vid_el = entry.find("yt:videoId", ns)
                if vid_el is not None and vid_el.text:
                    seen_ids.append(f"yt_{vid_el.text.strip()}")
    except Exception as e:
        logger.warning(f"[Watcher] YouTube RSS seed note: {e}")

    live_probe = {"is_online": False, "live_title": "", "live_viewers": None}
    try:
        live_probe = _probe_youtube_live(channel_id, display_name or canonical_handle)
    except Exception:
        pass

    return {
        "platform": "youtube",
        "handle": f"@{canonical_handle}" if not canonical_handle.startswith("@") else canonical_handle,
        "display_name": display_name or canonical_handle,
        "channel_id": channel_id,
        "url": f"https://www.youtube.com/channel/{channel_id}",
        "initial_seen_ids": seen_ids,
        "is_online": bool(live_probe.get("is_online")),
        "live_title": str(live_probe.get("live_title") or ""),
        "live_viewers": live_probe.get("live_viewers"),
    }


def add_watch_account(
    platform: str,
    handle_or_url: str,
    watch_live: bool = True,
    watch_videos: bool = True,
    auto_publish: bool = True,
    clips_per_trigger: int = BATCH_SIZE_DEFAULT,
    clip_duration: int = 30,
    layout: str = "blur_gaming",
    topic_focus: str = "",
    cooldown_minutes: int = 0,
    batch_size: Optional[int] = None,
    constant_hashtags: str = "",
    target_account_id: str = "",
) -> Dict:
    plat = (platform or "").strip().lower()
    if plat not in ("twitch", "youtube"):
        plat = "twitch" if "twitch.tv" in (handle_or_url or "").lower() else ("youtube" if ("youtube.com" in (handle_or_url or "").lower() or "youtu.be" in (handle_or_url or "").lower()) else plat)
    if plat not in ("twitch", "youtube"):
        raise ValueError("Platform must be 'twitch' or 'youtube'.")

    resolved = _resolve_twitch_channel(handle_or_url) if plat == "twitch" else _resolve_youtube_channel(handle_or_url)

    eff_target_acc = (target_account_id or "").strip()
    if not eff_target_acc:
        first_acc = account_store.get_first_account_by_mode("clipping")
        eff_target_acc = str((first_acc or {}).get("id") or "")

    cfg = load_watchlist_config()
    for existing in cfg["accounts"]:
        existing_target = str(existing.get("target_account_id") or "")
        if existing.get("platform") == plat and existing.get("channel_id") == resolved["channel_id"] and existing_target == eff_target_acc:
            raise ValueError(f"{resolved['display_name']} ({plat}) is already on the watchlist for this Instagram account.")

    eff_batch = max(1, min(10, int(batch_size if batch_size is not None else clips_per_trigger)))
    acc_id = f"w_{plat}_{int(time.time() * 1000)}"
    item = {
        "id": acc_id,
        "platform": plat,
        "target_account_id": eff_target_acc,
        "handle": resolved["handle"],
        "display_name": resolved["display_name"],
        "channel_id": resolved["channel_id"],
        "url": resolved["url"],
        "watch_live": bool(watch_live),
        "watch_videos": bool(watch_videos),
        "auto_publish": bool(auto_publish),
        "batch_size": eff_batch,
        "clips_per_trigger": eff_batch,
        "clip_duration": max(10, min(60, int(clip_duration))),
        "layout": layout or "blur_gaming",
        "topic_focus": (topic_focus or "").strip(),
        "constant_hashtags": _format_constant_hashtags(constant_hashtags or ""),
        "cooldown_minutes": max(0, min(240, int(cooldown_minutes))),
        "enabled": True,
        "seed_ids": resolved.get("initial_seen_ids", []),
        "created_at": int(time.time()),
    }
    cfg["accounts"].insert(0, item)
    save_watchlist_config(cfg)

    st = load_watchlist_state()
    ch = _ensure_channel_state(st, item)
    is_on = bool(resolved.get("is_online"))
    ch["seen_ids"] = resolved.get("initial_seen_ids", [])
    ch["last_checked_at"] = int(time.time())
    ch["is_online"] = is_on
    ch["last_live_status"] = is_on
    ch["live_title"] = resolved.get("live_title") or ""
    ch["live_url"] = item["url"] if is_on else ""
    ch["live_viewers"] = resolved.get("live_viewers")
    save_watchlist_state(st)
    return item


_RESTRICTED_MEDIA_PATTERNS = (
    "subscriber-only",
    "subscriber only",
    "sub-only",
    "sub only",
    "members-only",
    "members only",
    "member-only",
    "member only",
    "join this channel",
    "channel's members",
    "channels members",
    "supporters-only",
    "supporters only",
    "sponsors_only",
    "sponsors only",
    "must be logged into an account that has access",
    "available to this channel's members",
    "badge_style_type_members_only",
    "\"membersonly\":true",
    "requires payment",
    "paid content",
)


def is_subscriber_or_member_only_error(text: str) -> bool:
    """Returns True if an error message or page payload indicates subscriber/members/supporters-only content."""
    low = (text or "").lower()
    if not low:
        return False
    return any(pat in low for pat in _RESTRICTED_MEDIA_PATTERNS)


def _is_twitch_token_restricted(tok: Dict) -> bool:
    """Inspects a Twitch PlaybackAccessToken payload for subscriber-only / forbidden access restrictions."""
    if not isinstance(tok, dict) or not tok:
        return False
    auth = tok.get("authorization") or {}
    if isinstance(auth, dict) and auth.get("forbidden"):
        return True
    chansub = tok.get("chansub") or {}
    if isinstance(chansub, dict):
        restricted = [str(b).lower() for b in (chansub.get("restricted_bitrates") or [])]
        # Subscriber-only Twitch streams/VODs restrict 'chunked' and/or 'audio_only' (or >=3 qualities)
        if restricted and ("chunked" in restricted or "audio_only" in restricted or len(restricted) >= 3):
            return True
    return False


def _is_twitch_vod_subscriber_only(vod_id: str) -> bool:
    """Fast (<0.3s) Twitch GraphQL PlaybackAccessToken check to skip subscriber-only VODs before clipping."""
    vid = re.sub(r"^vod_", "", str(vod_id or "").strip())
    if not vid:
        return False
    try:
        q = (
            'query($id:ID!){videoPlaybackAccessToken(id:$id,'
            'params:{platform:"web",playerBackend:"mediaplayer",playerType:"site"}){value}}'
        )
        raw_val = ((_twitch_gql(q, {"id": vid}).get("data") or {}).get("videoPlaybackAccessToken") or {}).get("value") or ""
        if not raw_val:
            return False
        tok = json.loads(raw_val)
        return _is_twitch_token_restricted(tok)
    except Exception:
        return False


def _is_twitch_live_subscriber_only(login: str) -> bool:
    """Fast (<0.3s) Twitch GraphQL PlaybackAccessToken check to skip subscriber-only live streams."""
    chan = str(login or "").strip().lower()
    if not chan:
        return False
    try:
        q = (
            'query($channelName:String!){streamPlaybackAccessToken(channelName:$channelName,'
            'params:{platform:"web",playerBackend:"mediaplayer",playerType:"site"}){value}}'
        )
        raw_val = ((_twitch_gql(q, {"channelName": chan}).get("data") or {}).get("streamPlaybackAccessToken") or {}).get("value") or ""
        if not raw_val:
            return False
        tok = json.loads(raw_val)
        return _is_twitch_token_restricted(tok)
    except Exception:
        return False


def _is_youtube_html_members_only(html_text: str) -> bool:
    """Detects YouTube members-only / supporters-only streams & uploads from watch/live page HTML."""
    if not html_text:
        return False
    # Inspect playabilityStatus block first (most accurate)
    m_ps = re.search(r'"playabilityStatus":\{.{0,1800}', html_text, re.DOTALL)
    if m_ps:
        ps_chunk = m_ps.group(0)
        if '"status":"UNPLAYABLE"' in ps_chunk or '"status":"LOGIN_REQUIRED"' in ps_chunk:
            if is_subscriber_or_member_only_error(ps_chunk):
                return True
    # Also check explicit members-only badges/flags on the active video metadata
    if '"BADGE_STYLE_TYPE_MEMBERS_ONLY"' in html_text or '"membersOnly":true' in html_text:
        if '"Join this channel to get access to members-only content"' in html_text or '"This video is available to this channel' in html_text:
            return True
    return False


def _is_youtube_video_members_only(video_id: str) -> bool:
    """Fast (<0.6s) watch-page check to skip YouTube members-only / supporters-only uploads."""
    vid = re.sub(r"^yt_", "", str(video_id or "").strip())
    if not vid:
        return False
    try:
        r = requests.get(
            f"https://www.youtube.com/watch?v={vid}",
            headers=_YT_HEADERS,
            cookies=_YT_COOKIES,
            timeout=10,
        )
        return _is_youtube_html_members_only(r.text or "")
    except Exception:
        return False


def _probe_youtube_live(channel_id: str, fallback_name: str = "") -> Dict:
    r_live = requests.get(
        f"https://www.youtube.com/channel/{channel_id}/live",
        headers=_YT_HEADERS,
        cookies=_YT_COOKIES,
        timeout=10,
    )
    txt = r_live.text or ""
    is_restricted = _is_youtube_html_members_only(txt)
    m_pr = re.search(r'"videoDetails":\{"videoId":"([a-zA-Z0-9_-]{11})"(.{0,2200}?)"isLive":true', txt, re.DOTALL)
    m_ov = re.search(r'"playerOverlayVideoDetailsRenderer":\{"title":\{"simpleText":"((?:\\.|[^"\\])+)"\}', txt)
    has_watching = ('" watching now"' in txt) or ('"updatedMetadataEndpoint":{"videoId":"' in txt)
    is_live_now = bool(m_pr or (m_ov and (has_watching or '"isLive":true' in txt)))

    live_vid = None
    live_title = ""
    live_viewers = None
    if is_live_now:
        m_upd = re.search(r'"updatedMetadataEndpoint":\{"videoId":"([a-zA-Z0-9_-]{11})"\}', txt)
        m_like = re.search(r'"likeEndpoint":\{"status":"LIKE","target":\{"videoId":"([a-zA-Z0-9_-]{11})"\}', txt)
        live_vid = (m_pr.group(1) if m_pr else None) or (m_upd.group(1) if m_upd else None) or (m_like.group(1) if m_like else None)

        raw_t = None
        if m_ov:
            raw_t = m_ov.group(1)
        elif m_pr:
            mt = re.search(r'"title":"((?:\\.|[^"\\])+)"', m_pr.group(2))
            if mt:
                raw_t = mt.group(1)
        if not raw_t:
            mt_page = re.search(r"<title>([^<]+)</title>", txt)
            if mt_page:
                raw_t = mt_page.group(1)
        if raw_t:
            try:
                live_title = json.loads(f'"{raw_t}"') if "\\" in raw_t else raw_t
            except Exception:
                live_title = raw_t
            live_title = live_title.replace(" - YouTube", "").strip()
        if not live_title:
            live_title = f"{fallback_name or channel_id} LIVE"

        m_watch = re.search(r'"text":"([\d,\.\s]+)"\},\{"text":" watching now"', txt)
        if m_watch:
            digits = re.sub(r"[^\d]", "", m_watch.group(1))
            if digits:
                live_viewers = int(digits)
        elif m_pr:
            m_vc = re.search(r'"viewCount":"(\d+)"', m_pr.group(2))
            if m_vc:
                try:
                    live_viewers = int(m_vc.group(1))
                except Exception:
                    live_viewers = None
    return {
        "is_online": is_live_now,
        "is_restricted": is_restricted,
        "live_id": live_vid,
        "live_title": live_title,
        "live_url": f"https://www.youtube.com/watch?v={live_vid}" if (is_live_now and live_vid) else (f"https://www.youtube.com/channel/{channel_id}/live" if is_live_now else ""),
        "live_viewers": live_viewers,
    }


def probe_channel_live_status(acc: Dict, include_videos: bool = True) -> Dict:
    """Fast check (<1s) returning current live status, metadata, and latest VOD/uploads for Twitch & YouTube."""
    plat = acc.get("platform")
    cid = acc.get("channel_id") or acc.get("handle")
    disp = acc.get("display_name") or cid

    if plat == "twitch":
        q = (
            "query($login:String!){user(login:$login){stream{id title viewersCount game{name}} "
            "videos(first:3,type:ARCHIVE){edges{node{id title createdAt lengthSeconds}}}}}"
        )
        data = _twitch_gql(q, {"login": str(cid or "").lower()}).get("data", {}).get("user") or {}
        stream = data.get("stream")
        is_online = bool(stream)
        videos = []
        for edge in ((data.get("videos") or {}).get("edges") or []):
            node = edge.get("node") or {}
            vid = node.get("id")
            if vid:
                videos.append({
                    "target_id": f"vod_{vid}",
                    "url": f"https://www.twitch.tv/videos/{vid}",
                    "title": str(node.get("title") or f"{cid} VOD"),
                })
        return {
            "is_online": is_online,
            "is_restricted": _is_twitch_live_subscriber_only(cid) if is_online else False,
            "live_id": str(stream.get("id")) if is_online else None,
            "live_title": str(stream.get("title") or f"{disp} LIVE") if is_online else "",
            "live_url": f"https://www.twitch.tv/{cid}" if is_online else "",
            "live_viewers": stream.get("viewersCount") if is_online else None,
            "videos": videos,
        }

    # YouTube
    live_info = _probe_youtube_live(cid, disp)
    videos = []
    if include_videos and acc.get("watch_videos", True):
        try:
            rss_r = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", headers=_YT_HEADERS, timeout=10)
            if rss_r.status_code == 200:
                root = ET.fromstring(rss_r.text)
                ns = {"yt": "http://www.youtube.com/xml/schemas/2015", "atom": "http://www.w3.org/2005/Atom"}
                for entry in root.findall("atom:entry", ns)[:3]:
                    vid_el = entry.find("yt:videoId", ns)
                    tit_el = entry.find("atom:title", ns)
                    if vid_el is None or not vid_el.text:
                        continue
                    vid = vid_el.text.strip()
                    videos.append({
                        "target_id": f"yt_{vid}",
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "title": (tit_el.text.strip() if tit_el is not None and tit_el.text else disp),
                    })
        except Exception as e:
            logger.warning(f"[Watcher] YouTube RSS probe note ({cid}): {e}")
    live_info["videos"] = videos
    return live_info


def _apply_probe_to_state(ch_state: Dict, info: Dict, now_ts: float) -> None:
    is_on = bool(info.get("is_online"))
    ch_state["is_online"] = is_on
    ch_state["last_live_status"] = is_on
    ch_state["live_title"] = info.get("live_title") or ""
    ch_state["live_url"] = info.get("live_url") or ""
    ch_state["live_viewers"] = info.get("live_viewers")
    ch_state["last_checked_at"] = int(now_ts)


def probe_all_channels_live() -> Dict:
    """Concurrently updates online/offline status for every watched channel (~1s total)."""
    cfg = load_watchlist_config()
    accounts = list(cfg.get("accounts") or [])
    st = load_watchlist_state()
    now_ts = time.time()

    def _one(acc: Dict):
        try:
            return acc["id"], probe_channel_live_status(acc, include_videos=False), None
        except Exception as exc:
            return acc["id"], None, str(exc)[:180]

    if accounts:
        with ThreadPoolExecutor(max_workers=min(6, len(accounts))) as pool:
            for acc, (acc_id, info, err) in zip(accounts, pool.map(_one, accounts)):
                ch_state = _ensure_channel_state(st, acc)
                if info is not None:
                    _apply_probe_to_state(ch_state, info, now_ts)
                    if ch_state.get("last_error") and not ch_state.get("is_clipping"):
                        ch_state["last_error"] = None
                elif err:
                    ch_state["last_checked_at"] = int(now_ts)
                    ch_state["last_error"] = err

    st["last_poll_at"] = int(now_ts)
    save_watchlist_state(st)
    return st


def check_channel_for_trigger(acc: Dict, ch_state: Dict, force_clip_latest: bool = False) -> Optional[Dict]:
    """Fast check (<1s) returning a live-stream or newly-uploaded video trigger if ready to clip."""
    cid = acc.get("channel_id") or acc.get("handle")
    now = time.time()
    seen_ids = list(ch_state.get("seen_ids") or [])
    cooldown_sec = max(0, int(acc.get("cooldown_minutes", 0)) * 60)
    last_live_at = float(ch_state.get("last_live_clipped_at") or 0)

    info = probe_channel_live_status(acc, include_videos=bool(acc.get("watch_videos", True)))
    _apply_probe_to_state(ch_state, info, now)
    plat = (acc.get("platform") or "").lower()
    skipped_restricted = list(ch_state.get("skipped_restricted_ids") or [])

    if info["is_online"] and acc.get("watch_live", True):
        if info.get("is_restricted"):
            logger.info(f"[Watcher] Skipping subscriber/members-only live stream on {acc.get('display_name') or cid}")
            ch_state["last_error"] = None
        elif force_clip_latest or (now - last_live_at >= cooldown_sec):
            return {
                "type": "live",
                "target_id": f"live_{info.get('live_id') or cid}_{int(now // 60)}",
                "url": info.get("live_url") or acc.get("url"),
                "title": info.get("live_title") or f"{acc.get('display_name') or cid} LIVE",
                "is_live": True,
            }

    if acc.get("watch_videos", True):
        for vid_item in info.get("videos") or []:
            tag = vid_item["target_id"]
            if tag in skipped_restricted:
                continue
            if force_clip_latest or (tag not in seen_ids):
                # Skip subscriber-only Twitch VODs and members-only YouTube videos BEFORE launching yt-dlp
                is_sub_only = (
                    _is_twitch_vod_subscriber_only(tag)
                    if plat == "twitch"
                    else (_is_youtube_video_members_only(tag) if plat == "youtube" else False)
                )
                if is_sub_only:
                    logger.info(
                        f"[Watcher] Skipping subscriber/members-only {plat} video {tag} on {acc.get('display_name') or cid}: {vid_item.get('title')}"
                    )
                    if tag not in seen_ids:
                        seen_ids.insert(0, tag)
                        ch_state["seen_ids"] = seen_ids[:60]
                    if tag not in skipped_restricted:
                        skipped_restricted.insert(0, tag)
                        ch_state["skipped_restricted_ids"] = skipped_restricted[:60]
                    ch_state["last_error"] = None
                    continue
                return {
                    "type": "video",
                    "target_id": tag,
                    "url": vid_item["url"],
                    "title": vid_item["title"],
                    "is_live": False,
                }
    return None


def _resolve_target_ig_account(target_account_id: Optional[str] = None) -> Optional[Dict]:
    if target_account_id:
        acc = account_store.get_account(target_account_id, include_secrets=True)
        if acc:
            return acc
    return account_store.get_first_account_by_mode("clipping", include_secrets=True)


def _upload_video_to_host(file_path: str) -> str:
    return instagram_client.stage_media_public_url(file_path, is_video=True)


def _video_file_fingerprint(video_path: str) -> str:
    """Fast partial SHA-256 fingerprint (file size + head 256KB + tail 256KB) to prevent duplicate uploads."""
    if not video_path or not os.path.isfile(video_path):
        return ""
    try:
        size = os.path.getsize(video_path)
        chunk = 262144
        h = hashlib.sha256()
        h.update(f"{size}:".encode("ascii"))
        with open(video_path, "rb") as f:
            h.update(f.read(chunk))
            if size > chunk:
                f.seek(max(0, size - chunk))
                h.update(f.read(chunk))
        return f"sha256:{h.hexdigest()}"
    except Exception:
        return ""


def _ensure_valid_ig_caption(
    caption: str,
    hook: str = "",
    title: str = "",
    account_name: str = "",
    platform: str = "twitch",
    constant_hashtags: str = "",
    recent_captions: Optional[List[str]] = None,
) -> str:
    """Guarantees non-empty IG Reels description text, deduplicated <=20 hashtags, and unique recent caption."""
    raw_cap = (caption or "").encode("utf-8", "ignore").decode("utf-8").strip()
    tokens = re.findall(r"\S+", raw_cap)
    orig_tags = [t.rstrip(".,!?;:") for t in tokens if t.startswith("#") and len(t.rstrip(".,!?;:")) > 1]
    non_tag_words = [t for t in tokens if not t.startswith("#")]
    eff_const = _format_constant_hashtags(constant_hashtags)

    if len(non_tag_words) < 2 or len(" ".join(non_tag_words)) < 8:
        eff_cap = supoclip_agent._build_default_caption(
            hook or title or "VIRAL STREAM MOMENT",
            title or hook or "Live Stream Highlight",
            "",
            platform or "twitch",
            uploader=account_name or "",
        )
        if orig_tags:
            low_existing = {t.lower() for t in re.findall(r"#\w+", eff_cap)}
            extra_tags = [t for t in orig_tags if t.lower() not in low_existing]
            if extra_tags:
                eff_cap = f"{eff_cap}\n{' '.join(extra_tags)}".strip()
        if not eff_const:
            eff_const = _format_constant_hashtags(load_watchlist_config().get("constant_hashtags") or "")
    else:
        eff_cap = raw_cap

    if eff_const:
        eff_cap = apply_constant_hashtags_to_caption(eff_cap, eff_const)

    # Deduplicate hashtags case-insensitively and cap total hashtags at 20
    seen_tags = set()
    cleaned_lines: List[str] = []
    for ln in eff_cap.splitlines():
        if not ln.strip():
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        out_words = []
        for w in ln.split(" "):
            if not w:
                continue
            if w.startswith("#") and len(w) > 1:
                core = w.rstrip(".,!?;:")
                low = core.lower()
                if low in seen_tags or len(seen_tags) >= 20:
                    continue
                seen_tags.add(low)
                out_words.append(w)
            else:
                out_words.append(w)
        if out_words:
            cleaned_lines.append(" ".join(out_words))
    eff_cap = re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned_lines)).strip()

    if recent_captions:
        norm_cur = " ".join(eff_cap.lower().split())
        recent_norms = {" ".join((rc or "").encode("utf-8", "ignore").decode("utf-8").lower().split()) for rc in recent_captions if rc}
        if norm_cur in recent_norms:
            hint = (hook or title or account_name or "Stream Highlight").strip()[:80]
            if hint and hint.lower() not in eff_cap.lower():
                eff_cap = f"{eff_cap}\n🎬 {hint}".strip()
            else:
                eff_cap = f"{eff_cap}\n🎬 {account_name or 'Live Clip'} #{len(recent_norms) + 1}".strip()

    if len(eff_cap) > 2000:
        eff_cap = eff_cap[:1997].rsplit(" ", 1)[0].strip() + "..."
    return eff_cap


def _normalize_hook_text(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def _normalize_caption_body(text: str) -> str:
    return " ".join(w.lower() for w in re.findall(r"\S+", str(text or "")) if not w.startswith("#"))


def _parse_ig_timestamp_epoch(ts_str: str) -> int:
    from datetime import datetime
    raw = str(ts_str or "").strip()
    if not raw:
        return 0
    norm = re.sub(r"([+-]\d{2}):(\d{2})$", r"\1\2", raw.replace("Z", "+0000"))
    try:
        return int(datetime.strptime(norm, "%Y-%m-%dT%H:%M:%S%z").timestamp())
    except Exception:
        return 0


def sync_state_from_live_instagram(
    st: Optional[Dict] = None,
    force_refresh: bool = False,
    max_cache_age_sec: float = 20.0,
    target_account_id: Optional[str] = None,
) -> Dict:
    """Reconciles publish state against live Instagram Reels for the given (or default) account."""
    account = _resolve_target_ig_account(target_account_id)
    if not account:
        last_at = _get_last_ig_published_at(st or {}, target_account_id)
        return {"max_published_at": last_at, "posts": []}

    acc_key = str(account["id"])
    parsed_posts: List[Dict] = []
    max_live_ts = 0
    with _LIVE_IG_LOCK:
        now = time.time()
        cached = _LIVE_IG_MEDIA_CACHE_BY_ACCOUNT.get(acc_key) or {"ts": 0.0, "max_published_at": 0, "posts": []}
        if (not force_refresh) and cached["ts"] > 0 and (now - float(cached["ts"])) < max_cache_age_sec:
            parsed_posts = list(cached.get("posts") or [])
            max_live_ts = int(cached.get("max_published_at") or 0)
        else:
            try:
                raw_posts = instagram_client.get_user_media(account, limit=15, timeout=15)
                for p in raw_posts:
                    if not isinstance(p, dict) or not p.get("id"):
                        continue
                    pid = str(p["id"]).strip()
                    pcap = str(p.get("caption") or "").strip()
                    ts_epoch = _parse_ig_timestamp_epoch(p.get("timestamp") or "")
                    norm_body = _normalize_caption_body(pcap)
                    parsed_posts.append({
                        "id": pid,
                        "published_id": pid,
                        "target_account_id": acc_key,
                        "caption": pcap,
                        "norm_body": norm_body,
                        "permalink": str(p.get("permalink") or ""),
                        "timestamp": ts_epoch,
                        "timestamp_epoch": ts_epoch,
                        "status": "published",
                    })
                    if ts_epoch > max_live_ts:
                        max_live_ts = ts_epoch
                _LIVE_IG_MEDIA_CACHE_BY_ACCOUNT[acc_key] = {
                    "ts": time.time(),
                    "max_published_at": max_live_ts,
                    "posts": parsed_posts,
                }
            except Exception as le:
                logger.debug(f"[Watcher] Live IG media sync note ({acc_key}): {le}")
                parsed_posts = list(cached.get("posts") or [])
                max_live_ts = int(cached.get("max_published_at") or 0)

    if st is not None:
        by_acc = st.setdefault("last_ig_published_at_by_account", {})
        if max_live_ts > int(by_acc.get(acc_key) or 0):
            by_acc[acc_key] = max_live_ts
        if max_live_ts > int(st.get("last_ig_published_at") or 0):
            st["last_ig_published_at"] = max_live_ts
        led = list(st.get("published_ledger") or [])
        seen_pub_ids = {str(e.get("published_id") or "").strip() for e in led if isinstance(e, dict) and e.get("published_id")}
        for p in parsed_posts:
            pid = p["published_id"]
            if pid in seen_pub_ids:
                continue
            led.append({
                "published_id": pid,
                "target_account_id": acc_key,
                "caption": p["caption"],
                "norm_body": p["norm_body"],
                "permalink": p["permalink"],
                "status": "published",
                "timestamp": p["timestamp_epoch"],
            })
            seen_pub_ids.add(pid)
        st["published_ledger"] = sorted(
            [e for e in led if isinstance(e, dict)],
            key=lambda x: int(x.get("timestamp") or 0),
            reverse=True,
        )[:200]

    return {"max_published_at": max_live_ts, "posts": parsed_posts}


def _ledger_entry_matches(entry: Dict, clip_id: Optional[str], base_fname: str, video_hash: str) -> bool:
    if not isinstance(entry, dict):
        return False
    e_cid = str(entry.get("clip_id") or "").strip()
    e_fname = re.sub(r"\.ig\.mp4$", ".mp4", os.path.basename(str(entry.get("filename") or "")))
    e_hash = str(entry.get("video_hash") or "").strip()
    if clip_id and e_cid and e_cid == str(clip_id).strip():
        return True
    if base_fname and e_fname and e_fname == base_fname:
        return True
    if video_hash and e_hash and e_hash == video_hash:
        return True
    return False


def _find_ledger_duplicate(
    st: Dict,
    clip_id: Optional[str],
    filename: str,
    video_hash: str,
    hook: str = "",
    caption: str = "",
    target_account_id: Optional[str] = None,
) -> Optional[Dict]:
    """Returns matching ledger/live-IG/event entry if clip_id, file, hash, hook, or caption body was already published."""
    base_fname = re.sub(r"\.ig\.mp4$", ".mp4", os.path.basename(filename or ""))
    norm_hook = _normalize_hook_text(hook)
    norm_body = _normalize_caption_body(caption)
    now_ts = int(time.time())

    live_posts: List[Dict] = []
    if target_account_id and target_account_id in _LIVE_IG_MEDIA_CACHE_BY_ACCOUNT:
        live_posts = list(_LIVE_IG_MEDIA_CACHE_BY_ACCOUNT[target_account_id].get("posts") or [])
    else:
        for cache_item in _LIVE_IG_MEDIA_CACHE_BY_ACCOUNT.values():
            live_posts.extend(cache_item.get("posts") or [])

    candidates = list(st.get("published_ledger") or []) + live_posts
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        e_acc = str(entry.get("target_account_id") or "").strip()
        if target_account_id and e_acc and e_acc != target_account_id:
            continue
        if entry.get("status") == "in_flight" and (now_ts - int(entry.get("timestamp") or 0)) > 600:
            continue
        if _ledger_entry_matches(entry, clip_id, base_fname, video_hash):
            return entry
        e_cap = str(entry.get("caption") or "")
        if len(norm_hook) >= 10:
            e_hook_norm = _normalize_hook_text(entry.get("hook") or "")
            if e_hook_norm and e_hook_norm == norm_hook:
                return entry
            if e_cap and any(_normalize_hook_text(ln) == norm_hook for ln in e_cap.splitlines() if ln.strip()):
                return entry
        if len(norm_body) >= 24:
            e_body = str(entry.get("norm_body") or _normalize_caption_body(e_cap))
            if e_body and norm_body[:45] in e_body:
                return entry
    if clip_id:
        for ev in (st.get("recent_events") or []):
            if isinstance(ev, dict) and ev.get("published") and ev.get("clip_id") == clip_id:
                if not target_account_id or not ev.get("target_account_id") or ev.get("target_account_id") == target_account_id:
                    return ev
    return None


def publish_clip_to_instagram(
    video_path: str,
    caption: str,
    clip_id: Optional[str] = None,
    hook: str = "",
    title: str = "",
    account_name: str = "",
    platform: str = "twitch",
    force_publish: bool = False,
    target_account_id: Optional[str] = None,
) -> Dict:
    """Publishes a rendered 9:16 MP4 directly to the target Instagram account with dedup ledger & interval gate."""
    account = _resolve_target_ig_account(target_account_id)
    if not account:
        raise RuntimeError("No Instagram account connected for auto-publish. Connect an account in the dashboard.")

    acc_key = str(account["id"])
    base_fname = re.sub(r"\.ig\.mp4$", ".mp4", os.path.basename(video_path))
    v_hash = _video_file_fingerprint(video_path)
    st_pre = load_watchlist_state()
    live_ig = sync_state_from_live_instagram(st_pre, force_refresh=True, target_account_id=acc_key)

    cfg_cur = load_watchlist_config()
    if is_publish_paused(cfg_cur):
        raise RuntimeError("Publishing is paused: click Resume Publishing in the queue section to resume posting Reels.")
    recent_caps = [
        x.get("caption", "")
        for x in (st_pre.get("published_ledger") or [])[:25]
        if isinstance(x, dict) and (not x.get("target_account_id") or x.get("target_account_id") == acc_key)
    ]
    acc_const_tags = " ".join(
        p for p in (cfg_cur.get("constant_hashtags") or "", account.get("constant_hashtags") or "") if p
    ).strip()
    final_caption = _ensure_valid_ig_caption(
        caption,
        hook=hook,
        title=title,
        account_name=account_name or account.get("username") or "",
        platform=platform,
        constant_hashtags=acc_const_tags,
        recent_captions=recent_caps,
    )

    dup = _find_ledger_duplicate(
        st_pre,
        clip_id,
        base_fname,
        v_hash,
        hook=hook,
        caption=(caption or final_caption),
        target_account_id=acc_key,
    ) or _find_ledger_duplicate(
        st_pre,
        clip_id,
        base_fname,
        v_hash,
        hook=hook,
        caption=final_caption,
        target_account_id=acc_key,
    )
    if dup:
        save_watchlist_state(st_pre)
        raise RuntimeError(f"Duplicate publish prevented: {clip_id or base_fname or hook} already {dup.get('status') or 'published'}")

    eff_last_pub = max(_get_last_ig_published_at(st_pre, acc_key), int(live_ig.get("max_published_at") or 0))
    now_ts = int(time.time())
    interval_sec = get_publish_interval_seconds(cfg_cur)
    if (not force_publish) and eff_last_pub > 0 and (now_ts - eff_last_pub) < interval_sec:
        st_pre.setdefault("last_ig_published_at_by_account", {})[acc_key] = eff_last_pub
        st_pre["last_ig_published_at"] = max(int(st_pre.get("last_ig_published_at") or 0), eff_last_pub)
        save_watchlist_state(st_pre)
        raise RuntimeError(
            f"{interval_sec // 3600}h interval active: last Reel published {now_ts - eff_last_pub}s ago (< {interval_sec}s)"
        )

    in_flight_ts = int(time.time())
    ledger_entry = {
        "clip_id": clip_id,
        "target_account_id": acc_key,
        "filename": base_fname,
        "video_hash": v_hash,
        "hook": hook,
        "caption": final_caption,
        "status": "in_flight",
        "timestamp": in_flight_ts,
    }
    st_pre["published_ledger"] = [ledger_entry] + list(st_pre.get("published_ledger") or [])
    save_watchlist_state(st_pre)

    norm_path = f"{video_path}.ig.mp4"
    sanitized = video_path
    try:
        v_info = supoclip_agent.probe_video_info(video_path)
        v_fps = float(v_info.get("fps") or 30.0)
    except Exception:
        v_fps = 30.0
    fps_args = ["-r", "30", "-vsync", "cfr"] if v_fps < 29.5 else ["-vsync", "cfr"]
    try:
        good_sec = supoclip_agent.find_first_non_blank_sec(video_path, 0.0, 4.0)
    except Exception:
        good_sec = 0.0
    seek_args = ["-ss", f"{good_sec:.2f}"] if good_sec > 0.02 else []
    try:
        p = subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error", *seek_args, "-i", video_path,
                "-map_metadata", "-1", "-map_chapters", "-1",
                *fps_args,
                "-c:v", "libx264", "-crf", "23", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-profile:v", "main", "-level", "4.1",
                "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-movflags", "+faststart",
                norm_path,
            ],
            capture_output=True, text=True, timeout=90,
        )
        if p.returncode == 0 and os.path.exists(norm_path) and os.path.getsize(norm_path) > 1024:
            sanitized = norm_path
    except Exception:
        pass

    ig_confirmed = False
    try:
        video_url = _upload_video_to_host(sanitized)
        pub_out = instagram_client.publish_media(
            account=account,
            media_url=video_url,
            media_type="VIDEO",
            caption=final_caption,
            share_to_feed=True,
        )
        published_id = pub_out["published_id"]
        permalink = pub_out["permalink"]
        ig_confirmed = True

        pub_now = int(time.time())
        st_done = load_watchlist_state()
        filtered_led = [
            e for e in (st_done.get("published_ledger") or [])
            if not _ledger_entry_matches(e, clip_id, base_fname, v_hash)
        ]
        st_done["published_ledger"] = [{
            "clip_id": clip_id,
            "target_account_id": acc_key,
            "filename": base_fname,
            "video_hash": v_hash,
            "hook": hook,
            "caption": final_caption,
            "status": "published",
            "published_id": published_id,
            "permalink": permalink,
            "timestamp": pub_now,
        }] + filtered_led
        st_done.setdefault("last_ig_published_at_by_account", {})[acc_key] = pub_now
        st_done["last_ig_published_at"] = pub_now
        save_watchlist_state(st_done)

        if clip_id:
            supoclip_agent.mark_clip_published(clip_id=clip_id, filename=os.path.basename(video_path), permalink=permalink)
        return {
            "published_id": published_id,
            "permalink": permalink,
            "video_url": video_url,
            "caption": final_caption,
            "target_account_id": acc_key,
        }
    finally:
        if not ig_confirmed:
            try:
                st_clean = load_watchlist_state()
                st_clean["published_ledger"] = [
                    e for e in (st_clean.get("published_ledger") or [])
                    if not (
                        isinstance(e, dict)
                        and e.get("status") == "in_flight"
                        and _ledger_entry_matches(e, clip_id, base_fname, v_hash)
                    )
                ]
                st_clean["_removed_ledger_keys"] = {k for k in (clip_id, base_fname, v_hash) if k}
                save_watchlist_state(st_clean)
            except Exception:
                pass
        if os.path.exists(norm_path):
            try:
                os.remove(norm_path)
            except Exception:
                pass


def _score_clip_candidate(clip: Dict) -> float:
    base = float(clip.get("virality_score") or 80.0)
    vm = clip.get("viral_metrics") or {}
    z_bonus = min(8.0, float(vm.get("peak_z") or 0.0) * 1.6)
    jump_bonus = 3.0 if float(vm.get("db_jump") or 0.0) >= 6.5 else 0.0
    vis_val = vm.get("visual_z")
    visual_bonus = min(7.0, float(vis_val or 0.0) * 2.2)
    vocal_bonus = min(5.0, float(vm.get("vocal_hype_z") or 0.0) * 1.2)
    dur = float(clip.get("duration") or 20.0)
    dur_bonus = 4.0 if 14.0 <= dur <= 42.0 else (1.5 if dur >= 13.0 else -8.0)
    wc = int(clip.get("word_count") or 0)
    speech_bonus = min(6.0, wc / 10.0) if wc >= 5 else -10.0
    low_motion_pen = -8.0 if (vis_val is not None and float(vis_val) < 0.35) else 0.0
    hook_words = len(str(clip.get("hook") or "").split())
    hook_bonus = 2.0 if hook_words >= 2 else 0.0
    return base + z_bonus + jump_bonus + visual_bonus + vocal_bonus + dur_bonus + speech_bonus + low_motion_pen + hook_bonus


def select_best_clip_from_batch(clips: List[Dict], acc: Optional[Dict] = None) -> Tuple[Dict, str]:
    """Ranks a batch of candidate clips strictly and picks the single strongest non-duplicate Reel for Instagram."""
    if not clips:
        raise ValueError("Cannot select best clip from empty batch.")

    try:
        st_chk = load_watchlist_state()
        q_items = st_chk.get("publish_queue") or []
        fresh_clips = []
        for c in clips:
            cid_c = c.get("clip_id")
            fn_c = c.get("filename") or ""
            hk_c = c.get("hook") or ""
            cap_c = c.get("caption") or ""
            if _find_ledger_duplicate(st_chk, cid_c, fn_c, "", hook=hk_c, caption=cap_c):
                continue
            hk_norm = _normalize_hook_text(hk_c)
            in_q = any(
                isinstance(q, dict) and (
                    (cid_c and q.get("clip_id") == cid_c)
                    or (fn_c and os.path.basename(str(q.get("filename") or "")) == os.path.basename(fn_c))
                    or (len(hk_norm) >= 10 and _normalize_hook_text(q.get("hook") or "") == hk_norm)
                )
                for q in q_items
            )
            if not in_q:
                fresh_clips.append(c)
        if fresh_clips:
            clips = fresh_clips
    except Exception:
        pass

    if len(clips) == 1:
        return clips[0], "Single clip in batch"

    ranked = sorted(clips, key=_score_clip_candidate, reverse=True)
    best = ranked[0]
    reason = f"Highest score ({_score_clip_candidate(best):.1f}; virality={best.get('virality_score')})"

    env = _load_env_map()
    gemini_key = env.get("GEMINI_API_KEY", "")
    if gemini_key:
        try:
            summary = [
                {
                    "idx": i + 1,
                    "clip_id": c.get("clip_id"),
                    "hook": c.get("hook"),
                    "title": c.get("title"),
                    "duration": c.get("duration"),
                    "virality_score": c.get("virality_score"),
                    "word_count": c.get("word_count", 0),
                    "viral_metrics": c.get("viral_metrics") or {},
                    "reason": str(c.get("reason") or "")[:120],
                }
                for i, c in enumerate(clips)
            ]
            prompt = (
                "Act as a STRICT Viral Reels Editor for Instagram. Pick the SINGLE most explosive vertical Reel from these candidates.\n"
                "STRICTLY REJECT mundane chat reading/arguments, slow shop/menu browsing, calm chit-chat, or low-action filler.\n"
                "Prefer high-action visual chaos + genuine shock/laughter/screaming reactions (high visual_z + vocal_hype_z) and clean 14-40s pacing.\n"
                f"Channel: {(acc or {}).get('display_name', '')}.\nCandidates: {json.dumps(summary, ensure_ascii=False)}\n"
                'Return strict JSON: {"best_idx": <1-based int>, "approved": <true/false>, "strict_score": <0-100>, "why": "<short reason>"}'
            )
            url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-lite-latest:generateContent"
            r = requests.post(
                url,
                headers={"x-goog-api-key": gemini_key, "Content-Type": "application/json"},
                json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"responseMimeType": "application/json", "temperature": 0.15}},
                timeout=15,
            )
            if r.status_code == 200:
                txt = (((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [{}])[0].get("text", "")
                picked = json.loads(txt)
                idx_1 = int(picked.get("best_idx", 0))
                strict_score = picked.get("strict_score")
                approved = bool(picked.get("approved", True))
                if 1 <= idx_1 <= len(clips) and (approved or strict_score is None or int(strict_score) >= 70):
                    best = clips[idx_1 - 1]
                    why = str(picked.get("why") or "").strip()
                    tag_s = f" [Strict: {int(strict_score)}/100]" if strict_score is not None else ""
                    reason = (why or f"AI selected clip #{idx_1}/{len(clips)}") + tag_s
        except Exception as ge:
            logger.debug(f"[Watcher] Gemini batch rank fallback: {ge}")

    return best, reason


def _get_last_ig_published_at(st: Dict, target_account_id: Optional[str] = None) -> int:
    if target_account_id:
        by_acc = st.get("last_ig_published_at_by_account") or {}
        ts = int(by_acc.get(target_account_id) or 0)
        if ts > 0:
            return ts
        for ev in (st.get("recent_events") or []):
            if isinstance(ev, dict) and ev.get("published") and ev.get("target_account_id") == target_account_id:
                try:
                    ts = max(ts, int(ev.get("timestamp") or 0))
                except Exception:
                    pass
        if ts > 0:
            st.setdefault("last_ig_published_at_by_account", {})[target_account_id] = ts
        return ts

    last_ts = int(st.get("last_ig_published_at") or 0)
    if last_ts > 0:
        return last_ts
    for ev in (st.get("recent_events") or []):
        if isinstance(ev, dict) and ev.get("published"):
            try:
                last_ts = max(last_ts, int(ev.get("timestamp") or 0))
            except Exception:
                pass
    if last_ts > 0:
        st["last_ig_published_at"] = last_ts
    return last_ts


def _resolve_queue_item_path(it: Dict) -> Optional[str]:
    explicit = str(it.get("file_path") or "").strip()
    if explicit:
        resolved = config.safe_resolve_under(config.get_data_dir(), explicit)
        if resolved and os.path.isfile(resolved):
            return resolved
    fname = os.path.basename(str(it.get("filename") or ""))
    if fname:
        cand = os.path.join(supoclip_agent.SUPOCLIP_CLIPS_DIR, fname)
        if os.path.isfile(cand):
            return cand
    return None


def _recompute_queue_schedule(st: Dict, interval_sec: Optional[int] = None) -> List[Dict]:
    if interval_sec is None:
        interval_sec = get_publish_interval_seconds()
    raw_q = st.get("publish_queue") or []
    cleaned: List[Dict] = []
    seen_cids = set()
    seen_fnames = set()
    seen_hashes = set()
    seen_hooks = set()
    for it in raw_q:
        if not isinstance(it, dict) or not it.get("filename"):
            continue
        cid = str(it.get("clip_id") or "").strip()
        base_fn = re.sub(r"\.ig\.mp4$", ".mp4", os.path.basename(it["filename"]))
        vhash = str(it.get("video_hash") or "").strip()
        nhook = _normalize_hook_text(it.get("hook") or "")
        t_acc = str(it.get("target_account_id") or "").strip()
        dedup_scope = t_acc or "default"
        if (
            (cid and (dedup_scope, cid) in seen_cids)
            or (base_fn and (dedup_scope, base_fn) in seen_fnames)
            or (vhash and (dedup_scope, vhash) in seen_hashes)
            or (len(nhook) >= 10 and (dedup_scope, nhook) in seen_hooks)
        ):
            continue
        if not _resolve_queue_item_path(it):
            continue
        if _find_ledger_duplicate(
            st,
            cid or None,
            base_fn,
            vhash,
            hook=it.get("hook") or "",
            caption=it.get("caption") or "",
            target_account_id=(t_acc or None),
        ):
            continue
        if cid:
            seen_cids.add((dedup_scope, cid))
        if base_fn:
            seen_fnames.add((dedup_scope, base_fn))
        if vhash:
            seen_hashes.add((dedup_scope, vhash))
        if len(nhook) >= 10:
            seen_hooks.add((dedup_scope, nhook))
        cleaned.append(it)

    max_q = 30 if is_publish_paused() else 12
    if len(cleaned) > max_q:
        ranked_keep = sorted(cleaned, key=lambda x: float(x.get("virality_score") or 0), reverse=True)[:max_q]
        keep_ids = {x.get("queue_id") for x in ranked_keep}
        for drop in cleaned:
            if drop.get("queue_id") not in keep_ids and drop.get("clip_id"):
                try:
                    supoclip_agent.delete_clip(drop["clip_id"])
                except Exception:
                    pass
        cleaned = [x for x in cleaned if x.get("queue_id") in keep_ids]

    now_ts = int(time.time())
    prev_slot_by_acc: Dict[str, int] = {}
    first_in_acc: set[str] = set()
    for it in cleaned:
        t_acc = str(it.get("target_account_id") or "").strip() or "_global"
        if t_acc not in prev_slot_by_acc:
            prev_slot_by_acc[t_acc] = _get_last_ig_published_at(st, None if t_acc == "_global" else t_acc)
        last_or_prev = prev_slot_by_acc[t_acc]
        if t_acc not in first_in_acc:
            first_in_acc.add(t_acc)
            slot = max(now_ts, last_or_prev + interval_sec) if last_or_prev > 0 else now_ts
        else:
            slot = max(now_ts, last_or_prev + interval_sec)
        it["scheduled_publish_at"] = int(slot)
        prev_slot_by_acc[t_acc] = int(slot)

    st["publish_queue"] = cleaned
    return cleaned


def enqueue_or_publish_clip(
    st: Dict,
    best_clip: Dict,
    pick_reason: str,
    acc: Dict,
    trig: Optional[Dict] = None,
    c_path: Optional[str] = None,
    enqueue_only: bool = False,
    whop_campaign_id: Optional[str] = None,
    whop_campaign_title: str = "",
    whop_payout_rate: float = 0.0,
    whop_source_url: str = "",
    whop_submission_window_min: int = 30,
) -> Dict:
    """
    Publishes immediately only if >= interval_sec has elapsed since the last Instagram publish
    for target_account_id and no pending items exist for that account (unless enqueue_only=True);
    otherwise places the clip into the anti-spam publish queue.
    """
    now_ts = int(time.time())
    fname = os.path.basename(best_clip["filename"])
    clip_fp = c_path or os.path.join(supoclip_agent.SUPOCLIP_CLIPS_DIR, fname)
    v_hash = _video_file_fingerprint(clip_fp)
    cfg = load_watchlist_config()

    resolved_ig = _resolve_target_ig_account(acc.get("target_account_id") or best_clip.get("target_account_id"))
    target_acc_id = str((resolved_ig or {}).get("id") or acc.get("target_account_id") or "").strip()
    ig_const = (resolved_ig or {}).get("constant_hashtags") or ""
    combined_const = " ".join(
        p for p in (cfg.get("constant_hashtags") or "", acc.get("constant_hashtags") or "", ig_const) if p
    ).strip()
    recent_caps = [
        x.get("caption", "")
        for x in (st.get("published_ledger") or [])[:25]
        if isinstance(x, dict) and (not target_acc_id or not x.get("target_account_id") or x.get("target_account_id") == target_acc_id)
    ]
    valid_caption = _ensure_valid_ig_caption(
        best_clip.get("caption") or "",
        hook=best_clip.get("hook") or "",
        title=best_clip.get("title") or "",
        account_name=(resolved_ig or {}).get("username") or acc.get("display_name") or acc.get("handle") or "",
        platform=acc.get("platform") or "twitch",
        constant_hashtags=combined_const,
        recent_captions=recent_caps,
    )
    best_clip["caption"] = valid_caption

    queue_item = {
        "queue_id": f"q_{best_clip.get('clip_id') or now_ts}_{int(time.time() * 1000) % 1000}",
        "clip_id": best_clip.get("clip_id"),
        "target_account_id": target_acc_id,
        "target_username": (resolved_ig or {}).get("username") or "",
        "filename": fname,
        "file_path": os.path.abspath(clip_fp),
        "video_hash": v_hash,
        "caption": valid_caption,
        "hook": best_clip.get("hook") or "",
        "title": best_clip.get("title") or "",
        "virality_score": best_clip.get("virality_score") or 90,
        "pick_reason": pick_reason,
        "account_id": acc.get("id"),
        "account_name": acc.get("display_name") or acc.get("handle") or "",
        "platform": acc.get("platform") or "",
        "source_url": (trig or {}).get("url") or best_clip.get("source_url") or acc.get("url") or "",
        "source_title": (trig or {}).get("title") or best_clip.get("source_title") or "",
        "queued_at": now_ts,
        "attempts": 0,
        "last_attempt_at": 0,
        "publish_error": None,
        "whop_campaign_id": whop_campaign_id or "",
        "whop_campaign_title": whop_campaign_title or "",
        "whop_payout_rate": float(whop_payout_rate or 0.0),
        "whop_source_url": whop_source_url or "",
        "whop_submission_window_min": int(whop_submission_window_min or 30),
    }

    sync_state_from_live_instagram(st, force_refresh=False, target_account_id=(target_acc_id or None))
    if _find_ledger_duplicate(
        st,
        queue_item.get("clip_id"),
        fname,
        v_hash,
        hook=queue_item.get("hook") or "",
        caption=queue_item.get("caption") or "",
        target_account_id=(target_acc_id or None),
    ):
        return {"published": False, "queued": False, "duplicate_blocked": True}

    with _QUEUE_LOCK:
        interval_sec = get_publish_interval_seconds(cfg)
        _recompute_queue_schedule(st, interval_sec=interval_sec)
        q_list = st.get("publish_queue") or []
        acc_queue = [x for x in q_list if str(x.get("target_account_id") or "") == target_acc_id]
        last_pub = _get_last_ig_published_at(st, target_acc_id or None)
        paused = is_publish_paused(cfg)
        due_now = (
            (not paused)
            and (not enqueue_only)
            and (not acc_queue)
            and (last_pub == 0 or (now_ts - last_pub) >= interval_sec)
        )

        if due_now:
            pub_res = publish_clip_to_instagram(
                clip_fp,
                queue_item["caption"],
                clip_id=queue_item.get("clip_id"),
                hook=queue_item.get("hook") or "",
                title=queue_item.get("title") or "",
                account_name=queue_item.get("account_name") or "",
                platform=queue_item.get("platform") or "twitch",
                target_account_id=(target_acc_id or None),
            )
            pub_ts = int(time.time())
            if target_acc_id:
                st.setdefault("last_ig_published_at_by_account", {})[target_acc_id] = pub_ts
            st["last_ig_published_at"] = pub_ts
            permalink_now = (pub_res or {}).get("permalink")
            if whop_campaign_id and permalink_now:
                try:
                    import whop_campaign_agent
                    whop_campaign_agent.handle_post_publish_whop_submission(
                        campaign_id=whop_campaign_id,
                        permalink=permalink_now,
                        campaign_title=whop_campaign_title,
                        payout_rate=whop_payout_rate,
                        clip_id=queue_item.get("clip_id") or "",
                        filename=fname,
                        source_url=whop_source_url or queue_item.get("source_url") or "",
                        submission_window_min=whop_submission_window_min,
                    )
                except Exception:
                    pass
            return {
                "published": True,
                "queued": False,
                "permalink": permalink_now,
                "published_id": (pub_res or {}).get("published_id"),
            }

        already_q = any(
            isinstance(x, dict) and str(x.get("target_account_id") or "") == target_acc_id and (
                (queue_item.get("clip_id") and x.get("clip_id") == queue_item.get("clip_id"))
                or x.get("filename") == fname
                or (v_hash and x.get("video_hash") == v_hash)
            )
            for x in q_list
        )
        if not already_q:
            q_list.append(queue_item)
            st["publish_queue"] = q_list
            _recompute_queue_schedule(st)
            save_watchlist_state(st)
        return {
            "published": False,
            "queued": True,
            "queue_id": queue_item["queue_id"],
            "queue_position": len(st["publish_queue"]),
            "scheduled_publish_at": queue_item.get("scheduled_publish_at"),
        }


def enqueue_manual_media(
    target_account_id: str,
    file_path: str,
    caption: str,
    title: str = "Studio Reel",
) -> Dict:
    """Adds a manually uploaded/generated Reel to the account's anti-spam publish queue."""
    account = _resolve_target_ig_account(target_account_id)
    if not account:
        raise ValueError("Target Instagram account not found.")
    if not os.path.isfile(file_path):
        raise FileNotFoundError("Media file does not exist.")
    st = load_watchlist_state()
    best_clip = {
        "clip_id": f"ugc_{int(time.time())}_{int(time.time() * 1000) % 1000}",
        "filename": os.path.basename(file_path),
        "caption": caption,
        "hook": "",
        "title": title,
        "virality_score": 95,
        "target_account_id": account["id"],
    }
    pseudo_acc = {
        "id": f"manual_{account['id']}",
        "target_account_id": account["id"],
        "display_name": account.get("username") or account.get("name") or "",
        "platform": "studio",
    }
    return enqueue_or_publish_clip(st, best_clip, "Manual Studio Queue", pseudo_acc, c_path=file_path, enqueue_only=True)


def process_publish_queue(force_queue_id: Optional[str] = None) -> Dict:
    """Publishes the next due queued Reel when >= interval_sec has passed since last IG publish."""
    acquired = _QUEUE_LOCK.acquire(blocking=bool(force_queue_id))
    if not acquired:
        return {"published": False, "busy": True}
    try:
        cfg = load_watchlist_config()
        st = load_watchlist_state()
        for t_acc_id in {str(x.get("target_account_id") or "").strip() for x in (st.get("publish_queue") or []) if isinstance(x, dict)}:
            sync_state_from_live_instagram(st, force_refresh=False, target_account_id=(t_acc_id or None))

        prev_q_len = len(st.get("publish_queue") or [])
        prev_pub = int(st.get("last_ig_published_at") or 0)
        q_list = _recompute_queue_schedule(st)
        if len(q_list) != prev_q_len or int(st.get("last_ig_published_at") or 0) != prev_pub:
            save_watchlist_state(st)
        if is_publish_paused(cfg):
            return {"published": False, "paused": True, "queue_len": len(q_list)}
        if not q_list:
            return {"published": False, "queue_len": 0}

        now_ts = int(time.time())
        interval_sec = get_publish_interval_seconds(cfg)
        if force_queue_id:
            target = next((x for x in q_list if x.get("queue_id") == force_queue_id), None)
            if not target:
                return {"published": False, "error": "Queued clip not found", "queue_len": len(q_list)}
        else:
            target = None
            min_due_in: Optional[int] = None
            for cand in q_list:
                t_acc = str(cand.get("target_account_id") or "").strip() or None
                last_pub = _get_last_ig_published_at(st, t_acc)
                if last_pub > 0 and (now_ts - last_pub) < interval_sec:
                    wait_s = max(0, (last_pub + interval_sec) - now_ts)
                    min_due_in = wait_s if min_due_in is None else min(min_due_in, wait_s)
                    continue
                if cand.get("last_attempt_at") and (now_ts - int(cand.get("last_attempt_at") or 0)) < 60:
                    continue
                target = cand
                break
            if target is None:
                if min_due_in is not None:
                    return {
                        "published": False,
                        "due_in_sec": min_due_in,
                        "publish_interval_sec": interval_sec,
                        "queue_len": len(q_list),
                    }
                return {"published": False, "backoff": True, "queue_len": len(q_list)}

        target_acc_id = str(target.get("target_account_id") or "").strip() or None
        dup = _find_ledger_duplicate(
            st,
            target.get("clip_id"),
            target.get("filename") or "",
            target.get("video_hash") or "",
            hook=target.get("hook") or "",
            caption=target.get("caption") or "",
            target_account_id=target_acc_id,
        )
        if dup:
            st["publish_queue"] = [x for x in (st.get("publish_queue") or []) if x.get("queue_id") != target.get("queue_id")]
            if target.get("clip_id"):
                try:
                    supoclip_agent.delete_clip(target["clip_id"])
                except Exception:
                    pass
            _recompute_queue_schedule(st)
            save_watchlist_state(st)
            return {"published": False, "duplicate_blocked": True, "queue_len": len(st.get("publish_queue") or [])}

        c_path = _resolve_queue_item_path(target) or os.path.join(supoclip_agent.SUPOCLIP_CLIPS_DIR, os.path.basename(target["filename"]))
        try:
            pub_res = publish_clip_to_instagram(
                c_path,
                target.get("caption") or "",
                clip_id=target.get("clip_id"),
                hook=target.get("hook") or "",
                title=target.get("title") or "",
                account_name=target.get("account_name") or "",
                platform=target.get("platform") or "twitch",
                force_publish=bool(force_queue_id),
                target_account_id=target_acc_id,
            )
        except Exception as pe:
            err_msg = str(pe)[:200]
            st_fresh = load_watchlist_state()
            if "Duplicate publish prevented" in err_msg:
                st_fresh["publish_queue"] = [x for x in (st_fresh.get("publish_queue") or []) if x.get("queue_id") != target.get("queue_id")]
                if target.get("clip_id"):
                    try:
                        supoclip_agent.delete_clip(target["clip_id"])
                    except Exception:
                        pass
                _recompute_queue_schedule(st_fresh)
                save_watchlist_state(st_fresh)
                return {"published": False, "duplicate_blocked": True, "queue_len": len(st_fresh.get("publish_queue") or [])}
            if "interval active" in err_msg:
                _recompute_queue_schedule(st_fresh)
                save_watchlist_state(st_fresh)
                return {"published": False, "cooldown_active": True, "queue_len": len(st_fresh.get("publish_queue") or [])}
            for qx in st_fresh.get("publish_queue") or []:
                if qx.get("queue_id") == target.get("queue_id"):
                    qx["attempts"] = int(qx.get("attempts") or 0) + 1
                    qx["last_attempt_at"] = int(time.time())
                    qx["publish_error"] = err_msg
                    break
            save_watchlist_state(st_fresh)
            return {"published": False, "error": err_msg, "queue_len": len(q_list)}

        pub_ts = int(time.time())
        st_fresh = load_watchlist_state()
        st_fresh["publish_queue"] = [x for x in (st_fresh.get("publish_queue") or []) if x.get("queue_id") != target.get("queue_id")]
        if target_acc_id:
            st_fresh.setdefault("last_ig_published_at_by_account", {})[target_acc_id] = pub_ts
        st_fresh["last_ig_published_at"] = pub_ts
        acc_id = target.get("account_id")
        if acc_id and acc_id in (st_fresh.get("channels") or {}):
            ch = st_fresh["channels"][acc_id]
            ch["published_total"] = int(ch.get("published_total") or 0) + 1
            if isinstance(ch.get("last_best_clip"), dict) and ch["last_best_clip"].get("clip_id") == target.get("clip_id"):
                ch["last_best_clip"]["published"] = True
                ch["last_best_clip"]["permalink"] = (pub_res or {}).get("permalink")

        ev = {
            "timestamp": pub_ts,
            "target_account_id": target_acc_id or "",
            "account_name": target.get("account_name") or "",
            "platform": target.get("platform") or "",
            "trigger_type": "queue",
            "clip_id": target.get("clip_id"),
            "source_url": target.get("source_url") or "",
            "source_title": target.get("source_title") or "",
            "clips_count": 1,
            "best_clip_hook": target.get("hook"),
            "best_clip_score": target.get("virality_score"),
            "pick_reason": target.get("pick_reason") or "Scheduled queue publish",
            "published": True,
            "queued": False,
            "publish_error": None,
            "permalink": (pub_res or {}).get("permalink"),
            "elapsed_sec": 0,
            "streaming_mode": "queue_scheduled",
        }
        st_fresh["recent_events"] = [ev] + (st_fresh.get("recent_events") or [])
        _recompute_queue_schedule(st_fresh)
        save_watchlist_state(st_fresh)

        w_cid = str(target.get("whop_campaign_id") or "").strip()
        pub_permalink = (pub_res or {}).get("permalink")
        if w_cid and pub_permalink:
            try:
                import whop_campaign_agent
                whop_campaign_agent.handle_post_publish_whop_submission(
                    campaign_id=w_cid,
                    permalink=pub_permalink,
                    campaign_title=str(target.get("whop_campaign_title") or ""),
                    payout_rate=float(target.get("whop_payout_rate") or 0.0),
                    clip_id=str(target.get("clip_id") or ""),
                    filename=str(target.get("filename") or ""),
                    source_url=str(target.get("whop_source_url") or target.get("source_url") or ""),
                    submission_window_min=int(target.get("whop_submission_window_min") or 30),
                )
            except Exception:
                pass

        return {
            "published": True,
            "queue_id": target.get("queue_id"),
            "clip_id": target.get("clip_id"),
            "permalink": pub_permalink,
            "queue_len": len(st_fresh.get("publish_queue") or []),
        }
    finally:
        _QUEUE_LOCK.release()


def remove_from_publish_queue(queue_id: str) -> bool:
    with _QUEUE_LOCK:
        st = load_watchlist_state()
        q_list = st.get("publish_queue") or []
        target = next((x for x in q_list if x.get("queue_id") == queue_id), None)
        if not target:
            return False
        st["publish_queue"] = [x for x in q_list if x.get("queue_id") != queue_id]
        if target.get("clip_id"):
            try:
                supoclip_agent.delete_clip(target["clip_id"])
            except Exception:
                pass
        _recompute_queue_schedule(st)
        save_watchlist_state(st)
        return True


def run_watchlist_cycle(
    target_item_id: Optional[str] = None,
    force_clip_latest: bool = False,
    max_channels_per_pass: Optional[int] = None,
    platform_filter: Optional[str] = None,
    target_account_id: Optional[str] = None,
) -> Dict:
    """
    Polls watched Twitch/YouTube accounts, updates online indicators, creates a batch of viral clips
    for ready live/VOD triggers, picks & auto-publishes/queues the best clip, removes unchosen clips,
    and prepares for the next cycle.
    """
    if not _RUN_SCAN_LOCK.acquire(blocking=False):
        return {"status": "busy", "message": "Watch cycle already in progress."}
    events: List[Dict] = []
    try:
        cfg = load_watchlist_config()
        st = probe_all_channels_live() if not target_item_id else load_watchlist_state()
        live_watch_sec = int(cfg.get("live_watch_seconds") or 360)

        candidates: List[Tuple[float, Dict]] = []
        for acc in cfg.get("accounts") or []:
            if target_item_id and acc.get("id") != target_item_id:
                continue
            if target_account_id and str(acc.get("target_account_id") or "") not in ("", target_account_id):
                continue
            if not target_item_id and not acc.get("enabled", True):
                continue
            if platform_filter and (acc.get("platform") or "").lower() != platform_filter.lower():
                continue
            ch_state = _ensure_channel_state(st, acc)
            candidates.append((float(ch_state.get("last_clipped_at") or 0), acc))

        candidates.sort(key=lambda pair: pair[0])

        processed_channels = 0
        for _last_ts, acc in candidates:
            if max_channels_per_pass and processed_channels >= max_channels_per_pass:
                break

            acc_id = acc["id"]
            ch_state = _ensure_channel_state(st, acc)
            ig_acc = _resolve_target_ig_account(acc.get("target_account_id"))
            ig_acc_id = str((ig_acc or {}).get("id") or acc.get("target_account_id") or "")
            ig_uname = str((ig_acc or {}).get("username") or "")
            batch_size = max(1, min(10, int(acc.get("batch_size") or acc.get("clips_per_trigger") or BATCH_SIZE_DEFAULT)))
            raw_mv = int(acc.get("min_viral_score") or ch_state.get("min_viral_score") or 0)
            min_viral = max(55, min(95, MIN_WINNER_PUBLISH_SCORE if raw_mv in (0, 78) else raw_mv))
            try:
                trig = check_channel_for_trigger(acc, ch_state, force_clip_latest=force_clip_latest)
                if not trig:
                    ch_state["last_error"] = None
                    save_watchlist_state(st)
                    continue

                processed_channels += 1
                t0 = time.time()

                # Prune any stale unfound files from previously accumulated batch clips
                prev_batch = [
                    c for c in (ch_state.get("current_batch_clips") or [])
                    if isinstance(c, dict)
                    and c.get("filename")
                    and os.path.exists(os.path.join(supoclip_agent.SUPOCLIP_CLIPS_DIR, os.path.basename(c["filename"])))
                ]
                ch_state["current_batch_clips"] = prev_batch
                ch_state["batch_target"] = batch_size
                ch_state["batch_clips_done"] = len(prev_batch)
                ch_state["min_viral_score"] = min_viral
                needed = max(1, batch_size - len(prev_batch))

                logger.info(
                    f"[Watcher] Triggered {acc['display_name']} ({acc['platform']} {trig['type']}, "
                    f"have={len(prev_batch)}/{batch_size}, need={needed}, watch={live_watch_sec}s): {trig['url']}"
                )

                ch_state["is_clipping"] = True
                ch_state["clipping_stage"] = "capturing"
                ch_state["clipping_detail"] = f"Recording {live_watch_sec}s stream window & scanning sec-by-sec ({len(prev_batch)}/{batch_size} viral clips)..."
                ch_state["clipping_started_at"] = int(t0)
                ch_state["last_error"] = None
                save_watchlist_state(st)

                stream_accum = list(prev_batch)

                def _on_progress(stage: str, done_n: int, total_n: int, payload: Optional[Dict] = None) -> None:
                    pl = payload or {}
                    cur = _ensure_channel_state(st, acc)
                    cur["is_clipping"] = True
                    cur["batch_target"] = batch_size
                    if stage == "capturing":
                        cur["clipping_stage"] = "capturing"
                        ws = pl.get("watch_sec")
                        cur["clipping_detail"] = (
                            f"Recording {ws}s stream window ({len(stream_accum)}/{batch_size} viral clips so far)..."
                            if ws
                            else "Slicing highlight windows..."
                        )
                    elif stage == "sec_scan":
                        cur["clipping_stage"] = "scanning"
                        prev_tel = cur.get("viral_telemetry") or {}
                        total_mon = int(prev_tel.get("total_sec_monitored") or 0)
                        if "candidates_found" in pl:
                            total_mon += int(pl.get("sec_scanned") or 0)
                        tel = dict(pl)
                        tel["total_sec_monitored"] = total_mon
                        cur["viral_telemetry"] = tel
                        cur["clipping_detail"] = (
                            f"Sec-by-sec scan: {pl.get('sec_scanned', 0)}s analyzed "
                            f"(peak Z={pl.get('peak_z', 0):.2f}σ) • {len(stream_accum)}/{batch_size} viral clips"
                        )
                    elif stage == "planning":
                        cur["clipping_stage"] = "planning"
                        if pl.get("viral_telemetry"):
                            cur["viral_telemetry"] = pl["viral_telemetry"]
                        cur["clipping_detail"] = f"Evaluating {len(stream_accum)}/{batch_size} viral candidates..."
                    elif stage == "clip_done":
                        cur["clipping_stage"] = "rendering"
                        if pl and pl.get("clip_id"):
                            if not any(x.get("clip_id") == pl.get("clip_id") for x in stream_accum):
                                stream_accum.append(pl)
                        cur["current_batch_clips"] = list(stream_accum)
                        cur["batch_clips_done"] = len(stream_accum)
                        cur["clips_done_total"] = int(cur.get("clips_done_total") or 0) + 1
                        hook_s = str(pl.get("hook") or "").strip()
                        sc = pl.get("virality_score")
                        cur["clipping_detail"] = (
                            f"Viral clip {len(stream_accum)}/{batch_size} ready"
                            + (f" (score {sc})" if sc else "")
                            + (f": {hook_s[:26]}" if hook_s else "")
                        )
                    save_watchlist_state(st)

                gen_res = supoclip_agent.generate_clips_from_url(
                    url=trig["url"],
                    count=needed,
                    clip_duration=int(acc.get("clip_duration") or 30),
                    layout=acc.get("layout") or "blur_gaming",
                    topic_focus=acc.get("topic_focus") or "",
                    add_hook_overlay=True,
                    add_captions=True,
                    replace_existing=False,
                    live_watch_seconds=live_watch_sec,
                    progress_cb=_on_progress,
                    viral_only=True,
                    min_viral_score=min_viral,
                    source_title_override=trig["title"],
                    target_account_id=ig_acc_id,
                    target_username=ig_uname,
                )
                new_clips = gen_res.get("clips") or []
                for nc in new_clips:
                    if not any(x.get("clip_id") == nc.get("clip_id") for x in stream_accum):
                        stream_accum.append(nc)

                ch_state = _ensure_channel_state(st, acc)
                if gen_res.get("viral_telemetry"):
                    tel = dict(gen_res["viral_telemetry"])
                    prev_tel = ch_state.get("viral_telemetry") or {}
                    tel["total_sec_monitored"] = int(prev_tel.get("total_sec_monitored") or 0) + int(tel.get("sec_scanned") or 0)
                    ch_state["viral_telemetry"] = tel

                ch_state["current_batch_clips"] = list(stream_accum)
                ch_state["batch_clips_done"] = len(stream_accum)
                now_ts = int(time.time())
                elapsed_s = round(time.time() - t0, 1)

                # For static VODs, mark source ID as seen once scanned so we don't re-scan an empty/completed VOD repeatedly
                if not trig["is_live"]:
                    seen = list(ch_state.get("seen_ids") or [])
                    if trig["target_id"] not in seen:
                        seen.insert(0, trig["target_id"])
                    ch_state["seen_ids"] = seen[:30]

                # Only auto-publish & clean up once a full batch of `batch_size` (5) verified viral clips is ready
                if len(stream_accum) < batch_size:
                    ch_state["last_clipped_at"] = now_ts
                    ch_state["last_error"] = None
                    save_watchlist_state(st)
                    ev_partial = {
                        "timestamp": now_ts,
                        "account_name": acc.get("display_name"),
                        "platform": acc.get("platform"),
                        "trigger_type": trig["type"],
                        "source_url": trig["url"],
                        "source_title": trig["title"],
                        "clips_count": len(new_clips),
                        "batch_progress": f"{len(stream_accum)}/{batch_size}",
                        "removed_count": 0,
                        "published": False,
                        "elapsed_sec": elapsed_s,
                        "streaming_mode": gen_res.get("streaming_mode"),
                        "viral_telemetry": ch_state.get("viral_telemetry"),
                    }
                    events.append(ev_partial)
                    st["recent_events"] = [ev_partial] + (st.get("recent_events") or [])
                    continue

                ch_state["clipping_stage"] = "selecting"
                ch_state["clipping_detail"] = f"{len(stream_accum)}/{batch_size} viral clips collected — picking #1 viral winner..."
                save_watchlist_state(st)

                best_clip, pick_reason = select_best_clip_from_batch(stream_accum, acc)
                combined_const_tags = " ".join(
                    p for p in (cfg.get("constant_hashtags") or "", acc.get("constant_hashtags") or "") if p
                ).strip()
                if combined_const_tags:
                    best_clip["caption"] = apply_constant_hashtags_to_caption(best_clip.get("caption") or "", combined_const_tags)

                pub_res = None
                pub_err = None
                if acc.get("auto_publish", True):
                    iv_hrs = get_publish_interval_seconds(cfg) // 3600
                    ch_state["clipping_stage"] = "publishing"
                    ch_state["clipping_detail"] = f"Checking 1/{iv_hrs}h anti-spam slot for #1 viral clip (score {best_clip.get('virality_score')})..."
                    save_watchlist_state(st)
                    c_path = os.path.join(supoclip_agent.SUPOCLIP_CLIPS_DIR, os.path.basename(best_clip["filename"]))
                    try:
                        pub_res = enqueue_or_publish_clip(st, best_clip, pick_reason, acc, trig=trig, c_path=c_path)
                    except Exception as pe:
                        pub_err = str(pe)[:200]
                        logger.warning(f"[Watcher] Auto-publish/queue failed for {acc.get('display_name')}: {pub_err}")

                # Remove all unchosen clips from this batch, keeping only the winner
                removed_count = 0
                best_id = best_clip.get("clip_id")
                for cand in stream_accum:
                    cid_rm = cand.get("clip_id")
                    if cid_rm and cid_rm != best_id:
                        try:
                            if supoclip_agent.delete_clip(cid_rm):
                                removed_count += 1
                        except Exception:
                            pass

                now_ts = int(time.time())
                elapsed_s = round(time.time() - t0, 1)
                if trig["is_live"]:
                    ch_state["last_live_clipped_at"] = now_ts

                is_pub = bool(pub_res and pub_res.get("published"))
                is_queued = bool(pub_res and pub_res.get("queued"))
                if pub_res and pub_res.get("duplicate_blocked") and not pub_err:
                    pub_err = "Duplicate publish prevented"
                sched_at = pub_res.get("scheduled_publish_at") if is_queued else None

                ch_state["current_batch_clips"] = []
                ch_state["batch_clips_done"] = 0
                ch_state["last_clipped_at"] = now_ts
                ch_state["batches_completed"] = int(ch_state.get("batches_completed") or 0) + 1
                if is_pub:
                    ch_state["published_total"] = int(ch_state.get("published_total") or 0) + 1
                ch_state["last_best_clip"] = {
                    "clip_id": best_id,
                    "hook": best_clip.get("hook"),
                    "title": best_clip.get("title"),
                    "virality_score": best_clip.get("virality_score"),
                    "pick_reason": pick_reason,
                    "published": is_pub,
                    "queued": is_queued,
                    "scheduled_publish_at": sched_at,
                    "permalink": (pub_res or {}).get("permalink") if is_pub else None,
                    "timestamp": now_ts,
                }
                ch_state["last_error"] = pub_err

                ev = {
                    "timestamp": now_ts,
                    "target_account_id": ig_acc_id,
                    "account_name": acc.get("display_name"),
                    "platform": acc.get("platform"),
                    "trigger_type": trig["type"],
                    "clip_id": best_id,
                    "source_url": trig["url"],
                    "source_title": trig["title"],
                    "clips_count": len(stream_accum),
                    "batch_progress": f"{batch_size}/{batch_size}",
                    "removed_count": removed_count,
                    "best_clip_hook": best_clip.get("hook"),
                    "best_clip_score": best_clip.get("virality_score"),
                    "pick_reason": pick_reason,
                    "published": is_pub,
                    "queued": is_queued,
                    "scheduled_publish_at": sched_at,
                    "queue_id": (pub_res or {}).get("queue_id"),
                    "publish_error": pub_err,
                    "permalink": (pub_res or {}).get("permalink") if is_pub else None,
                    "elapsed_sec": elapsed_s,
                    "streaming_mode": gen_res.get("streaming_mode"),
                }
                events.append(ev)
                st["recent_events"] = [ev] + (st.get("recent_events") or [])
            except Exception as exc:
                ch_state = _ensure_channel_state(st, acc)
                err_txt = str(exc)
                if is_subscriber_or_member_only_error(err_txt):
                    trig_id = (locals().get("trig") or {}).get("target_id") if isinstance(locals().get("trig"), dict) else None
                    if trig_id:
                        seen_cur = list(ch_state.get("seen_ids") or [])
                        if trig_id not in seen_cur:
                            seen_cur.insert(0, trig_id)
                            ch_state["seen_ids"] = seen_cur[:60]
                        skip_cur = list(ch_state.get("skipped_restricted_ids") or [])
                        if trig_id not in skip_cur:
                            skip_cur.insert(0, trig_id)
                            ch_state["skipped_restricted_ids"] = skip_cur[:60]
                    ch_state["last_error"] = None
                    logger.info(f"[Watcher] Skipped subscriber/members-only content for {acc.get('display_name')}: {err_txt[:160]}")
                else:
                    ch_state["last_error"] = err_txt[:220]
                    logger.warning(f"[Watcher] Error checking/clipping {acc.get('display_name')}: {exc}")
            finally:
                ch_state = _ensure_channel_state(st, acc)
                ch_state["is_clipping"] = False
                ch_state["clipping_stage"] = "idle"
                ch_state["clipping_detail"] = ""

        st["last_poll_at"] = int(time.time())
        save_watchlist_state(st)
        return {"status": "ok", "events": events}
    finally:
        _RUN_SCAN_LOCK.release()


def cleanup_old_vm_media(max_workspace_age_sec: int = 7200, max_orphan_clip_age_sec: int = 48 * 3600) -> Dict:
    """Reclaims stale stream captures & old already-published/orphaned clip files so 24/7 headless VM never fills disk."""
    removed_ws = 0
    removed_clips = 0
    now = time.time()
    try:
        ws_dir = getattr(supoclip_agent, "SUPOCLIP_WORKSPACE_DIR", os.path.join(BASE_DIR, "supoclip_workspace"))
        if os.path.isdir(ws_dir):
            for fn in os.listdir(ws_dir):
                fp = os.path.join(ws_dir, fn)
                if not os.path.isfile(fp):
                    continue
                if (now - os.path.getmtime(fp)) > max_workspace_age_sec:
                    try:
                        os.remove(fp)
                        removed_ws += 1
                    except Exception:
                        pass

        st = load_watchlist_state()
        protected = set()
        for q_it in (st.get("publish_queue") or []):
            if isinstance(q_it, dict) and q_it.get("filename"):
                base = os.path.basename(str(q_it["filename"]))
                protected.add(base)
                protected.add(f"{base}.jpg")
        for ch in (st.get("channels") or {}).values():
            if not isinstance(ch, dict):
                continue
            for bc in (ch.get("current_batch_clips") or []):
                if isinstance(bc, dict) and bc.get("filename"):
                    base = os.path.basename(str(bc["filename"]))
                    protected.add(base)
                    protected.add(f"{base}.jpg")

        clips_dir = getattr(supoclip_agent, "SUPOCLIP_CLIPS_DIR", os.path.join(BASE_DIR, "supoclip_clips"))
        if os.path.isdir(clips_dir):
            for fn in os.listdir(clips_dir):
                if fn in protected:
                    continue
                fp = os.path.join(clips_dir, fn)
                if not os.path.isfile(fp):
                    continue
                if (now - os.path.getmtime(fp)) > max_orphan_clip_age_sec:
                    try:
                        os.remove(fp)
                        removed_clips += 1
                    except Exception:
                        pass

        log_fp = os.path.join(config.get_data_dir(), "worker.log")
        if os.path.isfile(log_fp) and os.path.getsize(log_fp) > 5 * 1024 * 1024:
            try:
                with open(log_fp, "rb") as f:
                    f.seek(-512 * 1024, os.SEEK_END)
                    tail = f.read()
                with open(log_fp, "wb") as f:
                    f.write(tail)
            except Exception:
                pass
    except Exception as e:
        logger.debug(f"[Watcher] Disk housekeeping note: {e}")
    return {"removed_workspace": removed_ws, "removed_clips": removed_clips}


def start_background_watcher(run_only_if_mode: Optional[str] = None) -> None:
    """Starts the 24/7 polling loop in a background daemon thread."""
    global _LOCAL_THREAD_STARTED
    if os.environ.get("DISABLE_WATCHER", "").strip().lower() in ("1", "true", "yes"):
        return
    if _LOCAL_THREAD_STARTED:
        return
    _LOCAL_THREAD_STARTED = True

    def _clear_stale_clipping() -> None:
        try:
            st = load_watchlist_state()
            dirty = False
            for ch in (st.get("channels") or {}).values():
                if isinstance(ch, dict) and ch.get("is_clipping"):
                    ch["is_clipping"] = False
                    ch["clipping_stage"] = "idle"
                    ch["clipping_detail"] = ""
                    dirty = True
            if dirty:
                save_watchlist_state(st)
        except Exception:
            pass

    def _loop():
        _clear_stale_clipping()
        last_gc_at = 0.0
        logger.info("[Watcher] Background 24/7 polling loop active.")
        while not _STOP_EVENT.is_set():
            try:
                if (time.time() - last_gc_at) >= 1800:
                    cleanup_old_vm_media()
                    last_gc_at = time.time()
                cfg = load_watchlist_config()
                poll_s = max(15, int(cfg.get("poll_interval_sec") or 45))
                did_clip = False
                accounts = cfg.get("accounts") or []
                if accounts:
                    process_publish_queue()
                    res = run_watchlist_cycle(max_channels_per_pass=1)
                    did_clip = bool(res.get("events"))
                    process_publish_queue()
                time.sleep(6 if did_clip else poll_s)
            except Exception as le:
                logger.warning(f"[Watcher] Loop iteration note: {le}")
                time.sleep(25)

    t = threading.Thread(target=_loop, daemon=True, name="SupoClipWatcher")
    t.start()
