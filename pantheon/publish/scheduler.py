"""Pantheon's own scheduler (MERLIN): publishes approved posts at their time on platforms without API scheduling
(Instagram, TikTok, and YouTube before its audit), and keeps natively scheduled posts in sync.

    pantheon scheduler status                 is it installed, when did it last run, what's next
    pantheon scheduler tick [--dry-run]       one pass: publish what's due, retry, sync, check processing posts
    pantheon scheduler install [--interval N] add a launchd agent that runs `tick` every N minutes (asks first)
    pantheon scheduler uninstall              remove it (asks first); posts it was holding go back to "approved"
    pantheon scheduler dry-run [--job J]      check every unpublished post with the publishers' dry run (no uploads)
    pantheon scheduler publish-now <entry-id> publish one approved post immediately

Also runnable as `python -m <package>.publish.scheduler …` (that is what the launchd agent calls).

On macOS a launchd agent runs the tick every few minutes while the Mac is awake; on Windows a Task Scheduler task
("Pantheon scheduler") does the same while the PC is on and awake, through a small scheduler_tick.pyw (schtasks
can't set environment variables) run by pythonw.exe, so no console window appears. On Linux a systemd user timer ("pantheon-scheduler") runs it, or, without systemd, a crontab line
tagged "# pantheon-scheduler".
launchd runs the tick every few minutes while the Mac is awake. When the Mac sleeps, launchd runs the missed tick
once on wake; posts whose time passed are then published late (within `merlin.late_window_hours`) or wait for your
decision in the dashboard (`merlin.missed_post = "ask"`). Nothing runs while the Mac is off or asleep: the dashboard
says so instead of pretending a post is safely scheduled.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..config import PROJECT_ROOT, Config, load_config
from ..jobs import write_json
from ..merlin import calendar as cal_mod
from ..oscompat import WINDOWS as REAL_WINDOWS             # the OS we run on (locks, flags); _win() picks the scheduler
from . import stage

MACHINE = stage.MACHINE                                    # "Mac" / "PC" / "computer" for the wording
WIN_TASK = "Pantheon scheduler"

# The app sets PANTHEON_SCHEDULER_LABEL (app.pantheon.scheduler) so it never replaces the dev/CLI agent.
LABEL = os.environ.get("PANTHEON_SCHEDULER_LABEL") or "com.pantheon.scheduler"
DEFAULT_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
# Passed on to the agent when set (the app's own home/docs folders, bytecode and cache settings).
PASS_ENV = ("PANTHEON_HOME", "PANTHEON_DOCS_DIR", "PANTHEON_SCHEDULER_LABEL", "PYTHONPYCACHEPREFIX",
            "PYTHONDONTWRITEBYTECODE", "NUMBA_CACHE_DIR", "PYTHONNOUSERSITE")
# The real package folder (pantheon/), not the name it was imported under (an old-name symlink may still exist).
MODULE = f"{Path(__file__).resolve().parent.parent.name}.publish.scheduler"
LOG_MAX = 1_000_000


def _win() -> bool:
    return sys.platform == "win32"


def _linux() -> bool:
    return sys.platform.startswith("linux")


def unit_name() -> str:
    """Linux: systemd unit / crontab tag (PANTHEON_SCHEDULER_LABEL slugified, else pantheon-scheduler)."""
    label = os.environ.get("PANTHEON_SCHEDULER_LABEL") or ""
    slug = re.sub(r"[^a-z0-9_.-]+", "-", label.lower()).strip("-.")
    return slug or "pantheon-scheduler"


def task_name() -> str:
    """Windows Task Scheduler task name (PANTHEON_SCHEDULER_LABEL also works as the name)."""
    return os.environ.get("PANTHEON_SCHEDULER_LABEL") or WIN_TASK


def agents_dir() -> Path:
    if stage.env("LAUNCHAGENTS_DIR"):
        return Path(stage.env("LAUNCHAGENTS_DIR")).expanduser()
    if _win():                                             # where install notes what it set up (task.json)
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Pantheon" / "scheduler"
    if _linux():                                           # systemd user units
        return _config_home() / "systemd" / "user"
    return Path("~/Library/LaunchAgents").expanduser()


def _config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def plist_path() -> Path:
    """macOS: the launchd plist. Windows: task.json, install's record of the task (pythonw.exe, .pyw, interval)."""
    if _win():
        return agents_dir() / f"{task_name()}.task.json"
    if _linux():                                           # install's record: method (systemd/cron), python, interval
        base = agents_dir() if scratch_dir() else _config_home() / "pantheon"
        return base / f"{unit_name()}.scheduler.json"
    return agents_dir() / f"{LABEL}.plist"


