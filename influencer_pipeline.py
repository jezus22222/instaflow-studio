"""
Multi-account UGC media creation pipeline:
  - Per-account reference face storage under DATA_DIR/references/<account_id>/
  - Google Gemini image generation (text-to-UGC, reference-consistent UGC, or style/scene transfer)
  - Optional local InsightFace swap & Playwright Pinterest sourcing (available in `full` profile)
  - FFmpeg 9:16 Reel compilation (Photo Reel, Motion Ken Burns Reel, Video + Audio mixing)
  - Royalty-free Mixkit audio rotation from audio_library/
"""

from __future__ import annotations

import asyncio
import glob
import importlib.util
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import config

BASE_DIR = config.BASE_DIR
AUDIO_DIR = config.AUDIO_DIR


def _ref_root() -> str:
    path = os.path.join(config.get_data_dir(), "references")
    os.makedirs(path, exist_ok=True)
    return path


def _models_dir() -> str:
    path = os.path.join(config.get_data_dir(), "models")
    os.makedirs(path, exist_ok=True)
    return path


def _used_pins_file() -> str:
    return os.path.join(config.get_data_dir(), "used_pins.json")


def _account_ref_dir(account_id: Optional[str] = None) -> str:
    root = _ref_root()
    if account_id:
        slug = config.sanitize_slug(account_id, fallback="default")
        sub = os.path.join(root, slug)
        os.makedirs(sub, exist_ok=True)
        return sub
    return root


def get_capabilities() -> Dict[str, bool]:
    """Reports which optional runtime binaries and Python packages are available."""
    has_ffmpeg = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
    has_playwright = importlib.util.find_spec("playwright") is not None
    has_insightface = (
        importlib.util.find_spec("insightface") is not None
        and importlib.util.find_spec("cv2") is not None
    )
    has_whisper = importlib.util.find_spec("faster_whisper") is not None
    has_genai = importlib.util.find_spec("google.genai") is not None
    has_swapper_model = os.path.isfile(os.path.join(_models_dir(), "inswapper_128.onnx"))
    return {
        "ffmpeg": has_ffmpeg,
        "gemini": bool(get_gemini_api_key()) and has_genai,
        "gemini_sdk": has_genai,
        "playwright": has_playwright,
        "insightface": has_insightface,
        "inswapper_model": has_swapper_model,
        "whisper": has_whisper,
    }


def get_gemini_api_key() -> str:
    k = os.environ.get("GEMINI_API_KEY", "").strip()
    if k:
        return k
    config.load_dotenv()
    return os.environ.get("GEMINI_API_KEY", "").strip()


# ==================== Used / Posted Pins Tracking ====================

def _extract_pin_id(url: str) -> str:
    if not url:
        return ""
    base = os.path.basename(url.split("?")[0])
    return os.path.splitext(base)[0].strip()


def get_used_pins() -> set[str]:
    pins_file = _used_pins_file()
    data = config.load_json_safe(pins_file, default=[])
    used: set[str] = set()
    if not isinstance(data, list):
        return used
    for item in data:
        if isinstance(item, str):
            used.add(item.strip())
            used.add(_extract_pin_id(item))
        elif isinstance(item, dict):
            u = str(item.get("url") or "").strip()
            i = str(item.get("id") or "").strip()
            if u:
                used.add(u)
                used.add(_extract_pin_id(u))
            if i:
                used.add(i)
    return used


def is_pin_used(url: str) -> bool:
    if not url:
        return False
    used = get_used_pins()
    norm_url = url.split("?")[0].strip()
    pin_id = _extract_pin_id(url)
    return (norm_url in used) or (pin_id in used)


def mark_pin_as_posted(url: str, account_id: str = "") -> None:
    if not url:
        return
    norm_url = url.split("?")[0].strip()
    pin_id = _extract_pin_id(url)
    pins_file = _used_pins_file()
    existing = config.load_json_safe(pins_file, default=[])
    if not isinstance(existing, list):
        existing = []

    for item in existing:
        if isinstance(item, dict) and (item.get("url") == norm_url or item.get("id") == pin_id):
            return
        if isinstance(item, str) and (item == norm_url or _extract_pin_id(item) == pin_id):
            return

    existing.append(
        {
            "id": pin_id,
            "url": norm_url,
            "posted_at": int(time.time()),
            "account_id": account_id,
        }
    )
    config.atomic_save_json(pins_file, existing)


# ==================== Per-Account Reference Faces ====================

