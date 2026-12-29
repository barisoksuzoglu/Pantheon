"""Dashboard server: the central place to plan, approve and monitor publishing across all jobs.

Binds to 127.0.0.1 only (stdlib, no dependencies). Every change goes through the locked calendar store, so the
pipeline and the dashboard never overwrite each other.

Routes
  GET  /                       the dashboard
  GET  /api/state              calendar entries (with local date/time), conflicts, free slots, strategy, settings
  GET  /api/library            every job's recording, cuts, finished videos, packages and post links
  GET  /files/<path>           a file under the data folder (videos, covers, packages); Range supported
  GET  /api/accounts[?refresh=1]  each platform's auth_status() (cached 60 s)
  GET  /api/tiktok/creator_info  TikTok's creator info for the direct-post screen (fresh every time, TikTok's rule)
  POST /api/entry              change one entry: {id, local | date, copy, action}
                               actions: approve, unapprove, cancel, restore, retry, publish_now, sync_done
  POST /api/approve            approve several entries: {ids: [...]}
  POST /api/dry_run            publishers' dry run for {ids: [...]} (uploads nothing)
  POST /api/scheduler          {action: "on" | "off"}: install / uninstall Pantheon's scheduler (the guitarist's click)
  POST /api/remove             move cancelled posts to calendar/removed.json: {ids: [...]} or {} for all cancelled

Requests must come from this page: the Host must be 127.0.0.1/localhost on this port, POSTs must be JSON and any
Origin must be this server. That stops other websites (and DNS rebinding) from approving or publishing posts.
"""
from __future__ import annotations

import json
import mimetypes
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from ..config import Config
from ..jobs import list_jobs, write_json
from ..merlin import calendar as cal_mod
from ..merlin import schedule as sched
from ..merlin import stage as merlin_stage
from ..publish import scheduler as pan_scheduler
from ..publish import stage as pub_stage

PAGE = Path(__file__).with_name("index.html")
CHUNK = 1024 * 1024
ALLOWED_EXT = {".mp4", ".mov", ".jpg", ".jpeg", ".png", ".json", ".md"}
ACTIONS = {"approve", "unapprove", "cancel", "restore", "retry", "publish_now", "sync_done", "posted_myself", "dismiss"}
TIKTOK_PRIVACY = {"PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY"}


def tiktok_direct(cfg: Config) -> bool:
    return getattr(getattr(cfg, "tiktok", None), "mode", "inbox") == "direct"


def tiktok_problem(e: dict) -> str | None:
    """TikTok direct-post rules that must hold before the guitarist can approve (ZEUS's spec)."""
    c = e.get("config") or {}
    if c.get("privacy_level") not in TIKTOK_PRIVACY or not c.get("privacy_level_chosen_by_user"):
        return "choose who can see this TikTok first"
    if c.get("commercial_content") and not (c.get("brand_organic_toggle") or c.get("brand_content_toggle")):
        return "You need to indicate if your content promotes yourself, a third party, or both."
    if c.get("brand_content_toggle") and c.get("privacy_level") == "SELF_ONLY":
        return "Branded content visibility cannot be set to private."
    return None
NAMES = pub_stage.NAMES
MEDIA_FIELDS = ("video", "cover", "thumb", "package", "source_recording")


class BadRequest(Exception):
    pass


def _local(e: dict, tz: ZoneInfo) -> dict:
    dt = datetime.fromisoformat(e["planned_at"]).astimezone(tz)
    return {"date": dt.date().isoformat(), "time": dt.strftime("%H:%M"), "dow": dt.strftime("%a"),
            "input": dt.strftime("%Y-%m-%dT%H:%M")}


