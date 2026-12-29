"""Final report: one readable account of a run, from upload to publishing (owned by the HUB session).

Written to `90_report/report.md` + `report.json` whenever a run stops (interim) and as the closing stage
(final). Everything in it comes from the agents' output files and the calendar; nothing is invented.
"""
from __future__ import annotations

import json
from datetime import datetime

from .config import Config
from .jobs import AGENT_OF_PLATFORM, STAGES, Job, job_options, write_json

AGENT_NAME = {"ingest": "Upload", "orion": "ORION", "clips": "Clip check", "vulcan": "VULCAN", "merlin": "MERLIN",
              "approval": "Approval", "publish": "ATHENA / APOLLO / ZEUS", "report": "Report"}
MARK = {"done": "✅", "skipped": "⏭", "waiting": "⏸", "failed": "❌", "running": "…", "pending": "·"}


def _load(job: Job, *parts: str) -> dict | None:
    p = job.path(*parts)
    return json.loads(p.read_text()) if p.exists() else None


def _secs(st: dict) -> float | None:
    try:
        return (datetime.fromisoformat(st["finished_at"]) - datetime.fromisoformat(st["started_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return None


def _mmss(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def collect(job: Job, cfg: Config) -> dict:
    o = job_options(job)
    orion = _load(job, "10_orion", "orion_output.json")
    vul = _load(job, "20_vulcan", "vulcan_output.json")
    merl = _load(job, "30_merlin", "merlin_output.json")
    entries = []
    if cfg.calendar_path.exists():
        cal = json.loads(cfg.calendar_path.read_text())
        entries = sorted((e for e in cal.get("entries", []) if e["job_id"] == job.id),
                         key=lambda e: e.get("planned_at") or "")
    stages = []
    for n in STAGES:
        st = job.stage(n)
        status = "done" if n == "report" and st["status"] == "running" else st["status"]   # it is writing itself
        stages.append({"stage": n, "agent": AGENT_NAME[n], "status": status, "seconds": _secs(st),
                       "reason": st.get("reason") or (st.get("waiting_for") if st.get("status") == "waiting" else None) or st.get("error"),
                       "warnings": st.get("warnings") or (st.get("outputs") or {}).get("warnings") or []})
    by_status: dict[str, int] = {}
    for e in entries:
        by_status[e["status"]] = by_status.get(e["status"], 0) + 1
    nxt = []
    if job.stage("clips")["status"] == "waiting":
        nxt.append("Approve or reject ORION's clips (main screen → Clips). Approved clips are polished and turned "
                   "into posts; rejected clips are deleted.")
    if job.stage("approval")["status"] == "waiting":
        nxt.append(f"Approve or edit the {by_status.get('ready_for_approval', 0) + by_status.get('draft', 0)} "
                   "posts waiting in the calendar (main screen → Calendar).")
    if merl and merl.get("copy_source") == "template":
        nxt.append("Captions are simple templates: sign in to Claude (`ant auth login`) and re-run MERLIN, "
                   "or edit them in the calendar.")
    if any(s["status"] == "failed" for s in stages):
        nxt.append("A stage failed: see its error below, fix it, then press Resume (or `pantheon run <job>`).")
    if job.stage("publish")["status"] == "pending" and o["platforms"] and job.stage("approval")["status"] == "done":
        nxt.append("Publishing isn't connected yet: the publishers (ATHENA, APOLLO, ZEUS) are being built.")
    return {"job_id": job.id, "source": job.state["source"].get("original_name"),
            "duration_s": job.state["source"].get("duration_s"), "created_at": job.state.get("created_at"),
            "options": o, "mode": cfg.publishing.mode, "stages": stages,
            "orion": orion, "vulcan": vul, "merlin": merl, "posts": entries, "posts_by_status": by_status,
            "next_steps": nxt}


def render(d: dict, final: bool, outcome: str) -> str:
    o = d["options"]
    off = [a.upper() for a, on in o["agents"].items() if not on]
    plats = ", ".join(f"{p} ({AGENT_OF_PLATFORM[p].upper()})" for p in o["platforms"]) or "none"
    L = [f"# Pantheon run report{'' if final else ' (interim)'}", "",
         f"- **Video:** {d['source']} ({(d['duration_s'] or 0) / 60:.1f} min) · job `{d['job_id']}`",
         f"- **Agents switched off:** {', '.join(off) or 'none'} · **Platforms:** {plats}",
         f"- **Publishing mode:** {'B · automatic' if d['mode'] == 'auto' else 'A · approval required'}",
         f"- **Run status:** {outcome}", ""]
    if d["next_steps"]:
        L += ["## What you need to do", ""] + [f"- {s}" for s in d["next_steps"]] + [""]
    L += ["## Stages", "", "| Stage | Agent | Status | Time | Note |", "|---|---|---|---|---|"]
    for s in d["stages"]:
        t = f"{s['seconds']:.0f}s" if s["seconds"] is not None else ""
        note = (s["reason"] or "").replace("|", "/")[:160]
        L.append(f"| {s['stage']} | {s['agent']} | {MARK.get(s['status'], '?')} {s['status']} | {t} | {note} |")
    warns = [(s["agent"], w) for s in d["stages"] for w in s["warnings"]]
    if warns:
        L += ["", "**Warnings**", ""] + [f"- {a}: {w}" for a, w in warns[:30]]
    if d["orion"]:
        r = d["orion"]
        L += ["", f"## Clips ({len(r['clips'])}, selector: {r['selector']})", ""]
        for c in r["clips"]:
            L.append(f"- **{c['clip_id']}** {_mmss(c['start_s'])}–{_mmss(c['end_s'])} ({c['duration_s']:.1f}s) · "
                     f"{c['title']} — {c['why_selected']}")
        if r.get("rejected"):
            L.append(f"- {len(r['rejected'])} other candidate moments were considered and left out.")
    if d["vulcan"]:
        v = d["vulcan"]
        pas = v["settings"].get("passthrough")
        L += ["", f"## Finished videos ({len(v['clips'])}{', not enhanced' if pas else ''})", ""]
        for c in v["clips"]:
            a = c["audio"].get("after") or {}
            vid = c["video"]
            bits = [f"{vid.get('framing', 'original framing')}"]
            if a:
                bits.append(f"{a.get('integrated_lufs', a.get('lufs', '?'))} LUFS")
            if vid.get("look"):
                bits.append(f"look {vid['look']}")
            L.append(f"- **{c['clip_id']}** {c['duration_s']:.1f}s · " + " · ".join(str(b) for b in bits)
                     + (" · ⚠ " + "; ".join(c["warnings"]) if c.get("warnings") else ""))
        for s in v.get("skipped", []):
            L.append(f"- {s.get('clip_id')}: skipped ({s.get('reason', '')})")
        for f in v.get("failed", []):
            L.append(f"- {f.get('clip_id')}: ❌ {f.get('error', '')}")
    if d["posts"]:
        L += ["", f"## Posts ({len(d['posts'])})", "",
              "Status counts: " + ", ".join(f"{k.replace('_', ' ')} {n}" for k, n in sorted(d["posts_by_status"].items())),
              "", "| When | Platform | Clip | Status | Link |", "|---|---|---|---|---|"]
        for e in d["posts"]:
            when = (e.get("planned_at") or "")[:16].replace("T", " ")
            link = e.get("url") or (e.get("error") or "")[:60]
            L.append(f"| {when} | {e['platform']} | {e['clip_id']} | {e['status'].replace('_', ' ')} | {link} |")
    L += ["", f"_Written {datetime.now().strftime('%Y-%m-%d %H:%M')}._", ""]
    return "\n".join(L)


def write(job: Job, cfg: Config, *, final: bool, outcome: str = "done") -> dict:
    d = collect(job, cfg)
    out = job.path("90_report")
    write_json(out / "report.json", {**d, "final": final, "outcome": outcome})
    (out / "report.md").write_text(render(d, final, outcome))
    return {"report": str((out / "report.md").relative_to(job.root))}


def run(job: Job, cfg: Config, log=print) -> dict:
    """Closing stage: everything before it is done or skipped."""
    res = write(job, cfg, final=True)
    log(f"Report → {job.path(res['report'])}")
    return res
