"""Picture: 9:16 framing, conservative exposure fixes, frame-rate choice.

Framing uses where things MOVE in the shot (picking hand, fretting hand, guitar neck) to place a fixed crop.
A fixed crop per clip, never a moving one: auto-panning looks like a phone app, not a performance. When no crop
keeps enough of the movement, the whole frame is shown on a blurred fill instead of cutting off a hand.
"""
from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import numpy as np

from ..media import read_gray_frames

# Colour grades (a creative look, applied after any exposure fix). Picked by comparing all four on a real clip.
LOOKS = {
    "none": (None, "no colour grade"),
    "clean_pop": ("curves=master='0/0 0.25/0.22 0.75/0.79 1/1',vibrance=intensity=0.18,unsharp=5:5:0.4",
                  "Clean pop grade: more contrast, richer colour (vibrance protects skin), light sharpening"),
    # Skin fix (huesaturation on reds) added after review: warmth + vibrance made the face look flushed/blotchy.
    # It turns skin-red slightly toward orange and lowers its saturation; side effect: sunburst finishes go a bit amber.
    "warm_stage": ("colortemperature=temperature=5200:mix=0.35,"
                   "curves=master='0/0.02 0.25/0.22 0.75/0.80 1/0.98',vibrance=intensity=0.22,"
                   "huesaturation=colors=r:hue=7:saturation=-0.30:strength=2,vignette=angle=PI/5",
                   "Warm stage grade: warmer light, gentle contrast curve, richer colour, calmer skin reds, soft vignette"),
    "moody": ("curves=master='0/0 0.3/0.22 0.7/0.72 1/0.96',eq=saturation=0.85,"
              "colorbalance=rs=-0.03:bs=0.04:rh=0.04:bh=-0.02,vignette=angle=PI/4",
              "Moody grade: deeper shadows, less saturation, cool shadows / warm highlights, vignette"),
}


def look_filter(name: str) -> tuple[str | None, str]:
    if name not in LOOKS:
        raise ValueError(f"unknown look '{name}'; choose one of {', '.join(LOOKS)}")
    return LOOKS[name]
TARGET_ASPECT = 9 / 16


class UnsupportedSource(Exception):
    pass


def _even(x: float) -> int:
    return int(round(x / 2)) * 2


def analyse_picture(src: Path, w: int, h: int, fps: float = 4.0, to_sdr: str | None = None) -> dict:
    """Low-res pass: motion map (for framing) and luma stats (for exposure)."""
    aw = 192
    ah = max(2, _even(aw * h / w))
    prev, motion = None, np.zeros((ah, aw), np.float64)
    lumas = []
    for _, g in read_gray_frames(src, fps, aw, ah, pre=to_sdr):
        g = g.astype(np.float32)
        lumas.append(g[::4, ::4].ravel())
        if prev is not None:
            motion += np.abs(g - prev)
        prev = g
    if not lumas:
        raise UnsupportedSource("could not decode any frames")
    lum = np.concatenate(lumas)
    return {"motion": motion, "luma_mean": float(lum.mean()), "luma_p2": float(np.percentile(lum, 2)),
            "luma_p98": float(np.percentile(lum, 98)), "analysis_size": (aw, ah)}