def list_reference_images(account_id: Optional[str] = None) -> List[str]:
    ref_dir = _account_ref_dir(account_id)
    files: List[str] = []
    for ext in ("*.jpg", "*.jpeg", "*.png", "*.webp"):
        files.extend(glob.glob(os.path.join(ref_dir, ext)))
    files.sort(key=lambda x: os.path.getmtime(x), reverse=True)
    return [os.path.basename(f) for f in files]


def get_reference_image(account_id: Optional[str] = None) -> Optional[str]:
    ref_dir = _account_ref_dir(account_id)
    names = list_reference_images(account_id)
    if names:
        return os.path.join(ref_dir, names[0])
    return None


# ==================== Optional InsightFace & Pinterest (Full Profile) ====================

_face_app = None
_swapper = None


def get_face_app():
    global _face_app
    if _face_app is None:
        from insightface.app import FaceAnalysis

        _face_app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
        _face_app.prepare(ctx_id=0, det_size=(640, 640))
    return _face_app


def get_swapper():
    global _swapper
    if _swapper is None:
        import insightface

        model_path = os.path.join(_models_dir(), "inswapper_128.onnx")
        if not os.path.isfile(model_path):
            raise FileNotFoundError(
                f"InsightFace model not found at {model_path}. Download inswapper_128.onnx into data/models/ or use Gemini Image AI."
            )
        _swapper = insightface.model_zoo.get_model(model_path, providers=["CPUExecutionProvider"])
    return _swapper


def select_best_reference_face(source_faces):
    def face_score(f):
        kps = f.kps
        eye_dist = abs(kps[0][0] - kps[1][0])
        area = (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])
        yaw = abs(float(f.pose[1]))
        pitch = abs(float(f.pose[0]))
        pose_score = max(0.0, 1.0 - yaw / 20.0) + max(0.0, 1.0 - pitch / 20.0)
        return (pose_score * 3.0) + (f.det_score * 2.5) + (min(area, 20000) / 20000.0) + (eye_dist * 0.001)

    return sorted(source_faces, key=face_score, reverse=True)[0]


def execute_face_swap(
    target_img_path: str,
    ref_img_path: Optional[str] = None,
    output_path: Optional[str] = None,
    account_id: Optional[str] = None,
) -> str:
    """Executes local InsightFace character swap onto target_img_path (requires `full` profile + inswapper_128.onnx)."""
    import cv2

    if ref_img_path is None:
        ref_img_path = get_reference_image(account_id)
    if not ref_img_path or not os.path.isfile(ref_img_path):
        raise ValueError("No character reference image uploaded for this account.")

    if output_path is None:
        output_path = os.path.join(config.get_data_dir(), "media", f"swapped_{int(time.time())}.jpg")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)

    app = get_face_app()
    swapper = get_swapper()

    source_bgr = cv2.imread(ref_img_path)
    if source_bgr is None:
        raise ValueError("Could not read reference image.")
    source_faces = app.get(source_bgr)
    if not source_faces:
        raise ValueError("No face detected in reference image. Upload a clearer front-facing portrait.")
    source_face = select_best_reference_face(source_faces)

    target_bgr = cv2.imread(target_img_path)
    if target_bgr is None:
        raise ValueError("Could not read target image.")
    target_faces = app.get(target_bgr)
    if not target_faces:
        raise ValueError("No face detected in target image.")
    target_face = sorted(
        target_faces,
        key=lambda x: (x.bbox[2] - x.bbox[0]) * (x.bbox[3] - x.bbox[1]),
        reverse=True,
    )[0]

    swapped_bgr = swapper.get(target_bgr, target_face, source_face, paste_back=True)
    try:
        x1, y1, x2, y2 = [int(v) for v in target_face.bbox]
        h, w = swapped_bgr.shape[:2]
        x1, y1 = max(0, x1 - 10), max(0, y1 - 10)
        x2, y2 = min(w, x2 + 10), min(h, y2 + 10)
        face_roi = swapped_bgr[y1:y2, x1:x2]
        if face_roi.size > 0:
            blurred = cv2.GaussianBlur(face_roi, (0, 0), 1.5)
            swapped_bgr[y1:y2, x1:x2] = cv2.addWeighted(face_roi, 1.25, blurred, -0.25, 0)
    except Exception:
        pass

    cv2.imwrite(output_path, swapped_bgr)
    return output_path


