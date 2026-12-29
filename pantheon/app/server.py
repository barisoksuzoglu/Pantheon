"""Pantheon main screen server (127.0.0.1 only, stdlib).

Routes
  GET  /                         the main screen
  GET  /api/home                 disk, agents, jobs (with stage states), queue, calendar/review addresses
  GET  /api/accounts             platform account status from each publisher (cached)
  GET  /api/welcome              first-run state: welcomed?, Claude sign-in, which publishers can connect here
  POST /api/welcome/done         don't open on the welcome page any more
  GET  /api/guide/<name>         a connect guide (docs/CONNECTING.md, docs/connect/<platform>.md) as markdown
  GET  /api/connect/<platform>   what the connect form asks for (publisher's connect_form)
  POST /api/connect/<platform>   save the sign-in (Keychain) and/or start the browser sign-in; body never logged
  GET  /api/connect/<platform>/progress   browser sign-in progress
  POST /api/disconnect/<platform>        {"forget_app": bool}
  GET  /api/job/<id>             one job: state, options, live log, report (markdown)
  POST /api/upload               raw video body; headers X-Filename, X-Options (JSON, url-encoded)
  POST /api/ingest-path          {path, move, options}: a file already on this Mac
  POST /api/job/<id>/options     {options}: change agents for an existing job, then run
  POST /api/job/<id>/resume      run/resume the job
  POST /api/job/<id>/trash       move the job folder to the Trash and cancel its unpublished posts
  POST /api/review/<id>          start (or reuse) the review page for a job; returns its address
  GET  /api/clips                recordings whose clips wait for your check, with each clip and its decision
  GET  /media/clip/<id>/<clip>   an ORION clip preview (HTTP Range, so seeking works)
  POST /api/clips/<id>           {choices: {clip_id: "approved" | "rejected" | null}}
  POST /api/clips/<id>/continue  every clip decided: approved ones go on to VULCAN and MERLIN, rejected are deleted

The pipeline runs in background workers: `app.parallel_recordings` recordings at once (default 2), the rest queue.
The calendar dashboard and review pages run inside this process on their own ports.
"""
from __future__ import annotations

import collections
import json
import os
import queue
import re
import sys
import shutil
import socket
import threading
import time
import traceback
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from .. import clips, jobs, orchestrator
from ..config import Config, load_config

PAGE = Path(__file__).with_name("index.html")
OS_NAME = "windows" if os.name == "nt" else ("linux" if sys.platform.startswith("linux") else "mac")
DOCS = Path(os.environ.get("PANTHEON_DOCS_DIR") or Path(__file__).resolve().parents[2] / "docs")
CONNECTABLE = ("claude", "instagram", "youtube", "tiktok")
CHUNK = 4 * 1024 * 1024
DASH_PORT = 8770
REVIEW_PORTS = range(8765, 8770)
SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]+")

AGENTS = [   # role: one line under the name; desc: tooltip (what happens when it's off)
    {"key": "orion", "name": "ORION", "title": "Clipper", "role": "Finds the best moments", "desc": "Off: the whole video, or your own time ranges, become the clips."},
    {"key": "vulcan", "name": "VULCAN", "title": "Video Editor", "role": "Sound, colour, 9:16", "desc": "Off: clips stay exactly as recorded."},
    {"key": "merlin", "name": "MERLIN", "title": "Socials Manager", "role": "Captions & schedule", "desc": "Needed for publishing. Off: you just get the finished videos."},
    {"key": "athena", "platform": "instagram", "name": "ATHENA", "role": "Instagram Reels", "desc": ""},
    {"key": "apollo", "platform": "youtube", "name": "APOLLO", "role": "YouTube Shorts", "desc": ""},
    {"key": "zeus", "platform": "tiktok", "name": "ZEUS", "role": "TikTok", "desc": ""},
]


