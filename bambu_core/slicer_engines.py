"""Pluggable slicer engine registry (Bambu Studio, OrcaSlicer, and custom forks).

SSOT for discovering, registering, and resolving headless CLI slicer binaries and
their bundled BBL system profile directories. Designed so users and LLMs can add
OrcaSlicer forks or alternative Bambu-derived slicers with zero code changes via:
  1. Dropping `OrcaSlicer*.app` / `BambuStudio*.app` into `/Applications`, OR
  2. Registering an entry in `~/.config/bambuild/slicers.json` (or via REST / CLI / MCP).
"""
import json
import os
import plistlib
import re
import sys
import threading
import uuid

from . import bambu_profiles, platform_paths

DEFAULT_ENGINE_ID = "bambu_studio"
DEFAULT_ORCA_APP_PATH = platform_paths.default_slicer_app_path("orca")
_DEFAULT_REGISTRY_PATH = os.path.join(platform_paths.bambuild_config_dir(), "slicers.json")
DEFAULT_REGISTRY_PATH = _DEFAULT_REGISTRY_PATH
_SAFE_ENGINE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
_VALID_FAMILIES = ("bambu", "orca")
_DENIED_SHELL_STEMS = frozenset({
    "sh", "bash", "zsh", "dash", "fish", "csh", "tcsh", "ksh",
    "python", "python2", "python3", "pythonw", "py", "perl", "ruby",
    "node", "nodejs", "deno", "bun", "php", "lua", "awk", "gawk", "sed",
    "cmd", "command", "powershell", "pwsh", "wscript", "cscript", "mshta",
    "rundll32", "regsvr32", "msiexec", "env", "sudo", "su", "doas", "exec",
    "curl", "wget", "nc", "ncat", "netcat", "ssh", "scp", "rsync",
})
_SLICER_IDENTITY_TOKENS = (
    "bambu-studio",
    "bambustudio",
    "bambu_studio",
    "orca-slicer",
    "orcaslicer",
    "orca_slicer",
    "prusa-slicer",
    "prusaslicer",
    "prusa_slicer",
    "super-slicer",
    "superslicer",
    "super_slicer",
    "slicer",
)

_LOCK = threading.Lock()


def is_valid_bundle_id(bundle_id):
    """Return True iff bundle_id matches strict reverse-DNS syntax (no leading '-', whitespace, or slashes)."""
    if not isinstance(bundle_id, str):
        return False
    return bool(_SAFE_BUNDLE_ID_RE.fullmatch(bundle_id.strip()))


def _is_within_root(path_str, root_str, case_insensitive=None):
    if not path_str or not root_str:
        return False
    ci = (sys.platform.startswith("win") or os.name == "nt") if case_insensitive is None else bool(case_insensitive)
    p = path_str.casefold() if ci else path_str
    r = root_str.casefold() if ci else root_str
    try:
        return os.path.commonpath([r, p]) == r
    except ValueError:
        return False


def _is_executable_file(path_str, platform=None):
    if not path_str or not os.path.isfile(path_str):
        return False
    plat = str(platform or sys.platform).strip().lower()
    if plat.startswith("win"):
        return True
    return os.access(path_str, os.X_OK)


def _is_allowed_slicer_binary_name(binary_path):
    """Return True iff binary_path identifies a Bambu/Orca slicer binary and NOT a shell/interpreter."""
    if not binary_path or not isinstance(binary_path, str):
        return False
    base = os.path.basename(binary_path).strip().lower()
    if not base:
        return False
    stem = base
    for ext in (".exe", ".appimage", ".bin", ".sh", ".bat", ".cmd", ".ps1", ".py"):
        if stem.endswith(ext):
            stem = stem[:-len(ext)]
            break
    # Strip trailing version digits on interpreter names like python3.12 -> python3 -> python
    stem_alpha = re.sub(r"[0-9._-]+$", "", stem)
    if stem in _DENIED_SHELL_STEMS or stem_alpha in _DENIED_SHELL_STEMS:
        return False
    if any(base.endswith(bad_ext) for bad_ext in (".bat", ".cmd", ".ps1", ".vbs", ".js", ".py", ".sh")):
        return False
    if any(tok in base for tok in _SLICER_IDENTITY_TOKENS):
        return True
    parent_name = os.path.basename(os.path.dirname(binary_path)).strip().lower()
    if any(tok in parent_name for tok in _SLICER_IDENTITY_TOKENS) and stem not in _DENIED_SHELL_STEMS:
        return True
    return False


