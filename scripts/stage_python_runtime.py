#!/usr/bin/env python3
"""Stage relocatable Python + Pillow + BamBuild runtime into `desktop/src-tauri/resources/`.

Modes:
  - `standalone` (default): uses `uv python install` (relocatable `python-build-standalone`)
    and installs `Pillow` into the staged interpreter's `site-packages`. Self-contained for
    release `.dmg`, Windows NSIS `.exe`, and Linux `.deb`/`.AppImage` bundles.
  - `host-dev`: copies BamBuild app code and links/copies the current host venv for fast
    offline local development.

Also ensures `desktop/src-tauri/icons/` are generated from `workspace/web/icon-512.png`.
"""
import argparse
import json
import os
import platform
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


def generate_icons(icons_dir=DEFAULT_ICONS_DIR, src_png=SOURCE_ICON_PNG):
    """Generate PNG, ICO, and ICNS desktop/tray icons from `workspace/web/icon-512.png`."""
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
        rgba.save(
            os.path.join(icons_dir, "icon.ico"),
            format="ICO",
            sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
        rgba.save(os.path.join(icons_dir, "icon.icns"), format="ICNS")
    return icons_dir


def stage_app_code(app_dir):
    """Copy BamBuild Python packages and web UI assets into `app_dir`."""
    _remove_tree(app_dir)
    os.makedirs(app_dir, exist_ok=True)
    ignore = shutil.ignore_patterns(*IGNORE_NAMES)
    for d in APP_DIRS:
        src = os.path.join(REPO_ROOT, d)
        dst = os.path.join(app_dir, d)
        shutil.copytree(src, dst, ignore=ignore)
    gui_dst = os.path.join(app_dir, "gui")
    os.makedirs(gui_dst, exist_ok=True)
    for fn in APP_GUI_FILES:
        src = os.path.join(REPO_ROOT, "gui", fn)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(gui_dst, fn))
    return app_dir


def _find_python_exe_in_dir(py_root):
    if sys.platform.startswith("win"):
        cands = (
            os.path.join(py_root, "python.exe"),
            os.path.join(py_root, "Scripts", "python.exe"),
        )
    else:
        cands = (
            os.path.join(py_root, "bin", "python3"),
            os.path.join(py_root, "bin", "python"),
        )
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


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


def stage_standalone_python(py_dir, python_version="3.12"):
    """Download/install relocatable `python-build-standalone` via `uv` and install `Pillow`."""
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
        # Locate the installed managed cpython directory
        entries = sorted(
            os.path.join(tmp_install, e)
            for e in os.listdir(tmp_install)
            if os.path.isdir(os.path.join(tmp_install, e)) and not e.startswith(".")
        )
        if not entries:
            raise RuntimeError(f"uv python install produced no runtime directory in {tmp_install}")
        # Follow symlinks when copying so the bundled tree is 100% self-contained
        shutil.copytree(entries[0], py_dir, symlinks=True)

    py_exe = _find_python_exe_in_dir(py_dir)
    if not py_exe:
        raise RuntimeError(f"could not locate python executable inside staged runtime {py_dir}")

    subprocess.run(
        [uv_bin, "pip", "install", "--python", py_exe, "--break-system-packages", "--no-cache", "pillow>=10.0.0"],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    _prune_python_tree(py_dir)
    return py_exe


def stage_host_dev_python(py_dir):
    """Create a lightweight venv pointing to the current host Python for fast offline dev builds."""
    _remove_tree(py_dir)
    subprocess.run(
        [sys.executable, "-m", "venv", "--system-site-packages", py_dir],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    py_exe = _find_python_exe_in_dir(py_dir)
    if not py_exe:
        raise RuntimeError(f"could not locate python executable in dev venv {py_dir}")
    return py_exe


def verify_staged_runtime(py_exe, app_dir):
    """Verify staged Python imports Pillow and `workspace.server` cleanly with isolated PYTHONPATH."""
    env = dict(os.environ)
    env["PYTHONPATH"] = app_dir
    env["PYTHONNOUSERSITE"] = "1"
    probe = (
        "import json, PIL, PIL.Image, sys; "
        "import bambu_core.platform_paths, workspace.server; "
        "print(json.dumps({'python': sys.version.split()[0], 'pillow': PIL.__version__}))"
    )
    proc = subprocess.run(
        [py_exe, "-I", "-c", probe] if not os.path.islink(py_exe) else [py_exe, "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"staged runtime verification failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    # Parse last non-empty line in case of harmless warnings
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def stage_all(resources_dir=DEFAULT_RESOURCES_DIR, icons_dir=DEFAULT_ICONS_DIR, mode="standalone", python_version="3.12"):
    os.makedirs(resources_dir, exist_ok=True)
    generate_icons(icons_dir=icons_dir)
    app_dir = stage_app_code(os.path.join(resources_dir, "app"))
    py_dir = os.path.join(resources_dir, "python")
    if mode == "standalone":
        py_exe = stage_standalone_python(py_dir, python_version=python_version)
    elif mode == "host-dev":
        py_exe = stage_host_dev_python(py_dir)
    else:
        raise ValueError(f"unsupported mode: {mode}")

    # Re-run verification with plain PYTHONPATH (not -I which strips PYTHONPATH!)
    env = dict(os.environ)
    env["PYTHONPATH"] = app_dir
    env["PYTHONNOUSERSITE"] = "1"
    probe = (
        "import json, PIL, PIL.Image, sys; "
        "import bambu_core.platform_paths, workspace.server; "
        "print(json.dumps({'python': sys.version.split()[0], 'pillow': PIL.__version__}))"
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
    info = json.loads([ln.strip() for ln in proc.stdout.splitlines() if ln.strip()][-1])

    manifest = {
        "mode": mode,
        "platform": sys.platform,
        "arch": platform.machine(),
        "python_version": info["python"],
        "pillow_version": info["pillow"],
        "python_relpath": os.path.relpath(py_exe, resources_dir).replace("\\", "/"),
        "app_relpath": "app",
        "server_relpath": "app/workspace/server.py",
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
