#!/usr/bin/env python3
"""Cloud Multi-Model Qualification Suite (Layers 1, 2 & 3).

Offline end-to-end verification across all 16 official Bambu Lab printer models:
  - Layer 1: Real-wire Virtual Bambu Cloud E2E (HTTP /v1/iot-service/api/user/bind +
    TLS Cloud MQTT broker with real CA verification via SSL_CERT_FILE) covering 10
    distinct printer architectures from an empty printers.json, live telemetry,
    device controls, AMS mutations, and dynamic fleet lifecycle (hot-add, offline/
    online recovery, access-code rotation, unbind pruning, and loopback camera).
  - Layer 2: Real firmware golden payload corpus for all 16 official BBL.json models
    (product+model & model-code-only resolution, bit-packed dual-nozzle & device.ctc
    chamber temps, chamber-sensor stripping, AMS topologies, ipcam bitmasks/lists,
    and net.info IPv4/IPv6 LAN IP extraction).
  - Layer 3: All-16-model capability & BambuStudio profile resolution plus real
    PrintOrchestrator.start_print(dry_run=True) dispatch matrix over loopback bsgui.
"""
import copy
import json
import os
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from bambu_core import bambu_profiles, printer_specs
from cloud import bambu_cloud, camera as cloud_camera
from sim import virtual_cloud as vc
from sim import virtual_printer as vp
from workspace import auto_power, print_pipeline, printers


def _le_ipv4_int(ip_str):
    return struct.unpack("<I", socket.inet_aton(ip_str))[0]


def _pack_temp(current_c, target_c):
    return ((int(target_c) & 0xFFFF) << 16) | (int(current_c) & 0xFFFF)


def _multi_ams_plus_ht():
    """2x 4-slot AMS (A1..A4, B1..B4) + 1x AMS-HT (unit 128 -> HT1)."""
    u0, _ = vp.build_ams_topology("ams_2")
    u0.append({
        "id": "128",
        "humidity": "5",
        "humidity_raw": "12",
        "temp": "27.5",
        "info": "4",
        "dry_time": 0,
        "tray": vp._make_trays(1, offset=7),
    })
    return u0


def _coexisting_ams_and_rack(rack_preset):
    """Regular 4-slot AMS (unit 0 -> A1..A4) + coexisting rack (unit 33/32 -> R1..R7 / R1..R9)."""
    reg_units, _ = vp.build_ams_topology("ams_1")
    rack_units, rack_info = vp.build_ams_topology(rack_preset)
    return reg_units + rack_units, rack_info


