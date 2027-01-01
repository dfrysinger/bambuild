"""Pure Bambu Studio system profile discovery, preset inheritance, and canonical bed types.

Zero-dependency leaf module (SSOT) shared across `gui/slicer.py`, `workspace/slicer_catalog.py`,
and `workspace/plate_ops.py`.
"""
import json
import os
import re
import threading

from bambu_core import platform_paths, printer_specs

DEFAULT_APP_PATH = os.environ.get("BSGUI_APP") or platform_paths.default_slicer_app_path("bambu")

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
    # Internal machine identity, compatibility, UI-asset, and hardware-capability metadata (never shown in BS UI)
    "upward_compatible_machine", "family", "machine_tech", "printer_technology", "printer_variant",
    "printer_extruder_id", "printer_extruder_variant", "master_extruder_id", "physical_extruder_map",
    "extruder_max_nozzle_count", "extruder_printable_height", "extruder_type", "extruder_height_gap",
    "default_ams_type", "default_bed_type", "default_materials", "default_nozzle_volume_type",
    "default_print_profile", "not_support_bed_type", "unprintable_filament_types",
    "nozzle_flush_dataset", "nozzle_height", "nozzle_volume",
    "print_extruder_id", "print_extruder_variant",
    "bed_texture", "bottom_texture_end_name", "bottom_texture_rect_longer",
    "bottom_texture_rect_longer_ignore_list", "middle_texture_rect", "image_bed_type",
    "right_icon_offset_bed", "use_double_extruder_default_texture", "use_rect_grid",
    "resource_bind_name", "url",
    "support_air_filtration", "support_chamber_temp_control", "support_cooling_filter",
    "support_fast_purge_mode", "support_object_skip_flush", "support_side_panel_fan",
    "aux_fan_independent_control", "aux_fan_standard_side", "cooling_filter_enabled",
    "fan_direction", "grab_length", "group_algo_with_time", "handle_hotend_as_extruder",
    "head_wrap_detect_zone", "wrapping_exclude_area",
    "hotend_cooling_rate", "hotend_cooling_rate_on_rack", "hotend_heating_rate",
    "machine_bed_mass_Y", "machine_max_force_Y", "machine_max_printed_mass",
    "machine_prepare_compensation_time", "machine_hotend_change_time", "machine_switch_extruder_time",
    "ams_filament_load_time_ams", "ams_filament_load_time_ams_lite", "ams_filament_load_time_n3f_s",
    "ams_filament_unload_time_ams", "ams_filament_unload_time_ams_lite", "ams_filament_unload_time_n3f_s",
    "bed_heat_soak_area", "print_in_clockwise", "farthest_point_timelapse",
    "sync_auxiliary_fan_to_second_fan", "gcode_flavor", "single_extruder_multi_material",
    "enable_pre_heating",
    # Internal filament lookup/calibration/safety constants (never shown in BS Filament UI)
    "filament_adhesiveness_category", "filament_contact_safe", "filament_emission_safe",
    "filament_ingredients_safe", "filament_metal_stickiness", "filament_extruder_compatibility",
    "filament_extruder_id", "filament_extruder_variant", "filament_printable",
    "filament_support_printable", "filament_self_index", "filament_is_support",
    "filament_dev_ams_drying_ams_limitations", "filament_dev_ams_drying_heat_distortion_temperature",
    "filament_dev_drying_cooling_temperature", "filament_dev_drying_softening_temperature",
    "fins_extrude_safe_temp", "filament_prime_tower_speed_factor_curve",
    "counter_coef_1", "counter_coef_2", "counter_coef_3", "counter_limit_max", "counter_limit_min",
    "hole_coef_1", "hole_coef_2", "hole_coef_3", "hole_limit_max", "hole_limit_min",
    "volumetric_speed_coefficients", "impact_strength_z", "diameter_limit", "chamber_temperatures",
    # Internal plate-state XML serialization keys (not slicer settings)
    "first_layer_print_sequence", "other_layers_print_sequence", "other_layers_print_sequence_nums",
    "filament_map_mode", "filament_maps", "filament_volume_maps", "gcode_file",
    # Internal .3mf project-level extruder/bed/filament-map serialization fields (not UI settings)
    "bed_custom_model", "bed_custom_texture", "default_filament_colour",
    "extruder_ams_count", "extruder_nozzle_count", "extruder_nozzle_diameter",
    "extruder_nozzle_slot", "extruder_nozzle_stats", "extruder_nozzle_volume_type",
    "filament_diameter_map", "filament_map_2", "filament_is_mixed",
    "filament_mixed_components", "filament_mixed_gradient",
    "filament_mixed_gradient_curve", "filament_mixed_gradient_per_part",
    "filament_mixed_gradient_range", "filament_mixed_sublayer_ratios",
    "enable_filament_dynamic_map",
    # Internal C++ ConfigBlock serialization / host / clearance / drying-limit keys (not slicer UI settings)
    "inherits_group", "filament_nozzle_map", "filament_volume_map", "extruder_nozzle_stats_new",
    "filament_colour_type", "compatible_machine_expression_group", "compatible_process_expression_group",
    "has_scarf_joint_seam", "flush_volumes_vector", "has_filament_switcher",
    "filament_dev_ams_drying_temperature", "filament_dev_ams_drying_time",
    "filament_dev_chamber_drying_bed_temperature", "filament_dev_chamber_drying_time",
    "extruder_clearance_max_radius", "extruder_clearance_height_to_lid",
    "extruder_clearance_height_to_rod", "extruder_clearance_radius",
    "host_type", "print_host", "print_host_webui", "printhost_apikey", "printhost_cafile",
    "printhost_client_cert", "printhost_password", "printhost_port",
    "printhost_ssl_ignore_revoke", "printhost_user", "thumbnails_format",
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
        cands_explicit = [
            app_path if (os.path.isdir(app_path) and os.path.isdir(os.path.join(app_path, "process"))) else None,
            os.path.join(app_path, "Contents", "Resources", "profiles", "BBL"),
            os.path.join(app_path, "resources", "profiles", "BBL"),
            os.path.join(app_path, "profiles", "BBL"),
        ]
        for c in cands_explicit:
            if c and os.path.isdir(c):
                return c
        return None
    ap = os.environ.get("BSGUI_APP") or DEFAULT_APP_PATH
    ap_dir = os.path.dirname(ap) if (ap and os.path.isfile(ap)) else ap
    cands = [
        os.path.join(platform_paths.bambu_studio_user_data_dir(), "system", "BBL"),
        os.path.join(os.path.expanduser("~"), "Library", "Application Support", "BambuStudio", "system", "BBL"),
        os.path.join(os.path.expanduser("~"), ".config", "BambuStudio", "system", "BBL"),
        *(os.path.join(d, "system", "BBL") for d in platform_paths.linux_flatpak_slicer_config_dirs()),
        os.path.join(ap, "Contents", "Resources", "profiles", "BBL"),
        os.path.join(ap_dir, "resources", "profiles", "BBL"),
        os.path.join(os.path.dirname(ap_dir), "share", "bambu-studio", "resources", "profiles", "BBL"),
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
        parent = doc.get("inherits")
        if isinstance(parent, str) and parent:
            merged.update(_rec(parent))
        for inc in doc.get("include") or ():
            if isinstance(inc, str) and inc in by_name:
                merged.update(_rec(inc))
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
