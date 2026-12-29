"""Build dist/Pantheon.app and dist/Pantheon.dmg from what is installed on this Mac (no downloads).

    .venv/bin/python packaging/macos/build_app.py [--no-dmg]

Inside the app:
  Contents/MacOS/Pantheon          native window (packaging/macos/main.swift), starts the server below
  Contents/Resources/python/       this Mac's Python 3.10 (pyenv) + Pantheon's packages from .venv + pantheon/
  Contents/Resources/bin/          ffmpeg, ffprobe (Homebrew)
  Contents/Resources/lib/          every Homebrew library those need, so nothing points outside the app
  Contents/Resources/docs/         the connect guides shown on the welcome page

Every Mach-O file is relinked to libraries inside the app (install_name_tool) and then signed ad hoc. The build
fails if any binary still refers to /opt/homebrew, /usr/local or a home folder. Apple Silicon only.
"""
from __future__ import annotations

import argparse
import os
import plistlib
import re
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "dist"
APP = DIST / "Pantheon.app"
C = APP / "Contents"
RES = C / "Resources"
PY = RES / "python"
LIB = RES / "lib"
VERSION = "0.1.0"
FOREIGN = ("/opt/homebrew/", "/usr/local/", str(Path.home()) + "/")
SKIP_STDLIB = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "site-packages", "__pycache__",
               "unittest/test", "distutils/tests", "sqlite3/test", "ctypes/test"}
SKIP_SITE = re.compile(r"^(pip|setuptools|_distutils_hack|pkg_resources|guitarflow|pantheon|__editable__)"
                       r"|distutils-precedence\.pth$|pantheon-project\.pth$")


def sh(*cmd, check=True, capture=True) -> str:
    r = subprocess.run([str(c) for c in cmd], capture_output=capture, text=True)
    if check and r.returncode:
        raise SystemExit(f"failed: {' '.join(map(str, cmd))}\n{r.stderr}")
    return r.stdout if capture else ""


def step(msg):
    print(f"▸ {msg}", flush=True)


def copytree(src: Path, dst: Path, skip=lambda rel: False):
    for dirpath, dirnames, filenames in os.walk(src):
        rel = Path(dirpath).relative_to(src)
        dirnames[:] = [d for d in dirnames if not skip(rel / d) and d != "__pycache__"]
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for f in filenames:
            if skip(rel / f) or f.endswith((".pyc", ".pyo")):
                continue
            s = Path(dirpath) / f
            if s.is_symlink() and not s.exists():
                continue
            shutil.copy2(s, dst / rel / f, follow_symlinks=True)


# ---------------------------------------------------------------- pieces
def build_launcher():
    step("compiling the window (Swift)")
    (C / "MacOS").mkdir(parents=True)
    sh("swiftc", "-O", "-target", "arm64-apple-macos13.0", "-o", C / "MacOS" / "Pantheon",
       ROOT / "packaging/macos/main.swift", "-framework", "Cocoa", "-framework", "WebKit")
    plistlib.dump({
        "CFBundleName": "Pantheon", "CFBundleDisplayName": "Pantheon", "CFBundleExecutable": "Pantheon",
        "CFBundleIdentifier": "app.pantheon.desktop", "CFBundleVersion": VERSION,
        "CFBundleShortVersionString": VERSION, "CFBundlePackageType": "APPL", "CFBundleIconFile": "AppIcon",
        "LSMinimumSystemVersion": "13.0", "LSArchitecturePriority": ["arm64"], "NSHighResolutionCapable": True,
        "LSApplicationCategoryType": "public.app-category.video",
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        "NSHumanReadableCopyright": "Pantheon",
    }, open(C / "Info.plist", "wb"))


def build_icon():
    step("making the app icon")
    src = ROOT / "assets/pantheon-icon-1024.png"
    iconset = DIST / "AppIcon.iconset"
    shutil.rmtree(iconset, ignore_errors=True)
    iconset.mkdir()
    for size in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            px = size * scale
            name = f"icon_{size}x{size}{'@2x' if scale == 2 else ''}.png"
            sh("sips", "-z", px, px, src, "--out", iconset / name)
    sh("iconutil", "-c", "icns", iconset, "-o", RES / "AppIcon.icns")
    sh("sips", "-z", 256, 256, src, "--out", RES / "AppIcon.png")
    shutil.rmtree(iconset)