def state(cfg: Config) -> dict:
    mine, aud = sched.zones(cfg.merlin)
    cal = cal_mod.read_calendar(cfg.calendar_path)
    entries = cal["entries"]
    conf = sched.conflicts(entries, cfg.merlin)
    flagged: dict[str, list[str]] = {}
    for c in conf:
        for i in c["entries"]:
            flagged.setdefault(i, []).append(c["message"])
    out = []
    for e in entries:
        x = dict(e)
        # The job folder may be gone (moved to the Trash): show a placeholder, not a broken image or video.
        missing = [k for k in MEDIA_FIELDS if x.get(k) and not (cfg.data_dir / x[k]).is_file()]
        for k in missing:
            x[k] = None
        if missing:
            x["media_missing"] = missing
        if e.get("planned_at"):
            x["local"] = _local(e, mine)
        x["conflicts"] = flagged.get(e["id"], [])
        out.append(x)
    now = datetime.now(mine)
    free = []
    for p in cal_mod.PLATFORMS:
        for iso in sched.free_slots(p, entries, cfg.merlin, now + timedelta(hours=1), 62):
            dt = datetime.fromisoformat(iso).astimezone(mine)
            free.append({"platform": p, "date": dt.date().isoformat(), "time": dt.strftime("%H:%M"), "iso": iso})
    # One short line each; the detail goes in the tooltip (tip). kind: warn | info.
    warnings = []
    if any(e.get("copy_source") == "template" and e["status"] in ("draft", "ready_for_approval") for e in entries):
        warnings.append({"text": "Some captions are templates", "kind": "warn",
                         "tip": "Claude wasn't signed in. Edit them here, or run `ant auth login` and "
                                "`pantheon run <job> --redo merlin` (edited posts are kept)."})
    perf = sched.recommend_from_performance(entries)
    if any(e.get("estimate") for e in entries) or perf:
        warnings.append({"text": "Times are industry estimates", "kind": "info",
                         "tip": " ".join(["From 2026 industry studies (Buffer, Metricool, Later). Your own audience's "
                                          "activity is used once analytics are connected."] + perf)})
    sch = pan_scheduler.info(cfg)
    held = sum(pub_stage.is_held(e) for e in entries)
    waiting = sum(e["status"] == "approved" and e.get("native_scheduling") is False for e in entries)
    sch["waiting"] = waiting                                 # the page shows a "Scheduler is off" bar with Turn on
    if sch["health"] == "stale" and held:
        warnings.append({"text": "Scheduler hasn't run lately", "kind": "warn",
                         "tip": f"Last run {sch['last_tick_at'][:16].replace('T', ' ')} UTC ({pub_stage.MACHINE} asleep or off?). "
                                "Posts it holds go out when it runs again."})
    return {"entries": out, "conflicts": conf, "free_slots": free, "strategy": cal.get("strategy", {}),
            "warnings": warnings, "today": now.date().isoformat(), "scheduler": sch,
            "settings": {"tiktok_mode": "direct" if tiktok_direct(cfg) else "inbox", "timezone": mine.key,
                         "machine": pub_stage.MACHINE,                             # "Mac" / "PC" for the wording
                         "clip_check_approves_posts": bool(getattr(cfg.publishing, "clip_check", False)
                                                           and getattr(cfg.publishing, "clip_check_approves_posts", False)), "audience_timezone": aud.key, "mode": cfg.publishing.mode,
                         "handle": merlin_stage.account_handle(cfg, "") or None,     # None: no handle set
                         "instagram_handle": merlin_stage.account_handle(cfg, "instagram") or None,
                         "min_gap_hours": cfg.merlin.min_gap_hours}}


