"""ORION stage runner: analysis -> candidates -> selection -> extraction -> QC -> contract + report."""
from __future__ import annotations

import pickle
import shutil
import time
from pathlib import Path

import numpy as np

from .. import media
from ..config import Config
from ..jobs import Job, write_json
from ..models import ClipFeatures, OrionClip, OrionOutput, RejectedCandidate, Technique
from . import audio as audio_mod
from . import candidates as cand_mod
from . import selector
from . import visual as visual_mod


def analysis_cache_path(job: Job, cfg: Config) -> Path:
    oc = cfg.orion
    return job.path("cache", f"orion_analysis_v{audio_mod.ANALYSIS_VERSION}_{oc.analysis_sr}_{oc.visual_fps}.pkl")


def load_cached_analysis(job: Job, cfg: Config):
    """(AudioAnalysis, VisualAnalysis) from the per-job cache, or None if ORION hasn't analysed this version."""
    p = analysis_cache_path(job, cfg)
    if not p.exists():
        return None
    with open(p, "rb") as fh:
        return pickle.load(fh)


def run(job: Job, cfg: Config, log=print) -> dict:
    oc = cfg.orion
    out = job.path("10_orion")
    if out.exists():  # re-run: start clean so stale clips never leak into the contract
        shutil.rmtree(out)
    work = out / "work"
    work.mkdir(parents=True)
    src = job.source
    info = job.state["source"]
    t0 = time.time()
    warnings: list[str] = []

    # 1. analysis
    # Analysis is the slow part (minutes for a long take) and depends only on the source + analysis code,
    # so it is cached per job. Bump audio_mod.ANALYSIS_VERSION whenever analysis code changes.
    cache = analysis_cache_path(job, cfg)
    if cache.exists():
        log("ORION 1-2/5 analysis loaded from cache")
        with open(cache, "rb") as fh:
            a, v = pickle.load(fh)
    else:
        log("ORION 1/5 audio analysis")
        wav = work / "analysis.wav"
        media.extract_audio_wav(src, wav, sr=oc.analysis_sr)
        a = audio_mod.analyze_audio(wav, sr=oc.analysis_sr, log=log)
        log("ORION 2/5 visual analysis")
        v = visual_mod.analyze_video(src, info["width"], info["height"], fps=oc.visual_fps)
        cache.parent.mkdir(parents=True, exist_ok=True)
        with open(cache, "wb") as fh:
            pickle.dump((a, v), fh)
    log(f"  → {len(a.onsets)} note onsets, tempo ≈ {a.tempo_bpm:.0f} BPM, {len(a.bends)} bends, "
        f"{len(a.vibratos)} vibrato notes, {len(a.pinches)} pinch harmonics, {len(a.sections) - 1} section boundaries")
    tl = cand_mod.build_timeline(a, v)
    write_json(out / "features.json", {
        "duration_s": a.duration_s, "tempo_bpm": a.tempo_bpm, "silence_db": a.silence_db,
        "onsets": [round(float(x), 3) for x in a.onsets], "sections": a.sections.tolist(),
        "silence": a.silence, "bends": a.bends, "vibratos": a.vibratos, "held_notes": a.held,
        "pinch_harmonics": a.pinches, "rakes": a.rakes,
        "timeline": tl.to_json(),
    })

    # 2. candidates
    log("ORION 3/5 candidate windows")
    # Longer recordings get a longer shortlist (~1 per 90 s, at most 30); the selector still decides how many to keep.
    n_cands = int(min(30, max(oc.max_candidates_for_review, round(a.duration_s / 90))))
    cands, dist = cand_mod.generate(tl, a, min_s=oc.min_clip_s, max_s=oc.max_clip_s, max_candidates=n_cands)
    log(f"  → scored {dist.get('windows_scored', 0)} windows, shortlisted {len(cands)}")
    for c in cands:
        times = [c.start + 0.5, c.start + c.duration / 2, c.end - 0.5]
        kf = visual_mod.contact_sheet(src, times, out / "keyframes" / f"{c.id}_sheet.jpg", out / "keyframes")
        c.keyframes = [str(p.relative_to(job.root)) for p in kf]
        c.contact_sheet = str(out / "keyframes" / f"{c.id}_sheet.jpg")
    write_json(out / "candidates.json", {"distribution": dist, "candidates": [c.to_json() for c in cands]})

    # 3. selection
    log("ORION 4/5 selection")
    context = {
        "duration_s": round(a.duration_s, 1), "tempo_bpm_estimate": round(a.tempo_bpm),
        "video": {k: info[k] for k in ("width", "height", "fps")},
        "recording_medians": {
            "notes_per_s": round(float(np.median(tl.onset_rate)), 2),
            "loudness_db": round(float(np.median(tl.rms_db[~tl.silent])) if (~tl.silent).any() else -99, 1),
        },
        "totals": {"bends": len(a.bends), "vibrato_notes": len(a.vibratos), "held_notes": len(a.held),
                   "pinch_harmonics": len(a.pinches)},
        "detector_notes": "rakes are not detected yet (no calibrated detector); a rake can still be credited from "
                          "the frames if visible",
        "limits": {"min_clip_s": oc.min_clip_s, "max_clip_s": oc.max_clip_s},
    }
    selection, sel_kind, usage = None, "heuristic", None
    if cands and oc.use_llm in ("auto", "always"):
        try:
            selection, usage = selector.select_with_claude(cands, context, model=oc.llm_model,
                                                           effort=oc.llm_effort, log=log)
            sel_kind = "claude"
        except Exception as e:  # noqa: BLE001 - we decide below whether this is fatal
            if oc.use_llm == "always":
                raise
            msg = f"Claude selection unavailable ({type(e).__name__}: {str(e)[:200]}); used heuristic selector."
            warnings.append(msg)
            log("  ! " + msg)
    if selection is None:
        # Safety cap only (never a target): ~1 per 2.5 min of recording, between max_clips and 15.
        cap = int(min(15, max(oc.max_clips, round(a.duration_s / 150))))
        selection = selector.select_heuristic(cands, dist, cap)
    final, rejected, vwarn = selector.validate(selection, cands, min_s=oc.min_clip_s, max_s=oc.max_clip_s)
    warnings += vwarn
    write_json(out / "selection.json", {"selector": sel_kind, "usage": usage,
                                        "raw": selection.model_dump(), "validation_warnings": vwarn})

    # 4. extraction + QC
    log(f"ORION 5/5 extracting {len(final)} clip(s)")
    clips: list[OrionClip] = []
    for n, (c, d, s, e) in enumerate(final, start=1):
        clip_id = f"clip_{n:02d}"
        dst = out / "clips" / f"{clip_id}.mov"
        media.cut_clip(src, dst, s, e, declick_ms=oc.declick_ms)
        qc = _qc(dst, e - s, info["fps"], oc.max_clip_s)
        if not qc["passed"]:
            warnings.append(f"{clip_id}: QC issues {qc['issues']}")
        stats = cand_mod.window_stats(tl, a, s, e)
        clips.append(OrionClip(
            clip_id=clip_id, candidate_id=c.id, file=str(dst.relative_to(job.root)),
            start_s=round(s, 3), end_s=round(e, 3), duration_s=round(e - s, 3),
            title=d.title, description=d.description,
            techniques=[Technique(**t.model_dump()) for t in d.techniques],
            score=int(d.score), why_selected=d.reasoning,
            features=ClipFeatures(**{k: stats[k] for k in ClipFeatures.model_fields}),
            keyframes=c.keyframes, qc=qc))
        log(f"  ✓ {clip_id}: {s:.2f}–{e:.2f}s ({e - s:.1f}s) score {d.score} — {d.title}")

    result = OrionOutput(
        job_id=job.id,
        source={"path": job.state["source"]["path"], "sha256": info["sha256"], "duration_s": info["duration_s"],
                "width": info["width"], "height": info["height"], "fps": info["fps"]},
        selector=sel_kind, selector_model=usage["model"] if usage else None,
        overall_assessment=selection.overall_assessment,
        clips=clips,
        rejected=[RejectedCandidate(candidate_id=c.id, start_s=round(c.start, 2), end_s=round(c.end, 2),
                                    reason=d.reasoning, duplicate_of=d.duplicate_of) for c, d in rejected],
        warnings=warnings,
    )
    write_json(out / "orion_output.json", result.model_dump())
    _report(out / "report.md", result, cands, a, time.time() - t0)
    shutil.rmtree(work, ignore_errors=True)
    log(f"ORION done in {time.time() - t0:.0f}s → {out / 'report.md'}")
    return {"orion_output": str((out / "orion_output.json").relative_to(job.root)),
            "clips": len(clips), "candidates": len(cands), "selector": sel_kind, "warnings": warnings}


