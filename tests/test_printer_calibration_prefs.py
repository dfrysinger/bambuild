"""Tests for generalized SSOT per-printer calibration preferences & schema-driven UI."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from bambu_core import printer_specs
from workspace import auto_power, calibration_prefs, http_routes, printers, server


class CalibrationSchemaSsotTests(unittest.TestCase):
    def test_every_printer_model_has_valid_capability_gated_schema_and_defaults(self):
        for model, caps in printer_specs.PRINTER_MODEL_CAPABILITIES.items():
            schema = printer_specs.supported_calibration_schema(caps)
            defaults = printer_specs.default_calibration_for_capabilities(caps)
            self.assertGreaterEqual(len(schema), 1, f"{model} must support at least bed leveling")
            keys = [item["key"] for item in schema]
            self.assertEqual(len(keys), len(set(keys)), f"duplicate schema keys for {model}: {keys}")

            allowed_keys = set()
            for item in schema:
                allowed_keys.add(item["key"])
                allowed_keys.add(item["bool_key"])
                self.assertIn(item["kind"], ("bool", "tri_mode"))
                if item["kind"] == "tri_mode":
                    self.assertIn(defaults[item["key"]], printer_specs.CALIBRATION_TRI_MODES)
                    self.assertEqual(defaults[item["bool_key"]], defaults[item["key"]] != "off")
                else:
                    self.assertIsInstance(defaults[item["key"]], bool)

            # No unsupported keys leak into defaults
            self.assertEqual(set(defaults.keys()), allowed_keys, f"unexpected keys in defaults for {model}")

            # Verify capability gating explicitly for key models
            if not caps.get("flow_calibration"):
                self.assertNotIn("flow_calibration", defaults, model)
                self.assertNotIn("flow_calibration_mode", defaults, model)
            if not caps.get("nozzle_offset_calibration"):
                self.assertNotIn("nozzle_offset_calibration", defaults, model)
            if not caps.get("first_layer_inspect"):
                self.assertNotIn("first_layer_inspect", defaults, model)
            if not caps.get("motor_noise_cali"):
                self.assertNotIn("motor_noise_cali", defaults, model)

    def test_p3c_and_p1s_defaults_and_non_destructive_normalization(self):
        p1s_caps = printer_specs.printer_capabilities_for_model("P1S")
        p3c_caps = printer_specs.printer_capabilities_for_model("P3C")

        p1s_def = printer_specs.default_calibration_for_capabilities(p1s_caps)
        self.assertEqual(p1s_def, {"bed_leveling": True})

        p3c_def = printer_specs.default_calibration_for_capabilities(p3c_caps)
        self.assertEqual(p3c_def["bed_leveling_mode"], "auto")
        self.assertTrue(p3c_def["bed_leveling"])
        self.assertEqual(p3c_def["flow_calibration_mode"], "auto")
        self.assertTrue(p3c_def["flow_calibration"])
        self.assertTrue(p3c_def["nozzle_offset_calibration"])
        self.assertFalse(p3c_def["multi_diameter_calibration"])
        self.assertTrue(p3c_def["build_plate_marker_detect"])
        self.assertNotIn("first_layer_inspect", p3c_def)
        self.assertNotIn("motor_noise_cali", p3c_def)

        # Legacy bool toggle on tri_mode printer stays synced
        off_p3c = printer_specs.normalize_calibration_for_capabilities({"bed_leveling": False}, p3c_caps)
        self.assertFalse(off_p3c["bed_leveling"])
        self.assertEqual(off_p3c["bed_leveling_mode"], "off")
        on_again = printer_specs.normalize_calibration_for_capabilities(
            {"bed_leveling": True}, p3c_caps, base=off_p3c,
        )
        self.assertTrue(on_again["bed_leveling"])
        self.assertEqual(on_again["bed_leveling_mode"], "auto")

    def test_strict_validation_rejects_bad_values_and_unsupported_flow_on_print(self):
        p1s_caps = printer_specs.printer_capabilities_for_model("P1S")
        p3c_caps = printer_specs.printer_capabilities_for_model("P3C")

        with self.assertRaises(ValueError):
            printer_specs.extract_calibration_patch({"bed_leveling_mode": "turbo"}, p3c_caps, strict=True)

        # calib_to_lan_payload & calib_to_studio_targets preserve all options including tri-mode 'auto'
        lan_p = printer_specs.calib_to_lan_payload(
            {"bed_leveling_mode": "auto", "flow_calibration_mode": "on", "motor_noise_cali": True, "first_layer_inspect": True},
        )
        self.assertEqual(lan_p["bed_leveling"], True)
        self.assertEqual(lan_p["flow_cali"], True)
        self.assertEqual(lan_p["vibration_cali"], True)
        self.assertEqual(lan_p["layer_inspect"], True)
        st_t = printer_specs.calib_to_studio_targets(
            {"bed_leveling_mode": "auto", "flow_calibration_mode": "off", "nozzle_offset_calibration_mode": "auto"},
        )
        self.assertEqual(st_t["bed_leveling"], "auto")
        self.assertEqual(st_t["flow_calibration"], "off")
        self.assertEqual(st_t["nozzle_offset_calibration"], "auto")
        with self.assertRaises(ValueError):
            printer_specs.extract_calibration_patch({"nozzle_offset_calibration": "maybe"}, p3c_caps, strict=True)
        with self.assertRaises(ValueError):
            printer_specs.extract_calibration_patch("not-a-dict", p3c_caps, strict=True)

        # Unsupported keys in a patch are ignored (never polluting or crashing)
        self.assertEqual(
            printer_specs.extract_calibration_patch({"nozzle_offset_calibration": False, "bed_leveling": False}, p1s_caps, strict=True),
            {"bed_leveling": False},
        )

        # Print-time validation rejects explicitly enabled or malformed flow_calibration on non-flow printer
        # and rejects invalid supported values strictly
        with self.assertRaises(ValueError):
            printer_specs.validate_calibration_for_print({"flow_calibration": True}, p1s_caps, printer_name="P1S")
        with self.assertRaises(ValueError):
            printer_specs.validate_calibration_for_print({"flow_calibration": "auto"}, p1s_caps, printer_name="P1S")
        with self.assertRaises(ValueError):
            printer_specs.validate_calibration_for_print({"flow_calibration_mode": "on"}, p1s_caps, printer_name="P1S")
        with self.assertRaises(ValueError):
            printer_specs.validate_calibration_for_print({"bed_leveling_mode": "warp"}, p3c_caps, printer_name="P3C")
        # Falsy flow_calibration on P1S is allowed and stripped cleanly
        norm = printer_specs.validate_calibration_for_print(
            {"bed_leveling": False, "flow_calibration": False, "nozzle_offset_calibration": True},
            p1s_caps,
            printer_name="P1S",
        )
        self.assertEqual(norm, {"bed_leveling": False})


class PrinterCalibrationStoreTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.auto_cfg = os.path.join(self.td.name, "automation.json")
        # Seed sibling automation sections to prove calibration writes preserve them
        auto_power._save_automation_store({
            "auto_power": {"p1s": {"enabled": True, "delay_min": 45}},
            "video_mode": {"p3c": "hifps"},
        }, path=self.auto_cfg)

        self.pm = printers.PrinterManager(
            printers=[
                {
                    "id": "p1s", "name": "Bambu P1S", "model": "P1S", "printer_num": 1,
                    "capabilities": printer_specs.printer_capabilities_for_model("P1S"),
                },
                {
                    "id": "p3c", "name": "P3C Mini", "model": "P3C", "printer_num": 2,
                    "capabilities": printer_specs.printer_capabilities_for_model("P3C"),
                },
                {
                    "id": "x1c", "name": "Lab X1C", "model": "X1C", "printer_num": 3,
                    "capabilities": printer_specs.printer_capabilities_for_model("X1C"),
                    "calibration": {"flow_calibration": True},
                },
            ],
            ams_cache_path=os.path.join(self.td.name, "ams_cache.json"),
        )
        self.store = calibration_prefs.PrinterCalibrationStore(self.pm, config_path=self.auto_cfg)

    def tearDown(self):
        self.td.cleanup()

    def test_switching_between_p3c_and_p1s_never_clobbers_p3c_settings(self):
        # Initial reads across printers
        p3c_before = self.store.get("p3c")
        self.assertEqual(p3c_before["flow_calibration_mode"], "auto")
        self.assertTrue(p3c_before["nozzle_offset_calibration"])

        # Switch to P1S and change P1S bed_leveling
        p1s_after = self.store.configure("p1s", {"bed_leveling": False})["calib"]
        self.assertEqual(p1s_after, {"bed_leveling": False})

        # Switch back to P3C — every single P3C calibration setting must be 100% intact
        p3c_after = self.store.get("p3c")
        self.assertEqual(p3c_after, p3c_before)
        self.assertEqual(p3c_after["flow_calibration_mode"], "auto")
        self.assertTrue(p3c_after["nozzle_offset_calibration"])
        self.assertEqual(p3c_after["bed_leveling_mode"], "auto")

    def test_persistence_round_trip_partial_merge_and_sibling_preservation(self):
        # Static printer-config override is honored before any user edit
        self.assertTrue(self.store.get("x1c")["flow_calibration"])

        # Partial updates to P3C merge cleanly without losing other fields
        self.store.configure("p3c", {"flow_calibration_mode": "on"})
        self.store.configure("p3c", {"multi_diameter_calibration": True})
        self.store.configure("p1s", {"bed_leveling": False})

        # Reload a brand-new store instance from disk
        reloaded = calibration_prefs.PrinterCalibrationStore(self.pm, config_path=self.auto_cfg)
        p3c = reloaded.get("p3c")
        self.assertEqual(p3c["flow_calibration_mode"], "on")
        self.assertTrue(p3c["flow_calibration"])
        self.assertTrue(p3c["multi_diameter_calibration"])
        self.assertTrue(p3c["nozzle_offset_calibration"])  # untouched default preserved
        self.assertEqual(p3c["bed_leveling_mode"], "auto")  # untouched default preserved
        self.assertEqual(reloaded.get("p1s"), {"bed_leveling": False})

        # Sibling sections in automation.json are completely preserved
        disk = auto_power._load_automation_store(self.auto_cfg)
        self.assertEqual(disk["auto_power"]["p1s"]["delay_min"], 45)
        self.assertEqual(disk["video_mode"]["p3c"], "hifps")
        self.assertIn("p3c", disk["calibration"])
        self.assertNotIn("first_layer_inspect", disk["calibration"]["p3c"])

    def test_unknown_printer_fails_closed(self):
        with self.assertRaises(KeyError):
            self.store.get_payload("does-not-exist", require_known=True)
        with self.assertRaises(KeyError):
            self.store.configure("does-not-exist", {"bed_leveling": False})

    def test_resolve_and_persist_for_print_merges_and_validates(self):
        # prepare_for_print validates and merges WITHOUT persisting to disk (for dry_run or rejected starts)
        prep = self.store.prepare_for_print("p3c", {"flow_calibration_mode": "off"})
        self.assertEqual(prep["flow_calibration_mode"], "off")
        self.assertEqual(self.store.get("p3c")["flow_calibration_mode"], "auto")

        # Providing partial calib to resolve_and_persist_for_print persists it for that printer
        eff = self.store.resolve_and_persist_for_print("p3c", {"flow_calibration_mode": "off"})
        self.assertEqual(eff["flow_calibration_mode"], "off")
        self.assertFalse(eff["flow_calibration"])
        # Omitting calib on a subsequent print loads persisted value
        eff2 = self.store.resolve_and_persist_for_print("p3c", None)
        self.assertEqual(eff2["flow_calibration_mode"], "off")
        # Requesting unsupported flow on P1S or invalid mode on P3C fails closed
        with self.assertRaises(ValueError):
            self.store.prepare_for_print("p1s", {"flow_calibration": True})
        with self.assertRaises(ValueError):
            self.store.prepare_for_print("p3c", {"bed_leveling_mode": "warp"})

    def test_failed_disk_write_does_not_mutate_in_memory_overrides(self):
        before = self.store.get("p1s")
        self.assertTrue(before["bed_leveling"])
        orig_update = calibration_prefs.update_automation_store

        def _boom(*args, **kwargs):
            raise OSError("disk full")

        calibration_prefs.update_automation_store = _boom
        try:
            with self.assertRaises(OSError):
                self.store.configure("p1s", {"bed_leveling": False})
        finally:
            calibration_prefs.update_automation_store = orig_update
        self.assertTrue(self.store.get("p1s")["bed_leveling"])


class CalibrationHttpAndUiContractTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.auto_cfg = os.path.join(self.td.name, "automation.json")
        self._old_auto_env = os.environ.get("BAM_AUTOMATION_CONFIG")
        os.environ["BAM_AUTOMATION_CONFIG"] = self.auto_cfg

        self.pm = printers.PrinterManager(
            printers=[
                {
                    "id": "p1s", "name": "Bambu P1S", "model": "P1S", "printer_num": 1,
                    "capabilities": printer_specs.printer_capabilities_for_model("P1S"),
                },
                {
                    "id": "p3c", "name": "P3C Mini", "model": "P3C", "printer_num": 2,
                    "capabilities": printer_specs.printer_capabilities_for_model("P3C"),
                },
            ],
            ams_cache_path=os.path.join(self.td.name, "ams_cache.json"),
        )
        self.calib_store = calibration_prefs.PrinterCalibrationStore(self.pm, config_path=self.auto_cfg)

        class _MiniHub:
            def __init__(self, pm, cs):
                self.printer_mgr = pm
                self.calib_store = cs
                self.auto_power = auto_power.AutoPowerManager(pm, config_path=cs.config_path)
                from workspace import video_recorder
                self.video_mgr = video_recorder.VideoRecorderManager(
                    pm, videos_dir=os.path.join(os.path.dirname(cs.config_path), "vids"),
                    config_path=cs.config_path,
                )

        self.hub = _MiniHub(self.pm, self.calib_store)
        self.old_hub = server.HUB
        server.HUB = self.hub
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server.HUB = self.old_hub
        if self._old_auto_env is None:
            os.environ.pop("BAM_AUTOMATION_CONFIG", None)
        else:
            os.environ["BAM_AUTOMATION_CONFIG"] = self._old_auto_env
        self.td.cleanup()

    def _req(self, method, path, body=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Origin": f"http://127.0.0.1:{self.port}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read().decode("utf-8"))

    def test_http_get_and_post_calibration_endpoints(self):
        st, body = self._req("GET", "/api/printers/p3c/calibration")
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["calib"]["flow_calibration_mode"], "auto")
        self.assertTrue(
            any(x["key"] == "nozzle_offset_calibration_mode" and x["kind"] == "tri_mode" for x in body["calib_schema"])
        )

        # Unknown printer -> 404
        st404, _ = self._req("GET", "/api/printers/ghost/calibration")
        self.assertEqual(st404, 404)
        st404p, _ = self._req("POST", "/api/printers/ghost/calibration", {"bed_leveling": False})
        self.assertEqual(st404p, 404)

        # Invalid value -> 400
        st400, _ = self._req("POST", "/api/printers/p3c/calibration", {"flow_calibration_mode": "warp"})
        self.assertEqual(st400, 400)

        # Valid update persists for P3C without affecting P1S
        st_ok, updated = self._req("POST", "/api/printers/p3c/calibration", {
            "flow_calibration_mode": "on",
            "nozzle_offset_calibration": False,
        })
        self.assertEqual(st_ok, 200)
        self.assertEqual(updated["calib"]["flow_calibration_mode"], "on")
        self.assertTrue(updated["calib"]["flow_calibration"])
        self.assertFalse(updated["calib"]["nozzle_offset_calibration"])

        # Update P1S independently
        st_p1s, p1s_res = self._req("POST", "/api/printers/p1s/calibration", {"bed_leveling": False})
        self.assertEqual(st_p1s, 200)
        self.assertEqual(p1s_res["calib"], {"bed_leveling": False})

        # Re-read P3C: completely untouched by P1S update
        st_re, re_p3c = self._req("GET", "/api/printers/p3c/calibration")
        self.assertEqual(st_re, 200)
        self.assertEqual(re_p3c["calib"]["flow_calibration_mode"], "on")
        self.assertFalse(re_p3c["calib"]["nozzle_offset_calibration"])

        # Unknown printer -> 404 on /auto-power (GET & POST) and /video/config (POST)
        st_ap_get, _ = self._req("GET", "/api/printers/ghost/auto-power")
        self.assertEqual(st_ap_get, 404)
        st_ap_post, _ = self._req("POST", "/api/printers/ghost/auto-power", {"enabled": True})
        self.assertEqual(st_ap_post, 404)
        st_vc_post, _ = self._req("POST", "/api/printers/ghost/video/config", {"mode": "hifps"})
        self.assertEqual(st_vc_post, 404)

    def test_start_print_job_dry_run_does_not_persist_and_real_run_persists_M1_killer(self):
        """Kill Mutation M1: WorkspaceHub.start_print_job with dry_run=True MUST leave automation.json
        (calibration AND video_mode) untouched; dry_run=False persists both under resolved pr['id'] (never 'None')."""
        from unittest import mock
        import zipfile
        from workspace import video_recorder

        # Create a minimal valid 3MF cube file
        m3mf = os.path.join(self.td.name, "m1_plate.3mf")
        model_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            '<resources><object id="1" type="model"><mesh>'
            '<vertices><vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/>'
            '<vertex x="0" y="10" z="0"/><vertex x="0" y="0" z="10"/></vertices>'
            '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/>'
            '<triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/></triangles>'
            '</mesh></object></resources>'
            '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build>'
            '</model>'
        )
        with zipfile.ZipFile(m3mf, "w") as zf:
            zf.writestr("3D/3dmodel.model", model_xml)

        auto_cfg = os.path.join(self.td.name, "hub_automation.json")
        printers_cfg = os.path.join(self.td.name, "hub_printers.json")
        with open(printers_cfg, "w", encoding="utf-8") as fh:
            json.dump({
                "printers": [
                    {"id": "p3c-m1", "name": "P3C M1", "model": "P3C", "serial": "SER_M1_P3C"},
                    {"id": "p1s-m1", "name": "P1S M1", "model": "P1S", "serial": "SER_M1_P1S"},
                ]
            }, fh)

        with mock.patch.dict(os.environ, {
            "BAM_PRINTERS_CONFIG": printers_cfg,
            "BAM_AUTOMATION_CONFIG": auto_cfg,
            "BAM_AMS_CACHE": os.path.join(self.td.name, "hub_ams_cache.json"),
        }):
            hub = server.WorkspaceHub()
            hub.video_mgr = video_recorder.VideoRecorderManager(
                hub.printer_mgr,
                videos_dir=os.path.join(self.td.name, "hub_vids"),
                config_path=auto_cfg,
            )
            hub.video_mgr.ffmpeg = "/usr/bin/ffmpeg"
            hub.calib_store = calibration_prefs.PrinterCalibrationStore(
                lambda: hub.printer_mgr, config_path=auto_cfg,
            )
            hub.open_file(m3mf, world="print")
            plate_id = hub.state["active_plate_id"]
            # Clear selected_printer_id to also verify printer_id=None resolves via pr["id"] (never "None")
            hub.orchestrator.selected_printer_id = None

            started_reqs = []

            def _fake_start_print(req, can_record_video=None):
                started_reqs.append(dict(req))
                return {"ok": True, "job_id": "job_test", "state": "booting", "job": {"printer_id": req["printer_id"]}}

            with mock.patch.object(hub.orchestrator, "start_print", side_effect=_fake_start_print):
                # 1. dry_run=True MUST NOT persist calibration OR video_mode to automation.json
                res_dry = hub.start_print_job({
                    "plate_id": plate_id,
                    "dry_run": True,
                    "mapping": [{"slot": "A1", "expected_material": "PLA"}],
                    "options": {
                        "calib": {"flow_calibration_mode": "off"},
                        "video": {"mode": "hifps_fail"},
                    },
                })
                self.assertTrue(res_dry["ok"])
                self.assertEqual(started_reqs[-1]["printer_id"], "p3c-m1")
                disk_after_dry = auto_power._load_automation_store(auto_cfg)
                self.assertEqual(disk_after_dry, {}, f"dry_run=True must not mutate automation.json, got: {disk_after_dry}")
                self.assertEqual(hub.calib_store.get("p3c-m1")["flow_calibration_mode"], "auto")

                # 2. dry_run=False persists BOTH calibration AND video_mode under resolved pr['id'] (never 'None')
                res_real = hub.start_print_job({
                    "plate_id": plate_id,
                    "dry_run": False,
                    "mapping": [{"slot": "A1", "expected_material": "PLA"}],
                    "options": {
                        "calib": {"flow_calibration_mode": "off"},
                        "video": {"mode": "hifps_fail"},
                    },
                })
                self.assertTrue(res_real["ok"])
                disk_after_real = auto_power._load_automation_store(auto_cfg)
                self.assertNotIn("None", disk_after_real.get("calibration") or {})
                self.assertNotIn("None", disk_after_real.get("video_mode") or {})
                self.assertEqual(disk_after_real["calibration"]["p3c-m1"]["flow_calibration_mode"], "off")
                self.assertEqual(disk_after_real["video_mode"]["p3c-m1"], "hifps_fail")

    def test_frontend_schema_driven_summary_and_panel_contract(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        p1s_schema = printer_specs.supported_calibration_schema(printer_specs.printer_capabilities_for_model("P1S"))
        p1s_def = printer_specs.default_calibration_for_capabilities(printer_specs.printer_capabilities_for_model("P1S"))
        p2s_schema = printer_specs.supported_calibration_schema(printer_specs.printer_capabilities_for_model("P2S"))
        p2s_def = printer_specs.default_calibration_for_capabilities(printer_specs.printer_capabilities_for_model("P2S"))
        p3c_schema = printer_specs.supported_calibration_schema(printer_specs.printer_capabilities_for_model("P3C"))
        p3c_def = printer_specs.default_calibration_for_capabilities(printer_specs.printer_capabilities_for_model("P3C"))

        js_script = f"""
