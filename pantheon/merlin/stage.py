"""MERLIN stage: copy + cover + platform packages for every finished video, then a schedule in the central calendar."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from ..config import Config
from ..jobs import Job, job_options, write_json
from ..models import OrionOutput, VulcanOutput
from . import calendar as cal_mod
from . import copy as copy_mod
from . import schedule as sched
from .cover import pick_cover

MACHINE = "PC" if sys.platform == "win32" else "computer" if sys.platform.startswith("linux") else "Mac"      # wording only

TOL = 0.05
GOOD_WORDS = ("perfect", "incredible", "amazing", "great", "love")


def _ratings(job: Job, clips) -> dict:
    fb = job.path("feedback", "orion_feedback.json")
    if not fb.exists():
        return {}
    rs = json.loads(fb.read_text(encoding="utf-8")).get("clips", [])
    out = {}
    for c in clips:
        hits = [r for r in rs if r.get("start_s") is not None and abs(r["start_s"] - c.start_s) <= TOL
                and abs(r["end_s"] - c.end_s) <= TOL and r.get("rating")]
        hits.sort(key=lambda r: bool(r.get("from_earlier_run")))
        if hits:
            out[c.clip_id] = hits[0]
    return out


def platform_config(platform: str, copy: dict, cover_ms: int, mc) -> dict:
    if platform == "instagram":
        return {"media_type": "REELS", "caption": copy["caption"], "share_to_feed": True, "thumb_offset_ms": cover_ms,
                "scheduling": {"native": False, "method": "pantheon_scheduler",
                               "note": "Instagram's publishing API has no scheduling field: Pantheon's own scheduler "
                                       f"publishes at the planned time (this {MACHINE} must be on and awake)."}}
    if platform == "youtube":
        return {"title": copy["title"], "description": copy["description"], "tags": copy["tags"],
                "categoryId": "10", "privacyStatus": "public", "selfDeclaredMadeForKids": False, "embeddable": True,
                "defaultLanguage": mc.language,
                "scheduling": {"native": True, "method": "youtube_publishAt",
                               "note": "Native scheduling: uploaded private with publishAt, and YouTube makes it public "
                                       "at that time. If the account can't use publishAt, Pantheon's scheduler "
                                       "publishes it instead (the dashboard shows which one holds the post)."}}
    # TikTok's posting rules: no pre-selected audience (the guitarist picks it per post in the dashboard) and
    # comments/duets/stitches off until ticked. Only used in direct mode; drafts mode sets these in the TikTok app.
    return {"caption": copy["caption"], "privacy_level": None, "privacy_level_chosen_by_user": False,
            "disable_comment": True, "disable_duet": True, "disable_stitch": True, "video_cover_timestamp_ms": cover_ms,
            "commercial_content": False, "brand_organic_toggle": False, "brand_content_toggle": False, "is_aigc": False,
            "scheduling": {"native": False, "method": "pantheon_scheduler",
                           "note": "TikTok's Content Posting API has no scheduling, and until TikTok audits the app every "
                                   "post is private (SELF_ONLY). Pantheon's scheduler publishes at the planned time."}}


def account_handle(cfg, platform: str) -> str:
    """The handle a platform posts from, without "@": <platform>.account_handle, else merlin.handle, else ""."""
    for h in (getattr(getattr(cfg, platform, None), "account_handle", None), getattr(cfg.merlin, "handle", None)):
        h = str(h or "").strip().lstrip("@").strip()
        if h:
            return h
    return ""


def video_fingerprint(path: Path) -> str:
    """Identity of a finished video (size + content hash), so a re-run can tell when a clip id now holds a
    different video (ORION redo, your own time ranges, VULCAN switched on/off)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(4 * 1024 * 1024):
            h.update(b)
    return f"{path.stat().st_size}:{h.hexdigest()[:20]}"


MEDIA_KEYS = ("video", "original_cut", "cover", "thumb", "recording_range", "duration_s", "clip_title", "enhanced",
              "clips_source", "video_fingerprint")