def _qc(path: Path, expected: float, fps: float, max_s: float) -> dict:
    issues = []
    info = media.video_info(media.probe(path))
    dur = info["duration_s"]
    tol = 1.5 / fps if fps else 0.06
    if dur > max_s + tol:
        issues.append(f"duration {dur:.3f}s exceeds {max_s}s")
    if abs(dur - expected) > tol + 0.03:
        issues.append(f"duration {dur:.3f}s differs from requested {expected:.3f}s")
    peak = media.max_volume_db(path)
    if peak < -45:
        issues.append(f"audio nearly silent (peak {peak:.1f} dB)")
    return {"passed": not issues, "issues": issues, "duration_s": round(dur, 3), "audio_peak_db": peak}


def _report(path: Path, r: OrionOutput, cands, a, elapsed: float) -> None:
    L = [f"# ORION report — {r.job_id}", "",
         f"- Source duration: {r.source['duration_s']:.1f}s · {r.source['width']}×{r.source['height']} @ {r.source['fps']} fps",
         f"- Selector: **{r.selector}**" + (f" ({r.selector_model})" if r.selector_model else ""),
         f"- Candidates reviewed: {len(cands)} · Clips extracted: **{len(r.clips)}** · Time: {elapsed:.0f}s",
         f"- Detected: {len(a.onsets)} onsets, ~{a.tempo_bpm:.0f} BPM, {len(a.bends)} bends, "
         f"{len(a.vibratos)} vibrato notes, {len(a.pinches)} pinch harmonics, {len(a.held)} held notes "
         "(rake detection not calibrated yet)", "",
         "## Assessment", "", r.overall_assessment, "", "## Selected clips", ""]
    if not r.clips:
        L.append("_None. Nothing in this recording met the quality bar._")
    for c in r.clips:
        f = c.features
        L += [f"### {c.clip_id} · {c.start_s:.2f}–{c.end_s:.2f}s ({c.duration_s:.1f}s) · score {c.score}",
              f"**{c.title}**", "", c.description, "",
              f"- Why: {c.why_selected}",
              f"- Techniques: " + (", ".join(f"{t.name} ({t.confidence:.0%}: {t.evidence})" for t in c.techniques) or "—"),
              f"- Measured: {f.notes_per_s} notes/s (peak {f.peak_notes_per_s}), range {f.pitch_span_st} st around "
              f"{f.median_note}, {f.bends} bends, {f.vibrato_notes} vibrato, {f.pinch_harmonics} pinch harmonics, loudness {f.loudness_db} dB",
              f"- File: `{c.file}` · QC: {'pass' if c.qc.get('passed') else c.qc.get('issues')}",
              f"- Keyframes: " + " ".join(f"![]({Path('..') / k})" for k in c.keyframes[:3]), ""]
    L += ["## Rejected candidates", "", "| id | time | reason |", "|---|---|---|"]
    for x in r.rejected:
        L.append(f"| {x.candidate_id} | {x.start_s:.1f}–{x.end_s:.1f}s | {x.reason.replace('|', '/')} |")
    if r.warnings:
        L += ["", "## Warnings", ""] + [f"- {w}" for w in r.warnings]
    path.write_text("\n".join(L) + "\n")