import assert from 'node:assert/strict';
import {{ calibrationSummaryLabel, renderCalibrationOptionPanel }} from {json.dumps(os.path.join(REPO_ROOT, 'workspace/web/options_grid.js'))};

const p1sSchema = {json.dumps(p1s_schema)};
const p1sDef = {json.dumps(p1s_def)};
const p2sSchema = {json.dumps(p2s_schema)};
const p2sDef = {json.dumps(p2s_def)};
const p3cSchema = {json.dumps(p3c_schema)};
const p3cDef = {json.dumps(p3c_def)};

assert.equal(calibrationSummaryLabel(p1sDef, p1sSchema), 'Bed Level');
assert.equal(calibrationSummaryLabel({{ bed_leveling: false }}, p1sSchema), 'Off');
assert.equal(calibrationSummaryLabel(p2sDef, p2sSchema), 'Bed + Flow');
assert.equal(calibrationSummaryLabel({{ ...p2sDef, flow_calibration_mode: 'off' }}, p2sSchema), 'Bed Auto');
assert.equal(calibrationSummaryLabel({{ ...p2sDef, bed_leveling_mode: 'on', flow_calibration_mode: 'off' }}, p2sSchema), 'Bed Level');
assert.equal(calibrationSummaryLabel(p3cDef, p3cSchema), 'Bed +2');
assert.equal(calibrationSummaryLabel({{}}, null), '—');
assert.equal(calibrationSummaryLabel({{}}, []), 'Off');
assert.ok(renderCalibrationOptionPanel({{ calib: {{}}, schema: null }}).includes('Loading calibration'));
assert.ok(!renderCalibrationOptionPanel({{ calib: {{}}, schema: [] }}).includes('data-copt="bed_leveling"'));

// Custom future capability renders & summarizes with zero frontend code changes
const customSchema = [
  ...p1sSchema,
  {{ key: 'laser_align', bool_key: 'laser_align', kind: 'bool', default: true, title: 'Laser Align', subtitle: 'Future sensor', short_label: 'Laser', in_summary: true }},
];
assert.equal(calibrationSummaryLabel({{ bed_leveling: true, laser_align: true }}, customSchema), 'Bed + Laser');
const html = renderCalibrationOptionPanel({{ calib: {{ bed_leveling: true, laser_align: true }}, schema: customSchema }});
assert.ok(html.includes('data-copt="laser_align"'));
assert.ok(html.includes('Laser Align'));
console.log('OK');
"""
        proc = subprocess.run([node, "--input-type=module", "-e", js_script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
