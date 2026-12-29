"""Platform-specific captions, titles and hashtags.

Claude writes the copy when credentials are available; otherwise a small deterministic template is used and every
caption is flagged as a template so you know to edit it. Copy may only state what the profile says or what was
measured/seen in the clip: no invented gear, places, achievements or techniques.
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path

from pydantic import BaseModel

# Platform limits (characters). Instagram/TikTok captions 2200; YouTube title 100, description 5000.
LIMITS = {"instagram_caption": 2200, "instagram_hashtags": 30, "tiktok_caption": 2200,
          "youtube_title": 100, "youtube_description": 5000, "youtube_tags_chars": 450}


class ClipCopy(BaseModel):
    clip_id: str
    instagram_caption: str            # without hashtags
    instagram_hashtags: list[str]     # 0–5; only if they help discovery
    tiktok_caption: str               # without hashtags
    tiktok_hashtags: list[str]        # 0–5
    youtube_title: str                # <= 100 chars, no clickbait
    youtube_description: str          # short; hashtags go in youtube_hashtags
    youtube_hashtags: list[str]       # 0–3 (#Shorts is added automatically)
    youtube_tags: list[str]           # search tags, not shown to viewers


class CopySet(BaseModel):
    clips: list[ClipCopy]


SYSTEM = """You write short-form social copy for a guitarist's performance clips (Instagram Reels, TikTok, YouTube Shorts).

Rules:
- Authentic and understated, in the musician's own voice. No clickbait, no ALL CAPS, no "wait for it", no fake hype.
- Only state facts given in the profile or the clip data, or clearly visible in the image. Never invent gear brands,
  song names, locations, achievements or techniques. If unsure about a technique, don't name it.
- Each platform gets its own copy: Instagram a sentence or two; TikTok shorter and more conversational; YouTube a
  plain descriptive title (<= 100 chars) and a 1–2 sentence description.
