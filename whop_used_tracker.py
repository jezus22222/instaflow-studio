"""
Whop Content Rewards - Used Videos & Source Clips Tracker.
Thread-safe, atomic JSON persistence inside DATA_DIR/whop/ ensuring published reels
and consumed VOD/source clips are never duplicated or re-clipped.
Supports Twitch VOD & YouTube timestamp (?t=) offsets.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Dict, List, Optional, Set
from urllib.parse import parse_qs, urlparse

import config

logger = logging.getLogger("whop_used_tracker")
_TRACKER_LOCK = threading.RLock()


def _whop_dir() -> str:
    d = os.path.join(config.get_data_dir(), "whop")
    os.makedirs(d, exist_ok=True)
    return d


def _default_used_file() -> str:
    return os.path.join(_whop_dir(), "used_whop_videos.json")


def _default_submissions_file() -> str:
    return os.path.join(_whop_dir(), "whop_submissions.json")


def _parse_time_param_seconds(raw_t: str) -> int:
    """Parses Twitch/YouTube t= parameter such as '00h45m50s', '1m30s', '2750', '120s'."""
    if not raw_t:
        return 0
    s = str(raw_t).strip().lower()
    if s.isdigit():
        return int(s)
    m = re.match(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$", s)
    if m and any(m.groups()):
        h = int(m.group(1) or 0)
        mi = int(m.group(2) or 0)
        sec = int(m.group(3) or 0)
        return h * 3600 + mi * 60 + sec
    return 0


def _extract_source_id(url: str) -> str:
    """Extracts a canonical unique video ID from a source URL, preserving Twitch/YT ?t= offsets."""
    if not url:
        return ""
    raw = str(url).strip()
    try:
        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower()
        path = (parsed.path or "").rstrip("/")
        qs = parse_qs(parsed.query or "")
        t_vals = qs.get("t") or qs.get("start") or []
        t_sec = _parse_time_param_seconds(t_vals[0]) if t_vals else 0

        m_tw = re.search(r"/videos/(\d+)", path)
        if "twitch.tv" in host and m_tw:
            vid = m_tw.group(1)
            return f"vod_{vid}_t{t_sec}" if t_sec > 0 else f"vod_{vid}"

        if "youtube.com" in host or "youtu.be" in host:
            v_id = ""
            if "youtu.be" in host:
                parts = [p for p in path.split("/") if p]
                v_id = parts[-1] if parts else ""
            elif "v" in qs and qs["v"]:
                v_id = qs["v"][0]
            else:
                m_yt = re.search(r"/(?:shorts|live|embed)/([A-Za-z0-9_\-]+)", path)
                if m_yt:
                    v_id = m_yt.group(1)
            if v_id:
                return f"yt_{v_id}_t{t_sec}" if t_sec > 0 else f"yt_{v_id}"
    except Exception:
        pass

    clean = raw.split("?")[0].strip().rstrip("/")
    parts = [p for p in clean.split("/") if p]
    if parts:
        last = parts[-1]
        if last.lower().endswith(".mp4"):
            last = last[:-4]
        return last
    return clean


def _normalize_url(url: str) -> str:
    """Normalizes URL while preserving Twitch/YouTube video IDs and timestamp offsets."""
    if not url:
        return ""
    raw = str(url).strip()
    try:
        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower()
        path = (parsed.path or "").rstrip("/")
        qs = parse_qs(parsed.query or "")
        if "twitch.tv" in host and "/videos/" in path:
            t_vals = qs.get("t") or []
            t_sec = _parse_time_param_seconds(t_vals[0]) if t_vals else 0
            base = f"{parsed.scheme}://{parsed.netloc}{path}"
            return f"{base}?t={t_sec}" if t_sec > 0 else base
        if "youtube.com" in host and qs.get("v"):
            t_vals = qs.get("t") or qs.get("start") or []
            t_sec = _parse_time_param_seconds(t_vals[0]) if t_vals else 0
            base = f"{parsed.scheme}://{parsed.netloc}{path}?v={qs['v'][0]}"
            return f"{base}&t={t_sec}" if t_sec > 0 else base
        if "instagram.com" in host:
            return f"https://www.instagram.com{path}"
    except Exception:
        pass
    return raw.split("?")[0].strip().rstrip("/")


class WhopUsedTracker:
    def __init__(self, storage_file: Optional[str] = None):
        self._explicit_storage_file = storage_file

    @property
    def storage_file(self) -> str:
        return self._explicit_storage_file or _default_used_file()

    def _ensure_storage(self) -> None:
        with _TRACKER_LOCK:
            path = self.storage_file
            if os.path.exists(path):
                return
            initial_data: List[Dict] = []
            sub_file = _default_submissions_file()
            if os.path.exists(sub_file):
                try:
                    with open(sub_file, "r", encoding="utf-8") as f:
                        subs = json.load(f)
                    if isinstance(subs, list):
                        for idx, s in enumerate(subs):
                            if not isinstance(s, dict):
                                continue
                            post_url = s.get("post_url", "")
                            if post_url:
                                initial_data.append(
                                    {
                                        "id": f"whop_used_seed_{idx + 1}",
                                        "filename": s.get("filename") or f"seed_reel_{_extract_source_id(post_url)}.mp4",
                                        "source_url": s.get("source_url") or "",
                                        "source_id": _extract_source_id(s.get("source_url") or ""),
                                        "campaign_id": s.get("campaign_id", ""),
                                        "account_id": s.get("account_id", ""),
                                        "instagram_url": _normalize_url(post_url),
                                        "whop_submission_id": s.get("whop_submission_id") or s.get("id") or "",
                                        "published_at": s.get("timestamp") or int(time.time()),
                                        "status": "used",
                                    }
                                )
                except Exception:
                    pass
            try:
                config.atomic_save_json(path, initial_data)
            except Exception as exc:
                logger.error("Error creating %s: %s", path, exc)

    def get_used_videos(self) -> List[Dict]:
        with _TRACKER_LOCK:
            if not os.path.exists(self.storage_file):
                self._ensure_storage()
            data = config.load_json_safe(self.storage_file, default=[])
            return data if isinstance(data, list) else []

    def get_used_identifiers(self) -> Dict[str, Set[str]]:
        videos = self.get_used_videos()
        filenames: Set[str] = set()
        source_urls: Set[str] = set()
        source_ids: Set[str] = set()
        instagram_urls: Set[str] = set()

        for v in videos:
            if not isinstance(v, dict):
                continue
            fn = str(v.get("filename") or "").strip()
            if fn:
                filenames.add(fn.lower())
                filenames.add(os.path.basename(fn).lower())

            su = _normalize_url(v.get("source_url") or "")
            if su:
                source_urls.add(su)
                sid = _extract_source_id(v.get("source_url") or "")
                if sid:
                    source_ids.add(sid)

            sid_explicit = str(v.get("source_id") or "").strip()
            if sid_explicit:
                source_ids.add(sid_explicit)

            iu = _normalize_url(v.get("instagram_url") or "")
            if iu:
                instagram_urls.add(iu)
                instagram_urls.add(f"{iu}/")

        return {
            "filenames": filenames,
            "source_urls": source_urls,
            "source_ids": source_ids,
            "instagram_urls": instagram_urls,
        }

    def is_video_used(
        self,
        filename: str = "",
        source_url: str = "",
        instagram_url: str = "",
    ) -> bool:
        sets = self.get_used_identifiers()
        if filename:
            fn_base = os.path.basename(str(filename)).strip().lower()
            if fn_base and fn_base in sets["filenames"]:
                return True
        if source_url:
            norm_src = _normalize_url(source_url)
            if norm_src and norm_src in sets["source_urls"]:
                return True
            sid = _extract_source_id(source_url)
            if sid and sid in sets["source_ids"]:
                return True
        if instagram_url:
            norm_ig = _normalize_url(instagram_url)
            if norm_ig and (norm_ig in sets["instagram_urls"] or f"{norm_ig}/" in sets["instagram_urls"]):
                return True
        return False

    def is_source_url_used(self, source_url: str) -> bool:
        return self.is_video_used(source_url=source_url)

    def mark_video_as_used(
        self,
        filename: str,
        source_url: str = "",
        campaign_id: str = "",
        instagram_url: str = "",
        whop_submission_id: str = "",
        account_id: str = "",
        details: Optional[Dict] = None,
    ) -> Dict:
        with _TRACKER_LOCK:
            videos = self.get_used_videos()
            base_name = os.path.basename(str(filename or "")).strip()
            norm_src = _normalize_url(source_url)
            norm_ig = _normalize_url(instagram_url)
            src_id = _extract_source_id(source_url)

            for v in videos:
                if not isinstance(v, dict):
                    continue
                v_fn = os.path.basename(str(v.get("filename") or "")).strip().lower()
                v_src = _normalize_url(v.get("source_url") or "")
                v_ig = _normalize_url(v.get("instagram_url") or "")
                if (
                    (base_name and v_fn and v_fn == base_name.lower())
                    or (norm_src and v_src and v_src == norm_src)
                    or (norm_ig and v_ig and v_ig == norm_ig)
                ):
                    if instagram_url and not v.get("instagram_url"):
                        v["instagram_url"] = norm_ig
                    if source_url and not v.get("source_url"):
                        v["source_url"] = norm_src
                        v["source_id"] = src_id
                    if whop_submission_id:
                        v["whop_submission_id"] = whop_submission_id
                    if campaign_id and not v.get("campaign_id"):
                        v["campaign_id"] = campaign_id
                    if details:
                        merged = dict(v.get("details") or {})
                        merged.update(details)
                        v["details"] = merged
                    v["updated_at"] = int(time.time())
                    v["status"] = "used"
                    config.atomic_save_json(self.storage_file, videos)
                    return v

            new_entry = {
                "id": f"whop_used_{int(time.time())}_{len(videos) + 1}",
                "filename": base_name,
                "source_url": norm_src,
                "source_id": src_id,
                "campaign_id": campaign_id,
                "account_id": account_id,
                "instagram_url": norm_ig,
                "whop_submission_id": whop_submission_id,
                "published_at": int(time.time()),
                "status": "used",
                "details": details or {},
            }
            videos.append(new_entry)
            config.atomic_save_json(self.storage_file, videos)
            return new_entry

    def remove_used_video(
        self,
        instagram_url: str = "",
        media_id: str = "",
        filename: str = "",
    ) -> bool:
        with _TRACKER_LOCK:
            videos = self.get_used_videos()
            norm_ig = _normalize_url(instagram_url)
            base_name = os.path.basename(str(filename)).strip().lower() if filename else ""
            filtered: List[Dict] = []
            removed = False
            for v in videos:
                if not isinstance(v, dict):
                    continue
                v_ig = _normalize_url(v.get("instagram_url") or "")
                v_fn = os.path.basename(str(v.get("filename") or "")).strip().lower()
                v_mid = str((v.get("details") or {}).get("media_id") or "").strip()
                if (
                    (norm_ig and v_ig and (norm_ig == v_ig or norm_ig in v_ig or v_ig in norm_ig))
                    or (media_id and v_mid and str(media_id).strip() == v_mid)
                    or (base_name and v_fn and base_name == v_fn)
                ):
                    removed = True
                else:
                    filtered.append(v)
            if removed:
                config.atomic_save_json(self.storage_file, filtered)
            return removed

    def filter_unused_source_videos(self, source_videos: List[str]) -> List[str]:
        return [u for u in (source_videos or []) if u and not self.is_source_url_used(u)]

    def get_campaign_usage_stats(self, campaign_id: str, source_videos: List[str]) -> Dict:
        total = len(source_videos)
        unused_urls = self.filter_unused_source_videos(source_videos)
        unused_set = set(unused_urls)
        used_urls = [u for u in source_videos if u not in unused_set]
        return {
            "campaign_id": campaign_id,
            "total_sources": total,
            "used_sources_count": len(used_urls),
            "unused_sources_count": len(unused_urls),
            "used_source_urls": used_urls,
            "unused_source_urls": unused_urls,
            "all_used": (total > 0 and len(unused_urls) == 0),
        }


whop_used_tracker = WhopUsedTracker()
