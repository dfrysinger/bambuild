"""Drive the official, signed Bambu Studio through its GUI.

Bambu Studio draws its own widgets (Accessibility sees only the title bar) and ignores synthetic clicks sent
to a background window, so every action here:
  1. finds the official app (/Applications/BambuStudio.app) and pins its main window to a fixed frame,
  2. captures the window (CGWindowListCreateImage, point scale) and checks a visual landmark before acting,
  3. waits for a pause in the person's typing, brings the app forward for a moment, posts real HID events,
  4. hands focus and the pointer back.
Callers verify the effect against the printer status feed; this module never claims an action worked.
"""
import os
import re
import subprocess
import threading
import time

try:
    import Quartz
    from AppKit import NSWorkspace, NSRunningApplication, NSApplicationActivateIgnoringOtherApps, NSScreen
    from ApplicationServices import (AXUIElementCreateApplication, AXUIElementCopyAttributeValue,
                                     AXUIElementSetAttributeValue, AXUIElementPerformAction, AXValueCreate, kAXValueCGPointType,
                                     kAXValueCGSizeType)
except ImportError:
    Quartz = None
    NSWorkspace = NSRunningApplication = NSApplicationActivateIgnoringOtherApps = NSScreen = None
    AXUIElementCreateApplication = AXUIElementCopyAttributeValue = None
    AXUIElementSetAttributeValue = AXUIElementPerformAction = AXValueCreate = None
    kAXValueCGPointType = kAXValueCGSizeType = None
from PIL import Image

if __package__:
    from . import i18n
else:
    import i18n

APP_PATH = i18n.DEFAULT_STUDIO_APP   # override to test another copy
FRAME = (0, 30, 1920, 964)           # x, y, w, h in screen points (the visible screen); coordinates below are window points
_FRAME_OVERRIDE = threading.local()
STATE_DIR = os.path.expanduser("~/Library/Application Support/printer-gateway/gui")
KEYS = {"0": 29, "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26, "8": 28, "9": 25, ".": 47,
        "return": 36, "escape": 53, "delete": 51, "tab": 48, "a": 0}

GuiError = i18n.GuiError

_EVIDENCE_HOOKS = None  # registered by gui.evidence: (step_fn, shot_fn)


def register_evidence_hooks(step_fn, shot_fn):
    """Register evidence trace/screenshot hooks without creating a bsapp -> evidence import cycle."""
    global _EVIDENCE_HOOKS
    _EVIDENCE_HOOKS = (step_fn, shot_fn)


def _evidence_step(what, **seen):
    hooks = _EVIDENCE_HOOKS
    if hooks is not None:
        hooks[0](what, **seen)


def _evidence_shot(name, im, **kw):
    hooks = _EVIDENCE_HOOKS
    if hooks is not None:
        hooks[1](name, im, **kw)


# ------------------------------------------------------------------ app and window
def _app_path(app_path=None):
    """Resolve target .app bundle path dynamically, honoring BSGUI_APP when app_path is omitted."""
    if app_path:
        return os.path.abspath(os.path.expanduser(app_path))
    env_app = str(os.environ.get("BSGUI_APP") or "").strip()
    if env_app:
        return os.path.abspath(os.path.expanduser(env_app))
    return os.path.abspath(os.path.expanduser(APP_PATH))


def _is_studio_app(eff_path):
    """True when `eff_path` is Bambu Studio (or an isolated Studio test clone), not Bambu Connect."""
    name = os.path.basename(str(eff_path or "")).lower()
    return "connect" not in name


def _bundle_identifier(app_path=None):
    """Read CFBundleIdentifier from `<app_path>/Contents/Info.plist` (fallback com.bambulab.bambu-studio)."""
    ap = _app_path(app_path)
    plist_p = os.path.join(ap, "Contents", "Info.plist")
    if os.path.isfile(plist_p):
        try:
            import plistlib
            with open(plist_p, "rb") as fh:
                bid = plistlib.load(fh).get("CFBundleIdentifier")
            if bid:
                return str(bid)
        except Exception:
            pass
    return "com.bambulab.bambu-studio"


def _studio_isolation_pins(eff_path):
    """Return `(pinned_pid, datadir)` for Bambu Studio isolation, or `(None, None)` for non-Studio apps."""
    if not _is_studio_app(eff_path):
        return None, None
    raw_pid = str(os.environ.get("BSGUI_PID") or "").strip()
    pinned_pid = None
    if raw_pid:
        try:
            val = int(raw_pid)
            if val > 0:
                pinned_pid = val
        except ValueError:
            pinned_pid = -1  # invalid pin -> fail closed
    raw_dd = str(os.environ.get("BSGUI_DATADIR") or "").strip()
    datadir = os.path.abspath(os.path.expanduser(raw_dd)) if raw_dd else None
    return pinned_pid, datadir


def _bundle_executable(app_path):
    """Return the main executable path inside a macOS .app bundle."""
    ap = _app_path(app_path)
    plist_p = os.path.join(ap, "Contents", "Info.plist")
    if os.path.isfile(plist_p):
        try:
            import plistlib
            with open(plist_p, "rb") as fh:
                exe_name = plistlib.load(fh).get("CFBundleExecutable")
            if exe_name:
                return os.path.join(ap, "Contents", "MacOS", str(exe_name))
        except Exception:
            pass
    stem = os.path.splitext(os.path.basename(ap))[0]
    return os.path.join(ap, "Contents", "MacOS", stem)