def copy_python():
    step("copying Python 3.10")
    base = Path(sys.base_prefix)
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    (PY / "bin").mkdir(parents=True)
    shutil.copy2(base / "bin" / ver, PY / "bin" / ver)
    os.symlink(ver, PY / "bin" / "python3")
    (PY / "lib").mkdir()
    shutil.copy2(base / "lib" / f"lib{ver}.dylib", PY / "lib" / f"lib{ver}.dylib")

    def skip_std(rel: Path) -> bool:
        s = rel.as_posix()
        return (s in SKIP_STDLIB or s.startswith("config-") or "_tkinter" in s
                or any(s.startswith(x + "/") for x in SKIP_STDLIB))
    copytree(base / "lib" / ver, PY / "lib" / ver, skip_std)

    step("copying Pantheon's packages")
    site_src = Path(sysconfig.get_paths()["purelib"])
    site = PY / "lib" / ver / "site-packages"
    site.mkdir()
    for item in sorted(site_src.iterdir()):
        if SKIP_SITE.search(item.name):
            continue
        if item.is_dir():
            copytree(item, site / item.name)          # keep tests/: numpy and scipy import parts of them
        else:
            shutil.copy2(item, site / item.name)
    copytree(ROOT / "pantheon", site / "pantheon", lambda rel: rel.name == "tests")


def copy_ffmpeg():
    step("copying ffmpeg and ffprobe")
    (RES / "bin").mkdir()
    for b in ("ffmpeg", "ffprobe"):
        src = shutil.which(b)
        if not src:
            raise SystemExit(f"{b} not found: brew install ffmpeg")
        shutil.copy2(os.path.realpath(src), RES / "bin" / b)


def copy_docs():
    step("copying the guides")
    d = RES / "docs"
    (d / "connect").mkdir(parents=True)
    shutil.copy2(ROOT / "docs/CONNECTING.md", d / "CONNECTING.md")
    for f in (ROOT / "docs/connect").glob("*.md"):
        shutil.copy2(f, d / "connect" / f.name)
    if (ROOT / "docs/tiktok-app-site").is_dir():
        shutil.copytree(ROOT / "docs/tiktok-app-site", d / "tiktok-app-site")


