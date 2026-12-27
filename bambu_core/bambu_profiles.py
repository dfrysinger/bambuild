"""Pure Bambu Studio system profile discovery, preset inheritance, and canonical bed types.

Zero-dependency leaf module (SSOT) shared across `gui/slicer.py`, `workspace/slicer_catalog.py`,
and `workspace/plate_ops.py`.
"""
import json
import os
import re
import threading

from bambu_core import printer_specs

DEFAULT_APP_PATH = os.environ.get("BSGUI_APP") or "/Applications/BambuStudio.app"

# Keys MUST match Bambu Studio's exact internal C++ BedType enum serialization strings
# ("Textured PEI Plate", "High Temp Plate", "Supertack Plate", "Engineering Plate").
# Using UI display labels like "Smooth PEI Plate / High Temp Plate" causes Bambu Studio CLI
# to silently fall back to "Cool Plate" (35 C bed)!
BED_TYPES = {
    "Textured PEI Plate": {"label": "Textured PEI", "default_temp_c": 55, "asset": "plate-textured-pei.png"},
    "High Temp Plate": {"label": "Smooth PEI", "default_temp_c": 55, "asset": "plate-smooth-pei.png"},
    "Supertack Plate": {"label": "SuperTack", "default_temp_c": 45, "asset": "plate-supertack.png"},
    "Engineering Plate": {"label": "Engineering", "default_temp_c": 100, "asset": "plate-engineering.png"},
}

PROTECTED_HARDWARE_KEYS = frozenset({
    "printer_model",
    "model_id",
    "bed_model",
    "printer_structure",
    "printable_area",
    "printable_height",
    "bed_exclude_area",
    "bottom_texture_rect",
    "default_wipe_tower_pos",
    "best_object_pos",
    "ams_nozzle_idx",
    "extruder_offset",
    "extruder_printable_area",
    "extruder_variant_list",
    "default_filament_profile",
})

_PRESET_META_KEYS = frozenset({
    "type", "name", "from", "instantiation", "inherits", "include", "setting_id",
    "filament_id", "compatible_printers", "compatible_printers_condition",
    "compatible_prints", "compatible_prints_condition",
})

_SKIP_EXTRA_KEYS = frozenset({
    "type", "name", "from", "instantiation", "inherits", "include", "setting_id",
    "filament_id", "compatible_printers", "compatible_printers_condition",
    "compatible_prints", "compatible_prints_condition", "description", "version",
    "renamed_from", "different_settings_to_system", "print_settings_id",
    "printer_settings_id", "filament_settings_id", "filament_ids", "filament_colour",
    "filament_type", "filament_vendor", "filament_map", "filament_multi_colour",
    "is_custom_defined", "thumbnails", "extruder_colour",
    "machine_load_filament_time", "machine_unload_filament_time",
}) | PROTECTED_HARDWARE_KEYS

_LOCK = threading.Lock()
_PRESET_INDEX_CACHE = {}  # (abs_folder, kind) -> (dir_mtime, {name: (fp, doc)})


def bambu_system_profile_dir(app_path=None):
    """Return BambuStudio's BBL system profile directory (SSOT).

    When `app_path` is explicitly provided, ONLY inspects that bundle (for isolated tests /
    version checks). Otherwise prefers `~/Library/Application Support/BambuStudio/system/BBL`
    with `~/.config/BambuStudio/system/BBL` and `/Applications/BambuStudio.app/.../BBL` fallback.
    """
    if app_path is not None:
        c = os.path.join(app_path, "Contents", "Resources", "profiles", "BBL")
        return c if os.path.isdir(c) else None
    ap = os.environ.get("BSGUI_APP") or DEFAULT_APP_PATH
    cands = [
        os.path.join(os.path.expanduser("~"), "Library", "Application Support", "BambuStudio", "system", "BBL"),
        os.path.join(os.path.expanduser("~"), ".config", "BambuStudio", "system", "BBL"),
        os.path.join(ap, "Contents", "Resources", "profiles", "BBL"),
    ]
    for c in cands:
        if os.path.isdir(c):
            return c
    return None


