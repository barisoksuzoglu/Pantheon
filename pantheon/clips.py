"""Clip check: after ORION, the guitarist approves or rejects each clip before anything is polished or posted.

Stage "clips" (between orion and vulcan):
  * waits until every ORION clip has a decision (main screen → Clips tab, or `pantheon clips <job>`);
  * then rewrites 10_orion/orion_output.json with the approved clips only (same clip ids), adds the rejected ones
    to its `rejected` list ("you rejected this clip"), and deletes the rejected clip files and previews;
  * the full ORION result is kept in 10_orion/orion_output.all.json, decisions in 15_clips/decisions.json.
VULCAN and MERLIN then work on the approved clips only. If publishing.clip_check_approves_posts is on (default),
the posts MERLIN makes from those clips are approved automatically: the guitarist already saw the clip.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .config import Config
from .jobs import Job, now, write_json
from .merlin.approval import Waiting

TOL = 0.05          # seconds: a decision belongs to a clip only while its range is unchanged
REJECT_REASON = "you rejected this clip on the Clips page"


def _orion_path(job: Job) -> Path:
    return job.path("10_orion", "orion_output.json")


def _all_path(job: Job) -> Path:
    return job.path("10_orion", "orion_output.all.json")


def _dec_path(job: Job) -> Path:
    return job.path("15_clips", "decisions.json")


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _read(p: Path, default):
    return json.loads(p.read_text()) if p.exists() else default


def decisions(job: Job) -> dict:
    return _read(_dec_path(job), {"clips": {}, "filtered_sha": None})


def full_output(job: Job) -> dict:
    """ORION's full result (before rejected clips were taken out)."""
    d = decisions(job)
    cur = _orion_path(job)
    if d.get("filtered_sha") and cur.exists() and _sha(cur) == d["filtered_sha"] and _all_path(job).exists():
        return _read(_all_path(job), {})
    return _read(cur, {})


def clip_list(job: Job) -> list[dict]:
    """Clips with their decision (None = not decided yet). Stale decisions (range changed) are ignored."""
    out, dec = full_output(job), decisions(job)["clips"]
    res = []
    for c in out.get("clips", []):
        d = dec.get(c["clip_id"])
        if d and (abs(d["start_s"] - c["start_s"]) > TOL or abs(d["end_s"] - c["end_s"]) > TOL):
            d = None
        res.append({"clip_id": c["clip_id"], "start_s": c["start_s"], "end_s": c["end_s"],
                    "duration_s": c["duration_s"], "title": c.get("title", ""), "score": c.get("score"),
                    "why_selected": c.get("why_selected", ""), "techniques": c.get("techniques", []),
                    "decision": d["decision"] if d else None, "deleted": not (job.root / c["file"]).exists()})
    return res


def decide(job: Job, choices: dict[str, str]) -> dict:
    """Record approve/reject (or None to undo) for clip ids. Only while the clip check hasn't finished."""
    if job.stage("clips")["status"] in ("done", "skipped"):
        raise ValueError("the clips of this job were already checked; redo ORION to choose again")
    clips = {c["clip_id"]: c for c in full_output(job).get("clips", [])}
    d = decisions(job)
    for cid, choice in choices.items():
        if cid not in clips:
            raise ValueError(f"no clip {cid} in this job")
        if choice in (None, "", "undo"):
            d["clips"].pop(cid, None)
            continue
        if choice not in ("approved", "rejected"):
            raise ValueError(f"decision must be approved or rejected, not {choice!r}")
        c = clips[cid]
        if choice == "approved" and not (job.root / c["file"]).exists():
            raise ValueError(f"{cid} was rejected and deleted earlier; redo ORION to get it back")
        d["clips"][cid] = {"decision": choice, "start_s": c["start_s"], "end_s": c["end_s"], "at": now(), "by": "you"}
    write_json(_dec_path(job), d)
    return counts(job)


def counts(job: Job) -> dict:
    cl = clip_list(job)
    return {"total": len(cl), "approved": sum(c["decision"] == "approved" for c in cl),
            "rejected": sum(c["decision"] == "rejected" for c in cl),
            "open": sum(c["decision"] is None for c in cl)}


def none_found(job: Job) -> str | None:
    """ORION finished but picked nothing (a tuning take, a very short video): its explanation, else None."""
    if job.stage("orion")["status"] != "done" or not _orion_path(job).exists():
        return None
    out = full_output(job)
    if out.get("clips"):
        return None
    return out.get("overall_assessment") or "ORION found no moment worth posting in this recording."