# ---------------------------------------------------------------- relinking
def is_macho(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            return f.read(4) in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca")
    except OSError:
        return False


def own_id(p: Path) -> str | None:
    ids = [l.strip() for l in sh("otool", "-D", p).splitlines()[1:]
           if l.strip().startswith(("/", "@")) and not l.rstrip().endswith(":")]   # skip "(architecture …):" headers
    return ids[0] if ids else None


def deps(p: Path) -> list[str]:
    out = sh("otool", "-L", p).splitlines()[1:]
    own = own_id(p)
    names = [l.strip().split(" (")[0] for l in out if l.strip().startswith(("/", "@")) and not l.rstrip().endswith(":")]
    return [n for n in names if n != own and Path(n).name != p.name]


def rpaths(p: Path) -> list[str]:
    out = sh("otool", "-l", p).splitlines()
    return [out[i + 2].split()[1] for i, l in enumerate(out) if "LC_RPATH" in l]


def relink_all():
    step("relinking libraries into the app")
    LIB.mkdir(exist_ok=True)
    inside: dict[str, Path] = {}                       # basename -> path inside the app
    for p in PY.rglob("*.dylib"):
        inside.setdefault(p.name, p)
    queue = [p for p in RES.rglob("*") if p.is_file() and not p.is_symlink() and is_macho(p)]
    done: set[Path] = set()
    while queue:
        f = queue.pop()
        if f in done:
            continue
        done.add(f)
        os.chmod(f, os.stat(f).st_mode | 0o200)
        oid = own_id(f)
        if oid and oid.startswith(FOREIGN):          # a library named after the folder it was built in
            sh("install_name_tool", "-id", f"@rpath/{f.name}", f)
        rps = rpaths(f)
        for dep in deps(f):
            real = None
            if dep.startswith(FOREIGN):
                real = Path(dep)
            elif dep.startswith("@rpath/"):
                for rp in rps:
                    if rp.startswith(FOREIGN) and (Path(rp) / dep[7:]).exists():
                        real = Path(rp) / dep[7:]
                        break
            if real is None:
                continue
            name = real.name
            if name not in inside:
                tgt = LIB / name
                shutil.copy2(os.path.realpath(real), tgt)
                os.chmod(tgt, 0o755)
                sh("install_name_tool", "-id", f"@rpath/{name}", tgt)
                inside[name] = tgt
                queue.append(tgt)
            rel = os.path.relpath(inside[name], f.parent)
            sh("install_name_tool", "-change", dep, f"@loader_path/{rel}", f, check=False)
        for rp in rps:
            if rp.startswith(FOREIGN):
                sh("install_name_tool", "-delete_rpath", rp, f, check=False)
    return done


def scrub_home():
    """Python bakes the folder it was installed in (/Users/<you>/.pyenv/…) into a few files. Replace the home part
    with a same-length placeholder so the app carries nothing about the Mac it was built on."""
    home = str(Path.home()).encode()
    placeholder = b"/Users/builder".ljust(len(home), b"/")[:len(home)]
    n = 0
    for f in RES.rglob("*"):
        if f.is_file() and not f.is_symlink():
            data = f.read_bytes()
            if home in data:
                os.chmod(f, os.stat(f).st_mode | 0o200)
                f.write_bytes(data.replace(home, placeholder))
                n += 1
    step(f"removed this Mac's home folder from {n} file(s)")


def verify_and_sign(files):
    step("checking nothing points outside the app")
    bad = []
    for f in sorted(files):
        for d in deps(f) + [own_id(f) or ""]:
            if d.startswith(FOREIGN):
                bad.append(f"{f.relative_to(APP)} → {d}")
    if bad:
        raise SystemExit("still linked outside the app:\n  " + "\n  ".join(bad[:30]))
    step(f"signing {len(files)} binaries (ad hoc)")
    for f in files:
        sh("codesign", "--force", "--sign", "-", "--timestamp=none", f)
    sh("codesign", "--force", "--sign", "-", "--timestamp=none", APP)


def smoke_test():
    step("starting the bundled Python with a clean environment")
    env = {"HOME": str(Path.home()), "PATH": f"{RES / 'bin'}:/usr/bin:/bin", "PYTHONNOUSERSITE": "1",
           "PYTHONDONTWRITEBYTECODE": "1"}
    code = ("import sys, ssl, lzma, sqlite3, hashlib, ctypes; import numpy, scipy, cv2, librosa, soundfile, anthropic, "
            "pydantic; import pantheon.cli, pantheon.app.server, pantheon.orion.selector; "
            "import pantheon.media as m; print(sys.prefix); print(m._require('ffmpeg'))")
    r = subprocess.run([PY / "bin/python3.10", "-c", code], env=env, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit("bundled Python failed:\n" + r.stderr[-3000:])
    prefix, ff = r.stdout.split()
    assert prefix.startswith(str(PY)), prefix
    assert ff.startswith(str(RES / "bin")), ff
    out = subprocess.run([RES / "bin/ffmpeg", "-hide_banner", "-version"], capture_output=True, text=True, env=env)
    if out.returncode:
        raise SystemExit("bundled ffmpeg failed:\n" + out.stderr[-2000:])
    print("  ok:", out.stdout.splitlines()[0])


def make_dmg():
    step("making Pantheon.dmg")
    stage = DIST / "dmg"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    sh("ditto", APP, stage / "Pantheon.app")
    os.symlink("/Applications", stage / "Applications")
    shutil.copy2(ROOT / "docs/INSTALLING.md", stage / "Read me first.md")
    dmg = DIST / "Pantheon.dmg"
    dmg.unlink(missing_ok=True)
    sh("hdiutil", "create", "-volname", "Pantheon", "-srcfolder", stage, "-ov", "-format", "UDZO", dmg)
    shutil.rmtree(stage)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-dmg", action="store_true")
    a = ap.parse_args()
    if os.uname().machine != "arm64":
        raise SystemExit("build on an Apple Silicon Mac")
    shutil.rmtree(APP, ignore_errors=True)
    RES.mkdir(parents=True)
    build_launcher()
    build_icon()
    copy_python()
    copy_ffmpeg()
    copy_docs()
    files = relink_all()
    files.add(C / "MacOS" / "Pantheon")
    scrub_home()
    verify_and_sign(files)
    smoke_test()
    size = sh("du", "-sh", APP).split()[0]
    print(f"✓ {APP}  ({size})")
    if not a.no_dmg:
        make_dmg()
        print(f"✓ {DIST / 'Pantheon.dmg'}  ({sh('du', '-sh', DIST / 'Pantheon.dmg').split()[0]})")


if __name__ == "__main__":
    main()
