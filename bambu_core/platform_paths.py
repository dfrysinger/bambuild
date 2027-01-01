"""Cross-platform OS path, slicer default, ffmpeg discovery, and desktop settings SSOT.

Zero-dependency leaf module shared across `bambu_core/`, `cloud/`, `gui/slicer.py`,
and `workspace/`. Preserves exact legacy macOS (`darwin`) paths while supporting
Windows (`win32`) and Linux (`linux`) cleanly.
"""
import glob
import json
import os
import shutil
import sys
import tempfile

DEFAULT_WORKSPACE_PORT = 8012
_LOOPBACK_BIND = "127.0.0.1"
_LAN_BIND = "0.0.0.0"

_BREW_FFMPEG_ARGV = ("brew", "install", "ffmpeg")
_WINGET_FFMPEG_ARGV = (
    "winget",
    "install",
    "--id",
    "Gyan.FFmpeg",
    "-e",
    "--accept-package-agreements",
    "--accept-source-agreements",
)


def _norm_platform(platform=None):
    return str(platform or sys.platform).strip().lower()


def is_unc_or_device_path(raw_path):
    """Return True if raw_path is None, contains NUL bytes, or begins with a UNC / Win32 device prefix.

    Call BEFORE os.path.expanduser / os.path.abspath / os.path.realpath so Windows
    never triggers outbound SMB authentication or opens Win32 device namespaces.
    """
    if raw_path is None:
        return True
    try:
        s = os.fspath(raw_path)
    except TypeError:
        s = str(raw_path)
    if isinstance(s, bytes):
        if b"\x00" in s:
            return True
        try:
            s = s.decode("utf-8", errors="surrogateescape")
        except Exception:
            return True
    if "\x00" in s:
        return True
    stripped = s.strip()
    if len(stripped) >= 2 and stripped[0] in ("\\", "/") and stripped[1] in ("\\", "/"):
        return True
    if len(stripped) >= 4 and stripped[0] in ("\\", "/") and stripped[1:3] == "??" and stripped[3] in ("\\", "/"):
        return True
    return False


def _expand(path):
    return os.path.abspath(os.path.expanduser(str(path)))


def bambuild_state_dir():
    """Return BamBuild's primary user state directory (`~/.bambuild` or `$BAM_STATE_DIR`)."""
    env = str(os.environ.get("BAM_STATE_DIR") or "").strip()
    if env:
        return _expand(env)
    return _expand(os.path.join("~", ".bambuild"))


def bambuild_handoff_dir():
    """Return durable directory for Phase 1 cloud `.gcode.3mf` handoff files."""
    return os.path.join(bambuild_state_dir(), "handoff")


def gateway_data_dir(platform=None):
    """Return data/log directory for gateway/cloud status & camera caches.

    Preserves `~/Library/Application Support/printer-gateway` on macOS (`darwin`).
    """
    env = str(os.environ.get("PRINTER_GATEWAY_DATA_DIR") or "").strip()
    if env:
        return _expand(env)
    plat = _norm_platform(platform)
    if plat == "darwin":
        return _expand(os.path.join("~", "Library", "Application Support", "printer-gateway"))
    if plat.startswith("win"):
        local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app:
            return os.path.abspath(os.path.join(local_app, "BamBuild", "gateway"))
    return os.path.join(bambuild_state_dir(), "gateway")


def default_cloud_status_file(platform=None):
    """Return default `cloud-status.json` path for the target OS."""
    return os.path.join(gateway_data_dir(platform), "cloud-status.json")


def default_camera_dir(platform=None):
    """Return default camera snapshot/watch cache directory."""
    env = str(os.environ.get("PRINTER_GATEWAY_CAMERA_DIR") or "").strip()
    if env:
        return _expand(env)
    return os.path.join(gateway_data_dir(platform), "camera")


def linux_flatpak_slicer_config_dirs(family=None):
    """Return Linux Flatpak config directories for Bambu Studio and/or OrcaSlicer."""
    fam = str(family or "").strip().lower()
    bambu = _expand(os.path.join("~", ".var", "app", "com.bambulab.BambuStudio", "config", "BambuStudio"))
    orca = _expand(os.path.join("~", ".var", "app", "io.github.softfever.OrcaSlicer", "config", "OrcaSlicer"))
    if fam == "bambu":
        return [bambu]
    if fam == "orca":
        return [orca]
    return [bambu, orca]


