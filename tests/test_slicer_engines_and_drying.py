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
        self._orig_roots = os.environ.get("BAMBUILD_ALLOWED_SLICER_ROOTS")
        os.environ["BAMBUILD_SLICERS_FILE"] = os.path.join(self._tmp.name, "slicers.json")
        os.environ["BAMBUILD_DISABLE_APP_AUTODISCOVERY"] = "1"
        os.environ["BAMBUILD_ALLOWED_SLICER_ROOTS"] = self._tmp.name

    def tearDown(self):
        if self._orig_reg is None:
            os.environ.pop("BAMBUILD_SLICERS_FILE", None)
        else:
            os.environ["BAMBUILD_SLICERS_FILE"] = self._orig_reg
        if self._orig_autodisc is None:
            os.environ.pop("BAMBUILD_DISABLE_APP_AUTODISCOVERY", None)
        else:
            os.environ["BAMBUILD_DISABLE_APP_AUTODISCOVERY"] = self._orig_autodisc
        if self._orig_roots is None:
            os.environ.pop("BAMBUILD_ALLOWED_SLICER_ROOTS", None)
        else:
            os.environ["BAMBUILD_ALLOWED_SLICER_ROOTS"] = self._orig_roots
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
        self.assertEqual(added["binary"], os.path.realpath(bin_p))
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

        # Non-.app shell binaries, sensitive files, invalid bundle_id, non-executable, and plist traversal fail closed
        for bad_spec in (
            {"id": "evil-sh", "name": "EvilSh", "binary": "/bin/sh"},
            {"id": "evil-sh-app", "name": "EvilShApp", "app_path": "/bin/sh"},
            {"id": "evil-passwd", "name": "EvilPasswd", "binary": "/etc/passwd"},
            {"id": "evil-bid", "name": "EvilBid", "app_path": app, "bundle_id": "-globalDomain"},
            {"id": "evil-bid-space", "name": "EvilBidSp", "app_path": app, "bundle_id": "com.evil bad"},
        ):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad_spec!r}"):
                slicer_engines.upsert_slicer_engine(bad_spec)

        # Traversal CFBundleExecutable inside a .app bundle must be rejected
        trav_app = os.path.join(self._tmp.name, "TravSlicer.app")
        os.makedirs(os.path.join(trav_app, "Contents", "MacOS"), exist_ok=True)
        with open(os.path.join(trav_app, "Contents", "Info.plist"), "wb") as fh:
            plistlib.dump({
                "CFBundleName": "TravSlicer",
                "CFBundleExecutable": "../../../../bin/sh",
                "CFBundleIdentifier": "com.test.trav",
            }, fh)
        with self.assertRaises(ValueError):
            slicer_engines.upsert_slicer_engine({"id": "trav-slicer", "name": "Trav", "app_path": trav_app})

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

    def test_bed_dry_3mf_chunked_progress_and_fail_closed_validation(self):
        import xml.etree.ElementTree as ET
        from unittest import mock

        out = os.path.join(self._tmp.name, "bed_dry.gcode.3mf")
        # Over-max, zero, negative, bool, NaN, inf must fail closed (never silently clamp!)
        for bad_temp in (130, 91, 39, 0, -10, True, False, float("nan"), float("inf"), "hot"):
            with self.assertRaises(ValueError, msg=f"bed_dry must reject temp_c={bad_temp!r}"):
                drying_gcode.build_drying_3mf(
                    out, mode="bed_dry", printer_model="X1C", temp_c=bad_temp, duration_h=2, fan_pct=40,
                )
        for bad_dur in (0, -1, 25, True, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"bed_dry must reject duration_h={bad_dur!r}"):
                drying_gcode.build_drying_3mf(
                    out, mode="bed_dry", printer_model="X1C", temp_c=65, duration_h=bad_dur, fan_pct=40,
                )
        for bad_temp in (86, 39, 0, -10, True, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"ams_gcode must reject temp_c={bad_temp!r}"):
                drying_gcode.build_ams_drying_gcode(temp_c=bad_temp, duration_h=4, start=True)

        pkg = drying_gcode.build_drying_3mf(
            out, mode="bed_dry", printer_model="X1C", temp_c=90, duration_h=2, fan_pct=40,
        )
        self.assertEqual(pkg["printer_model_id"], "BL-P001")
        self.assertEqual(pkg["temp_c"], 90)
        self.assertEqual(pkg["duration_h"], 2)
        with zipfile.ZipFile(out) as zf:
            gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8")
        exec_block = gcode.split("; EXECUTABLE_BLOCK_START", 1)[1]
        self.assertIn("M104 S0", exec_block)
        self.assertIn("M141 S0", exec_block)
        self.assertIn("M190 S90", exec_block)
        self.assertIn("G4 S300", exec_block)
        self.assertIn("M73 P50 R60", exec_block)
        self.assertIn("M140 S0", exec_block)
        self.assertNotIn("G1 E", exec_block)

        # Multi-nozzle H2D must emit dual-nozzle off commands, chamber off, and 350x320 bed geometry dynamically
        out_h2d = os.path.join(self._tmp.name, "bed_dry_h2d.gcode.3mf")
        pkg_h2d = drying_gcode.build_drying_3mf(out_h2d, mode="bed_dry", printer_model="H2D", temp_c=65, duration_h=4)
        self.assertEqual(pkg_h2d["printer_model_id"], "O1D")
        with zipfile.ZipFile(out_h2d) as zf:
            si_h2d = zf.read("Metadata/slice_info.config").decode("utf-8")
            pj_h2d = json.loads(zf.read("Metadata/plate_1.json").decode("utf-8"))
            gc_h2d = zf.read("Metadata/plate_1.gcode").decode("utf-8")
        exec_h2d = gc_h2d.split("; EXECUTABLE_BLOCK_START", 1)[1]
        self.assertIn("M141 S0", exec_h2d)
        self.assertIn("M104 T0 S0", exec_h2d)
        self.assertIn("M104 T1 S0", exec_h2d)
        self.assertIn('key="nozzle_diameters" value="0.4,0.4"', si_h2d)
        self.assertIn('key="extruder_type" value="0 0"', si_h2d)
        self.assertEqual(pj_h2d["bbox_all"], [174.0, 159.0, 176.0, 161.0])

        # XML-escaping: special characters in studio_ver produce well-formed XML
        out_xml = os.path.join(self._tmp.name, "bed_dry_xml.gcode.3mf")
        with mock.patch.object(drying_gcode, "_installed_studio_version", return_value='02.09" <evil>&1'):
            drying_gcode.build_drying_3mf(out_xml, mode="bed_dry", printer_model="P1S", temp_c=55, duration_h=2)
        with zipfile.ZipFile(out_xml) as zf:
            ET.fromstring(zf.read("3D/3dmodel.model"))
            ET.fromstring(zf.read("Metadata/slice_info.config"))
            ET.fromstring(zf.read("Metadata/model_settings.config"))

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

        # bed_dry(start=False) refuses to stop a real running print
        mgr.get_status = lambda pr, include_plug=False: {
            "connected": True, "busy": True, "drying": False, "state": "RUNNING",
            "subtask_name": "3DBenchy_PLA",
        }
        with self.assertRaises(printers.PrinterBusyError):
            mgr.bed_dry(p1s, start=False)

        # bed_dry(start=False) allows stopping an active bed drying job on a bsgui_url-only printer without KeyError
        sent.clear()
        p1s_bsgui_only = {"id": "p1s-bsgui", "name": "BSGUI P1S", "model": "P1S", "bsgui_url": "http://127.0.0.1:8011"}
        mgr.get_status = lambda pr, include_plug=False: {
            "connected": True, "busy": True, "drying": False, "state": "RUNNING",
            "subtask_name": "dry_bed_p1s-bsgui_a1b2c3d4",
        }
        stop_res = mgr.bed_dry(p1s_bsgui_only, start=False)
        self.assertTrue(stop_res["ok"])
        self.assertFalse(stop_res["drying"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1], "http://127.0.0.1:8011/action")
        self.assertEqual(sent[0][2]["cmd"], "stop")

    def test_gateway_ams_enrichment_from_real_cloud_status_matches_device_id(self):
        """Unmocked PrinterManager.get_status enriches AMS 2 Pro info ONLY when cloud-status.json device_id matches."""
        import time
        from unittest import mock
        from cloud import bambu_cloud

        cloud_path = os.path.join(self._tmp.name, "cloud-status.json")
        cfg_path = os.path.join(self._tmp.name, "printers-multi.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "printers": [
                    {
                        "id": "p1s-match", "name": "P1S Match", "model": "P1S",
                        "serial": "01P00A111111111", "printer_num": 1,
                        "gateway_url": "http://127.0.0.1:8010",
                    },
                    {
                        "id": "p1s-other", "name": "P1S Other", "model": "P1S",
                        "serial": "01P00A999999999", "printer_num": 2,
                        "gateway_url": "http://127.0.0.1:8010",
                    },
                    {
                        "id": "p1s-noserial", "name": "P1S NoSerial", "model": "P1S",
                        "printer_num": 1,
                        "gateway_url": "http://127.0.0.1:8010",
                    },
                ]
            }, fh)

        class _GatewayStubHttp:
            def request_json(self, method, url, body=None, timeout=10.0):
                # Real printer_gateway omits unit["info"] on AMS payloads
                return 200, {
                    "connected": True,
                    "state": "IDLE",
                    "temperatures": {"bed": 25.0, "nozzle": 28.0},
                    "ams": [
                        {
                            "id": 0,
                            "humidity_pct": 18,
                            "temp": 26.0,
                            "dry_time": 0,
                            "tray": [{"id": 0, "exists": True, "tray_type": "PLA", "tray_color": "FFFFFFFF"}],
                        }
                    ],
                }

        with mock.patch.dict(os.environ, {"BAMBU_CLOUD_STATUS": cloud_path}):
            bambu_cloud.write_status({
                "connected": True,
                "device_id": "01P00A111111111",
                "at": time.time(),
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {"ams": [{"id": "0", "info": "3"}]},
                },
            })
            mgr = printers.PrinterManager(
                config_path=cfg_path,
                ams_cache_path=os.path.join(self._tmp.name, "ams-cache.json"),
                http_client=_GatewayStubHttp(),
            )
            # (a) Matching serial == device_id enriches AMS 2 Pro + can_dry=True
            st_match = mgr.get_status(mgr.get("p1s-match"), include_plug=False)
            self.assertEqual(len(st_match["ams_units"]), 1)
            self.assertEqual(st_match["ams_units"][0]["ams_type_name"], "ams_2_pro")
            self.assertTrue(st_match["ams_units"][0]["can_dry"])
            self.assertEqual(st_match["ams_units"][0]["max_dry_temp_c"], 65)

            # (b) Mismatched serial != device_id does NOT enrich
            st_other = mgr.get_status(mgr.get("p1s-other"), include_plug=False)
            self.assertEqual(st_other["ams_units"][0]["ams_type_name"], "ams")
            self.assertFalse(st_other["ams_units"][0]["can_dry"])

            # (c) Omitted serial in multi-printer config does NOT cross-contaminate
            st_noser = mgr.get_status(mgr.get("p1s-noserial"), include_plug=False)
            self.assertEqual(st_noser["ams_units"][0]["ams_type_name"], "ams")
            self.assertFalse(st_noser["ams_units"][0]["can_dry"])


if __name__ == "__main__":
    unittest.main()