def app_pid(app_path=None):
    """Return the live GUI PID for `app_path`.

    Always prefers `process_pid()` (kernel process table via `ps`) over
    `NSWorkspace.sharedWorkspace().runningApplications()`, because `NSWorkspace`'s cached app
    list goes stale in long-running daemons without an active `NSRunLoop`.
    Under Studio isolation (`BSGUI_PID` or `BSGUI_DATADIR`), fails closed (`return None`) when
    the pinned process is absent — NEVER falls back to `NSWorkspace` bundle-path lookup.
    """
    eff_path = _app_path(app_path)
    pinned_pid, datadir = _studio_isolation_pins(eff_path)
    pid = process_pid(app_path=eff_path)
    if pid:
        return pid
    if pinned_pid is not None or datadir is not None:
        return None
    if NSWorkspace is not None:
        for a in NSWorkspace.sharedWorkspace().runningApplications():
            b = a.bundleURL()
            if b is not None and os.path.abspath(b.path()) == eff_path:
                cand = a.processIdentifier()
                if cand is None or cand <= 0:
                    continue
                try:
                    os.kill(cand, 0)
                    return cand
                except OSError:
                    continue
    return None


_CLI_SLICER_FLAGS = (
    "--slice",
    "--info",
    "--arrange",
    "--export-3mf",
    "--export-slicedata",
    "--outputdir",
)


def _extract_datadir_arg(tokens):
    for i, tok in enumerate(tokens):
        if tok == "--datadir" and i + 1 < len(tokens):
            return os.path.abspath(os.path.expanduser(tokens[i + 1]))
        if tok.startswith("--datadir="):
            return os.path.abspath(os.path.expanduser(tok.split("=", 1)[1]))
    return None


def _filter_gui_pids(ps_output, exe_path, datadir=None, pinned_pid=None):
    """Return PIDs from `ps -axo pid=,args=` matching `exe_path` while excluding headless CLI slicer invocations.

    When `datadir` or `pinned_pid` is given, enforces exact match on `--datadir <path>` and/or PID.
    """
    if pinned_pid is not None and pinned_pid <= 0:
        return []
    want_dd = os.path.abspath(os.path.expanduser(datadir)) if datadir else None
    pids = []
    for raw_line in (ps_output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        pid_str, args = parts
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        if not args.startswith(exe_path):
            continue
        rest = args[len(exe_path):]
        if rest and not rest[0].isspace():
            continue
        tokens = rest.split()
        is_cli = any(
            tok in _CLI_SLICER_FLAGS or any(tok.startswith(flag + "=") for flag in _CLI_SLICER_FLAGS)
            for tok in tokens
        )
        if is_cli:
            continue
        if pinned_pid is not None and pid != pinned_pid:
            continue
        if want_dd is not None and _extract_datadir_arg(tokens) != want_dd:
            continue
        pids.append(pid)
    return pids


def _all_bundle_pids(app_path=None):
    """Return all live GUI PIDs for `app_path`'s executable (ignoring BSGUI_PID/BSGUI_DATADIR filters)."""
    eff_path = _app_path(app_path)
    exe = _bundle_executable(eff_path)
    r = subprocess.run(["/bin/ps", "-axo", "pid=,args="], capture_output=True, text=True)
    return _filter_gui_pids(r.stdout, exe)


def process_pid(app_path=None):
    """The app's GUI process from the process table. Excludes headless CLI slicer invocations.
    Honors `BSGUI_PID` and `BSGUI_DATADIR` pins when targeting Bambu Studio."""
    eff_path = _app_path(app_path)
    exe = _bundle_executable(eff_path)
    pinned_pid, datadir = _studio_isolation_pins(eff_path)
    r = subprocess.run(["/bin/ps", "-axo", "pid=,args="], capture_output=True, text=True)
    pids = _filter_gui_pids(r.stdout, exe, datadir=datadir, pinned_pid=pinned_pid)
    return pids[0] if pids else None


def quit_app(timeout=60, app_path=None, pid=None):
    """Quit the app and prove it exited. For Bambu Studio, answers "Bambu Studio - Save" with No (the open
    project is always a scratch copy; see printjob.open_file). Returns the seconds it took; raises if the
    process outlives timeout."""
    eff_path = _app_path(app_path)
    is_studio = _is_studio_app(eff_path)
    bundle_id = _bundle_identifier(eff_path)
    app_name = os.path.splitext(os.path.basename(eff_path))[0]
    t0 = time.time()
    if pid is None:
        pid = process_pid(app_path=eff_path)
    if not pid:
        return 0.0

    def _still_running():
        if process_pid(app_path=eff_path):
            return True
        if not is_studio:
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False
        return False

    if not is_studio:
        a = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid) if NSRunningApplication else None
        if a:
            a.terminate()
        else:
            subprocess.run(["/usr/bin/osascript", "-e", 'tell application "%s" to quit' % app_name.replace('"', '\\"')],
                           check=False, timeout=10)
        while time.time() - t0 < timeout:
            if not _still_running():
                return round(time.time() - t0, 1)
            time.sleep(0.5)
        shot = save_shot(capture_screen(), "quit")
        raise GuiError("%s did not exit within %ds (pid %d still running)" % (app_name, timeout, pid),
                       exit_code=6, shot=shot)

    if __package__:
        from . import screen_status
    else:
        import screen_status
    cat = i18n.studio()
    save_titles = set(cat.dialog_titles("Save", prefix="Bambu Studio - "))
    no_pat = re.compile(cat.exact_re("No"), re.I)
    # Bring it forward BEFORE asking it to quit: once quitting, macOS refuses to activate it (no running-app
    # handle, and AXFrontmost is ignored), so its Save dialog could never be answered (2026-12-17, twice).
    with Foreground(pid):
        time.sleep(0.3)
        a = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if a:
            a.terminate()
        else:
            subprocess.run(["/usr/bin/osascript", "-e", 'tell application id "%s" to quit' % bundle_id.replace('"', '\\"')])
        answered = 0
        while time.time() - t0 < timeout:
            time.sleep(1.0)
            if not _still_running():
                return round(time.time() - t0, 1)
            # Find the dialog through Accessibility: wx hides it from the on-screen list whenever the app isn't
            # frontmost, and a quitting app loses frontmost. AXRaise + AXFrontmost still work on it (13:20).
            dlg = next((w for w in (AXUIElementCopyAttributeValue(AXUIElementCreateApplication(pid), "AXWindows",
                                                                   None)[1] or [])
                        if AXUIElementCopyAttributeValue(w, "AXTitle", None)[1] in save_titles), None)
            if dlg is None:
                continue
            AXUIElementPerformAction(dlg, "AXRaise")
            AXUIElementSetAttributeValue(AXUIElementCreateApplication(pid), "AXFrontmost", True)
            time.sleep(0.6)
            f = _ax_frame(dlg)
            w = next((x for x in windows(pid) if x["name"] in save_titles), None)
            if w is None:
                # It exists but isn't drawn: wx puts this dialog on screen only after the app loses focus and gets
                # it back (13:25 on 2026-12-17: 33 s frontmost, never on screen). Bounce focus via Finder.
                finder = next((a.processIdentifier() for a in NSWorkspace.sharedWorkspace().runningApplications()
                               if a.bundleIdentifier() == "com.apple.finder"), None)
                if finder:
                    AXUIElementSetAttributeValue(AXUIElementCreateApplication(finder), "AXFrontmost", True)
                    time.sleep(0.5)
                AXUIElementSetAttributeValue(AXUIElementCreateApplication(pid), "AXFrontmost", True)
                AXUIElementPerformAction(dlg, "AXRaise")
                time.sleep(0.8)
                f = _ax_frame(dlg)
                w = next((x for x in windows(pid) if x["name"] in save_titles), None)
            if not f or not w:
                continue
            no = [b for t, b in screen_status.ocr(capture(w["id"]), languages=cat.vision_languages)
                  if no_pat.fullmatch(t.strip())]
            if not no:              # still drawing: never click blind
                continue
            x, y = (no[0][0] + no[0][2]) / 2, (no[0][1] + no[0][3]) / 2
            _evidence_step("quit: answering Save with No", attempt=answered + 1, at=(round(f[0] + x), round(f[1] + y)),
                           owner=owner_at(f[0] + x, f[1] + y)[1])
            click(x, y, origin=(f[0], f[1]))
            answered += 1
            time.sleep(1.0)
    shot = save_shot(capture_screen(), "quit")
    raise GuiError("Bambu Studio did not exit within %ds (pid %d still running)" % (timeout, pid), exit_code=6, shot=shot)