def _run(args: list[str], timeout: int = 30, input: str | None = None) -> subprocess.CompletedProcess:
    """Helper commands (schtasks, powershell, systemctl, crontab); on Windows without a console window flashing up."""
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=input,
                          creationflags=0x08000000 if REAL_WINDOWS else 0)    # CREATE_NO_WINDOW


def _win_task() -> dict:
    try:
        return json.loads(plist_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def installed() -> bool:
    if _linux():
        return _linux_installed()
    if _win():
        if scratch_dir():
            return plist_path().is_file()
        try:
            return _run(["schtasks", "/Query", "/TN", task_name()]).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return plist_path().is_file()


def scratch_dir() -> bool:
    """PANTHEON_LAUNCHAGENTS_DIR set (tests): write the plist there, never call launchctl."""
    return bool(stage.env("LAUNCHAGENTS_DIR"))


def broken() -> str | None:
    """Why launchd can't start the installed agent, e.g. Pantheon.app was moved or the project folder is gone."""
    if not installed():
        return None
    if _linux():
        t = _win_task()                                    # (the same JSON record)
        for k in ("python", "workdir"):
            if t.get(k) and not Path(t[k]).exists():
                return f"Pantheon moved: {t[k]} no longer exists"
        return None
    if _win():
        t = _win_task()
        if not t:
            return None                                    # a task we didn't record: nothing to check
        for k in ("pythonw", "pyw"):
            if not t.get(k) or not Path(t[k]).exists():
                return f"Pantheon moved: {t.get(k) or 'the program'} no longer exists"
        return None
    try:
        pl = plistlib.loads(plist_path().read_bytes())
    except Exception:  # noqa: BLE001
        return "its launchd file can't be read"
    prog = (pl.get("ProgramArguments") or [""])[0]
    if not prog or not Path(prog).exists():
        return f"Pantheon moved: {prog or 'the program'} no longer exists"
    wd = pl.get("WorkingDirectory")
    if wd and not Path(wd).is_dir():
        return f"Pantheon moved: {wd} no longer exists"
    return None


def _domain() -> str:
    return f"gui/{os.getuid()}"


def loaded() -> bool | None:
    """Is the agent loaded in launchd? None when we can't tell (testing with PANTHEON_LAUNCHAGENTS_DIR)."""
    if scratch_dir():
        return None
    if _win() or _linux():
        return installed()
    r = subprocess.run(["launchctl", "print", f"{_domain()}/{LABEL}"], capture_output=True, text=True, timeout=10)
    return r.returncode == 0


def state_path(cfg: Config) -> Path:
    return cfg.calendar_path.parent / "scheduler_state.json"


def log_path(cfg: Config) -> Path:
    return cfg.data_dir / "logs" / "scheduler.log"


def interval_min() -> int | None:
    if not installed():
        return None
    if _win() or _linux():
        return _win_task().get("interval")
    try:
        return int(plistlib.loads(plist_path().read_bytes()).get("StartInterval", 300)) // 60
    except Exception:  # noqa: BLE001
        return None


def info(cfg: Config) -> dict:
    """For the dashboard and `status`: installed / loaded / last tick / health."""
    st = json.loads(state_path(cfg).read_text(encoding="utf-8")) if state_path(cfg).exists() else {}
    inst = installed()
    iv = interval_min() or cfg.merlin.scheduler_interval_min
    last = st.get("last_tick_at")
    health = "not_installed"
    why = broken() if inst else None
    if why:
        health = "broken"                        # launchd can't start it: re-install from where Pantheon is now
    elif inst:
        health = "ok"
        if not last:
            health = "never_ran"
        else:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(last)
            if age > timedelta(minutes=3 * iv + 2):
                health = "stale"                 # Mac asleep/off, or the agent isn't loaded
    return {"installed": inst, "interval_min": iv, "last_tick_at": last, "last_counts": st.get("last_counts", {}),
            "last_error": st.get("last_error"), "health": health, "broken": why, "plist": str(plist_path()),
            "label": LABEL}


# ---------------------------------------------------------------------------------------------- tick

def _notify(text: str) -> None:
    """macOS notification (Linux: notify-send if present); text is passed as an argument, never spliced in."""
    if stage.env("NO_NOTIFY"):
        return
    if sys.platform.startswith("linux"):
        try:
            if shutil.which("notify-send"):
                subprocess.run(["notify-send", "Pantheon", text[:200]], capture_output=True, timeout=10)
        except Exception:  # noqa: BLE001
            pass
        return
    if sys.platform != "darwin":
        return
    try:
        subprocess.run(["osascript", "-e", "on run argv", "-e",
                        'display notification (item 1 of argv) with title "Pantheon"', "-e", "end run", text[:200]],
                       capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001
        pass


def _trim_log(cfg: Config) -> None:
    p = log_path(cfg)
    try:
        if p.exists() and p.stat().st_size > LOG_MAX:
            keep = p.read_bytes()[-LOG_MAX // 2:]
            p.write_bytes(keep)
    except OSError:
        pass


def tick(cfg: Config, *, log=print, dry_run: bool = False, now: datetime | None = None) -> dict | None:
    """One scheduler pass over every job. Only one tick runs at a time."""
    cfg.calendar_path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(cfg.calendar_path.parent / "scheduler.lock", "w")
    if not _try_lock(lock):
        log("another scheduler tick is still running; skipping")
        lock.close()
        return None
    try:
        _trim_log(cfg)
        now = now or stage.utcnow()
        why = broken()
        if why:
            log(f"! The installed scheduler can't start on its own ({why}). Re-install it: "
                "`pantheon scheduler install`, or Turn on in the Calendar.")
        if dry_run:
            return _plan_only(cfg, now, log)
        err = None
        try:
            res = stage.process(cfg, trigger="scheduler", log=log, now=now)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {stage.safe_error(e)}"
            log(f"tick failed: {err}")
            res = {"counts": {}, "events": []}
        st = {"last_tick_at": stage._iso(now), "last_counts": res["counts"], "last_error": err, "pid": os.getpid()}
        write_json(state_path(cfg), st)
        for ev in res["events"]:
            log(f"{stage._iso(now)} {ev['id']} {ev['action']} → {ev['result']}")
        _notify_events(res["events"])
        return res
    finally:
        _unlock(lock)
        lock.close()


def _try_lock(f) -> bool:
    """Non-blocking exclusive lock (a second tick skips instead of queueing up behind a long upload)."""
    try:
        if REAL_WINDOWS:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:                                        # BlockingIOError is an OSError
        return False


def _unlock(f) -> None:
    try:
        if REAL_WINDOWS:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_UN)
    except OSError:
        pass


def _notify_events(events: list[dict]) -> None:
    for ev in events:
        name = stage.NAMES.get(ev["platform"], ev["platform"])
        if ev["result"] == "published":
            _notify(f"Published on {name}: {ev['title']}")
        elif ev["result"] == "failed":
            _notify(f"{name} post failed: {ev['title']}. Open the dashboard to retry.")
        elif ev["result"] == "missed":
            _notify(f"{name} post missed its time while the {MACHINE} slept: decide in the dashboard.")
        elif ev["result"] == "sync_failed":
            _notify(f"Couldn't update the scheduled {name} post: see the dashboard.")


def _plan_only(cfg: Config, now: datetime, log) -> dict:
    cal = cal_mod.read_calendar(cfg.calendar_path)
    inst = installed()
    plan = []
    for e in sorted(cal["entries"], key=lambda x: x.get("planned_at") or ""):
        a = stage.plan_action(e, now, cfg, scheduler_installed=inst)
        if a:
            plan.append({"id": e["id"], "action": a, "planned_at": e.get("planned_at")})
            log(f"  would {a:12s} {e['id']}  (planned {e.get('planned_at')})")
    if not plan:
        log("  nothing to do right now")
    due = [p["id"] for p in plan if p["action"] in ("publish_now", "publish_late")]
    if due:
        log("publisher dry run for the due posts:")
        stage.dry_run(cfg, ids=due, log=log, now=now)
    return {"plan": plan}


# ---------------------------------------------------------------------------------------------- launchd

def _python() -> str:
    venv = PROJECT_ROOT / ".venv" / ("Scripts/python.exe" if _win() else "bin/python")
    return str(venv) if venv.exists() else sys.executable


def _pythonw() -> str:
    """Windows: pythonw.exe next to python.exe (no console window), if it's there."""
    py = Path(_python())
    if py.name.lower() == "python.exe" and (py.parent / "pythonw.exe").exists():
        return str(py.parent / "pythonw.exe")
    return str(py)


def _agent_path() -> str:
    """This process's PATH (the app puts its bundled ffmpeg first), plus the usual folders if missing."""
    parts = [x for x in os.environ.get("PATH", "").split(os.pathsep) if x]
    if _linux():
        parts += [d for d in ("/usr/local/bin", "/usr/bin", "/bin") if d not in parts]
    elif not _win():
        parts += [d for d in DEFAULT_PATH if d not in parts]
    return os.pathsep.join(dict.fromkeys(parts))


def agent_env(cfg: Config) -> dict:
    """The environment the scheduler runs with (plist EnvironmentVariables, or set by the .pyw on Windows)."""
    env = {"PATH": _agent_path(), "PYTHONUNBUFFERED": "1",
           "PANTHEON_DATA_DIR": str(cfg.data_dir), "GF_DATA_DIR": str(cfg.data_dir)}   # GF_*: old name, still read
    env.update({k: os.environ[k] for k in PASS_ENV if os.environ.get(k)})
    if _win() or _linux():
        env["PYTHONUTF8"] = "1"                            # for Python processes started from the tick
    return env


def make_plist(cfg: Config, interval: int) -> dict:
    env = agent_env(cfg)
    return {"Label": LABEL,
            "ProgramArguments": [_python(), "-m", MODULE, "tick"],
            "WorkingDirectory": str(PROJECT_ROOT),
            "StartInterval": int(interval) * 60,
            "RunAtLoad": True,
            "ProcessType": "Background",
            "StandardOutPath": str(log_path(cfg)),
            "StandardErrorPath": str(log_path(cfg)),
            "EnvironmentVariables": env}


def _ask(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        print(question + " (not a terminal: re-run with --yes to confirm)")
        return False
    return input(question + " [y/N] ").strip().lower() in ("y", "yes")


# ---------------------------------------------------------------------------------------------- Windows

def pyw_path(cfg: Config) -> Path:
    home = os.environ.get("PANTHEON_HOME")
    return (Path(home) if home else cfg.data_dir.parent) / "scheduler_tick.pyw"


def make_pyw(cfg: Config) -> str:
    """The script Task Scheduler runs with pythonw.exe: sets the same environment the macOS plist sets, then ticks.
    Every value is written with repr(), so paths with spaces, quotes or backslashes are safe."""
    return "\n".join([
        "# Pantheon scheduler tick: written by `pantheon scheduler install` (Turn on in the Calendar).",
        "# Windows Task Scheduler runs this with pythonw.exe (no console window). Safe to delete via Turn off.",
        "import importlib, os, sys",
        f"os.environ.update({agent_env(cfg)!r})",
        f"sys.path.insert(0, {str(PROJECT_ROOT)!r})",
        f"os.chdir({str(PROJECT_ROOT)!r})",
        f"os.makedirs({str(log_path(cfg).parent)!r}, exist_ok=True)",
        f"sys.stdout = sys.stderr = open({str(log_path(cfg))!r}, 'a', encoding='utf-8', buffering=1)",
        f"importlib.import_module({MODULE!r}).main(['tick'])",
        ""])


def win_task_command(cfg: Config) -> str:
    """/TR value: "<pythonw.exe>" -X utf8 "<scheduler_tick.pyw>" (quoted for paths with spaces). -X utf8: Windows
    Python only reads/writes UTF-8 by default when started in UTF-8 mode (setting PYTHONUTF8 later is too late)."""
    return f'"{_pythonw()}" -X utf8 "{pyw_path(cfg)}"'


def _install_windows(cfg: Config, interval: int, yes: bool, load: bool, log) -> bool:
    interval = min(interval, 1439)                         # schtasks /SC MINUTE /MO accepts 1–1439
    name = task_name()
    log(f"This adds a Windows Task Scheduler task for your user only (\"{name}\"):")
    log(f"  every {interval} min while this PC is on and awake it runs: {win_task_command(cfg)}")
    log("  it publishes only posts you approved, at their planned time (Mode "
        f"{'B' if cfg.publishing.mode == 'auto' else 'A'}), and logs to {log_path(cfg)}")
    log("  remove it any time with: pantheon scheduler uninstall (or Turn off in the Calendar)")
    if not _ask("Install the Pantheon scheduler?", yes):
        log("Not installed.")
        return False
    log_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    pyw = pyw_path(cfg)
    pyw.parent.mkdir(parents=True, exist_ok=True)
    pyw.write_text(make_pyw(cfg), encoding="utf-8")
    if load and scratch_dir():
        log("(PANTHEON_LAUNCHAGENTS_DIR is set: task recorded there only, schtasks not called)")
    elif load:
        r = _run(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(interval), "/TN", name,
                  "/TR", win_task_command(cfg)])
        if r.returncode != 0:
            log(f"schtasks couldn't create it (exit {r.returncode}): {(r.stderr or r.stdout).strip()[:300]}")
            return False
        # schtasks /Create can't set these; without them Windows skips the task on battery power and doesn't
        # catch up after sleep. Best effort: the task works without, only less reliably on a laptop.
        q = name.replace("'", "''")
        ps = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                   "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
                   f"-StartWhenAvailable -MultipleInstances IgnoreNew; Set-ScheduledTask -TaskName '{q}' -Settings $s"],
                  timeout=60)
        if ps.returncode != 0:
            log("Note: couldn't allow the task on battery power; on a laptop, posts may wait until it's plugged in.")
    plist_path().parent.mkdir(parents=True, exist_ok=True)
    plist_path().write_text(json.dumps({"name": name, "pythonw": _pythonw(), "pyw": str(pyw), "interval": interval,
                                        "command": win_task_command(cfg)}, indent=2), encoding="utf-8")
    log("Installed. Approved Instagram/TikTok posts will now show as “held by Pantheon” after the next tick.")
    return True


