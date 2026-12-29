"""Visual analysis: motion, sharpness (focus) and exposure over time, plus keyframe/contact-sheet export."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .. import media


@dataclass
class VisualAnalysis:
    t: np.ndarray
    motion: np.ndarray       # mean abs frame difference (0-255 scale)
    sharpness: np.ndarray    # variance of Laplacian (focus proxy)
    brightness: np.ndarray   # mean luma 0-255


def analyze_video(src: Path, width: int, height: int, fps: float = 4.0) -> VisualAnalysis:
    aw = 320
    ah = max(2, int(round(aw * height / width / 2)) * 2)
    ts, mot, shp, bri = [], [], [], []
    prev = None
    for i, g in media.read_gray_frames(src, fps, aw, ah):
        ts.append(i / fps)
        bri.append(float(g.mean()))
        shp.append(float(cv2.Laplacian(g, cv2.CV_64F).var()))
        mot.append(0.0 if prev is None else float(cv2.absdiff(g, prev).mean()))
        prev = g
    if len(mot) > 1:
        mot[0] = mot[1]
    return VisualAnalysis(np.array(ts), np.array(mot), np.array(shp), np.array(bri))


def contact_sheet(src: Path, times: list[float], out: Path, tmp_dir: Path, width: int = 384) -> list[Path]:
    """Extract frames at `times`, save each, and tile them horizontally into `out`."""
    frames, paths = [], []
    for k, t in enumerate(times):
        p = tmp_dir / f"{out.stem}_{k}.jpg"
        media.extract_frame(src, t, p, width=width)
        img = cv2.imread(str(p))
        if img is not None:
            cv2.putText(img, f"{t:.1f}s", (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2, cv2.LINE_AA)
            frames.append(img)
            paths.append(p)
    if frames:
        h = min(f.shape[0] for f in frames)
        frames = [cv2.resize(f, (int(f.shape[1] * h / f.shape[0]), h)) for f in frames]
        out.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out), np.hstack(frames), [cv2.IMWRITE_JPEG_QUALITY, 85])
    return paths