def ensure_running(timeout=120, app_path=None):
    eff_path = _app_path(app_path)
    pinned_pid, datadir = _studio_isolation_pins(eff_path)
    pid = app_pid(app_path=eff_path)
    if pid:
        return pid
    if pinned_pid is not None:
        raise GuiError(
            "pinned Bambu Studio process (BSGUI_PID=%s) is not running; refusing to launch or attach to another instance"
            % (pinned_pid,),
            exit_code=3,
        )
    if datadir is not None:
        exe = _bundle_executable(eff_path)
        subprocess.Popen([exe, "--datadir", datadir], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.run(["/usr/bin/open", "-g", "-a", eff_path], check=False)
    end = time.time() + timeout
    while time.time() < end:
        pid = app_pid(app_path=eff_path)
        mw = main_window(pid) if pid else None
        # Wait for the real main window (>=800x500), not the tiny splash screen during cold start
        if mw and mw[1]["Width"] >= 800 and mw[1]["Height"] >= 500:
            time.sleep(3 if not _is_studio_app(eff_path) else 5)
            return pid
        time.sleep(1)
    raise GuiError("%s did not start" % os.path.basename(eff_path))


def open_studio_file(pid, path, app_path=None):
    """Deliver a `.3mf`/`.gcode.3mf` file to Bambu Studio safely (fail-closed under isolation).

    Never uses `open -n`. Under Studio isolation (`BSGUI_PID` or `BSGUI_DATADIR`), verifies that
    exactly one live process runs the clone bundle AND matches `pid` both before and immediately
    after `open`, passing `--args --datadir <BSGUI_DATADIR>` so even a launch race cannot touch
    the user's live Bambu Studio profile.
    """
    eff_path = _app_path(app_path)
    ap = os.path.abspath(path)
    pinned_pid, datadir = _studio_isolation_pins(eff_path)
    isolated = (pinned_pid is not None or datadir is not None)
    expected_pid = pinned_pid if pinned_pid is not None else pid

    if isolated:
        if not expected_pid or expected_pid <= 0:
            raise GuiError("isolated Bambu Studio file delivery requires a valid target PID", exit_code=3)
        if not datadir:
            raise GuiError(
                "isolated Bambu Studio file delivery requires BSGUI_DATADIR alongside BSGUI_PID "
                "(refusing LaunchServices open without --datadir)",
                exit_code=3,
            )
        before_pids = _all_bundle_pids(eff_path)
        if before_pids != [expected_pid]:
            raise GuiError(
                "isolated Bambu Studio pin mismatch before open: expected [%s], found %s"
                % (expected_pid, before_pids),
                exit_code=3,
            )
        cmd = ["/usr/bin/open", "-g", "-a", eff_path, ap, "--args", "--datadir", datadir]
        subprocess.run(cmd, check=True)
        after_pids = _all_bundle_pids(eff_path)
        if after_pids != [expected_pid]:
            for extra in after_pids:
                if extra != expected_pid:
                    try:
                        os.kill(extra, 15)
                    except OSError:
                        pass
            raise GuiError(
                "isolated Bambu Studio pin race detected after open: expected [%s], found %s"
                % (expected_pid, after_pids),
                exit_code=3,
            )
        return cmd

    before_pids = _all_bundle_pids(eff_path)
    cmd = ["/usr/bin/open", "-g", "-a", eff_path, ap]
    subprocess.run(cmd, check=True)
    after_pids = _all_bundle_pids(eff_path)
    if pid and pid in before_pids and len(after_pids) > len(before_pids):
        raise GuiError(
            "opening file spawned a second Bambu Studio process (%s -> %s); "
            "set '\"single_instance\": true' in BambuStudio.conf so files open in the active window"
            % (before_pids, after_pids),
            exit_code=3,
        )
    return cmd


def main_window(pid):
    """The largest on-screen layer-0 window of the app: (window id, bounds dict)."""
    best = None
    for w in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly
                                               | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID):
        if w.get("kCGWindowOwnerPID") != pid or w.get("kCGWindowLayer") != 0:
            continue
        b = w["kCGWindowBounds"]
        area = b["Width"] * b["Height"]
        if best is None or area > best[2]:
            best = (w["kCGWindowNumber"], b, area)
    return (best[0], best[1]) if best else None


