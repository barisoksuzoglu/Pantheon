"""Publish stage (MERLIN): hands approved calendar entries to the platform publishers and records what really happened.

Used by the pipeline (`publish` stage, one job), by Pantheon's scheduler tick (all jobs) and by the dashboard's
"Publish now". The publishers (ATHENA / APOLLO / ZEUS) are reached only through `publish.base`.

For each entry the decision is made from the calendar alone (`plan_action`):
  approved, time due (or "publish now")  → publish_now
  approved, time in the future           → schedule() on the platform; NotSupported → held by Pantheon's own
                                           scheduler (only when that scheduler is installed, otherwise it waits)
  held by Pantheon, time due           → publish_now
  scheduled on the platform + needs_sync → reschedule / cancel (+ schedule again for copy changes)
  publishing (processing on platform)    → status() until published / failed
  time passed while the Mac/PC slept       → publish late or ask (merlin.missed_post / late_window_hours)

Honesty rules (docs/AGENTS.md 7): `scheduled` only when the platform or our installed scheduler holds the post,
`published` only with a live post id/url. A publisher that *raises* during an upload may or may not have posted:
the entry is marked failed + needs_check and is never retried automatically, so nothing is posted twice.

Concurrency: an entry is claimed under the calendar lock (status "publishing" + a token) before any upload, and the
result is written under the lock afterwards. The lock is never held during an upload, so the dashboard stays usable.
Every platform call is also written to the job's `50_publish/ledger.jsonl` before and after.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import re
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..config import Config
from ..merlin import calendar as cal_mod
from ..merlin.approval import Waiting
from ..oscompat import pid_alive

MACHINE = "PC" if sys.platform == "win32" else "computer" if sys.platform.startswith("linux") else "Mac"      # wording only: "this Mac" / "this PC"
from .base import NotSupported, PublishRequest, PublishResult, get_publisher

GRACE = timedelta(minutes=15)          # this late still counts as "on time"
STALE_DEAD = timedelta(minutes=2)      # a claim whose process is gone (crash, dashboard restarted)
STALE_ANY = timedelta(hours=2)         # a claim this old is stale even if its pid exists (pid reuse)
PROCESSING_CHECK_AFTER = timedelta(hours=24)
NAMES = {"instagram": "Instagram", "youtube": "YouTube", "tiktok": "TikTok"}
HOLDABLE = ("approved",)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(s: str | None) -> datetime | None:
    if not s:
        return None
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))     # YouTube answers "…Z"; Python 3.10 can't read that
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_SECRETISH = re.compile(r"(?i)(bearer\s+|access_token[=:]\s*|refresh_token[=:]\s*|client_secret[=:]\s*|"
                        r"token[=:]\s*|secret[=:]\s*|api_key[=:]\s*|code=|authorization:\s*)[^\s&\"',;]+")
_OPAQUE = re.compile(r"(?<![\w/.-])[A-Za-z0-9_\-]{40,}(?![\w/.-])")


def safe_error(msg) -> str:
    """Defence in depth: publishers must not return secrets, but never store anything token-like anyway."""
    s = _SECRETISH.sub(lambda m: m.group(1) + "[redacted]", str(msg))
    s = _OPAQUE.sub("[redacted]", s)
    return s[:500]


def _small(d: dict | None) -> dict:
    """Keep a publisher's `detail` small and JSON-safe in the calendar."""
    out = {}
    for k, v in (d or {}).items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[str(k)[:60]] = safe_error(v) if isinstance(v, str) else v
        if len(out) >= 20:
            break
    return out


def _pid_alive(pid) -> bool:
    """oscompat.pid_alive: never os.kill(pid, 0), which terminates the process on Windows."""
    try:
        return pid_alive(int(pid))
    except (ValueError, TypeError, OSError):
        return False


def is_platform_scheduled(e: dict) -> bool:
    return e["status"] == "scheduled" and e.get("scheduled_by") == "platform"


HELD_BY = "pantheon"                     # scheduled_by value for posts held by Pantheon's scheduler
HELD_BY_OLD = {"pantheon", "guitarflow"}  # "guitarflow": entries written before the rename


def env(name: str) -> str | None:
    """PANTHEON_<name>, falling back to the old GF_<name>."""
    return os.environ.get(f"PANTHEON_{name}") or os.environ.get(f"GF_{name}")


def is_held(e: dict) -> bool:
    return e["status"] == "scheduled" and e.get("scheduled_by") in HELD_BY_OLD


# ---------------------------------------------------------------------------------------------- decisions