def _uninstall_windows(cfg: Config, unload: bool, log) -> bool:
    if unload and not scratch_dir():
        r = _run(["schtasks", "/Delete", "/TN", task_name(), "/F"])
        if r.returncode != 0:
            log(f"schtasks couldn't delete it (exit {r.returncode}): {(r.stderr or r.stdout).strip()[:300]}")
            return False                                   # still there: keep holding its posts honestly
    t = _win_task()
    for f in {t.get("pyw"), str(pyw_path(cfg))}:
        if f:
            Path(f).unlink(missing_ok=True)
    plist_path().unlink(missing_ok=True)
    return True


# ---------------------------------------------------------------------------------------------- Linux

CRON_TAG = "# {}"                                          # our crontab line ends with "# pantheon-scheduler"


def _sd(v: str, exec_line: bool = False) -> str:
    """A double-quoted systemd value: \\ and " escaped, % doubled (specifiers), and $ doubled in ExecStart."""
    v = v.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (v.replace("$", "$$") if exec_line else v) + '"'


def linux_command() -> list[str]:
    return [_python(), "-X", "utf8", "-m", MODULE, "tick"]


def make_units(cfg: Config, interval: int) -> tuple[str, str]:
    """(service, timer) for a systemd user timer that runs the tick every `interval` minutes."""
    exe, *args = linux_command()
    service = "\n".join([
        "[Unit]",
        "Description=Pantheon scheduler: publishes the posts you approved at their time",
        "",
        "[Service]",
        "Type=oneshot",
        f"WorkingDirectory={str(PROJECT_ROOT).replace('%', '%%')}",
        "ExecStart=" + " ".join([_sd(exe, True)] + args),
        *[f"Environment={_sd(f'{k}={v}')}" for k, v in agent_env(cfg).items()],
        f"StandardOutput=append:{str(log_path(cfg)).replace('%', '%%')}",
        f"StandardError=append:{str(log_path(cfg)).replace('%', '%%')}",
        ""])
    timer = "\n".join([
        "[Unit]",
        f"Description=Run the Pantheon scheduler every {interval} min",
        "",
        "[Timer]",
        "OnBootSec=2min",
        "OnActiveSec=1min",
        f"OnUnitActiveSec={interval}min",
        "Persistent=true",
        f"Unit={unit_name()}.service",
        "",
        "[Install]",
        "WantedBy=timers.target",
        ""])
    return service, timer