def bambu_studio_user_data_dir(platform=None):
    """Return Bambu Studio's user data directory on macOS, Windows, or Linux."""
    env = str(os.environ.get("BAMBU_STUDIO_DATA_DIR") or "").strip()
    if env:
        return _expand(env)
    plat = _norm_platform(platform)
    if plat == "darwin":
        return _expand(os.path.join("~", "Library", "Application Support", "BambuStudio"))
    if plat.startswith("win"):
        appdata = str(os.environ.get("APPDATA") or "").strip()
        if appdata:
            return os.path.abspath(os.path.join(appdata, "BambuStudio"))
        return _expand(os.path.join("~", "AppData", "Roaming", "BambuStudio"))
    xdg = str(os.environ.get("XDG_CONFIG_HOME") or "").strip()
    base = _expand(xdg) if xdg else _expand(os.path.join("~", ".config"))
    native = os.path.join(base, "BambuStudio")
    if os.path.isdir(native):
        return native
    flatpak = linux_flatpak_slicer_config_dirs("bambu")[0]
    if os.path.isdir(flatpak):
        return flatpak
    return native


def default_slicer_app_path(family="bambu", platform=None):
    """Return default slicer app/executable path for `bambu` or `orca` on the target OS."""
    fam = str(family or "bambu").strip().lower()
    plat = _norm_platform(platform)
    if plat == "darwin":
        if fam == "orca":
            return "/Applications/OrcaSlicer.app"
        return "/Applications/BambuStudio.app"
    if plat.startswith("win"):
        prog = str(os.environ.get("ProgramFiles") or r"C:\Program Files").strip()
        if fam == "orca":
            return os.path.join(prog, "OrcaSlicer", "orca-slicer.exe")
        return os.path.join(prog, "Bambu Studio", "bambu-studio.exe")
    # Linux: prefer binary on PATH, then Flatpak exports, then ~/Applications AppImages, then /usr/bin
    names = ("orca-slicer", "OrcaSlicer") if fam == "orca" else ("bambu-studio", "BambuStudio")
    for nm in names:
        hit = shutil.which(nm)
        if hit:
            return hit
    flatpak_ids = (
        ("io.github.softfever.OrcaSlicer",)
        if fam == "orca"
        else ("com.bambulab.BambuStudio",)
    )
    for fp_id in flatpak_ids:
        for base in ("/var/lib/flatpak/exports/bin", _expand(os.path.join("~", ".local", "share", "flatpak", "exports", "bin"))):
            cand = os.path.join(base, fp_id)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    apps_dir = _expand(os.path.join("~", "Applications"))
    if os.path.isdir(apps_dir):
        needle = "orca" if fam == "orca" else "bambu"
        try:
            for fn in sorted(os.listdir(apps_dir)):
                low = fn.lower()
                if low.endswith(".appimage") and needle in low:
                    cand = os.path.join(apps_dir, fn)
                    if os.path.isfile(cand) and os.access(cand, os.X_OK):
                        return cand
        except OSError:
            pass
    return "/usr/bin/orca-slicer" if fam == "orca" else "/usr/bin/bambu-studio"


def find_bambu_connect_binary(platform=None):
    """Locate Bambu Connect app bundle or executable if installed on the target OS."""
    plat = _norm_platform(platform)
    if plat == "darwin":
        for cand in (
            os.path.join("/Applications", "Bambu Connect.app"),
            _expand(os.path.join("~", "Applications", "Bambu Connect.app")),
        ):
            if os.path.isdir(cand):
                return cand
        return None
    if plat.startswith("win"):
        local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
        prog = str(os.environ.get("ProgramFiles") or r"C:\Program Files").strip()
        for cand in (
            os.path.join(local_app, "Programs", "Bambu Connect", "Bambu Connect.exe") if local_app else "",
            os.path.join(prog, "Bambu Connect", "Bambu Connect.exe"),
        ):
            if cand and os.path.isfile(cand):
                return cand
        return shutil.which("bambu-connect.exe") or shutil.which("bambu-connect")
    return shutil.which("bambu-connect") or shutil.which("BambuConnect")


