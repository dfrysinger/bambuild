"""Regression tests for plate transforms (off-plate rotation, multi-subpart dedup) and pin view/camera persistence."""
import json
import math
import os
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from gui import slicer
from workspace import assembly, layout, plate_ops, plate_thumbs, server


def _make_multi_subpart_3mf(path, plate1_xy=(128.0, 128.0), plate2_xy=None):
    """Build a valid Bambu-style .3mf with a 2-subpart object on Plate 1 (and optional object on Plate 2)."""
    sub_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <object id="1" type="model">
      <mesh>
        <vertices>
          <vertex x="-20" y="-20" z="0"/><vertex x="20" y="-20" z="0"/>
          <vertex x="20" y="20" z="0"/><vertex x="-20" y="20" z="0"/>
          <vertex x="-20" y="-20" z="10"/><vertex x="20" y="-20" z="10"/>
          <vertex x="20" y="20" z="10"/><vertex x="-20" y="20" z="10"/>
        </vertices>
        <triangles>
          <triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="2" v3="3"/>
          <triangle v1="4" v2="6" v3="5"/><triangle v1="4" v2="7" v3="6"/>
          <triangle v1="0" v2="4" v3="5"/><triangle v1="0" v2="5" v3="1"/>
          <triangle v1="1" v2="5" v3="6"/><triangle v1="1" v2="6" v3="2"/>
          <triangle v1="2" v2="6" v3="7"/><triangle v1="2" v2="7" v3="3"/>
          <triangle v1="3" v2="7" v3="4"/><triangle v1="3" v2="4" v3="0"/>
        </triangles>
      </mesh>
    </object>
    <object id="2" type="model">
      <mesh>
        <vertices>
          <vertex x="-5" y="-5" z="10"/><vertex x="5" y="-5" z="10"/>
          <vertex x="5" y="5" z="10"/><vertex x="-5" y="5" z="10"/>
          <vertex x="-5" y="-5" z="14"/><vertex x="5" y="-5" z="14"/>
          <vertex x="5" y="5" z="14"/><vertex x="-5" y="5" z="14"/>
        </vertices>
        <triangles>
          <triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="2" v3="3"/>
          <triangle v1="4" v2="6" v3="5"/><triangle v1="4" v2="7" v3="6"/>
        </triangles>
      </mesh>
    </object>
  </resources>
</model>
"""
    p2_obj = ""
    p2_item = ""
    p2_ms_obj = ""
    p2_plate = ""
    if plate2_xy is not None:
        p2_obj = """
    <object id="6" type="model">
      <components>
        <component p:path="/3D/Objects/sub.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>
      </components>
    </object>"""
        p2_item = '<item objectid="6" transform="1 0 0 0 1 0 0 0 1 %.3f %.3f 0"/>' % plate2_xy
        p2_ms_obj = """
  <object id="6">
    <metadata key="name" value="plate2_part"/>
    <metadata key="extruder" value="1"/>
    <part id="1" subtype="normal_part"><metadata key="name" value="body"/></part>
  </object>"""
        p2_plate = """
  <plate>
    <metadata key="plater_id" value="2"/>
    <metadata key="plater_name" value="Plate 2"/>
    <model_instance><metadata key="object_id" value="6"/><metadata key="instance_id" value="0"/></model_instance>
  </plate>"""

    root_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter"
  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
  xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">
  <resources>
    <object id="5" type="model">
      <components>
        <component p:path="/3D/Objects/sub.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>
        <component p:path="/3D/Objects/sub.model" objectid="2" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>
      </components>
    </object>%s
  </resources>
  <build>
    <item objectid="5" transform="1 0 0 0 1 0 0 0 1 %.3f %.3f 0"/>
    %s
  </build>
</model>
""" % (p2_obj, plate1_xy[0], plate1_xy[1], p2_item)

    ms_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="5">
    <metadata key="name" value="base"/>
    <metadata key="extruder" value="1"/>
    <part id="1" subtype="normal_part"><metadata key="name" value="base"/></part>
    <part id="2" subtype="normal_part"><metadata key="name" value="stripe"/></part>
  </object>%s
  <plate>
    <metadata key="plater_id" value="1"/>
    <metadata key="plater_name" value="Base"/>
    <model_instance><metadata key="object_id" value="5"/><metadata key="instance_id" value="0"/></model_instance>
  </plate>%s
