"""Central content calendar shared by every job: one entry per (clip, platform).

Statuses: draft → ready_for_approval → approved → scheduled → published, plus failed / cancelled, and
"publishing" while an upload is in flight or the platform is still processing it, and "sent_to_drafts" when the
video waits in the app's drafts for the guitarist (see publish/stage.py).
"planned_at" is Pantheon's plan; an entry is only "scheduled" once a publishing agent confirms the platform (or
Pantheon's own scheduler) has actually accepted it. Writes are atomic and locked, because the dashboard and the
pipeline can both write.
"""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..oscompat import atomic_replace, locked

STATUSES = ["draft", "ready_for_approval", "approved", "scheduled", "publishing", "sent_to_drafts", "published", "failed",
            "cancelled"]   # sent_to_drafts: in the app's drafts (TikTok inbox); the guitarist finishes it there
PLATFORMS = ["instagram", "youtube", "tiktok"]
LOCKED = {"scheduled", "publishing", "sent_to_drafts", "published"}     # MERLIN re-runs never touch these


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def open_calendar(path: Path):
    """Read-modify-write under an exclusive lock: `with open_calendar(p) as cal: cal["entries"]...`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock, locked(lock):
        cal = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"version": 1, "entries": []}
        yield cal
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cal, indent=2, ensure_ascii=False), encoding="utf-8")
        replace(tmp, path)


def replace(tmp: Path, path: Path) -> None:
    """Atomic os.replace that retries on Windows' "file in use" (oscompat.atomic_replace)."""
    atomic_replace(tmp, path)


def read_calendar(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"version": 1, "entries": []}


def log(entry: dict, what: str, by: str = "merlin") -> None:
    entry.setdefault("history", []).append({"at": now_iso(), "by": by, "what": what})


NEVER_REMOVE = LOCKED                                       # live or on a platform: these stay in the calendar


def removed_path(calendar_path: Path) -> Path:
    return calendar_path.with_name("removed.json")


def remove_entries(cfg, ids: list[str] | None = None, statuses: set[str] | frozenset = frozenset({"cancelled"})) -> list[dict]:
    """Move entries out of the calendar into removed.json (appended, full entry + removed_at): nothing is lost.

    ids=None: every entry whose status is in `statuses`; with ids: only those, and still only if their status is in
    `statuses`. Published, scheduled, publishing and sent_to_drafts entries are never removed, nor a cancelled one
    whose cancel on the platform is still pending. Returns the removed entries.
    """
    statuses = set(statuses) - NEVER_REMOVE
    path = cfg.calendar_path
    with open_calendar(path) as cal:
        keep, gone = [], []
        for e in cal["entries"]:
            if ((ids is None or e["id"] in ids) and e["status"] in statuses
                    and not e.get("cancel_requested") and not e.get("publish_attempt")):
                gone.append(e)
            else:
                keep.append(e)
        if gone:
            rp = removed_path(path)
            old = json.loads(rp.read_text(encoding="utf-8")) if rp.exists() else {"version": 1, "entries": []}
            at = now_iso()
            old["entries"] += [{**e, "removed_at": at} for e in gone]
            tmp = rp.with_suffix(".tmp")
            tmp.write_text(json.dumps(old, indent=2, ensure_ascii=False), encoding="utf-8")
            replace(tmp, rp)                             # written before the calendar drops them
            cal["entries"] = keep
    return gone