def bambu_studio_system_filament_dir(platform=None):
    """Return Bambu Studio's bundled system BBL filament profiles directory if present."""
    plat = _norm_platform(platform)
    if plat == "darwin":
        return "/Applications/BambuStudio.app/Contents/Resources/profiles/BBL/filament"
    if plat.startswith("win"):
        prog = str(os.environ.get("ProgramFiles") or r"C:\Program Files").strip()
        return os.path.join(prog, "Bambu Studio", "resources", "profiles", "BBL", "filament")
    for cand in (
        "/usr/share/bambu-studio/resources/profiles/BBL/filament",
        "/opt/bambu-studio/resources/profiles/BBL/filament",
        "/var/lib/flatpak/app/com.bambulab.BambuStudio/current/active/files/share/bambu-studio/resources/profiles/BBL/filament",
        _expand(os.path.join("~", ".local", "share", "flatpak", "app", "com.bambulab.BambuStudio", "current", "active", "files", "share", "bambu-studio", "resources", "profiles", "BBL", "filament")),
        os.path.join(linux_flatpak_slicer_config_dirs("bambu")[0], "system", "BBL", "filament"),
    ):
        if os.path.isdir(cand):
            return cand
    return "/usr/share/bambu-studio/resources/profiles/BBL/filament"


def find_ffmpeg(platform=None):
    """Locate an executable `ffmpeg` binary across macOS, Windows, and Linux.

    Honors local-owner `BAMBUILD_FFMPEG` env var (never HTTP-writable), then
    `~/.bambuild/bin/ffmpeg(.exe)`, `PATH`, and common OS install locations.
    """
    plat = _norm_platform(platform)
    exe_name = "ffmpeg.exe" if plat.startswith("win") else "ffmpeg"
    cands = []
    env_ff = str(os.environ.get("BAMBUILD_FFMPEG") or "").strip()
    if env_ff:
        cands.append(_expand(env_ff))
    cands.append(os.path.join(bambuild_state_dir(), "bin", exe_name))
    path_hit = shutil.which(exe_name) or shutil.which("ffmpeg")
    if path_hit:
        cands.append(path_hit)
    if plat == "darwin":
        cands.extend(("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"))
    elif plat.startswith("win"):
        local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app:
            cands.append(os.path.join(local_app, "Microsoft", "WinGet", "Links", "ffmpeg.exe"))
            winget_pkg_glob = os.path.join(
                local_app, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "**", "bin", "ffmpeg.exe"
            )
            cands.extend(sorted(glob.glob(winget_pkg_glob, recursive=True)))
        cands.extend((
            r"C:\ffmpeg\bin\ffmpeg.exe",
            os.path.join(str(os.environ.get("ProgramFiles") or r"C:\Program Files"), "ffmpeg", "bin", "ffmpeg.exe"),
            r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
        ))
    else:
        cands.extend(("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"))

    seen = set()
    for c in cands:
        if not c or c in seen:
            continue
        seen.add(c)
        if os.path.isfile(c) and (plat.startswith("win") or os.access(c, os.X_OK)):
            return c
    return None


def detect_ffmpeg_install_method(platform=None):
    """Return `(method, argv_tuple_or_None)` for non-root ffmpeg installation.

    - macOS with `brew`: `("brew", ("brew", "install", "ffmpeg"))`
    - Windows with `winget`: `("winget", ("winget", "install", "--id", "Gyan.FFmpeg", ...))`
    - Linux (where `apt` requires root) or missing package manager: `("manual", None)`
    """
    plat = _norm_platform(platform)
    if plat == "darwin":
        brew = shutil.which("brew")
        if not brew:
            for cand in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    brew = cand
                    break
        if brew:
            return "brew", (brew,) + _BREW_FFMPEG_ARGV[1:]
        return "manual", None
    if plat.startswith("win"):
        winget = shutil.which("winget") or shutil.which("winget.exe")
        if winget:
            return "winget", (winget,) + _WINGET_FFMPEG_ARGV[1:]
        return "manual", None
    return "manual", None


