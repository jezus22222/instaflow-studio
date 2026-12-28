"""
Versatile, Dynamic SupoClip AI Clipping Agent.
Extracts 1..10 dynamic, scene-complete 9:16 Reels from any YouTube, Twitch, or Kick
video/livestream by combining:
  - Stratified full-timeline highlight discovery (chapters, replay heatmaps, audio prominence, visual motion)
  - Local faster-whisper word-level speech recognition (multilingual auto-detect)
  - Natural sentence-complete & post-reaction boundary alignment (never cuts mid-sentence/mid-action)
  - Gemini AI curation + native-language viral hooks & Instagram captions
  - Kinetic zoom motion, burned-in word-synced karaoke captions (.ass), broadcast audio mastering, and smooth fades
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import config

BASE_DIR = config.BASE_DIR
DATA_DIR = config.get_data_dir()
SUPOCLIP_CLIPS_DIR = os.path.join(DATA_DIR, "supoclip_clips")
SUPOCLIP_WORKSPACE_DIR = os.path.join(DATA_DIR, "supoclip_workspace")
SUPOCLIP_HISTORY_FILE = os.path.join(DATA_DIR, "supoclip_history.json")
DEFAULT_MIN_VIRAL_SCORE = 85

os.makedirs(SUPOCLIP_CLIPS_DIR, exist_ok=True)
os.makedirs(SUPOCLIP_WORKSPACE_DIR, exist_ok=True)

_WHISPER_LOCK = threading.Lock()
_WHISPER_MODEL = None

STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "your", "you", "how",
    "why", "what", "when", "into", "over", "under", "about", "guide", "video",
    "official", "trailer", "full", "stream", "live", "vod", "part", "episode",
    "ultimate", "best", "most", "every", "need", "know", "tips", "tricks",
    "ending", "feat", "highlights", "gameplay", "reaction",
}


def _resolve_gemini_api_key() -> str:
    k = os.environ.get("GEMINI_API_KEY", "").strip()
    if k:
        return k
    config.load_dotenv()
    return os.environ.get("GEMINI_API_KEY", "").strip()


def _cookie_file_path() -> Optional[str]:
    for cand in (
        os.environ.get("YTDLP_COOKIES_FILE", "").strip(),
        os.path.join(config.get_data_dir(), "youtube_cookies.txt"),
        os.path.join(BASE_DIR, "youtube_cookies.txt"),
    ):
        if cand and os.path.isfile(cand) and os.path.getsize(cand) > 32:
            return cand
    return None


def _is_low_memory_host() -> bool:
    return config.is_low_memory_host()


def _get_whisper_model():
    """Lazy-loads local faster-whisper (respecting WHISPER_MODEL env or cgroup RAM) for word timestamps."""
    global _WHISPER_MODEL
    model_pref = os.environ.get("WHISPER_MODEL", "auto").strip().lower()
    if model_pref in ("none", "off", "disabled"):
        return None
    if _WHISPER_MODEL is not None:
        return _WHISPER_MODEL
    with _WHISPER_LOCK:
        if _WHISPER_MODEL is not None:
            return _WHISPER_MODEL
        try:
            from faster_whisper import WhisperModel
            size = ("tiny" if _is_low_memory_host() else "base") if model_pref in ("", "auto") else model_pref
            try:
                _WHISPER_MODEL = WhisperModel(size, device="cpu", compute_type="int8", local_files_only=True)
            except Exception:
                _WHISPER_MODEL = WhisperModel(size, device="cpu", compute_type="int8")
            return _WHISPER_MODEL
        except Exception as e:
            print(f"[SupoClip] faster-whisper unavailable: {e}")
            return None


def _atomic_write_json(path: str, data) -> None:
    config.atomic_save_json(path, data)


def _load_history() -> List[Dict]:
    if not os.path.exists(SUPOCLIP_HISTORY_FILE):
        return []
    try:
        with open(SUPOCLIP_HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def _parse_url_start_offset(url: str) -> float:
    """Parses ?t= or &start= offset (e.g. '00h45m50s', '1m30s', '2750') from a VOD/video URL."""
    if not url:
        return 0.0
    try:
        from urllib.parse import parse_qs

        qs = parse_qs(urlparse(str(url).strip()).query or "")
        raw = (qs.get("t") or qs.get("start") or [""])[0].strip().lower()
        if not raw:
            return 0.0
        if raw.isdigit():
            return float(int(raw))
        m = re.match(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$", raw)
        if m and any(m.groups()):
            return float(int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0))
    except Exception:
        pass
    return 0.0


def _is_safe_public_media_url(url: str) -> bool:
    """SSRF guard blocking loopback, link-local, private, and non-HTTP(S) direct media URLs."""
    import ipaddress
    import socket

    try:
        parsed = urlparse(str(url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.lower().strip(".")
        if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local") or host.endswith(".internal"):
            return False
        try:
            ip_obj = ipaddress.ip_address(host)
            return bool(ip_obj.is_global)
        except ValueError:
            pass
        for res in socket.getaddrinfo(host, None):
            ip_s = res[4][0]
            ip_obj = ipaddress.ip_address(ip_s)
            if not ip_obj.is_global:
                return False
        return True
    except Exception:
        return False


def _download_direct_mp4(url: str, out_path: str, max_bytes: int = 250 * 1024 * 1024) -> str:
    """Downloads a direct public MP4/MOV/WEBM asset safely with SSRF check and 250 MB cap."""
    import requests as _req

    if not _is_safe_public_media_url(url):
        raise ValueError("Blocked unsafe or private direct media URL.")
    with _req.get(url, stream=True, timeout=45, headers={"User-Agent": "Mozilla/5.0 Chrome/131.0"}) as r:
        r.raise_for_status()
        total = 0
        with open(out_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError("Direct MP4 asset exceeds 250 MB safety cap.")
                f.write(chunk)
    return out_path


def detect_source_platform(url: str) -> str:
    """Validates and classifies pasted YouTube, Twitch, Kick, or direct MP4/video URL."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Please paste a valid YouTube, Twitch, Kick, or direct MP4 URL.")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL must start with https:// or http://")
    host = parsed.netloc.lower()
    path_low = (parsed.path or "").lower()
    if any(h in host for h in ("youtube.com", "youtu.be")):
        return "youtube"
    if "twitch.tv" in host:
        return "twitch"
    if "kick.com" in host:
        return "kick"
    if path_low.endswith((".mp4", ".mov", ".mkv", ".webm")) or "cdn.contentrewards.com" in host:
        return "direct"
    raise ValueError("Unsupported platform URL. Paste a YouTube video/livestream, Twitch stream/VOD, Kick, or direct MP4 link.")


def _parse_description_chapters(description: str, duration: float) -> List[Dict]:
    """Extracts timestamped chapters from a video description when explicit chapters are absent."""
    if not description:
        return []
    ts_re = re.compile(r"(?:^|\s)(\d{1,2}:\d{2}(?::\d{2})?)\s*[-–—:|]?\s*([^\r\n]{3,70})")
    raw_items: List[Tuple[float, str]] = []
    for line in description.splitlines():
        m = ts_re.search(line.strip())
        if not m:
            continue
        parts = [int(p) for p in m.group(1).split(":")]
        sec = float(parts[0] * 3600 + parts[1] * 60 + parts[2]) if len(parts) == 3 else float(parts[0] * 60 + parts[1])
        label = re.sub(r"^[-–—:|•\s]+|[-–—:|•\s]+$", "", m.group(2)).strip()
        if label and (duration <= 0 or sec < duration):
            raw_items.append((sec, label))
    if len(raw_items) < 2:
        return []
    raw_items.sort(key=lambda x: x[0])
    chapters: List[Dict] = []
    for i, (start_s, label) in enumerate(raw_items):
        end_s = raw_items[i + 1][0] if i + 1 < len(raw_items) else (duration if duration > start_s else start_s + 60.0)
        if end_s > start_s + 4.0:
            chapters.append({"start_time": round(start_s, 2), "end_time": round(end_s, 2), "title": label})
    return chapters


def _try_cobalt_direct_url(url: str) -> Optional[str]:
    """Best-effort Cobalt API fallback when yt-dlp fails to extract a playable video URL."""
    try:
        import requests

        r = requests.post(
            "https://api.cobalt.tools/",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "InstaFlow-SupoClip/1.0",
            },
            json={"url": url, "videoQuality": "720", "filenameStyle": "basic"},
            timeout=12,
        )
        if r.status_code == 200:
            dl = str((r.json() or {}).get("url") or "").strip()
            if dl.startswith("http"):
                return dl
    except Exception:
        pass
    return None


def _extract_ytdlp_info(url: str) -> Dict:
    """Extracts full format list & metadata from YouTube, Twitch, or Kick without downloading video."""
    import yt_dlp

    detect_source_platform(url)
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
    }
    ck = _cookie_file_path()
    if ck:
        ydl_opts["cookiefile"] = ck
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if info:
            return info
        raise RuntimeError("Could not extract metadata from URL.")
    except Exception:
        cobalt_url = _try_cobalt_direct_url(url)
        if cobalt_url:
            return {
                "id": f"cobalt_{int(time.time())}",
                "title": "Social Video Clip",
                "webpage_url": url,
                "url": cobalt_url,
                "is_live": False,
                "formats": [
                    {"protocol": "https", "vcodec": "h264", "acodec": "aac", "height": 720, "fps": 30, "url": cobalt_url}
                ],
            }
        raise


def _parse_meta_from_info(url: str, info: Dict) -> Dict:
    platform = detect_source_platform(url)
    duration = float(info.get("duration") or 0.0)
    description = str(info.get("description") or "").strip()
    raw_chapters = info.get("chapters") or []
    chapters: List[Dict] = []
    for ch in raw_chapters:
        if isinstance(ch, dict) and ch.get("title"):
            s = float(ch.get("start_time") or 0.0)
            e = float(ch.get("end_time") or (s + 30.0))
            chapters.append({"start_time": round(s, 2), "end_time": round(e, 2), "title": str(ch["title"]).strip()})
    if not chapters and description:
        chapters = _parse_description_chapters(description, duration)

    raw_heatmap = info.get("heatmap") or []
    heatmap_peaks: List[Dict] = []
    for hm in raw_heatmap:
        if isinstance(hm, dict) and float(hm.get("value") or 0.0) > 0.25:
            heatmap_peaks.append({
                "time": round(float(hm.get("start_time") or 0.0), 1),
                "score": round(float(hm.get("value") or 0.0), 4),
            })
    heatmap_peaks.sort(key=lambda x: x["score"], reverse=True)

    tags = [str(t).strip() for t in (info.get("tags") or []) if str(t).strip()][:20]
    categories = [str(c).strip() for c in (info.get("categories") or []) if str(c).strip()][:5]

    return {
        "id": info.get("id") or f"src_{int(time.time())}",
        "title": info.get("title") or "Untitled Source Video",
        "uploader": info.get("uploader") or info.get("channel") or platform.capitalize(),
        "language": str(info.get("language") or "").strip().lower(),
        "duration": duration,
        "is_live": bool(info.get("is_live", False)),
        "platform": platform,
        "webpage_url": info.get("webpage_url") or url,
        "thumbnail": info.get("thumbnail") or "",
        "description": description[:800],
        "tags": tags,
        "categories": categories,
        "chapters": chapters,
        "heatmap": heatmap_peaks[:15],
    }


def fetch_source_metadata(url: str) -> Dict:
    """Probes source video/stream metadata, language, chapters, tags, and replay heatmap via yt-dlp."""
    info = _extract_ytdlp_info(url)
    return _parse_meta_from_info(url, info)


def _format_fps(f: Dict) -> float:
    raw = f.get("fps")
    try:
        if raw is not None and float(raw) > 0:
            return float(raw)
    except Exception:
        pass
    hint = f"{f.get('format_id') or ''} {f.get('format_note') or ''}"
    m = re.search(r"(?:p|_)(60|50|48|30)\b", hint, re.IGNORECASE)
    return float(m.group(1)) if m else 0.0


def _pick_direct_stream_urls(info: Dict, max_height: int = 720) -> Dict:
    """
    Selects fast-seekable HLS (.m3u8) or live stream URLs (>=30fps, 60fps preferred)
    so FFmpeg can slice exact windows or capture live streams directly without downloading the full video.
    """
    fmts = info.get("formats") or []
    is_live = bool(info.get("is_live", False))

    hls_fmts = [f for f in fmts if "m3u8" in str(f.get("protocol") or "").lower() and f.get("url")]

    def _fps_sort_key(f: Dict) -> Tuple[bool, bool, int, float, float]:
        fps = _format_fps(f)
        return (fps >= 30.0, fps >= 50.0, int(f.get("height") or 0), fps, float(f.get("tbr") or 0.0))

    def _select_candidates(pool: List[Dict]) -> List[Dict]:
        within = [f for f in pool if not f.get("height") or int(f.get("height")) <= max_height]
        if not any(_format_fps(f) >= 30.0 for f in within):
            smooth_hd = [f for f in pool if _format_fps(f) >= 30.0 and int(f.get("height") or 0) <= 1080]
            if smooth_hd:
                within = smooth_hd
        return sorted(within, key=_fps_sort_key)

    # Combined muxed stream (Twitch live / Twitch VOD / muxed HLS)
    muxed_pool = [
        f for f in hls_fmts
        if f.get("vcodec") not in (None, "none")
        and (
            f.get("acodec") not in (None, "none")
            or ("twitch.tv" in str(info.get("webpage_url") or "").lower())
        )
    ]
    is_twitch_src = "twitch.tv" in str(info.get("webpage_url") or "").lower()
    muxed = _select_candidates(muxed_pool)
    if (is_live or is_twitch_src) and muxed:
        pick = muxed[-1]
        return {
            "video_url": pick["url"],
            "audio_url": None,
            "headers": pick.get("http_headers") or info.get("http_headers") or {},
            "is_muxed": True,
        }

    # Split HLS m3u8 video + audio (YouTube VOD / YouTube live HLS)
    vid_cands = _select_candidates([f for f in hls_fmts if f.get("vcodec") not in (None, "none")])
    avc_cands = [f for f in vid_cands if "avc1" in str(f.get("vcodec") or "").lower()]
    aud_cands = [
        f for f in hls_fmts
        if f.get("vcodec") in (None, "none")
    ]
    if vid_cands and aud_cands:
        if avc_cands and (any(_format_fps(f) >= 30.0 for f in avc_cands) or not any(_format_fps(f) >= 30.0 for f in vid_cands)):
            v_pick = avc_cands[-1]
        else:
            v_pick = vid_cands[-1]
        a_pick = aud_cands[-1]
        return {
            "video_url": v_pick["url"],
            "audio_url": a_pick["url"],
            "headers": v_pick.get("http_headers") or info.get("http_headers") or {},
            "is_muxed": False,
        }

    if muxed:
        pick = muxed[-1]
        return {
            "video_url": pick["url"],
            "audio_url": None,
            "headers": pick.get("http_headers") or info.get("http_headers") or {},
            "is_muxed": True,
        }

    # Live fallback direct url from info
    if is_live and info.get("url"):
        return {
            "video_url": info["url"],
            "audio_url": None,
            "headers": info.get("http_headers") or {},
            "is_muxed": True,
        }
    return {"video_url": None, "audio_url": None, "headers": {}, "is_muxed": False}


