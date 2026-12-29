"""Synthetic minimal .gcode.3mf generator for filament drying on Bambu Lab printers.

Supports two zero-extrusion drying modes packaged as valid Bambu `.gcode.3mf` archives:
  1. `ams_gcode` (Cloud fallback for P1S / X1C / etc. lacking direct LAN MQTT `ams_filament_drying`):
     Emits a tiny zero-move, zero-heat, zero-extrusion print containing the post-print
     AMS 2 Pro drying G-code (`M1002 dry_ams S<temp> T<hours>`).
  2. `bed_dry` (Enclosed heatbed chamber drying for P1S / X1C / P2S / H2D / etc.):
     Holds the heatbed at target temperature with gentle chamber exhaust venting (`M106 P3`)
     using 5-minute chunked `G4` dwells + `M73` progress updates, then cleanly powers down.
"""
import hashlib
import json
import math
import os
import struct
import threading
import uuid
import zipfile
import zlib
from xml.sax.saxutils import escape as _xml_escape

from . import bambu_profiles, printer_specs


def validate_int_range(value, name, *, min_val, max_val, default=None):
    """Fail-closed integer bounds validator (rejects bool, non-numeric, NaN/inf, and out-of-range values).

    Only substitutes `default` when `value is None` (genuinely omitted), never on 0 or False.
    """
    if value is None:
        if default is None:
            raise ValueError("%s is required" % name)
        value = default
    if isinstance(value, bool):
        raise ValueError("%s must be numeric, not bool" % name)
    try:
        fval = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be numeric: %r" % (name, value))
    if not math.isfinite(fval):
        raise ValueError("%s must be finite: %r" % (name, value))
    ival = int(round(fval))
    if fval < min_val or fval > max_val or ival < min_val or ival > max_val:
        raise ValueError("%s=%r is out of safe range [%d, %d]" % (name, value, min_val, max_val))
    return ival


def _xml_attr(val):
    return _xml_escape(str(val), {'"': "&quot;", "'": "&apos;"})


def _solid_png_bytes(width=16, height=16, rgb=(24, 38, 62)):
    """Build a minimal valid RGB PNG in pure stdlib (no Pillow dependency)."""
    r, g, b = rgb
    raw = b"".join(b"\x00" + bytes([r, g, b]) * width for _ in range(height))

    def _chunk(ctype, data):
        c = ctype + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 6))
        + _chunk(b"IEND", b"")
    )


def _installed_studio_version():
    """Read installed Bambu Studio version from Info.plist if present, else fallback."""
    ap = os.environ.get("BSGUI_APP") or bambu_profiles.DEFAULT_APP_PATH
    plist_p = os.path.join(ap, "Contents", "Info.plist") if ap else ""
    if plist_p and os.path.isfile(plist_p):
        try:
            import plistlib
            with open(plist_p, "rb") as fh:
                pl = plistlib.load(fh)
            v = str(pl.get("CFBundleShortVersionString") or pl.get("CFBundleVersion") or "").strip()
            if v:
                return v
        except Exception:
            pass
    return "02.09.02.65"