def cron_line(cfg: Config, interval: int) -> str:
    """One crontab line (sh syntax): cd, the environment, the tick, our tag. % must be escaped in crontab."""
    step = min(max(1, interval), 59)
    env = " ".join(shlex.quote(f"{k}={v}") for k, v in agent_env(cfg).items())
    cmd = (f"cd {shlex.quote(str(PROJECT_ROOT))} && env {env} {' '.join(shlex.quote(a) for a in linux_command())}"
           f" >> {shlex.quote(str(log_path(cfg)))} 2>&1")
    return f"*/{step} * * * * {cmd.replace('%', chr(92) + '%')} {CRON_TAG.format(unit_name())}"


def _systemctl(*args: str) -> subprocess.CompletedProcess | None:
    """systemctl --user …, or None when there is no systemctl at all."""
    try:
        return _run(["systemctl", "--user", *args])
    except (OSError, subprocess.SubprocessError):
        return None


def _crontab_lines() -> list[str] | None:
    """The user's crontab lines ([] if none yet), or None when there is no crontab command."""
    try:
        r = _run(["crontab", "-l"])
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return [] if "no crontab" in (r.stderr or "").lower() else None
    return (r.stdout or "").splitlines()


def _ours(line: str) -> bool:
    return line.rstrip().endswith(CRON_TAG.format(unit_name()))