def windows(pid):
    """All on-screen layer-0 windows of the app (dialogs included), largest first."""
    out = []
    for w in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly
                                               | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID):
        if w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowLayer") == 0:
            b = w["kCGWindowBounds"]
            out.append({"id": w["kCGWindowNumber"], "name": w.get("kCGWindowName") or "",
                        "x": int(b["X"]), "y": int(b["Y"]), "w": int(b["Width"]), "h": int(b["Height"])})
    return sorted(out, key=lambda d: -d["w"] * d["h"])


def parse_frame_override(raw):
    """Parse a frame override from `(x, y, w, h)`, `[w, h]`, or `'x,y,w,h'` / `'w,h'` string."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        raise GuiError("invalid frame override: %r" % (raw,), exit_code=64)
    try:
        nums = [int(round(float(p))) for p in parts]
    except (TypeError, ValueError):
        raise GuiError("frame override must be numeric: %r" % (raw,), exit_code=64)
    if len(nums) == 2:
        nums = [FRAME[0], FRAME[1], nums[0], nums[1]]
    if len(nums) != 4 or nums[2] < 640 or nums[3] < 480:
        raise GuiError("frame override must be [x, y, w>=640, h>=480] (got %r)" % (nums,), exit_code=64)
    return tuple(nums)


class FrameOverride:
    """Thread-local frame override for live multi-resolution dry-run testing."""

    def __init__(self, frame):
        self.frame = parse_frame_override(frame) if frame is not None else None
        self._prev = None

    def __enter__(self):
        self._prev = getattr(_FRAME_OVERRIDE, "value", None)
        if self.frame is not None:
            _FRAME_OVERRIDE.value = self.frame
        return self

    def __exit__(self, *exc):
        _FRAME_OVERRIDE.value = self._prev
        return False


def _visible_screen_bounds():
    """Return usable main-display bounds (x, y, w, h) in Quartz top-left points, excluding menu bar & Dock."""
    if Quartz is None:
        return None
    try:
        b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        sx, sy = int(b.origin.x), int(b.origin.y)
        sw, sh = int(b.size.width), int(b.size.height)
        if sw < 400 or sh < 400:
            return None
        if NSScreen is not None:
            scr = NSScreen.mainScreen()
            if scr is not None:
                ff = scr.frame()
                vf = scr.visibleFrame()
                if abs(int(ff.size.width) - sw) <= 2 and abs(int(ff.size.height) - sh) <= 2:
                    vx = int(round(vf.origin.x))
                    top_bar = int(round((ff.origin.y + ff.size.height) - (vf.origin.y + vf.size.height)))
                    vy = sy + max(0, top_bar)
                    vw = int(round(vf.size.width))
                    vh = int(round(vf.size.height))
                    if vw >= 640 and vh >= 480:
                        return (vx, vy, vw, vh)
        return (sx, sy + 30, sw, max(480, sh - 100))
    except Exception:
        return None


def display_info():
    """Return main display logical bounds, usable visible bounds, backing scale factor, and lock state."""
    out = {"logical": None, "visible": None, "pixels": None, "scale": None, "locked": screen_locked()}
    if Quartz is None:
        return out
    try:
        did = Quartz.CGMainDisplayID()
        b = Quartz.CGDisplayBounds(did)
        lw, lh = int(b.size.width), int(b.size.height)
        out["logical"] = (int(b.origin.x), int(b.origin.y), lw, lh)
        out["visible"] = _visible_screen_bounds()
        mode = Quartz.CGDisplayCopyDisplayMode(did)
        if mode is not None:
            pw = int(Quartz.CGDisplayModeGetPixelWidth(mode))
            ph = int(Quartz.CGDisplayModeGetPixelHeight(mode))
            out["pixels"] = (pw, ph)
            if lw > 0:
                out["scale"] = round(pw / float(lw), 2)
    except Exception:
        pass
    return out


def target_frame():
    """Return display-clamped target window frame (x, y, w, h) in screen points.

    Honors thread-local `FrameOverride` or `BSGUI_FRAME` env var when set, and clamps strictly
    inside macOS `visibleFrame` (excluding menu bar and Dock on any side) so AX pinning never
    asks for a height or width that macOS silently clamps.
    """
    ov = getattr(_FRAME_OVERRIDE, "value", None)
    if ov is None:
        env_raw = os.environ.get("BSGUI_FRAME")
        if env_raw:
            ov = parse_frame_override(env_raw)
    fx, fy, fw, fh = ov if ov is not None else FRAME
    vb = _visible_screen_bounds()
    if vb is None:
        return (fx, fy, fw, fh)
    vx, vy, vw, vh = vb
    x = max(vx, fx)
    y = max(vy, fy)
    max_w = max(640, (vx + vw) - x)
    max_h = max(480, (vy + vh) - y)
    w = min(fw, max_w)
    h = min(fh, max_h)
    return (x, y, w, h)


def screen_locked():
    """True when the macOS GUI session screen is locked (CGSSessionScreenIsLocked)."""
    if Quartz is None:
        return False
    try:
        info = Quartz.CGSessionCopyCurrentDictionary()
        return bool(info and info.get("CGSSessionScreenIsLocked"))
    except Exception:
        return False


def pin_frame(pid):
    """Move/resize the main window to target_frame() through Accessibility (window chrome is AX-visible)."""
    app = AXUIElementCreateApplication(pid)
    err, wins = AXUIElementCopyAttributeValue(app, "AXWindows", None)
    if err or not wins:
        raise GuiError("no Accessibility window for the app")
    best_std = None
    best_large = None
    for w in wins:
        f = _ax_frame(w)
        area = (f[2] * f[3]) if f else 0
        is_large = bool(f and f[2] >= 800 and f[3] >= 500)
        _, sub = AXUIElementCopyAttributeValue(w, "AXSubrole", None)
        if sub == "AXStandardWindow" and (best_std is None or area > best_std[0]):
            best_std = (area, w)
        if is_large and (best_large is None or area > best_large[0]):
            best_large = (area, w)
    # Prefer the largest >=800x500 window (wx main windows have subrole AXDialog; never resize a small modal wins[0]).
    if best_std is not None and (best_large is None or best_std[0] >= 800 * 500):
        target = best_std[1]
    elif best_large is not None:
        target = best_large[1]
    else:
        target = wins[0]
    x, y, w, h = target_frame()
    AXUIElementSetAttributeValue(target, "AXPosition", AXValueCreate(kAXValueCGPointType, Quartz.CGPoint(x, y)))
    AXUIElementSetAttributeValue(target, "AXSize", AXValueCreate(kAXValueCGSizeType, Quartz.CGSize(w, h)))


def _frame_ok(b, tol=3):
    return all(abs(a - f) <= tol for a, f in zip((b["X"], b["Y"], b["Width"], b["Height"]), target_frame()))


def restore_window(pid, app_path=None):
    """Un-hide the app and un-minimise its windows; return how, or None.

    Learned 2026-12-17: a hidden app refuses AX and NSRunningApplication.unhide from a background process
    (-25204 / False), and wx can keep drawing its window while hidden (AX then lists no windows, so pinning,
    stray-dialog closing and the Colors panel all fail). AX un-minimise works when only minimised (the wx main
    window's subrole is AXDialog, so no subrole filter). `open -g -a` unhides sometimes; only a plain
    `open -a` (what a Dock click sends) always does — it takes focus, so it waits for the user to pause and
    hands focus back, like a click."""
    eff_path = _app_path(app_path)
    pinned_pid, datadir = _studio_isolation_pins(eff_path)
    app = AXUIElementCreateApplication(pid)

    def unminimise():
        try:
            AXUIElementSetAttributeValue(app, "AXHidden", False)
        except Exception:
            pass
        ra = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid) if NSRunningApplication is not None else None
        if ra is not None:
            try:
                ra.unhide()
                ra.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
            except Exception:
                pass
        err, wins = AXUIElementCopyAttributeValue(app, "AXWindows", None)
        for w in wins or []:
            e, mini = AXUIElementCopyAttributeValue(w, "AXMinimized", None)
            if mini:
                AXUIElementSetAttributeValue(w, "AXMinimized", False)
            try:
                AXUIElementPerformAction(w, "AXRaise")
            except Exception:
                pass

    def ok():
        return main_window(pid) is not None and not _ax_hidden(app)

    def wait_ok(s):
        end = time.time() + s
        while time.time() < end:
            if ok():
                return True
            time.sleep(0.3)
        return False

    if ok():
        return "none needed"
    unminimise()
    if wait_ok(2):
        return "ax"
    # Under Studio isolation, NEVER invoke LaunchServices `open -a` (which could touch stock Studio or launch without --datadir).
    if pinned_pid is not None or datadir is not None:
        return None
    subprocess.run(["open", "-g", "-a", eff_path], timeout=10)
    time.sleep(1.0)
    unminimise()
    if wait_ok(3):
        return "open -g -a"
    wait_for_pause()
    prev = _front_app()
    subprocess.run(["open", "-a", eff_path], timeout=10)
    time.sleep(1.0)
    unminimise()
    good = wait_ok(4)
    if prev is not None and prev.processIdentifier() != pid:
        prev.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
    return "open -a" if good else None


def display_asleep():
    """True when the main display is asleep (screen off, not necessarily locked)."""
    if Quartz is None:
        return False
    try:
        return bool(Quartz.CGDisplayIsAsleep(Quartz.CGMainDisplayID()))
    except Exception:
        return False


def ensure_unlocked(wake_settle_s=2.0):
    """Wake an asleep display before judging lock state, then fail closed if still locked.

    macOS reports `CGSSessionScreenIsLocked=True` whenever the display is asleep even when
    Lock Screen / askForPassword is OFF. Waking an asleep display via `caffeinate -u` clears
    the flag immediately on unlocked Macs, while truly password-locked Macs stay locked.
    """
    if not screen_locked():
        return True
    if display_asleep():
        wake_display()
        end = time.time() + wake_settle_s
        while time.time() < end and screen_locked():
            time.sleep(0.2)
    if screen_locked():
        raise GuiError("Mac screen is locked; cannot drive GUI", exit_code=8)
    return True


def wake_display(hold_s=15, timeout=5.0):
    """Wake an asleep display using Apple's built-in `caffeinate -u` assertion (no-op when already awake).
    Call *after* wait_for_pause(), since user-activity wake resets HID idle time."""
    if not display_asleep():
        return False
    try:
        subprocess.Popen(["/usr/bin/caffeinate", "-u", "-t", str(int(hold_s))],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    end = time.time() + timeout
    while time.time() < end:
        if not display_asleep():
            time.sleep(0.3)
            return True
        time.sleep(0.2)
    return not display_asleep()


def check_frame(pid, app_path=None):
    eff_path = _app_path(app_path)
    wake_display()
    mw = main_window(pid)
    if not mw or _ax_hidden(AXUIElementCreateApplication(pid)):
        restore_window(pid, app_path=eff_path)
        mw = main_window(pid)
    if not mw:
        raise GuiError("%s has no visible window (minimised or hidden?)" % os.path.basename(eff_path))
    b = mw[1]
    if not _frame_ok(b):
        for wait_s in (0.5, 1.0):
            pin_frame(pid)
            time.sleep(wait_s)
            mw = main_window(pid)
            if not mw:
                break
            b = mw[1]
            if _frame_ok(b):
                break
        if not mw or not _frame_ok(b):
            raise GuiError("could not pin the window frame (got %s)" % dict(b))
    return mw[0]


# ------------------------------------------------------------------ capture and landmarks
def capture(wid, path=None):
    if display_asleep():
        wake_display()
    img = Quartz.CGWindowListCreateImage(Quartz.CGRectNull, Quartz.kCGWindowListOptionIncludingWindow, wid,
                                         Quartz.kCGWindowImageBoundsIgnoreFraming)
    if img is None:
        raise GuiError("window capture returned nothing (Screen Recording permission?)")
    w, h = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    if w <= 0 or h <= 0:
        raise GuiError("window capture returned empty image (%dx%d)" % (w, h))
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(img))
    bpr = Quartz.CGImageGetBytesPerRow(img)
    native_im = Image.frombuffer("RGBA", (w, h), bytes(data), "raw", "BGRA", bpr, 1).convert("RGB")
    bounds = None
    for d in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, wid) or ():
        bounds = d.get("kCGWindowBounds")
    pw = int(bounds["Width"]) if bounds and bounds.get("Width", 0) > 0 else max(1, w // 2)
    ph = max(1, int(round(h * pw / float(w))))
    if pw != w or ph != h:
        im = native_im.resize((pw, ph), Image.Resampling.LANCZOS)
        # Preserve sharp native Retina pixels for Vision OCR while keeping point-space API for getpixel/crop callers.
        im.info["native_im"] = native_im
        im.info["retina_scale"] = w / float(pw)
    else:
        im = native_im
    if path:
        im.save(path)
    return im


def capture_screen():
    """The whole main display at nominal (point) resolution — for things that aren't ours (covers, popups)."""
    img = Quartz.CGWindowListCreateImage(Quartz.CGRectInfinite, Quartz.kCGWindowListOptionOnScreenOnly,
                                         Quartz.kCGNullWindowID, Quartz.kCGWindowImageNominalResolution)
    if img is None:
        raise GuiError("screen capture returned nothing (Screen Recording permission?)")
    w, h = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(img))
    return Image.frombuffer("RGBA", (w, h), bytes(data), "raw", "BGRA", Quartz.CGImageGetBytesPerRow(img), 1).convert("RGB")