def _video_changed(e: dict, m: dict) -> bool:
    old = e.get("recording_range") or [None, None]
    new = m["recording_range"]
    if old[0] is None or abs(old[0] - new[0]) > 0.05 or abs(old[1] - new[1]) > 0.05:
        return True
    if e.get("video_fingerprint"):
        return e["video_fingerprint"] != m["video_fingerprint"]
    return e.get("enhanced", True) != m["enhanced"]      # entries from before fingerprints: VULCAN toggled?


def reconcile_kept(e: dict, m: dict) -> str | None:
    """A kept entry whose clip id still exists: make sure it still describes the video it will publish.
    Returns what happened (for the log), or None when nothing changed."""
    if not _video_changed(e, m):
        if not e.get("video_fingerprint"):
            e["video_fingerprint"] = m["video_fingerprint"]
        return None
    st = e["status"]
    if st in ("published", "publishing", "sent_to_drafts"):
        # What went to the platform was the old video; its file has been replaced on disk. Don't point at the new one.
        for k in ("video", "original_cut", "cover", "thumb"):
            e[k] = None
        e["video_superseded"] = True
        cal_mod.log(e, "this clip was re-cut after it was sent; the file that was posted no longer exists here")
        return "superseded"
    if st == "scheduled" and e.get("scheduled_by") == "platform":
        e["replacement"] = dict(m)
        e["needs_sync"] = True
        e["sync"] = sorted(set(e.get("sync") or []) | {"video"})
        cal_mod.log(e, "the video changed, but the platform still holds the OLD video: cancel it and approve the new "
                       "version, or keep the old one")
        return "needs_sync"
    e.update({k: m[k] for k in MEDIA_KEYS})               # the guitarist's edited copy stays
    if st == "cancelled":
        return None                                      # quietly point a cancelled post at the current video
    if st in ("approved", "failed") or st == "scheduled":
        e["status"] = "ready_for_approval"
        e["scheduled_by"] = None
        for k in ("retry", "needs_decision", "waiting_for", "publish_now_requested", "native_scheduling"):
            e.pop(k, None)
        e["error"] = None
        cal_mod.log(e, "the video changed: please approve again")
        return "reapprove"
    cal_mod.log(e, "the video changed after re-running the pipeline (now "
                   f"{m['recording_range'][0]:.1f}–{m['recording_range'][1]:.1f} s)")
    return "refreshed"


def entry_title(platform: str, copy: dict) -> str:
    if platform == "youtube":
        return copy["title"]
    first = copy["caption"].split("\n")[0]
    return first[:80]