def _linux_installed() -> bool:
    if scratch_dir():
        return plist_path().is_file()
    method = _win_task().get("method")
    if method != "cron":
        r = _systemctl("is-enabled", f"{unit_name()}.timer")
        if r is not None and r.returncode == 0:
            return True
        if method == "systemd":
            return False
    lines = _crontab_lines()
    return bool(lines and any(_ours(x) for x in lines))


def _install_linux(cfg: Config, interval: int, yes: bool, load: bool, log) -> bool:
    unit = unit_name()
    log(f"This adds a scheduler for your user only (systemd user timer \"{unit}\", or a crontab line without systemd):")
    log(f"  every {interval} min while this computer is on and awake (and you're logged in) it runs: "
        f"{' '.join(shlex.quote(a) for a in linux_command())}")
    log("  it publishes only posts you approved, at their planned time (Mode "
        f"{'B' if cfg.publishing.mode == 'auto' else 'A'}), and logs to {log_path(cfg)}")
    log("  remove it any time with: pantheon scheduler uninstall (or Turn off in the Calendar)")
    if not _ask("Install the Pantheon scheduler?", yes):
        log("Not installed.")
        return False
    log_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    service, timer = make_units(cfg, interval)
    d = agents_dir()
    d.mkdir(parents=True, exist_ok=True)
    svc, tmr = d / f"{unit}.service", d / f"{unit}.timer"
    svc.write_text(service, encoding="utf-8")
    tmr.write_text(timer, encoding="utf-8")
    method = "systemd"
    if load and scratch_dir():
        log("(PANTHEON_LAUNCHAGENTS_DIR is set: units written there only, systemctl/crontab not called)")
    elif load:
        r = _systemctl("daemon-reload")
        ok = r is not None and r.returncode == 0
        if ok:
            r = _systemctl("enable", "--now", f"{unit}.timer")
            ok = r is not None and r.returncode == 0
        if not ok:
            why = ("no systemctl" if r is None else (r.stderr or r.stdout or f"exit {r.returncode}").strip()[:200])
            svc.unlink(missing_ok=True)
            tmr.unlink(missing_ok=True)
            _systemctl("daemon-reload")
            lines = _crontab_lines()
            if lines is None:
                log(f"Couldn't install it: no systemd user session ({why}) and no crontab on this computer. "
                    "Approved posts only go out with Publish now.")
                return False
            new = [x for x in lines if not _ours(x)] + [cron_line(cfg, interval)]
            c = _run(["crontab", "-"], input="\n".join(new) + "\n")
            if c.returncode != 0:
                log(f"Couldn't install it: no systemd user session ({why}), and crontab refused the line "
                    f"({(c.stderr or '').strip()[:200]}).")
                return False
            method = "cron"
            log(f"No systemd user session ({why}): added a crontab line instead"
                + (" (every 59 min at most)." if interval > 59 else "."))
    plist_path().parent.mkdir(parents=True, exist_ok=True)
    plist_path().write_text(json.dumps({"method": method, "unit": unit, "python": _python(), "workdir": str(PROJECT_ROOT),
                                        "interval": interval, "command": linux_command()}, indent=2), encoding="utf-8")
    log("Installed. Approved Instagram/TikTok posts will now show as “held by Pantheon” after the next tick.")
    return True


