"""Cover frame: the sharpest, well-exposed frame from the middle of the finished video (not a blurry transition)."""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from ..media import _require, read_gray_frames, run


def pick_cover(video: Path, duration_s: float, out_full: Path, out_thumb: Path) -> dict:
    w, h = 270, 480
    best, best_t, n = -1.0, duration_s / 2, 0
    for i, g in read_gray_frames(video, 2.0, w, h):
        t = i / 2.0
        n += 1
        if t < 0.15 * duration_s or t > 0.85 * duration_s:
            continue
        sharp = cv2.Laplacian(g, cv2.CV_64F).var()
        mean = g.mean()
        exposure = 1.0 - min(1.0, abs(mean - 115) / 115)
        score = sharp * (0.5 + exposure)
        if score > best:
            best, best_t = score, t
    out_full.parent.mkdir(parents=True, exist_ok=True)
    run([_require("ffmpeg"), "-y", "-v", "error", "-ss", f"{best_t:.2f}", "-i", str(video), "-frames:v", "1",
         "-q:v", "3", str(out_full)])
    run([_require("ffmpeg"), "-y", "-v", "error", "-i", str(out_full), "-vf", "scale=270:-2", "-q:v", "4",
         str(out_thumb)])
    return {"timestamp_ms": int(best_t * 1000), "full": out_full, "thumb": out_thumb}
