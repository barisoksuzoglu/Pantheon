"""Audio analysis: measurable musical features of the performance.

Everything here is deterministic DSP. These numbers are what ORION (and Claude) reason about; Claude itself
does not receive the audio. Pitch tracking (pYIN) is monophonic: it is reliable on single-note lines (solos,
riffs, bends, vibrato) and simply reports "unvoiced" on dense chords, which is fine for our purposes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import librosa
import numpy as np
from scipy import ndimage as ndi

ANALYSIS_VERSION = 4  # bump when analysis output changes, to invalidate per-job caches
HOP = 512
PITCH_SR = 11025
PITCH_HOP = 256


@dataclass
class AudioAnalysis:
    duration_s: float
    sr: int
    frame_t: np.ndarray            # times of RMS/centroid frames
    rms_db: np.ndarray
    centroid_hz: np.ndarray
    onsets: np.ndarray             # onset times (s), noise-gated
    beats: np.ndarray
    tempo_bpm: float
    pitch_t: np.ndarray
    midi: np.ndarray               # NaN where unvoiced
    sections: np.ndarray           # section boundary times (s)
    silence: list[tuple[float, float]]
    silence_db: float
    bends: list[dict] = field(default_factory=list)
    vibratos: list[dict] = field(default_factory=list)
    held: list[dict] = field(default_factory=list)
    pinches: list[dict] = field(default_factory=list)   # pinch harmonics (squeals)
    rakes: list[dict] = field(default_factory=list)     # not detected yet: needs labelled examples to calibrate
    chroma_t: np.ndarray | None = None
    chroma: np.ndarray | None = None   # 12 x n, for duplicate detection


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """Contiguous True runs as [start, end) index pairs."""
    m = np.concatenate([[False], mask.astype(bool), [False]])
    d = np.diff(m.astype(int))
    return list(zip(np.where(d == 1)[0], np.where(d == -1)[0]))


def _silence_regions(t: np.ndarray, rms_db: np.ndarray, thresh: float, min_len: float = 0.3):
    out = []
    for a, b in _runs(rms_db < thresh):
        t0, t1 = float(t[a]), float(t[min(b, len(t) - 1)])
        if t1 - t0 >= min_len:
            out.append((t0, t1))
    return out


def _pitch_events(t: np.ndarray, midi: np.ndarray, onsets: np.ndarray):
    """Heuristic detection of bends, vibrato and held notes from the pitch track.

    - Note segments: voiced runs split at onsets and at abrupt pitch steps (> 0.6 st in one frame = fret change).
    - Bend: a gradual monotonic glide >= 0.75 st over >= ~70 ms inside one note (2-30 st/s).
    - Vibrato: periodic pitch modulation at 3.5-9 Hz, 0.2-2.5 st peak-to-peak, on notes >= 0.35 s.
    - Held note: a single note sustained >= 0.8 s.
    """
    dt = float(t[1] - t[0])
    voiced = np.isfinite(midi)
    bends, vibs, held = [], [], []
    onset_idx = set(np.searchsorted(t, onsets).tolist())

    for a, b in _runs(voiced):
        if (b - a) * dt < 0.12:
            continue
        m = ndi.median_filter(midi[a:b], size=3, mode="nearest")
        # split into notes
        cuts = [0]
        steps = np.abs(np.diff(m))
        for i in range(1, b - a):
            if steps[i - 1] > 0.6 or (a + i) in onset_idx:
                cuts.append(i)
        cuts.append(b - a)
        for s, e in zip(cuts[:-1], cuts[1:]):
            n = e - s
            if n * dt < 0.12:
                continue
            seg = m[s:e]
            t0 = float(t[a + s])
            dur = n * dt
            if dur >= 0.8:
                held.append({"t": round(t0, 2), "dur": round(dur, 2), "midi": float(np.median(seg))})
            # bends: a gradual upward glide that is then HELD at the new pitch. The hold requirement rejects
            # pitch-tracker smear between two picked notes (the 93 ms analysis window blurs note changes).
            d = np.diff(seg)
            hold = max(3, int(round(0.06 / dt)))
            lead = max(1, int(round(0.03 / dt)))
            i = lead
            while i < len(d):
                j = i
                total = 0.0
                while j < len(d) and 0.04 <= d[j] <= 0.6:
                    total += d[j]
                    j += 1
                if (j - i) >= 3 and total >= 0.75 and j + hold <= len(seg):
                    plateau = seg[j: j + hold]
                    if np.all(np.abs(plateau - seg[j]) <= 0.5):
                        bends.append({"t": round(float(t[a + s + i]), 2), "semitones": round(float(total), 2),
                                      "held_s": round(float((len(seg) - j) * dt), 2)})
                    i = j
                else:
                    i += 1
            # vibrato
            if dur >= 0.35:
                k = max(3, int(round(0.25 / dt)))
                core = seg[int(0.08 / dt):] if n > int(0.08 / dt) + 8 else seg
                trend = ndi.uniform_filter1d(core, size=k, mode="nearest")
                det = core - trend
                zc = np.where(np.diff(np.sign(det)) != 0)[0]
                span = len(core) * dt
                if len(zc) >= 4 and span > 0:
                    freq = len(zc) / 2 / span
                    ptp = float(np.percentile(det, 95) - np.percentile(det, 5))
                    gaps = np.diff(zc)
                    regular = gaps.std() / max(gaps.mean(), 1e-6) < 0.6
                    if 3.5 <= freq <= 9 and 0.2 <= ptp <= 2.5 and regular:
                        vibs.append({"t": round(t0, 2), "dur": round(dur, 2), "rate_hz": round(freq, 1),
                                     "depth_st": round(ptp, 2)})
    return bends, vibs, held


def detect_pinch_harmonics(y: np.ndarray, sr: int, silence_db: float, chunk_s: float = 60.0) -> list[dict]:
    """Pinch harmonics: one isolated high partial (1-6 kHz) that towers over everything below 1 kHz.

    On a distorted guitar the strongest high partial normally sits a few dB *below* the strongest low partial;
    during a pinch-harmonic squeal a single high partial is >= 24 dB *above* it, sustained and at a stable
    pitch (vibrato allowed). Thresholds were checked against spectrograms of real takes: weaker "dominance"
    values were ordinary bright notes, so the bar is deliberately strict.
    """
    hop, nfft = 512, 2048
    f = librosa.fft_frequencies(sr=sr, n_fft=nfft)
    hf, lf = (f >= 1000) & (f <= 6000), (f >= 70) & (f < 1000)
    dt = hop / sr
    events = []
    step = int(chunk_s * sr)
    for c0 in range(0, len(y), step):
        seg = y[c0:c0 + step]
        if len(seg) < nfft:
            continue
        S = np.abs(librosa.stft(seg, n_fft=nfft, hop_length=hop))
        D = 20 * np.log10(S + 1e-9)
        level = 20 * np.log10(np.sqrt(np.mean(S ** 2, axis=0)) + 1e-9)
        p_hf, m_hf, p_lf = D[hf].max(0), np.median(D[hf], 0), D[lf].max(0)
        f_hf = f[hf][D[hf].argmax(0)]
        dom, tonal = p_hf - p_lf, p_hf - m_hf
        loud = level > np.percentile(level, 10)
        for a, b in _runs((dom >= 24) & (tonal >= 45) & loud):
            if (b - a) * dt < 0.12:
                continue
            fr = f_hf[a:b]
            med = float(np.median(fr))
            if np.mean(np.abs(fr - med) / med < 0.08) < 0.7:  # must hold one pitch (vibrato ok)
                continue
            if med < 1500:  # below this it is more likely a very high fretted note than a pinch squeal
                continue
            t0 = c0 / sr + a * dt
            ev = {"t": round(t0, 2), "dur": round((b - a) * dt, 2), "hz": round(med),
                  "dominance_db": round(float(dom[a:b].mean()), 1)}
            if events and t0 - (events[-1]["t"] + events[-1]["dur"]) < 0.3:   # same squeal, split by a dip
                last = events[-1]
                last["dur"] = round(t0 + ev["dur"] - last["t"], 2)
                last["dominance_db"] = max(last["dominance_db"], ev["dominance_db"])
            else:
                events.append(ev)
    return events


def analyze_audio(wav_path: Path, sr: int = 22050, log=print) -> AudioAnalysis:
    y, sr = librosa.load(str(wav_path), sr=sr, mono=True)
    duration = len(y) / sr

    log("  · loudness / brightness / onsets")
    rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=HOP)[0]
    rms_db = 20 * np.log10(np.maximum(rms, 1e-6))
    frame_t = librosa.frames_to_time(np.arange(len(rms)), sr=sr, hop_length=HOP)
    centroid = librosa.feature.spectral_centroid(y=y, sr=sr, hop_length=HOP)[0]

    # Silence threshold relative to the recording, with an absolute floor.
    active_level = np.percentile(rms_db, 90)
    silence_db = max(min(active_level - 30.0, -45.0), -70.0)
    silence = _silence_regions(frame_t, rms_db, silence_db)

    onset_env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=HOP)
    onsets = librosa.onset.onset_detect(onset_envelope=onset_env, sr=sr, hop_length=HOP,
                                        units="time", backtrack=True)
    # noise gate: drop onsets whose following 80 ms is below the silence threshold
    keep = []
    for o in onsets:
        i0, i1 = np.searchsorted(frame_t, [o, o + 0.08])
        if i1 > i0 and rms_db[i0:i1].max() > silence_db + 6:
            keep.append(o)
    onsets = np.array(keep)

    tempo, beats = librosa.beat.beat_track(onset_envelope=onset_env, sr=sr, hop_length=HOP, units="time")
    tempo = float(np.atleast_1d(tempo)[0])

    log("  · pitch tracking (pYIN)")
    y_p = librosa.resample(y, orig_sr=sr, target_sr=PITCH_SR)
    # pYIN memory grows with length (states x frames), so long recordings are tracked in 2-minute chunks.
    chunk = 120 * PITCH_SR // PITCH_HOP * PITCH_HOP
    f0_parts, v_parts = [], []
    for c0 in range(0, len(y_p), chunk):
        seg = y_p[c0:c0 + chunk]
        if len(seg) < 2048:
            n = int(np.ceil(len(seg) / PITCH_HOP))
            f0_parts.append(np.full(n, np.nan)); v_parts.append(np.zeros(n, bool))
            continue
        f, v, _ = librosa.pyin(seg, fmin=70.0, fmax=1400.0, sr=PITCH_SR, frame_length=1024,
                               hop_length=PITCH_HOP, center=True)
        n = int(np.ceil(len(seg) / PITCH_HOP))  # drop the trailing centred frame so chunks tile exactly
        f0_parts.append(f[:n]); v_parts.append(v[:n])
    f0, voiced_flag = np.concatenate(f0_parts), np.concatenate(v_parts)
    pitch_t = np.arange(len(f0)) * PITCH_HOP / PITCH_SR
    midi = np.where(voiced_flag & np.isfinite(f0), librosa.hz_to_midi(np.nan_to_num(f0, nan=1.0)), np.nan)

    log("  · bends / vibrato / held notes")
    bends, vibs, held = _pitch_events(pitch_t, midi, onsets)

    log("  · pinch harmonics")
    pinches = detect_pinch_harmonics(y, sr, silence_db)

    log("  · structure (sections)")
    chroma = librosa.feature.chroma_stft(y=y, sr=sr, hop_length=HOP)
    mfcc = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=13, hop_length=HOP)
    block = max(1, int(round(0.5 * sr / HOP)))
    idx = np.arange(0, chroma.shape[1], block)
    feats = np.vstack([librosa.util.sync(chroma, idx), librosa.util.sync(mfcc, idx)])
    feats = (feats - feats.mean(axis=1, keepdims=True)) / (feats.std(axis=1, keepdims=True) + 1e-6)
    k = int(np.clip(round(duration / 12.0), 2, 150))
    k = min(k, feats.shape[1] - 1) if feats.shape[1] > 2 else 1
    if k >= 2:
        bounds = librosa.segment.agglomerative(feats, k)
        sections = librosa.frames_to_time(idx[np.clip(bounds, 0, len(idx) - 1)], sr=sr, hop_length=HOP)
    else:
        sections = np.array([0.0])
    chroma_sync = librosa.util.sync(chroma, idx)
    chroma_t = librosa.frames_to_time(idx[: chroma_sync.shape[1]], sr=sr, hop_length=HOP)

    return AudioAnalysis(
        duration_s=duration, sr=sr, frame_t=frame_t, rms_db=rms_db, centroid_hz=centroid,
        onsets=onsets, beats=np.asarray(beats), tempo_bpm=tempo, pitch_t=pitch_t, midi=midi,
        sections=np.unique(np.round(sections, 2)), silence=silence, silence_db=float(silence_db),
        bends=bends, vibratos=vibs, held=held, pinches=pinches, chroma_t=chroma_t, chroma=chroma_sync,
    )