def save_shot(im, tag):
    os.makedirs(STATE_DIR, exist_ok=True)
    p = os.path.join(STATE_DIR, "%s-%s.png" % (time.strftime("%Y%m%d-%H%M%S"), tag))
    im.save(p)
    keep = sorted(f for f in os.listdir(STATE_DIR) if f.endswith(".png"))
    for f in keep[:-60]:
        os.remove(os.path.join(STATE_DIR, f))
    return p


# ------------------------------------------------------------------ input
def idle_seconds():
    return Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState,
                                                         Quartz.kCGAnyInputEventType)


def wait_for_pause(pause=None, max_wait=600):
    """Wait until nobody has touched keyboard/mouse for `pause` seconds (default $BSAPP_IDLE_PAUSE or 5)."""
    pause = float(os.environ.get("BSAPP_IDLE_PAUSE", "5")) if pause is None else pause
    end = time.time() + max_wait
    while time.time() < end:
        if idle_seconds() >= pause:
            return True
        time.sleep(0.25)
    raise GuiError("the Mac was in continuous use for %d s; did not take focus" % max_wait, exit_code=8)


def _top_window_pid():
    """Owner PID of the topmost on-screen layer-0 app window (live WindowServer Z-order, never stale)."""
    if Quartz is None:
        return None
    try:
        for w in Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        ):
            if w.get("kCGWindowLayer") != 0:
                continue
            b = w.get("kCGWindowBounds") or {}
            if b.get("Width", 0) >= 100 and b.get("Height", 0) >= 100:
                return w.get("kCGWindowOwnerPID")
    except Exception:
        pass
    return None


