"""Job store: one folder per uploaded video, with an atomic job.json state machine."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import traceback
from datetime import datetime, timezone
from pathlib import Path

from . import media

STAGES = ["ingest", "orion", "clips", "vulcan", "merlin", "approval", "publish", "report"]
MIN_SOURCE_S = 5.0
AGENTS = ["orion", "vulcan", "merlin"]                 # agents the guitarist can switch off per job
PLATFORMS = ["instagram", "youtube", "tiktok"]         # ATHENA, APOLLO, ZEUS
AGENT_OF_PLATFORM = {"instagram": "athena", "youtube": "apollo", "tiktok": "zeus"}
COMPLETE = ("done", "skipped")                         # statuses that let the pipeline move on
MAX_MANUAL_CLIP_S = 180.0                              # Reels/Shorts limit; TikTok allows more


def default_options() -> dict:
    return {"agents": {a: True for a in AGENTS}, "platforms": list(PLATFORMS), "clips": []}


def normalise_options(opts: dict | None) -> dict:
    """Fill defaults and apply the dependency rules, so every reader sees the same consistent choices.

    - publishers need MERLIN's captions, packages and schedule: MERLIN off -> no platforms
    - no platforms -> MERLIN has nothing to package -> MERLIN, approval and publish are skipped
    - ORION off -> the whole video (or the guitarist's own time ranges) becomes the clip list
    """
    o = default_options()
    if opts:
        o["agents"].update({k: bool(v) for k, v in (opts.get("agents") or {}).items() if k in AGENTS})
        if "platforms" in opts:
            o["platforms"] = [p for p in PLATFORMS if p in (opts.get("platforms") or [])]
        o["clips"] = [[round(float(s), 3), round(float(e), 3)] for s, e in (opts.get("clips") or [])]
    if not o["agents"]["merlin"]:
        o["platforms"] = []
    if not o["platforms"]:
        o["agents"]["merlin"] = False
    return o


def job_options(job: "Job") -> dict:
    """The job's agent/platform choices (old jobs without options: everything on)."""
    return normalise_options(job.state.get("options"))


def parse_ranges(text: str) -> list[list[float]]:
    """'1:20-1:45, 95-120' -> [[80, 105], [95, 120]]. Accepts s, m:ss or h:mm:ss."""
    def t(x: str) -> float:
        parts = [float(p) for p in x.strip().split(":")]
        v = 0.0
        for p in parts:
            v = v * 60 + p
        return v
    out = []
    for chunk in filter(None, (c.strip() for c in text.replace(";", ",").split(","))):
        if "-" not in chunk:
            raise ValueError(f"'{chunk}': write a range like 1:20-1:45")
        a, b = chunk.split("-", 1)
        s, e = t(a), t(b)
        if e <= s:
            raise ValueError(f"'{chunk}': the end must be after the start")
        out.append([s, e])
    return out


def check_options(opts: dict, duration_s: float) -> list[str]:
    """Problems that make a choice impossible for this video (shown before anything runs)."""
    o = normalise_options(opts)
    errs = []
    for s, e in o["clips"]:
        if e > duration_s + 0.5:
            errs.append(f"range {s:.0f}–{e:.0f}s goes past the end of the video ({duration_s:.0f}s)")
        if e - s < 3:
            errs.append(f"range {s:.0f}–{e:.0f}s is shorter than 3 s")
        if e - s > MAX_MANUAL_CLIP_S:
            errs.append(f"range {s:.0f}–{e:.0f}s is longer than {MAX_MANUAL_CLIP_S:.0f} s (Reels/Shorts limit)")
    if not o["agents"]["orion"] and not o["clips"] and duration_s > MAX_MANUAL_CLIP_S:
        errs.append(f"with ORION off the whole video becomes one clip, but it is {duration_s / 60:.1f} min long: "
                    "turn ORION on or give your own time ranges")
    return errs


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path, chunk: int = 8 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(chunk):
            h.update(b)
    return h.hexdigest()


def write_json(path: Path, data) -> None:
    """Atomic JSON write (temp file + rename) so a crash never leaves a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    from .oscompat import atomic_replace
    atomic_replace(tmp, path)


class Job:
    def __init__(self, root: Path):
        self.root = root
        self.state = json.loads((root / "job.json").read_text(encoding="utf-8"))
        st = self.state.get("stages", {})
        if any(n not in st for n in STAGES):      # job made by an older version: add the new stages in order
            new = {}
            for n in STAGES:
                if n in st:
                    new[n] = st[n]
                elif n == "clips" and st.get("vulcan", {}).get("status", "pending") != "pending":
                    new[n] = {"status": "skipped", "reason": "this job was made before the clip check existed"}
                else:
                    new[n] = {"status": "pending"}
            self.state["stages"] = new

    # ---- identity / paths ----
    @property
    def id(self) -> str:
        return self.state["job_id"]

    def path(self, *parts: str) -> Path:
        return self.root.joinpath(*parts)

    @property
    def source(self) -> Path:
        return self.root / self.state["source"]["path"]

    # ---- state machine ----
    def save(self) -> None:
        self.state["updated_at"] = now()
        write_json(self.root / "job.json", self.state)

    def stage(self, name: str) -> dict:
        return self.state["stages"][name]

    def start(self, name: str) -> None:
        s = self.stage(name)
        s.update(status="running", started_at=now(), error=None)
        s["attempts"] = s.get("attempts", 0) + 1
        self.save()

    def done(self, name: str, outputs: dict | None = None, warnings: list[str] | None = None) -> None:
        s = self.stage(name)
        s.update(status="done", finished_at=now(), outputs=outputs or {}, warnings=warnings or [])
        self.save()

    def fail(self, name: str, exc: BaseException) -> None:
        s = self.stage(name)
        s.update(status="failed", finished_at=now(), error=f"{type(exc).__name__}: {exc}",
                 traceback=traceback.format_exc()[-4000:])
        self.save()

    def wait(self, name: str, reason: str) -> None:
        s = self.stage(name)
        s.update(status="waiting", waiting_for=reason, checked_at=now())
        self.save()

    def skip(self, name: str, reason: str, outputs: dict | None = None) -> None:
        s = self.stage(name)
        s.update(status="skipped", finished_at=now(), reason=reason, outputs=outputs or {}, error=None)
        self.save()

    def complete(self, name: str) -> bool:
        return self.stage(name)["status"] in COMPLETE

    def reset(self, name: str) -> None:
        self.state["stages"][name] = {"status": "pending", "attempts": self.stage(name).get("attempts", 0)}
        self.save()


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:32] or "video"


def find_job(jobs_dir: Path, ref: str) -> Job:
    """Find a job by full id, unique id prefix, or path."""
    p = Path(ref)
    if (p / "job.json").exists():
        return Job(p)
    matches = [d for d in jobs_dir.glob("*") if (d / "job.json").exists() and d.name.startswith(ref)]
    if not matches:
        raise SystemExit(f"No job matching '{ref}' in {jobs_dir}")
    if len(matches) > 1:
        raise SystemExit(f"'{ref}' is ambiguous: {', '.join(m.name for m in matches)}")
    return Job(matches[0])


def list_jobs(jobs_dir: Path) -> list[Job]:
    return [Job(d) for d in sorted(jobs_dir.glob("*")) if (d / "job.json").exists()]


def ingest(jobs_dir: Path, src: Path, *, move: bool = False, allow_duplicate: bool = False,
           options: dict | None = None) -> Job:
    """Stage 1: register an uploaded video. The original is copied (or moved) and made read-only."""
    src = src.expanduser().resolve()
    jobs_dir.mkdir(parents=True, exist_ok=True)
    if not src.is_file():
        raise SystemExit(f"File not found: {src}")

    info = media.video_info(media.probe(src))  # fail early on unreadable files
    if not info["has_audio"]:
        raise SystemExit("This video has no audio track; ORION needs the audio to analyse the playing.")
    if info["duration_s"] < MIN_SOURCE_S:
        raise SystemExit(f"Video is only {info['duration_s']:.1f}s long; nothing to extract.")

    free = shutil.disk_usage(jobs_dir.parent if jobs_dir.parent.exists() else Path.home()).free
    needed = info["size_bytes"] * (0 if move else 1) + 500 * 1024 * 1024
    if free < needed:
        raise SystemExit(f"Not enough disk space: {free / 1e9:.1f} GB free, need ~{needed / 1e9:.1f} GB. "
                         "Set PANTHEON_DATA_DIR to an external drive or use --move.")

    opts = normalise_options(options)
    problems = check_options(opts, info["duration_s"])
    if problems:
        raise SystemExit("Can't run with these choices: " + "; ".join(problems))

    digest = sha256_file(src)
    if not allow_duplicate:
        for j in list_jobs(jobs_dir) if jobs_dir.exists() else []:
            if j.state["source"]["sha256"] == digest:
                print(f"This exact video was already ingested as job {j.id}; reusing it "
                      "(use --allow-duplicate to force a new job).")
                if options is not None and normalise_options(j.state.get("options")) != opts:
                    print("  Your agent choices differ from that job's: applying the new choices to it.")
                    from .orchestrator import apply_options
                    apply_options(j, opts)
                return j

    job_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{_slug(src.stem)}-{digest[:6]}"
    root = jobs_dir / job_id
    (root / "00_source").mkdir(parents=True)
    dst = root / "00_source" / f"original{src.suffix.lower()}"
    if move:
        shutil.move(str(src), dst)
    else:
        shutil.copy2(src, dst)
    os.chmod(dst, 0o444)
    write_json(root / "00_source" / "probe.json", media.probe(dst))

    state = {
        "job_id": job_id,
        "created_at": now(),
        "updated_at": now(),
        "publish_mode": "approval_required",
        "source": {"path": str(dst.relative_to(root)), "original_name": src.name,
                   "sha256": digest, **info},
        "options": opts,
        "stages": {name: {"status": "pending"} for name in STAGES},
    }
    state["stages"]["ingest"] = {"status": "done", "finished_at": now(), "attempts": 1,
                                 "outputs": {"source": state["source"]["path"]}}
    write_json(root / "job.json", state)
    return Job(root)
