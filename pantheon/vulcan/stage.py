"""VULCAN stage runner: for each ORION clip → measure → plan → one ffmpeg encode → QC → contract + report."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from .. import hdr, media
from ..config import Config
from ..jobs import Job, write_json
from ..models import OrionOutput, VulcanClip, VulcanOutput
from . import audio as A
from . import qc as Q
from . import video as V

TOL = 0.05


def _review_ratings(job: Job) -> list[dict]:
    fb = job.path("feedback", "orion_feedback.json")
    return json.loads(fb.read_text()).get("clips", []) if fb.exists() else []


def _clip_approvals(job: Job) -> list[dict]:
    """Clips approved on the Clips page (15_clips/decisions.json). That check comes after the Review ratings and is
    the explicit "post this" decision, so it overrides a 👎. Ignored when the clips stage was skipped."""
    if job.state.get("stages", {}).get("clips", {}).get("status") == "skipped":
        return []
    fp = job.path("15_clips", "decisions.json")
    if not fp.exists():
        return []
    return [d for d in json.loads(fp.read_text()).get("clips", {}).values()
            if d.get("decision") == "approved" and d.get("start_s") is not None and d.get("end_s") is not None]


def _approved(clip, approvals: list[dict]) -> bool:
    return any(abs(d["start_s"] - clip.start_s) <= TOL and abs(d["end_s"] - clip.end_s) <= TOL for d in approvals)


def _rating_for(clip, ratings: list[dict]) -> dict | None:
    """Ratings are matched by time range (clip ids change between ORION runs). Latest-run entries win."""
    hits = [r for r in ratings if r.get("start_s") is not None
            and abs(r["start_s"] - clip.start_s) <= TOL and abs(r["end_s"] - clip.end_s) <= TOL and r.get("rating")]
    hits.sort(key=lambda r: bool(r.get("from_earlier_run")))
    return hits[0] if hits else None


def _encode(src: Path, dst: Path, vgraph: str, achain: str, rate, cfg, duration_s: float) -> None:
    gop = int(round(float(rate) * 2))
    media.run([media._require("ffmpeg"), "-y", "-v", "error", "-i", str(src),
               "-filter_complex", f"{vgraph};[0:a]{achain}[a]", "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-preset", cfg.preset, "-crf", str(cfg.crf),
               "-profile:v", "high", "-level:v", "4.2", "-pix_fmt", "yuv420p", "-g", str(gop), "-bf", "2",
               "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
               "-c:a", "aac", "-b:a", cfg.audio_bitrate, "-ar", "48000", "-ac", "2",
               "-t", f"{duration_s:.3f}",                     # loudnorm rounds the sound up to the next 0.1 s
               "-movflags", "+faststart", "-map_metadata", "-1", str(dst)])


def process_clip(job: Job, clip, out_dir: Path, cfg: Config, log=print) -> VulcanClip:
    vc = cfg.vulcan
    src = job.root / clip.file
    info = media.video_info(media.probe(src))
    to_sdr = hdr.sdr_filter(info)
    w, h = info["width"], info["height"]

    # Audio: measure → corrective filters → loudness analysis after them → linear normalisation
    sig = A.measure_signal(src)
    pre, a_why = A.plan(sig, vc)
    before = A.loudness(src)
    after_pre = A.loudness(src, ",".join(pre) if pre else None)
    achain = A.normalise_chain(pre, after_pre, vc)
    gain = vc.target_lufs - after_pre["i"]
    a_why.append(f"loudness {before['i']:.1f} → {vc.target_lufs} LUFS: one fixed gain change of {gain:+.1f} dB "
                 f"(no compression; dynamics untouched), true peak kept ≤ {vc.true_peak_db} dBTP")

    # Picture: framing, exposure, frame rate
    pic = V.analyse_picture(src, w, h, to_sdr=to_sdr)
    framing = V.plan_framing(w, h, pic, vc)
    eq, eq_why = V.plan_exposure(pic)
    rate = V.output_rate(info["fps"], vc)
    vgraph = V.filter_graph(framing, eq, rate, vc, to_sdr=to_sdr)
    v_why = [framing["why"], eq_why, V.look_filter(vc.look)[1],
             f"{info['fps']:.2f} fps → constant {float(rate):.2f} fps" + (" (source was variable)" if info["vfr"] else "")]
    if to_sdr:
        v_why.insert(0, f"HDR ({hdr.HDR_TRANSFERS[info['color_transfer']]}) converted to standard colour (SDR), which every "
                        "platform shows the same way")
    warnings = []
    if framing["upscale"] > vc.max_upscale:
        warnings.append(f"picture enlarged {framing['upscale']}× to reach {vc.width}×{vc.height}; may look soft")
    if framing["mode"] == "fit":
        warnings.append("shown on a blurred fill instead of cropped (a crop would cut off part of the performance): "
                        "check the framing")
    if sig["clipped_samples"]:
        warnings.append(f"{sig['clipped_samples']} clipped samples in the original recording (can't be repaired)")

    dst = out_dir / f"{clip.clip_id}_9x16.mp4"
    _encode(src, dst, vgraph, achain, rate, vc, info["duration_s"])
    qc, errors, qwarn = Q.check(dst, expected_duration=info["duration_s"], rate=rate, cfg=vc)

    # AAC encoding can push true peak slightly above the limit; retry once with the overshoot taken off.
    if any("true peak" in e for e in errors):
        over = qc["loudness"]["true_peak_db"] - vc.true_peak_db
        retry_cfg = type(vc)(**{**vc.__dict__, "true_peak_db": round(vc.true_peak_db - over - 0.2, 2)})
        achain = A.normalise_chain(pre, after_pre, retry_cfg)
        log(f"    true peak {qc['loudness']['true_peak_db']} dBTP after AAC encode; re-encoding with "
            f"limit {retry_cfg.true_peak_db} dBTP")
        _encode(src, dst, vgraph, achain, rate, vc, info["duration_s"])
        qc, errors, qwarn = Q.check(dst, expected_duration=info["duration_s"], rate=rate, cfg=vc)
        a_why.append(f"limit tightened to {retry_cfg.true_peak_db} dBTP to absorb AAC encoder overshoot")
    if errors:
        raise RuntimeError("QC failed: " + "; ".join(errors))

    return VulcanClip(
        clip_id=clip.clip_id, file=str(dst.relative_to(job.root)), source_file=clip.file,
        start_s=clip.start_s, end_s=clip.end_s, duration_s=qc["timing"]["duration_s"], title=clip.title,
        audio={"before": {"lufs": before["i"], "true_peak_db": before["tp"], "lra": before["lra"], **sig},
               "after": qc["loudness"], "filter_chain": achain, "decisions": a_why},
        video={"source": {"width": w, "height": h, "fps": info["fps"], "vfr": info["vfr"],
                          "hdr": bool(to_sdr),
                          "luma_mean": round(pic["luma_mean"], 1)},
               "framing": framing, "exposure_filter": eq, "look": vc.look, "fps_out": f"{rate.numerator}/{rate.denominator}",
               "filter_graph": vgraph, "decisions": v_why},
        qc=qc, warnings=warnings + qwarn)


def run(job: Job, cfg: Config, log=print) -> dict:
    t0 = time.time()
    vc = cfg.vulcan
    orion = OrionOutput.model_validate_json(job.path("10_orion", "orion_output.json").read_text())
    out = job.path("20_vulcan")
    if out.exists():
        shutil.rmtree(out)
    clips_dir = out / "clips"
    clips_dir.mkdir(parents=True)

    ratings = _review_ratings(job) if vc.skip_review_rejected else []
    approvals = _clip_approvals(job) if ratings else []
    done, skipped, failed, warnings = [], [], [], []
    todo = []
    for c in orion.clips:
        r = _rating_for(c, ratings)
        if r and r["rating"] == "down" and _approved(c, approvals):
            warnings.append(f"{c.clip_id} was 👎 in Review but you approved it on the Clips page: processed")
            todo.append(c)
        elif r and r["rating"] == "down":
            skipped.append({"clip_id": c.clip_id, "start_s": c.start_s, "end_s": c.end_s,
                            "reason": "you rated it Skip in the ORION review" + (f" ({r['notes']})" if r.get("notes") else "")})
        else:
            todo.append(c)
    log(f"VULCAN: {len(todo)} clip(s) to process" + (f", {len(skipped)} skipped (rated Skip in review)" if skipped else ""))

    for i, c in enumerate(todo, 1):
        log(f"  [{i}/{len(todo)}] {c.clip_id} ({c.duration_s:.1f}s)")
        try:
            vclip = process_clip(job, c, clips_dir, cfg, log=log)
        except Exception as e:  # noqa: BLE001 - one bad clip must not sink the others
            failed.append({"clip_id": c.clip_id, "error": f"{type(e).__name__}: {e}"})
            log(f"    ✗ {type(e).__name__}: {str(e)[:300]}")
            continue
        q = vclip.qc
        log(f"    ✓ {vclip.video['framing']['mode']}, {q['loudness']['lufs']} LUFS / {q['loudness']['true_peak_db']} dBTP, "
            f"A/V {q['timing']['av_diff_ms']} ms, {q['format']['size_mb']} MB"
            + (f"  ⚠ {'; '.join(vclip.warnings)}" if vclip.warnings else ""))
        done.append(vclip)

    if failed:
        warnings.append(f"{len(failed)} clip(s) failed: " + ", ".join(f["clip_id"] for f in failed))
    result = VulcanOutput(job_id=job.id, settings=vc.__dict__.copy(), clips=done, skipped=skipped, failed=failed,
                          warnings=warnings)
    write_json(out / "vulcan_output.json", result.model_dump())
    _report(out / "report.md", result, time.time() - t0)
    if todo and not done:
        raise RuntimeError(f"all {len(todo)} clips failed; see {out / 'vulcan_output.json'}")
    log(f"VULCAN done in {time.time() - t0:.0f}s → {out / 'report.md'}")
    return {"clips": len(done), "skipped": len(skipped), "failed": len(failed),
            "output": str((out / "vulcan_output.json").relative_to(job.root)), "warnings": warnings}


def _report(path: Path, r: VulcanOutput, elapsed: float) -> None:
    s = r.settings
    L = [f"# VULCAN report — {r.job_id}", "",
         f"- Finished: **{len(r.clips)}** · skipped: {len(r.skipped)} · failed: {len(r.failed)} · time {elapsed:.0f}s",
         f"- Target: {s['width']}×{s['height']} H.264 High, AAC {s['audio_bitrate']} 48 kHz, "
         f"{s['target_lufs']} LUFS, ≤ {s['true_peak_db']} dBTP", ""]
    if r.warnings:
        L += ["## Notes", ""] + [f"- {w}" for w in r.warnings] + [""]
    for c in r.clips:
        a, v, q = c.audio, c.video, c.qc
        L += [f"## {c.clip_id} · {c.start_s:.2f}–{c.end_s:.2f}s · {c.title}", "",
              f"- File: `{c.file}` ({q['format']['size_mb']} MB, {q['format']['bitrate_mbps']} Mbps)",
              f"- Loudness: {a['before']['lufs']} → **{a['after']['lufs']} LUFS**, true peak "
              f"{a['before']['true_peak_db']} → **{a['after']['true_peak_db']} dBTP**, LRA {a['before']['lra']} → {a['after']['lra']}",
              f"- Timing: {q['timing']['duration_s']}s (cut was {q['timing']['expected_s']}s), A/V difference "
              f"{q['timing']['av_diff_ms']} ms",
              "- Audio decisions:"] + [f"  - {d}" for d in a["decisions"]] + \
             ["- Picture decisions:"] + [f"  - {d}" for d in v["decisions"]]
        if c.warnings:
            L += ["- ⚠ Needs your eye:"] + [f"  - {w}" for w in c.warnings]
        L.append("")
    if r.skipped:
        L += ["## Skipped", ""] + [f"- {x['clip_id']} ({x['start_s']:.1f}–{x['end_s']:.1f}s): {x['reason']}" for x in r.skipped] + [""]
    if r.failed:
        L += ["## Failed", ""] + [f"- {x['clip_id']}: {x['error']}" for x in r.failed] + [""]
    path.write_text("\n".join(L))
