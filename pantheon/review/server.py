"""Tiny local web server for reviewing one job. Binds to 127.0.0.1 only; stdlib, no extra dependencies.

Routes
  GET  /                    review page
  GET  /api/job             ORION output, rejected candidates, saved feedback
  GET  /media/clip/<id>     browser-friendly preview of a clip (H.264 + AAC .mp4)
  GET  /media/source        the original recording (HTTP Range supported, so seeking works)
  GET  /media/vulcan/<id>   VULCAN's finished video for a clip (the file named in vulcan_output.json)
  POST /api/feedback        save feedback (atomic write, outside 10_orion so ORION re-runs never erase it)
"""
from __future__ import annotations

import json
import mimetypes
import re
import subprocess
import shutil
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..jobs import Job, now, write_json

PAGE = Path(__file__).with_name("index.html")
FEEDBACK_REL = Path("feedback") / "orion_feedback.json"
CHUNK = 1024 * 1024


def feedback_path(job: Job) -> Path:
    return job.root / FEEDBACK_REL


def ensure_previews(job: Job, log=print) -> None:
    """Mezzanine clips carry 24-bit PCM audio, which most browsers can't play. Make small AAC copies."""
    out = json.loads(job.path("10_orion", "orion_output.json").read_text())
    prev_dir = job.path("10_orion", "previews")
    prev_dir.mkdir(parents=True, exist_ok=True)
    for c in out["clips"]:
        dst = prev_dir / f"{c['clip_id']}.mp4"
        src = job.root / c["file"]
        if not src.exists():  # deleted after the guitarist rejected it on the Clips page
            continue
        if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
            continue
        log(f"  preparing preview {dst.name}")
        subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-y", "-v", "error", "-i", str(src),
                        "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "256k",
                        "-movflags", "+faststart", str(dst)], check=True)


TOL = 0.05  # seconds: two ranges are "the same moment" if both ends match this closely


def _same(a: dict, b: dict) -> bool:
    return (a.get("start_s") is not None and b.get("start_s") is not None
            and abs(a["start_s"] - b["start_s"]) <= TOL and abs(a["end_s"] - b["end_s"]) <= TOL)


def _orion_output(job: Job) -> dict:
    return json.loads(job.path("10_orion", "orion_output.json").read_text())


def _clip_check(job: Job) -> tuple[dict, dict]:
    """(ORION's full output, {clip_id: Clips-page decision}).

    After the clip check (HUB's stage `clips`), orion_output.json holds only the approved clips and the rejected
    ones' files are deleted; the full result is in orion_output.all.json. The review page shows every ORION pick.
    """
    try:
        from .. import clips as clip_check
        out = clip_check.full_output(job) or _orion_output(job)
        dec = {c["clip_id"]: c["decision"] for c in clip_check.clip_list(job) if c.get("decision")}
        return out, dec
    except ImportError:  # older tree without the clip check
        return _orion_output(job), {}


CLIP_CHECK_REJECT = "you rejected this clip on the Clips page"


def orion_was_off(out: dict) -> bool:
    """ORION switched off for the job: the clips are the whole video or the guitarist's own ranges (nothing to rate)."""
    return out.get("selector") == "manual"


def _load_feedback(job: Job) -> dict | None:
    fb = feedback_path(job)
    return json.loads(fb.read_text()) if fb.exists() else None