AI_DOM_SELECTORS = [
    '[data-test-id="ai-generated-label"]',
    '[data-test-id*="ai-generated" i]',
    '[data-test-id*="ai_generated" i]',
    '[data-test-id*="ai_label" i]',
    '[class*="ai-generated" i]',
    '[class*="ai_generated" i]',
    '[class*="ai-content" i]',
    '[class*="ai-badge" i]',
    '[class*="ai_badge" i]',
]

AI_KEYWORDS = [
    "ai-generated", "ai generated", "created with ai", "made with ai", "ai modified",
    "ai-enhanced", "ai enhanced", "ai content", "generated with ai", "ai created",
    "ai made", "midjourney", "stable diffusion", "stablediffusion", "dalle", "dall-e",
    "flux", "civitai", "artstation", "render", "3d render", "cgi", "digital art",
    "concept art", "synthetic", "virtual model", "virtual influencer", "ai girl",
    "ai woman", "ai model", "aiart", "aiphoto", "deepfake", "prompt", "lora",
    "blender", "anime", "illustration", "drawing", "artwork", "deviantart",
    "unreal engine", "seaart", "leonardo.ai", "novelai",
]

BLOCKED_DOMAINS = [
    "civitai.com", "artstation.com", "deviantart.com", "midjourney.com",
    "seaart.ai", "leonardo.ai", "promptbase.com", "novelai.net",
    "yodayo.com", "lexica.art", "huggingface.co",
]

_PINTEREST_QUERY_MODIFIERS = [
    "street style candid photography outfit",
    "natural light editorial portrait",
    "fashion week candid street look",
    "luxury travel resort aesthetic portrait",
    "minimalist city cafe aesthetic",
    "casual mirror selfie outfit inspo",
]
_search_rotation_idx = 0
RECENT_SEARCH_PINS: List[str] = []


def _pin_base_id(url: str) -> str:
    return (url or "").split("?")[0].split("/")[-1].split(".")[0]


def _remember_search_pins(items: List[Dict[str, Any]]) -> None:
    global RECENT_SEARCH_PINS
    existing = set(RECENT_SEARCH_PINS)
    for item in items:
        u = item.get("url", "")
        bid = _pin_base_id(u)
        for token in (u, bid):
            if token and token not in existing:
                RECENT_SEARCH_PINS.append(token)
                existing.add(token)
    if len(RECENT_SEARCH_PINS) > 400:
        RECENT_SEARCH_PINS = RECENT_SEARCH_PINS[-300:]


def format_real_query(topic: str, variant_idx: int = 0) -> str:
    clean = re.sub(
        r"\b(ai|fake|generated|avatar|bot|render|3d|illustration|drawing|anime|filter|slop)\b",
        "",
        topic or "",
        flags=re.IGNORECASE,
    ).strip()
    clean = re.sub(r"[^\w\s]", " ", clean).strip()
    clean = " ".join(clean.split())
    if not clean:
        clean = "street style fashion outfit"
    modifier = _PINTEREST_QUERY_MODIFIERS[variant_idx % len(_PINTEREST_QUERY_MODIFIERS)]
    return f"{clean} {modifier}"


def download_image(url: str, dest_path: str) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Referer": "https://www.pinterest.com/",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp, open(dest_path, "wb") as f:
        f.write(resp.read())
    return dest_path


