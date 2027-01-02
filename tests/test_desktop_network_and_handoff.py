"""Behavioral tests for desktop network API security, atomic restart gate, ffmpeg guard, and cloud manual_handoff (T2)."""
import email.message
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from bambu_core import platform_paths
from workspace import http_routes, print_pipeline, printers, server as ws_server


class _FakeHttp:
    """Stub HTTP client tracking POST /action calls without touching the network."""

    def __init__(self, handler=None):
        self.calls = []
        self._handler = handler

    def request_json(self, method, url, body=None, timeout=10.0):
        self.calls.append((method, url, body))
        if self._handler:
            return self._handler(method, url, body)
        return 200, {"ok": True, "transport": "bsgui", "job": "Sent via bsgui"}


class TestDesktopNetworkAPIAndRestartGate(unittest.TestCase):
    def _start_server(self, hub):
        handler_cls = http_routes.make_handler(hub=hub)
        srv = ws_server.WorkspaceHTTPServer(("127.0.0.1", 0), handler_cls)
        port = srv.server_address[1]
        hub.bind_port = port
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return srv, port

    def _req(self, port, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        status = resp.status
        conn.close()
        return status, data

    def test_network_security_boundaries_and_atomic_restart_gate(self):
        with tempfile.TemporaryDirectory() as td:
            settings_p = os.path.join(td, "desktop_settings.json")
            env = {
                "BAM_STATE_DIR": td,
                "BAM_DESKTOP_SETTINGS": settings_p,
                "BAM_PRINTERS_CONFIG": os.path.join(td, "printers.json"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                hub = ws_server.WorkspaceHub(persist_path=None)
                hub.managed_by = "tauri"
                restart_codes = []
                hub.request_restart = lambda exit_code=75, delay_s=0.0: restart_codes.append(exit_code)
                srv, port = self._start_server(hub)
                try:
                    # 1. GET /api/desktop/network defaults to 127.0.0.1
                    st, data = self._req(port, "GET", "/api/desktop/network")
                    self.assertEqual(st, 200)
                    self.assertEqual(data["bind_host"], "127.0.0.1")
                    self.assertTrue(data["can_edit"])
                    self.assertIn("tailscale serve --bg", data["tailscale_cmd"])

                    # 2. Unacknowledged 0.0.0.0 or non-integer port -> 400
                    st, data = self._req(
                        port, "POST", "/api/desktop/network",
                        body={"bind_host": "0.0.0.0", "lan_warning_acknowledged": False},
                    )
                    self.assertEqual(st, 400)
                    for bad_port in ("8012", 8012.5, True, 80):
                        st_bp, _ = self._req(
                            port, "POST", "/api/desktop/network",
                            body={"bind_host": "127.0.0.1", "port": bad_port},
                        )
                        self.assertEqual(st_bp, 400, f"expected 400 for bad port {bad_port!r}")
                    self.assertEqual(restart_codes, [])

                    # 3. Proxied request (X-Forwarded-For / X-Forwarded-Host / X-Forwarded-Proto / X-Forwarded-Port / Forwarded) -> 403
                    for hdr in (
                        {"X-Forwarded-For": "100.64.0.5"},
                        {"X-Forwarded-Host": "proxy.example.invalid"},
                        {"X-Forwarded-Proto": "https"},
                        {"X-Forwarded-Port": "443"},
                        {"Forwarded": "for=100.64.0.5"},
                    ):
                        st, _ = self._req(
                            port, "POST", "/api/desktop/network",
                            body={"bind_host": "0.0.0.0", "lan_warning_acknowledged": True},
                            headers=hdr,
                        )
                        self.assertEqual(st, 403, f"expected 403 for {hdr}")
                        st_ff, _ = self._req(port, "POST", "/api/desktop/install-ffmpeg", body={}, headers=hdr)
                        self.assertEqual(st_ff, 403, f"expected 403 on install-ffmpeg for {hdr}")
                        # GET /api/desktop/network must redact lan_urls and set can_edit=False when proxied
                        st_g, data_g = self._req(port, "GET", "/api/desktop/network", headers=hdr)
                        self.assertEqual(st_g, 200)
                        self.assertFalse(data_g["can_edit"])
                        self.assertEqual(data_g["lan_urls"], [])

                    # Cross-site Sec-Fetch-Site on GET /api/desktop/network -> 403
                    st_cs, _ = self._req(port, "GET", "/api/desktop/network", headers={"Sec-Fetch-Site": "cross-site"})
                    self.assertEqual(st_cs, 403)

                    # 4. DNS-rebinding Host header from loopback -> 403 on BOTH network and install-ffmpeg
                    st, _ = self._req(
                        port, "POST", "/api/desktop/network",
                        body={"bind_host": "0.0.0.0", "lan_warning_acknowledged": True},
                        headers={"Host": f"evil.example:{port}"},
                    )
                    self.assertEqual(st, 403)
                    st_ff, _ = self._req(
                        port, "POST", "/api/desktop/install-ffmpeg",
                        body={},
                        headers={"Host": f"evil.example:{port}"},
                    )
                    self.assertEqual(st_ff, 403)

                    # 5. Cross-origin Origin header -> 403
                    st, _ = self._req(
                        port, "POST", "/api/desktop/network",
                        body={"bind_host": "0.0.0.0", "lan_warning_acknowledged": True},
                        headers={"Origin": "http://evil.example:8012"},
                    )
                    self.assertEqual(st, 403)

                    # 6. Active print job -> 409 Conflict
                    with hub.orchestrator.lock:
                        hub.orchestrator.jobs["p1"] = {"job_id": "j1", "state": "slicing"}
                    st, data = self._req(
                        port, "POST", "/api/desktop/network",
                        body={"bind_host": "0.0.0.0", "lan_warning_acknowledged": True},
                    )
                    self.assertEqual(st, 409)
                    self.assertEqual(data["error"], "print_job_active")
                    self.assertEqual(restart_codes, [])
                    with hub.orchestrator.lock:
                        hub.orchestrator.jobs.clear()

                    # 7. Failed settings write releases restart gate (so subsequent prints are NOT blocked)
                    with mock.patch.object(platform_paths, "save_desktop_settings", side_effect=OSError("disk full")):
                        st, _ = self._req(
                            port, "POST", "/api/desktop/network",
                            body={"bind_host": "0.0.0.0", "lan_warning_acknowledged": True},
                        )
                        self.assertEqual(st, 500)
                    self.assertFalse(hub.orchestrator._restarting)

                    # 8. Valid Tauri-managed write sets restart gate, saves settings, schedules exit code 75,
                    #    and blocks concurrent start_print() under PrintOrchestrator.lock
                    st, data = self._req(
                        port, "POST", "/api/desktop/network",
                        body={"bind_host": "0.0.0.0", "lan_warning_acknowledged": True},
                    )
                    self.assertEqual(st, 200)
                    self.assertTrue(data["restarting"])
                    self.assertEqual(restart_codes, [75])
                    self.assertTrue(hub.orchestrator._restarting)

                    # Overlapping POST while restart gate is already held -> 409 server_restarting and gate stays held!
                    st_ov, data_ov = self._req(
                        port, "POST", "/api/desktop/network",
                        body={"bind_host": "127.0.0.1", "lan_warning_acknowledged": True},
                    )
                    self.assertEqual(st_ov, 409)
                    self.assertEqual(data_ov["error"], "server_restarting")
                    self.assertTrue(hub.orchestrator._restarting)

                    # Concurrent start_print must be rejected with server_restarting!
                    if not hub.printer_mgr.printers:
                        hub.add_printer({"name": "Restart Test P1S", "model": "P1S"})
                    pr_id = hub.printer_mgr.printers[0]["id"]
                    with self.assertRaises(printers.PrinterBusyError) as ctx:
                        hub.orchestrator.start_print({
                            "printer_id": pr_id,
                            "plate_num": 1,
                            "mapping": [{"slot": "A1", "expected_material": "PLA"}],
                        })
                    self.assertIn("server_restarting", str(ctx.exception))

                    # 9. Externally-managed write (e.g. launchd) does NOT hold restart gate!
                    hub.orchestrator.release_restart_gate()
                    hub.managed_by = "external"
                    st, data = self._req(
                        port, "POST", "/api/desktop/network",
                        body={"bind_host": "127.0.0.1", "lan_warning_acknowledged": True},
                    )
                    self.assertEqual(st, 200)
                    self.assertTrue(data["managed_externally"])
                    self.assertFalse(data["restarting"])
                    self.assertFalse(hub.orchestrator._restarting)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_install_ffmpeg_rejects_manual_method(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"BAM_STATE_DIR": td}, clear=False):
                hub = ws_server.WorkspaceHub(persist_path=None)
                srv, port = self._start_server(hub)
                try:
                    with mock.patch.object(platform_paths, "detect_ffmpeg_install_method", return_value=("manual", None)):
                        st, data = self._req(port, "POST", "/api/desktop/install-ffmpeg", body={})
                        self.assertEqual(st, 400)
                        self.assertEqual(data["error"], "automatic_install_unavailable")
                        self.assertTrue(data.get("manual_hint"))

                    # Non-zero exit must return HTTP 500 with real output in "error"
                    fake_fail = mock.Mock(returncode=1, stdout="", stderr="Error: Formula ffmpeg not found")
                    with mock.patch.object(
                        platform_paths, "detect_ffmpeg_install_method",
                        return_value=("brew", ("brew", "install", "ffmpeg")),
                    ), mock.patch.object(http_routes.subprocess, "run", return_value=fake_fail), \
                       mock.patch.object(platform_paths, "find_ffmpeg", return_value=None):
                        st_err, data_err = self._req(port, "POST", "/api/desktop/install-ffmpeg", body={})
                        self.assertEqual(st_err, 500)
                        self.assertFalse(data_err["ok"])
                        self.assertIn("Formula ffmpeg not found", data_err.get("error", ""))

                    # Successful install calls video_mgr.on_ffmpeg_installed(ff_path) and re-enables
                    # printers that defaulted to "off" solely because ffmpeg was missing (never overriding explicit "off")
                    hub.add_printer({"name": "Auto Cam P1S", "model": "P1S"})
                    hub.add_printer({"name": "Explicit Off P1S", "model": "P1S"})
                    pid_auto = hub.printer_mgr.printers[0]["id"]
                    pid_explicit = hub.printer_mgr.printers[1]["id"]
                    with mock.patch.object(platform_paths, "find_ffmpeg", return_value=None):
                        from workspace import video_recorder
                        hub.video_mgr = video_recorder.VideoRecorderManager(
                            hub.printer_mgr,
                            videos_dir=os.path.join(td, "videos"),
                            config_path=os.path.join(td, "automation.json"),
                        )
                    self.assertEqual(hub.video_mgr.get_mode(pid_auto), "off")
                    hub.video_mgr.set_mode(pid_explicit, "off")
                    fake_ok = mock.Mock(returncode=0, stdout="installed ffmpeg", stderr="")
                    with mock.patch.object(
                        platform_paths, "detect_ffmpeg_install_method",
                        return_value=("brew", ("brew", "install", "ffmpeg")),
                    ), mock.patch.object(http_routes.subprocess, "run", return_value=fake_ok), \
                       mock.patch.object(platform_paths, "find_ffmpeg", return_value="/opt/fake/bin/ffmpeg"):
                        st_ok, data_ok = self._req(port, "POST", "/api/desktop/install-ffmpeg", body={})
                        self.assertEqual(st_ok, 200)
                        self.assertTrue(data_ok["ok"])
                        self.assertTrue(data_ok["ffmpeg_installed"])
                        self.assertEqual(hub.video_mgr.ffmpeg, "/opt/fake/bin/ffmpeg")
                        self.assertEqual(hub.video_mgr.get_mode(pid_auto), "hifps")
                        self.assertEqual(hub.video_mgr.get_mode(pid_explicit), "off")
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_cloud_auth_routes_login_2fa_logout_and_loopback_security(self):
        """Verify /api/cloud/status, /login (direct + 2FA), /verify, /logout, 403 remote guard, and secret hygiene."""
        from cloud import bambu_cloud

        with tempfile.TemporaryDirectory() as td:
            tok_file = os.path.join(td, "cloud-token.json")
            env = {
                "BAM_STATE_DIR": td,
                "BAM_PRINTERS_CONFIG": os.path.join(td, "printers.json"),
                "BAMBU_CLOUD_TOKEN": tok_file,
            }
            secret_pw = "SuperSecret-Pass-999!"
            secret_tok = "tok_live_secret_value_abc123"
            secret_tfa_key = "tfa_key_mem_only_xyz"

            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("PRINTER_GATEWAY_URL", None)
                hub = ws_server.WorkspaceHub(persist_path=None)
                srv, port = self._start_server(hub)
                try:
                    # 1. Remote / proxied callers and DNS-rebinding Hosts receive 403 on ALL 4 cloud routes
                    for hdr in ({"X-Forwarded-For": "100.64.0.9"}, {"Host": f"evil.example:{port}"}):
                        st_s, _ = self._req(port, "GET", "/api/cloud/status", headers=hdr)
                        self.assertEqual(st_s, 403)
                        st_l, _ = self._req(port, "POST", "/api/cloud/login", body={"email": "a@b.c", "password": "x"}, headers=hdr)
                        self.assertEqual(st_l, 403)
                        st_v, _ = self._req(port, "POST", "/api/cloud/verify", body={"code": "123456"}, headers=hdr)
                        self.assertEqual(st_v, 403)
                        st_o, _ = self._req(port, "POST", "/api/cloud/logout", body={}, headers=hdr)
                        self.assertEqual(st_o, 403)

                    # 2. Initially signed out
                    st, data = self._req(port, "GET", "/api/cloud/status")
                    self.assertEqual(st, 200)
                    self.assertFalse(data["signed_in"])
                    self.assertFalse(data["pending_verification"])

                    # 3. Direct login success saves 0600 token, syncs printers, never exposes token or password
                    def _fake_api_direct(method, path, body=None, token=None, base=None):
                        if path == "/v1/user-service/user/login":
                            return 200, {"accessToken": secret_tok, "expiresIn": 3600}, {}
                        if path == "/v1/design-user-service/my/preference":
                            return 200, {"uid": "u_42", "email": "maker@example.com"}, {}
                        if path == "/v1/iot-service/api/user/bind":
                            return 200, {"devices": [{"dev_id": "01P00A000000111", "name": "Studio P1S", "dev_product_name": "P1S"}]}, {}
                        return 404, {}, {}

                    with mock.patch.object(bambu_cloud, "api", side_effect=_fake_api_direct), \
                         mock.patch.object(bambu_cloud, "fetch_bound_devices", return_value=("u_42", [{
                             "dev_id": "01P00A000000111", "name": "Studio P1S", "model": "P1S",
                             "dev_product_name": "P1S", "dev_model_name": "C12", "online": True, "dev_access_code": "11112222",
                         }])), \
                         mock.patch.object(bambu_cloud.BambuCloudMqttHub, "start"):
                        st_l, d_l = self._req(port, "POST", "/api/cloud/login", body={"email": "maker@example.com", "password": secret_pw})
                        self.assertEqual(st_l, 200)
                        self.assertTrue(d_l["ok"])
                        self.assertTrue(d_l["signed_in"])
                        self.assertEqual(d_l["synced_count"], 1)
                        raw_l = json.dumps(d_l)
                        self.assertNotIn(secret_tok, raw_l)
                        self.assertNotIn(secret_pw, raw_l)
                        self.assertTrue(os.path.isfile(tok_file))
                        if sys.platform != "win32":
                            self.assertEqual(os.stat(tok_file).st_mode & 0o777, 0o600)

                    # GET /api/cloud/status reports signed_in without token string
                    st_s2, d_s2 = self._req(port, "GET", "/api/cloud/status")
                    self.assertEqual(st_s2, 200)
                    self.assertTrue(d_s2["signed_in"])
                    self.assertEqual(d_s2["email"], "maker@example.com")
                    self.assertNotIn(secret_tok, json.dumps(d_s2))

                    # 4. Logout deletes token file cleanly
                    st_out, d_out = self._req(port, "POST", "/api/cloud/logout", body={})
                    self.assertEqual(st_out, 200)
                    self.assertFalse(d_out["signed_in"])
                    self.assertFalse(os.path.exists(tok_file))

                    # 5. 2FA login holds tfa_key strictly in RAM (never in HTTP response) and completes via /api/cloud/verify
                    def _fake_api_tfa(method, path, body=None, token=None, base=None):
                        if path == "/v1/user-service/user/login":
                            return 200, {"loginType": "tfa", "tfaKey": secret_tfa_key}, {}
                        if path == "/api/sign-in/tfa":
                            self.assertEqual(body.get("tfaKey"), secret_tfa_key)
                            self.assertEqual(body.get("tfaCode"), "654321")
                            return 200, {"expiresIn": 7200}, {"Set-Cookie": f"token={secret_tok}; Path=/; HttpOnly"}
                        if path == "/v1/design-user-service/my/preference":
                            return 200, {"uid": "u_99"}, {}
                        if path == "/v1/iot-service/api/user/bind":
                            return 200, {"devices": []}, {}
                        return 404, {}, {}

                    with mock.patch.object(bambu_cloud, "api", side_effect=_fake_api_tfa), \
                         mock.patch.object(bambu_cloud, "fetch_bound_devices", return_value=("u_99", [])):
                        st_2fa, d_2fa = self._req(port, "POST", "/api/cloud/login", body={"email": "tfa@example.com", "password": secret_pw})
                        self.assertEqual(st_2fa, 200)
                        self.assertTrue(d_2fa["needs_verification"])
                        self.assertEqual(d_2fa["verification_type"], "tfa")
                        self.assertNotIn(secret_tfa_key, json.dumps(d_2fa))
                        self.assertNotIn(secret_pw, json.dumps(d_2fa))

                        st_chk, d_chk = self._req(port, "GET", "/api/cloud/status")
                        self.assertEqual(st_chk, 200)
                        self.assertTrue(d_chk["pending_verification"])
                        self.assertNotIn(secret_tfa_key, json.dumps(d_chk))

                        st_ver, d_ver = self._req(port, "POST", "/api/cloud/verify", body={"code": "654321"})
                        self.assertEqual(st_ver, 200)
                        self.assertTrue(d_ver["ok"])
                        self.assertTrue(d_ver["signed_in"])
                        self.assertNotIn(secret_tok, json.dumps(d_ver))
                        self.assertNotIn("654321", json.dumps(d_ver))
                        self.assertTrue(os.path.isfile(tok_file))
                finally:
                    hub.printer_mgr.close()
                    srv.shutdown()
                    srv.server_close()

    def test_non_loopback_peer_ip_and_loopback_peer_checks(self):
        """Kill M1: non-loopback peer IP must be rejected even without proxy headers and with loopback Host."""
        def _make_handler(client_addr, host="127.0.0.1:8012", extra_headers=None):
            h = http_routes.Handler.__new__(http_routes.Handler)
            h.client_address = client_addr
            hdrs = email.message.Message()
            if host is not None:
                hdrs["Host"] = host
            for k, v in (extra_headers or {}).items():
                hdrs[k] = v
            h.headers = hdrs
            sent = []
            h._send_json = lambda code, payload, **kw: sent.append((code, payload))
            return h, sent

        # Non-loopback peer with NO X-Forwarded-* headers and loopback Host
        h_remote, sent_remote = _make_handler(("192.168.1.50", 54321), host="127.0.0.1:8012")
        self.assertTrue(h_remote._is_remote_request())
        self.assertFalse(h_remote._is_direct_loopback())
        self.assertFalse(h_remote._require_direct_loopback())
        self.assertEqual(len(sent_remote), 1)
        self.assertEqual(sent_remote[0][0], 403)
        self.assertFalse(sent_remote[0][1]["ok"])

        # Direct loopback peers with loopback Host
        for peer in (("127.0.0.1", 50000), ("::1", 50000), ("::ffff:127.0.0.1", 50000)):
            h_local, sent_local = _make_handler(peer, host="127.0.0.1:8012")
            self.assertFalse(h_local._is_remote_request(), f"expected loopback peer {peer} to be non-remote")
            self.assertTrue(h_local._is_direct_loopback(), f"expected loopback peer {peer} to be direct loopback")
            self.assertTrue(h_local._require_direct_loopback(), f"expected loopback peer {peer} to pass require check")
            self.assertEqual(sent_local, [])

    def test_reveal_handoff_and_desktop_capabilities_endpoints(self):
        """Kill M2: verify POST /api/desktop/reveal-handoff and GET /api/desktop/capabilities boundaries."""
        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "state")
            handoff_dir = os.path.join(state_dir, "handoff")
            os.makedirs(handoff_dir, exist_ok=True)
            valid_fp = os.path.join(handoff_dir, "valid_job.gcode.3mf")
            with open(valid_fp, "wb") as fh:
                fh.write(b"PK\x03\x04handoff")
            outside_fp = os.path.join(td, "outside.gcode.3mf")
            with open(outside_fp, "wb") as fh:
                fh.write(b"PK\x03\x04outside")
            sym_inside = os.path.join(handoff_dir, "escape.gcode.3mf")
            try:
                os.symlink(outside_fp, sym_inside)
            except OSError:
                sym_inside = None

            with mock.patch.dict(os.environ, {"BAM_STATE_DIR": state_dir}, clear=False):
                hub = ws_server.WorkspaceHub(persist_path=None)
                srv, port = self._start_server(hub)
                try:
                    # 1. POST /api/desktop/reveal-handoff rejects proxied requests and non-loopback Host
                    st, _ = self._req(
                        port, "POST", "/api/desktop/reveal-handoff",
                        body={"path": valid_fp},
                        headers={"X-Forwarded-For": "192.168.1.99"},
                    )
                    self.assertEqual(st, 403)
                    st, _ = self._req(
                        port, "POST", "/api/desktop/reveal-handoff",
                        body={"path": valid_fp},
                        headers={"Host": f"evil.example:{port}"},
                    )
                    self.assertEqual(st, 403)

                    # 2. Rejects files outside ~/.bambuild/handoff and symlink escapes inside handoff
                    st, _ = self._req(port, "POST", "/api/desktop/reveal-handoff", body={"path": outside_fp})
                    self.assertEqual(st, 403)
                    if sym_inside is not None:
                        st, _ = self._req(port, "POST", "/api/desktop/reveal-handoff", body={"path": sym_inside})
                        self.assertEqual(st, 403)

                    # 3. Succeeds for valid file inside handoff dir; returns HTTP 500 + error when opener fails
                    with mock.patch.object(http_routes, "_reveal_file_in_os", return_value=True) as m_reveal:
                        st, data = self._req(port, "POST", "/api/desktop/reveal-handoff", body={"path": valid_fp})
                        self.assertEqual(st, 200)
                        self.assertTrue(data["ok"])
                        self.assertEqual(data["path"], os.path.realpath(valid_fp))
                        m_reveal.assert_called_once_with(os.path.realpath(valid_fp))

                    with mock.patch.object(http_routes, "_reveal_file_in_os", return_value=False):
                        st_fail, data_fail = self._req(port, "POST", "/api/desktop/reveal-handoff", body={"path": valid_fp})
                        self.assertEqual(st_fail, 500)
                        self.assertFalse(data_fail["ok"])
                        self.assertTrue(data_fail.get("error"))
                        self.assertEqual(data_fail["path"], os.path.realpath(valid_fp))

                    # 4. GET /api/desktop/capabilities returns expected fields and redacts host path when proxied
                    with mock.patch.object(platform_paths, "find_ffmpeg", return_value="/opt/fake/bin/ffmpeg"), \
                         mock.patch.object(platform_paths, "detect_ffmpeg_install_method", return_value=("brew", ("brew", "install", "ffmpeg"))):
                        st_loc, cap_loc = self._req(port, "GET", "/api/desktop/capabilities")
                        self.assertEqual(st_loc, 200)
                        self.assertTrue(cap_loc["ok"])
                        self.assertEqual(cap_loc["platform"], sys.platform)
                        self.assertTrue(cap_loc["ffmpeg_installed"])
                        self.assertEqual(cap_loc["ffmpeg_path"], "/opt/fake/bin/ffmpeg")
                        self.assertEqual(cap_loc["install_method"], "brew")
                        self.assertTrue(cap_loc["manual_hint"])
                        self.assertTrue(cap_loc["can_install_ffmpeg"])

                        st_rem, cap_rem = self._req(
                            port, "GET", "/api/desktop/capabilities",
                            headers={"X-Forwarded-For": "192.168.1.99"},
                        )
                        self.assertEqual(st_rem, 200)
                        self.assertTrue(cap_rem["ok"])
                        self.assertTrue(cap_rem["ffmpeg_installed"])
                        self.assertIsNone(cap_rem["ffmpeg_path"])
                        self.assertFalse(cap_rem["can_install_ffmpeg"])

                        st_cs, _ = self._req(
                            port, "GET", "/api/desktop/capabilities",
                            headers={"Sec-Fetch-Site": "cross-site"},
                        )
                        self.assertEqual(st_cs, 403)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_remote_proxy_blocks_home_files_for_project_aux_and_open(self):
        """Kill M3: POST /api/project/aux source_path and POST /api/open must enforce remote=self._is_remote_request()."""
        with tempfile.TemporaryDirectory() as td:
            fake_home = os.path.join(td, "home")
            state_dir = os.path.join(fake_home, ".bambuild")
            os.makedirs(state_dir, exist_ok=True)
            home_file = os.path.join(fake_home, "private_note.txt")
            with open(home_file, "w", encoding="utf-8") as fh:
                fh.write("local home secret")

            env = {
                "HOME": fake_home,
                "USERPROFILE": fake_home,
                "BAM_STATE_DIR": state_dir,
                "BAM_ALLOWED_ROOTS": "",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                hub = ws_server.WorkspaceHub(persist_path=None)
                # Confirm the file IS allowed for direct local requests (so 403 below proves remote=True ran)
                self.assertEqual(
                    http_routes._validate_hub_path(hub, home_file, purpose="read", remote=False),
                    os.path.realpath(home_file),
                )
                srv, port = self._start_server(hub)
                try:
                    st_aux, data_aux = self._req(
                        port, "POST", "/api/project/aux",
                        body={"path": "Auxiliaries/note.txt", "source_path": home_file},
                        headers={"X-Forwarded-For": "192.168.1.99"},
                    )
                    self.assertEqual(st_aux, 403, f"expected 403 for remote /api/project/aux source_path, got {st_aux}: {data_aux}")

                    st_open, data_open = self._req(
                        port, "POST", "/api/open",
                        body={"file": home_file},
                        headers={"X-Forwarded-For": "192.168.1.99"},
                    )
                    self.assertEqual(st_open, 403, f"expected 403 for remote /api/open, got {st_open}: {data_open}")
                finally:
                    srv.shutdown()
                    srv.server_close()


class TestCloudPrintManualHandoffAndPhase2Seam(unittest.TestCase):
    def _make_fake_sliced_file(self, folder, name="0123456789abcdef0123456789abcdef.gcode.3mf"):
        fp = os.path.join(folder, name)
        with open(fp, "wb") as fh:
            fh.write(b"PK\x03\x04fake-gcode-3mf")
        return fp

    def test_non_macos_cloud_sync_skips_preheat_stages_durable_handoff_and_prunes(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "printers.json")
            handoff_dir = os.path.join(td, "state", "handoff")
            os.makedirs(handoff_dir, exist_ok=True)
            # Pre-seed 21 old handoff files to verify pruning caps at MAX_HANDOFF_FILES (20)
            base_t = time.time() - 3600
            for idx in range(21):
                old_p = os.path.join(handoff_dir, f"20260101_0000{idx:02d}_old.gcode.3mf")
                with open(old_p, "wb") as fh:
                    fh.write(b"old")
                os.utime(old_p, (base_t + idx, base_t + idx))

            env = {
                "BAM_STATE_DIR": os.path.join(td, "state"),
                "BAM_PRINTERS_CONFIG": cfg_path,
            }
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("BSGUI_URL", None)
                with mock.patch.object(sys, "platform", "win32"):
                    fake_http = _FakeHttp()
                    pm = printers.PrinterManager(config_path=cfg_path, http_client=fake_http)
                    # Simulate real cloud printer discovery via _build_cloud_printer_entry_locked
                    with pm._config_lock:
                        cloud_pr = pm._build_cloud_printer_entry_locked({
                            "dev_id": "01P00A000000001",
                            "name": "Office P1S",
                            "model": "P1S",
                        })
                        pm.printers = [cloud_pr]
                        pm.by_id = {cloud_pr["id"]: cloud_pr}
                    pm._persist_printers_config()

                    # Verify cloud printer on Windows does NOT synthesize http://127.0.0.1:8011
                    self.assertEqual(cloud_pr["bsgui_url"], "")
                    # Reload from disk and verify transport is still manual_handoff
                    pm2 = printers.PrinterManager(config_path=cfg_path, http_client=fake_http)
                    reloaded = pm2.get(cloud_pr["id"])
                    self.assertEqual(reloaded["bsgui_url"], "")
                    self.assertEqual(pm2.resolve_print_transport(reloaded), "manual_handoff")

                    # Run full PrintOrchestrator pipeline with preheat requested (ABS)
                    bed_calls = []
                    opened_calls = []
                    sliced_fp = self._make_fake_sliced_file(td)

                    pm2.get_status = lambda pr, include_plug=True: {
                        "connected": True,
                        "state": "IDLE",
                        "busy": False,
                        "drying": False,
                        "ams_online": True,
                        "ams_status_main": 0,
                        "plug_state": "ON",
                        "temperatures": {"bed": 25.0, "nozzle": 25.0},
                        "trays": [{"slot": "A1", "material": "ABS", "raw_live_material": "ABS"}],
                    }
                    pm2.set_bed_temp = lambda pr, t: bed_calls.append(t) or {"ok": True, "target": t}

                    def _slice_runner(req, progress_cb=None):
                        return {"ok": True, "file": sliced_fp, "summary": {"blocking_errors": []}}

                    orch = print_pipeline.PrintOrchestrator(
                        pm2,
                        slice_runner=_slice_runner,
                        poll_interval_s=0.05,
                        sleeper=lambda _s: None,
                    )
                    with mock.patch.object(printers, "_open_handoff_file", side_effect=lambda fp, target_app=None: opened_calls.append((fp, target_app)) or True):
                        orch.start_print({
                            "printer_id": reloaded["id"],
                            "plate_num": 1,
                            "plate_label": "Bracket",
                            "source_3mf": sliced_fp,
                            "mapping": [{"slot": "A1", "expected_material": "ABS"}],
                            "options": {"preheat": {"enabled": True, "temp_c": 100, "duration_min": 15}},
                        })
                        job = orch.wait_for_job(reloaded["id"], timeout=10.0)

                    # Preheat MUST have been skipped up front (zero bed heater commands!)
                    self.assertEqual(bed_calls, [], "manual_handoff must never energize bed heater up front")
                    # No dead :8011 HTTP calls
                    self.assertEqual(fake_http.calls, [])
                    # Terminal state is handoff_ready and has_active_job() is False
                    self.assertEqual(job["state"], "handoff_ready")
                    self.assertEqual(job["transport"], "manual_handoff")
                    self.assertFalse(orch.has_active_job())
                    # Durable handoff file survived stage_dir cleanup
                    hf = job.get("handoff_file")
                    self.assertTrue(hf and os.path.isfile(hf), f"handoff file missing: {hf}")
                    self.assertTrue(os.path.realpath(hf).startswith(os.path.realpath(handoff_dir)))
                    self.assertEqual(len(opened_calls), 1)
                    # Pruned cleanly to <= 20 files
                    remaining = [f for f in os.listdir(handoff_dir) if f.endswith(".3mf")]
                    self.assertLessEqual(len(remaining), printers.MAX_HANDOFF_FILES)

                    # Truthful handoff when opener fails (opened=False) AND old source mtime never pruned
                    os.utime(sliced_fp, (base_t - 7200, base_t - 7200))
                    with mock.patch.object(printers, "_open_handoff_file", return_value=False):
                        res_fail_open = pm2.send_print(reloaded, sliced_fp, plate_num=1, mapping_slots=["A1"])
                    self.assertTrue(res_fail_open["ok"])
                    self.assertFalse(res_fail_open["opened"])
                    self.assertNotIn("Opened in", res_fail_open["job"])
                    self.assertIn("Reveal File", res_fail_open["job"])
                    self.assertTrue(os.path.isfile(res_fail_open["handoff_file"]))

    def test_explicit_bsgui_url_preserves_phase2_http_seam_on_windows_and_linux(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "printers.json")
            sliced_fp = self._make_fake_sliced_file(td, "part.gcode.3mf")
            env = {
                "BAM_STATE_DIR": os.path.join(td, "state"),
                "BAM_PRINTERS_CONFIG": cfg_path,
                "BSGUI_URL": "http://127.0.0.1:8011",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                with mock.patch.object(sys, "platform", "win32"):
                    fake_http = _FakeHttp()
                    pm = printers.PrinterManager(config_path=cfg_path, http_client=fake_http)
                    with pm._config_lock:
                        cloud_pr = pm._build_cloud_printer_entry_locked({
                            "dev_id": "01P00A000000002",
                            "name": "Phase2 P1S",
                            "model": "P1S",
                        })
                    self.assertEqual(cloud_pr["bsgui_url"], "http://127.0.0.1:8011")
                    self.assertEqual(pm.resolve_print_transport(cloud_pr), "bsgui")
                    res = pm.send_print(cloud_pr, sliced_fp, plate_num=1, mapping_slots=["A1"])
                    self.assertTrue(res["ok"])
                    self.assertEqual(len(fake_http.calls), 1)
                    self.assertEqual(fake_http.calls[0][1], "http://127.0.0.1:8011/action")

    def test_effective_bsgui_url_non_darwin_suppression(self):
        """Kill M4: _effective_bsgui_url suppresses legacy :8011 default on win32/linux unless BSGUI_URL is set."""
        legacy_pr = {"bsgui_url": "http://127.0.0.1:8011"}
        custom_pr = {"bsgui_url": "http://127.0.0.1:9011"}

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BSGUI_URL", None)
            for plat in ("win32", "linux"):
                with mock.patch.object(sys, "platform", plat):
                    self.assertEqual(printers._effective_bsgui_url(legacy_pr), "", f"expected empty on {plat}")
                    self.assertEqual(printers._effective_bsgui_url(custom_pr), "http://127.0.0.1:9011")

            with mock.patch.object(sys, "platform", "darwin"):
                self.assertEqual(printers._effective_bsgui_url(legacy_pr), "http://127.0.0.1:8011")

        with mock.patch.dict(os.environ, {"BSGUI_URL": "http://127.0.0.1:8011"}, clear=False):
            for plat in ("win32", "linux"):
                with mock.patch.object(sys, "platform", plat):
                    self.assertEqual(printers._effective_bsgui_url(legacy_pr), "http://127.0.0.1:8011")

    def test_remote_manual_handoff_skips_host_app_launch_and_serves_safe_download(self):
        """P1-2: Remote manual_handoff skips _open_handoff_file(), attaches handoff_download_url,
        redacts host path for remote HTTP callers, and GET /api/desktop/handoff/<name> serves .3mf
        while rejecting path traversal."""
        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "state")
            handoff_dir = os.path.join(state_dir, "handoff")
            os.makedirs(handoff_dir, exist_ok=True)
            cfg_path = os.path.join(td, "printers.json")
            sliced_fp = self._make_fake_sliced_file(td, "remote_plate.gcode.3mf")
            secret_outside = os.path.join(td, "secret.3mf")
            with open(secret_outside, "wb") as fh:
                fh.write(b"TOP_SECRET_OUTSIDE")

            env = {
                "BAM_STATE_DIR": state_dir,
                "BAM_PRINTERS_CONFIG": cfg_path,
            }
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("BSGUI_URL", None)
                with mock.patch.object(sys, "platform", "win32"):
                    fake_http = _FakeHttp()
                    pm = printers.PrinterManager(config_path=cfg_path, http_client=fake_http)
                    with pm._config_lock:
                        cloud_pr = pm._build_cloud_printer_entry_locked({
                            "dev_id": "01P00A000000099",
                            "name": "Remote Cloud P1S",
                            "model": "P1S",
                        })
                        pm.printers = [cloud_pr]
                        pm.by_id = {cloud_pr["id"]: cloud_pr}
                    pm._persist_printers_config()

                    pm.get_status = lambda pr, include_plug=True: {
                        "connected": True,
                        "state": "IDLE",
                        "busy": False,
                        "drying": False,
                        "ams_online": True,
                        "ams_status_main": 0,
                        "plug_state": "ON",
                        "temperatures": {"bed": 25.0, "nozzle": 25.0},
                        "trays": [{"slot": "A1", "material": "PLA", "raw_live_material": "PLA"}],
                    }

                    orch = print_pipeline.PrintOrchestrator(
                        pm,
                        slice_runner=lambda req, cb=None: {"ok": True, "file": sliced_fp, "summary": {"blocking_errors": []}},
                        poll_interval_s=0.05,
                        sleeper=lambda _s: None,
                    )
                    opened_calls = []
                    with mock.patch.object(
                        printers,
                        "_open_handoff_file",
                        side_effect=lambda fp, target_app=None: opened_calls.append((fp, target_app)) or True,
                    ):
                        orch.start_print({
                            "printer_id": cloud_pr["id"],
                            "plate_num": 1,
                            "plate_label": "RemoteBracket",
                            "source_3mf": sliced_fp,
                            "mapping": [{"slot": "A1", "expected_material": "PLA"}],
                            "remote": True,
                        })
                        job = orch.wait_for_job(cloud_pr["id"], timeout=10.0)

                    self.assertEqual(opened_calls, [], "remote manual_handoff must NEVER launch host app")
                    self.assertEqual(job["state"], "handoff_ready")
                    self.assertFalse(job["handoff_opened"])
                    self.assertTrue(job.get("handoff_filename", "").endswith(".3mf"))
                    dl_url = job.get("handoff_download_url") or ""
                    self.assertTrue(dl_url.startswith("/api/desktop/handoff/"))

                # Spin up HTTP handler (outside sys.platform="win32" patch) to test remote sanitization & GET /api/desktop/handoff/<name>
                hub = ws_server.WorkspaceHub(persist_path=None)
                hub.printer_mgr = pm
                hub.orchestrator = orch
                handler_cls = http_routes.make_handler(hub=hub)
                srv = ws_server.WorkspaceHTTPServer(("127.0.0.1", 0), handler_cls)
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    # POST /api/print/start forwards remote=True from proxied HTTP requests to hub.start_print_job
                    seen_remote = []
                    orig_start_pj = hub.start_print_job

                    def _spy_start_pj(body, remote=False):
                        seen_remote.append(remote)
                        return {"ok": True, "job": {"state": "handoff_ready", "handoff_file": job["handoff_file"], "handoff_download_url": dl_url}}

                    hub.start_print_job = _spy_start_pj
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        conn.request(
                            "POST",
                            "/api/print/start",
                            body=json.dumps({"printer_id": cloud_pr["id"], "mapping": [{"slot": "A1"}]}).encode("utf-8"),
                            headers={"Content-Type": "application/json", "X-Forwarded-For": "192.168.1.77"},
                        )
                        r_sp = conn.getresponse()
                        d_sp = json.loads(r_sp.read().decode("utf-8"))
                        self.assertEqual(r_sp.status, 200)
                        self.assertEqual(seen_remote, [True])
                        self.assertIsNone(d_sp["job"]["handoff_file"])
                        self.assertEqual(d_sp["job"]["handoff_download_url"], dl_url)
                        conn.close()
                    finally:
                        hub.start_print_job = orig_start_pj

                    # Remote GET /api/print/job redacts handoff_file host path while keeping handoff_download_url
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", f"/api/print/job?printer_id={cloud_pr['id']}", headers={"X-Forwarded-For": "192.168.1.77"})
                    resp_j = conn.getresponse()
                    job_rem = json.loads(resp_j.read().decode("utf-8"))["job"]
                    self.assertEqual(resp_j.status, 200)
                    self.assertIsNone(job_rem["handoff_file"])
                    self.assertEqual(job_rem["handoff_download_url"], dl_url)
                    conn.close()

                    # GET /api/desktop/handoff/<name> serves the staged .3mf with attachment disposition
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", dl_url, headers={"X-Forwarded-For": "192.168.1.77"})
                    resp_dl = conn.getresponse()
                    blob = resp_dl.read()
                    self.assertEqual(resp_dl.status, 200)
                    self.assertEqual(resp_dl.getheader("Content-Type"), "application/octet-stream")
                    self.assertIn("attachment;", resp_dl.getheader("Content-Disposition") or "")
                    self.assertEqual(blob, b"PK\x03\x04fake-gcode-3mf")
                    conn.close()

                    # Traversal, backslash, non-.3mf, and symlink escapes are rejected
                    sym_escape = os.path.join(handoff_dir, "escape_link.3mf")
                    try:
                        os.symlink(secret_outside, sym_escape)
                    except OSError:
                        sym_escape = None

                    # A8: Valid filename containing interior double dots (e.g. bracket..rev2.3mf) is allowed
                    double_dot_fp = os.path.join(handoff_dir, "bracket..rev2.3mf")
                    with open(double_dot_fp, "wb") as fh:
                        fh.write(b"PK\x03\x04double-dot-ok")
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/api/desktop/handoff/bracket..rev2.3mf")
                    r_dd = conn.getresponse()
                    dd_blob = r_dd.read()
                    self.assertEqual(r_dd.status, 200)
                    self.assertEqual(dd_blob, b"PK\x03\x04double-dot-ok")
                    conn.close()

                    # A7: GET /api/printers/<id>/dashboard redacts job.handoff_file for remote callers
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", f"/api/printers/{cloud_pr['id']}/dashboard", headers={"X-Forwarded-For": "192.168.1.77"})
                    r_dash_rem = conn.getresponse()
                    dash_rem = json.loads(r_dash_rem.read().decode("utf-8"))
                    self.assertEqual(r_dash_rem.status, 200)
                    self.assertIsNone(dash_rem["job"]["handoff_file"])
                    self.assertEqual(dash_rem["job"]["handoff_download_url"], dl_url)
                    conn.close()

                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", f"/api/printers/{cloud_pr['id']}/dashboard")
                    r_dash_loc = conn.getresponse()
                    dash_loc = json.loads(r_dash_loc.read().decode("utf-8"))
                    self.assertEqual(r_dash_loc.status, 200)
                    self.assertEqual(dash_loc["job"]["handoff_file"], job["handoff_file"])
                    conn.close()

                    bad_urls = [
                        "/api/desktop/handoff/..",
                        "/api/desktop/handoff/.",
                        "/api/desktop/handoff/..%2F..%2Fsecret.3mf",
                        "/api/desktop/handoff/../secret.3mf",
                        "/api/desktop/handoff/sub%2Ffile.3mf",
                        "/api/desktop/handoff/sub%5Cfile.3mf",
                        "/api/desktop/handoff/notes.txt",
                    ]
                    if sym_escape is not None:
                        bad_urls.append("/api/desktop/handoff/escape_link.3mf")

                    for bad_u in bad_urls:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        conn.request("GET", bad_u)
                        r_bad = conn.getresponse()
                        r_bad.read()
                        self.assertIn(r_bad.status, (400, 403), f"expected 400/403 for {bad_u}, got {r_bad.status}")
                        conn.close()
                finally:
                    srv.shutdown()
                    srv.server_close()


class TestWindowsFirewallEndpoint(unittest.TestCase):
    def _start_server(self, hub):
        handler = http_routes.make_handler(hub)
        srv = ws_server.WorkspaceHTTPServer(("127.0.0.1", 0), handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, port

    def _req(self, port, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        hdrs = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        if method == "POST":
            hdrs.setdefault("Host", f"127.0.0.1:{port}")
            hdrs.setdefault("Origin", f"http://127.0.0.1:{port}")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        conn.close()
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"raw": raw}
        return resp.status, data

    def test_firewall_endpoint_guards_and_mocked_windows_flow(self):
        with tempfile.TemporaryDirectory() as td:
            env = {"BAM_STATE_DIR": td}
            with mock.patch.dict(os.environ, env, clear=False):
                hub = ws_server.WorkspaceHub(persist_path=None)
                srv, port = self._start_server(hub)
                try:
                    # 1. Remote / proxied / cross-origin / DNS-rebinding -> 403
                    for bad_hdrs in (
                        {"X-Forwarded-For": "192.168.1.50"},
                        {"Forwarded": "for=10.0.0.9"},
                        {"Sec-Fetch-Site": "cross-site"},
                        {"Origin": "http://evil.example"},
                        {"Host": "attacker.example:8012"},
                    ):
                        st, _ = self._req(port, "POST", "/api/desktop/firewall", body={}, headers=bad_hdrs)
                        self.assertEqual(st, 403, f"expected 403 for {bad_hdrs!r}, got {st}")

                    # 2. Non-Windows (darwin & linux) -> 400
                    for plat, expected_os in (("darwin", "macos"), ("linux", "linux")):
                        with mock.patch.object(http_routes.sys, "platform", plat):
                            st_cap, cap = self._req(port, "GET", "/api/desktop/capabilities")
                            self.assertEqual(st_cap, 200)
                            self.assertEqual(cap["os"], expected_os)

                            st, data = self._req(port, "POST", "/api/desktop/firewall", body={})
                            self.assertEqual(st, 400, f"expected 400 on {plat}, got {st}: {data}")
                            self.assertFalse(data["ok"])

                    # 3. Mocked Windows flow: success (200) and failure/cancel (500)
                    with mock.patch.object(http_routes.sys, "platform", "win32"), \
                         mock.patch.object(platform_paths, "find_ffmpeg", return_value=r"C:\ffmpeg\ffmpeg.exe"), \
                         mock.patch.object(platform_paths, "detect_ffmpeg_install_method", return_value=("winget", ("winget", "install", "--id", "Gyan.FFmpeg"))):
                        st_cap, cap = self._req(port, "GET", "/api/desktop/capabilities")
                        self.assertEqual(st_cap, 200)
                        self.assertEqual(cap["os"], "windows")

                        with mock.patch.object(
                            http_routes,
                            "_add_windows_firewall_rule",
                            return_value=(True, "Added rule"),
                        ) as m_add:
                            st_ok, data_ok = self._req(port, "POST", "/api/desktop/firewall", body={})
                            self.assertEqual(st_ok, 200)
                            self.assertTrue(data_ok["ok"])
                            self.assertEqual(data_ok["rule_name"], http_routes.WINDOWS_FIREWALL_RULE_NAME)
                            m_add.assert_called_once_with(sys.executable)

                        with mock.patch.object(
                            http_routes,
                            "_add_windows_firewall_rule",
                            return_value=(False, "UAC canceled"),
                        ):
                            st_err, data_err = self._req(port, "POST", "/api/desktop/firewall", body={})
                            self.assertEqual(st_err, 500)
                            self.assertFalse(data_err["ok"])
                            self.assertIn("UAC canceled", data_err["error"])
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_add_windows_firewall_rule_uses_qualified_systemroot_and_private_profile(self):
        captured = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}, clear=False), \
             mock.patch.object(http_routes.subprocess, "run", side_effect=_fake_run):
            ok, msg = http_routes._add_windows_firewall_rule(r"C:\Program Files\BamBuild\resources\python\python.exe")
        self.assertTrue(ok, msg)
        self.assertFalse(captured["kwargs"].get("shell", True))
        self.assertIn("WindowsPowerShell", captured["cmd"][0])
        ps_script = captured["cmd"][-1]
        self.assertIn("netsh.exe", ps_script)
        self.assertIn("BamBuild Local Server", ps_script)
        self.assertIn("profile=private", ps_script)
        self.assertIn("-Verb RunAs", ps_script)

    def test_client_honors_desktop_settings_custom_port_when_url_unset(self):
        from workspace import client as ws_client

        with tempfile.TemporaryDirectory() as td:
            settings_p = os.path.join(td, "desktop_settings.json")
            platform_paths.save_desktop_settings(
                {"bind_host": "127.0.0.1", "port": 9123, "lan_warning_acknowledged": False},
                path=settings_p,
            )
            with mock.patch.dict(os.environ, {"BAM_DESKTOP_SETTINGS": settings_p}, clear=False):
                os.environ.pop("BAM_WORKSPACE_PORT", None)
                os.environ.pop("BAM_WORKSPACE_URL", None)
                self.assertEqual(ws_client._default_port(), 9123)
                self.assertEqual(ws_client.base_url(), "http://127.0.0.1:9123")
                self.assertEqual(ws_client.base_url(port=8765), "http://127.0.0.1:8765")

                # BAM_WORKSPACE_URL overrides default discovery
                os.environ["BAM_WORKSPACE_URL"] = "http://127.0.0.1:9999/"
                self.assertEqual(ws_client.base_url(), "http://127.0.0.1:9999")

    def test_print_context_exposes_resolved_transport(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_p = os.path.join(td, "printers.json")
            with open(cfg_p, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": [
                        {
                            "id": "cloud-p1s",
                            "name": "Cloud P1S",
                            "model": "P1S",
                            "connection_mode": "cloud",
                            "serial": "01P00A000000001",
                            "bsgui_url": "http://127.0.0.1:8011",
                        },
                        {
                            "id": "lan-p1s",
                            "name": "LAN P1S",
                            "model": "P1S",
                            "connection_mode": "lan",
                            "ip": "192.168.1.44",
                            "serial": "01P00A000000002",
                            "access_code": "12345678",
                            "bsgui_url": "",
                        },
                    ],
                }, fh)
            env = {
                "BAM_STATE_DIR": td,
                "BAM_PRINTERS_CONFIG": cfg_p,
                "BAM_AMS_CACHE": os.path.join(td, "ams.json"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("BSGUI_URL", None)
                hub = ws_server.WorkspaceHub(persist_path=None)
                try:
                    with mock.patch.object(printers.sys, "platform", "win32"):
                        ctx_cloud = hub.get_print_context(printer_id="cloud-p1s")
                        self.assertEqual(ctx_cloud["resolved_transport"], "manual_handoff")
                        ctx_lan = hub.get_print_context(printer_id="lan-p1s")
                        self.assertEqual(ctx_lan["resolved_transport"], "lan_ftps")
                finally:
                    hub.printer_mgr.close()

    def test_a5_sendemail_code_http_error_returns_failure_not_needs_verification(self):
        """A5: HTTP 429/400 from sendemail/code must return ok=False, signed_in=False instead of needs_verification=True."""
        from cloud import bambu_cloud

        for err_code in (429, 400):
            def _fake_api(method, path, body=None, token=None, base=None, _c=err_code):
                if path == "/v1/user-service/user/login":
                    return 200, {"loginType": "verifyCode"}, {}
                if path == "/v1/user-service/user/sendemail/code":
                    return _c, {"message": "rate limited"}, {}
                return 404, {}, {}

            with mock.patch.object(bambu_cloud, "api", side_effect=_fake_api):
                res = bambu_cloud.start_login("user@example.com", "secret-pw")
            self.assertFalse(res["ok"])
            self.assertFalse(res.get("signed_in"))
            self.assertFalse(res.get("needs_verification"))
            self.assertIn(f"HTTP {err_code}", res.get("error", ""))

    def test_a6_concurrent_logout_aborts_in_flight_cloud_verify_commit(self):
        """A6: A concurrent POST /api/cloud/logout must fence off an in-flight /api/cloud/verify token write."""
        from cloud import bambu_cloud

        with tempfile.TemporaryDirectory() as td:
            tok_file = os.path.join(td, "cloud-token.json")
            env = {
                "BAM_STATE_DIR": td,
                "BAM_PRINTERS_CONFIG": os.path.join(td, "printers.json"),
                "BAMBU_CLOUD_TOKEN": tok_file,
            }
            verify_entered = threading.Event()
            allow_verify_resume = threading.Event()

            def _fake_api(method, path, body=None, token=None, base=None):
                if path == "/v1/user-service/user/login" and "password" in (body or {}):
                    return 200, {"loginType": "verifyCode"}, {}
                if path == "/v1/user-service/user/sendemail/code":
                    return 200, {"ok": True}, {}
                if path == "/v1/user-service/user/login" and "code" in (body or {}):
                    verify_entered.set()
                    allow_verify_resume.wait(timeout=5.0)
                    return 200, {"accessToken": "tok_raced_secret", "expiresIn": 3600}, {}
                if path == "/v1/design-user-service/my/preference":
                    return 200, {"uid": "u_race", "email": "race@example.com"}, {}
                if path == "/v1/iot-service/api/user/bind":
                    return 200, {"devices": []}, {}
                return 404, {}, {}

            with mock.patch.dict(os.environ, env, clear=False):
                hub = ws_server.WorkspaceHub(persist_path=None)
                srv, port = self._start_server(hub)
                try:
                    with mock.patch.object(bambu_cloud, "api", side_effect=_fake_api):
                        st_l, d_l = self._req(
                            port, "POST", "/api/cloud/login",
                            body={"email": "race@example.com", "password": "pw"},
                        )
                        self.assertEqual(st_l, 200)
                        self.assertTrue(d_l["needs_verification"])

                        verify_res = {}

                        def _run_verify():
                            verify_res["st"], verify_res["data"] = self._req(
                                port, "POST", "/api/cloud/verify",
                                body={"code": "123456"},
                            )

                        th = threading.Thread(target=_run_verify, daemon=True)
                        th.start()
                        self.assertTrue(verify_entered.wait(timeout=5.0), "verify did not enter network call")

                        # Concurrent logout bumps auth_gen while verify is in flight
                        st_out, d_out = self._req(port, "POST", "/api/cloud/logout", body={})
                        self.assertEqual(st_out, 200)
                        self.assertFalse(d_out["signed_in"])

                        allow_verify_resume.set()
                        th.join(timeout=5.0)

                        self.assertFalse(th.is_alive())
                        self.assertEqual(verify_res["st"], 409)
                        self.assertFalse(verify_res["data"]["ok"])
                        self.assertFalse(os.path.exists(tok_file), "raced verify must NOT write token after logout")

                        st_chk, d_chk = self._req(port, "GET", "/api/cloud/status")
                        self.assertEqual(st_chk, 200)
                        self.assertFalse(d_chk["signed_in"])
                        self.assertFalse(d_chk["pending_verification"])
                finally:
                    hub.printer_mgr.close()
                    srv.shutdown()
                    srv.server_close()

    def test_a9_save_modes_excludes_auto_off_no_ffmpeg_printers_across_restart(self):
        """A9: Saving one printer's mode while ffmpeg is absent must not persist another printer's implicit no-ffmpeg 'off'."""
        from workspace import video_recorder

        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "printers.json")
            auto_path = os.path.join(td, "automation.json")
            pm = printers.PrinterManager(
                printers=[
                    {"id": "p1", "name": "P1", "model": "P1S"},
                    {"id": "p2", "name": "P2", "model": "X1C"},
                ],
                config_path=cfg_path,
                ams_cache_path=os.path.join(td, "ams.json"),
            )
            try:
                # Startup without ffmpeg: both p1 and p2 default to implicit "off"
                with mock.patch.object(platform_paths, "find_ffmpeg", return_value=None):
                    vm1 = video_recorder.VideoRecorderManager(
                        pm, videos_dir=os.path.join(td, "videos"), config_path=auto_path,
                    )
                    self.assertEqual(vm1.get_mode("p1"), "off")
                    self.assertEqual(vm1.get_mode("p2"), "off")
                    # User explicitly sets p2 to "off" -> only p2 should be persisted!
                    vm1.set_mode("p2", "off")

                with open(auto_path, "r", encoding="utf-8") as fh:
                    saved = json.load(fh)
                self.assertEqual(saved.get("video_mode"), {"p2": "off"})

                # Restart with ffmpeg available: p1 gets default "hifps", p2 stays explicit "off"
                with mock.patch.object(platform_paths, "find_ffmpeg", return_value="/usr/bin/ffmpeg"):
                    vm2 = video_recorder.VideoRecorderManager(
                        pm, videos_dir=os.path.join(td, "videos"), config_path=auto_path,
                    )
                    self.assertEqual(vm2.get_mode("p1"), "hifps")
                    self.assertEqual(vm2.get_mode("p2"), "off")
            finally:
                pm.close()

    def test_workspace_and_bsgui_health_include_cached_freshness_fields(self):
        """Slice 5: GET /health in workspace and bsgui expose git_sha, started_at, python_version with zero per-request subprocess."""
        from gui import server as gui_server
        from http.server import ThreadingHTTPServer

        with tempfile.TemporaryDirectory(prefix="bam_health_fresh_") as td:
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG")}
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            cfg_p = os.path.join(td, "printers.json")
            with open(cfg_p, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)
            os.environ["BAM_PRINTERS_CONFIG"] = cfg_p
            ws_srv = None
            bs_srv = None
            try:
                hub = ws_server.WorkspaceHub()
                ws_srv = ThreadingHTTPServer(("127.0.0.1", 0), http_routes.make_handler(hub))
                ws_port = ws_srv.server_address[1]
                threading.Thread(target=ws_srv.serve_forever, daemon=True).start()

                bs_srv = gui_server.Server(("127.0.0.1", 0), gui_server.Handler)
                bs_port = bs_srv.server_address[1]
                threading.Thread(target=bs_srv.serve_forever, daemon=True).start()

                # Prime cache once, then assert zero subprocess.run calls on repeated /health hits
                _ = platform_paths.process_build_info()
                with mock.patch.object(platform_paths.subprocess, "run", side_effect=AssertionError("per-request subprocess forbidden")), \
                     mock.patch.object(gui_server.bsapp, "app_pid", return_value=None):
                    st_w, dw = self._req(ws_port, "GET", "/health")
                    self.assertEqual(st_w, 200)
                    self.assertTrue(dw["ok"])
                    self.assertEqual(dw["app"], "bambuild")
                    self.assertIn("git_sha", dw)
                    self.assertIsInstance(dw["started_at"], (int, float))
                    self.assertEqual(dw["python_version"], ".".join(str(x) for x in sys.version_info[:3]))

                    st_b, db = self._req(bs_port, "GET", "/health")
                    self.assertEqual(st_b, 200)
                    self.assertTrue(db["ok"])
                    self.assertEqual(db["app"], "bsgui")
                    self.assertEqual(db["git_sha"], dw["git_sha"])
                    self.assertEqual(db["started_at"], dw["started_at"])
                    self.assertEqual(db["python_version"], dw["python_version"])
            finally:
                if ws_srv is not None:
                    ws_srv.shutdown()
                    ws_srv.server_close()
                if bs_srv is not None:
                    bs_srv.shutdown()
                    bs_srv.server_close()
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