</config>
""" % (p2_ms_obj, p2_plate)

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", root_xml)
        z.writestr("3D/Objects/sub.model", sub_xml)
        z.writestr("Metadata/model_settings.config", ms_xml)
        z.writestr("Metadata/project_settings.config", '{"filament_colour":["#FFFFFF"],"filament_type":["PLA"]}')


class PlateTransformAndPinTests(unittest.TestCase):
    def test_multi_subpart_dedup_and_off_plate_rotation_plate1(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "base.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))

            parts0 = sess.get_plate_parts(1)
            self.assertEqual(len(parts0), 1)
            sub_ids = parts0[0]["part_ids"]
            self.assertEqual(len(sub_ids), 2)

            # Sending BOTH subpart IDs with dx_mm=-168 must translate ONLY ONCE (to x=-40, partly off-plate)
            res_mv = sess.transform_parts(1, [
                {"part_id": sub_ids[0], "dx_mm": -168.0, "dy_mm": 0.0},
                {"part_id": sub_ids[1], "dx_mm": -168.0, "dy_mm": 0.0},
            ])
            self.assertEqual(res_mv["updated"], 1)

            loaded_mv = assembly.load(sess.working_path, plate_num=1)
            # Plate 1 must NEVER shift by ±307.2mm when part is at x=-40 (would have become +267.2 before fix!)
            self.assertAlmostEqual(loaded_mv["parts"][0]["center"][0], -40.0, places=2)
            self.assertAlmostEqual(loaded_mv["parts"][0]["center"][1], 128.0, places=2)

            # Rotating the off-plate multi-subpart object by +45 deg (even with duplicate subpart entries)
            # must stay centered at (-40, 128) and rotate ONCE (not 2x and not flung by 307.2mm!)
            res_rot = sess.transform_parts(1, [
                {"part_id": sub_ids[0], "rot_z_deg": 45.0},
                {"part_id": sub_ids[1], "rot_z_deg": 45.0},
            ])
            self.assertEqual(res_rot["updated"], 1)

            loaded_rot = assembly.load(sess.working_path, plate_num=1)
            self.assertAlmostEqual(loaded_rot["parts"][0]["center"][0], -40.0, places=2)
            self.assertAlmostEqual(loaded_rot["parts"][0]["center"][1], 128.0, places=2)
            # A 40x40 square rotated by 45 deg has bounding width ~56.57mm (whereas 90 deg would stay 40.0mm)
            bb = loaded_rot["parts"][0]["bbox"]
            self.assertAlmostEqual(bb[3] - bb[0], 40.0 * (2 ** 0.5), delta=0.2)

    def test_plate2_off_plate_drag_preserves_origin(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "multi.3mf")
            # Plate 2 placed at Bambu Studio cell (col=1, row=0) -> (+307.2, 0)
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0), plate2_xy=(307.2 + 128.0, 128.0))
            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))

            p2 = sess.get_plate_parts(2)[0]
            self.assertAlmostEqual(p2["center"][0], 128.0, places=2)

            # Drag Plate 2 part past x < -25.6mm (to x=-40mm local) — persisted bam_origin_x must keep it at -40!
            sess.transform_parts(2, [{"part_id": p2["id"], "dx_mm": -168.0, "dy_mm": 0.0}])
            loaded2 = assembly.load(sess.working_path, plate_num=2)
            self.assertAlmostEqual(loaded2["parts"][0]["center"][0], -40.0, places=2)

            # Rotate on Plate 2 while off-plate: must stay at (-40, 128)
            sess.transform_parts(2, [{"part_id": p2["id"], "rot_z_deg": 45.0}])
            loaded2_rot = assembly.load(sess.working_path, plate_num=2)
            self.assertAlmostEqual(loaded2_rot["parts"][0]["center"][0], -40.0, places=2)
            self.assertAlmostEqual(loaded2_rot["parts"][0]["center"][1], 128.0, places=2)

    def test_pin_preserves_plate_view_and_camera_and_transforms_with_part(self):
        hub = server.WorkspaceHub()
        hub._schedule_save_session = lambda immediate=False: None
        hub.broadcast = lambda *a, **kw: None
        hub.plates = [{
            "id": "pl_test",
            "file": "/tmp/fake.3mf",
            "plate_num": 1,
            "name": "Base",
        }]
        hub.state["active_plate_id"] = "pl_test"
        hub.state["plate_view"] = "3d_model"
        hub.state["layer"] = 46  # stale layer from prior sliced view!

        # 1. Model-view pin must record plate_view='3d_model', layer=None, seg_in_layer=None, and camera
        p_model = hub.add_pin({
            "mode": "print",
            "plate_id": "pl_test",
            "plate_view": "3d_model",
            "x": 0.0,
            "y": 0.0,
            "z": 7.0,
            "part_id": "p1_5_1",
            "camera": {"pos": [100.123, 80.5, 110.9], "target": [0.0, 3.5, 0.0], "fov": 38},
            "title": "Model pin",
        })
        self.assertEqual(p_model["plate_view"], "3d_model")
        self.assertIsNone(p_model["layer"])
        self.assertIsNone(p_model["seg_in_layer"])
        self.assertEqual(p_model["camera"], {"pos": [100.12, 80.5, 110.9], "target": [0.0, 3.5, 0.0], "fov": 38.0})

        # 2. Sliced-view pin must record plate_view='3d_sliced', layer, seg_in_layer, and camera
        p_sliced = hub.add_pin({
            "mode": "print",
            "plate_id": "pl_test",
            "plate_view": "3d_sliced",
            "layer": 46,
            "seg_in_layer": 210,
            "x": 12.0,
            "y": -5.0,
            "z": 9.2,
            "camera": {"pos": [50.0, 40.0, 60.0], "target": [12.0, 9.2, 5.0], "fov": 35},
            "title": "Sliced pin",
        })
        self.assertEqual(p_sliced["plate_view"], "3d_sliced")
        self.assertEqual(p_sliced["layer"], 46)
        self.assertEqual(p_sliced["seg_in_layer"], 210)
        self.assertEqual(p_sliced["camera"]["fov"], 35.0)

        # 3. Moving the part shifts BOTH pin coords AND saved camera.pos / camera.target by the same offset
        hub._transform_pins_for_moved_objects_locked(
            [{
                "object_id": "5",
                "part_ids": ["p1_5_1"],
                "old_bbox": [100, 100, 0, 156, 156, 7],
                "old_cx": 128.0,
                "old_cy": 128.0,
                "new_cx": 148.0,
                "new_cy": 138.0,
                "rot_z_deg": 0.0,
                "old_plate_num": 1,
                "new_plate_num": 1,
            }],
            "/tmp/fake.3mf",
            {1: "pl_test"},
            {1: "pl_test"},
        )
        moved = next(p for p in hub.state["pins"] if p["id"] == p_model["id"])
        self.assertAlmostEqual(moved["x"], 20.0, places=2)
        self.assertAlmostEqual(moved["y"], 10.0, places=2)
        self.assertAlmostEqual(moved["camera"]["target"][0], 20.0, places=2)
        self.assertAlmostEqual(moved["camera"]["target"][2], -10.0, places=2)
        self.assertAlmostEqual(moved["camera"]["pos"][0], 120.12, places=2)
        self.assertAlmostEqual(moved["camera"]["pos"][2], 100.9, places=2)

    def test_server_transform_in_memory_fast_path_and_lazy_buffer_reload(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "base.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            hub = server.WorkspaceHub()
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            hub.orchestrator.cancel_slice = lambda **kw: None

            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))
            mesh0 = assembly.load(sess.working_path, plate_num=1)
            hub.plate_sessions[src] = sess
            hub.plate_source_map[sess.working_path] = src
            hub.plates = [{
                "id": "pl_fast",
                "file": sess.working_path,
                "plate_num": 1,
                "name": "Base",
                "has_gcode": False,
                "has_mesh": True,
                "thumb_file": None,
                "prediction_s": None,
                "weight_g": None,
                "object_count": 1,
                "_loaded_mesh": mesh0,
                "_parsed_slice": None,
                "_lint_report": None,
                "_layer_cache": {},
                "_slice_3d_cache": None,
            }]
            hub.state["active_plate_id"] = "pl_fast"
            hub.print_loaded_mesh = mesh0

            res = hub.plate_edit("transform", {
                "plate_id": "pl_fast",
                "transforms": [{"part_id": mesh0["parts"][0]["id"], "dx_mm": -160.0, "dy_mm": 20.0, "rot_z_deg": 45.0}],
            })
            self.assertTrue(res["ok"])
            self.assertEqual(res["updated"], 1)
            # In-memory fast path immediately updated pose/bbox/center/hull_2d while preserving cached binary
            # vertex buffers at immutable `buf_pose` (zero 30-60s XML re-parse on browser reload!)
            self.assertFalse(hub.print_loaded_mesh.get("_buffers_stale", False))
            meta = hub.print_meta("pl_fast")
            self.assertAlmostEqual(meta["parts"][0]["center"][0], -32.0, places=2)
            self.assertAlmostEqual(meta["parts"][0]["center"][1], 148.0, places=2)
            self.assertAlmostEqual(meta["parts"][0]["pose"]["cx"], -32.0, places=2)
            self.assertAlmostEqual(meta["parts"][0]["pose"]["cy"], 148.0, places=2)
            self.assertAlmostEqual(meta["parts"][0]["pose"]["rot_z_deg"], 45.0, places=2)
            self.assertAlmostEqual(meta["parts"][0]["buf_pose"]["cx"], 128.0, places=2)
            self.assertAlmostEqual(meta["parts"][0]["buf_pose"]["cy"], 128.0, places=2)
            self.assertAlmostEqual(meta["parts"][0]["buf_pose"]["rot_z_deg"], 0.0, places=2)

            # Cached binary mesh buffer is served immediately without re-parsing disk XML
            buf = hub.print_buffer(mesh0["parts"][0]["id"], plate_id="pl_fast")
            self.assertIsNotNone(buf)
            self.assertGreater(len(buf), 8)
            self.assertFalse(hub.print_loaded_mesh.get("_buffers_stale", False))

            # If buffers are explicitly marked stale (e.g. cold restore), print_buffer still lazily reloads cleanly
            hub.print_loaded_mesh["buffers"] = {}
            hub.print_loaded_mesh["_buffers_stale"] = True
            buf2 = hub.print_buffer(mesh0["parts"][0]["id"], plate_id="pl_fast")
            self.assertIsNotNone(buf2)
            self.assertGreater(len(buf2), 8)
            self.assertFalse(hub.print_loaded_mesh.get("_buffers_stale", False))

    def test_cli_3mf_sanitizer_strips_empty_plates_and_gaps(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "gapped.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0), plate2_xy=(307.2 + 128.0, 128.0))
            # Inject empty plates 2, 3, and a gap jumping to plate 7 (with objects) & empty plate 9
            with zipfile.ZipFile(src, "r") as zin:
                ms = ET.fromstring(zin.read("Metadata/model_settings.config"))
                for pl in ms.findall("plate"):
                    pid_el = next((m for m in pl.findall("metadata") if m.get("key") == "plater_id"), None)
                    if pid_el is not None and pid_el.get("value") == "2":
                        pid_el.set("value", "7")
                for empty_id in (2, 3, 9):
                    ep = ET.SubElement(ms, "plate")
                    ET.SubElement(ep, "metadata", {"key": "plater_id", "value": str(empty_id)})
                    ET.SubElement(ep, "metadata", {"key": "plater_name", "value": "Plate %d" % empty_id})
                new_ms = ET.tostring(ms, encoding="utf-8", xml_declaration=True)
                entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
            entries["Metadata/model_settings.config"] = new_ms
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as zout:
                for fn, data in entries.items():
                    zout.writestr(fn, data)

            out_dir = os.path.join(td, "out")
            os.makedirs(out_dir, exist_ok=True)
            cli_in, cli_p, is_tmp = slicer._sanitize_3mf_for_cli(src, 7, out_dir)
            self.assertTrue(is_tmp)
            self.assertEqual(cli_p, 2)  # Plate 1 -> 1, Plate 7 -> 2 (empty 2,3,9 stripped!)
            with zipfile.ZipFile(cli_in, "r") as z:
                r = ET.fromstring(z.read("Metadata/model_settings.config"))
                ids = [int(next(m.get("value") for m in pl.findall("metadata") if m.get("key") == "plater_id")) for pl in r.findall("plate")]
                self.assertEqual(ids, [1, 2])

    def test_violations_dedup_per_object_and_hull2d_autofix(self):
        # Round 220mm disc shifted 4mm past left edge, split into 2 subparts sharing object_id="5"
        cx, cy, rad = 106.0, 128.0, 110.0
        hull = [[round(cx + rad * math.cos(2 * math.pi * i / 32), 2),
                 round(cy + rad * math.sin(2 * math.pi * i / 32), 2)] for i in range(32)]
        bb = [cx - rad, cy - rad, 0.0, cx + rad, cy + rad, 7.0]
        parts = [
            {"id": "p1_5_1", "object_id": "5", "name": "base", "bbox": bb, "hull_2d": hull, "center": [cx, cy, 3.5]},
            {"id": "p2_5_2", "object_id": "5", "name": "stripe", "bbox": bb, "hull_2d": hull, "center": [cx, cy, 3.5]},
        ]
        viols = layout.detect_plate_violations(parts)
        self.assertEqual(len(viols), 1)
        self.assertEqual(viols[0]["kind"], "out_of_bounds")
        self.assertAlmostEqual(viols[0]["overlap_mm"], 4.0, places=1)

        # Autofix using hull_2d only (no triangles_2d) & matching subpart ID moves the disc legally inside bed
        grouped = [{
            "id": "p1_5_1", "part_ids": ["p1_5_1", "p2_5_2"], "object_id": "5",
            "name": "base", "bbox": bb, "hull_2d": hull, "center": [cx, cy, 3.5],
        }]
        fixes = layout.compute_autofix_transforms(grouped, issue_part_ids=["p2_5_2"])
        self.assertEqual(len(fixes), 1)
        self.assertGreaterEqual(fixes[0]["x_mm"] - rad, 0.0)
        self.assertLessEqual(fixes[0]["x_mm"] + rad, 256.0)

    def test_fast_xml_undo_redo_deferred_flush_and_geometry_sig(self):
        import time as _time
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "base.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            orig_work_dir = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                hub = server.WorkspaceHub()
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                hub.orchestrator.cancel_slice = lambda **kw: None

                mesh0 = assembly.load(src, plate_num=1)
                hub._ensure_mesh_poses(mesh0)
                hub.plates = [{
                    "id": "pl_undo_fast",
                    "file": src,
                    "plate_num": 1,
                    "name": "Base",
                    "has_gcode": False,
                    "has_mesh": True,
                    "thumb_file": None,
                    "prediction_s": None,
                    "weight_g": None,
                    "object_count": 1,
                    "_loaded_mesh": mesh0,
                    "_parsed_slice": None,
                    "_lint_report": None,
                    "_layer_cache": {},
                    "_slice_3d_cache": None,
                }]
                hub.state["active_plate_id"] = "pl_undo_fast"
                hub.state["print_file"] = src
                hub.state["plate"] = 1
                hub.print_loaded_mesh = mesh0
                pin0 = hub.add_pin({
                    "mode": "print", "plate_id": "pl_undo_fast", "plate_view": "3d_model",
                    "x": 0.0, "y": 0.0, "z": 10.0, "part_id": mesh0["parts"][0]["id"],
                    "title": "Pin 1",
                })

                st0 = hub.snapshot_state()
                geo_sig_0 = st0["geometry_sig"]
                print_sig_0 = st0["print_sig"]
                self.assertTrue(geo_sig_0)
                self.assertFalse(st0["can_undo"])
                self.assertFalse(st0["can_redo"])

                # 1. First drag creates PlateWorkingSession & defers disk flush (<200ms even with initial copy)
                res_mv = hub.plate_edit("transform", {
                    "plate_id": "pl_undo_fast",
                    "transforms": [{"part_id": mesh0["parts"][0]["id"], "dx_mm": 30.0, "dy_mm": -15.0, "rot_z_deg": 45.0}],
                })
                self.assertTrue(res_mv["ok"])
                sess = hub.plate_sessions[src]
                self.assertTrue(sess.is_dirty())
                st1 = res_mv["state"]
                # geometry_sig MUST stay identical across initial session creation & XML pose edit!
                self.assertEqual(st1["geometry_sig"], geo_sig_0)
                self.assertNotEqual(st1["print_sig"], print_sig_0)
                self.assertTrue(st1["can_undo"])
                self.assertFalse(st1["can_redo"])

                meta1 = hub.print_meta("pl_undo_fast")
                for p in meta1["parts"]:
                    self.assertAlmostEqual(p["pose"]["cx"], 158.0, places=2)
                    self.assertAlmostEqual(p["pose"]["cy"], 113.0, places=2)
                    self.assertAlmostEqual(p["pose"]["rot_z_deg"], 45.0, places=2)
                moved_pin = next(p for p in hub.state["pins"] if p["id"] == pin0["id"])
                self.assertAlmostEqual(moved_pin["x"], 30.0, places=2)
                self.assertAlmostEqual(moved_pin["y"], -15.0, places=2)

                # 2. Fast XML Undo (<50ms, zero disk rewrite, geometry_sig unchanged, pose + pins restored!)
                t0 = _time.perf_counter()
                res_u = hub.plate_edit("undo", {"plate_id": "pl_undo_fast"})
                dt_undo_ms = (_time.perf_counter() - t0) * 1000.0
                self.assertTrue(res_u["ok"])
                self.assertEqual(res_u["kind"], "xml")
                self.assertLess(dt_undo_ms, 50.0)
                st2 = res_u["state"]
                self.assertEqual(st2["geometry_sig"], geo_sig_0)
                self.assertFalse(st2["can_undo"])
                self.assertTrue(st2["can_redo"])
                meta2 = hub.print_meta("pl_undo_fast")
                for p in meta2["parts"]:
                    self.assertAlmostEqual(p["pose"]["cx"], 128.0, places=2)
                    self.assertAlmostEqual(p["pose"]["cy"], 128.0, places=2)
                    self.assertAlmostEqual(p["pose"]["rot_z_deg"], 0.0, places=2)
                restored_pin = next(p for p in hub.state["pins"] if p["id"] == pin0["id"])
                self.assertAlmostEqual(restored_pin["x"], 0.0, places=2)
                self.assertAlmostEqual(restored_pin["y"], 0.0, places=2)

                # 3. Fast XML Redo (<50ms, zero disk rewrite, geometry_sig unchanged, pose + pins re-applied!)
                t1 = _time.perf_counter()
                res_r = hub.plate_edit("redo", {"plate_id": "pl_undo_fast"})
                dt_redo_ms = (_time.perf_counter() - t1) * 1000.0
                self.assertTrue(res_r["ok"])
                self.assertEqual(res_r["kind"], "xml")
                self.assertLess(dt_redo_ms, 50.0)
                st3 = res_r["state"]
                self.assertEqual(st3["geometry_sig"], geo_sig_0)
                self.assertTrue(st3["can_undo"])
                self.assertFalse(st3["can_redo"])
                meta3 = hub.print_meta("pl_undo_fast")
                for p in meta3["parts"]:
                    self.assertAlmostEqual(p["pose"]["cx"], 158.0, places=2)
                    self.assertAlmostEqual(p["pose"]["cy"], 113.0, places=2)
                    self.assertAlmostEqual(p["pose"]["rot_z_deg"], 45.0, places=2)
                redone_pin = next(p for p in hub.state["pins"] if p["id"] == pin0["id"])
                self.assertAlmostEqual(redone_pin["x"], 30.0, places=2)
                self.assertAlmostEqual(redone_pin["y"], -15.0, places=2)

                # 4. Write-behind flush writes exact moved+rotated transform to working.3mf without changing geometry_sig
                sess.flush_to_disk(wait=True)
                self.assertFalse(sess.is_dirty())
                self.assertEqual(hub.snapshot_state()["geometry_sig"], geo_sig_0)
                loaded_disk = assembly.load(sess.working_path, plate_num=1)
                self.assertAlmostEqual(loaded_disk["parts"][0]["center"][0], 158.0, places=2)
                self.assertAlmostEqual(loaded_disk["parts"][0]["center"][1], 113.0, places=2)

                # 5. Visibility edit + Undo stays XML-only with identical geometry_sig
                res_v = hub.plate_edit("visibility", {
                    "plate_id": "pl_undo_fast",
                    "part_ids": [mesh0["parts"][0]["id"]],
                    "hidden": True,
                })
                self.assertTrue(res_v["ok"])
                self.assertEqual(res_v["state"]["geometry_sig"], geo_sig_0)
                self.assertTrue(all(p.get("hidden") for p in hub.print_meta("pl_undo_fast")["parts"]))
                res_vu = hub.plate_edit("undo", {"plate_id": "pl_undo_fast"})
                self.assertEqual(res_vu["kind"], "xml")
                self.assertEqual(res_vu["state"]["geometry_sig"], geo_sig_0)
                self.assertTrue(all(not p.get("hidden") for p in hub.print_meta("pl_undo_fast")["parts"]))

                # 6. Structural edit (duplicate) increments geometry_rev & structural Undo restores it
                res_dup = hub.plate_edit("duplicate", {
                    "plate_id": "pl_undo_fast",
                    "part_ids": [mesh0["parts"][0]["id"]],
                    "count": 2,
                    "auto_pack": True,
                })
                self.assertTrue(res_dup["ok"])
                self.assertNotEqual(res_dup["state"]["geometry_sig"], geo_sig_0)
                self.assertEqual(len(hub.print_meta("pl_undo_fast")["parts"]), 4)

                res_dup_undo = hub.plate_edit("undo", {"plate_id": "pl_undo_fast"})
                self.assertTrue(res_dup_undo["ok"])
                self.assertEqual(res_dup_undo["kind"], "file")
                self.assertNotEqual(res_dup_undo["state"]["geometry_sig"], res_dup["state"]["geometry_sig"])
                self.assertEqual(len(hub.print_meta("pl_undo_fast")["parts"]), 2)
            finally:
                if orig_work_dir is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work_dir

    def test_failed_background_save_surfaces_error_and_retry_recovers(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "base.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            orig_work_dir = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            orig_rewrite = plate_ops._atomic_rewrite_3mf
            try:
                events = []
                hub = server.WorkspaceHub()
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda ev, payload: events.append((ev, payload))
                hub.orchestrator.cancel_slice = lambda **kw: None
                hub.open_file(src, world="print")
                pid = hub.plates[0]["id"]
                part_id = hub.print_meta(pid)["parts"][0]["id"]

                # 1. Deferred move succeeds in RAM + writes fsynced 5 KB journal
                res_mv = hub.plate_edit("transform", {
                    "plate_id": pid,
                    "transforms": [{"part_id": part_id, "dx_mm": 22.0, "dy_mm": -12.0}],
                })
                self.assertTrue(res_mv["ok"])
                sess = hub.plate_sessions[src]
                # Cancel timer so we control exact flush timing deterministically
                if sess._flush_timer is not None:
                    sess._flush_timer.cancel()
                self.assertTrue(os.path.isfile(sess.journal_path))
                self.assertEqual(sess.get_save_status()["state"], "saving")

                # 2. Inject disk-full OSError into background flush -> must NOT be silent, must NOT corrupt working.3mf
                def _boom(*args, **kwargs):
                    raise OSError(28, "No space left on device")

                plate_ops._atomic_rewrite_3mf = _boom
                events.clear()
                sess._bg_flush_once()
                if sess._flush_timer is not None:
                    sess._flush_timer.cancel()

                st_err = hub.snapshot_state()
                self.assertEqual(st_err["save_status"]["state"], "error")
                self.assertIn("No space left on device", st_err["save_status"]["error"])
                self.assertTrue(any(ev == "state" and p.get("save_status", {}).get("state") == "error" for ev, p in events))
                # working.3mf stays valid & uncorrupted, journal stays intact, no leaked .flush.*.tmp files
                self.assertTrue(plate_ops.validate_3mf_zip(sess.working_path))
                self.assertTrue(os.path.isfile(sess.journal_path))
                self.assertEqual([f for f in os.listdir(sess.work_dir) if ".flush." in f], [])

                # 3. Retry Save after disk space returns -> recovers cleanly to 'saved', removes journal, writes exact coords
                plate_ops._atomic_rewrite_3mf = orig_rewrite
                res_fl = hub.flush_plate(pid)
                self.assertTrue(res_fl["ok"])
                self.assertEqual(res_fl["save_status"]["state"], "saved")
                self.assertIsNone(res_fl["save_status"]["error"])
                self.assertFalse(sess.is_dirty())
                self.assertFalse(os.path.isfile(sess.journal_path))
                loaded = assembly.load(sess.working_path, plate_num=1)
                self.assertAlmostEqual(loaded["parts"][0]["center"][0], 150.0, places=2)
                self.assertAlmostEqual(loaded["parts"][0]["center"][1], 116.0, places=2)

                # 4. Journal write failure fails loudly WITHOUT mutating RAM or popping undo_stack
                rev_before = sess.revision
                undo_len_before = len(sess.undo_stack)
                redo_len_before = len(sess.redo_stack)
                orig_jwrite = sess._write_journal_locked
                def _jboom(*a, **kw):
                    raise OSError(28, "Disk full during journal write")
                sess._write_journal_locked = _jboom
                try:
                    with self.assertRaises(OSError):
                        sess.transform_parts(1, [{"part_id": part_id, "dx_mm": 5.0}], known_parts=hub._known_parts_from_mesh(hub.print_loaded_mesh), defer_disk=True)
                    self.assertEqual(sess.revision, rev_before)
                    self.assertEqual(len(sess.undo_stack), undo_len_before)
                    with self.assertRaises(OSError):
                        sess.undo(defer_disk=True)
                    self.assertEqual(sess.revision, rev_before)
                    self.assertEqual(len(sess.undo_stack), undo_len_before)
                    self.assertEqual(len(sess.redo_stack), redo_len_before)
                finally:
                    sess._write_journal_locked = orig_jwrite
            finally:
                plate_ops._atomic_rewrite_3mf = orig_rewrite
                if orig_work_dir is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work_dir

    def test_hard_crash_before_flush_recovers_from_write_ahead_journal(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "crash_base.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            orig_work_dir = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                hub1 = server.WorkspaceHub()
                hub1._schedule_save_session = lambda immediate=False: None
                hub1.broadcast = lambda *a, **kw: None
                hub1.orchestrator.cancel_slice = lambda **kw: None
                hub1.open_file(src, world="print")
                pid = hub1.plates[0]["id"]
                part_id = hub1.print_meta(pid)["parts"][0]["id"]

                hub1.plate_edit("transform", {
                    "plate_id": pid,
                    "transforms": [{"part_id": part_id, "dx_mm": 35.0, "dy_mm": -20.0, "rot_z_deg": 45.0}],
                })
                sess1 = hub1.plate_sessions[src]
                # Simulate SIGKILL before 1.5s background ZIP flush runs!
                if sess1._flush_timer is not None:
                    sess1._flush_timer.cancel()
                wp = sess1.working_path
                jpath = sess1.journal_path
                self.assertTrue(os.path.isfile(jpath))
                # Confirm working.3mf on disk is STILL at pre-move (128, 128) right before crash recovery
                pre_crash_disk = assembly.load(wp, plate_num=1)
                self.assertAlmostEqual(pre_crash_disk["parts"][0]["center"][0], 128.0, places=2)

                # Fresh WorkspaceHub restarts and opens the persisted working.3mf -> auto-replays journal!
                hub2 = server.WorkspaceHub()
                hub2._schedule_save_session = lambda immediate=False: None
                hub2.broadcast = lambda *a, **kw: None
                hub2.open_file(wp, world="print")
                self.assertFalse(os.path.isfile(jpath))
                recovered_meta = hub2.print_meta(hub2.plates[0]["id"])
                self.assertAlmostEqual(recovered_meta["parts"][0]["center"][0], 163.0, places=2)
                self.assertAlmostEqual(recovered_meta["parts"][0]["center"][1], 108.0, places=2)
                # Confirm 45 deg rotation was also preserved (40x40 square -> ~56.57mm width)
                bb = recovered_meta["parts"][0]["bbox"]
                self.assertAlmostEqual(bb[3] - bb[0], 40.0 * (2 ** 0.5), delta=0.2)
            finally:
                if orig_work_dir is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work_dir

    def test_undo_redo_persists_across_flush_plate_switch_and_restart(self):
        with tempfile.TemporaryDirectory() as td:
            src_a = os.path.join(td, "file_a.3mf")
            src_b = os.path.join(td, "file_b.3mf")
            _make_multi_subpart_3mf(src_a, plate1_xy=(128.0, 128.0))
            _make_multi_subpart_3mf(src_b, plate1_xy=(128.0, 128.0))
            orig_work_dir = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                hub1 = server.WorkspaceHub()
                hub1._schedule_save_session = lambda immediate=False: None
                hub1.broadcast = lambda *a, **kw: None
                hub1.orchestrator.cancel_slice = lambda **kw: None
                hub1.open_file(src_a, world="print")
                hub1.open_file(src_b, world="print", append_plate=True)
                pid_a, pid_b = hub1.plates[0]["id"], hub1.plates[1]["id"]
                hub1.select_plate(pid_a)
                part_id = hub1.print_meta(pid_a)["parts"][0]["id"]

                # Make 2 moves, undo 1 -> undo_stack=1, redo_stack=1
                hub1.plate_edit("transform", {"plate_id": pid_a, "transforms": [{"part_id": part_id, "dx_mm": 20.0}]})
                hub1.plate_edit("transform", {"plate_id": pid_a, "transforms": [{"part_id": part_id, "dx_mm": 15.0}]})
                hub1.plate_edit("undo", {"plate_id": pid_a})
                sess1 = hub1.plate_sessions[src_a]
                wp = sess1.working_path

                # Flush to disk -> undo/redo history stays intact and persists to undo_history.json.gz
                sess1.flush_to_disk(wait=True)
                self.assertTrue(os.path.isfile(sess1.history_path))
                self.assertTrue(hub1.snapshot_state()["can_undo"])
                self.assertTrue(hub1.snapshot_state()["can_redo"])

                # Switch to another .3mf plate and back -> undo/redo history stays intact
                hub1.select_plate(pid_b)
                self.assertFalse(hub1.snapshot_state()["can_undo"])
                hub1.select_plate(pid_a)
                self.assertTrue(hub1.snapshot_state()["can_undo"])
                self.assertTrue(hub1.snapshot_state()["can_redo"])

                # Simulated server restart opening persisted working.3mf -> auto-rehydrates undo & redo stacks!
                hub2 = server.WorkspaceHub()
                hub2._schedule_save_session = lambda immediate=False: None
                hub2.broadcast = lambda *a, **kw: None
                hub2.orchestrator.cancel_slice = lambda **kw: None
                hub2.open_file(wp, world="print")
                pid2 = hub2.plates[0]["id"]
                st_boot = hub2.snapshot_state()
                self.assertTrue(st_boot["can_undo"])
                self.assertTrue(st_boot["can_redo"])
                # Current pose is +20mm (x=148); Undo restores x=128; Redo restores x=148; Redo again restores x=163!
                self.assertAlmostEqual(hub2.print_meta(pid2)["parts"][0]["center"][0], 148.0, places=2)
                hub2.plate_edit("undo", {"plate_id": pid2})
                self.assertAlmostEqual(hub2.print_meta(pid2)["parts"][0]["center"][0], 128.0, places=2)
                hub2.plate_edit("redo", {"plate_id": pid2})
                self.assertAlmostEqual(hub2.print_meta(pid2)["parts"][0]["center"][0], 148.0, places=2)
                hub2.plate_edit("redo", {"plate_id": pid2})
                self.assertAlmostEqual(hub2.print_meta(pid2)["parts"][0]["center"][0], 163.0, places=2)

                # Regression: background flush on a REOPENED working.3mf must NEVER mutate geometry_sig!
                geo_reopened = hub2.snapshot_state()["geometry_sig"]
                sess2 = hub2.plate_sessions[wp]
                sess2.flush_to_disk(wait=True)
                self.assertEqual(hub2.snapshot_state()["geometry_sig"], geo_reopened)
                hub2.plate_edit("undo", {"plate_id": pid2})
                self.assertEqual(hub2.snapshot_state()["geometry_sig"], geo_reopened)
                sess2.flush_to_disk(wait=True)
                self.assertEqual(hub2.snapshot_state()["geometry_sig"], geo_reopened)
            finally:
                if orig_work_dir is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work_dir

    def test_update_pin_reposition_fields(self):
        hub = server.WorkspaceHub()
        hub._schedule_save_session = lambda immediate=False: None
        hub.broadcast = lambda *a, **kw: None
        pin = hub.add_pin({
            "mode": "print",
            "plate_id": "pl_test000001",
            "plate_view": "3d_model",
            "x": 10.0, "y": -5.0, "z": 14.0,
            "nx": 0.0, "ny": 0.0, "nz": 1.0,
            "part_id": "part_a",
            "part_name": "base",
            "side": "Top",
            "title": "Seam check",
            "note": "Check edge",
        })
        updated, st = hub.update_pin(pin["id"], {
            "x": 22.3456, "y": 11.1234, "z": 7.5,
            "nx": 1.0, "ny": 0.0, "nz": 0.0,
            "part_id": "part_b",
            "part_name": "stripe",
            "side": "Right",
            "plate_view": "3d_sliced",
            "layer": 18,
            "seg_in_layer": 42,
            "camera": {"pos": [1.111, 2.222, 3.333], "target": [0.0, 1.0, 0.0], "fov": 40},
        })
        self.assertIsNotNone(updated)
        self.assertEqual(updated["title"], "Seam check")
        self.assertEqual(updated["note"], "Check edge")
        self.assertAlmostEqual(updated["x"], 22.346, places=3)
        self.assertAlmostEqual(updated["y"], 11.123, places=3)
        self.assertAlmostEqual(updated["z"], 7.5, places=3)
        self.assertAlmostEqual(updated["nx"], 1.0, places=4)
        self.assertEqual(updated["part_id"], "part_b")
        self.assertEqual(updated["part_name"], "stripe")
        self.assertEqual(updated["side"], "Right")
        self.assertEqual(updated["plate_view"], "3d_sliced")
        self.assertEqual(updated["layer"], 18)
        self.assertEqual(updated["seg_in_layer"], 42)
        self.assertEqual(updated["camera"], {"pos": [1.11, 2.22, 3.33], "target": [0.0, 1.0, 0.0], "fov": 40.0})
        self.assertEqual(st["pins"][0]["x"], updated["x"])

    def test_scale_transform_updates_pose_bbox_pins_and_undo_redo(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "scale_test.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            hub = server.WorkspaceHub()
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            hub.orchestrator.cancel_slice = lambda **kw: None
            hub.open_file(src, world="print")
            pid = hub.plates[0]["id"]
            pm0 = hub.print_meta(pid)
            p0 = pm0["parts"][0]
            part_id = p0["id"]
            geo_sig0 = hub.snapshot_state()["geometry_sig"]
            w0 = p0["bbox"][3] - p0["bbox"][0]
            h0 = p0["bbox"][5] - p0["bbox"][2]

            # Drop a pin on the part at offset (+10, 0, z=10)
            pin = hub.add_pin({
                "mode": "print",
                "plate_id": pid,
                "plate_view": "3d_model",
                "x": 10.0, "y": 0.0, "z": 10.0,
                "part_id": part_id,
                "title": "Pin on scaled part",
            })

            # Scale part by 1.5x -> keeps geometry_sig, updates pose.scale, bbox W/D/H, and pin coords
            res = hub.plate_edit("transform", {
                "plate_id": pid,
                "transforms": [{"part_id": part_id, "scale": 1.5}],
            })
            self.assertTrue(res["ok"])
            self.assertEqual(res["state"]["geometry_sig"], geo_sig0)
            pm1 = hub.print_meta(pid)
            p1 = pm1["parts"][0]
            self.assertAlmostEqual(p1["pose"]["scale"], 1.5, places=4)
            self.assertAlmostEqual(p1["bbox"][3] - p1["bbox"][0], w0 * 1.5, places=2)
            self.assertAlmostEqual(p1["bbox"][5] - p1["bbox"][2], h0 * 1.5, places=2)
            self.assertAlmostEqual(p1["bbox"][2], 0.0, places=3)  # stays flat on bed z=0
            pin1 = next(x for x in hub.state["pins"] if x["id"] == pin["id"])
            self.assertAlmostEqual(pin1["x"], 15.0, places=2)
            self.assertAlmostEqual(pin1["z"], 15.0, places=2)

            # Flush to disk and verify reloaded 3MF matches scaled dimensions exactly
            sess = hub.plate_sessions[src]
            sess.flush_to_disk(wait=True)
            reloaded = assembly.load(sess.working_path, plate_num=1)
            rp0 = reloaded["parts"][0]
            self.assertAlmostEqual(rp0["bbox"][3] - rp0["bbox"][0], w0 * 1.5, places=2)
            self.assertAlmostEqual(rp0["bbox"][5] - rp0["bbox"][2], h0 * 1.5, places=2)

            # Instant XML Undo restores 1.0x pose & pin; Redo restores 1.5x pose & pin without geometry reload
            u_res = hub.plate_edit("undo", {"plate_id": pid})
            self.assertEqual(u_res["state"]["geometry_sig"], geo_sig0)
            self.assertAlmostEqual(hub.print_meta(pid)["parts"][0]["pose"]["scale"], 1.0, places=4)
            pin_u = next(x for x in hub.state["pins"] if x["id"] == pin["id"])
            self.assertAlmostEqual(pin_u["x"], 10.0, places=2)
            self.assertAlmostEqual(pin_u["z"], 10.0, places=2)

            r_res = hub.plate_edit("redo", {"plate_id": pid})
            self.assertEqual(r_res["state"]["geometry_sig"], geo_sig0)
            self.assertAlmostEqual(hub.print_meta(pid)["parts"][0]["pose"]["scale"], 1.5, places=4)
            pin_r = next(x for x in hub.state["pins"] if x["id"] == pin["id"])
            self.assertAlmostEqual(pin_r["x"], 15.0, places=2)
            self.assertAlmostEqual(pin_r["z"], 15.0, places=2)

    def test_non_uniform_scale_rot90_pins_undo_redo_and_flush(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "non_uniform_scale.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            hub = server.WorkspaceHub()
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            hub.orchestrator.cancel_slice = lambda **kw: None
            hub.open_file(src, world="print")
            pid = hub.plates[0]["id"]
            p0 = hub.print_meta(pid)["parts"][0]
            part_id = p0["id"]
            geo_sig0 = hub.snapshot_state()["geometry_sig"]
            w0 = p0["bbox"][3] - p0["bbox"][0]
            d0 = p0["bbox"][4] - p0["bbox"][1]
            h0 = p0["bbox"][5] - p0["bbox"][2]

            pin = hub.add_pin({
                "mode": "print",
                "plate_id": pid,
                "plate_view": "3d_model",
                "x": 10.0, "y": 5.0, "z": 10.0,
                "part_id": part_id,
                "title": "Fit pin",
            })

            # Non-uniform scale: X * 1.25, Y * 0.8, Z * 1.5
            res = hub.plate_edit("transform", {
                "plate_id": pid,
                "transforms": [{"part_id": part_id, "scale_x": 1.25, "scale_y": 0.8, "scale_z": 1.5}],
            })
            self.assertTrue(res["ok"])
            self.assertEqual(res["state"]["geometry_sig"], geo_sig0)
            p1 = hub.print_meta(pid)["parts"][0]
            self.assertAlmostEqual(p1["pose"]["scale_x"], 1.25, places=4)
            self.assertAlmostEqual(p1["pose"]["scale_y"], 0.8, places=4)
            self.assertAlmostEqual(p1["pose"]["scale_z"], 1.5, places=4)
            self.assertAlmostEqual(p1["bbox"][3] - p1["bbox"][0], w0 * 1.25, places=2)
            self.assertAlmostEqual(p1["bbox"][4] - p1["bbox"][1], d0 * 0.8, places=2)
            self.assertAlmostEqual(p1["bbox"][5] - p1["bbox"][2], h0 * 1.5, places=2)
            pin1 = next(x for x in hub.state["pins"] if x["id"] == pin["id"])
            self.assertAlmostEqual(pin1["x"], 12.5, places=2)
            self.assertAlmostEqual(pin1["y"], 4.0, places=2)
            self.assertAlmostEqual(pin1["z"], 15.0, places=2)

            # Rotate +90° then scale world X by 1.2 -> commutes via local Y swap with zero geometry reload!
            hub.plate_edit("transform", {
                "plate_id": pid,
                "transforms": [{"part_id": part_id, "rot_z_deg": 90.0}],
            })
            res2 = hub.plate_edit("transform", {
                "plate_id": pid,
                "transforms": [{"part_id": part_id, "scale_x": 1.2, "scale_y": 1.0, "scale_z": 1.0}],
            })
            self.assertEqual(res2["state"]["geometry_sig"], geo_sig0)
            p2 = hub.print_meta(pid)["parts"][0]
            # After rot 90°, world W was d0 * 0.8 -> now d0 * 0.8 * 1.2; world D was w0 * 1.25 -> unchanged!
            self.assertAlmostEqual(p2["bbox"][3] - p2["bbox"][0], d0 * 0.8 * 1.2, places=2)
            self.assertAlmostEqual(p2["bbox"][4] - p2["bbox"][1], w0 * 1.25, places=2)
            self.assertAlmostEqual(p2["pose"]["scale_x"], 1.25, places=4)
            self.assertAlmostEqual(p2["pose"]["scale_y"], 0.8 * 1.2, places=4)

            # Flush & reload from disk -> exact match!
            sess = hub.plate_sessions[src]
            sess.flush_to_disk(wait=True)
            reloaded = assembly.load(sess.working_path, plate_num=1)
            rp0 = reloaded["parts"][0]
            self.assertAlmostEqual(rp0["bbox"][3] - rp0["bbox"][0], d0 * 0.8 * 1.2, places=2)
            self.assertAlmostEqual(rp0["bbox"][4] - rp0["bbox"][1], w0 * 1.25, places=2)
            self.assertAlmostEqual(rp0["bbox"][5] - rp0["bbox"][2], h0 * 1.5, places=2)

            # Undo 3x restores original 1.0/1.0/1.0 pose & pin without reload
            for _ in range(3):
                u = hub.plate_edit("undo", {"plate_id": pid})
                self.assertEqual(u["state"]["geometry_sig"], geo_sig0)
            p_back = hub.print_meta(pid)["parts"][0]
            self.assertAlmostEqual(p_back["pose"]["scale_x"], 1.0, places=4)
            self.assertAlmostEqual(p_back["pose"]["scale_y"], 1.0, places=4)
            self.assertAlmostEqual(p_back["pose"]["scale_z"], 1.0, places=4)

    def test_project_hierarchy_close_reopen_pins_and_fs_favorites(self):
        with tempfile.TemporaryDirectory() as td:
            orig_work_dir = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                src_a = os.path.join(td, "crane_demo.3mf")
                src_b = os.path.join(td, "gear_demo.3mf")
                _make_multi_subpart_3mf(src_a, plate1_xy=(128.0, 128.0), plate2_xy=(128.0, 128.0))
                _make_multi_subpart_3mf(src_b, plate1_xy=(128.0, 128.0))

                hub = server.WorkspaceHub()
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                hub.orchestrator.cancel_slice = lambda **kw: None

                # Open two projects appended -> state.projects has 2 distinct project groups
                hub.open_file(src_a, world="print", append_plate=True)
                hub.open_file(src_b, world="print", append_plate=True)
                st = hub.snapshot_state()
                self.assertEqual(len(st["projects"]), 2)
                proj_a = next(p for p in st["projects"] if p["source_file"] == os.path.abspath(src_a))
                proj_b = next(p for p in st["projects"] if p["source_file"] == os.path.abspath(src_b))
                self.assertEqual(proj_a["name"], "crane demo")
                self.assertEqual(proj_a["plate_count"], 2)
                self.assertEqual(proj_b["plate_count"], 1)

                # Add a pin to Project A -> scoped count increments on Project A only
                pin_a = hub.add_pin({
                    "mode": "print",
                    "plate_id": proj_a["plate_ids"][0],
                    "plate_view": "3d_model",
                    "x": 5.0, "y": 5.0, "z": 10.0,
                    "title": "Crane check",
                })
                st_pin = hub.snapshot_state()
                pa_after = next(p for p in st_pin["projects"] if p["id"] == proj_a["id"])
                pb_after = next(p for p in st_pin["projects"] if p["id"] == proj_b["id"])
                self.assertEqual(pa_after["pin_count"], 1)
                self.assertEqual(pb_after["pin_count"], 0)

                # Edit Project A so it creates a working copy, then Close Project A
                part_a = hub.print_meta(proj_a["plate_ids"][0])["parts"][0]["id"]
                hub.plate_edit("transform", {
                    "plate_id": proj_a["plate_ids"][0],
                    "transforms": [{"part_id": part_a, "dx_mm": 18.0}],
                })
                c_res = hub.close_project(proj_a["id"])
                self.assertTrue(c_res["ok"])
                self.assertEqual(len(c_res["state"]["projects"]), 1)
                self.assertEqual(c_res["state"]["projects"][0]["id"], proj_b["id"])
                # Project A's pin is hidden while Project A is closed!
                self.assertEqual(len(c_res["state"]["pins"]), 0)
                # Project A appears in Recent Projects with has_working_edits=True
                rec = hub.list_recent_projects()["recent"]
                rec_a = next(r for r in rec if r["path"] == os.path.abspath(src_a))
                self.assertFalse(rec_a["is_open"])
                self.assertTrue(rec_a["has_working_edits"])

                # Reopen Project A -> resumes working copy edits AND restores stashed pin!
                st_re = hub.open_file(src_a, world="print", append_plate=True)
                self.assertEqual(len(st_re["projects"]), 2)
                self.assertTrue(any(p["id"] == pin_a["id"] for p in st_re["pins"]))
                pa_re = next(p for p in st_re["projects"] if p["id"] == proj_a["id"])
                self.assertTrue(pa_re["can_revert"])
                self.assertAlmostEqual(hub.print_meta(pa_re["plate_ids"][0])["parts"][0]["center"][0], 146.0, places=2)

                # Revert Project A to original -> restores original x=128.0
                rev_res = hub.revert_project(proj_a["id"])
                self.assertTrue(rev_res["reverted"])
                pa_rev = next(p for p in rev_res["state"]["projects"] if p["id"] == proj_a["id"])
                self.assertAlmostEqual(hub.print_meta(pa_rev["plate_ids"][0])["parts"][0]["center"][0], 128.0, places=2)

                # Host FS browser + up to 10 favorite folders cap
                listing = hub.fs_list(td)
                self.assertEqual(listing["path"], os.path.realpath(os.path.abspath(td)))
                self.assertEqual(len(listing["files"]), 2)
                for i in range(10):
                    sub = os.path.join(td, f"fav_{i}")
                    os.makedirs(sub, exist_ok=True)
                    fav_res = hub.fs_add_favorite(sub)
                    self.assertEqual(len(fav_res["favorites"]), i + 1)
                sub_extra = os.path.join(td, "fav_10")
                os.makedirs(sub_extra, exist_ok=True)
                with self.assertRaises(ValueError):
                    hub.fs_add_favorite(sub_extra)
                rem_res = hub.fs_remove_favorite(os.path.join(td, "fav_0"))
                self.assertEqual(len(rem_res["favorites"]), 9)
            finally:
                if orig_work_dir is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work_dir

    def test_flush_all_sessions_flushes_dirty_plate_to_disk(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "flush_all_base.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            orig_work_dir = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                sess_path = os.path.join(td, "workspace_session.json")
                hub = server.WorkspaceHub()
                hub._persist_path = sess_path
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                hub.orchestrator.cancel_slice = lambda **kw: None
                hub.open_file(src, world="print")
                pid = hub.plates[0]["id"]
                part_id = hub.print_meta(pid)["parts"][0]["id"]

                res_mv = hub.plate_edit("transform", {
                    "plate_id": pid,
                    "transforms": [{"part_id": part_id, "dx_mm": 24.0, "dy_mm": -16.0}],
                })
                self.assertTrue(res_mv["ok"])
                sess = hub.plate_sessions[src]
                if sess._flush_timer is not None:
                    sess._flush_timer.cancel()
                self.assertTrue(sess.is_dirty())
                self.assertFalse(os.path.isfile(sess_path))
                # Before flush_all_sessions, working.3mf on disk still has the original coordinates
                pre_disk = assembly.load(sess.working_path, plate_num=1)
                self.assertAlmostEqual(pre_disk["parts"][0]["center"][0], 128.0, places=2)

                hub.flush_all_sessions()
                self.assertFalse(sess.is_dirty())
                self.assertTrue(os.path.isfile(sess.history_path))
                self.assertTrue(os.path.isfile(sess_path))
                with open(sess_path, "r", encoding="utf-8") as sf:
                    persisted = json.load(sf)
                self.assertEqual(len(persisted.get("plates") or []), 1)
                self.assertEqual(persisted["plates"][0].get("id"), pid)
                self.assertEqual(persisted.get("active_plate_file"), sess.working_path)
                post_disk = assembly.load(sess.working_path, plate_num=1)
                self.assertAlmostEqual(post_disk["parts"][0]["center"][0], 152.0, places=2)
                self.assertAlmostEqual(post_disk["parts"][0]["center"][1], 112.0, places=2)
            finally:
                if orig_work_dir is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work_dir

    def test_flush_error_does_not_hold_io_lock_during_notify(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "deadlock_check.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            orig_work_dir = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                lock_held_from_other_thread = []
                sess_ref = [None]

                def _on_save_change(session_obj, status):
                    if status.get("state") != "error":
                        return
                    # RLock is reentrant on the same thread; probe from a sibling thread to prove it is NOT held.
                    result = []

                    def _probe():
                        acquired = session_obj._io_lock.acquire(blocking=False)
                        if acquired:
                            session_obj._io_lock.release()
                        result.append(not acquired)

                    th = threading.Thread(target=_probe)
                    th.start()
                    th.join(timeout=2.0)
                    lock_held_from_other_thread.append(result[0] if result else True)

                sess = plate_ops.PlateWorkingSession(src, on_save_state_change=_on_save_change)
                sess_ref[0] = sess
                sess.transform_parts(
                    1,
                    [{"object_id": "10", "instance_id": "0", "dx_mm": 10.0, "dy_mm": 0.0}],
                    defer_disk=True,
                )
                if sess._flush_timer is not None:
                    sess._flush_timer.cancel()

                orig_replace = plate_ops.os.replace
                def _boom_replace(a, b):
                    if b == sess.working_path:
                        raise OSError("simulated atomic replace failure")
                    return orig_replace(a, b)
                plate_ops.os.replace = _boom_replace
                try:
                    with self.assertRaises(OSError):
                        sess.flush_to_disk(wait=True)
                finally:
                    plate_ops.os.replace = orig_replace

                self.assertEqual(lock_held_from_other_thread, [False])
                self.assertEqual(sess.save_state, "error")
            finally:
                if orig_work_dir is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work_dir

    def test_generic_3mf_promotion_preserves_bed_colors_and_adds_bambu_headers(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "generic_grid.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(222.0, 222.0))
            with zipfile.ZipFile(src, "r") as zin:
                entries = {n: zin.read(n) for n in zin.namelist()}
            entries["Metadata/project_settings.config"] = (
                '{"filament_colour":["#3B82F6","#F97316"],"filament_type":["PLA","PLA"],"curr_bed_type":"Textured PEI Plate"}'
            ).encode("utf-8")
            with zipfile.ZipFile(src, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for fn, data in entries.items():
                    zout.writestr(fn, data)

            out_dir = os.path.join(td, "work")
            os.makedirs(out_dir, exist_ok=True)
            sys_dir = slicer._bambu_system_profile_dir()
            promo_path, eff_settings, eff_filaments, orig_colors = slicer._default_cli_presets_for_unconfigured_3mf(
                src, out_dir
            )
            if sys_dir:
                self.assertNotEqual(promo_path, src)
                self.assertTrue(os.path.isfile(promo_path))
                self.assertEqual(orig_colors, ["#3B82F6", "#F97316"])
                self.assertEqual(len(eff_filaments), 2)
                with zipfile.ZipFile(promo_path, "r") as zp:
                    m_xml = zp.read("3D/3dmodel.model").decode("utf-8")
                    self.assertIn('name="BambuStudio:3mfVersion"', m_xml)
                    self.assertIn('name="Application"', m_xml)
                    p_cfg = json.loads(zp.read("Metadata/project_settings.config").decode("utf-8"))
                    self.assertEqual(p_cfg.get("curr_bed_type"), "Textured PEI Plate")
                    self.assertEqual(p_cfg.get("filament_colour"), ["#3B82F6", "#F97316"])
                    self.assertIn("256x256", p_cfg.get("printable_area") or [])
                    self.assertEqual(p_cfg.get("enable_prime_tower"), "1")
                    self.assertTrue(p_cfg.get("printer_settings_id"))
                    self.assertTrue(p_cfg.get("nozzle_diameter"))
                # Distinct per-slot filament JSONs keep colors separate so CLI does not collapse them
                with open(eff_filaments[0], "r", encoding="utf-8") as fh0:
                    f0 = json.load(fh0)
                with open(eff_filaments[1], "r", encoding="utf-8") as fh1:
                    f1 = json.load(fh1)
                self.assertEqual(f0.get("filament_colour"), ["#3B82F6"])
                self.assertEqual(f1.get("filament_colour"), ["#F97316"])
                self.assertNotEqual(f0.get("name"), f1.get("name"))
                p2, s2, f2, c2 = slicer._default_cli_presets_for_unconfigured_3mf(promo_path, out_dir)
                self.assertEqual(p2, promo_path)
                self.assertIsNone(s2)
                self.assertIsNone(f2)
                self.assertEqual(c2, [])

    def test_prime_tower_compute_collision_autofix_and_xml_toggle(self):
        # Single-color plate: enabled by default, but not needed/active
        one_color = [{"id": "p1", "object_id": "1", "name": "Part A", "extruder": 1, "bbox": [20, 220, 0, 44, 240, 12]}]
        pt1 = layout.compute_prime_tower(one_color, cfg={}, plate_num=1)
        self.assertTrue(pt1["enabled"])
        self.assertFalse(pt1["needed"])
        self.assertFalse(pt1["active"])
        self.assertEqual(layout.detect_plate_violations(one_color, prime_tower=pt1), [])

        # Multi-color plate: active, height = 2nd-tallest extruder Z, detects collision at default (15, 220)
        two_color = [
            {"id": "p1", "object_id": "1", "name": "Hex Nut #31", "extruder": 1, "bbox": [20, 212, 0, 44, 232, 9]},
            {"id": "p2", "object_id": "2", "name": "Gear Hub #02", "extruder": 2, "bbox": [110, 110, 0, 140, 140, 24]},
        ]
        pt2 = layout.compute_prime_tower(two_color, cfg={}, plate_num=1)
        self.assertTrue(pt2["active"])
        self.assertAlmostEqual(pt2["height_mm"], 9.0, places=2)
        viols = layout.detect_plate_violations(two_color, prime_tower=pt2)
        self.assertEqual(len(viols), 1)
        self.assertEqual(viols[0]["kind"], "prime_tower_collision")
        self.assertEqual(viols[0]["part_name"], "Hex Nut #31")

        # Autofix moves colliding part cleanly out of the prime tower footprint
        fixes = layout.compute_autofix_transforms(two_color, prime_tower=pt2)
        self.assertEqual(len(fixes), 1)
        moved_p1 = dict(two_color[0])
        dx = fixes[0]["dx_mm"]
        dy = fixes[0]["dy_mm"]
        moved_p1["bbox"] = [20 + dx, 212 + dy, 0, 44 + dx, 232 + dy, 9]
        self.assertEqual(layout.detect_plate_violations([moved_p1, two_color[1]], prime_tower=pt2), [])

        # Instant XML toggle + Undo/Redo on WorkspaceHub preserves geometry_sig
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "pt_toggle.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(32.0, 222.0))
            hub = server.WorkspaceHub()
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            hub.orchestrator.cancel_slice = lambda **kw: None
            hub.open_file(src, world="print")
            pid = hub.plates[0]["id"]
            geo0 = hub.snapshot_state()["geometry_sig"]
            pm0 = hub.print_meta(pid)
            self.assertTrue(pm0["prime_tower"]["enabled"])

            r_off = hub.plate_edit("prime_tower", {"plate_id": pid, "enabled": False})
            self.assertTrue(r_off["ok"])
            self.assertEqual(r_off["state"]["geometry_sig"], geo0)
            self.assertFalse(hub.print_meta(pid)["prime_tower"]["enabled"])

            r_undo = hub.plate_edit("undo", {"plate_id": pid})
            self.assertEqual(r_undo["state"]["geometry_sig"], geo0)
            self.assertTrue(hub.print_meta(pid)["prime_tower"]["enabled"])

            r_redo = hub.plate_edit("redo", {"plate_id": pid})
            self.assertEqual(r_redo["state"]["geometry_sig"], geo0)
            self.assertFalse(hub.print_meta(pid)["prime_tower"]["enabled"])

        # Regression: single rigid multi-color object (multiple sub-parts sharing object_id) colliding
        # with prime tower must preserve extruders in _known_parts_from_mesh and Auto-Fix cleanly!
        mesh_multi_sub = {
            "parts": [
                {"id": "p1_5_1", "object_id": "5", "name": "base", "extruder": 1, "color_hex": "#111111", "bbox": [14.5, 14.5, 0.0, 241.2, 241.3, 7.0],
                 "hull_2d": [(128.0, 14.5), (208.0, 48.0), (241.2, 128.0), (208.0, 208.0), (128.0, 241.3), (48.0, 208.0), (14.5, 128.0), (48.0, 48.0)]},
                {"id": "p2_5_2", "object_id": "5", "name": "stripe", "extruder": 2, "color_hex": "#38BDF8", "bbox": [14.5, 14.5, 2.8, 241.2, 241.3, 4.2]},
            ]
        }
        grouped = server.WorkspaceHub._known_parts_from_mesh(mesh_multi_sub)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(sorted(grouped[0]["extruders"]), [1, 2])
        pt_g = layout.compute_prime_tower(grouped, cfg={"enable_prime_tower": "1", "wipe_tower_x": ["26"], "wipe_tower_y": ["206"]}, plate_num=1)
        self.assertTrue(pt_g["active"])
        self.assertTrue(layout.detect_plate_violations(grouped, prime_tower=pt_g))
        fixes_g = layout.compute_autofix_transforms(grouped, issue_part_ids=["p1_5_1"], prime_tower=pt_g)
        self.assertEqual(len(fixes_g), 1)
        self.assertGreater(abs(fixes_g[0]["dx_mm"]) + abs(fixes_g[0]["dy_mm"]), 0.5)

    def test_parse_cli_wipe_tower_conflict(self):
        stderr = (
            "[2026-12-23 14:08:59.632] [error] [Print.cpp:2820 process] "
            "gcode path conflicts found between WipeTower and Hex Nut #31\n"
            "[2026-12-23 14:08:59.632] [error] [BambuStudio.cpp:8161 run] plate 1: found slicing result conflict!\n"
        )
        c = slicer._parse_cli_conflict("", stderr)
        self.assertIsNotNone(c)
        self.assertEqual(c["kind"], "prime_tower_collision")
        self.assertEqual(c["part_name"], "Hex Nut #31")
        msg = slicer._format_cli_failure({}, "", stderr, None, 155)
        self.assertEqual(msg, "Prime tower collides with Hex Nut #31")

    def test_prime_tower_bambu_rib_wall_classic_and_sliced_override(self):
        # 1. Rib-wall tower (BambuStudio 2.x default): ignores prime_tower_width=60 and builds square tower!
        bird = [{
            "id": "p1", "object_id": "1", "name": "Bird", "extruder": 1,
            "extruders": [1, 2, 3, 4, 5, 6],
            "bbox": [65.0, 48.0, 0.0, 201.0, 220.0, 158.4],
        }]
        rib_cfg = {
            "enable_prime_tower": "1",
            "prime_tower_rib_wall": "1",
            "prime_tower_rib_width": "8",
            "prime_tower_width": "60",
            "prime_tower_brim_width": "3",
            "prime_tower_infill_gap": "150%",
            "filament_prime_volume": ["30", "30", "30", "30", "30", "30"],
            "layer_height": "0.2",
            "wipe_tower_x": ["191.459"],
            "wipe_tower_y": ["31.9022"],
        }
        pt_rib = layout.compute_prime_tower(bird, cfg=rib_cfg, plate_num=1)
        self.assertTrue(pt_rib["active"])
        self.assertEqual(pt_rib["source"], "estimate")
        # volume = 30 * 5 = 150 -> vol_depth = sqrt(150/0.2*1.5) = 33.54 -> side = 8/sqrt(2) + 33.54 = 39.20
        self.assertAlmostEqual(pt_rib["width_mm"], pt_rib["depth_mm"], places=2)
        self.assertAlmostEqual(pt_rib["width_mm"], 39.2, delta=0.2)
        self.assertAlmostEqual(pt_rib["rect_mm"][0], 191.46, places=2)
        self.assertAlmostEqual(pt_rib["rect_mm"][1], 31.90, places=2)

        # 2. Classic rectangular tower (prime_tower_rib_wall=0) honors prime_tower_width=60 & auto-brim (-1)
        classic_cfg = dict(rib_cfg, prime_tower_rib_wall="0", prime_tower_brim_width="-1")
        pt_cl = layout.compute_prime_tower(bird, cfg=classic_cfg, plate_num=1)
        self.assertAlmostEqual(pt_cl["width_mm"], 60.0, places=2)
        # Height 158.4mm -> min_depth_per_height = 20 + 58.4/150*20 = 27.79mm > vol/(0.2*60)*1.5 = 18.75mm
        self.assertAlmostEqual(pt_cl["depth_mm"], 27.79, delta=0.2)
        self.assertAlmostEqual(pt_cl["brim_mm"], 8.0, places=2)

        # 3. Ground-truth extraction from parsed G-code (exact gcode_inspect.parser 14-tuple layout!)
        def _pt_seg(x0, y0, x1, y1, feat="Prime tower"):
            return (x0, y0, x1, y1, 0.8, 90.0, feat, "", 0, 0.0, 10.0, 220.0, 100.0, 0.2)

        parsed = {
            "layer_nums": [1, 2, 10, 50, 100, 150],
            "layers": {
                1: {"z": 0.2, "height": 0.2, "segs": [_pt_seg(188.4, 28.9, 233.5, 69.0)]},
                2: {"z": 0.4, "height": 0.2, "segs": [_pt_seg(190.1, 30.5, 231.8, 67.3)]},
                10: {"z": 2.0, "height": 0.2, "segs": [_pt_seg(191.5, 31.9, 230.5, 65.9)]},
                50: {"z": 10.0, "height": 0.2, "segs": [_pt_seg(191.5, 31.9, 230.5, 65.9)]},
                100: {"z": 20.0, "height": 0.2, "segs": [_pt_seg(191.5, 31.9, 230.5, 50.0)]},
                150: {"z": 30.0, "height": 0.2, "segs": [_pt_seg(191.5, 31.9, 230.5, 50.0)]},
            },
        }
        actual = layout.extract_sliced_prime_tower(parsed)
        self.assertIsNotNone(actual)
        self.assertEqual(actual["source"], "slice")
        self.assertAlmostEqual(actual["width_mm"], 39.0, places=1)
        self.assertAlmostEqual(actual["depth_mm"], 34.0, places=1)
        self.assertAlmostEqual(actual["height_mm"], 30.0, places=2)
        self.assertAlmostEqual(actual["brim_rect_mm"][0], 188.4, places=1)
        self.assertEqual(len(actual["tiers"]), 2)
        self.assertAlmostEqual(actual["tiers"][0]["z0"], 0.0, places=2)
        self.assertAlmostEqual(actual["tiers"][0]["z1"], 10.0, places=2)
        self.assertAlmostEqual(actual["tiers"][1]["z1"], 30.0, places=2)

        # Merging sliced_tower into compute_prime_tower snaps 1:1 to sliced ground truth
        pt_snap = layout.compute_prime_tower(bird, cfg=rib_cfg, plate_num=1, sliced_tower=actual)
        self.assertEqual(pt_snap["source"], "slice")
        self.assertAlmostEqual(pt_snap["width_mm"], 39.0, places=1)
        self.assertAlmostEqual(pt_snap["depth_mm"], 34.0, places=1)
        self.assertAlmostEqual(pt_snap["height_mm"], 30.0, places=2)
        self.assertEqual(len(pt_snap["tiers"]), 2)

    def test_autofix_two_pass_360_tight_fit(self):
        # Asymmetric large polygon (230mm x 248mm with a deep chamfer ONLY at bottom-right):
        # starts oriented colliding with the back-left prime tower; only rotating ~180° (placing
        # the chamfer around the prime tower while shifting x clear of cutter zone) fits!
        pts = [
            (10.0, 4.0), (110.0, 4.0), (240.0, 134.0),
            (240.0, 252.0), (10.0, 252.0),
        ]
        part = {
            "id": "p1_big_asym",
            "object_id": "99",
            "name": "AsymHelmet",
            "hull_2d": [[x, y] for x, y in pts],
            "bbox": [10.0, 4.0, 0.0, 240.0, 252.0, 120.0],
            "center": [125.0, 128.0, 60.0],
            "hidden": False,
            "parked": False,
        }
        pt_info = {
            "active": True,
            "rect_mm": [10.0, 196.0, 60.0, 246.0],
            "brim_rect_mm": [2.0, 188.0, 68.0, 254.0],
            "height_mm": 120.0,
        }
        self.assertGreater(len(layout.detect_plate_violations([part], prime_tower=pt_info)), 0)
        fixes = layout.compute_autofix_transforms([part], prime_tower=pt_info)
        self.assertEqual(len(fixes), 1)
        fx = fixes[0]
        self.assertTrue(
            layout._verify_autofix_candidate_clear(
                part, fx["x_mm"], fx["y_mm"], fx["rot_z_deg"],
                layout.DEFAULT_BED_MM, layout.DEFAULT_EXCLUDE_MM, pt_info,
            )
        )

    def test_extract_mesh_model_filaments_includes_painted_colors(self):
        mesh = {
            "filament_colours": ["#FFFFFF", "#000000"],
            "filament_types": ["PLA", "PLA"],
            "filament_settings_id": ["Generic PLA - aux off", "Generic PLA - black"],
        }
        # 1. Explicit paint_extruders (from assembly.load)
        parts_ext = [{
            "id": "p1_3_1",
            "extruder": 1,
            "material": "PLA",
            "color_hex": "#FFFFFF",
            "filament": "Generic PLA - aux off",
            "paint_colors": ["#FFFFFF", "#000000"],
            "paint_extruders": [1, 2],
            "hidden": False,
            "parked": False,
        }]
        fils = server.WorkspaceHub._extract_mesh_model_filaments(mesh, parts_ext)
        self.assertEqual([f["extruder"] for f in fils], [1, 2])
        self.assertEqual([f["hex"] for f in fils], ["#FFFFFF", "#000000"])
        self.assertEqual(fils[1]["name"], "Generic PLA - black")

        # 2. Fallback when only paint_colors is present (legacy/cached mesh)
        parts_col = [{k: v for k, v in parts_ext[0].items() if k != "paint_extruders"}]
        fils2 = server.WorkspaceHub._extract_mesh_model_filaments(mesh, parts_col)
        self.assertEqual([f["extruder"] for f in fils2], [1, 2])
        self.assertEqual([f["hex"] for f in fils2], ["#FFFFFF", "#000000"])

    def test_autofix_full_plate_repack_15_gears_on_a1_mini(self):
        # 15 circular 32.6mm gears in a P1S 4x4 grid switched to A1 mini (180x180) with
        # tree supports, 5mm auto-brim, and a rib-wall prime tower must trigger full-plate
        # clean repack with >= 5.5mm inter-part clearance instead of 0.5mm tight-fit cramming.
        cfg = {
            "enable_prime_tower": "1",
            "wipe_tower_x": ["165"],
            "wipe_tower_y": ["215"],
            "prime_tower_width": "35",
            "prime_tower_brim_width": "3",
            "prime_tower_rib_wall": "1",
            "prime_tower_rib_width": "8",
            "prime_tower_fillet_wall": "1",
            "filament_prime_volume": ["45", "45"],
            "filament_is_support": ["1", "0"],
            "layer_height": "0.12",
            "enable_support": "1",
            "support_type": "tree(auto)",
            "support_interface_filament": "1",
            "brim_type": "auto_brim",
            "brim_width": "5",
        }
        self.assertGreaterEqual(layout.recommended_autofix_spacing_mm(cfg), 6.0)
        grid = [(x, y) for y in (68.0, 108.0, 148.0, 188.0) for x in (68.0, 108.0, 148.0, 188.0)][:15]
        parts = []
        r = 16.3
        for idx, (cx, cy) in enumerate(grid, 1):
            hull = [
                [round(cx + r * math.cos(math.radians(a)), 3), round(cy + r * math.sin(math.radians(a)), 3)]
                for a in range(0, 360, 20)
            ]
            parts.append({
                "id": "p%d_%d_1" % (idx, idx + 1),
                "object_id": str(idx + 1),
                "name": "Gear",
                "hull_2d": hull,
                "bbox": [cx - r, cy - r, 0.0, cx + r, cy + r, 21.5],
                "center": [cx, cy, 10.75],
                "extruder": 2,
                "hidden": False,
                "parked": False,
            })
        pt = layout.compute_prime_tower(parts, cfg=cfg, plate_num=1, bed_mm=(180.0, 180.0))
        self.assertTrue(pt["active"])
        # Rib-wall prime tower must include prime_tower_width (35mm) + rib overhang (~40.66mm) and stay inside 180x180
        self.assertGreaterEqual(pt["width_mm"], 39.0)
        self.assertLessEqual(pt["brim_rect_mm"][2], 180.0)
        self.assertLessEqual(pt["brim_rect_mm"][3], 180.0)
        fixes = layout.compute_autofix_transforms(
            parts,
            bed_mm=(180.0, 180.0),
            exclude_mm=(0.0, 0.0, 0.0, 0.0),
            spacing_mm=layout.recommended_autofix_spacing_mm(cfg),
            prime_tower=pt,
        )
        self.assertEqual(len(fixes), 15)
        for i in range(len(fixes)):
            for j in range(i + 1, len(fixes)):
                dist = math.hypot(fixes[i]["x_mm"] - fixes[j]["x_mm"], fixes[i]["y_mm"] - fixes[j]["y_mm"]) - (2.0 * r)
                self.assertGreaterEqual(dist, 5.5, "Gears crammed too tightly: %.2fmm" % dist)

    def test_cli_retarget_printer_rewrites_bed_and_slice_key_isolates_models(self):
        from gui import slicer as gui_slicer
        from workspace import print_pipeline

        # Slice key separates different printer models
        k_p1s = print_pipeline.build_slice_key("sig1", 1, "Textured PEI Plate", False, [], [], printer_model="P1S")
        k_a1m = print_pipeline.build_slice_key("sig1", 1, "Textured PEI Plate", False, [], [], printer_model="A1_MINI")
        self.assertNotEqual(k_p1s, k_a1m)
        self.assertEqual(gui_slicer.normalize_printer_model("Bambu Lab A1 mini"), "A1_MINI")
        self.assertEqual(gui_slicer.normalize_printer_model("N1"), "A1_MINI")

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "p1s_proj.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(90.0, 90.0))
            # Embed P1S project_settings.config
            p1s_cfg = {
                "printer_model": "Bambu Lab P1S",
                "printer_settings_id": "Bambu Lab P1S 0.4 nozzle",
                "nozzle_diameter": ["0.4"],
                "printable_area": ["0x0", "256x0", "256x256", "0x256"],
                "bed_exclude_area": ["0x0", "18x0", "18x28", "0x28"],
                "printable_height": "250",
                "wipe_tower_x": ["165.0"],
                "wipe_tower_y": ["215.0"],
            }
            plate_ops._atomic_rewrite_3mf(
                src, src, {"Metadata/project_settings.config": json.dumps(p1s_cfg).encode("utf-8")}
            )
            pt_a1m = {
                "active": True,
                "rect_mm": [134.34, 131.84, 175.0, 172.5],
                "wipe_tower_xy": [134.34, 134.34],
                "brim_mm": 3.0,
            }
            out_path, settings = gui_slicer._apply_target_printer_for_cli(
                src, 1, td,
                printer_model="A1_MINI",
                bed_mm=(180.0, 180.0),
                exclude_mm=(0.0, 0.0, 0.0, 0.0),
                prime_tower=pt_a1m,
            )
            self.assertNotEqual(out_path, src)
            with zipfile.ZipFile(out_path, "r") as z:
                rcfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8"))
            self.assertEqual(rcfg["printable_area"], ["0x0", "180x0", "180x180", "0x180"])
            self.assertEqual(rcfg["bed_exclude_area"], [])
            self.assertAlmostEqual(float(rcfg["wipe_tower_x"][0]), 134.34, places=2)
            self.assertAlmostEqual(float(rcfg["wipe_tower_y"][0]), 134.34, places=2)
            if settings:
                self.assertTrue(any("A1 mini" in os.path.basename(p) for p in settings))

            # Retargeting a 1-nozzle P1S project with stale runtime nozzle/map arrays onto
            # dual-nozzle H2D must strip all stale keys while preserving user project settings.
            p1s_stale = dict(p1s_cfg, **{
                "extruder_nozzle_count": ["1"],
                "extruder_nozzle_diameter": ["0.4"],
                "extruder_nozzle_volume_type": ["Standard"],
                "extruder_nozzle_stats_new": ["Standard#1"],
                "print_extruder_id": ["1", "1"],
                "master_extruder_id": "1",
                "filament_nozzle_map": ["1", "1"],
                "filament_diameter_map": ["0.4", "0.4"],
                "filament_volume_map": ["0", "0"],
                "filament_map_mode": "Auto For Flush",
                "print_compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
                "nozzle_type": ["stainless_steel", "stainless_steel"],
                "sparse_infill_density": "25%",
                "curr_bed_type": "Textured PEI Plate",
            })
            src_h2d = os.path.join(td, "p1s_stale.3mf")
            _make_multi_subpart_3mf(src_h2d, plate1_xy=(90.0, 90.0))
            plate_ops._atomic_rewrite_3mf(
                src_h2d, src_h2d, {"Metadata/project_settings.config": json.dumps(p1s_stale).encode("utf-8")}
            )
            out_h2d, _ = gui_slicer._apply_target_printer_for_cli(
                src_h2d, 1, td,
                printer_model="H2D",
                bed_mm=(350.0, 320.0),
                exclude_mm=(0.0, 0.0, 0.0, 0.0),
            )
            with zipfile.ZipFile(out_h2d, "r") as z:
                hcfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8"))
            for removed_k in (
                "extruder_nozzle_count", "extruder_nozzle_diameter", "extruder_nozzle_stats_new",
                "filament_nozzle_map", "filament_diameter_map", "filament_volume_map",
                "print_compatible_printers", "nozzle_type",
            ):
                self.assertNotIn(removed_k, hcfg)
            self.assertEqual(hcfg.get("filament_map_mode"), "Auto For Flush")
            self.assertEqual(hcfg.get("sparse_infill_density"), "25%")
            self.assertEqual(hcfg.get("curr_bed_type"), "Textured PEI Plate")
            if gui_slicer._bambu_system_profile_dir():
                self.assertEqual(hcfg.get("nozzle_diameter"), ["0.4", "0.4"])
                self.assertEqual(str(hcfg.get("master_extruder_id")), "2")

            # Reverse cross-architecture swap (H3C -> A1_MINI): source-only machine keys
            # absent in A1_MINI (aux_fan_independent_control, bed_heat_soak_area,
            # unprintable_filament_types, etc.) must be stripped cleanly with zero bleed.
            h3c_cfg = {
                "printer_model": "Bambu Lab H3C",
                "printer_settings_id": "Bambu Lab H3C 0.4 nozzle",
                "nozzle_diameter": ["0.4"],
                "printable_area": ["0x0", "330x0", "330x320", "0x320"],
                "bed_exclude_area": [],
                "printable_height": "325",
                "handle_hotend_as_extruder": "1",
                "aux_fan_independent_control": "1",
                "bed_heat_soak_area": ["0x0", "100x0", "100x100", "0x100"],
                "unprintable_filament_types": ["TPU"],
                "sparse_infill_density": "18%",
            }
            src_h3c = os.path.join(td, "h3c_src.3mf")
            _make_multi_subpart_3mf(src_h3c, plate1_xy=(90.0, 90.0))
            plate_ops._atomic_rewrite_3mf(
                src_h3c, src_h3c, {"Metadata/project_settings.config": json.dumps(h3c_cfg).encode("utf-8")}
            )
            out_a1m, _ = gui_slicer._apply_target_printer_for_cli(
                src_h3c, 1, td,
                printer_model="A1_MINI",
                bed_mm=(180.0, 180.0),
                exclude_mm=(0.0, 0.0, 0.0, 0.0),
            )
            with zipfile.ZipFile(out_a1m, "r") as z:
                acfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8"))
            if gui_slicer._bambu_system_profile_dir():
                for src_only_k in ("aux_fan_independent_control", "bed_heat_soak_area", "unprintable_filament_types"):
                    self.assertNotIn(src_only_k, acfg)
            self.assertEqual(acfg.get("printable_area"), ["0x0", "180x0", "180x180", "0x180"])
            self.assertEqual(acfg.get("sparse_infill_density"), "18%")

    def test_persisted_cli_violations_survive_poll_and_clear_on_edit(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "cli_viol_test.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            hub = server.WorkspaceHub()
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            hub.orchestrator.cancel_slice = lambda **kw: None
            hub.open_file(src, world="print")
            pid = hub.plates[0]["id"]
            pl = hub.plates[0]
            pr = hub.printer_mgr.get(hub.orchestrator.selected_printer_id)
            cur_model = str((pr or {}).get("model") or "").strip().upper()
            cur_rev = hub._plate_layout_rev_locked(pl)

            cli_v = {
                "id": "viol_cli_part_collision_p1",
                "severity": "error",
                "blocking": True,
                "kind": "part_collision",
                "autofix_kind": "move_inside",
                "part_id": "p1_2_1",
                "other_part_id": "p2_3_1",
                "part_ids": ["p1_2_1", "p2_3_1"],
                "part_name": "Gear",
                "title": "Gear · Support/brim overlap",
                "detail": "Parts are too close — support or brim paths overlap",
            }
            with hub.lock:
                pl["_cli_violations"] = (cur_rev, cur_model, [cli_v])
                pl["_viol_cache"] = None

            # Persists across BOTH /api/plates/violations and snapshot_state().plates[].violations
            v_api = hub.get_plate_violations(pid)
            self.assertEqual([v["id"] for v in v_api], ["viol_cli_part_collision_p1"])
            st_viols = hub.snapshot_state()["plates"][0]["violations"]
            self.assertEqual([v["id"] for v in st_viols], ["viol_cli_part_collision_p1"])

            # Moving any part bumps layout_rev and automatically invalidates stale CLI violation
            part_id = hub.print_meta(pid)["parts"][0]["id"]
            hub.plate_edit("transform", {"plate_id": pid, "transforms": [{"part_id": part_id, "dx_mm": 5.0}]})
            self.assertEqual(hub.get_plate_violations(pid), [])

    def test_prime_tower_retargets_on_printer_switch(self):
        from workspace import printers as ws_printers
        # A 256x256 P1S project with explicit wipe_tower_x/y at back-left [15, 214]
        cfg = {
            "enable_prime_tower": "1",
            "printer_model": "Bambu Lab P1S",
            "printable_area": ["0x0", "256x0", "256x256", "0x256"],
            "wipe_tower_x": ["15"],
            "wipe_tower_y": ["214"],
            "prime_tower_brim_width": "3",
            "prime_tower_rib_wall": "1",
            "prime_tower_rib_width": "8",
            "filament_prime_volume": ["30", "30", "30"],
            "layer_height": "0.2",
        }
        parts = [{"id": "p1", "extruders": [1, 2, 3], "bbox": [23.0, 23.0, 0.0, 250.0, 250.0, 4.2]}]

        # Same bed + same default corner (P1S / X1C) preserves embedded [15, 214]
        pt_p1s = layout.compute_prime_tower(
            parts, cfg=cfg, plate_num=1, bed_mm=(256.0, 256.0),
            target_printer_model="P1S",
            target_default_pos=ws_printers.printer_capabilities_for_model("P1S")["default_wipe_tower_pos"],
        )
        self.assertAlmostEqual(pt_p1s["wipe_tower_xy"][0], 15.0, places=1)
        self.assertAlmostEqual(pt_p1s["wipe_tower_xy"][1], 214.0, places=1)

        # Switching to H3C (330x320, default '1x0') moves tower to front-right corner clear of [23..250]
        pt_h3c = layout.compute_prime_tower(
            parts, cfg=cfg, plate_num=1, bed_mm=(330.0, 320.0),
            target_printer_model="H3C",
            target_default_pos=ws_printers.printer_capabilities_for_model("H3C")["default_wipe_tower_pos"],
        )
        self.assertGreater(pt_h3c["rect_mm"][0], 260.0)
        self.assertLess(pt_h3c["rect_mm"][1], 20.0)

        # Switching to H2D (350x320, default '0.644x0.977') moves tower to back edge (>260mm Y)
        pt_h2d = layout.compute_prime_tower(
            parts, cfg=cfg, plate_num=1, bed_mm=(350.0, 320.0),
            target_printer_model="H2D",
            target_default_pos=ws_printers.printer_capabilities_for_model("H2D")["default_wipe_tower_pos"],
        )
        self.assertGreater(pt_h2d["rect_mm"][1], 260.0)

        # Switching to A1 mini (180x180, default '0.0x1.0') moves tower to back-left inside 180x180
        pt_a1m = layout.compute_prime_tower(
            parts, cfg=cfg, plate_num=1, bed_mm=(180.0, 180.0),
            target_printer_model="A1_MINI",
            target_default_pos=ws_printers.printer_capabilities_for_model("A1_MINI")["default_wipe_tower_pos"],
        )
        self.assertLess(pt_a1m["rect_mm"][0], 20.0)
        self.assertLessEqual(pt_a1m["brim_rect_mm"][3], 180.0)

        # Multi-nozzle H3C without prime_tower_rib_wall uses classic 60mm tower width and stays strictly inside 330x320
        cfg_classic = dict(cfg)
        cfg_classic.pop("prime_tower_rib_wall", None)
        pt_h3c_classic = layout.compute_prime_tower(
            parts, cfg=cfg_classic, plate_num=1, bed_mm=(330.0, 320.0),
            target_printer_model="H3C",
            target_default_pos=ws_printers.printer_capabilities_for_model("H3C")["default_wipe_tower_pos"],
        )
        self.assertGreaterEqual(pt_h3c_classic["width_mm"], 60.0)
        self.assertGreaterEqual(pt_h3c_classic["brim_rect_mm"][0], 0.0)
        self.assertGreaterEqual(pt_h3c_classic["brim_rect_mm"][1], 0.0)
        self.assertLessEqual(pt_h3c_classic["brim_rect_mm"][2], 330.0)
        self.assertLessEqual(pt_h3c_classic["brim_rect_mm"][3], 320.0)

    def test_cli_retarget_1x_filament_arrays_and_multiplate_stride(self):
        from gui import slicer as gui_slicer

        # 1. Legacy BambuStudio 1.x .3mf omitting filament_extruder_variant & filament_self_index
        # must synthesize both arrays sized to filament count when retargeted to H2D (prevents RC 250).
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "legacy_1x.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            legacy_cfg = {
                "printer_model": "Bambu Lab X1 Carbon",
                "printer_settings_id": "Bambu Lab X1 Carbon 0.4 nozzle",
                "nozzle_diameter": ["0.4"],
                "printable_area": ["0x0", "256x0", "256x256", "0x256"],
                "filament_colour": ["#FFFFFF", "#000000", "#FF0000", "#0000FF"],
                "filament_type": ["PLA", "PLA", "PLA", "PLA"],
                "filament_settings_id": ["Generic PLA", "Generic PLA", "Generic PLA", "Generic PLA"],
            }
            plate_ops._atomic_rewrite_3mf(
                src, src, {"Metadata/project_settings.config": json.dumps(legacy_cfg).encode("utf-8")}
            )
            out_path, _ = gui_slicer._apply_target_printer_for_cli(
                src, 1, td,
                printer_model="H2D",
                bed_mm=(350.0, 320.0),
                exclude_mm=(0.0, 0.0, 0.0, 0.0),
            )
            with zipfile.ZipFile(out_path, "r") as z:
                rcfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8"))
            self.assertEqual(len(rcfg.get("filament_extruder_variant") or []), 4)
            self.assertEqual(rcfg.get("filament_self_index"), ["1", "2", "3", "4"])

            # 1b. Newer BambuStudio 2.x multi-variant .3mf (e.g. P3C -> H2D with 2 variants per filament:
            # Standard + High Flow, len == 2 * n_fils) must PRESERVE equal-length variant arrays!
            mv_cfg = dict(legacy_cfg, **{
                "printer_model": "Bambu Lab P3C",
                "printer_settings_id": "Bambu Lab P3C 0.4 nozzle",
                "filament_extruder_variant": [
                    "Direct Drive Standard", "Direct Drive High Flow",
                    "Direct Drive Standard", "Direct Drive High Flow",
                    "Direct Drive Standard", "Direct Drive High Flow",
                    "Direct Drive Standard", "Direct Drive High Flow",
                ],
                "filament_self_index": ["1", "1", "2", "2", "3", "3", "4", "4"],
            })
            src_mv = os.path.join(td, "p3c_multivariant.3mf")
            _make_multi_subpart_3mf(src_mv, plate1_xy=(128.0, 128.0))
            plate_ops._atomic_rewrite_3mf(
                src_mv, src_mv, {"Metadata/project_settings.config": json.dumps(mv_cfg).encode("utf-8")}
            )
            out_mv, _ = gui_slicer._apply_target_printer_for_cli(
                src_mv, 1, td,
                printer_model="H2D",
                bed_mm=(350.0, 320.0),
                exclude_mm=(0.0, 0.0, 0.0, 0.0),
            )
            with zipfile.ZipFile(out_mv, "r") as z:
                mv_rcfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8"))
            self.assertEqual(len(mv_rcfg.get("filament_extruder_variant") or []), 8)
            self.assertEqual(mv_rcfg.get("filament_self_index"), ["1", "1", "2", "2", "3", "3", "4", "4"])

        # 2. Multi-plate .3mf bed resize shifts Plate 2+ <build><item transform> world XY
        # by (col * (new_sx - old_sx), row * (new_sy - old_sy)) while keeping Plate 1 unchanged.
        model_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            b'<resources><object id="1" type="model"/><object id="2" type="model"/></resources>'
            b'<build>'
            b'<item objectid="1" transform="1 0 0 0 1 0 0 0 1 128.0 128.0 10.0"/>'
            b'<item objectid="2" transform="1 0 0 0 1 0 0 0 1 435.2 128.0 10.0"/>'
            b'</build></model>'
        )
        ms_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<config>'
            b'<plate><metadata key="plater_id" value="1"/><model_instance>'
            b'<metadata key="object_id" value="1"/><metadata key="identify_id" value="1"/>'
            b'</model_instance></plate>'
            b'<plate><metadata key="plater_id" value="2"/><model_instance>'
            b'<metadata key="object_id" value="2"/><metadata key="identify_id" value="2"/>'
            b'</model_instance></plate>'
            b'</config>'
        )
        shifted = gui_slicer._retarget_multiplate_model_xml(
            model_xml, ms_xml, old_bed=(256.0, 256.0), new_bed=(350.0, 320.0)
        )
        self.assertIsNotNone(shifted)
        import xml.etree.ElementTree as ET
        root = ET.fromstring(shifted)
        items = {it.attrib["objectid"]: [float(v) for v in it.attrib["transform"].split()]
                 for it in root.iter() if it.tag.endswith("}item") or it.tag == "item"}
        # Plate 1 object untouched
        self.assertAlmostEqual(items["1"][9], 128.0, places=3)
        self.assertAlmostEqual(items["1"][10], 128.0, places=3)
        # Plate 2 object shifted by +(350*1.2 - 256*1.2) = +112.8mm so local plate X stays 128.0mm
        self.assertAlmostEqual(items["2"][9], 435.2 + 112.8, places=3)
        self.assertAlmostEqual(items["2"][10], 128.0, places=3)

    def test_bambu_assemble_view_bidirectional_read_write_and_undo(self):
        import xml.etree.ElementTree as ET
        from workspace import threemf
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "asm_roundtrip.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            # Inject a BambuStudio <assemble> block with custom instance transform & explode offset
            with zipfile.ZipFile(src, "r") as zin:
                ms_root = ET.fromstring(zin.read("Metadata/model_settings.config"))
                orig_model_bytes = zin.read("3D/3dmodel.model")
            asm_el = ET.SubElement(ms_root, "assemble")
            ET.SubElement(asm_el, "assemble_item", {
                "object_id": "5",
                "instance_id": "0",
                "transform": "1 0 0 0 1 0 0 0 1 200 50 10",
                "offset": "0 0 25",
            })
            plate_ops._atomic_rewrite_3mf(
                src, src, {
                    "Metadata/model_settings.config": ET.tostring(ms_root, encoding="utf-8", xml_declaration=True),
                },
            )

            # 1. Direct BambuStudio <assemble> read via assembly.load(..., use_assemble=True)
            asm_loaded = assembly.load(src, use_assemble=True)
            self.assertTrue(asm_loaded.get("has_bambu_assemble"))
            p0 = asm_loaded["parts"][0]
            self.assertEqual(p0["object_id"], "5")
            self.assertEqual(p0["instance_id"], 0)
            self.assertEqual(p0["plate_num"], 1)
            self.assertEqual(p0["assemble_offset"], [0.0, 0.0, 25.0])
            # Center should reflect the <assemble_item> translation (200, 50, 10+) instead of print plate (128, 128, 0+)
            self.assertAlmostEqual(p0["center"][0], 200.0, places=1)
            self.assertAlmostEqual(p0["center"][1], 50.0, places=1)

            # 2. Per-project Assembly World in WorkspaceHub is exposed lazily (no eager parse on open_file)
            hub = server.WorkspaceHub()
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            hub.orchestrator.cancel_slice = lambda **kw: None
            st0 = hub.open_file(src, world="print")
            self.assertTrue(st0["has_assembly_world"])
            self.assertTrue(st0["assembly_is_project"])
            self.assertTrue(st0["assembly_sig"])
            self.assertIsNone(hub._project_assembly_cache)

            meta0 = hub.assembly_meta()
            self.assertIsNotNone(meta0)
            self.assertTrue(meta0.get("has_bambu_assemble"))
            self.assertAlmostEqual(meta0["parts"][0]["center"][0], 200.0, places=1)

            # 3. Bidirectional write: edit Assembly pose -> updates <assemble_item>, NEVER mutates print plate build item!
            # Also verifies assembly_geo_sig stays invariant and cached buffers are reused in-place (0ms reload!).
            geo_asm_before = st0["assembly_geo_sig"]
            cached_bufs_before = hub._project_assembly_cache[1]["buffers"]
            res = hub.assembly_edit("transform", {
                "transforms": [{"object_id": "5", "instance_id": 0, "dx_mm": 15.0, "dy_mm": -10.0}],
            })
            self.assertTrue(res["ok"])
            self.assertEqual(res["updated"], 1)
            self.assertEqual(res["state"]["assembly_geo_sig"], geo_asm_before)
            self.assertIs(hub._project_assembly_cache[1]["buffers"], cached_bufs_before)
            meta1 = res.get("assembly_meta") or hub.assembly_meta()
            self.assertAlmostEqual(meta1["parts"][0]["center"][0], 215.0, places=1)
            self.assertAlmostEqual(meta1["parts"][0]["center"][1], 40.0, places=1)
            self.assertNotEqual(meta1["parts"][0]["asm_mat"], meta1["parts"][0]["buf_mat"])

            # Flush working.3mf to disk and verify BambuStudio-compatible <assemble_item> + untouched 3D/3dmodel.model
            sess = next(iter(hub.plate_sessions.values()))
            sess.flush_to_disk(wait=True)
            with zipfile.ZipFile(sess.working_path, "r") as zchk:
                self.assertEqual(zchk.read("3D/3dmodel.model"), orig_model_bytes)
                ms_after = ET.fromstring(zchk.read("Metadata/model_settings.config"))
            ai_after = ms_after.find("./assemble/assemble_item[@object_id='5']")
            self.assertIsNotNone(ai_after)
            tf_after = threemf.parse_transform(ai_after.get("transform"))
            self.assertAlmostEqual(tf_after[3], 215.0, places=2)
            self.assertAlmostEqual(tf_after[7], 40.0, places=2)
            self.assertEqual(ai_after.get("offset"), "0 0 25")

            # 4. Undo restores original <assemble_item> pose cleanly
            hub.plate_edit("undo", {"plate_id": st0["active_plate_id"]})
            meta_undo = hub.assembly_meta()
            self.assertAlmostEqual(meta_undo["parts"][0]["center"][0], 200.0, places=1)
            self.assertAlmostEqual(meta_undo["parts"][0]["center"][1], 50.0, places=1)

    def test_project_parts_color_edit_persists_3mf_and_undoes_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "color_edit_test.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            # Give the project a 2.x multi-variant (K=2) project_settings.config to verify array alignment too
            cfg_mv = {
                "printer_model": "Bambu Lab H2D",
                "printable_area": ["0x0", "350x0", "350x320", "0x320"],
                "filament_colour": ["#FFFFFF", "#000000"],
                "filament_type": ["PLA", "PLA"],
                "filament_settings_id": ["Bambu PLA Basic", "Bambu PLA Basic"],
                "filament_extruder_variant": [
                    "Direct Drive Standard", "Direct Drive High Flow",
                    "Direct Drive Standard", "Direct Drive High Flow",
                ],
                "filament_self_index": ["1", "1", "2", "2"],
                "nozzle_temperature": ["220", "220", "220", "220"],
            }
            plate_ops._atomic_rewrite_3mf(
                src, src, {"Metadata/project_settings.config": json.dumps(cfg_mv).encode("utf-8")}
            )
            hub = server.WorkspaceHub()
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            hub.orchestrator.cancel_slice = lambda **kw: None
            st0 = hub.open_file(src, world="print")
            geo_before = st0["geometry_sig"]
            pm0 = hub.print_meta(st0["active_plate_id"])
            am0 = hub.assembly_meta()
            pid0 = pm0["parts"][0]["id"]
            orig_hex = pm0["parts"][0]["color_hex"]

            # 1. Assign a brand-new color -> appends slot 3 cleanly (preserving K=2 multi-variant alignment)
            res = hub.set_parts_color({
                "plate_id": st0["active_plate_id"],
                "part_ids": [pid0],
                "hex": "#E05A2B",
                "material": "PLA",
                "filament": "Bambu PLA Matte",
                "finish": "matte",
            })
            self.assertTrue(res["ok"])
            self.assertEqual(res["extruder"], 3)
            self.assertEqual(res["color_hex"], "#E05A2B")
            self.assertEqual(res["state"]["geometry_sig"], geo_before)
            self.assertEqual(hub.print_meta(st0["active_plate_id"])["parts"][0]["color_hex"], "#E05A2B")
            self.assertEqual(hub.assembly_meta()["parts"][0]["color_hex"], "#E05A2B")

            # Flush working.3mf and verify K=2 variant arrays stayed aligned (len 6 = 3 * 2)
            sess = next(iter(hub.plate_sessions.values()))
            sess.flush_to_disk(wait=True)
            with zipfile.ZipFile(sess.working_path, "r") as zchk:
                rcfg = json.loads(zchk.read("Metadata/project_settings.config").decode("utf-8"))
            self.assertEqual(rcfg["filament_colour"], ["#FFFFFF", "#000000", "#E05A2B"])
            self.assertEqual(rcfg["filament_self_index"], ["1", "1", "2", "2", "3", "3"])
            self.assertEqual(len(rcfg["filament_extruder_variant"]), 6)
            self.assertEqual(len(rcfg["nozzle_temperature"]), 6)

            # 2. Selecting an existing color (#000000) reuses slot 2 instead of appending slot 4
            res2 = hub.set_parts_color({
                "plate_id": st0["active_plate_id"],
                "part_ids": [pid0],
                "hex": "#000000",
                "material": "PLA",
            })
            self.assertEqual(res2["extruder"], 2)

            # 3. Undo restores #E05A2B, second Undo restores orig_hex
            hub.plate_edit("undo", {"plate_id": st0["active_plate_id"]})
            self.assertEqual(hub.print_meta(st0["active_plate_id"])["parts"][0]["color_hex"], "#E05A2B")
            hub.plate_edit("undo", {"plate_id": st0["active_plate_id"]})
            self.assertEqual(hub.print_meta(st0["active_plate_id"])["parts"][0]["color_hex"], orig_hex)

    def test_assemble_quat_snap_reset_and_bambu_steps_json(self):
        from workspace import threemf
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "steps_and_snap.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            # Embed a real BambuStudio Metadata/assembly_step.json (AssemblyTreeJson v1 schema)
            bs_steps = {
                "version": 1,
                "roots": [0, 1],
                "checked_node_indices": [0, 1, 2, 3],
                "nodes": [
                    {"id": 0, "parent_id": -1, "object_idx": -1, "volume_idx": -1, "selectable": True, "uid": "s1", "label": "Install Base", "children": [2]},
                    {"id": 1, "parent_id": -1, "object_idx": -1, "volume_idx": -1, "selectable": True, "uid": "s2", "label": "Attach Cap", "children": [3]},
                    {"id": 2, "parent_id": 0, "object_idx": 0, "volume_idx": 0, "selectable": True, "uid": "p0", "label": "Base", "children": []},
                    {"id": 3, "parent_id": 1, "object_idx": 0, "volume_idx": 1, "selectable": True, "uid": "p1", "label": "Cap", "children": []},
                ],
            }
            plate_ops._atomic_rewrite_3mf(
                src, src, {"Metadata/assembly_step.json": json.dumps(bs_steps).encode("utf-8")}
            )

            hub = server.WorkspaceHub()
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            hub.orchestrator.cancel_slice = lambda **kw: None
            st0 = hub.open_file(src, world="print")
            meta0 = hub.assembly_meta()
            self.assertTrue(meta0.get("has_bambu_steps"))
            steps = meta0.get("assembly_steps") or []
            self.assertEqual([s["label"] for s in steps], ["Install Base", "Attach Cap"])
            self.assertEqual(len(steps[0]["part_ids"]), 1)
            self.assertEqual(len(steps[1]["part_ids"]), 1)
            self.assertNotEqual(steps[0]["part_ids"][0], steps[1]["part_ids"][0])

            # Apply a 90-deg Z quaternion snap + Z lift (+20mm) around pivot, verify exact pose & reset_all
            s45 = math.sin(math.pi / 4.0)
            c45 = math.cos(math.pi / 4.0)
            orig_cz = meta0["parts"][0]["center"][2]
            res = hub.assembly_edit("transform", {
                "transforms": [{
                    "object_id": "5",
                    "instance_id": 0,
                    "quat": [0.0, 0.0, s45, c45],
                    "pivot": meta0["parts"][0]["center"],
                    "dx_mm": 0.0,
                    "dy_mm": 0.0,
                    "dz_mm": 20.0,
                }],
            })
            self.assertTrue(res["ok"])
            meta1 = hub.assembly_meta()
            self.assertAlmostEqual(meta1["parts"][0]["center"][2], orig_cz + 20.0, places=1)

            # Verify mat_from_quat matches mat_rot_z(90)
            mq = threemf.mat_from_quat(0.0, 0.0, s45, c45)
            mz = threemf.mat_rot_z(90.0)
            for a, b in zip(mq, mz):
                self.assertAlmostEqual(a, b, places=5)

            # reset_all restores original pose cleanly
            res_rst = hub.assembly_edit("transform", {"reset_all": True})
            self.assertTrue(res_rst["ok"])
            meta2 = hub.assembly_meta()
            self.assertAlmostEqual(meta2["parts"][0]["center"][2], orig_cz, places=1)

    def test_assembly_thumb_renders_before_visit_and_updates_on_transform(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "asm_thumb.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            hub = server.WorkspaceHub()
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            hub.orchestrator.cancel_slice = lambda **kw: None
            hub.open_file(src, world="print")

            # Requesting assembly_thumb BEFORE ever opening Assembly View returns a valid RGBA PNG
            png0 = hub.assembly_thumb()
            self.assertIsNotNone(png0)
            self.assertTrue(png0.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(png0), 300)
            # Second call hits assembly_sig cache
            self.assertIs(hub.assembly_thumb(), png0)

            # Moving an assembly part updates assembly_sig and re-renders with the live asm_mat delta
            res = hub.assembly_edit("transform", {
                "transforms": [{"object_id": "5", "instance_id": 0, "rot_z_deg": 45.0, "dz_mm": 15.0}],
            })
            self.assertTrue(res["ok"])
            png1 = hub.assembly_thumb()
            self.assertIsNotNone(png1)
            self.assertTrue(png1.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertNotEqual(png1, png0)

            # Per-part & multi-subpart thumbnails render valid RGBA PNGs in both plate and assembly scopes
            pm = hub.print_meta(hub.plates[0]["id"])
            am = hub.assembly_meta()
            p_ids = [p["id"] for p in pm["parts"]]
            a_ids = [p["id"] for p in am["parts"]]
            self.assertGreaterEqual(len(p_ids), 2)
            pt_all = hub.part_thumb("plate", p_ids, plate_id=hub.plates[0]["id"])
            pt_sub = hub.part_thumb("plate", [p_ids[0]], plate_id=hub.plates[0]["id"])
            at_sub = hub.part_thumb("assembly", [a_ids[0]])
            for img in (pt_all, pt_sub, at_sub):
                self.assertIsNotNone(img)
                self.assertTrue(img.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertGreater(len(img), 200)
            self.assertIs(hub.part_thumb("plate", [p_ids[0]], plate_id=hub.plates[0]["id"]), pt_sub)

            # Project payload exposes assembly_thumb_sig and total_object_count
            st = hub.snapshot_state()
            self.assertTrue(st["projects"])
            self.assertTrue(st["projects"][0].get("assembly_thumb_sig"))
            self.assertGreaterEqual(st["projects"][0].get("total_object_count", 0), 1)
            # assembly_thumb accepts explicit project_id
            proj_png = hub.assembly_thumb(project_id=st["projects"][0]["id"])
            self.assertIsNotNone(proj_png)
            self.assertTrue(proj_png.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_assembly_groups_and_hidden_subregions_roundtrip_and_fast_undo(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "groups_subregions.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(80.0, 128.0), plate2_xy=(180.0, 128.0))
            orig_work = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                hub = server.WorkspaceHub()
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                cancel_calls = []
                hub.orchestrator.cancel_slice = lambda **kw: cancel_calls.append(kw)
                hub.open_file(src, world="print", resume_working=False)

                # Prime assembly cache and simulate an already-sliced active plate
                asm0 = hub.assembly_meta()
                self.assertGreaterEqual(len(asm0["parts"]), 2)
                pl = hub.plates[0]
                pl["has_gcode"] = True
                pl["_parsed_slice"] = {"file": "fake.gcode"}
                hub.state["has_slice"] = True

                # 1. Persist Rigid Group to .3mf
                groups_payload = [{
                    "id": "grp_1",
                    "name": "Base + Plate2",
                    "members": [{"oid": "5", "iid": 0}, {"oid": "6", "iid": 0}],
                }]
                res_grp = hub.assembly_edit("groups", {"groups": groups_payload})
                self.assertTrue(res_grp["ok"])
                self.assertEqual(res_grp["state"]["assembly_groups"], groups_payload)

                # 2. Persist hidden sub-region to .3mf
                sub_payload = [{"oid": "5", "iid": 0, "seed_tri": 2, "n_tris": 12, "part_id": asm0["parts"][0]["id"]}]
                res_sub = hub.assembly_edit("hidden_subregions", {"items": sub_payload})
                self.assertTrue(res_sub["ok"])
                self.assertEqual(res_sub["state"]["hidden_subregions"], sub_payload)

                # Flush to working.3mf and verify disk sidecar roundtrip + zero root <metadata> in model_settings.config
                sess = hub._session_for_file_locked(pl["file"])
                self.assertIsNotNone(sess)
                sess.flush_to_disk(wait=True)
                with zipfile.ZipFile(sess.working_path, "r") as zf:
                    ms_root = ET.fromstring(zf.read("Metadata/model_settings.config"))
                    self.assertEqual(
                        ms_root.findall("metadata"),
                        [],
                        "Bambu Studio rejects direct <metadata> children under <config> (id -1)",
                    )
                    asm_meta = json.loads(zf.read(plate_ops.ASSEMBLY_META_ENTRY).decode("utf-8"))
                self.assertEqual(asm_meta.get("assembly_groups"), groups_payload)
                self.assertEqual(asm_meta.get("hidden_subregions"), sub_payload)

                reopened = plate_ops.PlateWorkingSession(sess.working_path, work_root=os.environ["BAM_WORK_DIR"])
                self.assertEqual(reopened.get_assembly_groups(), groups_payload)
                self.assertEqual(reopened.get_hidden_subregions(), sub_payload)

                # Legacy <config><metadata> files remain readable, migrate cleanly on write, and are stripped by CLI sanitizer
                import shutil
                from gui import slicer as gui_slicer
                legacy_path = os.path.join(td, "legacy_root_meta.3mf")
                shutil.copy2(src, legacy_path)
                with zipfile.ZipFile(legacy_path, "r") as zin:
                    legacy_ms = ET.fromstring(zin.read("Metadata/model_settings.config"))
                    ET.SubElement(legacy_ms, "metadata", {
                        "key": "bam_assembly_groups",
                        "value": json.dumps(groups_payload, separators=(",", ":")),
                    })
                    ET.SubElement(legacy_ms, "metadata", {
                        "key": "bam_hidden_subregions",
                        "value": json.dumps(sub_payload, separators=(",", ":")),
                    })
                    new_ms = ET.tostring(legacy_ms, encoding="utf-8", xml_declaration=True)
                    entries = {i.filename: zin.read(i.filename) for i in zin.infolist()}
                entries["Metadata/model_settings.config"] = new_ms
                with zipfile.ZipFile(legacy_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                    for fn, data in entries.items():
                        zout.writestr(fn, data)

                san_path, san_plate, is_tmp = gui_slicer._sanitize_3mf_for_cli(legacy_path, 2, td)
                self.assertTrue(is_tmp)
                self.assertEqual(san_plate, 2)
                with zipfile.ZipFile(san_path, "r") as zf:
                    san_root = ET.fromstring(zf.read("Metadata/model_settings.config"))
                    self.assertEqual(san_root.findall("metadata"), [])

                leg_sess = plate_ops.PlateWorkingSession(legacy_path, work_root=os.path.join(td, "work_leg"))
                self.assertEqual(leg_sess.get_assembly_groups(), groups_payload)
                self.assertEqual(leg_sess.get_hidden_subregions(), sub_payload)
                leg_sess.set_hidden_subregions([], defer_disk=False)
                self.assertEqual(leg_sess.get_hidden_subregions(), [])
                self.assertEqual(leg_sess.get_assembly_groups(), groups_payload)
                with zipfile.ZipFile(leg_sess.working_path, "r") as zf:
                    migrated_root = ET.fromstring(zf.read("Metadata/model_settings.config"))
                    self.assertEqual(migrated_root.findall("metadata"), [])
                    migrated_asm = json.loads(zf.read(plate_ops.ASSEMBLY_META_ENTRY).decode("utf-8"))
                    self.assertEqual(migrated_asm.get("assembly_groups"), groups_payload)
                    self.assertNotIn("hidden_subregions", migrated_asm)

                # 3. Undo both hidden_subregions and groups via fast XML prev_snap path:
                #    zero blocking flush_to_disk, zero cancel_slice, and slice state preserved!
                flush_calls = []
                orig_flush = sess.flush_to_disk

                def _spy_flush(*a, **kw):
                    flush_calls.append((a, kw))
                    return orig_flush(*a, **kw)

                sess.flush_to_disk = _spy_flush
                cancel_calls.clear()

                u1 = hub.plate_edit("undo", {})
                self.assertTrue(u1["ok"])
                self.assertEqual(u1["state"]["hidden_subregions"], [])
                self.assertEqual(u1["state"]["assembly_groups"], groups_payload)
                self.assertEqual(flush_calls, [], "Undo of hidden_subregions must not trigger blocking flush")
                self.assertEqual(cancel_calls, [], "Undo of hidden_subregions must not cancel plate slices")
                self.assertTrue(pl["has_gcode"])
                self.assertIsNotNone(pl["_parsed_slice"])

                u2 = hub.plate_edit("undo", {})
                self.assertTrue(u2["ok"])
                self.assertEqual(u2["state"]["assembly_groups"], [])
                self.assertEqual(u2["state"]["hidden_subregions"], [])
                self.assertEqual(flush_calls, [], "Undo of groups must not trigger blocking flush")
                self.assertEqual(cancel_calls, [], "Undo of groups must not cancel plate slices")
                self.assertTrue(pl["has_gcode"])

                # 4. Redo both cleanly on the same fast path
                r1 = hub.plate_edit("redo", {})
                self.assertTrue(r1["ok"])
                self.assertEqual(r1["state"]["assembly_groups"], groups_payload)
                r2 = hub.plate_edit("redo", {})
                self.assertTrue(r2["ok"])
                self.assertEqual(r2["state"]["hidden_subregions"], sub_payload)
                self.assertEqual(flush_calls, [])
                self.assertEqual(cancel_calls, [])

                # 5. _sync_project_assembly_from_xml_locked also syncs hidden & parked flags
                sess.flush_to_disk = orig_flush
                hub.plate_edit("visibility", {"plate_id": pl["id"], "part_ids": ["5"], "hidden": True})
                asm_hid = hub.assembly_meta()
                p5s = [p for p in asm_hid["parts"] if str(p.get("object_id")) == "5"]
                self.assertTrue(p5s and all(p.get("hidden") is True for p in p5s))
                hub.plate_edit("undo", {})
                asm_vis = hub.assembly_meta()
                p5s_vis = [p for p in asm_vis["parts"] if str(p.get("object_id")) == "5"]
                self.assertTrue(p5s_vis and all(p.get("hidden") is False for p in p5s_vis))
                sess.flush_to_disk(wait=True)
            finally:
                if orig_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work

    def test_session_uid_rotates_on_fresh_reopen_and_persists_on_restart(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "reopen_cache.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            orig_work = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                def _new_hub():
                    h = server.WorkspaceHub()
                    h._schedule_save_session = lambda immediate=False: None
                    h.broadcast = lambda *a, **kw: None
                    h.orchestrator.cancel_slice = lambda **kw: None
                    return h

                # Session 1: fresh open + edit (layout_rev=2)
                h1 = _new_hub()
                h1.open_file(src, world="print", resume_working=False)
                pl1_id = h1.plates[0]["id"]
                h1.assembly_edit("transform", {
                    "transforms": [{"object_id": "5", "instance_id": 0, "dz_mm": 10.0}],
                })
                sess1 = h1._session_for_file_locked(h1.plates[0]["file"])
                sess1.flush_to_disk(wait=True)
                st1 = h1.snapshot_state()
                with h1.lock:
                    ak1 = h1._assembly_thumb_key_locked()
                uid1 = sess1.session_uid
                self.assertEqual(len(uid1), 8)
                self.assertEqual(st1["layout_rev"], 2)
                self.assertIn(f":s{uid1}:", st1["assembly_sig"])
                self.assertIn(f":s{uid1}:", st1["print_sig"])
                self.assertIn(uid1, ak1)
                # Populate assembly & part thumbs on disk
                t1 = h1.assembly_thumb()
                self.assertTrue(t1 and t1.startswith(b"\x89PNG\r\n\x1a\n"))
                p_id = h1.assembly_meta()["parts"][0]["id"]
                pt1 = h1.part_thumb("assembly", [p_id])
                self.assertTrue(pt1 and pt1.startswith(b"\x89PNG\r\n\x1a\n"))
                pt1_key = next(iter(h1._part_thumb_cache.keys()))

                # Normal restart (resume_working=True): preserves session_uid & cache keys!
                h2 = _new_hub()
                h2.open_file(src, world="print", plate_id=pl1_id, resume_working=True)
                sess2 = h2._session_for_file_locked(h2.plates[0]["file"])
                st2 = h2.snapshot_state()
                with h2.lock:
                    ak2 = h2._assembly_thumb_key_locked()
                self.assertIsNotNone(sess2)
                self.assertEqual(sess2.session_uid, uid1)
                self.assertEqual(st2["layout_rev"], 2)
                self.assertEqual(st2["assembly_sig"], st1["assembly_sig"])
                self.assertEqual(st2["print_sig"], st1["print_sig"])
                self.assertEqual(ak2, ak1)

                # Fresh re-open (clear working copy / resume_working=False) + identical layout_rev=2 edit:
                # MUST rotate session_uid and produce distinct assembly_sig, print_sig, and thumb cache keys!
                plate_ops.clear_working_copy_for_source(src, work_root=os.environ["BAM_WORK_DIR"])
                h3 = _new_hub()
                h3.open_file(src, world="print", plate_id=pl1_id, resume_working=False)
                h3.assembly_edit("transform", {
                    "transforms": [{"object_id": "5", "instance_id": 0, "dz_mm": 25.0}],
                })
                sess3 = h3._session_for_file_locked(h3.plates[0]["file"])
                st3 = h3.snapshot_state()
                with h3.lock:
                    ak3 = h3._assembly_thumb_key_locked()
                uid3 = sess3.session_uid
                self.assertEqual(st3["layout_rev"], 2)
                self.assertNotEqual(uid3, uid1)
                self.assertNotEqual(st3["assembly_sig"], st1["assembly_sig"])
                self.assertNotEqual(st3["print_sig"], st1["print_sig"])
                self.assertNotEqual(ak3, ak1)
                p_id3 = h3.assembly_meta()["parts"][0]["id"]
                pt3 = h3.part_thumb("assembly", [p_id3])
                self.assertTrue(pt3 and pt3.startswith(b"\x89PNG\r\n\x1a\n"))
                pt3_key = next(iter(h3._part_thumb_cache.keys()))
                self.assertNotEqual(pt3_key, pt1_key)
                sess3.flush_to_disk(wait=True)
            finally:
                if orig_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work

    def test_assembly_mate_expands_rigid_groups_and_respects_skip_group(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "rigid_group_mate.3mf")
            # Build a 3-object 3MF: oid=5 (moving A), oid=6 (rigid group sibling B), oid=7 (stationary target C)
            cube_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <object id="1" type="model">
      <mesh>
        <vertices>
          <vertex x="-10" y="-10" z="0"/><vertex x="10" y="-10" z="0"/>
          <vertex x="10" y="10" z="0"/><vertex x="-10" y="10" z="0"/>
          <vertex x="-10" y="-10" z="10"/><vertex x="10" y="-10" z="10"/>
          <vertex x="10" y="10" z="10"/><vertex x="-10" y="10" z="10"/>
        </vertices>
        <triangles>
          <triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="3" v3="2"/>
          <triangle v1="4" v2="5" v3="6"/><triangle v1="4" v2="6" v3="7"/>
          <triangle v1="0" v2="1" v3="5"/><triangle v1="0" v2="5" v3="4"/>
          <triangle v1="1" v2="2" v3="6"/><triangle v1="1" v2="6" v3="5"/>
          <triangle v1="2" v2="3" v3="7"/><triangle v1="2" v2="7" v3="6"/>
          <triangle v1="3" v2="0" v3="4"/><triangle v1="3" v2="4" v3="7"/>
        </triangles>
      </mesh>
    </object>
  </resources>
</model>
"""
            root_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter"
  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
  xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">
  <resources>
    <object id="5" type="model"><components><component p:path="/3D/Objects/sub.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>
    <object id="6" type="model"><components><component p:path="/3D/Objects/sub.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>
    <object id="7" type="model"><components><component p:path="/3D/Objects/sub.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>
  </resources>
  <build>
    <item objectid="5" transform="1 0 0 0 1 0 0 0 1 40 100 0"/>
    <item objectid="6" transform="1 0 0 0 1 0 0 0 1 70 100 0"/>
    <item objectid="7" transform="1 0 0 0 1 0 0 0 1 180 140 0"/>
  </build>