def _scrape_pinterest_dom(page, used_pins: set[str], target_raw: int = 40) -> List[Dict[str, str]]:
    seen_urls: set[str] = set()
    collected: List[Dict[str, str]] = []

    js_extract = """({aiTokens, blockedDomains, aiSelectors, usedList}) => {
        const cards = Array.from(document.querySelectorAll('[data-test-id="pin"], [role="listitem"], [data-grid-item]'));
        const results = [];
        const usedSet = new Set(usedList);
        const isBlockedText = (txt) => {
            if (!txt) return false;
            const lower = txt.toLowerCase();
            if (/\\bai\\b/i.test(lower)) return true;
            return aiTokens.some(kw => lower.includes(kw));
        };
        const pickBestImgUrl = (img) => {
            const srcset = img.getAttribute('srcset') || '';
            let chosen = img.src || img.getAttribute('src') || '';
            if (srcset) {
                const parts = srcset.split(',').map(s => s.trim().split(' ')[0]).filter(Boolean);
                if (parts.length > 0) chosen = parts[parts.length - 1];
            }
            return chosen;
        };
        for (const card of cards) {
            const img = card.querySelector('img');
            if (!img) continue;
            const src = pickBestImgUrl(img);
            if (!src.includes('i.pinimg.com') || src.includes('avatar') || src.includes('user_') || src.includes('75x75')) continue;
            const cardText = card.innerText || '';
            const altText = img.alt || '';
            if (isBlockedText(cardText + ' ' + altText)) continue;
            const allAria = Array.from(card.querySelectorAll('[aria-label]')).map(el => el.getAttribute('aria-label') || '').join(' ');
            if (isBlockedText(allAria)) continue;
            const links = Array.from(card.querySelectorAll('a')).map(a => (a.href || '').toLowerCase());
            if (links.some(l => blockedDomains.some(d => l.includes(d)))) continue;
            try { if (card.querySelector(aiSelectors.join(', '))) continue; } catch(e) {}
            const highRes = src.replace(/\\/(60x60|75x75_RS|150x150|236x|474x|564x)\\//, '/736x/');
            const baseId = highRes.split('?')[0].split('/').pop().split('.')[0];
            if (usedSet.has(highRes) || usedSet.has(baseId)) continue;
            if (!results.some(r => r.url === highRes)) {
                results.push({ url: highRes, alt: img.alt && img.alt !== 'Pin' ? img.alt : 'Reference Candidate' });
            }
        }
        return results;
    }"""

    for _ in range(5):
        batch = page.evaluate(
            js_extract,
            {
                "aiTokens": AI_KEYWORDS,
                "blockedDomains": BLOCKED_DOMAINS,
                "aiSelectors": AI_DOM_SELECTORS,
                "usedList": list(used_pins),
            },
        )
        for item in batch:
            u = item.get("url", "")
            if u and u not in seen_urls:
                seen_urls.add(u)
                collected.append(item)
        if len(collected) >= target_raw:
            break
        try:
            page.evaluate("window.scrollBy(0, 1800)")
            page.wait_for_timeout(1200)
        except Exception:
            break
    return collected


def search_pinterest(query: str, limit: int = 12, verify_faces: bool = True) -> List[Dict[str, Any]]:
    """Headless Chromium Pinterest search (requires Playwright; optional InsightFace verification)."""
    global _search_rotation_idx
    from playwright.sync_api import sync_playwright

    if sys.platform == "win32":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        except Exception:
            pass

    target_limit = max(int(limit or 12), 10)
    rotation = _search_rotation_idx
    _search_rotation_idx = (_search_rotation_idx + 1) % len(_PINTEREST_QUERY_MODIFIERS)

    primary_q = format_real_query(query, variant_idx=rotation)
    secondary_q = format_real_query(query, variant_idx=rotation + 2)
    used_pins = get_used_pins()
    recent_set = set(RECENT_SEARCH_PINS)
    raw_by_url: Dict[str, Dict[str, Any]] = {}

    def _merge(items: List[Dict[str, Any]]) -> None:
        for it in items:
            u = it.get("url", "")
            if u and u not in raw_by_url and not is_pin_used(u):
                raw_by_url[u] = it

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--mute-audio", "--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = browser.new_context(
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        )
        page = context.new_page()
        for q_str in (primary_q, secondary_q):
            if len(raw_by_url) >= target_limit * 3:
                break
            url = f"https://www.pinterest.com/search/pins/?q={urllib.parse.quote(q_str)}"
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(2400)
                _merge(_scrape_pinterest_dom(page, used_pins, target_raw=max(target_limit * 4, 40)))
            except Exception as nav_err:
                print(f"[InfluencerPipeline] Pinterest query note: {nav_err}")
        browser.close()

    all_candidates = list(raw_by_url.values())
    fresh_candidates = [c for c in all_candidates if c["url"] not in recent_set and _pin_base_id(c["url"]) not in recent_set]
    older_candidates = [c for c in all_candidates if c not in fresh_candidates]
    ordered = fresh_candidates + older_candidates

    caps = get_capabilities()
    if not verify_faces or not caps["insightface"]:
        chosen = ordered[: max(target_limit, limit)]
        _remember_search_pins(chosen)
        return chosen

    import cv2

    app = get_face_app()
    verified: List[Dict[str, Any]] = []
    fallbacks: List[Dict[str, Any]] = []
    ts_prefix = int(time.time() * 1000)
    ws_dir = os.path.join(config.get_data_dir(), "supoclip_workspace")
    os.makedirs(ws_dir, exist_ok=True)

    def _dl(args):
        idx, item = args
        tmp = os.path.join(ws_dir, f"temp_verify_{ts_prefix}_{idx}.jpg")
        try:
            download_image(item["url"], tmp)
            return item, tmp
        except Exception:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass
            return item, None

    batch = list(enumerate(ordered[: max(target_limit * 3, 24)]))
    with ThreadPoolExecutor(max_workers=6) as pool:
        downloaded = list(pool.map(_dl, batch))

    for item, tmp in downloaded:
        if not tmp or not os.path.exists(tmp):
            continue
        try:
            img = cv2.imread(tmp)
            if img is None:
                continue
            h, w = img.shape[:2]
            if (w / float(max(1, h))) > 1.2 or h < 300 or w < 200:
                continue
            is_fresh = item in fresh_candidates
            entry = {"url": item["url"], "alt": item["alt"], "width": w, "height": h, "is_fresh": is_fresh}
            faces = app.get(img)
            if not faces:
                fallbacks.append(entry)
                continue
            primary = sorted(faces, key=lambda fc: (fc.bbox[2] - fc.bbox[0]) * (fc.bbox[3] - fc.bbox[1]), reverse=True)[0]
            yaw = abs(float(primary.pose[1]))
            pitch = abs(float(primary.pose[0]))
            if primary.det_score < 0.65 or yaw > 45.0 or pitch > 35.0:
                fallbacks.append(entry)
                continue
            verified.append(
                {
                    **entry,
                    "det_score": round(float(primary.det_score), 2),
                    "yaw": round(yaw, 1),
                }
            )
        except Exception:
            pass
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass

    verified.sort(key=lambda x: (1 if x.get("is_fresh") else 0, -x["yaw"], x["det_score"]), reverse=True)
    results = list(verified)
    seen = {r["url"] for r in results}
    for pool_list in (fallbacks, ordered):
        for c in pool_list:
            if len(results) >= target_limit:
                break
            if c.get("url") and c["url"] not in seen:
                results.append(c)
                seen.add(c["url"])
    final = results[: max(target_limit, limit)]
    _remember_search_pins(final)
    return final