class BadRequest(Exception):
    pass


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.q: queue.Queue[str] = queue.Queue()
        self.queued: list[str] = []
        self.running: set[str] = set()
        self.logs: dict[str, collections.deque] = {}
        self.reviews: dict[str, tuple] = {}     # job id -> (port, server), oldest first
        self.last_ping = time.time()            # an open Pantheon page pings /api/ping (Linux launcher: when to stop)
        self.accounts: tuple[float, dict] = (0.0, {})
        self.lock = threading.Lock()
        self.dash_url = None
        self.workers = max(1, min(4, int(cfg.app.parallel_recordings)))
        for _ in range(self.workers):
            threading.Thread(target=self._worker, daemon=True).start()

    # ---------- background pipeline ----------
    def enqueue(self, job_id: str) -> None:
        with self.lock:
            if job_id not in self.running and job_id not in self.queued:
                self.queued.append(job_id)
                self.q.put(job_id)

    def _log(self, job_id: str, line: str) -> None:
        buf = self.logs.setdefault(job_id, collections.deque(maxlen=400))
        stamp = datetime.now().strftime("%H:%M:%S")
        for part in str(line).splitlines() or [""]:
            buf.append(f"{stamp} {part}")
        try:
            with open(self.cfg.jobs_dir / job_id / "run.log", "a", encoding="utf-8") as f:
                f.write(f"{stamp} {line}\n")
        except OSError:
            pass

    def _worker(self) -> None:
        while True:
            job_id = self.q.get()
            with self.lock:
                if job_id in self.queued:
                    self.queued.remove(job_id)
                self.running.add(job_id)
            log = lambda s, j=job_id: self._log(j, s)  # noqa: E731
            try:
                cfg = load_config()                 # pick up config.local.json changes between runs
                job = jobs.find_job(cfg.jobs_dir, job_id)
                log("▶ run started")
                outcome = orchestrator.run(job, cfg, log=log)
                log(f"■ run stopped: {outcome}")
            except SystemExit as e:
                log(f"■ stopped: {e}")
            except Exception as e:  # noqa: BLE001
                log(f"■ crashed: {type(e).__name__}: {e}")
                log(traceback.format_exc()[-1500:])
            finally:
                with self.lock:
                    self.running.discard(job_id)

    # ---------- side servers ----------
    def start_dashboard(self) -> str:
        from ..dashboard import server as dash
        url = f"http://127.0.0.1:{DASH_PORT}"
        if self.dash_url:                       # ours, running in this process
            return url
        try:                                    # binds even while the port is in TIME_WAIT after a restart
            httpd = ThreadingHTTPServer(("127.0.0.1", DASH_PORT), dash.make_handler(self.cfg))
        except OSError:
            # Another dashboard is listening (e.g. `pantheon dashboard`): use it for now, and try again
            # on the next call, so the calendar comes back if that one is stopped.
            return url
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.dash_url = url
        return url

    def review_url(self, job_id: str) -> str:
        from ..review import server as rv
        with self.lock:
            job = jobs.find_job(self.cfg.jobs_dir, job_id)
            self._close_review(job.id)          # always a fresh page: the job may have been re-run since
            used = {p for p, _ in self.reviews.values()}
            port = next((p for p in REVIEW_PORTS if p not in used and _port_free(p)), None)
            if port is None and self.reviews:   # all in use: close the review opened longest ago
                self._close_review(next(iter(self.reviews)))
                used = {p for p, _ in self.reviews.values()}
                port = next((p for p in REVIEW_PORTS if p not in used and _port_free(p)), None)
            if port is None:
                raise BadRequest("no free port for the review page (8765-8769 are taken by other programs)")
            httpd = ThreadingHTTPServer(("127.0.0.1", port), rv.make_handler(job))
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.reviews[job.id] = (port, httpd)
            return f"http://127.0.0.1:{port}"

    def _close_review(self, job_id: str) -> None:
        port_httpd = self.reviews.pop(job_id, None)
        if port_httpd:
            threading.Thread(target=lambda h=port_httpd[1]: (h.shutdown(), h.server_close()), daemon=True).start()

    # ---------- data for the screen ----------
    def account_status(self) -> dict:
        ts, cached = self.accounts
        if time.time() - ts < 60 and cached:
            return cached
        from ..publish.base import get_publisher
        out: dict = {}

        def check(p):
            try:
                st = get_publisher(p, self.cfg).auth_status()
                out[p] = {"built": True, "ok": st.ok, "account": st.account, "detail": st.detail,
                          "public": st.can_publish_publicly, "native_scheduling": st.native_scheduling}
            except (ModuleNotFoundError, KeyError):
                out[p] = {"built": False, "ok": False, "detail": "publisher not built yet"}
            except Exception as e:  # noqa: BLE001  (messages from publishers carry no secrets)
                out[p] = {"built": True, "ok": False, "detail": f"{type(e).__name__}: {e}"[:200]}
        threads = [threading.Thread(target=check, args=(p,), daemon=True) for p in jobs.PLATFORMS]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=8)
        for p in jobs.PLATFORMS:
            out.setdefault(p, {"built": True, "ok": False, "detail": "no answer within 8 s"})
        self.accounts = (time.time(), out)
        return out

    # ---------- welcome page and connecting accounts ----------
    def _state_file(self) -> Path:
        return self.cfg.data_dir / "app_state.json"

    def welcome(self) -> dict:
        from .. import claude_auth
        st = json.loads(self._state_file().read_text()) if self._state_file().exists() else {}
        return {"welcomed": bool(st.get("welcomed")), "claude": claude_auth.status(),
                "can_connect": {p: callable(getattr(self._publisher_mod(p), "connect_start", None))
                                for p in jobs.PLATFORMS}}

    def welcome_done(self) -> dict:
        p = self._state_file()
        st = json.loads(p.read_text()) if p.exists() else {}
        st["welcomed"] = True
        p.write_text(json.dumps(st, indent=1))
        return {}

    def _publisher_mod(self, platform: str):
        import importlib
        if platform not in jobs.PLATFORMS:
            raise BadRequest(f"unknown platform {platform}")
        try:
            return importlib.import_module(f"..publish.{platform}", __package__)
        except ModuleNotFoundError:
            return None

    def _connect_fn(self, platform: str, name: str):
        fn = getattr(self._publisher_mod(platform), name, None)
        if not callable(fn):
            raise BadRequest(f"connecting {platform} from this page isn't ready yet; use `pantheon connect {platform}`")
        return fn

    def connect_form(self, platform: str) -> dict:
        if platform == "claude":
            from .. import claude_auth
            return {"steps_doc": "docs/connect/claude-api.md", "app_saved": claude_auth.status()["ok"],
                    "fields": [{"name": "api_key", "label": "Claude API key", "kind": "secret",
                                "help": "starts with sk-ant-"}],
                    "links": [{"label": "Open Anthropic Console → API keys",
                               "url": "https://console.anthropic.com/settings/keys"}]}
        return self._connect_fn(platform, "connect_form")(self.cfg)

    def connect_start(self, platform: str, fields: dict) -> dict:
        if not isinstance(fields, dict) or not all(isinstance(v, (str, bool)) for v in fields.values()):
            raise BadRequest("fields must be text")
        if platform == "claude":
            from .. import claude_auth
            return claude_auth.connect(str(fields.get("api_key", "")))
        res = self._connect_fn(platform, "connect_start")(self.cfg, fields)
        self.accounts = (0, {})
        if res.get("ok") and res.get("state") == "browser" and res.get("url", "").startswith("https://"):
            import webbrowser
            webbrowser.open(res["url"])
        return res

    def connect_progress(self, platform: str) -> dict:
        res = self._connect_fn(platform, "connect_progress")(self.cfg)
        if res.get("state") != "browser":
            self.accounts = (0, {})
        return res

    def disconnect(self, platform: str, forget_app: bool) -> dict:
        self.accounts = (0, {})
        if platform == "claude":
            from .. import claude_auth
            return claude_auth.disconnect()
        return self._connect_fn(platform, "disconnect_app")(self.cfg, forget_app=forget_app)

    @staticmethod
    def guide(name: str) -> str:
        p = DOCS / "CONNECTING.md" if name == "start" else DOCS / "connect" / f"{'claude-api' if name == 'claude' else name}.md"
        if name != "start" and name not in CONNECTABLE:
            raise BadRequest("unknown guide")
        if not p.is_file():
            return "_This guide is being written._"
        return p.read_text(encoding="utf-8")

    def job_summary(self, j: jobs.Job) -> dict:
        posts = {}
        cal = self.cfg.calendar_path
        if cal.exists():
            for e in json.loads(cal.read_text()).get("entries", []):
                if e["job_id"] == j.id:
                    posts[e["status"]] = posts.get(e["status"], 0) + 1
        st = j.state["source"]
        thumb = None
        pk = j.path("30_merlin", "packages")
        if pk.exists():
            t = next(iter(sorted(pk.glob("*/thumb.jpg"))), None)
            thumb = str(t.resolve().relative_to(self.cfg.data_dir.resolve())) if t else None
        return {"id": j.id, "name": st.get("original_name"), "duration_s": st.get("duration_s"),
                "created_at": j.state.get("created_at"), "options": jobs.job_options(j),
                "stages": {n: {k: v for k, v in j.stage(n).items() if k in ("status", "reason", "waiting_for", "error")}
                           for n in jobs.STAGES},
                "posts": posts, "thumb": thumb,
                "clip_counts": clips.counts(j) if j.stage("clips")["status"] == "waiting" else None,
                "no_clips": clips.none_found(j) if j.stage("clips")["status"] in ("done", "skipped") else None,
                "running": j.id in self.running, "queued": j.id in self.queued,
                "has_report": j.path("90_report", "report.md").exists()}

    def home(self) -> dict:
        du = shutil.disk_usage(self.cfg.data_dir if self.cfg.data_dir.exists() else Path.home())
        return {"name": "Pantheon", "disk": {"free": du.free, "total": du.total},
                "mode": self.cfg.publishing.mode, "agents": AGENTS, "os": OS_NAME, "stages": jobs.STAGES,
                "jobs": [self.job_summary(j) for j in reversed(jobs.list_jobs(self.cfg.jobs_dir))],
                "running": sorted(self.running), "queued": list(self.queued), "parallel": self.workers, "calendar_url": self.start_dashboard(),
                "max_manual_clip_s": jobs.MAX_MANUAL_CLIP_S,
                "clip_check": self.cfg.publishing.clip_check,
                "clip_check_approves_posts": self.cfg.publishing.clip_check_approves_posts}

    def clips_waiting(self) -> dict:
        out = []
        for j in reversed(jobs.list_jobs(self.cfg.jobs_dir)):
            if j.stage("clips")["status"] != "waiting" or j.id in self.running:
                continue
            out.append({"id": j.id, "name": j.state["source"].get("original_name"), "counts": clips.counts(j),
                        "queued": j.id in self.queued, "platforms": jobs.job_options(j)["platforms"], "clips": clips.clip_list(j)})
        # Are captions still MERLIN's simple templates (Claude not signed in)? Judge by the latest MERLIN run.
        template = None
        for j in reversed(jobs.list_jobs(self.cfg.jobs_dir)):
            p = j.path("30_merlin", "merlin_output.json")
            if p.exists():
                template = json.loads(p.read_text()).get("copy_source") == "template"
                break
        return {"jobs": out, "approves_posts": self.cfg.publishing.clip_check_approves_posts,
                "template_captions": template}

    def job_detail(self, job_id: str) -> dict:
        j = jobs.find_job(self.cfg.jobs_dir, job_id)
        rep = j.path("90_report", "report.md")
        log = list(self.logs.get(j.id, []))
        if not log and j.path("run.log").exists():
            log = j.path("run.log").read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
        return {**self.job_summary(j), "log": log[-200:], "report": rep.read_text(encoding="utf-8") if rep.exists() else None,
                "full_stages": j.state["stages"]}

    # ---------- actions ----------
    def ingest(self, path: Path, move: bool, options: dict, staged: bool = False) -> dict:
        before = {j.id for j in jobs.list_jobs(self.cfg.jobs_dir)}
        try:
            job = jobs.ingest(self.cfg.jobs_dir, path, move=move, allow_duplicate=False, options=options)
        except SystemExit as e:
            if staged and path.exists():
                path.unlink()
            raise BadRequest(str(e)) from None
        if staged and path.exists():          # duplicate of an existing job: the staged copy isn't needed
            path.unlink()
        self.enqueue(job.id)
        reused = job.id in before
        msg = (f"This recording was already in Pantheon (added {job.state.get('created_at', '')[:10]}), so no second "
               "copy was made. Your agent choices were applied to it; only the affected steps are redone, and "
               "approved, edited or published posts are kept.") if reused else "Started."
        return {"job_id": job.id, "reused": reused, "message": msg}

    def upload(self, handler: BaseHTTPRequestHandler) -> dict:
        n = int(handler.headers.get("Content-Length") or 0)
        name = SAFE_NAME.sub("_", unquote(handler.headers.get("X-Filename") or "upload.mp4"))[-120:]
        options = json.loads(unquote(handler.headers.get("X-Options") or "{}"))
        if n <= 0:
            raise BadRequest("empty upload")
        if Path(name).suffix.lower() not in (".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"):
            raise BadRequest("please upload a video file (mp4, mov, m4v, mkv, webm or avi)")
        staging = self.cfg.data_dir / "uploads"
        staging.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(staging).free
        if free < n + 1_000_000_000:
            for _ in range(0, n, CHUNK):      # drain so the browser sees our answer instead of a broken pipe
                handler.rfile.read(min(CHUNK, n))
            raise BadRequest(f"not enough disk space: {free / 1e9:.1f} GB free, this video needs "
                             f"{(n + 1e9) / 1e9:.1f} GB (video + working room)")
        box = staging / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        box.mkdir()
        dst = box / name                       # keeps the original file name for the job
        part = dst.with_suffix(dst.suffix + ".part")
        left = n
        try:
            with open(part, "wb") as f:
                while left > 0:
                    buf = handler.rfile.read(min(CHUNK, left))
                    if not buf:
                        raise BadRequest("upload interrupted")
                    f.write(buf)
                    left -= len(buf)
            part.rename(dst)
        finally:
            if part.exists():
                part.unlink()
        try:
            return self.ingest(dst, move=True, options=options, staged=True)   # move: no second copy on disk
        finally:
            shutil.rmtree(box, ignore_errors=True)

    def trash(self, job_id: str) -> dict:
        from ..merlin import calendar as cal_mod
        from ..publish.stage import is_held
        j = jobs.find_job(self.cfg.jobs_dir, job_id)
        if j.id in self.running:
            raise BadRequest("this job is running; wait for it to stop first")
        cancelled = 0
        if self.cfg.calendar_path.exists():
            with cal_mod.open_calendar(self.cfg.calendar_path) as cal:
                for e in cal["entries"]:
                    if e["job_id"] == j.id and e["status"] not in ("cancelled", "failed") and (
                            e["status"] not in cal_mod.LOCKED or is_held(e)):
                        e["status"], e["scheduled_by"] = "cancelled", None
                        cal_mod.log(e, "cancelled: the job was moved to the Trash", by="you")
                        cancelled += 1
        with self.lock:
            self._close_review(j.id)
        from ..oscompat import move_to_trash
        name = re.sub(r'[/:\\<>"|?*]', "-", Path(j.state["source"].get("original_name") or j.id).stem)[:60]
        dest = move_to_trash(j.root, f"Pantheon - {name} ({j.id})")     # macOS Trash or Windows Recycle Bin
        return {"trashed": dest, "cancelled_posts": cancelled}


