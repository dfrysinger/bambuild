"""Tests for pluggable slicer engines (Bambu Studio, OrcaSlicer, custom forks) and G-code drying."""
import hashlib
import json
import os
import plistlib
import tempfile
import unittest
import zipfile

from bambu_core import drying_gcode, slicer_engines
from gui import slicer as gui_slicer
from workspace import print_pipeline, printers, slicer_catalog


class SlicerEnginesRegistryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bam-eng-test-")
        self._orig_reg = os.environ.get("BAMBUILD_SLICERS_FILE")
        self._orig_autodisc = os.environ.get("BAMBUILD_DISABLE_APP_AUTODISCOVERY")
        os.environ["BAMBUILD_SLICERS_FILE"] = os.path.join(self._tmp.name, "slicers.json")
        os.environ["BAMBUILD_DISABLE_APP_AUTODISCOVERY"] = "1"

    def tearDown(self):
        if self._orig_reg is None:
            os.environ.pop("BAMBUILD_SLICERS_FILE", None)
        else:
            os.environ["BAMBUILD_SLICERS_FILE"] = self._orig_reg
        if self._orig_autodisc is None:
            os.environ.pop("BAMBUILD_DISABLE_APP_AUTODISCOVERY", None)
        else:
            os.environ["BAMBUILD_DISABLE_APP_AUTODISCOVERY"] = self._orig_autodisc
        self._tmp.cleanup()

    def _make_fake_app(self, name, exe_name="OrcaSlicer", version="2.4.2-fine", bundle_id="com.orcaslicer.FineLayers"):
        app = os.path.join(self._tmp.name, "%s.app" % name)
        mac = os.path.join(app, "Contents", "MacOS")
        prof = os.path.join(app, "Contents", "Resources", "profiles", "BBL", "process")
        os.makedirs(mac, exist_ok=True)
        os.makedirs(prof, exist_ok=True)
        bin_p = os.path.join(mac, exe_name)
        with open(bin_p, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(bin_p, 0o755)
        with open(os.path.join(app, "Contents", "Info.plist"), "wb") as fh:
            plistlib.dump({
                "CFBundleName": name,
                "CFBundleExecutable": exe_name,
                "CFBundleShortVersionString": version,
                "CFBundleIdentifier": bundle_id,
            }, fh)
        with open(os.path.join(prof, "fine_layers_common.json"), "w", encoding="utf-8") as fh:
            json.dump({"name": "fine_layers_common", "fine_layer_height": "0.05", "fine_layer_flow_ratio": "1.05"}, fh)
        return app, bin_p

    def test_custom_fork_upsert_inference_and_remove(self):
        app, bin_p = self._make_fake_app("OrcaSlicer-FineLayers")
        added = slicer_engines.upsert_slicer_engine({
            "id": "orca-fine-layers",
            "name": "OrcaSlicer (Fine Layers)",
            "app_path": app,
            "notes": "Two layer heights per layer",
        })
        self.assertEqual(added["id"], "orca-fine-layers")
        self.assertEqual(added["family"], "orca")
        self.assertEqual(added["binary"], os.path.abspath(bin_p))
        self.assertEqual(added["version"], "2.4.2-fine")
        self.assertTrue(added["available"])
        self.assertTrue(added["custom"])
        self.assertTrue(os.path.isdir(added["profiles_dir"]))

        listed = slicer_engines.list_slicer_engines(include_unavailable=True)
        ids = [e["id"] for e in listed]
        self.assertIn("bambu_studio", ids)
        self.assertIn("orca-fine-layers", ids)

        # Schema reconciliation automatically surfaces fork-only keys (fine_layer_height!)
        schema = slicer_catalog.reconcile_schema(printer_model="P1S", slicer_engine="orca-fine-layers")
        self.assertEqual(schema["slicer_engine"]["id"], "orca-fine-layers")
        field_keys = {f["key"] for f in schema["fields"]}
        self.assertIn("fine_layer_height", field_keys)
        self.assertIn("fine_layer_flow_ratio", field_keys)

        # Built-in IDs cannot be overwritten or removed
        with self.assertRaises(ValueError):
            slicer_engines.upsert_slicer_engine({"id": "bambu_studio", "name": "Hack", "app_path": app})
        with self.assertRaises(ValueError):
            slicer_engines.remove_slicer_engine("orca_slicer")

        # Missing binary fails closed
        with self.assertRaises(ValueError):
            slicer_engines.upsert_slicer_engine({"id": "missing-fork", "name": "Missing", "binary": "/no/such/slicer"})

        # Clean removal
        rem = slicer_engines.remove_slicer_engine("orca-fine-layers")
        self.assertEqual(rem["removed"], "orca-fine-layers")
        with self.assertRaises(ValueError):
            slicer_engines.get_slicer_engine("orca-fine-layers")

    def test_slice_key_distinguishes_slicer_engines(self):
        k_default = print_pipeline.build_slice_key("sig", 1, "Textured PEI Plate", False, [], [], printer_model="P1S")
        k_bambu = print_pipeline.build_slice_key("sig", 1, "Textured PEI Plate", False, [], [], printer_model="P1S", slicer_engine="bambu_studio")
        k_orca = print_pipeline.build_slice_key("sig", 1, "Textured PEI Plate", False, [], [], printer_model="P1S", slicer_engine="orca_slicer")
        self.assertEqual(k_default, k_bambu)
        self.assertNotEqual(k_default, k_orca)

    def test_orca_config_sanitizer_normalizes_bambu_sentinels(self):
        cfg = {"tree_support_wall_count": "-1", "layer_height": "0.2", "fine_layer_height": "0.05"}
        fixed = gui_slicer._sanitize_config_for_orca(cfg)
        self.assertEqual(fixed["tree_support_wall_count"], "0")
        self.assertEqual(fixed["fine_layer_height"], "0.05")
        self.assertEqual(cfg["tree_support_wall_count"], "-1")  # original not mutated

    @unittest.skipUnless(
        os.path.isfile("/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"),
        "OrcaSlicer not installed at /Applications/OrcaSlicer.app",
    )
    def test_real_orcaslicer_cli_slice_end_to_end(self):
        stl = os.path.join(self._tmp.name, "cube.stl")
        with open(stl, "w", encoding="utf-8") as fh:
            fh.write(
                "solid c\n"
                "facet normal 0 0 -1\nouter loop\nvertex 0 0 0\nvertex 10 0 0\nvertex 10 10 0\nendloop\nendfacet\n"
                "facet normal 0 0 -1\nouter loop\nvertex 0 0 0\nvertex 10 10 0\nvertex 0 10 0\nendloop\nendfacet\n"
                "facet normal 0 0 1\nouter loop\nvertex 0 0 10\nvertex 10 10 10\nvertex 10 0 10\nendloop\nendfacet\n"
                "facet normal 0 0 1\nouter loop\nvertex 0 0 10\nvertex 0 10 10\nvertex 10 10 10\nendloop\nendfacet\n"
                "facet normal 0 -1 0\nouter loop\nvertex 0 0 0\nvertex 10 0 10\nvertex 10 0 0\nendloop\nendfacet\n"
                "facet normal 0 -1 0\nouter loop\nvertex 0 0 0\nvertex 0 0 10\nvertex 10 0 10\nendloop\nendfacet\n"
                "facet normal 0 1 0\nouter loop\nvertex 0 10 0\nvertex 10 10 0\nvertex 10 10 10\nendloop\nendfacet\n"
                "facet normal 0 1 0\nouter loop\nvertex 0 10 0\nvertex 10 10 10\nvertex 0 10 10\nendloop\nendfacet\n"
                "facet normal -1 0 0\nouter loop\nvertex 0 0 0\nvertex 0 10 0\nvertex 0 10 10\nendloop\nendfacet\n"
                "facet normal -1 0 0\nouter loop\nvertex 0 0 0\nvertex 0 10 10\nvertex 0 0 10\nendloop\nendfacet\n"
                "facet normal 1 0 0\nouter loop\nvertex 10 0 0\nvertex 10 0 10\nvertex 10 10 10\nendloop\nendfacet\n"
                "facet normal 1 0 0\nouter loop\nvertex 10 0 0\nvertex 10 10 10\nvertex 10 10 0\nendloop\nendfacet\n"
                "endsolid c\n"
            )
        out_path = os.path.join(self._tmp.name, "orca_cube.gcode.3mf")
        res = gui_slicer.slice_file(
            stl,
            plate=1,
            out_path=out_path,
            expected_bed_type="Textured PEI Plate",
            printer_model="P1S",
            slicer_engine="orca_slicer",
            timeout=90,
        )
        self.assertTrue(os.path.isfile(out_path))
        self.assertEqual(res["slicer_engine"], "orca_slicer")
        self.assertEqual(res["slicer_family"], "orca")
        self.assertGreater(res["layers"] or 0, 10)
        with zipfile.ZipFile(out_path) as zf:
            names = set(zf.namelist())
            self.assertIn("Metadata/plate_1.gcode", names)
            self.assertIn("Metadata/slice_info.config", names)

        # OrcaSlicer 2.4+ schema must auto-probe and expose Z contouring (zaa_enabled + sub-settings)
        orca_schema = slicer_catalog.reconcile_schema(printer_model="P1S", slicer_engine="orca_slicer")
        orca_by_key = {f["key"]: f for f in orca_schema["fields"]}
        self.assertIn("zaa_enabled", orca_by_key)
        self.assertEqual(orca_by_key["zaa_enabled"]["label"], "Z contouring")
        self.assertEqual(orca_by_key["zaa_enabled"]["tab"], "quality")
        self.assertIn("zaa_min_z", orca_by_key)
        self.assertIn("zaa_minimize_perimeter_height", orca_by_key)
        self.assertIn("zaa_dont_alternate_fill_direction", orca_by_key)

        bs_schema = slicer_catalog.reconcile_schema(printer_model="P1S", slicer_engine="bambu_studio")
        bs_by_key = {f["key"]: f for f in bs_schema["fields"]}
        self.assertNotIn("zaa_enabled", bs_by_key)
        # Unified Bambu Studio C++ probe must surface C++-only settings with tooltips, diagrams, and developer tier
        self.assertIn("conformal_infill", bs_by_key)
        self.assertTrue(bs_by_key["conformal_infill"].get("tooltip"))
        self.assertIn("alternate_extra_wall", bs_by_key)
        self.assertTrue(bs_by_key["alternate_extra_wall"].get("help_media"))
        self.assertIn("precise_outer_wall", bs_by_key)
        self.assertTrue(any(f.get("tier") == "developer" for f in bs_schema["fields"]))
        self.assertNotIn("conformal_infill", orca_by_key)
        self.assertTrue(any(f.get("tier") == "developer" for f in orca_schema["fields"]))


class DryingGcodeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bam-dry-test-")

    def tearDown(self):
        self._tmp.cleanup()

    def test_ams_gcode_3mf_structure_safety_and_md5(self):
        out = os.path.join(self._tmp.name, "ams_dry.gcode.3mf")
        pkg = drying_gcode.build_drying_3mf(
            out, mode="ams_gcode", printer_model="P1S", temp_c=55, duration_h=8, start=True, ams_id=0, max_temp_c=65,
        )
        self.assertEqual(pkg["printer_model_id"], "C12")
        self.assertEqual(pkg["temp_c"], 55)
        self.assertEqual(pkg["duration_h"], 8)
        with zipfile.ZipFile(out) as zf:
            gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8")
            md5_file = zf.read("Metadata/plate_1.gcode.md5").decode("utf-8").strip()
            sinfo = zf.read("Metadata/slice_info.config").decode("utf-8")
        self.assertEqual(md5_file, hashlib.md5(gcode.encode("utf-8")).hexdigest())
        self.assertIn("M1002 dry_ams S55 T8", gcode)
        self.assertIn('key="printer_model_id" value="C12"', sinfo)
        # Safety: zero extrusion, zero nozzle heat in EXECUTABLE_BLOCK
        exec_block = gcode.split("; EXECUTABLE_BLOCK_START", 1)[1]
        self.assertNotIn("G1 E", exec_block)
        self.assertNotIn("M109", exec_block)

    def test_bed_dry_3mf_chunked_progress_and_clamping(self):
        out = os.path.join(self._tmp.name, "bed_dry.gcode.3mf")
        pkg = drying_gcode.build_drying_3mf(
            out, mode="bed_dry", printer_model="X1C", temp_c=130, duration_h=2, fan_pct=40,
        )
        self.assertEqual(pkg["printer_model_id"], "BL-P001")
        self.assertEqual(pkg["temp_c"], 90)  # clamped to safe bed drying cap
        self.assertEqual(pkg["duration_h"], 2)
        with zipfile.ZipFile(out) as zf:
            gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8")
        exec_block = gcode.split("; EXECUTABLE_BLOCK_START", 1)[1]
        self.assertIn("M104 S0", exec_block)
        self.assertIn("M190 S90", exec_block)
        self.assertIn("G4 S300", exec_block)
        self.assertIn("M73 P50 R60", exec_block)
        self.assertIn("M140 S0", exec_block)
        self.assertNotIn("G1 E", exec_block)

        # Multi-nozzle H2D must emit dual-nozzle metadata and 350x320 bed geometry dynamically
        out_h2d = os.path.join(self._tmp.name, "bed_dry_h2d.gcode.3mf")
        pkg_h2d = drying_gcode.build_drying_3mf(out_h2d, mode="bed_dry", printer_model="H2D", temp_c=65, duration_h=4)
        self.assertEqual(pkg_h2d["printer_model_id"], "O1D")
        with zipfile.ZipFile(out_h2d) as zf:
            si_h2d = zf.read("Metadata/slice_info.config").decode("utf-8")
            pj_h2d = json.loads(zf.read("Metadata/plate_1.json").decode("utf-8"))
        self.assertIn('key="nozzle_diameters" value="0.4,0.4"', si_h2d)
        self.assertIn('key="extruder_type" value="0 0"', si_h2d)
        self.assertEqual(pj_h2d["bbox_all"], [174.0, 159.0, 176.0, 161.0])

    def test_cloud_printer_ams_dry_and_bed_dry_fallback(self):
        sent = []

        class _StubHttp:
            def request_json(self, method, url, body=None, timeout=10.0):
                sent.append((method, url, body))
                return 200, {"ok": True, "dry_run": bool((body or {}).get("dry_run"))}

        cfg_path = os.path.join(self._tmp.name, "printers.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "printers": [
                    {"id": "p1s-cloud", "name": "My P1S", "model": "P1S", "bsgui_url": "http://127.0.0.1:8011"},
                    {"id": "a1m-cloud", "name": "My A1m", "model": "A1_MINI", "bsgui_url": "http://127.0.0.1:8011"},
                ]
            }, fh)

        mgr = printers.PrinterManager(config_path=cfg_path, http_client=_StubHttp())
        mgr.get_status = lambda pr, include_plug=False: {
            "connected": True, "busy": False, "drying": False, "state": "IDLE",
            "ams_units": [{"id": 0, "ams_type_name": "ams_2_pro", "max_dry_temp_c": 65, "can_dry": True}],
        }

        p1s = mgr.get("p1s-cloud")
        # Cloud P1S fails closed on remote AMS drying (P1S firmware ignores M1002 dry_ams)
        with self.assertRaises(printers.AdapterError):
            mgr.ams_dry(p1s, 0, start=True, temp_c=55, duration_h=4, dry_run=True)

        # Enclosed heatbed drying works cleanly over Cloud/bsgui via synthetic .gcode.3mf
        bres = mgr.bed_dry(p1s, start=True, temp_c=55, duration_h=6, dry_run=True)
        self.assertTrue(bres["ok"])
        self.assertEqual(bres["method"], "bed_dry")
        self.assertTrue(os.path.isfile(bres["gcode_file"]))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][2]["cmd"], "print")
        self.assertFalse(sent[0][2]["args"]["bed_leveling"])

        # Open-frame A1 mini must reject enclosed heatbed drying
        a1m = mgr.get("a1m-cloud")
        with self.assertRaises(ValueError):
            mgr.bed_dry(a1m, start=True, temp_c=55, duration_h=4, dry_run=True)


if __name__ == "__main__":
    unittest.main()