def plan_action(e: dict, now: datetime, cfg: Config, *, scheduler_installed: bool) -> str | None:
    st = e["status"]
    if st == "publishing":
        att = e.get("publish_attempt") or {}
        if att.get("phase") == "processing":
            return "poll"
        started = _parse(att.get("started_at")) or now
        if now - started > STALE_ANY or (now - started > STALE_DEAD and not _pid_alive(att.get("pid"))):
            return "recover"
        return None                                          # another process is uploading it right now
    if e.get("publish_attempt"):                             # sync/poll claim of another process
        att = e["publish_attempt"]
        started = _parse(att.get("started_at")) or now
        if now - started > STALE_ANY or (now - started > STALE_DEAD and not _pid_alive(att.get("pid"))):
            return "release"
        return None
    if st == "sent_to_drafts":
        return None if e.get("status_unknown") else "poll"   # did the guitarist post it in the app yet?
    retry = e.get("retry") or {}
    if retry.get("next_at") and _parse(retry["next_at"]) > now and not e.get("publish_now_requested"):
        return None
    if is_platform_scheduled(e):
        # "video" can't be synced through an API (it's a different upload): the guitarist decides in the dashboard
        if e.get("needs_sync") and set(e.get("sync") or []) - {"video"}:
            return "sync"
        if e.get("publish_now_requested"):
            return "native_now"
        if ((e.get("last_result") or {}).get("detail") or {}).get("thumbnail") == "pending":
            return "poll"                                    # APOLLO sets the Shorts thumbnail once processed
        at = _parse(e.get("scheduled_for") or e.get("planned_at"))
        if at and now > at + GRACE and not e.get("status_unknown"):
            return "poll"
        return None
    if st not in HOLDABLE and not is_held(e):
        return None
    if e.get("publish_now_requested"):
        return "publish_now"
    planned = _parse(e["planned_at"])
    if planned <= now:
        if retry:
            return "publish_now"                             # a retry is never a "missed" post
        late = now - planned
        if late <= GRACE:
            return "publish_now"
        if e.get("needs_decision") == "missed":
            return None
        if cfg.merlin.missed_post == "publish_late" and late <= timedelta(hours=cfg.merlin.late_window_hours):
            return "publish_late"
        return "missed"
    if st == "approved":
        if e.get("native_scheduling") is False:
            return "hold" if scheduler_installed else None
        return "schedule"
    return None                                              # held by Pantheon, not due yet


# ---------------------------------------------------------------------------------------------- publishers

class Unavailable:
    def __init__(self, reason: str):
        self.reason = reason


