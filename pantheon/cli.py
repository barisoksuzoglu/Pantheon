"""Pantheon command line: pantheon [app] | process | ingest | run | clips | status | list | dashboard | review | scheduler | connect | accounts"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import jobs, orchestrator
from .config import load_config


def _status_line(j: jobs.Job) -> str:
    marks = {"done": "✓", "failed": "✗", "running": "…", "pending": "·", "needs_review": "?", "waiting": "⏸",
             "skipped": "⏭"}
    st = " ".join(f"{n}{marks.get(j.stage(n)['status'], '?')}" for n in jobs.STAGES)
    return f"{j.id}  {st}"


def main(argv: list[str] | None = None) -> None:
    import sys
    raw = sys.argv[1:] if argv is None else argv
    from .claude_auth import load_into_env
    load_into_env()                        # a Claude key saved on the welcome page, for ORION and MERLIN
    if not raw:                            # plain `pantheon`: open the main screen
        raw = ["app"]
    if raw[:1] == ["scheduler"]:          # own sub-CLI: status | tick | install | uninstall | dry-run | publish-now
        from .publish import scheduler
        return scheduler.main(raw[1:])
    p = argparse.ArgumentParser(prog="pantheon", description="Pantheon: guitar content pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scheduler", help="Pantheon's own publishing scheduler: status | tick | install | uninstall | "
                                     "dry-run | publish-now")

    sp = sub.add_parser("process", help="ingest a video and run the pipeline")
    sp.add_argument("video", type=Path)
    sp.add_argument("--move", action="store_true", help="move instead of copy the original (saves disk)")
    sp.add_argument("--allow-duplicate", action="store_true")
    sp.add_argument("--no-llm", action="store_true", help="use the heuristic selector only")
    sp.add_argument("--until", choices=jobs.STAGES)
    _choice_args(sp)

    si = sub.add_parser("ingest", help="register a video without processing")
    si.add_argument("video", type=Path)
    si.add_argument("--move", action="store_true")
    si.add_argument("--allow-duplicate", action="store_true")

    sr = sub.add_parser("run", help="run/resume a job")
    sr.add_argument("job")
    sr.add_argument("--redo", nargs="*", default=[], choices=jobs.STAGES, help="re-run these stages")
    sr.add_argument("--no-llm", action="store_true")
    sr.add_argument("--until", choices=jobs.STAGES)
    sr.add_argument("--only", choices=[s for s in jobs.STAGES if s != "ingest"],
                    help="run just this one agent (the ones before it must be done)")
    _choice_args(sr)

    sa = sub.add_parser("app", help="open the main screen: upload a recording, choose agents, follow runs")
    sa.add_argument("--port", type=int, default=8760)
    sa.add_argument("--no-browser", action="store_true")

    sv = sub.add_parser("review", help="open the local review page for a job's ORION picks")
    sv.add_argument("job")
    sv.add_argument("--port", type=int, default=8765)

    sd = sub.add_parser("dashboard", help="open the content calendar, approvals and library (all jobs)")
    sd.add_argument("--port", type=int, default=8770)

    for name, hlp in (("connect", "sign in to a platform account in your browser (stored in the macOS Keychain)"),
                      ("disconnect", "remove a platform's stored sign-in from the Keychain")):
        sc = sub.add_parser(name, help=hlp)
        sc.add_argument("platform", choices=["instagram", "youtube", "tiktok"])
    sub.add_parser("accounts", help="show which platform accounts are connected and what they may do")

    sk = sub.add_parser("clips", help="check ORION's clips: approve or reject each one before VULCAN and MERLIN")
    sk.add_argument("job")
    sk.add_argument("--approve", nargs="+", default=[], metavar="CLIP", help="clip numbers or ids, e.g. 1 3 clip_05")
    sk.add_argument("--reject", nargs="+", default=[], metavar="CLIP")
    sk.add_argument("--approve-rest", action="store_true", help="approve every clip not decided yet")
    sk.add_argument("--reject-rest", action="store_true", help="reject every clip not decided yet")
    sk.add_argument("--go", action="store_true", help="when every clip is decided, continue the pipeline")

    sf = sub.add_parser("feedback", help="summarise saved review feedback for tuning")
    sf.add_argument("job")

    ss = sub.add_parser("status", help="show a job's state")
    ss.add_argument("job")
    sub.add_parser("list", help="list jobs")

    args = p.parse_args(raw)
    cfg = load_config()
    cfg.jobs_dir.mkdir(parents=True, exist_ok=True)
    if getattr(args, "no_llm", False):
        cfg.orion.use_llm = "never"
        cfg.merlin.use_llm = "never"

    if args.cmd in ("process", "ingest"):
        job = jobs.ingest(cfg.jobs_dir, args.video, move=args.move, allow_duplicate=args.allow_duplicate,
                          options=_options_from(args, None))
        print(f"Job {job.id}\n  original: {job.source}")
        if args.cmd == "process":
            outcome = orchestrator.run(job, cfg, until=args.until)
            _summary(job)
            if outcome == "failed":
                raise SystemExit(1)
    elif args.cmd == "run":
        job = jobs.find_job(cfg.jobs_dir, args.job)
        new = _options_from(args, jobs.job_options(job))
        if new != jobs.job_options(job):
            problems = jobs.check_options(new, job.state["source"]["duration_s"])
            if problems:
                raise SystemExit("Can't run with these choices: " + "; ".join(problems))
            redo = orchestrator.apply_options(job, new)
            if redo:
                print(f"New choices saved; redoing: {', '.join(redo)}")
        outcome = orchestrator.run(job, cfg, until=args.until, force=args.redo, only=args.only)
        _summary(job)
        if outcome == "failed":
            raise SystemExit(1)
    elif args.cmd == "app":
        from .app import server as app_server
        app_server.serve(cfg, port=args.port, open_browser=not args.no_browser)
    elif args.cmd == "review":
        from .review import server
        server.serve(jobs.find_job(cfg.jobs_dir, args.job), port=args.port)
    elif args.cmd == "dashboard":
        from .dashboard import server as dash
        dash.serve(cfg, port=args.port)
    elif args.cmd in ("connect", "disconnect"):
        import importlib
        try:
            mod = importlib.import_module(f".publish.{args.platform}", __package__)
        except ModuleNotFoundError:
            raise SystemExit(f"The {args.platform} publisher isn't built yet.")
        fn = getattr(mod, args.cmd, None)
        if fn is None:
            raise SystemExit(f"The {args.platform} publisher has no {args.cmd} step yet.")
        fn(cfg)
    elif args.cmd == "accounts":
        from .publish.base import get_publisher
        for plat in ("instagram", "youtube", "tiktok"):
            try:
                st = get_publisher(plat, cfg).auth_status()
                extra = [] if not st.ok else [("public posts" if st.can_publish_publicly else "private posts only"),
                                               ("native scheduling" if st.native_scheduling else "Pantheon scheduler")]
                print(f"{plat:10s} {'✓ ' + st.account if st.ok else '✗ not connected'}  {' · '.join(extra)}  {st.detail}")
            except (ModuleNotFoundError, KeyError):
                print(f"{plat:10s} publisher not built yet")
            except Exception as e:  # never let one platform hide the others; messages carry no secrets
                print(f"{plat:10s} error: {type(e).__name__}: {e}")
    elif args.cmd == "clips":
        _clips_cmd(cfg, args)
    elif args.cmd == "feedback":
        from .review import feedback
        feedback.summarize(jobs.find_job(cfg.jobs_dir, args.job), cfg)
    elif args.cmd == "status":
        job = jobs.find_job(cfg.jobs_dir, args.job)
        print(_status_line(job))
        print(json.dumps(job.state["stages"], indent=2, default=str))
    elif args.cmd == "list":
        for j in jobs.list_jobs(cfg.jobs_dir):
            print(_status_line(j))


def _clips_cmd(cfg, args) -> None:
    from . import clips
    job = jobs.find_job(cfg.jobs_dir, args.job)
    if job.stage("orion")["status"] not in ("done",):
        raise SystemExit(f"ORION hasn't picked clips for {job.id} yet (status: {job.stage('orion')['status']}).")
    norm = lambda c: c if str(c).startswith("clip_") else f"clip_{int(c):02d}"   # noqa: E731
    choices = {norm(c): "approved" for c in args.approve} | {norm(c): "rejected" for c in args.reject}
    if args.approve_rest or args.reject_rest:
        rest = "approved" if args.approve_rest else "rejected"
        choices |= {c["clip_id"]: rest for c in clips.clip_list(job) if c["decision"] is None and c["clip_id"] not in choices}
    if choices:
        try:
            clips.decide(job, choices)
        except ValueError as e:
            raise SystemExit(str(e))
    mark = {"approved": "✓ approved", "rejected": "✕ rejected", None: "· not checked"}
    for c in clips.clip_list(job):
        print(f"  {c['clip_id']}  {int(c['start_s'] // 60):3d}:{c['start_s'] % 60:04.1f}  {c['duration_s']:4.1f}s  "
              f"score {c['score']!s:>3}  {mark[c['decision']]:14s} {c['title']}")
    n = clips.counts(job)
    print(f"{n['approved']} approved, {n['rejected']} rejected, {n['open']} still to check. "
          "Or check them with video on the main screen: `pantheon` → Clips.")
    if args.go:
        if n["open"]:
            raise SystemExit("Not continuing: decide every clip first.")
        orchestrator.run(job, cfg)
        _summary(job)


def _choice_args(sp) -> None:
    sp.add_argument("--skip", nargs="+", default=None, choices=jobs.AGENTS + ["athena", "apollo", "zeus"],
                    help="switch these agents off for this job (e.g. --skip vulcan zeus)")
    sp.add_argument("--use", nargs="+", default=None, choices=jobs.AGENTS + ["athena", "apollo", "zeus"],
                    help="switch these agents back on")
    sp.add_argument("--clips", default=None,
                    help="your own time ranges instead of ORION's picks, e.g. \"1:20-1:45, 3:02-3:30\"")


def _options_from(args, base: dict | None) -> dict:
    o = jobs.normalise_options(base)
    if base is None:
        o = jobs.default_options()
    plat_of = {v: k for k, v in jobs.AGENT_OF_PLATFORM.items()}
    for names, on in ((args.use or [], True), (args.skip or [], False)):
        for n in names:
            if n in jobs.AGENTS:
                o["agents"][n] = on
            elif on and plat_of[n] not in o["platforms"]:
                o["platforms"].append(plat_of[n])
                o["agents"]["merlin"] = True     # publishers need MERLIN's captions and schedule
            elif not on and plat_of[n] in o["platforms"]:
                o["platforms"].remove(plat_of[n])
    if args.use and "merlin" in args.use and not o["platforms"]:
        o["platforms"] = list(jobs.PLATFORMS)
    if args.clips is not None:
        o["clips"] = jobs.parse_ranges(args.clips) if args.clips.strip() else []
    return jobs.normalise_options(o)


def _summary(job: jobs.Job) -> None:
    print("\n" + _status_line(job))
    o = job.stage("orion")
    if o["status"] == "done":
        out = o["outputs"]
        print(f"ORION: {out['clips']} clip(s) from {out['candidates']} candidates (selector: {out['selector']})")
    rep = job.path("90_report", "report.md")
    if rep.exists():
        print(f"Run report: {rep}")


if __name__ == "__main__":
    main()