def index_bambu_presets(sys_dir, kind):
    """Recursively index all BambuStudio JSON presets under `sys_dir/kind` -> {name: (path, dict)}."""
    if not sys_dir:
        return {}
    folder = os.path.join(sys_dir, kind)
    if not os.path.isdir(folder):
        return {}
    abs_folder = os.path.abspath(folder)
    try:
        dir_mt = int(os.path.getmtime(abs_folder))
    except OSError:
        dir_mt = 0
    cache_key = (abs_folder, kind)
    with _LOCK:
        cached = _PRESET_INDEX_CACHE.get(cache_key)
        if cached is not None and cached[0] == dir_mt:
            return cached[1]
    by_name = {}
    for root_dir, dirnames, files in os.walk(abs_folder):
        dirnames.sort()
        for fn in sorted(files):
            if not fn.endswith(".json"):
                continue
            fp = os.path.join(root_dir, fn)
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict) and d.get("name"):
                    by_name[d["name"]] = (fp, d)
            except Exception:
                pass
    with _LOCK:
        _PRESET_INDEX_CACHE[cache_key] = (dir_mt, by_name)
    return by_name


def resolve_bambu_preset_raw(sys_dir, kind, preset_name):
    """Resolve and merge a BambuStudio JSON `include` + `inherits` chain preserving metadata."""
    by_name = index_bambu_presets(sys_dir, kind)
    if not by_name or not preset_name or preset_name not in by_name:
        return {}
    seen = set()

    def _rec(name):
        if not name or name in seen or name not in by_name:
            return {}
        seen.add(name)
        _, doc = by_name[name]
        merged = {}
        for inc in doc.get("include") or ():
            if isinstance(inc, str) and inc in by_name:
                merged.update(_rec(inc))
        parent = doc.get("inherits")
        if isinstance(parent, str) and parent:
            merged.update(_rec(parent))
        merged.update(doc)
        return merged

    return _rec(preset_name)


def load_bambu_preset_chain(sys_dir, kind, preset_name):
    """Resolve and merge a BambuStudio system JSON inheritance chain stripping preset metadata."""
    merged = resolve_bambu_preset_raw(sys_dir, kind, preset_name)
    for meta_k in _PRESET_META_KEYS:
        merged.pop(meta_k, None)
    return merged


def _resolve_clean_preset(kind, preset_name, app_path=None):
    bbl_root = bambu_system_profile_dir(app_path=app_path)
    if not bbl_root or not preset_name:
        return {}
    merged = resolve_bambu_preset_raw(bbl_root, kind, preset_name)
    if not merged:
        return {}
    return {k: v for k, v in merged.items() if k not in _SKIP_EXTRA_KEYS}


def resolve_process_preset(preset_name, app_path=None):
    """Resolve full inherited key->value defaults for a named Bambu Studio process preset."""
    return _resolve_clean_preset("process", preset_name, app_path=app_path)


def resolve_filament_preset(preset_name, app_path=None, printer_model=None):
    """Resolve full inherited key->value defaults for a named Bambu Studio filament preset."""
    bbl_root = bambu_system_profile_dir(app_path=app_path)
    if not bbl_root or not preset_name:
        return {}
    pname = str(preset_name).strip()
    idx = index_bambu_presets(bbl_root, "filament")
    matched = None
    if pname in idx:
        matched = pname
    else:
        base = re.sub(r"\s*@BBL\b.*$", "", pname).strip()
        if printer_model:
            model_u = printer_specs.normalize_printer_model(printer_model)
            ftag = printer_specs.filament_preset_tag_for_model(model_u) if model_u else None
            if ftag:
                cand = "%s @BBL %s" % (base, ftag)
                if cand in idx:
                    matched = cand
        if matched is None and ("%s @base" % base) in idx:
            matched = "%s @base" % base
        if matched is None:
            for nm in sorted(idx.keys()):
                if nm.startswith(base + " @BBL"):
                    matched = nm
                    break
    if not matched:
        return {}
    merged = resolve_bambu_preset_raw(bbl_root, "filament", matched)
    return {k: v for k, v in merged.items() if k not in _SKIP_EXTRA_KEYS}


def resolve_machine_preset(preset_name, app_path=None):
    """Resolve full inherited key->value defaults for a named Bambu Studio machine preset."""
    bbl_root = bambu_system_profile_dir(app_path=app_path)
    if not bbl_root or not preset_name:
        return {}
    pname = str(preset_name).strip()
    idx = index_bambu_presets(bbl_root, "machine")
    matched = pname if pname in idx else None
    if matched is None:
        model_u = printer_specs.normalize_printer_model(pname)
        if model_u:
            prefix = printer_specs.slicer_machine_name_for_model(model_u)
            if prefix:
                cand = "%s 0.4 nozzle" % prefix
                if cand in idx:
                    matched = cand
    if not matched:
        return {}
    merged = resolve_bambu_preset_raw(bbl_root, "machine", matched)
    return {k: v for k, v in merged.items() if k not in _SKIP_EXTRA_KEYS}
