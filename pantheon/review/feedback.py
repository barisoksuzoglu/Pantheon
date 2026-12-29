"""Turn review feedback into numbers for tuning: what do the moments you like have in common?

For every moment you judged (clips you rated, moments you marked as missed, rejected candidates you said should
have been picked, and clips you approved or rejected on the main screen's Clips page) this measures the same features ORION scores on, from the cached analysis. It prints a
comparison and writes feedback/summary.json. Liked vs disliked vs missed is what the scoring is tuned against.
"""
from __future__ import annotations

import json

import numpy as np

from ..config import Config
from ..jobs import Job, write_json
from ..orion import candidates as cand_mod
from ..orion import stage as orion_stage
from .server import _same, feedback_path, orion_was_off

def _clip_decisions(job: Job) -> dict:
    """{clip_id: {decision, start_s, end_s, ...}} from the clip check (15_clips/decisions.json), if any.

    Every decision is kept, also one a later ORION run no longer matches: it is still your verdict on that range.
    """
    p = job.path("15_clips", "decisions.json")
    return (json.loads(p.read_text()).get("clips") or {}) if p.exists() else {}


FEATURES = ["notes_per_s", "peak_notes_per_s", "voiced_ratio", "pitch_span_st", "bends", "vibrato_notes",
            "held_notes", "loudness_db", "dynamic_range_db", "climax", "motion", "interest_mean"]


def summarize(job: Job, cfg: Config, log=print) -> dict:
    out_path = job.path("10_orion", "orion_output.json")
    if out_path.exists() and orion_was_off(json.loads(out_path.read_text())):
        raise SystemExit(f"ORION was off for {job.id}: its clips weren't picked by ORION, so there is no feedback "
                         "to learn from. Ignoring this job.")
    fb_path = feedback_path(job)
    decided = _clip_decisions(job)
    if not fb_path.exists() and not decided:
        raise SystemExit("No feedback saved for this job yet: approve/reject its clips on the Clips page, or open "
                         "the review page: pantheon review <job>")
    fb = json.loads(fb_path.read_text()) if fb_path.exists() else {
        "clips": [], "missed": [], "rejected": [], "updated_at": None, "general_notes": ""}
    cached = orion_stage.load_cached_analysis(job, cfg)
    if cached is None:
        raise SystemExit("No cached analysis for this job; re-run ORION first: pantheon run <job> --redo orion")
    a, v = cached
    tl = cand_mod.build_timeline(a, v)

    groups: dict[str, list[dict]] = {"liked": [], "disliked": [], "missed": [], "should_have_picked": [],
                                     "clip_approved": [], "clip_rejected": [], "recording": []}
    for c in fb["clips"]:
        if c["rating"] in ("up", "down"):
            groups["liked" if c["rating"] == "up" else "disliked"].append(
                {"id": c["clip_id"], "start_s": c["start_s"], "end_s": c["end_s"], "notes": c["notes"]})
    for m in fb["missed"]:
        groups["missed"].append({"id": "missed", **m})
    for r in fb["rejected"]:
        groups["should_have_picked"].append({"id": r["candidate_id"], "start_s": r["start_s"], "end_s": r["end_s"]})
    for cid, d in decided.items():
        if d.get("decision") in ("approved", "rejected") and d.get("start_s") is not None:
            groups["clip_" + d["decision"]].append({"id": cid, "start_s": d["start_s"], "end_s": d["end_s"]})
    # baseline: the whole recording in 20 s blocks (excluding near-silent ones)
    for s in np.arange(0, a.duration_s - 20, 20):
        st = cand_mod.window_stats(tl, a, float(s), float(s + 20))
        if st["silence_ratio"] < 0.5:
            groups["recording"].append({"id": "block", "start_s": float(s), "end_s": float(s + 20), "stats": st})

    for name, items in groups.items():
        for it in items:
            if "stats" not in it:
                st = cand_mod.window_stats(tl, a, it["start_s"], it["end_s"])
                it["stats"] = {k: st[k] for k in FEATURES}

    def med(items, k):
        vals = [it["stats"][k] for it in items if it["stats"].get(k) is not None]
        return round(float(np.median(vals)), 2) if vals else None

    table = {name: {"n": len(items), **{k: med(items, k) for k in FEATURES}} for name, items in groups.items()}
    def moments(items):  # one moment judged on both pages counts once
        uniq = []
        for it in items:
            if not any(_same(it, u) for u in uniq):
                uniq.append(it)
        return uniq

    good = moments(groups["liked"] + groups["clip_approved"] + groups["missed"] + groups["should_have_picked"])
    bad = moments(groups["disliked"] + groups["clip_rejected"])
    result = {"job_id": job.id, "feedback_updated_at": fb["updated_at"], "medians": table,
              "positives": len(good), "negatives": len(bad),
              "items": {k: v for k, v in groups.items() if k != "recording"},
              "general_notes": fb.get("general_notes", "")}
    write_json(job.root / "feedback" / "summary.json", result)

    cols = ["n"] + FEATURES
    log(f"Feedback for {job.id}: {len(groups['liked'])} liked, {len(groups['disliked'])} disliked, "
        f"{len(groups['missed'])} missed, {len(groups['should_have_picked'])} should-have-picked; Clips page: "
        f"{len(groups['clip_approved'])} approved, {len(groups['clip_rejected'])} rejected "
        f"({len(good)} positive / {len(bad)} negative moments)\n")
    log("median per group".ljust(20) + "".join(c[:9].rjust(10) for c in cols))
    for name, row in table.items():
        log(name.ljust(20) + "".join(("—" if row[c] is None else str(row[c])).rjust(10) for c in cols))
    log(f"\nSaved {job.root / 'feedback' / 'summary.json'}")
    return result
