"""Unit tests for workspace/slicer_catalog.py, 4-scope settings cascade, presets, and version reconciliation."""
import json
import os
import plistlib
import sys
import tempfile
import unittest
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from workspace import plate_ops, slicer_catalog  # noqa: E402


def _make_mock_studio_app(root, version, proc_files):
    app_dir = os.path.join(root, "MockStudio.app")
    p_dir = os.path.join(app_dir, "Contents", "Resources", "profiles", "BBL", "process")
    os.makedirs(p_dir, exist_ok=True)
    with open(os.path.join(app_dir, "Contents", "Info.plist"), "wb") as fh:
        plistlib.dump({"CFBundleShortVersionString": version}, fh)
    for fname, data in proc_files.items():
        with open(os.path.join(p_dir, fname), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    return app_dir


def _make_sample_3mf(path):
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<resources><object id="1" type="model"><mesh>'
        '<vertices><vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/></vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/></triangles>'
        '</mesh></object></resources>'
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 100 0"/></build>'
        '</model>'
    )
    ms_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<config>'
        '<object id="1">'
        '<metadata key="name" value="Gear"/>'
        '<metadata key="extruder" value="1"/>'
        '<part id="2" subtype="normal_part"><metadata key="name" value="Hub"/><metadata key="extruder" value="1"/></part>'
        '</object>'
        '<plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value="Main"/>'
        '<model_instance><metadata key="object_id" value="1"/><metadata key="instance_id" value="0"/></model_instance>'
        '</plate>'
        '</config>'
    )
    cfg = {
        "print_settings_id": "0.20mm Standard @BBL X1C",
        "layer_height": "0.2",
        "wall_loops": "2",
        "sparse_infill_density": "15%",
        "different_settings_to_system": [""],
        "filament_colour": ["#FF0000", "#0000FF"],
        "filament_type": ["PLA", "PETG"],
        "filament_settings_id": ["Bambu PLA Basic", "Bambu PETG HF"],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", model_xml)
        z.writestr("Metadata/model_settings.config", ms_xml)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))


