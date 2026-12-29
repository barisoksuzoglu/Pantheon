"""Workflow controller: runs stages in order, records state, never silently drops work.

Agents the guitarist switched off for a job are replaced by pass-throughs (see `passthrough.py`) or skipped with
a recorded reason; the final report is (re)written whenever a run stops, so there is always an up-to-date account.
"""
from __future__ import annotations

import importlib
import threading
from contextlib import nullcontext

from . import clips as clips_stage
from . import passthrough, report
from .config import Config
from .jobs import STAGES, Job, job_options, normalise_options
from .merlin import approval as approval_stage
from .merlin import stage as merlin_stage
from .orion import stage as orion_stage
from .vulcan import stage as vulcan_stage

# Several recordings can be processed at once, but only one talks to the platforms at a time: sign-in tokens are
# refreshed there, and a platform may refuse two uploads from one account in parallel.
_PUBLISH_LOCK = threading.Lock()

RUNNERS = {
    "orion": orion_stage.run,
    "clips": clips_stage.run,
    "vulcan": vulcan_stage.run,
    "merlin": merlin_stage.run,
    "approval": approval_stage.run,
    "report": report.run,
}


def _runner(name: str):
    if name in RUNNERS:
        return RUNNERS[name]
    if name == "publish":       # built by the MERLIN session; picked up as soon as the module exists
        try:
            return importlib.import_module(".publish.stage", __package__).run
        except ModuleNotFoundError:
            return None
    return None


def plan_stage(job: Job, name: str, cfg: Config | None = None) -> tuple[str, object]:
    """What to do with a stage for this job: ("run", fn) | ("passthrough", fn) | ("skip", reason) | ("missing", None)."""
    o = job_options(job)
    a = o["agents"]
    if name == "clips":
        if not a["orion"]:
            return "skip", "ORION was off: you chose the clips yourself"
        if cfg is not None and not cfg.publishing.clip_check:
            return "skip", "the clip check is switched off in the settings (publishing.clip_check)"
    if name in ("vulcan", "merlin", "approval", "publish") and clips_stage.none_found(job):
        return "skip", "ORION found no clip worth posting in this recording"
    cs = job.stage("clips")
    if (name in ("vulcan", "merlin", "approval", "publish") and cs["status"] == "done"
            and not (cs.get("outputs") or {}).get("approved")):
        return "skip", "you rejected every clip of this recording"
    if name == "orion" and not a["orion"]:
        return "passthrough", passthrough.orion
    if name == "vulcan" and not a["vulcan"]:
        return "passthrough", passthrough.vulcan
    if name in ("merlin", "approval", "publish") and not a["merlin"]:
        why = "MERLIN and publishing are off for this job"
        return "skip", f"{why} (no captions, schedule or posts)"
    fn = _runner(name)
    return ("run", fn) if fn else ("missing", None)


def _cancel_planned_posts(job: Job, cfg: Config, why: str) -> int:
    """Posts already planned for this job must not go out once publishing is switched off."""
    from .merlin import calendar as cal_mod
    from .publish.stage import is_held      # "scheduled" only in Pantheon's own scheduler: safe to cancel
    if not cfg.calendar_path.exists():
        return 0
    n = 0
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        for e in cal["entries"]:
            if e["job_id"] != job.id or e["status"] in ("cancelled", "failed"):
                continue
            if e["status"] not in cal_mod.LOCKED or is_held(e):
                e["status"], e["scheduled_by"] = "cancelled", None
                cal_mod.log(e, f"cancelled: {why}", by="pantheon")
                n += 1
    return n


def apply_options(job: Job, new: dict) -> list[str]:
    """Change a job's agent/platform choices and reset the stages whose result depends on them."""
    old, new = job_options(job), normalise_options(new)
    job.state["options"] = new
    first = None
    if old["agents"]["orion"] != new["agents"]["orion"] or old["clips"] != new["clips"]:
        first = "orion"
    elif old["agents"]["vulcan"] != new["agents"]["vulcan"]:
        first = "vulcan"
    elif old["agents"]["merlin"] != new["agents"]["merlin"] or old["platforms"] != new["platforms"]:
        first = "merlin"
    job.save()
    if not first:
        return []
    redo = STAGES[STAGES.index(first):]
    for s in redo:
        job.reset(s)
    return redo


def run(job: Job, cfg: Config, *, until: str | None = None, force: list[str] | None = None,
        only: str | None = None, log=print) -> str:
    """Run/resume the job. Returns how it stopped: done | waiting | missing | stopped | failed."""
    force = list(force or [])
    if only:
        force.append(only)
    for name in force:
        job.reset(name)
    outcome = "done"
    try:
        for name in STAGES:
            if only and name != only:
                if name == "ingest" or job.complete(name):
                    continue
                if STAGES.index(name) < STAGES.index(only):
                    log(f"[{only}] needs {name} first (status: {job.stage(name)['status']})")
                    outcome = "stopped"
                    return outcome
                break
            st = job.stage(name)
            if st["status"] in ("done", "skipped"):
                if not only:
                    log(f"[{name}] already {st['status']}, skipping")
            else:
                what, fn = plan_stage(job, name, cfg)
                if what == "skip":
                    job.skip(name, fn)
                    log(f"[{name}] skipped: {fn}")
                    if name == "merlin":
                        n = _cancel_planned_posts(job, cfg, "MERLIN/publishing was switched off for this job")
                        if n:
                            log(f"  cancelled {n} planned post(s) of this job that were not published yet")
                elif what == "missing":
                    log(f"[{name}] not built yet: the pipeline stops here (job state saved).")
                    outcome = "missing"
                    return outcome
                else:
                    if name == "approval":
                        n = clips_stage.approve_posts(job, cfg, log=log)
                        if n:
                            log(f"[approval] {n} post(s) approved because you approved their clips")
                    job.start(name)
                    try:
                        with _PUBLISH_LOCK if name == "publish" else nullcontext():
                            outputs = fn(job, cfg, log=log)
                    except approval_stage.Waiting as w:
                        job.wait(name, str(w))
                        log(f"[{name}] waiting: {w}")
                        outcome = "waiting"
                        return outcome
                    except KeyboardInterrupt as e:
                        job.fail(name, e)
                        outcome = "stopped"
                        raise
                    except Exception as e:  # noqa: BLE001
                        job.fail(name, e)
                        log(f"[{name}] FAILED: {type(e).__name__}: {e}")
                        log(f"         details in {job.root / 'job.json'}; re-run with: pantheon run {job.id}")
                        outcome = "failed"
                        return outcome
                    if what == "passthrough":
                        job.skip(name, "switched off by you: pass-through used", outputs)
                    else:
                        job.done(name, outputs, outputs.get("warnings"))
            if (until and name == until) or (only and name == only):
                outcome = "stopped" if name != STAGES[-1] else "done"
                return outcome
        return outcome
    finally:
        if job.stage("report")["status"] != "done":
            try:
                report.write(job, cfg, final=False, outcome=outcome)
            except Exception as e:  # noqa: BLE001  (a report problem must never hide the real outcome)
                log(f"  ! couldn't write the run report: {type(e).__name__}: {e}")