def _fetch_srt_subtitles(url: str, safe_stem: str, lang_code: str = "") -> Tuple[Optional[str], List[Dict]]:
    """Downloads tiny auto/manual .srt subtitles without downloading video (~1-2s)."""
    out_template = os.path.join(SUPOCLIP_WORKSPACE_DIR, f"{safe_stem}.%(ext)s")
    sub_langs = f"{lang_code}.*,{lang_code}-orig,en.*" if lang_code else "en.*,en-orig"
    sub_cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--no-warnings", "--ignore-errors", "--skip-download",
        "--write-auto-subs", "--write-subs",
        "--sub-langs", sub_langs,
        "--convert-subs", "srt",
        "-o", out_template,
    ]
    ck = _cookie_file_path()
    if ck:
        sub_cmd.extend(["--cookies", ck])
    sub_cmd.append(url)
    try:
        subprocess.run(sub_cmd, capture_output=True, text=True, timeout=18)
        srt_files = [
            os.path.join(SUPOCLIP_WORKSPACE_DIR, fn)
            for fn in os.listdir(SUPOCLIP_WORKSPACE_DIR)
            if fn.startswith(safe_stem) and fn.lower().endswith(".srt")
        ]
        if srt_files:
            pref = [p for p in srt_files if lang_code and f".{lang_code}." in os.path.basename(p).lower()]
            srt_path = pref[0] if pref else srt_files[0]
            return srt_path, _parse_srt_segments(srt_path)
    except Exception as sub_e:
        print(f"[SupoClip] Optional subtitle fetch skipped: {sub_e}")
    return None, []


def _format_ffmpeg_headers(headers: Optional[Dict]) -> Optional[str]:
    if not headers:
        return None
    parts = [f"{k}: {v}" for k, v in headers.items() if k and v and str(k).lower() in ("user-agent", "referer", "origin")]
    return ("\r\n".join(parts) + "\r\n") if parts else None


