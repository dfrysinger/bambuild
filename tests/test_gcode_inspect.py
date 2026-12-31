"""Unit tests for gcode_inspect (parser, lint, diff, view). No Bambu Studio or network required."""
import json
import os
import sys
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from gcode_inspect import diff, lint, parser, view


def _write_3mf(path, gcode, cfg=None, model_settings=None, slice_info=None, plate=1):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/plate_%d.gcode" % plate, gcode)
        if cfg is not None:
            z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        if model_settings is not None:
            z.writestr("Metadata/model_settings.config", model_settings)
        if slice_info is not None:
            z.writestr("Metadata/slice_info.config", slice_info)
    return str(path)


def _square_loop(x0, y0, size, speed_mm_min=6000, feat="Outer wall", close=True, scarf_dz=0.0):
    pts = [(x0, y0), (x0 + size, y0), (x0 + size, y0 + size), (x0, y0 + size)]
    if close:
        pts.append((x0, y0))
    lines = ["; FEATURE:%s" % feat, "; LINE_WIDTH:0.42", "G1 X%.3f Y%.3f F12000" % pts[0]]
    z = 0.2
    for i, (px, py) in enumerate(pts[1:], 1):
        if scarf_dz and i == 1:
            z += scarf_dz
            lines.append("G1 X%.3f Y%.3f Z%.3f E0.40 F%d" % (px, py, z, speed_mm_min))
        else:
            lines.append("G1 X%.3f Y%.3f E0.40 F%d" % (px, py, speed_mm_min))
    return "\n".join(lines)


def test_clean_two_layer_box_and_baseline(tmp_path):
    g = "\n".join([
        "; HEADER_BLOCK_START",
        "; total layer number: 2",
        "; max_z_height: 0.40",
        "; model printing time: 1m 0s; total estimated time: 2m 0s",
        "; total filament weight [g] : 1.5",
        "; filament: 1",
        "; HEADER_BLOCK_END",
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.20",
        "; LAYER_HEIGHT: 0.20",
        "; start printing object, unique label id: 101",
        _square_loop(50, 50, 10, speed_mm_min=3000),
        "; stop printing object, unique label id: 101",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.40",
        "; LAYER_HEIGHT: 0.20",
        "; start printing object, unique label id: 101",
        _square_loop(50, 50, 10, speed_mm_min=6000),
        "; stop printing object, unique label id: 101",
    ])
    cfg = {
        "curr_bed_type": "High Temp Plate",
        "filament_type": ["PLA"],
        "filament_colour": ["#161616"],
        "nozzle_temperature": ["220"],
        "support_top_z_distance": "0.2",
    }
    si = (
        '<config><plate>'
        '<metadata key="index" value="1"/>'
        '<metadata key="outside" value="false"/>'
        '<metadata key="support_used" value="false"/>'
        '<metadata key="label_object_enabled" value="true"/>'
        '</plate></config>'
    )
    f3mf = _write_3mf(tmp_path / "clean.gcode.3mf", g, cfg=cfg, slice_info=si)
    p = parser.parse(f3mf)
    assert p["layer_nums"] == [1, 2]
    assert p["objects"] == ["101"]
    assert p["slice_info"]["label_object_enabled"] is True

    rep = lint.lint(p, expect_plate="high temp")
    assert rep["ok"] is True
    assert rep["summary"]["errors"] == 0
    assert rep["summary"]["warnings"] == 0

    # Baseline drift check
    base_json = tmp_path / "base.json"
    base_json.write_text(json.dumps({"curr_bed_type": "Textured PEI Plate", "nozzle_temperature": ["220"]}))
    rep_b = lint.lint(p, baseline=str(base_json))
    assert "curr_bed_type" in rep_b["baseline_diffs"]
    assert any(f["category"] == "BASELINE_DRIFT" for f in rep_b["findings"])