# ==================== Gemini UGC Image Generation ====================

def generate_ugc_image(
    topic: str,
    persona_description: str = "",
    ref_img_path: Optional[str] = None,
    target_img_path: Optional[str] = None,
    custom_prompt: Optional[str] = None,
    model_tier: str = "flash",
    output_path: Optional[str] = None,
) -> str:
    """
    Generates photorealistic 9:16 UGC imagery using the Google Gemini Image API (`google-genai`).
    Works on any 1GB RAM VM (zero local GPU needed):
      - With ref_img_path + target_img_path: transfers character identity onto target pose/outfit/scene
      - With ref_img_path only: generates new UGC scene keeping the reference character identity
      - With topic only: generates fresh 9:16 UGC photography/artwork from prompt
    """
    api_key = get_gemini_api_key()
    if not api_key:
        raise ValueError("GEMINI_API_KEY is required for AI UGC image generation. Add it in Settings.")

    from google import genai
    from google.genai import types
    from PIL import Image

    if output_path is None:
        output_path = os.path.join(config.get_data_dir(), "media", f"ugc_{int(time.time())}.jpg")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)

    custom_env_model = os.environ.get("GEMINI_IMAGE_MODEL", "").strip()
    if model_tier in ("pro", "gemini_pro", "nano_banana_pro"):
        candidates = [custom_env_model] if custom_env_model else []
        candidates.extend(["gemini-3-pro-image-preview", "gemini-2.5-flash-image"])
    else:
        candidates = [custom_env_model] if custom_env_model else []
        candidates.extend(["gemini-2.5-flash-image", "gemini-2.0-flash-exp-image-generation"])
    candidates = [c for i, c in enumerate(candidates) if c and c not in candidates[:i]]

    persona_txt = persona_description.strip() or "authentic lifestyle content creator"
    scene_txt = (topic or "Candid natural light street style editorial portrait").strip()

    contents: List[Any] = []
    has_ref = bool(ref_img_path and os.path.isfile(ref_img_path))
    has_target = bool(target_img_path and os.path.isfile(target_img_path))

    if has_ref and has_target:
        ref_pil = Image.open(ref_img_path).convert("RGB")
        target_pil = Image.open(target_img_path).convert("RGB")
        prompt = (custom_prompt or "").strip() or (
            "Replace the person in the TARGET inspiration photo with the exact character identity from the "
            f"REFERENCE character sheet ({persona_txt}). Preserve the exact outfit, pose, camera perspective, "
            f"lighting, and vertical 9:16 environment from the TARGET photo. Scene context: {scene_txt}. "
            "Photorealistic candid photography, natural skin texture, crisp detail."
        )
        contents = [
            "REFERENCE CHARACTER SHEET:",
            ref_pil,
            "TARGET SCENE / POSE / OUTFIT PHOTO:",
            target_pil,
            prompt,
        ]
    elif has_ref:
        ref_pil = Image.open(ref_img_path).convert("RGB")
        prompt = (custom_prompt or "").strip() or (
            f"Create a candid vertical 9:16 Instagram lifestyle photograph featuring the exact same person "
            f"from the REFERENCE image ({persona_txt}) in this scene: {scene_txt}. "
            "Natural realistic lighting, authentic camera depth of field, high fashion editorial realism."
        )
        contents = ["REFERENCE CHARACTER:", ref_pil, prompt]
    else:
        prompt = (custom_prompt or "").strip() or (
            f"Create a candid vertical 9:16 Instagram lifestyle photograph: {scene_txt}. "
            f"Subject context: {persona_txt}. Natural lighting, authentic smartphone/editorial camera look, high detail."
        )
        contents = [prompt]

    client = genai.Client(api_key=api_key)
    last_err: Optional[Exception] = None

    for model_name in candidates:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]),
            )
            if response.candidates and response.candidates[0].content and response.candidates[0].content.parts:
                for part in response.candidates[0].content.parts:
                    if hasattr(part, "inline_data") and part.inline_data and part.inline_data.data:
                        raw_bytes = part.inline_data.data
                        tmp_raw = f"{output_path}.raw"
                        with open(tmp_raw, "wb") as f:
                            f.write(raw_bytes)
                        # Normalize cleanly to RGB JPEG without extra chunks
                        with Image.open(tmp_raw) as im:
                            im.convert("RGB").save(output_path, format="JPEG", quality=93)
                        if os.path.isfile(tmp_raw):
                            os.remove(tmp_raw)
                        return output_path
            raise RuntimeError(f"Model {model_name} returned no image payload.")
        except Exception as exc:
            last_err = exc
            continue

    err_msg = str(last_err)
    if "limit: 0" in err_msg or "RESOURCE_EXHAUSTED" in err_msg:
        raise ValueError(
            "Gemini image quota limit reached on your API key. Check billing/tier in Google AI Studio or upload local media instead."
        )
    raise RuntimeError(f"AI UGC image generation failed: {last_err}")


