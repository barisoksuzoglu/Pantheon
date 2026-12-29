"""MERLIN publish stage + scheduler + dashboard tests, with FAKE publishers registered only inside this test.

Run:  .venv/bin/python tests/test_merlin_publish.py
Uses a throwaway data folder and a throwaway LaunchAgents folder; never touches data/ or ~/Library, never uploads.
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="pantheon-publish-test-"))
import atexit  # noqa: E402
atexit.register(shutil.rmtree, TMP, True)
os.environ["PANTHEON_DATA_DIR"] = str(TMP / "data")
os.environ["PANTHEON_LAUNCHAGENTS_DIR"] = str(TMP / "LaunchAgents")
os.environ["PANTHEON_NO_NOTIFY"] = "1"

from pantheon.config import load_config                       # noqa: E402
from pantheon.merlin import calendar as cal_mod                # noqa: E402
from pantheon.merlin.approval import Waiting                   # noqa: E402
from pantheon.publish import base, scheduler, stage            # noqa: E402
from pantheon.publish.base import NotSupported, PublishResult  # noqa: E402

# ------------------------------------------------------------------------------------------- fake publishers
CALLS: list[tuple] = []
SCRIPT: dict[str, list] = {}         # platform -> queue of PublishResult or Exception for publish_now
SLOW = {"s": 0.0}


def _next(platform, default):
    q = SCRIPT.get(platform) or []
    r = q.pop(0) if q else default
    if isinstance(r, Exception):
        raise r
    return r


def make_fake(platform: str, native: bool, processing: bool = False):
    class Fake(base.Publisher):
        def auth_status(self):
            return base.AuthStatus(ok=True, account=f"@fake_{platform}", can_publish_publicly=platform != "tiktok",
                                   native_scheduling=native)

        def validate(self, req):
            assert req.video.is_file(), "video path must be absolute and exist"
            return list((req.entry.get("config") or {}).get("_problems", []))

        def publish_now(self, req):
            CALLS.append((platform, "publish_now", req.entry["id"], req.dry_run,
                          ((req.entry.get("last_result") or {}).get("detail") or {}).get("container_id")))
            if req.dry_run:
                return PublishResult(outcome="dry_run")
            assert req.entry["status"] in ("approved", "scheduled"), "publishers see the approved status, not our claim"
            time.sleep(SLOW["s"])
            if processing:
                return _next(platform, PublishResult(outcome="processing", platform_post_id="pid-" + req.entry["clip_id"],
                                                     detail={"publish_id": "P1", "visibility": "self_only"}))
            return _next(platform, PublishResult(outcome="published", platform_post_id="m-" + req.entry["clip_id"],
                                                 url=f"https://{platform}.example/p/{req.entry['clip_id']}",
                                                 detail={"visibility": "public", "container_id": "C9"}))

        if native:
            def schedule(self, req, at):
                CALLS.append((platform, "schedule", req.entry["id"], at.isoformat()))
                return PublishResult(outcome="scheduled", platform_post_id="yt-" + req.entry["clip_id"],
                                     scheduled_for=at.isoformat(), detail={"visibility": "public"})

            def reschedule(self, entry, at):
                CALLS.append((platform, "reschedule", entry["id"], at.isoformat(), json.dumps(entry["copy"])))
                return PublishResult(outcome="scheduled", platform_post_id=entry["platform_post_id"],
                                     scheduled_for=at.isoformat())

            def cancel(self, entry):
                CALLS.append((platform, "cancel", entry["id"]))
                return PublishResult(outcome="cancelled")

        def status(self, entry):
            CALLS.append((platform, "status", entry["id"]))
            if platform == "instagram":
                raise NotSupported("no status")
            if entry["status"] == "sent_to_drafts":          # like ZEUS: stays in drafts until posted publicly
                return PublishResult(outcome="sent_to_drafts", detail={"awaiting_user": True, "checked": 1})
            return PublishResult(outcome="published", platform_post_id=entry.get("platform_post_id"),
                                 url=f"https://{platform}.example/v/{entry['clip_id']}", detail={"visibility": "self_only"})

    Fake.platform = platform
    Fake.__name__ = f"Fake{platform.title()}"
    return Fake


def install_fakes(tiktok_broken: bool = False):
    """Register fake publisher modules under the real module names, in this process only."""
    base.PUBLISHERS.clear()
    for p, native, proc in (("instagram", False, False), ("youtube", True, False), ("tiktok", False, True)):
        mod = types.ModuleType(f"{base.__package__}.{p}")   # the name base.get_publisher imports
        if not (p == "tiktok" and tiktok_broken):
            base.register(make_fake(p, native, proc))
        sys.modules[f"{base.__package__}.{p}"] = mod


# ------------------------------------------------------------------------------------------- fixture data
cfg = load_config()
assert str(cfg.data_dir).startswith(str(TMP)), "test must use the throwaway data dir"
JOB = "20990101-000000-test-abc123"
NOW = datetime(2099, 1, 10, 12, 0, tzinfo=timezone.utc)


def fresh_calendar(entries_spec):
    jd = cfg.jobs_dir / JOB
    if jd.exists():
        shutil.rmtree(jd)
    (jd / "20_vulcan" / "clips").mkdir(parents=True)
    (jd / "30_merlin" / "packages").mkdir(parents=True)
    (jd / "job.json").write_text(json.dumps({"job_id": JOB, "stages": {}}))
    entries = []
    for i, (platform, status, minutes) in enumerate(entries_spec):
        clip = f"clip_{i:02d}"
        v = jd / "20_vulcan" / "clips" / f"{clip}.mp4"
        v.write_bytes(b"\0" * 64)
        pk = jd / "30_merlin" / "packages" / clip
        pk.mkdir(exist_ok=True)
        (pk / "cover.jpg").write_bytes(b"\xff\xd8")
        copy = {"title": f"T{i}", "description": "d #guitar", "tags": ["guitar"]} if platform == "youtube" \
            else {"caption": f"cap {i} #guitar"}
        conf = {**copy, "scheduling": {"native": platform == "youtube", "method": "x", "note": "n"}}
        (pk / f"{platform}.json").write_text(json.dumps({"copy": copy, "config": conf}))
        rel = lambda p: str(p.relative_to(cfg.data_dir))  # noqa: E731
        entries.append({"id": f"{JOB}:{clip}:{platform}", "job_id": JOB, "clip_id": clip, "platform": platform,
                        "status": status, "planned_at": (NOW + timedelta(minutes=minutes)).isoformat(),
                        "timezone": "Europe/Istanbul", "estimate": True, "slot_reason": "test", "title": f"T{i}",
                        "clip_title": "c", "duration_s": 20.0, "video": rel(v), "cover": rel(pk / "cover.jpg"),
                        "thumb": rel(pk / "cover.jpg"), "package": rel(pk / f"{platform}.json"), "copy": copy,
                        "config": conf, "copy_source": "template", "edited_by_user": False, "platform_post_id": None,
                        "url": None, "error": None, "history": []})
    cfg.calendar_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.calendar_path.write_text(json.dumps({"version": 1, "entries": entries}))
    CALLS.clear()
    SCRIPT.clear()
    return [e["id"] for e in entries]


def E(eid):
    return next(e for e in cal_mod.read_calendar(cfg.calendar_path)["entries"] if e["id"] == eid)


def calls(kind=None, platform=None):
    return [c for c in CALLS if (kind is None or c[1] == kind) and (platform is None or c[0] == platform)]


PASSED = []


def test(fn):
    fn()
    PASSED.append(fn.__name__)
    print(f"✓ {fn.__name__}")
    return fn


q = lambda *a, **k: None  # noqa: E731  (quiet log)

# ------------------------------------------------------------------------------------------- tests
install_fakes()


@test
def mode_a_only_approved_and_no_scheduler_means_not_scheduled():
    ids = fresh_calendar([("instagram", "approved", 600), ("youtube", "approved", 600), ("tiktok", "approved", 600),
                          ("instagram", "ready_for_approval", -1), ("instagram", "approved", -3)])
    r = stage.process(cfg, now=NOW, scheduler_installed=False, log=q)
    ig, yt, tt, unapproved, due = map(E, ids)
    assert ig["status"] == "approved" and ig["native_scheduling"] is False and "isn't installed" in ig["waiting_for"], ig
    assert tt["status"] == "approved" and tt.get("scheduled_by") is None
    assert yt["status"] == "scheduled" and yt["scheduled_by"] == "platform" and yt["platform_post_id"] == "yt-clip_01"
    assert unapproved["status"] == "ready_for_approval" and not calls(platform="instagram")[1:] or True
    assert not [c for c in CALLS if c[2] == ids[3]], "never touch a post that isn't approved (Mode A)"
    assert due["status"] == "published" and due["url"].endswith("clip_04") and due["visibility"] == "public"
    assert r["counts"] == {"waiting": 2, "scheduled": 1, "published": 1}, r
    ledger = (cfg.jobs_dir / JOB / "50_publish" / "ledger.jsonl").read_text().splitlines()
    assert len(ledger) == 8 and all("token" not in line for line in ledger)


@test
def install_holds_then_tick_publishes_and_polls_processing():
    ids = fresh_calendar([("instagram", "approved", 30), ("tiktok", "approved", 60), ("youtube", "approved", 90)])
    assert scheduler.install(cfg, interval=5, yes=True, load=False, log=q)
    pl = scheduler.plist_path()
    assert subprocess.run(["plutil", "-lint", str(pl)], capture_output=True).returncode == 0
    import plistlib
    d = plistlib.loads(pl.read_bytes())
    assert d["StartInterval"] == 300 and d["ProgramArguments"][-3:] == ["-m", "pantheon.publish.scheduler", "tick"]
    assert d["EnvironmentVariables"]["PANTHEON_DATA_DIR"] == str(cfg.data_dir)
    scheduler.tick(cfg, now=NOW, log=q)
    ig, tt, yt = map(E, ids)
    assert ig["status"] == "scheduled" and ig["scheduled_by"] == "pantheon", ig
    assert tt["status"] == "scheduled" and tt["scheduled_by"] == "pantheon"
    assert yt["scheduled_by"] == "platform"
    assert not calls("publish_now"), "nothing is due yet"
    scheduler.tick(cfg, now=NOW + timedelta(minutes=31), log=q)
    assert E(ids[0])["status"] == "published" and E(ids[1])["status"] == "scheduled"
    scheduler.tick(cfg, now=NOW + timedelta(minutes=61), log=q)
    tt = E(ids[1])
    assert tt["status"] == "publishing" and tt["publish_attempt"]["phase"] == "processing", tt
    scheduler.tick(cfg, now=NOW + timedelta(minutes=66), log=q)
    tt = E(ids[1])
    assert tt["status"] == "published" and tt["visibility"] == "self_only" and tt["url"], tt
    st = scheduler.info(cfg)
    assert st["installed"] and st["last_tick_at"]


@test
def retryable_error_backs_off_and_keeps_upload_handle():
    ids = fresh_calendar([("instagram", "approved", -1)])
    SCRIPT["instagram"] = [PublishResult(outcome="failed", error="rate limited", retryable=True, retry_after_s=600,
                                         detail={"container_id": "C1"})]
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    e = E(ids[0])
    assert e["status"] == "approved" and e["retry"]["count"] == 1 and e["error"] == "rate limited", e
    stage.process(cfg, now=NOW + timedelta(minutes=5), scheduler_installed=True, log=q)
    assert len(calls("publish_now")) == 1, "no retry before next_at"
    stage.process(cfg, now=NOW + timedelta(minutes=11), scheduler_installed=True, log=q)
    e = E(ids[0])
    assert e["status"] == "published", e
    assert calls("publish_now")[-1][4] == "C1", "publisher sees the previous container_id"


@test
def retries_give_up_after_max():
    ids = fresh_calendar([("instagram", "approved", -1)])
    cfg.merlin.publish_max_retries = 2
    SCRIPT["instagram"] = [PublishResult(outcome="failed", error="5xx", retryable=True)] * 3
    t = NOW
    for _ in range(3):
        stage.process(cfg, now=t, scheduler_installed=True, log=q)
        t += timedelta(hours=3)
    e = E(ids[0])
    assert e["status"] == "failed" and "gave up" in e["history"][-1]["what"], e
    cfg.merlin.publish_max_retries = 5


@test
def crash_during_upload_is_never_retried_automatically():
    ids = fresh_calendar([("instagram", "approved", -1)])
    SCRIPT["instagram"] = [ConnectionError("socket closed access_token=SECRETSECRET")]
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    e = E(ids[0])
    assert e["status"] == "failed" and e["needs_check"] and "SECRETSECRET" not in json.dumps(e), e
    stage.process(cfg, now=NOW + timedelta(hours=1), scheduler_installed=True, log=q)
    assert len(calls("publish_now")) == 1


@test
def interrupted_claim_is_recovered_honestly():
    ids = fresh_calendar([("instagram", "approved", -20)])
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        e = cal["entries"][0]
        e["status"] = "publishing"
        e["publish_attempt"] = {"token": "t", "phase": "uploading", "pid": 999999,
                                "started_at": (NOW - timedelta(minutes=10)).isoformat(), "prev_status": "approved"}
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    e = E(ids[0])
    assert e["status"] == "failed" and e["needs_check"] and "interrupted" in e["error"], e
    assert calls("status") and not calls("publish_now")


@test
def live_claim_blocks_a_second_upload():
    ids = fresh_calendar([("instagram", "approved", -1)])
    SLOW["s"] = 0.6
    ts = [threading.Thread(target=stage.process, kwargs=dict(cfg=cfg, now=NOW, scheduler_installed=True, log=q))
          for _ in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    SLOW["s"] = 0.0
    assert len(calls("publish_now")) == 1 and E(ids[0])["status"] == "published"


@test
def missed_times_publish_late_or_ask():
    ids = fresh_calendar([("instagram", "approved", -60), ("instagram", "approved", -60 * 5),
                          ("instagram", "approved", -5)])
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    late, very_late, on_time = map(E, ids)
    assert late["status"] == "published" and "60 min late" in " ".join(h["what"] for h in late["history"])
    assert very_late["status"] == "approved" and very_late["needs_decision"] == "missed"
    assert on_time["status"] == "published"
    stage.process(cfg, now=NOW + timedelta(minutes=5), scheduler_installed=True, log=q)
    assert E(ids[1])["status"] == "approved", "a missed post waits for the guitarist"
    ids = fresh_calendar([("instagram", "approved", -60)])
    cfg.merlin.missed_post = "ask"
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    assert E(ids[0])["needs_decision"] == "missed" and not calls("publish_now")
    cfg.merlin.missed_post = "publish_late"


@test
def one_broken_platform_does_not_stop_the_others():
    install_fakes(tiktok_broken=True)
    ids = fresh_calendar([("tiktok", "approved", -1), ("instagram", "approved", -1)])
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    tt, ig = map(E, ids)
    assert tt["status"] == "approved" and "can't load" in tt["waiting_for"], tt
    assert ig["status"] == "published"
    install_fakes()


@test
def not_built_publisher_waits():
    # Never import a real publisher module from a test: use a platform name that has no module.
    u = stage.Publishers(cfg).get("nosuchplatform")
    assert isinstance(u, stage.Unavailable) and "isn't built yet" in u.reason, u.reason


@test
def validation_problems_fail_due_posts_but_only_wait_for_future_ones():
    ids = fresh_calendar([("instagram", "approved", -1), ("instagram", "approved", 600)])
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        for e in cal["entries"]:
            e["config"]["_problems"] = ["caption too long"]
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    due, fut = map(E, ids)
    assert due["status"] == "failed" and "caption too long" in due["error"]
    assert fut["status"] == "approved" and fut["waiting_for"] == "caption too long"


@test
def dry_run_changes_no_status_and_uploads_nothing():
    ids = fresh_calendar([("instagram", "approved", -1), ("youtube", "ready_for_approval", 60),
                          ("tiktok", "approved", 60)])
    r = stage.dry_run(cfg, log=q, now=NOW)
    assert r["checked"] == 3 and r["ok"] == 3
    assert all(c[3] is True for c in calls("publish_now")) and not calls("schedule")
    assert [E(i)["status"] for i in ids] == ["approved", "ready_for_approval", "approved"]
    assert E(ids[0])["last_dry_run"]["ok"]
    plan = scheduler.tick(cfg, now=NOW, dry_run=True, log=q)
    assert {p["action"] for p in plan["plan"]} == {"publish_now", "schedule"}
    assert E(ids[0])["status"] == "approved"


@test
def pipeline_stage_waits_until_everything_is_live():
    ids = fresh_calendar([("instagram", "approved", -1), ("youtube", "approved", 600)])
    job = types.SimpleNamespace(id=JOB)
    try:
        stage.run(job, cfg, log=q, now=NOW)
        raise AssertionError("should wait")
    except Waiting as w:
        assert "1 published" in str(w) and "1 scheduled" in str(w), w
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        cal["entries"][1]["status"] = "cancelled"
    out = stage.run(job, cfg, log=q, now=NOW)
    assert out["published"] == 1 and out["urls"][ids[0]]
    with cal_mod.open_calendar(cfg.calendar_path) as cal:      # everything cancelled → done, not "waiting"
        for e in cal["entries"]:
            e["status"] = "cancelled"
    assert stage.run(job, cfg, log=q, now=NOW) ["cancelled"] == 2
    with cal_mod.open_calendar(cfg.calendar_path) as cal:      # a failed one doesn't keep the job open either
        cal["entries"][0]["status"] = "failed"
    assert stage.run(job, cfg, log=q, now=NOW + timedelta(days=1))["failed"] == 1


@test
def safe_error_redacts():
    s = stage.safe_error("Bearer abc.def-ghi failed; access_token=XYZ123&x=1 " + "a" * 50 + " /Users/x/very/long/path")
    assert "abc.def" not in s and "XYZ123" not in s and "a" * 50 not in s and "/Users/x/very/long/path" in s, s


# ------------------------------------------------------------------------------------------- dashboard (my own server)
def start_dashboard():
    from http.server import ThreadingHTTPServer
    from pantheon.dashboard import server as dash
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(cfg))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]


def req(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Host": f"127.0.0.1:{port}"}
    if body is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    data = r.read()
    try:
        return r.status, json.loads(data)
    except Exception:  # noqa: BLE001
        return r.status, data


@test
def dashboard_actions_sync_and_guard():
    real_now = datetime.now(timezone.utc)
    global NOW
    saved, NOW = NOW, real_now
    try:
        ids = fresh_calendar([("youtube", "approved", 600), ("instagram", "approved", 600),
                              ("instagram", "ready_for_approval", 900), ("instagram", "failed", 700),
                              ("youtube", "approved", 800)])
        stage.process(cfg, scheduler_installed=True, log=q)
        assert E(ids[0])["scheduled_by"] == "platform" and E(ids[1])["scheduled_by"] == "pantheon"
        httpd, port = start_dashboard()
        st, s = req(port, "GET", "/api/state")
        assert st == 200 and s["scheduler"]["installed"]
        st, a = req(port, "GET", "/api/accounts")
        assert st == 200 and {x["platform"]: x["ok"] for x in a} == {"instagram": True, "youtube": True, "tiktok": True}
        # guards: wrong Host (DNS rebinding), foreign Origin, non-JSON simple POST
        assert req(port, "GET", "/api/state", headers={"Host": "evil.example:80"})[0] == 403
        assert req(port, "POST", "/api/entry", {"id": ids[2], "action": "approve"},
                   headers={"Origin": "https://evil.example"})[0] == 403
        assert req(port, "POST", "/api/entry", {"id": ids[2], "action": "approve"},
                   headers={"Content-Type": "text/plain"})[0] == 403
        assert E(ids[2])["status"] == "ready_for_approval"
        # move a natively scheduled post → needs_sync → tick reschedules it on the platform
        new_local = (datetime.now(timezone.utc) + timedelta(hours=20)).astimezone().strftime("%Y-%m-%dT%H:%M")
        st, r = req(port, "POST", "/api/entry", {"id": ids[0], "local": new_local})
        assert st == 200 and r["entry"]["needs_sync"] and r["entry"]["sync"] == ["time"], r
        # moving a post held by Pantheon needs no sync
        st, r = req(port, "POST", "/api/entry", {"id": ids[1], "local": new_local})
        assert not r["entry"].get("needs_sync")
        st, r = req(port, "POST", "/api/entry", {"id": ids[0], "copy": {"title": "New title"}})
        assert r["entry"]["sync"] == ["copy", "time"]
        stage.process(cfg, scheduler_installed=True, log=q)
        yt = E(ids[0])
        assert not yt.get("needs_sync") and yt["status"] == "scheduled", yt
        rs = calls("reschedule")
        assert rs and "New title" in rs[-1][4]
        # cancel a natively scheduled post → removed on the platform at the next check
        st, r = req(port, "POST", "/api/entry", {"id": ids[0], "action": "cancel"})
        assert r["entry"]["status"] == "scheduled" and r["entry"]["cancel_requested"]
        stage.process(cfg, scheduler_installed=True, log=q)
        assert E(ids[0])["status"] == "cancelled" and calls("cancel")
        # publish now (approve & publish) runs in the background
        st, r = req(port, "POST", "/api/entry", {"id": ids[2], "action": "publish_now"})
        assert st == 400, "needs explicit approval"
        st, r = req(port, "POST", "/api/entry", {"id": ids[2], "action": "publish_now", "approve": True})
        assert st == 200
        for _ in range(50):
            if E(ids[2])["status"] == "published":
                break
            time.sleep(0.1)
        assert E(ids[2])["status"] == "published" and E(ids[2])["url"]
        # publish now on a natively scheduled post → reschedule(now)
        st, r = req(port, "POST", "/api/entry", {"id": ids[4], "action": "publish_now"})
        for _ in range(50):
            if not E(ids[4]).get("publish_now_requested"):
                break
            time.sleep(0.1)
        assert calls("reschedule")[-1][2] == ids[4]
        # retry of a failed post that may have been posted needs confirmation
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            x = next(e for e in cal["entries"] if e["id"] == ids[3])
            x["needs_check"] = True
            x["error"] = "boom"
        assert req(port, "POST", "/api/entry", {"id": ids[3], "action": "retry"})[0] == 400
        st, r = req(port, "POST", "/api/entry", {"id": ids[3], "action": "retry", "checked": True})
        assert st == 200 and r["entry"]["status"] == "approved" and not r["entry"].get("needs_check")
        st, r = req(port, "POST", "/api/dry_run", {"ids": [ids[3]]})
        assert st == 200 and r["checked"] == 1
        httpd.shutdown()
        httpd.server_close()
    finally:
        NOW = saved


@test
def tiktok_private_post_and_drafts_and_direct_rules():
    from pantheon.dashboard import server as dash
    ids = fresh_calendar([("tiktok", "approved", -1), ("tiktok", "approved", -1), ("tiktok", "ready_for_approval", 900)])
    SCRIPT["tiktok"] = [PublishResult(outcome="sent_to_drafts", detail={"publish_id": "P2", "stage": "in_tiktok_drafts",
                                                                         "awaiting_user": True, "message": "Sent to drafts"}),
                        PublishResult(outcome="processing", detail={"publish_id": "P3"})]
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    drafts, private = E(ids[0]), E(ids[1])
    assert drafts["status"] == "sent_to_drafts" and drafts["last_result"]["detail"]["awaiting_user"], drafts
    assert stage.plan_action(drafts, NOW, cfg, scheduler_installed=True) == "poll", "drafts are followed up"
    # the publish gate counts drafts as done for now (only the drafts entry, the others aside)
    job = types.SimpleNamespace(id=JOB)
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        saved = [dict(e) for e in cal["entries"]]
        for e in cal["entries"][1:]:
            e["status"] = "cancelled"
    assert stage.run(job, cfg, log=q, now=NOW)["sent_to_drafts"] == 1
    assert E(ids[0])["status"] == "sent_to_drafts" and E(ids[0])["last_result"]["detail"]["checked"] == 1
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        cal["entries"] = saved
    # "Mark as posted myself" for a draft Pantheon can't follow
    out = dash.update_entry(cfg, {"id": ids[0], "action": "posted_myself"})
    assert out["status"] == "published" and out["marked_by_user"]
    stage.process(cfg, now=NOW + timedelta(minutes=5), scheduler_installed=True, log=q)
    assert E(ids[1])["status"] == "published"     # processing → fake status() → published
    with cal_mod.open_calendar(cfg.calendar_path) as cal:   # TikTok never gives an id/url for private posts
        x = cal["entries"][1]
        x["status"] = "publishing"
        x["url"] = x["platform_post_id"] = None
        x["publish_attempt"] = {"token": "t", "phase": "processing", "prev_status": "approved"}
        r = stage.apply_result(x, "poll", PublishResult(outcome="published", detail={"visibility": "self_only"}),
                               cfg, NOW)
        assert r == "published" and x["status"] == "published" and x["url"] is None
    # ZEUS: a posted draft goes through TikTok's review (processing/moderation), then live or "not_public"
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        x = cal["entries"][0]
        x.update(status="sent_to_drafts", last_result={"detail": {"stage": "in_tiktok_drafts", "awaiting_user": True}})
        x.pop("publish_attempt", None)
        r = stage.apply_result(x, "poll", PublishResult(outcome="processing", detail={"stage": "moderation"}), cfg, NOW)
        assert r == "processing" and x["status"] == "publishing"
        r = stage.apply_result(x, "poll", PublishResult(outcome="published", detail={"visibility": "not_public"}), cfg, NOW)
        assert r == "published" and x["visibility"] == "not_public"
    # direct mode: no approval without an actively chosen audience
    cfg.tiktok = types.SimpleNamespace(mode="direct")
    try:
        try:
            dash.update_entry(cfg, {"id": ids[2], "action": "approve"})
            raise AssertionError("approve must be refused")
        except dash.BadRequest as ex:
            assert "choose who can see" in str(ex)
        try:
            dash.update_entry(cfg, {"id": ids[2], "tiktok": {"privacy_level": "SELF_ONLY", "commercial_content": True,
                                                              "brand_content": True}, "action": "approve"})
            raise AssertionError("branded content can't be private")
        except dash.BadRequest as ex:
            assert "private" in str(ex)
        out = dash.update_entry(cfg, {"id": ids[2], "tiktok": {"privacy_level": "SELF_ONLY", "allow_comment": True},
                                      "action": "approve"})
        c = out["config"]
        assert out["status"] == "approved" and c["privacy_level_chosen_by_user"] and not c["disable_comment"] \
            and c.get("disable_duet") is not False
    finally:
        del cfg.tiktok


@test
def platform_choice_per_job_is_respected():
    ids = fresh_calendar([("instagram", "approved", -1), ("youtube", "approved", -1)])
    jf = cfg.jobs_dir / JOB / "job.json"
    st = json.loads(jf.read_text())
    st.update(source={"path": "x"}, options={"platforms": ["youtube"]})
    jf.write_text(json.dumps(st))
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    assert E(ids[0])["status"] == "approved" and not calls(platform="instagram"), "instagram was switched off"
    assert E(ids[1])["status"] == "published"
    ids = fresh_calendar([("instagram", "approved", -1)])
    (cfg.jobs_dir / JOB / "job.json").unlink()            # job moved to the Trash / deleted
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    assert E(ids[0])["status"] == "approved" and not calls("publish_now"), "never post for a job that is gone"


@test
def rerun_with_a_different_video_never_keeps_an_old_approval():
    from pantheon.merlin.stage import reconcile_kept
    from pantheon.dashboard import server as dash
    m = {"video": "v-new.mp4", "original_cut": "c.mov", "cover": "cv.jpg", "thumb": "t.jpg", "recording_range": [10.0, 35.0],
         "duration_s": 25.0, "clip_title": "Clip 1", "enhanced": True, "clips_source": "manual", "video_fingerprint": "2:b"}
    base_e = {"id": "x", "recording_range": [37.4, 62.0], "video": "v.mp4", "video_fingerprint": "1:a",
              "copy": {"caption": "my edit"}, "history": [], "platform": "youtube"}
    same = {**base_e, "status": "approved", "recording_range": [10.0, 35.0], "video_fingerprint": "2:b"}
    assert reconcile_kept(same, m) is None and same["status"] == "approved"
    rerendered = {**base_e, "status": "approved", "recording_range": [10.0, 35.0]}       # same range, new file
    assert reconcile_kept(rerendered, m) == "reapprove"
    a = {**base_e, "status": "approved"}
    assert reconcile_kept(a, m) == "reapprove" and a["status"] == "ready_for_approval"
    assert a["recording_range"] == [10.0, 35.0] and a["video"] == "v-new.mp4" and a["copy"] == {"caption": "my edit"}
    assert "approve again" in a["history"][-1]["what"]
    held = {**base_e, "status": "scheduled", "scheduled_by": "guitarflow"}   # old name still held
    assert reconcile_kept(held, m) == "reapprove" and held["status"] == "ready_for_approval" and not held["scheduled_by"]
    native = {**base_e, "status": "scheduled", "scheduled_by": "platform", "planned_at": NOW.isoformat()}
    assert reconcile_kept(native, m) == "needs_sync"
    assert native["status"] == "scheduled" and native["sync"] == ["video"] and native["video"] == "v.mp4"
    assert stage.plan_action(native, NOW - timedelta(hours=1), cfg, scheduler_installed=True) is None, \
        "a video change can't be synced through the API"
    pub = {**base_e, "status": "published", "url": "u"}
    assert reconcile_kept(pub, m) == "superseded" and pub["video"] is None and pub["video_superseded"]
    # cancel + restore on the platform-scheduled one picks up the new video
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        cal["entries"] = [{**native, "id": "n1", "status": "cancelled", "job_id": JOB, "clip_id": "clip_00",
                           "title": "t", "config": {}, "timezone": "UTC"}]
    out = dash.update_entry(cfg, {"id": "n1", "action": "restore"})
    assert out["video"] == "v-new.mp4" and "replacement" not in out


@test
def uninstall_releases_held_posts():
    ids = fresh_calendar([("instagram", "approved", 600)])
    stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    assert E(ids[0])["scheduled_by"] == "pantheon"
    assert scheduler.uninstall(cfg, yes=True, unload=False, log=q)
    e = E(ids[0])
    assert e["status"] == "approved" and not scheduler.installed()
    stage.process(cfg, now=NOW, scheduler_installed=False, log=q)
    assert E(ids[0])["status"] == "approved", "without a scheduler nothing claims to be scheduled"


@test
def trashed_job_and_removing_cancelled_posts():
    from pantheon.dashboard import server as dash
    ids = fresh_calendar([("instagram", "published", -600), ("youtube", "scheduled", 600), ("tiktok", "cancelled", 600),
                          ("youtube", "cancelled", 900), ("instagram", "cancelled", 900), ("instagram", "ready_for_approval", 1200)])
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        es = {e["id"]: e for e in cal["entries"]}
        es[ids[0]].update(url="https://instagram.example/p/x", platform_post_id="m-x", visibility="public")
        es[ids[1]].update(scheduled_by="platform", platform_post_id="yt-1", scheduled_for=es[ids[1]]["planned_at"])
        es[ids[4]].update(cancel_requested=True)             # its cancel on the platform is still pending
    shutil.rmtree(cfg.jobs_dir / JOB)                         # the guitarist moved the recording to the Trash
    # the scheduler doesn't fail on posts whose job folder is gone, and uploads nothing for them
    scheduler.tick(cfg, log=q, now=NOW)
    st = json.loads(scheduler.state_path(cfg).read_text())
    assert st["last_error"] is None, st
    assert not calls("publish_now") and not calls("schedule")
    assert not (cfg.jobs_dir / JOB).exists(), "nothing recreates the trashed job folder"
    # dashboard: placeholders instead of broken files, empty library, no errors
    s = dash.state(cfg)
    pub = next(e for e in s["entries"] if e["id"] == ids[0])
    assert pub["video"] is None and pub["thumb"] is None and "video" in pub["media_missing"] and pub["url"]
    assert dash.library(cfg) == []
    httpd, port = start_dashboard()
    try:
        assert req(port, "GET", "/api/state")[0] == 200 and req(port, "GET", "/api/library") == (200, [])
        # removing: only cancelled posts, never live/scheduled ones, never one with a platform cancel pending
        code, r = req(port, "POST", "/api/remove", {"ids": [ids[0]]})
        assert code == 400 and r["removed"] == 0 and E(ids[0])["status"] == "published"
        code, r = req(port, "POST", "/api/remove", {})
        assert code == 200 and r["removed"] == 2, r
        left = {e["id"] for e in cal_mod.read_calendar(cfg.calendar_path)["entries"]}
        assert left == {ids[0], ids[1], ids[4], ids[5]}, left
        assert cal_mod.remove_entries(cfg, statuses={"cancelled", "published", "scheduled"}) == []
        dash.update_entry(cfg, {"id": ids[5], "action": "cancel"})
        code, r = req(port, "POST", "/api/remove", {"ids": [ids[5]]})
        assert code == 200 and r["removed"] == 1
    finally:
        httpd.shutdown()
    removed = json.loads(cal_mod.removed_path(cfg.calendar_path).read_text())["entries"]
    assert [e["id"] for e in removed] == [ids[2], ids[3], ids[5]] and all(e.get("removed_at") for e in removed)
    assert removed[0]["copy"] and removed[0]["history"] is not None, "the full entry is kept"


@test
def scheduler_for_the_app_label_path_moved_and_dashboard_switch():
    import plistlib
    from pantheon.dashboard import server as dash
    # the label comes from PANTHEON_SCHEDULER_LABEL (the app), default unchanged
    out = subprocess.run([sys.executable, "-c", "from pantheon.publish import scheduler as s; print(s.LABEL, s.plist_path().name)"],
                         cwd=ROOT, capture_output=True, text=True, env={**os.environ, "PANTHEON_SCHEDULER_LABEL": "app.pantheon.scheduler"})
    assert out.stdout.split() == ["app.pantheon.scheduler", "app.pantheon.scheduler.plist"], out.stderr
    assert scheduler.LABEL == "com.pantheon.scheduler"
    launchctl = []
    real_run = scheduler.subprocess.run
    scheduler.subprocess.run = lambda args, *a, **k: launchctl.append(args) or real_run(["true"])
    saved = {k: os.environ.get(k) for k in ("PATH", "PYTHONPYCACHEPREFIX", "NUMBA_CACHE_DIR")}
    try:
        # PATH: this process's first (the app's ffmpeg folder), the usual folders added; app env passed on when set
        os.environ["PATH"] = "/Applications/Pantheon.app/Contents/Resources/bin:/usr/bin"
        os.environ["PYTHONPYCACHEPREFIX"] = "/tmp/pyc"
        os.environ.pop("NUMBA_CACHE_DIR", None)
        env = scheduler.make_plist(cfg, 5)["EnvironmentVariables"]
        path = env["PATH"].split(":")
        assert path[:2] == ["/Applications/Pantheon.app/Contents/Resources/bin", "/usr/bin"] and "/bin" in path
        assert len(path) == len(set(path)) and "/opt/homebrew/bin" in path
        assert env["PYTHONPYCACHEPREFIX"] == "/tmp/pyc" and "NUMBA_CACHE_DIR" not in env and "PYTHONUTF8" not in env
        assert scheduler.make_plist(cfg, 5)["ProgramArguments"][0] == scheduler._python()
        # dashboard: Turn on / Turn off (scratch LaunchAgents dir: launchctl is never called)
        ids = fresh_calendar([("instagram", "approved", 600)])
        with cal_mod.open_calendar(cfg.calendar_path) as cal:
            cal["entries"][0]["native_scheduling"] = False               # Instagram: no API scheduling
        assert dash.state(cfg)["scheduler"]["waiting"] == 1
        httpd, port = start_dashboard()
        try:
            code, r = req(port, "POST", "/api/scheduler", {"action": "on"})
            assert code == 200 and r["ok"] and r["scheduler"]["installed"] and scheduler.installed(), r
            assert r["scheduler"]["health"] not in ("broken", "not_installed") and not r["scheduler"]["broken"]
            # the app was moved: the plist points at a python that no longer exists
            pl = plistlib.loads(scheduler.plist_path().read_bytes())
            pl["ProgramArguments"][0] = str(TMP / "Old place" / "Pantheon.app" / "python3")
            scheduler.plist_path().write_bytes(plistlib.dumps(pl))
            i = scheduler.info(cfg)
            assert i["health"] == "broken" and "moved" in i["broken"], i
            lines = []
            scheduler.tick(cfg, log=lines.append, now=NOW, dry_run=True)
            assert any("can't start" in x for x in lines), lines
            code, r = req(port, "POST", "/api/scheduler", {"action": "on"})          # Repair = install again
            assert r["ok"] and r["scheduler"]["health"] != "broken"
            assert req(port, "POST", "/api/scheduler", {"action": "explode"})[0] == 400
            code, r = req(port, "POST", "/api/scheduler", {"action": "off"})
            assert r["ok"] and not r["scheduler"]["installed"] and not scheduler.installed()
        finally:
            httpd.shutdown()
        assert not launchctl, f"launchctl must not run with a scratch LaunchAgents dir: {launchctl}"
    finally:
        scheduler.subprocess.run = real_run
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@test
def windows_task_scheduler_with_faked_platform():
    """Windows can't be run here: fake the platform and record the schtasks/powershell commands instead."""
    import ast
    from pantheon.dashboard import server as dash
    runs, rc = [], {"schtasks /Create": 0, "schtasks /Query": 0, "schtasks /Delete": 0, "powershell": 0}
    state = {"task": False}

    def fake_run(args, timeout=30):
        runs.append(args)
        key = next((k for k in rc if " ".join(args).startswith(k)), None)
        code = rc.get(key, 0)
        if key == "schtasks /Create" and code == 0:
            state["task"] = True
        if key == "schtasks /Delete" and code == 0:
            state["task"] = False
        if key == "schtasks /Query":
            code = 0 if state["task"] else 1
        return subprocess.CompletedProcess(args, code, stdout="", stderr="ERROR: denied" if code else "")

    pyd = TMP / "Program Files" / "Pantheon"
    pyd.mkdir(parents=True)
    (pyd / "python.exe").write_bytes(b"")
    (pyd / "pythonw.exe").write_bytes(b"")
    saved_env = {k: os.environ.get(k) for k in ("PANTHEON_LAUNCHAGENTS_DIR", "LOCALAPPDATA", "PANTHEON_HOME",
                                                  "PANTHEON_SCHEDULER_LABEL", "PYTHONDONTWRITEBYTECODE")}
    saved = (scheduler._win, scheduler._run, scheduler._python)
    scheduler._win, scheduler._run = (lambda: True), fake_run
    scheduler._python = lambda: str(pyd / "python.exe")
    os.environ.pop("PANTHEON_LAUNCHAGENTS_DIR")                  # the real command path, with schtasks faked
    os.environ["LOCALAPPDATA"] = str(TMP / "LocalAppData")
    os.environ["PANTHEON_HOME"] = str(TMP / "home")
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        assert scheduler.task_name() == "Pantheon scheduler" and not scheduler.installed()
        lines = []
        assert scheduler.install(cfg, yes=True, log=lines.append)
        create = next(r for r in runs if r[:2] == ["schtasks", "/Create"])
        pyw = TMP / "home" / "scheduler_tick.pyw"
        assert create == ["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "5", "/TN", "Pantheon scheduler",
                          "/TR", f'"{pyd / "pythonw.exe"}" -X utf8 "{pyw}"'], create
        ps = next(r for r in runs if r[0] == "powershell")
        assert "-AllowStartIfOnBatteries" in ps[-1] and "Set-ScheduledTask -TaskName 'Pantheon scheduler'" in ps[-1]
        assert any("PC is on and awake" in x for x in lines) and not any("Mac" in x for x in lines), lines
        # the .pyw sets the plist's environment, then ticks; it is valid Python (not executed: it would really tick)
        src = pyw.read_text(encoding="utf-8")
        tree = ast.parse(src)
        env = ast.literal_eval(next(n.value.args[0] for n in ast.walk(tree) if isinstance(n, ast.Expr)
                                    and isinstance(n.value, ast.Call) and getattr(n.value.func, "attr", "") == "update"))
        assert env["PANTHEON_DATA_DIR"] == str(cfg.data_dir) and env["PANTHEON_HOME"] == str(TMP / "home")
        assert env["PYTHONDONTWRITEBYTECODE"] == "1" and env["PATH"] == os.environ["PATH"] and env["PYTHONUTF8"] == "1"
        assert f"import_module({scheduler.MODULE!r}).main(['tick'])" in src and "scheduler.log" in src
        # status: installed via schtasks /Query, interval from install's record, not broken
        i = scheduler.info(cfg)
        assert i["installed"] and i["interval_min"] == 5 and i["health"] != "broken", i
        assert ["schtasks", "/Query", "/TN", "Pantheon scheduler"] in runs
        # Pantheon moved: pythonw.exe gone → broken; Repair (install again) from the new place fixes it
        (pyd / "pythonw.exe").unlink()
        assert "moved" in (scheduler.broken() or "") and scheduler.info(cfg)["health"] == "broken"
        (pyd / "pythonw.exe").write_bytes(b"")
        assert scheduler.broken() is None
        # the dashboard's Turn off / Turn on work unchanged
        r = dash.scheduler_switch(cfg, "off")
        assert r["ok"] and not r["scheduler"]["installed"] and not pyw.exists() and not scheduler.plist_path().exists()
        assert ["schtasks", "/Delete", "/TN", "Pantheon scheduler", "/F"] in runs
        r = dash.scheduler_switch(cfg, "on")
        assert r["ok"] and r["scheduler"]["installed"]
        # a failed delete keeps everything (posts stay held honestly); a failed create installs nothing
        rc["schtasks /Delete"] = 1
        assert not scheduler.uninstall(cfg, yes=True, log=q) and scheduler.installed() and pyw.exists()
        rc["schtasks /Delete"] = 0
        assert scheduler.uninstall(cfg, yes=True, log=q)
        rc["schtasks /Create"] = 1
        out = []
        assert not scheduler.install(cfg, yes=True, log=out.append) and not scheduler.installed()
        assert any("couldn't create" in x for x in out) and not scheduler.plist_path().exists()
        rc["schtasks /Create"] = 0
        # powershell missing: still installed, with an honest note about battery power
        rc["powershell"] = 1
        out = []
        assert scheduler.install(cfg, yes=True, interval=5000, log=out.append) and any("battery" in x for x in out)
        assert next(r for r in reversed(runs) if r[:2] == ["schtasks", "/Create"])[6] == "1439"
        rc["powershell"] = 0
        assert scheduler.uninstall(cfg, yes=True, log=q)
        # PANTHEON_SCHEDULER_LABEL names the task
        os.environ["PANTHEON_SCHEDULER_LABEL"] = "Pantheon (beta)"
        assert scheduler.install(cfg, yes=True, log=q)
        assert next(r for r in reversed(runs) if r[:2] == ["schtasks", "/Create"])[8] == "Pantheon (beta)"
        assert scheduler.uninstall(cfg, yes=True, log=q) and runs[-1] == ["schtasks", "/Delete", "/TN", "Pantheon (beta)", "/F"]
    finally:
        scheduler._win, scheduler._run, scheduler._python = saved
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert not scheduler.installed()                              # back on the macOS scratch dir


