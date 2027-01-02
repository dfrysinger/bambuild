"""Unit tests for workspace/cli_bridge.py, agentctl extended CLI, and assembly.analyze_mesh_subparts."""
import array
import http.server
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from workspace import assembly, assembly_geom, plate_ops, plate_thumbs, project_meta  # noqa: E402

AGENTCTL = os.path.join(REPO_ROOT, "agentctl")


def _build_two_shell_buffer():
    """Create a binary mesh buffer with 1 large cube (12 tris) + 1 thin support tab (2 tris)."""
    # Main cube: 20x20x20 mm
    verts = [
        0.0, 0.0, 0.0,  20.0, 0.0, 0.0,  20.0, 20.0, 0.0,  0.0, 20.0, 0.0,
        0.0, 0.0, 20.0, 20.0, 0.0, 20.0, 20.0, 20.0, 20.0, 0.0, 20.0, 20.0,
        # Disconnected thin support fin (0.6mm thick): 4 verts
        30.0, 0.0, 0.0, 30.6, 0.0, 0.0, 30.6, 8.0, 4.0, 30.0, 8.0, 4.0,
    ]
    idxs = [
        # Cube (12 tris)
        0, 2, 1, 0, 3, 2,
        4, 5, 6, 4, 6, 7,
        0, 1, 5, 0, 5, 4,
        2, 3, 7, 2, 7, 6,
        0, 4, 7, 0, 7, 3,
        1, 2, 6, 1, 6, 5,
        # Thin support fin (2 tris -> seed_tri = 12)
        8, 9, 10, 8, 10, 11,
    ]
    v_arr = array.array("f", verts)
    i_arr = array.array("I", idxs)
    return struct.pack("<II", len(verts) // 3, len(idxs)) + v_arr.tobytes() + i_arr.tobytes()


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    recorded = []

    def log_message(self, fmt, *args):
        pass

    def _finish_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n > 0 else b""
        return json.loads(raw.decode("utf-8")) if raw else None

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/health":
            self._finish_json(200, {"ok": True, "pid": os.getpid()})
            return
        self.recorded.append(("GET", u.path, u.query, None))
        if u.path == "/api/project/aux":
            raw = b"\xff\xd8\xff\xe0MOCKJPG\xff\xd9"
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if u.path == "/api/render/3d":
            raw = b"\x89PNG\r\n\x1a\nMOCK3DPNG"
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if u.path.endswith("/camera/snapshot"):
            raw = b"\xff\xd8\xff\xe0CAMJPG\xff\xd9"
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("X-Camera-Timestamp", "1700000000")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if u.path == "/api/state":
            self._finish_json(200, {
                "ok": True,
                "active_plate_id": "pl_1",
                "world": "assembly",
                "plate_view": "3d_model",
                "plates": [{"id": "pl_1", "plate_num": 1}],
                "pins": [{"id": "pin_1", "note": "check"}],
                "assembly_groups": [{"id": "grp_1", "name": "Head", "members": [{"oid": "1", "iid": 0}, {"oid": "2", "iid": 0}]}],
                "hidden_subregions": [{"oid": "1", "iid": 0, "seed_tri": 12, "n_tris": 2, "part_id": "p1"}],
            })
            return
        self._finish_json(200, {"ok": True, "path": u.path, "query": u.query})

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        body = self._read_body()
        self.recorded.append(("POST", u.path, u.query, body))
        self._finish_json(200, {"ok": True, "path": u.path, "echo": body})

    def do_DELETE(self):
        u = urllib.parse.urlsplit(self.path)
        body = self._read_body()
        self.recorded.append(("DELETE", u.path, u.query, body))
        self._finish_json(200, {"ok": True, "path": u.path, "echo": body})


class CliBridgeTest(unittest.TestCase):
    def test_analyze_mesh_subparts_identifies_main_shell_and_support_tab(self):
        buf = _build_two_shell_buffer()
        res = assembly.analyze_mesh_subparts(buf, part_meta={"id": "p1_0", "name": "Arm", "object_id": "7", "instance_id": 0})
        self.assertTrue(res["ok"])
        self.assertEqual(res["n_tris"], 14)
        self.assertEqual(res["shell_count"], 2)
        main_s, tab_s = res["shells"]
        self.assertTrue(main_s["is_main_shell"])
        self.assertFalse(main_s["likely_support"])
        self.assertEqual(main_s["n_tris"], 12)
        self.assertEqual(main_s["seed_tri"], 0)
        self.assertFalse(tab_s["is_main_shell"])
        self.assertTrue(tab_s["likely_support"])
        self.assertEqual(tab_s["n_tris"], 2)
        self.assertEqual(tab_s["seed_tri"], 12)
        self.assertEqual(tab_s["hide_item"], {
            "oid": "7", "iid": 0, "seed_tri": 12, "n_tris": 2, "part_id": "p1_0",
        })

    def test_agentctl_workspace_and_fleet_roundtrip(self):
        _RecordingHandler.recorded = []
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def run_cli(*args):
                p = subprocess.run(
                    [sys.executable, AGENTCTL] + list(args) + ["--port", str(port)],
                    capture_output=True, text=True, timeout=15,
                )
                return p.returncode, json.loads(p.stdout)

            # Project details + aux download
            rc, d = run_cli("workspace", "project", "details")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/project/details")

            with tempfile.TemporaryDirectory() as td:
                aux_out = os.path.join(td, "cover.jpg")
                rc, d = run_cli("workspace", "project", "aux", "Auxiliaries/Model Pictures/cover.jpg", "--out", aux_out)
                self.assertEqual(rc, 0)
                self.assertEqual(d["content_type"], "image/jpeg")
                self.assertTrue(os.path.isfile(aux_out))

                cam_out = os.path.join(td, "cam.jpg")
                rc, d = run_cli("fleet", "printer", "camera", "p1s", "--out", cam_out)
                self.assertEqual(rc, 0)
                self.assertEqual(d["timestamp"], "1700000000")
                self.assertTrue(os.path.isfile(cam_out))

            # Assembly meta (unscoped and project-scoped)
            rc, d = run_cli("workspace", "assembly", "meta")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/assembly/meta")
            self.assertEqual(d["query"], "")

            rc, d = run_cli("workspace", "assembly", "meta", "--project-id", "pr_deadbeef01")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/assembly/meta")
            self.assertEqual(urllib.parse.parse_qs(d["query"]), {"project_id": ["pr_deadbeef01"]})

            # Plate select (plate-only, full scoped args, and project-only assembly select)
            rc, d = run_cli("workspace", "plate", "select", "pl_1")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/plates/select")
            self.assertEqual(d["echo"], {"plate_id": "pl_1"})

            rc, d = run_cli(
                "workspace", "plate", "select", "pl_2",
                "--project-id", "pr_deadbeef01", "--world", "print", "--plate-view", "3d_sliced",
            )
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/plates/select")
            self.assertEqual(
                d["echo"],
                {"plate_id": "pl_2", "project_id": "pr_deadbeef01", "world": "print", "plate_view": "3d_sliced"},
            )

            rc, d = run_cli("workspace", "plate", "select", "--project-id", "pr_deadbeef01", "--world", "assembly")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/plates/select")
            self.assertEqual(d["echo"], {"project_id": "pr_deadbeef01", "world": "assembly"})

            # Assembly subparts, groups read & set, hidden-subregions, transform, color
            rc, d = run_cli("workspace", "assembly", "subparts", "--part-id", "p1_0")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/assembly/subparts")

            rc, d = run_cli("workspace", "assembly", "groups")
            self.assertEqual(rc, 0)
            self.assertEqual(len(d["groups"]), 1)

            rc, d = run_cli("workspace", "assembly", "groups", "--set", '[{"name":"Arm","members":[{"oid":"1"},{"oid":"2"}]}]')
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/assembly/groups")
            self.assertEqual(d["echo"]["groups"][0]["name"], "Arm")

            rc, d = run_cli("workspace", "assembly", "hidden-subregions")
            self.assertEqual(rc, 0)
            self.assertEqual(d["items"][0]["seed_tri"], 12)

            rc, d = run_cli("workspace", "assembly", "color", "--part-ids", "p1,p2", "--hex", "#2288FF", "--material", "PLA")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/plates/parts/color")
            self.assertEqual(d["echo"]["targets"], ["p1", "p2"])

            # Plate ops: list, autofix, bed-type, undo, slice, layer-gcode
            rc, d = run_cli("workspace", "plate", "list")
            self.assertEqual(rc, 0)
            self.assertEqual(d["active_plate_id"], "pl_1")

            rc, d = run_cli("workspace", "plate", "autofix", "--plate-id", "pl_1", "--repack")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/plates/autofix")
            self.assertTrue(d["echo"]["repack"])

            rc, d = run_cli("workspace", "plate", "layer-gcode", "5")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/slice/layer/5/gcode")

            # Pins CRUD
            rc, d = run_cli("workspace", "pins", "list")
            self.assertEqual(rc, 0)
            self.assertEqual(d["pins"][0]["id"], "pin_1")

            rc, d = run_cli("workspace", "pins", "add", "--x", "12", "--y", "34", "--note", "here")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/pins")

            rc, d = run_cli("workspace", "pins", "delete", "pin_1")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/pins/pin_1")

            # Fleet printer, filaments, print
            rc, d = run_cli("fleet", "printer", "overview")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/printers/overview")

            rc, d = run_cli("fleet", "printer", "control", "p1s", "light", "--on", "true")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/printers/p1s/control")
            self.assertEqual(d["echo"], {"action": "light", "on": True})

            rc, d = run_cli("fleet", "filaments", "ams-override", "p1s", "HT1", "--material", "PETG", "--color-hex", "#112233")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/printers/p1s/ams/override")
            self.assertEqual(d["echo"]["slot"], "HT1")

            rc, d = run_cli("fleet", "print", "context", "--plate-id", "pl_1", "--printer-id", "p1s")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/print/context")

            # Invalid JSON returns clean exit 64 JSON error (never traceback)
            rc, d = run_cli("workspace", "assembly", "groups", "--set", "{not-json")
            self.assertEqual(rc, 64)
            self.assertFalse(d["ok"])

            # Headless 3D render, project write/aux, assembly features/mate/hinge, slicer settings, pin comments, capabilities
            with tempfile.TemporaryDirectory() as td:
                r_out = os.path.join(td, "sheet.png")
                rc, d = run_cli("workspace", "render", "--view", "contact_sheet", "--explode", "0.3", "--out", r_out)
                self.assertEqual(rc, 0)
                self.assertTrue(os.path.isfile(r_out))

            rc, d = run_cli("workspace", "project", "set-details", "--updates", '{"Title":"Updated Doc","Description":"<p>Assembly steps</p>"}')
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/project/details")

            rc, d = run_cli("workspace", "project", "put-aux", "Auxiliaries/Assembly Guide/steps.md", "--text", "# Step 1")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/project/aux")
            self.assertEqual(d["echo"]["text"], "# Step 1")

            rc, d = run_cli("workspace", "assembly", "features", "--part-id", "p1_0", "--hinges-for", "p1_0")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/assembly/features")

            rc, d = run_cli("workspace", "assembly", "mate-faces", "--moving-part", "p1", "--target-part", "p2", "--twist-deg", "90")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/assembly/mate")
            self.assertEqual(d["echo"]["op"], "mate_faces")

            rc, d = run_cli("workspace", "assembly", "hinge-rotate", "--part-ids", "p1", "--angle-deg", "45")
            self.assertEqual(rc, 0)
            self.assertEqual(d["echo"]["op"], "hinge_rotate")

            rc, d = run_cli("workspace", "plate", "settings", "--query", "support")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/plates/settings")

            rc, d = run_cli("workspace", "plate", "settings-set", "--settings", '{"sparse_infill_density":"25%"}')
            self.assertEqual(rc, 0)
            self.assertEqual(d["echo"]["settings"]["sparse_infill_density"], "25%")

            rc, d = run_cli("workspace", "pins", "comment", "P1", "--text", "Looks flush now!")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/pins/P1/comments")

            rc, d = run_cli("fleet", "printer", "capabilities")
            self.assertEqual(rc, 0)
            self.assertEqual(d["path"], "/api/printers/capabilities")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_headless_3d_renderer_and_contact_sheet(self):
        buf = _build_two_shell_buffer()
        asm_data = {
            "center": [15.0, 10.0, 10.0],
            "bbox": [0.0, 0.0, 0.0, 31.0, 20.0, 20.0],
            "parts": [{"id": "p1", "name": "Cube", "color_hex": "#3B82F6", "bbox": [0.0, 0.0, 0.0, 31.0, 20.0, 20.0]}],
            "buffers": {"p1": buf},
        }
        png = plate_thumbs.render_3d_view_png(
            asm_data, view="iso", width=320, height=240, explode=0.25,
            pins=[{"id": "P1", "x": 10.0, "y": 10.0, "z": 20.0, "author": "agent"}],
            label="ISO",
        )
        self.assertTrue(png and png.startswith(b"\x89PNG\r\n\x1a\n"))
        sheet = plate_thumbs.render_contact_sheet_png(asm_data, width=640, height=480)
        self.assertTrue(sheet and sheet.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_assembly_geom_features_lay_flat_mate_and_hinge(self):
        buf = _build_two_shell_buffer()
        meta = {"id": "p1", "name": "Cube", "object_id": "1", "instance_id": 0}
        feat = assembly_geom.extract_part_features(buf, part_meta=meta)
        self.assertTrue(feat["ok"])
        self.assertGreaterEqual(len(feat["faces"]), 6)

        lf = assembly_geom.solve_lay_flat(buf, part_meta=meta, direction="+x")
        self.assertTrue(lf["ok"])
        self.assertEqual(len(lf["transform"]["quat"]), 4)

        # Mate Cube A's +Z face (normal +Z) flush against Cube B's +Z face (at z=20)
        mate = assembly_geom.solve_mate_faces(buf, meta, buf, dict(meta, id="p2", object_id="2"), 0, 0)
        self.assertTrue(mate["ok"])
        self.assertEqual(len(mate["transform"]["quat"]), 4)

        hinge = assembly_geom.solve_hinge_rotate([10.0, 10.0, 10.0], [0.0, 0.0, 1.0], 90.0, [meta])
        self.assertTrue(hinge["ok"])
        self.assertAlmostEqual(hinge["transforms"][0]["quat"][2], 0.707107, places=4)

    def test_project_docs_aux_and_slicer_settings_roundtrip_on_real_3mf(self):
        import zipfile
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.3mf")
            model_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
                '<metadata name="Title">Old Title</metadata>'
                '<resources><object id="1" type="model"><mesh>'
                '<vertices><vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/></vertices>'
                '<triangles><triangle v1="0" v2="1" v3="2"/></triangles>'
                '</mesh></object></resources>'
                '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 100 0"/></build>'
                '</model>'
            )
            ms_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<config><object id="1"><metadata key="name" value="Block"/><metadata key="extruder" value="1"/></object>'
                '<plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="1"/><metadata key="instance_id" value="0"/></model_instance></plate></config>'
            )
            cfg_json = json.dumps({"layer_height": "0.2", "sparse_infill_density": "15%", "enable_support": "0"})
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("3D/3dmodel.model", model_xml)
                z.writestr("Metadata/model_settings.config", ms_xml)
                z.writestr("Metadata/project_settings.config", cfg_json)

            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))
            # Update project metadata
            r_meta = sess.set_project_metadata({"Title": "New Doc Title", "Description": "<p>Step 1: snap</p>"}, defer_disk=False)
            self.assertTrue(r_meta["ok"])
            det = project_meta.extract_project_details(sess.working_path, xml_overrides=sess.get_xml_overrides())
            self.assertEqual(det["meta"]["Title"], "New Doc Title")
            self.assertIn("Step 1: snap", det["meta"]["Description"])

            # Attach & delete Auxiliaries guide
            r_put = sess.put_project_aux("Auxiliaries/Assembly Guide/guide.md", b"# Assembly\nStep 1")
            self.assertTrue(r_put["ok"])
            det2 = project_meta.extract_project_details(sess.working_path)
            self.assertEqual(len(det2["assembly_guides"]), 1)
            raw_aux = project_meta.read_project_aux(sess.working_path, "Auxiliaries/Assembly Guide/guide.md")
            self.assertEqual(raw_aux[0], b"# Assembly\nStep 1")
            r_del = sess.delete_project_aux("Auxiliaries/Assembly Guide/guide.md")
            self.assertTrue(r_del["ok"])
            self.assertIsNone(project_meta.read_project_aux(sess.working_path, "Auxiliaries/Assembly Guide/guide.md"))

            # Slicer settings read/patch + per-object override + Undo
            s0 = sess.get_slicer_settings(query="infill")
            self.assertEqual(s0["settings"]["sparse_infill_density"], "15%")
            r_set = sess.update_slicer_settings({"sparse_infill_density": "30%", "enable_support": "1"}, defer_disk=False)
            self.assertTrue(r_set["ok"])
            self.assertEqual(sess.get_slicer_settings(keys=["sparse_infill_density"])["settings"]["sparse_infill_density"], "30%")
            r_obj = sess.update_slicer_settings({"wall_loops": "4"}, object_id="1", defer_disk=False)
            self.assertTrue(r_obj["ok"])
            self.assertEqual(sess.get_slicer_settings(object_id="1")["settings"]["wall_loops"], "4")
            sess.undo(defer_disk=False)
            self.assertNotIn("wall_loops", sess.get_slicer_settings(object_id="1")["settings"])

    def test_real_http_routes_hub_end_to_end_status_codes_and_dry_run(self):
        from workspace import cli_bridge, client as ws_client, http_routes, server as ws_server

        with tempfile.TemporaryDirectory(prefix="bam_bridge_e2e_") as td:
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG", "BAM_WORKSPACE_PORT")}
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p1s-real", "name": "P1S Real", "model": "P1S", "bed_mm": [256, 256]}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg

            src_3mf = os.path.join(td, "box.3mf")
            verts = [
                (110, 110, 0), (130, 110, 0), (130, 130, 0), (110, 130, 0),
                (110, 110, 12), (130, 110, 12), (130, 130, 12), (110, 130, 12),
            ]
            tris = [
                (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
                (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
            ]
            assembly.write_assembly_3mf(
                [{"name": "RealBox", "vertices": verts, "triangles": tris, "color_hex": "#44AAEE"}],
                src_3mf,
                title="Bridge E2E",
            )

            hub = ws_server.WorkspaceHub()
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http_routes.make_handler(hub))
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            os.environ["BAM_WORKSPACE_PORT"] = str(port)
            try:
                # 200: open, list, render, pins, settings, capabilities, R1 ams-override, fleet print start --dry-run
                rc, d = cli_bridge.dispatch_argv(["workspace", "open", src_3mf, "--world", "print", "--no-browser"])
                self.assertEqual(rc, 0, d)
                self.assertTrue(d["ok"])
                pl_id = d["state"]["active_plate_id"]

                rc, d = cli_bridge.dispatch_argv(["workspace", "plate", "list"])
                self.assertEqual(rc, 0)
                self.assertEqual(d["active_plate_id"], pl_id)

                png_out = os.path.join(td, "e2e.png")
                rc, d = cli_bridge.dispatch_argv(["workspace", "render", "--world", "print", "--view", "iso", "--width", "240", "--height", "180", "--out", png_out])
                self.assertEqual(rc, 0, d)
                with open(png_out, "rb") as fh:
                    self.assertTrue(fh.read().startswith(b"\x89PNG\r\n\x1a\n"))

                rc, d = cli_bridge.dispatch_argv(["fleet", "printer", "capabilities"])
                self.assertEqual(rc, 0)
                self.assertIn("models", d)

                rc, d = cli_bridge.dispatch_argv(["fleet", "filaments", "ams-override", "p1s-real", "R1", "--material", "PLA"])
                self.assertEqual(rc, 0, d)
                self.assertEqual(d["override"]["slot"], "R1")

                # 400: bad plate select & dry_run on non-duplicate HTTP route
                rc, d = cli_bridge.dispatch_argv(["workspace", "plate", "select", "pl_does_not_exist"])
                self.assertEqual(rc, 4)
                self.assertFalse(d["ok"])

                code400, body400 = ws_client.req_json("POST", "/api/plates/settings", {"settings": {"layer_height": "0.2"}, "dry_run": True}, port=port)
                self.assertEqual(code400, 400)
                self.assertFalse(body400["ok"])
                self.assertIn("dry_run", body400["error"])

                # 403: host path policy denied via fs-list on /etc
                rc, d = cli_bridge.dispatch_argv(["workspace", "project", "fs-list", "--path", "/etc"])
                self.assertEqual(rc, 4)
                self.assertFalse(d["ok"])
                self.assertIn("denied", d["error"].lower())

                # 404: unknown printer status
                rc, d = cli_bridge.dispatch_argv(["fleet", "printer", "status", "printer-missing"])
                self.assertEqual(rc, 4)
                self.assertFalse(d["ok"])

                # fleet print start --dry-run passes dry_run=True all the way to hub.start_print_job
                captured = {}
                orig_start = hub.start_print_job

                def _spy_start(body):
                    captured.update(body)
                    return {"ok": True, "dry_run": bool(body.get("dry_run")), "job": {"state": "dry_run_ok"}}

                hub.start_print_job = _spy_start
                try:
                    rc, d = cli_bridge.dispatch_argv(["fleet", "print", "start", "--plate-id", pl_id, "--printer-id", "p1s-real", "--dry-run"])
                    self.assertEqual(rc, 0, d)
                    self.assertTrue(captured.get("dry_run"))
                    self.assertTrue(d.get("dry_run"))
                finally:
                    hub.start_print_job = orig_start
            finally:
                srv.shutdown()
                srv.server_close()
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_client_and_cli_bridge_distinguish_timeout_from_unreachable(self):
        import socket
        import time
        from workspace import cli_bridge, client as ws_client

        class _SlowHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                if self.path == "/health":
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                time.sleep(0.8)
                try:
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # Timeout case: /health is fast, /api/state is slow -> must report timeout, NEVER unreachable
            code, res = ws_client.req_json("GET", "/api/state", port=port, timeout=0.15)
            self.assertIsNone(code)
            self.assertTrue(res.get("timeout"))
            self.assertFalse(res.get("unreachable"))
            self.assertIn("timed out", res["error"].lower())
            self.assertNotIn("unreachable", res["error"].lower())

            bridge_res = cli_bridge._call_json("GET", "/api/state", port=port, timeout=0.15)
            self.assertFalse(bridge_res["ok"])
            self.assertTrue(bridge_res.get("timeout"))
            self.assertEqual(bridge_res["exit_code"], 6)
            self.assertIn("timed out", bridge_res["error"].lower())
            self.assertNotIn("unreachable", bridge_res["error"].lower())

            b_code, b_raw, b_hdrs = ws_client.req_bytes("GET", "/api/render/3d", port=port, timeout=0.15)
            self.assertIsNone(b_code)
            self.assertEqual(b_raw, b"")
            self.assertEqual(b_hdrs.get("x-client-error"), "timeout")
        finally:
            srv.shutdown()
            srv.server_close()

        # Unreachable case: bind and immediately close an ephemeral port -> connection refused
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()

        # Windows loopback SYN retry takes ~2s before ECONNREFUSED, so allow 5s timeout for dead-port checks.
        u_code, u_res = ws_client.req_json("GET", "/api/state", port=dead_port, timeout=5.0)
        self.assertIsNone(u_code)
        self.assertTrue(u_res.get("unreachable"))
        self.assertFalse(u_res.get("timeout"))
        self.assertIn("unreachable", u_res["error"].lower())

        ub_code, ub_raw, ub_hdrs = ws_client.req_bytes("GET", "/api/render/3d", port=dead_port, timeout=5.0)
        self.assertIsNone(ub_code)
        self.assertEqual(ub_raw, b"")
        self.assertEqual(ub_hdrs.get("x-client-error"), "unreachable")

    def test_global_dry_run_preserved_and_fail_closed_on_mutating_commands(self):
        _RecordingHandler.recorded = []
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def run_cli(*args):
                p = subprocess.run(
                    [sys.executable, AGENTCTL] + list(args) + ["--port", str(port)],
                    capture_output=True, text=True, timeout=15,
                )
                return p.returncode, json.loads(p.stdout)

            # C3-1a: global --dry-run before `fleet print start` MUST forward dry_run=True (never overwritten to False)
            rc, d = run_cli("--dry-run", "fleet", "print", "start", "--plate-id", "pl_1", "--printer-id", "p1")
            self.assertEqual(rc, 0, d)
            self.assertEqual(d["path"], "/api/print/start")
            self.assertTrue(d["echo"]["dry_run"])

            # Global --dry-run before `workspace plate duplicate` MUST also forward dry_run=True
            rc, d = run_cli("--dry-run", "workspace", "plate", "duplicate", "--part-ids", "p1", "--plate-id", "pl_1")
            self.assertEqual(rc, 0, d)
            self.assertEqual(d["path"], "/api/plates/duplicate")
            self.assertTrue(d["echo"]["dry_run"])

            # Read-only queries are allowed cleanly under global --dry-run
            rc, d = run_cli("--dry-run", "workspace", "plate", "list")
            self.assertEqual(rc, 0, d)
            self.assertEqual(d["active_plate_id"], "pl_1")

            rc, d = run_cli("--dry-run", "fleet", "printer", "overview")
            self.assertEqual(rc, 0, d)
            self.assertEqual(d["path"], "/api/printers/overview")

            # C3-1b: mutating commands without dry-run support MUST fail closed with exit 64 and ZERO HTTP calls
            before_count = len(_RecordingHandler.recorded)
            for mut_argv in (
                ("--dry-run", "workspace", "plate", "delete", "pl_1"),
                ("--dry-run", "fleet", "printer", "control", "p1", "stop"),
                ("--dry-run", "workspace", "project", "close"),
                ("--dry-run", "workspace", "assembly", "transform", "--reset-all"),
                ("--dry-run", "workspace", "palette", "--apply", '{"p1":{"hex":"#112233"}}'),
                ("--dry-run", "fleet", "printer", "auto-power", "p1", "--config", '{"enabled":true}'),
                ("--dry-run", "fleet", "printer", "videos", "p1", "--mode", "timelapse"),
            ):
                rc, d = run_cli(*mut_argv)
                self.assertEqual(rc, 64, f"expected exit 64 for {mut_argv}: {d}")
                self.assertFalse(d["ok"])
                self.assertIn("--dry-run", d["error"])
            self.assertEqual(len(_RecordingHandler.recorded), before_count, "fail-closed --dry-run must make zero HTTP calls")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_client_catches_http_client_incomplete_read_and_bad_status_line(self):
        import http.client
        from unittest import mock
        from workspace import client as ws_client

        for exc in (http.client.IncompleteRead(b"part", 10), http.client.BadStatusLine("garbage")):
            with mock.patch("urllib.request.urlopen", side_effect=exc):
                code, res = ws_client.req_json("GET", "/api/state", port=8012, timeout=1.0)
                self.assertIsNone(code)
                self.assertFalse(res["ok"])
                self.assertTrue(res.get("unreachable"))

                b_code, b_raw, b_hdrs = ws_client.req_bytes("GET", "/api/render/3d", port=8012, timeout=1.0)
                self.assertIsNone(b_code)
                self.assertEqual(b_raw, b"")
                self.assertEqual(b_hdrs.get("x-client-error"), "unreachable")

    def test_bridge_parser_blocks_help_stdout_while_cli_help_still_works(self):
        import contextlib
        import io
        from workspace import cli_bridge

        # Bridge mode: --help on leaf subcommand writes ZERO bytes to stdout/stderr and returns exit 64
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            rc, res = cli_bridge.dispatch_argv(["fleet", "printer", "status", "--help"])
        self.assertEqual(rc, 64)
        self.assertFalse(res["ok"])
        self.assertEqual(buf_out.getvalue(), "")
        self.assertEqual(buf_err.getvalue(), "")

        # Bridge parser print_help / print_usage raises _CliParseError without writing stdout
        parser = cli_bridge.build_parser()
        buf_out = io.StringIO()
        with contextlib.redirect_stdout(buf_out):
            with self.assertRaises(cli_bridge._CliParseError):
                parser.print_help()
            with self.assertRaises(cli_bridge._CliParseError):
                parser.print_usage()
        self.assertEqual(buf_out.getvalue(), "")

        # Regular CLI `agentctl workspace --help` and `agentctl fleet --help` still print normal help on stdout
        for sub_cmd in ("workspace", "fleet"):
            p = subprocess.run(
                [sys.executable, AGENTCTL, sub_cmd, "--help"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("usage:", p.stdout.lower())

    def test_agentctl_printer_flag_extended_slots_and_fleet_calibration(self):
        import time

        # 1. Extended slots + --printer flag forwarding to bsgui and per-serial cloud status resolution
        bsgui_reqs = []

        class _BsguiHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                bsgui_reqs.append(body)
                out_b = json.dumps({"ok": True, "echo": body}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out_b)))
                self.end_headers()
                self.wfile.write(out_b)

        bsgui_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BsguiHandler)
        bsgui_port = bsgui_srv.server_address[1]
        threading.Thread(target=bsgui_srv.serve_forever, daemon=True).start()

        _RecordingHandler.recorded = []
        ws_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
        ws_port = ws_srv.server_address[1]
        threading.Thread(target=ws_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory(prefix="bam_cli_s4_") as td:
                cfg_p = os.path.join(td, "printers.json")
                status_p = os.path.join(td, "cloud-status.json")
                with open(cfg_p, "w", encoding="utf-8") as fh:
                    json.dump({"printers": [
                        {"id": "p1s-main", "name": "Workshop P1S", "model": "P1S", "serial": "SER_P1S_01"},
                        {"id": "p3c-lab", "name": "Lab P3C", "model": "P3C", "serial": "SER_P3C_02"},
                    ]}, fh)
                now = time.time()
                with open(status_p, "w", encoding="utf-8") as fh:
                    json.dump({
                        "connected": True,
                        "device_id": "SER_P1S_01",
                        "at": now,
                        "print": {"dev_id": "SER_P1S_01", "gcode_state": "IDLE", "nozzle_temper": 24.0},
                        "devices": {
                            "SER_P1S_01": {
                                "connected": True, "device_id": "SER_P1S_01", "at": now,
                                "print": {"dev_id": "SER_P1S_01", "gcode_state": "IDLE", "nozzle_temper": 24.0},
                            },
                            "SER_P3C_02": {
                                "connected": True, "device_id": "SER_P3C_02", "at": now,
                                "print": {
                                    "dev_id": "SER_P3C_02", "gcode_state": "RUNNING", "nozzle_temper": 215.0,
                                    "hms": [{"attr": 0x05000100, "code": 0x00010002}],
                                    "ams": {"tray_now": "0", "ams": [
                                        {"id": "33", "info": "0x07", "humidity_raw": "22", "temp": "28", "dry_time": 0,
                                         "tray": [{"id": "4", "tray_type": "PETG", "tray_color": "00FF00FF", "remain": 77}]},
                                    ]},
                                },
                            },
                        },
                    }, fh)
                env = dict(
                    os.environ,
                    BSGUI_PORT=str(bsgui_port),
                    BAM_PRINTERS_CONFIG=cfg_p,
                    BAMBU_CLOUD_STATUS=status_p,
                )
                env.pop("PRINTER_GATEWAY", None)

                # Per-printer status / hms / ams-get for secondary P3C
                p_st = subprocess.run([sys.executable, AGENTCTL, "status", "--printer", "Lab P3C"],
                                      capture_output=True, text=True, timeout=15, env=env)
                self.assertEqual(p_st.returncode, 0, p_st.stderr)
                st_d = json.loads(p_st.stdout)
                self.assertEqual(st_d["state"], "RUNNING")
                self.assertEqual(st_d["temperatures"]["nozzle"], 215.0)

                p_hms = subprocess.run([sys.executable, AGENTCTL, "hms", "--printer", "p3c-lab"],
                                       capture_output=True, text=True, timeout=15, env=env)
                self.assertEqual(p_hms.returncode, 0, p_hms.stderr)
                self.assertEqual(json.loads(p_hms.stdout)["count"], 1)

                p_ag = subprocess.run([sys.executable, AGENTCTL, "ams-get", "A5", "--printer", "Lab P3C"],
                                      capture_output=True, text=True, timeout=15, env=env)
                self.assertEqual(p_ag.returncode, 0, p_ag.stderr)
                ag_d = json.loads(p_ag.stdout)
                self.assertEqual(ag_d["slot"], "A5")
                self.assertEqual(ag_d["type"], "PETG")

                # Extended slots & --printer forwarding to bsgui (canonical labels A2, R5, HT2, Ext + ID -> name/model)
                for argv, exp_slot in (
                    (["--dry-run", "load", "A2", "--printer", "Lab P3C"], "A2"),
                    (["--dry-run", "load", "A2", "--printer", "p3c-lab"], "A2"),
                    (["--dry-run", "load", "r5", "--printer", "Lab P3C"], "R5"),
                    (["--dry-run", "unload", "ht2", "--printer", "Lab P3C"], "HT2"),
                    (["--dry-run", "ams-set", "ext", "--colour", "112233", "--printer", "Lab P3C"], "Ext"),
                ):
                    p_act = subprocess.run([sys.executable, AGENTCTL] + argv,
                                           capture_output=True, text=True, timeout=15, env=env)
                    self.assertEqual(p_act.returncode, 0, f"{argv}: {p_act.stdout} {p_act.stderr}")
                    last = bsgui_reqs[-1]
                    self.assertEqual(last["args"]["printer_name"], "Lab P3C")
                    self.assertEqual(last["args"]["printer_model"], "P3C")
                    self.assertEqual(last["args"]["slot"], exp_slot)

                # fleet print start calibration options:
                # 1) Plain print start omits options.calib so printer's saved prefs stay intact
                p_plain = subprocess.run(
                    [sys.executable, AGENTCTL, "fleet", "print", "start", "--printer-id", "p3c-lab", "--port", str(ws_port)],
                    capture_output=True, text=True, timeout=15, env=env,
                )
                self.assertEqual(p_plain.returncode, 0, p_plain.stderr)
                plain_echo = json.loads(p_plain.stdout)["echo"]
                self.assertNotIn("calib", plain_echo["options"])

                # 2) --no-level sends explicit {"bed_leveling": False}
                p_nolev = subprocess.run(
                    [sys.executable, AGENTCTL, "fleet", "print", "start", "--printer-id", "p3c-lab",
                     "--no-level", "--port", str(ws_port)],
                    capture_output=True, text=True, timeout=15, env=env,
                )
                self.assertEqual(p_nolev.returncode, 0, p_nolev.stderr)
                nolev_echo = json.loads(p_nolev.stdout)["echo"]
                self.assertEqual(nolev_echo["options"]["calib"], {"bed_leveling": False})

                # 3) --no-level combined with bed_leveling_mode in --calib returns exit_code 64
                p_conflict = subprocess.run(
                    [sys.executable, AGENTCTL, "fleet", "print", "start", "--printer-id", "p3c-lab",
                     "--no-level", "--calib", '{"bed_leveling_mode":"auto"}', "--port", str(ws_port)],
                    capture_output=True, text=True, timeout=15, env=env,
                )
                self.assertEqual(p_conflict.returncode, 64, p_conflict.stdout)
                conf_d = json.loads(p_conflict.stdout)
                self.assertFalse(conf_d["ok"])
                self.assertIn("Cannot combine --no-level", conf_d["error"])

                # fleet printer calibration GET and POST
                p_cget = subprocess.run(
                    [sys.executable, AGENTCTL, "fleet", "printer", "calibration", "p3c-lab", "--port", str(ws_port)],
                    capture_output=True, text=True, timeout=15, env=env,
                )
                self.assertEqual(p_cget.returncode, 0, p_cget.stderr)
                self.assertEqual(json.loads(p_cget.stdout)["path"], "/api/printers/p3c-lab/calibration")

                p_cset = subprocess.run(
                    [sys.executable, AGENTCTL, "fleet", "printer", "calibration", "p3c-lab",
                     "--config", '{"bed_leveling_mode":"auto"}', "--port", str(ws_port)],
                    capture_output=True, text=True, timeout=15, env=env,
                )
                self.assertEqual(p_cset.returncode, 0, p_cset.stderr)
                cset_d = json.loads(p_cset.stdout)
                self.assertEqual(cset_d["path"], "/api/printers/p3c-lab/calibration")
                self.assertEqual(cset_d["echo"], {"bed_leveling_mode": "auto"})
        finally:
            bsgui_srv.shutdown()
            bsgui_srv.server_close()
            ws_srv.shutdown()
            ws_srv.server_close()


if __name__ == "__main__":
    unittest.main()