def run(job: Job, cfg: Config, log=print) -> dict:
    t0 = time.time()
    mc = cfg.merlin
    platforms = job_options(job)["platforms"]           # the guitarist's choice for this job (old jobs: all)
    if not platforms:
        raise RuntimeError("no platforms chosen for this job: nothing to package")
    vul = VulcanOutput.model_validate_json(job.path("20_vulcan", "vulcan_output.json").read_text(encoding="utf-8"))
    orion = OrionOutput.model_validate_json(job.path("10_orion", "orion_output.json").read_text(encoding="utf-8"))
    orion_by_id = {c.clip_id: c for c in orion.clips}
    out = job.path("30_merlin")
    if out.exists():
        shutil.rmtree(out)
    pk_dir = out / "packages"
    warnings: list[str] = []
    if not vul.clips:
        raise RuntimeError("VULCAN produced no finished videos; nothing to package")

    log(f"MERLIN 1/3 covers for {len(vul.clips)} videos")
    covers = {}
    for c in vul.clips:
        cv = pick_cover(job.root / c.file, c.duration_s, pk_dir / c.clip_id / "cover.jpg", pk_dir / c.clip_id / "thumb.jpg")
        covers[c.clip_id] = cv

    log("MERLIN 2/3 captions, titles, hashtags")
    ratings = _ratings(job, vul.clips)
    # Each platform can post from a different account: <platform>.account_handle in the publishers' config
    # (e.g. instagram.account_handle), else merlin.handle. No handle set: leave the platform out (never a bare "@").
    handles = {p: "@" + h for p in cal_mod.PLATFORMS if (h := account_handle(cfg, p))}
    profile = {"artist_name": mc.artist_name, "handles": handles, "instrument": mc.instrument, "gear": mc.gear,
               "style_words": mc.style_words, "language": mc.language, "signature": mc.signature,
               "base_hashtags": mc.base_hashtags}
    copies, source = None, "template"
    if mc.use_llm in ("auto", "always"):
        try:
            copies = copy_mod.write_with_claude(vul.clips, orion_by_id, ratings,
                                                {k: v["thumb"] for k, v in covers.items()}, profile,
                                                model=mc.llm_model, effort=mc.llm_effort, log=log)
            source = "claude"
            missing = [c.clip_id for c in vul.clips if c.clip_id not in copies]
            if missing:
                raise RuntimeError(f"no copy returned for {missing}")
        except Exception as e:  # noqa: BLE001
            if mc.use_llm == "always":
                raise
            msg = (f"Claude unavailable for captions ({type(e).__name__}: {str(e)[:160]}); used simple templates. "
                   "Edit them in the dashboard, or sign in (ant auth login) and re-run MERLIN.")
            warnings.append(msg)
            log("  ! " + msg)
            copies = None
    if copies is None:
        copies = copy_mod.write_template(vul.clips, orion_by_id, profile)

    packages = {}
    for c in vul.clips:
        cc = copy_mod.finalise(copies[c.clip_id])
        rendered = copy_mod.render(cc)
        d = pk_dir / c.clip_id
        write_json(d / "copy.json", {"source": source, **cc.model_dump()})
        for p in [x for x in cal_mod.PLATFORMS if x in platforms]:
            pkg = {"job_id": job.id, "clip_id": c.clip_id, "platform": p, "video": c.file,
                   "cover": covers[c.clip_id]["full"].relative_to(job.root).as_posix(),
                   "cover_timestamp_ms": covers[c.clip_id]["timestamp_ms"], "duration_s": c.duration_s,
                   "copy_source": source, "copy": rendered[p],
                   "config": platform_config(p, rendered[p], covers[c.clip_id]["timestamp_ms"], mc)}
            write_json(d / f"{p}.json", pkg)
            packages[(c.clip_id, p)] = pkg

    log("MERLIN 3/3 schedule")
    # "/" on every OS: these paths go into the calendar and the dashboard's /files/ URLs
    rel = lambda path: Path(path).resolve().relative_to(cfg.data_dir.resolve()).as_posix()  # noqa: E731
    initial_status = "approved" if cfg.publishing.mode == "auto" else "ready_for_approval"
    tiktok_direct = getattr(getattr(cfg, "tiktok", None), "mode", "inbox") == "direct"
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        mine = [e for e in cal["entries"] if e["job_id"] == job.id]
        others = [e for e in cal["entries"] if e["job_id"] != job.id]
        # Keep anything past review, anything you edited, and posts the clip check already released once
        # (clip_check_released): regenerating those would let the clip check approve again a post you sent back.
        keep = [e for e in mine if e["status"] not in ("draft", "ready_for_approval") or e.get("edited_by_user")
                or e.get("clip_check_released")]
        live_ids = {c.clip_id for c in vul.clips}
        for e in keep:
            if e["status"] in cal_mod.LOCKED or e["status"] == "cancelled":
                continue
            if e["clip_id"] not in live_ids:
                e["status"] = "cancelled"
                cal_mod.log(e, "cancelled: the video no longer exists after re-running the pipeline")
            elif e["platform"] not in platforms:
                e["status"] = "cancelled"
                cal_mod.log(e, f"cancelled: {e['platform']} is no longer chosen for this job")
        # Clip ids are reused when the clips change: kept entries must describe the video they'll publish.
        media = {}
        for c in vul.clips:
            media[c.clip_id] = {"video": rel(job.root / c.file), "original_cut": rel(job.root / c.source_file),
                                "cover": rel(covers[c.clip_id]["full"]), "thumb": rel(covers[c.clip_id]["thumb"]),
                                "recording_range": [c.start_s, c.end_s], "duration_s": c.duration_s,
                                "clip_title": c.title, "enhanced": not bool(vul.settings.get("passthrough")),
                                "clips_source": orion.selector,
                                "video_fingerprint": video_fingerprint(job.root / c.file)}
        changed_videos = {}
        for e in keep:
            if e["clip_id"] in media:
                r = reconcile_kept(e, media[e["clip_id"]])
                if r:
                    changed_videos[e["id"]] = r
        if changed_videos:
            log(f"  ! {len(changed_videos)} kept post(s) now hold a different video: "
                + ", ".join(f"{k.split(':', 1)[1]} → {v}" for k, v in changed_videos.items()))
        kept_pairs = {(e["clip_id"], e["platform"]) for e in keep}
        items = []
        for c in vul.clips:
            r = ratings.get(c.clip_id)
            pri = 1
            if r and r["rating"] == "up":
                pri = 3 if any(w in (r.get("notes") or "").lower() for w in GOOD_WORDS) else 2
            oc = orion_by_id.get(c.clip_id)
            items.append({"clip_id": c.clip_id, "priority": pri, "score": oc.score if oc else 0,
                          "start_s": c.start_s, "kind": "fast" if "fast" in c.title.lower() else "melodic"})
        planned, summary = sched.plan(items, others + keep, mc, platforms=platforms)
        summary["platforms"] = platforms
        new_entries = []
        for p in planned:
            if (p["clip_id"], p["platform"]) in kept_pairs:
                continue
            pkg = packages[(p["clip_id"], p["platform"])]
            vclip = next(c for c in vul.clips if c.clip_id == p["clip_id"])
            e = {"id": f"{job.id}:{p['clip_id']}:{p['platform']}", "job_id": job.id, "clip_id": p["clip_id"],
                 "platform": p["platform"],
                 # TikTok direct posts always need per-post approval, even in Mode B (TikTok's rules)
                 "status": "ready_for_approval" if p["platform"] == "tiktok" and tiktok_direct else initial_status,
                 "planned_at": p["planned_at"],
                 "timezone": p["timezone"], "estimate": p["estimate"], "slot_reason": p["slot_reason"],
                 "title": entry_title(p["platform"], pkg["copy"]), "clip_title": vclip.title,
                 **media[p["clip_id"]],      # video, cover, range, fingerprint; enhanced=False: VULCAN was off
                 "source_recording": rel(job.source),
                 "package": rel(pk_dir / p["clip_id"] / f"{p['platform']}.json"),
                 "copy": pkg["copy"], "config": pkg["config"], "copy_source": source,
                 "scheduling_method": pkg["config"]["scheduling"]["method"],
                 "edited_by_user": False, "platform_post_id": None, "url": None, "error": None, "history": []}
            cal_mod.log(e, f"planned for {p['planned_at']} ({'estimate' if p['estimate'] else 'analytics'})")
            new_entries.append(e)
        cal["entries"] = others + keep + new_entries
        cal["strategy"] = {**cal.get("strategy", {}), job.id: summary}

    result = {"job_id": job.id, "copy_source": source, "strategy": summary, "publishing_mode": cfg.publishing.mode,
              "entries": [e["id"] for e in new_entries], "kept_entries": [e["id"] for e in keep],
              "kept_with_changed_video": changed_videos,
              "packages": sorted((pk_dir / c / f"{p}.json").relative_to(job.root).as_posix() for c, p in packages),
              "warnings": warnings}
    write_json(out / "merlin_output.json", result)
    log(f"  → {len(new_entries)} calendar entries ({initial_status}), {summary['posts_per_week_per_platform']} "
        f"posts/week per platform, {summary['first'][:10]} → {summary['last'][:10]}")
    log(f"MERLIN done in {time.time() - t0:.0f}s. Review and approve in Pantheon's Calendar: run `pantheon`")
    return {"entries": len(new_entries), "copy_source": source, "warnings": warnings}