def _allowed_slicer_roots(platform=None):
    """Return canonical realpath list of directories allowed to host registered slicer binaries/bundles."""
    plat = str(platform or sys.platform).strip().lower()
    if plat == "darwin":
        raw_roots = ["/Applications", os.path.expanduser("~/Applications")]
    elif plat.startswith("win"):
        raw_roots = []
        for env_k, fallback in (
            ("ProgramFiles", r"C:\Program Files"),
            ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            val = str(os.environ.get(env_k) or fallback).strip()
            if val:
                raw_roots.append(val)
        local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app:
            raw_roots.append(os.path.join(local_app, "Programs"))
    else:
        raw_roots = [
            "/usr/bin",
            "/usr/local/bin",
            "/opt",
            "/var/lib/flatpak",
            os.path.expanduser("~/.local/share/flatpak"),
            os.path.expanduser("~/.local/bin"),
            os.path.expanduser("~/Applications"),
        ]
    extra = str(os.environ.get("BAMBUILD_ALLOWED_SLICER_ROOTS") or "").strip()
    if extra:
        for item in extra.split(","):
            s = item.strip()
            if s:
                raw_roots.append(os.path.expanduser(s))
    roots = []
    for r in raw_roots:
        rp = os.path.realpath(os.path.abspath(r))
        if rp not in roots:
            roots.append(rp)
    return roots


def _is_safe_exe_basename(name):
    if not isinstance(name, str):
        return False
    s = name.strip()
    if not s or s in (".", ".."):
        return False
    if "/" in s or "\\" in s or "\x00" in s:
        return False
    return os.path.basename(s) == s


def _path_strictly_inside_dir(cand_path, parent_dir):
    if not cand_path or not parent_dir:
        return False
    p_real = os.path.realpath(os.path.abspath(parent_dir))
    c_real = os.path.realpath(os.path.abspath(cand_path))
    return _is_within_root(c_real, p_real) and c_real != p_real


def _find_enclosing_app_bundle(path_str, allowed_roots=None):
    """Find the enclosing `<Name>.app` bundle under allowed_roots for a candidate binary inside Contents/MacOS."""
    roots = _allowed_slicer_roots() if allowed_roots is None else allowed_roots
    real_p = os.path.realpath(os.path.abspath(os.path.expanduser(str(path_str))))
    cur = os.path.dirname(real_p)
    while True:
        if cur.lower().endswith(".app"):
            if any(_is_within_root(cur, r) and cur != r for r in roots):
                macos_dir = os.path.join(cur, "Contents", "MacOS")
                if _path_strictly_inside_dir(macos_dir, cur) and _path_strictly_inside_dir(real_p, macos_dir):
                    return cur
            return None
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _is_valid_custom_bundle_binary(app_path, binary_path, platform=None):
    """Return True iff the custom slicer binary satisfies OS-specific allowed-root & identity policy."""
    if not binary_path or platform_paths.is_unc_or_device_path(binary_path):
        return False
    if app_path and platform_paths.is_unc_or_device_path(app_path):
        return False
    plat = str(platform or sys.platform).strip().lower()
    real_bin = os.path.realpath(os.path.abspath(os.path.expanduser(str(binary_path).strip())))
    if not _is_executable_file(real_bin, platform=plat):
        return False
    if plat == "darwin":
        if not app_path or not is_allowed_slicer_app_path(app_path, platform=plat):
            return False
        resolved_app = os.path.realpath(os.path.abspath(os.path.expanduser(str(app_path).strip())))
        macos_dir = os.path.join(resolved_app, "Contents", "MacOS")
        if not _path_strictly_inside_dir(macos_dir, resolved_app):
            return False
        if not _path_strictly_inside_dir(binary_path, macos_dir):
            return False
        if not _is_allowed_slicer_binary_name(real_bin):
            return False
        return True
    roots = _allowed_slicer_roots(platform=plat)
    if not any(_is_within_root(real_bin, r) and real_bin != r for r in roots):
        return False
    if not _is_allowed_slicer_binary_name(real_bin):
        return False
    if app_path:
        real_app = os.path.realpath(os.path.abspath(os.path.expanduser(str(app_path).strip())))
        if os.path.isdir(real_app) and not _path_strictly_inside_dir(real_bin, real_app):
            return False
    return True


def resolve_engine_binary(engine):
    """Return validated executable binary path for a slicer engine record, or '' if missing/disallowed."""
    if not isinstance(engine, dict):
        return ""
    cli_bin = str(engine.get("binary") or "").strip()
    if not cli_bin:
        return ""
    if engine.get("custom"):
        if not _is_valid_custom_bundle_binary(engine.get("app_path"), cli_bin):
            return ""
        return os.path.realpath(os.path.abspath(os.path.expanduser(cli_bin)))
    if not _is_executable_file(cli_bin):
        return ""
    return cli_bin


def is_allowed_slicer_app_path(app_path, platform=None):
    """Return True if app_path resolves to a valid slicer bundle/dir/executable inside an allowed root."""
    if not app_path or not isinstance(app_path, str):
        return False
    if platform_paths.is_unc_or_device_path(app_path):
        return False
    plat = str(platform or sys.platform).strip().lower()
    real_ap = os.path.realpath(os.path.abspath(os.path.expanduser(app_path.strip())))
    roots = _allowed_slicer_roots(platform=plat)
    if not any(_is_within_root(real_ap, r) and real_ap != r for r in roots):
        return False
    if plat == "darwin":
        return real_ap.lower().endswith(".app")
    if os.path.isfile(real_ap):
        return _is_allowed_slicer_binary_name(real_ap)
    return os.path.isdir(real_ap)


def is_allowed_slicer_binary(binary_path, platform=None):
    """Return True if binary_path resolves to an allowed slicer executable for the target OS."""
    if not binary_path or not isinstance(binary_path, str):
        return False
    if platform_paths.is_unc_or_device_path(binary_path):
        return False
    plat = str(platform or sys.platform).strip().lower()
    real_bin = os.path.realpath(os.path.abspath(os.path.expanduser(binary_path.strip())))
    if not _is_executable_file(real_bin, platform=plat):
        return False
    if plat == "darwin":
        enc = _find_enclosing_app_bundle(real_bin, allowed_roots=_allowed_slicer_roots(platform=plat))
        return bool(enc) and _is_allowed_slicer_binary_name(real_bin)
    roots = _allowed_slicer_roots(platform=plat)
    if not any(_is_within_root(real_bin, r) and real_bin != r for r in roots):
        return False
    return _is_allowed_slicer_binary_name(real_bin)


def registry_path():
    """Return active custom slicer registry JSON path (env overrideable for tests)."""
    p = str(os.environ.get("BAMBUILD_SLICERS_FILE") or "").strip()
    if p:
        return os.path.abspath(os.path.expanduser(p))
    if DEFAULT_REGISTRY_PATH != _DEFAULT_REGISTRY_PATH:
        return os.path.abspath(os.path.expanduser(DEFAULT_REGISTRY_PATH))
    return os.path.join(platform_paths.bambuild_config_dir(), "slicers.json")


def normalize_engine_id(raw):
    """Canonicalize an engine ID into a safe lowercase slug."""
    s = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")
    if not s or not _SAFE_ENGINE_ID_RE.fullmatch(s):
        return ""
    return s


def _read_plist_meta(app_path):
    """Read (version, bundle_id, executable_name, display_name) from a macOS .app Info.plist."""
    if not app_path:
        return None, None, None, None
    plist_p = os.path.join(app_path, "Contents", "Info.plist")
    if not os.path.isfile(plist_p):
        return None, None, None, None
    try:
        with open(plist_p, "rb") as fh:
            pl = plistlib.load(fh)
        ver = str(pl.get("CFBundleShortVersionString") or pl.get("CFBundleVersion") or "").strip() or None
        bid = str(pl.get("CFBundleIdentifier") or "").strip() or None
        exe = str(pl.get("CFBundleExecutable") or "").strip() or None
        name = str(pl.get("CFBundleDisplayName") or pl.get("CFBundleName") or "").strip() or None
        return ver, bid, exe, name
    except Exception:
        return None, None, None, None


def _infer_binary(app_path=None, binary=None, family="bambu", plist_exe=None):
    if binary:
        return os.path.abspath(os.path.expanduser(str(binary).strip()))
    if not app_path:
        return ""
    ap = os.path.abspath(os.path.expanduser(str(app_path).strip()))
    # On Windows/Linux, app_path may directly point to the slicer executable (.exe / AppImage / binary)
    if not ap.lower().endswith(".app"):
        if os.path.isfile(ap):
            return ap
        if os.path.isdir(ap):
            names = (
                ("orca-slicer.exe", "OrcaSlicer.exe", "orca-slicer", "OrcaSlicer")
                if family == "orca"
                else ("bambu-studio.exe", "BambuStudio.exe", "bambu-studio", "BambuStudio")
            )
            for nm in names:
                cand = os.path.join(ap, nm)
                if _path_strictly_inside_dir(cand, ap) and _is_executable_file(cand):
                    return cand
        return ap
    macos_dir = os.path.join(ap, "Contents", "MacOS")
    if not _path_strictly_inside_dir(macos_dir, ap):
        return ""
    cands = []
    if plist_exe and _is_safe_exe_basename(plist_exe):
        cand = os.path.join(macos_dir, plist_exe.strip())
        if _path_strictly_inside_dir(cand, macos_dir):
            cands.append(cand)
    if family == "orca":
        default_names = ("OrcaSlicer", "orca-slicer")
    else:
        default_names = ("BambuStudio", "bambu-studio")
    for nm in default_names:
        cand = os.path.join(macos_dir, nm)
        if _path_strictly_inside_dir(cand, macos_dir):
            cands.append(cand)
    for c in cands:
        if _is_executable_file(c):
            return c
    return cands[0] if cands else ""


def _infer_profiles_dir(app_path=None, binary=None, profiles_dir=None, family=None):
    if profiles_dir:
        pd = os.path.abspath(os.path.expanduser(str(profiles_dir).strip()))
        if os.path.isdir(pd):
            return pd
    cands = []
    if app_path:
        ap = os.path.abspath(os.path.expanduser(str(app_path).strip()))
        cands += [
            os.path.join(ap, "Contents", "Resources", "profiles", "BBL"),
            os.path.join(ap, "resources", "profiles", "BBL"),
            os.path.join(ap, "profiles", "BBL"),
        ]
    if binary:
        bdir = os.path.dirname(os.path.abspath(os.path.expanduser(str(binary).strip())))
        cands += [
            os.path.abspath(os.path.join(bdir, "..", "Resources", "profiles", "BBL")),
            os.path.abspath(os.path.join(bdir, "..", "resources", "profiles", "BBL")),
            os.path.abspath(os.path.join(bdir, "resources", "profiles", "BBL")),
        ]
    if sys.platform.startswith("linux"):
        fam = str(family or "").strip().lower() or None
        for fp_cfg in platform_paths.linux_flatpak_slicer_config_dirs(fam):
            cands.append(os.path.join(fp_cfg, "system", "BBL"))
        if fam in (None, "bambu"):
            cands.extend((
                "/var/lib/flatpak/app/com.bambulab.BambuStudio/current/active/files/share/bambu-studio/resources/profiles/BBL",
                os.path.expanduser("~/.local/share/flatpak/app/com.bambulab.BambuStudio/current/active/files/share/bambu-studio/resources/profiles/BBL"),
            ))
        if fam in (None, "orca"):
            cands.extend((
                "/var/lib/flatpak/app/io.github.softfever.OrcaSlicer/current/active/files/share/orca-slicer/resources/profiles/BBL",
                os.path.expanduser("~/.local/share/flatpak/app/io.github.softfever.OrcaSlicer/current/active/files/share/orca-slicer/resources/profiles/BBL"),
            ))
    for c in cands:
        if os.path.isdir(c):
            return c
    return None


def _infer_family(raw_family, eid="", name="", app_path="", binary="", bundle_id=""):
    rf = str(raw_family or "").strip().lower()
    if rf in _VALID_FAMILIES:
        return rf
    hay = " ".join(str(x or "") for x in (eid, name, app_path, binary, bundle_id)).lower()
    if "orca" in hay:
        return "orca"
    return "bambu"


def _build_engine_record(spec, *, builtin=False, discovered=False):
    eid = normalize_engine_id(spec.get("id"))
    if not eid:
        return None
    app_path = str(spec.get("app_path") or "").strip()
    if app_path:
        app_path = os.path.abspath(os.path.expanduser(app_path))
    ver_pl, bid_pl, exe_pl, name_pl = _read_plist_meta(app_path)
    safe_bid_pl = bid_pl if is_valid_bundle_id(bid_pl) else None
    raw_spec_bid = str(spec.get("bundle_id") or "").strip()
    safe_spec_bid = raw_spec_bid if is_valid_bundle_id(raw_spec_bid) else None
    family = _infer_family(
        spec.get("family"),
        eid=eid,
        name=spec.get("name") or name_pl,
        app_path=app_path,
        binary=spec.get("binary"),
        bundle_id=safe_spec_bid or safe_bid_pl,
    )
    binary = _infer_binary(app_path=app_path, binary=spec.get("binary"), family=family, plist_exe=exe_pl)
    profiles_dir = _infer_profiles_dir(app_path=app_path, binary=binary, profiles_dir=spec.get("profiles_dir"), family=family)
    version = str(spec.get("version") or ver_pl or "").strip() or None
    bundle_id = safe_spec_bid or safe_bid_pl or (
        "com.orcaslicer.OrcaSlicer" if family == "orca" else "com.bambulab.bambu-studio"
    )
    name = str(spec.get("name") or name_pl or eid).strip()
    is_custom = not builtin and not discovered
    if is_custom:
        available = _is_valid_custom_bundle_binary(app_path, binary)
    else:
        available = _is_executable_file(binary)
    return {
        "id": eid,
        "name": name,
        "family": family,
        "app_path": app_path or None,
        "binary": binary or None,
        "profiles_dir": profiles_dir,
        "version": version,
        "bundle_id": bundle_id,
        "notes": str(spec.get("notes") or "").strip(),
        "available": available,
        "builtin": bool(builtin),
        "discovered": bool(discovered),
        "custom": is_custom,
    }


def _load_custom_specs(strict=False):
    rp = registry_path()
    if not os.path.isfile(rp):
        return []
    try:
        with open(rp, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception as exc:
        if strict:
            raise ValueError("cannot read slicer registry %s: %s" % (rp, exc)) from exc
        return []
    if isinstance(doc, dict) and isinstance(doc.get("engines"), list):
        return [x for x in doc["engines"] if isinstance(x, dict)]
    if isinstance(doc, list):
        return [x for x in doc if isinstance(x, dict)]
    if strict:
        raise ValueError("corrupt slicer registry %s: expected JSON object with 'engines' list" % rp)
    return []


def _save_custom_specs(specs):
    rp = registry_path()
    os.makedirs(os.path.dirname(rp), exist_ok=True)
    tmp = "%s.tmp.%d.%d.%s" % (rp, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])
    payload = {"version": 1, "engines": specs}
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        platform_paths.atomic_replace(tmp, rp)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _discover_mac_apps(seen_apps):
    """Auto-discover side-by-side OrcaSlicer / BambuStudio fork bundles in /Applications."""
    if sys.platform != "darwin" or os.environ.get("BAMBUILD_DISABLE_APP_AUTODISCOVERY") == "1":
        return []
    apps_dir = os.environ.get("BAMBUILD_APPLICATIONS_DIR") or "/Applications"
    if not os.path.isdir(apps_dir):
        return []
    out = []
    try:
        entries = sorted(os.listdir(apps_dir))
    except OSError:
        return []
    for fn in entries:
        if not fn.endswith(".app"):
            continue
        low = fn.lower()
        if not (low.startswith("orcaslicer") or low.startswith("bambustudio")):
            continue
        full = os.path.abspath(os.path.join(apps_dir, fn))
        if full in seen_apps:
            continue
        stem = fn[:-4]
        eid = normalize_engine_id(stem)
        if not eid:
            continue
        rec = _build_engine_record({
            "id": eid,
            "name": stem,
            "app_path": full,
            "notes": "Auto-discovered in /Applications",
        }, builtin=False, discovered=True)
        if rec and rec["available"]:
            seen_apps.add(full)
            out.append(rec)
    return out


def _discover_linux_slicers(seen_apps):
    """Auto-discover Linux Flatpak and ~/Applications AppImage slicer installs."""
    if not sys.platform.startswith("linux") or os.environ.get("BAMBUILD_DISABLE_APP_AUTODISCOVERY") == "1":
        return []
    out = []
    # 1. Flatpak exported launchers
    flatpak_roots = (
        "/var/lib/flatpak/exports/bin",
        os.path.abspath(os.path.expanduser("~/.local/share/flatpak/exports/bin")),
    )
    for root in flatpak_roots:
        if not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for fn in entries:
            low = fn.lower()
            if not ("bambustudio" in low or "orcaslicer" in low):
                continue
            full = os.path.abspath(os.path.join(root, fn))
            if full in seen_apps or not _is_executable_file(full, platform="linux"):
                continue
            eid = normalize_engine_id("flatpak_" + fn.rsplit(".", 1)[-1])
            if not eid:
                continue
            rec = _build_engine_record({
                "id": eid,
                "name": f"{fn.rsplit('.', 1)[-1]} (Flatpak)",
                "app_path": full,
                "binary": full,
                "notes": "Auto-discovered Flatpak",
            }, builtin=False, discovered=True)
            if rec and rec["available"]:
                seen_apps.add(full)
                out.append(rec)
    # 2. ~/Applications/*.AppImage
    apps_dir = os.path.abspath(os.path.expanduser("~/Applications"))
    if os.path.isdir(apps_dir):
        try:
            entries = sorted(os.listdir(apps_dir))
        except OSError:
            entries = []
        for fn in entries:
            low = fn.lower()
            if not low.endswith(".appimage"):
                continue
            if not ("orca" in low or "bambu" in low):
                continue
            full = os.path.abspath(os.path.join(apps_dir, fn))
            if full in seen_apps or not _is_executable_file(full, platform="linux"):
                continue
            stem = fn[:-len(".AppImage")]
            eid = normalize_engine_id(stem)
            if not eid:
                continue
            rec = _build_engine_record({
                "id": eid,
                "name": stem,
                "app_path": full,
                "binary": full,
                "notes": "Auto-discovered AppImage",
            }, builtin=False, discovered=True)
            if rec and rec["available"]:
                seen_apps.add(full)
                out.append(rec)
    return out


def list_slicer_engines(include_unavailable=False):
    """Return ordered list of all slicer engines (built-ins, auto-discovered forks, and custom registry)."""
    bs_default = platform_paths.default_slicer_app_path("bambu")
    orca_default = platform_paths.default_slicer_app_path("orca")
    bs_app = os.path.abspath(os.path.expanduser(os.environ.get("BSGUI_APP") or bs_default))
    bs_bin = os.environ.get("BSGUI_CLI") or None
    orca_app = os.path.abspath(os.path.expanduser(os.environ.get("BAMBUILD_ORCA_APP") or orca_default))
    orca_bin = os.environ.get("BAMBUILD_ORCA_CLI") or None

    builtins = [
        _build_engine_record({
            "id": DEFAULT_ENGINE_ID,
            "name": "Bambu Studio",
            "family": "bambu",
            "app_path": bs_app,
            "binary": bs_bin,
            "notes": "Official Bambu Lab slicer",
        }, builtin=True),
        _build_engine_record({
            "id": "orca_slicer",
            "name": "OrcaSlicer",
            "family": "orca",
            "app_path": orca_app,
            "binary": orca_bin,
            "notes": "Community slicer with Z-aliasing, scarf seams & calibration",
        }, builtin=True),
    ]

    by_id = {}
    order = []
    seen_apps = set()

    def _put(rec):
        if not rec:
            return
        eid = rec["id"]
        if eid not in by_id:
            order.append(eid)
        by_id[eid] = rec
        if rec.get("app_path"):
            seen_apps.add(os.path.abspath(rec["app_path"]))

    for b in builtins:
        _put(b)

    for d in _discover_mac_apps(seen_apps):
        _put(d)
    for d in _discover_linux_slicers(seen_apps):
        _put(d)

    with _LOCK:
        custom_specs = _load_custom_specs(strict=False)

    for spec in custom_specs:
        rec = _build_engine_record(spec, builtin=False, discovered=False)
        if rec:
            # Never allow a tampered/invalid custom spec to override a built-in engine ID
            if rec["id"] in by_id and by_id[rec["id"]].get("builtin"):
                if not rec["available"]:
                    continue
                rec["builtin"] = True
            _put(rec)

    result = [by_id[eid] for eid in order]
    if not include_unavailable:
        # Always keep bambu_studio even if unavailable in headless test envs, filter missing optional engines
        result = [e for e in result if e["available"] or e["id"] == DEFAULT_ENGINE_ID]
    return result


def get_slicer_engine(engine_id=None):
    """Resolve an engine record by ID (defaults to `bambu_studio`). Raises ValueError if unknown."""
    want = normalize_engine_id(engine_id) if engine_id else DEFAULT_ENGINE_ID
    if not want:
        raise ValueError("invalid slicer engine id: %r" % (engine_id,))
    engines = list_slicer_engines(include_unavailable=True)
    for e in engines:
        if e["id"] == want:
            return e
    raise ValueError("unknown slicer engine: %r (available: %s)" % (
        want, ", ".join(e["id"] for e in engines if e["available"] or e["id"] == DEFAULT_ENGINE_ID),
    ))


def upsert_slicer_engine(spec):
    """Register or update a custom slicer engine (e.g. an OrcaSlicer fork) in slicers.json."""
    if not isinstance(spec, dict):
        raise ValueError("slicer engine spec must be a JSON object")
    eid = normalize_engine_id(spec.get("id") or spec.get("name"))
    if not eid:
        raise ValueError("slicer engine requires a valid id (lowercase letters, digits, '-' or '_')")
    if eid in (DEFAULT_ENGINE_ID, "orca_slicer"):
        raise ValueError("cannot overwrite built-in slicer engine id %r; use a custom id" % eid)

    raw_bid = spec.get("bundle_id")
    if raw_bid is not None and str(raw_bid).strip():
        if not is_valid_bundle_id(str(raw_bid).strip()):
            raise ValueError("invalid slicer bundle_id")
        clean_bid = str(raw_bid).strip()
    else:
        clean_bid = None

    app_path = str(spec.get("app_path") or "").strip()
    binary = str(spec.get("binary") or "").strip()
    if not app_path and not binary:
        raise ValueError("provide either app_path (e.g. /Applications/OrcaSlicer-Fork.app) or binary path")
    if app_path and platform_paths.is_unc_or_device_path(app_path):
        raise ValueError("UNC and device paths are not allowed for slicer app_path")
    if binary and platform_paths.is_unc_or_device_path(binary):
        raise ValueError("UNC and device paths are not allowed for slicer binary")

    raw_profiles = str(spec.get("profiles_dir") or "").strip()
    if raw_profiles and platform_paths.is_unc_or_device_path(raw_profiles):
        raise ValueError("UNC and device paths are not allowed for slicer profiles_dir")

    allowed_roots = _allowed_slicer_roots()
    resolved_app = None
    resolved_bin = None
    is_mac = (sys.platform == "darwin")

    if is_mac:
        if app_path:
            if not is_allowed_slicer_app_path(app_path, platform="darwin"):
                raise ValueError("slicer path must be a valid .app bundle inside an allowed Applications directory")
            resolved_app = os.path.realpath(os.path.abspath(os.path.expanduser(app_path)))

        if binary:
            bin_real = os.path.realpath(os.path.abspath(os.path.expanduser(binary)))
            enc_app = _find_enclosing_app_bundle(bin_real, allowed_roots=allowed_roots)
            if not enc_app:
                raise ValueError("slicer path must be a valid .app bundle inside an allowed Applications directory")
            if resolved_app is not None and enc_app != resolved_app:
                raise ValueError("slicer binary must reside inside the specified .app bundle")
            if not _is_allowed_slicer_binary_name(bin_real):
                raise ValueError("disallowed executable name: only Bambu/Orca slicer binaries may be registered")
            resolved_app = enc_app
            resolved_bin = bin_real
    else:
        if app_path:
            if not is_allowed_slicer_app_path(app_path):
                raise ValueError("slicer app_path must be an allowed slicer directory or binary inside an allowed application directory")
            resolved_app = os.path.realpath(os.path.abspath(os.path.expanduser(app_path)))

        if binary:
            bin_real = os.path.realpath(os.path.abspath(os.path.expanduser(binary)))
            if not any(_is_within_root(bin_real, r) and bin_real != r for r in allowed_roots):
                raise ValueError("slicer binary must reside inside an allowed application directory")
            if not _is_allowed_slicer_binary_name(bin_real):
                raise ValueError("disallowed executable name: only Bambu/Orca slicer binaries may be registered")
            if resolved_app is not None and os.path.isdir(resolved_app) and not _path_strictly_inside_dir(bin_real, resolved_app):
                raise ValueError("slicer binary must reside inside the specified app_path directory")
            resolved_bin = bin_real
            if resolved_app is None:
                resolved_app = os.path.dirname(bin_real)
        else:
            if os.path.isdir(resolved_app):
                inferred = _infer_binary(
                    app_path=resolved_app,
                    family=_infer_family(spec.get("family"), eid=eid, app_path=resolved_app),
                )
                resolved_bin = os.path.realpath(inferred) if inferred else ""
            else:
                resolved_bin = resolved_app
            if not resolved_bin or not any(_is_within_root(resolved_bin, r) and resolved_bin != r for r in allowed_roots):
                raise ValueError("slicer binary must reside inside an allowed application directory")
            if not _is_allowed_slicer_binary_name(resolved_bin):
                raise ValueError("disallowed executable name: only Bambu/Orca slicer binaries may be registered")

    resolved_profiles = None
    if raw_profiles:
        prof_real = os.path.realpath(os.path.abspath(os.path.expanduser(raw_profiles)))
        if not any(_is_within_root(prof_real, r) for r in allowed_roots):
            raise ValueError("slicer profiles_dir must be inside an allowed application directory")
        resolved_profiles = prof_real

    macos_dir = None
    if is_mac:
        if not resolved_app or not os.path.isdir(resolved_app):
            raise ValueError("slicer bundle not found in allowed Applications directory")
        macos_dir = os.path.join(resolved_app, "Contents", "MacOS")
        if not _path_strictly_inside_dir(macos_dir, resolved_app):
            raise ValueError("invalid Contents/MacOS directory in slicer bundle")
        _, bid_pl, exe_pl, _ = _read_plist_meta(resolved_app)
        if exe_pl is not None:
            if not _is_safe_exe_basename(exe_pl) or not _path_strictly_inside_dir(
                os.path.join(macos_dir, exe_pl.strip()), macos_dir
            ):
                raise ValueError("invalid CFBundleExecutable in slicer bundle")
        if bid_pl is not None and not is_valid_bundle_id(bid_pl) and clean_bid is None:
            raise ValueError("invalid CFBundleIdentifier in slicer bundle")

    rec = _build_engine_record({
        "id": eid,
        "name": str(spec.get("name") or eid).strip(),
        "family": spec.get("family"),
        "app_path": resolved_app,
        "binary": resolved_bin,
        "profiles_dir": resolved_profiles,
        "bundle_id": clean_bid,
        "notes": str(spec.get("notes") or "").strip(),
    }, builtin=False, discovered=False)
    if not rec:
        raise ValueError("invalid slicer engine specification")
    if not is_valid_bundle_id(rec.get("bundle_id")):
        raise ValueError("invalid slicer bundle_id")
    if is_mac:
        if (
            not rec["available"]
            or not rec.get("binary")
            or not _path_strictly_inside_dir(macos_dir, resolved_app)
            or not _path_strictly_inside_dir(rec["binary"], macos_dir)
            or not _is_executable_file(rec["binary"])
        ):
            raise ValueError("executable slicer binary not found inside .app bundle")
    else:
        if not rec["available"] or not rec.get("binary") or not _is_executable_file(rec["binary"]):
            raise ValueError("executable slicer binary not found in allowed application directory")

    stored = {
        "id": rec["id"],
        "name": rec["name"],
        "family": rec["family"],
        "app_path": rec["app_path"],
        "binary": rec["binary"],
        "profiles_dir": rec["profiles_dir"],
        "bundle_id": rec["bundle_id"],
        "notes": rec["notes"],
    }
    with _LOCK:
        specs = [s for s in _load_custom_specs(strict=True) if normalize_engine_id(s.get("id")) != eid]
        specs.append(stored)
        _save_custom_specs(specs)
    return get_slicer_engine(eid)


def remove_slicer_engine(engine_id):
    """Remove a custom slicer engine from slicers.json (built-in engines cannot be removed)."""
    eid = normalize_engine_id(engine_id)
    if not eid:
        raise ValueError("invalid slicer engine id: %r" % (engine_id,))
    if eid in (DEFAULT_ENGINE_ID, "orca_slicer"):
        raise ValueError("cannot remove built-in slicer engine %r" % eid)
    with _LOCK:
        specs = _load_custom_specs(strict=True)
        kept = [s for s in specs if normalize_engine_id(s.get("id")) != eid]
        if len(kept) == len(specs):
            raise KeyError("custom slicer engine %r not found" % eid)
        _save_custom_specs(kept)
    return {"ok": True, "removed": eid}