def plan_framing(w: int, h: int, pic: dict, cfg) -> dict:
    aspect = w / h
    if abs(aspect - TARGET_ASPECT) < 0.01:
        return {"mode": "native", "why": f"source is already 9:16 ({w}×{h}); scaled only",
                "coverage": 1.0, "upscale": round(cfg.height / h, 2), "crop": None}

    m = pic["motion"]
    aw, ah = pic["analysis_size"]
    if aspect > TARGET_ASPECT:          # wider than 9:16 → choose x
        prof, full, win = m.sum(axis=0), w, h * TARGET_ASPECT
        n_an = aw
    else:                               # taller than 9:16 → choose y
        prof, full, win = m.sum(axis=1), h, w / TARGET_ASPECT
        n_an = ah
    k = max(1, int(round(win / full * n_an)))
    c = np.concatenate([[0.0], np.cumsum(prof)])
    sums = c[k:] - c[:-k]
    best = int(np.argmax(sums))
    coverage = float(sums[best] / (c[-1] + 1e-9))
    off = best / n_an * full
    off = float(np.clip(off, 0, full - win))
    if aspect > TARGET_ASPECT:
        crop = {"w": _even(win), "h": _even(h), "x": _even(off), "y": 0}
    else:
        crop = {"w": _even(w), "h": _even(win), "x": 0, "y": _even(off)}
    crop["x"] = min(crop["x"], w - crop["w"])
    crop["y"] = min(crop["y"], h - crop["h"])
    upscale = cfg.height / crop["h"]

    mode = cfg.framing
    if mode == "auto":
        mode = "crop" if coverage >= cfg.min_crop_coverage else "fit"
    if mode == "crop":
        why = (f"fixed 9:16 crop at x={crop['x']}, y={crop['y']} keeps {coverage:.0%} of the on-screen movement "
               "(hands and guitar)")
        return {"mode": "crop", "why": why, "coverage": round(coverage, 3), "upscale": round(upscale, 2), "crop": crop}
    why = (f"full frame on a blurred 9:16 fill: the best crop would keep only {coverage:.0%} of the movement, "
           "which risks cutting off a hand or the headstock")
    return {"mode": "fit", "why": why, "coverage": 1.0, "upscale": round(cfg.width / w, 2), "crop": None,
            "best_crop_coverage": round(coverage, 3)}


def plan_exposure(pic: dict) -> tuple[str | None, str]:
    """Only fix what is clearly wrong. Returns (eq filter or None, decision)."""
    mean, lo, hi = pic["luma_mean"], pic["luma_p2"], pic["luma_p98"]
    if mean < 55:
        gamma = round(min(1.35, 1 + (70 - mean) / 100), 2)
        return f"eq=gamma={gamma}", f"brightened shadows (gamma {gamma}): picture is dark (mean luma {mean:.0f}/255)"
    if mean > 205:
        gamma = round(max(0.8, 1 - (mean - 190) / 150), 2)
        return f"eq=gamma={gamma}", f"toned down (gamma {gamma}): picture is very bright (mean luma {mean:.0f}/255)"
    if hi - lo < 110:
        return ("eq=contrast=1.08", f"slight contrast lift: picture is flat (2–98% luma range only {hi - lo:.0f})")
    return None, f"no colour/exposure change (mean luma {mean:.0f}, range {lo:.0f}–{hi:.0f}: looks right)"


def output_rate(src_fps: float, cfg) -> Fraction:
    if cfg.fps != "auto":
        return Fraction(cfg.fps).limit_denominator(1001)
    if src_fps >= 49:
        return Fraction(60000, 1001) if abs(src_fps - 59.94) < 0.05 else (
            Fraction(50) if abs(src_fps - 50) < 0.05 else Fraction(60))
    return Fraction(30000, 1001) if abs(src_fps - 29.97) < 0.05 else Fraction(30)


def filter_graph(framing: dict, eq: str | None, rate: Fraction, cfg, to_sdr: str | None = None) -> str:
    """Video part of a -filter_complex graph, input [0:v], output [v].

    Order: HDR → SDR (only for HDR sources) → framing → scale to 1080×1920 → exposure fix → colour grade (on the final frame, so the vignette sits
    on the 9:16 picture) → constant frame rate.
    """
    W, H = cfg.width, cfg.height
    grade, _ = look_filter(cfg.look)
    tail = ((f",{eq}" if eq else "") + (f",{grade}" if grade else "")
            + f",fps={rate.numerator}/{rate.denominator},format=yuv420p,setsar=1[v]")
    head = f"{to_sdr}," if to_sdr else ""
    if framing["mode"] == "fit":
        return (f"[0:v]{head}split[bgsrc][fgsrc];"
                f"[bgsrc]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=40:4,"
                f"eq=brightness=-0.06[bg];"
                f"[fgsrc]scale={W}:-2:flags=lanczos[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2" + tail)
    pre = ""
    if framing["mode"] == "crop":
        c = framing["crop"]
        pre = f"crop={c['w']}:{c['h']}:{c['x']}:{c['y']},"
    return f"[0:v]{head}{pre}scale={W}:{H}:flags=lanczos" + tail
