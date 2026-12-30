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

    def test_tier1_fails_closed_on_dropped_and_mismatched_config_block_keys(self):
        """Tier 1 must fail closed when non-allowlisted CONFIG_BLOCK keys are dropped or ignored, and test project+plate+object scopes."""
        fake_schema = {
            "fields": [
                {"key": "wall_loops", "type": "int", "min": 1, "max": 10},
                {"key": "top_shell_layers", "type": "int", "min": 1, "max": 10},
                {"key": "sparse_infill_density", "type": "percent", "min": 0, "max": 100},
            ]
        }
        fix_map = {
            "cube_20mm": {"name": "cube_20mm", "path": "/tmp/cube.3mf", "sha256": "aaa"},
            "multi_object_plate": {"name": "multi_object_plate", "path": "/tmp/mo.3mf", "sha256": "bbb"},
        }

        def fake_slice(fix_info, engine, **kw):
            tag = "%s|%s|%s|%s" % (
                fix_info["name"],
                sorted((kw.get("patch") or {}).items()),
                sorted((kw.get("plate_patch") or {}).items()),
                sorted((kw.get("object_patches") or {}).items()),
            )
            return {"ok": True, "cached": False, "path": tag, "elapsed_s": 0.01}

        def fake_extract(tag):
            if tag.startswith("cube_20mm|[]|"):
                return {
                    "config_block": {
                        "wall_loops": "2",
                        "top_shell_layers": "4",
                        "sparse_infill_density": "15%",
                    },
                    "unknown_features": {},
                }
            if tag.startswith("cube_20mm|"):
                # wall_loops dropped (missing!), top_shell_layers passed (5), sparse_infill_density coerced (allowlisted!)
                return {
                    "config_block": {
                        "top_shell_layers": "5",
                        "sparse_infill_density": "15%",
                    },
                    "unknown_features": {},
                }
            if "object_patches" in tag or "[('3'," in tag:
                return {"config_block": {"wall_loops": "2"}, "inner_wall_segs": 80, "layer_count": 20, "unknown_features": {}}
            if "[('print_sequence'," in tag:
                return {"config_block": {"wall_loops": "2", "print_sequence": "by object"}, "inner_wall_segs": 40, "layer_count": 40, "unknown_features": {}}
            return {"config_block": {"wall_loops": "2", "print_sequence": "by layer"}, "inner_wall_segs": 40, "layer_count": 20, "unknown_features": {}}

        with mock.patch("workspace.slicer_catalog.reconcile_schema", return_value=fake_schema), \
             mock.patch.object(tiers, "slice_cached", side_effect=fake_slice), \
             mock.patch.object(contracts, "extract_gcode_signals", side_effect=fake_extract):
            res = tiers.run_tier1_plumbing(
                {"id": "bambu_studio", "family": "bambu"},
                fix_map,
                batch_size=10,
                max_workers=1,
            )

        self.assertFalse(res["ok"], "Dropped CONFIG_BLOCK key must fail Tier 1")
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["passed"], 1)
        self.assertEqual(res["coerced_or_clamped"], 1)
        self.assertEqual(res["failures"][0]["key"], "wall_loops")
        self.assertEqual(res["failures"][0]["error"], "dropped_from_config_block")
        self.assertTrue(res["scope_cascade"]["ok"])
        self.assertEqual(res["scope_cascade"]["tested_scopes"], ["project", "plate", "object"])
        self.assertTrue(res["scope_cascade"]["plate_ok"])
        self.assertTrue(res["scope_cascade"]["object_ok"])

    def test_tier3_unpacks_real_binary_s3d_and_layer_3d_payloads(self):
        """Tier 3 must unpack real pack_slice_3d & build_slice_layer_3d_payload binary bytes (kills M11)."""
        self.assertFalse(hasattr(tiers, "_unpack_s3d_v5"), "Dead _unpack_s3d_v5 with bogus S3D5 magic must be removed")

        # Build a realistic parsed G-code structure with a closed 10x10mm outer-wall square + non-planar scarf seg
        def _seg(x0, y0, x1, y1, feat="Outer wall", dz=0.0, ztop=0.4):
            # Matches gcode_inspect.parser segment tuple layout (len 14)
            return (x0, y0, x1, y1, 0.42, 120.0, 10.0, feat, 0, dz, 0.0, 220.0, 80.0, ztop)

        sq_segs = [
            _seg(10.0, 10.0, 20.0, 10.0, dz=0.02, ztop=0.4),
            _seg(20.0, 10.0, 20.0, 20.0, ztop=0.4),
            _seg(20.0, 20.0, 10.0, 20.0, ztop=0.4),
            _seg(10.0, 20.0, 10.0, 10.0, ztop=0.4),
        ]
        parsed = {
            "file": "synthetic.gcode.3mf",
            "plate": 1,
            "bbox": [10.0, 10.0, 20.0, 20.0],
            "layer_nums": [1, 2],
            "header": {},
            "config": {"layer_height": "0.2", "filament_colour": ["#DCDCDC"]},
            "layers": {
                1: {"z": 0.2, "height": 0.2, "filaments": [0], "segs": [_seg(10.0, 10.0, 20.0, 10.0, ztop=0.2), _seg(20.0, 10.0, 20.0, 20.0, ztop=0.2), _seg(20.0, 20.0, 10.0, 20.0, ztop=0.2), _seg(10.0, 20.0, 10.0, 10.0, ztop=0.2)], "travels": []},
                2: {"z": 0.4, "height": 0.2, "filaments": [0], "segs": sq_segs, "travels": []},
            },
        }
        with tempfile.TemporaryDirectory(prefix="bam-t3-test-") as td:
            dummy_path = os.path.join(td, "fake.gcode.3mf")
            with open(dummy_path, "wb") as fh:
                fh.write(b"fake")
            tier2_out = {
                "results": [{
                    "id": "scarf_square",
                    "path": dummy_path,
                    "nonplanar_segs": 1,
                    "unknown_features": {},
                }]
            }
            with mock.patch.object(contracts, "extract_gcode_signals", return_value={"parsed": parsed}):
                t3 = tiers.run_tier3_buffer_fidelity(tier2_out, repo_root=REPO_ROOT)

        self.assertTrue(t3["ok"], "Tier 3 should pass on valid packed binary buffers: %r" % (t3,))
        self.assertEqual(t3["tested"], 1)
        self.assertEqual(t3["passed"], 1)
        rec = t3["results"][0]
        self.assertGreater(rec["s3d_segments"], 0)
        self.assertEqual(rec["mid_layer_segs"], 4)
        self.assertEqual(rec["bead_segments"], 4)
        self.assertGreater(rec["bead_weld_rate"], 0.5)

        # Truncated binary payload must raise in _unpack_layer_3d_payload (fail closed)
        raw_lay = slice_stream.build_slice_layer_3d_payload(parsed, 2)
        self.assertIsInstance(raw_lay, bytes)
        unpacked = tiers._unpack_layer_3d_payload(raw_lay)
        self.assertEqual(unpacked["count"], 4)
        with self.assertRaises(ValueError):
            tiers._unpack_layer_3d_payload(raw_lay[:-4])

    def test_tier5_wake_timeout_still_restores_smart_plug_power(self):
        """P0-8: Wake timeout must execute --restore-power shutoff in finally (never early-return past finally)."""
        with tempfile.TemporaryDirectory(prefix="bam-t5-wake-") as td:
            dummy = os.path.join(td, "job.gcode.3mf")
            with open(dummy, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)
            fake_pm = mock.MagicMock()
            fake_pm.get_printer.return_value = {"id": "p1s-default", "model": "P1S", "gateway_url": "http://127.0.0.1:8011"}
            fake_pm.get_status.return_value = {"online": False, "state": "OFFLINE", "busy": False, "plug_state": "OFF"}
            fake_pm.set_plug.return_value = {"ok": True}
            with mock.patch("workspace.printers.PrinterManager", return_value=fake_pm):
                res = tiers.run_tier5_printer_delivery(
                    {"id": "bambu_studio", "family": "bambu"},
                    dummy,
                    printer_id="p1s-default",
                    hardware_live=True,
                    allow_power_on=True,
                    restore_power=True,
                    wake_timeout_s=0.02,
                )
            self.assertFalse(res["ok"])
            self.assertIn("did not come online", res["error"])
            fake_pm.set_plug.assert_any_call(fake_pm.get_printer.return_value, True)
            fake_pm.set_plug.assert_any_call(fake_pm.get_printer.return_value, False)
            fake_pm.send_print.assert_not_called()

    def test_tier5_busy_flag_aborts_even_when_gcode_state_idle(self):
        """P0-8: Pre-flight busy check must inspect st0['busy'] independently of gcode_state."""
        with tempfile.TemporaryDirectory(prefix="bam-t5-busyflag-") as td:
            dummy = os.path.join(td, "job.gcode.3mf")
            with open(dummy, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)
            fake_pm = mock.MagicMock()
            fake_pm.get_printer.return_value = {"id": "p1s-default", "model": "P1S", "gateway_url": "http://127.0.0.1:8011"}
            fake_pm.get_status.return_value = {"online": True, "state": "IDLE", "busy": True}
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

    def test_tier5_requires_stop_ok_and_zero_heater_targets(self):
        """P0-8: Tier 5 final ok verdict must require stop_ok AND confirmed 0C nozzle/bed targets."""
        with tempfile.TemporaryDirectory(prefix="bam-t5-stop-") as td:
            dummy = os.path.join(td, "job.gcode.3mf")
            with open(dummy, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)
            pr_obj = {"id": "p1s-default", "model": "P1S", "gateway_url": "http://127.0.0.1:8011"}

            # Case 1: stop_ok=False -> ok MUST be False even if heaters are 0C
            fake_pm1 = mock.MagicMock()
            fake_pm1.get_printer.return_value = pr_obj
            fake_pm1.get_status.side_effect = [
                {"online": True, "state": "IDLE", "busy": False},
                {"online": True, "state": "PREPARE", "print_error": 0},
                {"online": True, "state": "IDLE", "temperatures": {"nozzle_target": 0.0, "bed_target": 0.0}},
            ]
            fake_pm1.send_print.return_value = {"ok": True}
            fake_pm1.control_print.return_value = {"ok": False}
            with mock.patch("workspace.printers.PrinterManager", return_value=fake_pm1):
                r1 = tiers.run_tier5_printer_delivery(
                    {"id": "bambu_studio", "family": "bambu"},
                    dummy,
                    printer_id="p1s-default",
                    hardware_live=True,
                    cool_timeout_s=0.02,
                )
            self.assertFalse(r1["ok"])
            self.assertFalse(r1["stop_ok"])

            # Case 2: Non-zero heater target (nested temperatures dict) -> ok MUST be False
            fake_pm2 = mock.MagicMock()
            fake_pm2.get_printer.return_value = pr_obj
            st_seq2 = [
                {"online": True, "state": "IDLE", "busy": False},
                {"online": True, "state": "PREPARE", "print_error": 0},
            ]
            hot_st = {"online": True, "state": "IDLE", "temperatures": {"nozzle_target": 210.0, "bed_target": 0.0}}
            fake_pm2.get_status.side_effect = lambda *_a, **_kw: st_seq2.pop(0) if st_seq2 else hot_st
            fake_pm2.send_print.return_value = {"ok": True}
            fake_pm2.control_print.return_value = {"ok": True}
            with mock.patch("workspace.printers.PrinterManager", return_value=fake_pm2):
                r2 = tiers.run_tier5_printer_delivery(
                    {"id": "bambu_studio", "family": "bambu"},
                    dummy,
                    printer_id="p1s-default",
                    hardware_live=True,
                    cool_timeout_s=0.02,
                )
            self.assertFalse(r2["ok"])
            self.assertFalse(r2["heaters_off"])
            self.assertEqual(r2["final_nozzle_target"], 210.0)

            # Case 3: stop_ok=True AND confirmed 0C nozzle & bed targets -> ok MUST be True
            fake_pm3 = mock.MagicMock()
            fake_pm3.get_printer.return_value = pr_obj
            fake_pm3.get_status.side_effect = [
                {"online": True, "state": "IDLE", "busy": False},
                {"online": True, "state": "PREPARE", "print_error": 0},
                {"online": True, "state": "IDLE", "temperatures": {"nozzle_target": 0.0, "bed_target": 0.0}},
            ]
            fake_pm3.send_print.return_value = {"ok": True}
            fake_pm3.control_print.return_value = {"ok": True}
            with mock.patch("workspace.printers.PrinterManager", return_value=fake_pm3):
                r3 = tiers.run_tier5_printer_delivery(
                    {"id": "bambu_studio", "family": "bambu"},
                    dummy,
                    printer_id="p1s-default",
                    hardware_live=True,
                    cool_timeout_s=0.02,
                )
            self.assertTrue(r3["ok"])
            self.assertTrue(r3["stop_ok"])
            self.assertTrue(r3["heaters_off"])
            self.assertEqual(r3["final_nozzle_target"], 0.0)
            self.assertEqual(r3["final_bed_target"], 0.0)

            # Case 4: Missing/None heater targets or disconnected final status -> ok MUST be False
            self.assertFalse(tiers._heaters_confirmed_off({"online": True, "temperatures": {}}))
            self.assertFalse(tiers._heaters_confirmed_off({"online": True, "temperatures": {"nozzle_target": 0.0}}))
            self.assertFalse(tiers._heaters_confirmed_off({"connected": False, "temperatures": {"nozzle_target": 0.0, "bed_target": 0.0}}))
            fake_pm4 = mock.MagicMock()
            fake_pm4.get_printer.return_value = pr_obj
            st_seq4 = [
                {"online": True, "state": "IDLE", "busy": False},
                {"online": True, "state": "PREPARE", "print_error": 0},
            ]
            missing_st = {"online": True, "connected": True, "state": "IDLE", "temperatures": {}}
            fake_pm4.get_status.side_effect = lambda *_a, **_kw: st_seq4.pop(0) if st_seq4 else missing_st
            fake_pm4.send_print.return_value = {"ok": True}
            fake_pm4.control_print.return_value = {"ok": True}
            with mock.patch("workspace.printers.PrinterManager", return_value=fake_pm4):
                r4 = tiers.run_tier5_printer_delivery(
                    {"id": "bambu_studio", "family": "bambu"},
                    dummy,
                    printer_id="p1s-default",
                    hardware_live=True,
                    cool_timeout_s=0.02,
                )
            self.assertFalse(r4["ok"])
            self.assertFalse(r4["heaters_off"])

    def test_tier5_wake_timeout_never_cuts_power_if_plug_already_on(self):
        """Wake timeout during telemetry outage must NOT cut power to a printer whose plug was already ON."""
        with tempfile.TemporaryDirectory(prefix="bam-t5-already-on-") as td:
            dummy = os.path.join(td, "job.gcode.3mf")
            with open(dummy, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)
            pr_obj = {"id": "p1s-default", "model": "P1S", "gateway_url": "http://127.0.0.1:8011"}
            for plug_val in ("ON", None):
                with self.subTest(plug_state=plug_val):
                    fake_pm = mock.MagicMock()
                    fake_pm.get_printer.return_value = pr_obj
                    fake_pm.get_status.return_value = {
                        "online": False, "state": "OFFLINE", "busy": False, "plug_state": plug_val,
                    }
                    fake_pm.set_plug.return_value = {"ok": True}
                    with mock.patch("workspace.printers.PrinterManager", return_value=fake_pm):
                        res = tiers.run_tier5_printer_delivery(
                            {"id": "bambu_studio", "family": "bambu"},
                            dummy,
                            printer_id="p1s-default",
                            hardware_live=True,
                            allow_power_on=True,
                            restore_power=True,
                            wake_timeout_s=0.02,
                        )
                    self.assertFalse(res["ok"])
                    for call in fake_pm.set_plug.call_args_list:
                        self.assertNotEqual(
                            call, mock.call(pr_obj, False),
                            f"Must NOT cut power when initial plug_state={plug_val!r}",
                        )


if __name__ == "__main__":
    unittest.main()