class _EnvGuard:
    """Context manager to cleanly set and restore environment variables."""

    def __init__(self, updates):
        self._updates = dict(updates)
        self._prev = {}

    def __enter__(self):
        for k, v in self._updates.items():
            self._prev[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = str(v)
        return self

    def __exit__(self, exc_type, exc, tb):
        for k, old in self._prev.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old
        return False


class _MockBsguiServer:
    """Minimal loopback HTTP server capturing POST /action requests from PrinterManager."""

    def __init__(self):
        self.requests = []
        self._lock = threading.Lock()
        self._httpd = None
        self._thread = None
        self.port = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        srv_self = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    body = {}
                with srv_self._lock:
                    srv_self.requests.append({"path": self.path, "body": body})
                resp = json.dumps({"ok": True, "dry_run": bool(body.get("dry_run")), "transport": "bsgui"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        class _HTTP(_QuietHTTPMixin, ThreadingHTTPServer):
            pass

        self._httpd = _HTTP(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self):
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False


class _QuietHTTPMixin:
    allow_reuse_address = True
    daemon_threads = True


# ==============================================================================
# LAYER 1: Real Wire Virtual Bambu Cloud E2E (10 Distinct Architectures)
# ==============================================================================

class TestLayer1VirtualCloudWireE2E(unittest.TestCase):
    """Full real-wire Cloud E2E: HTTP bind + TLS MQTT + PrinterManager + dynamic fleet lifecycle."""

    def test_auth_rejection_http_401_and_mqtt_connack_4(self):
        """VirtualBambuCloud rejects wrong Bearer token (HTTP 401) and wrong MQTT creds (CONNACK 4)."""
        with vc.VirtualBambuCloud(uid="777001", access_token="good_cloud_token_01") as cloud:
            cloud.add_printer("P1S", name="Auth P1S")

            # 1. HTTP /v1/iot-service/api/user/bind rejects bad Bearer token with 401
            req = urllib.request.Request(
                cloud.api_url + "/v1/iot-service/api/user/bind",
                headers={"Authorization": "Bearer wrong_token_99"},
                method="GET",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5.0)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # 2. TLS MQTT broker verifies CA natively via SSL_CERT_FILE and returns CONNACK(4) on bad creds
            with _EnvGuard(cloud.env_vars()):
                raw = socket.create_connection(cloud.mqtt_address, timeout=5.0)
                tls_sock = ssl.create_default_context().wrap_socket(raw, server_hostname=cloud.mqtt_host)
                try:
                    tls_sock.settimeout(5.0)
                    tls_sock.sendall(bambu_cloud.pkt_connect("test-bad", "u_777001", "wrong_token_99"))
                    typ, _, body = bambu_cloud.read_packet(tls_sock)
                    self.assertEqual(typ, 2)  # CONNACK
                    self.assertEqual(body[1], 4)  # bad username/password
                finally:
                    tls_sock.close()

    def test_ten_model_cloud_fleet_sync_telemetry_controls_and_lifecycle(self):
        """Discover 10 cloud models from empty printers.json, verify TLS MQTT telemetry, controls, and fleet mutations."""
        with tempfile.TemporaryDirectory(prefix="bam-l1-cloud-") as td:
            cfg_path = os.path.join(td, "printers.json")
            ams_path = os.path.join(td, "ams_cache.json")
            tok_path = os.path.join(td, "cloud-token.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)

            with vc.VirtualBambuCloud(uid="88001122", access_token="sim_fleet_token_l1") as cloud:
                # Register 10 distinct model architectures with authentic BBL.json model codes
                fleet_defs = [
                    ("A1_MINI", "Fleet A1 mini", "ams_lite", None, "tls_jpeg"),
                    ("A1", "Fleet A1", "ams_lite", None, None),
                    ("P1P", "Fleet P1P", "none", None, None),
                    ("P1S", "Fleet P1S", "ams_1", None, None),
                    ("P2S", "Fleet P2S", "ams_2pro", None, None),
                    ("P3C", "Fleet P3C", "ams_3p", None, None),
                    ("X1C", "Fleet X1C", "ams_1", None, None),
                    ("H2D", "Fleet H2D", None, _multi_ams_plus_ht(), None),
                    ("H2C", "Fleet H2C", "ams_2pro_ht", None, None),
                    ("H3C", "Fleet H3C", "ams_3h", None, None),
                ]
                devs_by_model = {}
                for model, name, preset, custom_units, cam_mode in fleet_defs:
                    dev = cloud.add_printer(
                        model,
                        name=name,
                        ams_preset=preset,
                        ams_units=custom_units,
                        camera_mode=cam_mode,
                        camera_fps=10.0,
                    )
                    devs_by_model[model] = dev

                cloud.write_token_file(tok_path)

                with _EnvGuard(cloud.env_vars(token_path=tok_path)):
                    pm = printers.PrinterManager(config_path=cfg_path, ams_cache_path=ams_path)
                    try:
                        self.assertEqual(pm.printers, [])

                        # 1. Sync all 10 printers from Bambu Cloud HTTP /user/bind
                        sync_res = pm.sync_cloud_printers(force=True)
                        self.assertTrue(sync_res["ok"])
                        self.assertTrue(sync_res["synced"])
                        self.assertEqual(sync_res["cloud_count"], 10)
                        self.assertEqual(len(sync_res["added"]), 10)
                        self.assertEqual(len(pm.printers), 10)

                        # Verify persisted printers.json NEVER leaks any dev_access_code
                        with open(cfg_path, encoding="utf-8") as fh:
                            disk_text = fh.read()
                        for dev in devs_by_model.values():
                            self.assertNotIn(dev.state.access_code, disk_text)

                        pr_by_model = {p["model"]: p for p in pm.printers}
                        self.assertEqual(set(pr_by_model.keys()), set(devs_by_model.keys()))

                        # Verify exact synced metadata & capability SSOT for all 10 models
                        for model, pr in pr_by_model.items():
                            caps = printer_specs.printer_capabilities_for_model(model)
                            self.assertEqual(pr["source"], "cloud")
                            self.assertIsNone(pr["smart_plug_id"])
                            self.assertNotIn("access_code", pr)
                            self.assertEqual(pr["bed_mm"], list(caps["bed_mm"]))
                            self.assertEqual(pr["max_z_mm"], float(caps["max_z_mm"]))
                            self.assertEqual(pr["plate_family"], caps["plate_family"])
                            self.assertEqual(pr["camera_protocol"], caps["camera_protocol"])
                            self.assertEqual(pr["capabilities"]["enclosed"], caps["enclosed"])
                            self.assertEqual(pr["capabilities"]["chamber_sensor"], caps["chamber_sensor"])
                            self.assertEqual(pr["capabilities"]["chamber_heater"], caps["chamber_heater"])

                        # 2. Verify live TLS Cloud MQTT telemetry for ALL 10 models via pm.get_status()
                        no_chamber_sensor_models = {"A1_MINI", "A1", "P1P", "P1S"}
                        dual_nozzle_models = {"H2D", "H2C", "H3C"}

                        statuses = {}
                        for model, pr in pr_by_model.items():
                            st = pm.get_status(pr, include_plug=True, overrides={})
                            statuses[model] = st
                            self.assertTrue(st["connected"], f"{model} must be connected over TLS Cloud MQTT")
                            self.assertEqual(st["state"], "IDLE", f"{model} expected IDLE")
                            self.assertAlmostEqual(st["temperatures"]["bed"], 23.5, places=1)
                            self.assertAlmostEqual(st["temperatures"]["nozzle"], 24.0, places=1)

                            # Dual-nozzle check
                            if model in dual_nozzle_models:
                                self.assertIsNotNone(st["temperatures"]["nozzle_right"], f"{model} missing nozzle_right")
                            else:
                                self.assertIsNone(st["temperatures"]["nozzle_right"], f"{model} unexpected nozzle_right")

                            # Bogus 5°C stripped on P1/A1, real chamber preserved on sensor-equipped models
                            if model in no_chamber_sensor_models:
                                self.assertIsNone(st["temperatures"]["chamber"], f"{model} must strip bogus 5C chamber")
                            else:
                                self.assertAlmostEqual(
                                    st["temperatures"]["chamber"], 25.0, places=1,
                                    msg=f"{model} must preserve real chamber temp",
                                )

                            # net.info LAN IP extracted by BambuCloudMqttHub
                            expected_ip = devs_by_model[model].lan_ip
                            self.assertEqual(pm._cloud_hub.get_lan_ip(pr["serial"]), expected_ip)

                        # Verify exact AMS topology slot decoding across all families (filtering EXT)
                        def _ams_slots(m):
                            return [t["slot"] for t in statuses[m]["trays"] if t["slot"] != "EXT"]

                        self.assertEqual(_ams_slots("A1_MINI"), ["A1", "A2", "A3", "A4"])
                        self.assertEqual(statuses["A1_MINI"]["trays"][0]["ams_type"], "ams_lite")
                        self.assertEqual(_ams_slots("A1"), ["A1", "A2", "A3", "A4"])
                        self.assertEqual(_ams_slots("P1P"), [])
                        self.assertEqual(_ams_slots("P1S"), ["A1", "A2", "A3", "A4"])
                        self.assertEqual(statuses["P2S"]["trays"][0]["ams_type"], "ams_2_pro")
                        self.assertEqual(_ams_slots("P3C"), [f"A{i}" for i in range(1, 8)])
                        self.assertEqual(
                            _ams_slots("H2D"),
                            ["A1", "A2", "A3", "A4", "B1", "B2", "B3", "B4", "HT1"],
                        )
                        self.assertEqual(
                            _ams_slots("H2C"),
                            ["A1", "A2", "A3", "A4", "HT1", "HT2"],
                        )
                        self.assertEqual(_ams_slots("H3C"), [f"A{i}" for i in range(1, 10)])

                        # Verify optional loopback TLS JPEG camera works on cloud-bound A1_MINI
                        a1m_dev = devs_by_model["A1_MINI"]
                        self.assertIsNotNone(a1m_dev.camera_port)
                        cam_gen = cloud_camera.tls_jpeg_frames(
                            ip="127.0.0.1",
                            code=a1m_dev.state.access_code,
                            port=a1m_dev.camera_port,
                            timeout=3.0,
                        )
                        try:
                            frame = next(cam_gen)
                            self.assertTrue(frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9"))
                        finally:
                            cam_gen.close()

                        # 3. Real Cloud MQTT device controls across model families
                        pr_p1s = pr_by_model["P1S"]
                        pr_a1m = pr_by_model["A1_MINI"]
                        pr_h2d = pr_by_model["H2D"]
                        pr_h3c = pr_by_model["H3C"]

                        # Light on/off on P1S
                        pm.set_light(pr_p1s, False)
                        self.assertFalse(pm.get_status(pr_p1s, include_plug=False)["chamber_light"])
                        pm.set_light(pr_p1s, True)
                        self.assertTrue(pm.get_status(pr_p1s, include_plug=False)["chamber_light"])

                        # Bed temp + nozzle temp (left & right) + active chamber temp on H2D & H3C
                        pm.set_bed_temp(pr_h2d, 70)
                        pm.set_nozzle_temp(pr_h2d, 225, nozzle="left")
                        pm.set_nozzle_temp(pr_h2d, 215, nozzle="right")
                        pm.set_chamber_temp(pr_h2d, 55)
                        st_h2d = pm.get_status(pr_h2d, include_plug=False)
                        self.assertEqual(st_h2d["temperatures"]["bed_target"], 70.0)
                        self.assertEqual(st_h2d["temperatures"]["nozzle_target"], 225.0)
                        self.assertEqual(st_h2d["temperatures"]["nozzle_right_target"], 215.0)
                        self.assertEqual(st_h2d["temperatures"]["chamber_target"], 55.0)

                        pm.set_nozzle_temp(pr_h3c, 230, nozzle="left")
                        pm.set_nozzle_temp(pr_h3c, 205, nozzle="right")
                        pm.set_chamber_temp(pr_h3c, 50)
                        st_h3c = pm.get_status(pr_h3c, include_plug=False)
                        self.assertEqual(st_h3c["temperatures"]["nozzle_target"], 230.0)
                        self.assertEqual(st_h3c["temperatures"]["nozzle_right_target"], 205.0)
                        self.assertEqual(st_h3c["temperatures"]["chamber_target"], 50.0)

                        # Active chamber heater MUST be rejected on P1S & A1_MINI (no chamber heater)
                        with self.assertRaises(ValueError):
                            pm.set_chamber_temp(pr_p1s, 45)
                        with self.assertRaises(ValueError):
                            pm.set_chamber_temp(pr_a1m, 45)
                        # Right nozzle MUST be rejected on single-nozzle P1S
                        with self.assertRaises(ValueError):
                            pm.set_nozzle_temp(pr_p1s, 210, nozzle="right")

                        # Fans (part, aux, chamber) over Cloud MQTT
                        pm.set_fan(pr_p1s, "part", 80)
                        pm.set_fan(pr_p1s, "aux", 60)
                        pm.set_fan(pr_p1s, "chamber", 40)
                        st_fan = pm.get_status(pr_p1s, include_plug=False)
                        self.assertGreater(st_fan["fans"]["part"], 70.0)
                        self.assertGreater(st_fan["fans"]["aux"], 50.0)
                        self.assertGreater(st_fan["fans"]["chamber"], 30.0)

                        # AMS color/preset sync via ams_set_best_effort across P1S, H2D (B2 + HT1), and H3C (A9)
                        r_p1s_ams = pm.ams_set_best_effort(pr_p1s, "A1", "11AA22", "Bambu", "Bambu PETG HF")
                        self.assertTrue(r_p1s_ams["ok"])
                        t_p1s_a1 = next(t for t in pm.get_status(pr_p1s, include_plug=False, overrides={})["trays"] if t["slot"] == "A1")
                        self.assertEqual(t_p1s_a1["color_hex"].upper(), "#11AA22")
                        self.assertEqual(t_p1s_a1["material"], "PETG")

                        r_h2d_ht = pm.ams_set_best_effort(pr_h2d, "HT1", "AABBCC", "Bambu", "Bambu ABS")
                        self.assertTrue(r_h2d_ht["ok"])
                        t_h2d_ht1 = next(t for t in pm.get_status(pr_h2d, include_plug=False, overrides={})["trays"] if t["slot"] == "HT1")
                        self.assertEqual(t_h2d_ht1["color_hex"].upper(), "#AABBCC")
                        self.assertEqual(t_h2d_ht1["material"], "ABS")

                        r_h3c_a9 = pm.ams_set_best_effort(pr_h3c, "A9", "DD5500", "Bambu", "Bambu PLA Matte")
                        self.assertTrue(r_h3c_a9["ok"])
                        t_h3c_a9 = next(t for t in pm.get_status(pr_h3c, include_plug=False, overrides={})["trays"] if t["slot"] == "A9")
                        self.assertEqual(t_h3c_a9["color_hex"].upper(), "#DD5500")
                        self.assertEqual(t_h3c_a9["material"], "PLA")

                        # Pause / resume / stop over real Cloud MQTT
                        devs_by_model["P1S"].state.inject_fault({"gcode_state": "RUNNING", "layer_num": 5, "total_layer_num": 20})
                        pm.control_print(pr_p1s, "pause")
                        self.assertEqual(pm.get_status(pr_p1s, include_plug=False)["state"], "PAUSE")
                        pm.control_print(pr_p1s, "resume")
                        self.assertEqual(pm.get_status(pr_p1s, include_plug=False)["state"], "RUNNING")
                        pm.control_print(pr_p1s, "stop")
                        self.assertEqual(pm.get_status(pr_p1s, include_plug=False)["state"], "IDLE")

                        # 4. Dynamic Fleet Lifecycle: Hot-add A2L (N9) & X1E (C13) mid-session
                        dev_a2l = cloud.add_printer("A2L", name="Hot A2L", ams_preset="ams_lite")
                        dev_x1e = cloud.add_printer("X1E", name="Hot X1E", ams_preset="ams_1")
                        sync_hot = pm.sync_cloud_printers(force=True)
                        self.assertTrue(sync_hot["ok"])
                        self.assertEqual(len(sync_hot["added"]), 2)
                        self.assertEqual(len(pm.printers), 12)

                        pr_a2l = next(p for p in pm.printers if p["serial"] == dev_a2l.serial)
                        pr_x1e = next(p for p in pm.printers if p["serial"] == dev_x1e.serial)
                        self.assertEqual(pr_a2l["model"], "A2L")
                        self.assertEqual(pr_x1e["model"], "X1E")

                        st_a2l = pm.get_status(pr_a2l, include_plug=False)
                        st_x1e = pm.get_status(pr_x1e, include_plug=False)
                        self.assertTrue(st_a2l["connected"] and st_a2l["state"] == "IDLE")
                        self.assertIsNone(st_a2l["temperatures"]["chamber"])  # A2L has no chamber sensor
                        self.assertTrue(st_x1e["connected"] and st_x1e["state"] == "IDLE")
                        self.assertAlmostEqual(st_x1e["temperatures"]["chamber"], 25.0, places=1)
                        pm.set_chamber_temp(pr_x1e, 55)
                        self.assertEqual(pm.get_status(pr_x1e, include_plug=False)["temperatures"]["chamber_target"], 55.0)

                        # 5. Access-code rotation propagates in memory only (never written to printers.json)
                        cloud.rotate_access_code(dev_x1e.serial, "ROTATED99")
                        pm.sync_cloud_printers(force=True)
                        self.assertEqual(pm._cloud_access_codes.get(dev_x1e.serial), "ROTATED99")
                        with open(cfg_path, encoding="utf-8") as fh:
                            self.assertNotIn("ROTATED99", fh.read())

                        # 6. Mark printer offline (via /user/bind without MQTT OFFLINE packet) -> reflects offline;
                        #    mark back online -> recovers automatically via pushall!
                        cloud.set_online(dev_a2l.serial, False, broadcast=False)
                        pm.sync_cloud_printers(force=True)
                        st_a2l_off = pm.get_status(pr_a2l, include_plug=False)
                        self.assertFalse(st_a2l_off["connected"])
                        self.assertEqual(st_a2l_off["state"], "OFFLINE")

                        cloud.set_online(dev_a2l.serial, True, broadcast=False)
                        pm.sync_cloud_printers(force=True)
                        # Wait briefly for hub's _pending_pushall loop to receive live status
                        recovered = False
                        for _ in range(25):
                            st_try = pm.get_status(pr_a2l, include_plug=False)
                            if st_try["connected"] and st_try["state"] == "IDLE":
                                recovered = True
                                break
                            time.sleep(0.1)
                        self.assertTrue(recovered, "A2L must recover online automatically after online_hint False->True")

                        # Also test direct MQTT offline/online broadcast on X1E
                        cloud.set_online(dev_x1e.serial, False, broadcast=True)
                        time.sleep(0.15)
                        self.assertFalse(pm.get_status(pr_x1e, include_plug=False)["connected"])
                        cloud.set_online(dev_x1e.serial, True, broadcast=True)
                        time.sleep(0.15)
                        self.assertTrue(pm.get_status(pr_x1e, include_plug=False)["connected"])

                        # 7. Unbind printer -> sync_cloud_printers() prunes it cleanly and removes resources
                        cloud.remove_printer(dev_a2l.serial)
                        sync_prune = pm.sync_cloud_printers(force=True)
                        self.assertTrue(sync_prune["ok"])
                        self.assertEqual(sync_prune["removed"], [pr_a2l["id"]])
                        self.assertFalse(pm.has_printer(pr_a2l["id"]))
                        self.assertNotIn(dev_a2l.serial, pm._cloud_access_codes)
                        self.assertNotIn(dev_a2l.serial, pm._cloud_online_hints)
                        self.assertEqual(len(pm.printers), 11)
                    finally:
                        pm.close()


# ==============================================================================
# LAYER 2: Real Firmware Golden Payload Corpus (All 16 Official BBL.json Models)
# ==============================================================================

class TestLayer2FirmwareGoldenCorpus(unittest.TestCase):
    """Golden firmware payload normalization across all 16 official BBL.json models."""

    OFFICIAL_16_BBL_PAIRS = (
        ("A1_MINI", "Bambu Lab A1 mini", "A1 mini", "N1"),
        ("A1", "Bambu Lab A1", "A1", "N2S"),
        ("P1P", "Bambu Lab P1P", "P1P", "C11"),
        ("P1S", "Bambu Lab P1S", "P1S", "C12"),
        ("P2S", "Bambu Lab P2S", "P2S", "N7"),
        ("P3C", "Bambu Lab P3C", "P3C", "N11"),
        ("X1C", "Bambu Lab X1 Carbon", "X1 Carbon", "BL-P001"),
        ("X1", "Bambu Lab X1", "X1", "BL-P002"),
        ("X1E", "Bambu Lab X1E", "X1E", "C13"),
        ("X2D", "Bambu Lab X2D", "X2D", "N6"),
        ("A2L", "Bambu Lab A2L", "A2L", "N9"),
        ("H2S", "Bambu Lab H2S", "H2S", "O1S"),
        ("H2D", "Bambu Lab H2D", "H2D", "O1D"),
        ("H2D_PRO", "Bambu Lab H2D Pro", "H2D Pro", "O1E"),
        ("H2C", "Bambu Lab H2C", "H2C", "O1C2"),
        ("H3C", "Bambu Lab H3C", "H3C", "N10"),
    )

    def test_all_16_bbl_json_model_resolution_pairs(self):
        """All 16 BBL.json (dev_product_name, dev_model_name) pairs resolve identically with or without product name."""
        self.assertEqual(len(self.OFFICIAL_16_BBL_PAIRS), 16)
        self.assertEqual(
            {row[0] for row in self.OFFICIAL_16_BBL_PAIRS},
            set(printer_specs.PRINTER_MODEL_CAPABILITIES.keys()),
        )
        for canonical, full_prod, short_prod, model_code in self.OFFICIAL_16_BBL_PAIRS:
            self.assertEqual(printer_specs.resolve_printer_model(full_prod, model_code), canonical)
            self.assertEqual(printer_specs.resolve_printer_model(short_prod, model_code), canonical)
            self.assertEqual(
                printer_specs.resolve_printer_model("", model_code),
                canonical,
                f"model_code-only fallback failed for {model_code} -> {canonical}",
            )

    def test_bitpacked_dual_nozzle_and_device_ctc_chamber_temps(self):
        """Bit-packed device.extruder.info & device.ctc.info.temp decode accurately across H2D/H2D_PRO/H2C/H3C/X2D."""
        for model in ("H2D", "H2D_PRO", "H2C", "H3C", "X2D"):
            raw = {
                "command": "push_status",
                "gcode_state": "RUNNING",
                "bed_temper": 80.0,
                "bed_target_temper": 80.0,
                # Omit top-level nozzle_temper & chamber_temper to test pure device.* firmware payload!
                "device": {
                    "extruder": {
                        "state": 1,
                        "info": [
                            {"id": 0, "temp": _pack_temp(218, 220)},
                            {"id": 1, "temp": _pack_temp(204, 215)},
                        ],
                    },
                    "ctc": {
                        "info": {
                            "temp": _pack_temp(48, 55),
                        }
                    },
                },
            }
            st = bambu_cloud.normalize_push_status(raw, model=model, serial=f"SN_{model}", connected=True)
            temps = st["temperatures"]
            self.assertEqual(st["active_nozzle"], 1, f"{model} active_nozzle")
            self.assertEqual(temps["nozzle"], 218.0, f"{model} left nozzle actual")
            self.assertEqual(temps["nozzle_target"], 220.0, f"{model} left nozzle target")
            self.assertEqual(temps["nozzle_right"], 204.0, f"{model} right nozzle actual")
            self.assertEqual(temps["nozzle_right_target"], 215.0, f"{model} right nozzle target")
            self.assertEqual(temps["chamber"], 48.0, f"{model} device.ctc chamber actual")
            self.assertEqual(temps["chamber_target"], 55.0, f"{model} device.ctc chamber target")

    def test_device_ctc_zero_target_overrides_stale_top_level_chamber_and_target(self):
        """Zero-target device.ctc.info.temp (<=0xFFFF) overrides stale chamber_temper & ctc.info.target to target=0.0."""
        raw = {
            "command": "push_status",
            "gcode_state": "IDLE",
            "chamber_temper": 50.0,
            "ctc": {
                "info": {
                    "target": 55,
                },
            },
            "device": {
                "ctc": {
                    "info": {
                        "temp": 48,
                    },
                },
            },
        }
        st = bambu_cloud.normalize_push_status(raw, model="H2D", serial="SN_H2D_ZERO", connected=True)
        temps = st["temperatures"]
        self.assertEqual(temps["chamber"], 48.0)
        self.assertEqual(temps["chamber_target"], 0.0)

    def test_chamber_sensor_stripping_across_all_16_models(self):
        """P1/A1/A2L strip hardcoded 5C placeholder; all sensor-equipped models preserve real chamber_temper."""
        no_sensor = {"P1S", "P1P", "A1", "A1_MINI", "A2L"}
        for model in printer_specs.PRINTER_MODEL_CAPABILITIES:
            raw = {"gcode_state": "RUNNING", "chamber_temper": 5.0 if model in no_sensor else 37.5}
            st = bambu_cloud.normalize_push_status(raw, model=model, serial=f"SN_{model}", connected=True)
            if model in no_sensor:
                self.assertIsNone(st["temperatures"]["chamber"], f"{model} must strip 5C placeholder")
            else:
                self.assertEqual(st["temperatures"]["chamber"], 37.5, f"{model} must keep real chamber temp")

    def test_golden_ams_topologies_and_vt_tray(self):
        """Normalize AMS Lite, Multi-AMS (A+B), AMS-HT (id=128), P3C 7-slot, H3C 9-slot, and vt_tray."""
        pm = printers.PrinterManager(printers=[])

        # 1. AMS Lite (A1/A1_MINI)
        st_lite = bambu_cloud.normalize_push_status(
            {
                "gcode_state": "IDLE",
                "ams": {
                    "ams": [{
                        "id": "0", "info": "2", "humidity": "3", "humidity_raw": "34", "temp": "23.0",
                        "tray": [
                            {"id": str(i), "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 80}
                            for i in range(4)
                        ],
                    }],
                    "tray_now": "2",
                },
                "vt_tray": {"id": "254", "tray_type": "TPU", "tray_color": "00FF00FF"},
            },
            model="A1_MINI", serial="SN_A1M", connected=True,
        )
        trays_lite = pm._parse_trays(st_lite)
        self.assertEqual([t["slot"] for t in trays_lite], ["A1", "A2", "A3", "A4"])
        self.assertEqual(trays_lite[0]["ams_type"], "ams_lite")
        self.assertEqual(printer_specs.format_tray_now(st_lite["tray_now"], st_lite["ams"]), "A3")
        self.assertEqual(st_lite["vt_tray"]["tray_type"], "TPU")

        # 2. Multi-AMS (A+B) + AMS-HT (id=128)
        st_multi = bambu_cloud.normalize_push_status(
            {
                "gcode_state": "IDLE",
                "ams": {"ams": _multi_ams_plus_ht(), "tray_now": "128"},
            },
            model="H2D", serial="SN_H2D", connected=True,
        )
        trays_multi = pm._parse_trays(st_multi)
        self.assertEqual([t["slot"] for t in trays_multi], ["A1", "A2", "A3", "A4", "B1", "B2", "B3", "B4", "HT1"])
        self.assertEqual(printer_specs.format_tray_now(st_multi["tray_now"], st_multi["ams"]), "HT1")

        # 3. P3C 7-slot rack (standalone -> A1..A7; coexisting with unit 0 -> A1..A4, R1..R7)
        p3c_units, p3c_rack = vp.build_ams_topology("ams_3p")
        st_p3c = bambu_cloud.normalize_push_status(
            {
                "gcode_state": "IDLE",
                "ams": {"ams": p3c_units, "tray_now": "4"},
                "device": {"extruder": {"state": 4, "info": p3c_rack}},
            },
            model="P3C", serial="SN_P3C", connected=True,
        )
        trays_p3c = pm._parse_trays(st_p3c)
        self.assertEqual([t["slot"] for t in trays_p3c], [f"A{i}" for i in range(1, 8)])
        self.assertTrue(all(t["in_hotend"] is True for t in trays_p3c))
        self.assertEqual(printer_specs.format_tray_now(st_p3c["tray_now"], st_p3c["ams"]), "A5")

        # 4. H3C 9-slot rack coexisting with regular AMS unit 0 -> A1..A4 + R1..R9
        co_units, co_rack = _coexisting_ams_and_rack("ams_3h")
        st_h3c = bambu_cloud.normalize_push_status(
            {
                "gcode_state": "IDLE",
                "ams": {"ams": co_units, "tray_now": str((32 << 8) | 7)},
                "device": {"extruder": {"state": 0, "info": co_rack}},
            },
            model="H3C", serial="SN_H3C", connected=True,
        )
        trays_h3c = pm._parse_trays(st_h3c)
        self.assertEqual(
            [t["slot"] for t in trays_h3c],
            ["A1", "A2", "A3", "A4"] + [f"R{i}" for i in range(1, 10)],
        )
        self.assertEqual(printer_specs.format_tray_now(st_h3c["tray_now"], st_h3c["ams"]), "R8")

    def test_ipcam_support_liveview_cams_bitmask_and_list_filtering(self):
        """ipcam.support_liveview_cams filters cameras for BOTH integer bitmasks and explicit ID lists."""
        # Bitmask form (bit 0=liveview, bit 1=nozzle, bit 2=birdseye)
        st_b1 = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "ipcam": {"support_liveview_cams": 1}},
            model="H2D", serial="SN_CAM", connected=True,
        )
        self.assertEqual(st_b1["cameras"], ["liveview"])

        st_b5 = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "ipcam": {"support_liveview_cams": 5}},
            model="H2D", serial="SN_CAM", connected=True,
        )
        self.assertEqual(st_b5["cameras"], ["liveview", "birdseye"])

        st_b7 = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "ipcam": {"support_liveview_cams": 7}},
            model="H2D", serial="SN_CAM", connected=True,
        )
        self.assertEqual(st_b7["cameras"], ["liveview", "nozzle", "birdseye"])

        # List form
        st_l1 = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "ipcam": {"support_liveview_cams": [1]}},
            model="H2D", serial="SN_CAM", connected=True,
        )
        self.assertEqual(st_l1["cameras"], ["liveview"])

        st_l13 = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "ipcam": {"support_liveview_cams": [1, 3]}},
            model="H2D", serial="SN_CAM", connected=True,
        )
        self.assertEqual(st_l13["cameras"], ["liveview", "birdseye"])

        st_l123 = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "ipcam": {"support_liveview_cams": [1, 2, 3]}},
            model="H2D", serial="SN_CAM", connected=True,
        )
        self.assertEqual(st_l123["cameras"], ["liveview", "nozzle", "birdseye"])

    def test_net_info_ipv4_and_ipv6_lan_ip_extraction(self):
        """extract_lan_ip_from_print skips IPv6/loopback/public entries and extracts strict RFC1918 IPv4."""
        # IPv6 entry followed by little-endian int RFC1918 IPv4
        p_mixed = {
            "net": {
                "info": [
                    {"ip": "fe80::1a2b:3c4d:5e6f:7080"},
                    {"ip": "fd12:3456:789a::1"},
                    {"ip": _le_ipv4_int("192.168.42.19")},
                ]
            }
        }
        self.assertEqual(bambu_cloud.extract_lan_ip_from_print(p_mixed), "192.168.42.19")

        # String-encoded little-endian uint32 and dotted IPv4
        self.assertEqual(
            bambu_cloud.extract_lan_ip_from_print({"net": {"info": [{"ip": str(_le_ipv4_int("172.16.8.4"))}]}}),
            "172.16.8.4",
        )
        self.assertEqual(
            bambu_cloud.extract_lan_ip_from_print({"net": {"info": [{"ip": "10.0.1.77"}]}}),
            "10.0.1.77",
        )

        # IPv6-only returns None safely without throwing
        self.assertIsNone(
            bambu_cloud.extract_lan_ip_from_print({"net": {"info": [{"ip": "fe80::1"}, {"ip": "2001:db8::1"}]}})
        )


