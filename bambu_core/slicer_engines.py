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

from . import bambu_profiles

DEFAULT_ENGINE_ID = "bambu_studio"
DEFAULT_ORCA_APP_PATH = "/Applications/OrcaSlicer.app"
DEFAULT_REGISTRY_PATH = os.path.expanduser("~/.config/bambuild/slicers.json")
_SAFE_ENGINE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
_VALID_FAMILIES = ("bambu", "orca")

_LOCK = threading.Lock()


def is_valid_bundle_id(bundle_id):
    """Return True iff bundle_id matches strict reverse-DNS syntax (no leading '-', whitespace, or slashes)."""
    if not isinstance(bundle_id, str):
        return False
    return bool(_SAFE_BUNDLE_ID_RE.fullmatch(bundle_id.strip()))


def _is_within_root(path_str, root_str):
    if not path_str or not root_str:
        return False
    try:
        return os.path.commonpath([root_str, path_str]) == root_str
    except ValueError:
        return False


def _allowed_slicer_roots():
    """Return canonical realpath list of directories allowed to host registered .app slicer bundles."""
    raw_roots = ["/Applications", os.path.expanduser("~/Applications")]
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


def _is_valid_custom_bundle_binary(app_path, binary_path):
    """Return True iff app_path is an allowed .app bundle, Contents/MacOS stays inside it, and binary is inside Contents/MacOS."""
    if not app_path or not binary_path:
        return False
    if not is_allowed_slicer_app_path(app_path):
        return False
    resolved_app = os.path.realpath(os.path.abspath(os.path.expanduser(str(app_path).strip())))
    macos_dir = os.path.join(resolved_app, "Contents", "MacOS")
    if not _path_strictly_inside_dir(macos_dir, resolved_app):
        return False
    if not _path_strictly_inside_dir(binary_path, macos_dir):
        return False
    real_bin = os.path.realpath(os.path.abspath(os.path.expanduser(str(binary_path).strip())))
    return os.path.isfile(real_bin) and os.access(real_bin, os.X_OK)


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
    if not (os.path.isfile(cli_bin) and os.access(cli_bin, os.X_OK)):
        return ""
    return cli_bin


def is_allowed_slicer_app_path(app_path):
    """Return True if app_path resolves to a .app bundle inside an allowed slicer root."""
    if not app_path or not isinstance(app_path, str):
        return False
    real_ap = os.path.realpath(os.path.abspath(os.path.expanduser(app_path.strip())))
    if not real_ap.lower().endswith(".app"):
        return False
    roots = _allowed_slicer_roots()
    return any(_is_within_root(real_ap, r) and real_ap != r for r in roots)


def is_allowed_slicer_binary(binary_path):
    """Return True if binary_path resolves to an executable strictly inside an allowed .app/Contents/MacOS."""
    if not binary_path or not isinstance(binary_path, str):
        return False
    real_bin = os.path.realpath(os.path.abspath(os.path.expanduser(binary_path.strip())))
    enc = _find_enclosing_app_bundle(real_bin)
    if not enc:
        return False
    return os.path.isfile(real_bin) and os.access(real_bin, os.X_OK)


def registry_path():
    """Return active custom slicer registry JSON path (env overrideable for tests)."""
    p = str(os.environ.get("BAMBUILD_SLICERS_FILE") or "").strip()
    return os.path.abspath(os.path.expanduser(p)) if p else DEFAULT_REGISTRY_PATH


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
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return cands[0] if cands else ""


def _infer_profiles_dir(app_path=None, binary=None, profiles_dir=None):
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
    profiles_dir = _infer_profiles_dir(app_path=app_path, binary=binary, profiles_dir=spec.get("profiles_dir"))
    version = str(spec.get("version") or ver_pl or "").strip() or None
    bundle_id = safe_spec_bid or safe_bid_pl or (
        "com.orcaslicer.OrcaSlicer" if family == "orca" else "com.bambulab.bambu-studio"
    )
    name = str(spec.get("name") or name_pl or eid).strip()
    is_custom = not builtin and not discovered
    if is_custom:
        available = _is_valid_custom_bundle_binary(app_path, binary)
    else:
        available = bool(binary and os.path.isfile(binary) and os.access(binary, os.X_OK))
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
        os.replace(tmp, rp)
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


def list_slicer_engines(include_unavailable=False):
    """Return ordered list of all slicer engines (built-ins, auto-discovered forks, and custom registry)."""
    bs_app = os.path.abspath(os.path.expanduser(os.environ.get("BSGUI_APP") or bambu_profiles.DEFAULT_APP_PATH))
    bs_bin = os.environ.get("BSGUI_CLI") or None
    orca_app = os.path.abspath(os.path.expanduser(os.environ.get("BAMBUILD_ORCA_APP") or DEFAULT_ORCA_APP_PATH))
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

    allowed_roots = _allowed_slicer_roots()
    resolved_app = None
    resolved_bin = None

    if app_path:
        app_real = os.path.realpath(os.path.abspath(os.path.expanduser(app_path)))
        if not app_real.lower().endswith(".app") or not any(
            _is_within_root(app_real, r) and app_real != r for r in allowed_roots
        ):
            raise ValueError("slicer path must be a valid .app bundle inside an allowed Applications directory")
        resolved_app = app_real

    if binary:
        bin_real = os.path.realpath(os.path.abspath(os.path.expanduser(binary)))
        enc_app = _find_enclosing_app_bundle(bin_real, allowed_roots=allowed_roots)
        if not enc_app:
            raise ValueError("slicer path must be a valid .app bundle inside an allowed Applications directory")
        if resolved_app is not None and enc_app != resolved_app:
            raise ValueError("slicer binary must reside inside the specified .app bundle")
        resolved_app = enc_app
        resolved_bin = bin_real

    raw_profiles = str(spec.get("profiles_dir") or "").strip()
    resolved_profiles = None
    if raw_profiles:
        prof_real = os.path.realpath(os.path.abspath(os.path.expanduser(raw_profiles)))
        if not any(_is_within_root(prof_real, r) for r in allowed_roots):
            raise ValueError("slicer profiles_dir must be inside an allowed Applications directory")
        resolved_profiles = prof_real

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
    if (
        not rec["available"]
        or not rec.get("binary")
        or not _path_strictly_inside_dir(macos_dir, resolved_app)
        or not _path_strictly_inside_dir(rec["binary"], macos_dir)
        or not os.access(rec["binary"], os.X_OK)
    ):
        raise ValueError("executable slicer binary not found inside .app bundle")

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
