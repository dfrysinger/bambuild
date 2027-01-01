#!/usr/bin/env python3
"""Stage relocatable Python + Pillow (+ macOS pyobjc for bsgui) + BamBuild runtime into `desktop/src-tauri/resources/`.

Modes:
  - `standalone` (default): uses `uv python install` (relocatable `python-build-standalone`)
    and installs pinned `Pillow` (plus `pyobjc-framework-*` on macOS for `bsgui`) into the
    staged interpreter's `site-packages`. Self-contained for release `.dmg`, Windows NSIS `.exe`,
    and Linux `.deb`/`.AppImage` bundles.
  - `host-dev`: copies BamBuild app code and links/copies the current host venv for fast
    offline local development.

Also ensures `desktop/src-tauri/icons/` are generated from `workspace/web/icon-512.png`.
"""
import argparse
import glob
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_RESOURCES_DIR = os.path.join(REPO_ROOT, "desktop", "src-tauri", "resources")
DEFAULT_ICONS_DIR = os.path.join(REPO_ROOT, "desktop", "src-tauri", "icons")
SOURCE_ICON_PNG = os.path.join(REPO_ROOT, "workspace", "web", "icon-512.png")

APP_DIRS = ("bambu_core", "cloud", "gcode_inspect", "workspace")
APP_GUI_FILES = ("__init__.py", "slicer.py")
IGNORE_NAMES = ("__pycache__", "*.pyc", "*.pyo", ".DS_Store", "*.tmp", "tests")

PILLOW_SPEC = "pillow==11.2.1"
MACOS_BSGUI_PACKAGES = (
    "pyobjc-framework-Quartz",
    "pyobjc-framework-Cocoa",
    "pyobjc-framework-ApplicationServices",
    "pyobjc-framework-Vision",
)
_VERSIONED_PY_RE = re.compile(r"^python3\.\d+$")