def test_air_print_and_support_z_gap(tmp_path):
    # Layer 1 at x=50..60; Layer 2 has a floating wall at x=90..100 (air print!)
    # Plus Layer 1 has Support interface at x=120..130, Layer 2 has nothing there (0.2mm Z gap),
    # and Layer 3 has model wall at x=120..130 (supported across the Z gap -> NOT air print!)
    g = "\n".join([
        "; HEADER_BLOCK_START",
        "; total layer number: 3",
        "; max_z_height: 0.60",
        "; HEADER_BLOCK_END",
        "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        _square_loop(50, 50, 10, speed_mm_min=3000),
        _square_loop(120, 50, 10, speed_mm_min=3000, feat="Support interface"),
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.40", "; LAYER_HEIGHT: 0.20",
        _square_loop(50, 50, 10, speed_mm_min=6000),
        _square_loop(90, 50, 10, speed_mm_min=6000),     # floating in air at 100 mm/s!
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.60", "; LAYER_HEIGHT: 0.20",
        _square_loop(50, 50, 10, speed_mm_min=6000),
        _square_loop(120, 50, 10, speed_mm_min=6000),    # supported by L1 Support interface across 0.2mm gap
    ])
    cfg = {"support_top_z_distance": "0.2"}
    p = parser.parse(_write_3mf(tmp_path / "air.gcode.3mf", g, cfg=cfg))
    rep = lint.lint(p)
    air = [f for f in rep["findings"] if f["category"] == "AIR_PRINT"]
    assert len(air) == 1
    assert air[0]["layer"] == 2
    assert air[0]["severity"] == "error"
    assert 89.0 <= air[0]["bbox"][0] <= 91.0

    # Benign internal Inner wall bridging across sparse infill inside previous layer's Outer wall silhouette
    # must NOT trigger a false-positive AIR_PRINT!
    g_int = "\n".join([
        "; HEADER_BLOCK_START", "; total layer number: 2", "; max_z_height: 0.40", "; HEADER_BLOCK_END", "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        _square_loop(10, 10, 30, speed_mm_min=3000, feat="Outer wall"),
        "; FEATURE:Sparse infill", "G1 X12 Y12 F12000", "G1 X38 Y38 E1.2 F12000",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.40", "; LAYER_HEIGHT: 0.20",
        _square_loop(10, 10, 30, speed_mm_min=3000, feat="Outer wall"),
        "; FEATURE:Inner wall", "G1 X15 Y25 F12000", "G1 X25 Y25 E0.4 F16200",  # inside silhouette over sparse infill!
    ])
    p_int = parser.parse(_write_3mf(tmp_path / "internal_inner.gcode.3mf", g_int))
    rep_int = lint.lint(p_int)
    assert not [f for f in rep_int["findings"] if f["category"] == "AIR_PRINT"]

    # Elephant-foot / mild chamfer (+0.29 mm step on a long vertical wall from 0.50mm L1 to 0.42mm L2)
    # has ~40% physical overlap and must be symmetric regardless of +/-X direction (no Pillow dr.line bias!)
    g_ef = "\n".join([
        "; HEADER_BLOCK_START", "; total layer number: 2", "; max_z_height: 0.40", "; HEADER_BLOCK_END", "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.50",
        "G1 X136.801 Y170.276 F3000", "G1 X136.802 Y162.145 E0.4 F3000",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.40", "; LAYER_HEIGHT: 0.20",
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
        "G1 X137.091 Y169.668 F9300", "G1 X137.092 Y162.156 E0.4 F9300",
    ])
    p_ef = parser.parse(_write_3mf(tmp_path / "elephant_foot.gcode.3mf", g_ef))
    rep_ef = lint.lint(p_ef)
    assert not [f for f in rep_ef["findings"] if f["category"] == "AIR_PRINT"]

    # Multi-color internal Outer wall inside sealed sparse-infill silhouette (with Overhang wall segment
    # on part of the outer perimeter) + stacked P3C sub-layer Z passes must produce ZERO false AIR_PRINTs,
    # while a genuinely floating stacked sub-layer outside the silhouette is flagged ONCE (not duplicated)!
    g_mc = "\n".join([
        "; HEADER_BLOCK_START", "; total layer number: 2", "; max_z_height: 0.40", "; HEADER_BLOCK_END", "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        "; FEATURE:Outer wall", "G1 X10 Y10 F3000", "G1 X40 Y10 E1.0", "G1 X40 Y40 E1.0", "G1 X10 Y40 E1.0",
        "; FEATURE:Overhang wall", "G1 X10 Y10 E1.0",
        "; FEATURE:Sparse infill", "G1 X12 Y12 F12000", "G1 X38 Y38 E1.2 F12000",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.40", "; LAYER_HEIGHT: 0.20",
        "; FEATURE:Outer wall", "G1 Z0.26", "G1 X15 Y25 F12000", "G1 X25 Y25 E0.4 F12000",
        "G1 Z0.40", "G1 X15 Y25 F12000", "G1 X25 Y25 E0.4 F12000",
        # Real floating air-print outside the model printed in 2 stacked Z sub-layers -> exactly 1 finding!
        "G1 Z0.26", "G1 X80 Y20 F12000", "G1 X90 Y20 E0.4 F12000",
        "G1 Z0.40", "G1 X80 Y20 F12000", "G1 X90 Y20 E0.4 F12000",
    ])
    p_mc = parser.parse(_write_3mf(tmp_path / "multicolor_sublayer.gcode.3mf", g_mc))
    rep_mc = lint.lint(p_mc)
    air_mc = [f for f in rep_mc["findings"] if f["category"] == "AIR_PRINT"]
    assert len(air_mc) == 1
    assert 79.0 <= air_mc[0]["bbox"][0] <= 81.0


