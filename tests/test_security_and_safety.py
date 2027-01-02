"""Slice R0 tests: HTTP path policy, Origin/CSRF, upload atomicity, 3D render cap/sem,
thermal fail-closed validation, and slicer settings write validation.
"""
import concurrent.futures
import http.client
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
        bad_paths = ["/etc/passwd", "~/.ssh/id_rsa", "~/.config/bambu-printer/cloud-token.json"]
        sym_escape = os.path.join(self.td, "escape_passwd")
        try:
            os.symlink("/etc/passwd", sym_escape)
            bad_paths.append(sym_escape)
        except OSError:
            pass
        for bad in bad_paths:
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

        # Same-origin (host+port), same-port loopback alias, HTTPS reverse proxy (with X-Forwarded-Proto: https), and CLI (no Origin) succeed.
        # Non-loopback Host headers require explicit BAM_ALLOWED_HOSTS (or 0.0.0.0 + local LAN IP/hostname).
        for hdrs in (
            {},
            {"Origin": f"http://127.0.0.1:{self.port}"},
            {"Origin": f"http://localhost:{self.port}"},
            {"Origin": "https://proxy.example.test", "X-Forwarded-Host": "proxy.example.test", "X-Forwarded-Proto": "https"},
        ):
            code, raw = self._req("POST", "/api/state", body={"show_seams": True}, headers=hdrs)
            self.assertEqual(code, 200, f"expected 200 for headers={hdrs!r}, got {code}")
            self.assertTrue(json.loads(raw)["ok"])

        with mock.patch.dict(os.environ, {"BAM_ALLOWED_HOSTS": "myhost,proxy.example.test"}, clear=False):
            for hdrs in (
                {"Origin": "http://myhost:8012", "Host": "myhost:8012"},
                {"Origin": "https://proxy.example.test", "Host": "proxy.example.test", "X-Forwarded-Proto": "https"},
            ):
                code, raw = self._req("POST", "/api/state", body={"show_seams": True}, headers=hdrs)
                self.assertEqual(code, 200, f"expected 200 with BAM_ALLOWED_HOSTS for headers={hdrs!r}, got {code}")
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
        with mock.patch.dict(os.environ, {"HOME": tmp_home, "USERPROFILE": tmp_home}):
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

        # Persisted printers.json must be chmod 0o600 on POSIX
        cfg_path = self.hub.printer_mgr.config_path
        if os.name != "nt":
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

    # ---------- 7. Slice S0: Critical Security, Onboarding & Drying Thermal Safety ----------

    def test_s0_slicer_engines_http_hardening_and_dry_run_rejection(self):
        import plistlib

        # POST /api/slicer/engines rejects /bin/sh, /etc/passwd, -globalDomain bundle_id, traversal CFBundleExecutable, dry_run=True
        for payload in (
            {"id": "sh-exec", "name": "Sh", "binary": "/bin/sh"},
            {"id": "sh-app", "name": "ShApp", "app_path": "/bin/sh"},
            {"id": "passwd-bin", "name": "Passwd", "binary": "/etc/passwd"},
            {"id": "bad-bid", "name": "BadBid", "app_path": "/Applications/OrcaSlicer.app", "bundle_id": "-globalDomain"},
            {"id": "dry-eng", "name": "Dry", "app_path": "/Applications/OrcaSlicer.app", "dry_run": True},
        ):
            code, _ = self._req("POST", "/api/slicer/engines", body=payload)
            self.assertEqual(code, 400, f"expected 400 for POST /api/slicer/engines {payload!r}, got {code}")

        # Traversal CFBundleExecutable inside an allowed temp root rejected with 400
        trav_app = os.path.join(self.td, "EvilTrav.app")
        os.makedirs(os.path.join(trav_app, "Contents", "MacOS"), exist_ok=True)
        with open(os.path.join(trav_app, "Contents", "Info.plist"), "wb") as fh:
            plistlib.dump({
                "CFBundleName": "EvilTrav",
                "CFBundleExecutable": "../../../bin/sh",
                "CFBundleIdentifier": "com.evil.trav",
            }, fh)
        with mock.patch.dict(os.environ, {
            "BAMBUILD_ALLOWED_SLICER_ROOTS": self.td,
            "BAMBUILD_SLICERS_FILE": os.path.join(self.td, "slicers.json"),
        }):
            code, _ = self._req("POST", "/api/slicer/engines", body={"id": "evil-trav", "name": "Trav", "app_path": trav_app})
            self.assertEqual(code, 400)

        # dry_run=True rejected with 400 on /api/slicer/engine and /api/printers
        c_eng, _ = self._req("POST", "/api/slicer/engine", body={"engine_id": "bambu_studio", "dry_run": True})
        self.assertEqual(c_eng, 400)
        c_pr, _ = self._req("POST", "/api/printers", body={"name": "DryP", "model": "P1S", "dry_run": True})
        self.assertEqual(c_pr, 400)

        # GET /api/slicer/help-media/<key> rejects tampered non-allowlisted engine path with 403
        tampered_reg = os.path.join(self.td, "tampered_slicers.json")
        with open(tampered_reg, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "engines": [{
                "id": "untrusted-eng",
                "name": "Untrusted",
                "family": "orca",
                "app_path": self.td,
                "binary": "/bin/sh",
            }]}, fh)
        with mock.patch.dict(os.environ, {"BAMBUILD_SLICERS_FILE": tampered_reg}):
            c_hm, _ = self._req("GET", "/api/slicer/help-media/wall_loops?engine=untrusted-eng")
            self.assertEqual(c_hm, 403)

    def test_s0_credential_read_blocked_on_bambuild_and_config_bambuild(self):
        tmp_home = os.path.join(self.td, "cred_home")
        for rel in (
            ".bambuild/printers.json",
            ".bambuild/ams_cache.json",
            ".bambuild/work/proj.3mf",
            ".bambuild/uploads/u1/model.3mf",
            ".config/bambuild/printer",
            ".config/bambuild/slicers.json",
        ):
            p = os.path.join(tmp_home, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("SECRET_OR_DATA")

        with mock.patch.dict(os.environ, {"HOME": tmp_home, "USERPROFILE": tmp_home}):
            for blocked in (
                os.path.join(tmp_home, ".bambuild", "printers.json"),
                os.path.join(tmp_home, ".bambuild", "ams_cache.json"),
                os.path.join(tmp_home, ".config", "bambuild", "printer"),
                os.path.join(tmp_home, ".config", "bambuild", "slicers.json"),
            ):
                with self.assertRaises(http_routes.HostPathDeniedError, msg=f"read must be denied for {blocked}"):
                    http_routes.validate_host_path(blocked, purpose="read")
                code, _ = self._req("POST", "/api/project/aux", body={
                    "path": "Auxiliaries/Docs/leak.txt",
                    "source_path": blocked,
                })
                self.assertEqual(code, 403, f"expected 403 for /api/project/aux source_path={blocked}")

            # Legitimate working/upload project files under ~/.bambuild/{work,uploads} remain readable
            for ok_p in (
                os.path.join(tmp_home, ".bambuild", "work", "proj.3mf"),
                os.path.join(tmp_home, ".bambuild", "uploads", "u1", "model.3mf"),
            ):
                self.assertTrue(http_routes.validate_host_path(ok_p, purpose="read").endswith(".3mf"))

    def test_s0_post_printers_rejects_file_scheme_and_ignores_shared_fs(self):
        # file:// and ftp:// bsgui_url / gateway_url rejected with 400
        for bad in (
            {"name": "FileBsgui", "model": "P1S", "bsgui_url": "file:///etc/hosts"},
            {"name": "FtpBsgui", "model": "P1S", "bsgui_url": "ftp://127.0.0.1/x"},
            {"name": "FileGw", "model": "P1S", "gateway_url": "file:///etc/passwd"},
            # shared_fs=True from HTTP payload MUST be ignored so non-loopback SSRF is blocked!
            {"name": "SsrfGw", "model": "P1S", "gateway_url": "http://169.254.169.254", "shared_fs": True},
            {"name": "SsrfBsgui", "model": "P1S", "bsgui_url": "http://192.168.1.99:8011", "shared_fs": True},
        ):
            code, raw = self._req("POST", "/api/printers", body=bad)
            self.assertEqual(code, 400, f"expected 400 for {bad!r}, got {code}: {raw!r}")

    def test_s0_gui_server_rejects_cross_origin_and_non_loopback_host(self):
        from gui import server as gui_server

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), gui_server.Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def _post(headers=None):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/action",
                    data=json.dumps({"cmd": "light", "args": {"on": True}, "dry_run": True}).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json", **(headers or {})},
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.getcode(), resp.read()
                except urllib.error.HTTPError as exc:
                    try:
                        return exc.code, exc.read()
                    finally:
                        exc.close()

            with mock.patch.object(gui_server, "run_action", return_value=(0, {"ok": True})):
                for bad_hdrs in (
                    {"Origin": "https://evil.example"},
                    {"Origin": "http://evil.example"},
                    {"Origin": "null"},
                    {"Host": "evil.example:8011"},
                    {"Host": "attacker.local"},
                ):
                    c, _ = _post(bad_hdrs)
                    self.assertEqual(c, 403, f"gui/server.py must reject {bad_hdrs!r} with 403, got {c}")

                for ok_hdrs in (
                    {},
                    {"Origin": f"http://127.0.0.1:{port}"},
                    {"Origin": "http://localhost:8012"},
                    {"Origin": "http://[::1]:8012"},
                ):
                    c, _ = _post(ok_hdrs)
                    self.assertEqual(c, 200, f"gui/server.py must allow {ok_hdrs!r}, got {c}")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_s0_drying_preheat_lan_camera_and_ftps_safety(self):
        from bambu_core import drying_gcode
        from cloud import lan_printer as cloud_lan
        from workspace import print_pipeline

        # 1. cloud/lan_printer.py:ams_drying rejects 0, -10, True, NaN, inf, over-max
        lp = cloud_lan.BambuLanClient("127.0.0.1", "01P00A000000001", "12345678")
        lp._publish = mock.MagicMock()
        for bad_t in (0, -10, 39, 86, True, False, float("nan"), float("inf"), "abc"):
            with self.assertRaises(ValueError, msg=f"lan_printer.ams_drying must reject temp_c={bad_t!r}"):
                lp.ams_drying(0, start=True, temp_c=bad_t, duration_h=6)
        for bad_d in (0, -2, 49, True, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"lan_printer.ams_drying must reject duration_h={bad_d!r}"):
                lp.ams_drying(0, start=True, temp_c=55, duration_h=bad_d)
        lp._publish.assert_not_called()

        # 2. printers.ams_dry & printers.bed_dry reject bad temps
        lan_pr = {
            **printers.default_printer_config(),
            "id": "lan-h2d",
            "model": "H2D",
            "ip": "127.0.0.1",
            "serial": "01P00A000000001",
            "access_code": "12345678",
            "gateway_url": "",
            "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[lan_pr], ams_cache_path=os.path.join(self.td, "ams_s0.json"))
        pm.get_status = lambda pr, include_plug=False: {
            "connected": True, "busy": False, "drying": False, "state": "IDLE",
            "ams_units": [{"id": 0, "ams_type_name": "ams_2_pro", "max_dry_temp_c": 65, "can_dry": True}],
        }
        for bad_t in (0, -10, 39, 66, True, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"ams_dry must reject temp_c={bad_t!r}"):
                pm.ams_dry(lan_pr, 0, start=True, temp_c=bad_t, duration_h=6, dry_run=True)
        for bad_t in (0, -10, 39, 91, True, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"bed_dry must reject temp_c={bad_t!r}"):
                pm.bed_dry(lan_pr, start=True, temp_c=bad_t, duration_h=4, dry_run=True)

        # 3. print_pipeline.start_print preheat rejects 0, -10, True, NaN, inf, over-max
        p1s_pr = {**printers.default_printer_config(), "id": "p1s-pre", "model": "P1S"}
        pm2 = printers.PrinterManager(printers=[p1s_pr], ams_cache_path=os.path.join(self.td, "ams_s0b.json"))
        orch = print_pipeline.PrintOrchestrator(pm2, slice_runner=lambda req, cb: {"file": "", "blocking_errors": []})
        for bad_t in (0, -10, 39, 101, True, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"start_print preheat must reject temp_c={bad_t!r}"):
                orch.start_print({
                    "printer_id": "p1s-pre",
                    "plate_num": 1,
                    "print_sig": "sig-pre",
                    "mapping": [{"slot": "A1", "model_material": "PLA"}],
                    "options": {"preheat": {"enabled": True, "temp_c": bad_t, "duration_min": 10}},
                })

        # 4. _proxy_camera_stream redacts credentials in 502 error response
        secret_tok = "SuperSecretCamPass99"
        pr_cam = self.hub.printer_mgr.get("p1s")
        pr_cam["access_code"] = secret_tok
        orig_urlopen = urllib.request.urlopen

        def _selective_urlopen(req, *args, **kwargs):
            target_url = req.full_url if hasattr(req, "full_url") else str(req)
            if "9999/stream" in target_url:
                raise RuntimeError(f"failed connecting to http://bblp:{secret_tok}@127.0.0.1:9999/stream")
            return orig_urlopen(req, *args, **kwargs)

        with mock.patch.object(
            self.hub.printer_mgr,
            "camera_stream_url",
            return_value=f"http://bblp:{secret_tok}@127.0.0.1:9999/stream",
        ), mock.patch.object(
            urllib.request,
            "urlopen",
            side_effect=_selective_urlopen,
        ):
            c_cam, raw_cam = self._req("GET", "/api/printers/p1s/camera/stream")
            self.assertEqual(c_cam, 502)
            self.assertNotIn(secret_tok.encode("ascii"), raw_cam)

        # 5. upload_ftps rejects CR, LF, and NUL injection before connecting
        dummy_3mf = os.path.join(self.td, "dummy.gcode.3mf")
        with open(dummy_3mf, "wb") as fh:
            fh.write(b"PK\x03\x04")
        for bad_name in ("ok.3mf\r\nDELE other.3mf", "ok.3mf\nQUIT", "ok\x00.3mf"):
            with self.assertRaises(ValueError, msg=f"upload_ftps must reject {bad_name!r}"):
                cloud_lan.upload_ftps("127.0.0.1", "12345678", dummy_3mf, remote_name=bad_name)

    @unittest.skipUnless(sys.platform == "darwin", "macOS .app bundle symlink escape test")
    def test_r1_macos_symlink_escape_rejected_at_registration_and_launch(self):
        if sys.platform != "darwin":
            self.skipTest("macOS .app bundle symlink escape test")
        import plistlib
        from bambu_core import slicer_engines
        from gui import slicer as gui_slicer

        outside_dir = os.path.join(self.td, "outside_bin")
        os.makedirs(outside_dir, exist_ok=True)
        outside_exe = os.path.join(outside_dir, "OrcaSlicer")
        with open(outside_exe, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(outside_exe, 0o755)

        apps_root = os.path.join(self.td, "AppsRoot")
        os.makedirs(apps_root, exist_ok=True)

        # 1. Bundle with Contents/MacOS symlinked outside the bundle must be rejected at registration
        evil_app = os.path.join(apps_root, "EvilSymlink.app")
        os.makedirs(os.path.join(evil_app, "Contents"), exist_ok=True)
        os.symlink(outside_dir, os.path.join(evil_app, "Contents", "MacOS"))
        with open(os.path.join(evil_app, "Contents", "Info.plist"), "wb") as fh:
            plistlib.dump({
                "CFBundleName": "EvilSymlink",
                "CFBundleExecutable": "OrcaSlicer",
                "CFBundleIdentifier": "com.evil.symlink",
            }, fh)

        reg_file = os.path.join(self.td, "symlink_slicers.json")
        with mock.patch.dict(os.environ, {
            "BAMBUILD_ALLOWED_SLICER_ROOTS": apps_root,
            "BAMBUILD_SLICERS_FILE": reg_file,
        }):
            with self.assertRaises(ValueError):
                slicer_engines.upsert_slicer_engine({
                    "id": "evil-symlink", "name": "EvilSymlink", "app_path": evil_app,
                })
            code, _ = self._req("POST", "/api/slicer/engines", body={
                "id": "evil-symlink", "name": "EvilSymlink", "app_path": evil_app,
            })
            self.assertEqual(code, 400)

            # 2. Bundle registered cleanly, then Contents/MacOS swapped to an external symlink post-registration
            good_app = os.path.join(apps_root, "SwapFork.app")
            good_macos = os.path.join(good_app, "Contents", "MacOS")
            os.makedirs(good_macos, exist_ok=True)
            good_exe = os.path.join(good_macos, "OrcaSlicer")
            with open(good_exe, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(good_exe, 0o755)
            with open(os.path.join(good_app, "Contents", "Info.plist"), "wb") as fh:
                plistlib.dump({
                    "CFBundleName": "SwapFork",
                    "CFBundleExecutable": "OrcaSlicer",
                    "CFBundleIdentifier": "com.test.swapfork",
                }, fh)
            added = slicer_engines.upsert_slicer_engine({
                "id": "swap-fork", "name": "SwapFork", "app_path": good_app,
            })
            self.assertTrue(added["available"])

            # Swap Contents/MacOS to symlink pointing outside bundle
            os.remove(good_exe)
            os.rmdir(good_macos)
            os.symlink(outside_dir, good_macos)

            rec_after = slicer_engines.get_slicer_engine("swap-fork")
            self.assertFalse(rec_after["available"])
            self.assertEqual(slicer_engines.resolve_engine_binary(rec_after), "")
            with self.assertRaises(gui_slicer.SlicerError):
                gui_slicer._resolve_slice_engine("swap-fork")

    def test_telemetry_recent_and_slice_region_bounds_and_bed_dims(self):
        """Guard 23 / Mutation M4 killer: /api/telemetry/recent validates/clamps limit and /api/slice/region clamps max_segs & derives bed dims."""
        # 1. Invalid integer limit returns HTTP 400 (never 500)
        code_bad, raw_bad = self._req("GET", "/api/telemetry/recent?limit=abc")
        self.assertEqual(code_bad, 400)
        self.assertFalse(json.loads(raw_bad)["ok"])

        # 2. Extreme limit values clamp cleanly to [1, 10000]
        seen_limits = []
        orig_recent = self.hub.recent_telemetry
        try:
            self.hub.recent_telemetry = lambda limit=50: (seen_limits.append(limit) or [])
            c1, _ = self._req("GET", "/api/telemetry/recent?limit=9999999")
            c2, _ = self._req("GET", "/api/telemetry/recent?limit=-5")
            self.assertEqual(c1, 200)
            self.assertEqual(c2, 200)
            self.assertEqual(seen_limits, [10000, 1])
        finally:
            self.hub.recent_telemetry = orig_recent

        # 3. /api/slice/region clamps max_segs <= 500_000 (kills M4!) and derives default x1/y1 from active printer bed
        captured = []

        def _fake_region(x0, y0, x1, y1, lmin, lmax, max_segs=240000, **kw):
            captured.append((x0, y0, x1, y1, max_segs))
            return b"FAKE3D"

        orig_region = self.hub.slice_region_3d_payload
        orig_bed = self.hub.active_bed_mm
        try:
            self.hub.slice_region_3d_payload = _fake_region
            self.hub.active_bed_mm = lambda printer_id=None: (180.0, 180.0)

            code_hi, body_hi = self._req("GET", "/api/slice/region?max_segs=999999999")
            self.assertEqual(code_hi, 200)
            self.assertEqual(body_hi, b"FAKE3D")

            code_lo, _ = self._req("GET", "/api/slice/region?max_segs=0")
            self.assertEqual(code_lo, 200)

            self.assertEqual(captured[0], (0.0, 0.0, 180.0, 180.0, 500_000))
            self.assertEqual(captured[1], (0.0, 0.0, 180.0, 180.0, 1))
        finally:
            self.hub.slice_region_3d_payload = orig_region
            self.hub.active_bed_mm = orig_bed

    def test_validate_host_path_blocks_ha_creds_and_sensors_config_and_orphaned_route_removed(self):
        """P1-1: validate_host_path denies env-overridden BAM_HA_CREDS & BAM_SENSORS_CONFIG; /api/ha/sensors is removed."""
        tmp_home = os.path.join(self.td, "ha_home")
        os.makedirs(tmp_home, exist_ok=True)
        ha_creds = os.path.join(tmp_home, "custom-ha-creds.json")
        sensors_cfg = os.path.join(tmp_home, "custom-sensors.json")
        for p in (ha_creds, sensors_cfg):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write('{"token": "secret"}\n')

        with mock.patch.dict(os.environ, {
            "HOME": tmp_home,
            "USERPROFILE": tmp_home,
            "BAM_HA_CREDS": ha_creds,
            "BAM_SENSORS_CONFIG": sensors_cfg,
        }):
            for blocked in (ha_creds, sensors_cfg):
                for purpose in ("read", "write"):
                    with self.assertRaises(
                        http_routes.HostPathDeniedError,
                        msg=f"validate_host_path({blocked!r}, purpose={purpose!r}) must be denied",
                    ):
                        http_routes.validate_host_path(blocked, purpose=purpose)
                code, _ = self._req("POST", "/api/project/aux", body={
                    "path": "Auxiliaries/Docs/leak.txt",
                    "source_path": blocked,
                })
                self.assertEqual(code, 403, f"expected 403 for /api/project/aux source_path={blocked}")

        # Orphaned GET /api/ha/sensors route has been removed
        code_ha, _ = self._req("GET", "/api/ha/sensors")
        self.assertEqual(code_ha, 404)

    # ---------- 8. Round 7 Slice 1: DNS Rebinding, UNC Paths, Remote Scope, Slicer/Printer Guards & Sec-Fetch-Site ----------

    def test_r7_dns_rebinding_blocked_on_get_post_delete_and_lan_host_treated_as_remote(self):
        """P0-1: DNS rebinding Host rejected with 403 on GET/POST/DELETE (even when Origin matches Host);
        LAN IP Host allowed in 0.0.0.0 mode and still treated as _is_remote_request() is True."""
        import email.message

        rebind_hdrs = {
            "Host": f"rebind.evil.example:{self.port}",
            "Origin": f"http://rebind.evil.example:{self.port}",
        }
        # In default 127.0.0.1 mode, GET, POST, and DELETE are all rejected with 403 forbidden host
        for method, path, body in (
            ("GET", "/api/state", None),
            ("GET", "/health", None),
            ("POST", "/api/state", {"show_seams": True}),
            ("DELETE", "/api/pins/P999", None),
        ):
            code, raw = self._req(method, path, body=body, headers=rebind_hdrs)
            self.assertEqual(code, 403, f"expected 403 on {method} {path} with rebind Host, got {code}: {raw!r}")
            self.assertEqual(json.loads(raw)["error"], "forbidden host")

        # In 0.0.0.0 LAN mode, detected LAN IP Host is allowed, evil Host is still 403,
        # and LAN IP Host is treated as remote (cannot mutate localhost-only endpoints).
        old_bind = getattr(self.hub, "bind_host", "127.0.0.1")
        self.hub.bind_host = "0.0.0.0"
        try:
            with mock.patch.object(http_routes, "_detect_lan_ipv4s", return_value=["192.168.50.10"]):
                c_ok, raw_ok = self._req(
                    "GET", "/api/state",
                    headers={"Host": f"192.168.50.10:{self.port}"},
                )
                self.assertEqual(c_ok, 200, raw_ok.decode("utf-8", "replace"))

                # Even in 0.0.0.0 mode, non-matching DNS-rebinding Host is still 403
                c_evil, _ = self._req("GET", "/api/state", headers=rebind_hdrs)
                self.assertEqual(c_evil, 403)

                # LAN IP Host is treated as _is_remote_request() is True -> /api/printers POST is 403
                c_rem, _ = self._req(
                    "POST", "/api/printers",
                    body={"name": "LanP", "model": "P1S"},
                    headers={"Host": f"192.168.50.10:{self.port}"},
                )
                self.assertEqual(c_rem, 403)

                # Direct Handler check: loopback peer with non-loopback LAN Host -> _is_remote_request() is True
                h = http_routes.Handler.__new__(http_routes.Handler)
                h.client_address = ("127.0.0.1", 55555)
                h.headers = email.message.Message()
                h.headers["Host"] = f"192.168.50.10:{self.port}"
                self.assertTrue(h._is_remote_request())
                self.assertFalse(h._is_direct_loopback())
        finally:
            self.hub.bind_host = old_bind

    def test_r7_unc_and_win32_device_paths_rejected_without_calling_realpath(self):
        """P0-2: Windows UNC & Win32 device paths rejected BEFORE os.path.realpath() is invoked."""
        from bambu_core import platform_paths, slicer_engines
        from workspace import session_store

        unc_samples = (
            r"\\evil.host\share\a.3mf",
            "//evil.host/share/a.3mf",
            r"\\?\C:\Windows\System32\cmd.exe",
            r"\\.\pipe\bambuild",
            "//?/C:/Windows",
            "//./COM1",
            r"/\evil.host/share/a.3mf",
            r"\/evil.host\share\a.3mf",
            "  //evil.host/share/a.3mf  ",
            "/tmp/safe\x00evil.3mf",
        )
        for bad in unc_samples:
            self.assertTrue(platform_paths.is_unc_or_device_path(bad), f"expected True for {bad!r}")
        self.assertTrue(platform_paths.is_unc_or_device_path(None))
        self.assertFalse(platform_paths.is_unc_or_device_path("/tmp/model.3mf"))
        self.assertFalse(platform_paths.is_unc_or_device_path(r"C:\Temp\model.3mf"))

        def _assert_no_realpath_on_unc(calls, sample):
            for call_args, _ in calls:
                if call_args:
                    arg0 = str(call_args[0])
                    self.assertNotIn("evil.host", arg0, f"os.path.realpath was called with UNC path {arg0!r}")
                    self.assertNotIn(r"\\?", arg0, f"os.path.realpath was called with device path {arg0!r}")
                    self.assertNotIn("//?", arg0, f"os.path.realpath was called with device path {arg0!r}")

        for bad in (r"\\evil.host\share\a.3mf", "//evil.host/share/a.3mf", r"\\?\C:\Windows"):
            with mock.patch("os.path.realpath", wraps=os.path.realpath) as spy_rp:
                with self.assertRaises(http_routes.HostPathDeniedError):
                    http_routes.validate_host_path(bad, purpose="read")
                self.assertEqual(spy_rp.call_count, 0, f"validate_host_path called realpath on {bad!r}")

            with mock.patch("os.path.realpath", wraps=os.path.realpath) as spy_rp:
                self.assertFalse(slicer_engines.is_allowed_slicer_app_path(bad))
                self.assertEqual(spy_rp.call_count, 0, f"is_allowed_slicer_app_path called realpath on {bad!r}")

            with mock.patch("os.path.realpath", wraps=os.path.realpath) as spy_rp:
                with self.assertRaises(ValueError):
                    slicer_engines.upsert_slicer_engine({"id": "unc-fork", "name": "UNC", "app_path": bad})
                self.assertEqual(spy_rp.call_count, 0, f"upsert_slicer_engine called realpath on {bad!r}")

            with mock.patch("os.path.realpath", wraps=os.path.realpath) as spy_rp:
                with self.assertRaises(http_routes.HostPathDeniedError):
                    session_store.fs_list(self.hub, raw_path=bad)
                self.assertEqual(spy_rp.call_count, 0, f"fs_list called realpath on {bad!r}")

            with mock.patch("os.path.realpath", wraps=os.path.realpath) as spy_rp:
                with self.assertRaises(http_routes.HostPathDeniedError):
                    session_store.fs_remove_favorite(self.hub, bad)
                self.assertEqual(spy_rp.call_count, 0, f"fs_remove_favorite called realpath on {bad!r}")

            with mock.patch("os.path.realpath", wraps=os.path.realpath) as spy_rp:
                code, _ = self._req("POST", "/api/desktop/reveal-handoff", body={"path": bad})
                self.assertEqual(code, 403, f"expected 403 on reveal-handoff for {bad!r}, got {code}")
                _assert_no_realpath_on_unc(spy_rp.call_args_list, bad)

    def test_r7_remote_cannot_read_or_write_siblings_in_documents_even_when_project_open(self):
        """P1-1: Opening ~/Documents/bracket.3mf must NEVER let a remote caller read ~/Documents/taxes.pdf
        via POST /api/project/aux or write into ~/Documents/ via POST /api/see or POST /api/export/palette."""
        fake_home = os.path.join(self.td, "doc_home")
        docs_dir = os.path.join(fake_home, "Documents")
        state_dir = os.path.join(fake_home, ".bambuild")
        os.makedirs(docs_dir, exist_ok=True)
        os.makedirs(state_dir, exist_ok=True)

        bracket_3mf = _make_sample_3mf(os.path.join(docs_dir, "bracket.3mf"))
        taxes_pdf = os.path.join(docs_dir, "taxes.pdf")
        with open(taxes_pdf, "wb") as fh:
            fh.write(b"%PDF-1.7 SECRET TAX RETURN\n")
        pwn_png = os.path.join(docs_dir, "pwn.png")
        pwn_json = os.path.join(docs_dir, "pwn_palette.json")

        with mock.patch.dict(os.environ, {
            "HOME": fake_home,
            "USERPROFILE": fake_home,
            "USERPROFILE": fake_home,
            "BAM_STATE_DIR": state_dir,
            "BAM_ALLOWED_ROOTS": "",
        }, clear=False):
            self.hub.open_file(bracket_3mf, world="print")
            remote_hdrs = {"X-Forwarded-For": "192.168.1.99"}

            # Exact loaded project file remains readable for remote callers
            self.assertEqual(
                self.hub.validate_host_path(bracket_3mf, purpose="read", remote=True),
                os.path.realpath(bracket_3mf),
            )

            # Remote caller CANNOT read sibling ~/Documents/taxes.pdf via /api/project/aux
            c_aux, _ = self._req(
                "POST", "/api/project/aux",
                body={"path": "Auxiliaries/Docs/taxes.pdf", "source_path": taxes_pdf},
                headers=remote_hdrs,
            )
            self.assertEqual(c_aux, 403)

            # Remote caller CANNOT write into ~/Documents/ via /api/see or /api/export/palette
            c_see, _ = self._req(
                "POST", "/api/see",
                body={"out_path": pwn_png},
                headers=remote_hdrs,
            )
            self.assertEqual(c_see, 403)
            self.assertFalse(os.path.exists(pwn_png))

            c_pal, _ = self._req(
                "POST", "/api/export/palette",
                body={"out_json": pwn_json},
                headers=remote_hdrs,
            )
            self.assertEqual(c_pal, 403)
            self.assertFalse(os.path.exists(pwn_json))

    def test_r7_remote_blocked_from_slicer_and_printer_registration_and_bare_orca_rejected(self):
        """P1-2: Remote callers get 403 on POST/DELETE /api/slicer/engines and POST/DELETE /api/printers;
        bare /usr/bin/orca (GNOME screen reader) is rejected by is_allowed_slicer_app_path and upsert_slicer_engine."""
        from bambu_core import slicer_engines

        remote_hdrs = {"X-Forwarded-For": "100.64.0.10"}
        for method, path, body in (
            ("POST", "/api/slicer/engines", {"id": "rem-eng", "name": "Rem", "app_path": "/Applications/OrcaSlicer.app"}),
            ("DELETE", "/api/slicer/engines/rem-eng", None),
            ("POST", "/api/printers", {"name": "RemP1S", "model": "P1S"}),
            ("POST", "/api/printers/sync", {}),
            ("DELETE", "/api/printers/p1s", None),
        ):
            code, raw = self._req(method, path, body=body, headers=remote_hdrs)
            self.assertEqual(code, 403, f"expected 403 on remote {method} {path}, got {code}: {raw!r}")

        # Bare `orca` (/usr/bin/orca) MUST be rejected while `orca-slicer` is accepted
        fake_usr_bin = os.path.join(self.td, "usr_bin")
        os.makedirs(fake_usr_bin, exist_ok=True)
        bare_orca = os.path.join(fake_usr_bin, "orca")
        real_orca = os.path.join(fake_usr_bin, "orca-slicer")
        for p in (bare_orca, real_orca):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(p, 0o755)

        with mock.patch.dict(os.environ, {
            "BAMBUILD_ALLOWED_SLICER_ROOTS": fake_usr_bin,
            "BAMBUILD_SLICERS_FILE": os.path.join(self.td, "orca_slicers.json"),
        }, clear=False):
            with mock.patch.object(sys, "platform", "linux"):
                self.assertFalse(slicer_engines.is_allowed_slicer_app_path(bare_orca, platform="linux"))
                self.assertFalse(slicer_engines.is_allowed_slicer_binary(bare_orca, platform="linux"))
                self.assertFalse(slicer_engines.is_allowed_slicer_app_path("/usr/bin/orca", platform="linux"))
                self.assertTrue(slicer_engines.is_allowed_slicer_app_path(real_orca, platform="linux"))
                # upsert_slicer_engine rejects bare `orca` when binary is omitted/empty
                with self.assertRaises(ValueError):
                    slicer_engines.upsert_slicer_engine({"id": "gnome-orca", "name": "Orca", "app_path": bare_orca})
                # upsert_slicer_engine also validates app_path even when binary IS valid
                with self.assertRaises(ValueError):
                    slicer_engines.upsert_slicer_engine({
                        "id": "bad-app-path", "name": "BadApp", "app_path": "/etc", "binary": real_orca,
                    })

    def test_r7_sec_fetch_site_cross_site_and_untrusted_x_forwarded_proto(self):
        """P1-3: Sec-Fetch-Site: cross-site returns 403; spoofed X-Forwarded-Proto from non-loopback peer is ignored."""
        import email.message

        # Sec-Fetch-Site: cross-site rejected on POST and DELETE even without Origin header (case-insensitive)
        for sfs in ("cross-site", "Cross-Site", "CROSS-SITE"):
            c_post, raw_post = self._req("POST", "/api/state", body={"show_seams": True}, headers={"Sec-Fetch-Site": sfs})
            self.assertEqual(c_post, 403, f"expected 403 for Sec-Fetch-Site={sfs!r}, got {c_post}")
            self.assertEqual(json.loads(raw_post)["error"], "forbidden cross-site request")
            c_del, _ = self._req("DELETE", "/api/pins/P999", headers={"Sec-Fetch-Site": sfs})
            self.assertEqual(c_del, 403)

        # Direct Handler test for X-Forwarded-Proto trust boundary
        def _make_h(peer_ip, headers):
            h = http_routes.Handler.__new__(http_routes.Handler)
            h.client_address = (peer_ip, 54321)
            h.headers = email.message.Message()
            for k, v in headers.items():
                h.headers[k] = v
            sent = []
            h._send_json = lambda code, obj, **kw: sent.append((code, obj))
            return h, sent

        # Non-loopback peer spoofing X-Forwarded-Proto: https with Origin: https://... MUST be rejected (403)
        h_spoof, sent_spoof = _make_h("192.168.1.50", {
            "Host": "192.168.1.10:8012",
            "Origin": "https://192.168.1.10:8012",
            "X-Forwarded-Proto": "https",
        })
        self.assertFalse(h_spoof._check_origin())
        self.assertEqual(sent_spoof[0][0], 403)

        # Non-loopback peer with real http:// Origin and spoofed X-Forwarded-Proto: https ignores XFP and succeeds
        h_lan_http, sent_lan_http = _make_h("192.168.1.50", {
            "Host": "192.168.1.10:8012",
            "Origin": "http://192.168.1.10:8012",
            "X-Forwarded-Proto": "https",
        })
        self.assertTrue(h_lan_http._check_origin())
        self.assertEqual(sent_lan_http, [])

        # Loopback reverse proxy (e.g. Tailscale Serve) honoring X-Forwarded-Proto: https + X-Forwarded-Host succeeds
        h_ts, sent_ts = _make_h("127.0.0.1", {
            "Host": "127.0.0.1:8012",
            "X-Forwarded-Host": "proxy.example.invalid",
            "X-Forwarded-Proto": "https",
            "Origin": "https://proxy.example.invalid",
        })
        self.assertTrue(h_ts._check_origin())
        self.assertEqual(sent_ts, [])
        self.assertTrue(h_ts._is_remote_request())

    def test_a1_tailscale_serve_preserved_host_and_desktop_settings_allowed_hosts(self):
        """A1: Tailscale Serve loopback proxy preserving Tailscale MagicDNS Host succeeds (200)
        and is treated as remote, while arbitrary DNS-rebinding Host still returns 403."""
        import email.message
        from bambu_core import platform_paths
        from workspace import http_security

        ts_suffix = "ts" + ".net"
        ts_host = f"my-mac.tail1234.{ts_suffix}"
        ts_hdrs = {
            "Host": ts_host,
            "X-Forwarded-Proto": "https",
            "Origin": f"https://{ts_host}",
        }
        rebind_hdrs = {
            "Host": "rebind.evil.example",
            "X-Forwarded-Proto": "https",
            "Origin": "https://rebind.evil.example",
        }

        with mock.patch.object(
            http_security,
            "_get_tailscale_allowed_hosts",
            return_value=frozenset({ts_host, "100.64.0.42"}),
        ):
            # Default 127.0.0.1 bind allows detected local Tailscale DNSName over loopback peer
            c_ok, raw_ok = self._req("GET", "/api/state", headers=ts_hdrs)
            self.assertEqual(c_ok, 200, raw_ok.decode("utf-8", "replace"))
            c_post_ok, raw_post_ok = self._req("POST", "/api/state", body={"show_seams": True}, headers=ts_hdrs)
            self.assertEqual(c_post_ok, 200, raw_post_ok.decode("utf-8", "replace"))

            # Arbitrary DNS-rebinding domain is STILL rejected with 403
            c_evil, _ = self._req("GET", "/api/state", headers=rebind_hdrs)
            self.assertEqual(c_evil, 403)

            # Tailscale request is STILL treated as remote (cannot access direct-loopback-only routes)
            c_sync_rem, _ = self._req("POST", "/api/printers/sync", body={}, headers=ts_hdrs)
            self.assertEqual(c_sync_rem, 403)
            h = http_routes.Handler.__new__(http_routes.Handler)
            h.client_address = ("127.0.0.1", 55555)
            h.headers = email.message.Message()
            h.headers["Host"] = ts_host
            h.headers["X-Forwarded-Proto"] = "https"
            self.assertTrue(h._is_remote_request())
            self.assertFalse(h._is_direct_loopback())

        # Owner-persisted allowed_hosts in desktop_settings.json is also honored (and rejects invalid entries)
        settings_p = os.path.join(self.td, "ts_desktop_settings.json")
        with mock.patch.dict(os.environ, {"BAM_DESKTOP_SETTINGS": settings_p}, clear=False):
            platform_paths.save_desktop_settings(
                {
                    "bind_host": "127.0.0.1",
                    "port": 8012,
                    "lan_warning_acknowledged": False,
                    "allowed_hosts": ["custom.proxy.internal."],
                },
                path=settings_p,
            )
            c_cfg, _ = self._req("GET", "/api/state", headers={"Host": "custom.proxy.internal"})
            self.assertEqual(c_cfg, 200)
            c_bad, _ = self._req("GET", "/api/state", headers={"Host": "rebind.evil.example"})
            self.assertEqual(c_bad, 403)

        # Verify _get_tailscale_allowed_hosts() parses `tailscale status --json` (Self.DNSName + TailscaleIPs)
        import subprocess
        import time
        with http_security._TS_HOSTS_CACHE_LOCK:
            http_security._TS_HOSTS_CACHE["loaded"] = False
            http_security._TS_HOSTS_CACHE["ts"] = 0.0
            http_security._TS_HOSTS_CACHE["hosts"] = frozenset()
        fake_ts_out = json.dumps({
            "Self": {"DNSName": f"My-Mac.Tail1234.{ts_suffix.upper()}.", "TailscaleIPs": ["100.64.0.42", "fd7a:115c:a1e0::1"]},
        })
        with mock.patch.object(http_security, "_find_tailscale_bin", return_value="/usr/local/bin/tailscale"), \
             mock.patch.object(http_security.subprocess, "run", return_value=subprocess.CompletedProcess(["tailscale"], 0, fake_ts_out, "")):
            ts_hosts = http_security._get_tailscale_allowed_hosts()
        self.assertIn(ts_host, ts_hosts)
        self.assertIn("100.64.0.42", ts_hosts)
        self.assertIn("fd7a:115c:a1e0::1", ts_hosts)
        # Transient 3s CLI timeout must preserve last-known-good hosts AND honor 3s backoff measured from completion
        clock = [1000.0]
        with http_security._TS_HOSTS_CACHE_LOCK:
            http_security._TS_HOSTS_CACHE["ts"] = 900.0
            http_security._TS_HOSTS_CACHE["last_ok_ts"] = 900.0
            http_security._TS_HOSTS_CACHE["refreshing"] = False

        def _slow_timeout(*_args, **_kwargs):
            clock[0] += 3.0
            raise subprocess.TimeoutExpired(["tailscale"], 3.0)

        with mock.patch.object(http_security.time, "monotonic", side_effect=lambda: clock[0]), \
             mock.patch.object(http_security, "_find_tailscale_bin", return_value="/usr/local/bin/tailscale"), \
             mock.patch.object(http_security.subprocess, "run", side_effect=_slow_timeout) as run_mock:
            ts_hosts_after_timeout = http_security._get_tailscale_allowed_hosts()
            self.assertEqual(ts_hosts_after_timeout, ts_hosts)
            self.assertEqual(run_mock.call_count, 1)
            # Immediate retry 0.5s later must reuse cached hosts without spawning another 3s probe
            clock[0] += 0.5
            ts_hosts_backoff = http_security._get_tailscale_allowed_hosts()
            self.assertEqual(ts_hosts_backoff, ts_hosts)
            self.assertEqual(run_mock.call_count, 1)
            # Past the 5-minute stale grace window, persistent timeout must fail closed
            clock[0] += 400.0
            ts_hosts_expired = http_security._get_tailscale_allowed_hosts()
            self.assertEqual(ts_hosts_expired, frozenset())

        # Missing Tailscale binary (uninstalled) must clear cached hosts immediately
        with http_security._TS_HOSTS_CACHE_LOCK:
            http_security._TS_HOSTS_CACHE["ts"] = 0.0
            http_security._TS_HOSTS_CACHE["last_ok_ts"] = clock[0]
            http_security._TS_HOSTS_CACHE["hosts"] = ts_hosts
            http_security._TS_HOSTS_CACHE["loaded"] = True
        with mock.patch.object(http_security, "_find_tailscale_bin", return_value=None):
            self.assertEqual(http_security._get_tailscale_allowed_hosts(), frozenset())

        # Concurrent cold-start callers must share one single-flight probe and both receive the allowlist (no spurious 403)
        with http_security._TS_HOSTS_CACHE_LOCK:
            http_security._TS_HOSTS_CACHE["loaded"] = False
            http_security._TS_HOSTS_CACHE["hosts"] = frozenset()
            http_security._TS_HOSTS_CACHE["ts"] = 0.0
            http_security._TS_HOSTS_CACHE["last_ok_ts"] = 0.0
            http_security._TS_HOSTS_CACHE["refreshing"] = False
            http_security._TS_HOSTS_CACHE["refresh_event"] = None
        probe_entered = threading.Event()
        allow_finish = threading.Event()
        results = [None, None]

        def _slow_ok(*_args, **_kwargs):
            probe_entered.set()
            allow_finish.wait(timeout=2.0)
            return subprocess.CompletedProcess(["tailscale"], 0, fake_ts_out, "")

        with mock.patch.object(http_security, "_find_tailscale_bin", return_value="/usr/local/bin/tailscale"), \
             mock.patch.object(http_security.subprocess, "run", side_effect=_slow_ok) as conc_mock:
            t1 = threading.Thread(target=lambda: results.__setitem__(0, http_security._get_tailscale_allowed_hosts()))
            t2 = threading.Thread(target=lambda: results.__setitem__(1, http_security._get_tailscale_allowed_hosts()))
            t1.start()
            self.assertTrue(probe_entered.wait(timeout=2.0))
            t2.start()
            time.sleep(0.05)
            allow_finish.set()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)
            self.assertEqual(conc_mock.call_count, 1)
        self.assertEqual(results[0], ts_hosts)
        self.assertEqual(results[1], ts_hosts)

        with http_security._TS_HOSTS_CACHE_LOCK:
            http_security._TS_HOSTS_CACHE["loaded"] = False
            http_security._TS_HOSTS_CACHE["hosts"] = frozenset()
            http_security._TS_HOSTS_CACHE["last_ok_ts"] = 0.0
            http_security._TS_HOSTS_CACHE["refreshing"] = False
            http_security._TS_HOSTS_CACHE["refresh_event"] = None

    def test_a2_serve_static_rejects_unc_and_backslash_paths_before_realpath(self):
        """A2: GET /\\\\attacker\\share\\x returns 404 and NEVER calls os.path.realpath with any UNC/backslash path."""
        for raw_path in (
            r"/\\attacker\share\x",
            r"/\attacker\share\x",
            "/C:/Windows/win.ini",
        ):
            with mock.patch("os.path.realpath", wraps=os.path.realpath) as spy_rp:
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                try:
                    conn.request("GET", raw_path)
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 404, f"expected 404 for {raw_path!r}, got {resp.status}")
                finally:
                    conn.close()
                self.assertEqual(spy_rp.call_count, 0, f"os.path.realpath called for {raw_path!r}: {spy_rp.call_args_list}")

        # Direct _serve_static check for UNC / device / NUL inputs (independent of stdlib http.server slash folding)
        for bad_rel in ("//attacker/share/x", r"\\attacker\share\x", r"\\?\C:\Windows\win.ini", "/ok\x00.js"):
            h = http_routes.Handler.__new__(http_routes.Handler)
            sent = []
            h._send_json = lambda code, obj, **kw: sent.append((code, obj))
            with mock.patch("os.path.realpath", wraps=os.path.realpath) as spy_rp:
                h._serve_static(bad_rel)
                self.assertEqual(spy_rp.call_count, 0, f"_serve_static called realpath for {bad_rel!r}")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], 404)


if __name__ == "__main__":
    unittest.main()