class SlicerCatalogTest(unittest.TestCase):
    def test_older_and_newer_studio_version_reconciliation(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Mock OLDER Studio build missing newer scarf seam keys
            old_app = _make_mock_studio_app(
                os.path.join(td, "old"), "01.08.00.00",
                {"fdm_process_common.json": {
                    "type": "process", "name": "fdm_process_common", "instantiation": "false",
                    "layer_height": "0.2", "wall_loops": "2", "sparse_infill_density": "15%",
                }},
            )
            old_schema = slicer_catalog.reconcile_schema(printer_model="P1S", app_path=old_app)
            old_keys = {f["key"] for f in old_schema["fields"]}
            self.assertEqual(old_schema["studio_version"], "01.08.00.00")
            self.assertIn("wall_loops", old_keys)
            # Scarf seam did not exist in old mock bundle -> hidden automatically!
            self.assertNotIn("seam_slope_steps", old_keys)

            # 2. Mock NEWER Studio build with a brand-new unseen setting + preset inheritance
            new_app = _make_mock_studio_app(
                os.path.join(td, "new"), "03.01.00.00",
                {
                    "fdm_process_common.json": {
                        "type": "process", "name": "fdm_process_common", "instantiation": "false",
                        "layer_height": "0.2", "wall_loops": "2", "future_mega_ironing_pct": "35%",
                    },
                    "0.16mm Optimal @BBL X1C.json": {
                        "type": "process", "name": "0.16mm Optimal @BBL X1C",
                        "inherits": "fdm_process_common", "instantiation": "true",
                        "layer_height": "0.16", "wall_loops": "3",
                    },
                },
            )
            new_schema = slicer_catalog.reconcile_schema(printer_model="P1S", app_path=new_app)
            by_k = {f["key"]: f for f in new_schema["fields"]}
            self.assertIn("future_mega_ironing_pct", by_k)
            self.assertEqual(by_k["future_mega_ironing_pct"]["type"], "percent")
            self.assertTrue(by_k["future_mega_ironing_pct"].get("auto_discovered"))

            # Preset inheritance resolves cleanly and filters for P1S (process_preset_tag == X1C)
            self.assertEqual(len(new_schema["presets"]), 1)
            self.assertEqual(new_schema["presets"][0]["id"], "0.16mm Optimal @BBL X1C")
            resolved = slicer_catalog.resolve_process_preset("0.16mm Optimal @BBL X1C", app_path=new_app)
            self.assertEqual(resolved["layer_height"], "0.16")
            self.assertEqual(resolved["wall_loops"], "3")
            self.assertEqual(resolved["future_mega_ironing_pct"], "35%")

    def test_printer_hardware_capability_filtering_and_temp_clamping(self):
        # Pass non-existent app_path to test pure base schema + printer capability reconciliation
        p1s = slicer_catalog.reconcile_schema(printer_model="P1S", app_path="/nonexistent/studio.app")
        x1e = slicer_catalog.reconcile_schema(printer_model="X1E", app_path="/nonexistent/studio.app")
        p1s_map = {f["key"]: f for f in p1s["fields"]}
        x1e_map = {f["key"]: f for f in x1e["fields"]}

        # P1S has no chamber heater; X1E has a 60C chamber heater and 320C nozzle
        self.assertNotIn("chamber_temperature", p1s_map)
        self.assertIn("chamber_temperature", x1e_map)
        self.assertEqual(p1s_map["textured_plate_temp"]["max"], 100)
        self.assertEqual(x1e_map["textured_plate_temp"]["max"], 120)
        self.assertEqual(x1e_map["nozzle_temperature"]["max"], 320)
        # Bed type enum comes straight from plate_ops.BED_TYPES SSOT
        self.assertEqual([o["value"] for o in p1s_map["curr_bed_type"]["enum_options"]], list(plate_ops.BED_TYPES))

    def test_four_scope_cascade_diffs_presets_and_undo(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.3mf")
            _make_sample_3mf(src)
            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))
            preset_defs = {"layer_height": "0.2", "wall_loops": "2", "sparse_infill_density": "15%"}

            # 1. Project-level edit updates different_settings_to_system
            sess.update_slicer_settings({"wall_loops": "4"}, scope="project", preset_defaults=preset_defs, defer_disk=False)
            st1 = sess.get_effective_slicer_state(plate_num=1, object_id="1", part_id="2", preset_defaults=preset_defs)
            self.assertEqual(st1["project"]["wall_loops"], "4")
            self.assertIn("wall_loops", st1["project_modified"])

            # 2. Plate-level edit (print_sequence)
            sess.update_slicer_settings({"print_sequence": "by object"}, scope="plate", plate_num=1, defer_disk=False)
            # 3. Object-level edit (wall_loops -> 6)
            sess.update_slicer_settings({"wall_loops": "6"}, scope="object", object_id="1", defer_disk=False)
            # 4. Sub-part-level edit (sparse_infill_density -> 80%)
            sess.update_slicer_settings({"sparse_infill_density": "80%"}, scope="part", object_id="1", part_id="2", defer_disk=False)

            st2 = sess.get_effective_slicer_state(plate_num=1, object_id="1", part_id="2", preset_defaults=preset_defs)
            self.assertEqual(st2["plate"]["print_sequence"], "by object")
            self.assertEqual(st2["object"]["wall_loops"], "6")
            self.assertEqual(st2["part"]["sparse_infill_density"], "80%")
            self.assertIn("wall_loops", st2["child_overrides"])
            self.assertEqual(len(st2["filaments"]), 2)

            # Reset project wall_loops back to preset default (None -> restores preset default & clears diff)
            sess.update_slicer_settings({"wall_loops": None}, scope="project", preset_defaults=preset_defs, defer_disk=False)
            st3 = sess.get_effective_slicer_state(plate_num=1, object_id="1", part_id="2", preset_defaults=preset_defs)
            self.assertEqual(st3["project"]["wall_loops"], "2")
            self.assertNotIn("wall_loops", st3["project_modified"])

            # Switch preset while keeping user override on sparse_infill_density
            sess.update_slicer_settings({"sparse_infill_density": "35%"}, scope="project", preset_defaults=preset_defs, defer_disk=False)
            new_defs = {"layer_height": "0.16", "wall_loops": "3", "sparse_infill_density": "15%"}
            r_pre = sess.apply_process_preset("0.16mm Optimal @BBL X1C", new_defs, keep_overrides=True, defer_disk=False)
            self.assertTrue(r_pre["ok"])
            st4 = sess.get_effective_slicer_state(plate_num=1, preset_defaults=new_defs)
            self.assertEqual(st4["preset_id"], "0.16mm Optimal @BBL X1C")
            self.assertEqual(st4["project"]["layer_height"], "0.16")
            self.assertEqual(st4["project"]["sparse_infill_density"], "35%")  # kept user diff!

            # Undo restores previous preset cleanly
            sess.undo(defer_disk=False)
            st5 = sess.get_effective_slicer_state(plate_num=1, preset_defaults=preset_defs)
            self.assertEqual(st5["preset_id"], "0.20mm Standard @BBL X1C")


if __name__ == "__main__":
    unittest.main()
