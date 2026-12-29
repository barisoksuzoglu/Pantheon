"""Approval gate (Mode A). Passes when every calendar entry of the job is approved (or later), or cancelled.

In Mode B (publishing.mode = "auto") MERLIN already creates entries as approved, so the gate passes at once.
"""
from __future__ import annotations

from ..config import Config
from ..jobs import Job
from .calendar import read_calendar

DONE = {"approved", "scheduled", "publishing", "sent_to_drafts", "published", "failed", "cancelled"}


class Waiting(Exception):
    pass


def run(job: Job, cfg: Config, log=print) -> dict:
    entries = [e for e in read_calendar(cfg.calendar_path)["entries"] if e["job_id"] == job.id]
    if not entries:
        raise Waiting("no calendar entries for this job yet (run MERLIN)")
    pending = [e for e in entries if e["status"] not in DONE]
    if pending:
        raise Waiting(f"{len(pending)} of {len(entries)} posts still need your approval in the dashboard "
                      "(the Calendar in Pantheon: run `pantheon`)")
    approved = sum(e["status"] != "cancelled" for e in entries)
    return {"approved": approved, "cancelled": len(entries) - approved}