def test_air_print_short_high_speed_severity(tmp_path):
    # Short 3.0 mm unsupported wall (< 5.0 mm fallback threshold) on Layer 2:
    # - at 60 mm/s (F3600 >= 50 mm/s) with <15% contact -> MUST be severity "error"
    # - at 30 mm/s (F1800 < 50 mm/s) with <15% contact -> MUST be severity "warn"
    def _short_air_gcode(speed_mm_min):
        return "\n".join([
            "; HEADER_BLOCK_START", "; total layer number: 2", "; max_z_height: 0.40", "; HEADER_BLOCK_END",
            "M83",
            "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
            _square_loop(50, 50, 10, speed_mm_min=3000),
            "; CHANGE_LAYER", "; Z_HEIGHT: 0.40", "; LAYER_HEIGHT: 0.20",
            _square_loop(50, 50, 10, speed_mm_min=3000),
            "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
            "G1 X90.000 Y50.000 F12000",
            "G1 X93.000 Y50.000 E0.15 F%d" % speed_mm_min,
        ])

    p_fast = parser.parse(_write_3mf(tmp_path / "short_fast_air.gcode.3mf", _short_air_gcode(3600)))
    air_fast = [f for f in lint.lint(p_fast)["findings"] if f["category"] == "AIR_PRINT"]
    assert len(air_fast) == 1
    assert 2.5 <= air_fast[0]["length_mm"] < 5.0
    assert air_fast[0]["mean_speed"] >= 50.0 and air_fast[0]["contact_pct"] < 15.0
    assert air_fast[0]["severity"] == "error"

    p_slow = parser.parse(_write_3mf(tmp_path / "short_slow_air.gcode.3mf", _short_air_gcode(1800)))
    air_slow = [f for f in lint.lint(p_slow)["findings"] if f["category"] == "AIR_PRINT"]
    assert len(air_slow) == 1
    assert 2.5 <= air_slow[0]["length_mm"] < 5.0
    assert air_slow[0]["mean_speed"] < 50.0 and air_slow[0]["contact_pct"] < 15.0
    assert air_slow[0]["severity"] == "warn"