def library(cfg: Config) -> list[dict]:
    cal = cal_mod.read_calendar(cfg.calendar_path)
    by_clip: dict[tuple, list] = {}
    for e in cal["entries"]:
        by_clip.setdefault((e["job_id"], e["clip_id"]), []).append(
            {"platform": e["platform"], "status": e["status"], "id": e["id"], "url": e.get("url"),
             "planned_at": e.get("planned_at")})
    root = cfg.data_dir.resolve()

    def rel(p: Path) -> str | None:                         # None: missing, or outside the data folder
        try:
            return p.resolve().relative_to(root).as_posix() if p.is_file() else None
        except (OSError, ValueError):
            return None
    jobs = []
    try:
        all_jobs = list_jobs(cfg.jobs_dir) if cfg.jobs_dir.is_dir() else []
    except OSError:
        all_jobs = []
    for job in reversed(all_jobs):
        src = job.source
        item = {"job_id": job.id, "created_at": job.state.get("created_at"),
                "stages": {k: v["status"] for k, v in job.state["stages"].items()},
                "source": {"file": rel(src), "name": job.state["source"].get("original_name", src.name),
                           "duration_s": job.state["source"].get("duration_s")}, "clips": []}
        orion = job.path("10_orion", "orion_output.json")
        vul = job.path("20_vulcan", "vulcan_output.json")
        finished = {}
        try:
            vclips = json.loads(vul.read_text(encoding="utf-8"))["clips"] if vul.exists() else []
            oclips = json.loads(orion.read_text(encoding="utf-8"))["clips"] if orion.exists() else []
        except (OSError, ValueError, KeyError):
            vclips, oclips = [], []
        for c in vclips:
            finished[c["clip_id"]] = c
        if oclips:
            for c in oclips:
                prev = job.path("10_orion", "previews", f"{c['clip_id']}.mp4")
                f = finished.get(c["clip_id"])
                pk = job.path("30_merlin", "packages", c["clip_id"])
                item["clips"].append({
                    "clip_id": c["clip_id"], "title": c["title"], "start_s": c["start_s"], "end_s": c["end_s"],
                    "extracted": rel(prev) if prev.exists() else rel(job.root / c["file"]),
                    "finished": rel(job.root / f["file"]) if f else None, "finished_planned": bool(f),
                    "thumb": rel(pk / "thumb.jpg") if (pk / "thumb.jpg").exists() else None,
                    "packages": {p: rel(pk / f"{p}.json") for p in cal_mod.PLATFORMS if (pk / f"{p}.json").exists()},
                    "posts": by_clip.get((job.id, c["clip_id"]), [])})
        jobs.append(item)
    return jobs


def scheduler_switch(cfg: Config, action) -> dict:
    """Turn Pantheon's scheduler on (install, or re-install after the app moved) or off, from the guitarist's click.
    An app user can't run Terminal commands; the page asks for confirmation first."""
    lines: list[str] = []
    if action == "on":
        ok = pan_scheduler.install(cfg, yes=True, log=lines.append)
    elif action == "off":
        ok = pan_scheduler.uninstall(cfg, yes=True, log=lines.append)
    else:
        raise BadRequest("action must be on or off")
    out = {"ok": bool(ok), "scheduler": pan_scheduler.info(cfg), "log": lines}
    if not ok:
        out["error"] = " ".join(lines[-2:]) or "it didn't work"
    return out


def _sync_package(cfg: Config, e: dict) -> None:
    """Keep the package file identical to what the calendar says will be published."""
    if not e.get("package"):
        return
    p = cfg.data_dir / e["package"]
    if p.exists():
        pkg = json.loads(p.read_text(encoding="utf-8"))
        pkg["copy"], pkg["config"] = e["copy"], e["config"]
        pkg["planned_at"], pkg["status"] = e["planned_at"], e["status"]
        write_json(p, pkg)