def make_handler(app: App):
    data_root = app.cfg.data_dir.resolve()

    class Handler(BaseHTTPRequestHandler):
        server_version = "Pantheon/0.1"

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

        def _send_file(self, p: Path, ctype: str):
            size = p.stat().st_size
            start, end = 0, size - 1
            m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    return self.end_headers()
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            left = end - start + 1
            try:
                with open(p, "rb") as fh:
                    fh.seek(start)
                    while left > 0:
                        chunk = fh.read(min(CHUNK, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            path = self.path.split("?")[0]
            try:
                if path == "/api/clips":
                    return self._json(app.clips_waiting())
                m = re.fullmatch(r"/media/clip/([\w.-]+)/(clip_\d+)", path)
                if m:
                    j = jobs.find_job(app.cfg.jobs_dir, m.group(1))
                    prev = j.path("10_orion", "previews", f"{m.group(2)}.mp4")
                    if not prev.exists():
                        c = next((c for c in clips.full_output(j).get("clips", []) if c["clip_id"] == m.group(2)), None)
                        prev = j.root / c["file"] if c else prev
                    if not prev.is_file():
                        return self.send_error(HTTPStatus.NOT_FOUND)
                    return self._send_file(prev, "video/mp4")      # .mov from phones is ISO-BMFF too
                if path in ("/", "/index.html"):
                    body = PAGE.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")      # always the page from this version
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
                if path == "/api/home":
                    return self._json(app.home())
                if path == "/api/ping":                            # "a Pantheon page is open"
                    app.last_ping = time.time()
                    return self._json({"ok": True})
                if path == "/api/idle":                            # for the launcher; doesn't count as a ping
                    return self._json({"idle": round(time.time() - app.last_ping), "busy": bool(app.running or app.queued)})
                if path == "/api/accounts":
                    if "fresh" in self.path:
                        app.accounts = (0, {})
                    return self._json(app.account_status())
                if path == "/api/welcome":
                    return self._json(app.welcome())
                m = re.fullmatch(r"/api/guide/(\w+)", path)
                if m:
                    return self._json({"ok": True, "markdown": app.guide(m.group(1))})
                m = re.fullmatch(r"/api/connect/(\w+)(/progress)?", path)
                if m:
                    plat = m.group(1)
                    if plat not in CONNECTABLE:
                        raise BadRequest("unknown platform")
                    return self._json(app.connect_progress(plat) if m.group(2) else {"ok": True, **app.connect_form(plat)})
                m = re.fullmatch(r"/api/job/([\w.-]+)", path)
                if m:
                    return self._json(app.job_detail(m.group(1)))
                if path.startswith("/files/"):        # thumbnails only; videos are served by the calendar
                    p = (data_root / unquote(path[7:])).resolve()
                    if data_root not in p.parents or p.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                        return self.send_error(HTTPStatus.FORBIDDEN)
                    body = p.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/jpeg" if p.suffix.lower() != ".png" else "image/png")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
            except SystemExit as e:
                return self._json({"ok": False, "error": str(e)}, HTTPStatus.NOT_FOUND)
            except BadRequest as e:
                return self._json({"ok": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            except FileNotFoundError:
                return self.send_error(HTTPStatus.NOT_FOUND)
            self.send_error(HTTPStatus.NOT_FOUND)

        def _same_origin(self) -> bool:
            """Only Pantheon's own page may change things: blocks other websites (and DNS rebinding) from
            posting to this local server, e.g. to swap in their own sign-in."""
            port = self.server.server_address[1]
            ok = {f"127.0.0.1:{port}", f"localhost:{port}"}
            origin = self.headers.get("Origin")
            return self.headers.get("Host") in ok and (origin is None or origin.split("://", 1)[-1] in ok)

        def do_POST(self):
            path = self.path.split("?")[0]
            if not self._same_origin():
                return self._json({"ok": False, "error": "requests must come from Pantheon's own page"},
                                  HTTPStatus.FORBIDDEN)
            try:
                if path == "/api/welcome/done":
                    return self._json({"ok": True, **app.welcome_done()})
                m = re.fullmatch(r"/api/(connect|disconnect)/(\w+)", path)
                if m:
                    act, plat = m.groups()
                    if plat not in CONNECTABLE:
                        raise BadRequest("unknown platform")
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 200_000:
                        raise BadRequest("payload too large")
                    body = json.loads(self.rfile.read(n) or b"{}")       # holds secrets: never logged or echoed
                    if act == "connect":
                        return self._json(app.connect_start(plat, body.get("fields") or {}))
                    return self._json(app.disconnect(plat, bool(body.get("forget_app"))))
                if path == "/api/upload":
                    return self._json({"ok": True, **app.upload(self)})
                n = int(self.headers.get("Content-Length") or 0)
                if n > 1_000_000:
                    raise BadRequest("payload too large")
                body = json.loads(self.rfile.read(n) or b"{}")
                if path == "/api/ingest-path":
                    p = Path(str(body.get("path", "")).strip().strip("'\"")).expanduser()
                    if not p.is_file():
                        raise BadRequest(f"no file at {p}")
                    return self._json({"ok": True, **app.ingest(p, bool(body.get("move")), body.get("options") or {})})
                m = re.fullmatch(r"/api/job/([\w.-]+)/(options|resume|trash)", path)
                if m:
                    job_id, act = m.groups()
                    j = jobs.find_job(app.cfg.jobs_dir, job_id)
                    if act == "trash":
                        return self._json({"ok": True, **app.trash(j.id)})
                    if act == "options":
                        if j.id in app.running:
                            raise BadRequest("this job is running; change agents after it stops")
                        new = jobs.normalise_options(body.get("options") or {})
                        problems = jobs.check_options(new, j.state["source"]["duration_s"])
                        if problems:
                            raise BadRequest("; ".join(problems))
                        redo = orchestrator.apply_options(j, new)
                        app.enqueue(j.id)
                        return self._json({"ok": True, "redo": redo})
                    app.enqueue(j.id)
                    return self._json({"ok": True})
                m = re.fullmatch(r"/api/clips/([\w.-]+)(/continue)?", path)
                if m:
                    j = jobs.find_job(app.cfg.jobs_dir, m.group(1))
                    if j.id in app.running:
                        raise BadRequest("this recording is being processed right now; try again in a moment")
                    if j.stage("clips")["status"] != "waiting":
                        raise BadRequest("this recording isn't waiting for a clip check")
                    if m.group(2):
                        n = clips.counts(j)
                        if n["open"]:
                            raise BadRequest(f"{n['open']} clip(s) still need a decision")
                        app.enqueue(j.id)
                        return self._json({"ok": True, **n})
                    return self._json({"ok": True, **clips.decide(j, dict(body.get("choices") or {}))})
                m = re.fullmatch(r"/api/review/([\w.-]+)", path)
                if m:
                    return self._json({"ok": True, "url": app.review_url(jobs.find_job(app.cfg.jobs_dir, m.group(1)).id)})
                return self.send_error(HTTPStatus.NOT_FOUND)
            except (BadRequest, ValueError, KeyError, json.JSONDecodeError) as e:
                return self._json({"ok": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            except SystemExit as e:
                return self._json({"ok": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            except Exception as e:  # noqa: BLE001  never leave the page waiting without an answer
                traceback.print_exc()
                return self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def serve(cfg: Config, port: int = 8760, open_browser: bool = True, log=print) -> None:
    app = App(cfg)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    url = f"http://127.0.0.1:{port}"
    log(f"Pantheon: {url}  (calendar on :{DASH_PORT}; Ctrl+C to stop)")
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
