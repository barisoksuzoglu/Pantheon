"""Assemble dist/Pantheon-Linux.tar.gz on this Mac (64-bit Intel/AMD Linux with glibc 2.28+: Ubuntu 20.04+,
Debian 10+, Fedora 29+, Mint 20+ and friends).

    .venv/bin/python packaging/linux/build_linux.py

Downloads (cached in build-cache/linux/, each kind in its own folder):
  - Python 3.12, relocatable build from astral-sh/python-build-standalone (GitHub), checked against its SHA256SUMS
  - Linux wheels of Pantheon's packages from PyPI (pip download --platform manylinux...), plus secretstorage for the
    keyring
  - FFmpeg 9.1 static build from BtbN/FFmpeg-Builds (GitHub), checked against its checksums.sha256

Layout:
  Pantheon/pantheon              run this (first run adds Pantheon to the applications menu)
  Pantheon/pantheon.png
  Pantheon/Read me first.txt
  Pantheon/app/launcher.py       packaging/linux/launcher.py
  Pantheon/python/               Python + lib/python3.12/site-packages (packages + pantheon/)
  Pantheon/bin/ffmpeg, ffprobe
  Pantheon/docs/                 guides for the welcome page

This Mac can't run Linux programs, so the build checks what it can: files present, every binary is x86-64 Linux,
wheels are manylinux/any, the code compiles, nothing of this Mac's is inside.
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "build-cache" / "linux"
DIST = ROOT / "dist"
OUT = DIST / "Pantheon-Linux"
APPDIR = OUT / "Pantheon"
PBS_TAG = "20261211"
PBS_FILE = f"cpython-3.12.16+{PBS_TAG}-x86_64-unknown-linux-gnu-install_only.tar.gz"
PBS_BASE = f"https://github.com/astral-sh/python-build-standalone/releases/download/{PBS_TAG}/"
FF_FILE = "ffmpeg-n9.1-latest-linux64-gpl-9.1.tar.xz"
FF_BASE = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
REQS = ["anthropic>=2.0", "librosa>=0.11", "numpy>=1.26", "scipy>=1.11", "opencv-python-headless>=4.9",
        "pydantic>=2.6", "soundfile>=0.12", "secretstorage>=3.3"]
SITE_REL = Path("python/lib/python3.12/site-packages")
DROP_STDLIB = ("test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "unittest/test")
UA = {"User-Agent": "Mozilla/5.0 (pantheon-build)"}


def step(m):
    print(f"▸ {m}", flush=True)


def fetch(url: str, dest: Path, fresh=False) -> Path:
    if dest.exists() and dest.stat().st_size > 0 and not fresh:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    tmp.rename(dest)
    return dest


def text(url: str) -> str:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        return r.read().decode()


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def checked(url_base: str, name: str, sums_name: str, folder: str) -> Path:
    """Download `name` and check it against the release's checksum list (re-download once if the cached copy is
    from an older rolling release)."""
    sums = {}
    for line in text(url_base + sums_name).splitlines():
        parts = line.split()
        if len(parts) >= 2:
            sums[parts[-1].lstrip("*")] = parts[0].lower()
    want = sums.get(name)
    if not want:
        raise SystemExit(f"{name} isn't listed in {sums_name}")
    dest = CACHE / folder / name
    for fresh in (False, True):
        f = fetch(url_base + name.replace("+", "%2B"), dest, fresh=fresh)
        if sha256(f) == want:
            print("  SHA-256 ok")
            return f
    dest.unlink(missing_ok=True)
    raise SystemExit(f"{name} doesn't match its published SHA-256; deleted")


def is_linux_x64(p: Path) -> bool:
    with open(p, "rb") as f:
        head = f.read(20)
    return head[:4] == b"\x7fELF" and head[4] == 2 and head[18:20] == b"\x3e\x00"


def get_python():
    step("Python 3.12 for Linux (python-build-standalone)")
    t = checked(PBS_BASE, PBS_FILE, "SHA256SUMS", "python")
    with tarfile.open(t) as tf:
        for m in tf.getmembers():                          # downloaded archive: refuse odd paths and devices
            if m.name.startswith("/") or ".." in Path(m.name).parts or not (m.isfile() or m.isdir() or m.issym()):
                raise SystemExit(f"unexpected entry in the Python archive: {m.name}")
            if m.issym() and (m.linkname.startswith("/") or ".." in Path(m.linkname).parts[:-1] and
                              not (APPDIR / Path(m.name).parent / m.linkname).resolve().is_relative_to(APPDIR.resolve())):
                raise SystemExit(f"unexpected link in the Python archive: {m.name} -> {m.linkname}")
        # share/ (terminfo, man pages) and include/ aren't needed; terminfo also has names that differ only in case,
        # which this Mac's case-insensitive disk can't hold. Anything else that clashes must stop the build.
        keep = [m for m in tf.getmembers() if not m.name.startswith(("python/share/", "python/include/"))]
        seen = {}
        for m in keep:
            if seen.setdefault(m.name.lower(), m.name) != m.name:
                raise SystemExit(f"names differ only in case (can't build on a case-insensitive disk): {m.name}")
        tf.extractall(APPDIR, members=keep)                # makes Pantheon/python/
    lib = APPDIR / "python" / "lib" / "python3.12"
    for d in DROP_STDLIB:
        shutil.rmtree(lib / d, ignore_errors=True)
    for pat in ("tcl*", "tk*", "itcl*", "thread*", "libtcl*", "libtk*"):     # Tcl/Tk only serve tkinter
        for p in (APPDIR / "python" / "lib").glob(pat):
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() and not p.is_symlink() else p.unlink()
    for pat in ("idle*", "2to3*", "pip*", "*-config", "pydoc*"):            # tools, and links to the removed pip
        for p in (APPDIR / "python" / "bin").glob(pat):
            p.unlink()
    shutil.rmtree(APPDIR / "python" / "share", ignore_errors=True)
    shutil.rmtree(APPDIR / "python" / "include", ignore_errors=True)
    for p in lib.rglob("__pycache__"):
        shutil.rmtree(p, ignore_errors=True)
    site = APPDIR / SITE_REL
    for p in site.iterdir():                               # bundled pip/setuptools: not needed to run
        shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink()


def get_wheels():
    step("Linux packages (PyPI)")
    wd = CACHE / "wheels"
    wd.mkdir(parents=True, exist_ok=True)
    plats = ["manylinux_2_28_x86_64", "manylinux_2_27_x86_64", "manylinux_2_24_x86_64", "manylinux_2_17_x86_64",
             "manylinux2014_x86_64", "manylinux_2_5_x86_64", "manylinux1_x86_64"]
    subprocess.run([sys.executable, "-m", "pip", "download", "--quiet", "--only-binary=:all:",
                    *[a for p in plats for a in ("--platform", p)], "--python-version", "3.12",
                    "--implementation", "cp", "--abi", "cp312", "--abi", "abi3", "--abi", "none",
                    "-d", str(wd), *REQS], check=True)
    site = APPDIR / SITE_REL
    wheels = sorted(wd.glob("*.whl"))
    for w in wheels:
        plat = w.name[:-4].split("-")[-1]
        if not (plat == "any" or ("linux" in plat and "x86_64" in plat)):
            raise SystemExit(f"not a Linux x86-64 wheel: {w.name}")
        with zipfile.ZipFile(w) as zf:
            for m in zf.infolist():
                first, _, rest = m.filename.partition("/")
                if first.endswith(".data"):
                    kind, _, inner = rest.partition("/")
                    if kind not in ("purelib", "platlib") or not inner:
                        continue                           # scripts/headers/data: not needed
                    target = site / inner
                else:
                    target = site / m.filename
                if m.is_dir():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(m) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
    print(f"  {len(wheels)} wheels")
    step("Pantheon's code")
    shutil.copytree(ROOT / "pantheon", site / "pantheon",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"))


def get_ffmpeg():
    step("FFmpeg for Linux (BtbN static build)")
    t = checked(FF_BASE, FF_FILE, "checksums.sha256", "ffmpeg")
    (APPDIR / "bin").mkdir()
    with tarfile.open(t) as tf:
        for m in tf.getmembers():
            name = m.name.rsplit("/", 1)[-1]
            if m.isfile() and (name in ("ffmpeg", "ffprobe") and "/bin/" in m.name or name == "LICENSE.txt"):
                out = APPDIR / "bin" / (name if name != "LICENSE.txt" else "FFMPEG-LICENSE.txt")
                with tf.extractfile(m) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst)
    for exe in ("ffmpeg", "ffprobe"):
        p = APPDIR / "bin" / exe
        if not is_linux_x64(p):
            raise SystemExit(f"{exe} is not an x86-64 Linux program")
        p.chmod(0o755)


def app_files():
    step("launcher, icon, guides")
    (APPDIR / "app").mkdir()
    shutil.copy2(ROOT / "packaging/linux/launcher.py", APPDIR / "app" / "launcher.py")
    subprocess.run(["sips", "-z", "512", "512", str(ROOT / "assets/pantheon-icon-1024.png"), "--out",
                    str(APPDIR / "pantheon.png")], check=True, capture_output=True)
    run = APPDIR / "pantheon"
    run.write_text('#!/bin/sh\n'
                   '# Pantheon: starts the engine and opens its window. Data: ~/.local/share/Pantheon\n'
                   'HERE="$(dirname "$(readlink -f "$0")")"\n'
                   'exec "$HERE/python/bin/python3" -X utf8 -E -s "$HERE/app/launcher.py" "$@"\n')
    run.chmod(0o755)
    d = APPDIR / "docs"
    (d / "connect").mkdir(parents=True)
    shutil.copy2(ROOT / "docs/CONNECTING.md", d / "CONNECTING.md")
    for f in (ROOT / "docs/connect").glob("*.md"):
        shutil.copy2(f, d / "connect" / f.name)
    if (ROOT / "docs/tiktok-app-site").is_dir():
        shutil.copytree(ROOT / "docs/tiktok-app-site", d / "tiktok-app-site")
    shutil.copy2(ROOT / "packaging/linux/README-linux.txt", APPDIR / "Read me first.txt")


def checks():
    step("checks")
    site = APPDIR / SITE_REL
    for need in ("numpy", "scipy", "cv2", "librosa", "numba", "llvmlite", "soundfile.py", "_soundfile_data",
                 "anthropic", "pydantic", "pydantic_core", "sklearn", "secretstorage", "jeepney", "cryptography",
                 "pantheon"):
        if not (site / need).exists():
            raise SystemExit(f"missing in site-packages: {need}")
    py = APPDIR / "python" / "bin" / "python3"
    if not is_linux_x64(py.resolve()):
        raise SystemExit("python3 is not an x86-64 Linux program")
    lib = APPDIR / "python" / "lib" / "python3.12"
    core = (APPDIR / "python" / "lib" / "libpython3.12.so.1.0").read_bytes()
    for mod in ("_ssl", "_ctypes", "_sqlite3", "_hashlib", "_lzma", "_bz2", "zlib"):   # built in, or in lib-dynload
        if f"PyInit_{mod}".encode() not in core and not (lib / "lib-dynload" / f"{mod}.cpython-312-x86_64-linux-gnu.so").exists():
            raise SystemExit(f"this Python lacks the {mod} module")
    for need in ("encodings", "json", "sqlite3", "ctypes"):
        if not (lib / need).exists():
            raise SystemExit(f"missing in the Python library: {need}")
    mac = [p for p in APPDIR.rglob("*") if p.is_file() and (p.suffix in (".dylib", ".pyd", ".dll")
                                                            or ".cpython-312-darwin" in p.name)]
    if mac:
        raise SystemExit(f"non-Linux binaries slipped in: {mac[:3]}")
    so = [p for p in site.rglob("*.so") if not is_linux_x64(p)]
    if so:
        raise SystemExit(f"libraries that aren't x86-64 Linux: {so[:3]}")
    r = subprocess.run([sys.executable, "-m", "compileall", "-q", str(site / "pantheon"), str(APPDIR / "app")],
                       capture_output=True, text=True)
    if r.returncode:
        raise SystemExit("compile errors:\n" + r.stdout[-2000:] + r.stderr[-2000:])
    for p in list((site / "pantheon").rglob("__pycache__")) + list((APPDIR / "app").rglob("__pycache__")):
        shutil.rmtree(p, ignore_errors=True)
    home = str(Path.home()).encode()
    leaks = [p for p in APPDIR.rglob("*") if p.is_file() and not p.is_symlink() and p.stat().st_size < 50_000_000
             and home in p.read_bytes()]
    if leaks:
        raise SystemExit(f"this Mac's home folder appears in: {leaks[:3]}")
    print("  ok")


def make_tar():
    step("Pantheon-Linux.tar.gz")
    t = DIST / "Pantheon-Linux.tar.gz"
    t.unlink(missing_ok=True)

    def norm(ti: tarfile.TarInfo):
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = ""
        if ti.isfile():
            ti.mode = 0o755 if (ti.mode & 0o111 or "/bin/" in ti.name or ti.name.endswith("/pantheon")) else 0o644
        elif ti.isdir():
            ti.mode = 0o755
        return ti
    with tarfile.open(t, "w:gz", compresslevel=6) as tf:
        tf.add(APPDIR, arcname="Pantheon", filter=norm)
    return t


def main():
    shutil.rmtree(OUT, ignore_errors=True)
    APPDIR.mkdir(parents=True)
    get_python()
    get_wheels()
    get_ffmpeg()
    app_files()
    checks()
    size = subprocess.run(["du", "-sh", str(APPDIR)], capture_output=True, text=True).stdout.split()[0]
    t = make_tar()
    ts = subprocess.run(["du", "-sh", str(t)], capture_output=True, text=True).stdout.split()[0]
    print(f"✓ {APPDIR}  ({size})\n✓ {t}  ({ts})")


if __name__ == "__main__":
    main()