# ==============================================================================
# LAYER 3: All-16-Model Profile Resolution & Cloud PrintOrchestrator Dry-Run Matrix
# ==============================================================================

class TestLayer3ProfilesAndOrchestratorDryRun(unittest.TestCase):
    """Verify all 16 model specs/profiles and Cloud PrintOrchestrator.start_print(dry_run=True) dispatch."""

    def test_all_16_models_capabilities_and_bambu_studio_profiles(self):
        """All 16 PRINTER_MODEL_CAPABILITIES entries have complete metadata and resolve BambuStudio profiles."""
        self.assertEqual(len(printer_specs.PRINTER_MODEL_CAPABILITIES), 16)
        bbl_dir = bambu_profiles.bambu_system_profile_dir()

        for model_key, caps in printer_specs.PRINTER_MODEL_CAPABILITIES.items():
            self.assertTrue(caps.get("slicer_machine_name"), f"{model_key} missing slicer_machine_name")
            self.assertTrue(caps.get("process_preset_tag"), f"{model_key} missing process_preset_tag")
            self.assertTrue(caps.get("filament_preset_tag"), f"{model_key} missing filament_preset_tag")
            self.assertEqual(len(caps.get("bed_mm") or ()), 2, f"{model_key} invalid bed_mm")
            self.assertEqual(len(caps.get("exclude_mm") or ()), 4, f"{model_key} invalid exclude_mm")
            self.assertIn(caps.get("plate_family"), ("a1_mini", "p_series", "p2s", "h_series"))
            self.assertTrue(caps.get("cameras"), f"{model_key} missing cameras")
            self.assertIsInstance(caps.get("enclosed"), bool, f"{model_key} enclosed must be bool")
            self.assertIsInstance(caps.get("chamber_sensor"), bool, f"{model_key} chamber_sensor must be bool")

            if bbl_dir:
                m_preset = f"{caps['slicer_machine_name']} 0.4 nozzle"
                p_preset = f"0.20mm Standard @BBL {caps['process_preset_tag']}"
                m_res = bambu_profiles.resolve_machine_preset(m_preset)
                p_res = bambu_profiles.resolve_process_preset(p_preset)
                f_res = bambu_profiles.resolve_filament_preset("Bambu PLA Basic", printer_model=model_key)
                self.assertTrue(m_res, f"Failed resolving machine preset {m_preset!r} for {model_key}")
                self.assertTrue(p_res, f"Failed resolving process preset {p_preset!r} for {model_key}")
                self.assertTrue(f_res, f"Failed resolving PLA filament preset for {model_key}")

    def test_cloud_orchestrator_dry_run_dispatch_matrix(self):
        """PrintOrchestrator.start_print(dry_run=True) dispatches exact POST /action payloads across cloud models."""
        with tempfile.TemporaryDirectory(prefix="bam-l3-orch-") as td:
            cfg_path = os.path.join(td, "printers.json")
            ams_path = os.path.join(td, "ams_cache.json")
            tok_path = os.path.join(td, "cloud-token.json")
            sliced_3mf = os.path.join(td, "test_plate.gcode.3mf")
            with open(sliced_3mf, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)

            p3c_units, p3c_rack = _coexisting_ams_and_rack("ams_3p")
            h3c_units, h3c_rack = _coexisting_ams_and_rack("ams_3h")

            with _MockBsguiServer() as bsgui, vc.VirtualBambuCloud(
                uid="99001122", access_token="sim_orch_token_l3"
            ) as cloud:
                cloud.add_printer("A1_MINI", name="Orch A1 mini", ams_preset="ams_lite")
                cloud.add_printer("P1S", name="Orch P1S", ams_preset="ams_1")
                cloud.add_printer("X1C", name="Orch X1C", ams_preset="ams_1")
                cloud.add_printer("P3C", name="Orch P3C", ams_units=p3c_units, nozzle_rack=p3c_rack)
                cloud.add_printer("H2D", name="Orch H2D", ams_units=_multi_ams_plus_ht())
                cloud.add_printer("H3C", name="Orch H3C", ams_units=h3c_units, nozzle_rack=h3c_rack)
                cloud.add_printer("P1P", name="Orch P1P", ams_preset="none")
                cloud.write_token_file(tok_path)

                env = cloud.env_vars(token_path=tok_path)
                env["BSGUI_URL"] = bsgui.url

                with _EnvGuard(env):
                    pm = printers.PrinterManager(config_path=cfg_path, ams_cache_path=ams_path)
                    try:
                        sync_res = pm.sync_cloud_printers(force=True)
                        self.assertTrue(sync_res["ok"] and sync_res["cloud_count"] == 7)
                        pr_by_model = {p["model"]: p for p in pm.printers}

                        # Wait for Cloud MQTT telemetry across all 7 models before dispatching
                        for model, pr in pr_by_model.items():
                            st = pm.get_status(pr, include_plug=False, overrides={})
                            self.assertTrue(st["connected"], f"{model} not connected before orchestrator dry-run")

                        def _fake_slice_runner(req, prog_cb):
                            prog_cb(100, "Done")
                            return {"file": sliced_3mf, "summary": {"blocking_errors": []}}

                        orch = print_pipeline.PrintOrchestrator(
                            pm,
                            slice_runner=_fake_slice_runner,
                            poll_interval_s=0.05,
                        )

                        # Dispatch matrix: (model, slots, bed_leveling, timelapse)
                        cases = [
                            ("A1_MINI", ["A1"], True, False),
                            ("P1S", ["A2"], True, True),
                            ("X1C", ["A3"], False, False),
                            ("P3C", ["R5"], True, False),
                            ("H2D", ["B2", "HT1"], True, True),
                            ("H3C", ["R8"], True, False),
                            ("P1P", ["Ext"], False, False),
                        ]

                        for model, slots, bed_lvl, tl in cases:
                            pr = pr_by_model[model]
                            st = pm.get_status(pr, include_plug=False, overrides={})
                            trays_by_slot = {t["slot"].upper(): t for t in st["trays"]}
                            mapping = []
                            for sl in slots:
                                if sl.upper() == "EXT":
                                    mapping.append({"slot": "Ext", "expected_material": "PLA"})
                                else:
                                    live_tr = trays_by_slot.get(sl.upper())
                                    self.assertIsNotNone(live_tr, f"{model} missing live tray for slot {sl}")
                                    mapping.append({"slot": sl, "expected_material": live_tr["material"]})

                            before_count = len(bsgui.requests)
                            start_res = orch.start_print({
                                "printer_id": pr["id"],
                                "plate_num": 1,
                                "print_sig": f"sig_{model}",
                                "source_3mf": sliced_3mf,
                                "mapping": mapping,
                                "options": {
                                    "calib": {"bed_leveling": bed_lvl},
                                    "video": {"timelapse": tl},
                                    "preheat": {"enabled": False},
                                },
                                "dry_run": True,
                            })
                            self.assertTrue(start_res["ok"])
                            final_job = orch.wait_for_job(pr["id"], timeout=10.0)
                            self.assertEqual(
                                final_job["state"],
                                "dry_run_ok",
                                f"{model} dry-run failed: {final_job.get('error_code')} {final_job.get('error')}",
                            )

                            # Verify exact POST /action payload delivered to bsgui
                            self.assertEqual(len(bsgui.requests), before_count + 1)
                            req_rec = bsgui.requests[-1]
                            self.assertEqual(req_rec["path"], "/action")
                            body = req_rec["body"]
                            self.assertEqual(body["cmd"], "print")
                            self.assertTrue(body["dry_run"])
                            args = body["args"]
                            self.assertEqual(args["printer_name"], pr["name"])
                            self.assertEqual(args["printer_model"], model)
                            self.assertEqual(args["mapping"], slots)
                            self.assertEqual(args["bed_leveling"], bed_lvl)
                            self.assertEqual(args["timelapse"], tl)
                            self.assertTrue(args["pre_sliced"])
                    finally:
                        pm.close()

    def test_publish_command_catches_failed_ack_after_unrelated_push_status(self):
        """An unrelated streaming push_status before a FAILED ack must still raise CloudPrinterError."""
        hub = bambu_cloud.BambuCloudMqttHub()
        hub.start = lambda: None  # Unit test: do not spawn background network thread
        serial = "01P00A000000777"
        hub.set_devices({serial: {"model": "H2D", "online": True}})

        class _FakeSock:
            def sendall(self, data):
                pass

        with hub._lock:
            hub._connected = True
            hub._sock = _FakeSock()
            if serial in hub._device_ready:
                hub._device_ready[serial].set()

        def _deliver():
            time.sleep(0.02)
            # First deliver an unrelated telemetry push_status
            hub._handle_publish(
                f"device/{serial}/report",
                json.dumps({"print": {"command": "push_status", "gcode_state": "RUNNING", "bed_temper": 60}}).encode(),
            )
            time.sleep(0.04)
            # Then deliver the matching FAILED ack for sequence_id "77"
            hub._handle_publish(
                f"device/{serial}/report",
                json.dumps({"print": {"command": "gcode_line", "sequence_id": "77", "result": "FAILED", "reason": "busy"}}).encode(),
            )

        t = threading.Thread(target=_deliver, daemon=True)
        t.start()
        try:
            with self.assertRaises(bambu_cloud.CloudPrinterError) as ctx:
                hub.publish_command(
                    serial,
                    {"print": {"command": "gcode_line", "sequence_id": "77", "param": "M141 S55\n"}},
                    wait_status_s=1.0,
                )
            self.assertIn("busy", str(ctx.exception))
        finally:
            t.join(timeout=2.0)

    def test_packed_ctc_temp_overrides_stale_explicit_target_key(self):
        """Bit-packed ctc.info.temp (>0xFFFF) takes precedence over a stale merged 'target' key."""
        packed = (60 << 16) | 45
        st = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "device": {"ctc": {"info": {"temp": packed, "target": 30}}}},
            model="H2D",
            serial="09480A000000888",
            connected=True,
        )
        self.assertEqual(st["temperatures"]["chamber"], 45.0)
        self.assertEqual(st["temperatures"]["chamber_target"], 60.0)