def modify_ugc_image(
    source_img_path: str,
    edit_prompt: str,
    ref_img_path: Optional[str] = None,
    model_tier: str = "flash",
    output_path: Optional[str] = None,
) -> str:
    """
    Edits an existing UGC preview image in-place using Gemini multimodal image editing
    while preserving subject identity and composition.
    """
    if not source_img_path or not os.path.isfile(source_img_path):
        raise FileNotFoundError("Source preview image does not exist.")
    clean_edit = (edit_prompt or "").strip()
    if not clean_edit:
        raise ValueError("Edit prompt is required.")
    api_key = get_gemini_api_key()
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not configured. Add it in Settings to edit images with AI.")

    from google import genai
    from google.genai import types

    if output_path is None:
        output_path = os.path.join(config.get_data_dir(), "media", f"edited_{int(time.time())}.jpg")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)

    client = genai.Client(api_key=api_key)
    models_to_try = (
        ["gemini-3-pro-image-preview", "gemini-2.5-flash-image"]
        if str(model_tier).lower() == "pro"
        else ["gemini-2.5-flash-image", "gemini-3-pro-image-preview"]
    )

    contents: List[Any] = [Image.open(source_img_path).convert("RGB")]
    ref_note = ""
    if ref_img_path and os.path.isfile(ref_img_path):
        contents.append(Image.open(ref_img_path).convert("RGB"))
        ref_note = " Keep the exact facial identity from the second reference photo."

    contents.append(
        f"Edit ONLY what is requested in the first image while keeping pose, framing, lighting realism, "
        f"and natural camera texture intact.{ref_note} Requested change: {clean_edit}. "
        "No watermarks, no text overlays, photorealistic photography."
    )

    last_err: Optional[Exception] = None
    for model_name in models_to_try:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]),
            )
            if response.candidates and response.candidates[0].content and response.candidates[0].content.parts:
                for part in response.candidates[0].content.parts:
                    if hasattr(part, "inline_data") and part.inline_data and part.inline_data.data:
                        tmp_raw = f"{output_path}.raw"
                        with open(tmp_raw, "wb") as f:
                            f.write(part.inline_data.data)
                        with Image.open(tmp_raw) as im:
                            im.convert("RGB").save(output_path, format="JPEG", quality=93)
                        if os.path.isfile(tmp_raw):
                            os.remove(tmp_raw)
                        return output_path
            raise RuntimeError(f"Model {model_name} returned no edited image.")
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"AI preview edit failed: {last_err}")