def update_entry(cfg: Config, body: dict) -> dict:
    mine, _ = sched.zones(cfg.merlin)
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        e = next((x for x in cal["entries"] if x["id"] == body.get("id")), None)
        if e is None:
            raise BadRequest("unknown entry")
        if e["status"] == "published":
            raise BadRequest("already published; nothing can be changed")
        if e["status"] == "publishing" and (body.get("local") or body.get("date") or body.get("copy")):
            raise BadRequest("this post is being uploaded right now; wait for the result")
        if e["status"] == "sent_to_drafts" and (body.get("local") or body.get("date") or body.get("copy")
                                                or body.get("tiktok")):
            raise BadRequest("already in the app's drafts: change it there when you post it")
        native = pub_stage.is_platform_scheduled(e)
        changed = []
        if body.get("tiktok"):
            if e["platform"] != "tiktok":
                raise BadRequest("TikTok settings on a non-TikTok post")
            t, c = body["tiktok"], e["config"]
            if "privacy_level" in t:
                if t["privacy_level"] not in TIKTOK_PRIVACY:
                    raise BadRequest("unknown TikTok audience")
                c["privacy_level"] = t["privacy_level"]
                c["privacy_level_chosen_by_user"] = True
            for k in ("comment", "duet", "stitch"):
                if f"allow_{k}" in t:
                    c[f"disable_{k}"] = not bool(t[f"allow_{k}"])
            if "commercial_content" in t:
                c["commercial_content"] = bool(t["commercial_content"])
                c["brand_organic_toggle"] = bool(t.get("brand_organic")) and c["commercial_content"]
                c["brand_content_toggle"] = bool(t.get("brand_content")) and c["commercial_content"]
            e["edited_by_user"] = True
            changed.append("TikTok settings: " + ", ".join(f"{k}={c.get(k)}" for k in (
                "privacy_level", "disable_comment", "disable_duet", "disable_stitch", "commercial_content",
                "brand_organic_toggle", "brand_content_toggle")))
            if e["status"] in ("approved", "scheduled") and tiktok_direct(cfg) and tiktok_problem(e):
                raise BadRequest(tiktok_problem(e))
        if body.get("local") or body.get("date"):
            if body.get("local"):
                new = datetime.fromisoformat(body["local"]).replace(tzinfo=mine)
            else:
                old = datetime.fromisoformat(e["planned_at"]).astimezone(mine)
                d = datetime.fromisoformat(body["date"]).date()
                new = datetime.combine(d, old.timetz())
            if new < datetime.now(mine) + timedelta(minutes=10):
                raise BadRequest("pick a time at least 10 minutes from now")
            before = e["planned_at"]
            e["planned_at"] = new.isoformat()
            e["timezone"] = mine.key
            e["estimate"] = False
            e["slot_reason"] = "set by you"
            changed.append(f"rescheduled {before} → {e['planned_at']}")
            e.pop("needs_decision", None)
            if native:
                _need_sync(e, "time")
                changed.append(f"already scheduled on {NAMES[e['platform']]}: Pantheon moves it there at the next check")
        if body.get("copy"):
            c = body["copy"]
            if e["platform"] == "youtube":
                title = str(c.get("title", e["copy"]["title"])).strip()
                if not title or len(title) > 100:
                    raise BadRequest("YouTube title must be 1–100 characters")
                tags = c.get("tags", e["copy"]["tags"])
                if isinstance(tags, str):
                    tags = [t.strip() for t in tags.split(",") if t.strip()]
                e["copy"] = {"title": title, "description": str(c.get("description", e["copy"]["description"]))[:5000],
                             "tags": tags}
                e["config"].update(title=e["copy"]["title"], description=e["copy"]["description"], tags=tags)
            else:
                cap = str(c.get("caption", e["copy"]["caption"]))
                if len(cap) > 2200:
                    raise BadRequest("caption is longer than 2200 characters")
                if cap.count("#") > 30:
                    raise BadRequest("more than 30 hashtags")
                e["copy"] = {"caption": cap}
                e["config"]["caption"] = cap
            e["title"] = e["copy"].get("title") or e["copy"]["caption"].split("\n")[0][:80]
            e["edited_by_user"] = True
            changed.append("copy edited")
            if native:
                _need_sync(e, "copy")
                changed.append(f"already scheduled on {NAMES[e['platform']]}: Pantheon updates it there at the next check")
        if body.get("action"):
            if (body["action"] in ("approve", "publish_now") and e["platform"] == "tiktok" and tiktok_direct(cfg)
                    and tiktok_problem(e)):
                raise BadRequest(tiktok_problem(e))
            changed += _action(e, body["action"], body, mine)
        for what in changed:
            cal_mod.log(e, what, by="you")
        result = dict(e)
    _sync_package(cfg, result)
    return result


def _need_sync(e: dict, what: str) -> None:
    e["needs_sync"] = True
    e["sync"] = sorted(set(e.get("sync") or []) | {what})


def _clear(e: dict, *keys: str) -> None:
    for k in keys:
        e.pop(k, None)


