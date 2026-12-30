"""4-tier Bambu Studio slicer settings cascade, validation, and preset switching.

Extracted from `workspace/plate_ops.py` so `PlateWorkingSession` stays focused on
3MF plate geometry/XML lifecycle while all slicer settings semantics (Project ->
Plate -> Object -> Part cascade, fail-closed write validation, `different_settings_to_system`
diff maintenance, and process preset switching) live in one cohesive, acyclic module.
"""
import json
import math
import os

from bambu_core import printer_specs, threemf
from bambu_core.bambu_profiles import BED_TYPES, PROTECTED_HARDWARE_KEYS, _SKIP_EXTRA_KEYS

_SCHEMA_PATH = os.path.join(os.path.dirname(os.path.realpath(__file__)), "slicer_schema.json")
_SCHEMA_TAB_KEYS_CACHE = None


def _schema_tab_keys():
    """Return (filament_keys, printer_keys, process_keys) frozensets from base slicer_schema.json."""
    global _SCHEMA_TAB_KEYS_CACHE
    if _SCHEMA_TAB_KEYS_CACHE is not None:
        return _SCHEMA_TAB_KEYS_CACHE
    fil_k, prn_k, proc_k = set(), set(), set()
    try:
        if os.path.isfile(_SCHEMA_PATH):
            with open(_SCHEMA_PATH, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
            for f in doc.get("fields") or ():
                k = f.get("key")
                tab = f.get("tab")
                if not k:
                    continue
                if tab == "filament":
                    fil_k.add(k)
                elif tab == "printer":
                    prn_k.add(k)
                else:
                    proc_k.add(k)
    except Exception:
        pass
    _SCHEMA_TAB_KEYS_CACHE = (frozenset(fil_k), frozenset(prn_k), frozenset(proc_k))
    return _SCHEMA_TAB_KEYS_CACHE

_CORE_PROCESS_FALLBACK_KEYS = frozenset({
    "curr_bed_type",
    "flush_volumes_matrix",
    "flush_multiplier",
    "print_sequence",
    "spiral_mode",
    "timelapse_type",
    "layer_height",
    "initial_layer_print_height",
    "wall_loops",
    "sparse_infill_density",
    "sparse_infill_pattern",
    "enable_support",
    "support_type",
    "brim_type",
    "brim_width",
    "seam_position",
    "enable_prime_tower",
})

STRUCTURAL_XML_META_KEYS = frozenset({
    "plater_id", "plater_name", "locked", "thumbnail_file", "thumbnail_no_light_file",
    "top_file", "pick_file", "pattern_bbox_file", "name", "extruder", "source_file",
    "source_object_id", "source_volume_id", "source_offset_x", "source_offset_y", "source_offset_z",
    "matrix", "mesh_stat", "bam_origin", "bam_parked", "bam_hidden",
    # Internal Bambu Studio plate-state serialization fields (not user-editable slicer settings)
    "first_layer_print_sequence", "other_layers_print_sequence", "other_layers_print_sequence_nums",
    "filament_map_mode", "filament_maps", "filament_volume_maps", "gcode_file",
})

PROTECTED_MACHINE_KEYS = PROTECTED_HARDWARE_KEYS


def _is_bed_temp_key(key):
    return ("_plate_temp" in key or key.startswith("bed_temperature")) and key != "bed_temperature_formula"


def _coerce_scalar_str(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v)


def _normalize_setting_val(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, list):
        return [_coerce_scalar_str(x) for x in v]
    return v


def validate_slicer_setting_write(key, value, scope, printer_model=None):
    """Fail-closed validation before mutating XML or project_settings.config."""
    if scope in ("plate", "object", "part") and key in STRUCTURAL_XML_META_KEYS:
        raise ValueError("cannot modify structural metadata key %r at %s scope" % (key, scope))
    if key in PROTECTED_MACHINE_KEYS or key in _SKIP_EXTRA_KEYS:
        raise ValueError("cannot modify protected/internal key %r" % (key,))
    if value is None:
        return
    if key == "curr_bed_type":
        if value not in BED_TYPES:
            raise ValueError("unsupported bed_type: %r" % (value,))
        return
    caps = None
    if printer_model:
        model_u = printer_specs.normalize_printer_model(printer_model)
        caps = printer_specs.PRINTER_MODEL_CAPABILITIES.get(model_u) if model_u else None
    max_temp = None
    if key.startswith("nozzle_temperature"):
        max_temp = float(caps["max_nozzle_temp_c"]) if (caps and caps.get("max_nozzle_temp_c") is not None) else 380.0
    elif _is_bed_temp_key(key):
        max_temp = float(caps["max_bed_temp_c"]) if (caps and caps.get("max_bed_temp_c") is not None) else 150.0
    elif key.startswith("chamber_temperature"):
        if caps is not None:
            max_temp = float(caps.get("chamber_temp_max_c") or 0)
        else:
            max_temp = 100.0
    if max_temp is not None:
        items = value if isinstance(value, (list, tuple)) else [value]
        if not items:
            raise ValueError("%s cannot be empty" % key)
        for item in items:
            if isinstance(item, bool):
                raise ValueError("%s temperature value must be numeric: %r" % (key, item))
            try:
                num = float(str(item).strip())
            except (TypeError, ValueError):
                raise ValueError("%s temperature value must be numeric: %r" % (key, item))
            if not math.isfinite(num) or num < 0 or num > max_temp:
                raise ValueError("%s temperature %r out of safe range [0, %d]C" % (key, item, int(max_temp)))


def find_scope_el(ms_root, scope, plate_num=1, object_id=None, part_id=None):
    """Locate the target `<plate>`, `<object>`, or `<part>` element in model_settings.config."""
    if ms_root is None:
        raise ValueError("Metadata/model_settings.config missing")
    if scope == "plate":
        for i, pl in enumerate(ms_root.findall("plate"), 1):
            if int(threemf.get_meta(pl, "plater_id", i)) == int(plate_num):
                return pl
        raise ValueError("plate %s not found in model_settings.config" % plate_num)
    oid = str(object_id or "").strip()
    if not oid:
        raise ValueError("object_id is required for scope %r" % scope)
    obj_el = next((o for o in ms_root.findall("object") if str(o.get("id") or "") == oid), None)
    if obj_el is None:
        raise ValueError("object %r not found in model_settings.config" % oid)
    if scope == "object":
        return obj_el
    if scope == "part":
        spid = str(part_id or "").strip()
        if not spid:
            raise ValueError("part_id is required for scope 'part'")
        pt_el = next((pt for pt in obj_el.findall("part") if str(pt.get("id") or "") == spid), None)
        if pt_el is None:
            raise ValueError("part %r not found on object %r" % (spid, oid))
        return pt_el
    raise ValueError("unsupported settings scope: %r" % scope)


def extract_xml_settings(el):
    """Extract non-structural `<metadata key=... value=.../>` overrides from an XML element."""
    out = {}
    if el is None:
        return out
    for m in el.findall("metadata"):
        k = m.get("key")
        if k and k not in STRUCTURAL_XML_META_KEYS:
            out[k] = m.get("value")
    return out


def _scalars_equal(a, b):
    """Compare two scalar setting strings semantically ('1' == '1.0', '100%' == '100', '0%' == '0.0')."""
    sa = "" if a is None else str(a).strip()
    sb = "" if b is None else str(b).strip()
    if sa == sb:
        return True
    na = sa[:-1].strip() if sa.endswith("%") else sa
    nb = sb[:-1].strip() if sb.endswith("%") else sb
    if na and nb:
        try:
            fa, fb = float(na), float(nb)
            if math.isfinite(fa) and math.isfinite(fb):
                return math.isclose(fa, fb, rel_tol=1e-9, abs_tol=1e-9)
        except ValueError:
            pass
    return False


def norm_setting_values_equal(a, b):
    """Compare two slicer setting values, treating scalar vs uniform list and '1' vs '1.0' / '100%' vs '100' as equal."""
    if a == b:
        return True
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False
        return all(_scalars_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, list) and not isinstance(b, list):
        return bool(a) and all(_scalars_equal(x, b) for x in a)
    if isinstance(b, list) and not isinstance(a, list):
        return bool(b) and all(_scalars_equal(x, a) for x in b)
    return _scalars_equal(a, b)


def filament_slot_slice(raw_val, slot_idx, n_fils, k_var=1):
    """Extract a filament slot's full variant slice (length k_var when variant-expanded)."""
    if isinstance(raw_val, list):
        if k_var > 1 and n_fils > 0 and len(raw_val) == n_fils * k_var:
            return [str(x) for x in raw_val[slot_idx * k_var : (slot_idx + 1) * k_var]]
        if slot_idx < len(raw_val):
            return [str(raw_val[slot_idx])]
        return [str(raw_val[0])] if raw_val else [""]
    return ["" if raw_val is None else str(raw_val)]


def filament_slot_values_equal(slot_slice, preset_val):
    """Compare a filament slot's variant slice against a preset default (variant- and numeric-aware)."""
    if isinstance(preset_val, list):
        pv = [str(x) for x in preset_val]
        if len(slot_slice) == len(pv):
            return all(_scalars_equal(x, y) for x, y in zip(slot_slice, pv))
        if len(slot_slice) == 1:
            return bool(pv) and _scalars_equal(slot_slice[0], pv[0])
        if len(pv) == 1:
            return bool(slot_slice) and all(_scalars_equal(x, pv[0]) for x in slot_slice)
        if len(pv) >= len(slot_slice):
            return all(_scalars_equal(x, y) for x, y in zip(slot_slice, pv[:len(slot_slice)]))
        return False
    ps = "" if preset_val is None else str(preset_val)
    return bool(slot_slice) and all(_scalars_equal(x, ps) for x in slot_slice)


def filament_slot_value(raw_val, slot_idx, n_fils, k_var=1):
    if isinstance(raw_val, list):
        if k_var > 1 and n_fils > 0 and len(raw_val) == n_fils * k_var:
            return raw_val[slot_idx * k_var]
        if slot_idx < len(raw_val):
            return raw_val[slot_idx]
        return raw_val[0] if raw_val else ""
    return raw_val


def first_scalar(val):
    if isinstance(val, list):
        return str(val[0]) if val else ""
    return "" if val is None else str(val)


def detect_filament_variant_factor(cfg, n_fils):
    fsi = cfg.get("filament_self_index")
    if n_fils > 0 and isinstance(fsi, list) and len(fsi) > n_fils and (len(fsi) % n_fils) == 0:
        return len(fsi) // n_fils
    return 1


def get_slicer_settings(session, query=None, keys=None, object_id=None, scope=None, plate_num=1, part_id=None):
    """Read slicer settings at project, plate, object, or part scope."""
    _, _, _, ms_root, cfg = session._read_xml_state()
    cfg = cfg if isinstance(cfg, dict) else {}
    eff_scope = str(scope or "").strip().lower()
    if not eff_scope:
        if object_id is not None and str(object_id).strip():
            eff_scope = "part" if (part_id is not None and str(part_id).strip()) else "object"
        else:
            eff_scope = "project"

    if eff_scope in ("plate", "object", "part"):
        el = find_scope_el(ms_root, eff_scope, plate_num=plate_num, object_id=object_id, part_id=part_id)
        src = extract_xml_settings(el)
    elif eff_scope == "project":
        src = cfg
    else:
        raise ValueError("unsupported settings scope: %r" % eff_scope)

    out = {}
    key_set = set(str(k) for k in keys) if keys else None
    q_low = str(query or "").strip().lower()
    for k, v in sorted(src.items()):
        if key_set is not None and k not in key_set:
            continue
        if q_low and q_low not in k.lower():
            continue
        out[k] = v
    return {
        "ok": True,
        "scope": eff_scope,
        "plate_num": int(plate_num) if eff_scope == "plate" else None,
        "object_id": str(object_id) if object_id is not None else None,
        "part_id": str(part_id) if part_id is not None else None,
        "count": len(out),
        "total_keys": len(src),
        "settings": out,
    }


def get_effective_slicer_state(
    session,
    plate_num=1,
    object_id=None,
    part_id=None,
    preset_defaults=None,
    filament_defaults=None,
    machine_defaults=None,
    schema_defaults=None,
):
    """Return full 4-tier cascade (Preset -> Project -> Plate -> Object -> Part), diffs, and child overrides."""
    _, _, _, ms_root, cfg = session._read_xml_state()
    cfg = dict(cfg) if isinstance(cfg, dict) else {}
    pdefs = dict(preset_defaults) if isinstance(preset_defaults, dict) else {}
    fdefs = [dict(d) if isinstance(d, dict) else {} for d in (filament_defaults or ())]
    mdefs = dict(machine_defaults) if isinstance(machine_defaults, dict) else {}
    sdefs = {
        k: v for k, v in (schema_defaults.items() if isinstance(schema_defaults, dict) else ())
        if k not in _CORE_PROCESS_FALLBACK_KEYS
    }

    # Build filament slot descriptors for per-filament & flush matrix editors
    fcols = cfg.get("filament_colour") if isinstance(cfg.get("filament_colour"), list) else []
    ftypes = cfg.get("filament_type") if isinstance(cfg.get("filament_type"), list) else []
    fids = cfg.get("filament_settings_id") if isinstance(cfg.get("filament_settings_id"), list) else []
    n_fil = max(len(fcols), len(ftypes), len(fids), len(fdefs), 1)
    k_var = detect_filament_variant_factor(cfg, len(fids) or len(fcols) or len(fdefs))

    # Merge effective defaults for UI display (schema probed -> machine -> filament per-slot -> process)
    combined_defaults = dict(sdefs)
    combined_defaults.update(mdefs)
    fil_keys = set()
    for fd in fdefs:
        fil_keys.update(fd.keys())
    for fk in fil_keys:
        if fk in pdefs:
            continue
        slot_vals = []
        for idx in range(len(fdefs)):
            if fk in fdefs[idx]:
                slot_vals.append(first_scalar(fdefs[idx][fk]))
            elif slot_vals:
                slot_vals.append(slot_vals[0])
            else:
                slot_vals.append("")
        if slot_vals:
            combined_defaults[fk] = slot_vals
    combined_defaults.update(pdefs)

    # Project-level modified keys (diff against process/filament/machine/probed defaults union different_settings_to_system)
    diff_list = cfg.get("different_settings_to_system")
    diff_set = set()
    if isinstance(diff_list, list):
        for entry in diff_list:
            if isinstance(entry, str):
                for tok in entry.split(";"):
                    ts = tok.strip()
                    if ts:
                        diff_set.add(ts)
    for k, dv in pdefs.items():
        if k in cfg and not norm_setting_values_equal(cfg[k], dv):
            diff_set.add(k)
    for k, dv in sdefs.items():
        if k in cfg and k not in pdefs and k not in mdefs and k not in fil_keys and not norm_setting_values_equal(cfg[k], dv):
            diff_set.add(k)
    for k, dv in mdefs.items():
        if k in cfg and k not in pdefs and not norm_setting_values_equal(cfg[k], dv):
            diff_set.add(k)
    for idx, fd in enumerate(fdefs):
        for k, dv in fd.items():
            if k in cfg and k not in pdefs and k not in mdefs:
                ss = filament_slot_slice(cfg[k], idx, max(len(fdefs), len(fids), 1), k_var=k_var)
                if not filament_slot_values_equal(ss, dv):
                    diff_set.add(k)
    diff_set.difference_update(_SKIP_EXTRA_KEYS)

    plate_ov = {}
    obj_ov = {}
    part_ov = {}
    child_overrides = {}  # key -> list of child override descriptors

    if ms_root is not None:
        for i, pl in enumerate(ms_root.findall("plate"), 1):
            pnum = int(threemf.get_meta(pl, "plater_id", i))
            pm = extract_xml_settings(pl)
            if pnum == int(plate_num):
                plate_ov = pm
            pname = threemf.get_meta(pl, "plater_name") or ("Plate %d" % pnum)
            for k, v in pm.items():
                child_overrides.setdefault(k, []).append({
                    "scope": "plate", "plate_num": pnum, "name": pname, "value": v,
                })

        for obj_el in ms_root.findall("object"):
            oid = str(obj_el.get("id") or "")
            oname = threemf.get_meta(obj_el, "name") or ("Object %s" % oid)
            om = extract_xml_settings(obj_el)
            if object_id is not None and str(object_id) == oid:
                obj_ov = om
            for k, v in om.items():
                child_overrides.setdefault(k, []).append({
                    "scope": "object", "object_id": oid, "name": oname, "value": v,
                })
            for pt_el in obj_el.findall("part"):
                spid = str(pt_el.get("id") or "")
                ptname = threemf.get_meta(pt_el, "name") or ("%s / Part %s" % (oname, spid))
                ptm = extract_xml_settings(pt_el)
                if object_id is not None and str(object_id) == oid and part_id is not None and str(part_id) == spid:
                    part_ov = ptm
                for k, v in ptm.items():
                    child_overrides.setdefault(k, []).append({
                        "scope": "part", "object_id": oid, "part_id": spid, "name": ptname, "value": v,
                    })

    filaments_info = []
    for idx in range(n_fil):
        filaments_info.append({
            "index": idx,
            "slot_num": idx + 1,
            "color": (fcols[idx] if idx < len(fcols) else "#888888") or "#888888",
            "type": (ftypes[idx] if idx < len(ftypes) else "PLA") or "PLA",
            "name": (fids[idx] if idx < len(fids) else ("Filament %d" % (idx + 1))) or ("Filament %d" % (idx + 1)),
        })

    return {
        "ok": True,
        "preset_id": str(cfg.get("print_settings_id") or ""),
        "printer_settings_id": str(cfg.get("printer_settings_id") or ""),
        "preset_defaults": combined_defaults,
        "project": cfg,
        "project_modified": sorted(diff_set),
        "plate_num": int(plate_num),
        "plate": plate_ov,
        "object_id": str(object_id) if object_id is not None else None,
        "object": obj_ov,
        "part_id": str(part_id) if part_id is not None else None,
        "part": part_ov,
        "child_overrides": child_overrides,
        "filaments": filaments_info,
    }


def _classify_project_key(ks, pdefs, fil_key_set, mdefs):
    if ks in pdefs:
        return "process"
    if ks in fil_key_set:
        return "filament"
    if ks in mdefs:
        return "machine"
    schema_fil, schema_prn, _ = _schema_tab_keys()
    if ks in schema_fil:
        return "filament"
    if ks in schema_prn:
        return "machine"
    if (ks.startswith("filament_") or ks.startswith("nozzle_temperature")
            or _is_bed_temp_key(ks)
            or ks.startswith("fan_") or ks.startswith("chamber_temperature")):
        return "filament"
    if ks.startswith(("machine_", "retract", "z_hop", "nozzle_", "deretract", "wipe")):
        return "machine"
    return "process"


def update_slicer_settings(
    session,
    settings,
    object_id=None,
    scope=None,
    plate_num=1,
    part_id=None,
    preset_defaults=None,
    filament_defaults=None,
    machine_defaults=None,
    schema_defaults=None,
    printer_model=None,
    defer_disk=True,
):
    """Patch slicer settings at project, plate, object, or part scope with Undo/Redo & diff tracking."""
    if not isinstance(settings, dict) or not settings:
        raise ValueError("settings must be a non-empty JSON object")
    _, _, _, ms_root, cfg = session._read_xml_state()
    cfg = dict(cfg) if isinstance(cfg, dict) else {}
    plate_nums = (
        [int(threemf.get_meta(pl, "plater_id", i)) for i, pl in enumerate(ms_root.findall("plate"), 1)]
        if ms_root is not None else []
    )

    eff_scope = str(scope or "").strip().lower()
    if not eff_scope:
        if object_id is not None and str(object_id).strip():
            eff_scope = "part" if (part_id is not None and str(part_id).strip()) else "object"
        else:
            eff_scope = "project"

    if eff_scope not in ("project", "plate", "object", "part"):
        raise ValueError("unsupported settings scope: %r" % eff_scope)

    # Fail-closed validation across ALL keys before mutating XML or project config
    settings = dict(settings)
    # Bambu Studio 2.9+ ignores process-level `seam_slope_type` unless `override_filament_scarf_seam_setting` is 1.
    if (
        eff_scope == "project"
        and "seam_slope_type" in settings
        and "override_filament_scarf_seam_setting" not in settings
        and settings["seam_slope_type"] not in (None, "", "none")
    ):
        settings["override_filament_scarf_seam_setting"] = "1"
    for k, v in settings.items():
        ks = str(k).strip()
        if not ks:
            continue
        validate_slicer_setting_write(ks, v, eff_scope, printer_model=printer_model)

    if eff_scope in ("plate", "object", "part"):
        el = find_scope_el(ms_root, eff_scope, plate_num=plate_num, object_id=object_id, part_id=part_id)
        updated_keys = []
        for k, v in settings.items():
            ks = str(k).strip()
            if not ks:
                continue
            if v is None:
                threemf.del_meta(el, ks)
            else:
                threemf.set_meta(el, ks, _coerce_scalar_str(v))
            updated_keys.append(ks)
        inv_plates = [int(plate_num)] if eff_scope == "plate" else (plate_nums or None)
        rev = session._commit_xml(
            "Update %s settings (%d)" % (eff_scope, len(updated_keys)),
            ms_root=ms_root,
            invalidate_plates=inv_plates,
            defer_disk=defer_disk,
            structural=False,
        )
        session.attach_top_undo_meta({"settings_only": True})
        return {
            "ok": True,
            "scope": eff_scope,
            "plate_num": int(plate_num) if eff_scope == "plate" else None,
            "object_id": str(object_id) if object_id is not None else None,
            "part_id": str(part_id) if part_id is not None else None,
            "updated_keys": updated_keys,
            "revision": rev,
        }

    pdefs = dict(preset_defaults) if isinstance(preset_defaults, dict) else {}
    fdefs = [dict(d) if isinstance(d, dict) else {} for d in (filament_defaults or ())]
    mdefs = dict(machine_defaults) if isinstance(machine_defaults, dict) else {}
    sdefs = {
        k: v for k, v in (schema_defaults.items() if isinstance(schema_defaults, dict) else ())
        if k not in _CORE_PROCESS_FALLBACK_KEYS
    }
    fids = cfg.get("filament_settings_id") if isinstance(cfg.get("filament_settings_id"), list) else []
    fcols = cfg.get("filament_colour") if isinstance(cfg.get("filament_colour"), list) else []
    n_fils = max(len(fids), len(fcols), len(fdefs))
    k_var = detect_filament_variant_factor(cfg, n_fils)

    fil_key_set = set()
    for fd in fdefs:
        fil_key_set.update(fd.keys())

    # different_settings_to_system layout: [process_diffs, fil_0_diffs, ..., fil_N-1_diffs, machine_diffs]
    raw_diffs = list(cfg.get("different_settings_to_system") or [])
    need_len = max(len(raw_diffs), 2 + n_fils if (n_fils > 0 or mdefs) else 1)
    while len(raw_diffs) < need_len:
        raw_diffs.append("")
    diff_sets = [
        {x.strip() for x in str(entry or "").split(";") if x.strip()}
        for entry in raw_diffs
    ]
    mach_slot = len(diff_sets) - 1

    updated_keys = []
    schema_fil, schema_prn, schema_proc = _schema_tab_keys()
    for k, v in settings.items():
        ks = str(k).strip()
        if not ks:
            continue
        cat = _classify_project_key(ks, pdefs, fil_key_set, mdefs)
        existing = cfg.get(ks)
        if v is None:
            preserve_diff_slots = set()
            # Reset restores true preset default (or C++-probed schema default / clean removal for C++-only process keys)
            # and NEVER deletes filament/machine keys or core process keys when presets are unresolved.
            if cat == "process" and ks in pdefs:
                dv = pdefs[ks]
                if isinstance(existing, list) and existing and not isinstance(dv, list):
                    cfg[ks] = [str(dv)] * len(existing)
                else:
                    cfg[ks] = list(dv) if isinstance(dv, list) else dv
            elif cat == "process" and ks in sdefs and ks not in _CORE_PROCESS_FALLBACK_KEYS:
                dv = sdefs[ks]
                if isinstance(existing, list) and not isinstance(dv, list):
                    # Never broadcast a scalar/comma-joined probe string across an existing list
                    preserve_diff_slots.add(0)
                else:
                    cfg[ks] = list(dv) if isinstance(dv, list) else dv
            elif (
                cat == "process"
                and ks not in schema_fil
                and ks not in schema_prn
                and ks not in _CORE_PROCESS_FALLBACK_KEYS
                and (bool(pdefs) or ks not in schema_proc)
            ):
                cfg.pop(ks, None)
            elif cat == "process":
                preserve_diff_slots.add(0)
            elif cat == "filament" and ks in fil_key_set:
                restored = []
                slot_count = max(n_fils, len(fdefs), 1)
                use_kvar = k_var if (isinstance(existing, list) and k_var > 1 and len(existing) == slot_count * k_var) else 1
                for idx in range(slot_count):
                    fd = fdefs[idx] if idx < len(fdefs) else {}
                    if ks in fd:
                        dv = fd[ks]
                        if use_kvar > 1:
                            vals_i = [str(x) for x in dv] if isinstance(dv, list) else [str(dv)]
                            while len(vals_i) < use_kvar:
                                vals_i.append(vals_i[-1] if vals_i else "")
                            restored.extend(vals_i[:use_kvar])
                        else:
                            restored.append(first_scalar(dv))
                    else:
                        preserve_diff_slots.add(1 + idx)
                        if isinstance(existing, list):
                            if use_kvar > 1:
                                start = idx * use_kvar
                                end = start + use_kvar
                                if end <= len(existing):
                                    restored.extend(str(x) for x in existing[start:end])
                                elif start < len(existing):
                                    tail = [str(x) for x in existing[start:]]
                                    while len(tail) < use_kvar:
                                        tail.append(tail[-1] if tail else "")
                                    restored.extend(tail)
                                elif existing:
                                    restored.extend([str(existing[-1])] * use_kvar)
                            elif idx < len(existing):
                                restored.append(str(existing[idx]))
                            elif existing:
                                restored.append(str(existing[-1]))
                if restored:
                    cfg[ks] = restored
            elif cat == "filament":
                preserve_diff_slots.add(0)
                for idx in range(max(n_fils, len(fdefs), 1)):
                    if (1 + idx) < len(diff_sets):
                        preserve_diff_slots.add(1 + idx)
            elif cat == "machine" and ks in mdefs:
                dv = mdefs[ks]
                if isinstance(dv, list):
                    if isinstance(existing, list) and existing:
                        n_ext = len(existing)
                        vals_m = [str(x) for x in dv]
                        while len(vals_m) < n_ext:
                            vals_m.append(vals_m[-1] if vals_m else "")
                        cfg[ks] = vals_m[:n_ext]
                    else:
                        cfg[ks] = list(dv)
                else:
                    cfg[ks] = dv
            elif cat == "machine":
                preserve_diff_slots.add(0)
                preserve_diff_slots.add(mach_slot)
            for di, ds in enumerate(diff_sets):
                if di not in preserve_diff_slots:
                    ds.discard(ks)
        else:
            nv = _normalize_setting_val(v)
            # Preserve Bambu 2.9 list shape and variant-expanded array lengths when updating keys
            if not isinstance(nv, list) and isinstance(existing, list) and existing:
                written = [_coerce_scalar_str(nv)] * len(existing)
            elif not isinstance(nv, list) and cat == "process" and isinstance(pdefs.get(ks), list) and pdefs[ks]:
                written = [_coerce_scalar_str(nv)] * len(pdefs[ks])
            elif not isinstance(nv, list) and cat == "filament" and any(isinstance(fd.get(ks), list) for fd in fdefs):
                written = [_coerce_scalar_str(nv)] * max(1, n_fils * k_var)
            elif isinstance(nv, list) and cat == "process" and isinstance(existing, list) and len(nv) == 1 and len(existing) > 1:
                written = [_coerce_scalar_str(nv[0])] * len(existing)
            elif isinstance(nv, list) and isinstance(existing, list) and len(nv) > 0 and len(existing) > len(nv):
                if (len(existing) % len(nv)) == 0:
                    stride = len(existing) // len(nv)
                    written = []
                    for item in nv:
                        written.extend([_coerce_scalar_str(item)] * stride)
                else:
                    written = [_coerce_scalar_str(x) for x in nv] + [str(x) for x in existing[len(nv):]]
            else:
                written = [_coerce_scalar_str(x) for x in nv] if isinstance(nv, list) else nv
            cfg[ks] = written

            if cat == "process":
                if ks in pdefs and norm_setting_values_equal(written, pdefs[ks]):
                    diff_sets[0].discard(ks)
                elif ks not in pdefs and ks in sdefs and norm_setting_values_equal(written, sdefs[ks]):
                    diff_sets[0].discard(ks)
                else:
                    diff_sets[0].add(ks)
            elif cat == "filament":
                diff_sets[0].discard(ks)
                slot_count = max(n_fils, 1)
                for idx in range(slot_count):
                    slot_i = 1 + idx
                    if slot_i >= len(diff_sets):
                        break
                    ss = filament_slot_slice(written, idx, slot_count, k_var=k_var)
                    fd = fdefs[idx] if idx < len(fdefs) else {}
                    if ks in fd and filament_slot_values_equal(ss, fd[ks]):
                        diff_sets[slot_i].discard(ks)
                    else:
                        diff_sets[slot_i].add(ks)
            else:
                diff_sets[0].discard(ks)
                if ks in mdefs and norm_setting_values_equal(written, mdefs[ks]):
                    diff_sets[mach_slot].discard(ks)
                else:
                    diff_sets[mach_slot].add(ks)
        updated_keys.append(ks)

    cfg["different_settings_to_system"] = [";".join(sorted(ds)) for ds in diff_sets]

    rev = session._commit_xml(
        "Update slicer settings (%d key%s)" % (len(updated_keys), "" if len(updated_keys) == 1 else "s"),
        cfg=cfg,
        invalidate_plates=plate_nums or None,
        defer_disk=defer_disk,
        structural=False,
    )
    session.attach_top_undo_meta({"settings_only": True})
    return {"ok": True, "scope": "project", "updated_keys": updated_keys, "revision": rev}


def apply_process_preset(
    session,
    preset_name,
    resolved_defaults,
    keep_overrides=True,
    defer_disk=True,
    schema_defaults=None,
):
    """Switch the project's base process preset while optionally preserving modified keys."""
    if not preset_name or not isinstance(resolved_defaults, dict) or not resolved_defaults:
        raise ValueError("preset_name and non-empty resolved_defaults are required")
    _, _, _, ms_root, cfg = session._read_xml_state()
    cfg = dict(cfg) if isinstance(cfg, dict) else {}
    sdefs = {
        k: v for k, v in (schema_defaults.items() if isinstance(schema_defaults, dict) else ())
        if k not in _CORE_PROCESS_FALLBACK_KEYS
    }
    plate_nums = (
        [int(threemf.get_meta(pl, "plater_id", i)) for i, pl in enumerate(ms_root.findall("plate"), 1)]
        if ms_root is not None else []
    )

    diff_list = list(cfg.get("different_settings_to_system") or [""])
    prev_proc_diffs = {x.strip() for x in str(diff_list[0] or "").split(";") if x.strip()} if diff_list else set()
    kept = set(prev_proc_diffs) if keep_overrides else set()

    applied_count = 0
    for k, v in resolved_defaults.items():
        if keep_overrides and k in kept:
            continue
        existing = cfg.get(k)
        if not isinstance(v, list) and isinstance(existing, list) and existing:
            cfg[k] = [_coerce_scalar_str(v)] * len(existing)
        elif isinstance(v, list):
            cfg[k] = list(v)
        else:
            cfg[k] = v
        applied_count += 1

    if not keep_overrides:
        # Also restore or cleanly remove C++-probed process keys (e.g. zaa_enabled, conformal_infill)
        # that are absent from JSON presets so Cancel / fresh preset switch never leaves them stuck active.
        extra_proc_keys = set(prev_proc_diffs) | {k for k in sdefs if k in cfg}
        for k in sorted(extra_proc_keys):
            if k in resolved_defaults or k in _SKIP_EXTRA_KEYS or k in PROTECTED_MACHINE_KEYS or k in _CORE_PROCESS_FALLBACK_KEYS:
                continue
            if _classify_project_key(k, resolved_defaults, set(), {}) != "process":
                continue
            if k in sdefs:
                dv = sdefs[k]
                existing = cfg.get(k)
                if isinstance(existing, list) and not isinstance(dv, list):
                    # Never broadcast a scalar/comma-joined probe string across an existing list
                    continue
                elif isinstance(dv, list):
                    cfg[k] = list(dv)
                else:
                    cfg[k] = dv
                applied_count += 1
            elif k in cfg:
                cfg.pop(k, None)
                applied_count += 1

    cfg["print_settings_id"] = str(preset_name)
    if not keep_overrides:
        diff_list[0] = ""
    else:
        # Drop any kept key that now matches the new preset or probed schema default
        diff_list[0] = ";".join(
            sorted(
                k for k in kept
                if not (
                    (k in resolved_defaults and norm_setting_values_equal(cfg.get(k), resolved_defaults[k]))
                    or (k not in resolved_defaults and k in sdefs and norm_setting_values_equal(cfg.get(k), sdefs[k]))
                )
            )
        )
    cfg["different_settings_to_system"] = diff_list

    rev = session._commit_xml(
        "Switch preset to %s" % preset_name,
        cfg=cfg,
        invalidate_plates=plate_nums or None,
        defer_disk=defer_disk,
        structural=False,
    )
    session.attach_top_undo_meta({"settings_only": True})
    return {
        "ok": True,
        "preset_id": str(preset_name),
        "applied_keys": applied_count,
        "kept_overrides": sorted(kept) if keep_overrides else [],
        "revision": rev,
    }
