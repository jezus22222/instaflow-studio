"""
AI brainstorming, viral caption generation, and prompt safety helper via Google Gemini.
Fully generic and parameterized for any Instagram niche, persona, or account handle.
"""

from __future__ import annotations

import os
import random
from typing import List

import config


def _resolve_gemini_key() -> str:
    k = os.environ.get("GEMINI_API_KEY", "").strip()
    if k:
        return k
    config.load_dotenv()
    return os.environ.get("GEMINI_API_KEY", "").strip()


def _candidate_models() -> List[str]:
    custom = os.environ.get("GEMINI_MODEL", "").strip()
    models = [custom] if custom else []
    for m in ("gemini-2.5-flash", "gemini-flash-latest"):
        if m not in models:
            models.append(m)
    return models


FALLBACK_IDEAS = {
    "lifestyle": [
        "Golden hour rooftop coffee overlooking the city skyline wearing a relaxed linen outfit, warm natural sunlight, candid lifestyle photography.",
        "Sunlit minimalist cafe morning moment holding an iced matcha latte, soft morning breeze, shallow depth of field.",
        "Coastal promenade walk at sunset in effortless casual streetwear, warm natural light, candid editorial portrait.",
        "Chic weekend boutique stroll holding vintage sunglasses with warm natural window reflections, candid street photography.",
    ],
    "gaming": [
        "High-energy setup reveal with crisp RGB backlighting, controller close-up, and reactive celebration moment.",
        "Comedic late-night gaming marathon reaction at a neon-lit desk with dramatic lighting and fast pacing.",
        "Retro arcade showdown vibes with glowing neon reflections and candid reaction framing.",
    ],
    "general": [
        "Dynamic behind-the-scenes studio workflow shot in warm natural light, crisp 9:16 framing.",
        "Minimalist morning routine clip with clean aesthetic composition and upbeat pacing.",
        "Urban evening walk under city lights with smooth cinematic framing and authentic energy.",
    ],
}

FALLBACK_CAPTIONS = {
    "lifestyle": [
        "Golden hour energy hit different today ✨ Which vibe do you prefer — morning coffee or sunset views? 🥂\n\n#lifestyle #goldenhour #aesthetic #dailyvibes #reels #creator",
        "Slow mornings & crisp city light ☕✨ Saving this mood for the weekend.\n\n#morningroutine #aesthetic #streetstyle #reels #lifestyleinspo",
    ],
    "gaming": [
        "No way that actually happened 💀🔥 Would you have clutched this? 👇\n\n#gaming #clips #highlights #reels #viral #fyp",
        "Late night lobby chaos hits different 😂 Drop a 🔥 if you relate.\n\n#gamingclips #highlights #streammoments #reels #trending",
    ],
    "general": [
        "Keeping it real with today's drop ✨ What do you want to see next? 👇\n\n#reels #creator #daily #trending #viral",
        "Fresh reel straight from the studio 🎬 Save this for later!\n\n#reels #contentcreator #highlights #fyp",
    ],
}


def _niche_bucket(niche: str) -> str:
    low = (niche or "").lower()
    if any(k in low for k in ("fashion", "lifestyle", "travel", "beauty", "influencer", "fitness", "food")):
        return "lifestyle"
    if any(k in low for k in ("game", "gaming", "stream", "twitch", "esport", "meme", "clip")):
        return "gaming"
    return "general"


def generate_idea(niche: str = "", persona_description: str = "") -> str:
    """Generates a concise scene/topic prompt tailored to the account's niche and optional persona."""
    api_key = _resolve_gemini_key()
    niche_label = (niche or "Creator & Reels").strip()
    if api_key:
        try:
            from google import genai

            client = genai.Client(api_key=api_key)
            persona_ctx = f" Subject/persona context: {persona_description.strip()}." if persona_description.strip() else ""
            instruction = (
                f"You are an expert Instagram Reels strategist for an account in the niche: '{niche_label}'.{persona_ctx} "
                "Generate ONE concise, vivid visual scene prompt or content topic (1-2 sentences) for an AI image/video creator. "
                "Avoid copyrighted or trademarked character/brand names; describe visual appearance and setting clearly. "
                "Return ONLY the prompt text."
            )
            for model_name in _candidate_models():
                try:
                    response = client.models.generate_content(model=model_name, contents=instruction)
                    text = (response.text or "").strip().strip('"').strip("'")
                    if len(text) > 10:
                        return text
                except Exception:
                    continue
        except Exception as exc:
            print(f"[AI Assistant] Gemini idea generation error: {exc}")

    return random.choice(FALLBACK_IDEAS[_niche_bucket(niche_label)])


def generate_caption(
    prompt: str = "",
    username: str = "",
    niche: str = "",
    constant_hashtags: str = "",
) -> str:
    """Generates a punchy Instagram caption + hashtags for any account handle and niche."""
    api_key = _resolve_gemini_key()
    handle = (username or "creator").strip().lstrip("@")
    niche_label = (niche or "Creator & Reels").strip()
    tags_hint = f" Always include these hashtags: {constant_hashtags.strip()}." if constant_hashtags.strip() else ""

    if api_key:
        try:
            from google import genai

            client = genai.Client(api_key=api_key)
            instruction = (
                f"Write an engaging, viral Instagram Reel caption for @{handle} (niche: '{niche_label}') "
                f"based on this scene/topic: '{(prompt or niche_label).strip()}'. "
                "Include a relatable hook, fitting emojis, a short call-to-action question, and 6-10 relevant hashtags."
                f"{tags_hint} Return ONLY the caption and hashtags."
            )
            for model_name in _candidate_models():
                try:
                    response = client.models.generate_content(model=model_name, contents=instruction)
                    text = (response.text or "").strip().strip('"')
                    if len(text) > 10:
                        if constant_hashtags.strip():
                            const_tokens = [t for t in constant_hashtags.strip().split() if t.startswith("#")]
                            low_text = text.lower()
                            missing = [t for t in const_tokens if t.lower() not in low_text]
                            if missing:
                                text = f"{' '.join(missing)}\n{text}"
                        return text
                except Exception:
                    continue
        except Exception as exc:
            print(f"[AI Assistant] Gemini caption generation error: {exc}")

    base_cap = random.choice(FALLBACK_CAPTIONS[_niche_bucket(niche_label)])
    if constant_hashtags.strip():
        return f"{constant_hashtags.strip()}\n{base_cap}"
    return base_cap


def sanitize_prompt(raw_prompt: str) -> str:
    """Optionally rewrites trademarked terms into descriptive equivalents to avoid content filter blocks."""
    text = (raw_prompt or "").strip()
    if not text:
        return text
    api_key = _resolve_gemini_key()
    if not api_key:
        return text
    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        instruction = (
            "Rewrite this short visual prompt so it avoids trademarked brand/character names while keeping the exact "
            "visual mood, outfit, setting, and composition vivid. Return ONLY the rewritten prompt string.\n\n"
            f"Prompt: '{text}'"
        )
        for model_name in _candidate_models():
            try:
                res = client.models.generate_content(model=model_name, contents=instruction)
                out = (res.text or "").strip().strip('"').strip("'")
                if len(out) > 15:
                    return out
            except Exception:
                continue
    except Exception:
        pass
    return text