# ==============================================================================
# LAYER 4: Real-World Cloud Chaos Fault Injection (4 Scenarios)
# ==============================================================================

class TestLayer4CloudChaosFaultInjection(unittest.TestCase):
    """Deterministic wire-level Cloud Chaos scenarios (<5s total)."""

    @classmethod
    def setUpClass(cls):
        cls._cert_tmp = tempfile.TemporaryDirectory(prefix="bam-chaos-certs-")
        cls._cert_dir = cls._cert_tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._cert_tmp.cleanup()

    @staticmethod
    def _wait_until(pred, timeout=5.0, interval=0.05):
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            val = pred()
            if val:
                return val
            time.sleep(interval)
        return pred()

    def test_chaos_1_mid_print_mqtt_disconnect_reconnect_no_false_auto_power_off(self):
        """Chaos 1: Hard TCP/TLS MQTT drop mid-print auto-reconnects with pushall and never trips AutoPowerManager."""
        with tempfile.TemporaryDirectory(prefix="bam-chaos1-") as td:
            cfg_path = os.path.join(td, "printers.json")
            ams_path = os.path.join(td, "ams_cache.json")
            tok_path = os.path.join(td, "cloud-token.json")
            auto_path = os.path.join(td, "automation.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)

            with vc.VirtualBambuCloud(uid="91001001", access_token="chaos1_tok_01", cert_dir=self._cert_dir) as cloud:
                dev = cloud.add_printer("H2D", name="Chaos H2D", ams_preset="ams_2pro")
                dev.state.inject_fault({
                    "gcode_state": "RUNNING",
                    "subtask_name": "critical_midprint.gcode.3mf",
                    "mc_percent": 50,
                    "layer_num": 25,
                    "total_layer_num": 50,
                    "nozzle_temper": 220.0,
                    "nozzle_target_temper": 220.0,
                    "bed_temper": 65.0,
                    "bed_target_temper": 65.0,
                })
                cloud.write_token_file(tok_path)

                with _EnvGuard(cloud.env_vars(token_path=tok_path)):
                    pm = printers.PrinterManager(config_path=cfg_path, ams_cache_path=ams_path)
                    try:
                        sync_res = pm.sync_cloud_printers(force=True)
                        self.assertTrue(sync_res["ok"] and len(pm.printers) == 1)
                        pr = pm.printers[0]

                        # Wait for live RUNNING telemetry over TLS Cloud MQTT
                        st0 = pm.get_status(pr, include_plug=False, overrides={})
                        self.assertTrue(st0["connected"])
                        self.assertEqual(st0["state"], "RUNNING")
                        self.assertEqual(st0["progress"], 50.0)

                        # Arm AutoPowerManager (on_finish=True, on_failure=True) with mocked smart plug ON
                        plug_off_calls = []
                        pm.get_plug_info = lambda _p: {"state": "ON", "power_w": 180.0, "reachable": True}
                        pm.set_plug = lambda _p, on: (plug_off_calls.append(on), {"ok": True})[1]
                        ap = auto_power.AutoPowerManager(pm, config_path=auto_path, poll_s=60.0)
                        ap.configure(pr["id"], {
                            "enabled": True,
                            "on_finish": True,
                            "on_failure": True,
                            "delay_min": 1,
                            "cool_nozzle_c": 50,
                        })
                        # Initial tick observes RUNNING state
                        ap.tick_printer(pr)
                        self.assertFalse(ap.get_state(pr["id"])["armed"])

                        connects_before = cloud._mqtt_connect_count
                        pushalls_before = cloud._mqtt_pushall_count

                        # Inject hard mid-print TCP/TLS socket reset on Cloud MQTT broker!
                        dropped = cloud.drop_all_mqtt_clients()
                        self.assertGreaterEqual(dropped, 1)

                        # Observe transient disconnect (or fast auto-reconnect on loaded CI runners)
                        disconnected = self._wait_until(
                            lambda: (not pm._cloud_hub._connected) or (cloud._mqtt_connect_count > connects_before),
                            timeout=3.0,
                            interval=0.02,
                        )
                        self.assertTrue(disconnected, "hub must detect mid-print socket drop")
                        ap.tick_printer(pr)
                        self.assertFalse(ap.get_state(pr["id"])["armed"])
                        self.assertEqual(plug_off_calls, [])

                        # Verify BambuCloudMqttHub automatically reconnects (without manual wake),
                        # re-subscribes, issues pushall, and recovers RUNNING @ 50%
                        reconnected = self._wait_until(
                            lambda: (
                                cloud._mqtt_connect_count > connects_before
                                and cloud._mqtt_pushall_count > pushalls_before
                                and pm.get_status(pr, include_plug=False, overrides={})["connected"]
                            ),
                            timeout=4.5,
                            interval=0.05,
                        )
                        self.assertTrue(reconnected, "Cloud MQTT hub did not auto-reconnect and pushall in time")

                        st_rec = pm.get_status(pr, include_plug=False, overrides={})
                        self.assertTrue(st_rec["connected"])
                        self.assertEqual(st_rec["state"], "RUNNING")
                        self.assertEqual(st_rec["progress"], 50.0)
                        self.assertEqual(st_rec["layer_num"], 25)

                        # Tick AutoPowerManager again after recovery -> zero false arming or power-off!
                        ap.tick_printer(pr)
                        ap_state = ap.get_state(pr["id"])
                        self.assertFalse(ap_state["armed"])
                        self.assertEqual(ap_state["fired_count"], 0)
                        self.assertEqual(plug_off_calls, [])
                    finally:
                        pm.close()

    def test_chaos_2_expired_cloud_token_preserves_printers_and_recovers(self):
        """Chaos 2: HTTP 401 + MQTT CONNACK(4) surfaces clean error without wiping printers, then recovers cleanly."""
        with tempfile.TemporaryDirectory(prefix="bam-chaos2-") as td:
            cfg_path = os.path.join(td, "printers.json")
            ams_path = os.path.join(td, "ams_cache.json")
            tok_path = os.path.join(td, "cloud-token.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)

            with vc.VirtualBambuCloud(uid="91002002", access_token="chaos2_tok_02", cert_dir=self._cert_dir) as cloud:
                cloud.add_printer("P1S", name="Chaos P1S", ams_preset="ams_1")
                cloud.add_printer("P3C", name="Chaos P3C", ams_preset="ams_3p")
                cloud.add_printer("H2D", name="Chaos H2D", ams_preset="ams_2pro")
                cloud.write_token_file(tok_path)

                with _EnvGuard(cloud.env_vars(token_path=tok_path)):
                    pm = printers.PrinterManager(config_path=cfg_path, ams_cache_path=ams_path)
                    try:
                        # 1. Initial sync binds all 3 cloud models cleanly
                        s1 = pm.sync_cloud_printers(force=True)
                        self.assertTrue(s1["ok"] and s1["cloud_count"] == 3)
                        self.assertEqual({p["model"] for p in pm.printers}, {"P1S", "P3C", "H2D"})
                        for pr in pm.printers:
                            self.assertTrue(pm.get_status(pr, include_plug=False, overrides={})["connected"])
                        with open(cfg_path, encoding="utf-8") as fh:
                            disk_before = json.load(fh)["printers"]
                        self.assertEqual(len(disk_before), 3)

                        # 2. Expire cloud token (HTTP 401 + MQTT CONNACK 4) and drop live MQTT socket
                        cloud.set_auth_expired(True)
                        cloud.drop_all_mqtt_clients()
                        pm._cloud_hub.wake()

                        got_connack4 = self._wait_until(
                            lambda: cloud._mqtt_connack_rejects >= 1 and not pm._cloud_hub._connected,
                            timeout=3.0,
                            interval=0.05,
                        )
                        self.assertTrue(got_connack4, "expected MQTT CONNACK(4) refusal on expired token")
                        self.assertIn("bad credentials", (pm._cloud_hub._last_error or "").lower())

                        # 3. Sync during expired token -> clean error, ZERO wiping/pruning of bound printers!
                        s_err = pm.sync_cloud_printers(force=True)
                        self.assertFalse(s_err["ok"])
                        self.assertFalse(s_err["synced"])
                        self.assertTrue(s_err.get("error"))
                        self.assertEqual(len(pm.printers), 3)
                        self.assertEqual({p["model"] for p in pm.printers}, {"P1S", "P3C", "H2D"})
                        with open(cfg_path, encoding="utf-8") as fh:
                            disk_during = json.load(fh)["printers"]
                        self.assertEqual(len(disk_during), 3)

                        # 4. Restore valid token -> sync + Cloud MQTT recover cleanly across all 3 models!
                        cloud.set_auth_expired(False)
                        s_rec = pm.sync_cloud_printers(force=True)
                        self.assertTrue(s_rec["ok"] and s_rec["synced"] and s_rec["cloud_count"] == 3)
                        self.assertEqual(len(pm.printers), 3)

                        recovered = self._wait_until(
                            lambda: all(
                                pm.get_status(pr, include_plug=False, overrides={})["connected"]
                                for pr in pm.printers
                            ),
                            timeout=3.0,
                            interval=0.05,
                        )
                        self.assertTrue(recovered, "all 3 cloud printers must recover MQTT after token restore")
                    finally:
                        pm.close()

    def test_chaos_3_dhcp_lan_ip_rotation_and_single_client_6000_camera_contention(self):
        """Chaos 3: DHCP net.info LAN IP rotation updates get_status/camera source, and :6000 contention recovers cleanly."""
        with tempfile.TemporaryDirectory(prefix="bam-chaos3-") as td:
            cfg_path = os.path.join(td, "printers.json")
            ams_path = os.path.join(td, "ams_cache.json")
            tok_path = os.path.join(td, "cloud-token.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)

            with vc.VirtualBambuCloud(uid="91003003", access_token="chaos3_tok_03", cert_dir=self._cert_dir) as cloud:
                dev = cloud.add_printer(
                    "P1S",
                    name="Chaos Cam P1S",
                    ams_preset="ams_1",
                    lan_ip="192.168.68.91",
                    camera_mode="tls_jpeg",
                    camera_fps=12.0,
                )
                cloud.write_token_file(tok_path)

                with _EnvGuard(cloud.env_vars(token_path=tok_path)):
                    pm = printers.PrinterManager(config_path=cfg_path, ams_cache_path=ams_path)
                    try:
                        sync_res = pm.sync_cloud_printers(force=True)
                        self.assertTrue(sync_res["ok"] and len(pm.printers) == 1)
                        pr = pm.printers[0]
                        serial = pr["serial"]

                        # 1. Verify initial LAN IP in hub.get_status() and resolve_camera_source()
                        st_init = pm.get_status(pr, include_plug=False, overrides={})
                        self.assertTrue(st_init["connected"])
                        hub_st0 = pm._cloud_hub.get_status(serial, model="P1S")
                        self.assertEqual(hub_st0["lan_ip"], "192.168.68.91")
                        self.assertEqual(pm._cloud_hub.get_lan_ip(serial), "192.168.68.91")
                        self.assertEqual(pm.resolve_camera_source(pr)["ip"], "192.168.68.91")

                        # 2. Emit DHCP net.info LAN IP rotation delta: 192.168.68.91 -> 192.168.68.142
                        seq_before = pm._cloud_hub._status_seq.get(serial, 0)
                        cloud.set_printer_lan_ip(serial, "192.168.68.142", broadcast=True)
                        rotated = self._wait_until(
                            lambda: pm._cloud_hub._status_seq.get(serial, 0) > seq_before,
                            timeout=2.0,
                            interval=0.02,
                        )
                        self.assertTrue(rotated, "net.info delta was not received by Cloud MQTT hub")

                        hub_st1 = pm._cloud_hub.get_status(serial, model="P1S")
                        self.assertEqual(hub_st1["lan_ip"], "192.168.68.142")
                        self.assertEqual(pm._cloud_hub.get_lan_ip(serial), "192.168.68.142")
                        self.assertEqual(pm.resolve_camera_source(pr)["ip"], "192.168.68.142")

                        # 3. Single-client :6000 TLS camera contention on loopback camera_port
                        self.assertIsNotNone(dev.camera_port)
                        cam_src = {
                            "type": "bambu_tls_jpeg",
                            "ip": "127.0.0.1",
                            "port": dev.camera_port,
                            "code": dev.state.access_code,
                        }
                        cache_key = (pr["id"], "liveview")

                        # External viewer connects and holds the single :6000 TLS slot
                        ext_viewer = cloud_camera.tls_jpeg_frames(
                            ip="127.0.0.1",
                            code=dev.state.access_code,
                            port=dev.camera_port,
                            timeout=3.0,
                        )
                        try:
                            ext_frame = next(ext_viewer)
                            self.assertTrue(ext_frame.startswith(b"\xff\xd8") and ext_frame.endswith(b"\xff\xd9"))

                            # While external viewer holds :6000, snapshot and stream MUST fail fast without deadlocking
                            t0 = time.monotonic()
                            snap_jpg, _ = pm._camera_pool.fetch_snapshot(cache_key, cam_src, timeout=1.5)
                            self.assertIsNone(snap_jpg)
                            self.assertLess(time.monotonic() - t0, 1.5, "snapshot deadlocked during :6000 contention")

                            t1 = time.monotonic()
                            stream_gen = pm._camera_pool.iter_mjpeg_frames(cache_key, cam_src, timeout=1.5)
                            try:
                                with self.assertRaises(cloud_camera.AuthDropped):
                                    next(stream_gen)
                            finally:
                                stream_gen.close()
                            self.assertLess(time.monotonic() - t1, 1.5, "stream deadlocked during :6000 contention")
                            self.assertFalse(pm._camera_pool._active_tls_streams.get(cache_key))
                        finally:
                            ext_viewer.close()

                        # Wait briefly for virtual camera server to release _tls_cam_busy, then confirm full recovery!
                        rec_jpg = self._wait_until(
                            lambda: pm._camera_pool.fetch_snapshot(cache_key, cam_src, timeout=1.5)[0],
                            timeout=2.0,
                            interval=0.05,
                        )
                        self.assertIsNotNone(rec_jpg, "snapshot failed to recover after external viewer released :6000")
                        self.assertTrue(rec_jpg.startswith(b"\xff\xd8") and rec_jpg.endswith(b"\xff\xd9"))

                        rec_stream = pm._camera_pool.iter_mjpeg_frames(cache_key, cam_src, timeout=2.0)
                        try:
                            s_frame = next(rec_stream)
                            self.assertTrue(s_frame.startswith(b"\xff\xd8") and s_frame.endswith(b"\xff\xd9"))
                        finally:
                            rec_stream.close()
                    finally:
                        pm.close()

    def test_chaos_4_fragmented_out_of_order_mqtt_deltas_dual_nozzle_multi_ams(self):
        """Chaos 4: Fragmented sequential H2D deltas merge losslessly across AMS units, vt_tray, dual nozzles, and ctc."""
        with tempfile.TemporaryDirectory(prefix="bam-chaos4-") as td:
            cfg_path = os.path.join(td, "printers.json")
            ams_path = os.path.join(td, "ams_cache.json")
            tok_path = os.path.join(td, "cloud-token.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)

            with vc.VirtualBambuCloud(uid="91004004", access_token="chaos4_tok_04", cert_dir=self._cert_dir) as cloud:
                dev = cloud.add_printer("H2D", name="Chaos Delta H2D", ams_preset="none")
                dev.state.inject_fault({
                    "nozzle_temper": 218.0,
                    "nozzle_target_temper": 220.0,
                    "bed_temper": 70.0,
                    "bed_target_temper": 70.0,
                })
                cloud.write_token_file(tok_path)

                with _EnvGuard(cloud.env_vars(token_path=tok_path)):
                    pm = printers.PrinterManager(config_path=cfg_path, ams_cache_path=ams_path)
                    try:
                        sync_res = pm.sync_cloud_printers(force=True)
                        self.assertTrue(sync_res["ok"] and len(pm.printers) == 1)
                        pr = pm.printers[0]
                        serial = pr["serial"]

                        # Wait for initial baseline push_status
                        st_init = pm.get_status(pr, include_plug=False, overrides={})
                        self.assertTrue(st_init["connected"])
                        self.assertEqual(st_init["temperatures"]["nozzle"], 218.0)

                        def _send_delta(raw_print):
                            seq0 = pm._cloud_hub._status_seq.get(serial, 0)
                            cloud.inject_raw_mqtt_delta(serial, raw_print)
                            ok = self._wait_until(
                                lambda: pm._cloud_hub._status_seq.get(serial, 0) > seq0,
                                timeout=2.0,
                                interval=0.02,
                            )
                            self.assertTrue(ok, f"delta not applied: {list(raw_print.keys())}")

                        # Delta 1: ams.ams unit 0 only (A1..A4)
                        _send_delta({
                            "ams": {
                                "ams": [{
                                    "id": "0",
                                    "info": "3",
                                    "humidity": "4",
                                    "humidity_raw": "22",
                                    "temp": "26.5",
                                    "dry_time": 0,
                                    "tray": [
                                        {"id": "0", "tray_type": "PLA", "tray_sub_brands": "Bambu PLA Basic", "tray_color": "FF0000FF", "remain": 90},
                                        {"id": "1", "tray_type": "PETG", "tray_sub_brands": "Bambu PETG HF", "tray_color": "00FF00FF", "remain": 75},
                                        {"id": "2", "tray_type": "ASA", "tray_sub_brands": "Bambu ASA", "tray_color": "0000FFFF", "remain": 60},
                                        {"id": "3", "tray_type": "PLA", "tray_sub_brands": "Bambu PLA Matte", "tray_color": "F5F5F5FF", "remain": 45},
                                    ],
                                }],
                                "tray_now": "1",
                            }
                        })

                        # Delta 2: vt_tray + ams.ams unit 128 (HT1) ONLY (unit 0 omitted!)
                        _send_delta({
                            "vt_tray": {
                                "id": "254",
                                "tray_type": "TPU",
                                "tray_sub_brands": "Bambu TPU 95A",
                                "tray_color": "FF6600FF",
                                "remain": -1,
                            },
                            "ams": {
                                "ams": [{
                                    "id": "128",
                                    "info": "4",
                                    "humidity": "5",
                                    "humidity_raw": "11",
                                    "temp": "29.0",
                                    "dry_time": 0,
                                    "tray": [
                                        {"id": "0", "tray_type": "ABS", "tray_sub_brands": "Bambu ABS", "tray_color": "224488FF", "remain": 82},
                                    ],
                                }],
                            },
                        })

                        # Delta 3: device.extruder.info right-nozzle ONLY + bit-packed device.ctc.info.temp
                        _send_delta({
                            "device": {
                                "extruder": {
                                    "state": 1,
                                    "info": [
                                        {"id": 1, "temp": _pack_temp(206, 215)},
                                    ],
                                },
                                "ctc": {
                                    "info": {
                                        "temp": _pack_temp(48, 55),
                                    },
                                },
                            },
                        })

                        # Delta 4: print progress + RUNNING state ONLY
                        _send_delta({
                            "mc_percent": 64,
                            "layer_num": 32,
                            "total_layer_num": 50,
                            "gcode_state": "RUNNING",
                            "subtask_name": "dual_h2d_chaos.gcode.3mf",
                        })

                        # Delta 5: partial single-tray update using integer IDs (must merge into unit "0"/tray "2", never duplicate!)
                        _send_delta({
                            "ams": {
                                "ams": [{
                                    "id": 0,
                                    "tray": [{"id": 2, "remain": 37}],
                                }],
                            },
                        })

                        # Wait for the final fragmented delta (remain=37) to be ingested by the MQTT hub thread
                        def _final_delta_ingested():
                            s_cur = pm.get_status(pr, include_plug=False, overrides={})
                            for t in s_cur.get("trays") or []:
                                if t.get("slot") == "A3":
                                    return t.get("remain_pct") == 37
                            return False
                        self.assertTrue(
                            self._wait_until(_final_delta_ingested, timeout=3.0, interval=0.03),
                            "final fragmented delta (A3 remain_pct=37) was not ingested in time",
                        )
                        st = pm.get_status(pr, include_plug=False, overrides={})
                        self.assertTrue(st["connected"])
                        self.assertEqual(st["state"], "RUNNING")
                        self.assertEqual(st["progress"], 64.0)
                        self.assertEqual(st["layer_num"], 32)
                        self.assertEqual(st["total_layers"], 50)
                        self.assertEqual(st["subtask_name"], "dual_h2d_chaos.gcode.3mf")
                        self.assertEqual(st["active_nozzle"], 1)

                        # Verify ALL AMS units (0 and 128, no duplicates) and trays survived losslessly
                        self.assertEqual(len(st["ams_units"]), 2)
                        self.assertEqual([u["id"] for u in st["ams_units"]], [0, 128])
                        ams_trays = [t for t in st["trays"] if t["slot"] != "EXT"]
                        trays_by_slot = {t["slot"]: t for t in ams_trays}
                        self.assertEqual(list(trays_by_slot.keys()), ["A1", "A2", "A3", "A4", "HT1"])
                        self.assertEqual(trays_by_slot["A1"]["color_hex"].upper(), "#FF0000")
                        self.assertEqual(trays_by_slot["A2"]["material"], "PETG")
                        self.assertEqual(trays_by_slot["A3"]["material"], "ASA")
                        self.assertEqual(trays_by_slot["A3"]["color_hex"].upper(), "#0000FF")
                        self.assertEqual(trays_by_slot["A3"]["remain_pct"], 37)
                        self.assertEqual(trays_by_slot["HT1"]["material"], "ABS")
                        self.assertEqual(trays_by_slot["HT1"]["color_hex"].upper(), "#224488")

                        # Verify vt_tray from Delta 2 survived
                        self.assertIsNotNone(st["ext_tray"])
                        self.assertEqual(st["ext_tray"]["material"], "TPU")
                        self.assertEqual(st["ext_tray"]["color_hex"].upper(), "#FF6600")

                        # Verify dual-nozzle & bit-packed chamber temps merged without losing left nozzle or bed!
                        temps = st["temperatures"]
                        self.assertEqual(temps["bed"], 70.0)
                        self.assertEqual(temps["bed_target"], 70.0)
                        self.assertEqual(temps["nozzle"], 218.0)
                        self.assertEqual(temps["nozzle_target"], 220.0)
                        self.assertEqual(temps["nozzle_right"], 206.0)
                        self.assertEqual(temps["nozzle_right_target"], 215.0)
                        self.assertEqual(temps["chamber"], 48.0)
                        self.assertEqual(temps["chamber_target"], 55.0)
                    finally:
                        pm.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