def _uninstall_linux(cfg: Config, unload: bool, log) -> bool:
    unit = unit_name()
    if unload and not scratch_dir():
        if _win_task().get("method") == "cron":
            lines = _crontab_lines() or []
            if any(_ours(x) for x in lines):
                c = _run(["crontab", "-"], input="\n".join(x for x in lines if not _ours(x)) + "\n")
                if c.returncode != 0:
                    log(f"crontab couldn't remove the line: {(c.stderr or '').strip()[:200]}")
                    return False
        else:
            r = _systemctl("disable", "--now", f"{unit}.timer")
            still = _systemctl("is-enabled", f"{unit}.timer")
            if still is not None and still.returncode == 0:
                log(f"systemctl couldn't disable it: {((r and (r.stderr or r.stdout)) or '').strip()[:200]}")
                return False
    for f in (agents_dir() / f"{unit}.service", agents_dir() / f"{unit}.timer"):
        f.unlink(missing_ok=True)
    if unload and not scratch_dir() and _win_task().get("method") != "cron":
        _systemctl("daemon-reload")
    plist_path().unlink(missing_ok=True)
    return True


# ---------------------------------------------------------------------------------------------- install

def install(cfg: Config, *, interval: int | None = None, yes: bool = False, load: bool = True, log=print) -> bool:
    interval = max(1, int(interval or cfg.merlin.scheduler_interval_min))
    if _win():
        return _install_windows(cfg, interval, yes, load, log)
    if _linux():
        return _install_linux(cfg, interval, yes, load, log)
    pl = make_plist(cfg, interval)
    log(f"This adds a launchd agent for your user only ({plist_path()}):")
    log(f"  every {interval} min while this Mac is awake it runs: {' '.join(pl['ProgramArguments'])}")
    log("  it publishes only posts you approved, at their planned time (Mode "
        f"{'B' if cfg.publishing.mode == 'auto' else 'A'}), and logs to {log_path(cfg)}")
    log("  remove it any time with: pantheon scheduler uninstall")
    if not _ask("Install the Pantheon scheduler?", yes):
        log("Not installed.")
        return False
    log_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    plist_path().parent.mkdir(parents=True, exist_ok=True)
    tmp = plist_path().with_suffix(".tmp")
    tmp.write_bytes(plistlib.dumps(pl))
    os.replace(tmp, plist_path())
    if load and scratch_dir():
        log("(PANTHEON_LAUNCHAGENTS_DIR is set: plist written there only, launchctl not called)")
    elif load:
        subprocess.run(["launchctl", "bootout", f"{_domain()}/{LABEL}"], capture_output=True, timeout=20)
        r = subprocess.run(["launchctl", "bootstrap", _domain(), str(plist_path())], capture_output=True, text=True,
                           timeout=20)
        if r.returncode != 0:
            log(f"launchctl couldn't load it (exit {r.returncode}): {r.stderr.strip()[:300]}")
            log("The file is in place; it will load at your next login, or retry: pantheon scheduler install --yes")
            return False
    log("Installed. Approved Instagram/TikTok posts will now show as “held by Pantheon” after the next tick.")
    return True


