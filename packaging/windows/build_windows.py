"""Assemble dist/Pantheon-Windows.zip on this Mac (Windows 10/11, 64-bit Intel/AMD).

    .venv/bin/python packaging/windows/build_windows.py

Downloads (cached in build-cache/windows/, each kind in its own folder):
  - Python 3.12 "embeddable" for Windows from python.org
  - Windows wheels of Pantheon's packages from PyPI (pip download --platform win_amd64)
  - FFmpeg for Windows (gyan.dev "essentials" release build), checked against its published SHA-256

Layout of the zip:
  Pantheon/Start Pantheon.cmd       double-click (first run also adds Start menu + desktop shortcuts)
  Pantheon/Pantheon.ico
  Pantheon/Read me first.txt
  Pantheon/app/launcher.pyw         packaging/windows/launcher.pyw
  Pantheon/python/                  embeddable Python + Lib/site-packages (packages + pantheon/)
  Pantheon/bin/ffmpeg.exe, ffprobe.exe
  Pantheon/docs/                    guides for the welcome page

This Mac can't run Windows programs, so the build only checks what it can: files present, wheels match
Windows/CPython 3.12, the code compiles. The first real start happens on a Windows PC.
"""
from __future__ import annotations

import hashlib
import io
import shutil
import struct
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "build-cache" / "windows"
DIST = ROOT / "dist"
OUT = DIST / "Pantheon-Windows"
APPDIR = OUT / "Pantheon"
PYVER = "3.12.10"
PY_URL = f"https://www.python.org/ftp/python/{PYVER}/python-{PYVER}-embed-amd64.zip"
FF_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
REQS = ["anthropic>=2.0", "librosa>=0.11", "numpy>=1.26", "scipy>=1.11", "opencv-python-headless>=4.9",
        "pydantic>=2.6", "soundfile>=0.12"]


def step(m):
    print(f"▸ {m}", flush=True)


def fetch(url: str, dest: Path) -> Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (pantheon-build)"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    tmp.rename(dest)
    return dest


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def get_python():
    step(f"Python {PYVER} for Windows (python.org)")
    z = fetch(PY_URL, CACHE / "python" / Path(PY_URL).name)
    py = APPDIR / "python"
    with zipfile.ZipFile(z) as zf:
        zf.extractall(py)
    pth = next(py.glob("python3*._pth"))
    # sys.path: the stdlib zip, the folder itself, site-packages; `import site` makes .pth files work
    pth.write_text(f"{pth.stem}.zip\n.\nLib\\site-packages\nimport site\n")
    (py / "Lib" / "site-packages").mkdir(parents=True)


def get_wheels():
    step("Windows packages (PyPI)")
    wd = CACHE / "wheels"
    wd.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-m", "pip", "download", "--quiet", "--only-binary=:all:", "--platform",
                    "win_amd64", "--python-version", "3.12", "--implementation", "cp", "--abi", "cp312",
                    "--abi", "abi3", "--abi", "none", "-d", str(wd), *REQS], check=True)
    site = APPDIR / "python" / "Lib" / "site-packages"
    wheels = sorted(wd.glob("*.whl"))
    for w in wheels:
        tags = w.name[:-4].split("-")[-3:]
        if not (tags[2] in ("win_amd64", "any")):
            raise SystemExit(f"not a Windows wheel: {w.name}")
        with zipfile.ZipFile(w) as zf:
            for m in zf.namelist():
                if ".data/" in m.split("/")[0] + "/":      # scripts/headers: not needed
                    continue
                zf.extract(m, site)
    print(f"  {len(wheels)} wheels")
    step("Pantheon's code")
    shutil.copytree(ROOT / "pantheon", site / "pantheon",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"))


def get_ffmpeg():
    step("FFmpeg for Windows (gyan.dev)")
    z = fetch(FF_URL, CACHE / "ffmpeg" / "ffmpeg-release-essentials.zip")
    want = urllib.request.urlopen(urllib.request.Request(FF_URL + ".sha256", headers={"User-Agent": "Mozilla/5.0"}),
                                  timeout=30).read().decode().split()[0].lower()
    if sha256(z) != want:
        z.unlink()
        raise SystemExit("FFmpeg download doesn't match its published SHA-256; deleted, run again")
    print("  SHA-256 ok")
    (APPDIR / "bin").mkdir()
    with zipfile.ZipFile(z) as zf:
        for m in zf.namelist():
            name = m.rsplit("/", 1)[-1]
            if name in ("ffmpeg.exe", "ffprobe.exe") or m.endswith("/LICENSE"):
                with zf.open(m) as src, open(APPDIR / "bin" / (name if name != "LICENSE" else "FFMPEG-LICENSE.txt"), "wb") as dst:
                    shutil.copyfileobj(src, dst)
    for exe in ("ffmpeg.exe", "ffprobe.exe"):
        data = (APPDIR / "bin" / exe).read_bytes()
        if data[:2] != b"MZ":
            raise SystemExit(f"{exe} is not a Windows program")


def make_ico(png: Path, dest: Path):
    """An .ico holding PNG images (Windows Vista+)."""
    sizes = [256, 128, 64, 48, 32, 16]
    blobs = []
    for s in sizes:
        tmp = CACHE / f"ico_{s}.png"
        subprocess.run(["sips", "-z", str(s), str(s), str(png), "--out", str(tmp)], check=True, capture_output=True)
        blobs.append(tmp.read_bytes())
    head = struct.pack("<HHH", 0, 1, len(sizes))
    off = 6 + 16 * len(sizes)
    entries = b""
    for s, b in zip(sizes, blobs):
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(b), off)
        off += len(b)
    dest.write_bytes(head + entries + b"".join(blobs))