def test_config_and_path_lint_rules(tmp_path):
    # Exercises: PLATE_TYPE_MISMATCH, SCARF_NOOP, MATERIAL_SUPPORT_CONFLICT, FLUSH_MATRIX_STALE,
    # OUTSIDE_BUILD_PLATE, SLICER_WARNING, UNCLOSED_LOOP, SPEED_JUMP, THERMAL_MUSHROOM,
    # SEAM_KEEPOUT, MULTICOLOUR_ORDER, FIRST_LAYER_ISLAND
    lines = [
        "; HEADER_BLOCK_START",
        "; total layer number: 5",
        "; max_z_height: 1.00",
        "; filament: 1, 2",
        "; HEADER_BLOCK_END",
        "M83",
    ]
    # Layer 1: surrounding dark filament 0, then enclosed inlay filament 1, plus tiny island, plus unclosed loop
    lines += [
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        "T0",
        "; start printing object, unique label id: 1",
        _square_loop(10, 10, 40, speed_mm_min=3000, close=False),    # open 40mm? wait: gap=40 > 15 -> test open 5mm below
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
        "G1 X60 Y10 F12000",
        "G1 X68 Y10 E0.3 F3000", "G1 X68 Y18 E0.3 F3000", "G1 X60 Y18 E0.3 F3000", "G1 X60 Y14 E0.2 F3000",  # 4mm gap!
        "; FEATURE:Support interface",
        "G1 X120 Y10 F12000", "G1 X125 Y10 E0.2 F3000",
        "T1",
        _square_loop(20, 20, 8, speed_mm_min=3000),                  # enclosed inlay printed AFTER T0
        "; stop printing object, unique label id: 1",
        "; start printing object, unique label id: 2",
        _square_loop(150, 150, 2, speed_mm_min=6000),                # tiny 2x2mm island without brim
        "; stop printing object, unique label id: 2",
    ]
    # Layers 2..5: tiny pillar printed fast (thermal mushroom) + overhang->outer speed cliff on layer 2
    for ln in range(2, 6):
        z = ln * 0.20
        lines += [
            "; CHANGE_LAYER", "; Z_HEIGHT: %.2f" % z, "; LAYER_HEIGHT: 0.20",
            "; start printing object, unique label id: 2",
            _square_loop(150, 150, 2, speed_mm_min=6000),
            "; stop printing object, unique label id: 2",
        ]
        if ln == 2:
            lines += [
                "; start printing object, unique label id: 1",
                "; FEATURE:Overhang wall", "; LINE_WIDTH:0.42",
                "G1 X10 Y10 F12000", "G1 X20 Y10 E0.4 F900",         # 15 mm/s
                "; FEATURE:Outer wall",
                "G1 X30 Y10 E0.4 F12000",                            # 200 mm/s -> 13.3x speed jump!
                "; stop printing object, unique label id: 1",
            ]

    cfg = {
        "curr_bed_type": "Textured PEI Plate",
        "seam_slope_type": "contour",
        "filament_type": ["ASA", "PLA"],
        "filament_colour": ["#111111", "#FFFFFF"],
        "flush_volumes_matrix": ["0", "100", "100", "0"],
        "support_interface_filament": "2",
        "support_top_z_distance": "0.2",
    }
    si = (
        '<config><plate><metadata key="index" value="1"/><metadata key="outside" value="true"/>'
        '<warning level="warning" error_code="1001" msg="Floating cantilever"/>'
        '</plate></config>'
    )
    p = parser.parse(_write_3mf(tmp_path / "bad.gcode.3mf", "\n".join(lines), cfg=cfg, slice_info=si))
    rep = lint.lint(p, expect_plate="smooth", keepouts=[(148, 148, 155, 155)])
    cats = set(rep["summary"]["by_category"])
    for want in (
        "PLATE_TYPE_MISMATCH", "SCARF_NOOP", "MATERIAL_SUPPORT_CONFLICT", "FLUSH_MATRIX_STALE",
        "OUTSIDE_BUILD_PLATE", "SLICER_WARNING", "UNCLOSED_LOOP", "SPEED_JUMP",
        "THERMAL_MUSHROOM", "SEAM_KEEPOUT", "MULTICOLOUR_ORDER", "FIRST_LAYER_ISLAND",
    ):
        assert want in cats, "missing %s (got %s)" % (want, cats)


