"""Stand-ins for agents the guitarist switched off for a job.

A skipped agent still leaves a contract-valid output file, so the agents after it work unchanged:
- ORION off  -> `10_orion/orion_output.json` with the whole video (or the guitarist's own time ranges) as clips,
                cut to the same mezzanine format ORION uses. selector = "manual".
- VULCAN off -> `20_vulcan/vulcan_output.json` whose clips are the cuts made platform-compatible
                (H.264/AAC mp4, original framing, no loudness, colour or framing changes). settings.passthrough.
Owned by the HUB session.
"""
from __future__ import annotations

import shutil

from . import hdr, media
from .config import Config
from .jobs import Job, job_options, write_json
from .models import ClipFeatures, OrionClip, OrionOutput, VulcanClip, VulcanOutput


def _mmss(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def orion(job: Job, cfg: Config, log=print) -> dict:
    opts = job_options(job)
    src = job.source
    info = job.state["source"]
    dur = float(info["duration_s"])
    ranges = opts["clips"] or [[0.0, dur]]
    out = job.path("10_orion")
    shutil.rmtree(out, ignore_errors=True)
    clips = []
    log(f"ORION skipped: using {'your ' + str(len(ranges)) + ' time range(s)' if opts['clips'] else 'the whole video'}")
    for n, (s, e) in enumerate(ranges, start=1):
        e = min(e, dur)
        clip_id = f"clip_{n:02d}"
        dst = out / "clips" / f"{clip_id}.mov"
        media.cut_clip(src, dst, s, e, declick_ms=cfg.orion.declick_ms)
        real = media.video_info(media.probe(dst))["duration_s"]
        title = f"Clip {n} ({_mmss(s)}–{_mmss(e)})" if opts["clips"] else "Full take"
        clips.append(OrionClip(
            clip_id=clip_id, candidate_id=f"manual_{n}", file=str(dst.relative_to(job.root)),
            start_s=round(s, 2), end_s=round(e, 2), duration_s=round(real, 2), title=title,
            description="Chosen by you (ORION was switched off).", techniques=[], score=0,
            why_selected="your own time range" if opts["clips"] else "ORION off: whole video",
            features=ClipFeatures(notes_per_s=0, peak_notes_per_s=0, pitch_span_st=0, median_note=None,
                                  voiced_ratio=0, bends=0, vibrato_notes=0, held_notes=0, loudness_db=0,
                                  dynamic_range_db=0, climax=0, motion=0, sharpness=0, brightness=0,
                                  silence_ratio=0),
            qc={"passed": True, "issues": [], "duration_s": real}))
        log(f"  ✓ {clip_id}: {s:.2f}–{e:.2f}s ({real:.1f}s)")
    result = OrionOutput(
        job_id=job.id,
        source={"path": info["path"], "sha256": info["sha256"], "duration_s": dur,
                "width": info.get("width"), "height": info.get("height"), "fps": info.get("fps")},
        selector="manual", overall_assessment="ORION was switched off for this job; nothing was analysed.",
        clips=clips, rejected=[],
        warnings=[] if opts["clips"] else ["ORION off: the whole video is used as one clip."])
    write_json(out / "orion_output.json", result.model_dump())
    (out / "report.md").write_text(
        "# ORION (switched off)\n\nNo analysis was done. Clips used:\n\n"
        + "\n".join(f"- **{c.clip_id}** {c.start_s:.1f}–{c.end_s:.1f}s ({c.duration_s:.1f}s) — {c.title}" for c in clips)
        + "\n")
    return {"output": str((out / "orion_output.json").relative_to(job.root)), "clips": len(clips),
            "passthrough": True, "warnings": result.warnings}


def vulcan(job: Job, cfg: Config, log=print) -> dict:
    orion_out = OrionOutput.model_validate_json(job.path("10_orion", "orion_output.json").read_text())
    out = job.path("20_vulcan")
    shutil.rmtree(out, ignore_errors=True)
    (out / "clips").mkdir(parents=True)
    log(f"VULCAN skipped: making {len(orion_out.clips)} clip(s) platform-compatible without any enhancement")
    clips, failed = [], []
    for c in orion_out.clips:
        dst = out / "clips" / f"{c.clip_id}.mp4"
        try:
            to_sdr = hdr.sdr_filter(media.video_info(media.probe(job.root / c.file)))   # HDR: 8-bit mp4 needs SDR
            # Same picture and sound; only the container/codec settings the platforms require.
            media.run([media._require("ffmpeg"), "-y", "-v", "error", "-i", str(job.root / c.file),
                       "-map", "0:v:0", "-map", "0:a:0",
                       "-vf", (f"{to_sdr}," if to_sdr else "") + "scale='if(gt(max(iw,ih),1920),trunc(iw*1920/max(iw,ih)/2)*2,iw)':"
                              "'if(gt(max(iw,ih),1920),trunc(ih*1920/max(iw,ih)/2)*2,ih)',format=yuv420p",
                       "-c:v", "libx264", "-profile:v", "high", "-crf", "17", "-preset", "medium",
                       "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-ac", "2",
                       "-movflags", "+faststart", str(dst)])
            vi = media.video_info(media.probe(dst))
            clips.append(VulcanClip(
                clip_id=c.clip_id, file=str(dst.relative_to(job.root)), source_file=c.file,
                start_s=c.start_s, end_s=c.end_s, duration_s=round(vi["duration_s"], 2), title=c.title,
                audio={"passthrough": True, "decisions": ["VULCAN off: sound unchanged (only re-encoded to AAC)"]},
                video={"passthrough": True, "width": vi["width"], "height": vi["height"],
                       "decisions": ["VULCAN off: picture, colour and framing unchanged"]},
                qc={"passed": True, "passthrough": True, "timing": {"duration_s": vi["duration_s"]}},
                warnings=[] if vi["height"] > vi["width"] else
                ["not vertical: platforms will show it with bars (turn VULCAN on for 9:16)"]))
            log(f"  ✓ {c.clip_id}: {vi['width']}x{vi['height']}, {vi['duration_s']:.1f}s")
        except Exception as e:  # noqa: BLE001
            failed.append({"clip_id": c.clip_id, "error": f"{type(e).__name__}: {e}"})
            log(f"  ✗ {c.clip_id}: {e}")
    result = VulcanOutput(job_id=job.id, settings={"passthrough": True}, clips=clips, failed=failed,
                          warnings=["VULCAN was switched off: no enhancement, original framing."])
    write_json(out / "vulcan_output.json", result.model_dump())
    (out / "report.md").write_text("# VULCAN (switched off)\n\nClips were only re-encoded to H.264/AAC mp4; "
                                   "sound, colour and framing are unchanged.\n")
    if not clips:
        raise RuntimeError("no clip could be converted; see 20_vulcan/vulcan_output.json")
    return {"output": str((out / "vulcan_output.json").relative_to(job.root)), "clips": len(clips),
            "passthrough": True, "warnings": result.warnings}