def _job_payload(job: Job) -> dict:
    """Ratings are matched to clips by TIME RANGE, never by clip_id: ids are renumbered on every ORION run."""
    out, decided = _clip_check(job)
    base = {"job_id": job.id, "source": job.state["source"] | {"url": "/media/source"},
            "orion": {k: out.get(k) for k in ("selector", "selector_model", "overall_assessment", "warnings")},
            "vulcan": _vulcan_payload(job)}
    if orion_was_off(out):  # no analysis, no candidates: show the clips, ask for nothing
        return base | {"orion_off": True, "rejected": [], "feedback": None,
                       "clips": [c | {"url": f"/media/clip/{c['clip_id']}", "feedback": None} for c in out["clips"]]}
    cands = json.loads(job.path("10_orion", "candidates.json").read_text())["candidates"]
    by_id = {c["id"]: c for c in cands}
    fb = _load_feedback(job) or {}
    fb_clips, fb_rej = fb.get("clips", []), fb.get("rejected", [])
    clips = []
    for c in out["clips"]:
        prev = next((x for x in fb_clips if _same(x, c)), None)
        deleted = not (job.root / c["file"]).exists()
        # A rejected-and-deleted clip still plays: the same range straight from the recording.
        url = f"/media/source#t={c['start_s']},{c['end_s']}" if deleted else f"/media/clip/{c['clip_id']}"
        clips.append(c | {"url": url, "deleted": deleted, "clip_check": decided.get(c["clip_id"]),
                          "feedback": {"rating": prev["rating"], "notes": prev["notes"]} if prev else None})
    rejected = []
    for r in out["rejected"]:
        if r.get("reason") == CLIP_CHECK_REJECT and any(_same(r, c) for c in out["clips"]):
            continue  # shown above as a clip (with its Clips-page decision), not as a candidate ORION passed on
        c = by_id.get(r["candidate_id"], {})
        rejected.append({**r, "quality": c.get("quality"), "duration_s": c.get("duration_s"),
                         "should_have_picked": any(_same(x, r) for x in fb_rej),
                         "stats": {k: c.get("stats", {}).get(k) for k in
                                   ("notes_per_s", "peak_notes_per_s", "bends", "vibrato_notes", "voiced_ratio")}})
    earlier = (sum(1 for x in fb_clips if x.get("rating") and not any(_same(x, c) for c in out["clips"]))
               + sum(1 for x in fb_rej if not any(_same(x, r) for r in out["rejected"])))
    return base | {
        "orion_off": False,
        "clips": clips,
        "rejected": sorted(rejected, key=lambda r: r["start_s"]),
        "feedback": ({"missed": fb.get("missed", []), "general_notes": fb.get("general_notes", ""),
                      "updated_at": fb.get("updated_at"), "earlier_judgements": earlier} if fb else None),
    }


def _vulcan_output(job: Job) -> dict | None:
    p = job.path("20_vulcan", "vulcan_output.json")
    return json.loads(p.read_text()) if p.exists() else None


def _vulcan_file(job: Job, clip_id: str) -> Path | None:
    """The finished file VULCAN (or its pass-through) wrote for a clip, as named in its contract."""
    v = _vulcan_output(job) or {}
    c = next((c for c in v.get("clips", []) if c.get("clip_id") == clip_id), None)
    if not c or not c.get("file"):
        return None
    f = (job.root / c["file"]).resolve()
    return f if f.is_relative_to(job.root.resolve()) else None  # never serve outside the job folder


def _vulcan_payload(job: Job) -> dict | None:
    v = _vulcan_output(job)
    if v is None:
        return None
    job_passthrough = bool((v.get("settings") or {}).get("passthrough"))
    clips = []
    for c in v.get("clips", []):
        a, vid = c.get("audio") or {}, c.get("video") or {}
        size = ((c.get("qc") or {}).get("format") or {}).get("size_mb")
        if size is None and (f := _vulcan_file(job, c["clip_id"])) and f.exists():
            size = round(f.stat().st_size / 1e6, 1)
        item = {"clip_id": c["clip_id"], "start_s": c["start_s"], "end_s": c["end_s"], "title": c.get("title", ""),
                "url": f"/media/vulcan/{c['clip_id']}", "before_url": f"/media/clip/{c['clip_id']}",
                "decisions": list(a.get("decisions", [])) + list(vid.get("decisions", [])),
                "warnings": c.get("warnings", []), "size_mb": size}
        if job_passthrough or a.get("passthrough") or vid.get("passthrough") or "after" not in a:
            # VULCAN off: only re-encoded, nothing to compare, and no loudness numbers to match.
            item |= {"passthrough": True, "lufs_before": None, "lufs_after": None, "tp_after": None,
                     "framing": "original"}
        else:
            item |= {"passthrough": False, "lufs_before": a["before"]["lufs"], "lufs_after": a["after"]["lufs"],
                     "tp_after": a["after"]["true_peak_db"],
                     "framing": (vid.get("framing") or {}).get("mode", "?")}
        clips.append(item)
    return {"clips": clips, "skipped": v.get("skipped", []), "failed": v.get("failed", []),
            "settings": v.get("settings", {}), "passthrough": job_passthrough}