def front_pid():
    """PID of the focused app, from Accessibility -> live WindowServer Z-order (never stale NSWorkspace)."""
    from ApplicationServices import AXUIElementCreateSystemWide, AXUIElementGetPid
    err, app = AXUIElementCopyAttributeValue(AXUIElementCreateSystemWide(), "AXFocusedApplication", None)
    if err == 0 and app is not None:
        err, p = AXUIElementGetPid(app, None)
        if err == 0 and p:
            return p
    top = _top_window_pid()
    if top:
        return top
    fa = NSWorkspace.sharedWorkspace().frontmostApplication()
    return fa.processIdentifier() if fa is not None else None


def is_front(pid):
    return front_pid() == pid


def _bundle_path_for_pid(pid):
    """Resolve `.app` bundle path for `pid` from `ps` (never goes stale without an NSRunLoop)."""
    try:
        comm = subprocess.run(["/bin/ps", "-p", str(int(pid)), "-o", "comm="],
                              capture_output=True, text=True, timeout=2).stdout.strip()
        m = re.match(r"^(.+?\.app)/Contents/", comm)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


def activate(pid, timeout=4.0):
    """Bring the app forward. NSRunningApplication.activate is refused unless the caller is frontmost
    (cooperative activation, macOS 14+), so fall back to Accessibility: AXFrontmost + AXRaise, and finally
    LaunchServices `open -a <bundle>` (needed for cold-started Electron apps in no-runloop daemons).
    Under Bambu Studio isolation (`BSGUI_PID` / `BSGUI_DATADIR`), never falls back to `/usr/bin/open -a`."""
    ra = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid) if NSRunningApplication is not None else None
    if ra is not None:       # None while the app is quitting or when NSRunLoop hasn't refreshed
        ra.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
    end = time.time() + (timeout / 2 if ra is not None else 0)
    while time.time() < end:
        if is_front(pid):
            return True
        time.sleep(0.025)
    if AXUIElementCreateApplication is not None:
        app = AXUIElementCreateApplication(pid)
        AXUIElementSetAttributeValue(app, "AXFrontmost", True)
        err, wins = AXUIElementCopyAttributeValue(app, "AXWindows", None)
        for w in wins or []:
            AXUIElementPerformAction(w, "AXRaise")
        end = time.time() + timeout / 2
        while time.time() < end:
            if is_front(pid):
                return True
            time.sleep(0.025)
    bundle_path = _bundle_path_for_pid(pid)
    if not bundle_path and ra is not None and ra.bundleURL() is not None:
        bundle_path = str(ra.bundleURL().path() or "")
    pinned_pid, datadir = _studio_isolation_pins(bundle_path)
    if bundle_path and pinned_pid is None and datadir is None:
        try:
            subprocess.run(["/usr/bin/open", "-a", bundle_path], check=False, timeout=5)
            end2 = time.time() + 2.0
            while time.time() < end2:
                if is_front(pid) or _top_window_pid() == pid:
                    return True
                time.sleep(0.05)
        except Exception:
            pass
    return False


