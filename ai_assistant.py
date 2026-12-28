"""
AI Content Strategist, Vision-Grounded Caption Engine, Anti-Slop Caption Validator,
Forensic Vision QC Auditor, and Carousel Storyline Planner powered by Google Gemini.
Fully multi-account & niche-aware with zero hardcoded personal accounts.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

import config

SPAM_BANNED_HASHTAGS = {
    "fyp",
    "foryou",
    "foryoupage",
    "viral",
    "vira",
    "viralreels",
    "explore",
    "explorepage",
    "reels",
    "reelsinstagram",
    "trending",
    "trendingreels",
    "trendingaudio",
    "instadaily",
    "instagood",
    "booktok",
    "foodtok",
    "malltok",
    "tiktok",
}

FALLBACK_IDEAS: Dict[str, List[str]] = {
    "lifestyle": [
        "Golden hour candid portrait at a minimalist sunlit coffee bar with warm bokeh and soft natural shadows, 9:16 editorial photography.",
        "Walking across a European cobblestone street at sunset wearing an oversized tailored coat and sunglasses, cinematic street style.",
        "Cozy weekend morning aesthetic holding a ceramic matcha cup near a tall sunlit window, crisp film grain, shallow depth of field.",
        "Chic rooftop terrace at blue hour with glowing city skyline reflections in the background, relaxed natural expression, 4k photorealistic.",
    ],
    "gaming": [
        "High-energy esports desk setup lit by deep purple and emerald ambient LEDs during a clutch tournament moment, crisp cinematic framing.",
        "Late-night gaming highlight aesthetic with dramatic rim lighting and clean reaction framing, ultra-sharp 9:16 composition.",
        "Retro arcade neon corridor at night with wet pavement reflections and dynamic low-angle camera movement, stylized 3D look.",
    ],
    "general": [
        "Dynamic vertical storytelling scene with warm natural key lighting, clean foreground depth, and scroll-stopping visual contrast.",
        "Behind-the-scenes creator workspace shot with crisp shallow depth of field and moody studio color grading, 9:16 vertical.",
        "Minimalist outdoor lifestyle moment during golden hour with soft wind motion and authentic handheld camera energy.",
    ],
}

FALLBACK_CAPTIONS: Dict[str, List[str]] = {
    "lifestyle": [
        "Keeping things simple today with easy layers. Would you wear this out or keep it casual?\n\n#minimaliststyle #everydayoutfits #outfitinspo #neutralstyle",
        "Little reset before heading out. What is your go-to uniform this week?\n\n#capsulewardrobe #streetstylelook #weekendfits #citydiaries",
        "Soft lighting and favorite neutral pieces. Which detail do you like most?\n\n#minimaliststyle #neutralstyle #everydayoutfits #citydiaries",
    ],
    "gaming": [
        "Wait for the ending — didn't think that play was even possible. Rate it 1-10 below!\n\n#gaminghighlights #clutchplay #streamclips #gamerlife",
        "Chat went completely wild after this moment. Would you have hit that?\n\n#twitchclips #gamingmoments #esports #highlights",
    ],
    "general": [
        "Built this one for the feed — let me know what you want to see next!\n\n#creatorstudio #behindthescenes #visualstorytelling #dailyinspo",
        "Clean framing, good energy, zero fluff. Drop a comment if you're into this vibe.\n\n#contentcreator #creativeprocess #aestheticfeed #studio",
    ],
}

_INLINE_SEO_RE = re.compile(r"(?is)(?:\.\s*\.\s*\.\s*)?(?:seo|alt\s*text|prompt)\s*:\s*[^\n#]*")
_HASHTAG_RE = re.compile(r"(?<!\w)(#[A-Za-z0-9_]+)")


def _resolve_gemini_key() -> str:
    k = os.environ.get("GEMINI_API_KEY", "").strip()
    if k:
        return k
    config.load_dotenv()
    return os.environ.get("GEMINI_API_KEY", "").strip()


def _get_genai_client():
    from google import genai

    key = _resolve_gemini_key()
    return genai.Client(api_key=key) if key else genai.Client()


def _candidate_models() -> List[str]:
    override = os.environ.get("GEMINI_MODEL", "").strip()
    defaults = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-flash-latest"]
    if override and override not in defaults:
        return [override] + defaults
    return defaults


def _niche_bucket(niche: str) -> str:
    low = (niche or "").lower()
    if any(k in low for k in ("fashion", "lifestyle", "beauty", "travel", "model", "ugc", "fitness")):
        return "lifestyle"
    if any(k in low for k in ("gam", "stream", "twitch", "clip", "meme", "esport")):
        return "gaming"
    return "general"


def _parse_json_response(text: str) -> Optional[Dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        if m:
            try:
                parsed = json.loads(m.group(0))
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                return None
    return None


def _load_image_part_for_vision(media_path: Optional[str]) -> Tuple[Optional[bytes], Optional[str]]:
    """Reads image bytes/mime directly, or extracts one frame from a video via FFmpeg."""
    if not media_path or not os.path.isfile(media_path):
        return None, None
    ext = os.path.splitext(media_path)[1].lower()
    mime_map = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }
    if ext in mime_map:
        try:
            with open(media_path, "rb") as f:
                data = f.read()
            if data:
                return data, mime_map[ext]
        except Exception:
            return None, None
        return None, None

    if ext in (".mp4", ".mov", ".mkv", ".webm"):
        tmp_fd, tmp_jpg = tempfile.mkstemp(prefix="_vision_frame_", suffix=".jpg")
        os.close(tmp_fd)
        try:
            proc = subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", "00:00:01", "-i", media_path,
                    "-vframes", "1", "-q:v", "2", tmp_jpg,
                ],
                capture_output=True,
                timeout=20,
            )
            if proc.returncode == 0 and os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0:
                with open(tmp_jpg, "rb") as f:
                    return f.read(), "image/jpeg"
        except Exception:
            pass
        finally:
            if os.path.isfile(tmp_jpg):
                try:
                    os.remove(tmp_jpg)
                except OSError:
                    pass
    return None, None


def validate_and_clean_caption(
    caption: str,
    strict_niche_tags: bool = True,
    max_hashtags: int = 6,
) -> Dict[str, Any]:
    """
    Anti-slop caption validator: strips leaked AI meta labels (SEO:, Alt text:, Caption:,
    Hashtags:), removes spam/TikTok hashtags (#fyp, #explorepage, #viralreels, etc.),
    deduplicates hashtags, and caps count cleanly.
    """
    raw = str(caption or "").strip()
    if not raw:
        return {"caption": "", "warnings": [], "removed_tags": [], "hashtag_count": 0}

    warnings: List[str] = []
    removed_tags: List[str] = []
    working = raw

    cleaned_inline = _INLINE_SEO_RE.sub("", working)
    if cleaned_inline != working:
        warnings.append("Removed leaked SEO/meta label.")
        working = cleaned_inline

    cleaned_lines: List[str] = []
    for ln in working.splitlines():
        s = ln.strip()
        if re.match(r"(?i)^(?:\.\s*){0,4}(?:seo|alt\s*text|caption|hashtags?|prompt)\s*:", s):
            warnings.append("Removed leaked meta line.")
            continue
        cleaned_lines.append(ln)
    working = "\n".join(cleaned_lines).strip()

    raw_tags = _HASHTAG_RE.findall(working)
    if not strict_niche_tags:
        return {
            "caption": working,
            "warnings": warnings,
            "removed_tags": removed_tags,
            "hashtag_count": len(raw_tags),
        }

    body = _HASHTAG_RE.sub("", working)
    body = re.sub(r"[ \t]{2,}", " ", body)
    body = re.sub(r"(?m)^(?:\s*\.\s*){2,}$", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    body = re.sub(r"^\.\s*\.\s*\.\s*", "", body).strip()

    kept_tags: List[str] = []
    seen_lower = set()
    for tag in raw_tags:
        low = tag[1:].lower()
        if low in SPAM_BANNED_HASHTAGS or len(tag) < 4:
            removed_tags.append(tag)
            continue
        if low in seen_lower:
            removed_tags.append(tag)
            continue
        seen_lower.add(low)
        kept_tags.append(tag)

    cap_n = max(1, min(15, int(max_hashtags or 6)))
    if len(kept_tags) > cap_n:
        overflow = kept_tags[cap_n:]
        kept_tags = kept_tags[:cap_n]
        removed_tags.extend(overflow)
        warnings.append(f"Capped hashtags to {cap_n} niche tags.")

    if removed_tags:
        warnings.append("Removed spam/duplicate/short hashtags.")

    if body and kept_tags:
        final_caption = f"{body}\n\n{' '.join(kept_tags)}"
    elif body:
        final_caption = body
    elif kept_tags:
        final_caption = " ".join(kept_tags)
    else:
        final_caption = ""

    return {
        "caption": final_caption.strip(),
        "warnings": warnings,
        "removed_tags": removed_tags,
        "hashtag_count": len(kept_tags),
    }


def generate_idea(niche: str = "", persona_description: str = "") -> str:
    niche_clean = (niche or "Creator & Reels").strip()
    persona_clean = (persona_description or "").strip()
    key = _resolve_gemini_key()

    if key:
        try:
            client = _get_genai_client()
            persona_ctx = f" Subject/persona guidelines: {persona_clean}." if persona_clean else ""
            instruction = (
                f"You are an expert viral Instagram strategist for an account in the niche: '{niche_clean}'.{persona_ctx} "
                "Generate ONE concise, vivid visual scene prompt (1-2 sentences) suitable for a vertical 9:16 Instagram post or Reel. "
                "Avoid trademarked brand or character names; describe lighting, setting, wardrobe, and mood clearly. "
                "Return ONLY the prompt text."
            )
            for model_name in _candidate_models():
                try:
                    resp = client.models.generate_content(model=model_name, contents=instruction)
                    text = (resp.text or "").strip().strip('"').strip("'")
                    if len(text) > 12:
                        return text
                except Exception:
                    continue
        except Exception:
            pass

    bucket = _niche_bucket(niche_clean)
    return random.choice(FALLBACK_IDEAS.get(bucket, FALLBACK_IDEAS["general"]))


def generate_caption_with_meta(
    prompt: str = "",
    username: str = "",
    niche: str = "",
    constant_hashtags: str = "",
    image_path: Optional[str] = None,
    strict_clean: bool = True,
) -> Dict[str, Any]:
    """
    Generates a ready-to-post Instagram caption. When image_path (image or MP4 video) is
    provided and GEMINI_API_KEY is configured, uses multimodal Gemini Vision so the caption
    is strictly grounded in what is actually visible (never hallucinating settings or props).
    """
    handle = (username or "").strip().lstrip("@")
    niche_clean = (niche or "Creator & Reels").strip()
    key = _resolve_gemini_key()
    vision_grounded = False
    raw_caption = ""

    if key:
        try:
            client = _get_genai_client()
            acct_ref = f"@{handle}" if handle else "this Instagram creator"
            img_bytes, img_mime = _load_image_part_for_vision(image_path)

            if img_bytes and img_mime:
                from google.genai import types

                instruction = (
                    f"Write a natural, conversational English Instagram caption for {acct_ref} (niche: '{niche_clean}') "
                    "strictly grounded in the attached visual. "
                    "Describe ONLY details that are actually visible (outfit pieces, colors, lighting, setting, props). "
                    "NEVER invent unshown cities, unshown food, or unshown objects. "
                    "Format: 1-2 short natural lines + 1 light relatable question CTA, at most 1-2 subtle emojis, "
                    "then a blank line followed by 3-5 specific niche Instagram hashtags ONLY. "
                    "STRICTLY FORBIDDEN: TikTok tags (#fyp, #booktok, #foodtok), spam tags (#explorepage, #reels, #viral, #instadaily), "
                    "meta prefixes (SEO:, Alt text:, Caption:, Hashtags:), or surrounding quotes. Return ONLY the ready-to-post caption."
                )
                contents: Any = [
                    types.Part.from_bytes(data=img_bytes, mime_type=img_mime),
                    instruction,
                ]
                vision_grounded = True
            else:
                contents = (
                    f"Write a natural, high-engagement Instagram caption for {acct_ref} (niche: '{niche_clean}') "
                    f"for this post concept: '{(prompt or niche_clean).strip()}'. "
                    "Include 1-2 punchy lines, a short relatable question CTA, subtle emojis, and 4-5 specific niche hashtags. "
                    "STRICTLY FORBIDDEN: #fyp, #explorepage, #viralreels, #instadaily, or meta labels (SEO:, Caption:, Hashtags:). "
                    "Return ONLY the ready-to-post caption."
                )

            for model_name in _candidate_models():
                try:
                    resp = client.models.generate_content(model=model_name, contents=contents)
                    text = (resp.text or "").strip().strip('"')
                    if len(text) > 10:
                        raw_caption = text
                        break
                except Exception:
                    continue
        except Exception:
            pass

    if not raw_caption:
        vision_grounded = False
        bucket = _niche_bucket(niche_clean)
        raw_caption = random.choice(FALLBACK_CAPTIONS.get(bucket, FALLBACK_CAPTIONS["general"]))

    validation = validate_and_clean_caption(raw_caption, strict_niche_tags=strict_clean, max_hashtags=6)
    final_caption = validation["caption"] or raw_caption

    if constant_hashtags and constant_hashtags.strip():
        tags = [t if t.startswith("#") else f"#{t}" for t in constant_hashtags.split() if t.strip()]
        existing_low = final_caption.lower()
        missing = [t for t in tags if t.lower() not in existing_low]
        if missing:
            final_caption = f"{final_caption}\n{' '.join(missing)}".strip()

    return {
        "caption": final_caption,
        "vision_grounded": vision_grounded,
        "validation": validation,
    }


def generate_caption(
    prompt: str = "",
    username: str = "",
    niche: str = "",
    constant_hashtags: str = "",
    image_path: Optional[str] = None,
) -> str:
    return generate_caption_with_meta(
        prompt=prompt,
        username=username,
        niche=niche,
        constant_hashtags=constant_hashtags,
        image_path=image_path,
    )["caption"]


def run_forensic_vision_qc(candidate_path: str, reference_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Audits a rendered UGC candidate image/video frame via Gemini Vision across 5 failure modes:
      1. garbled_text_or_signs
      2. broken_phone_ui
      3. wardrobe_or_prop_glitches
      4. anatomy_or_hands
      5. identity_drift (compared against reference_path when provided)
    Returns {score, status ('pass'|'review'|'fail'|'unavailable'), pass, summary, issues}.
    """
    cand_bytes, cand_mime = _load_image_part_for_vision(candidate_path)
    if not cand_bytes or not cand_mime:
        return {
            "score": None,
            "status": "unavailable",
            "pass": True,
            "summary": "Candidate media could not be read for Vision QC.",
            "issues": [],
        }

    key = _resolve_gemini_key()
    if not key:
        return {
            "score": None,
            "status": "unavailable",
            "pass": True,
            "summary": "GEMINI_API_KEY not configured — add a Gemini key in Settings to enable Vision QC.",
            "issues": [],
        }

    ref_bytes, ref_mime = _load_image_part_for_vision(reference_path) if reference_path else (None, None)

    try:
        from google.genai import types

        client = _get_genai_client()
        parts: List[Any] = [types.Part.from_bytes(data=cand_bytes, mime_type=cand_mime)]
        if ref_bytes and ref_mime:
            parts.append(types.Part.from_bytes(data=ref_bytes, mime_type=ref_mime))
            ref_note = "Image 1 is the CANDIDATE output to audit. Image 2 is the CHARACTER REFERENCE photo."
        else:
            ref_note = "Image 1 is the CANDIDATE output to audit. No character reference was provided."

        qc_prompt = (
            f"You are a strict forensic photo quality auditor for Instagram UGC. {ref_note}\n"
            "Inspect Image 1 closely for ALL 5 failure modes:\n"
            "1. garbled_text_or_signs: misspelled/gibberish signs, menus, book spines, storefront logos, or shirt text.\n"
            "2. broken_phone_ui: impossible camera UI (e.g. broken zoom labels, stuck 00:00:00 timer, pasted artifacts).\n"
            "3. wardrobe_or_prop_glitches: mismatched shoes, duplicate bags/straps, floating accessories.\n"
            "4. anatomy_or_hands: fused/extra/missing fingers, warped hands, broken limbs.\n"
            "5. identity_drift: severe mismatch in eye color, facial structure, or hair tone vs Image 2 (if provided).\n"
            "Return STRICT JSON ONLY (no markdown fences) with schema:\n"
            '{"score": 0-100, "status": "pass|review|fail", "summary": "concise 1 sentence", '
            '"issues": [{"category": "garbled_text_or_signs|broken_phone_ui|wardrobe_or_prop_glitches|anatomy_or_hands|identity_drift", '
            '"severity": "critical|warning", "detail": "specific observation"}]}'
        )
        parts.append(qc_prompt)

        valid_cats = {
            "garbled_text_or_signs",
            "broken_phone_ui",
            "wardrobe_or_prop_glitches",
            "anatomy_or_hands",
            "identity_drift",
        }
        for model_name in _candidate_models():
            try:
                resp = client.models.generate_content(model=model_name, contents=parts)
                parsed = _parse_json_response(resp.text or "")
                if not parsed:
                    continue
                try:
                    score = max(0, min(100, int(round(float(parsed.get("score", 75))))))
                except Exception:
                    score = 75
                raw_issues = parsed.get("issues") if isinstance(parsed.get("issues"), list) else []
                issues: List[Dict[str, str]] = []
                has_critical = False
                for it in raw_issues:
                    if not isinstance(it, dict):
                        continue
                    cat = str(it.get("category") or "garbled_text_or_signs").strip()
                    if cat not in valid_cats:
                        cat = "wardrobe_or_prop_glitches"
                    sev = str(it.get("severity") or "warning").strip().lower()
                    if sev not in ("critical", "warning"):
                        sev = "warning"
                    if sev == "critical":
                        has_critical = True
                    issues.append(
                        {
                            "category": cat,
                            "severity": sev,
                            "detail": str(it.get("detail") or "").strip()[:240],
                        }
                    )

                if has_critical or score < 55:
                    status = "fail"
                elif issues or score < 80:
                    status = "review"
                else:
                    status = "pass"

                return {
                    "score": score,
                    "status": status,
                    "pass": status != "fail",
                    "summary": str(parsed.get("summary") or f"QC {status} ({score}/100)").strip()[:280],
                    "issues": issues,
                    "model": model_name,
                }
            except Exception:
                continue
    except Exception as exc:
        return {
            "score": None,
            "status": "unavailable",
            "pass": True,
            "summary": f"Vision QC unavailable: {str(exc)[:140]}",
            "issues": [],
        }

    return {
        "score": None,
        "status": "unavailable",
        "pass": True,
        "summary": "Vision QC unavailable (no Gemini model responded).",
        "issues": [],
    }


def generate_carousel_propositions(
    topic: str = "",
    niche: str = "",
    persona_description: str = "",
    slides_per_carousel: int = 4,
    num_propositions: int = 3,
) -> List[Dict[str, Any]]:
    """
    Generates cohesive multi-slide Instagram Carousel story propositions with
    consistent outfit, lighting, and setting across slides.
    """
    n_props = max(1, min(4, int(num_propositions or 3)))
    n_slides = max(2, min(8, int(slides_per_carousel or 4)))
    theme = (topic or niche or "everyday lifestyle aesthetic").strip()
    persona_ctx = f" Persona: {persona_description.strip()}." if (persona_description or "").strip() else ""
    key = _resolve_gemini_key()

    if key:
        try:
            client = _get_genai_client()
            instruction = (
                f"You are an Instagram Carousel creative director for niche '{niche or 'Creator & Reels'}'.{persona_ctx}\n"
                f"Create {n_props} distinct, cohesive {n_slides}-slide Instagram Carousel concepts around: '{theme}'.\n"
                "Each slide in a concept MUST keep the exact same outfit, lighting, and location while varying camera angle/pose.\n"
                "Return STRICT JSON ONLY:\n"
                '{"propositions": [{"title": "short catchy title", "vibe": "lighting/mood summary", '
                '"slides": [{"slide_num": 1, "shot": "wide/medium/detail/candid", "prompt": "vivid image prompt"}]}]}'
            )
            for model_name in _candidate_models():
                try:
                    resp = client.models.generate_content(model=model_name, contents=instruction)
                    parsed = _parse_json_response(resp.text or "")
                    props = parsed.get("propositions") if isinstance(parsed, dict) else None
                    if isinstance(props, list) and props:
                        cleaned: List[Dict[str, Any]] = []
                        for idx, p in enumerate(props[:n_props]):
                            if not isinstance(p, dict):
                                continue
                            raw_slides = p.get("slides") if isinstance(p.get("slides"), list) else []
                            slides = []
                            for s_idx, sl in enumerate(raw_slides[:n_slides]):
                                if not isinstance(sl, dict):
                                    continue
                                pr = str(sl.get("prompt") or "").strip()
                                if pr:
                                    slides.append(
                                        {
                                            "slide_num": s_idx + 1,
                                            "shot": str(sl.get("shot") or f"Slide {s_idx + 1}").strip()[:40],
                                            "prompt": pr[:400],
                                        }
                                    )
                            if slides:
                                cleaned.append(
                                    {
                                        "id": f"prop_{idx + 1}",
                                        "title": str(p.get("title") or f"Concept {idx + 1}").strip()[:80],
                                        "vibe": str(p.get("vibe") or theme).strip()[:120],
                                        "slides": slides,
                                    }
                                )
                        if cleaned:
                            return cleaned
                except Exception:
                    continue
        except Exception:
            pass

    shots = ["Establishing Wide Shot", "Candid Medium Portrait", "Close-Up Detail Shot", "Golden Hour Walking Shot", "Over-the-Shoulder View", "Relaxed Seated Frame"]
    return [
        {
            "id": f"prop_{p_idx + 1}",
            "title": f"{theme.title()[:40]} — Story #{p_idx + 1}",
            "vibe": "Consistent natural daylight, cohesive wardrobe, authentic 4:5 editorial cadence",
            "slides": [
                {
                    "slide_num": s_idx + 1,
                    "shot": shots[s_idx % len(shots)],
                    "prompt": f"{shots[s_idx % len(shots)]} for {theme}, natural candid lighting, cohesive styling across carousel set #{p_idx + 1}, crisp photorealistic photography.",
                }
                for s_idx in range(n_slides)
            ],
        }
        for p_idx in range(n_props)
    ]


def sanitize_prompt(raw_prompt: str) -> str:
    """Rewrites trademarked terms into unbranded visual descriptions to avoid generation blocks."""
    text_in = (raw_prompt or "").strip()
    if not text_in:
        return ""
    triggers = ("gta", "grand theft auto", "marvel", "disney", "nintendo", "minecraft", "batman", "spider-man")
    if not any(t in text_in.lower() for t in triggers):
        return text_in

    key = _resolve_gemini_key()
    if not key:
        return text_in

    try:
        client = _get_genai_client()
        instruction = (
            "Rewrite this visual prompt so it avoids trademarked character/brand names while keeping the exact mood, "
            f"composition, and humor. Return ONLY the rewritten prompt.\n\nPrompt: '{text_in}'"
        )
        for model_name in _candidate_models():
            try:
                resp = client.models.generate_content(model=model_name, contents=instruction)
                out = (resp.text or "").strip().strip('"').strip("'")
                if len(out) > 15:
                    return out
            except Exception:
                continue
    except Exception:
        pass
    return text_in