def test_scarf_noop_scoped_to_active_plate(tmp_path):
    """Per-object seam_slope_type on another plate must NOT trigger SCARF_NOOP on a non-scarf plate."""
    gcode = "\n".join([
        "; HEADER_BLOCK_START", "; total layer number: 1", "; max_z_height: 0.20", "; HEADER_BLOCK_END",
        "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        "; start printing object, unique label id: 31",
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
        "G1 X50 Y50 F12000", "G1 X60 Y50 E0.5 F3600", "G1 X60 Y60 E0.5", "G1 X50 Y60 E0.5", "G1 X50 Y50 E0.5",
        "; stop printing object, unique label id: 31",
    ])
    ms = (
        '<config>'
        '<object id="5"><metadata key="name" value="Base"/><metadata key="seam_slope_type" value="all"/></object>'
        '<object id="31"><metadata key="name" value="Clamp"/></object>'
        '<plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="5"/></model_instance></plate>'
        '<plate><metadata key="plater_id" value="3"/><model_instance><metadata key="object_id" value="31"/></model_instance></plate>'
        '</config>'
    )
    fp = tmp_path / "multiplate.gcode.3mf"
    import zipfile as _zf
    with _zf.ZipFile(fp, "w") as z:
        z.writestr("Metadata/plate_3.gcode", gcode)
        z.writestr("Metadata/project_settings.config", json.dumps({"seam_slope_type": "none"}))
        z.writestr("Metadata/model_settings.config", ms)
    p3 = parser.parse(fp, plate=3)
    rep3 = lint.lint(p3)
    assert "SCARF_NOOP" not in rep3["summary"]["by_category"], "Other plate's object override must not trigger SCARF_NOOP"

    # Conversely, if object 31 on plate 3 DOES request scarf seams and emits 0 Z-ramped moves, SCARF_NOOP MUST fire
    ms_on_p3 = ms.replace('<object id="31"><metadata key="name" value="Clamp"/></object>',
                          '<object id="31"><metadata key="name" value="Clamp"/><metadata key="seam_slope_type" value="contour"/></object>')
    fp2 = tmp_path / "multiplate_p3_scarf.gcode.3mf"
    with _zf.ZipFile(fp2, "w") as z:
        z.writestr("Metadata/plate_3.gcode", gcode)
        z.writestr("Metadata/project_settings.config", json.dumps({"seam_slope_type": "none"}))
        z.writestr("Metadata/model_settings.config", ms_on_p3)
    p3_bad = parser.parse(fp2, plate=3)
    rep3_bad = lint.lint(p3_bad)
    assert "SCARF_NOOP" in rep3_bad["summary"]["by_category"], "Active plate object requesting scarf with 0 Z-ramps must trigger SCARF_NOOP"


def test_arc_linearization_diff_and_views(tmp_path):
    g1 = "\n".join([
        "; HEADER_BLOCK_START", "; total layer number: 2", "; max_z_height: 0.40", "; HEADER_BLOCK_END",
        "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        "; start printing object, unique label id: 1",
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
        "G1 X60 Y50 F12000",
        "G3 X60 Y50 I-10 J0 E1.5 F3600",   # full 20mm diameter circle arc
        "; stop printing object, unique label id: 1",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.40", "; LAYER_HEIGHT: 0.20",
        "; start printing object, unique label id: 1",
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
        "G1 X60 Y50 F12000",
        "G3 X60 Y50 I-10 J0 E1.5 F3600",
        "; stop printing object, unique label id: 1",
    ])
    g2 = g1.replace("F3600", "F7200")
    p1 = parser.parse(_write_3mf(tmp_path / "v1.gcode.3mf", g1, cfg={"filament_colour": ["#00B1B7"]}))
    p2 = parser.parse(_write_3mf(tmp_path / "v2.gcode.3mf", g2, cfg={"filament_colour": ["#00B1B7"]}))
    assert len(p1["layers"][1]["segs"]) > 10   # arc linearized into polyline segments

    # Same file -> no_gcode_change True
    d_same = diff.diff(p1, p1, include_lint=False)
    assert d_same["no_gcode_change"] is True

    # Speed doubled -> changed object and layers
    d_chg = diff.diff(p1, p2, include_lint=True)
    assert d_chg["no_gcode_change"] is False
    assert d_chg["changed_objects"][0]["wall_speed_delta"] == 60.0

    # Render all 6 modes, finding sheet, diff, and HTML
    for mode in ("feature", "speed", "flow", "filament", "support", "seam"):
        im = view.render_layer(p1, 2, mode=mode, size=480, show_travels=True)
        assert im.width == 480 and im.height >= 320

    fake_finding = {"id": "F001", "severity": "warn", "layer": 2, "z": 0.4, "object": "1",
                    "bbox": (40.0, 40.0, 60.0, 60.0), "summary": "Test finding"}
    sh = view.render_finding_sheet(p1, fake_finding, size=640)
    assert sh.width == 640 and sh.height > 400

    dim = view.render_diff(p1, p2, 2, size=640)
    assert dim.width == 640

    html_path = tmp_path / "viewer.html"
    view.export_html(p1, lint.lint(p1), str(html_path))
    assert html_path.is_file() and "gcode-view" in html_path.read_text()