class Foreground:
    """Context manager: bring the app forward (after a typing pause), restore focus + pointer afterwards."""
    def __init__(self, pid):
        self.pid = pid

    def __enter__(self):
        if screen_locked() and not display_asleep():
            raise GuiError("Mac screen is locked; cannot bring GUI forward", exit_code=8)
        if not display_asleep():
            wait_for_pause()
        ensure_unlocked()
        wake_display()
        self.prev = _front_app()
        self.cursor = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        if not activate(self.pid):
            if screen_locked() or display_asleep():
                raise GuiError("could not wake display to bring app forward (Mac screen locked?)", exit_code=8)
            raise GuiError("could not bring app forward")
        time.sleep(0.1)
        return self

    def __exit__(self, *exc):
        _mouse(Quartz.kCGEventMouseMoved, self.cursor.x, self.cursor.y)
        if self.prev is not None and self.prev.processIdentifier() != self.pid:
            self.prev.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
        return False


def _mouse(kind, sx, sy, click_state=1):
    ev = Quartz.CGEventCreateMouseEvent(None, kind, (sx, sy), Quartz.kCGMouseButtonLeft)
    if kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, click_state)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)


def owner_at(sx, sy):
    """(pid, app name) of whatever a click at screen point (sx, sy) would actually hit (Accessibility hit-test).
    Window lists can't answer this: Notification Center and the Dock keep transparent full-screen windows."""
    import ApplicationServices as AS
    err, el = AS.AXUIElementCopyElementAtPosition(AS.AXUIElementCreateSystemWide(), sx, sy, None)
    if err or el is None:
        return None, None
    pid = AS.AXUIElementGetPid(el, None)[1]
    a = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return pid, (a.localizedName() if a else str(pid))


COVER_WAIT_S = 3      # a passing banner gets this long to leave; after that the window is slid out from under it
_last_cover = {}      # owner name -> when a cover by it outlasted COVER_WAIT_S (persistent: don't wait again)


def _screen():
    b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
    return (int(b.origin.x), int(b.origin.y), int(b.size.width), int(b.size.height))


def _ax_frame(w):
    e1, pos = AXUIElementCopyAttributeValue(w, "AXPosition", None)
    e2, size = AXUIElementCopyAttributeValue(w, "AXSize", None)
    if e1 or e2:
        return None
    import ApplicationServices as AS
    _, p = AS.AXValueGetValue(pos, kAXValueCGPointType, None)
    _, z = AS.AXValueGetValue(size, kAXValueCGSizeType, None)
    return (p.x, p.y, z.width, z.height)


def _ax_window_at(pid, sx, sy):
    """The app's own window under (sx, sy): the smallest one containing it (a dialog beats the main window)."""
    err, wins = AXUIElementCopyAttributeValue(AXUIElementCreateApplication(pid), "AXWindows", None)
    best = None
    for w in (wins or []) if not err else []:
        f = _ax_frame(w)
        if f and f[0] <= sx < f[0] + f[2] and f[1] <= sy < f[1] + f[3]:
            if best is None or f[2] * f[3] < best[1][2] * best[1][3]:
                best = (w, f)
    return best


def _ax_move(w, x, y):
    AXUIElementSetAttributeValue(w, "AXPosition", AXValueCreate(kAXValueCGPointType, Quartz.CGPoint(x, y)))


def _cover_left_edge(cover_pid, sx, sy, step=20):
    """Scan left along the click's row to where the cover ends (first point another app owns). Notifications
    stack down the right edge, sometimes the whole height, so 'left of the cover' clears them at any length."""
    X = _screen()[0]
    x = sx
    while x - step > X + 10:
        x -= step
        opid, _ = owner_at(x, sy)
        if opid != cover_pid:
            return x
    return None


def _offsets(sx, sy, cover_pid=None):
    """Window shifts that keep the click point on screen. First: just far enough left to clear the cover
    (owner's request 2026-12-17: moving down fails when notifications fill the right side). Then sideways moves,
    and vertical ones last."""
    X, Y, W, H = _screen()
    first = []
    if cover_pid:
        edge = _cover_left_edge(cover_pid, sx, sy)
        if edge is not None:
            dx = edge - 40 - sx
            if X + 10 <= sx + dx:
                first.append((int(dx), 0))
    out = []
    for dx in range(-1600, 1601, 200):
        for dy in range(-800, 801, 200):
            nx, ny = sx + dx, sy + dy
            if (dx or dy) and X + 10 <= nx < X + W - 10 and Y + 40 <= ny < Y + H - 90:   # clear of menu bar and Dock
                out.append((dy != 0, dx > 0, abs(dx) + abs(dy), dx, dy))   # horizontal before vertical, left first
    return first + [(dx, dy) for *_, dx, dy in sorted(out)]


def _covered_by(pid, sx, sy):
    opid, name = owner_at(sx, sy)
    return None if opid is None or opid == pid else (opid, name)