def run(job: Job, cfg: Config, log=print) -> dict:
    out = full_output(job)
    if not out.get("clips"):                # a result, not an error: there is simply nothing to post
        log("  ORION found no clip worth posting in this recording")
        return {"approved": 0, "rejected": 0, "approved_ids": [], "rejected_ids": [], "none_found": True}
    try:                                    # browser-playable copies for the Clips page (ORION's review uses them too)
        from .review.server import ensure_previews
        if not _all_path(job).exists() or decisions(job).get("filtered_sha") is None:
            ensure_previews(job, log=log)
    except Exception as e:  # noqa: BLE001
        log(f"  ! couldn't prepare clip previews: {type(e).__name__}: {e}")
    n = counts(job)
    if n["open"]:
        raise Waiting(f"{n['open']} of {n['total']} clips still need your check: Clips tab in Pantheon, "
                      f"or `pantheon clips {job.id}`")
    cl = {c["clip_id"]: c for c in clip_list(job)}
    keep = [c for c in out["clips"] if cl[c["clip_id"]]["decision"] == "approved"]
    drop = [c for c in out["clips"] if cl[c["clip_id"]]["decision"] == "rejected"]

    if not _all_path(job).exists() or _read(_all_path(job), {}).get("clips") != out["clips"]:
        write_json(_all_path(job), out)
    filtered = dict(out, clips=keep,
                    rejected=list(out.get("rejected", [])) + [
                        {"candidate_id": c["candidate_id"], "start_s": c["start_s"], "end_s": c["end_s"],
                         "reason": REJECT_REASON, "duplicate_of": None} for c in drop])
    write_json(_orion_path(job), filtered)
    d = decisions(job)
    d["filtered_sha"] = _sha(_orion_path(job))
    write_json(_dec_path(job), d)
    cancelled = 0
    if cfg.calendar_path.exists():
        from .merlin import calendar as cal_mod
        from .publish.stage import is_held
        rejected = {c["clip_id"] for c in drop}
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            for e in cal["entries"]:
                if e["job_id"] != job.id:
                    continue
                e.pop("clip_check_released", None)      # a fresh clip check may release this job's posts again
                # posts already made from a clip you rejected (clip check done after MERLIN) must not go out
                if (e["clip_id"] in rejected and e["status"] not in ("cancelled", "failed")
                        and (e["status"] not in cal_mod.LOCKED or is_held(e))):
                    e["status"], e["scheduled_by"] = "cancelled", None
                    cal_mod.log(e, "cancelled: you rejected this clip on the Clips page", by="pantheon")
                    cancelled += 1
    if cancelled:
        log(f"  cancelled {cancelled} planned post(s) of the rejected clips")

    freed = 0
    for c in drop:                          # rejected clips are deleted (files inside this job only)
        for p in (job.root / c["file"], job.path("10_orion", "previews", f"{c['clip_id']}.mp4")):
            p = p.resolve()
            if job.root.resolve() in p.parents and p.is_file():
                freed += p.stat().st_size
                p.unlink()
    log(f"  {len(keep)} clip(s) approved, {len(drop)} rejected and deleted ({freed / 1e6:.0f} MB freed)")
    return {"approved": len(keep), "rejected": len(drop), "approved_ids": [c["clip_id"] for c in keep],
            "rejected_ids": [c["clip_id"] for c in drop], "freed_bytes": freed, "cancelled_posts": cancelled}


def approve_posts(job: Job, cfg: Config, log=print) -> int:
    """Posts made from clips the guitarist approved on the Clips page are approved too (if the setting is on)."""
    if not cfg.publishing.clip_check_approves_posts or job.stage("clips")["status"] != "done":
        return 0
    ids = set((job.stage("clips").get("outputs") or {}).get("approved_ids") or [])
    if not ids or not cfg.calendar_path.exists():
        return 0
    from .dashboard.server import approve_many
    from .merlin import calendar as cal_mod
    todo = [e["id"] for e in cal_mod.read_calendar(cfg.calendar_path)["entries"]
            if e["job_id"] == job.id and e["clip_id"] in ids and e["status"] in ("draft", "ready_for_approval")
            and not e.get("clip_check_released")]
    if not todo:
        return 0
    res = approve_many(cfg, todo)
    done = set(todo) - set(res.get("skipped", []))
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        for e in cal["entries"]:
            if e["id"] in todo:
                e["clip_check_released"] = True     # once only: if you send it back to review, it stays there
                if e["id"] in done:
                    cal_mod.log(e, "approved because you approved its clip on the Clips page", by="pantheon")
    if res.get("skipped"):
        log(f"  {len(res['skipped'])} post(s) still need you in the Calendar (planned time passed or a platform problem)")
    return len(done)
