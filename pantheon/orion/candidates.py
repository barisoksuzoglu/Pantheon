"""Candidate generation: turn feature timelines into scored, musically-cut windows.

Pipeline:
  1. Resample all features onto a 0.1 s grid and build an "interest" curve.
  2. Generate musically sensible cut points: starts just before a note attack (preferably after a gap or at a
     section/beat), ends just before the next attack (preferably after a ringing note, at silence or a section).
  3. Score every start/end pair with 8 s <= duration <= 30 s using cumulative sums (fast).
  4. Non-maximum suppression -> a diverse shortlist; then flag musically similar candidates (repeated riffs).

Padding a window with dull material lowers its mean interest, so the scoring itself discourages
stretching a moment just to reach 30 s.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import librosa
import numpy as np
from scipy import ndimage as ndi

from .audio import AudioAnalysis
from .visual import VisualAnalysis

GRID = 0.1


@dataclass
class Timeline:
    t: np.ndarray
    onset_rate: np.ndarray
    rms_db: np.ndarray
    centroid: np.ndarray
    voiced: np.ndarray
    midi: np.ndarray
    pitch_span: np.ndarray
    events: np.ndarray
    motion: np.ndarray
    sharpness: np.ndarray
    brightness: np.ndarray
    silent: np.ndarray
    interest: np.ndarray

    def to_json(self, step: int = 5) -> dict:
        """Downsampled (0.5 s) timeline for features.json."""
        def r(a, nd=2):
            return [None if not np.isfinite(x) else round(float(x), nd) for x in a[::step]]
        return {"grid_s": GRID * step, "t": r(self.t, 1), "onset_rate": r(self.onset_rate), "rms_db": r(self.rms_db, 1),
                "centroid": r(self.centroid, 0), "voiced": r(self.voiced), "midi": r(self.midi, 1),
                "pitch_span": r(self.pitch_span, 1), "events": r(self.events), "motion": r(self.motion),
                "sharpness": r(self.sharpness, 0), "brightness": r(self.brightness, 0),
                "silent": [bool(x) for x in self.silent[::step]], "interest": r(self.interest)}


@dataclass
class Candidate:
    id: str
    start: float
    end: float
    score: float
    start_q: float
    end_q: float
    stats: dict = field(default_factory=dict)
    start_options: list[dict] = field(default_factory=list)
    end_options: list[dict] = field(default_factory=list)
    similar_to: list[str] = field(default_factory=list)
    adjacent_to: list[str] = field(default_factory=list)
    merged_from: list[str] = field(default_factory=list)
    quality: int = 0
    keyframes: list[str] = field(default_factory=list)
    contact_sheet: str | None = None

    @property
    def duration(self) -> float:
        return self.end - self.start

    def to_json(self) -> dict:
        return {"id": self.id, "start_s": round(self.start, 2), "end_s": round(self.end, 2),
                "duration_s": round(self.duration, 2), "quality": self.quality, "raw_score": round(self.score, 3),
                "start_q": round(self.start_q, 2), "end_q": round(self.end_q, 2), "stats": self.stats,
                "similar_to": self.similar_to, "adjacent_to": self.adjacent_to, "merged_from": self.merged_from,
                "start_options": self.start_options, "end_options": self.end_options,
                "contact_sheet": self.contact_sheet}


def _robust_z(x: np.ndarray) -> np.ndarray:
    finite = x[np.isfinite(x)]
    if finite.size == 0:
        return np.zeros_like(x)
    med = np.median(finite)
    mad = np.median(np.abs(finite - med)) * 1.4826
    scale = mad if mad > 1e-6 else (finite.std() + 1e-6)
    return np.clip(np.nan_to_num((x - med) / scale), -3, 3)


def _interp(t_src, v_src, t_dst, fill=0.0):
    if len(t_src) == 0:
        return np.full_like(t_dst, fill, dtype=float)
    return np.interp(t_dst, t_src, v_src)


def build_timeline(a: AudioAnalysis, v: VisualAnalysis) -> Timeline:
    t = np.arange(0, a.duration_s, GRID)
    n = len(t)

    # onsets per second, centred 1 s window
    counts = np.histogram(a.onsets, bins=np.append(t, t[-1] + GRID))[0].astype(float)
    onset_rate = ndi.uniform_filter1d(counts, size=10, mode="constant") * 10

    rms_db = _interp(a.frame_t, a.rms_db, t)
    centroid = _interp(a.frame_t, a.centroid_hz, t)

    # pitch per grid cell
    idx = np.clip(np.searchsorted(t, a.pitch_t, side="right") - 1, 0, n - 1)
    voiced = np.zeros(n)
    midi = np.full(n, np.nan)
    vm = np.isfinite(a.midi)
    tot = np.bincount(idx, minlength=n).astype(float)
    voiced_counts = np.bincount(idx[vm], minlength=n).astype(float)
    voiced = np.divide(voiced_counts, tot, out=np.zeros(n), where=tot > 0)
    sums = np.bincount(idx[vm], weights=a.midi[vm], minlength=n)
    midi = np.where(voiced_counts > 0, sums / np.maximum(voiced_counts, 1), np.nan)

    # pitch span (10th-90th percentile) in a centred 2 s window
    pitch_span = np.zeros(n)
    half = 10
    for i in range(n):
        w = midi[max(0, i - half): i + half]
        w = w[np.isfinite(w)]
        if w.size >= 4:
            pitch_span[i] = np.percentile(w, 90) - np.percentile(w, 10)

    # expressive events (bends, vibrato), spread over 2 s
    ev = np.zeros(n)
    for e in a.bends + a.vibratos + a.pinches + a.rakes:
        i = int(e["t"] / GRID)
        if 0 <= i < n:
            ev[i] += 1
    events = ndi.uniform_filter1d(ev, size=20, mode="constant") * 20

    motion = _interp(v.t, v.motion, t)
    sharpness = _interp(v.t, v.sharpness, t)
    brightness = _interp(v.t, v.brightness, t)

    silent = rms_db < a.silence_db + 3

    interest = (0.30 * _robust_z(onset_rate)
                + 0.15 * _robust_z(pitch_span)
                + 0.15 * _robust_z(rms_db)
                + 0.10 * _robust_z(centroid)
                + 0.20 * np.minimum(events / 2.0, 1.5)
                + 0.10 * _robust_z(motion))
    interest = np.where(silent, -2.0, interest)
    interest = ndi.uniform_filter1d(interest, size=5, mode="nearest")

    return Timeline(t, onset_rate, rms_db, centroid, voiced, midi, pitch_span, events, motion, sharpness,
                    brightness, silent, interest)


def _near(x: float, arr: np.ndarray, tol: float) -> bool:
    if arr.size == 0:
        return False
    i = np.searchsorted(arr, x)
    return any(abs(arr[j] - x) <= tol for j in (i - 1, i) if 0 <= j < arr.size)


def cut_points(a: AudioAnalysis):
    """Return (starts, start_q, start_bonus, ends, end_q, end_bonus) arrays of musically sensible cut times.

    *_q (0-1) is local cut cleanliness; *_bonus rewards structural alignment (section boundaries, silence) and
    ending on an expressive held note, which a density-driven interest curve would otherwise undervalue.
    """
    on = np.sort(a.onsets)
    secs, beats = np.sort(a.sections), np.sort(a.beats)
    expr = a.bends + a.vibratos + a.pinches
    expr_t = np.sort(np.array([e["t"] for e in expr])) if expr else np.array([])
    starts, sq, sb, ends, eq, eb = [], [], [], [], [], []

    held = sorted(a.held, key=lambda h: h["t"])
    held_t = np.array([h["t"] for h in held])

    def held_end_bonus(e: float) -> float:
        best = 0.0
        lo, hi = np.searchsorted(held_t, [e - 4.0, e - 0.5 + 1e-9]) if held_t.size else (0, 0)
        for h in held[lo:hi]:
            if e - 4.0 <= h["t"] <= e - 0.5 and h["t"] + h["dur"] >= e - 0.35:
                expr = bool(expr_t.size and ((expr_t >= h["t"] - 0.1) & (expr_t <= h["t"] + h["dur"])).any())
                best = max(best, 0.25 + 0.2 * expr)
        return best

    for k, o in enumerate(on):
        s = max(0.0, o - 0.06)
        gap = o - on[k - 1] if k > 0 else 5.0
        at_sec = _near(o, secs, 0.6)
        q = 0.5 * min(gap / 0.6, 1.0) + 0.3 * at_sec + 0.2 * _near(o, beats, 0.07)
        starts.append(s)
        sq.append(q)
        sb.append(0.15 * at_sec)
        if k > 0:
            e = o - 0.04
            ring = o - on[k - 1]
            at_sec = _near(o, secs, 0.6)
            q = 0.5 * min(ring / 0.8, 1.0) + 0.3 * at_sec + 0.2 * _near(o, beats, 0.07)
            ends.append(e)
            eq.append(q)
            eb.append(0.15 * at_sec + held_end_bonus(e))
    for s0, s1 in a.silence:  # end inside silence: let the last note ring out
        if s0 > 1.0:
            e = min(s0 + 0.6, s1)
            ends.append(e)
            eq.append(1.0)
            eb.append(0.15 + held_end_bonus(s0))
    ends.append(a.duration_s - 0.05)
    eq.append(0.6)
    eb.append(0.0)
    order = np.argsort(ends)
    return (np.array(starts), np.array(sq), np.array(sb),
            np.array(ends)[order], np.array(eq)[order], np.array(eb)[order])


def _note_name(m: float | None) -> str | None:
    return None if m is None or not np.isfinite(m) else librosa.midi_to_note(int(round(m)))


def window_stats(tl: Timeline, a: AudioAnalysis, start: float, end: float) -> dict:
    i0, i1 = int(start / GRID), max(int(start / GRID) + 1, int(end / GRID))
    sl = slice(i0, i1)
    mid = tl.midi[sl]
    mid = mid[np.isfinite(mid)]
    span = float(np.percentile(mid, 95) - np.percentile(mid, 5)) if mid.size >= 4 else 0.0
    n_on = int(((a.onsets >= start) & (a.onsets < end)).sum())
    dur = end - start
    rms = tl.rms_db[sl][~tl.silent[sl]] if (~tl.silent[sl]).any() else tl.rms_db[sl]
    third = max(1, (i1 - i0) // 3)
    climax = float(tl.interest[i1 - third:i1].mean() - tl.interest[i0:i0 + third].mean())
    inside = lambda evs: [e for e in evs if start <= e["t"] < end]
    return {
        "notes_per_s": round(n_on / dur, 2),
        "peak_notes_per_s": round(float(tl.onset_rate[sl].max()), 1),
        "pitch_span_st": round(span, 1),
        "median_note": _note_name(float(np.median(mid)) if mid.size else None),
        "highest_note": _note_name(float(np.percentile(mid, 98)) if mid.size else None),
        "voiced_ratio": round(float(tl.voiced[sl].mean()), 2),
        "bends": len(inside(a.bends)),
        "bend_times": [e["t"] for e in inside(a.bends)][:8],
        "vibrato_notes": len(inside(a.vibratos)),
        "vibrato_times": [e["t"] for e in inside(a.vibratos)][:8],
        "pinch_harmonics": len(inside(a.pinches)),
        "pinch_times": [e["t"] for e in inside(a.pinches)][:8],
        "rakes": len(inside(a.rakes)),
        "held_notes": len(inside(a.held)),
        "loudness_db": round(float(np.median(rms)), 1),
        "dynamic_range_db": round(float(np.percentile(rms, 95) - np.percentile(rms, 5)), 1),
        "climax": round(climax, 2),
        "melodic_rise_st": (None if (mr := melodic_rise(tl, i0, i1)) is None else round(mr, 1)),
        "motion": round(float(tl.motion[sl].mean()), 2),
        "sharpness": round(float(tl.sharpness[sl].mean()), 0),
        "brightness": round(float(tl.brightness[sl].mean()), 0),
        "silence_ratio": round(float(tl.silent[sl].mean()), 2),
        "interest_mean": round(float(tl.interest[sl].mean()), 2),
        "notes_per_s_curve": [round(float(x), 1) for x in tl.onset_rate[sl][::10]],
        "loudness_curve_db": [round(float(x)) for x in tl.rms_db[sl][::10]],
    }


MELODY_W = 0.10  # review round 2: best fit to ratings; 0.15+ split a solo in the synthetic test


def melodic_rise(tl: Timeline, i0: int, i1: int) -> float | None:
    third = max(1, (i1 - i0) // 3)
    f, l = tl.midi[i0:i0 + third], tl.midi[i1 - third:i1]
    f, l = f[np.isfinite(f)], l[np.isfinite(l)]
    if f.size < 0.15 * third or l.size < 0.15 * third:
        return None
    return float(np.mean(l) - np.mean(f))


def generate(tl: Timeline, a: AudioAnalysis, *, min_s: float, max_s: float, max_candidates: int):
    starts, sq, sb, ends, eq, eb = cut_points(a)
    if len(starts) == 0 or len(ends) == 0:
        return [], {}

    C = np.concatenate([[0.0], np.cumsum(tl.interest)])
    S = np.concatenate([[0.0], np.cumsum(tl.silent.astype(float))])
    sharp_floor = np.percentile(tl.sharpness, 20) * 0.5
    bad = ((tl.brightness < 25) | (tl.sharpness < sharp_floor)).astype(float)
    B = np.concatenate([[0.0], np.cumsum(bad)])
    # Melodic build: how far the line climbs from the first third to the last third (semitones).
    # Review feedback: "melody building" clips were liked most; a rising register was the one audio feature
    # that separated liked from disliked clips.
    vm = np.isfinite(tl.midi)
    PM = np.concatenate([[0.0], np.cumsum(np.where(vm, tl.midi, 0.0))])
    PV = np.concatenate([[0.0], np.cumsum(vm.astype(float))])
    n = len(tl.t)

    def gi(x):
        return np.clip((np.asarray(x) / GRID).astype(int), 0, n)

    R_score, R_s, R_e, R_qs, R_qe = [], [], [], [], []
    for s, qs, bs in zip(starts, sq, sb):
        lo, hi = np.searchsorted(ends, [s + min_s, s + max_s], side="left")
        hi = min(hi, len(ends))
        if hi <= lo:
            continue
        e, qe, be = ends[lo:hi], eq[lo:hi], eb[lo:hi]
        i0, i1 = gi(s), gi(e)
        L = np.maximum(i1 - i0, 1)
        mean_i = (C[i1] - C[i0]) / L
        third = np.maximum(L // 3, 1)
        climax = (C[i1] - C[i1 - third]) / third - (C[i0 + third] - C[i0]) / third
        sil = (S[i1] - S[i0]) / L
        badf = (B[i1] - B[i0]) / L
        v_first, v_last = PV[i0 + third] - PV[i0], PV[i1] - PV[i1 - third]
        ok = (v_first >= 0.15 * third) & (v_last >= 0.15 * third)     # enough pitched frames to trust it
        rise = np.where(ok, (PM[i1] - PM[i1 - third]) / np.maximum(v_last, 1)
                        - (PM[i0 + third] - PM[i0]) / np.maximum(v_first, 1), 0.0)
        dur = e - s
        score = (mean_i + 0.40 * np.clip(climax, -1, 1) + 0.35 * qs + 0.35 * qe + bs + be
                 + 0.15 * np.log(dur / min_s) - 1.5 * sil - 0.5 * badf
                 + MELODY_W * np.clip(rise / 7.0, -0.5, 1.0))
        R_score.append(score); R_e.append(e); R_qe.append(qe)
        R_s.append(np.full(len(e), s)); R_qs.append(np.full(len(e), qs))
    if not R_score:
        return [], {}
    score, ws, we = np.concatenate(R_score), np.concatenate(R_s), np.concatenate(R_e)
    wqs, wqe = np.concatenate(R_qs), np.concatenate(R_qe)
    dist = {"windows_scored": int(len(score)), "p10": float(np.percentile(score, 10)),
            "median": float(np.median(score)), "max": float(score.max())}

    # Non-maximum suppression for a diverse shortlist
    picked: list[Candidate] = []
    for k in np.argsort(-score):
        s, e = float(ws[k]), float(we[k])
        if any(max(0.0, min(e, c.end) - max(s, c.start)) / min(e - s, c.duration) > 0.35 for c in picked):
            continue
        picked.append(Candidate(id=f"c{len(picked) + 1:02d}", start=s, end=e, score=float(score[k]),
                                start_q=float(wqs[k]), end_q=float(wqe[k])))
        if len(picked) >= max_candidates:
            break

    # Back-to-back candidates usually mean one continuous passage was cut in two. Offer the best single window
    # that spans the junction as an extra candidate, so the selector can show the passage unbroken.
    by_time = sorted(picked, key=lambda c: c.start)
    for c1, c2 in zip(by_time, by_time[1:]):
        if c2.start - c1.end > 1.0:
            continue
        c1.adjacent_to.append(c2.id)
        c2.adjacent_to.append(c1.id)
        j = (c1.end + c2.start) / 2
        m = (ws >= c1.start - 0.01) & (we <= c2.end + 0.01) & (ws <= j - 3) & (we >= j + 3)
        if not m.any():
            continue
        k = int(np.flatnonzero(m)[np.argmax(score[m])])
        mc = Candidate(id=f"c{len(picked) + 1:02d}", start=float(ws[k]), end=float(we[k]), score=float(score[k]),
                       start_q=float(wqs[k]), end_q=float(wqe[k]), merged_from=[c1.id, c2.id])
        picked.append(mc)

    span = max(dist["max"] - dist["p10"], 1e-6)
    for c in picked:
        c.quality = int(np.clip(round(100 * (c.score - dist["p10"]) / span), 0, 100))
        c.stats = window_stats(tl, a, c.start, c.end)
        c.start_options = _options(starts, sq, c.start, c.end, min_s, max_s, is_start=True)
        c.end_options = _options(ends, eq, c.start, c.end, min_s, max_s, is_start=False)

    _flag_similar(picked, a)
    picked.sort(key=lambda c: c.start)
    return picked, dist


def _options(points, q, s, e, min_s, max_s, *, is_start: bool, radius: float = 4.0, k: int = 6):
    """Alternative cut points near the current one, so the reviewer can trim without making bad cuts."""
    ref = s if is_start else e
    out = []
    for p, qq in zip(points, q):
        if abs(p - ref) > radius:
            continue
        dur = (e - p) if is_start else (p - s)
        if min_s <= dur <= max_s:
            out.append({"t": round(float(p), 2), "q": round(float(qq), 2)})
    out.sort(key=lambda o: (-o["q"], abs(o["t"] - ref)))
    best = out[:k]
    if not any(abs(o["t"] - ref) < 0.01 for o in best):
        best.append({"t": round(ref, 2), "q": None})
    return sorted(best, key=lambda o: o["t"])


SIM_MIN = 0.85      # aligned harmony must match this closely ...
SIM_LIFT = 0.10     # ... and clearly better than the two windows' average cross-match (same-key baseline)


def _chroma_seq(a: AudioAnalysis, c: Candidate) -> np.ndarray:
    m = (a.chroma_t >= c.start) & (a.chroma_t < c.end)
    X = np.nan_to_num(a.chroma[:, m].astype(np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    return X / (np.linalg.norm(X, axis=0, keepdims=True) + 1e-9)


def sequence_similarity(X: np.ndarray, Y: np.ndarray, min_frac: float = 0.6) -> tuple[float, float]:
    """Best mean frame-to-frame harmony match over any time alignment, and the unaligned baseline.

    Comparing *sequences* (not average chroma) separates "the same riff played again" from
    "different playing in the same key", which share an average harmony profile.
    """
    if X.shape[1] < 6 or Y.shape[1] < 6:
        return 0.0, 0.0
    # numpy 2.x on macOS Accelerate raises spurious divide/overflow/invalid warnings in matmul even for finite
    # inputs with correct results (checked against an elementwise product). Silence them here, and still never let
    # a non-finite value reach a score: columns are unit-norm and non-negative, so valid matches lie in [0, 1].
    with np.errstate(all="ignore"):
        M = np.nan_to_num(np.asarray(X, dtype=np.float64).T @ np.asarray(Y, dtype=np.float64),
                          nan=0.0, posinf=0.0, neginf=0.0)
    M = np.clip(M, 0.0, 1.0)
    need = max(6, int(min_frac * min(M.shape)))
    best = 0.0
    for off in range(-(M.shape[0] - need), M.shape[1] - need + 1):
        d = np.diagonal(M, offset=off)
        if len(d) >= need:
            best = max(best, float(d.mean()))
    return best, float(M.mean())


def _flag_similar(cands: list[Candidate], a: AudioAnalysis) -> None:
    """Mark candidates that are likely the same musical idea (e.g. a riff repeated later)."""
    if a.chroma is None or len(cands) < 2:
        return
    seqs = {c.id: _chroma_seq(a, c) for c in cands}
    for i, c1 in enumerate(cands):
        for c2 in cands[i + 1:]:
            if max(0.0, min(c1.end, c2.end) - max(c1.start, c2.start)) > 0:
                continue  # overlapping windows are handled by the overlap rules, not as "repeats"
            best, base = sequence_similarity(seqs[c1.id], seqs[c2.id])
            c1.stats.setdefault("similarity", {})[c2.id] = [round(best, 3), round(base, 3)]
            c2.stats.setdefault("similarity", {})[c1.id] = [round(best, 3), round(base, 3)]
            if best >= SIM_MIN and best - base >= SIM_LIFT:
                c1.similar_to.append(c2.id)
                c2.similar_to.append(c1.id)
