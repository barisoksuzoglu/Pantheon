"""Pantheon for Linux: starts the engine and opens it in its own window.

Run by the `pantheon` script next to it:  python/bin/python3 -X utf8 -E -s app/launcher.py
  - data and settings: $XDG_DATA_HOME/Pantheon (usually ~/.local/share/Pantheon), never inside the program folder
  - the window: Chrome/Chromium/Edge/Brave/Vivaldi in app mode with its own profile (so it looks like an app and
    keeps nothing in your normal browser); without one of those, a tab in your default browser
  - opening Pantheon again while it runs only opens another window
  - stops when no Pantheon window has been open for a while and no video is processing
  - first run: adds Pantheon to the applications menu (~/.local/share/applications/pantheon.desktop)
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

PORT = 8760
URL = f"http://127.0.0.1:{PORT}/"
ROOT = Path(__file__).resolve().parents[1]                  # .../Pantheon
HOME = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "Pantheon"
BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge",
            "microsoft-edge-stable", "brave-browser", "brave", "vivaldi", "vivaldi-stable")
IDLE_NO_WINDOW = 45          # s without a page once our own app windows have all closed
IDLE_BROWSER_TAB = 180       # s without a page when Pantheon lives in a normal browser tab (we can't see it close)


def setup_env():
    (HOME / "logs").mkdir(parents=True, exist_ok=True)
    os.environ.update({
        "PANTHEON_HOME": str(HOME),
        "PANTHEON_DOCS_DIR": str(ROOT / "docs"),
        "PANTHEON_SCHEDULER_LABEL": "pantheon-scheduler",
        "PATH": str(ROOT / "bin") + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "NUMBA_CACHE_DIR": str(HOME / "cache" / "numba"),
    })
    for k in ("PANTHEON_DATA_DIR", "GF_DATA_DIR", "PYTHONHOME", "PYTHONPATH"):
        os.environ.pop(k, None)
    log = open(HOME / "logs" / "app.log", "a", encoding="utf-8", buffering=1)
    log.write(f"\n--- Pantheon started {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
    sys.stdout = sys.stderr = log


def get(path, timeout=1.0):
    try:
        with urllib.request.urlopen(URL + path, timeout=timeout) as r:
            return json.loads(r.read() or b"{}") if r.status == 200 else None
    except Exception:
        return None


def browser_cmd():
    for name in BROWSERS:
        exe = shutil.which(name)
        if not exe:
            continue
        real = os.path.realpath(exe)
        if real.startswith("/snap/") or "/snap/bin/" in exe:
            # a snap browser may only write inside ~/snap/<name>/: keep its Pantheon profile there
            profile = Path.home() / "snap" / Path(exe).name / "common" / "pantheon-window"
        else:
            profile = HOME / "window"
        return [exe, f"--app={URL}", f"--user-data-dir={profile}", "--class=Pantheon", "--no-first-run",
                "--no-default-browser-check", "--window-size=1320,880", "--disable-features=Translate"]
    return None


def open_window():
    """Returns the window's process, or None when it went to a normal browser tab."""
    cmd = browser_cmd()
    if cmd:
        try:
            return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            traceback.print_exc()
    try:
        subprocess.Popen(["xdg-open", URL], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        import webbrowser
        webbrowser.open(URL)
    return None


def make_desktop_entry():
    """Applications-menu entry pointing at this copy (again if the folder was moved)."""
    apps = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "applications"
    entry = apps / "pantheon.desktop"
    exe = ROOT / "pantheon"
    text = ("[Desktop Entry]\nType=Application\nName=Pantheon\nGenericName=Video posting\n"
            "Comment=One performance in. A week of posts out.\n"
            f'Exec="{exe}"\nIcon={ROOT / "pantheon.png"}\nTerminal=false\n'
            "Categories=AudioVideo;Video;\nStartupWMClass=Pantheon\nStartupNotify=true\n")
    if entry.exists() and entry.read_text(encoding="utf-8", errors="replace") == text:
        return
    apps.mkdir(parents=True, exist_ok=True)
    entry.write_text(text, encoding="utf-8")
    entry.chmod(0o755)
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(apps)], capture_output=True, timeout=20)


def main():
    setup_env()
    if get("api/home"):                                     # already running: just another window
        open_window()
        return
    from pantheon.config import load_config
    from pantheon.claude_auth import load_into_env
    from pantheon.app import server
    load_into_env()
    threading.Thread(target=server.serve, args=(load_config(),), kwargs={"port": PORT, "open_browser": False},
                     daemon=True).start()
    t0 = time.time()
    while not get("api/home"):
        if time.time() - t0 > 90:
            raise SystemExit("the engine didn't start within 90 s; see logs/app.log")
        time.sleep(0.4)
    try:
        make_desktop_entry()
    except Exception:
        traceback.print_exc()
    win = open_window()
    own_window = win is not None
    while True:
        time.sleep(3)
        st = get("api/idle") or {}
        if st.get("busy"):
            continue
        if win is not None and win.poll() is None:          # our app window is still open
            continue
        limit = IDLE_NO_WINDOW if own_window else IDLE_BROWSER_TAB
        if st.get("idle", 0) > limit:                       # no Pantheon page anywhere, nothing processing
            break
    print("no Pantheon window open and nothing processing: stopping")
    os._exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        raise