def test_view_skip_features_contract_and_index_seeded_nozzle_temp(tmp_path):
    from workspace import slice_stream

    assert lint._VIEW_SKIP_FEATS == parser.VIEW_SKIP_FEATURES
    assert slice_stream.VIEW_SKIP_FEATURES == parser.VIEW_SKIP_FEATURES
    assert lint._VIEW_SKIP_FEATS is slice_stream.VIEW_SKIP_FEATURES

    g = "\n".join([
        "; HEADER_BLOCK_START",
        "; total layer number: 1",
        "; max_z_height: 0.20",
        "; HEADER_BLOCK_END",
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.20",
        "; LAYER_HEIGHT: 0.20",
        "; FEATURE:Custom",
        "; LINE_WIDTH:0.42",
        "G1 X10 Y10 F12000",
        "G1 X30 Y10 E0.4 F3600",
        "; FEATURE:Prime tower",
        "; CP_TOOLCHANGE_WIPE CT0 FL1",
        "G1 X200 Y200 E0.1 F990",
        "G1 X210 Y200 E0.4 F3600",
        "; FEATURE:Outer wall",
        "G1 X50 Y50 F12000",
        "G1 X60 Y50 E0.4 F3600",
        "G1 X60 Y60 E0.4 F3600",
    ])
    f3mf = _write_3mf(tmp_path / "seeded_temp.gcode.3mf", g, cfg={"nozzle_temperature": ["245"]})
    parsed = parser.parse(f3mf)
    idx = parser.build_layer_gcode_index(f3mf)
    ex = parser.extract_layer_gcode(idx, 1)

    # Seeded nozzle temp matches parse() even without an explicit M104/M109 before Layer 1
    assert parsed["layers"][1]["segs"][0][parser.SEG_TEMP] == 245.0
    extrude_lines = [ln for ln in ex["lines"] if ln["kind"] == "extrude"]
    assert extrude_lines and all(ln["st"][3] == 245.0 for ln in extrude_lines)

    # CP_TOOLCHANGE_WIPE clears have_xy so no cross-plate streak is emitted from (30,10) -> (200,200)
    pt_segs = [s for s in parsed["layers"][1]["segs"] if s[parser.SEG_FEAT] == "Prime tower"]
    assert len(pt_segs) == 1
    assert pt_segs[0][parser.SEG_X0] == 200.0 and pt_segs[0][parser.SEG_X1] == 210.0

    # Segment count aligns across lint, slice_stream, and extract_layer_gcode (all skip Custom, keep Prime tower)
    vmap = lint._layer_view_index_map(parsed["layers"][1]["segs"])
    layer_payload = slice_stream.build_slice_layer_payload(parsed, 1)
    assert len(vmap) == len(layer_payload["segs"]) == ex["seg_count"] == 3