def uninstall(cfg: Config, *, yes: bool = False, unload: bool = True, log=print) -> bool:
    if not installed():
        log("The Pantheon scheduler isn't installed.")
        return True
    held = [e for e in cal_mod.read_calendar(cfg.calendar_path)["entries"] if stage.is_held(e)]
    log(f"This removes {plist_path()}." + (f" {len(held)} post(s) it is holding go back to “approved” and will "
                                           "NOT be published at their time." if held else ""))
    if not _ask("Uninstall the Pantheon scheduler?", yes):
        log("Kept.")
        return False
    if _win():
        if not _uninstall_windows(cfg, unload, log):
            return False
    elif _linux():
        if not _uninstall_linux(cfg, unload, log):
            return False
    else:
        if unload and not scratch_dir():
            subprocess.run(["launchctl", "bootout", f"{_domain()}/{LABEL}"], capture_output=True, timeout=20)
        plist_path().unlink(missing_ok=True)
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        for e in cal["entries"]:
            if stage.is_held(e):
                e["status"] = "approved"
                e["scheduled_by"] = None
                e["waiting_for"] = "Pantheon's scheduler was uninstalled"
                cal_mod.log(e, "no longer held: Pantheon's scheduler was uninstalled", by="you")
    log("Uninstalled.")
    return True


def request_publish_now(cfg: Config, eid: str, *, by: str = "you") -> dict:
    """Mark one entry for immediate publishing (used by the CLI and the dashboard)."""
    with cal_mod.open_calendar(cfg.calendar_path) as cal:
        e = next((x for x in cal["entries"] if x["id"] == eid), None)
        if e is None:
            raise KeyError("unknown entry")
        if e["status"] not in ("approved", "scheduled", "failed"):
            raise ValueError(f"can't publish a post that is {e['status'].replace('_', ' ')}")
        if e["status"] == "failed":
            if e.get("needs_check"):
                raise ValueError("this post may already be on the platform: check there, then use Retry")
            e["status"] = "approved"
            e["error"] = None
        e["publish_now_requested"] = stage._iso(stage.utcnow())
        e.pop("needs_decision", None)
        e.pop("retry", None)
        cal_mod.log(e, "Publish now requested", by=by)
        return dict(e)