def fetch_pinterest_proxy_bytes(url: str, max_bytes: int = 10 * 1024 * 1024) -> Tuple[bytes, str]:
    """
    SSRF-guarded image proxy strictly allowlisted to HTTPS *.pinimg.com hosts
    for reliable Pinterest preview thumbnails inside the studio UI.
    """
    from urllib.parse import urlparse

    raw = (url or "").strip()
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "pinimg.com" or host.endswith(".pinimg.com")):
        raise ValueError("Proxy URL must be an HTTPS *.pinimg.com asset.")
    r = requests.get(
        raw,
        headers={"User-Agent": "Mozilla/5.0 Chrome/131.0", "Referer": "https://www.pinterest.com/"},
        timeout=12,
        stream=True,
    )
    r.raise_for_status()
    chunks: List[bytes] = []
    total = 0
    for chunk in r.iter_content(chunk_size=65536):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("Proxied image exceeds 10 MB limit.")
        chunks.append(chunk)
    ctype = (r.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
    if not ctype.startswith("image/"):
        ctype = "image/jpeg"
    return b"".join(chunks), ctype


# ==================== Audio Library & FFmpeg 9:16 Compilation ====================

_RECENT_AUDIO_HISTORY: List[str] = []


def _audio_history_file() -> str:
    return os.path.join(config.get_data_dir(), "used_audio_history.json")


def _load_audio_history() -> List[str]:
    data = config.load_json_safe(_audio_history_file(), default=[])
    if isinstance(data, list):
        return [str(x) for x in data if isinstance(x, str)]
    return list(_RECENT_AUDIO_HISTORY)


def _record_audio_used(filename: str) -> None:
    base = os.path.basename(filename)
    _RECENT_AUDIO_HISTORY.append(base)
    if len(_RECENT_AUDIO_HISTORY) > 24:
        del _RECENT_AUDIO_HISTORY[:-12]
    hist = _load_audio_history()
    hist.append(base)
    try:
        config.atomic_save_json(_audio_history_file(), hist[-30:])
    except Exception:
        pass


def list_audio_library() -> List[Dict[str, Any]]:
    audios = sorted(glob.glob(os.path.join(AUDIO_DIR, "*.mp3")))
    meta_by_file: Dict[str, Dict[str, Any]] = {}
    cat_path = os.path.join(AUDIO_DIR, "catalog.json")
    if os.path.isfile(cat_path):
        entries = config.load_json_safe(cat_path, default=[])
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and entry.get("file"):
                    meta_by_file[entry["file"]] = entry
    out: List[Dict[str, Any]] = []
    for fp in audios:
        fname = os.path.basename(fp)
        info = dict(meta_by_file.get(fname) or {})
        info.setdefault("file", fname)
        info.setdefault("title", os.path.splitext(fname)[0])
        info["path"] = fp
        out.append(info)
    return out


def resolve_audio_path(audio_file: Optional[str] = None) -> Optional[str]:
    if audio_file:
        clean = os.path.basename(audio_file.strip())
        resolved = config.safe_resolve_under(AUDIO_DIR, clean)
        if resolved and os.path.isfile(resolved):
            return resolved
    return get_random_audio()


def get_random_audio() -> Optional[str]:
    audios = sorted(glob.glob(os.path.join(AUDIO_DIR, "*.mp3")))
    if not audios:
        return None
    if len(audios) == 1:
        _record_audio_used(audios[0])
        return audios[0]
    avoid_n = min(3, len(audios) - 1)
    persisted = _load_audio_history()
    combined = persisted[-avoid_n:] + _RECENT_AUDIO_HISTORY[-avoid_n:]
    recent = set(combined[-avoid_n:]) if avoid_n > 0 else set()
    pool = [a for a in audios if os.path.basename(a) not in recent] or audios
    chosen = random.choice(pool)
    _record_audio_used(chosen)
    return chosen


def compile_photo_reel(
    image_path: str,
    audio_path: Optional[str] = None,
    duration: int = 6,
    output_path: Optional[str] = None,
) -> str:
    """Compiles a static image into a 9:16 720x1280 MP4 Reel with rotated background music."""
    if audio_path is None or not os.path.isfile(audio_path):
        audio_path = get_random_audio()
    if output_path is None:
        output_path = os.path.join(config.get_data_dir(), "media", f"reel_{int(time.time())}.mp4")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    dur = max(2, min(30, int(duration)))

    preset = "ultrafast" if config.is_low_memory_host() else "veryfast"
    if audio_path and os.path.isfile(audio_path):
        fade_st = max(0.5, float(dur) - 0.6)
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", image_path,
            "-i", audio_path,
            "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,setsar=1",
            "-af", f"afade=t=out:st={fade_st:.2f}:d=0.6",
            "-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-t", str(dur), "-shortest", "-movflags", "+faststart",
            output_path,
        ]
    else:
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", image_path,
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,setsar=1",
            "-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-t", str(dur), "-shortest", "-movflags", "+faststart",
            output_path,
        ]
    subprocess.run(cmd, check=True, capture_output=True)
    return output_path