def _action(e: dict, a: str, body: dict, mine: ZoneInfo) -> list[str]:
    """Status changes the guitarist can make. Returns history lines."""
    st = e["status"]
    name = NAMES[e["platform"]]
    past = datetime.fromisoformat(e["planned_at"]) < datetime.now(mine)
    soon = datetime.fromisoformat(e["planned_at"]) < datetime.now(mine) + timedelta(minutes=10)
    if a not in ACTIONS:
        raise BadRequest(f"unknown action {a}")
    detail = (e.get("last_result") or {}).get("detail") or {}
    if a in ("posted_myself", "dismiss"):
        # A TikTok draft Pantheon can't follow (posted privately in the app, or deleted): the guitarist says.
        if not (st == "sent_to_drafts" or (st == "publishing" and detail.get("awaiting_user"))):
            raise BadRequest("only for uploads waiting for you in the platform's app")
        e.pop("publish_attempt", None)
        _clear(e, "needs_check", "retry")
        if a == "posted_myself":
            e["status"] = "published"
            e["published_at"] = pub_stage._iso(pub_stage.utcnow())
            e["marked_by_user"] = True
            return [f"you marked it as posted in the {name} app (Pantheon couldn't see it)"]
        e["status"] = "cancelled"
        return [f"dismissed: the {name} draft won't be followed any more"]
    if st == "publishing":
        raise BadRequest("this post is being uploaded right now; wait for the result")
    if a == "approve":
        if st not in ("draft", "ready_for_approval"):
            raise BadRequest(f"can't approve a post that is {st.replace('_', ' ')}")
        if past:
            raise BadRequest("the planned time has passed: pick a new time first, or use Publish now")
        e["status"] = "approved"
        return ["approved → approved"]
    if a == "unapprove":
        if not (st == "approved" or pub_stage.is_held(e)):
            raise BadRequest(f"can't send a post that is {st.replace('_', ' ')} back to review"
                             + (f": it is scheduled on {name}, cancel it instead" if st == "scheduled" else ""))
        e["status"] = "ready_for_approval"
        e["scheduled_by"] = None
        _clear(e, "retry", "needs_decision", "waiting_for", "publish_now_requested")
        return ["back to review → ready_for_approval"]
    if a == "cancel":
        if st in ("draft", "ready_for_approval", "approved", "failed") or pub_stage.is_held(e):
            e["status"] = "cancelled"
            e["scheduled_by"] = None
            _clear(e, "retry", "needs_decision", "waiting_for", "publish_now_requested")
            return ["cancelled → cancelled"]
        if pub_stage.is_platform_scheduled(e):
            e["cancel_requested"] = True
            _need_sync(e, "cancel")
            return [f"cancel requested: Pantheon removes it from {name}'s schedule at the next check"]
        raise BadRequest(f"can't cancel a post that is {st.replace('_', ' ')}")
    if a == "restore":
        if st != "cancelled":
            raise BadRequest("only cancelled posts can be restored")
        if e.get("replacement"):                             # the video changed while it was scheduled: use the new one
            e.update(e.pop("replacement"))
        e["status"] = "ready_for_approval"
        e["error"] = None
        _clear(e, "retry", "needs_check", "needs_decision", "waiting_for")
        return ["restored → ready_for_approval"]
    if a == "sync_done":
        if not e.get("needs_sync"):
            raise BadRequest("nothing to sync")
        lines = [f"you changed it on {name} yourself"]
        if "video" in (e.get("sync") or []) and e.get("replacement"):
            e.update(e.pop("replacement"))                   # you replaced the video there: point at the new one
            lines.append("now uses the new video")
        if e.get("cancel_requested"):
            e["status"] = "cancelled"
            e["scheduled_by"] = None
            lines.append("cancelled → cancelled")
        _clear(e, "needs_sync", "sync", "cancel_requested", "retry")
        e["error"] = None
        return lines
    if a == "retry":
        if st != "failed":
            raise BadRequest("only failed posts can be retried")
        if e.get("needs_check") and not body.get("checked"):
            raise BadRequest(f"this post may already be on {name}: check the app first, then confirm")
        e["status"] = "approved"
        e["error"] = None
        _clear(e, "retry", "needs_check", "needs_decision")
        lines = ["retry → approved"]
        if soon:
            e["publish_now_requested"] = pub_stage._iso(pub_stage.utcnow())
            lines.append("the planned time has passed: publishing now")
        return lines
    # publish_now
    lines = []
    if st in ("draft", "ready_for_approval"):
        if not body.get("approve"):
            raise BadRequest("approve the post first")
        e["status"] = "approved"
        lines.append("approved → approved (with Publish now)")
    elif st == "failed":
        if e.get("needs_check") and not body.get("checked"):
            raise BadRequest(f"this post may already be on {name}: check the app first, then confirm")
        e["status"] = "approved"
        e["error"] = None
        _clear(e, "needs_check")
    elif st not in ("approved", "scheduled"):
        raise BadRequest(f"can't publish a post that is {st.replace('_', ' ')}")
    e["publish_now_requested"] = pub_stage._iso(pub_stage.utcnow())
    _clear(e, "needs_decision", "retry")
    lines.append("Publish now requested")
    return lines