def slice_stream_window(
    video_url: str,
    audio_url: Optional[str],
    headers: Optional[Dict],
    start_sec: float,
    duration_sec: float,
    out_path: str,
    is_live: bool = False,
) -> Optional[str]:
    """
    Captures ONLY the needed [start_sec, start_sec+duration_sec] slice (or live rolling window)
    directly from HLS/remote streams without downloading the full source video.
    """
    if not video_url:
        return None
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    dur = max(4.0, float(duration_sec))
    hdr_str = _format_ffmpeg_headers(headers)

    def _build_slice_cmd(reencode: bool = False) -> List[str]:
        cmd = ["ffmpeg", "-y", "-v", "error"]
        if not is_live:
            ss = max(0.0, float(start_sec))
            if hdr_str:
                cmd.extend(["-headers", hdr_str])
            cmd.extend(["-ss", f"{ss:.2f}", "-t", f"{dur:.2f}", "-i", video_url])
            if audio_url:
                if hdr_str:
                    cmd.extend(["-headers", hdr_str])
                cmd.extend(["-ss", f"{ss:.2f}", "-t", f"{dur:.2f}", "-i", audio_url])
                cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])
        else:
            if hdr_str:
                cmd.extend(["-headers", hdr_str])
            cmd.extend(["-i", video_url])
            if audio_url:
                if hdr_str:
                    cmd.extend(["-headers", hdr_str])
                cmd.extend(["-i", audio_url, "-map", "0:v:0", "-map", "1:a:0"])
            cmd.extend(["-t", f"{dur:.2f}"])
        if reencode:
            cmd.extend(["-vsync", "cfr", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-c:a", "aac", "-b:a", "128k"])
        else:
            cmd.extend(["-c", "copy"])
        cmd.append(out_path)
        return cmd

    timeout_s = max(45, int(dur) + 45) if is_live else max(30, int(dur) + 25)
    for reencode in (False, True):
        try:
            proc = subprocess.run(_build_slice_cmd(reencode=reencode), capture_output=True, text=True, timeout=timeout_s)
            if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 10_000:
                return out_path
        except Exception as e:
            print(f"[SupoClip] Stream slice note (reencode={reencode}): {e}")
    return None


def probe_remote_audio_peaks(
    audio_or_video_url: str,
    headers: Optional[Dict],
    duration_sec: float,
    checkpoints: int = 5,
) -> List[Dict]:
    """Probes short 12s remote audio windows in parallel across a long VOD when chapters/subs are absent."""
    if not audio_or_video_url or duration_sec <= 30.0:
        return []
    lo = 10.0 if duration_sec > 90 else 2.0
    hi = max(lo + 10.0, duration_sec - 20.0)
    span = hi - lo
    hdr_str = _format_ffmpeg_headers(headers)
    times = [round(lo + span * (i + 0.5) / float(checkpoints), 1) for i in range(checkpoints)]

    def _probe_one(t_sec: float) -> Optional[Dict]:
        cmd = ["ffmpeg", "-v", "error"]
        if hdr_str:
            cmd.extend(["-headers", hdr_str])
        cmd.extend(["-ss", f"{t_sec:.1f}", "-t", "12", "-i", audio_or_video_url, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"])
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=18)
            raw = p.stdout
            if not raw or len(raw) < 3200:
                return None
            samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            n_sec = len(samples) // 8000
            if n_sec < 2:
                return None
            sec_rms = np.sqrt(np.mean(samples[:n_sec * 8000].reshape(n_sec, 8000) ** 2, axis=1))
            best_i = int(np.argmax(sec_rms))
            score = float(sec_rms[best_i]) / (float(np.median(sec_rms)) + 1e-5)
            return {
                "peak_t": round(t_sec + float(best_i), 2),
                "zone_start": max(0.0, t_sec - 15.0),
                "zone_end": min(duration_sec, t_sec + 30.0),
                "score": round(float(score), 3),
                "reason": f"Remote stream audio spike at {_format_mmss(t_sec + best_i)}",
                "chapter": None,
            }
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=min(4, len(times))) as ex:
        results = [r for r in ex.map(_probe_one, times) if r is not None]
    results.sort(key=lambda x: x["score"], reverse=True)
    return results


def _parse_srt_segments(srt_path: str) -> List[Dict]:
    if not srt_path or not os.path.exists(srt_path):
        return []
    segments = []
    try:
        with open(srt_path, "r", encoding="utf-8", errors="ignore") as f:
            blocks = re.split(r"\r?\n\r?\n+", f.read().strip())
        ts_re = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")
        for blk in blocks:
            lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
            if len(lines) < 2:
                continue
            m = None
            text_start = 1
            for idx, ln in enumerate(lines[:3]):
                m = ts_re.search(ln)
                if m:
                    text_start = idx + 1
                    break
            if not m:
                continue
            h1, m1, s1, ms1, h2, m2, s2, ms2 = [int(x) for x in m.groups()]
            start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
            end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
            txt = re.sub(r"<[^>]+>", "", " ".join(lines[text_start:])).strip()
            if txt:
                segments.append({"start": round(start, 2), "end": round(end, 2), "text": txt, "words": []})
    except Exception as e:
        print(f"[SupoClip] SRT parse note: {e}")
    return segments


def download_source_and_subtitles(url: str, max_live_seconds: int = 300) -> Dict:
    """Downloads the exact pasted VOD or bounded livestream window + best-effort native-language subtitles."""
    meta = fetch_source_metadata(url)
    ts = int(time.time())
    safe_stem = f"supo_src_{meta['platform']}_{ts}"
    out_template = os.path.join(SUPOCLIP_WORKSPACE_DIR, f"{safe_stem}.%(ext)s")

    dur_total = float(meta.get("duration") or 0.0)
    max_h = 720 if dur_total <= 900 else (480 if dur_total <= 2700 else 360)

    def _build_cmd(height: int, sections: Optional[str] = None) -> List[str]:
        c = [
            sys.executable, "-m", "yt_dlp",
            "--no-playlist",
            "--no-warnings",
            "--concurrent-fragments", "8",
            "-f", f"bestvideo[ext=mp4][height<={height}][fps>=30]+bestaudio[ext=m4a]/best[ext=mp4][height<={height}][fps>=30]/bestvideo[height<={height}][fps>=30]+bestaudio/best[height<={height}][fps>=30]/bestvideo[ext=mp4][height<={height}]+bestaudio[ext=m4a]/best[ext=mp4][height<={height}]/bestvideo[height<={height}]+bestaudio/best[height<={height}]/best",
            "--merge-output-format", "mp4",
            "-o", out_template,
        ]
        ck = _cookie_file_path()
        if ck:
            c.extend(["--cookies", ck])
        if sections:
            c.extend(["--download-sections", sections])
        c.append(url)
        return c

    def _find_video() -> Optional[str]:
        for fname in os.listdir(SUPOCLIP_WORKSPACE_DIR):
            if fname.startswith(safe_stem) and fname.lower().endswith(".mp4"):
                return os.path.join(SUPOCLIP_WORKSPACE_DIR, fname)
        return None

    def _run(c: List[str], timeout_s: int):
        try:
            return subprocess.run(c, capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            print(f"[SupoClip] yt-dlp attempt timed out after {timeout_s}s")
            return None

    for stale in os.listdir(SUPOCLIP_WORKSPACE_DIR):
        if stale.endswith((".part", ".ytdl")):
            try:
                os.remove(os.path.join(SUPOCLIP_WORKSPACE_DIR, stale))
            except Exception:
                pass

    print(f"[SupoClip] Downloading {meta['platform']} source ({'LIVE bounded' if meta['is_live'] else 'VOD'}, <= {max_h}p): {meta['title']} ({url})")
    if meta["is_live"]:
        proc = _run(_build_cmd(720, f"*0-{int(max_live_seconds)}"), 420)
    else:
        proc = _run(_build_cmd(max_h), 1500)
    video_path = _find_video()

    if (not video_path or not os.path.exists(video_path)) and not meta["is_live"]:
        for stale in os.listdir(SUPOCLIP_WORKSPACE_DIR):
            if stale.startswith(safe_stem):
                try:
                    os.remove(os.path.join(SUPOCLIP_WORKSPACE_DIR, stale))
                except Exception:
                    pass
        print("[SupoClip] Falling back to bounded first-10-minutes 360p download...")
        proc = _run(_build_cmd(360, "*0-600"), 600)
        video_path = _find_video()

    if not video_path or not os.path.exists(video_path):
        err_tail = ((proc.stderr or proc.stdout) if proc else "yt-dlp download timed out") or "Unknown yt-dlp download error"
        raise RuntimeError(f"Failed to download source video via yt-dlp: {str(err_tail)[-400:]}")

    srt_path = None
    if not meta["is_live"]:
        lang_code = meta.get("language") or ""
        sub_langs = f"{lang_code}.*,{lang_code}-orig,en.*" if lang_code else "en.*,en-orig"
        try:
            sub_cmd = [
                sys.executable, "-m", "yt_dlp",
                "--no-playlist",
                "--no-warnings",
                "--ignore-errors",
                "--skip-download",
                "--write-auto-subs",
                "--write-subs",
                "--sub-langs", sub_langs,
                "--convert-subs", "srt",
                "-o", out_template,
                url,
            ]
            subprocess.run(sub_cmd, capture_output=True, text=True, timeout=15)
            srt_files = [
                os.path.join(SUPOCLIP_WORKSPACE_DIR, fn)
                for fn in os.listdir(SUPOCLIP_WORKSPACE_DIR)
                if fn.startswith(safe_stem) and fn.lower().endswith(".srt")
            ]
            if srt_files:
                if lang_code:
                    pref = [p for p in srt_files if f".{lang_code}." in os.path.basename(p).lower()]
                    srt_path = pref[0] if pref else srt_files[0]
                else:
                    srt_path = srt_files[0]
        except Exception as sub_e:
            print(f"[SupoClip] Optional subtitle fetch skipped: {sub_e}")

    probe = probe_video_info(video_path)
    if probe["duration"] > 0:
        meta["duration"] = probe["duration"]

    return {
        "video_path": video_path,
        "srt_path": srt_path,
        "safe_stem": safe_stem,
        "meta": meta,
        "probe": probe,
        "transcript": _parse_srt_segments(srt_path),
    }


def _parse_ffprobe_fps(rate_str: Optional[str]) -> float:
    s = str(rate_str or "").strip()
    if not s or s in ("0/0", "N/A"):
        return 0.0
    try:
        if "/" in s:
            num, den = s.split("/", 1)
            d = float(den)
            return float(num) / d if d > 0 else 0.0
        return float(s)
    except Exception:
        return 0.0


def probe_video_info(video_path: str) -> Dict:
    """Inspects local MP4 duration, resolution, FPS, and audio presence via ffprobe."""
    cmd = [
        "ffprobe", "-v", "quiet",
        "-print_format", "json",
        "-show_format", "-show_streams",
        video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    data = json.loads(res.stdout or "{}")
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    raw_fps = _parse_ffprobe_fps(v_stream.get("avg_frame_rate")) or _parse_ffprobe_fps(v_stream.get("r_frame_rate")) or 30.0
    fps = raw_fps if (1.0 <= raw_fps <= 240.0) else 30.0
    return {
        "duration": round(duration, 2),
        "width": int(v_stream.get("width") or 1920),
        "height": int(v_stream.get("height") or 1080),
        "fps": round(fps, 2),
        "has_audio": a_stream is not None,
    }


def find_first_non_blank_sec(video_path: str, start_sec: float = 0.0, max_scan_sec: float = 4.0) -> float:
    """Scans leading frames at 10fps and returns the first timestamp that is neither dark/blank nor solid flat."""
    base_s = max(0.0, float(start_sec or 0.0))
    scan_s = max(0.5, float(max_scan_sec or 4.0))
    cmd = [
        "ffmpeg", "-v", "error",
        "-ss", f"{base_s:.2f}",
        "-t", f"{scan_s:.2f}",
        "-i", video_path,
        "-vf", "fps=10,scale=64:36,format=gray",
        "-f", "rawvideo", "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=25)
        raw = proc.stdout or b""
        frame_sz = 64 * 36
        n_frames = len(raw) // frame_sz
        if n_frames <= 0:
            return round(base_s, 2)
        arr = np.frombuffer(raw[: n_frames * frame_sz], dtype=np.uint8).reshape(n_frames, frame_sz).astype(np.float32)
        means = arr.mean(axis=1)
        stds = arr.std(axis=1)
        for idx in range(n_frames):
            if float(means[idx]) >= 18.0 and float(stds[idx]) >= 8.0:
                return round(base_s + idx * 0.1, 2)
    except Exception:
        pass
    return round(base_s, 2)


def extract_non_blank_thumbnail(video_path: str, out_jpg: Optional[str] = None) -> Optional[str]:
    """Extracts a crisp, non-blank JPEG miniature at the first visually active frame."""
    if not video_path or not os.path.exists(video_path):
        return None
    dest = out_jpg or f"{video_path}.jpg"
    good_sec = find_first_non_blank_sec(video_path, 0.0, 4.0)
    try:
        p = subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-ss", f"{good_sec:.2f}",
                "-i", video_path,
                "-frames:v", "1",
                "-q:v", "3",
                dest,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if p.returncode == 0 and os.path.isfile(dest) and os.path.getsize(dest) > 512:
            return dest
    except Exception:
        pass
    return None


def analyze_audio_curve(video_path: str, bucket_sec: float = 1.0) -> Tuple[np.ndarray, List[float]]:
    """Computes per-second RMS excitement prominence curve AND sustained pause valleys (>=0.55s quiet gaps)."""
    cmd = [
        "ffmpeg", "-v", "error", "-i", video_path,
        "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
        raw = proc.stdout
        if not raw or len(raw) < 1600:
            return np.zeros(0, dtype=np.float32), []
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

        # 1. Per-bucket excitement score combining RMS level + local dynamic jump
        bucket_samples = max(1, int(8000 * bucket_sec))
        total_buckets = len(samples) // bucket_samples
        scores = np.zeros(total_buckets, dtype=np.float32)
        if total_buckets > 0:
            trimmed = samples[:total_buckets * bucket_samples].reshape(total_buckets, bucket_samples)
            rms_vals = np.sqrt(np.mean(trimmed ** 2, axis=1))
            global_med = float(np.median(rms_vals)) + 1e-5
            for idx, val in enumerate(rms_vals):
                w0 = max(0, idx - 12)
                w1 = min(total_buckets, idx + 13)
                local_med = float(np.median(rms_vals[w0:w1])) + 1e-5
                prominence = float(val) / local_med
                scores[idx] = float(val) * (0.50 + 0.50 * min(prominence, 3.2)) / global_med

        # 2. Sustained low-energy pause valleys (>= 0.50s continuous quiet / speech break)
        step_sec = 0.25
        step_samples = int(8000 * step_sec)
        n_steps = len(samples) // step_samples
        valleys: List[float] = []
        if n_steps >= 8:
            rms_q = np.sqrt(np.mean(samples[:n_steps * step_samples].reshape(n_steps, step_samples) ** 2, axis=1))
            for i in range(2, n_steps - 2):
                w0 = max(0, i - 16)
                w1 = min(n_steps, i + 17)
                local_med = float(np.median(rms_q[w0:w1])) + 1e-6
                # Sustained 0.50s pause where two adjacent steps both drop below 55% of local energy
                if float(rms_q[i]) < 0.55 * local_med and float(rms_q[i + 1]) < 0.58 * local_med:
                    t_v = round((i + 0.5) * step_sec, 2)
                    if not valleys or t_v - valleys[-1] >= 1.2:
                        valleys.append(t_v)
        return scores, valleys
    except Exception as e:
        print(f"[SupoClip] Audio curve note: {e}")
        return np.zeros(0, dtype=np.float32), []


def analyze_audio_peaks(video_path: str, bucket_sec: float = 2.0, top_k: int = 24) -> List[Dict]:
    """Computes well-separated RMS excitement peaks across the full video."""
    scores, _ = analyze_audio_curve(video_path, bucket_sec=1.0)
    if len(scores) == 0:
        return []
    n = len(scores)
    # Suppress near-duplicate adjacent buckets (enforce >= 12s minimum separation between peaks)
    min_sep = max(6, min(18, n // max(1, top_k)))
    order = np.argsort(scores)[::-1]
    peaks: List[Dict] = []
    for idx in order:
        if n > 20 and (idx < 4 or idx >= n - 4):
            continue
        if any(abs(int(idx) - int(p["time"])) < min_sep for p in peaks):
            continue
        peaks.append({"time": float(idx), "energy": round(float(scores[idx]), 3), "score": round(float(scores[idx]), 3)})
        if len(peaks) >= top_k:
            break
    return peaks


def _analyze_visual_frames(video_path: str) -> Tuple[np.ndarray, np.ndarray, List[float]]:
    """Decodes 160x90 gray frames to compute per-sec mean diff, p95 localized flash diff, and scene cuts.
    On 1-2 core VMs/containers, decodes keyframes only (-skip_frame nokey @ 1fps) so 360s 1080p60
    streams finish quickly instead of timing out, falling back to full decode for short/sparse clips."""
    w, h = 160, 90
    frame_bytes = w * h
    low_cpu = config.effective_cpu_count() <= 2

    def _run_decode(keyframe_only: bool, fps: int, timeout_s: int) -> bytes:
        cmd = ["ffmpeg", "-v", "error"]
        if keyframe_only:
            cmd.extend(["-skip_frame", "nokey"])
        cmd.extend([
            "-i", video_path,
            "-vf", f"fps={fps},scale={w}:{h}:flags=fast_bilinear",
            "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
        ])
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
        return proc.stdout

    try:
        fps = 1 if low_cpu else 2
        raw = _run_decode(keyframe_only=low_cpu, fps=fps, timeout_s=45 if low_cpu else 120)
        n_frames = len(raw) // frame_bytes
        if low_cpu and n_frames < 8:
            # Fallback for very short synthetic videos with only 1 keyframe
            fps = 2
            raw = _run_decode(keyframe_only=False, fps=fps, timeout_s=60)
            n_frames = len(raw) // frame_bytes
        if n_frames < 4:
            empty = np.zeros(0, dtype=np.float32)
            return empty, empty, []
        frames = np.frombuffer(raw[:n_frames * frame_bytes], dtype=np.uint8).reshape(n_frames, h, w).astype(np.float32)
        abs_d = np.abs(frames[1:] - frames[:-1]) / 255.0
        diffs = np.mean(abs_d, axis=(1, 2))
        p95_diffs = np.percentile(abs_d, 95, axis=(1, 2)).astype(np.float32)

        n_sec = len(diffs) // fps
        sec_motion = diffs[:n_sec * fps].reshape(n_sec, fps).mean(axis=1) if n_sec > 0 else np.zeros(0, dtype=np.float32)
        sec_p95 = p95_diffs[:n_sec * fps].reshape(n_sec, fps).max(axis=1) if n_sec > 0 else np.zeros(0, dtype=np.float32)

        cuts: List[float] = []
        for i in range(1, len(diffs) - 1):
            w0 = max(0, i - 10)
            w1 = min(len(diffs), i + 11)
            local_med = float(np.median(diffs[w0:w1])) + 1e-5
            if diffs[i] > diffs[i - 1] and diffs[i] >= diffs[i + 1] and float(diffs[i]) > max(0.08, 2.15 * local_med):
                t_c = round((i + 1) / float(fps), 2)
                if not cuts or t_c - cuts[-1] >= 1.0:
                    cuts.append(t_c)
        return sec_motion, sec_p95, cuts
    except Exception as e:
        print(f"[SupoClip] Visual curve note: {e}")
        empty = np.zeros(0, dtype=np.float32)
        return empty, empty, []


def analyze_visual_curve_and_cuts(video_path: str) -> Tuple[np.ndarray, List[float]]:
    """Computes per-second visual action curve AND strong visual scene cut timestamps."""
    sec_motion, _sec_p95, cuts = _analyze_visual_frames(video_path)
    return sec_motion, cuts


def analyze_visual_peaks(video_path: str, bucket_sec: float = 2.0, top_k: int = 20) -> List[Dict]:
    """Computes well-separated visual motion peaks."""
    sec_motion, _ = analyze_visual_curve_and_cuts(video_path)
    if len(sec_motion) == 0:
        return []
    n = len(sec_motion)
    min_sep = max(6, min(18, n // max(1, top_k)))
    order = np.argsort(sec_motion)[::-1]
    peaks: List[Dict] = []
    for idx in order:
        if n > 20 and (idx < 4 or idx >= n - 4):
            continue
        if any(abs(int(idx) - int(p["time"])) < min_sep for p in peaks):
            continue
        peaks.append({"time": float(idx), "motion": round(float(sec_motion[idx]), 4)})
        if len(peaks) >= top_k:
            break
    return peaks


_VIRAL_LEXICON = (
    "no way", "what", "omg", "oh my god", "bro", "wait", "insane", "crazy", "wtf",
    "holy", "clutch", "look at", "impossible", "let's go", "lets go", "shut up",
    "what the", "no shot", "clip that", "oh no", "unbelievable", "insanity",
)


def _robust_z(arr: np.ndarray, mad_floor: float) -> np.ndarray:
    if len(arr) == 0:
        return np.zeros(0, dtype=np.float32)
    med = float(np.median(arr))
    mad = float(np.median(np.abs(arr - med))) * 1.4826
    scale = max(float(mad_floor), mad)
    return ((arr - med) / scale).astype(np.float32)


def detect_viral_moments_sec_by_sec(
    video_path: str,
    duration_sec: float,
    min_viral_score: int = DEFAULT_MIN_VIRAL_SCORE,
    max_moments: int = 5,
    language_hint: str = "",
    progress_cb: Optional[Callable[[str, int, int, Optional[Dict]], None]] = None,
) -> Dict:
    """
    Second-by-second (1.0s bucket) multi-modal viral moment detector combining:
      - 16 kHz mono vocal-hype band (800-3400 Hz) + positive spectral flux
      - 6s local dB onset jump (sudden shouts, laughs, reaction explosions)
      - 2fps 160x90 visual mean & 95th-percentile localized flash diff
      - Whisper speech rate & viral hype lexicon scoring with strict silence/filler rejection
    """
    sr = 16000
    cmd = ["ffmpeg", "-v", "error", "-i", video_path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "pipe:1"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=150)
        raw_audio = proc.stdout
    except Exception as e:
        print(f"[SupoClip] Viral audio extract note: {e}")
        raw_audio = b""

    samples = np.frombuffer(raw_audio, dtype=np.int16).astype(np.float32) / 32768.0 if raw_audio and len(raw_audio) >= sr * 4 else np.zeros(0, dtype=np.float32)
    n_sec = len(samples) // sr
    if n_sec < 4:
        n_fallback = max(0, int(duration_sec or 0))
        return {
            "moments": [],
            "segments": [],
            "words": [],
            "audio_curve": np.zeros(0, dtype=np.float32),
            "visual_curve": np.zeros(0, dtype=np.float32),
            "scene_cuts": [],
            "telemetry": {"sec_scanned": n_fallback, "peak_z": 0.0, "peak_vocal_z": 0.0, "peak_motion_z": 0.0, "candidates_found": 0, "max_viral_score": 0, "viral_gate_score": int(min_viral_score)},
        }

    rms_db = np.zeros(n_sec, dtype=np.float32)
    vocal_hype = np.zeros(n_sec, dtype=np.float32)
    flux = np.zeros(n_sec, dtype=np.float32)
    prev_mag: Optional[np.ndarray] = None

    for t in range(n_sec):
        seg = samples[t * sr : (t + 1) * sr]
        rms = float(np.sqrt(np.mean(seg * seg)))
        rms_db[t] = float(20.0 * np.log10(rms + 1e-6))
        mag = np.abs(np.fft.rfft(seg))
        # 800-3400 Hz matches bin indices 800..3400 directly on 1s @ 16kHz FFT
        band_rms = float(np.sqrt(np.mean(mag[800:3401] ** 2)))
        mag_norm = mag[:4000] / (float(np.sum(mag[:4000])) + 1e-6)
        spec_flux = float(np.mean(np.maximum(0.0, mag_norm - prev_mag))) * 4000.0 if prev_mag is not None else 0.0
        prev_mag = mag_norm
        vocal_hype[t] = band_rms * (1.0 + min(2.0, spec_flux))
        flux[t] = spec_flux

    db_jump = np.zeros(n_sec, dtype=np.float32)
    for t in range(1, n_sec):
        prev_med = float(np.median(rms_db[max(0, t - 6) : t]))
        db_jump[t] = float(rms_db[t] - prev_med)

    vocal_hype_z = _robust_z(vocal_hype, max(1e-3, 0.14 * float(np.median(vocal_hype)) + 0.05))
    onset_z = _robust_z(db_jump, 1.2)

    sec_motion, sec_p95, scene_cuts = _analyze_visual_frames(video_path)
    vis_raw = np.zeros(n_sec, dtype=np.float32)
    if len(sec_motion) > 0:
        m_v = min(n_sec, len(sec_motion))
        vis_raw[:m_v] = 0.55 * sec_motion[:m_v] + 0.45 * sec_p95[:m_v]
    visual_z = _robust_z(vis_raw, max(0.004, 0.18 * float(np.median(vis_raw)) + 0.004))

    sec_z = (0.45 * vocal_hype_z + 0.30 * onset_z + 0.25 * visual_z).astype(np.float32)
    smooth_z = np.convolve(sec_z, np.array([0.25, 0.50, 0.25], dtype=np.float32), mode="same")

    peak_z = round(float(np.max(sec_z)), 2)
    peak_vocal_z = round(float(np.max(vocal_hype_z)), 2)
    peak_motion_z = round(float(np.max(visual_z)), 2)
    avg_db = round(float(np.mean(rms_db)), 1)

    if progress_cb:
        try:
            progress_cb(
                "sec_scan",
                0,
                max_moments,
                {
                    "sec_scanned": n_sec,
                    "peak_z": peak_z,
                    "peak_vocal_z": peak_vocal_z,
                    "peak_motion_z": peak_motion_z,
                    "avg_db": avg_db,
                    "viral_gate_score": int(min_viral_score),
                },
            )
        except Exception:
            pass

    # Strictly extract separated peak candidates requiring real audio onset + visual or intense vocal hype
    has_visual_telemetry = len(sec_motion) > 0 and float(np.max(visual_z)) > 0.5
    min_peak_sep = 35 if n_sec >= 120 else 20
    candidate_indices = []
    for t in range(n_sec):
        if n_sec > 25 and (t < 3 or t >= n_sec - 4):
            continue
        if float(rms_db[t]) < -38.0 or float(sec_z[t]) < 1.60 or float(smooth_z[t]) < 1.45:
            continue
        if has_visual_telemetry:
            local_vz = float(np.max(visual_z[max(0, t - 2) : min(n_sec, t + 3)]))
            extreme_vocal = float(vocal_hype_z[t]) >= 3.2 and float(db_jump[t]) >= 7.0
            if local_vz < 0.40 and not extreme_vocal:
                continue
        candidate_indices.append(t)
    candidate_indices.sort(key=lambda t: float(smooth_z[t]), reverse=True)

    raw_peaks: List[int] = []
    for t in candidate_indices:
        if all(abs(t - prev_t) >= min_peak_sep for prev_t in raw_peaks):
            raw_peaks.append(t)
        if len(raw_peaks) >= max(max_moments * 2, 8):
            break

    # Skip Whisper completely if stream window had zero energetic peaks
    all_segments: List[Dict] = []
    all_words: List[Dict] = []
    if raw_peaks:
        if n_sec <= 240:
            all_segments, all_words = transcribe_window_with_words(video_path, 0.0, float(n_sec), language_hint=language_hint)
        else:
            for t in raw_peaks:
                w_s = max(0.0, float(t) - 18.0)
                w_e = min(float(duration_sec or n_sec), float(t) + 18.0)
                segs, wrds = transcribe_window_with_words(video_path, w_s, w_e, language_hint=language_hint)
                if segs:
                    all_segments = [s for s in all_segments if s["end"] < w_s or s["start"] > w_e] + segs
                if wrds:
                    all_words = [w for w in all_words if w["end"] < w_s or w["start"] > w_e] + wrds
            all_segments.sort(key=lambda s: float(s["start"]))
            all_words.sort(key=lambda w: float(w["start"]))

    accepted: List[Dict] = []
    max_score_seen = 0
    for t in raw_peaks:
        lo_t = max(0.0, float(t) - 10.0)
        hi_t = min(float(duration_sec or n_sec), float(t) + 14.0)
        win_span = max(1.0, hi_t - lo_t)
        snippet = _find_transcript_at(all_segments, lo_t, hi_t)
        win_words = [w for w in all_words if float(w["end"]) >= lo_t and float(w["start"]) <= hi_t]
        word_cnt = len(win_words)
        words_per_sec = float(word_cnt) / win_span

        z_val = float(sec_z[t])
        vj = float(vocal_hype_z[t])
        dj = float(db_jump[t])
        vz = float(visual_z[t])
        local_vz = float(np.max(visual_z[max(0, t - 2) : min(n_sec, t + 3)])) if len(visual_z) > 0 else vz

        score_f = 45.0 + min(38.0, z_val * 11.5)
        if dj >= 6.5:
            score_f += 8.0
        snip_low = snippet.lower()
        if snippet and ("!" in snippet or "?" in snippet or any(kw in snip_low for kw in _VIRAL_LEXICON)):
            score_f += 8.0
        if words_per_sec >= 1.8:
            score_f += 6.0
        if (dj >= 5.5 or vj >= 2.0) and local_vz >= 1.1:
            score_f += 6.0
        if word_cnt < 4 and vj < 2.8:
            score_f -= 22.0
        if has_visual_telemetry and local_vz < 0.55:
            score_f -= 10.0

        viral_score = int(round(max(0.0, min(99.0, score_f))))
        max_score_seen = max(max_score_seen, viral_score)
        if viral_score >= int(min_viral_score):
            accepted.append({
                "peak_t": float(t),
                "viral_score": viral_score,
                "score": float(viral_score),
                "peak_z": round(z_val, 2),
                "vocal_hype_z": round(vj, 2),
                "onset_z": round(float(onset_z[t]), 2),
                "visual_z": round(local_vz, 2),
                "db_jump": round(dj, 2),
                "rms_db": round(float(rms_db[t]), 1),
                "word_count": word_cnt,
                "snippet": snippet,
                "reason": f"Viral peak @ {_format_mmss(t)} (score {viral_score}, Z={z_val:.2f}σ, jump={dj:+.1f}dB)",
            })

    accepted.sort(key=lambda m: (m["viral_score"], m["peak_z"]), reverse=True)
    moment_cap = min(max_moments, 2) if n_sec >= 180 else max_moments
    telemetry = {
        "sec_scanned": n_sec,
        "peak_z": peak_z,
        "peak_vocal_z": peak_vocal_z,
        "peak_motion_z": peak_motion_z,
        "avg_db": avg_db,
        "candidates_raw": len(raw_peaks),
        "candidates_found": len(accepted),
        "max_viral_score": max_score_seen,
        "viral_gate_score": int(min_viral_score),
    }
    if progress_cb:
        try:
            progress_cb("sec_scan", 0, max_moments, telemetry)
        except Exception:
            pass

    return {
        "moments": accepted[:moment_cap],
        "segments": all_segments,
        "words": all_words,
        "audio_curve": sec_z,
        "visual_curve": sec_motion,
        "scene_cuts": scene_cuts,
        "telemetry": telemetry,
    }


def transcribe_window_with_words(
    video_path: str,
    win_start: float,
    win_end: float,
    language_hint: str = "",
) -> Tuple[List[Dict], List[Dict]]:
    """Extracts [win_start, win_end] audio in-memory and runs faster-whisper with word timestamps."""
    model = _get_whisper_model()
    if model is None or not os.path.exists(video_path):
        return [], []
    dur = max(2.0, float(win_end - win_start))
    cmd = [
        "ffmpeg", "-v", "error",
        "-ss", f"{max(0.0, win_start):.2f}",
        "-t", f"{dur:.2f}",
        "-i", video_path,
        "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
        raw = proc.stdout
        if not raw or len(raw) < 3200:
            return [], []
        audio_f32 = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        lang = language_hint if (language_hint and len(language_hint) <= 3) else None
        segs_iter, _info = model.transcribe(
            audio_f32,
            language=lang,
            word_timestamps=True,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 380},
        )
        segments: List[Dict] = []
        words: List[Dict] = []
        for s in segs_iter:
            txt = (s.text or "").strip()
            if not txt:
                continue
            s_words = []
            for w in (s.words or []):
                wt = (w.word or "").strip()
                if not wt:
                    continue
                w_item = {
                    "start": round(win_start + float(w.start), 2),
                    "end": round(win_start + float(w.end), 2),
                    "word": wt,
                }
                s_words.append(w_item)
                words.append(w_item)
            segments.append({
                "start": round(win_start + float(s.start), 2),
                "end": round(win_start + float(s.end), 2),
                "text": txt,
                "words": s_words,
            })
        return segments, words
    except Exception as e:
        print(f"[SupoClip] Whisper transcription note ({win_start:.1f}-{win_end:.1f}s): {e}")
        return [], []


def _format_mmss(sec: float) -> str:
    sec = max(0, int(round(sec)))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _clean_title_subject(title: str) -> str:
    if not title:
        return "Highlight"
    cleaned = re.sub(r"[\U00010000-\U0010FFFF\u2600-\u27BF\uFE0F]+", " ", title)
    cleaned = re.sub(r"\b20\d{2}[-/]\d{2}[-/]\d{2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\b", " ", cleaned)
    cleaned = re.sub(r"\(\s*live\s*\)|\[\s*live\s*\]|\blive(?:\s+stream)?\b|\blivestream\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", cleaned)
    cleaned = re.sub(r"[*•—–|!?:;]+|\.{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    m_for = re.search(r"\b(?:for|in|on)\s+([A-Za-z0-9][A-Za-z0-9\s:&'-]{2,28})$", cleaned, flags=re.IGNORECASE)
    if m_for:
        subj = m_for.group(1).strip()
        if len(subj) >= 3:
            return subj
    words = cleaned.split()
    return " ".join(words[:5]) if words else "Gaming Highlight"


def _infer_subject_and_keywords(
    title: str,
    topic_focus: str,
    tags: Optional[List[str]] = None,
    uploader: str = "",
) -> Tuple[str, List[str]]:
    raw_topic = (topic_focus or "").strip()
    is_auto = not raw_topic or raw_topic.lower() in ("auto", "auto-detect", "auto (from video)", "auto-detect from video")
    subject = _clean_title_subject(title) if is_auto else raw_topic

    kw_candidates: List[str] = []
    for src in ([subject, title, uploader] + list(tags or [])):
        for token in re.findall(r"[^\W_]{3,}", str(src or ""), flags=re.UNICODE):
            low = token.lower()
            if low not in STOPWORDS and low not in [k.lower() for k in kw_candidates]:
                kw_candidates.append(token)
    return subject, kw_candidates[:10]


def _build_default_caption(
    hook: str,
    title: str,
    topic_focus: str,
    platform: str,
    uploader: str = "",
    tags: Optional[List[str]] = None,
    chapter_title: str = "",
    target_username: str = "",
) -> str:
    clean_hook = (hook or "MUST-WATCH HIGHLIGHT 🔥").strip()
    subject, keywords = _infer_subject_and_keywords(title, topic_focus, tags=tags, uploader=uploader)

    hashtag_list: List[str] = []

    def _add_tag(raw_w: str) -> None:
        alnum = "".join(w.capitalize() for w in re.findall(r"[A-Za-z0-9]+", raw_w))
        if len(alnum) >= 3:
            tag = f"#{alnum}"
            if tag.lower() not in [t.lower() for t in hashtag_list]:
                hashtag_list.append(tag)

    _add_tag(subject)
    if uploader:
        _add_tag(uploader)
    for t in (tags or [])[:6]:
        if len(t.split()) <= 3:
            _add_tag(t)
    for kw in keywords[:5]:
        _add_tag(kw)
    for generic in ("Reels", "ViralClips", "Highlights", f"{platform.capitalize()}Clips"):
        _add_tag(generic)

    tag_line = " ".join(hashtag_list[:10])
    source_credit = f" (via {uploader})" if uploader and uploader.lower() not in ("youtube", "twitch", "kick") else ""
    detail_line = f"{chapter_title} — {title[:85]}{source_credit}" if chapter_title else f"{title[:95]}{source_credit}"
    handle = (target_username or "").strip().lstrip("@")
    follow_cta = f"Follow @{handle} for daily clips." if handle else "Follow for daily clips."

    return (
        f"{clean_hook}\n"
        f"{detail_line}\n\n"
        f"Drop a 🔥 if this caught you off guard! {follow_cta}\n\n"
        f"{tag_line}"
    )


def _trim_phrase(text: str, max_chars: int = 44) -> str:
    """Shortens text cleanly along whole-word boundaries (never cutting mid-word)."""
    words = (text or "").split()
    out = []
    for w in words:
        cand = " ".join(out + [w])
        if len(cand) <= max_chars or not out:
            out.append(w)
        else:
            break
    return " ".join(out).strip()[:max_chars]


_FILLER_STARTS = {
    "uh", "um", "yeah", "yea", "yep", "okay", "ok", "so", "like", "you", "know",
    "i", "mean", "well", "actually", "literally", "right", "and", "but", "then",
}


def _strip_filler_prefix(words: List[str]) -> List[str]:
    out = list(words)
    while len(out) > 3 and out[0].lower().strip(",.!?;:") in _FILLER_STARTS:
        if len(out) >= 4 and out[0].lower() == "you" and out[1].lower().strip(",.!?;:") == "know":
            out = out[2:]
            continue
        if len(out) >= 4 and out[0].lower() == "i" and out[1].lower().strip(",.!?;:") == "mean":
            out = out[2:]
            continue
        out = out[1:]
    return out


def _build_contextual_hook(
    subject: str,
    title: str,
    chapter_title: str,
    transcript_snippet: str,
    idx: int,
) -> str:
    if chapter_title:
        ch_clean = re.sub(r"[.!?:]+$", "", chapter_title).strip().upper()
        ch_clean = re.sub(r"\b20\d{2}[-/]\d{2}[-/]\d{2}\b", "", ch_clean).strip()
        if len(ch_clean.split()) >= 2:
            return _trim_phrase(ch_clean, 38)

    if transcript_snippet:
        cleaned_raw = re.sub(r"\b20\d{2}[-/]\d{2}[-/]\d{2}(?:\s+\d{1,2}:\d{2})?\b", " ", transcript_snippet)
        clauses = [c.strip() for c in re.split(r"(?<=[!?])\s+|[.\n]+", cleaned_raw) if len(c.strip().split()) >= 3]
        best_clause = ""
        best_c_score = -1
        for cl in clauses:
            cl_low = cl.lower()
            sc = 0
            if "!" in cl or "?" in cl:
                sc += 3
            if any(kw in cl_low for kw in _VIRAL_LEXICON):
                sc += 4
            wds = _strip_filler_prefix(cl.split())
            if 3 <= len(wds) <= 7:
                sc += 2
            if sc > best_c_score:
                best_c_score = sc
                best_clause = " ".join(wds)
        if best_clause and best_c_score >= 3:
            cleaned_cl = re.sub(r"[,.!?;:]+$", "", re.sub(r"\s+", " ", best_clause)).strip().upper()
            return _trim_phrase(cleaned_cl, 38)

        wds_all = _strip_filler_prefix(re.sub(r"\s+", " ", cleaned_raw).strip().split())
        if len(wds_all) >= 3:
            cleaned_snip = re.sub(r"[,.!?;:]+$", "", " ".join(wds_all[:6])).strip().upper()
            return _trim_phrase(cleaned_snip, 38)

    clean_subj = _clean_title_subject(subject or title)
    subj_words = [w.upper() for w in re.sub(r"[*|•]+", " ", clean_subj).split() if len(w) >= 2]
    short_subj = _trim_phrase(" ".join(subj_words[:3]), 20) or "STREAM"
    low_title = f"{title} {subject}".lower()
    if any(k in low_title for k in ("guide", "money", "progression", "route", "tips", "how to", "tutorial")):
        guide_hooks = [
            f"{short_subj} SECRET TRICK",
            f"PRO {short_subj} STRATEGY",
            f"DON'T MISS THIS {short_subj} TIP",
        ]
        return _trim_phrase(guide_hooks[idx % len(guide_hooks)], 38)

    versatile_hooks = [
        f"INSANE {short_subj} MOMENT",
        f"NO WAY THIS HAPPENED",
        f"UNREAL {short_subj} CLUTCH",
        f"WAIT FOR THE REACTION",
    ]
    return _trim_phrase(versatile_hooks[idx % len(versatile_hooks)], 38)


def _plan_with_gemini(
    duration_sec: float,
    count: int,
    eff_len: float,
    topic_focus: str,
    title: str,
    platform: str,
    uploader: str,
    language: str,
    tags: List[str],
    chapters: List[Dict],
    transcript_segments: List[Dict],
    candidate_peaks: List[Dict],
) -> List[Dict]:
    api_key = _resolve_gemini_api_key()
    if not api_key:
        return []

    try:
        import requests as _req

        subject, _ = _infer_subject_and_keywords(title, topic_focus, tags=tags, uploader=uploader)
        chapters_text = "\n".join(
            f"- [{c['start_time']:.1f}s - {c['end_time']:.1f}s] {c['title']}"
            for c in (chapters or [])[:25]
        ) or "(No chapters)"

        # Sample speech excerpts across ALL stratified candidate zones (not just the first 5 minutes)
        zone_lines: List[str] = []
        seen_t = set()
        for p in (candidate_peaks or [])[:10]:
            pt = float(p["peak_t"])
            zone_lines.append(f"=== ZONE @ {_format_mmss(pt)} ({pt:.0f}s) ===")
            for s in (transcript_segments or []):
                st_s = float(s.get("start") or 0.0)
                if pt - 22.0 <= st_s <= pt + 28.0 and st_s not in seen_t:
                    seen_t.add(st_s)
                    zone_lines.append(f"[{st_s:.1f}s - {float(s.get('end') or st_s):.1f}s] {s['text']}")
        if len(zone_lines) <= len(candidate_peaks or []):
            step_t = max(1, len(transcript_segments or []) // 120)
            zone_lines = [
                f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['text']}"
                for s in (transcript_segments or [])[::step_t][:120]
            ]
        transcript_text = "\n".join(zone_lines[:150]) or "(No speech transcript available)"

        peaks_text = "\n".join(
            f"- Zone Peak @ {p['peak_t']:.1f}s (zone {p.get('zone_start', 0):.0f}-{p.get('zone_end', duration_sec):.0f}s, score={p.get('score', 1.0):.2f}): {p.get('snippet', '')[:160]}"
            for p in (candidate_peaks or [])[:12]
        ) or "None"

        min_len = max(10.0, round(eff_len * 0.55, 1))
        max_len = min(85.0, max(eff_len + 20.0, round(eff_len * 1.85, 1)))
        prompt = (
            f"You are SupoClip, an elite viral short-form video editor picking {count} COMPLETE, self-contained scenes.\n"
            f"Source Video:\n"
            f"- Title: {title}\n"
            f"- Creator: {uploader} | Language: {language or 'match source video'}\n"
            f"- Subject: {subject} | Focus: {topic_focus or 'Best complete viral moments across the entire video'}\n"
            f"- Duration: {duration_sec:.1f}s | Approx Clip Target: ~{eff_len:.0f}s (flexible {min_len:.0f}s–{max_len:.0f}s)\n\n"
            f"Chapters:\n{chapters_text}\n\n"
            f"Candidate High-Energy Zones Across Timeline:\n{peaks_text}\n\n"
            f"Spoken Transcript Lines With Exact Seconds:\n{transcript_text}\n\n"
            f"CRITICAL EDITING RULES:\n"
            f"1. Pick {count} DISTINCT, NON-OVERLAPPING scenes spread across DIFFERENT ZONE sections from early, middle, and late parts of the video (never cluster them all at the start).\n"
            f"2. Every clip MUST feel like a complete mini-story: start right where the setup/topic begins and end ONLY AFTER the climax, punchline, or speaker reaction finishes completely ({min_len:.0f}s–{max_len:.0f}s).\n"
            f"3. NEVER cut in the middle of a spoken sentence or right when the screaming/action starts.\n"
            f"4. Write punchy 3–6 word UPPERCASE `hook` banners tailored specifically to each scene (in the video's language if non-English, or matching audience language; NO timestamps in the hook).\n"
            f"5. Stay strictly faithful to the actual topic and facts of '{title}'.\n\n"
            f"Return ONLY a valid JSON array of {count} objects with keys:\n"
            f"- start_sec (float)\n"
            f"- end_sec (float, >= start_sec + {min_len:.0f})\n"
            f"- hook (3 to 6 uppercase words, NO timestamps, NO emojis)\n"
            f"- title (punchy clip title describing the exact scene)\n"
            f"- virality_score (int 82-99)\n"
            f"- reason (1 concise sentence explaining why this full scene hits)\n"
            f"- caption (engaging Instagram Reels caption + hashtags for '{title}')"
        )

        for model_name in ["gemini-flash-lite-latest", "gemini-2.5-flash"]:
            try:
                resp = _req.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "temperature": 0.35,
                            "maxOutputTokens": 2048,
                        },
                    },
                    timeout=18,
                )
                if resp.status_code != 200:
                    print(f"[SupoClip] Gemini ({model_name}) status {resp.status_code}")
                    continue
                cands = resp.json().get("candidates") or []
                if not cands:
                    continue
                parts = (cands[0].get("content") or {}).get("parts") or []
                raw = ((parts[0].get("text") if parts else "") or "").strip()
                if "```json" in raw:
                    raw = raw.split("```json")[1].split("```")[0].strip()
                elif "```" in raw:
                    raw = raw.split("```")[1].split("```")[0].strip()
                parsed = json.loads(raw)
                if isinstance(parsed, list) and parsed:
                    return parsed
            except Exception as ge:
                print(f"[SupoClip] Gemini planner ({model_name}) note: {ge}")
                continue
    except Exception as e:
        print(f"[SupoClip] Gemini planner error: {e}")
    return []


def _find_chapter_at(chapters: List[Dict], t_sec: float) -> str:
    for ch in chapters or []:
        s = float(ch.get("start_time") or 0.0)
        e = float(ch.get("end_time") or (s + 30.0))
        if s - 2.0 <= t_sec <= e + 2.0:
            return str(ch.get("title") or "").strip()
    return ""


def _find_transcript_at(transcript_segments: List[Dict], start_sec: float, end_sec: float) -> str:
    snippets = []
    for seg in transcript_segments or []:
        if seg["end"] >= start_sec and seg["start"] <= end_sec:
            snippets.append(seg["text"])
            if len(" ".join(snippets)) > 110:
                break
    return " ".join(snippets).strip()


def _select_stratified_zone_peaks(
    duration_sec: float,
    target_count: int,
    eff_len: float,
    audio_curve: np.ndarray,
    visual_curve: np.ndarray,
    heatmap: List[Dict],
    chapters: List[Dict],
) -> List[Dict]:
    """
    Divides the ENTIRE source video into stratified time zones so clips span the whole video
    (early setup, mid-game, climax, ending) rather than clustering in the first 3 minutes.
    """
    n_sec = int(max(len(audio_curve), len(visual_curve), round(duration_sec)))
    if n_sec <= 6:
        return [{"peak_t": round(duration_sec * 0.5, 2), "zone_start": 0.0, "zone_end": duration_sec, "score": 1.0, "reason": "Full short video clip"}]

    combined = np.ones(n_sec, dtype=np.float32) * 0.25
    if len(audio_curve) > 0:
        m_a = min(n_sec, len(audio_curve))
        combined[:m_a] += audio_curve[:m_a]
    if len(visual_curve) > 0:
        m_v = min(n_sec, len(visual_curve))
        vis_norm = visual_curve[:m_v] / (float(np.median(visual_curve[:m_v])) + 1e-5)
        combined[:m_v] += 0.45 * np.clip(vis_norm, 0.0, 4.0)
    for hm in heatmap or []:
        idx = int(round(float(hm.get("time") or 0)))
        if 0 <= idx < n_sec:
            lo, hi = max(0, idx - 5), min(n_sec, idx + 6)
            combined[lo:hi] += 1.6 * float(hm.get("score") or 0.5)

    # Suppress cold intro/outro credits on longer videos
    lo_bound = 8 if duration_sec > 90 else 2
    hi_bound = max(lo_bound + 4, n_sec - (8 if duration_sec > 90 else 2))

    # Build up to max(target_count + 2, 5) zones spanning the full video
    n_zones = max(target_count, min(8, target_count + 2)) if duration_sec > eff_len * 2.5 else target_count
    usable = max(10.0, float(hi_bound - lo_bound))
    zone_len = usable / float(max(1, n_zones))

    candidates: List[Dict] = []
    # Prefer creator chapters first if they cover substantive sections
    substantive_chapters = [
        c for c in (chapters or [])
        if not re.match(r"^(intro|outro|introduction|conclusion|credits|sponsor)\b", str(c.get("title") or "").strip().lower())
    ]
    for ch in substantive_chapters:
        cs = max(0, int(round(float(ch.get("start_time") or 0.0))))
        ce = min(n_sec, int(round(float(ch.get("end_time") or (cs + eff_len)))))
        if ce - cs < 8:
            continue
        sub = combined[cs:ce]
        best_rel = int(np.argmax(sub)) if len(sub) > 0 else 0
        peak_t = float(cs + best_rel)
        candidates.append({
            "peak_t": peak_t,
            "zone_start": float(cs),
            "zone_end": float(ce),
            "score": float(sub[best_rel]) + 0.5 if len(sub) > 0 else 1.5,
            "reason": f"Chapter scene: {ch.get('title', '').strip()}",
            "chapter": ch,
        })

    # Stratified zones across the entire video timeline
    for z_idx in range(n_zones):
        zs = int(round(lo_bound + z_idx * zone_len))
        ze = int(round(lo_bound + (z_idx + 1) * zone_len))
        ze = min(hi_bound, max(zs + 2, ze))
        sub = combined[zs:ze]
        if len(sub) == 0:
            continue
        best_rel = int(np.argmax(sub))
        peak_t = float(zs + best_rel)
        # Skip if very close to an already-added chapter peak
        if any(abs(peak_t - c["peak_t"]) < max(12.0, eff_len * 0.7) for c in candidates):
            continue
        candidates.append({
            "peak_t": peak_t,
            "zone_start": float(zs),
            "zone_end": float(ze),
            "score": float(sub[best_rel]),
            "reason": f"Dynamic high-excitement reaction at {_format_mmss(peak_t)}",
            "chapter": None,
        })

    # Reorder so we take the top representative from distinct time zones (covering early, middle, climax/ending)
    # Sort within non-overlapping spacing while preferring higher excitement + timeline spread
    candidates.sort(key=lambda c: c["score"], reverse=True)
    selected: List[Dict] = []
    min_peak_gap = max(eff_len * 1.10, usable / float(max(target_count + 1, 2))) if duration_sec > target_count * eff_len * 1.3 else 3.0
    for c in candidates:
        if all(abs(c["peak_t"] - prev["peak_t"]) >= min_peak_gap for prev in selected):
            selected.append(c)
        if len(selected) >= max(target_count + 2, 5):
            break
    # Top up if spacing was too strict
    for c in candidates:
        if len(selected) >= max(target_count + 2, 5):
            break
        if c not in selected:
            selected.append(c)

    selected.sort(key=lambda c: c["peak_t"])
    return selected


def _refine_window_natural_scene(
    peak_t: float,
    raw_start: Optional[float],
    raw_end: Optional[float],
    target_len: float,
    duration_sec: float,
    chapters: List[Dict],
    transcript_segments: List[Dict],
    audio_valleys: List[float],
    scene_cuts: List[float],
) -> Tuple[float, float]:
    """
    Constructs a natural, non-abrupt narrative arc around `peak_t` or `[raw_start, raw_end]`:
      - Lead-in / Setup before peak (starts on clean sentence start after speech gap >= 0.35s or macro cut)
      - Full Peak + Reaction Payoff Tail (extends after peak to finish complete sentence/thought + breathing room)
      - Approximate `target_len` (allows 0.55x..1.85x so whole scene finishes naturally)
    """
    if duration_sec <= 10.0:
        return 0.0, round(duration_sec, 2)

    min_len = min(duration_sec, max(9.0, round(target_len * 0.55, 2)))
    max_len = min(duration_sec, min(88.0, max(target_len + 20.0, round(target_len * 1.85, 2))))

    # Check if this belongs cleanly to a creator chapter that fits in [min_len, max_len]
    if raw_start is not None and raw_end is not None:
        anchor_t = 0.5 * (raw_start + raw_end)
    else:
        anchor_t = peak_t
    for idx, ch in enumerate(chapters or []):
        cs = float(ch.get("start_time") or 0.0)
        ce = float(ch.get("end_time") or (cs + target_len))
        if cs - 3.0 <= anchor_t <= ce and not re.match(r"^(intro|outro)\b", str(ch.get("title") or "").lower()):
            ch_len = ce - cs
            if min_len <= ch_len <= max_len:
                return round(max(0.0, cs), 2), round(min(duration_sec, ce), 2)

    # Ideal start & end placing `peak_t` at ~45% into the clip so BOTH buildup AND reaction tail are captured
    s_ideal = raw_start if raw_start is not None else max(0.0, peak_t - target_len * 0.45)
    s_ideal = max(0.0, min(duration_sec - min_len, s_ideal))

    # Snap START backward/around s_ideal to a natural sentence start / real silence onset / macro scene cut
    start_lo = max(0.0, s_ideal - 6.0)
    start_hi = min(duration_sec - min_len, s_ideal + 4.0)
    start_cands: List[Tuple[float, float]] = [(s_ideal, 0.5)]

    segs = sorted(transcript_segments or [], key=lambda x: float(x.get("start") or 0.0))
    for i, seg in enumerate(segs):
        ts = float(seg.get("start") or 0.0)
        if start_lo <= ts <= start_hi:
            prev_end = float(segs[i - 1].get("end") or 0.0) if i > 0 else 0.0
            prev_txt = str(segs[i - 1].get("text") or "").strip() if i > 0 else "."
            gap = max(0.0, ts - prev_end)
            new_sentence_bonus = 2.0 if (i == 0 or prev_txt.endswith((".", "!", "?", "...")) or gap >= 0.45) else 0.4
            snap_t = max(0.0, ts - 0.30)
            score = 2.4 + new_sentence_bonus - 0.15 * abs(snap_t - s_ideal)
            start_cands.append((snap_t, score))

    for sc in scene_cuts or []:
        if start_lo <= sc <= start_hi:
            start_cands.append((sc, 2.8 - 0.18 * abs(sc - s_ideal)))

    for av in audio_valleys or []:
        if start_lo <= av <= start_hi:
            start_cands.append((av, 2.2 - 0.16 * abs(av - s_ideal)))

    s = round(max(0.0, min(duration_sec - min_len, max(start_cands, key=lambda x: x[1])[0])), 2)

    # Snap END within [min_end, max_end], ensuring we stay AFTER peak_t + 3.5s reaction buffer
    win_lo = min(duration_sec, max(s + min_len, min(duration_sec, peak_t + 4.0)))
    win_hi = min(duration_sec, s + max_len)
    if win_lo > win_hi:
        win_lo = min(duration_sec, s + min_len)
    e_ideal = float(raw_end) if (raw_end is not None and win_lo <= float(raw_end) <= win_hi) else min(win_hi, max(win_lo, s + target_len))

    end_cands: List[Tuple[float, float]] = []
    if duration_sec <= win_hi:
        end_cands.append((duration_sec, 2.5))

    # Highest priority: real complete spoken sentence ending + post-sentence reaction breath (+0.65s)
    for i, seg in enumerate(segs):
        te = float(seg.get("end") or 0.0)
        if win_lo - 0.5 <= te <= win_hi - 0.4:
            txt = str(seg.get("text") or "").strip()
            next_gap = (float(segs[i + 1]["start"]) - te) if (i + 1 < len(segs)) else 1.2
            is_complete = txt.endswith((".", "!", "?", "...")) or next_gap >= 0.45
            if is_complete:
                natural_tail = min(0.75, max(0.45, next_gap * 0.65))
                cand_e = min(duration_sec, te + natural_tail)
                if win_lo <= cand_e <= win_hi:
                    score = 3.8 + (1.2 if txt.endswith((".", "!", "?")) else 0.0) + min(1.0, next_gap) - 0.06 * abs(cand_e - e_ideal)
                    end_cands.append((cand_e, score))

    # Macro visual cut near a sustained quiet valley (clean scene change)
    for sc in scene_cuts or []:
        if win_lo <= sc <= win_hi:
            near_quiet = any(abs(sc - av) <= 0.8 for av in (audio_valleys or []))
            score = 3.2 + (1.2 if near_quiet else 0.0) - 0.06 * abs(sc - e_ideal)
            end_cands.append((sc, score))

    # Sustained >=0.50s quiet audio valley + 0.25s settle tail
    for av in audio_valleys or []:
        cand_e = min(duration_sec, av + 0.25)
        if win_lo <= cand_e <= win_hi:
            end_cands.append((cand_e, 2.6 - 0.07 * abs(cand_e - e_ideal)))

    e = max(end_cands, key=lambda x: x[1])[0] if end_cands else e_ideal
    e = round(max(win_lo, min(duration_sec, e)), 2)
    return s, e


def _fmt_ass_ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60.0
    return f"{h}:{m:02d}:{s:05.2f}"


def _write_karaoke_ass(words: List[Dict], clip_start: float, clip_end: float, ass_path: str) -> Optional[str]:
    """Generates dynamic word-by-word gold-highlighted ASS subtitles synchronized cleanly inside [0, dur]."""
    clip_words = [
        {
            "start": max(0.0, float(w["start"]) - clip_start),
            "end": max(0.05, min(clip_end - clip_start, float(w["end"]) - clip_start)),
            "word": str(w.get("word") or "").strip(),
        }
        for w in (words or [])
        if float(w.get("end") or 0) > clip_start and float(w.get("start") or 0) < clip_end and str(w.get("word") or "").strip()
    ]
    if not clip_words:
        return None

    # Group words into punchy 2..4 word visual caption beats
    chunks: List[List[Dict]] = []
    cur: List[Dict] = []
    for idx, w in enumerate(clip_words):
        cur.append(w)
        char_len = sum(len(x["word"]) + 1 for x in cur)
        next_gap = (clip_words[idx + 1]["start"] - w["end"]) if (idx + 1 < len(clip_words)) else 1.0
        ends_clause = w["word"].endswith((".", "!", "?", ",", ":", ";"))
        if len(cur) >= 3 or char_len >= 22 or ends_clause or next_gap >= 0.40:
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)

    ass_font = "Arial" if sys.platform.startswith("win") else "DejaVu Sans"
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{ass_font},66,&H00FFFFFF,&H000AD6FF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,7,3,2,55,55,360,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for ch in chunks:
        c_end = max(ch[-1]["end"] + 0.08, ch[0]["start"] + 0.25)
        for active_i, w_act in enumerate(ch):
            ev_s = w_act["start"]
            ev_e = ch[active_i + 1]["start"] if active_i + 1 < len(ch) else c_end
            if ev_e <= ev_s + 0.02:
                ev_e = ev_s + 0.06
            parts = []
            for j, wj in enumerate(ch):
                safe_w = wj["word"].replace("{", "").replace("}", "").upper()
                if j == active_i:
                    parts.append(r"{\c&H000AD6FF&\fscx112\fscy112}" + safe_w + r"{\c&H00FFFFFF&\fscx100\fscy100}")
                else:
                    parts.append(r"{\c&H00FFFFFF&}" + safe_w)
            dialogue_txt = " ".join(parts)
            lines.append(f"Dialogue: 0,{_fmt_ass_ts(ev_s)},{_fmt_ass_ts(ev_e)},Default,,0,0,0,,{dialogue_txt}")

    with open(ass_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return ass_path


def _load_banner_font(size_px: int):
    for font_path in (
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\impact.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ):
        if os.path.exists(font_path):
            try:
                return ImageFont.truetype(font_path, size_px)
            except Exception:
                pass
    return ImageFont.load_default()


def _render_hook_banner_png(hook_text: str, out_png: str) -> Optional[str]:
    """Draws a 2x-supersampled, auto-fitted rounded glass headline banner PNG with two-tone gold highlight."""
    text = re.sub(r"[\U00010000-\U0010FFFF\u2600-\u27BF\uFE0F]+", "", (hook_text or "")).strip()
    text = re.sub(r"\b20\d{2}[-/]\d{2}[-/]\d{2}(?:\s+\d{1,2}:\d{2})?\b", "", text)
    text = re.sub(r"\s+", " ", text).strip().upper()
    if not text:
        return None

    scale = 2
    out_w, out_h = 1000, 190
    W, H = out_w * scale, out_h * scale
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    words = text.split()
    # Try crisp single-line at 46pt first if it fits inside 840px width; otherwise wrap neatly into 2 lines @ 40pt
    font_1 = _load_banner_font(46 * scale)
    one_bbox = draw.textbbox((0, 0), text, font=font_1, stroke_width=3 * scale)
    if (one_bbox[2] - one_bbox[0]) <= 860 * scale or len(words) <= 2:
        font = font_1
        lines = [text]
    else:
        font = _load_banner_font(40 * scale)
        # Balanced 2-line split rather than overflowing line 1 with 1 orphan word on line 2
        best_split = (words, [])
        best_diff = 10**9
        for i in range(1, len(words)):
            l1 = " ".join(words[:i])
            l2 = " ".join(words[i:])
            b1 = draw.textbbox((0, 0), l1, font=font, stroke_width=3 * scale)
            b2 = draw.textbbox((0, 0), l2, font=font, stroke_width=3 * scale)
            w1, w2 = (b1[2] - b1[0]), (b2[2] - b2[0])
            if w1 <= 880 * scale and w2 <= 880 * scale and abs(w1 - w2) < best_diff:
                best_diff = abs(w1 - w2)
                best_split = (words[:i], words[i:])
        lines = [" ".join(best_split[0])] + ([" ".join(best_split[1])] if best_split[1] else [])

    stroke_w = 3 * scale
    line_metrics = []
    max_line_w = 0
    for ln in lines:
        bb = draw.textbbox((0, 0), ln, font=font, stroke_width=stroke_w)
        lw = bb[2] - bb[0]
        lh = bb[3] - bb[1]
        line_metrics.append((ln, bb[0], bb[1], lw, lh))
        max_line_w = max(max_line_w, lw)

    line_gap = 14 * scale
    total_text_h = sum(m[4] for m in line_metrics) + max(0, len(line_metrics) - 1) * line_gap
    pill_w = min(W - 24 * scale, max_line_w + 92 * scale)
    pill_h = min(H - 16 * scale, total_text_h + 48 * scale)
    px0 = (W - pill_w) // 2
    py0 = (H - pill_h) // 2
    px1 = px0 + pill_w
    py1 = py0 + pill_h

    # Soft drop shadow behind pill
    draw.rounded_rectangle(
        [(px0 + 4 * scale, py0 + 6 * scale), (px1 + 4 * scale, py1 + 6 * scale)],
        radius=30 * scale,
        fill=(0, 0, 0, 145),
    )
    # Sleek dark glass body + vibrant gold accent border
    draw.rounded_rectangle(
        [(px0, py0), (px1, py1)],
        radius=30 * scale,
        fill=(12, 15, 28, 235),
        outline=(250, 204, 21, 235),
        width=3 * scale,
    )

    # Highlight last 1-2 words (excluding 1-2 char articles unless short phrase) in gold #FFD60A
    gold_count = 2 if len(words) >= 4 else 1
    gold_start_idx = max(0, len(words) - gold_count)
    global_word_idx = 0

    cur_y = py0 + (pill_h - total_text_h) // 2
    for ln, _bx0, by0, lw, lh in line_metrics:
        ln_words = ln.split()
        cur_x = (W - lw) // 2
        sp_w = draw.textlength(" ", font=font)
        for w_i, wd in enumerate(ln_words):
            color = (255, 214, 10, 255) if global_word_idx >= gold_start_idx else (255, 255, 255, 255)
            draw.text(
                (cur_x, cur_y - by0),
                wd,
                font=font,
                fill=color,
                stroke_width=stroke_w,
                stroke_fill=(0, 0, 0, 255),
            )
            wd_w = draw.textlength(wd, font=font)
            cur_x += wd_w + sp_w
            global_word_idx += 1
        cur_y += lh + line_gap

    img_final = img.resize((out_w, out_h), Image.Resampling.LANCZOS)
    img_final.save(out_png, "PNG")
    return out_png


def plan_supoclip_highlights(
    duration_sec: float,
    count: int = 3,
    clip_duration: int = 30,
    topic_focus: str = "",
    title: str = "",
    platform: str = "youtube",
    transcript_segments: Optional[List[Dict]] = None,
    audio_peaks: Optional[List[Dict]] = None,
    visual_peaks: Optional[List[Dict]] = None,
    chapters: Optional[List[Dict]] = None,
    heatmap: Optional[List[Dict]] = None,
    tags: Optional[List[str]] = None,
    uploader: str = "",
    audio_valleys: Optional[List[float]] = None,
    scene_cuts: Optional[List[float]] = None,
    language: str = "",
    candidate_zones: Optional[List[Dict]] = None,
    target_username: str = "",
) -> List[Dict]:
    """
    Plans `1..10` non-overlapping, scene-complete clip windows across the FULL video timeline.
    """
    target_count = max(1, min(10, int(count)))
    duration_sec = max(3.0, float(duration_sec or 30.0))
    eff_len = min(float(max(10, min(90, int(clip_duration)))), duration_sec)
    if duration_sec < 10.0:
        eff_len = duration_sec
    min_len = min(duration_sec, max(9.0, round(eff_len * 0.55, 2)))

    subject, _ = _infer_subject_and_keywords(title, topic_focus, tags=tags, uploader=uploader)
    chapters_list = list(chapters or [])
    transcript_list = list(transcript_segments or [])
    audio_list = list(audio_peaks or [])
    heatmap_list = list(heatmap or [])
    valleys_list = list(audio_valleys or [])
    cuts_list = list(scene_cuts or [])

    zones = list(candidate_zones or [])
    if not zones:
        # Build synthetic stratified zones from chapters / audio_peaks / even timeline
        for ch in chapters_list:
            try:
                cs = float(ch.get("start_time", 0.0))
                ce = float(ch.get("end_time", 0.0))
            except Exception:
                continue
            if ce - cs >= 8.0 and not re.match(r"^(intro|outro|credits|sponsor)\b", str(ch.get("title") or "").strip().lower()):
                zones.append({
                    "peak_t": round(0.5 * (cs + ce), 2),
                    "score": 1.2,
                    "reason": f"Chapter highlight: {str(ch.get('title') or '').strip() or _format_mmss(cs)}",
                    "chapter": ch,
                })
        for ap in audio_list:
            zones.append({"peak_t": float(ap["time"]), "score": float(ap.get("score", 1.0)), "reason": f"Audio excitement reaction at {_format_mmss(float(ap['time']))}"})
        if len(zones) < target_count:
            step = duration_sec / float(target_count + 1)
            for i in range(target_count):
                t = round(step * (i + 1), 2)
                zones.append({"peak_t": t, "score": 1.0, "reason": f"Featured highlight at {_format_mmss(t)}"})

    for z in zones:
        if not z.get("snippet"):
            z["snippet"] = _find_transcript_at(transcript_list, z["peak_t"] - 10, z["peak_t"] + 15)

    raw_ai = _plan_with_gemini(
        duration_sec=duration_sec,
        count=target_count,
        eff_len=eff_len,
        topic_focus=topic_focus,
        title=title,
        platform=platform,
        uploader=uploader,
        language=language,
        tags=list(tags or []),
        chapters=chapters_list,
        transcript_segments=transcript_list,
        candidate_peaks=zones,
    )

    planned: List[Dict] = []
    used_windows: List[Tuple[float, float]] = []

    def _overlaps(s: float, e: float) -> bool:
        if duration_sec <= target_count * eff_len * 1.1:
            return any(abs(s - ps) < 4.0 for ps, _pe in used_windows)
        for ps, pe in used_windows:
            if max(0.0, min(e, pe) - max(s, ps)) > 1.0:
                return True
        return False

    for idx, item in enumerate(raw_ai):
        if len(planned) >= target_count or not isinstance(item, dict):
            continue
        try:
            raw_s = max(0.0, min(max(0.0, duration_sec - min_len), float(item.get("start_sec", 0.0))))
            raw_e = float(item["end_sec"]) if item.get("end_sec") is not None else None
        except Exception:
            continue
        peak_t = 0.5 * (raw_s + raw_e) if raw_e else (raw_s + eff_len * 0.45)
        s, e = _refine_window_natural_scene(
            peak_t=peak_t,
            raw_start=raw_s,
            raw_end=raw_e,
            target_len=eff_len,
            duration_sec=duration_sec,
            chapters=chapters_list,
            transcript_segments=transcript_list,
            audio_valleys=valleys_list,
            scene_cuts=cuts_list,
        )
        if _overlaps(s, e):
            continue
        used_windows.append((s, e))
        dur = round(max(1.0, e - s), 2)
        ch_title = _find_chapter_at(chapters_list, 0.5 * (s + e))
        tr_snip = _find_transcript_at(transcript_list, s, e)
        default_hook = _build_contextual_hook(subject, title, ch_title, tr_snip, idx)
        raw_hook = str(item.get("hook") or "").strip()
        hook = _trim_phrase(raw_hook, 48) if raw_hook else default_hook
        clip_title = str(item.get("title") or ch_title or f"{subject} #{len(planned) + 1} ({_format_mmss(s)}–{_format_mmss(e)})").strip()
        score = int(max(78, min(99, int(item.get("virality_score", 95 - idx)))))
        caption = str(item.get("caption") or "").strip() or _build_default_caption(
            hook, title or clip_title, topic_focus, platform, uploader=uploader, tags=tags, chapter_title=ch_title, target_username=target_username
        )
        if subject:
            clean_subj_tag = "".join(w.capitalize() for w in re.findall(r"[A-Za-z0-9]+", subject.split()[0] if len(subject) > 22 else subject))
            if 3 <= len(clean_subj_tag) <= 22 and f"#{clean_subj_tag.lower()}" not in caption.lower():
                caption = f"{caption} #{clean_subj_tag}".strip()
        planned.append({
            "index": len(planned) + 1,
            "start_sec": round(s, 2),
            "end_sec": round(e, 2),
            "duration": dur,
            "peak_sec": round(peak_t, 2),
            "hook": hook,
            "title": clip_title,
            "virality_score": score,
            "reason": str(item.get("reason") or f"Complete scene from '{ch_title or title or subject}' ({_format_mmss(s)}–{_format_mmss(e)}).").strip(),
            "caption": caption,
        })

    # Fill any remaining slots strictly from non-overlapping stratified zone peaks & chapters across full video
    zone_pool = list(zones) + [
        {"peak_t": float(hm["time"]), "score": float(hm.get("score", 0.8)) + 0.5, "reason": "Most-replayed climax moment"}
        for hm in heatmap_list
    ]
    for c in zone_pool:
        if len(planned) >= target_count:
            break
        peak_t = float(c["peak_t"])
        ch = c.get("chapter")
        raw_s = float(ch["start_time"]) if (isinstance(ch, dict) and (float(ch["end_time"]) - float(ch["start_time"])) <= eff_len * 1.85) else None
        raw_e = float(ch["end_time"]) if raw_s is not None else None
        s, e = _refine_window_natural_scene(
            peak_t=peak_t,
            raw_start=raw_s,
            raw_end=raw_e,
            target_len=eff_len,
            duration_sec=duration_sec,
            chapters=chapters_list,
            transcript_segments=transcript_list,
            audio_valleys=valleys_list,
            scene_cuts=cuts_list,
        )
        if _overlaps(s, e):
            continue
        used_windows.append((s, e))
        dur = round(max(1.0, e - s), 2)
        idx = len(planned)
        ch_title = _find_chapter_at(chapters_list, 0.5 * (s + e))
        tr_snip = _find_transcript_at(transcript_list, s, e)
        hook = _build_contextual_hook(subject, title, ch_title, tr_snip, idx)
        clean_ch = re.sub(r"[.]+$", "", ch_title).strip()
        short_subj = _clean_title_subject(title) if subject == title else subject
        clip_title = f"{clean_ch} ({_format_mmss(s)}–{_format_mmss(e)})" if clean_ch else f"{_trim_phrase(short_subj, 28)} #{idx + 1} ({_format_mmss(s)}–{_format_mmss(e)})"
        score = max(80, 96 - idx * 2)
        reason_txt = tr_snip[:110] if tr_snip else c.get("reason", f"Scene at {_format_mmss(s)}")
        planned.append({
            "index": idx + 1,
            "start_sec": s,
            "end_sec": e,
            "duration": dur,
            "peak_sec": round(peak_t, 2),
            "hook": hook,
            "title": clip_title,
            "virality_score": score,
            "reason": reason_txt,
            "caption": _build_default_caption(
                hook, title or clip_title, topic_focus, platform, uploader=uploader, tags=tags, chapter_title=clean_ch, target_username=target_username
            ),
        })

    # Safety fallback spacing across whole video if count still not reached
    step = duration_sec / float(target_count + 1)
    i_fb = 0
    while len(planned) < target_count and i_fb < target_count * 2:
        raw_t = round(step * ((i_fb % target_count) + 0.5), 2)
        i_fb += 1
        s, e = _refine_window_natural_scene(
            peak_t=raw_t,
            raw_start=None,
            raw_end=None,
            target_len=eff_len,
            duration_sec=duration_sec,
            chapters=chapters_list,
            transcript_segments=transcript_list,
            audio_valleys=valleys_list,
            scene_cuts=cuts_list,
        )
        if _overlaps(s, e) and i_fb < target_count:
            continue
        used_windows.append((s, e))
        idx = len(planned)
        ch_title = _find_chapter_at(chapters_list, 0.5 * (s + e))
        tr_snip = _find_transcript_at(transcript_list, s, e)
        hook = _build_contextual_hook(subject, title, ch_title, tr_snip, idx)
        planned.append({
            "index": idx + 1,
            "start_sec": s,
            "end_sec": e,
            "duration": round(max(1.0, e - s), 2),
            "peak_sec": round(raw_t, 2),
            "hook": hook,
            "title": f"{_trim_phrase(subject, 28)} Clip #{idx + 1} ({_format_mmss(s)}–{_format_mmss(e)})",
            "virality_score": max(76, 90 - idx),
            "reason": f"Complete segment from {_format_mmss(s)} to {_format_mmss(e)}.",
            "caption": _build_default_caption(
                hook, title or subject, topic_focus, platform, uploader=uploader, tags=tags, chapter_title=ch_title, target_username=target_username
            ),
        })

    return planned[:target_count]


def render_supoclip_vertical(
    source_video: str,
    output_path: str,
    start_sec: float,
    duration_sec: float,
    layout: str = "blur_gaming",
    hook_text: str = "",
    has_audio: bool = True,
    words: Optional[List[Dict]] = None,
    peak_rel_sec: Optional[float] = None,
) -> str:
    """
    Renders a dynamic 1080x1920 9:16 H.264 MP4 vertical Reel:
      - Smooth kinetic zoom breathing centered on the scene peak
      - Unicode-safe top hook headline pill
      - Word-by-word gold-highlighted ASS captions below the action frame (when words supplied)
      - Broadcast audio normalization (`dynaudnorm`) + natural intro fade-in & 0.5s audio/video fade-out
    """
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    dur = max(1.0, float(duration_sec))
    start_sec = find_first_non_blank_sec(
        source_video,
        start_sec=max(0.0, float(start_sec)),
        max_scan_sec=min(3.5, dur * 0.35),
    )
    banner_png = None
    ass_path = None
    if hook_text:
        banner_png = _render_hook_banner_png(hook_text, f"{output_path}.banner.png")
    if words:
        ass_path = _write_karaoke_ass(words, start_sec, start_sec + dur, f"{output_path}.captions.ass")

    fade_out_v = max(0.3, round(dur - 0.50, 2))
    fade_out_a = max(0.3, round(dur - 0.45, 2))

    # Dynamic zoom curve (smooth subtle breath 1.00 -> 1.11 centered over clip duration, peaking near highlight)
    zoom_expr = f"1+0.11*pow(sin(PI*min(it,{dur:.2f})/{dur:.2f}),1.4)"

    low_cpu_host = _is_low_memory_host() or config.effective_cpu_count() <= 2
    bg_scale_flags = ":flags=fast_bilinear" if low_cpu_host else ""

    try:
        src_fps = float(probe_video_info(source_video).get("fps") or 30.0)
    except Exception:
        src_fps = 30.0
    target_fps = 60 if src_fps >= 45.0 else 30
    split_fps = f"fps={target_fps}," if (src_fps < 29.5 or (not low_cpu_host)) else ""
    bg_chain = (
        f"[bg]scale=135:240:force_original_aspect_ratio=increase:flags=fast_bilinear,"
        f"crop=135:240,boxblur=6:1,scale=1080:1920{bg_scale_flags}[bgblur];"
    )
    sharp_f = ",unsharp=3:3:0.55:3:3:0.0"

    try:
        if layout == "center_crop":
            if low_cpu_host:
                base_chain = f"[0:v]setpts=PTS-STARTPTS,{split_fps}scale=1080:1920:force_original_aspect_ratio=increase:flags=bilinear,crop=1080:1920{sharp_f}"
            else:
                base_chain = (
                    f"[0:v]setpts=PTS-STARTPTS,{split_fps}scale=-2:960,"
                    f"zoompan=z='1+0.09*sin(PI*min(it,{dur:.2f})/{dur:.2f})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x1920:fps={target_fps}{sharp_f}"
                )
        elif layout == "cinema_zoom":
            fg_part = (
                f"[fg]crop=iw*0.76:ih*0.76,scale=1080:810:flags=bilinear{sharp_f}[fgscaled];"
                if low_cpu_host
                else f"[fg]crop=iw*0.76:ih*0.76,scale=960:-2,zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x810:fps={target_fps}{sharp_f}[fgscaled];"
            )
            base_chain = (
                f"[0:v]setpts=PTS-STARTPTS,{split_fps}split=2[bg][fg];"
                + bg_chain
                + fg_part
                + "[bgblur][fgscaled]overlay=(W-w)/2:470"
            )
        else:
            # Slightly taller punchy 14:9 foreground crop + dynamic kinetic zoom + blur backdrop
            fg_part = (
                f"[fg]crop=iw*0.88:ih,scale=1080:676:flags=bilinear{sharp_f}[fgscaled];"
                if low_cpu_host
                else f"[fg]crop=iw*0.90:ih,scale=960:-2,zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x676:fps={target_fps}{sharp_f}[fgscaled];"
            )
            base_chain = (
                f"[0:v]setpts=PTS-STARTPTS,{split_fps}split=2[bg][fg];"
                + bg_chain
                + fg_part
                + "[bgblur][fgscaled]overlay=(W-w)/2:500"
            )

        inputs = ["-ss", f"{max(0.0, start_sec):.2f}", "-t", f"{dur:.2f}", "-i", source_video]
        post_filters: List[str] = []
        if ass_path and os.path.exists(ass_path):
            ass_esc = os.path.abspath(ass_path).replace("\\", "/").replace(":", "\\:")
            post_filters.append(f"ass='{ass_esc}'")
        # Start Frame 0 at full 100% brightness (no black fade-in) so Instagram Reel covers are never pitch black.
        post_filters.append(f"fade=t=out:st={fade_out_v:.2f}:d=0.50,setsar=1")
        post_chain = ",".join(post_filters)

        if banner_png and os.path.exists(banner_png):
            inputs.extend(["-i", banner_png])
            filter_complex = f"{base_chain}[comp];[comp][1:v]overlay=(W-w)/2:215,{post_chain}[vout]"
        else:
            filter_complex = f"{base_chain},{post_chain}[vout]"

        audio_filter: List[str] = []
        if not has_audio:
            inputs.extend(["-f", "lavfi", "-t", f"{dur:.2f}", "-i", "anullsrc=r=44100:cl=stereo"])
            audio_idx = 2 if (banner_png and os.path.exists(banner_png)) else 1
            audio_maps = ["-map", f"{audio_idx}:a"]
        else:
            audio_maps = ["-map", "0:a"]
            audio_filter = ["-af", f"asetpts=PTS-STARTPTS,dynaudnorm=f=120:g=9:p=0.9,afade=t=in:st=0:d=0.20,afade=t=out:st={fade_out_a:.2f}:d=0.45"]

        v_preset = "ultrafast" if (_is_low_memory_host() or config.effective_cpu_count() <= 2) else "veryfast"
        v_crf = "24" if v_preset == "ultrafast" else "23"
        cmd = [
            "ffmpeg", "-y", *inputs,
            "-filter_complex", filter_complex,
            "-map", "[vout]",
            *audio_maps,
            *audio_filter,
            "-r", str(target_fps), "-vsync", "cfr",
            "-map_metadata", "-1", "-map_chapters", "-1",
            "-c:v", "libx264", "-preset", v_preset, "-crf", v_crf,
            "-pix_fmt", "yuv420p", "-profile:v", "main", "-level", "4.1",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-shortest", "-movflags", "+faststart",
            output_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode != 0 or not os.path.exists(output_path):
            raise RuntimeError(f"FFmpeg render failed: {(proc.stderr or '')[-400:]}")
        extract_non_blank_thumbnail(output_path, f"{output_path}.jpg")
        return output_path
    finally:
        for tmp_f in (banner_png, ass_path):
            if tmp_f and os.path.exists(tmp_f):
                try:
                    os.remove(tmp_f)
                except Exception:
                    pass


def _build_clip_entry(
    plan: Dict,
    filename: str,
    clip_id: str,
    meta: Dict,
    subject: str,
    layout: str,
    batch_ts: int,
    target_account_id: str = "",
) -> Dict:
    thumb_path = os.path.join(SUPOCLIP_CLIPS_DIR, f"{filename}.jpg")
    return {
        "clip_id": clip_id,
        "index": plan["index"],
        "filename": filename,
        "media_url": f"/media/{filename}",
        "thumbnail_url": (f"/media/{filename}.jpg" if os.path.isfile(thumb_path) else (meta.get("thumbnail") or "")),
        "target_account_id": target_account_id,
        "source_url": meta["webpage_url"],
        "source_title": meta["title"],
        "source_uploader": meta.get("uploader") or "",
        "source_thumbnail": meta.get("thumbnail") or "",
        "platform": meta["platform"],
        "topic_focus": subject,
        "start_sec": plan["start_sec"],
        "end_sec": plan["end_sec"],
        "duration": plan["duration"],
        "hook": plan["hook"],
        "title": plan["title"],
        "virality_score": plan["virality_score"],
        "reason": plan["reason"],
        "caption": plan["caption"],
        "layout": layout,
        "published": False,
        "published_at": None,
        "permalink": None,
        "created_at": batch_ts,
    }


def _cleanup_stem(safe_stem: Optional[str], extra_path: Optional[str] = None) -> None:
    if extra_path and os.path.exists(extra_path):
        try:
            os.remove(extra_path)
        except Exception:
            pass
    if safe_stem and os.path.isdir(SUPOCLIP_WORKSPACE_DIR):
        for fname in os.listdir(SUPOCLIP_WORKSPACE_DIR):
            if fname.startswith(safe_stem):
                try:
                    os.remove(os.path.join(SUPOCLIP_WORKSPACE_DIR, fname))
                except Exception:
                    pass


def generate_clips_from_url(
    url: str,
    count: int = 3,
    clip_duration: int = 30,
    layout: str = "blur_gaming",
    topic_focus: str = "",
    add_hook_overlay: bool = True,
    add_captions: bool = True,
    replace_existing: bool = True,
    live_watch_seconds: int = 360,
    progress_cb: Optional[Callable[[str, int, int, Optional[Dict]], None]] = None,
    viral_only: bool = False,
    min_viral_score: int = DEFAULT_MIN_VIRAL_SCORE,
    source_title_override: str = "",
    target_account_id: str = "",
    target_username: str = "",
    start_offset_sec: Optional[float] = None,
    min_clip_duration: Optional[int] = None,
    max_clip_duration: Optional[int] = None,
    campaign_context: Optional[Dict] = None,
) -> Dict:
    """
    Zero-download-first SupoClip pipeline:
      - LIVE streams (Twitch / YouTube): connects FFmpeg straight to live HLS for up to a 360s rolling window,
        analyzes second-by-second with a multi-modal viral detector, and renders verified viral vertical 9:16 Reels.
      - VODs (YouTube / Twitch): resolves seekable HLS streams + chapters/heatmap/subs/remote audio probes,
        slices ONLY each chosen clip window (~1.5-3s each), and falls back to bounded download only if needed.
      - Direct MP4 assets: downloads safely (SSRF-checked, 250 MB cap) and renders campaign-compliant 9:16 Reels.
    """
    target_count = max(1, min(10, int(count)))
    if min_clip_duration and max_clip_duration:
        clip_duration = max(int(min_clip_duration), min(int(max_clip_duration), int(clip_duration)))
    eff_start_offset = float(start_offset_sec) if start_offset_sec is not None else _parse_url_start_offset(url)
    batch_ts = int(time.time())
    safe_stem = f"supo_stream_{batch_ts}"
    rendered_clips: List[Dict] = []
    viral_telemetry: Optional[Dict] = None
    no_viral_found = False

    def _emit(stage: str, done_n: int, payload: Optional[Dict] = None) -> None:
        if progress_cb:
            try:
                progress_cb(stage, done_n, target_count, payload)
            except Exception:
                pass

    platform_hint = detect_source_platform(url)
    if platform_hint == "direct":
        direct_local = os.path.join(SUPOCLIP_WORKSPACE_DIR, f"{safe_stem}_direct.mp4")
        _download_direct_mp4(url, direct_local)
        d_probe = probe_video_info(direct_local)
        raw_info = {}
        meta = {
            "platform": "direct",
            "id": safe_stem,
            "title": (source_title_override or "").strip() or os.path.basename(urlparse(url).path) or "Direct Clip Asset",
            "uploader": (campaign_context or {}).get("campaign_title") or "Campaign Asset",
            "duration": float(d_probe.get("duration") or 0.0),
            "is_live": False,
            "webpage_url": url,
            "thumbnail": "",
            "tags": [],
            "chapters": [],
            "heatmap": [],
            "language": "en",
        }
        stream_info = {}
        local_source_path: Optional[str] = direct_local
    else:
        raw_info = _extract_ytdlp_info(url)
        meta = _parse_meta_from_info(url, raw_info)
        if (source_title_override or "").strip():
            meta["title"] = source_title_override.strip()
        stream_info = _pick_direct_stream_urls(raw_info, max_height=720)
        local_source_path = None

    subject, _ = _infer_subject_and_keywords(
        meta["title"],
        topic_focus,
        tags=meta.get("tags"),
        uploader=meta.get("uploader", ""),
    )

    used_direct_vod = False
    transcript_segs: List[Dict] = []
    _ = eff_start_offset
    probe: Dict = {"duration": float(meta.get("duration") or 0.0), "has_audio": True}

    try:
        # Path 1: LIVE STREAM -> direct HLS rolling watch capture (up to 360s rolling window)
        if meta["is_live"] and stream_info.get("video_url"):
            watch_sec = min(360, max(45, int(live_watch_seconds or 360)))
            live_buf = os.path.join(SUPOCLIP_WORKSPACE_DIR, f"{safe_stem}_live.ts")
            _emit("capturing", 0, {"is_live": True, "watch_sec": watch_sec, "title": meta["title"]})
            print(f"[SupoClip] Watching LIVE {meta['platform']} stream directly for {watch_sec}s: {meta['title']}")
            captured = slice_stream_window(
                stream_info["video_url"],
                stream_info.get("audio_url"),
                stream_info.get("headers"),
                0.0,
                float(watch_sec),
                live_buf,
                is_live=True,
            )
            if captured:
                local_source_path = captured
                probe = probe_video_info(captured)
                meta["duration"] = probe["duration"] or float(watch_sec)

        # Path 2: VOD -> zero-download HLS window slicing across the full timeline
        elif (not meta["is_live"]) and stream_info.get("video_url") and float(meta.get("duration") or 0.0) > 15.0:
            _emit("capturing", 0, {"is_live": False, "title": meta["title"]})
            duration_sec = float(meta["duration"])
            eff_len = min(float(max(10, min(90, int(clip_duration)))), duration_sec)
            _, transcript_segs = _fetch_srt_subtitles(url, safe_stem, lang_code=meta.get("language") or "")
            had_initial_transcript = bool(transcript_segs)

            zones: List[Dict] = []
            for ch in (meta.get("chapters") or []):
                cs = float(ch.get("start_time") or 0.0)
                ce = float(ch.get("end_time") or (cs + eff_len))
                if ce - cs >= 8.0 and not re.match(r"^(intro|outro|credits|sponsor)\b", str(ch.get("title") or "").lower()):
                    zones.append({"peak_t": round(0.5 * (cs + ce), 2), "zone_start": cs, "zone_end": ce, "score": 1.6, "reason": f"Chapter: {ch.get('title','')}", "chapter": ch})
            for hm in (meta.get("heatmap") or []):
                zones.append({"peak_t": float(hm["time"]), "zone_start": max(0.0, float(hm["time"]) - eff_len), "zone_end": min(duration_sec, float(hm["time"]) + eff_len), "score": 1.4 + float(hm.get("score") or 0.5), "reason": "Most-replayed peak", "chapter": None})

            if len(zones) < target_count:
                audio_src = stream_info.get("audio_url") or stream_info["video_url"]
                remote_peaks = probe_remote_audio_peaks(audio_src, stream_info.get("headers"), duration_sec, checkpoints=max(5, target_count + 2))
                zones.extend(remote_peaks)

            # Dedupe zones so picks span early/middle/late video
            zones.sort(key=lambda z: z["score"], reverse=True)
            picked_zones: List[Dict] = []
            min_gap = max(eff_len * 1.1, duration_sec / float(target_count + 2)) if duration_sec > eff_len * 2.5 else 4.0
            for z in zones:
                if all(abs(z["peak_t"] - prev["peak_t"]) >= min_gap for prev in picked_zones):
                    z["snippet"] = _find_transcript_at(transcript_segs, z["peak_t"] - 12, z["peak_t"] + 15)
                    picked_zones.append(z)
                if len(picked_zones) >= target_count + 2:
                    break
            picked_zones.sort(key=lambda z: z["peak_t"])

            audio_peaks = [{"time": float(z["peak_t"]), "score": float(z["score"]), "energy": float(z["score"])} for z in picked_zones]
            plans = plan_supoclip_highlights(
                duration_sec=duration_sec,
                count=target_count,
                clip_duration=clip_duration,
                topic_focus=topic_focus,
                title=meta["title"],
                platform=meta["platform"],
                transcript_segments=transcript_segs,
                audio_peaks=audio_peaks,
                chapters=meta.get("chapters"),
                heatmap=meta.get("heatmap"),
                tags=meta.get("tags"),
                uploader=meta.get("uploader", ""),
                language=meta.get("language") or "",
                candidate_zones=picked_zones,
                target_username=target_username,
            )

            _emit("planning", 0, {"is_live": False, "title": meta["title"]})
            print(f"[SupoClip] Direct HLS slicing {len(plans)} window(s) (zero full-video download)...")
            for plan in plans:
                pad_s = max(0.0, round(float(plan["start_sec"]) - 5.0, 2))
                pad_end = min(duration_sec, round(float(plan["end_sec"]) + 7.0, 2))
                pad_dur = max(6.0, round(pad_end - pad_s, 2))
                slice_path = os.path.join(SUPOCLIP_WORKSPACE_DIR, f"{safe_stem}_w{plan['index']}.mp4")
                sliced = slice_stream_window(
                    stream_info["video_url"],
                    stream_info.get("audio_url"),
                    stream_info.get("headers"),
                    pad_s,
                    pad_dur,
                    slice_path,
                    is_live=False,
                )
                if not sliced:
                    continue
                try:
                    w_probe = probe_video_info(sliced)
                    slice_dur = float(w_probe["duration"] or pad_dur)
                    a_curve, a_valleys = analyze_audio_curve(sliced, bucket_sec=1.0) if w_probe["has_audio"] else (np.zeros(0, dtype=np.float32), [])
                    _v_curve, v_cuts = analyze_visual_curve_and_cuts(sliced)
                    w_segs, w_words = ([], [])
                    if w_probe["has_audio"]:
                        w_segs, w_words = transcribe_window_with_words(sliced, 0.0, slice_dur, language_hint=meta.get("language") or "")
                    peak_local = max(2.0, min(slice_dur - 2.0, float(plan.get("peak_sec", plan["start_sec"] + eff_len * 0.45)) - pad_s))
                    if len(a_curve) > 3:
                        peak_local = float(np.argmax(a_curve))
                    s_loc, e_loc = _refine_window_natural_scene(
                        peak_t=peak_local,
                        raw_start=max(0.0, float(plan["start_sec"]) - pad_s),
                        raw_end=min(slice_dur, float(plan["end_sec"]) - pad_s),
                        target_len=min(eff_len, slice_dur),
                        duration_sec=slice_dur,
                        chapters=[],
                        transcript_segments=w_segs,
                        audio_valleys=a_valleys,
                        scene_cuts=v_cuts,
                    )
                    plan["start_sec"] = round(pad_s + s_loc, 2)
                    plan["end_sec"] = round(pad_s + e_loc, 2)
                    plan["duration"] = round(max(1.0, e_loc - s_loc), 2)
                    if not meta.get("chapters") and w_segs:
                        snip_loc = _find_transcript_at(w_segs, s_loc, e_loc)
                        if snip_loc and (not plan.get("hook") or not had_initial_transcript):
                            plan["hook"] = _build_contextual_hook(subject, meta["title"], "", snip_loc, plan["index"] - 1)

                    clip_words = [w for w in w_words if float(w["end"]) > s_loc and float(w["start"]) < e_loc] if add_captions else None
                    clip_id = f"clip_{batch_ts}_{plan['index']}"
                    filename = f"supoclip_{batch_ts}_{plan['index']}.mp4"
                    out_path = os.path.join(SUPOCLIP_CLIPS_DIR, filename)
                    render_supoclip_vertical(
                        source_video=sliced,
                        output_path=out_path,
                        start_sec=s_loc,
                        duration_sec=plan["duration"],
                        layout=layout,
                        hook_text=plan["hook"] if add_hook_overlay else "",
                        has_audio=w_probe["has_audio"],
                        words=clip_words,
                        peak_rel_sec=(peak_local - s_loc),
                    )
                    entry = _build_clip_entry(
                        plan, filename, clip_id, meta, subject, layout, batch_ts, target_account_id=target_account_id
                    )
                    entry["word_count"] = len(clip_words or [])
                    rendered_clips.append(entry)
                    _emit("clip_done", len(rendered_clips), entry)
                    used_direct_vod = True
                finally:
                    if os.path.exists(sliced):
                        try:
                            os.remove(sliced)
                        except Exception:
                            pass

        # Path 3: Local sec-by-sec viral scan & render on captured Live Buffer OR Fallback full download
        if not used_direct_vod:
            if not local_source_path:
                dl = download_source_and_subtitles(url, max_live_seconds=max(60, int(live_watch_seconds or 360)))
                local_source_path = dl["video_path"]
                safe_stem = dl["safe_stem"]
                meta = dl["meta"]
                if (source_title_override or "").strip():
                    meta["title"] = source_title_override.strip()
                probe = dl["probe"]
                transcript_segs = list(dl["transcript"] or [])

            duration_sec = float(meta.get("duration") or probe.get("duration") or 60.0)
            eff_len = min(float(max(10, min(90, int(clip_duration)))), duration_sec)
            if meta.get("is_live") and target_count > 1 and duration_sec < target_count * eff_len * 1.15:
                eff_len = max(12.0, round((duration_sec / float(target_count)) * 0.92, 1))

            lang_hint = meta.get("language") or ""
            det = (
                detect_viral_moments_sec_by_sec(
                    local_source_path,
                    duration_sec=duration_sec,
                    min_viral_score=int(min_viral_score),
                    max_moments=target_count,
                    language_hint=lang_hint,
                    progress_cb=progress_cb,
                )
                if probe["has_audio"]
                else {
                    "moments": [],
                    "segments": [],
                    "words": [],
                    "audio_curve": np.zeros(0, dtype=np.float32),
                    "visual_curve": np.zeros(0, dtype=np.float32),
                    "scene_cuts": [],
                    "telemetry": {"sec_scanned": int(duration_sec), "peak_z": 0.0, "candidates_found": 0, "max_viral_score": 0, "viral_gate_score": int(min_viral_score)},
                }
            )
            viral_telemetry = det["telemetry"]
            viral_moments = det["moments"]
            _emit("planning", 0, {"is_live": bool(meta.get("is_live")), "duration_sec": duration_sec, "viral_telemetry": viral_telemetry})

            if viral_only and not viral_moments:
                no_viral_found = True
            else:
                audio_curve, audio_valleys = analyze_audio_curve(local_source_path, bucket_sec=1.0) if probe["has_audio"] else (np.zeros(0, dtype=np.float32), [])
                visual_curve = det["visual_curve"]
                scene_cuts = det["scene_cuts"]

                viral_zones = [
                    {
                        "peak_t": float(m["peak_t"]),
                        "score": float(m["viral_score"]),
                        "reason": m["reason"],
                        "snippet": m.get("snippet", ""),
                        "viral_metrics": m,
                    }
                    for m in viral_moments
                ]

                if viral_only:
                    zones = viral_zones
                    plan_target = min(target_count, len(viral_zones))
                else:
                    zones = list(viral_zones)
                    if len(zones) < target_count:
                        strat = _select_stratified_zone_peaks(
                            duration_sec=duration_sec,
                            target_count=target_count,
                            eff_len=eff_len,
                            audio_curve=audio_curve,
                            visual_curve=visual_curve,
                            heatmap=meta.get("heatmap") or [],
                            chapters=meta.get("chapters") or [],
                        )
                        for sz in strat:
                            if all(abs(float(sz["peak_t"]) - float(existing["peak_t"])) >= 14.0 for existing in zones):
                                zones.append(sz)
                    plan_target = target_count

                merged_segments = list(det.get("segments") or transcript_segs)
                all_words: List[Dict] = list(det.get("words") or [])
                if probe["has_audio"] and not merged_segments:
                    if duration_sec <= 240.0:
                        segs, wrds = transcribe_window_with_words(local_source_path, 0.0, duration_sec, language_hint=lang_hint)
                        if segs:
                            merged_segments = segs
                        if wrds:
                            all_words = wrds
                        for z in zones:
                            if not z.get("snippet"):
                                z["snippet"] = _find_transcript_at(merged_segments, z["peak_t"] - 14, z["peak_t"] + 16)
                    else:
                        for z in zones[:min(len(zones), plan_target + 2)]:
                            w_s = max(0.0, float(z["peak_t"]) - max(18.0, eff_len * 0.75))
                            w_e = min(duration_sec, float(z["peak_t"]) + max(24.0, eff_len * 1.15))
                            segs, wrds = transcribe_window_with_words(local_source_path, w_s, w_e, language_hint=lang_hint)
                            if segs:
                                z["snippet"] = " ".join(s["text"] for s in segs[:4])
                                merged_segments = [s for s in merged_segments if s["end"] < w_s or s["start"] > w_e] + segs
                            if wrds:
                                all_words.extend(wrds)
                merged_segments.sort(key=lambda s: float(s["start"]))
                all_words.sort(key=lambda w: float(w["start"]))

                audio_peaks = [{"time": float(z["peak_t"]), "score": float(z["score"]), "energy": float(z["score"])} for z in zones]
                plans = plan_supoclip_highlights(
                    duration_sec=duration_sec,
                    count=plan_target,
                    clip_duration=clip_duration,
                    topic_focus=topic_focus,
                    title=meta["title"],
                    platform=meta["platform"],
                    transcript_segments=merged_segments,
                    audio_peaks=audio_peaks,
                    visual_peaks=[],
                    chapters=meta.get("chapters"),
                    heatmap=meta.get("heatmap"),
                    tags=meta.get("tags"),
                    uploader=meta.get("uploader", ""),
                    audio_valleys=audio_valleys,
                    scene_cuts=scene_cuts,
                    language=meta.get("language") or "",
                    candidate_zones=zones,
                    target_username=target_username,
                )
                if viral_only:
                    plans = plans[:plan_target]

                for plan in plans:
                    # Match closest verified viral moment so virality_score reflects sec-by-sec detector metrics
                    matched_vm = None
                    if viral_moments:
                        plan_mid = 0.5 * (float(plan["start_sec"]) + float(plan["end_sec"]))
                        best_vm = min(viral_moments, key=lambda m: abs(float(m["peak_t"]) - plan_mid))
                        if abs(float(best_vm["peak_t"]) - plan_mid) <= max(22.0, eff_len):
                            matched_vm = best_vm
                            plan["virality_score"] = max(int(plan.get("virality_score") or 80), int(best_vm["viral_score"]))

                    clip_id = f"clip_{batch_ts}_{plan['index']}"
                    filename = f"supoclip_{batch_ts}_{plan['index']}.mp4"
                    out_path = os.path.join(SUPOCLIP_CLIPS_DIR, filename)

                    clip_words: List[Dict] = []
                    if add_captions and probe["has_audio"]:
                        clip_words = [
                            w for w in all_words
                            if float(w["end"]) > plan["start_sec"] and float(w["start"]) < plan["end_sec"]
                        ]
                        if not clip_words:
                            _, clip_words = transcribe_window_with_words(
                                local_source_path,
                                plan["start_sec"],
                                plan["end_sec"],
                                language_hint=lang_hint,
                            )

                    render_supoclip_vertical(
                        source_video=local_source_path,
                        output_path=out_path,
                        start_sec=plan["start_sec"],
                        duration_sec=plan["duration"],
                        layout=layout,
                        hook_text=plan["hook"] if add_hook_overlay else "",
                        has_audio=probe["has_audio"],
                        words=clip_words if add_captions else None,
                        peak_rel_sec=(float(plan.get("peak_sec", plan["start_sec"])) - plan["start_sec"]),
                    )
                    entry = _build_clip_entry(
                        plan, filename, clip_id, meta, subject, layout, batch_ts, target_account_id=target_account_id
                    )
                    entry["word_count"] = len(clip_words or [])
                    if matched_vm:
                        entry["viral_metrics"] = {
                            "viral_score": matched_vm["viral_score"],
                            "peak_z": matched_vm["peak_z"],
                            "vocal_hype_z": matched_vm["vocal_hype_z"],
                            "visual_z": matched_vm["visual_z"],
                            "db_jump": matched_vm["db_jump"],
                        }
                    rendered_clips.append(entry)
                    _emit("clip_done", len(rendered_clips), entry)
    finally:
        _cleanup_stem(safe_stem, local_source_path)

    if no_viral_found:
        return {
            "status": "no_viral_moments",
            "source": meta,
            "subject": subject,
            "count": 0,
            "clips": [],
            "viral_telemetry": viral_telemetry,
            "streaming_mode": ("live_watch" if meta.get("is_live") else "bounded_fallback"),
        }

    if not rendered_clips:
        raise RuntimeError("Could not render any clips from the source stream/video.")

    old_history = _load_history()
    if replace_existing:
        kept_published = [c for c in old_history if c.get("published")]
        for old_c in old_history:
            if not old_c.get("published") and old_c.get("filename"):
                old_fp = os.path.join(SUPOCLIP_CLIPS_DIR, os.path.basename(old_c["filename"]))
                if os.path.exists(old_fp):
                    try:
                        os.remove(old_fp)
                    except Exception:
                        pass
        updated = rendered_clips + kept_published
    else:
        updated = rendered_clips + old_history

    _atomic_write_json(SUPOCLIP_HISTORY_FILE, updated[:60])

    return {
        "status": "completed",
        "source": meta,
        "subject": subject,
        "count": len(rendered_clips),
        "clips": rendered_clips,
        "viral_telemetry": viral_telemetry,
        "streaming_mode": ("live_watch" if meta.get("is_live") else ("direct_hls_slice" if used_direct_vod else "bounded_fallback")),
    }


def delete_clip(clip_id: str) -> bool:
    history = _load_history()
    remaining = []
    removed = False
    for c in history:
        if c.get("clip_id") == clip_id:
            removed = True
            if c.get("filename"):
                fp = os.path.join(SUPOCLIP_CLIPS_DIR, os.path.basename(c["filename"]))
                for sidecar in (fp, f"{fp}.jpg"):
                    if os.path.exists(sidecar):
                        try:
                            os.remove(sidecar)
                        except Exception:
                            pass
        else:
            remaining.append(c)
    if removed:
        _atomic_write_json(SUPOCLIP_HISTORY_FILE, remaining)
    return removed


def clear_all_clips() -> int:
    history = _load_history()
    count = len(history)
    if os.path.isdir(SUPOCLIP_CLIPS_DIR):
        for fname in os.listdir(SUPOCLIP_CLIPS_DIR):
            if fname.lower().endswith((".mp4", ".mp4.jpg", ".jpg")):
                try:
                    os.remove(os.path.join(SUPOCLIP_CLIPS_DIR, fname))
                except Exception:
                    pass
    _atomic_write_json(SUPOCLIP_HISTORY_FILE, [])
    return count


def get_recent_clips(limit: int = 40, account_id: Optional[str] = None) -> List[Dict]:
    history = _load_history()
    valid = [
        c for c in history
        if c.get("filename") and os.path.exists(os.path.join(SUPOCLIP_CLIPS_DIR, c["filename"]))
    ]
    if len(valid) != len(history):
        _atomic_write_json(SUPOCLIP_HISTORY_FILE, valid)
    if account_id:
        filtered = [c for c in valid if not c.get("target_account_id") or c.get("target_account_id") == account_id]
        return filtered[:limit]
    return valid[:limit]


def get_clip_by_id(clip_id: str) -> Optional[Dict]:
    if not clip_id:
        return None
    for c in _load_history():
        if c.get("clip_id") == clip_id:
            return c
    return None


def mark_clip_published(clip_id: Optional[str] = None, filename: Optional[str] = None, permalink: Optional[str] = None) -> Optional[Dict]:
    history = _load_history()
    updated_item = None
    now_ts = int(time.time())
    for c in history:
        if (clip_id and c.get("clip_id") == clip_id) or (filename and c.get("filename") == filename):
            c["published"] = True
            c["published_at"] = now_ts
            if permalink:
                c["permalink"] = permalink
            updated_item = c
            break
    if updated_item:
        _atomic_write_json(SUPOCLIP_HISTORY_FILE, history)
    return updated_item