def _validate_feedback(data: dict, job: Job) -> dict:
    """Validate a save from the page and MERGE it with what is on disk.

    The page only knows the current ORION run. Judgements on moments from earlier runs (clips or rejected
    candidates no longer shown) are kept, so re-running ORION never throws your feedback away.
    """
    def num(x):
        return round(float(x), 2) if isinstance(x, (int, float)) else None

    clips = []
    for c in data.get("clips", []):
        if c.get("rating") not in ("up", "down", None):
            raise ValueError("rating must be up, down or null")
        clips.append({"clip_id": str(c["clip_id"]), "start_s": num(c.get("start_s")), "end_s": num(c.get("end_s")),
                      "rating": c.get("rating"), "notes": str(c.get("notes", ""))[:2000]})
    missed = []
    for m in data.get("missed", []):
        s, e = num(m.get("start_s")), num(m.get("end_s"))
        if s is None or e is None or e <= s:
            raise ValueError("missed moments need start_s < end_s")
        missed.append({"start_s": s, "end_s": e, "notes": str(m.get("notes", ""))[:2000]})
    shown_rej = [{"candidate_id": str(r["candidate_id"]), "start_s": num(r.get("start_s")),
                  "end_s": num(r.get("end_s")), "should_have_picked": bool(r.get("should_have_picked"))}
                 for r in data.get("rejected", [])]

    if orion_was_off(_orion_output(job)):
        raise ValueError("ORION was off for this job: there is nothing to rate")
    old = _load_feedback(job) or {}
    # A judgement is only replaced by the same kind of judgement on the same moment: a clip rating by the page's
    # rating for that clip, a "should have picked" tick by the page's checkbox for that candidate. If a moment
    # moved between sections (a rated clip is now a rejected candidate, or vice versa), the old judgement stays.
    kept_clips = [x | {"from_earlier_run": True} for x in old.get("clips", [])
                  if x.get("rating") or x.get("notes")
                  if not any(_same(x, c) for c in clips)]
    kept_rej = [x | {"from_earlier_run": True} for x in old.get("rejected", [])
                if not any(_same(x, r) for r in shown_rej)]
    return {"job_id": job.id, "updated_at": now(),
            "orion_selector": _orion_output(job).get("selector"),
            "clips": clips + kept_clips, "missed": missed,
            "rejected": [r for r in shown_rej if r["should_have_picked"]] + kept_rej,
            "general_notes": str(data.get("general_notes", ""))[:5000]}


def make_handler(job: Job):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PantheonReview/0.1"

        def log_message(self, fmt, *args):  # quieter console
            if not (args and str(args[1]).startswith(("200", "206", "304"))):
                super().log_message(fmt, *args)

        def _send_json(self, obj, status=HTTPStatus.OK):
            body = json.dumps(obj, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, content_type: str | None = None):
            if not path.exists():
                return self.send_error(HTTPStatus.NOT_FOUND)
            size = path.stat().st_size
            ctype = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            start, end = 0, size - 1
            m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:  # suffix range: last N bytes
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
                pass  # browser cancelled (normal while seeking)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                return self._send_file(PAGE, "text/html; charset=utf-8")
            if path == "/api/job":
                return self._send_json(_job_payload(job))
            if path == "/media/source":
                # .mov from phones is ISO-BMFF; advertising video/mp4 lets Chrome play it too.
                return self._send_file(job.source, "video/mp4")
            m = re.fullmatch(r"/media/clip/(clip_\d+)", path)
            if m:
                prev = job.path("10_orion", "previews", f"{m.group(1)}.mp4")
                if not prev.exists():  # ORION was re-run while the server was up: previews were wiped
                    ensure_previews(job)
                return self._send_file(prev, "video/mp4")
            m = re.fullmatch(r"/media/vulcan/(clip_\d+)", path)
            if m:
                f = _vulcan_file(job, m.group(1))
                if f is None:
                    return self.send_error(HTTPStatus.NOT_FOUND)
                return self._send_file(f, "video/mp4")
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):
            if self.path != "/api/feedback":
                return self.send_error(HTTPStatus.NOT_FOUND)
            try:
                n = int(self.headers.get("Content-Length", 0))
                if n > 1_000_000:
                    raise ValueError("payload too large")
                clean = _validate_feedback(json.loads(self.rfile.read(n)), job)
            except (ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
                return self._send_json({"ok": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            write_json(feedback_path(job), clean)
            self._send_json({"ok": True, "saved_at": clean["updated_at"]})

    return Handler


def serve(job: Job, port: int = 8765, log=print) -> None:
    # "skipped" = ORION was switched off and its pass-through wrote the clips: the page still shows them.
    if (job.stage("orion")["status"] not in ("done", "skipped")
            or not job.path("10_orion", "orion_output.json").exists()):
        raise SystemExit("ORION hasn't finished for this job yet; run it first (pantheon run <job>).")
    ensure_previews(job, log=log)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(job))
    log(f"Review page for {job.id}: http://127.0.0.1:{port}  (Ctrl+C to stop)")
    log(f"Feedback is saved to {feedback_path(job)}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
