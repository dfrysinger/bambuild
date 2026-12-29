"""Slice R0 tests: HTTP path policy, Origin/CSRF, upload atomicity, 3D render cap/sem,
thermal fail-closed validation, and slicer settings write validation.
"""
import concurrent.futures
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from workspace import assembly, http_routes, plate_ops, plate_thumbs, printers, server as ws_server  # noqa: E402


def _make_sample_3mf(path, size=10.0):
    verts = [
        (0.0, 0.0, 0.0), (size, 0.0, 0.0), (size, size, 0.0), (0.0, size, 0.0),
        (0.0, 0.0, size), (size, 0.0, size), (size, size, size), (0.0, size, size),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
    ]
    assembly.write_assembly_3mf(
        [{"name": "Cube", "vertices": verts, "triangles": tris, "color_hex": "#3388FF"}],
        path,
        title="SafetyTest",
    )
    return path


class _RecordingHttp:
    def __init__(self):
        self.calls = []

    def request_json(self, method, url, body=None, timeout=15.0):
        self.calls.append((method, url, body))
        return 200, {"ok": True, "target": (body or {}).get("target")}


class SecurityAndSafetyTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = self._td.name
        self._old_env = {
            k: os.environ.get(k)
            for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG")
        }
        os.environ["BAM_WORK_DIR"] = os.path.join(self.td, "work")
        os.environ["BAM_STATE_DIR"] = os.path.join(self.td, "state")
        cfg = os.path.join(self.td, "printers.json")
        with open(cfg, "w", encoding="utf-8") as fh:
            json.dump({"printers": [{"id": "p1s", "name": "P1S", "model": "P1S"}]}, fh)
        os.environ["BAM_PRINTERS_CONFIG"] = cfg

        self.sample_3mf = _make_sample_3mf(os.path.join(self.td, "sample.3mf"))
        self.hub = ws_server.WorkspaceHub(persist_path=os.path.join(self.td, "session.json"))
        self.hub.open_file(self.sample_3mf, world="print")
        handler_cls = http_routes.make_handler(hub=self.hub)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._th.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def _req(self, method, path, body=None, headers=None, raw_bytes=None):
        hdrs = dict(headers or {})
        data = raw_bytes
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.getcode(), resp.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read()
            finally:
                exc.close()

    # ---------- 1. Path Policy & Origin/CSRF ----------

    def test_path_policy_blocks_sensitive_paths_and_allows_temp_and_home_projects(self):
        # fs_list blocks sensitive system & user dirs (including mixed-case on macOS APFS)
        for bad in (
            "/etc", "/etc/passwd", "/ETC/passwd",
            "~/.ssh", "~/.ssh/id_rsa", "~/.SSH/id_rsa",
            "~/.AWS/credentials",
            "~/.config/bambu-printer", "~/.config/BAMBU-PRINTER/cloud-status.json",
        ):
            code, _ = self._req("GET", "/api/fs/list?path=" + urllib.parse.quote(bad, safe=""))
            self.assertEqual(code, 403, f"expected 403 for fs/list path={bad!r}, got {code}")

        # HTTP project-open routes reject sensitive host paths with 403
        for bad in ("/etc/passwd", "~/.ssh/id_rsa", "~/.SSH/id_rsa", "~/.config/BAMBU-PRINTER/cloud-status.json"):
            code1, _ = self._req("POST", "/api/open", body={"file": bad})
            self.assertEqual(code1, 403, f"expected 403 for /api/open file={bad!r}, got {code1}")
            code2, _ = self._req("POST", "/api/projects/open", body={"path": bad})
            self.assertEqual(code2, 403, f"expected 403 for /api/projects/open path={bad!r}, got {code2}")

        # Opening a project does NOT auto-expand validate_host_path to arbitrary directories outside allowed roots
        with self.assertRaises(http_routes.HostPathDeniedError):
            self.hub.validate_host_path("/opt/unauthorized/project.3mf", purpose="read")

        # fs_list allows legitimate temp directory
        code, raw = self._req("GET", "/api/fs/list?path=" + urllib.parse.quote(self.td, safe=""))
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["ok"])

        # /api/project/aux source_path blocks sensitive files (including symlink escape)
        sym_escape = os.path.join(self.td, "escape_passwd")
        os.symlink("/etc/passwd", sym_escape)
        for bad in ("/etc/passwd", "~/.ssh/id_rsa", "~/.config/bambu-printer/cloud-token.json", sym_escape):
            code, _ = self._req("POST", "/api/project/aux", body={
                "path": "Auxiliaries/Docs/leak.txt",
                "source_path": bad,
            })
            self.assertEqual(code, 403, f"expected 403 for /api/project/aux source_path={bad!r}, got {code}")

        # /api/project/aux allows reading a normal temp project file
        ok_note = os.path.join(self.td, "guide.md")
        with open(ok_note, "w", encoding="utf-8") as fh:
            fh.write("# Assembly Guide\n")
        code, raw = self._req("POST", "/api/project/aux", body={
            "path": "Auxiliaries/Docs/guide.md",
            "source_path": ok_note,
        })
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["ok"])

        # /api/see out_path blocks sensitive destinations fail-closed
        for bad in ("/etc/evil.png", "~/.ssh/id_rsa", "~/.config/bambu-printer/cloud-token.json"):
            code, _ = self._req("POST", "/api/see", body={"out_path": bad})
            self.assertEqual(code, 403, f"expected 403 for /api/see out_path={bad!r}, got {code}")

        # /api/export/palette out_path/out_json/out_3mf block sensitive destinations
        for payload in (
            {"out_path": "/etc/evil.json"},
            {"out_json": "~/.ssh/id_rsa"},
            {"out_3mf": "~/.config/bambu-printer/cloud-token.json"},
        ):
            code, _ = self._req("POST", "/api/export/palette", body=payload)
            self.assertEqual(code, 403, f"expected 403 for /api/export/palette {payload!r}, got {code}")

        # /api/export/palette allows normal temp destination
        ok_pal = os.path.join(self.td, "palette.json")
        code, raw = self._req("POST", "/api/export/palette", body={"out_json": ok_pal})
        self.assertEqual(code, 200)
        self.assertTrue(os.path.isfile(ok_pal))

    def test_origin_csrf_blocks_cross_origin_and_allows_loopback_or_cli(self):
        # Cross-origin, cross-port, & cross-scheme POST/PUT/DELETE rejected with 403
        for bad_hdrs in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Origin": "http://localhost:3000"},
            {"Origin": "http://127.0.0.1:9000"},
            {"Origin": f"https://127.0.0.1:{self.port}"},
            {"Origin": "https://myhost:8012", "Host": "myhost:8012"},
            {"Origin": "https://proxy.example.test", "Host": "proxy.example.test"},
            {"Origin": "http://myhost:9000", "Host": "myhost:8012"},
            {"Origin": "http://myhost", "Host": "myhost:8012"},
            {"Origin": "http://proxy.example.test", "Host": "proxy.example.test", "X-Forwarded-Proto": "https"},
            {"Origin": "http://proxy.example.test", "Host": "proxy.example.test", "X-Forwarded-Proto": "ftp"},
        ):
            code, _ = self._req("POST", "/api/state", body={"mode": "print"}, headers=bad_hdrs)
            self.assertEqual(code, 403, f"expected 403 for headers={bad_hdrs!r}, got {code}")
        code, _ = self._req("DELETE", "/api/pins/P999", headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)
        code, _ = self._req("PUT", "/api/state", body={}, headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)

        # Same-origin (host+port), same-port loopback alias, HTTPS reverse proxy (with X-Forwarded-Proto: https), and CLI (no Origin) succeed
        for hdrs in (
            {},
            {"Origin": f"http://127.0.0.1:{self.port}"},
            {"Origin": f"http://localhost:{self.port}"},
            {"Origin": "http://myhost:8012", "Host": "myhost:8012"},
            {"Origin": "https://proxy.example.test", "Host": "proxy.example.test", "X-Forwarded-Proto": "https"},
            {"Origin": "https://proxy.example.test", "X-Forwarded-Host": "proxy.example.test", "X-Forwarded-Proto": "https"},
        ):
            code, raw = self._req("POST", "/api/state", body={"show_seams": True}, headers=hdrs)
            self.assertEqual(code, 200, f"expected 200 for headers={hdrs!r}, got {code}")
            self.assertTrue(json.loads(raw)["ok"])

    def test_assembly_features_http_route_forwards_skip_group(self):
        """R2-codex-6: GET /api/assembly/features parses skip_group query param and forwards it to hub.assembly_features."""
        from unittest import mock

        captured = []

        def _fake_features(part_id=None, hinges_for=None, world=None, plate_id=None, skip_group=False):
            captured.append({"part_id": part_id, "hinges_for": hinges_for, "world": world, "plate_id": plate_id, "skip_group": skip_group})
            return {"ok": True, "hinges": []}

        with mock.patch.object(self.hub, "assembly_features", side_effect=_fake_features):
            c1, _ = self._req("GET", "/api/assembly/features?hinges_for=5")
            c2, _ = self._req("GET", "/api/assembly/features?hinges_for=5&skip_group=1")
            c3, _ = self._req("GET", "/api/assembly/features?hinges_for=5&skip_group=true")
            c4, _ = self._req("GET", "/api/assembly/features?hinges_for=5&skip_group=false")
        self.assertEqual((c1, c2, c3, c4), (200, 200, 200, 200))
        self.assertEqual([c["skip_group"] for c in captured], [False, True, True, False])
        self.assertEqual(captured[1]["hinges_for"], ["5"])

    # ---------- 2. Concurrent Upload Atomicity ----------

    def test_concurrent_same_filename_uploads_do_not_clobber(self):
        f1 = _make_sample_3mf(os.path.join(self.td, "a.3mf"), size=10.0)
        f2 = _make_sample_3mf(os.path.join(self.td, "b.3mf"), size=20.0)
        with open(f1, "rb") as fh1, open(f2, "rb") as fh2:
            b1 = fh1.read()
            b2 = fh2.read()

        def _upload(blob):
            return self._req(
                "POST",
                "/api/upload",
                raw_bytes=blob,
                headers={"Content-Type": "application/octet-stream", "X-Filename": "same_name.3mf"},
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fut1 = pool.submit(_upload, b1)
            fut2 = pool.submit(_upload, b2)
            c1, r1 = fut1.result(timeout=15)
            c2, r2 = fut2.result(timeout=15)

        self.assertEqual(c1, 200)
        self.assertEqual(c2, 200)
        d1, d2 = json.loads(r1), json.loads(r2)
        self.assertTrue(d1["ok"] and d2["ok"])
        up_base = os.path.join(os.environ["BAM_STATE_DIR"], "uploads")
        saved = []
        for root, _, files in os.walk(up_base):
            for fn in files:
                if fn == "same_name.3mf":
                    saved.append(os.path.join(root, fn))
        self.assertEqual(len(saved), 2, f"expected 2 isolated upload files, found {saved}")
        self.assertEqual(sorted(os.path.getsize(p) for p in saved), sorted([len(b1), len(b2)]))

    # ---------- 3. Render 3D Dimension Cap & Semaphore ----------

    def test_render_3d_clamps_dimensions_and_acquires_semaphore(self):
        seen = {}
        sem_acquired = [False]
        orig_render = plate_thumbs.render_3d_view_png

        def _spy_render(asm_data, **kwargs):
            seen["width"] = kwargs.get("width")
            seen["height"] = kwargs.get("height")
            # Verify semaphore is currently held (initial value 2 -> value should be 1)
            sem_acquired[0] = (self.hub._thumb_render_sem._value < 2)
            return orig_render(asm_data, **{**kwargs, "width": 64, "height": 64})

        with mock.patch.object(plate_thumbs, "render_3d_view_png", side_effect=_spy_render):
            code, raw = self._req("GET", "/api/render/3d?world=print&width=99999&height=99999")
            self.assertEqual(code, 200)
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(seen["width"], 2048)
            self.assertEqual(seen["height"], 2048)
            self.assertTrue(sem_acquired[0], "render_3d_view must acquire _thumb_render_sem")

            code2, _ = self._req("GET", "/api/render/3d?world=print&width=1&height=1")
            self.assertEqual(code2, 200)
            self.assertEqual(seen["width"], 64)
            self.assertEqual(seen["height"], 64)

    # ---------- 4. Thermal Fail-Closed Validation ----------

    def test_thermal_controls_reject_negative_and_non_finite_targets(self):
        http = _RecordingHttp()
        h2d = {
            **printers.default_printer_config(),
            "id": "h2d",
            "model": "H2D",
            "capabilities": printers.printer_capabilities_for_model("H2D"),
        }
        pm = printers.PrinterManager(
            printers=[h2d],
            ams_cache_path=os.path.join(self.td, "ams.json"),
            http_client=http,
        )

        with self.assertRaises(ValueError):
            pm.set_bed_temp(h2d, -10)
        with self.assertRaises(ValueError):
            pm.set_bed_temp(h2d, -0.1)
        with self.assertRaises(ValueError):
            pm.set_nozzle_temp(h2d, -5)
        with self.assertRaises(ValueError):
            pm.set_chamber_temp(h2d, -1)
        with self.assertRaises(ValueError):
            pm.set_bed_temp(h2d, float("nan"))
        with self.assertRaises(ValueError):
            pm.set_nozzle_temp(h2d, True)
        with self.assertRaises(ValueError):
            pm.set_bed_temp(h2d, False)
        self.assertEqual(http.calls, [], "rejected thermal targets must NEVER send HTTP requests to printer")

        # 0 turns heaters OFF cleanly
        self.assertEqual(pm.set_bed_temp(h2d, 0)["target"], 0)
        self.assertEqual(pm.set_nozzle_temp(h2d, 0)["target"], 0)
        self.assertEqual(pm.set_chamber_temp(h2d, 0)["target"], 0)

    def test_write_path_policy_blocks_home_dotfiles_and_launchagents(self):
        home = os.path.expanduser("~")
        for bad_write in (
            os.path.join(home, ".zshrc"),
            os.path.join(home, "Library", "LaunchAgents", "com.evil.plist"),
            os.path.join(home, ".bambuild", "printers.json"),
            os.path.join(home, ".config", "something.json"),
        ):
            with self.assertRaises(http_routes.HostPathDeniedError, msg=f"write should be denied for {bad_write}"):
                http_routes.validate_host_path(bad_write, purpose="write")
        # Temp writes remain allowed
        tmp_ok = http_routes.validate_host_path(os.path.join(tempfile.gettempdir(), "out.png"), purpose="write")
        self.assertTrue(tmp_ok.endswith("out.png"))

        # Even when $HOME itself lives under /tmp (CI / isolated sandboxes), $HOME denylists take precedence
        tmp_home = os.path.join(self.td, "fake_home")
        os.makedirs(tmp_home, exist_ok=True)
        with mock.patch.dict(os.environ, {"HOME": tmp_home}):
            for bad_write in (
                os.path.join(tmp_home, ".zshrc"),
                os.path.join(tmp_home, ".env"),
                os.path.join(tmp_home, "Library", "LaunchAgents", "com.evil.plist"),
                os.path.join(tmp_home, ".bambuild", "printers.json"),
                os.path.join(tmp_home, ".config", "something.json"),
            ):
                with self.assertRaises(http_routes.HostPathDeniedError, msg=f"tmp HOME write should be denied for {bad_write}"):
                    http_routes.validate_host_path(bad_write, purpose="write")
            ok_proj = http_routes.validate_host_path(os.path.join(tmp_home, "model.3mf"), purpose="write")
            self.assertTrue(ok_proj.endswith("model.3mf"))

    # ---------- 5. Slicer Settings Write Validation ----------

    def test_update_slicer_settings_rejects_structural_machine_bed_and_unsafe_temps(self):
        sess = plate_ops.PlateWorkingSession(self.sample_3mf)

        # Structural metadata keys rejected on object/plate/part scope
        for bad_key in ("matrix", "extruder", "bam_hidden", "name", "source_file"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for object key {bad_key!r}"):
                sess.update_slicer_settings({bad_key: "1"}, scope="object", object_id="1", defer_disk=False)

        # Protected hardware/machine keys rejected (full shared PROTECTED_HARDWARE_KEYS SSOT)
        for bad_key in (
            "printer_model", "model_id", "bed_model", "printer_structure",
            "printable_area", "printable_height", "bed_exclude_area",
            "extruder_offset", "extruder_printable_area", "extruder_variant_list",
            "ams_nozzle_idx", "default_filament_profile",
            "bottom_texture_rect", "default_wipe_tower_pos", "best_object_pos",
        ):
            with self.assertRaises(ValueError, msg=f"expected ValueError for protected key {bad_key!r}"):
                sess.update_slicer_settings({bad_key: "tampered"}, scope="project", defer_disk=False)

        # Invalid curr_bed_type rejected; canonical BED_TYPES accepted
        with self.assertRaises(ValueError):
            sess.update_slicer_settings({"curr_bed_type": "Bogus Plate"}, scope="project", defer_disk=False)
        ok_bed = sess.update_slicer_settings({"curr_bed_type": "High Temp Plate"}, scope="project", defer_disk=False)
        self.assertTrue(ok_bed["ok"])

        # Unsafe thermal settings rejected
        for bad_temps in (
            {"nozzle_temperature": ["999"]},
            {"nozzle_temperature": ["-5"]},
            {"nozzle_temperature_initial_layer": "400"},
            {"textured_plate_temp": ["200"]},
            {"bed_temperature": "-1"},
            {"chamber_temperature": ["150"]},
            {"nozzle_temperature": ["not-a-number"]},
        ):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad_temps!r}"):
                sess.update_slicer_settings(bad_temps, scope="project", defer_disk=False)

        # Valid thermal settings accepted
        ok_t = sess.update_slicer_settings(
            {"nozzle_temperature": ["220"], "textured_plate_temp": ["60"], "chamber_temperature": ["45"]},
            scope="project",
            defer_disk=False,
        )
        self.assertTrue(ok_t["ok"])

    # ---------- 6. Slice F4: Printer Setup API, Secret Hygiene, Busy Delete Guard & Installer ----------

    def test_printers_models_endpoint_returns_all_16_bambu_models(self):
        code, raw = self._req("GET", "/api/printers/models")
        self.assertEqual(code, 200)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        models = data["models"]
        self.assertEqual(len(models), 16)
        by_id = {m["id"]: m for m in models}
        for req_id in ("P3C", "A1_MINI", "H2D", "H3C", "P1S", "X1C"):
            self.assertIn(req_id, by_id)
        self.assertEqual(by_id["P3C"]["bed_mm"], [256.0, 256.0])
        self.assertEqual(by_id["P3C"]["max_z_mm"], 260.0)
        self.assertEqual(by_id["P3C"]["nozzle_count"], 7)
        self.assertEqual(by_id["P3C"]["camera_protocol"], "rtsps")
        self.assertEqual(by_id["A1_MINI"]["bed_mm"], [180.0, 180.0])

    def test_post_printer_persists_0600_derives_specs_and_never_leaks_access_code(self):
        # Cross-origin POST /api/printers must be rejected by CSRF Origin guard
        csrf_code, _ = self._req(
            "POST",
            "/api/printers",
            body={"name": "Evil P3C", "model": "P3C"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(csrf_code, 403)

        secret_code = "12345678"
        code, raw = self._req(
            "POST",
            "/api/printers",
            body={
                "name": "Workshop P3C",
                "model": "P3C",
                "ip": "192.168.1.50",
                "serial": "03919A000000001",
                "access_code": secret_code,
            },
        )
        self.assertEqual(code, 201, raw.decode("utf-8", "replace"))
        self.assertNotIn(secret_code.encode("ascii"), raw)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        pr = data["printer"]
        self.assertEqual(pr["id"], "workshop-p3c")
        self.assertEqual(pr["model"], "P3C")
        self.assertEqual(pr["bed_mm"], [256.0, 256.0])
        self.assertEqual(pr["max_z_mm"], 260.0)
        self.assertEqual(pr["camera_protocol"], "rtsps")
        self.assertTrue(pr["has_access_code"])
        self.assertNotIn("access_code", pr)

        # Persisted printers.json must be chmod 0o600
        cfg_path = self.hub.printer_mgr.config_path
        mode = os.stat(cfg_path).st_mode & 0o777
        self.assertEqual(mode, 0o600, f"expected 0o600 permissions on {cfg_path}, got {oct(mode)}")

        # Secret must NEVER appear in GET /api/printers, /api/printers/overview, or /api/state
        for ep in ("/api/printers", "/api/printers/overview", "/api/state"):
            ec, eraw = self._req("GET", ep)
            self.assertEqual(ec, 200)
            self.assertNotIn(secret_code.encode("ascii"), eraw, f"access_code leaked in {ep}")
            self.assertNotIn(b"access_code\"", eraw.replace(b"has_access_code\"", b""), f"access_code key leaked in {ep}")

        # Invalid model / bad IP rejected with 400
        bad_m_code, _ = self._req("POST", "/api/printers", body={"name": "Bad", "model": "NONEXISTENT_MODEL"})
        self.assertEqual(bad_m_code, 400)
        bad_ip_code, _ = self._req("POST", "/api/printers", body={"name": "BadIP", "model": "P1S", "ip": "192.168.1.1 bad"})
        self.assertEqual(bad_ip_code, 400)

    def test_delete_printer_removes_idle_and_returns_409_when_busy_or_printing(self):
        # Add an idle printer and verify DELETE removes it cleanly
        c_add, raw_add = self._req("POST", "/api/printers", body={"name": "Spare A1 mini", "model": "A1_MINI"})
        self.assertEqual(c_add, 201)
        pid = json.loads(raw_add)["printer"]["id"]

        # Simulate printer actively printing via orchestrator active job -> MUST return 409!
        with self.hub.orchestrator.lock:
            self.hub.orchestrator.jobs[pid] = {"id": "job-1", "printer_id": pid, "state": "printing"}
        try:
            c_busy_job, raw_busy_job = self._req("DELETE", f"/api/printers/{pid}")
            self.assertEqual(c_busy_job, 409, raw_busy_job.decode("utf-8", "replace"))
            self.assertIn(pid, self.hub.printer_mgr.by_id)
        finally:
            with self.hub.orchestrator.lock:
                self.hub.orchestrator.jobs.pop(pid, None)

        # Simulate printer actively printing via live printer status -> MUST also return 409!
        with mock.patch.object(
            self.hub.printer_mgr,
            "get_status",
            return_value={"connected": True, "state": "RUNNING", "busy": True},
        ):
            c_busy_st, raw_busy_st = self._req("DELETE", f"/api/printers/{pid}")
            self.assertEqual(c_busy_st, 409, raw_busy_st.decode("utf-8", "replace"))
            self.assertIn(pid, self.hub.printer_mgr.by_id)

        # Idle printer deletes cleanly (200) and disappears from config
        with mock.patch.object(
            self.hub.printer_mgr,
            "get_status",
            return_value={"connected": False, "state": "OFFLINE", "busy": False},
        ):
            c_del, raw_del = self._req("DELETE", f"/api/printers/{pid}")
            self.assertEqual(c_del, 200, raw_del.decode("utf-8", "replace"))
            self.assertTrue(json.loads(raw_del)["ok"])
            self.assertNotIn(pid, self.hub.printer_mgr.by_id)

        # Deleting unknown printer returns 404
        c_404, _ = self._req("DELETE", f"/api/printers/{pid}")
        self.assertEqual(c_404, 404)

    def test_install_script_syntax_and_dry_run(self):
        import shutil
        import subprocess

        bash_bin = shutil.which("bash")
        if not bash_bin:
            self.skipTest("bash not available")
        script = os.path.join(REPO_ROOT, "scripts", "install.sh")
        self.assertTrue(os.path.isfile(script))
        r_chk = subprocess.run([bash_bin, "-n", script], capture_output=True, text=True)
        self.assertEqual(r_chk.returncode, 0, r_chk.stderr)

        r_dry = subprocess.run(
            [bash_bin, script, "--dry-run", "--venv", os.path.join(self.td, "venv")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertIn("http://127.0.0.1:8012", r_dry.stdout)
        self.assertIn("+ Add Printer", r_dry.stdout)


if __name__ == "__main__":
    unittest.main()