def _remove_tree(path):
    if not os.path.exists(path) and not os.path.islink(path):
        return

    def _onerror(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            func(p)
        except OSError:
            pass

    if os.path.islink(path) or os.path.isfile(path):
        os.unlink(path)
    else:
        shutil.rmtree(path, onerror=_onerror)


def _make_macos_template_tray(rgba_img, size=(32, 32)):
    """Derive a monochrome alpha-masked macOS menu-bar template icon from the color app icon.

    macOS renders template images using ONLY the alpha channel (solid black RGB), so keeping the
    dark square card opaque would turn the menu bar icon into a solid square. We extract the
    bright foreground silhouette (nozzle + isometric cube) into the alpha channel.
    """
    from PIL import Image

    hi = rgba_img.resize((128, 128), Image.Resampling.LANCZOS)
    px = hi.load()
    out = Image.new("RGBA", hi.size, (0, 0, 0, 0))
    opx = out.load()
    w, h = hi.size
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a < 16:
                continue
            # Foreground cube/nozzle pixels are noticeably brighter and more saturated than the dark slate card
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            sat = max(r, g, b) - min(r, g, b)
            # Exclude outer gray border ring by focusing on interior saturated foreground pixels
            in_core = (16 <= x < w - 16) and (16 <= y < h - 16)
            if in_core and sat >= 28:
                alpha = min(255, int(max(sat * 2.4, (lum - 50) * 2.2)))
                if alpha >= 32:
                    opx[x, y] = (0, 0, 0, alpha)
    return out.resize(size, Image.Resampling.LANCZOS)


def generate_icons(icons_dir=DEFAULT_ICONS_DIR, src_png=SOURCE_ICON_PNG):
    """Generate PNG, ICO, ICNS, and macOS template tray icons from `workspace/web/icon-512.png`."""
    from PIL import Image

    if not os.path.isfile(src_png):
        raise FileNotFoundError(f"source icon not found: {src_png}")
    os.makedirs(icons_dir, exist_ok=True)
    with Image.open(src_png) as base:
        rgba = base.convert("RGBA")
        sizes = {
            "32x32.png": (32, 32),
            "128x128.png": (128, 128),
            "128x128@2x.png": (256, 256),
            "icon.png": (512, 512),
            "tray.png": (32, 32),
        }
        for name, sz in sizes.items():
            out_p = os.path.join(icons_dir, name)
            rgba.resize(sz, Image.Resampling.LANCZOS).save(out_p, format="PNG")
        tmpl = _make_macos_template_tray(rgba, size=(32, 32))
        tmpl.save(os.path.join(icons_dir, "tray-template.png"), format="PNG")
        rgba.save(
            os.path.join(icons_dir, "icon.ico"),
            format="ICO",
            sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
        rgba.save(os.path.join(icons_dir, "icon.icns"), format="ICNS")
    return icons_dir


def stage_app_code(app_dir, target_platform=None):
    """Copy BamBuild Python packages and web UI assets into `app_dir`.

    On macOS (`darwin`), stages the full `gui/` package so bundled `bsgui` works out of the box.
    On Windows/Linux, stages only `gui/__init__.py` and `gui/slicer.py`.
    """
    plat = target_platform or sys.platform
    _remove_tree(app_dir)
    os.makedirs(app_dir, exist_ok=True)
    ignore = shutil.ignore_patterns(*IGNORE_NAMES)
    for d in APP_DIRS:
        src = os.path.join(REPO_ROOT, d)
        dst = os.path.join(app_dir, d)
        shutil.copytree(src, dst, ignore=ignore)

    gui_src = os.path.join(REPO_ROOT, "gui")
    gui_dst = os.path.join(app_dir, "gui")
    if plat == "darwin":
        shutil.copytree(gui_src, gui_dst, ignore=ignore)
    else:
        os.makedirs(gui_dst, exist_ok=True)
        for fn in APP_GUI_FILES:
            src = os.path.join(gui_src, fn)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(gui_dst, fn))
    return app_dir


def _find_python_exe_in_dir(py_root, target_platform=None):
    plat = target_platform or sys.platform
    if plat.startswith("win"):
        cands = (
            os.path.join(py_root, "python.exe"),
            os.path.join(py_root, "Scripts", "python.exe"),
        )
        for c in cands:
            if os.path.isfile(c):
                return c
        return None

    bin_dir = os.path.join(py_root, "bin")
    if os.path.isdir(bin_dir):
        # Prefer the canonical non-symlink versioned binary (e.g. bin/python3.12)
        versioned = sorted(
            os.path.join(bin_dir, fn)
            for fn in os.listdir(bin_dir)
            if _VERSIONED_PY_RE.match(fn) and os.path.isfile(os.path.join(bin_dir, fn))
        )
        non_sym = [p for p in versioned if not os.path.islink(p)]
        if non_sym:
            return non_sym[-1]
        if versioned:
            return versioned[-1]

    for c in (
        os.path.join(py_root, "bin", "python3"),
        os.path.join(py_root, "bin", "python"),
    ):
        if os.path.isfile(c):
            return c
    return None


def _dedupe_python_binaries(py_root, target_platform=None):
    """Remove redundant `bin/python` and `bin/python3` symlinks/copies in standalone Unix runtimes.

    Tauri's macOS bundler dereferences symlinks when copying `resources/**/*`, turning
    `python`, `python3`, and `python3.12` into 3x12.2 MB copies (+24.5 MB bloat). Keeping
    only the canonical `bin/python3.X` executable eliminates the duplicate copies.
    """
    plat = target_platform or sys.platform
    if plat.startswith("win"):
        return _find_python_exe_in_dir(py_root, target_platform=plat)

    bin_dir = os.path.join(py_root, "bin")
    if not os.path.isdir(bin_dir):
        return _find_python_exe_in_dir(py_root, target_platform=plat)

    versioned = sorted(
        os.path.join(bin_dir, fn)
        for fn in os.listdir(bin_dir)
        if _VERSIONED_PY_RE.match(fn) and os.path.isfile(os.path.join(bin_dir, fn))
    )
    canonical = None
    for cand in reversed(versioned):
        if not os.path.islink(cand):
            canonical = cand
            break
    if canonical is None and versioned:
        canonical = versioned[-1]

    if canonical is None:
        return _find_python_exe_in_dir(py_root, target_platform=plat)

    # Remove symlink aliases and redundant copies of python / python3 in bin/
    canonical_real = os.path.realpath(canonical)
    canonical_name = os.path.basename(canonical)
    for fn in list(os.listdir(bin_dir)):
        fp = os.path.join(bin_dir, fn)
        if fn == canonical_name:
            continue
        if fn in ("python", "python3"):
            try:
                os.unlink(fp)
            except OSError:
                pass
            continue
        if os.path.islink(fp) and os.path.realpath(fp) == canonical_real:
            try:
                os.unlink(fp)
            except OSError:
                pass
    # Also prune unneeded CLI wrappers (2to3, idle, pydoc, python*-config)
    for pat in ("2to3*", "idle*", "pydoc*", "python*-config"):
        for fp in glob.glob(os.path.join(bin_dir, pat)):
            _remove_tree(fp)

    return canonical


def _prune_python_tree(py_root):
    """Strip unneeded test suites / stdlib caches to keep installer size lean."""
    for root, dirs, files in os.walk(py_root, topdown=True):
        for drop in ("__pycache__", "test", "tests", "idlelib", "tkinter", "turtledemo", "ensurepip"):
            if drop in dirs:
                _remove_tree(os.path.join(root, drop))
                dirs.remove(drop)
        for fn in files:
            if fn.endswith((".pyc", ".pyo", ".pdb")):
                try:
                    os.unlink(os.path.join(root, fn))
                except OSError:
                    pass


def stage_standalone_python(py_dir, python_version="3.12", target_platform=None):
    """Download/install relocatable `python-build-standalone` via `uv` and install runtime packages."""
    plat = target_platform or sys.platform
    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise RuntimeError("`uv` is required for standalone Python staging (install uv or pass --mode host-dev)")

    _remove_tree(py_dir)
    with tempfile.TemporaryDirectory(prefix="bam-uv-py-") as tmp_install:
        env = dict(os.environ)
        env["UV_PYTHON_INSTALL_DIR"] = tmp_install
        subprocess.run(
            [uv_bin, "python", "install", "--managed-python", python_version],
            check=True,
            env=env,
            stdin=subprocess.DEVNULL,
        )
        entries = sorted(
            os.path.join(tmp_install, e)
            for e in os.listdir(tmp_install)
            if os.path.isdir(os.path.join(tmp_install, e)) and not e.startswith(".")
        )
        if not entries:
            raise RuntimeError(f"uv python install produced no runtime directory in {tmp_install}")
        # Dereference symlinks so staged runtimes are self-contained on Windows (no symlink privilege errors)
        # and macOS/Linux; _dedupe_python_binaries removes redundant bin/python and bin/python3 copies by name.
        shutil.copytree(entries[0], py_dir, symlinks=False)

    py_exe = _find_python_exe_in_dir(py_dir, target_platform=plat)
    if not py_exe:
        raise RuntimeError(f"could not locate python executable inside staged runtime {py_dir}")

    pkgs = [PILLOW_SPEC]
    if plat == "darwin":
        pkgs.extend(MACOS_BSGUI_PACKAGES)

    subprocess.run(
        [uv_bin, "pip", "install", "--python", py_exe, "--break-system-packages", "--no-cache", *pkgs],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    _prune_python_tree(py_dir)
    py_exe = _dedupe_python_binaries(py_dir, target_platform=plat)
    if not py_exe or not os.path.isfile(py_exe):
        raise RuntimeError(f"canonical python executable missing after deduplication in {py_dir}")
    return py_exe


def stage_host_dev_python(py_dir):
    """Create a lightweight venv pointing to the current host Python for fast offline dev builds."""
    import sysconfig

    _remove_tree(py_dir)
    subprocess.run(
        [sys.executable, "-m", "venv", "--system-site-packages", py_dir],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    py_exe = _find_python_exe_in_dir(py_dir)
    if not py_exe:
        raise RuntimeError(f"could not locate python executable in dev venv {py_dir}")

    # When invoked from an active venv (e.g. ~/venvs/bsgui), `--system-site-packages` only inherits
    # sys.base_prefix's site-packages, not the calling venv's site-packages. Bridge via a .pth file.
    if os.path.realpath(sys.prefix) != os.path.realpath(sys.base_prefix):
        host_paths = []
        for key in ("purelib", "platlib"):
            p = sysconfig.get_paths().get(key)
            if p and os.path.isdir(p) and p not in host_paths:
                host_paths.append(p)
        if host_paths:
            dst_site = subprocess.check_output(
                [py_exe, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                text=True,
                stdin=subprocess.DEVNULL,
            ).strip()
            if dst_site and os.path.isdir(dst_site):
                with open(os.path.join(dst_site, "_bambuild_host_venv.pth"), "w", encoding="utf-8") as fh:
                    for hp in host_paths:
                        fh.write(hp + "\n")
    return py_exe


def verify_staged_runtime(py_exe, app_dir, target_platform=None):
    """Verify staged Python imports Pillow, `workspace.server`, and (on darwin) `gui.server` cleanly."""
    plat = target_platform or sys.platform
    env = dict(os.environ)
    env["PYTHONPATH"] = app_dir
    env["PYTHONNOUSERSITE"] = "1"
    extra_check = ""
    if plat == "darwin":
        extra_check = "import gui.server; "
    probe = (
        f"import json, PIL, PIL.Image, sys; "
        f"sys.path.insert(0, {app_dir!r}); "
        f"import bambu_core.platform_paths, workspace.server; "
        f"{extra_check}"
        f"print(json.dumps({{'python': sys.version.split()[0], 'pillow': PIL.__version__, 'bsgui': {plat == 'darwin'!r}}}))"
    )
    proc = subprocess.run(
        [py_exe, "-s", "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"staged runtime verification failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def stage_all(resources_dir=DEFAULT_RESOURCES_DIR, icons_dir=DEFAULT_ICONS_DIR, mode="standalone", python_version="3.12"):
    plat = sys.platform
    os.makedirs(resources_dir, exist_ok=True)
    generate_icons(icons_dir=icons_dir)
    app_dir = stage_app_code(os.path.join(resources_dir, "app"), target_platform=plat)
    py_dir = os.path.join(resources_dir, "python")
    if mode == "standalone":
        py_exe = stage_standalone_python(py_dir, python_version=python_version, target_platform=plat)
    elif mode == "host-dev":
        py_exe = stage_host_dev_python(py_dir)
    else:
        raise ValueError(f"unsupported mode: {mode}")

    info = verify_staged_runtime(py_exe, app_dir, target_platform=plat)

    manifest = {
        "mode": mode,
        "platform": plat,
        "arch": platform.machine(),
        "python_version": info["python"],
        "pillow_version": info["pillow"],
        "python_relpath": os.path.relpath(py_exe, resources_dir).replace("\\", "/"),
        "app_relpath": "app",
        "server_relpath": "app/workspace/server.py",
        "bsgui_relpath": "app/gui/server.py" if plat == "darwin" else None,
    }
    manifest_path = os.path.join(resources_dir, "runtime-manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")
    return manifest


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("standalone", "host-dev"), default="standalone")
    ap.add_argument("--python-version", default="3.12")
    ap.add_argument("--resources-dir", default=DEFAULT_RESOURCES_DIR)
    ap.add_argument("--icons-dir", default=DEFAULT_ICONS_DIR)
    ap.add_argument("--icons-only", action="store_true")
    args = ap.parse_args()

    if args.icons_only:
        out = generate_icons(icons_dir=args.icons_dir)
        print(json.dumps({"ok": True, "icons_dir": out}))
        return

    manifest = stage_all(
        resources_dir=args.resources_dir,
        icons_dir=args.icons_dir,
        mode=args.mode,
        python_version=args.python_version,
    )
    print(json.dumps({"ok": True, "manifest": manifest}, indent=2))


if __name__ == "__main__":
    main()