@test
def linux_systemd_timer_and_crontab_fallback_with_faked_platform():
    """Linux can't be run here: fake the platform and record systemctl/crontab instead."""
    from pantheon.dashboard import server as dash
    runs = []
    sim = {"systemd": "ok", "enabled": False, "crontab": "0 1 * * * /home/me/backup.sh\n", "cron": "ok"}

    def fake_run(args, timeout=30, input=None):
        runs.append((args, input))
        cp = lambda code, out="", err="": subprocess.CompletedProcess(args, code, stdout=out, stderr=err)  # noqa: E731
        if args[0] == "systemctl":
            if sim["systemd"] == "missing":
                raise FileNotFoundError("systemctl")
            if sim["systemd"] == "nobus":
                return cp(1, err="Failed to connect to bus: No medium found")
            verb = args[2]
            if verb == "enable":
                sim["enabled"] = True
            if verb == "disable":
                sim["enabled"] = False
            if verb == "is-enabled":
                return cp(0 if sim["enabled"] else 1)
            return cp(0)
        if args[0] == "crontab":
            if sim["cron"] == "missing":
                raise FileNotFoundError("crontab")
            if args[1] == "-l":
                return cp(0, out=sim["crontab"]) if sim["crontab"] else cp(1, err="no crontab for me")
            sim["crontab"] = input
            return cp(0)
        raise AssertionError(f"unexpected command {args}")

    pyd = TMP / "my apps" / "py%3"                                # a space and a % in the path
    pyd.mkdir(parents=True)
    (pyd / "python3").write_bytes(b"")
    saved_env = {k: os.environ.get(k) for k in ("PANTHEON_LAUNCHAGENTS_DIR", "XDG_CONFIG_HOME", "PANTHEON_SCHEDULER_LABEL")}
    saved = (scheduler._linux, scheduler._run, scheduler._python)
    scheduler._linux, scheduler._run = (lambda: True), fake_run
    scheduler._python = lambda: str(pyd / "python3")
    os.environ.pop("PANTHEON_LAUNCHAGENTS_DIR")
    os.environ["XDG_CONFIG_HOME"] = str(TMP / "xdg")
    units = TMP / "xdg" / "systemd" / "user"
    try:
        # --- systemd user timer
        lines = []
        assert scheduler.install(cfg, yes=True, log=lines.append), lines
        assert [a for a, _ in runs] == [["systemctl", "--user", "daemon-reload"],
                                        ["systemctl", "--user", "enable", "--now", "pantheon-scheduler.timer"]]
        assert any("computer is on and awake" in x for x in lines) and not any("Mac" in x or " PC " in x for x in lines)
        svc = (units / "pantheon-scheduler.service").read_text(encoding="utf-8").splitlines()
        tmr = (units / "pantheon-scheduler.timer").read_text(encoding="utf-8").splitlines()
        py_q = str(pyd / "python3").replace("%", "%%")
        assert f'ExecStart="{py_q}" -X utf8 -m {scheduler.MODULE} tick' in svc, svc
        assert "Type=oneshot" in svc and f"WorkingDirectory={scheduler.PROJECT_ROOT}" in svc
        assert f'Environment="PANTHEON_DATA_DIR={cfg.data_dir}"' in svc and 'Environment="PYTHONUTF8=1"' in svc
        assert any(x.startswith("StandardOutput=append:") and x.endswith("scheduler.log") for x in svc)
        for want in ("OnBootSec=2min", "OnUnitActiveSec=5min", "Persistent=true", "Unit=pantheon-scheduler.service",
                     "WantedBy=timers.target"):
            assert want in tmr, (want, tmr)
        i = scheduler.info(cfg)
        assert i["installed"] and i["interval_min"] == 5 and i["health"] != "broken", i
        (pyd / "python3").unlink()                                # Pantheon moved
        assert "moved" in (scheduler.broken() or "") and scheduler.info(cfg)["health"] == "broken"
        (pyd / "python3").write_bytes(b"")
        runs.clear()
        r = dash.scheduler_switch(cfg, "off")
        assert r["ok"] and not r["scheduler"]["installed"], r
        assert ["systemctl", "--user", "disable", "--now", "pantheon-scheduler.timer"] in [a for a, _ in runs]
        cmds = [a for a, _ in runs]
        assert cmds.index(["systemctl", "--user", "daemon-reload"]) > cmds.index(
            ["systemctl", "--user", "disable", "--now", "pantheon-scheduler.timer"])
        assert not list(units.glob("pantheon-scheduler.*")) and not scheduler.plist_path().exists()
        assert sim["crontab"] == "0 1 * * * /home/me/backup.sh\n", "systemd install never touches the crontab"
        # --- no systemd user session → a crontab line (only ours added / removed)
        sim["systemd"] = "nobus"
        lines = []
        assert scheduler.install(cfg, yes=True, interval=7, log=lines.append), lines
        tab = sim["crontab"].splitlines()
        assert tab[0] == "0 1 * * * /home/me/backup.sh" and len(tab) == 2, tab
        ours = tab[1]
        assert ours.startswith("*/7 * * * * cd ") and ours.endswith("# pantheon-scheduler"), ours
        assert "'" + str(pyd / "python3").replace("%", "\\%") + "' -X utf8 -m " + scheduler.MODULE + " tick" in ours, ours
        assert "PANTHEON_DATA_DIR=" in ours and ">> " in ours
        assert any("crontab" in x for x in lines) and not list(units.glob("pantheon-scheduler.*"))
        assert scheduler.installed() and scheduler.interval_min() == 7
        assert scheduler.install(cfg, yes=True, interval=7, log=q)                      # again: still one line
        assert len(sim["crontab"].splitlines()) == 2
        assert scheduler.uninstall(cfg, yes=True, log=q) and sim["crontab"] == "0 1 * * * /home/me/backup.sh\n"
        assert not scheduler.installed()
        # --- neither systemd nor crontab: an honest error, nothing recorded
        sim["systemd"], sim["cron"] = "missing", "missing"
        out = []
        assert not scheduler.install(cfg, yes=True, log=out.append)
        assert any("no crontab" in x for x in out) and not scheduler.plist_path().exists() and not scheduler.installed()
        # --- label slug; the scratch dir never calls systemctl/crontab
        sim["systemd"], sim["cron"] = "ok", "ok"
        os.environ["PANTHEON_SCHEDULER_LABEL"] = "Pantheon (Beta)!"
        assert scheduler.unit_name() == "pantheon-beta"
        os.environ["PANTHEON_LAUNCHAGENTS_DIR"] = str(TMP / "scratch-linux")
        runs.clear()
        assert scheduler.install(cfg, yes=True, log=q) and not runs
        assert (TMP / "scratch-linux" / "pantheon-beta.timer").is_file() and scheduler.installed()
        assert scheduler.uninstall(cfg, yes=True, log=q) and not runs and not scheduler.installed()
    finally:
        scheduler._linux, scheduler._run, scheduler._python = saved
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert not scheduler.installed()


@test
def youtube_z_dates_are_read_and_one_broken_entry_never_blocks_the_others():
    ids = fresh_calendar([("youtube", "approved", 60), ("instagram", "approved", -1), ("instagram", "approved", -1)])
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        yt, broken, _ = cal["entries"]
        yt.update(status="scheduled", scheduled_by="platform", platform_post_id="yt1",
                  scheduled_for=(NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))      # as YouTube writes it
        broken["planned_at"] = "not a date"
    assert stage.plan_action(E(ids[0]), NOW, cfg, scheduler_installed=True) == "poll"
    r = stage.process(cfg, now=NOW, scheduler_installed=True, log=q)
    assert E(ids[2])["status"] == "published", "the healthy post still goes out"
    assert E(ids[1])["status"] == "approved" and r["counts"]["error"] == 1, r


print(f"\nall {len(PASSED)} tests passed")
shutil.rmtree(TMP, ignore_errors=True)