# ---------------------------------------------------------------------------------------------- CLI

def _status(cfg: Config) -> None:
    i = info(cfg)
    ld = loaded() if i["installed"] else False
    print(f"Scheduler: {'installed' if i['installed'] else 'not installed'}"
          + (f", {'loaded' if ld else 'NOT loaded' if ld is False else 'load state unknown'}" if i["installed"] else "")
          + (f", every {i['interval_min']} min" if i["installed"] else ""))
    print(f"Last tick: {i['last_tick_at'] or 'never'}  {i['last_counts'] or ''}"
          + (f"  error: {i['last_error']}" if i["last_error"] else ""))
    if i["broken"]:
        print(f"  ! It can't start: {i['broken']}. Re-install: pantheon scheduler install")
    if i["health"] == "stale":
        print(f"  ! No tick for a while: the {MACHINE} was asleep/off, or the "
              f"{'task' if _win() else 'timer' if _linux() else 'agent'} isn't {'loaded' if not (_win() or _linux()) else 'enabled'}.")
    entries = cal_mod.read_calendar(cfg.calendar_path)["entries"]
    groups = {"held by Pantheon": [e for e in entries if stage.is_held(e)],
              "scheduled on the platform": [e for e in entries if stage.is_platform_scheduled(e)],
              "approved, not scheduled": [e for e in entries if e["status"] == "approved"],
              "publishing / processing": [e for e in entries if e["status"] == "publishing"],
              "failed": [e for e in entries if e["status"] == "failed"],
              "need your decision": [e for e in entries if e.get("needs_decision") or e.get("needs_sync")
                                     or e.get("needs_check")]}
    for k, v in groups.items():
        if v:
            print(f"{k}: {len(v)}")
            for e in sorted(v, key=lambda x: x.get("planned_at") or "")[:5]:
                extra = e.get("error") or e.get("waiting_for") or ""
                print(f"   {e.get('planned_at', '')[:16]}  {e['id']}  {extra[:100]}")


def main(argv: list[str] | None = None, cfg: Config | None = None) -> None:
    p = argparse.ArgumentParser(prog="pantheon scheduler", description="Pantheon's own publishing scheduler")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    t = sub.add_parser("tick")
    t.add_argument("--dry-run", action="store_true", help="show what would happen; upload nothing")
    i = sub.add_parser("install")
    i.add_argument("--interval", type=int, help="minutes between checks (default merlin.scheduler_interval_min)")
    i.add_argument("--yes", action="store_true")
    i.add_argument("--no-load", action="store_true", help="write the plist only; don't call launchctl/schtasks")
    u = sub.add_parser("uninstall")
    u.add_argument("--yes", action="store_true")
    d = sub.add_parser("dry-run")
    d.add_argument("--job")
    n = sub.add_parser("publish-now")
    n.add_argument("entry")
    a = p.parse_args(argv)
    cfg = cfg or load_config()

    if a.cmd == "status":
        _status(cfg)
    elif a.cmd == "tick":
        r = tick(cfg, dry_run=a.dry_run)
        if r and not a.dry_run and sys.stdout.isatty():
            print(f"done: {r['counts'] or 'nothing due'}")
    elif a.cmd == "install":
        install(cfg, interval=a.interval, yes=a.yes, load=not a.no_load)
    elif a.cmd == "uninstall":
        uninstall(cfg, yes=a.yes)
    elif a.cmd == "dry-run":
        job_id = None
        if a.job:
            from ..jobs import find_job
            job_id = find_job(cfg.jobs_dir, a.job).id
        r = stage.dry_run(cfg, job_id=job_id)
        print(f"{r['ok']} of {r['checked']} posts would be accepted; nothing was uploaded.")
    elif a.cmd == "publish-now":
        request_publish_now(cfg, a.entry)
        r = stage.process(cfg, ids=[a.entry], trigger="you")
        e = next(x for x in cal_mod.read_calendar(cfg.calendar_path)["entries"] if x["id"] == a.entry)
        print(f"{e['id']}: {e['status']}" + (f"  {e['url']}" if e.get("url") else "")
              + (f"  error: {e['error']}" if e.get("error") else "") + f"  ({r['counts']})")


if __name__ == "__main__":
    main(sys.argv[1:])