- Hashtags only when they help discovery, specific beats generic: 3–5 for Instagram, 3–4 for TikTok, 1–3 for
  YouTube (#Shorts is added automatically, don't include it). Lowercase, no spaces, start with #.
- Vary wording between clips; no two captions should open the same way.
- Don't write any @handle. Each platform posts from its own account (see "handles" in the profile), and an @mention
  of the wrong account would be a mistake.
- Write in the requested language."""


def _norm_tags(tags: list[str], limit: int) -> list[str]:
    out = []
    for t in tags:
        t = "#" + re.sub(r"[^\w]", "", t.lstrip("#")).lower()
        if len(t) > 1 and t not in out:
            out.append(t)
    return out[:limit]


def _clip_brief(c, orion_clip, rating: dict | None) -> dict:
    f = orion_clip.features
    return {"clip_id": c.clip_id, "duration_s": round(c.duration_s, 1), "orion_title": orion_clip.title,
            "orion_description": orion_clip.description,
            "techniques": [t.name for t in orion_clip.techniques if t.confidence >= 0.6],
            "notes_per_s": f.notes_per_s, "melodic_rise_st": getattr(f, "melodic_rise_st", None),
            "player_review_note": (rating or {}).get("notes") or None}


def write_with_claude(clips, orion_by_id, ratings, covers: dict, profile: dict, *, model: str, effort: str, log=print):
    import anthropic
    client = anthropic.Anthropic()
    content = [{"type": "text", "text": "Profile:\n" + json.dumps(profile, indent=1)}]
    for c in clips:
        content.append({"type": "text", "text": "Clip:\n" + json.dumps(_clip_brief(c, orion_by_id[c.clip_id],
                                                                                  ratings.get(c.clip_id)))})
        if covers.get(c.clip_id) and Path(covers[c.clip_id]).exists():
            data = base64.standard_b64encode(Path(covers[c.clip_id]).read_bytes()).decode()
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}})
    content.append({"type": "text", "text": "Write the copy for every clip."})
    log(f"  · asking {model} to write copy for {len(clips)} clips")
    resp = client.beta.messages.parse(
        model=model, max_tokens=16000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        output_config={"effort": effort}, system=SYSTEM,
        messages=[{"role": "user", "content": content}], output_format=CopySet)
    if resp.stop_reason == "refusal":
        raise RuntimeError("Model declined to write the copy")
    if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
        raise RuntimeError(f"Incomplete model response (stop_reason={resp.stop_reason})")
    return {c.clip_id: c for c in resp.parsed_output.clips}


# ---------- Template fallback (no Claude) ----------

_OPENERS = [
    "{what} from today's session.",
    "Letting this one breathe.",
    "Somewhere in the middle of a long take, this happened.",
    "{what}, straight from the take.",
    "One take, no edits.",
    "This part felt right.",
    "Back on the {instrument} for this one.",
    "Just me and the {instrument}.",
]


def _what(orion_clip) -> str:
    t = orion_clip.title.lower()
    rise = getattr(orion_clip.features, "melodic_rise_st", None) or 0
    if rise >= 4:
        return "A melody that keeps climbing"
    if "fast" in t:
        return "A fast passage"
    if "expressive" in t:
        return "An expressive phrase"
    return "A phrase"


def write_template(clips, orion_by_id, profile: dict) -> dict:
    out = {}
    inst = profile.get("instrument") or "guitar"
    for i, c in enumerate(clips):
        oc = orion_by_id[c.clip_id]
        what = _what(oc)
        line = _OPENERS[i % len(_OPENERS)].format(what=what, instrument=inst)
        tags = list(profile.get("base_hashtags") or [])
        techs = {t.name for t in oc.techniques if t.confidence >= 0.6}
        if "fast" in oc.title.lower() or "solo" in " ".join(profile.get("style_words", [])):
            tags.append("#guitarsolo")
        if "pinch harmonic" in techs:
            tags.append("#pinchharmonics")
        if "electric" in inst:
            tags.append("#electricguitar")
        sig = (" " + profile["signature"]) if profile.get("signature") else ""
        out[c.clip_id] = ClipCopy(
            clip_id=c.clip_id,
            instagram_caption=line + sig, instagram_hashtags=tags[:5],
            tiktok_caption=line.rstrip(".") + sig, tiktok_hashtags=tags[:4],
            youtube_title=f"{what} | {inst.capitalize()}"[:100],
            youtube_description=line + sig, youtube_hashtags=tags[1:3] if len(tags) > 1 else tags,
            youtube_tags=[t.lstrip("#") for t in tags] + [inst])
    return out


def finalise(cc: ClipCopy) -> ClipCopy:
    """Enforce platform limits and hashtag hygiene regardless of who wrote the copy."""
    cc.instagram_hashtags = _norm_tags(cc.instagram_hashtags, 5)
    cc.tiktok_hashtags = _norm_tags(cc.tiktok_hashtags, 4)
    cc.youtube_hashtags = [t for t in _norm_tags(cc.youtube_hashtags, 3) if t != "#shorts"]
    cc.youtube_title = cc.youtube_title.strip()[:LIMITS["youtube_title"]]
    tags, total = [], 0
    for t in cc.youtube_tags:
        t = t.strip().lstrip("#")
        if t and t not in tags and total + len(t) + 1 <= LIMITS["youtube_tags_chars"]:
            tags.append(t)
            total += len(t) + 1
    cc.youtube_tags = tags
    return cc


def render(cc: ClipCopy) -> dict:
    """The exact text each platform receives."""
    def join(text, tags):
        return (text.strip() + ("\n\n" + " ".join(tags) if tags else "")).strip()
    return {
        "instagram": {"caption": join(cc.instagram_caption, cc.instagram_hashtags)[:LIMITS["instagram_caption"]]},
        "tiktok": {"caption": join(cc.tiktok_caption, cc.tiktok_hashtags)[:LIMITS["tiktok_caption"]]},
        "youtube": {"title": cc.youtube_title,
                    "description": join(cc.youtube_description, cc.youtube_hashtags + ["#Shorts"])[:LIMITS["youtube_description"]],
                    "tags": cc.youtube_tags},
    }