def test_region_3d_scarf_bits_and_truncation_safety(tmp_path):
    """Kills M8: region payload dims preserve 0x8000/0x4000 matching pack_slice_3d, and tiny max_segs never masks clipped bricks."""
    import struct
    from workspace import slice_stream

    # Construct a closed outer-wall loop with a Z-ramped scarf floor at the start AND a low-flow scarf top at the end
    g = "\n".join([
        "; HEADER_BLOCK_START",
        "; total layer number: 2",
        "; max_z_height: 0.40",
        "; HEADER_BLOCK_END",
        "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
        "G1 X50.000 Y50.000 Z0.050 F12000",
        "G1 X55.000 Y50.000 Z0.125 E0.10 F3600",   # scarf floor 1 (abs(dz) > 0 -> 0x8000)
        "G1 X60.000 Y50.000 Z0.200 E0.15 F3600",   # scarf floor 2 (abs(dz) > 0 -> 0x8000)
        "G1 X60.000 Y60.000 E0.34 F3600",          # normal outer wall
        "G1 X50.000 Y60.000 E0.34 F3600",          # normal outer wall
        "G1 X50.000 Y50.000 E0.34 F3600",          # normal outer wall returning to scarf start
        "G1 X55.000 Y50.000 E0.08 F3600",          # scarf top closing over scarf floor (low flow + near floor -> 0x4000)
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.40", "; LAYER_HEIGHT: 0.20",
        _square_loop(50, 50, 10, speed_mm_min=3600),
    ])
    p = parser.parse(_write_3mf(tmp_path / "scarf_region.gcode.3mf", g))

    blob_full, ranges, _ = slice_stream.pack_slice_3d(p, include_seams=True)
    hlen_f = struct.unpack_from("<I", blob_full, 0)[0]
    hdr_f = json.loads(blob_full[4:4 + hlen_f].decode("utf-8"))
    n_f = hdr_f["seg_total"]
    off_dims_f = 4 + hlen_f + n_f * 8 + n_f * 4
    dims_full = [struct.unpack_from("<HH", blob_full, off_dims_f + i * 4)[0] for i in range(n_f)]
    scarf_floor_full = sum(1 for w in dims_full if (w & 0x8000) != 0)
    scarf_top_full = sum(1 for w in dims_full if (w & 0x4000) != 0)
    assert scarf_floor_full >= 2, f"Expected scarf floor (0x8000) segs in pack_slice_3d, got {scarf_floor_full}"
    assert scarf_top_full >= 1, f"Expected scarf top (0x4000) segs in pack_slice_3d, got {scarf_top_full}"

    grid = slice_stream.ensure_region_grid(p)
    blob_reg = slice_stream.build_slice_region_3d_payload(
        p, grid, 40.0, 40.0, 70.0, 70.0, lmin=0, lmax=1, max_segs=10000, ranges=ranges,
    )
    hlen_r = struct.unpack_from("<I", blob_reg, 0)[0]
    hdr_r = json.loads(blob_reg[4:4 + hlen_r].decode("utf-8"))
    n_r = hdr_r["count"]
    assert n_r == n_f
    off_dims_r = 4 + hlen_r + n_r * 16 + n_r * 4
    dims_reg = [struct.unpack_from("<HH", blob_reg, off_dims_r + i * 4)[0] for i in range(n_r)]
    scarf_floor_reg = sum(1 for w in dims_reg if (w & 0x8000) != 0)
    scarf_top_reg = sum(1 for w in dims_reg if (w & 0x4000) != 0)
    assert scarf_floor_reg == scarf_floor_full, f"Region 0x8000 mismatch: {scarf_floor_reg} != {scarf_floor_full}"
    assert scarf_top_reg == scarf_top_full, f"Region 0x4000 mismatch: {scarf_top_reg} != {scarf_top_full}"

    # Tiny max_segs smaller than the dense brick must NOT mask a clipped brick with truncated=False
    blob_tiny = slice_stream.build_slice_region_3d_payload(
        p, grid, 40.0, 40.0, 70.0, 70.0, lmin=0, lmax=1, max_segs=2, ranges=ranges,
    )
    hlen_t = struct.unpack_from("<I", blob_tiny, 0)[0]
    hdr_t = json.loads(blob_tiny[4:4 + hlen_t].decode("utf-8"))
    n_t = hdr_t["count"]
    lay_pad = 2 if ((n_t * 2) & 3) else 0
    off_mask_t = 4 + hlen_t + n_t * 16 + n_t * 4 + n_t * 4 + n_t * 4 + n_t * 2 + lay_pad
    mask_t = blob_tiny[off_mask_t:off_mask_t + 4096]
    assert len(mask_t) == 4096
    if n_t == 0:
        assert hdr_t["truncated"] is True, "Oversized first brick skipped with cnt=0 must set truncated=True"
        assert max(mask_t) == 0, "Skipped oversized brick must NEVER set mask[bid] != 0"
    else:
        assert hdr_t["truncated"] is False
        # Every masked brick must have been fully included without partial clipping
        assert n_t <= 2