class Publishers:
    """Load each platform's publisher once per run; a missing or broken one never affects the others."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._p: dict = {}

    def get(self, platform: str):
        if platform not in self._p:
            try:
                self._p[platform] = get_publisher(platform, self.cfg)
            except ModuleNotFoundError as e:
                if (e.name or "").endswith(f".publish.{platform}"):
                    self._p[platform] = Unavailable(f"the {NAMES.get(platform, platform)} publisher isn't built yet")
                else:
                    self._p[platform] = Unavailable(f"the {NAMES.get(platform, platform)} publisher can't load: "
                                                    f"missing module {e.name}")
            except Exception as e:  # noqa: BLE001
                self._p[platform] = Unavailable(f"the {NAMES.get(platform, platform)} publisher can't load: "
                                                f"{type(e).__name__}: {safe_error(e)}")
        return self._p[platform]


class EntryProblem(Exception):
    """Something on our side (missing file) that makes a post impossible; nothing was uploaded."""


def build_request(cfg: Config, e: dict, dry_run: bool = False) -> PublishRequest:
    root = cfg.data_dir
    video = root / e["video"]
    if not video.is_file():
        raise EntryProblem(f"the finished video is missing: {e['video']}")
    cover = root / e["cover"] if e.get("cover") else None
    if cover is not None and not cover.is_file():
        cover = None
    pkg_path = root / e["package"] if e.get("package") else None
    package = json.loads(pkg_path.read_text(encoding="utf-8")) if pkg_path and pkg_path.is_file() else {}
    entry = copy.deepcopy(e)
    if entry["status"] == "publishing":
        # "publishing" is MERLIN's internal claim; publishers check the status the guitarist approved.
        entry["status"] = (entry.get("publish_attempt") or {}).get("prev_status") or "approved"
    return PublishRequest(entry=entry, video=video.resolve(), cover=cover.resolve() if cover else None,
                          package=package, dry_run=dry_run)


def _ledger(cfg: Config, e: dict, **fields) -> None:
    job_dir = cfg.jobs_dir / e["job_id"]
    if not job_dir.is_dir():
        return
    d = job_dir / "50_publish"
    d.mkdir(exist_ok=True)
    rec = {"at": _iso(utcnow()), "entry": e["id"], "platform": e["platform"], **fields}
    with open(d / "ledger.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


# ---------------------------------------------------------------------------------------------- recording

def _find(cal: dict, eid: str) -> dict | None:
    return next((x for x in cal["entries"] if x["id"] == eid), None)


def _clear_flags(e: dict) -> None:
    for k in ("retry", "needs_decision", "waiting_for", "publish_now_requested"):
        e.pop(k, None)


def _backoff(n: int, retry_after: int | None) -> timedelta:
    base = 300 * (2 ** max(0, n - 1))
    return timedelta(seconds=min(7200, max(base, retry_after or 0)))


def apply_result(e: dict, action: str, res: PublishResult | None, cfg: Config, now: datetime, *,
                 raised: str | None = None, by: str = "merlin") -> str:
    """Write one publisher result into a calendar entry (caller holds the lock). Returns a short summary key."""
    att = e.pop("publish_attempt", None) or {}
    prev = att.get("prev_status") or ("scheduled" if e["status"] == "scheduled" else "approved")
    prev_by = att.get("prev_scheduled_by")
    name = NAMES.get(e["platform"], e["platform"])

    if raised is not None:                                   # unknown state: maybe posted, maybe not
        e["status"] = "failed"
        e["error"] = f"{raised} (it may or may not have reached {name}: check the app before retrying)"
        e["needs_check"] = True
        e["last_result"] = {"at": _iso(now), "action": action, "outcome": "failed", "error": e["error"]}
        e.pop("retry", None)
        e.pop("publish_now_requested", None)
        cal_mod.log(e, f"{action}: publisher crashed: {raised}; marked failed, needs your check", by=by)
        return "failed"

    out = res.outcome
    # Merge with the previous detail: publishers keep upload handles there (IG container_id, TikTok publish_id) and
    # reuse them on the next attempt instead of uploading twice (agreed with ATHENA/ZEUS).
    old_detail = (e.get("last_result") or {}).get("detail") or {}
    e["last_result"] = {"at": _iso(now), "action": action, "outcome": out, "error": safe_error(res.error) if res.error else None,
                        "retryable": res.retryable, "detail": _small({**old_detail, **(res.detail or {})})}
    vis = (res.detail or {}).get("visibility")
    if res.platform_post_id:
        e["platform_post_id"] = str(res.platform_post_id)
    if res.url:
        e["url"] = res.url
    if vis:
        e["visibility"] = str(vis)

    # TikTok never returns an id or url for private (SELF_ONLY) posts; its status fetch confirming the post is the
    # platform's word that it is live, so that counts too (agreed with ZEUS).
    if out == "published" and (res.platform_post_id or res.url or vis in ("self_only", "private", "not_public")):
        e["status"] = "published"
        e["published_at"] = _iso(now)
        e["error"] = None
        for k in ("needs_sync", "sync", "needs_check", "status_unknown", "cancel_requested"):
            e.pop(k, None)
        _clear_flags(e)
        late = att.get("late_min")
        cal_mod.log(e, f"published on {name}" + (f" ({vis})" if vis else "") + (f", {late} min late" if late else "")
                    + (f": {res.url}" if res.url else ""), by=by)
        return "published"
    if out == "sent_to_drafts" or (out == "processing" and (res.detail or {}).get("awaiting_user")):
        e["status"] = "sent_to_drafts"
        e["sent_to_drafts_at"] = _iso(now)
        e["error"] = None
        _clear_flags(e)
        e.pop("needs_check", None)
        cal_mod.log(e, safe_error((res.detail or {}).get("message")
                                  or f"sent to {name} drafts: finish the post in the {name} app"), by=by)
        return "sent_to_drafts"
    if out in ("published", "processing"):
        e["status"] = "publishing"
        e["publish_attempt"] = {"token": att.get("token") or uuid.uuid4().hex, "phase": "processing",
                                "started_at": att.get("started_at") or _iso(now), "processing_since":
                                att.get("processing_since") or _iso(now), "pid": None, "by": by,
                                "prev_status": prev, "prev_scheduled_by": prev_by, "action": action}
        e["error"] = None
        e.pop("publish_now_requested", None)
        e.pop("retry", None)
        msg = (res.detail or {}).get("message") or f"{name} is processing the upload"
        if att.get("phase") != "processing":
            cal_mod.log(e, f"{action}: {safe_error(msg)}", by=by)
        return "processing"
    if out == "scheduled":
        e["status"] = "scheduled"
        e["scheduled_by"] = "platform"
        e["scheduled_for"] = res.scheduled_for or e["planned_at"]
        e["native_scheduling"] = True
        e["error"] = None
        video_pending = "video" in (e.get("sync") or [])
        for k in ("needs_sync", "sync", "cancel_requested"):
            e.pop(k, None)
        if video_pending:                                    # time/copy synced; the old video is still up there
            e["needs_sync"], e["sync"] = True, ["video"]
        _clear_flags(e)
        cal_mod.log(e, f"{action}: scheduled on {name} for {e['scheduled_for']}" + (f" ({vis})" if vis else ""), by=by)
        return "scheduled"
    if out == "cancelled":
        e["status"] = "cancelled"
        e["scheduled_by"] = None
        e["scheduled_for"] = None
        for k in ("needs_sync", "sync", "cancel_requested"):
            e.pop(k, None)
        _clear_flags(e)
        cal_mod.log(e, f"cancelled on {name}", by=by)
        return "cancelled"
    if out == "dry_run":                                     # never expected outside dry runs; change nothing
        e["status"] = prev
        if prev_by:
            e["scheduled_by"] = prev_by
        return "dry_run"

    # failed
    err = safe_error(res.error or f"{name} rejected the post (no reason given)")
    e["error"] = err
    e.pop("publish_now_requested", None)
    if action in ("sync", "native_now", "poll_scheduled"):
        # the post is still scheduled on the platform; keep it that way and say what didn't work
        e["status"] = "scheduled"
        e["scheduled_by"] = "platform"
        n = (e.get("retry") or {}).get("count", 0) + 1
        if res.retryable and n <= cfg.merlin.publish_max_retries:
            e["retry"] = {"count": n, "next_at": _iso(now + _backoff(n, res.retry_after_s))}
        else:
            e.pop("retry", None)
        cal_mod.log(e, f"{action} failed: {err}", by=by)
        return "sync_failed"
    n = (e.get("retry") or {}).get("count", 0) + 1
    if action in ("poll", "recover"):
        # the upload happened and the platform then failed it: never re-upload on our own
        e["status"] = "failed"
        e["scheduled_by"] = None
        e.pop("retry", None)
        cal_mod.log(e, f"{name} reported the upload as failed: {err}", by=by)
        return "failed"
    if res.retryable and n <= cfg.merlin.publish_max_retries:
        e["status"] = prev
        if prev == "scheduled":
            e["scheduled_by"] = prev_by or HELD_BY
        e["retry"] = {"count": n, "next_at": _iso(now + _backoff(n, res.retry_after_s))}
        cal_mod.log(e, f"{action}: temporary error ({err}); retry {n}/{cfg.merlin.publish_max_retries} at "
                       f"{e['retry']['next_at']}", by=by)
        return "retrying"
    e["status"] = "failed"
    e["scheduled_by"] = None
    e.pop("retry", None)
    cal_mod.log(e, f"{action} failed: {err}" + (" (gave up after retries)" if res.retryable else ""), by=by)
    return "failed"


# ---------------------------------------------------------------------------------------------- engine

def chosen_platforms(cfg: Config, job_id: str, _cache: dict | None = None) -> list[str]:
    """The job's platform choice (jobs.job_options; old jobs without options: all). A job whose folder is gone
    (moved to the Trash, deleted) or unreadable publishes nothing: never post for a job that no longer exists."""
    if _cache is not None and job_id in _cache:
        return _cache[job_id]
    from ..jobs import Job, job_options
    try:
        out = job_options(Job(cfg.jobs_dir / job_id))["platforms"]
    except (OSError, ValueError, KeyError):
        out = []
    if _cache is not None:
        _cache[job_id] = out
    return out


def _scheduler_installed() -> bool:
    from . import scheduler
    return scheduler.installed()


def process(cfg: Config, *, job_id: str | None = None, ids: list[str] | None = None, trigger: str = "pipeline",
            log=print, now: datetime | None = None, scheduler_installed: bool | None = None) -> dict:
    """Do everything that is due for the selected entries. One entry's problem never stops the others."""
    now = now or utcnow()
    installed = _scheduler_installed() if scheduler_installed is None else scheduler_installed
    pubs = Publishers(cfg)
    cal = cal_mod.read_calendar(cfg.calendar_path)
    chosen: dict = {}
    cands = [e for e in cal["entries"] if (job_id is None or e["job_id"] == job_id) and (ids is None or e["id"] in ids)
             # a platform the guitarist switched off for this job is never published (already-live posts aside)
             # (uploads in flight and posts already on a platform's own schedule are still followed up)
             and (e["platform"] in chosen_platforms(cfg, e["job_id"], chosen) or e["status"] == "publishing"
                  or is_platform_scheduled(e))]
    cands.sort(key=lambda e: e.get("planned_at") or "")
    summary: Counter = Counter()
    events: list[dict] = []
    for e in cands:
        try:
            action = plan_action(e, now, cfg, scheduler_installed=installed)
        except Exception as ex:  # noqa: BLE001  (one unreadable entry must never block every other post)
            summary["error"] += 1
            log(f"  ! {e['id']}: can't decide what to do: {type(ex).__name__}: {safe_error(ex)}")
            continue
        if not action:
            continue
        try:
            key = _run_one(cfg, e["id"], action, pubs, now, installed, trigger, log)
        except Exception as ex:  # noqa: BLE001  (a bug or disk problem in one entry must not stop the rest)
            key = "error"
            log(f"  ! {e['id']}: {action}: {type(ex).__name__}: {safe_error(ex)}")
        if key:
            summary[key] += 1
            events.append({"id": e["id"], "platform": e["platform"], "action": action, "result": key,
                           "title": e.get("title", "")})
    return {"at": _iso(now), "trigger": trigger, "counts": dict(summary), "events": events}