def kick_publish(cfg: Config, eid: str) -> None:
    """Run the publish engine for one entry in the background, so the page stays responsive during an upload."""
    def go():
        try:
            pub_stage.process(cfg, ids=[eid], trigger="dashboard", log=lambda *a: None)
        except Exception as ex:  # noqa: BLE001
            print(f"publish now failed for {eid}: {type(ex).__name__}: {pub_stage.safe_error(ex)}")
    threading.Thread(target=go, daemon=True, name=f"publish-{eid}").start()


_ACC: dict = {"at": 0.0, "data": None}
_ACC_LOCK = threading.Lock()


def _account(cfg: Config, platform: str) -> dict:
    from ..publish.base import get_publisher
    try:
        pub = get_publisher(platform, cfg)
    except ModuleNotFoundError as e:
        if (e.name or "").endswith(f".publish.{platform}"):
            return {"platform": platform, "built": False, "ok": False, "detail": "publisher not built yet"}
        return {"platform": platform, "built": True, "ok": False, "detail": f"can't load: missing {e.name}"}
    except Exception as e:  # noqa: BLE001
        return {"platform": platform, "built": True, "ok": False,
                "detail": f"can't load: {type(e).__name__}: {pub_stage.safe_error(e)}"}
    st = pub.auth_status()
    return {"platform": platform, "built": True, "ok": bool(st.ok), "account": st.account,
            "detail": pub_stage.safe_error(st.detail or ""), "can_publish_publicly": st.can_publish_publicly,
            "native_scheduling": st.native_scheduling, "expires_at": st.expires_at}


def accounts(cfg: Config, refresh: bool = False) -> list[dict]:
    with _ACC_LOCK:
        if not refresh and _ACC["data"] is not None and time.time() - _ACC["at"] < 60:
            return _ACC["data"]
    ex = ThreadPoolExecutor(max_workers=3)
    futs = {p: ex.submit(_account, cfg, p) for p in cal_mod.PLATFORMS}
    out = []
    for p, f in futs.items():
        try:
            out.append(f.result(timeout=10))
        except FutureTimeout:
            out.append({"platform": p, "built": True, "ok": False, "detail": "account check timed out"})
        except Exception as e:  # noqa: BLE001
            out.append({"platform": p, "built": True, "ok": False,
                        "detail": f"account check failed: {type(e).__name__}: {pub_stage.safe_error(e)}"})
    ex.shutdown(wait=False)
    with _ACC_LOCK:
        _ACC.update(at=time.time(), data=out)
    return out