def test_scarf_noop_hardening_malformed_empty_and_per_object_none(tmp_path):
    """Hardens SCARF_NOOP against malformed plater_id, empty plate_object_ids, and per-object seam_slope_type='none'."""
    gcode = "\n".join([
        "; HEADER_BLOCK_START", "; total layer number: 1", "; max_z_height: 0.20", "; HEADER_BLOCK_END",
        "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        "; start printing object, unique label id: 31",
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
        "G1 X50 Y50 F12000", "G1 X60 Y50 E0.5 F3600", "G1 X60 Y60 E0.5", "G1 X50 Y60 E0.5", "G1 X50 Y50 E0.5",
        "; stop printing object, unique label id: 31",
    ])
    # 1. Malformed plater_id + empty plate 2 + plate 3 with object 31 explicitly overriding seam_slope_type="none"
    ms = (
        '<config>'
        '<object id="31"><metadata key="name" value="NoScarfObj"/><metadata key="seam_slope_type" value="none"/></object>'
        '<plate><metadata key="plater_id" value="not_an_int"/></plate>'
        '<plate><metadata key="plater_id" value="2"/></plate>'
        '<plate><metadata key="plater_id" value="3"/><model_instance><metadata key="object_id" value="31"/></model_instance></plate>'
        '</config>'
    )
    cfg = {"seam_slope_type": "contour"}
    p3 = parser.parse(_write_3mf(tmp_path / "obj_none.gcode.3mf", gcode, cfg=cfg, model_settings=ms, plate=3), plate=3)
    assert 2 in p3["model_settings"]["plate_object_ids"]
    assert p3["model_settings"]["plate_object_ids"][2] == set()
    rep3 = lint.lint(p3)
    assert "SCARF_NOOP" not in rep3["summary"]["by_category"], (
        "Explicit per-object seam_slope_type='none' on plate must suppress SCARF_NOOP even when global is 'contour'"
    )

    # 2. Plate 2 has no model_instance (plate_object_ids[2] == set()), so membership falls back to G-code objects ({"31"}),
    #    where object 31 explicitly overrides seam_slope_type='none' -> SCARF_NOOP stays suppressed
    p2 = parser.parse(_write_3mf(tmp_path / "empty_plate.gcode.3mf", gcode, cfg=cfg, model_settings=ms, plate=2), plate=2)
    rep2 = lint.lint(p2)
    assert "SCARF_NOOP" not in rep2["summary"]["by_category"], (
        "Fallback to G-code object 31 with explicit seam_slope_type='none' must still suppress SCARF_NOOP"
    )


def test_scarf_noop_fires_on_min_save_empty_plate_object_ids(tmp_path):
    """--min-save stripped .gcode.3mf (empty <plate> with no <model_instance> and global seam_slope_type='contour')
    MUST still fire SCARF_NOOP when outer walls have 0 Z-ramped moves."""
    gcode_with_obj = "\n".join([
        "; HEADER_BLOCK_START", "; total layer number: 1", "; max_z_height: 0.20", "; HEADER_BLOCK_END",
        "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        "; start printing object, unique label id: 1",
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
        "G1 X50 Y50 F12000", "G1 X60 Y50 E0.5 F3600", "G1 X60 Y60 E0.5", "G1 X50 Y60 E0.5", "G1 X50 Y50 E0.5",
        "; stop printing object, unique label id: 1",
    ])
    gcode_no_obj = "\n".join([
        "; HEADER_BLOCK_START", "; total layer number: 1", "; max_z_height: 0.20", "; HEADER_BLOCK_END",
        "M83",
        "; CHANGE_LAYER", "; Z_HEIGHT: 0.20", "; LAYER_HEIGHT: 0.20",
        "; FEATURE:Outer wall", "; LINE_WIDTH:0.42",
        "G1 X50 Y50 F12000", "G1 X60 Y50 E0.5 F3600", "G1 X60 Y60 E0.5", "G1 X50 Y60 E0.5", "G1 X50 Y50 E0.5",
    ])
    ms_min_save = '<config><plate><metadata key="plater_id" value="1"/></plate></config>'
    cfg = {"seam_slope_type": "contour"}

    p_with = parser.parse(
        _write_3mf(tmp_path / "min_save_with_obj.gcode.3mf", gcode_with_obj, cfg=cfg, model_settings=ms_min_save, plate=1),
        plate=1,
    )
    assert p_with["model_settings"]["plate_object_ids"][1] == set()
    rep_with = lint.lint(p_with)
    assert "SCARF_NOOP" in rep_with["summary"]["by_category"], (
        "--min-save 3MF with empty plate_object_ids[1] and global contour scarf must fire SCARF_NOOP"
    )

    p_no = parser.parse(
        _write_3mf(tmp_path / "min_save_no_obj.gcode.3mf", gcode_no_obj, cfg=cfg, model_settings=ms_min_save, plate=1),
        plate=1,
    )
    assert p_no["objects"] == []
    rep_no = lint.lint(p_no)
    assert "SCARF_NOOP" in rep_no["summary"]["by_category"], (
        "--min-save 3MF with no G-code object markers and global contour scarf must fire SCARF_NOOP"
    )