def app_files():
    step("launcher, icon, guides")
    (APPDIR / "app").mkdir()
    shutil.copy2(ROOT / "packaging/windows/launcher.pyw", APPDIR / "app" / "launcher.pyw")
    make_ico(ROOT / "assets/pantheon-icon-1024.png", APPDIR / "Pantheon.ico")
    (APPDIR / "Start Pantheon.cmd").write_bytes(
        b'@echo off\r\nstart "" "%~dp0python\\pythonw.exe" -X utf8 "%~dp0app\\launcher.pyw"\r\n')
    d = APPDIR / "docs"
    (d / "connect").mkdir(parents=True)
    shutil.copy2(ROOT / "docs/CONNECTING.md", d / "CONNECTING.md")
    for f in (ROOT / "docs/connect").glob("*.md"):
        shutil.copy2(f, d / "connect" / f.name)
    if (ROOT / "docs/tiktok-app-site").is_dir():
        shutil.copytree(ROOT / "docs/tiktok-app-site", d / "tiktok-app-site")
    readme = (ROOT / "packaging/windows/README-windows.txt").read_text()
    (APPDIR / "Read me first.txt").write_bytes(readme.replace("\n", "\r\n").encode("utf-8-sig"))


def checks():
    step("checks")
    site = APPDIR / "python" / "Lib" / "site-packages"
    for need in ("numpy", "scipy", "cv2", "librosa", "numba", "llvmlite", "soundfile.py", "_soundfile_data",
                 "anthropic", "pydantic", "pydantic_core", "sklearn", "pantheon"):
        if not (site / need).exists():
            raise SystemExit(f"missing in site-packages: {need}")
    for need in ("pythonw.exe", "python.exe", "python312.dll", "python312.zip", "_ssl.pyd", "_sqlite3.pyd",
                 "_ctypes.pyd", "_lzma.pyd"):
        if not (APPDIR / "python" / need).exists():
            raise SystemExit(f"missing in python/: {need}")
    bad = [p for p in site.rglob("*.so")] + [p for p in site.rglob("*.dylib")]
    if bad:
        raise SystemExit(f"macOS binaries slipped in: {bad[:3]}")
    # the code must at least compile (with this Mac's Python; Windows runs 3.12)
    r = subprocess.run([sys.executable, "-m", "compileall", "-q", str(site / "pantheon"), str(APPDIR / "app")],
                       capture_output=True, text=True)
    if r.returncode:
        raise SystemExit("compile errors:\n" + r.stdout[-2000:] + r.stderr[-2000:])
    for p in list((site / "pantheon").rglob("__pycache__")) + list((APPDIR / "app").rglob("__pycache__")):
        shutil.rmtree(p, ignore_errors=True)
    home = str(Path.home()).encode()
    leaks = [p for p in APPDIR.rglob("*") if p.is_file() and p.stat().st_size < 50_000_000 and home in p.read_bytes()]
    if leaks:
        raise SystemExit(f"this Mac's home folder appears in: {leaks[:3]}")
    print("  ok")


def make_zip():
    step("Pantheon-Windows.zip")
    z = DIST / "Pantheon-Windows.zip"
    z.unlink(missing_ok=True)
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(OUT.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(OUT).as_posix())
    return z


def main():
    shutil.rmtree(OUT, ignore_errors=True)
    APPDIR.mkdir(parents=True)
    get_python()
    get_wheels()
    get_ffmpeg()
    app_files()
    checks()
    size = subprocess.run(["du", "-sh", str(APPDIR)], capture_output=True, text=True).stdout.split()[0]
    z = make_zip()
    zs = subprocess.run(["du", "-sh", str(z)], capture_output=True, text=True).stdout.split()[0]
    print(f"✓ {APPDIR}  ({size})\n✓ {z}  ({zs})")


if __name__ == "__main__":
    main()
