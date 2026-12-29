"""The few things that differ between macOS and Windows, in one place (owned by the HUB).

    with locked(f): ...          exclusive lock on an open file (fcntl.flock on macOS, msvcrt.locking on Windows)
    pid_alive(pid)               is a process still running? (never sends a signal on Windows: os.kill(pid, 0)
                                 there would terminate the process)
    move_to_trash(path, name)    the macOS Trash or the Windows Recycle Bin; returns where it went (or "Recycle Bin")
"""
from __future__ import annotations

import os
import shutil
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

WINDOWS = sys.platform == "win32"
LINUX = sys.platform.startswith("linux")


@contextmanager
def locked(f):
    """Exclusive lock on an open file object; blocks until it is free."""
    if WINDOWS:
        import msvcrt
        import time
        f.seek(0)
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)     # retries for ~10 s, then raises
                break
            except OSError:
                time.sleep(0.2)
        try:
            yield f
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield f
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if WINDOWS:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)                     # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        try:
            return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def move_to_trash(path: Path, name: str) -> str:
    """Move a file or folder where the user can restore it from. `name` is used for the macOS Trash."""
    if WINDOWS:
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND), ("wFunc", ctypes.c_uint), ("pFrom", wintypes.LPCWSTR),
                        ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                        ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
        op = SHFILEOPSTRUCTW(wFunc=3, pFrom=str(Path(path).resolve()) + "\0",          # FO_DELETE
                             fFlags=0x0040 | 0x0010 | 0x0400 | 0x0004)    # ALLOWUNDO|NOCONFIRMATION|NOERRORUI|SILENT
        r = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if r or op.fAnyOperationsAborted:
            raise OSError(f"couldn't move it to the Recycle Bin (error {r})")
        return "Recycle Bin"
    if LINUX:
        return _linux_trash(Path(path), name)
    trash = Path.home() / ".Trash"
    dest = trash / name
    if dest.exists():                       # moved here before: never move *into* the old one
        dest = trash / f"{name} {datetime.now():%H%M%S}"
    shutil.move(str(path), dest)
    return str(dest)


def atomic_replace(tmp: Path, path: Path) -> None:
    """os.replace that survives Windows' "file in use" (a reader, an antivirus scan): retries for ~5 s."""
    import time
    for attempt in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if not WINDOWS or attempt == 49:
                raise
            time.sleep(0.1)


def _linux_trash(path: Path, name: str) -> str:
    """The desktop's Trash (freedesktop.org Trash spec): files/ + an info/<name>.trashinfo so "Restore" works.
    Only for paths on the home drive; elsewhere it raises (Pantheon's data lives under the home folder)."""
    from urllib.parse import quote
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "Trash"
    (base / "files").mkdir(parents=True, exist_ok=True)
    (base / "info").mkdir(parents=True, exist_ok=True)
    name = name.replace("/", "-")
    dest, n = base / "files" / name, 1
    while dest.exists() or (base / "info" / f"{dest.name}.trashinfo").exists():
        n += 1
        dest = base / "files" / f"{name} {n}"
    info = base / "info" / f"{dest.name}.trashinfo"
    info.write_text(f"[Trash Info]\nPath={quote(str(Path(path).resolve()))}\n"
                    f"DeletionDate={datetime.now():%Y-%m-%dT%H:%M:%S}\n", encoding="utf-8")
    try:
        shutil.move(str(path), dest)
    except Exception:
        info.unlink(missing_ok=True)
        raise
    return str(dest)
