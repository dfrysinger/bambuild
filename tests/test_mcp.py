"""Unit and real end-to-end contract tests for bambuild-mcp (BamBuild MCP stdio server)."""
import base64
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

MCP_PATH = os.path.join(REPO_ROOT, "bambuild-mcp")
AGENTCTL_PATH = os.path.join(REPO_ROOT, "agentctl")

_loader = importlib.machinery.SourceFileLoader("bambuild_mcp", MCP_PATH)
_spec = importlib.util.spec_from_loader("bambuild_mcp", _loader)
mcp = importlib.util.module_from_spec(_spec)
_loader.exec_module(mcp)

REMOVED_LEGACY_TOOLS = frozenset({
    "printer_status", "printer_job", "printer_camera", "printer_light",
    "printer_temp", "printer_speed", "printer_pause", "printer_resume",
    "printer_stop", "printer_ams_get", "printer_ams_set", "printer_print",
})


def _box_mesh(x0, y0, z0, x1, y1, z1):
    verts = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
    ]
    return verts, tris


class McpServerTest(unittest.TestCase):
    def test_initialize_ping_tools_list_and_removed_legacy_tools(self):
        r = mcp.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        })
        self.assertEqual(r["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(r["result"]["serverInfo"]["name"], "BamBuild")
        self.assertEqual(r["result"]["serverInfo"]["title"], "BamBuild")

        # Notification produces no response
        self.assertIsNone(mcp.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        # Ping
        self.assertEqual(mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"], {})

        # Tools list: slimmed fleet-first toolset, zero legacy duplicates, <= 24,000 bytes
        tools = mcp.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(len(tools), 25)
        self.assertEqual(names & REMOVED_LEGACY_TOOLS, set())
        self.assertLessEqual(len(json.dumps(tools, separators=(",", ":"))), 24_000)

        expected = {
            "printer_hms", "printer_dry_status", "printer_load", "printer_unload",
            "printer_file_info", "printer_slice", "printer_lint", "printer_slice_diff", "printer_layer_view",
            "workspace_open", "workspace_see", "workspace_render", "workspace_point", "workspace_palette",
            "workspace_project", "workspace_assembly", "workspace_plate", "workspace_pins",
            "fleet_printer", "fleet_filaments", "fleet_print",
            "makerworld_info", "makerworld_download", "makerworld_parts", "makerworld_remix",
        }
        self.assertEqual(names, expected)
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertIn("annotations", t)
            for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                self.assertIn(key, t["annotations"], f"{t['name']} missing annotation {key}")
        tools_by_name = {t["name"]: t for t in tools}
        self.assertTrue(tools_by_name["makerworld_info"]["annotations"]["openWorldHint"])
        self.assertTrue(tools_by_name["makerworld_download"]["annotations"]["openWorldHint"])
        self.assertIn("part_id", tools_by_name["workspace_palette"]["inputSchema"]["properties"]["apply"].get("description", ""))
        self.assertIn("ams_slot", tools_by_name["workspace_palette"]["inputSchema"]["properties"]["apply"].get("description", ""))

        # Calling any removed legacy tool fails cleanly
        for old_tool in ("printer_status", "printer_print", "printer_ams_get", "printer_camera"):
            res = mcp.call_tool(old_tool, {})
            self.assertTrue(res["isError"])

        # Unknown method -> -32601
        err = mcp.handle_message({"jsonrpc": "2.0", "id": 4, "method": "nope/method"})
        self.assertEqual(err["error"]["code"], -32601)

    def test_build_argv_validation_slots_and_dry_run_contracts(self):
        self.assertEqual(mcp.build_argv("printer_hms", {}), (["hms"], None))
        self.assertEqual(mcp.build_argv("printer_hms", {"printer_id": "P3C Lab"}), (["hms", "--printer", "P3C Lab"], None))
        self.assertEqual(mcp.build_argv("printer_dry_status", {}), (["dry-status"], None))
        self.assertEqual(mcp.build_argv("printer_dry_status", {"printer_id": "h2d-main"}), (["dry-status", "--printer", "h2d-main"], None))
        self.assertEqual(mcp.build_argv("printer_load", {"slot": "A2", "dry_run": True}), (["--dry-run", "load", "A2"], None))
        self.assertEqual(mcp.build_argv("printer_load", {"slot": "B1", "printer_id": "h2d-main"}), (["load", "B1", "--printer", "h2d-main"], None))
        self.assertEqual(mcp.build_argv("printer_load", {"slot": "r7"}), (["load", "R7"], None))
        self.assertEqual(mcp.build_argv("printer_load", {"slot": "ht3"}), (["load", "HT3"], None))
        self.assertEqual(mcp.build_argv("printer_load", {"slot": "ext"}), (["load", "Ext"], None))
        self.assertEqual(mcp.build_argv("printer_unload", {}), (["unload"], None))
        self.assertEqual(mcp.build_argv("printer_unload", {"slot": "A1"}), (["unload", "A1"], None))
        self.assertEqual(mcp.build_argv("printer_unload", {"slot": "R5", "printer_id": "p3c-1"}), (["unload", "R5", "--printer", "p3c-1"], None))
        self.assertEqual(mcp.build_argv("printer_file_info", {"file": "/tmp/a.3mf"}), (["info", os.path.abspath("/tmp/a.3mf")], None))
        self.assertEqual(
            mcp.build_argv("printer_slice", {"file": "/tmp/a.3mf", "plate": 2, "timelapse": True, "skip_objects": [3, 5]}),
            (["slice", os.path.abspath("/tmp/a.3mf"), "--plate", "2", "--timelapse", "--skip-objects", "3,5"], None),
        )
        self.assertEqual(
            mcp.build_argv("printer_lint", {
                "file": "/tmp/a.gcode.3mf", "plate": 1, "expect_plate": "smooth",
                "keepouts": [[10, 20, 30, 40]], "baseline": "/tmp/base.json",
            }),
            (
                ["lint", os.path.abspath("/tmp/a.gcode.3mf"), "--plate", "1", "--expect-plate", "smooth",
                 "--baseline", os.path.abspath("/tmp/base.json"), "--keepout", "10,20,30,40"],
                None,
            ),
        )
        self.assertEqual(
            mcp.build_argv("printer_slice_diff", {"old_file": "/tmp/a.gcode.3mf", "new_file": "/tmp/b.gcode.3mf", "include_lint": False}),
            (["slice-diff", os.path.abspath("/tmp/a.gcode.3mf"), os.path.abspath("/tmp/b.gcode.3mf"), "--no-lint"], None),
        )
        v_argv, v_img = mcp.build_argv("printer_layer_view", {
            "file": "/tmp/a.gcode.3mf", "layer": 2, "mode": "support", "finding": "F001", "out_path": "/tmp/out.png",
        })
        self.assertEqual(v_argv, [
            "view", os.path.abspath("/tmp/a.gcode.3mf"), "--layer", "2", "--mode", "support",
            "--finding", "F001", "--out", os.path.abspath("/tmp/out.png"),
        ])
        self.assertEqual(v_img, {"path": os.path.abspath("/tmp/out.png"), "temp": False, "mime": "image/png", "key": "image"})

        self.assertEqual(
            mcp.build_argv("workspace_open", {"file": "/tmp/a.3mf", "mode": "assembly", "world": "assembly", "append_plate": True, "open_browser": False}),
            (["workspace", "open", os.path.abspath("/tmp/a.3mf"), "--mode", "assembly", "--world", "assembly", "--append", "--no-browser"], None),
        )
        ws_argv, ws_img = mcp.build_argv("workspace_see", {"out_path": "/tmp/ws.png", "timeout_s": 3})
        self.assertEqual(ws_argv, ["workspace", "see", "--timeout", "3.0", "--out", os.path.abspath("/tmp/ws.png")])
        self.assertEqual(ws_img, {"path": os.path.abspath("/tmp/ws.png"), "temp": False, "mime": "image/png", "key": "image"})
        self.assertEqual(
            mcp.build_argv("workspace_point", {"layer": 5, "plate_view": "3d_sliced", "pin": [12.5, 30.0], "note": "Look here"}),
            (["workspace", "point", "--plate-view", "3d_sliced", "--layer", "5", "--pin", "12.5,30.0", "--note", "Look here"], None),
        )
        self.assertEqual(
            mcp.build_argv("workspace_palette", {"apply": {"p1": {"hex": "#FF0000"}}}),
            (["workspace", "palette", "--apply", '{"p1": {"hex": "#FF0000"}}'], None),
        )
        self.assertEqual(
            mcp.build_argv("workspace_project", {"action": "details", "project_id": "proj_1"}),
            (["workspace", "project", "details", "--project-id", "proj_1"], None),
        )
        aux_argv, aux_meta = mcp.build_argv("workspace_project", {"action": "aux", "path": "Auxiliaries/Model Pictures/hero.jpg", "out_path": "/tmp/hero.jpg"})
        self.assertEqual(aux_argv, ["workspace", "project", "aux", "Auxiliaries/Model Pictures/hero.jpg", "--out", os.path.abspath("/tmp/hero.jpg")])
        self.assertTrue(aux_meta["only_if_image"])
        self.assertFalse(aux_meta["temp"])

        # Negative direction string (e.g. "-z") must use --direction=-z so argparse never treats -z as a flag
        self.assertEqual(
            mcp.build_argv("workspace_plate", {"action": "lay_flat", "part_id": "p1", "direction": "-z"}),
            (["workspace", "plate", "lay-flat", "--part-id", "p1", "--direction=-z"], None),
        )
        self.assertEqual(
            mcp.build_argv("workspace_assembly", {"action": "lay_flat", "part_id": "p1", "direction": "-x"}),
            (["workspace", "assembly", "lay-flat", "--part-id", "p1", "--direction=-x"], None),
        )

        # Canonical AMS slot acceptance: R1, A9, HT8, EXT
        self.assertEqual(
            mcp.build_argv("fleet_filaments", {"action": "ams_override", "printer_id": "h3c", "slot": "r1", "material": "PLA"}),
            (["fleet", "filaments", "ams-override", "h3c", "R1", "--material", "PLA"], None),
        )
        self.assertEqual(
            mcp.build_argv("fleet_filaments", {"action": "ams_override", "printer_id": "p1s", "slot": "HT8", "material": "PETG", "color_hex": "#112233", "sync_printer": True}),
            (["fleet", "filaments", "ams-override", "p1s", "HT8", "--material", "PETG", "--color-hex", "#112233", "--sync-printer"], None),
        )
        self.assertEqual(
            mcp.build_argv("fleet_print", {"action": "pick_ams", "plate_id": "pl_1", "model_idx": 0, "slot": "R1"}),
            (["fleet", "print", "pick-ams", "--slot", "R1", "--model-idx", "0", "--plate-id", "pl_1"], None),
        )
        self.assertEqual(
            mcp.build_argv("fleet_print", {"action": "pick_ams", "plate_id": "pl_1", "model_idx": 0, "slot": "Ext"}),
            (["fleet", "print", "pick-ams", "--slot", "EXT", "--model-idx", "0", "--plate-id", "pl_1"], None),
        )

        # fleet_print start with dry_run=True, calib, and R1/EXT mapping
        self.assertEqual(
            mcp.build_argv("fleet_print", {
                "action": "start", "plate_id": "pl_1", "printer_id": "h3c",
                "mapping": ["r1", "ext"], "bed_leveling": False,
                "calib": {"flow_calibration_mode": "auto"}, "timelapse": True, "dry_run": True,
            }),
            ([
                "fleet", "print", "start", "--plate-id", "pl_1", "--printer-id", "h3c",
                "--mapping", '["R1", "EXT"]', "--no-level", "--calib", '{"flow_calibration_mode": "auto"}',
                "--timelapse", "--dry-run",
            ], None),
        )
        # fleet_printer calibration get & set
        self.assertEqual(
            mcp.build_argv("fleet_printer", {"action": "calibration", "printer_id": "h2d"}),
            (["fleet", "printer", "calibration", "h2d"], None),
        )
        self.assertEqual(
            mcp.build_argv("fleet_printer", {"action": "calibration", "printer_id": "h2d", "config": {"bed_leveling_mode": "auto"}}),
            (["fleet", "printer", "calibration", "h2d", "--config", '{"bed_leveling_mode": "auto"}'], None),
        )

        # workspace_plate duplicate allows dry_run=True
        self.assertEqual(
            mcp.build_argv("workspace_plate", {"action": "duplicate", "part_ids": ["p1"], "count": 3, "dry_run": True}),
            (["workspace", "plate", "duplicate", "--part-ids", "p1", "--count", "3", "--dry-run"], None),
        )

        # Validation failures (including dry_run rejection on unsupported actions & invalid slots)
        for tool, bad in [
            ("printer_load", {"slot": "Z9"}),
            ("printer_unload", {"slot": "A0"}),
            ("fleet_print", {"action": "start", "calib": "not-an-object"}),
            ("fleet_printer", {"action": "calibration", "printer_id": "p1s", "config": [1, 2]}),
            ("printer_lint", {"file": "/tmp/a.gcode.3mf", "keepouts": [[1, 2, 3]]}),
            ("printer_layer_view", {"file": "/tmp/a.gcode.3mf", "mode": "bogus"}),
            ("printer_layer_view", {"file": "/tmp/a.gcode.3mf", "size": 50}),
            ("makerworld_info", {}),
            ("makerworld_download", {}),
            ("makerworld_parts", {}),
            ("makerworld_remix", {"file": "/tmp/a.3mf", "out_path": "/tmp/b.3mf", "picks": []}),
            ("makerworld_remix", {"file": "/tmp/a.3mf", "out_path": "/tmp/b.3mf", "picks": ["1:1"], "bed": "glass"}),
            ("workspace_project", {"action": "bogus"}),
            ("workspace_project", {"action": "aux"}),
            ("workspace_assembly", {"action": "transform", "transforms": []}),
            ("workspace_plate", {"action": "visibility", "part_ids": ["p1"], "hidden": "yes"}),
            ("workspace_plate", {"action": "layer_gcode", "layer": 0}),
            ("workspace_plate", {"action": "delete", "plate_id": "pl_1", "dry_run": True}),
            ("workspace_plate", {"action": "delete_parts", "part_ids": ["p1"], "dry_run": True}),
            ("workspace_plate", {"action": "settings_set", "settings": {"layer_height": "0.2"}, "dry_run": True}),
            ("workspace_plate", {"action": "preset", "preset_id": "0.20mm Standard @BBL X1C", "dry_run": True}),
            ("workspace_plate", {"action": "slice", "plate_id": "pl_1", "dry_run": True}),
            ("workspace_pins", {"action": "add", "x": 10}),
            ("fleet_printer", {"action": "status"}),
            ("fleet_filaments", {"action": "ams_override", "printer_id": "p1s"}),
            ("fleet_filaments", {"action": "ams_override", "printer_id": "p1s", "slot": "Z9"}),
            ("fleet_print", {"action": "pick_ams", "slot": "Z9"}),
            ("fleet_print", {"action": "start", "mapping": ["R1", "BAD"]}),
            ("fleet_print", {"action": "cancel", "dry_run": True}),
            ("fleet_print", {"action": "history_detail", "printer_id": "p1s"}),
        ]:
            with self.assertRaises(ValueError, msg="expected ValueError for %s %r" % (tool, bad)):
                mcp.build_argv(tool, bad)

    def test_agentctl_ams_get_accepts_canonical_rack_and_ext_slots(self):
        with tempfile.TemporaryDirectory(prefix="bam_ams_get_") as td:
            status_path = os.path.join(td, "cloud-status.json")
            import time
            payload = {
                "connected": True,
                "at": time.time(),
                "print": {
                    "gcode_state": "IDLE",
                    "vt_tray": {"tray_type": "TPU", "tray_color": "112233FF", "remain": 80},
                    "ams": {
                        "tray_now": "255",
                        "ams": [
                            {"id": "0", "info": "0x01", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 100}]},
                            {"id": "32", "info": "0x06", "tray": [{"id": "0", "tray_type": "PETG", "tray_color": "00FF00FF", "remain": 65}]},
                        ],
                    },
                },
            }
            with open(status_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            env = dict(os.environ, BAMBU_CLOUD_STATUS=status_path)
            env.pop("PRINTER_GATEWAY", None)

            for slot_label, exp_type in (("R1", "PETG"), ("EXT", "TPU")):
                p = subprocess.run(
                    [sys.executable, AGENTCTL_PATH, "ams-get", slot_label],
                    capture_output=True, text=True, timeout=15, env=env,
                )
                self.assertEqual(p.returncode, 0, f"ams-get {slot_label} failed: {p.stdout} {p.stderr}")
                data = json.loads(p.stdout)
                self.assertTrue(data["ok"])
                self.assertEqual(data["slot"], slot_label)
                self.assertTrue(data["exists"])
                self.assertEqual(data["type"], exp_type)

            # Invalid slot still returns exit 64
            bad = subprocess.run(
                [sys.executable, AGENTCTL_PATH, "ams-get", "Z9"],
                capture_output=True, text=True, timeout=15, env=env,
            )
            self.assertEqual(bad.returncode, 64)
            self.assertFalse(json.loads(bad.stdout)["ok"])

    def test_in_process_workspace_fleet_roundtrip_against_real_http_routes_hub(self):
        from workspace import assembly, http_routes, server as ws_server

        with tempfile.TemporaryDirectory(prefix="bam_mcp_e2e_") as td:
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG", "BAM_WORKSPACE_PORT")}
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": [{
                        "id": "p1s-e2e",
                        "name": "P1S E2E",
                        "model": "P1S",
                        "bed_mm": [256, 256],
                    }],
                }, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg

            src_3mf = os.path.join(td, "cube.3mf")
            verts, tris = _box_mesh(110, 110, 0, 130, 130, 15)
            assembly.write_assembly_3mf(
                [{"name": "TestCube", "vertices": verts, "triangles": tris, "color_hex": "#3DA5FF"}],
                src_3mf,
                title="MCP E2E Cube",
            )

            hub = ws_server.WorkspaceHub()
            handler_cls = http_routes.make_handler(hub)
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            os.environ["BAM_WORKSPACE_PORT"] = str(port)
            try:
                # Prove ZERO subprocess.run calls occur for workspace/fleet MCP tools!
                with mock.patch.object(mcp.subprocess, "run", side_effect=AssertionError("subprocess.run must NOT be called for workspace/fleet MCP tools")):
                    # 1. workspace_open
                    r_open = mcp.call_tool("workspace_open", {"file": src_3mf, "world": "print", "open_browser": False})
                    self.assertFalse(r_open["isError"], r_open)
                    d_open = json.loads(r_open["content"][0]["text"])
                    self.assertTrue(d_open["ok"])
                    active_pl = d_open["state"]["active_plate_id"]
                    self.assertTrue(active_pl)

                    # 2. workspace_plate list & settings_set + settings_get
                    r_list = mcp.call_tool("workspace_plate", {"action": "list"})
                    self.assertFalse(r_list["isError"])
                    self.assertEqual(json.loads(r_list["content"][0]["text"])["active_plate_id"], active_pl)

                    r_set = mcp.call_tool("workspace_plate", {"action": "settings_set", "settings": {"sparse_infill_density": "25%"}})
                    self.assertFalse(r_set["isError"], r_set)
                    r_get = mcp.call_tool("workspace_plate", {"action": "settings_get", "keys": ["sparse_infill_density"]})
                    self.assertFalse(r_get["isError"])
                    self.assertEqual(json.loads(r_get["content"][0]["text"])["settings"]["sparse_infill_density"], "25%")

                    # 3. workspace_plate duplicate dry_run=True succeeds without mutating plate parts
                    meta_before = json.loads(mcp.call_tool("workspace_plate", {"action": "meta"})["content"][0]["text"])
                    part_id = meta_before["parts"][0]["id"]
                    r_dup = mcp.call_tool("workspace_plate", {"action": "duplicate", "part_ids": [part_id], "count": 2, "dry_run": True})
                    self.assertFalse(r_dup["isError"], r_dup)
                    self.assertTrue(json.loads(r_dup["content"][0]["text"]).get("dry_run"))
                    meta_after = json.loads(mcp.call_tool("workspace_plate", {"action": "meta"})["content"][0]["text"])
                    self.assertEqual(len(meta_after["parts"]), len(meta_before["parts"]))

                    # 4. workspace_plate delete dry_run=True fails closed
                    r_bad_dry = mcp.call_tool("workspace_plate", {"action": "delete", "plate_id": active_pl, "dry_run": True})
                    self.assertTrue(r_bad_dry["isError"])
                    self.assertIn("dry_run", json.loads(r_bad_dry["content"][0]["text"])["error"])

                    # 5. workspace_render returns real inline PNG over JSON-RPC stdio!
                    reqs = "\n".join([
                        json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                                    "params": {"name": "workspace_render", "arguments": {"world": "print", "view": "iso", "width": 320, "height": 240}}}),
                        json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call",
                                    "params": {"name": "workspace_pins", "arguments": {"action": "add", "x": 120, "y": 120, "note": "check seam"}}}),
                        json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call",
                                    "params": {"name": "fleet_printer", "arguments": {"action": "capabilities"}}}),
                        json.dumps({"jsonrpc": "2.0", "id": 13, "method": "tools/call",
                                    "params": {"name": "fleet_filaments", "arguments": {"action": "ams_override", "printer_id": "p1s-e2e", "slot": "R1", "material": "PLA", "color_hex": "#112233"}}}),
                        json.dumps({"jsonrpc": "2.0", "id": 14, "method": "tools/call",
                                    "params": {"name": "fleet_print", "arguments": {"action": "pick_ams", "plate_id": active_pl, "printer_id": "p1s-e2e", "model_idx": 0, "slot": "R1"}}}),
                    ]) + "\n"
                    out = io.StringIO()
                    mcp.serve(io.StringIO(reqs), out)
                    resps = [json.loads(line) for line in out.getvalue().splitlines()]
                    self.assertEqual(len(resps), 5)

                    # Render response has real PNG image block
                    ren = resps[0]["result"]
                    self.assertFalse(ren["isError"], ren)
                    self.assertEqual(ren["content"][0]["type"], "image")
                    self.assertEqual(ren["content"][0]["mimeType"], "image/png")
                    self.assertTrue(base64.b64decode(ren["content"][0]["data"]).startswith(b"\x89PNG\r\n\x1a\n"))

                    # Pin added
                    pin_res = resps[1]["result"]
                    self.assertFalse(pin_res["isError"], pin_res)
                    self.assertTrue(json.loads(pin_res["content"][0]["text"])["ok"])

                    # Capabilities matrix returned
                    cap_res = resps[2]["result"]
                    self.assertFalse(cap_res["isError"], cap_res)
                    self.assertIn("models", json.loads(cap_res["content"][0]["text"]))

                    # R1 AMS override persisted
                    ov_res = resps[3]["result"]
                    self.assertFalse(ov_res["isError"], ov_res)
                    self.assertEqual(json.loads(ov_res["content"][0]["text"])["override"]["slot"], "R1")

                    # R1 manual pick accepted
                    pk_res = resps[4]["result"]
                    self.assertFalse(pk_res["isError"], pk_res)
                    self.assertTrue(json.loads(pk_res["content"][0]["text"])["ok"])
            finally:
                srv.shutdown()
                srv.server_close()
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_serve_roundtrip_with_custom_agentctl_override(self):
        fake_png = b"\x89PNG\r\n\x1a\nFAKEPNG"
        fake_jpg = b"\xff\xd8\xff\xe0FAKEJPEG\xff\xd9"
        with tempfile.TemporaryDirectory(prefix="bam_mcp_stub_") as td:
            stub = os.path.join(td, "fake-agentctl")
            with open(stub, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!%s\n"
                    "import json, sys\n"
                    "args = sys.argv[1:]\n"
                    "if args[0] == 'view':\n"
                    "    out_i = args.index('--out') + 1\n"
                    "    open(args[out_i], 'wb').write(%r)\n"
                    "    print(json.dumps({'ok': True, 'image': args[out_i], 'layer': 2, 'exit_code': 0}))\n"
                    "elif args[0] == 'load':\n"
                    "    print(json.dumps({'ok': False, 'error': 'printer busy', 'exit_code': 4}))\n"
                    "    sys.exit(4)\n"
                    "elif args[:3] == ['workspace', 'project', 'aux']:\n"
                    "    out_i = args.index('--out') + 1\n"
                    "    is_pdf = args[3].endswith('.pdf')\n"
                    "    open(args[out_i], 'wb').write(b'%%PDF-1.4' if is_pdf else %r)\n"
                    "    ctype = 'application/pdf' if is_pdf else 'image/jpeg'\n"
                    "    print(json.dumps({'ok': True, 'path': args[out_i], 'rel_path': args[3], 'content_type': ctype, 'exit_code': 0}))\n"
                    "else:\n"
                    "    print(json.dumps({'ok': True, 'argv': args, 'exit_code': 0}))\n"
                    % (sys.executable, fake_png, fake_jpg)
                )
            os.chmod(stub, os.stat(stub).st_mode | stat.S_IXUSR)

            old = mcp.AGENTCTL
            mcp.AGENTCTL = stub
            try:
                pdf_out = os.path.join(td, "manual.pdf")
                reqs = "\n".join([
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "printer_load", "arguments": {"slot": "A1"}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                "params": {"name": "printer_layer_view", "arguments": {"file": "/tmp/a.gcode.3mf", "layer": 2}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                "params": {"name": "workspace_project", "arguments": {"action": "aux", "path": "Auxiliaries/cover.jpg"}}}),
                    json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                "params": {"name": "workspace_project", "arguments": {"action": "aux", "path": "Auxiliaries/manual.pdf", "out_path": pdf_out}}}),
                    "{bad json",
                ]) + "\n"
                out = io.StringIO()
                mcp.serve(io.StringIO(reqs), out)
                resps = [json.loads(line) for line in out.getvalue().splitlines()]
                self.assertEqual(len(resps), 5)

                # 1: exit 4 -> isError True
                self.assertTrue(resps[0]["result"]["isError"])
                self.assertEqual(json.loads(resps[0]["result"]["content"][0]["text"])["exit_code"], 4)

                # 2: layer_view temp mode -> inline PNG + metadata without temp path
                r2 = resps[1]["result"]
                self.assertFalse(r2["isError"])
                self.assertEqual(r2["content"][0]["type"], "image")
                self.assertEqual(r2["content"][0]["mimeType"], "image/png")
                self.assertEqual(base64.b64decode(r2["content"][0]["data"]), fake_png)
                self.assertNotIn("image", json.loads(r2["content"][1]["text"]))

                # 3: aux image -> inline JPEG
                r3 = resps[2]["result"]
                self.assertFalse(r3["isError"])
                self.assertEqual(r3["content"][0]["type"], "image")
                self.assertEqual(base64.b64decode(r3["content"][0]["data"]), fake_jpg)

                # 4: aux PDF -> saved to disk, no broken inline image block
                r4 = resps[3]["result"]
                self.assertFalse(r4["isError"])
                self.assertEqual(len(r4["content"]), 1)
                with open(pdf_out, "rb") as fh:
                    self.assertEqual(fh.read(), b"%PDF-1.4")

                # 5: parse error -> -32700
                self.assertEqual(resps[4]["error"]["code"], -32700)
            finally:
                mcp.AGENTCTL = old

    def test_serve_survives_in_process_exception_and_blocks_help_stdout_corruption(self):
        import contextlib
        from workspace import cli_bridge

        # C3-3: fleet_printer action="status", printer_id="--help" MUST write ZERO non-JSON-RPC bytes to sys.stdout
        reqs_help = "\n".join([
            json.dumps({
                "jsonrpc": "2.0", "id": 101, "method": "tools/call",
                "params": {"name": "fleet_printer", "arguments": {"action": "status", "printer_id": "--help"}},
            }),
            json.dumps({"jsonrpc": "2.0", "id": 102, "method": "ping"}),
        ]) + "\n"
        out_help = io.StringIO()
        stray_stdout = io.StringIO()
        stray_stderr = io.StringIO()
        with contextlib.redirect_stdout(stray_stdout), contextlib.redirect_stderr(stray_stderr):
            mcp.serve(io.StringIO(reqs_help), out_help)
        self.assertEqual(stray_stdout.getvalue(), "", "in-process argparse must never write plain text to stdout")
        self.assertEqual(stray_stderr.getvalue(), "", "in-process argparse must never write plain text to stderr")
        lines = out_help.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        r101, r102 = [json.loads(ln) for ln in lines]
        self.assertEqual(r101["id"], 101)
        self.assertTrue(r101["result"]["isError"])
        err_payload = json.loads(r101["result"]["content"][0]["text"])
        self.assertFalse(err_payload["ok"])
        self.assertEqual(err_payload["exit_code"], 64)
        self.assertEqual(r102, {"jsonrpc": "2.0", "id": 102, "result": {}})

        # C3-2: unexpected exception inside in-process cli_bridge.dispatch_argv must NEVER kill serve()
        reqs_exc = "\n".join([
            json.dumps({
                "jsonrpc": "2.0", "id": 201, "method": "tools/call",
                "params": {"name": "fleet_printer", "arguments": {"action": "overview"}},
            }),
            json.dumps({"jsonrpc": "2.0", "id": 202, "method": "ping"}),
        ]) + "\n"
        out_exc = io.StringIO()
        with mock.patch.object(cli_bridge, "dispatch_argv", side_effect=RuntimeError("boom in bridge")):
            mcp.serve(io.StringIO(reqs_exc), out_exc)
        r201, r202 = [json.loads(ln) for ln in out_exc.getvalue().splitlines()]
        self.assertEqual(r201["id"], 201)
        self.assertTrue(r201["result"]["isError"])
        p201 = json.loads(r201["result"]["content"][0]["text"])
        self.assertFalse(p201["ok"])
        self.assertEqual(p201["exit_code"], 6)
        self.assertIn("in-process dispatch error: boom in bridge", p201["error"])
        self.assertEqual(r202, {"jsonrpc": "2.0", "id": 202, "result": {}})

    def test_leading_dash_free_text_flags_parse_cleanly(self):
        from workspace import cli_bridge
        parser = cli_bridge.build_parser()
        for tool, args in (
            ("workspace_project", {"action": "put_aux", "path": "Auxiliaries/guide.md", "text": "---\n- bullet"}),
            ("workspace_pins", {"action": "comment", "pin_id": "P1", "text": "-bullet item"}),
            ("workspace_pins", {"action": "add", "x": 10, "y": 20, "title": "-leading", "note": "--note"}),
            ("workspace_point", {"note": "---"}),
        ):
            argv, _ = mcp.build_argv(tool, args)
            parsed = parser.parse_args(argv)
            self.assertIsNotNone(parsed)


if __name__ == "__main__":
    unittest.main()