def _minimal_project_settings(model_u, studio_ver="02.09.02.65"):
    """Build a valid BambuStudio project_settings.config dict for any supported printer model."""
    caps = printer_specs.printer_capabilities_for_model(model_u)
    bed_w, bed_d = [int(round(float(x))) for x in (caps.get("bed_mm") or [256, 256])[:2]]
    max_z = int(round(float(caps.get("max_z_mm") or 250)))
    n_noz = max(1, int(caps.get("nozzle_count") or 1))
    mach_name = printer_specs.slicer_machine_name_for_model(model_u) or "Bambu Lab P1S"
    mach_preset = "%s 0.4 nozzle" % mach_name
    proc_tag = printer_specs.process_preset_tag_for_model(model_u) or "X1C"
    proc_preset = "0.20mm Standard @BBL %s" % proc_tag
    cfg = {
        "from": "project",
        "version": studio_ver,
        "printer_model": mach_name,
        "printer_settings_id": mach_preset,
        "print_settings_id": proc_preset,
        "printer_variant": "0.4",
        "curr_bed_type": "Textured PEI Plate",
        "nozzle_diameter": ["0.4"] * n_noz,
        "filament_colour": ["#38BDF8"],
        "filament_type": ["PLA"],
        "filament_settings_id": ["Generic PLA"],
        "printable_area": ["0x0", "%dx0" % bed_w, "%dx%d" % (bed_w, bed_d), "0x%d" % bed_d],
        "printable_height": str(max_z),
        "layer_height": "0.2",
        "initial_layer_print_height": "0.2",
        "outer_wall_line_width": "0.42",
        "inner_wall_line_width": "0.45",
        "initial_layer_line_width": "0.5",
        "initial_layer_infill_speed": "105",
    }
    try:
        p = bambu_profiles.resolve_process_preset(proc_preset)
        if isinstance(p, dict) and p:
            cfg.update(p)
        m = bambu_profiles.resolve_machine_preset(mach_preset)
        if isinstance(m, dict) and m:
            cfg.update(m)
        f = bambu_profiles.resolve_filament_preset("Generic PLA", printer_model=model_u)
        if isinstance(f, dict) and f:
            for fk, fv in f.items():
                if fk not in cfg:
                    cfg[fk] = fv
        cfg["from"] = "project"
        cfg["version"] = studio_ver
        cfg["printer_model"] = mach_name
        cfg["printer_settings_id"] = mach_preset
        cfg["print_settings_id"] = proc_preset
        cfg["curr_bed_type"] = "Textured PEI Plate"
        cfg["filament_colour"] = ["#38BDF8"]
        cfg["filament_type"] = ["PLA"]
        cfg["filament_settings_id"] = ["Generic PLA"]
    except Exception:
        pass
    return cfg


def supports_bed_drying(printer_model):
    """Return True if the printer model has an enclosed chamber suitable for heatbed filament drying."""
    return printer_specs.printer_is_enclosed(printer_model)


def build_ams_drying_gcode(temp_c=55, duration_h=8, *, start=True, ams_id=0, max_temp_c=85):
    """Generate minimal zero-extrusion G-code triggering AMS 2 Pro / AMS-HT active drying."""
    cap = validate_int_range(max_temp_c, "max_temp_c", min_val=40, max_val=90, default=85)
    uid = validate_int_range(ams_id, "ams_id", min_val=0, max_val=255, default=0)
    if start:
        t_c = validate_int_range(temp_c, "temp_c", min_val=40, max_val=cap, default=55)
        dur_h = validate_int_range(duration_h, "duration_h", min_val=1, max_val=48, default=8)
    else:
        t_c = 0
        dur_h = 0
    lines = [
        "; HEADER_BLOCK_START",
        "; BambuStudio 02.09.02.65",
        "; generated by BamBuild (AMS Drying Trigger)",
        "; model printing time: 1m 0s; total estimated time: 1m 0s",
        "; total layer number: 1",
        "; total filament length [mm] : 0.00",
        "; total filament volume [cm^3] : 0.00",
        "; total filament weight [g] : 0.00",
        "; max_z_height: 0.20",
        "; filament: 1",
        "; HEADER_BLOCK_END",
        "; EXECUTABLE_BLOCK_START",
        "M73 P0 R1",
        "M1002 gcode_claim_action : 0",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.2",
        "; LAYER_HEIGHT: 0.2",
        "; FEATURE: Custom",
        "; LINE_WIDTH: 0.4",
        "G91 ; relative positioning (zero net motion)",
        "G1 X0.01 Y0 F3000",
        "G1 X-0.01 Y0 F3000",
        "G90",
        "; Trigger AMS unit %d active drying (%dC for %dh)" % (uid, t_c, dur_h),
        "M1002 dry_ams S%d T%d" % (t_c, dur_h),
        "M117 %s" % (("AMS Drying %dC %dh" % (t_c, dur_h)) if start else "AMS Drying Stopped"),
        "M73 P100 R0",
        "; EXECUTABLE_BLOCK_END",
        "",
    ]
    return "\n".join(lines), {"temp_c": t_c, "duration_h": dur_h, "estimated_seconds": 60}


