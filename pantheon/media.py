"""Thin, explicit wrappers around ffmpeg/ffprobe. All media I/O goes through here."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path


class MediaError(RuntimeError):
    pass


def _require(binary: str) -> str:
    path = shutil.which(binary)
    if not path:
        raise MediaError(f"{binary} not found on PATH. Install it with: brew install ffmpeg")
    return path


def run(cmd: list[str], *, capture_stdout: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
                          stderr=subprocess.PIPE)
    if proc.returncode != 0:
        tail = proc.stderr.decode(errors="replace").strip().splitlines()[-15:]
        raise MediaError(f"Command failed ({proc.returncode}): {' '.join(cmd[:6])} ...\n" + "\n".join(tail))
    return proc


def probe(path: Path) -> dict:
    proc = run([_require("ffprobe"), "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", str(path)], capture_stdout=True)
    return json.loads(proc.stdout)


def _rate(s: str | None) -> float:
    if not s or s in ("0/0", "N/A"):
        return 0.0
    if "/" in s:
        n, d = s.split("/")
        return float(n) / float(d) if float(d) else 0.0
    return float(s)


def video_info(p: dict) -> dict:
    """Summarise a probe dict into the fields the pipeline relies on (display orientation applied)."""
    v = next((s for s in p["streams"] if s.get("codec_type") == "video"), None)
    a = next((s for s in p["streams"] if s.get("codec_type") == "audio"), None)
    if v is None:
        raise MediaError("No video stream found")
    w, h = int(v["width"]), int(v["height"])
    rotation = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rotation = int(round(float(sd["rotation"])))
    if "rotate" in (v.get("tags") or {}):
        rotation = int(v["tags"]["rotate"])
    if abs(rotation) % 180 == 90:
        w, h = h, w
    duration = float(p["format"].get("duration") or v.get("duration") or 0.0)
    return {
        "width": w, "height": h, "rotation": rotation,
        "fps": round(_rate(v.get("avg_frame_rate")) or _rate(v.get("r_frame_rate")), 3),
        "vfr": v.get("avg_frame_rate") != v.get("r_frame_rate"),
        "duration_s": duration,
        "video_codec": v.get("codec_name"), "pix_fmt": v.get("pix_fmt"),
        "color_transfer": v.get("color_transfer"),
        "has_audio": a is not None,
        "audio_codec": a.get("codec_name") if a else None,
        "audio_sr": int(a["sample_rate"]) if a and a.get("sample_rate") else None,
        "audio_channels": a.get("channels") if a else None,
        "size_bytes": int(p["format"].get("size", 0)),
    }


def extract_audio_wav(src: Path, dst: Path, sr: int, mono: bool = True) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [_require("ffmpeg"), "-y", "-v", "error", "-i", str(src), "-vn", "-map", "0:a:0"]
    if mono:
        cmd += ["-ac", "1"]
    cmd += ["-ar", str(sr), "-c:a", "pcm_s16le", str(dst)]
    run(cmd)


def read_gray_frames(src: Path, fps: float, width: int, height: int, pre: str | None = None):
    """Yield (index, HxW uint8 gray frame) decoded by ffmpeg (handles rotation, HEVC, VFR).

    pre: filters applied first, e.g. hdr.sdr_filter() so brightness is measured on the SDR picture."""
    import numpy as np
    cmd = [_require("ffmpeg"), "-v", "error", "-i", str(src), "-map", "0:v:0",
           "-vf", f"fps={fps}," + (f"{pre}," if pre else "") + f"scale={width}:{height},format=gray", "-f", "rawvideo", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    frame_bytes = width * height
    i = 0
    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            yield i, np.frombuffer(buf, dtype=np.uint8).reshape(height, width)
            i += 1
    finally:
        proc.stdout.close()
        err = proc.stderr.read().decode(errors="replace")
        proc.wait()
        if proc.returncode not in (0, None) and i == 0:
            raise MediaError(f"Frame decode failed: {err[-800:]}")


def extract_frame(src: Path, t: float, dst: Path, width: int = 512) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    run([_require("ffmpeg"), "-y", "-v", "error", "-ss", f"{max(t, 0):.3f}", "-i", str(src),
         "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "3", str(dst)])


def cut_clip(src: Path, dst: Path, start: float, end: float, declick_ms: float = 8.0) -> None:
    """Frame-accurate cut to a high-quality mezzanine (.mov: H.264 CRF 14 + 24-bit PCM).

    Re-encoding (not stream copy) is required for frame accuracy; CRF 14 is visually transparent so
    VULCAN still gets near-source quality. Only a few-millisecond de-click fade is applied to the audio.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    dur = end - start
    d = declick_ms / 1000.0
    af = f"afade=t=in:st=0:d={d:.3f},afade=t=out:st={max(dur - d, 0):.3f}:d={d:.3f}"
    run([_require("ffmpeg"), "-y", "-v", "error",
         "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{dur:.3f}",
         "-map", "0:v:0", "-map", "0:a:0",
         "-c:v", "libx264", "-crf", "14", "-preset", "medium",
         "-c:a", "pcm_s24le", "-af", af,
         "-map_metadata", "0", str(dst)])


def max_volume_db(src: Path) -> float:
    proc = subprocess.run([_require("ffmpeg"), "-v", "info", "-i", str(src), "-map", "0:a:0",
                           "-af", "volumedetect", "-f", "null", "-"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    m = re.search(r"max_volume:\s*(-?[\d.]+|-inf) dB", proc.stderr.decode(errors="replace"))
    if not m or m.group(1) == "-inf":
        return float("-inf")
    return float(m.group(1))
