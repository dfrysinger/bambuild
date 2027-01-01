"""Manual `.gcode.3mf` print handoff staging, pruning, and OS opener helpers.

Leaf module extracted from `workspace.printers`. Never imports `workspace.printers`,
`workspace.server`, or `workspace.http_routes`.
"""
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import uuid

from bambu_core import platform_paths

MAX_HANDOFF_FILES = 20


def _find_bambu_connect_binary():
    """Locate Bambu Connect app/executable if installed on the current OS."""
    return platform_paths.find_bambu_connect_binary()


find_bambu_connect_binary = _find_bambu_connect_binary


def _find_bambu_studio_opener():
    """Locate Bambu Studio app/executable if installed on the current OS."""
    cand = platform_paths.default_slicer_app_path("bambu")
    if sys.platform == "darwin":
        if cand and os.path.isdir(cand):
            return cand
        return None
    if cand and os.path.isfile(cand):
        return cand
    return None


find_bambu_studio_opener = _find_bambu_studio_opener


def _prune_handoff_dir(handoff_dir, max_files=MAX_HANDOFF_FILES, keep_path=None):
    """Keep at most `max_files` newest `.3mf` files in `handoff_dir`, never deleting `keep_path`."""
    keep_real = os.path.realpath(keep_path) if keep_path else None
    try:
        entries = []
        for nm in os.listdir(handoff_dir):
            if not nm.lower().endswith(".3mf"):
                continue
            fp = os.path.join(handoff_dir, nm)
            if not os.path.isfile(fp):
                continue
            try:
                st = os.stat(fp)
                entries.append((st.st_mtime, nm, fp))
            except OSError:
                continue
        if len(entries) <= max_files:
            return
        entries.sort(key=lambda item: (item[0], item[1]))
        to_drop = len(entries) - max_files
        dropped = 0
        for _, _, old_fp in entries:
            if dropped >= to_drop:
                break
            if keep_real and os.path.realpath(old_fp) == keep_real:
                continue
            try:
                os.unlink(old_fp)
                dropped += 1
            except OSError:
                pass
    except OSError:
        pass


prune_handoff_dir = _prune_handoff_dir


def _open_handoff_file(file_path, target_app=None):
    """Open `file_path` in the target slicer/Bambu Connect app or OS default handler (non-blocking)."""
    plat = str(sys.platform).lower()
    if plat == "darwin":
        argv = ["open", "-a", target_app, file_path] if target_app else ["open", file_path]
        try:
            subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except OSError:
            if target_app:
                try:
                    subprocess.Popen(
                        ["open", file_path],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return True
                except OSError:
                    return False
            return False
    if plat.startswith("win"):
        if target_app and os.path.isfile(target_app):
            try:
                subprocess.Popen(
                    [target_app, file_path],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **platform_paths.popen_detached_kwargs("win32"),
                )
                return True
            except OSError:
                pass
        startfile = getattr(os, "startfile", None)
        if callable(startfile):
            try:
                startfile(file_path)
                return True
            except OSError:
                return False
        return False
    # Linux / POSIX
    if target_app and os.path.isfile(target_app):
        try:
            subprocess.Popen(
                [target_app, file_path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **platform_paths.popen_detached_kwargs("linux"),
            )
            return True
        except OSError:
            pass
    opener = shutil.which("xdg-open")
    if opener:
        try:
            subprocess.Popen(
                [opener, file_path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **platform_paths.popen_detached_kwargs("linux"),
            )
            return True
        except OSError:
            return False
    return False


open_handoff_file = _open_handoff_file


def dispatch_manual_handoff(
    file_path,
    plate_num,
    *,
    slicer_engine=None,
    dry_run=False,
    remote=False,
    max_files=MAX_HANDOFF_FILES,
    prune_fn=None,
    open_fn=None,
    find_connect_fn=None,
    find_studio_fn=None,
    error_cls=RuntimeError,
):
    """Stage a durable `.gcode.3mf` copy in `~/.bambuild/handoff/` and open it for manual Send.

    When `remote=True`, never launches a host desktop application — returns a download URL instead.
    """
    src = os.path.abspath(str(file_path))
    if not os.path.isfile(src):
        raise error_cls("sliced print artifact missing: %s" % src)
    handoff_dir = platform_paths.bambuild_handoff_dir()
    os.makedirs(handoff_dir, exist_ok=True)

    base = os.path.basename(src)
    stem = re.sub(r"(\.gcode)?\.3mf$", "", base, flags=re.I)
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:64] or ("plate_%d" % int(plate_num or 1))
    stamp = time.strftime("%Y%m%d_%H%M%S")
    ext = ".gcode.3mf" if base.lower().endswith(".gcode.3mf") else ".3mf"
    dest = os.path.join(handoff_dir, "%s_%s%s" % (stamp, safe_stem, ext))
    if os.path.exists(dest):
        dest = os.path.join(handoff_dir, "%s_%s_%s%s" % (stamp, safe_stem, uuid.uuid4().hex[:6], ext))
    # Use copyfile (fresh mtime) and pass keep_path=dest so pruning can never delete this handoff file!
    shutil.copyfile(src, dest)
    do_prune = _prune_handoff_dir if prune_fn is None else prune_fn
    do_prune(handoff_dir, max_files=max_files, keep_path=dest)

    handoff_filename = os.path.basename(dest)
    handoff_download_url = "/api/desktop/handoff/" + urllib.parse.quote(handoff_filename, safe="")

    is_orca = "orca" in str(slicer_engine or "").strip().lower()
    do_find_connect = _find_bambu_connect_binary if find_connect_fn is None else find_connect_fn
    do_find_studio = _find_bambu_studio_opener if find_studio_fn is None else find_studio_fn
    bc = do_find_connect() if is_orca else None
    bs = do_find_studio()
    if bc:
        target_app = bc
        app_label = "Bambu Connect"
    elif bs:
        target_app = bs
        app_label = "Bambu Studio"
    else:
        target_app = None
        app_label = "your slicer"

    opened = False
    if not dry_run and not remote:
        do_open = _open_handoff_file if open_fn is None else open_fn
        opened = do_open(dest, target_app=target_app)

    if opened:
        detail_msg = "Opened in %s — click Send there to start printing" % app_label
    elif remote:
        detail_msg = (
            "Saved %s — download it and open in Bambu Studio or Bambu Connect to print"
            % handoff_filename
        )
    else:
        detail_msg = (
            "Saved %s (could not launch %s automatically) — click Reveal File and open it in Bambu Studio or Bambu Connect to print"
            % (handoff_filename, app_label)
        )

    return {
        "ok": True,
        "transport": "manual_handoff",
        "handoff_file": dest,
        "handoff_filename": handoff_filename,
        "handoff_download_url": handoff_download_url,
        "handoff_app": app_label,
        "opened": opened,
        "remote": bool(remote),
        "dry_run": bool(dry_run),
        "job": detail_msg,
    }