def _claim(cfg: Config, eid: str, action: str, now: datetime, installed: bool, trigger: str) -> dict | None:
    """Re-check the decision on the fresh entry and claim it, all under the lock. Returns a copy or None."""
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        e = _find(cal, eid)
        if e is None or plan_action(e, now, cfg, scheduler_installed=installed) != action:
            return None
        if action in ("publish_now", "publish_late", "schedule"):
            planned = _parse(e["planned_at"])
            e["publish_attempt"] = {"token": uuid.uuid4().hex, "phase": "uploading", "started_at": _iso(now),
                                    "pid": os.getpid(), "by": trigger, "action": action,
                                    "prev_status": e["status"], "prev_scheduled_by": e.get("scheduled_by"),
                                    "late_min": int((now - planned).total_seconds() // 60)
                                    if action == "publish_late" else None}
            e["status"] = "publishing"
            e["attempts"] = e.get("attempts", 0) + 1
            words = {"publish_now": "publishing now" + (" (you pressed Publish now)" if e.get("publish_now_requested")
                                                         else ""),
                     "publish_late": f"publishing {e['publish_attempt']['late_min']} min late (this {MACHINE} was asleep "
                                     "or off at the planned time)",
                     "schedule": "handing to the platform's own scheduler"}[action]
            cal_mod.log(e, words, by=trigger)
        elif action in ("sync", "native_now", "poll"):
            if e["status"] != "publishing":
                e["publish_attempt"] = {"token": uuid.uuid4().hex, "phase": action, "started_at": _iso(now),
                                        "pid": os.getpid(), "by": trigger, "action": action,
                                        "prev_status": e["status"], "prev_scheduled_by": e.get("scheduled_by")}
        return copy.deepcopy(e)


def _run_one(cfg: Config, eid: str, action: str, pubs: Publishers, now: datetime, installed: bool, trigger: str,
             log) -> str | None:
    if action == "missed":
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            e = _find(cal, eid)
            if e is None or plan_action(e, now, cfg, scheduler_installed=installed) != "missed":
                return None
            e["needs_decision"] = "missed"
            cal_mod.log(e, f"the planned time passed while this {MACHINE} was asleep or off; waiting for you: Publish now "
                           "or pick a new time in the dashboard", by=trigger)
        log(f"  ⏰ {eid}: missed its time, waiting for your decision")
        return "missed"
    if action == "release":
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            e = _find(cal, eid)
            if e is not None and plan_action(e, now, cfg, scheduler_installed=installed) == "release":
                e.pop("publish_attempt", None)
                cal_mod.log(e, "released an interrupted status check", by=trigger)
        return None

    e0 = cal_mod.read_calendar(cfg.calendar_path)
    e0 = _find(e0, eid)
    if e0 is None:
        return None
    pub = pubs.get(e0["platform"])
    if isinstance(pub, Unavailable):
        if action in ("recover", "poll"):
            pass                                             # handled below without a publisher
        else:
            return _wait(cfg, eid, pub.reason, trigger)

    if action == "hold":
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            e = _find(cal, eid)
            if e is None or plan_action(e, now, cfg, scheduler_installed=installed) != "hold":
                return None
            e["status"] = "scheduled"
            e["scheduled_by"] = HELD_BY
            e["scheduled_for"] = None
            e.pop("waiting_for", None)
            cal_mod.log(e, f"held by Pantheon's scheduler: {NAMES[e['platform']]}'s API has no scheduling, so this "
                           f"{MACHINE} publishes it at the planned time (it must be on and awake)", by=trigger)
        return "held"

    if action == "schedule":
        # Validate first: an account that isn't connected yet is a reason to wait, not a failure weeks ahead.
        try:
            req = build_request(cfg, e0)
            problems = pub.validate(req)
        except EntryProblem as ex:
            return _fail_no_upload(cfg, eid, str(ex), trigger)
        except Exception as ex:  # noqa: BLE001
            return _wait(cfg, eid, f"{NAMES[e0['platform']]} check failed: {type(ex).__name__}: {safe_error(ex)}", trigger)
        if problems:
            return _wait(cfg, eid, "; ".join(safe_error(p) for p in problems), trigger)

    if action == "poll" and isinstance(pub, Unavailable):
        return None                                          # nothing to ask; don't leave a claim behind
    e = _claim(cfg, eid, action, now, installed, trigger)
    if e is None:
        return None
    token = (e.get("publish_attempt") or {}).get("token")

    if action == "recover":
        res, raised = None, None
        if not isinstance(pub, Unavailable):
            try:
                res = pub.status(e)
            except NotSupported:
                res = None
            except Exception as ex:  # noqa: BLE001
                res = None
                log(f"  ! {eid}: status check failed: {type(ex).__name__}: {safe_error(ex)}")
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            x = _find(cal, eid)
            if x is None or (x.get("publish_attempt") or {}).get("token") != token:
                return None
            if res is not None and res.outcome in ("published", "processing", "scheduled"):
                return apply_result(x, "recover", res, cfg, now, by=trigger)
            return apply_result(x, "recover", None, cfg, now, by=trigger,
                                raised=f"The upload was interrupted (Pantheon stopped or the {MACHINE} slept)")

    if action == "poll":
        if isinstance(pub, Unavailable):
            return None
        try:
            res = pub.status(e)
        except NotSupported:
            res = None
        except Exception as ex:  # noqa: BLE001
            log(f"  ! {eid}: status check failed: {type(ex).__name__}: {safe_error(ex)}")
            res = None
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            x = _find(cal, eid)
            if x is None:
                return None
            if x["status"] == "publishing":
                if res is None or res.outcome == "processing":
                    att = x.get("publish_attempt") or {}
                    since = _parse(att.get("processing_since")) or now
                    if res is not None:
                        apply_result(x, "poll", res, cfg, now, by=trigger)
                    if now - since > PROCESSING_CHECK_AFTER and not x.get("needs_check"):
                        x["needs_check"] = True
                        cal_mod.log(x, f"still processing on {NAMES[x['platform']]} after 24 h: please check the app",
                                    by=trigger)
                    return None
                return apply_result(x, "poll", res, cfg, now, by=trigger)
            if x["status"] == "sent_to_drafts":
                x.pop("publish_attempt", None)
                if res is None:
                    x["status_unknown"] = True               # can't follow it: the guitarist marks it in the dashboard
                    cal_mod.log(x, f"{NAMES[x['platform']]} can't tell when the draft is posted: mark it in the "
                                   "dashboard when you've posted it", by=trigger)
                    return None
                # posted in the app: live (published), or under TikTok's review ("processing", stage moderation)
                if res.outcome in ("published", "failed", "cancelled", "processing"):
                    return apply_result(x, "poll", res, cfg, now, by=trigger)
                lr = x.setdefault("last_result", {})
                lr["detail"] = _small({**(lr.get("detail") or {}), **(res.detail or {})})
                lr["checked_at"] = _iso(now)
                return None
            # platform-scheduled post whose time has passed
            x.pop("publish_attempt", None)
            if res is None:
                x["status_unknown"] = True               # publisher can't confirm; don't ask every tick
                cal_mod.log(x, f"the scheduled time passed; {NAMES[x['platform']]} can't be asked whether it went "
                               "live: check the app", by=trigger)
                return None
            if res.outcome in ("published", "failed", "cancelled"):
                return apply_result(x, "poll_scheduled", res, cfg, now, by=trigger)
            if res.outcome == "scheduled":                   # still waiting; keep the publisher's facts quietly
                lr = x.setdefault("last_result", {})
                lr["detail"] = _small({**(lr.get("detail") or {}), **(res.detail or {})})
                lr["checked_at"] = _iso(now)
                if res.scheduled_for:
                    x["scheduled_for"] = res.scheduled_for
            return None

    # Calls that may upload or change something on the platform.
    req = None
    try:
        req = build_request(cfg, e)
    except EntryProblem as ex:
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            x = _find(cal, eid)
            if x is not None and (x.get("publish_attempt") or {}).get("token") == token:
                res = PublishResult(outcome="failed", error=str(ex))
                return apply_result(x, action, res, cfg, now, by=trigger)
        return None

    _ledger(cfg, e, phase="start", action=action, trigger=trigger)
    res, raised, raised_ns = None, None, None
    try:
        res = _call(pub, action, e, req, now)
    except NotSupported as ex:
        res = None
        raised_ns = safe_error(ex)
    except Exception as ex:  # noqa: BLE001
        raised = f"{type(ex).__name__}: {safe_error(ex)}"
    _ledger(cfg, e, phase="end", action=action, outcome=(res.outcome if res else ("not_supported" if raised is None
                                                                                   else "raised")),
            platform_post_id=res.platform_post_id if res else None, url=res.url if res else None,
            error=(safe_error(res.error) if res and res.error else raised or raised_ns))

    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        x = _find(cal, eid)
        if x is None:
            return None
        if (x.get("publish_attempt") or {}).get("token") != token:
            cal_mod.log(x, f"note: result of {action} arrived after its claim was taken over", by=trigger)
        if res is None and raised is None:                   # NotSupported
            return _not_supported(x, action, raised_ns, cfg, now, installed, trigger)
        if raised is not None and action in ("sync", "native_now"):
            x.pop("publish_attempt", None)
            x["error"] = f"{raised} (check {NAMES[x['platform']]}: the post may already have changed)"
            x["needs_check"] = True
            cal_mod.log(x, f"{action}: publisher crashed: {raised}", by=trigger)
            return "sync_failed"
        return apply_result(x, action, res, cfg, now, raised=raised, by=trigger)


def _call(pub, action: str, e: dict, req: PublishRequest, now: datetime) -> PublishResult:
    planned = _parse(e["planned_at"])
    if action in ("publish_now", "publish_late"):
        problems = pub.validate(req)
        if problems:
            return PublishResult(outcome="failed", error="Not ready: " + "; ".join(str(p) for p in problems))
        return pub.publish_now(req)
    if action == "schedule":
        return pub.schedule(req, planned)
    if action == "native_now":
        return pub.reschedule(e, now)
    if action == "sync":
        what = set(e.get("sync") or [])
        if "cancel" in what:
            return pub.cancel(e)
        # Agreed with APOLLO: reschedule(entry, at) applies the entry's current time AND copy (YouTube: one
        # videos.update), instead of cancel + re-upload. A publisher that can only move the time raises NotSupported
        # for copy changes, and the guitarist is told to change it in the app.
        return pub.reschedule(e, planned)
    raise ValueError(f"unknown action {action}")


def _not_supported(x: dict, action: str, why: str | None, cfg: Config, now: datetime, installed: bool,
                   trigger: str) -> str | None:
    att = x.pop("publish_attempt", None) or {}
    name = NAMES[x["platform"]]
    if action == "schedule":
        x["status"] = att.get("prev_status") or "approved"
        x["native_scheduling"] = False
        if installed:
            x["status"] = "scheduled"
            x["scheduled_by"] = HELD_BY
            x["scheduled_for"] = None
            x.pop("waiting_for", None)
            cal_mod.log(x, f"held by Pantheon's scheduler: {name} has no API scheduling ({why}); this {MACHINE} publishes "
                           "it at the planned time (it must be on and awake)", by=trigger)
            return "held"
        x["waiting_for"] = ("Pantheon's scheduler isn't installed: run `pantheon scheduler install`, or this post "
                            "only goes out when you run the pipeline or press Publish now")
        cal_mod.log(x, f"{name} has no API scheduling and Pantheon's scheduler isn't installed: approved, not "
                       "scheduled", by=trigger)
        return "waiting"
    if action in ("publish_now", "publish_late"):
        x["status"] = "failed"
        x["error"] = f"{name} publisher can't publish this: {why}"
        cal_mod.log(x, x["error"], by=trigger)
        return "failed"
    # sync / native_now on a platform-scheduled post
    x["status"] = "scheduled"
    x.pop("publish_now_requested", None)
    x["error"] = (f"{name} can't change a scheduled post through its API ({why}). Change or delete it in the "
                  f"{name} app, then press “Done on the platform”.")
    cal_mod.log(x, f"{action}: not supported by {name}", by=trigger)
    return "sync_failed"


def _wait(cfg: Config, eid: str, reason: str, trigger: str) -> str | None:
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        x = _find(cal, eid)
        if x is None:
            return None
        if x.get("publish_now_requested"):
            x.pop("publish_now_requested", None)
            x["error"] = f"Couldn't publish now: {reason}"
            cal_mod.log(x, x["error"], by=trigger)
            return "waiting"
        if x.get("waiting_for") != reason:
            x["waiting_for"] = reason
            cal_mod.log(x, f"waiting: {reason}", by=trigger)
    return "waiting"


def _fail_no_upload(cfg: Config, eid: str, reason: str, trigger: str) -> str:
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        x = _find(cal, eid)
        if x is not None and x["status"] == "approved":
            x["status"] = "failed"
            x["error"] = reason
            cal_mod.log(x, f"failed before upload: {reason}", by=trigger)
    return "failed"


# ---------------------------------------------------------------------------------------------- dry run

def dry_run(cfg: Config, *, job_id: str | None = None, ids: list[str] | None = None, log=print,
            now: datetime | None = None) -> dict:
    """Validate every not-yet-published entry with each publisher's dry run. Uploads nothing, changes no status;
    the outcome is stored in `last_dry_run` so the dashboard can show it."""
    now = now or utcnow()
    pubs = Publishers(cfg)
    cal = cal_mod.read_calendar(cfg.calendar_path)
    results = {}
    for e in cal["entries"]:
        if (job_id and e["job_id"] != job_id) or (ids is not None and e["id"] not in ids):
            continue
        if e["status"] in ("published", "cancelled", "publishing", "sent_to_drafts"):
            continue
        pub = pubs.get(e["platform"])
        if isinstance(pub, Unavailable):
            r = {"ok": False, "problems": [pub.reason]}
        else:
            try:
                req = build_request(cfg, e, dry_run=True)
                problems = [safe_error(p) for p in pub.validate(req)]
                res = pub.publish_now(req)
                if res.outcome != "dry_run":
                    problems.append(f"publisher returned {res.outcome} for a dry run (expected dry_run)")
                if res.error:
                    problems.append(safe_error(res.error))
                r = {"ok": not problems, "problems": problems}
            except EntryProblem as ex:
                r = {"ok": False, "problems": [str(ex)]}
            except Exception as ex:  # noqa: BLE001
                r = {"ok": False, "problems": [f"{type(ex).__name__}: {safe_error(ex)}"]}
        r["at"] = _iso(now)
        r["approved"] = e["status"] in ("approved", "scheduled", "failed")
        results[e["id"]] = r
        log(f"  {'✓' if r['ok'] else '✗'} {e['id']}" + ("" if r["ok"] else f": {'; '.join(r['problems'])}"))
    if results:
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            for x in cal["entries"]:
                if x["id"] in results:
                    x["last_dry_run"] = results[x["id"]]
    ok = sum(r["ok"] for r in results.values())
    return {"checked": len(results), "ok": ok, "problems": len(results) - ok, "results": results}


# ---------------------------------------------------------------------------------------------- pipeline stage

def run(job, cfg: Config, log=print, dry_run_only: bool | None = None, now: datetime | None = None) -> dict:
    """Pipeline `publish` stage. Done when no post of the job is still pending; otherwise it waits
    (⏸) with a summary, and Pantheon's scheduler / the dashboard carry on."""
    if dry_run_only is None:
        dry_run_only = env("PUBLISH_DRY_RUN") == "1"
    if dry_run_only:
        r = dry_run(cfg, job_id=job.id, log=log)
        raise Waiting(f"dry run only: {r['ok']} of {r['checked']} posts would be accepted; nothing was uploaded")
    log("PUBLISH: approved posts → platforms")
    s = process(cfg, job_id=job.id, trigger="pipeline", log=log, now=now)
    for ev in s["events"]:
        log(f"  {NAMES.get(ev['platform'], ev['platform']):9s} {ev['id'].split(':', 1)[1]:22s} {ev['action']:12s} → "
            f"{ev['result']}")
    entries = [e for e in cal_mod.read_calendar(cfg.calendar_path)["entries"] if e["job_id"] == job.id]
    c = Counter(e["status"] for e in entries)
    outputs = {"published": c["published"], "cancelled": c["cancelled"], "sent_to_drafts": c["sent_to_drafts"],
               "failed": c["failed"], "urls": {e["id"]: e.get("url") for e in entries if e["status"] == "published"}}
    # Done when nothing is left for Pantheon to do: every post is published, in the app's drafts (the guitarist
    # finishes it there), cancelled or failed (a Retry in the dashboard is picked up by the scheduler anyway).
    # A job whose posts were all cancelled, or that has none, is done too.
    if all(e["status"] in ("published", "sent_to_drafts", "cancelled", "failed") for e in entries):
        if c["failed"]:
            outputs["warnings"] = [f"{c['failed']} post(s) failed: Retry them in the Calendar if you still want them"]
        return outputs
    parts = [f"{c[k]} {k.replace('_', ' ')}" for k in ("published", "sent_to_drafts", "publishing", "scheduled",
                                                        "approved", "failed") if c[k]]
    held = sum(is_held(e) for e in entries)
    if held:
        parts.append(f"{held} of the scheduled are held by Pantheon's scheduler")
    nxt = sorted(e["planned_at"] for e in entries if e["status"] in ("approved", "scheduled"))
    if nxt:
        parts.append(f"next {nxt[0]}")
    if c["failed"]:
        parts.append("failed posts: see the dashboard (Retry)")
    if any(e.get("needs_decision") for e in entries):
        parts.append("some posts missed their time: decide in the dashboard")
    raise Waiting("; ".join(parts) or "nothing to publish")