def _click_at(sx, sy, settle):
    _mouse(Quartz.kCGEventLeftMouseDown, sx, sy)
    time.sleep(0.08)
    _mouse(Quartz.kCGEventLeftMouseUp, sx, sy)
    time.sleep(settle)


def _double_click_at(sx, sy, settle):
    for click_state in (1, 2):
        _mouse(Quartz.kCGEventLeftMouseDown, sx, sy, click_state=click_state)
        time.sleep(0.05)
        _mouse(Quartz.kCGEventLeftMouseUp, sx, sy, click_state=click_state)
        time.sleep(0.05)
    time.sleep(settle)


def _hover(sx, sy):
    _mouse(Quartz.kCGEventMouseMoved, sx - 2, sy - 2)   # hover first: wx custom buttons track mouse-enter
    time.sleep(0.12)
    _mouse(Quartz.kCGEventMouseMoved, sx, sy)
    time.sleep(0.12)


_SYSTEM_OVERLAY_OWNERS = frozenset({
    "Notification Center", "Control Center", "ControlCenter", "Window Server", "WindowServer", "Dock",
})


def _perform_click(x, y, click_fn, origin=None, settle=0.15, pid=None):
    ox, oy = origin or target_frame()[:2]
    sx, sy = ox + x, oy + y
    pid = pid or app_pid()
    _hover(sx, sy)
    cov = _covered_by(pid, sx, sy)
    if cov and pid and cov[1] not in _SYSTEM_OVERLAY_OWNERS:
        activate(pid, timeout=1.5)
        time.sleep(0.15)
        _hover(sx, sy)
        cov = _covered_by(pid, sx, sy)
    persistent = cov and time.time() - _last_cover.get(cov[1], 0) < 120
    end = time.time() + (0 if persistent else COVER_WAIT_S)
    while cov and time.time() < end:
        time.sleep(0.5)
        cov = _covered_by(pid, sx, sy)
    if not cov:
        click_fn(sx, sy, settle)
        return
    _last_cover[cov[1]] = time.time()
    hit = _ax_window_at(pid, sx, sy)
    if not hit:
        raise GuiError("click target (%d, %d) is covered by %s and no window of ours is under it" % (sx, sy, cov[1]),
                       exit_code=3, shot=save_shot(capture_screen(), "covered-screen"))
    win, (wx, wy, _, _) = hit
    tried = []
    reactivated_during_slide = False
    try:
        for dx, dy in _offsets(sx, sy, cov[0]):
            _ax_move(win, wx + dx, wy + dy)
            time.sleep(0.35)
            f = _ax_frame(win)
            if not f or abs(f[0] - (wx + dx)) > 3 or abs(f[1] - (wy + dy)) > 3:
                tried.append((dx, dy, "window did not move there"))
                continue
            nx, ny = sx + dx, sy + dy
            c2 = _covered_by(pid, nx, ny)
            if c2 and pid and c2[1] not in _SYSTEM_OVERLAY_OWNERS and not reactivated_during_slide:
                reactivated_during_slide = True
                activate(pid, timeout=1.5)
                time.sleep(0.15)
                c2 = _covered_by(pid, nx, ny)
            if c2:
                tried.append((dx, dy, c2[1]))
                continue
            _evidence_step("click target covered; window slid aside", by=cov[1], shift=(dx, dy),
                           point=(round(sx), round(sy)), tries=len(tried) + 1)
            _hover(nx, ny)
            click_fn(nx, ny, settle)
            return
        im = capture_screen()
        _evidence_shot("screen: click target covered by %s" % cov[1], im, points=[(sx, sy)])
        raise GuiError("click target (%d, %d) is covered by %s and no window position cleared it (%d tried)"
                       % (sx, sy, cov[1], len(tried)), exit_code=3, shot=save_shot(im, "covered-screen"))
    finally:
        _ax_move(win, wx, wy)
        time.sleep(0.2)


def click(x, y, origin=None, settle=0.15, pid=None):
    """Click at window point (x, y). origin = (screen x, screen y) of the window (default FRAME).

    Never clicks through another app. If something else owns that spot (a notification — most are persistent
    here — another app's dialog, a macOS alert), it waits COVER_WAIT_S for it to leave, then slides the app's
    window under the click point out from under it (positions are window-relative, so moving keeps them valid;
    resizing would reflow the layout), clicks there, and puts the window back. Learned 2026-12-17: persistent
    notifications sat over Print plate and took the selftest's clicks."""
    _perform_click(x, y, _click_at, origin=origin, settle=settle, pid=pid)


def double_click(x, y, origin=None, settle=0.15, pid=None):
    """Double-click at window point (x, y) with the same `_covered_by()` occlusion check as `click()`."""
    _perform_click(x, y, _double_click_at, origin=origin, settle=settle, pid=pid)


def key(name_or_code, cmd=False):
    code = KEYS[name_or_code] if isinstance(name_or_code, str) else name_or_code
    for down in (True, False):
        ev = Quartz.CGEventCreateKeyboardEvent(None, code, down)
        Quartz.CGEventSetFlags(ev, Quartz.kCGEventFlagMaskCommand if cmd else 0)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.03)


def type_text(text):
    """Type any printable ASCII through Unicode keyboard events (layout independent)."""
    for ch in text:
        for down in (True, False):
            ev = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(ev, 1, ch)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.02)


def replace_field(x, y, text, origin=None):
    click(x, y, origin)
    key("a", cmd=True)
    key("delete")
    type_text(text)
    key("return")
    time.sleep(0.15)


def _ax_hidden(app):
    err, v = AXUIElementCopyAttributeValue(app, "AXHidden", None)
    return bool(v) if err == 0 else True


def _front_app():
    """The frontmost app as an NSRunningApplication, via AX (NSWorkspace.frontmostApplication goes stale in a
    process without a run loop and then names the wrong app to hand focus back to)."""
    p = front_pid()
    return NSRunningApplication.runningApplicationWithProcessIdentifier_(p) if p else None