def tiktok_creator_info(cfg: Config) -> dict:
    """TikTok requires the post screen to show fresh creator info (nickname, allowed audiences, disabled toggles)."""
    def go():
        from ..publish.base import get_publisher
        pub = get_publisher("tiktok", cfg)
        if not hasattr(pub, "creator_info"):
            raise RuntimeError("the TikTok publisher has no creator_info")
        return pub.creator_info()
    ex = ThreadPoolExecutor(max_workers=1)
    try:
        return {"ok": True, **ex.submit(go).result(timeout=15)}
    except FutureTimeout:
        return {"ok": False, "error": "TikTok didn't answer in time"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {pub_stage.safe_error(e)}"}
    finally:
        ex.shutdown(wait=False)


def approve_many(cfg: Config, ids: list[str]) -> dict:
    mine, _ = sched.zones(cfg.merlin)
    done, skipped = [], []
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        for e in cal["entries"]:
            if e["id"] not in ids:
                continue
            if e["platform"] == "tiktok" and tiktok_direct(cfg) and tiktok_problem(e):
                skipped.append(e["id"])
            elif e["status"] in ("draft", "ready_for_approval") and datetime.fromisoformat(e["planned_at"]) > datetime.now(mine):
                e["status"] = "approved"
                cal_mod.log(e, "approved (bulk)", by="you")
                done.append(dict(e))
            else:
                skipped.append(e["id"])
    for e in done:
        _sync_package(cfg, e)
    return {"approved": len(done), "skipped": skipped}


def make_handler(cfg: Config):
    data_root = cfg.data_dir.resolve()

    class Handler(BaseHTTPRequestHandler):
        server_version = "PantheonDashboard/0.1"

        def log_message(self, fmt, *args):
            if not (args and str(args[1]).startswith(("200", "206", "304"))):
                super().log_message(fmt, *args)

        def _json(self, obj, status=HTTPStatus.OK):
            body = json.dumps(obj, default=str, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _file(self, path: Path, ctype: str | None = None):
            if not path.is_file():
                return self.send_error(HTTPStatus.NOT_FOUND)
            size = path.stat().st_size
            ctype = ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            start, end = 0, size - 1
            m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    return self.end_headers()
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            try:
                with open(path, "rb") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        buf = f.read(min(CHUNK, left))
                        if not buf:
                            break
                        self.wfile.write(buf)
                        left -= len(buf)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _trusted(self, post: bool) -> bool:
            port = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if self.headers.get("Host", "") not in hosts:
                return False
            origin = self.headers.get("Origin")
            if origin and origin not in {f"http://{h}" for h in hosts}:
                return False
            if post and not self.headers.get("Content-Type", "").startswith("application/json"):
                return False
            return True

        def do_GET(self):
            if not self._trusted(False):
                return self.send_error(HTTPStatus.FORBIDDEN)
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                return self._file(PAGE, "text/html; charset=utf-8")
            if path == "/api/state":
                return self._json(state(cfg))
            if path == "/api/library":
                return self._json(library(cfg))
            if path == "/api/tiktok/creator_info":
                return self._json(tiktok_creator_info(cfg))
            if path == "/api/accounts":
                return self._json(accounts(cfg, refresh="refresh=1" in self.path))
            if path.startswith("/files/"):
                from urllib.parse import unquote
                p = (data_root / unquote(path[len("/files/"):])).resolve()
                if data_root not in p.parents or p.suffix.lower() not in ALLOWED_EXT:
                    return self.send_error(HTTPStatus.FORBIDDEN)
                ctype = "video/mp4" if p.suffix.lower() in (".mov", ".mp4") else None
                if p.suffix.lower() == ".json":
                    ctype = "application/json; charset=utf-8"
                if p.suffix.lower() == ".md":
                    ctype = "text/plain; charset=utf-8"
                return self._file(p, ctype)
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):
            if not self._trusted(True):
                return self._json({"ok": False, "error": "request refused (not from the dashboard page)"},
                                  HTTPStatus.FORBIDDEN)
            try:
                n = int(self.headers.get("Content-Length", 0))
                if n > 1_000_000:
                    raise BadRequest("payload too large")
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/api/entry":
                    entry = update_entry(cfg, body)
                    if entry.get("publish_now_requested"):
                        kick_publish(cfg, entry["id"])
                    return self._json({"ok": True, "entry": entry})
                if self.path == "/api/dry_run":
                    ids = [str(i) for i in body.get("ids", [])][:200]
                    r = pub_stage.dry_run(cfg, ids=ids, log=lambda *a: None)
                    return self._json({"ok": True, **{k: r[k] for k in ("checked", "ok", "problems")},
                                       "results": r["results"]})
                if self.path == "/api/approve":
                    return self._json({"ok": True, **approve_many(cfg, list(body.get("ids", [])))})
                if self.path == "/api/scheduler":
                    return self._json(scheduler_switch(cfg, body.get("action")))
                if self.path == "/api/remove":
                    ids = [str(i) for i in body["ids"]][:1000] if body.get("ids") is not None else None
                    gone = cal_mod.remove_entries(cfg, ids=ids)
                    if ids and len(gone) < len(ids):
                        return self._json({"ok": False, "removed": len(gone),
                                           "error": "only cancelled posts can be removed (and not while a platform "
                                                    "cancel is still pending)"}, HTTPStatus.BAD_REQUEST)
                    return self._json({"ok": True, "removed": len(gone)})
                return self.send_error(HTTPStatus.NOT_FOUND)
            except (BadRequest, ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
                return self._json({"ok": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)

    return Handler


def serve(cfg: Config, port: int = 8770, log=print) -> None:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(cfg))
    log(f"Pantheon dashboard: http://127.0.0.1:{port}  (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
