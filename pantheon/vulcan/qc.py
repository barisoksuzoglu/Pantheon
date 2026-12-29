"""Quality gates for a finished master. Errors block the clip; warnings are passed on for your approval."""
from __future__ import annotations

import re
import subprocess
from fractions import Fraction
from pathlib import Path

from ..media import _require, probe
from .audio import loudness

AAC_FRAME_S = 1024 / 48000


def _events(path: Path) -> dict:
    proc = subprocess.run([_require("ffmpeg"), "-hide_banner", "-nostats", "-i", str(path), "-map", "0:v:0",
                           "-vf", "blackdetect=d=0.5:pix_th=0.10,freezedetect=n=-60dB:d=2", "-an", "-f", "null", "-"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    txt = proc.stderr.decode(errors="replace")
    black = [(float(a), float(b)) for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", txt)]
    freeze = [float(x) for x in re.findall(r"freeze_duration: ([\d.]+)", txt)]
    return {"black_segments": black, "freeze_durations": freeze}


def check(out: Path, *, expected_duration: float, rate: Fraction, cfg) -> tuple[dict, list[str], list[str]]:
    errors, warnings = [], []
    p = probe(out)
    v = next(s for s in p["streams"] if s["codec_type"] == "video")
    a = next((s for s in p["streams"] if s["codec_type"] == "audio"), None)
    frame = 1 / float(rate)

    fmt = {"width": v["width"], "height": v["height"], "codec": v["codec_name"], "profile": v.get("profile"),
           "pix_fmt": v.get("pix_fmt"), "fps": v.get("avg_frame_rate"), "r_frame_rate": v.get("r_frame_rate"),
           "audio_codec": a and a["codec_name"], "audio_sr": a and int(a["sample_rate"]),
           "audio_channels": a and a["channels"], "size_mb": round(int(p["format"]["size"]) / 1e6, 1),
           "bitrate_mbps": round(int(p["format"].get("bit_rate", 0)) / 1e6, 1)}
    if (v["width"], v["height"]) != (cfg.width, cfg.height):
        errors.append(f"resolution is {v['width']}×{v['height']}, expected {cfg.width}×{cfg.height}")
    if v["codec_name"] != "h264" or v.get("pix_fmt") != "yuv420p":
        errors.append(f"video is {v['codec_name']}/{v.get('pix_fmt')}, expected h264/yuv420p")
    if v.get("avg_frame_rate") != v.get("r_frame_rate"):
        warnings.append(f"frame rate not constant ({v.get('avg_frame_rate')} vs {v.get('r_frame_rate')})")
    if a is None:
        errors.append("no audio track")
    elif (a["codec_name"], int(a["sample_rate"]), a["channels"]) != ("aac", 48000, 2):
        errors.append(f"audio is {a['codec_name']} {a['sample_rate']} Hz {a['channels']}ch, expected AAC 48 kHz stereo")

    dur = float(p["format"]["duration"])
    vd, ad = float(v.get("duration", dur)), float(a.get("duration", dur)) if a else dur
    timing = {"duration_s": round(dur, 3), "expected_s": round(expected_duration, 3),
              "video_s": round(vd, 3), "audio_s": round(ad, 3), "av_diff_ms": round((ad - vd) * 1000, 1)}
    if abs(vd - expected_duration) > frame + 0.03:
        (errors if abs(vd - expected_duration) > 0.25 else warnings).append(
            f"duration {vd:.3f}s differs from the cut ({expected_duration:.3f}s)")
    if abs(ad - vd) > frame + AAC_FRAME_S:
        (errors if abs(ad - vd) > 0.1 else warnings).append(
            f"audio and video lengths differ by {abs(ad - vd) * 1000:.0f} ms")

    lo = loudness(out)
    lou = {"lufs": lo["i"], "true_peak_db": lo["tp"], "lra": lo["lra"]}
    if abs(lo["i"] - cfg.target_lufs) > 1.0:
        errors.append(f"loudness {lo['i']} LUFS is more than 1 LU from the {cfg.target_lufs} LUFS target")
    if lo["tp"] > cfg.true_peak_db + 0.2:
        errors.append(f"true peak {lo['tp']} dBTP is above the {cfg.true_peak_db} dBTP limit")

    ev = _events(out)
    if ev["black_segments"]:
        warnings.append(f"black frames at {', '.join(f'{s:.1f}–{e:.1f}s' for s, e in ev['black_segments'])}")
    if ev["freeze_durations"]:
        warnings.append(f"frozen picture for {max(ev['freeze_durations']):.1f}s")
    return {"format": fmt, "timing": timing, "loudness": lou, **ev}, errors, warnings
