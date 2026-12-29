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

from . import bambu_profiles

DEFAULT_ENGINE_ID = "bambu_studio"
DEFAULT_ORCA_APP_PATH = "/Applications/OrcaSlicer.app"
DEFAULT_REGISTRY_PATH = os.path.expanduser("~/.config/bambuild/slicers.json")
_SAFE_ENGINE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VALID_FAMILIES = ("bambu", "orca")

_LOCK = threading.Lock()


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
    if os.path.isfile(ap):
        return ap
    cands = []
    if plist_exe:
        cands.append(os.path.join(ap, "Contents", "MacOS", plist_exe))
    if family == "orca":
        cands += [
            os.path.join(ap, "Contents", "MacOS", "OrcaSlicer"),
            os.path.join(ap, "Contents", "MacOS", "orca-slicer"),
        ]
    else:
        cands += [
            os.path.join(ap, "Contents", "MacOS", "BambuStudio"),
            os.path.join(ap, "Contents", "MacOS", "bambu-studio"),
        ]
    for c in cands:
        if os.path.isfile(c):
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
    family = _infer_family(
        spec.get("family"),
        eid=eid,
        name=spec.get("name") or name_pl,
        app_path=app_path,
        binary=spec.get("binary"),
        bundle_id=spec.get("bundle_id") or bid_pl,
    )
    binary = _infer_binary(app_path=app_path, binary=spec.get("binary"), family=family, plist_exe=exe_pl)
    profiles_dir = _infer_profiles_dir(app_path=app_path, binary=binary, profiles_dir=spec.get("profiles_dir"))
    version = str(spec.get("version") or ver_pl or "").strip() or None
    bundle_id = str(spec.get("bundle_id") or bid_pl or "").strip() or (
        "com.orcaslicer.OrcaSlicer" if family == "orca" else "com.bambulab.bambu-studio"
    )
    name = str(spec.get("name") or name_pl or eid).strip()
    available = bool(binary and os.path.isfile(binary))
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
        "custom": not builtin and not discovered,
    }


def _load_custom_specs():
    rp = registry_path()
    if not os.path.isfile(rp):
        return []
    try:
        with open(rp, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception:
        return []
    if isinstance(doc, dict) and isinstance(doc.get("engines"), list):
        return [x for x in doc["engines"] if isinstance(x, dict)]
    if isinstance(doc, list):
        return [x for x in doc if isinstance(x, dict)]
    return []


def _save_custom_specs(specs):
    rp = registry_path()
    os.makedirs(os.path.dirname(rp), exist_ok=True)
    tmp = rp + ".tmp"
    payload = {"version": 1, "engines": specs}
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, rp)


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
    with _LOCK:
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

        for spec in _load_custom_specs():
            rec = _build_engine_record(spec, builtin=False, discovered=False)
            if rec:
                # Preserve builtin flag if a custom entry overrides notes/path of a builtin ID
                if rec["id"] in by_id and by_id[rec["id"]].get("builtin"):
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

    app_path = str(spec.get("app_path") or "").strip()
    binary = str(spec.get("binary") or "").strip()
    if not app_path and not binary:
        raise ValueError("provide either app_path (e.g. /Applications/OrcaSlicer-Fork.app) or binary path")

    rec = _build_engine_record({
        "id": eid,
        "name": str(spec.get("name") or eid).strip(),
        "family": spec.get("family"),
        "app_path": app_path or None,
        "binary": binary or None,
        "profiles_dir": spec.get("profiles_dir") or None,
        "bundle_id": spec.get("bundle_id") or None,
        "notes": str(spec.get("notes") or "").strip(),
    }, builtin=False, discovered=False)
    if not rec:
        raise ValueError("invalid slicer engine specification")
    if not rec["available"]:
        raise ValueError("slicer binary not found on disk: %s" % (rec.get("binary") or app_path or binary))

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
        specs = [s for s in _load_custom_specs() if normalize_engine_id(s.get("id")) != eid]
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
        specs = _load_custom_specs()
        kept = [s for s in specs if normalize_engine_id(s.get("id")) != eid]
        if len(kept) == len(specs):
            raise KeyError("custom slicer engine %r not found" % eid)
        _save_custom_specs(kept)
    return {"ok": True, "removed": eid}