def compile_motion_reel(
    image_path: str,
    audio_path: Optional[str] = None,
    duration: int = 6,
    output_path: Optional[str] = None,
) -> str:
    """Compiles a static image into a 9:16 vertical Reel with smooth Ken Burns camera zoom & music."""
    if audio_path is None or not os.path.isfile(audio_path):
        audio_path = get_random_audio()
    if output_path is None:
        output_path = os.path.join(config.get_data_dir(), "media", f"reel_{int(time.time())}.mp4")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    dur = max(2, min(30, int(duration)))

    frames = dur * 25
    zoom_filter = (
        f"scale=1080:-2,zoompan=z='min(zoom+0.0012,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d={frames}:s=720x1280:fps=25,setsar=1"
    )
    preset = "ultrafast" if config.is_low_memory_host() else "veryfast"

    if audio_path and os.path.isfile(audio_path):
        fade_st = max(0.5, float(dur) - 0.6)
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", image_path,
            "-i", audio_path,
            "-vf", zoom_filter,
            "-af", f"afade=t=out:st={fade_st:.2f}:d=0.6",
            "-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-t", str(dur), "-shortest", "-movflags", "+faststart",
            output_path,
        ]
    else:
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", image_path,
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-vf", zoom_filter,
            "-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-t", str(dur), "-shortest", "-movflags", "+faststart",
            output_path,
        ]
    subprocess.run(cmd, check=True, capture_output=True)
    return output_path


def normalize_vertical_video(
    video_path: str,
    audio_path: Optional[str] = None,
    output_path: Optional[str] = None,
    replace_audio: bool = False,
) -> str:
    """Formats an uploaded video cleanly to Instagram-compliant 9:16 H.264/AAC MP4."""
    if output_path is None:
        output_path = os.path.join(config.get_data_dir(), "media", f"reel_{int(time.time())}.mp4")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    preset = "ultrafast" if config.is_low_memory_host() else "veryfast"
    vf = "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,setsar=1"

    if replace_audio and audio_path and os.path.isfile(audio_path):
        cmd = [
            "ffmpeg", "-y",
            "-i", video_path,
            "-i", audio_path,
            "-map", "0:v:0", "-map", "1:a:0",
            "-vf", vf,
            "-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p", "-profile:v", "main", "-level", "4.1",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-shortest", "-movflags", "+faststart",
            output_path,
        ]
    else:
        has_audio = False
        try:
            probe_out = subprocess.check_output(
                ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type", "-of", "csv=p=0", video_path],
                text=True,
                errors="ignore",
            )
            has_audio = "audio" in probe_out
        except Exception:
            pass
        if has_audio:
            cmd = [
                "ffmpeg", "-y", "-i", video_path, "-vf", vf,
                "-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p", "-profile:v", "main", "-level", "4.1",
                "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                "-movflags", "+faststart", output_path,
            ]
        else:
            cmd = [
                "ffmpeg", "-y", "-i", video_path,
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                "-vf", vf,
                "-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p", "-profile:v", "main", "-level", "4.1",
                "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                "-shortest", "-movflags", "+faststart", output_path,
            ]
    subprocess.run(cmd, check=True, capture_output=True)
    return output_path


def add_audio_to_video(video_path: str, audio_path: Optional[str] = None, output_path: Optional[str] = None) -> str:
    if audio_path is None or not os.path.isfile(audio_path):
        audio_path = get_random_audio()
    return normalize_vertical_video(video_path, audio_path=audio_path, output_path=output_path, replace_audio=bool(audio_path))
