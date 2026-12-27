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

from workspace import assembly  # noqa: E402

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
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
