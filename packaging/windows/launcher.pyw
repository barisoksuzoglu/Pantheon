"""Pantheon for Windows: starts the engine and opens it in its own window.

Run by the bundled pythonw.exe (no console):  Pantheon\\python\\pythonw.exe Pantheon\\app\\launcher.pyw
  - data and settings: %LOCALAPPDATA%\\Pantheon (never inside the program folder)
  - the window: Microsoft Edge in app mode with its own profile, so it looks like an app and keeps no browsing
    history with your normal Edge; falls back to Chrome, then to the default browser
  - opening Pantheon again while it runs only opens another window
  - after the last window closes, the engine keeps going until no video is processing, then exits
  - first run: adds Pantheon to the Start menu and the desktop
"""
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

PORT = 8760
URL = f"http://127.0.0.1:{PORT}/"
ROOT = Path(__file__).resolve().parents[1]                  # ...\Pantheon
HOME = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Pantheon"
FLAG = HOME / "open-window.flag"
NO_WINDOW = 0x08000000                                      # CREATE_NO_WINDOW


def setup_env():
    (HOME / "logs").mkdir(parents=True, exist_ok=True)
    os.environ.update({
        "PANTHEON_HOME": str(HOME),
        "PANTHEON_DOCS_DIR": str(ROOT / "docs"),
        "PANTHEON_SCHEDULER_LABEL": "Pantheon scheduler",
        "PATH": str(ROOT / "bin") + os.pathsep + os.environ.get("PATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
        "NUMBA_CACHE_DIR": str(HOME / "cache" / "numba"),
        "PYTHONUNBUFFERED": "1",
        "PYTHONUTF8": "1",
    })
    for k in ("PANTHEON_DATA_DIR", "GF_DATA_DIR", "PYTHONHOME", "PYTHONPATH"):
        os.environ.pop(k, None)
    log = open(HOME / "logs" / "app.log", "a", encoding="utf-8", buffering=1)
    log.write(f"\n--- Pantheon started {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
    sys.stdout = sys.stderr = log

    # pythonw has no console, so every ffmpeg call would flash a black window: hide them all.
    _popen_init = subprocess.Popen.__init__

    def quiet_init(self, *a, **kw):
        if not kw.get("creationflags"):
            kw["creationflags"] = NO_WINDOW
        _popen_init(self, *a, **kw)
    subprocess.Popen.__init__ = quiet_init


def answers(path="api/home", timeout=1.0):
    try:
        with urllib.request.urlopen(URL + path, timeout=timeout) as r:
            return json.loads(r.read() or b"{}") if r.status == 200 else None
    except Exception:
        return None


def browser_cmd():
    pf = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    for base in filter(None, pf):
        for rel in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            exe = Path(base) / rel
            if exe.exists():
                return [str(exe), f"--app={URL}", f"--user-data-dir={HOME / 'window'}", "--no-first-run",
                        "--no-default-browser-check", "--window-size=1320,880", "--disable-features=Translate"]
    return None


def open_window():
    cmd = browser_cmd()
    if cmd:
        return subprocess.Popen(cmd, creationflags=NO_WINDOW)
    import webbrowser
    webbrowser.open(URL)
    return None


def job_running() -> bool:
    h = answers()
    return bool(h and (h.get("running") or h.get("queued")))


def make_shortcuts():
    """Start menu + desktop shortcuts to this copy of Pantheon (once; again if the folder was moved)."""
    marker = HOME / "shortcuts.json"
    target = ROOT / "python" / "pythonw.exe"
    try:
        if marker.exists() and json.loads(marker.read_text()).get("root") == str(ROOT):
            return
    except Exception:
        pass
    places = [Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
              Path.home() / "Desktop"]
    ps = []
    for d in places:
        if d.is_dir():
            lnk = str(d / "Pantheon.lnk").replace("'", "''")
            ps.append(f"$s=$w.CreateShortcut('{lnk}');$s.TargetPath='{target}';"
                      f"$s.Arguments='-X utf8 \"{ROOT / 'app' / 'launcher.pyw'}\"';$s.WorkingDirectory='{ROOT}';"
                      f"$s.IconLocation='{ROOT / 'Pantheon.ico'}';$s.Description='Pantheon';$s.Save()")
    if ps:
        script = "$w=New-Object -ComObject WScript.Shell;" + ";".join(ps)
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                       creationflags=NO_WINDOW, timeout=30)
    marker.write_text(json.dumps({"root": str(ROOT)}))


def main():
    # Windows Python reads and writes text as cp1252 unless UTF-8 mode is on, and Turkish captions or "Barış" would
    # break. Restart once in UTF-8 mode (the Mac is UTF-8 already). Children inherit PYTHONUTF8.
    if not sys.flags.utf8_mode:
        os.environ["PYTHONUTF8"] = "1"
        subprocess.Popen([sys.executable, "-X", "utf8", __file__, *sys.argv[1:]], creationflags=NO_WINDOW)
        return
    setup_env()
    if answers():                                          # already running: just another window
        FLAG.write_text("open")
        time.sleep(2)
        if FLAG.exists():                                  # the running copy didn't pick it up (an older version)
            FLAG.unlink(missing_ok=True)
            open_window()
        return
    from pantheon.config import load_config
    from pantheon.claude_auth import load_into_env
    from pantheon.app import server
    load_into_env()
    threading.Thread(target=server.serve, args=(load_config(),), kwargs={"port": PORT, "open_browser": False},
                     daemon=True).start()
    t0 = time.time()
    while not answers():
        if time.time() - t0 > 90:
            raise SystemExit("the engine didn't start within 90 s; see logs\\app.log")
        time.sleep(0.4)
    try:
        make_shortcuts()
    except Exception:
        traceback.print_exc()
    windows = [open_window()]
    idle_since = None
    while True:
        time.sleep(1)
        if FLAG.exists():
            FLAG.unlink(missing_ok=True)
            windows.append(open_window())
        windows = [w for w in windows if w is not None and w.poll() is None]
        if windows:
            idle_since = None
            continue
        if job_running():
            idle_since = None
            continue
        idle_since = idle_since or time.time()
        if time.time() - idle_since > 5:                   # no window and nothing processing
            break
    os._exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        raise