</model>
"""
            ms_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="5"><metadata key="name" value="cube_a"/><metadata key="extruder" value="1"/><part id="1" subtype="normal_part"><metadata key="name" value="cube_a"/></part></object>
  <object id="6"><metadata key="name" value="cube_b"/><metadata key="extruder" value="1"/><part id="1" subtype="normal_part"><metadata key="name" value="cube_b"/></part></object>
  <object id="7"><metadata key="name" value="cube_c"/><metadata key="extruder" value="1"/><part id="1" subtype="normal_part"><metadata key="name" value="cube_c"/></part></object>
  <plate>
    <metadata key="plater_id" value="1"/><metadata key="plater_name" value="Plate 1"/>
    <model_instance><metadata key="object_id" value="5"/><metadata key="instance_id" value="0"/></model_instance>
    <model_instance><metadata key="object_id" value="6"/><metadata key="instance_id" value="0"/></model_instance>
    <model_instance><metadata key="object_id" value="7"/><metadata key="instance_id" value="0"/></model_instance>
  </plate>
</config>
"""
            with zipfile.ZipFile(src, "w", compression=zipfile.ZIP_DEFLATED) as z:
                z.writestr("3D/3dmodel.model", root_xml)
                z.writestr("3D/Objects/sub.model", cube_xml)
                z.writestr("Metadata/model_settings.config", ms_xml)
                z.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": ["#FF0000"], "filament_type": ["PLA"]}))

            orig_work = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                hub = server.WorkspaceHub()
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                hub.orchestrator.cancel_slice = lambda **kw: None
                hub.open_file(src, world="print", resume_working=False)

                hub.assembly_edit("groups", {
                    "groups": [{"id": "grp_ab", "name": "A+B", "members": [{"oid": "5", "iid": 0}, {"oid": "6", "iid": 0}]}],
                })

                def _centers():
                    am = hub.assembly_meta()
                    return {str(p["object_id"]): tuple(p["center"]) for p in am["parts"]}

                def _dist(a, b):
                    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))

                c0 = _centers()
                d0_ab = _dist(c0["5"], c0["6"])
                self.assertAlmostEqual(d0_ab, 30.0, places=1)

                # mate_faces on oid=5 against oid=7 must carry rigid group sibling oid=6 together!
                m_res = hub.assembly_mate({
                    "op": "mate_faces",
                    "moving_part_id": "5",
                    "target_part_id": "7",
                    "moving_face_idx": 0,
                    "target_face_idx": 0,
                })
                self.assertTrue(m_res["ok"])
                c1 = _centers()
                self.assertGreater(_dist(c0["5"], c1["5"]), 10.0)
                self.assertGreater(_dist(c0["6"], c1["6"]), 10.0, "Rigid group sibling oid=6 must move with oid=5")
                self.assertAlmostEqual(_dist(c0["7"], c1["7"]), 0.0, places=2)
                self.assertAlmostEqual(_dist(c1["5"], c1["6"]), d0_ab, places=1)

                # hinge_rotate on oid=5 must rotate both oid=5 and oid=6 together rigidly!
                h_res = hub.assembly_mate({
                    "op": "hinge_rotate",
                    "part_id": "5",
                    "pivot": [180.0, 140.0, 5.0],
                    "axis": [0.0, 0.0, 1.0],
                    "angle_deg": 90.0,
                })
                self.assertTrue(h_res["ok"])
                c2 = _centers()
                self.assertGreater(_dist(c1["6"], c2["6"]), 5.0, "Rigid group sibling oid=6 must hinge-rotate with oid=5")
                self.assertAlmostEqual(_dist(c2["5"], c2["6"]), d0_ab, places=1)

                # skip_group=True moves ONLY oid=5 without moving oid=6
                h_skip = hub.assembly_mate({
                    "op": "hinge_rotate",
                    "part_id": "5",
                    "pivot": [100.0, 100.0, 5.0],
                    "axis": [0.0, 0.0, 1.0],
                    "angle_deg": 45.0,
                    "skip_group": True,
                })
                self.assertTrue(h_skip["ok"])
                c3 = _centers()
                self.assertGreater(_dist(c2["5"], c3["5"]), 1.0)
                self.assertAlmostEqual(_dist(c2["6"], c3["6"]), 0.0, places=2)
                for s in hub.plate_sessions.values():
                    s.flush_to_disk(wait=True)
            finally:
                if orig_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work

    def test_disk_thumb_put_prunes_oldest_files_above_max_entries(self):
        png_stub = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        orig_work = os.environ.get("BAM_WORK_DIR")
        try:
            # Verify default _thumb_cache_dir aligns with plate_ops (~/.bambuild/work)
            os.environ.pop("BAM_WORK_DIR", None)
            self.assertEqual(
                plate_thumbs._thumb_cache_dir(),
                os.path.join(os.path.abspath(os.path.expanduser("~/.bambuild/work")), "_thumb_cache"),
            )

            with tempfile.TemporaryDirectory() as td:
                os.environ["BAM_WORK_DIR"] = td
                cache_dir = plate_thumbs._thumb_cache_dir()
                # Write 8 thumbnails with explicit increasing mtimes and max_entries=5
                import hashlib
                base_ns = 1_700_000_000_000_000_000
                for idx in range(8):
                    key = ("thumb_prune_test", idx)
                    plate_thumbs.disk_thumb_put(key, png_stub + bytes([idx]), max_entries=5)
                    h = hashlib.sha1(repr(key).encode("utf-8")).hexdigest()
                    p = os.path.join(cache_dir, f"{h}.png")
                    os.utime(p, ns=(base_ns + idx * 1_000_000_000, base_ns + idx * 1_000_000_000))
                # Trigger one more put with max_entries=5 so pruning runs with deterministic mtimes
                key_last = ("thumb_prune_test", 8)
                plate_thumbs.disk_thumb_put(key_last, png_stub + b"\x08", max_entries=5)

                remaining = [f for f in os.listdir(cache_dir) if f.endswith(".png")]
                self.assertEqual(len(remaining), 5)
                # Oldest entries (0..3) pruned; newest (4..8) preserved
                for old_idx in range(4):
                    self.assertIsNone(plate_thumbs.disk_thumb_get(("thumb_prune_test", old_idx)))
                for new_idx in range(4, 9):
                    self.assertIsNotNone(plate_thumbs.disk_thumb_get(("thumb_prune_test", new_idx)))
        finally:
            if orig_work is None:
                os.environ.pop("BAM_WORK_DIR", None)
            else:
                os.environ["BAM_WORK_DIR"] = orig_work

    def test_assembly_groups_and_hidden_subregions_undo_redo_preserve_pins(self):
        """C2-1: Undoing/redoing Rigid Group or Hidden Sub-Region edits must never clobber workspace pins."""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "asm_pins_preserve.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            orig_work = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                hub = server.WorkspaceHub()
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                hub.orchestrator.cancel_slice = lambda **kw: None
                hub.open_file(src, world="print", resume_working=False)
                pl_id = hub.plates[0]["id"]

                # 1. Rigid Group edit (>=2 members) -> add pin P1 -> undo -> P1 MUST survive -> add P2 -> redo -> P1 & P2 survive!
                hub.assembly_edit("groups", {
                    "plate_id": pl_id,
                    "groups": [{"id": "g1", "name": "Grp1", "members": [{"oid": "5", "iid": 0}, {"oid": "6", "iid": 0}]}],
                })
                self.assertEqual(len(hub.snapshot_state()["assembly_groups"]), 1)
                hub.state["pins"] = [{"id": "pin_1", "text": "Keep me after group undo"}]
                u1 = hub.plate_edit("undo", {"plate_id": pl_id})
                self.assertTrue(u1["ok"])
                self.assertEqual([p["id"] for p in hub.state["pins"]], ["pin_1"])
                self.assertEqual(hub.snapshot_state()["assembly_groups"], [])

                hub.state["pins"].append({"id": "pin_2", "text": "Keep me after group redo"})
                r1 = hub.plate_edit("redo", {"plate_id": pl_id})
                self.assertTrue(r1["ok"])
                self.assertEqual([p["id"] for p in hub.state["pins"]], ["pin_1", "pin_2"])
                self.assertEqual(len(hub.snapshot_state()["assembly_groups"]), 1)

                # 2. Hidden Sub-Region edit -> add pin P3 -> undo -> P1..P3 survive -> redo -> P1..P3 survive!
                hub.assembly_edit("hidden_subregions", {
                    "plate_id": pl_id,
                    "items": [{"oid": "5", "iid": 0, "seed_tri": 0, "n_tris": 12}],
                })
                hub.state["pins"].append({"id": "pin_3", "text": "Keep me after subregion undo"})
                u2 = hub.plate_edit("undo", {"plate_id": pl_id})
                self.assertTrue(u2["ok"])
                self.assertEqual([p["id"] for p in hub.state["pins"]], ["pin_1", "pin_2", "pin_3"])
                self.assertEqual(hub.snapshot_state()["hidden_subregions"], [])

                r2 = hub.plate_edit("redo", {"plate_id": pl_id})
                self.assertTrue(r2["ok"])
                self.assertEqual([p["id"] for p in hub.state["pins"]], ["pin_1", "pin_2", "pin_3"])
                self.assertEqual(len(hub.snapshot_state()["hidden_subregions"]), 1)

                for s in hub.plate_sessions.values():
                    s.flush_to_disk(wait=True)
            finally:
                if orig_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work

    def test_assembly_lay_flat_expands_rigid_groups_and_hinge_features_match_hinge_rotate(self):
        """C2-5 & C2-9b: Assembly lay_flat expands Rigid Groups; assembly_features & hinge_rotate share group expansion."""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "rigid_group_layflat_hinge.3mf")
            # Build 3 objects:
            # - oid=5 (moving A): 10x10x4 solid block at x=[30..40], y=[5..15], z=[4.2..8.2] (NO holes)
            # - oid=6 (rigid group sibling B): 20x20x4 plate with 1 hole at (10,10) in z=[4.2..8.2]
            # - oid=7 (stationary base C): 20x20x4 plate with coaxial hole at (10,10) in z=[0..4]
            from tests.test_assembly_geom import _make_plate_with_holes_mesh

            def _mesh_xml(verts, tris):
                v_xml = "".join('<vertex x="%.4f" y="%.4f" z="%.4f"/>' % v for v in verts)
                t_xml = "".join('<triangle v1="%d" v2="%d" v3="%d"/>' % t for t in tris)
                return (
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
                    '<resources><object id="1" type="model"><mesh>'
                    f'<vertices>{v_xml}</vertices><triangles>{t_xml}</triangles>'
                    '</mesh></object></resources><build/></model>'
                )

            v_a = [
                (30, 5, 4.2), (40, 5, 4.2), (40, 15, 4.2), (30, 15, 4.2),
                (30, 5, 8.2), (40, 5, 8.2), (40, 15, 8.2), (30, 15, 8.2),
            ]
            t_a = [
                (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
                (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
            ]
            v_b, t_b = _make_plate_with_holes_mesh(4.2, 8.2, [(10.0, 10.0, 3.0)], cell_size=20.0, segs=16)
            v_c, t_c = _make_plate_with_holes_mesh(0.0, 4.0, [(10.0, 10.0, 3.0)], cell_size=20.0, segs=16)

            root_model = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
       xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">
  <resources>
    <object id="5" type="model"><components><component p:path="/3D/Objects/obj_a.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>
    <object id="6" type="model"><components><component p:path="/3D/Objects/obj_b.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>
    <object id="7" type="model"><components><component p:path="/3D/Objects/obj_c.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>
  </resources>
  <build>
    <item objectid="5" transform="1 0 0 0 1 0 0 0 1 100 100 0"/>
    <item objectid="6" transform="1 0 0 0 1 0 0 0 1 100 100 0"/>
    <item objectid="7" transform="1 0 0 0 1 0 0 0 1 100 100 0"/>
  </build>
</model>"""
            ms_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="5"><metadata key="name" value="PartA"/><part id="1" subtype="normal_part"><metadata key="name" value="PartA"/></part></object>
  <object id="6"><metadata key="name" value="PartB"/><part id="1" subtype="normal_part"><metadata key="name" value="PartB"/></part></object>
  <object id="7"><metadata key="name" value="BaseC"/><part id="1" subtype="normal_part"><metadata key="name" value="BaseC"/></part></object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <model_instance><metadata key="object_id" value="5"/><metadata key="instance_id" value="0"/></model_instance>
    <model_instance><metadata key="object_id" value="6"/><metadata key="instance_id" value="0"/></model_instance>
    <model_instance><metadata key="object_id" value="7"/><metadata key="instance_id" value="0"/></model_instance>
  </plate>
</config>"""
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("3D/3dmodel.model", root_model)
                z.writestr("3D/Objects/obj_a.model", _mesh_xml(v_a, t_a))
                z.writestr("3D/Objects/obj_b.model", _mesh_xml(v_b, t_b))
                z.writestr("3D/Objects/obj_c.model", _mesh_xml(v_c, t_c))
                z.writestr("Metadata/model_settings.config", ms_xml)
                z.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": ["#4F8A6E"]}))

            orig_work = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                hub = server.WorkspaceHub()
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                hub.orchestrator.cancel_slice = lambda **kw: None
                hub.open_file(src, world="print", resume_working=False)
                hub.assembly_edit("groups", {
                    "groups": [{"id": "grp_ab", "name": "A+B", "members": [{"oid": "5", "iid": 0}, {"oid": "6", "iid": 0}]}],
                })

                # C2-9b: PartA (oid=5) has no hole of its own, only its rigid group sibling PartB (oid=6) hinges with BaseC (oid=7).
                # assembly_features(hinges_for="5") MUST expand the rigid group and find the exact hinge axis!
                feats = hub.assembly_features(hinges_for="5")
                self.assertTrue(feats["ok"])
                self.assertEqual(len(feats["hinges"]), 1, "assembly_features must expand Rigid Group for hinges_for")
                # R2-codex-6: skip_group=True disables Rigid Group expansion so PartA alone finds 0 hinges
                feats_skip = hub.assembly_features(hinges_for="5", skip_group=True)
                self.assertTrue(feats_skip["ok"])
                self.assertEqual(len(feats_skip["hinges"]), 0, "skip_group=True must suppress Rigid Group expansion in assembly_features")
                h0 = feats["hinges"][0]
                self.assertAlmostEqual(h0["pivot"][0], 110.0, delta=0.2)
                self.assertAlmostEqual(h0["pivot"][1], 110.0, delta=0.2)

                # Calling hinge_rotate with hinge_idx=0 on PartA MUST select that exact same hinge axis & move both A and B!
                h_res = hub.assembly_mate({"op": "hinge_rotate", "part_id": "5", "hinge_idx": 0, "angle_deg": 30.0})
                self.assertTrue(h_res["ok"])
                self.assertEqual(h_res["solved"]["pivot"], h0["pivot"])
                self.assertEqual(h_res["solved"]["axis"], h0["axis"])
                moved_oids = {str(t["object_id"]) for t in h_res["solved"]["transforms"]}
                self.assertEqual(moved_oids, {"5", "6"})

                # C2-5: Assembly-world lay_flat on PartA MUST rotate both PartA and rigid group sibling PartB together!
                def _centers():
                    return {str(p["object_id"]): tuple(p["center"]) for p in hub.assembly_meta()["parts"]}

                def _dist(a, b):
                    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))

                c_before = _centers()
                d_before = _dist(c_before["5"], c_before["6"])
                lf = hub.assembly_mate({"op": "lay_flat", "world": "assembly", "part_id": "5", "direction": "+x"})
                self.assertTrue(lf["ok"])
                c_after = _centers()
                self.assertGreater(_dist(c_before["6"], c_after["6"]), 5.0, "Rigid group sibling oid=6 must rotate with lay_flat")
                self.assertAlmostEqual(_dist(c_after["5"], c_after["6"]), d_before, places=1)
                self.assertAlmostEqual(_dist(c_before["7"], c_after["7"]), 0.0, places=2)

                # And skip_group=True on lay_flat rotates ONLY PartA!
                lf_skip = hub.assembly_mate({
                    "op": "lay_flat", "world": "assembly", "part_id": "5", "direction": "+y", "skip_group": True,
                })
                self.assertTrue(lf_skip["ok"])
                c_skip = _centers()
                self.assertAlmostEqual(_dist(c_after["6"], c_skip["6"]), 0.0, places=2)

                for s in hub.plate_sessions.values():
                    s.flush_to_disk(wait=True)
            finally:
                if orig_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work

    def test_session_uid_persists_with_empty_stacks_and_rotates_on_crash_journal_recovery(self):
        """C2-8: session_uid persists even when undo/redo stacks are empty, and rotates on crash-journal recovery."""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "crash_uid.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            work_root = os.path.join(td, "work")

            # 1. Fresh session with empty undo/redo stacks persists undo_history.json.gz + session_uid
            sess1 = plate_ops.PlateWorkingSession(src, work_root=work_root)
            uid1 = sess1.session_uid
            self.assertTrue(os.path.isfile(sess1.history_path))
            self.assertEqual(sess1.undo_stack, [])
            self.assertEqual(sess1.redo_stack, [])

            # Reopening working.3mf cleanly preserves session_uid even with empty stacks!
            sess2 = plate_ops.PlateWorkingSession(sess1.working_path, work_root=work_root)
            self.assertEqual(sess2.session_uid, uid1)

            # Explicit save with empty stacks must NOT delete undo_history.json.gz
            sess2._save_history_locked()
            self.assertTrue(os.path.isfile(sess2.history_path))

            # 2. Simulate an unflushed deferred edit (crash leaving pending_journal.json on disk)
            sess2.transform_assemble(
                [{"object_id": "5", "instance_id": 0, "dz_mm": 12.5}],
                defer_disk=True,
            )
            # Cancel background timer to simulate hard SIGKILL before flush_to_disk ran
            if sess2._flush_timer is not None:
                sess2._flush_timer.cancel()
                sess2._flush_timer = None
            rev_before_crash = sess2.layout_rev
            self.assertTrue(os.path.isfile(sess2.journal_path))

            # Replay journal on restart -> MUST rotate session_uid and bump layout_rev!
            replayed = plate_ops.recover_pending_journal(sess2.working_path)
            self.assertTrue(replayed)
            self.assertFalse(os.path.isfile(sess2.journal_path))

            sess3 = plate_ops.PlateWorkingSession(sess2.working_path, work_root=work_root)
            self.assertNotEqual(sess3.session_uid, uid1, "Crash-journal recovery must rotate session_uid")
            self.assertGreater(sess3.layout_rev, rev_before_crash)

            # Subsequent clean restart preserves the rotated session_uid
            sess4 = plate_ops.PlateWorkingSession(sess3.working_path, work_root=work_root)
            self.assertEqual(sess4.session_uid, sess3.session_uid)

    def test_recover_pending_journal_preserves_journal_if_history_replace_fails(self):
        """R2-codex-8: recover_pending_journal must NOT remove pending_journal.json if rotating undo_history fails."""
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "journal_fail.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            work_root = os.path.join(td, "work")
            sess = plate_ops.PlateWorkingSession(src, work_root=work_root)
            uid_before = sess.session_uid
            sess.transform_assemble([{"object_id": "5", "instance_id": 0, "dz_mm": 4.0}], defer_disk=True)
            if sess._flush_timer is not None:
                sess._flush_timer.cancel()
                sess._flush_timer = None
            self.assertTrue(os.path.isfile(sess.journal_path))

            orig_replace = os.replace

            def _fail_history_replace(src_p, dst_p):
                if dst_p == sess.history_path:
                    raise OSError("simulated disk full on history replace")
                return orig_replace(src_p, dst_p)

            with mock.patch("workspace.plate_ops.os.replace", side_effect=_fail_history_replace):
                with self.assertRaises(OSError):
                    plate_ops.recover_pending_journal(sess.working_path)

            # Journal MUST still exist on disk so a subsequent recovery retries rotation!
            self.assertTrue(os.path.isfile(sess.journal_path))
            # No stray .tmp files left behind
            leftovers = [fn for fn in os.listdir(sess.work_dir) if fn.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            # Retry cleanly without failure -> rotates session_uid and removes journal
            self.assertTrue(plate_ops.recover_pending_journal(sess.working_path))
            self.assertFalse(os.path.isfile(sess.journal_path))
            sess_after = plate_ops.PlateWorkingSession(sess.working_path, work_root=work_root)
            self.assertNotEqual(sess_after.session_uid, uid_before)

    def test_disk_full_crash_recovery_preserves_journal_and_surfaces_warning(self):
        """F1: ENOSPC during recover_pending_journal in open_file preserves journal & surfaces recovery_warning."""
        import errno
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "diskfull_src.3mf")
            clean_src = os.path.join(td, "clean_other.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            _make_multi_subpart_3mf(clean_src, plate1_xy=(128.0, 128.0))
            orig_work_dir = os.environ.get("BAM_WORK_DIR")
            work_root = os.path.join(td, "work")
            os.environ["BAM_WORK_DIR"] = work_root
            try:
                sess = plate_ops.PlateWorkingSession(src, work_root=work_root)
                sess.transform_assemble([{"object_id": "5", "instance_id": 0, "dz_mm": 6.0}], defer_disk=True)
                if sess._flush_timer is not None:
                    sess._flush_timer.cancel()
                    sess._flush_timer = None
                self.assertTrue(os.path.isfile(sess.journal_path))

                orig_replace = os.replace

                def _enospc_on_history(src_p, dst_p):
                    if dst_p == sess.history_path:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return orig_replace(src_p, dst_p)

                hub = server.WorkspaceHub()
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                with mock.patch("workspace.plate_ops.os.replace", side_effect=_enospc_on_history):
                    st = hub.open_file(src, world="print")

                # Journal remains preserved on disk (never silently discarded)
                self.assertTrue(os.path.isfile(sess.journal_path))
                # Actionable recovery_warning surfaced in both open_file return payload & hub state
                warn = st.get("recovery_warning")
                self.assertTrue(warn)
                self.assertIn("No space left on device", warn)
                self.assertIn("recovery journal", warn)
                self.assertEqual(hub.state.get("recovery_warning"), warn)
                self.assertEqual(hub.snapshot_state().get("recovery_warning"), warn)

                # Next clean project open without recovery failure clears recovery_warning to None
                st_clean = hub.open_file(clean_src, world="print")
                self.assertIsNone(st_clean.get("recovery_warning"))
                self.assertIsNone(hub.state.get("recovery_warning"))

                # Once disk space returns, reopening src replays & clears pending_journal.json cleanly
                st_recovered = hub.open_file(src, world="print")
                self.assertIsNone(st_recovered.get("recovery_warning"))
                self.assertFalse(os.path.isfile(sess.journal_path))
            finally:
                if orig_work_dir is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work_dir

    def test_plate_thumb_embedded_no_light_and_disk_cache(self):
        """Plate thumbnails serve Metadata/plate_no_light_N.png in ~2ms and persist fallback renders to disk."""
        import io
        from PIL import Image
        from unittest import mock
        from workspace import plate_thumbs

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "no_light_plate.3mf")
            _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0))
            buf = io.BytesIO()
            Image.new("RGBA", (64, 64), (255, 255, 255, 255)).save(buf, format="PNG")
            rgba_png = buf.getvalue()
            with zipfile.ZipFile(src, "a") as zf:
                zf.writestr("Metadata/plate_no_light_1.png", rgba_png)

            plates = assembly.inspect_3mf_plates(src)
            self.assertEqual(plates[0]["thumb_file"], "Metadata/plate_no_light_1.png")
            self.assertEqual(plate_thumbs.read_embedded_plate_thumb(src, plate_num=1), rgba_png)

            # Fallback render path (no embedded RGBA thumb) persists across restarts via disk_thumb_get/put
            src2 = os.path.join(td, "no_thumb_plate.3mf")
            _make_multi_subpart_3mf(src2, plate1_xy=(128.0, 128.0))
            orig_work_dir = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                hub = server.WorkspaceHub()
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                hub.open_file(src2, world="print")
                pid = hub.plates[0]["id"]
                hub.plates[0]["_generated_thumb"] = None
                png1 = hub.plate_thumb(pid)
                self.assertTrue(png1 and png1.startswith(b"\x89PNG\r\n\x1a\n"))

                # Clear RAM cache (simulating server restart): second call MUST hit disk cache without re-rendering
                hub.plates[0]["_generated_thumb"] = None
                with mock.patch("workspace.plate_thumbs.render_plate_thumb_from_file", side_effect=AssertionError("should hit disk cache")):
                    png2 = hub.plate_thumb(pid)
                self.assertEqual(png2, png1)
            finally:
                if orig_work_dir is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work_dir

    def test_prime_tower_painted_ext_max_z_and_tight_autofix(self):
        """Painted secondary colors stopping below bbox[5] cap prime tower height, avoiding false overlaps."""
        helmet_r = 102.0
        cx, cy = 146.3, 108.9
        hull = [
            [round(cx + helmet_r * math.cos(math.radians(a)), 3), round(cy + helmet_r * math.sin(math.radians(a)), 3)]
            for a in range(0, 360, 10)
        ]
        helmet = [{
            "id": "p1_3_1",
            "object_id": "3",
            "name": "Stormtrooper",
            "extruder": 1,
            "paint_colors": ["#FFFFFF", "#000000"],
            "paint_extruders": [1, 2],
            "paint_ext_max_z": {"1": 229.83, "2": 187.55},
            "bbox": [cx - helmet_r, cy - helmet_r, 0.0, cx + helmet_r, cy + helmet_r, 229.83],
            "buf_bbox": [cx - helmet_r, cy - helmet_r, 0.0, cx + helmet_r, cy + helmet_r, 229.83],
            "center": [cx, cy, 114.9],
            "hull_2d": hull,
            "hidden": False,
            "parked": False,
        }]
        cfg = {
            "enable_prime_tower": "1",
            "prime_tower_rib_wall": "1",
            "prime_tower_rib_width": "12",
            "prime_tower_fillet_wall": "1",
            "prime_tower_brim_width": "15",
            "prime_tower_width": "35",
            "filament_prime_volume": ["45", "45"],
            "prime_tower_infill_gap": "150%",
            "layer_height": "0.2",
            "wipe_tower_x": ["18.0576"],
            "wipe_tower_y": ["202.117"],
        }
        pt = layout.compute_prime_tower(helmet, cfg=cfg, plate_num=1, bed_mm=(256.0, 256.0))
        self.assertTrue(pt["active"])
        # Tower height must stop at black paint top (187.55mm), NOT white dome crown (229.83mm)
        self.assertAlmostEqual(pt["height_mm"], 187.55, places=1)
        # Side matches BambuStudio formula (12/sqrt(2) + 31.67 = ~40.16mm) without +1.5mm fillet overestimate
        self.assertLess(pt["width_mm"], 41.0)
        # No extra 2.5mm front fillet protrusion outside a 15mm brim
        self.assertAlmostEqual(pt["rect_mm"][1] - pt["brim_rect_mm"][1], 15.0, places=1)
        # Helmet at author pose clears the accurate prime tower cleanly
        viols = layout.detect_plate_violations(helmet, bed_mm=(256.0, 256.0), prime_tower=pt)
        self.assertEqual(viols, [])

        # If helmet is dragged 10mm into the prime tower corner, Auto-Fix tight-fit must recover cleanly
        shifted = [dict(helmet[0])]
        shifted[0]["center"] = [cx - 10.0, cy + 10.0, 114.9]
        shifted[0]["hull_2d"] = [[p[0] - 10.0, p[1] + 10.0] for p in hull]
        shifted[0]["bbox"] = [cx - 10.0 - helmet_r, cy + 10.0 - helmet_r, 0.0, cx - 10.0 + helmet_r, cy + 10.0 + helmet_r, 229.83]
        self.assertTrue(layout.detect_plate_violations(shifted, bed_mm=(256.0, 256.0), prime_tower=pt))
        fixes = layout.compute_autofix_transforms(shifted, bed_mm=(256.0, 256.0), spacing_mm=6.0, prime_tower=pt)
        self.assertEqual(len(fixes), 1)

    def test_pin_transform_uses_active_bed_center_a1_mini(self):
        """Non-256mm bed (A1 mini 180x180, center 90.0): pins and cameras transform around (90, 90), NOT (128, 128)."""
        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "printers.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "a1m", "name": "A1 mini", "model": "A1_MINI"}]}, fh)
            old_cfg = os.environ.get("BAM_PRINTERS_CONFIG")
            os.environ["BAM_PRINTERS_CONFIG"] = cfg
            try:
                hub = server.WorkspaceHub(persist_path=os.path.join(td, "sess.json"))
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                self.assertEqual(hub.active_bed_mm(), (180.0, 180.0))

                hub.plates = [{"id": "pl_a1m", "file": "/tmp/a1m.3mf", "plate_num": 1, "name": "Plate 1"}]
                hub.state["active_plate_id"] = "pl_a1m"

                # Pin placed at scene (10, 0) on an A1 mini bed -> CAD (90 + 10, 90 + 0) = (100, 90),
                # which is +10mm along +X from object center (90, 90).
                pin = hub.add_pin({
                    "mode": "print",
                    "plate_id": "pl_a1m",
                    "plate_view": "3d_model",
                    "x": 10.0,
                    "y": 0.0,
                    "z": 5.0,
                    "part_id": "p1_5_1",
                    "camera": {"pos": [20.0, 40.0, 0.0], "target": [10.0, 5.0, 0.0], "fov": 38},
                    "title": "A1 mini corner pin",
                })
                # Rotate object +90 deg CCW around its center (90, 90) and move center to (100, 110):
                # (100 - 90, 90 - 90) = (+10, 0) rotated +90 deg -> (0, +10), plus (100, 110) = CAD (100, 120)
                # Scene coords relative to A1 mini center (90, 90) => (10.0, 30.0)!
                # (If 128.0 were hardcoded, dx would be (138 - 90) = +48 -> completely wrong!)
                hub._transform_pins_for_moved_objects_locked(
                    [{
                        "object_id": "5",
                        "part_ids": ["p1_5_1"],
                        "old_bbox": [70, 70, 0, 110, 110, 10],
                        "old_cx": 90.0,
                        "old_cy": 90.0,
                        "new_cx": 100.0,
                        "new_cy": 110.0,
                        "rot_z_deg": 90.0,
                        "old_plate_num": 1,
                        "new_plate_num": 1,
                    }],
                    "/tmp/a1m.3mf",
                    {1: "pl_a1m"},
                    {1: "pl_a1m"},
                )
                self.assertAlmostEqual(pin["x"], 10.0, places=2)
                self.assertAlmostEqual(pin["y"], 30.0, places=2)
                # Camera target was at CAD (100, 90) -> moves to CAD (100, 120) -> scene [10.0, 5.0, -30.0]
                self.assertAlmostEqual(pin["camera"]["target"][0], 10.0, places=2)
                self.assertAlmostEqual(pin["camera"]["target"][2], -30.0, places=2)
            finally:
                if old_cfg is None:
                    os.environ.pop("BAM_PRINTERS_CONFIG", None)
                else:
                    os.environ["BAM_PRINTERS_CONFIG"] = old_cfg

    def test_presliced_gcode_3mf_undo_preserves_immutable_gcode_and_slice_version(self):
        """P0-2 guard: pre-sliced .gcode.3mf Edit -> Flush -> Undo retains an immutable .gcode.3mf containing Metadata/plate_1.gcode."""
        mini_gcode = (
            "; total layer number: 2\n"
            "; filament_type = PLA\n"
            "; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; LAYER_HEIGHT: 0.2\n"
            "G1 X110 Y110 Z0.2 F6000\n"
            "; TYPE:Outer wall\n"
            "G1 X140 Y110 E1.2 F1800\n"
            "G1 X140 Y140 E2.4\n"
            "; CHANGE_LAYER\n; Z_HEIGHT: 0.4\n; LAYER_HEIGHT: 0.2\n"
            "G1 X110 Y140 E3.6\n"
        )
        with tempfile.TemporaryDirectory() as td:
            old_work = os.environ.get("BAM_WORK_DIR")
            old_state = os.environ.get("BAM_STATE_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            try:
                base_3mf = os.path.join(td, "presliced.gcode.3mf")
                _make_multi_subpart_3mf(base_3mf, plate1_xy=(128.0, 128.0))
                with zipfile.ZipFile(base_3mf, "a", compression=zipfile.ZIP_DEFLATED) as z:
                    z.writestr("Metadata/plate_1.gcode", mini_gcode)

                hub = server.WorkspaceHub(persist_path=os.path.join(td, "sess.json"))
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                hub.open_file(base_3mf, world="print")

                pl = hub.plates[0]
                self.assertTrue(pl["has_gcode"])
                self.assertIsNotNone(pl["_parsed_slice"])
                pid = pl["id"]
                part_id = hub.print_loaded_mesh["parts"][0]["id"]

                # Edit Plate 1 -> invalidates slice, stashes pre-sliced G-code into immutable disk cache
                hub.plate_edit("transform", {
                    "plate_id": pid,
                    "transforms": [{"part_id": part_id, "dx_mm": 15.0, "dy_mm": 0.0}],
                })
                sess = next(iter(hub.plate_sessions.values()))
                # Flush working.3mf -> strips Metadata/plate_1.gcode from working.3mf!
                sess.flush_to_disk(wait=True)
                with zipfile.ZipFile(sess.working_path, "r") as z:
                    self.assertNotIn("Metadata/plate_1.gcode", z.namelist())
                self.assertFalse(pl["has_gcode"])

                # Undo -> must restore cached slice pointing to an IMMUTABLE .gcode.3mf with Metadata/plate_1.gcode intact!
                sv_before = int(pl.get("slice_version") or 0)
                u_res = hub.plate_edit("undo", {"plate_id": pid})
                self.assertTrue(u_res["ok"])
                self.assertTrue(pl["has_gcode"])
                self.assertTrue(u_res["state"]["has_slice"])
                self.assertGreater(int(pl.get("slice_version") or 0), sv_before)
                self.assertEqual(u_res["state"]["slice_version"], pl["slice_version"])

                cached_path = pl.get("_cached_gcode_path")
                self.assertTrue(cached_path and os.path.isfile(cached_path))
                self.assertNotEqual(os.path.abspath(cached_path), os.path.abspath(sess.working_path))
                with zipfile.ZipFile(cached_path, "r") as z:
                    self.assertIn("Metadata/plate_1.gcode", z.namelist())
            finally:
                if old_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = old_work
                if old_state is None:
                    os.environ.pop("BAM_STATE_DIR", None)
                else:
                    os.environ["BAM_STATE_DIR"] = old_state

    def test_cross_plate_xml_undo_redo_preserves_active_plate_slice(self):
        """Undoing/redoing a Plate 2 XML edit while viewing Plate 1 restores Plate 2's slice and leaves Plate 1 untouched."""
        mini_gcode_p1 = (
            "; total layer number: 1\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; LAYER_HEIGHT: 0.2\n"
            "G1 X110 Y110 Z0.2 F6000\n; TYPE:Outer wall\nG1 X130 Y110 E1.0 F1800\n"
        )
        mini_gcode_p2 = (
            "; total layer number: 1\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; LAYER_HEIGHT: 0.2\n"
            "G1 X120 Y120 Z0.2 F6000\n; TYPE:Outer wall\nG1 X145 Y120 E1.5 F1800\n"
        )
        with tempfile.TemporaryDirectory() as td:
            old_work = os.environ.get("BAM_WORK_DIR")
            old_state = os.environ.get("BAM_STATE_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            try:
                src = os.path.join(td, "two_plates.gcode.3mf")
                _make_multi_subpart_3mf(src, plate1_xy=(128.0, 128.0), plate2_xy=(307.2 + 128.0, 128.0))
                with zipfile.ZipFile(src, "a", compression=zipfile.ZIP_DEFLATED) as z:
                    z.writestr("Metadata/plate_1.gcode", mini_gcode_p1)
                    z.writestr("Metadata/plate_2.gcode", mini_gcode_p2)

                hub = server.WorkspaceHub(persist_path=os.path.join(td, "sess.json"))
                hub._schedule_save_session = lambda immediate=False: None
                hub.broadcast = lambda *a, **kw: None
                hub.open_file(src, world="print")

                pl1 = next(x for x in hub.plates if x["plate_num"] == 1)
                pl2 = next(x for x in hub.plates if x["plate_num"] == 2)
                self.assertTrue(pl1["has_gcode"])
                self.assertIsNotNone(pl1["_parsed_slice"])

                # Switch to Plate 2 (loads mesh + parses Plate 2 slice) and edit Plate 2
                hub.select_plate(pl2["id"])
                self.assertTrue(pl2["has_gcode"])
                self.assertIsNotNone(pl2["_parsed_slice"])
                p2_part_id = pl2["_loaded_mesh"]["parts"][0]["id"]
                hub.plate_edit("transform", {
                    "plate_id": pl2["id"],
                    "transforms": [{"part_id": p2_part_id, "dx_mm": 10.0, "dy_mm": 0.0}],
                })
                self.assertFalse(pl2["has_gcode"])

                # Switch back to Plate 1 — Plate 1 must still be sliced
                hub.select_plate(pl1["id"])
                self.assertEqual(hub.state["active_plate_id"], pl1["id"])
                self.assertTrue(pl1["has_gcode"])
                self.assertTrue(hub.state["has_slice"])
                p1_parsed_before = pl1["_parsed_slice"]

                # Undo while viewing Plate 1 -> must restore Plate 2's cached slice AND leave Plate 1 untouched!
                u_res = hub.plate_edit("undo", {"plate_id": pl1["id"]})
                self.assertTrue(u_res["ok"])
                self.assertTrue(pl2["has_gcode"], "Plate 2's cached slice must be restored on cross-plate Undo")
                self.assertIsNotNone(pl2["_parsed_slice"])
                self.assertTrue(pl1["has_gcode"], "Active Plate 1's slice must NOT be invalidated on cross-plate Undo")
                self.assertIs(pl1["_parsed_slice"], p1_parsed_before)
                self.assertIs(hub.parsed_slice, p1_parsed_before)
                self.assertTrue(hub.state["has_slice"])

                # Redo while viewing Plate 1 -> reapplies Plate 2's edit and STILL leaves Plate 1 untouched!
                r_res = hub.plate_edit("redo", {"plate_id": pl1["id"]})
                self.assertTrue(r_res["ok"])
                self.assertFalse(pl2["has_gcode"])
                self.assertTrue(pl1["has_gcode"], "Active Plate 1's slice must NOT be invalidated on cross-plate Redo")
                self.assertIs(pl1["_parsed_slice"], p1_parsed_before)
                self.assertTrue(hub.state["has_slice"])
            finally:
                if old_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = old_work
                if old_state is None:
                    os.environ.pop("BAM_STATE_DIR", None)
                else:
                    os.environ["BAM_STATE_DIR"] = old_state

    def test_save_disk_slice_cache_old_mtime_not_pruned_and_undo_stash_isolated(self):
        """Old-mtime gcode saved into a full 12-entry disk cache must NOT be pruned; undo stash uses undo_stash/."""
        from unittest import mock
        from workspace import slice_service

        with tempfile.TemporaryDirectory() as td:
            cache_dir = os.path.join(td, "slice-cache")
            os.makedirs(cache_dir, exist_ok=True)
            old_cache_env = os.environ.get("BAM_SLICE_CACHE_DIR")
            os.environ["BAM_SLICE_CACHE_DIR"] = cache_dir
            try:
                # Fill disk cache with 12 recent entries
                for i in range(12):
                    src = os.path.join(td, f"recent_{i}.gcode.3mf")
                    with open(src, "wb") as fh:
                        fh.write(f"recent-{i}".encode("utf-8"))
                    saved = slice_service.save_disk_slice_cache([f"recent-{i}"], src, {}, 1)
                    self.assertTrue(saved and os.path.isfile(saved))

                # Create a source file with a very old mtime (year 2001) and save it into the full cache
                old_src = os.path.join(td, "ancient.gcode.3mf")
                with open(old_src, "wb") as fh:
                    fh.write(b"ancient-gcode-payload")
                os.utime(old_src, (1000000000, 1000000000))

                saved_old = slice_service.save_disk_slice_cache(["ancient-key"], old_src, {}, 1)
                self.assertIsNotNone(saved_old)
                self.assertTrue(
                    os.path.isfile(saved_old),
                    "Newly saved old-mtime entry must NOT be immediately pruned from a full 12-entry cache",
                )
                self.assertIsNotNone(slice_service.lookup_disk_slice_cache(["ancient-key"]))

                # Undo stash for mutable working.3mf must hardlink into undo_stash/ WITHOUT polluting exact-request cache
                work_3mf = os.path.join(td, "working.3mf")
                with open(work_3mf, "wb") as fh:
                    fh.write(b"working-3mf-bytes")

                exact_before = {fn for fn in os.listdir(cache_dir) if fn.endswith(".gcode.3mf")}
                hub = server.WorkspaceHub()
                pl1 = {"id": "p1", "file": work_3mf, "plate_num": 1, "has_gcode": True, "_parsed_slice": {"layers": [1]}}
                pl2 = {"id": "p2", "file": work_3mf, "plate_num": 2, "has_gcode": True, "_parsed_slice": {"layers": [2]}}
                with mock.patch.object(
                    slice_service,
                    "default_slice_key_for_plate",
                    side_effect=lambda _h, x: ("undo-skey", x["plate_num"]),
                ), mock.patch.object(hub, "session_for_file_locked", return_value=None):
                    slice_service.stash_plate_slices_for_undo_locked(hub, [pl1, pl2])

                exact_after = {fn for fn in os.listdir(cache_dir) if fn.endswith(".gcode.3mf")}
                self.assertEqual(exact_before, exact_after, "Undo stash must NOT pollute exact-request disk cache")

                pkg1 = hub.orchestrator.get_cached_slice(("undo-skey", 1))
                pkg2 = hub.orchestrator.get_cached_slice(("undo-skey", 2))
                self.assertIsNotNone(pkg1)
                self.assertIsNotNone(pkg2)
                self.assertIn("undo_stash", pkg1["file"])
                self.assertEqual(pkg1["file"], pkg2["file"], "Plates sharing one working.3mf should share one linked stash artifact")
                self.assertEqual(os.stat(pkg1["file"]).st_ino, os.stat(work_3mf).st_ino, "Expected O(1) hardlink on same FS")

                # When preservation fails (returns None), must NOT stash mutable working.3mf in RAM cache!
                hub2 = server.WorkspaceHub()
                pl3 = {"id": "p3", "file": work_3mf, "plate_num": 1, "has_gcode": True, "_parsed_slice": {"layers": [1]}}
                with mock.patch.object(
                    slice_service, "default_slice_key_for_plate", return_value=("fail-skey", 1)
                ), mock.patch.object(hub2, "session_for_file_locked", return_value=None), \
                   mock.patch.object(slice_service, "_preserve_working_for_undo", return_value=None):
                    slice_service.stash_plate_slices_for_undo_locked(hub2, [pl3])
                self.assertIsNone(
                    hub2.orchestrator.get_cached_slice(("fail-skey", 1)),
                    "Failed preservation must skip stashing mutable working.3mf so Undo never points to a stripped file",
                )
            finally:
                if old_cache_env is None:
                    os.environ.pop("BAM_SLICE_CACHE_DIR", None)
                else:
                    os.environ["BAM_SLICE_CACHE_DIR"] = old_cache_env


if __name__ == "__main__":
    unittest.main()
