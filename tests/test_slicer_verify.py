"""Unit tests for the 5-tier slicer verification harness & the production fixes it uncovered."""
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from gcode_inspect import view as gc_view  # noqa: E402
from gui import slicer as gui_slicer  # noqa: E402
from scripts.slicer_verify import contracts, fixtures, tiers  # noqa: E402
from workspace import plate_ops, slice_stream, slicer_catalog  # noqa: E402


class SlicerVerifyFrameworkTest(unittest.TestCase):
    def test_rosetta_stone_fixtures_build_valid_3mfs(self):
        with tempfile.TemporaryDirectory(prefix="bam-fix-test-") as td:
            fmap = fixtures.ensure_fixtures(out_dir=td)
            self.assertEqual(set(fmap.keys()), set(fixtures.FIXTURE_SPECS))
            for name, info in fmap.items():
                self.assertTrue(os.path.isfile(info["path"]), "missing fixture %s" % name)
                self.assertGreater(os.path.getsize(info["path"]), 500)
                self.assertEqual(len(info["sha256"]), 16)

    def test_predicate_evaluator_signal_classes(self):
        base = {"layer_count": 50, "nonplanar_segs": 0, "xy_span_x": 20.0, "nozzle_temps": [220.0], "raw_text": "G1 X10"}
        mut = {"layer_count": 83, "nonplanar_segs": 120, "xy_span_x": 21.0, "nozzle_temps": [235.0], "raw_text": "; HOOK\nG1 X10"}
        self.assertTrue(contracts._eval_predicate({"kind": "gt", "field": "layer_count"}, base, mut)[0])
        self.assertTrue(contracts._eval_predicate({"kind": "delta_ge", "field": "xy_span_x", "min_delta": 0.6}, base, mut)[0])
        self.assertTrue(contracts._eval_predicate({"kind": "contains_val", "field": "nozzle_temps", "value": 235.0, "tol": 1.0}, base, mut)[0])
        self.assertTrue(contracts._eval_predicate({"kind": "raw_contains", "token": "HOOK"}, base, mut)[0])
        self.assertFalse(contracts._eval_predicate({"kind": "lt", "field": "layer_count"}, base, mut)[0])

    def test_internal_bridge_feature_mapped_for_orcaslicer(self):
        self.assertIn("Internal Bridge", gc_view.FEATURE_COLORS)
        self.assertIn("Internal Bridge", slice_stream.FEAT_INDEX)
        self.assertIn("Internal Bridge", slice_stream._SURFACE_FEATS)

    def test_curated_schema_enum_values_match_cpp_truth(self):
        base = slicer_catalog.load_base_schema()
        by_key = {f["key"]: f for f in base["fields"]}
        fuzzy_vals = {o["value"] for o in by_key["fuzzy_skin"]["enum_options"]}
        self.assertIn("external", fuzzy_vals)
        self.assertNotIn("contour", fuzzy_vals)
        scarf_vals = {o["value"] for o in by_key["seam_slope_type"]["enum_options"]}
        self.assertIn("external", scarf_vals)
        self.assertNotIn("contour", scarf_vals)
        iron_vals = {o["value"] for o in by_key["ironing_type"]["enum_options"]}
        self.assertIn("solid", iron_vals)
        self.assertNotIn("all solid", iron_vals)
        self.assertEqual(by_key["fill_multiline"]["type"], "int")
        self.assertEqual(by_key["wipe"]["elem_type"], "bool")

    def test_seam_slope_type_auto_enables_filament_scarf_override(self):
        with tempfile.TemporaryDirectory(prefix="bam-scarf-test-") as td:
            fmap = fixtures.ensure_fixtures(out_dir=td)
            sess = plate_ops.PlateWorkingSession(fmap["cube_20mm"]["path"], work_root=os.path.join(td, "work"))
            res = sess.update_slicer_settings({"seam_slope_type": "external"}, scope="project", plate_num=1, defer_disk=False)
            self.assertTrue(res["ok"])
            self.assertIn("override_filament_scarf_seam_setting", res["updated_keys"])

    def test_promoted_project_settings_keeps_overrides_and_filament_self_index(self):
        from bambu_core import bambu_profiles
        sys_dir = bambu_profiles.bambu_system_profile_dir()
        if not sys_dir:
            self.skipTest("BambuStudio system profiles not installed")
        cfg, n_slots = gui_slicer._build_promoted_project_settings(
            sys_dir,
            {"wall_loops": "5", "filament_colour": ["#112233", "#445566"], "filament_type": ["PLA", "PETG"]},
            "Bambu Lab P1S 0.4 nozzle",
            "0.20mm Standard @BBL X1C",
            "Generic PLA",
        )
        self.assertEqual(n_slots, 2)
        self.assertEqual(cfg["wall_loops"], "5")
        self.assertEqual(cfg["filament_self_index"], ["1", "2"])
        self.assertEqual(len(cfg["filament_extruder_variant"]), 2)

    def test_tier5_refuses_to_interrupt_busy_printer(self):
        with tempfile.TemporaryDirectory(prefix="bam-t5-busy-") as td:
            dummy = os.path.join(td, "job.gcode.3mf")
            with open(dummy, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)
            fake_pm = mock.MagicMock()
            fake_pm.get_printer.return_value = {"id": "p1s-default", "model": "P1S", "gateway_url": "http://127.0.0.1:8011"}
            fake_pm.get_status.return_value = {"online": True, "state": "RUNNING", "busy": True}
            with mock.patch("workspace.printers.PrinterManager", return_value=fake_pm):
                res = tiers.run_tier5_printer_delivery(
                    {"id": "bambu_studio", "family": "bambu"},
                    dummy,
                    printer_id="p1s-default",
                    hardware_live=True,
                )
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("aborted_busy"))
            fake_pm.send_print.assert_not_called()


if __name__ == "__main__":
    unittest.main()