def ffmpeg_manual_install_hint(platform=None):
    """Return plain-language manual ffmpeg install command for the target OS."""
    plat = _norm_platform(platform)
    if plat == "darwin":
        has_brew = bool(
            shutil.which("brew")
            or (os.path.isfile("/opt/homebrew/bin/brew") and os.access("/opt/homebrew/bin/brew", os.X_OK))
            or (os.path.isfile("/usr/local/bin/brew") and os.access("/usr/local/bin/brew", os.X_OK))
        )
        if has_brew:
            return "brew install ffmpeg"
        return (
            "brew install ffmpeg  # requires Homebrew (https://brew.sh), "
            "or place a standalone macOS ffmpeg binary in ~/.bambuild/bin/ffmpeg"
        )
    if plat.startswith("win"):
        return "winget install --id Gyan.FFmpeg -e"
    return "sudo apt install ffmpeg  # or: sudo dnf install ffmpeg / sudo pacman -S ffmpeg"


def desktop_settings_path():
    """Return `~/.bambuild/desktop_settings.json` (override with `$BAM_DESKTOP_SETTINGS`)."""
    env = str(os.environ.get("BAM_DESKTOP_SETTINGS") or "").strip()
    if env:
        return _expand(env)
    return os.path.join(bambuild_state_dir(), "desktop_settings.json")


def load_desktop_settings(path=None):
    """Load desktop network settings fail-closed (always defaults to `127.0.0.1:8012`).

    Any missing/corrupt file or `bind_host == "0.0.0.0"` without explicit
    `lan_warning_acknowledged: true` falls back strictly to `127.0.0.1`.
    """
    defaults = {
        "bind_host": _LOOPBACK_BIND,
        "port": DEFAULT_WORKSPACE_PORT,
        "lan_warning_acknowledged": False,
    }
    p = _expand(path) if path else desktop_settings_path()
    try:
        with open(p, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return dict(defaults)
    if not isinstance(raw, dict):
        return dict(defaults)

    ack = raw.get("lan_warning_acknowledged") is True
    raw_host = str(raw.get("bind_host") or _LOOPBACK_BIND).strip()
    bind_host = _LAN_BIND if (raw_host == _LAN_BIND and ack) else _LOOPBACK_BIND
    raw_port = raw.get("port", DEFAULT_WORKSPACE_PORT)
    if isinstance(raw_port, bool) or not isinstance(raw_port, int):
        port = DEFAULT_WORKSPACE_PORT
    else:
        try:
            port = int(raw_port)
        except (TypeError, ValueError, OverflowError):
            port = DEFAULT_WORKSPACE_PORT
    if not (1024 <= port <= 65535):
        port = DEFAULT_WORKSPACE_PORT
    return {
        "bind_host": bind_host,
        "port": port,
        "lan_warning_acknowledged": bool(ack and bind_host == _LAN_BIND),
    }


def save_desktop_settings(settings, path=None):
    """Validate and atomically persist `desktop_settings.json`.

    Refuses `bind_host == "0.0.0.0"` unless `lan_warning_acknowledged is True`.
    Never persists arbitrary binary paths (`ffmpeg_path` is explicitly rejected/ignored).
    """
    if not isinstance(settings, dict):
        raise ValueError("settings must be a JSON object")
    raw_host = str(settings.get("bind_host") or _LOOPBACK_BIND).strip()
    if raw_host not in (_LOOPBACK_BIND, _LAN_BIND):
        raise ValueError("bind_host must be '127.0.0.1' or '0.0.0.0'")
    ack = settings.get("lan_warning_acknowledged") is True
    if raw_host == _LAN_BIND and not ack:
        raise ValueError("lan_warning_acknowledged must be true before enabling 0.0.0.0 LAN access")
    try:
        port = int(settings.get("port", DEFAULT_WORKSPACE_PORT))
    except (TypeError, ValueError):
        raise ValueError("port must be an integer between 1024 and 65535")
    if not (1024 <= port <= 65535):
        raise ValueError("port must be between 1024 and 65535")

    clean = {
        "bind_host": raw_host,
        "port": port,
        "lan_warning_acknowledged": bool(ack and raw_host == _LAN_BIND),
    }
    p = _expand(path) if path else desktop_settings_path()
    parent = os.path.dirname(p) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".desktop_settings.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return clean


def popen_detached_kwargs(platform=None):
    """Return cross-platform `subprocess.Popen` kwargs for detaching a child process."""
    plat = _norm_platform(platform)
    if plat.startswith("win"):
        # DETACHED_PROCESS (0x00000008) | CREATE_NEW_PROCESS_GROUP (0x00000200)
        return {"creationflags": 0x00000008 | 0x00000200}
    return {"start_new_session": True}