def build_bed_drying_gcode(temp_c=55, duration_h=6, *, fan_pct=40, max_bed_temp_c=90, nozzle_count=1):
    """Generate zero-extrusion enclosed heatbed drying G-code with 5-minute M73 progress chunks."""
    bed_limit = validate_int_range(max_bed_temp_c, "max_bed_temp_c", min_val=40, max_val=120, default=90)
    cap = min(90, bed_limit)
    t_c = validate_int_range(temp_c, "temp_c", min_val=40, max_val=cap, default=55)
    dur_h = validate_int_range(duration_h, "duration_h", min_val=1, max_val=24, default=6)
    total_min = dur_h * 60
    chunk_min = 5
    chunks = max(1, total_min // chunk_min)
    fp = validate_int_range(fan_pct, "fan_pct", min_val=0, max_val=100, default=40)
    fan_pwm = int(round(fp * 255.0 / 100.0))
    n_noz = validate_int_range(nozzle_count, "nozzle_count", min_val=1, max_val=16, default=1)

    nozzle_off_lines = ["M104 S0 ; ensure nozzle remains off"]
    if n_noz > 1:
        for idx in range(n_noz):
            nozzle_off_lines.append("M104 T%d S0 ; ensure nozzle %d remains off" % (idx, idx))

    lines = [
        "; HEADER_BLOCK_START",
        "; BambuStudio 02.09.02.65",
        "; generated by BamBuild (Heatbed Chamber Drying)",
        "; model printing time: %dh 0m; total estimated time: %dh 0m" % (dur_h, dur_h),
        "; total layer number: %d" % chunks,
        "; total filament length [mm] : 0.00",
        "; total filament volume [cm^3] : 0.00",
        "; total filament weight [g] : 0.00",
        "; max_z_height: 0.20",
        "; filament: 1",
        "; HEADER_BLOCK_END",
        "; EXECUTABLE_BLOCK_START",
        "M73 P0 R%d" % total_min,
        "M1002 gcode_claim_action : 0",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.2",
        "; LAYER_HEIGHT: 0.2",
        "; FEATURE: Custom",
        "; LINE_WIDTH: 0.4",
        "G91 ; relative positioning (zero net motion)",
        "G1 X0.01 Y0 F3000",
        "G1 X-0.01 Y0 F3000",
        "G90",
        *nozzle_off_lines,
        "M141 S0 ; ensure chamber heater remains off",
        "M106 P1 S0 ; part fan off",
        "M106 P2 S0 ; aux fan off",
        "M106 P3 S%d ; gentle chamber exhaust (%d%%) to vent moisture" % (fan_pwm, fp),
        "M117 Heating bed to %dC" % t_c,
        "M190 S%d ; heat bed and wait" % t_c,
        "M117 Bed Dry %dC (%dh)" % (t_c, dur_h),
    ]
    for i in range(1, chunks + 1):
        rem_min = max(0, total_min - i * chunk_min)
        pct = min(99, int(round((i * 100.0) / chunks)))
        lines.append("; drying interval %d/%d" % (i, chunks))
        lines.append("G4 S%d" % (chunk_min * 60))
        lines.append("M73 P%d R%d" % (pct, rem_min))
    lines += [
        "M140 S0 ; turn off heatbed",
        "M106 P3 S0 ; turn off chamber fan",
        "M107",
        "M117 Drying Complete",
        "M73 P100 R0",
        "; EXECUTABLE_BLOCK_END",
        "",
    ]
    return "\n".join(lines), {"temp_c": t_c, "duration_h": dur_h, "fan_pct": fp, "estimated_seconds": total_min * 60}


def _format_config_block(proj_cfg):
    """Serialize project_settings.config as a Bambu Studio `; CONFIG_BLOCK_START ... END` section."""
    lines = ["; CONFIG_BLOCK_START"]
    for k in sorted((proj_cfg or {}).keys()):
        if k in ("from", "name", "inherits", "instantiation", "type", "compatible_printers"):
            continue
        v = proj_cfg[k]
        if isinstance(v, list):
            sv = ",".join(str(x).replace("\n", "\\n") for x in v)
        elif isinstance(v, dict):
            continue
        else:
            sv = str(v if v is not None else "").replace("\n", "\\n")
        lines.append("; %s = %s" % (k, sv))
    lines.append("; CONFIG_BLOCK_END")
    return "\n".join(lines) + "\n"


def _insert_config_block(gcode, proj_cfg):
    """Place `; CONFIG_BLOCK_START ... END` between HEADER_BLOCK_END and EXECUTABLE_BLOCK_START."""
    cfg_txt = _format_config_block(proj_cfg)
    marker = "; HEADER_BLOCK_END\n"
    if marker in gcode:
        return gcode.replace(marker, marker + "\n" + cfg_txt + "\n", 1)
    return cfg_txt + "\n" + gcode


def build_drying_3mf(
    out_path,
    *,
    mode="ams_gcode",
    printer_model="P1S",
    temp_c=55,
    duration_h=8,
    start=True,
    ams_id=0,
    fan_pct=40,
    max_temp_c=None,
):
    """Write a complete, valid Bambu `.gcode.3mf` container for AMS G-code or Heatbed drying."""
    model_u = printer_specs.normalize_printer_model(printer_model) or "P1S"
    caps = printer_specs.printer_capabilities_for_model(model_u)
    model_id = printer_specs.printer_model_id_for_model(model_u)

    n_noz = max(1, int(caps.get("nozzle_count") or 1))
    if mode == "bed_dry":
        req_cap = validate_int_range(max_temp_c, "max_temp_c", min_val=40, max_val=120, default=90)
        bed_cap = min(int(caps.get("max_bed_temp_c") or 100), req_cap, 90)
        gcode, meta = build_bed_drying_gcode(
            temp_c=temp_c,
            duration_h=duration_h,
            fan_pct=fan_pct,
            max_bed_temp_c=bed_cap,
            nozzle_count=n_noz,
        )
        plate_name = "Bed Dry %dC %dh" % (meta["temp_c"], meta["duration_h"])
    elif mode == "ams_gcode":
        gcode, meta = build_ams_drying_gcode(
            temp_c=temp_c,
            duration_h=duration_h,
            start=start,
            ams_id=ams_id,
            max_temp_c=85 if max_temp_c is None else max_temp_c,
        )
        plate_name = ("AMS Dry %dC %dh" % (meta["temp_c"], meta["duration_h"])) if start else "AMS Dry Stop"
    else:
        raise ValueError("unsupported drying mode: %r (expected 'ams_gcode' or 'bed_dry')" % (mode,))

    studio_ver = _installed_studio_version()
    studio_ver_xml = _xml_attr(studio_ver)
    model_id_xml = _xml_attr(model_id)
    plate_name_xml = _xml_attr(plate_name)
    proj_cfg = _minimal_project_settings(model_u, studio_ver=studio_ver)
    bed_w, bed_d = [float(x) for x in (caps.get("bed_mm") or [256.0, 256.0])[:2]]
    ext_types_str = " ".join(["0"] * n_noz)
    noz_diams_str = ",".join(["0.4"] * n_noz)

    gcode_full = _insert_config_block(gcode.replace("; BambuStudio 02.09.02.65", "; BambuStudio %s" % studio_ver, 1), proj_cfg)
    gcode_bytes = gcode_full.encode("utf-8")
    gcode_md5 = hashlib.md5(gcode_bytes).hexdigest()
    est_s = int(meta["estimated_seconds"])
    png_bytes = _solid_png_bytes(16, 16, (24, 42, 68))

    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
        ' <Default Extension="png" ContentType="image/png"/>\n'
        ' <Default Extension="gcode" ContentType="text/x.gcode"/>\n'
        '</Types>\n'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        ' <Relationship Target="/3D/3dmodel.model" Id="rel-1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        ' <Relationship Target="/Metadata/plate_1.png" Id="rel-2" '
        'Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"/>\n'
        ' <Relationship Target="/Metadata/plate_1.png" Id="rel-4" '
        'Type="http://schemas.bambulab.com/package/2021/cover-thumbnail-middle"/>\n'
        ' <Relationship Target="/Metadata/plate_1_small.png" Id="rel-5" '
        'Type="http://schemas.bambulab.com/package/2021/cover-thumbnail-small"/>\n'
        '</Relationships>\n'
    )
    model_settings_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        ' <Relationship Target="/Metadata/plate_1.gcode" Id="rel-1" '
        'Type="http://schemas.bambulab.com/package/2021/gcode"/>\n'
        '</Relationships>\n'
    )
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n'
        ' <metadata name="Application">BambuStudio-%s</metadata>\n'
        ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
        ' <metadata name="Thumbnail_Middle">/Metadata/plate_1.png</metadata>\n'
        ' <metadata name="Thumbnail_Small">/Metadata/plate_1_small.png</metadata>\n'
        ' <metadata name="Title">%s</metadata>\n'
        ' <resources>\n'
        ' </resources>\n'
        ' <build/>\n'
        '</model>\n'
    ) % (studio_ver_xml, plate_name_xml)
    model_settings = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<config>\n'
        '  <plate>\n'
        '    <metadata key="plater_id" value="1"/>\n'
        '    <metadata key="plater_name" value="%s"/>\n'
        '    <metadata key="locked" value="false"/>\n'
        '    <metadata key="filament_map_mode" value="Auto For Flush"/>\n'
        '    <metadata key="filament_maps" value="1"/>\n'
        '    <metadata key="filament_volume_maps" value="0"/>\n'
        '    <metadata key="gcode_file" value="Metadata/plate_1.gcode"/>\n'
        '    <metadata key="thumbnail_file" value="Metadata/plate_1.png"/>\n'
        '    <metadata key="thumbnail_no_light_file" value="Metadata/plate_no_light_1.png"/>\n'
        '    <metadata key="top_file" value="Metadata/top_1.png"/>\n'
        '    <metadata key="pick_file" value="Metadata/pick_1.png"/>\n'
        '  </plate>\n'
        '</config>\n'
    ) % plate_name_xml
    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<config>\n'
        '  <header>\n'
        '    <header_item key="X-BBL-Client-Type" value="slicer"/>\n'
        '    <header_item key="X-BBL-Client-Version" value="%s"/>\n'
        '  </header>\n'
        '  <plate>\n'
        '    <metadata key="index" value="1"/>\n'
        '    <metadata key="extruder_type" value="%s"/>\n'
        '    <metadata key="nozzle_volume_type" value="%s"/>\n'
        '    <metadata key="printer_model_id" value="%s"/>\n'
        '    <metadata key="nozzle_diameters" value="%s"/>\n'
        '    <metadata key="timelapse_type" value="0"/>\n'
        '    <metadata key="prediction" value="%d"/>\n'
        '    <metadata key="weight" value="0.01"/>\n'
        '    <metadata key="pause_count" value="0"/>\n'
        '    <metadata key="first_layer_time" value="0.000000"/>\n'
        '    <metadata key="outside" value="false"/>\n'
        '    <metadata key="support_used" value="false"/>\n'
        '    <metadata key="label_object_enabled" value="false"/>\n'
        '    <metadata key="support_material_on_wipe_tower" value="false"/>\n'
        '    <metadata key="enable_filament_dynamic_map" value="false"/>\n'
        '    <metadata key="has_filament_switcher" value="false"/>\n'
        '    <metadata key="multi_nozzle_diameter_mode" value="0"/>\n'
        '    <metadata key="filament_maps" value="1"/>\n'
        '    <metadata key="limit_filament_maps" value="0"/>\n'
        '    <metadata key="gcode_file" value="Metadata/plate_1.gcode"/>\n'
        '    <object identify_id="1" name="%s" skipped="false" />\n'
        '    <filament id="1" tray_info_idx="GFL99" type="PLA" color="#38BDF8" used_m="0.01" used_g="0.01" group_id="1" nozzle_diameter="0.40" volume_type="Standard" used_for_object="false" used_for_support="false" directly_used="false" total_load_time="0.00" total_unload_time="0.00"/>\n'
        '    <nozzle id="1" extruder_id="1" nozzle_diameter="0.4" volume_type="Standard"/>\n'
        '    <layer_filament_lists>\n'
        '      <layer_filament_list filament_list="0" layer_ranges="0 0" />\n'
        '    </layer_filament_lists>\n'
        '  </plate>\n'
        '</config>\n'
    ) % (studio_ver_xml, ext_types_str, ext_types_str, model_id_xml, noz_diams_str, est_s, plate_name_xml)
    cx, cy = bed_w * 0.5, bed_d * 0.5
    plate_json = json.dumps({
        "bbox_all": [cx - 1.0, cy - 1.0, cx + 1.0, cy + 1.0],
        "bbox_objects": [],
        "bed_type": "textured_plate",
        "filament_colors": ["#38BDF8"],
        "filament_ids": [0],
        "first_extruder": 0,
        "is_seq_print": False,
        "nozzle_diameter": 0.4,
        "version": 2,
    }, separators=(",", ":"))
    filament_seq = json.dumps({
        "plate_1": {"nozzle_sequence": [1], "optimal_assignment": [0], "sequence": [1]}
    }, separators=(",", ":"))

    out_abs = os.path.abspath(os.path.expanduser(out_path))
    os.makedirs(os.path.dirname(out_abs) or ".", exist_ok=True)
    tmp = "%s.tmp.%d.%d.%s" % (out_abs, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
            zf.writestr("_rels/.rels", rels.encode("utf-8"))
            zf.writestr("3D/3dmodel.model", model_xml.encode("utf-8"))
            zf.writestr("Metadata/_rels/model_settings.config.rels", model_settings_rels.encode("utf-8"))
            zf.writestr("Metadata/model_settings.config", model_settings.encode("utf-8"))
            zf.writestr("Metadata/slice_info.config", slice_info.encode("utf-8"))
            zf.writestr("Metadata/project_settings.config", json.dumps(proj_cfg, indent=2).encode("utf-8"))
            zf.writestr("Metadata/plate_1.json", plate_json.encode("utf-8"))
            zf.writestr("Metadata/filament_sequence.json", filament_seq.encode("utf-8"))
            zf.writestr("Metadata/plate_1.png", png_bytes)
            zf.writestr("Metadata/plate_1_small.png", png_bytes)
            zf.writestr("Metadata/plate_no_light_1.png", png_bytes)
            zf.writestr("Metadata/top_1.png", png_bytes)
            zf.writestr("Metadata/pick_1.png", png_bytes)
            zf.writestr("Metadata/plate_1.gcode", gcode_bytes)
            zf.writestr("Metadata/plate_1.gcode.md5", gcode_md5.encode("utf-8"))
        os.replace(tmp, out_abs)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise
    return {
        "file": out_abs,
        "mode": mode,
        "printer_model": model_u,
        "printer_model_id": model_id,
        "plate_name": plate_name,
        "gcode_md5": gcode_md5,
        **meta,
    }
