"""Declarative G-code signal extractor & semantic effect contracts for slicer verification.

Extracts universal signal classes from any Bambu Studio / OrcaSlicer / custom-fork `.gcode.3mf`
using BamBuild's own `gcode_inspect.parser` plus a lightweight raw-opcode pass, so Tier 2
semantic contracts and Tier 3 buffer fidelity checks share one SSOT.
"""
import math
import re
import zipfile
from collections import Counter

from gcode_inspect import parser as gc_parser, view as gc_view

_FEAT_KNOWN = frozenset(gc_view.FEATURE_COLORS.keys()) | {"", "Custom"}


def _read_plate_gcode(path, plate_num=1):
    """Read raw plate_N.gcode text from a .gcode.3mf archive or raw .gcode file."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path, "r") as zf:
            want = "Metadata/plate_%d.gcode" % int(plate_num or 1)
            if want in zf.namelist():
                return zf.read(want).decode("utf-8", errors="ignore")
            for n in sorted(zf.namelist()):
                if n.endswith(".gcode"):
                    return zf.read(n).decode("utf-8", errors="ignore")
        return ""
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        return fh.read()


def extract_gcode_signals(path, plate_num=1):
    """Parse a sliced .gcode.3mf and return normalized signal telemetry for contract diffing."""
    parsed = gc_parser.parse(path, plate=plate_num)
    raw = _read_plate_gcode(path, plate_num=plate_num)

    feat_counts = Counter()
    unknown_feats = Counter()
    total_segs = 0
    nonplanar_segs = 0
    max_abs_dz = 0.0
    ztops = set()
    widths = []
    speeds = []
    outer_wall_speeds = []
    flows = []
    min_x = min_y = 1e9
    max_x = max_y = -1e9
    layer_z_list = []
    layer_h_list = []
    model_segs = 0
    outer_wall_segs = 0
    inner_wall_segs = 0
    infill_segs = 0
    top_surf_segs = 0
    support_segs = 0
    brim_skirt_segs = 0
    ironing_segs = 0
    prime_tower_segs = 0
    bridge_segs = 0
    overhang_segs = 0

    layers_map = parsed.get("layers") or {}
    for lnum in sorted(layers_map.keys()):
        lay = layers_map[lnum]
        layer_z_list.append(round(float(lay.get("z") or 0.0), 4))
        layer_h_list.append(round(float(lay.get("h") or 0.2), 4))
        for s in (lay.get("segs") or ()):
            total_segs += 1
            feat = s[gc_parser.SEG_FEAT] or ""
            feat_counts[feat] += 1
            if feat not in _FEAT_KNOWN:
                unknown_feats[feat] += 1
            if feat not in gc_parser.NON_MODEL_FEATURES:
                model_segs += 1
            if feat == "Outer wall":
                outer_wall_segs += 1
            elif feat == "Inner wall":
                inner_wall_segs += 1
            elif "infill" in feat.lower():
                infill_segs += 1
            elif feat == "Top surface":
                top_surf_segs += 1
            elif feat in gc_parser.SUPPORT_FEATURES:
                support_segs += 1
            elif feat in ("Brim", "Skirt"):
                brim_skirt_segs += 1
            elif feat == "Ironing":
                ironing_segs += 1
            elif feat in ("Prime tower", "Wipe tower"):
                prime_tower_segs += 1
            elif feat == "Bridge":
                bridge_segs += 1
            elif feat == "Overhang wall":
                overhang_segs += 1

            x0, y0, x1, y1 = s[gc_parser.SEG_X0], s[gc_parser.SEG_Y0], s[gc_parser.SEG_X1], s[gc_parser.SEG_Y1]
            if feat not in gc_parser.NON_MODEL_FEATURES:
                if x0 < min_x: min_x = x0
                if x1 < min_x: min_x = x1
                if x0 > max_x: max_x = x0
                if x1 > max_x: max_x = x1
                if y0 < min_y: min_y = y0
                if y1 < min_y: min_y = y1
                if y0 > max_y: max_y = y0
                if y1 > max_y: max_y = y1

            dz = abs(float(s[gc_parser.SEG_DZ]))
            if dz > 1e-4:
                nonplanar_segs += 1
                if dz > max_abs_dz:
                    max_abs_dz = dz
            ztops.add(round(float(s[gc_parser.SEG_ZTOP]), 3))
            w = float(s[gc_parser.SEG_W])
            sp = float(s[gc_parser.SEG_SPEED])
            fl = float(s[gc_parser.SEG_FLOW])
            if w > 0:
                widths.append(w)
            if sp > 0:
                speeds.append(sp)
                if feat == "Outer wall":
                    outer_wall_speeds.append(sp)
            if fl > 0:
                flows.append(fl)

    # Lightweight raw G-code opcode & CONFIG_BLOCK pass
    arc_cmds = 0
    nozzle_temps = set()
    bed_temps = set()
    chamber_temps = set()
    fan_pwms = set()
    m204_accels = set()
    retract_lens = []
    z_hops = []
    has_exclude_object = False
    line_numbered_count = 0
    config_block = {}
    raw_feature_comments = Counter()
    in_cb = False
    in_exec = False
    prev_z = None

    for line in raw.splitlines():
        ls = line.strip()
        if not ls:
            continue
        if ls.startswith("; CONFIG_BLOCK_START"):
            in_cb = True
            continue
        if ls.startswith("; CONFIG_BLOCK_END"):
            in_cb = False
            continue
        if in_cb:
            m = re.match(r"^;\s*([a-z][a-z0-9_]*)\s*=\s*(.*)$", ls)
            if m:
                config_block[m.group(1)] = m.group(2).strip()
            continue
        if ls.startswith("; EXECUTABLE_BLOCK_START"):
            in_exec = True
            continue
        if ls.startswith(";"):
            if ls.startswith("; FEATURE:") or ls.startswith("; TYPE:"):
                raw_feature_comments[ls.split(":", 1)[1].strip()] += 1
            continue
        if not in_exec:
            continue
        code = ls.split(";", 1)[0].strip()
        if not code:
            continue
        if re.match(r"^N\d+\s+", code):
            line_numbered_count += 1
            code = re.sub(r"^N\d+\s+", "", code)
        if code.startswith("EXCLUDE_OBJECT"):
            has_exclude_object = True
            continue
        parts = code.split()
        cmd = parts[0].upper()
        if cmd in ("G2", "G3"):
            arc_cmds += 1
        elif cmd in ("M104", "M109"):
            for tok in parts[1:]:
                if tok.startswith("S") and len(tok) > 1:
                    try:
                        v = float(tok[1:])
                        if v > 0:
                            nozzle_temps.add(round(v, 1))
                    except ValueError:
                        pass
        elif cmd in ("M140", "M190"):
            for tok in parts[1:]:
                if tok.startswith("S") and len(tok) > 1:
                    try:
                        v = float(tok[1:])
                        if v > 0:
                            bed_temps.add(round(v, 1))
                    except ValueError:
                        pass
        elif cmd in ("M141", "M191"):
            for tok in parts[1:]:
                if tok.startswith("S") and len(tok) > 1:
                    try:
                        v = float(tok[1:])
                        if v > 0:
                            chamber_temps.add(round(v, 1))
                    except ValueError:
                        pass
        elif cmd == "M106":
            p_ch = 1
            s_val = None
            for tok in parts[1:]:
                if tok.startswith("P") and len(tok) > 1:
                    try:
                        p_ch = int(float(tok[1:]))
                    except ValueError:
                        pass
                elif tok.startswith("S") and len(tok) > 1:
                    try:
                        s_val = int(round(float(tok[1:])))
                    except ValueError:
                        pass
            if p_ch == 1 and s_val is not None:
                fan_pwms.add(s_val)
        elif cmd == "M204":
            for tok in parts[1:]:
                if tok[0:1] in ("P", "S", "T") and len(tok) > 1:
                    try:
                        m204_accels.add(round(float(tok[1:]), 1))
                    except ValueError:
                        pass
        elif cmd in ("G0", "G1"):
            has_xy = any(t[0:1] in ("X", "Y") for t in parts[1:])
            e_val = None
            z_val = None
            for tok in parts[1:]:
                if tok.startswith("E") and len(tok) > 1:
                    try:
                        e_val = float(tok[1:])
                    except ValueError:
                        pass
                elif tok.startswith("Z") and len(tok) > 1:
                    try:
                        z_val = float(tok[1:])
                    except ValueError:
                        pass
            if e_val is not None and e_val < -0.05 and not has_xy:
                retract_lens.append(round(-e_val, 3))
            if z_val is not None:
                if prev_z is not None and not has_xy and (z_val - prev_z) > 0.25 and (z_val - prev_z) < 5.0:
                    z_hops.append(round(z_val - prev_z, 3))
                prev_z = z_val

    def _mean(xs):
        return round(sum(xs) / len(xs), 4) if xs else 0.0

    def _std(xs):
        if len(xs) < 2:
            return 0.0
        m = sum(xs) / len(xs)
        return round(math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs)), 4)

    bbox = [round(min_x, 3), round(min_y, 3), round(max_x, 3), round(max_y, 3)] if max_x >= min_x else [0, 0, 0, 0]
    return {
        "layer_count": len(layers_map),
        "unique_layer_heights": sorted(set(layer_h_list)),
        "unique_ztops": len(ztops),
        "total_segs": total_segs,
        "model_segs": model_segs,
        "nonplanar_segs": nonplanar_segs,
        "max_abs_dz": round(max_abs_dz, 4),
        "arc_cmds": arc_cmds,
        "feature_counts": dict(feat_counts),
        "raw_feature_comments": dict(raw_feature_comments),
        "unknown_features": dict(unknown_feats),
        "outer_wall_segs": outer_wall_segs,
        "inner_wall_segs": inner_wall_segs,
        "infill_segs": infill_segs,
        "top_surf_segs": top_surf_segs,
        "support_segs": support_segs,
        "brim_skirt_segs": brim_skirt_segs,
        "ironing_segs": ironing_segs,
        "prime_tower_segs": prime_tower_segs,
        "bridge_segs": bridge_segs,
        "overhang_segs": overhang_segs,
        "xy_bbox": bbox,
        "xy_span_x": round(bbox[2] - bbox[0], 3),
        "xy_span_y": round(bbox[3] - bbox[1], 3),
        "mean_width": _mean(widths),
        "width_std": _std(widths),
        "mean_speed": _mean(speeds),
        "outer_wall_mean_speed": _mean(outer_wall_speeds),
        "max_speed": round(max(speeds), 2) if speeds else 0.0,
        "mean_flow": _mean(flows),
        "nozzle_temps": sorted(nozzle_temps),
        "bed_temps": sorted(bed_temps),
        "chamber_temps": sorted(chamber_temps),
        "fan_pwms": sorted(fan_pwms),
        "m204_accels": sorted(m204_accels),
        "max_retract_mm": max(retract_lens) if retract_lens else 0.0,
        "max_zhop_mm": max(z_hops) if z_hops else 0.0,
        "tool_swaps": int(parsed.get("tool_swaps") or 0),
        "has_exclude_object": has_exclude_object,
        "line_numbered_count": line_numbered_count,
        "raw_text": raw,
        "config_block": config_block,
        "parsed": parsed,
    }


def _eval_predicate(pred, base, mut):
    """Evaluate a declarative signal predicate against (baseline_signals, mutated_signals) -> (ok, detail)."""
    kind = pred["kind"]
    if kind == "gt":
        f = pred["field"]
        bv, mv = base[f], mut[f]
        return mv > bv, "%s: %s -> %s (want >)" % (f, bv, mv)
    if kind == "lt":
        f = pred["field"]
        bv, mv = base[f], mut[f]
        return mv < bv, "%s: %s -> %s (want <)" % (f, bv, mv)
    if kind == "ge":
        f = pred["field"]
        want = pred["value"]
        mv = mut[f]
        return mv >= want, "%s=%s (want >= %s)" % (f, mv, want)
    if kind == "ne":
        f = pred["field"]
        bv, mv = base[f], mut[f]
        return mv != bv, "%s: %s -> %s (want !=)" % (f, bv, mv)
    if kind == "delta_ge":
        f = pred["field"]
        bv, mv = base[f], mut[f]
        d = mv - bv
        return d >= pred["min_delta"], "%s: %s -> %s (delta=%.3f, want >= %.3f)" % (f, bv, mv, d, pred["min_delta"])
    if kind == "contains_val":
        f = pred["field"]
        want = pred["value"]
        tol = float(pred.get("tol", 0.5))
        vals = mut[f]
        hit = any(abs(float(v) - float(want)) <= tol for v in vals)
        return hit, "%s=%s (want ~%s)" % (f, vals, want)
    if kind == "raw_contains":
        tok = pred["token"]
        hit = tok in mut["raw_text"]
        return hit, "raw gcode contains %r: %s" % (tok, hit)
    if kind == "any":
        reasons = []
        for sub in pred["preds"]:
            ok, msg = _eval_predicate(sub, base, mut)
            reasons.append(msg)
            if ok:
                return True, msg
        return False, "none matched: " + "; ".join(reasons)
    raise ValueError("unknown predicate kind: %r" % (kind,))


# Declarative semantic effect contracts spanning all ~12 G-code signal classes.
# Each entry is automatically skipped if the active engine does not support `key`.
EFFECT_CONTRACTS = [
    # --- Layer height & Z geometry ---
    {
        "id": "layer_height_fine",
        "key": "layer_height",
        "fixture": "cube_20mm",
        "patch": {"layer_height": "0.12"},
        "signal_class": "geometry_z",
        "predicate": {"kind": "gt", "field": "layer_count"},
    },
    {
        "id": "zaa_z_contouring",
        "key": "zaa_enabled",
        "fixture": "shallow_dome",
        "patch": {"zaa_enabled": "1", "zaa_min_z": "0.05", "zaa_minimize_perimeter_height": "35"},
        "signal_class": "geometry_z",
        "visual": True,
        "predicate": {"kind": "any", "preds": [
            {"kind": "gt", "field": "nonplanar_segs"},
            {"kind": "gt", "field": "unique_ztops"},
        ]},
    },
    {
        "id": "spiral_vase_mode",
        "key": "spiral_mode",
        "fixture": "cylinder_vase",
        "patch": {"spiral_mode": "1", "wall_loops": "1", "top_shell_layers": "0", "sparse_infill_density": "0%"},
        "signal_class": "geometry_z",
        "visual": True,
        "predicate": {"kind": "any", "preds": [
            {"kind": "gt", "field": "nonplanar_segs"},
            {"kind": "gt", "field": "unique_ztops"},
        ]},
    },
    # --- Walls, shells, infill ---
    {
        "id": "wall_loops_increase",
        "key": "wall_loops",
        "fixture": "cube_20mm",
        "patch": {"wall_loops": "5"},
        "signal_class": "shells_and_walls",
        "predicate": {"kind": "gt", "field": "inner_wall_segs"},
    },
    {
        "id": "alternate_extra_wall",
        "key": "alternate_extra_wall",
        "fixture": "cube_20mm",
        "patch": {"alternate_extra_wall": "1"},
        "signal_class": "shells_and_walls",
        "predicate": {"kind": "gt", "field": "inner_wall_segs"},
    },
    {
        "id": "sparse_infill_density_high",
        "key": "sparse_infill_density",
        "fixture": "cube_20mm",
        "patch": {"sparse_infill_density": "45%"},
        "signal_class": "feature_presence",
        "predicate": {"kind": "gt", "field": "infill_segs"},
    },
    {
        "id": "sparse_infill_gyroid",
        "key": "sparse_infill_pattern",
        "fixture": "cube_20mm",
        "patch": {"sparse_infill_pattern": "gyroid", "sparse_infill_density": "25%"},
        "signal_class": "feature_presence",
        "predicate": {"kind": "ne", "field": "infill_segs"},
    },
    {
        "id": "conformal_infill",
        "key": "conformal_infill",
        "fixture": "shallow_dome",
        "patch": {"conformal_infill": "1", "sparse_infill_pattern": "zig-zag", "sparse_infill_density": "25%"},
        "signal_class": "feature_presence",
        "visual": True,
        "predicate": {"kind": "ne", "field": "infill_segs"},
    },
    {
        "id": "ironing_top_surface",
        "key": "ironing_type",
        "fixture": "cube_20mm",
        "patch": {"ironing_type": "top"},
        "signal_class": "feature_presence",
        "visual": True,
        "predicate": {"kind": "ge", "field": "ironing_segs", "value": 5},
    },
    # --- Supports & adhesion ---
    {
        "id": "supports_normal",
        "key": "enable_support",
        "fixture": "overhang_bridge_hole",
        "patch": {"enable_support": "1", "support_type": "normal(auto)"},
        "signal_class": "feature_presence",
        "predicate": {"kind": "ge", "field": "support_segs", "value": 10},
    },
    {
        "id": "supports_tree",
        "key": "support_type",
        "fixture": "overhang_bridge_hole",
        "patch": {"enable_support": "1", "support_type": "tree(auto)"},
        "signal_class": "feature_presence",
        "visual": True,
        "predicate": {"kind": "ge", "field": "support_segs", "value": 10},
    },
    {
        "id": "brim_outer_only",
        "key": "brim_type",
        "fixture": "cube_20mm",
        "patch": {"brim_type": "outer_only", "brim_width": "8"},
        "signal_class": "geometry_xy",
        "visual": True,
        "predicate": {"kind": "ge", "field": "brim_skirt_segs", "value": 8},
    },
    {
        "id": "skirt_loops",
        "key": "skirt_loops",
        "fixture": "cube_20mm",
        "patch": {"skirt_loops": "3", "brim_type": "no_brim"},
        "signal_class": "geometry_xy",
        "predicate": {"kind": "ge", "field": "brim_skirt_segs", "value": 4},
    },
    # --- Surface & XY precision ---
    {
        "id": "fuzzy_skin_outer",
        "key": "fuzzy_skin",
        "fixture": "cube_20mm",
        "patch": {"fuzzy_skin": "external", "fuzzy_skin_thickness": "0.35", "fuzzy_skin_point_distance": "0.8"},
        "signal_class": "geometry_xy",
        "visual": True,
        "predicate": {"kind": "gt", "field": "outer_wall_segs"},
    },
    {
        "id": "xy_contour_compensation",
        "key": "xy_contour_compensation",
        "fixture": "cube_20mm",
        "patch": {"xy_contour_compensation": "0.5"},
        "signal_class": "geometry_xy",
        "predicate": {"kind": "delta_ge", "field": "xy_span_x", "min_delta": 0.6},
    },
    {
        "id": "scarf_joint_seam",
        "key": "seam_slope_type",
        "fixture": "cylinder_vase",
        "patch": {"seam_slope_type": "external", "seam_slope_conditional": "0"},
        "signal_class": "seam_retract",
        "visual": True,
        "predicate": {"kind": "gt", "field": "nonplanar_segs"},
    },
    {
        "id": "arc_fitting_g2_g3",
        "key": "enable_arc_fitting",
        "fixture": "cylinder_vase",
        "patch": {"enable_arc_fitting": "1"},
        "signal_class": "geometry_xy",
        "visual": True,
        "visual_expect": "preserve",
        "predicate": {"kind": "ge", "field": "arc_cmds", "value": 4},
    },
    {
        "id": "arachne_wall_generator",
        "key": "wall_generator",
        "fixture": "overhang_bridge_hole",
        "patch": {"wall_generator": "arachne"},
        "signal_class": "width_and_flow",
        "predicate": {"kind": "ne", "field": "width_std"},
    },
    {
        "id": "outer_wall_line_width",
        "key": "outer_wall_line_width",
        "fixture": "cube_20mm",
        "patch": {"outer_wall_line_width": "0.62"},
        "signal_class": "width_and_flow",
        "predicate": {"kind": "gt", "field": "mean_width"},
    },
    {
        "id": "counterbore_hole_bridging",
        "key": "counterbore_hole_bridging",
        "fixture": "overhang_bridge_hole",
        "patch": {"counterbore_hole_bridging": "sacrificiallayer"},
        "signal_class": "feature_presence",
        "predicate": {"kind": "ne", "field": "total_segs"},
    },
    # --- Kinematics, thermal, cooling, retract ---
    {
        "id": "outer_wall_speed_slow",
        "key": "outer_wall_speed",
        "fixture": "cube_20mm",
        "patch": {"outer_wall_speed": "25", "slow_down_for_layer_cooling": ["0"]},
        "signal_class": "kinematics",
        "visual": True,
        "predicate": {"kind": "lt", "field": "outer_wall_mean_speed"},
    },
    {
        "id": "default_acceleration",
        "key": "default_acceleration",
        "fixture": "cube_20mm",
        "patch": {"default_acceleration": "2500"},
        "signal_class": "kinematics",
        "predicate": {"kind": "contains_val", "field": "m204_accels", "value": 2500.0, "tol": 5.0},
    },
    {
        "id": "nozzle_temperature_override",
        "key": "nozzle_temperature",
        "fixture": "cube_20mm",
        "patch": {"nozzle_temperature": ["235"], "nozzle_temperature_initial_layer": ["235"]},
        "signal_class": "thermal_cooling",
        "predicate": {"kind": "contains_val", "field": "nozzle_temps", "value": 235.0, "tol": 1.0},
    },
    {
        "id": "bed_temperature_override",
        "key": "textured_plate_temp",
        "fixture": "cube_20mm",
        "patch": {"textured_plate_temp": ["65"], "textured_plate_temp_initial_layer": ["65"]},
        "signal_class": "thermal_cooling",
        "predicate": {"kind": "contains_val", "field": "bed_temps", "value": 65.0, "tol": 1.0},
    },
    {
        "id": "fan_speed_override",
        "key": "fan_max_speed",
        "fixture": "cube_20mm",
        "patch": {"fan_min_speed": ["50"], "fan_max_speed": ["50"]},
        "signal_class": "thermal_cooling",
        "predicate": {"kind": "contains_val", "field": "fan_pwms", "value": 127.5, "tol": 4.0},
    },
    # --- Multi-material & beam interlocking ---
    {
        "id": "dual_color_prime_tower",
        "key": "enable_prime_tower",
        "fixture": "dual_color_blocks",
        "patch": {"enable_prime_tower": "1"},
        "signal_class": "multi_material",
        "visual": True,
        "predicate": {"kind": "ge", "field": "prime_tower_segs", "value": 10},
    },
    {
        "id": "beam_interlocking",
        "key": "interlocking_beam",
        "fixture": "dual_color_blocks",
        "patch": {"interlocking_beam": "1", "interlocking_depth": "4", "interlocking_beam_layer_count": "2"},
        "signal_class": "multi_material",
        "predicate": {"kind": "ne", "field": "model_segs"},
    },
    # --- G-code hooks & object directives ---
    {
        "id": "layer_change_gcode_hook",
        "key": "layer_change_gcode",
        "fixture": "cube_20mm",
        "patch": {"layer_change_gcode": "; BAMBUILD_VERIFY_LAYER_HOOK"},
        "signal_class": "gcode_hooks",
        "predicate": {"kind": "raw_contains", "token": "BAMBUILD_VERIFY_LAYER_HOOK"},
    },
    {
        "id": "exclude_object_markers",
        "key": "exclude_object",
        "fixture": "multi_object_plate",
        "patch": {"exclude_object": "1"},
        "signal_class": "gcode_hooks",
        "predicate": {"kind": "any", "preds": [
            {"kind": "raw_contains", "token": "EXCLUDE_OBJECT"},
            {"kind": "raw_contains", "token": "M624"},
            {"kind": "raw_contains", "token": "M486"},
        ]},
    },
    {
        "id": "print_by_object_sequence",
        "key": "print_sequence",
        "fixture": "multi_object_plate",
        "patch": {"print_sequence": "by object"},
        "signal_class": "gcode_hooks",
        "predicate": {"kind": "ne", "field": "layer_count"},
    },
]
