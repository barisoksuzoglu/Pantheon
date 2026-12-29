"""Audio: measure first, then apply only the corrections the measurements justify.

Nothing here changes the performance: no pitch or time edits, no generative processing, no compression
beyond a true-peak safety limiter. Every decision is recorded with the measurement that triggered it.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import numpy as np

from ..media import _require

SR = 48000


def _decode(path: Path, sr: int = SR) -> np.ndarray:
    """Float32 samples, shape (n, channels)."""
    proc = subprocess.run([_require("ffmpeg"), "-v", "error", "-i", str(path), "-map", "0:a:0",
                           "-f", "f32le", "-acodec", "pcm_f32le", "-ar", str(sr), "-ac", "2", "-"],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return np.frombuffer(proc.stdout, dtype=np.float32).reshape(-1, 2)


def measure_signal(path: Path) -> dict:
    x = _decode(path)
    mono = x.mean(axis=1)
    hop = int(0.05 * SR)
    n = len(mono) // hop
    frames = mono[: n * hop].reshape(n, hop)
    rms_db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-9)
    spec = np.abs(np.fft.rfft(mono[: min(len(mono), SR * 30)] * np.hanning(min(len(mono), SR * 30))))
    f = np.fft.rfftfreq(min(len(mono), SR * 30), 1 / SR)
    total = (spec ** 2).sum() + 1e-12
    lr_corr = float(np.corrcoef(x[:, 0], x[:, 1])[0, 1]) if x[:, 0].std() > 0 and x[:, 1].std() > 0 else 1.0
    sig95 = float(np.percentile(rms_db, 95))
    # Background noise can only be measured where nobody is playing: frames >= 20 dB below the playing level.
    gaps = rms_db[rms_db < sig95 - 20]
    measurable = gaps.size >= 0.03 * rms_db.size
    return {
        "noise_floor_db": round(float(np.median(gaps)), 1) if measurable else None,
        "noise_measurable": bool(measurable),
        "quietest_db": round(float(np.percentile(rms_db, 5)), 1),
        "signal_db": round(float(np.percentile(rms_db, 95)), 1),
        "snr_db": round(float(np.percentile(rms_db, 95) - np.percentile(rms_db, 5)), 1),
        "sub_40hz_ratio": round(float((spec[f < 40] ** 2).sum() / total), 4),
        "dc_offset": round(float(mono.mean()), 5),
        "clipped_samples": int((np.abs(x) >= 0.999).sum()),
        "sample_peak_db": round(float(20 * np.log10(np.abs(x).max() + 1e-9)), 2),
        "channels_identical": bool(lr_corr > 0.999),
    }


def loudness(path: Path, pre_filters: str | None = None) -> dict:
    """EBU R128 measurement via loudnorm's analysis pass (optionally after a filter chain)."""
    af = (pre_filters + "," if pre_filters else "") + "loudnorm=print_format=json"
    proc = subprocess.run([_require("ffmpeg"), "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a:0",
                           "-af", af, "-f", "null", "-"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    txt = proc.stderr.decode(errors="replace")
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", txt, re.S)
    if not m:
        raise RuntimeError(f"loudness measurement failed for {path.name}: {txt[-400:]}")
    d = json.loads(m.group(0))
    return {"i": float(d["input_i"]), "tp": float(d["input_tp"]), "lra": float(d["input_lra"]),
            "thresh": float(d["input_thresh"]), "offset": float(d["target_offset"])}


def plan(sig: dict, cfg) -> tuple[list[str], list[str]]:
    """Corrective filters (before loudness normalisation) + human-readable decisions."""
    filters, why = [], []
    if abs(sig["dc_offset"]) > 0.002:
        filters.append("dcshift=shift=%.5f" % (-sig["dc_offset"]))
        why.append(f"removed DC offset ({sig['dc_offset']:+.4f})")
    # Rumble/handling noise below the guitar's range (low E = 82 Hz, drop-tuned low B ≈ 62 Hz).
    if sig["sub_40hz_ratio"] > 0.005:
        filters.append(f"highpass=f={cfg.highpass_hz}:poles=2")
        why.append(f"high-pass at {cfg.highpass_hz} Hz: {sig['sub_40hz_ratio'] * 100:.1f}% of the energy was "
                   "rumble below the lowest guitar note")
    else:
        why.append("no high-pass (no rumble below 40 Hz)")
    nf = sig["noise_floor_db"]
    if cfg.denoise == "never":
        why.append("no noise reduction (disabled in config)")
    elif not sig["noise_measurable"]:
        why.append("no noise reduction: there are no pauses to measure background noise in "
                   f"(quietest moments are only {sig['snr_db']} dB below the playing), so any noise "
                   "reduction would remove guitar, not noise")
    elif cfg.denoise == "always" or nf > cfg.denoise_floor_db:
        filters.append(f"afftdn=nr={cfg.denoise_nr_db}:nf={max(-80.0, min(-20.0, nf)):.0f}:tn=1")
        why.append(f"gentle hiss reduction ({cfg.denoise_nr_db} dB): background noise in pauses is {nf} dBFS, "
                   f"above {cfg.denoise_floor_db} dBFS")
    else:
        why.append(f"no noise reduction (background noise in pauses is {nf} dBFS, which is fine)")
    if sig["clipped_samples"] > 0:
        why.append(f"WARNING: {sig['clipped_samples']} clipped samples in the recording (can't be undone)")
    return filters, why


def normalise_chain(pre: list[str], meas: dict, cfg) -> str:
    """Two-pass loudnorm in linear mode (a single gain change, no dynamic squashing) + resample back to 48 kHz."""
    ln = (f"loudnorm=I={cfg.target_lufs}:TP={cfg.true_peak_db}:LRA={cfg.max_lra}:linear=true:"
          f"measured_I={meas['i']}:measured_TP={meas['tp']}:measured_LRA={meas['lra']}:"
          f"measured_thresh={meas['thresh']}:offset={meas['offset']}")
    return ",".join(pre + [ln, f"aresample={SR}"])
