"""Unit tests for Bambu Cloud automatic printer sync, multi-device Cloud MQTT hub,
remove protection for cloud printers, and automatic cloud LAN camera resolution.
"""
import contextlib
import io
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock
import urllib.error
import urllib.request

from bambu_core import printer_specs
from cloud import bambu_cloud, camera, lan_printer
from workspace import http_routes, printers, server as ws_server


def _le_ipv4_int(ip_str):
    return struct.unpack("<I", socket.inet_aton(ip_str))[0]


class TestCloudPrinterSync(unittest.TestCase):
    def test_extract_lan_ip_from_print(self):
        # Little-endian uint32 in net.info (Bambu firmware format), skipping 0 and loopback
        raw = {
            "net": {
                "info": [
                    {"ip": 0, "mask": 0},
                    {"ip": _le_ipv4_int("127.0.0.1")},
                    {"ip": _le_ipv4_int("10.20.30.45")},
                ]
            }
        }
        self.assertEqual(bambu_cloud.extract_lan_ip_from_print(raw), "10.20.30.45")

        # Fallback to ipcam.rtsp_url when net.info absent
        raw_rtsp = {"ipcam": {"rtsp_url": "rtsps://10.20.30.46/streaming/live/1"}}
        self.assertEqual(bambu_cloud.extract_lan_ip_from_print(raw_rtsp), "10.20.30.46")

        # Public IPs must be rejected
        raw_pub = {"net": {"info": [{"ip": _le_ipv4_int("8.8.8.8")}]}}
        self.assertIsNone(bambu_cloud.extract_lan_ip_from_print(raw_pub))

    def test_cloud_mqtt_hub_routes_multiple_devices_and_normalizes(self):
        hub = bambu_cloud.BambuCloudMqttHub()
        # Inject devices directly without launching network thread
        with hub._lock:
            hub._devices = {
                "SYNTH_P1S_0001": {"model": "P1S", "online_hint": True},
                "SYNTH_P3C_0002": {"model": "P3C", "online_hint": True},
            }
            hub._connected = True

        p1s_payload = json.dumps({
            "print": {
                "command": "push_status",
                "gcode_state": "IDLE",
                "nozzle_temper": 28.5,
                "bed_temper": 24.0,
                "net": {"info": [{"ip": _le_ipv4_int("10.20.30.10")}]},
            }
        }).encode("utf-8")
        p3c_payload = json.dumps({
            "print": {
                "command": "push_status",
                "gcode_state": "RUNNING",
                "mc_percent": 42,
                "nozzle_temper": 220.0,
                "bed_temper": 60.0,
                "net": {"info": [{"ip": _le_ipv4_int("10.20.30.20")}]},
                "ams": {
                    "ams": [{
                        "id": "33",
                        "info": "7",
                        "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "FF0000FF"}],
                    }]
                },
                "device": {
                    "extruder": {
                        "state": 0,
                        "info": [{"id": 0, "snow": str((33 << 8) | 0)}],
                    }
                },
            }
        }).encode("utf-8")

        hub._handle_publish("device/SYNTH_P1S_0001/report", p1s_payload)
        hub._handle_publish("device/SYNTH_P3C_0002/report", p3c_payload)

        self.assertEqual(hub.get_lan_ip("SYNTH_P1S_0001"), "10.20.30.10")
        self.assertEqual(hub.get_lan_ip("SYNTH_P3C_0002"), "10.20.30.20")

        st_p1s = hub.get_status("SYNTH_P1S_0001", model="P1S", wait_initial_s=0)
        st_p3c = hub.get_status("SYNTH_P3C_0002", model="P3C", wait_initial_s=0)
        self.assertTrue(st_p1s["connected"])
        self.assertEqual(st_p1s["state"], "IDLE")
        self.assertEqual(st_p1s["temperatures"]["nozzle"], 28.5)

        self.assertTrue(st_p3c["connected"])
        self.assertEqual(st_p3c["state"], "RUNNING")
        self.assertEqual(st_p3c["progress"], 42)
        self.assertEqual(st_p3c["model"], "P3C")
        self.assertEqual(len(st_p3c["nozzle_rack"]), 1)
        self.assertEqual(len(st_p3c["ams"]), 1)

    def test_sync_links_legacy_adds_new_prunes_unbound_and_protects_cloud_from_remove(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "printers.json")
            initial = {
                "printers": [
                    {
                        "id": "p1s-default",
                        "name": "P1S",
                        "model": "P1S",
                        "gateway_url": "http://127.0.0.1:8010",
                        "bsgui_url": "http://127.0.0.1:8011",
                        "smart_plug_id": 1,
                    },
                    {
                        "id": "manual-lan",
                        "name": "Garage X1C",
                        "model": "X1C",
                        "source": "manual",
                        "ip": "10.20.30.99",
                        "serial": "SYNTH_LAN_999",
                        "access_code": "12345678",
                    },
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(initial, fh)

            pm = printers.PrinterManager(
                config_path=cfg_path,
                ams_cache_path=os.path.join(td, "ams.json"),
            )
            # Stub _sync_cloud_hub_devices so unit test never opens outbound sockets
            pm._sync_cloud_hub_devices = lambda: None

            # 1. Sync sees existing P1S (linked to p1s-default) + brand new P3C
            fake_cloud_1 = [
                {
                    "dev_id": "SYNTH_P1S_0001",
                    "name": "Bambu Labs P1S",
                    "model": "P1S",
                    "dev_product_name": "P1S",
                    "dev_model_name": "C12",
                    "online": True,
                    "dev_access_code": "CODE_P1S",
                },
                {
                    "dev_id": "SYNTH_P3C_0002",
                    "name": "P3C",
                    "model": "P3C",
                    "dev_product_name": "P3C",
                    "dev_model_name": "N11",
                    "online": True,
                    "dev_access_code": "CODE_P3C",
                },
            ]
            res1 = pm.sync_cloud_printers(force=True, fetcher=lambda: ("uid1", fake_cloud_1))
            self.assertTrue(res1["ok"])
            self.assertTrue(res1["synced"])
            self.assertEqual(res1["cloud_count"], 2)
            self.assertEqual(res1["added"], ["p3c"])
            self.assertEqual(res1["removed"], [])

            # Legacy p1s-default linked without duplication & keeps its local name/smart plug
            ids = [p["id"] for p in pm.printers]
            self.assertEqual(ids, ["p1s-default", "manual-lan", "p3c"])
            p1s = pm.get("p1s-default")
            self.assertEqual(p1s["source"], "cloud")
            self.assertEqual(p1s["serial"], "SYNTH_P1S_0001")
            self.assertEqual(p1s["name"], "P1S")
            self.assertEqual(p1s["smart_plug_id"], 1)

            p3c = pm.get("p3c")
            self.assertEqual(p3c["source"], "cloud")
            self.assertEqual(p3c["model"], "P3C")
            self.assertEqual(p3c["capabilities"]["nozzle_count"], 7)
            self.assertNotIn("access_code", p3c)

            # Verify printers.json on disk NEVER contains cloud dev_access_code
            with open(cfg_path, encoding="utf-8") as fh:
                raw_disk = fh.read()
            self.assertNotIn("CODE_P1S", raw_disk)
            self.assertNotIn("CODE_P3C", raw_disk)

            # Public view marks cloud printers non-removable and manual printers removable
            pub_by_id = {p["id"]: p for p in pm.list_public()}
            self.assertEqual(pub_by_id["p1s-default"]["source"], "cloud")
            self.assertFalse(pub_by_id["p1s-default"]["removable"])
            self.assertEqual(pub_by_id["p3c"]["source"], "cloud")
            self.assertFalse(pub_by_id["p3c"]["removable"])
            self.assertEqual(pub_by_id["manual-lan"]["source"], "manual")
            self.assertTrue(pub_by_id["manual-lan"]["removable"])

            # Backend refuses removing cloud printers, allows removing manual printers
            with self.assertRaises(ValueError):
                pm.remove_printer("p3c")
            with self.assertRaises(ValueError):
                pm.remove_printer("p1s-default")

            # Auto-camera resolution uses cloud MQTT LAN IP + in-memory access code
            fake_hub = bambu_cloud.BambuCloudMqttHub()
            with fake_hub._lock:
                fake_hub._lan_ips["SYNTH_P3C_0002"] = "10.20.30.55"
            pm._cloud_hub = fake_hub
            cam_live = pm.resolve_camera_source(p3c, cam="liveview")
            cam_bird = pm.resolve_camera_source(p3c, cam="birdseye")
            self.assertEqual(cam_live["type"], "bambu_rtsps")
            self.assertEqual(cam_live["ip"], "10.20.30.55")
            self.assertEqual(cam_live["code"], "CODE_P3C")
            self.assertEqual(cam_bird["cam"], "birdseye")

            # 2. Cloud offline/error must NOT remove any printers
            res_err = pm.sync_cloud_printers(force=True, fetcher=lambda: (None, None))
            self.assertFalse(res_err["ok"])
            self.assertEqual([p["id"] for p in pm.printers], ["p1s-default", "manual-lan", "p3c"])

            # 3. Unbinding P3C from Bambu Cloud removes it automatically, keeping manual-lan intact
            res2 = pm.sync_cloud_printers(force=True, fetcher=lambda: ("uid1", [fake_cloud_1[0]]))
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["removed"], ["p3c"])
            self.assertEqual([p["id"] for p in pm.printers], ["p1s-default", "manual-lan"])

            # 4. Manual printer can still be added and removed normally
            added = pm.add_printer({"name": "Shop Mini", "model": "A1_MINI"})
            self.assertEqual(added["source"], "manual")
            self.assertTrue(added["removable"])
            pm.remove_printer(added["id"])
            pm.remove_printer("manual-lan")
            self.assertEqual([p["id"] for p in pm.printers], ["p1s-default"])
            pm.close()

    def test_lan_ssdp_parser_and_already_added_annotation(self):
        pkt = (
            "NOTIFY * HTTP/1.1\r\n"
            "HOST: 239.255.255.250:2021\r\n"
            "Location: 10.20.30.77\r\n"
            "NT: urn:bambulab-com:device:3dprinter:1\r\n"
            "USN: SYNTH_LAN_P3C_77\r\n"
            "DevModel.bambu.com: N11\r\n"
            "DevName.bambu.com: Lab P3C\r\n"
            "DevBind.bambu.com: free\r\n"
            "DevVersion.bambu.com: 01.02.03.00\r\n\r\n"
        ).encode("utf-8")
        parsed = lan_printer.parse_ssdp_packet(pkt, sender_ip="10.20.30.77")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["model"], "P3C")
        self.assertEqual(parsed["name"], "Lab P3C")
        self.assertEqual(parsed["ip"], "10.20.30.77")
        self.assertEqual(parsed["serial"], "SYNTH_LAN_P3C_77")
        self.assertEqual(parsed["bind_state"], "free")

        # Non-Bambu SSDP packets are ignored cleanly
        self.assertIsNone(lan_printer.parse_ssdp_packet(b"NOTIFY * HTTP/1.1\r\nNT: upnp:rootdevice\r\nUSN: uuid:123\r\n"))

        with tempfile.TemporaryDirectory() as td:
            pm = printers.PrinterManager(
                printers=[{"id": "p3c-cloud", "name": "P3C", "model": "P3C", "source": "cloud", "serial": "SYNTH_CLOUD_1"}],
                config_path=os.path.join(td, "p.json"),
                ams_cache_path=os.path.join(td, "a.json"),
            )
            fake_scan = lambda timeout_s=3.5: {
                "ok": True,
                "port_busy": False,
                "note": None,
                "printers": [
                    {"serial": "SYNTH_CLOUD_1", "ip": "10.20.30.11", "model": "P3C", "name": "P3C", "bind_state": "bound"},
                    parsed,
                ],
            }
            res = pm.discover_lan_printers(scanner=fake_scan)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["printers"]), 2)
            by_s = {x["serial"]: x for x in res["printers"]}
            self.assertTrue(by_s["SYNTH_CLOUD_1"]["already_added"])
            self.assertEqual(by_s["SYNTH_CLOUD_1"]["existing_source"], "cloud")
            self.assertFalse(by_s["SYNTH_LAN_P3C_77"]["already_added"])
            pm.close()

    def test_ipcam_support_liveview_cams_hides_unattached_optional_cameras(self):
        # P3C default spec has ["liveview", "birdseye"], but live ipcam reports only 1 cam ([4])
        st_single = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "ipcam": {"support_liveview_cams": [4], "cam_present": [4]}},
            model="P3C", serial="SYNTH_P3C", connected=True,
        )
        self.assertEqual(st_single["cameras"], ["liveview"])

        # When both chamber + optional birdseye are present ([4, 5]), both remain available
        st_dual = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "ipcam": {"support_liveview_cams": [4, 5]}},
            model="P3C", serial="SYNTH_P3C", connected=True,
        )
        self.assertEqual(st_dual["cameras"], ["liveview", "birdseye"])

        # When ipcam omits support_liveview_cams / cam_present, fall back to model defaults
        st_default = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE"},
            model="P3C", serial="SYNTH_P3C", connected=True,
        )
        self.assertEqual(st_default["cameras"], ["liveview", "birdseye"])

    def test_cloud_mqtt_controls_and_rejection_error_propagation(self):
        published = []

        class _FakeHub(bambu_cloud.BambuCloudMqttHub):
            def __init__(self, fail_cmd=None):
                super().__init__()
                self._fail_cmd = fail_cmd

            def start(self):
                pass

            def set_devices(self, devices):
                pass

            def get_status(self, serial, model="P1S", wait_initial_s=2.5, max_age_s=400):
                return bambu_cloud.normalize_push_status(
                    {
                        "gcode_state": "IDLE",
                        "nozzle_temper": 25.0,
                        "bed_temper": 24.0,
                        "ams": {"ams": [{"id": "33", "info": "7", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "FFFFFF"}]}]},
                    },
                    model=model, serial=serial, connected=True,
                )

            def publish_command(self, serial, payload, **kwargs):
                published.append((serial, payload))
                sec = payload.get("system") or payload.get("print") or {}
                if self._fail_cmd and sec.get("command") == self._fail_cmd:
                    raise bambu_cloud.CloudPrinterError("Printer rejected command")
                return {"result": "SUCCESS"}

        with tempfile.TemporaryDirectory() as td:
            p3c = {
                "id": "p3c",
                "name": "P3C",
                "model": "P3C",
                "source": "cloud",
                "serial": "SYNTH_P3C_CTRL",
                "gateway_url": "",
                "bsgui_url": "",
            }
            pm = printers.PrinterManager(
                printers=[p3c],
                config_path=os.path.join(td, "p.json"),
                ams_cache_path=os.path.join(td, "a.json"),
            )
            pm._cloud_hub = _FakeHub()

            res_light = pm.set_light(p3c, True)
            self.assertTrue(res_light["ok"])
            self.assertEqual(published[-1][0], "SYNTH_P3C_CTRL")
            self.assertEqual(published[-1][1]["system"]["command"], "ledctrl")
            self.assertEqual(published[-1][1]["system"]["led_mode"], "on")

            res_bed = pm.set_bed_temp(p3c, 60)
            self.assertEqual(res_bed["target"], 60)
            self.assertIn("M140 S60", published[-1][1]["print"]["param"])

            res_load = pm.ams_load_slots(p3c, ["A1", "A3"], is_load=True)
            self.assertTrue(res_load["ok"])
            self.assertEqual(published[-1][1]["print"]["command"], "multi_slot_ams_change_filament")
            self.assertEqual(
                published[-1][1]["print"]["request_array"],
                [{"ams_id": 33, "slot_id": 0}, {"ams_id": 33, "slot_id": 2}],
            )

            # Explicit firmware rejection raises AdapterError cleanly
            pm._cloud_hub = _FakeHub(fail_cmd="ledctrl")
            with self.assertRaises(printers.AdapterError):
                pm.set_light(p3c, False)
            pm.close()

    def test_reconcile_ams_assist_768_and_3_not_flagged_as_scanning(self):
        # 768 (0x0300) and 3 are Bambu AMS Assist during active printing — NOT scanning/changing
        for raw_val in (0, 3, 768):
            r = printers.reconcile_power_and_cloud_status(
                {"connected": True, "state": "RUNNING", "ams_status_main": raw_val},
                plug_state="ON",
            )
            self.assertFalse(r["ams_scanning"], f"raw_val={raw_val} should not flag ams_scanning")
        # 1/256 (filament change) and 2/512 (RFID scan) still flag ams_scanning
        for raw_val in (1, 2, 256, 512):
            r = printers.reconcile_power_and_cloud_status(
                {"connected": True, "state": "IDLE", "ams_status_main": raw_val},
                plug_state="ON",
            )
            self.assertTrue(r["ams_scanning"], f"raw_val={raw_val} should flag ams_scanning")

    def test_p1s_strips_fake_5c_chamber_placeholder_while_x1c_preserves_real_sensor(self):
        st_p1s = bambu_cloud.normalize_push_status(
            {"gcode_state": "RUNNING", "chamber_temper": 5.0, "bed_temper": 65.0, "nozzle_temper": 220.0},
            model="P1S", serial="SYNTH_P1S", connected=True,
        )
        self.assertIsNone(st_p1s["temperatures"]["chamber"])
        self.assertEqual(st_p1s["temperatures"]["bed"], 65.0)

        st_x1c = bambu_cloud.normalize_push_status(
            {"gcode_state": "RUNNING", "chamber_temper": 38.0, "bed_temper": 65.0, "nozzle_temper": 220.0},
            model="X1C", serial="SYNTH_X1C", connected=True,
        )
        self.assertEqual(st_x1c["temperatures"]["chamber"], 38.0)

    def test_m1_fetch_bound_devices_resolves_model_code_when_product_name_unknown(self):
        """Kills M1: unknown product suffix like 'Bambu Lab H2D Laser' falls back to dev_model_name ('O1D' -> 'H2D')."""
        payload = json.dumps({
            "devices": [
                {
                    "dev_id": "SYNTH_H2D_LASER",
                    "name": "Workshop H2D",
                    "dev_product_name": "Bambu Lab H2D Laser",
                    "dev_model_name": "O1D",
                    "online": True,
                    "dev_access_code": "H2DCODE1",
                },
                {
                    "dev_id": "SYNTH_P3C_CUSTOM",
                    "name": "Lab Custom",
                    "dev_product_name": "Custom Name",
                    "dev_model_name": "N11",
                    "online": True,
                    "dev_access_code": "P3CCODE2",
                },
            ]
        }).encode("utf-8")

        class _FakeResp:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return payload

        with tempfile.TemporaryDirectory() as td:
            tok_path = os.path.join(td, "token.json")
            with open(tok_path, "w", encoding="utf-8") as fh:
                json.dump({"uid": "uid42", "access_token": "tok_secret_value"}, fh)
            with mock.patch("urllib.request.urlopen", return_value=_FakeResp()):
                uid, devs = bambu_cloud.fetch_bound_devices(token_path=tok_path)
            self.assertEqual(uid, "uid42")
            self.assertEqual(len(devs), 2)
            by_id = {d["dev_id"]: d for d in devs}
            self.assertEqual(by_id["SYNTH_H2D_LASER"]["model"], "H2D")
            self.assertEqual(by_id["SYNTH_P3C_CUSTOM"]["model"], "P3C")

    def test_m2_strict_rfc1918_and_ssdp_anti_spoofing(self):
        """Kills M2: reject IMDS 169.254.169.254, broadcast 255.255.255.255, loopback, public IPs, spoofed Location, bad USN."""
        bad_ips = ("169.254.169.254", "255.255.255.255", "127.0.0.1", "0.0.0.0", "224.0.0.1", "8.8.8.8")
        for bad_ip in bad_ips:
            self.assertFalse(printer_specs.is_rfc1918_lan_ipv4(bad_ip), f"must reject {bad_ip}")
            self.assertIsNone(
                bambu_cloud.extract_lan_ip_from_print({"net": {"info": [{"ip": _le_ipv4_int(bad_ip)}]}}),
                f"extract_lan_ip_from_print int must reject {bad_ip}",
            )
            self.assertIsNone(
                bambu_cloud.extract_lan_ip_from_print({"ipcam": {"rtsp_url": f"rtsps://{bad_ip}/streaming/live/1"}}),
                f"extract_lan_ip_from_print rtsp_url must reject {bad_ip}",
            )
            pkt = (
                "NOTIFY * HTTP/1.1\r\n"
                f"Location: {bad_ip}\r\n"
                "NT: urn:bambulab-com:device:3dprinter:1\r\n"
                "USN: SYNTH_BAD_IP_01\r\n"
                "DevModel.bambu.com: C12\r\n\r\n"
            ).encode("utf-8")
            self.assertIsNone(lan_printer.parse_ssdp_packet(pkt, sender_ip=""), f"SSDP must reject Location={bad_ip}")
            self.assertIsNone(lan_printer.parse_ssdp_packet(pkt, sender_ip=bad_ip), f"SSDP must reject sender={bad_ip}")

        # Out-of-range integer (> 0xFFFFFFFF) must be rejected instead of masked
        overflow_ip = (1 << 32) | _le_ipv4_int("10.20.30.40")
        self.assertIsNone(bambu_cloud.extract_lan_ip_from_print({"net": {"info": [{"ip": overflow_ip}]}}))

        # Spoofed Location != sender_ip must NEVER override validated sender_ip
        spoof_pkt = (
            "NOTIFY * HTTP/1.1\r\n"
            "Location: 169.254.169.254\r\n"
            "NT: urn:bambulab-com:device:3dprinter:1\r\n"
            "USN: SYNTH_SPOOF_001\r\n"
            "DevModel.bambu.com: N11\r\n\r\n"
        ).encode("utf-8")
        parsed = lan_printer.parse_ssdp_packet(spoof_pkt, sender_ip="10.20.30.88")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["ip"], "10.20.30.88")

        # Spoofed private Location != sender_ip still uses sender_ip
        spoof_lan_pkt = spoof_pkt.replace(b"169.254.169.254", b"192.168.1.250")
        parsed2 = lan_printer.parse_ssdp_packet(spoof_lan_pkt, sender_ip="10.20.30.88")
        self.assertIsNotNone(parsed2)
        self.assertEqual(parsed2["ip"], "10.20.30.88")

        # Oversized or malformed USN rejected
        for bad_usn in ("SHORT", "A" * 65, "BAD/SERIAL_123"):
            bad_usn_pkt = (
                "NOTIFY * HTTP/1.1\r\n"
                "Location: 10.20.30.88\r\n"
                "NT: urn:bambulab-com:device:3dprinter:1\r\n"
                f"USN: {bad_usn}\r\n"
                "DevModel.bambu.com: C12\r\n\r\n"
            ).encode("utf-8")
            self.assertIsNone(lan_printer.parse_ssdp_packet(bad_usn_pkt, sender_ip="10.20.30.88"))

    def test_m3_camera_stream_worker_redacts_embedded_rtsps_credentials(self):
        """Kills M3: _CameraStreamWorker error logging never leaks embedded RTSPS credentials."""
        secret = "SuperSecret#Code99"
        enc = "SuperSecret%23Code99"
        src = {"type": "bambu_rtsps", "ip": "10.20.30.40", "port": 322, "cam": "liveview", "code": secret}
        worker = printers._CameraStreamWorker(src, ("bambu_rtsps", "10.20.30.40", 322, "liveview", None), cache_key=("p3c", "liveview"))

        def _boom(*_a, **_kw):
            raise ConnectionError(f"ffmpeg failed on rtsps://bblp:{enc}@10.20.30.40:322/streaming/live/1 raw={secret}")

        buf = io.StringIO()
        with mock.patch.object(camera, "open_camera_frames", side_effect=_boom), contextlib.redirect_stdout(buf):
            worker._run()
        out = buf.getvalue()
        self.assertIn("<REDACTED>", out)
        self.assertNotIn(secret, out)
        self.assertNotIn(enc, out)

    def test_m4_busy_unbind_protection_full_cleanup_and_slice_invalidation(self):
        """Kills M4: WorkspaceHub.sync_cloud_printers refuses to delete busy cloud printer,
        cleans all maps on unbind, and reselects + invalidates/cancels slices when selected model changes."""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "printers.json")
            initial = {
                "printers": [
                    {"id": "h2d-cloud", "name": "H2D", "model": "H2D", "source": "cloud", "serial": "SYNTH_H2D_1", "gateway_url": ""},
                    {"id": "p1s-cloud", "name": "P1S", "model": "P1S", "source": "cloud", "serial": "SYNTH_P1S_1", "gateway_url": ""},
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(initial, fh)

            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG", "BAM_AMS_CACHE")}
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = cfg_path
            os.environ["BAM_AMS_CACHE"] = os.path.join(td, "ams.json")
            try:
                hub = ws_server.WorkspaceHub()
                hub.printer_mgr._sync_cloud_hub_devices = lambda: None
                hub.orchestrator.selected_printer_id = "h2d-cloud"

                # Populate per-printer maps on h2d-cloud to verify full cleanup on unbind
                fake_worker = mock.MagicMock()
                fake_lan = mock.MagicMock()
                hub.printer_mgr._cam_workers[("h2d-cloud", "liveview")] = fake_worker
                hub.printer_mgr._cam_locks[("h2d-cloud", "liveview")] = threading.Lock()
                hub.printer_mgr._cam_cache[("h2d-cloud", "liveview")] = (1.0, b"jpg", "t")
                hub.printer_mgr._cam_frame_seq[("h2d-cloud", "liveview")] = 7
                hub.printer_mgr._active_tls_streams[("h2d-cloud", "liveview")] = True
                hub.printer_mgr._lan_clients["h2d-cloud"] = (("k",), fake_lan)
                hub.printer_mgr._cloud_access_codes["SYNTH_H2D_1"] = "SECRET_H2D"
                hub.printer_mgr._cloud_online_hints["SYNTH_H2D_1"] = True

                # 1. While h2d-cloud has an active orchestrator print job, unbind MUST be deferred
                hub.orchestrator.jobs["h2d-cloud"] = {"state": "printing", "printer_id": "h2d-cloud"}
                only_p1s = [{
                    "dev_id": "SYNTH_P1S_1", "name": "P1S", "model": "P1S",
                    "dev_product_name": "P1S", "dev_model_name": "C12", "online": True, "dev_access_code": "P1SCODE",
                }]
                res_busy = hub.sync_cloud_printers(force=True, fetcher=lambda: ("u1", only_p1s))
                self.assertEqual(res_busy["removed"], [])
                self.assertEqual(res_busy["deferred_removed"], ["h2d-cloud"])
                self.assertIn("h2d-cloud", hub.printer_mgr.by_id)

                # 2. Once idle, unbind removes h2d-cloud, cleans ALL maps, reselects p1s-cloud,
                #    and cancels/invalidates slices because model changed H2D -> P1S!
                hub.orchestrator.jobs.pop("h2d-cloud", None)
                hub.printer_mgr._last_status.pop("h2d-cloud", None)
                with mock.patch.object(hub.orchestrator, "cancel_slice") as mock_cancel, \
                     mock.patch.object(hub, "invalidate_slices_for_printer_change_locked") as mock_inv:
                    res_idle = hub.sync_cloud_printers(force=True, fetcher=lambda: ("u1", only_p1s))

                self.assertEqual(res_idle["removed"], ["h2d-cloud"])
                self.assertEqual(res_idle["selected_printer_id"], "p1s-cloud")
                mock_cancel.assert_called_once_with(cancel_all=True, preserve_print_jobs=True)
                mock_inv.assert_called_once_with("P1S")

                # Verify full map cleanup + worker/client shutdown
                fake_worker.stop.assert_called_once()
                fake_lan.close.assert_called_once()
                self.assertNotIn(("h2d-cloud", "liveview"), hub.printer_mgr._cam_workers)
                self.assertNotIn(("h2d-cloud", "liveview"), hub.printer_mgr._cam_locks)
                self.assertNotIn(("h2d-cloud", "liveview"), hub.printer_mgr._cam_cache)
                self.assertNotIn(("h2d-cloud", "liveview"), hub.printer_mgr._cam_frame_seq)
                self.assertNotIn(("h2d-cloud", "liveview"), hub.printer_mgr._active_tls_streams)
                self.assertNotIn("h2d-cloud", hub.printer_mgr._lan_clients)
                self.assertNotIn("SYNTH_H2D_1", hub.printer_mgr._cloud_access_codes)
                self.assertNotIn("SYNTH_H2D_1", hub.printer_mgr._cloud_online_hints)
                hub.printer_mgr.close()
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_m5_legacy_entry_linked_to_cloud_strips_persisted_access_code(self):
        """Kills M5: legacy entry carrying access_code linked to cloud strips access_code from printers.json."""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "printers.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": [{
                        "id": "p1s-default",
                        "name": "P1S",
                        "model": "P1S",
                        "gateway_url": "http://127.0.0.1:8010",
                        "access_code": "LEAKED_OLD_CODE",
                    }]
                }, fh)
            pm = printers.PrinterManager(config_path=cfg_path, ams_cache_path=os.path.join(td, "ams.json"))
            pm._sync_cloud_hub_devices = lambda: None
            res = pm.sync_cloud_printers(
                force=True,
                fetcher=lambda: ("u1", [{
                    "dev_id": "SYNTH_P1S_M5", "name": "P1S", "model": "P1S",
                    "dev_product_name": "P1S", "dev_model_name": "C12",
                    "online": True, "dev_access_code": "CLOUD_MEM_CODE",
                }]),
            )
            self.assertTrue(res["ok"])
            self.assertNotIn("access_code", pm.get("p1s-default"))
            with open(cfg_path, encoding="utf-8") as fh:
                disk = fh.read()
            self.assertNotIn("LEAKED_OLD_CODE", disk)
            self.assertNotIn("CLOUD_MEM_CODE", disk)
            pm.close()

    def test_fresh_cloud_replaces_synthesized_default_and_empty_list_never_resurrects(self):
        """Fresh install without printers.json replaces synthesized p1s-default with clean Cloud MQTT printer;
        explicit {'printers': []} never resurrects p1s-default; BAM_VIDEO_MODE_FILE does not bleed."""
        with tempfile.TemporaryDirectory() as td:
            # 1. Explicit empty list must NOT resurrect p1s-default
            empty_cfg = os.path.join(td, "empty.json")
            with open(empty_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)
            self.assertEqual(printers.load_printers(empty_cfg), [])

            # 2. BAM_VIDEO_MODE_FILE must NOT bleed onto non-default printers
            old_vm = os.environ.get("BAM_VIDEO_MODE_FILE")
            os.environ["BAM_VIDEO_MODE_FILE"] = "/tmp/test_vm.json"
            try:
                multi_cfg = os.path.join(td, "multi.json")
                with open(multi_cfg, "w", encoding="utf-8") as fh:
                    json.dump({"printers": [
                        {"id": "p1s-default", "name": "P1S", "model": "P1S"},
                        {"id": "cloud-p3c", "name": "P3C", "model": "P3C", "source": "cloud", "serial": "SYNTH_P3C"},
                    ]}, fh)
                loaded = {p["id"]: p for p in printers.load_printers(multi_cfg)}
                self.assertEqual(loaded["p1s-default"]["video_mode_file"], "/tmp/test_vm.json")
                self.assertIsNone(loaded["cloud-p3c"]["video_mode_file"])
            finally:
                if old_vm is None:
                    os.environ.pop("BAM_VIDEO_MODE_FILE", None)
                else:
                    os.environ["BAM_VIDEO_MODE_FILE"] = old_vm

            # 3. Fresh install (no printers.json yet) + cloud P1S must NOT trap it on dead :8010
            fresh_cfg = os.path.join(td, "nonexistent_printers.json")
            pm = printers.PrinterManager(config_path=fresh_cfg, ams_cache_path=os.path.join(td, "ams.json"))
            pm._sync_cloud_hub_devices = lambda: None
            res = pm.sync_cloud_printers(
                force=True,
                fetcher=lambda: ("u1", [{
                    "dev_id": "SYNTH_FRESH_P1S", "name": "Office P1S", "model": "P1S",
                    "dev_product_name": "P1S", "dev_model_name": "C12",
                    "online": True, "dev_access_code": "FRESH_CODE",
                }]),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(len(pm.printers), 1)
            p = pm.printers[0]
            self.assertEqual(p["serial"], "SYNTH_FRESH_P1S")
            self.assertEqual(p["gateway_url"], "")
            self.assertTrue(pm._is_cloud_mqtt(p))
            with open(fresh_cfg, encoding="utf-8") as fh:
                self.assertNotIn("_synthesized_default", fh.read())
            pm.close()

    def test_mqtt_commands_thermal_bounds_and_expect_cmd_timeout(self):
        """BambuMqttCommandsMixin enforces thermal bounds directly and publish_command raises on expect_cmd timeout."""
        hub = bambu_cloud.BambuCloudMqttHub()
        client = hub.client_for("SYNTH_H2D_T", model="H2D")
        for bad_noz in (-10, 999, float("nan"), True):
            with self.assertRaises(ValueError):
                client.set_nozzle_temp(bad_noz)
        for bad_bed in (-5, 200, float("inf"), False):
            with self.assertRaises(ValueError):
                client.set_bed_temp(bad_bed)
        for bad_chm in (-1, 100, float("nan")):
            with self.assertRaises(ValueError):
                client.set_chamber_temp(bad_chm)

        # Explicit expect_cmd timeout raises CloudPrinterError
        class _FakeSock:
            def sendall(self, _data):
                pass

        hub2 = bambu_cloud.BambuCloudMqttHub()
        hub2.start = lambda: None
        with hub2._lock:
            hub2._connected = True
            hub2._sock = _FakeSock()
            hub2._devices = {"SYNTH_T": {"model": "P1S", "online_hint": True}}
            ev = threading.Event()
            ev.set()
            hub2._device_ready["SYNTH_T"] = ev
        with self.assertRaises(bambu_cloud.CloudPrinterError):
            hub2.publish_command(
                "SYNTH_T",
                {"print": {"command": "project_file"}},
                wait_status_s=0.0,
                expect_cmd="project_file",
                wait_cmd_s=0.05,
            )

    def test_camera_id_explicit_mapping_h2d_liveview_and_birdseye(self):
        """Explicit camera IDs [1, 3] on H2D map to ['liveview', 'birdseye'] (not ['liveview', 'nozzle'])."""
        st = bambu_cloud.normalize_push_status(
            {"gcode_state": "IDLE", "ipcam": {"support_liveview_cams": [1, 3]}},
            model="H2D", serial="SYNTH_H2D_CAM", connected=True,
        )
        self.assertEqual(st["cameras"], ["liveview", "birdseye"])

    def test_discover_lan_origin_check_post_endpoint_and_single_flight(self):
        """GET/POST /api/printers/discover-lan enforce Origin and single-flight/cooldown caching."""
        scan_calls = []

        def _fake_scan(timeout_s=3.5):
            scan_calls.append(timeout_s)
            return {
                "ok": True,
                "printers": [{"serial": "SYNTH_LAN_01", "ip": "10.20.30.50", "model": "P1S", "name": "P1S"}],
                "port_busy": False,
                "note": None,
            }

        with tempfile.TemporaryDirectory() as td:
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG", "BAM_AMS_CACHE")}
            cfg_path = os.path.join(td, "printers.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p1s-default", "name": "P1S", "model": "P1S"}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = cfg_path
            os.environ["BAM_AMS_CACHE"] = os.path.join(td, "ams.json")
            try:
                hub = ws_server.WorkspaceHub()
                handler_cls = http_routes.make_handler(hub)
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                try:
                    with mock.patch.object(lan_printer, "discover_lan_printers", side_effect=_fake_scan):
                        # Cross-origin GET must be rejected with 403
                        req_bad = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/printers/discover-lan",
                            headers={"Origin": "https://evil.example"},
                            method="GET",
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                            urllib.request.urlopen(req_bad, timeout=5)
                        self.assertEqual(ctx_bad.exception.code, 403)
                        self.assertEqual(len(scan_calls), 0)

                        # Same-origin POST succeeds and caps timeout <= 5.0
                        req_post = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/printers/discover-lan",
                            data=json.dumps({"timeout": 99.0}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "Origin": f"http://127.0.0.1:{port}",
                            },
                            method="POST",
                        )
                        with urllib.request.urlopen(req_post, timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            body = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(body["ok"])
                        self.assertEqual(len(body["printers"]), 1)
                        self.assertEqual(scan_calls, [5.0])

                        # Immediate repeat GET hits cooldown cache (still only 1 underlying scan!)
                        req_get = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/printers/discover-lan?timeout=2.0",
                            headers={"Origin": f"http://127.0.0.1:{port}"},
                            method="GET",
                        )
                        with urllib.request.urlopen(req_get, timeout=5) as resp2:
                            self.assertEqual(resp2.status, 200)
                        self.assertEqual(len(scan_calls), 1)
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    hub.printer_mgr.close()
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_rtsp_url_frames_drains_large_stderr_without_deadlock_and_redacts_tail(self):
        """rtsp_url_frames drains >128 KB stderr concurrently without deadlocking and redacts error tail on failure."""
        real_popen = subprocess.Popen
        jpg1 = b"\xff\xd8FRAME_ONE_DATA\xff\xd9"
        jpg2 = b"\xff\xd8FRAME_TWO_DATA\xff\xd9"

        # 1. Success path: child dumps 256 KB to stderr (4x OS pipe buffer) while streaming 2 MJPEG frames on stdout
        ok_script = (
            "import sys\n"
            "err = b'W' * 8192\n"
            "for _ in range(16):\n"
            "    sys.stderr.buffer.write(err)\n"
            "sys.stderr.buffer.flush()\n"
            f"sys.stdout.buffer.write({jpg1!r})\n"
            "sys.stdout.buffer.flush()\n"
            "for _ in range(16):\n"
            "    sys.stderr.buffer.write(err)\n"
            "sys.stderr.buffer.flush()\n"
            f"sys.stdout.buffer.write({jpg2!r})\n"
            "sys.stdout.buffer.flush()\n"
        )

        def _spawn_ok(_cmd, **kw):
            return real_popen([sys.executable, "-c", ok_script], **kw)

        t0 = time.monotonic()
        with mock.patch.object(subprocess, "Popen", side_effect=_spawn_ok):
            got = list(camera.rtsp_url_frames(
                "rtsps://bblp:TopSecret99@10.20.30.40:322/streaming/live/1",
                ffmpeg_bin="/fake/ffmpeg",
                secret="TopSecret99",
            ))
        self.assertEqual(got, [jpg1, jpg2])
        self.assertLess(time.monotonic() - t0, 5.0)

        # 2. Failure path: child dumps >128 KB to stderr ending with credential-bearing error tail, exits 1
        fail_script = (
            "import sys\n"
            "for _ in range(32):\n"
            "    sys.stderr.buffer.write(b'X' * 4096)\n"
            "sys.stderr.buffer.write(b'\\nFATAL rtsps://bblp:TopSecret99@10.20.30.40:322/streaming/live/1 tail_marker_42\\n')\n"
            "sys.stderr.buffer.flush()\n"
            "sys.exit(1)\n"
        )

        def _spawn_fail(_cmd, **kw):
            return real_popen([sys.executable, "-c", fail_script], **kw)

        with mock.patch.object(subprocess, "Popen", side_effect=_spawn_fail):
            with self.assertRaises(ConnectionError) as ctx:
                list(camera.rtsp_url_frames(
                    "rtsps://bblp:TopSecret99@10.20.30.40:322/streaming/live/1",
                    ffmpeg_bin="/fake/ffmpeg",
                    secret="TopSecret99",
                ))
        msg = str(ctx.exception)
        self.assertIn("tail_marker_42", msg)
        self.assertIn("<REDACTED>", msg)
        self.assertNotIn("TopSecret99", msg)

    def test_camera_stream_worker_idle_watchdog_stops_stalled_generator(self):
        """_CameraStreamWorker idle watchdog stops a stalled generator (zero frames) once LINGER_S elapses."""
        started = threading.Event()
        unblock = threading.Event()

        class _FakeStalledProc:
            def __init__(self):
                self.terminated = False

            def poll(self):
                return 0 if self.terminated else None

            def terminate(self):
                self.terminated = True
                unblock.set()

            def kill(self):
                self.terminated = True
                unblock.set()

            def wait(self, timeout=None):
                return 0

        fake_proc = _FakeStalledProc()

        def _stalled_gen(_src, timeout=12.0, on_proc=None):
            if on_proc is not None:
                on_proc(fake_proc)
            started.set()
            # Block forever yielding zero frames until watchdog terminates fake_proc
            unblock.wait(timeout=10.0)
            if on_proc is not None:
                on_proc(None)
            return
            yield  # pragma: no cover

        src = {"type": "bambu_rtsps", "ip": "10.20.30.40", "port": 322, "cam": "liveview", "code": "12345678"}
        with mock.patch.object(camera, "open_camera_frames", side_effect=_stalled_gen):
            w = printers._CameraStreamWorker(src, ("bambu_rtsps", "10.20.30.40", 322, "liveview", None, "hash1"))
            w.LINGER_S = 0.12
            t0 = time.monotonic()
            w.start()
            self.assertTrue(started.wait(timeout=2.0))
            w._thread.join(timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertFalse(w._thread.is_alive(), "stalled worker thread was not stopped by idle watchdog")
            self.assertTrue(fake_proc.terminated, "idle watchdog did not terminate stalled ffmpeg proc")
            self.assertLess(elapsed, 1.5)

    def test_camera_worker_credential_rotation_lock_free_stop_and_no_post_evict_resurrection(self):
        """Rotating src['code'] restarts the worker with a hashed src_sig, stops old worker outside
        _cam_workers_guard, and evicted workers cannot resurrect frames in _cam_cache."""
        unblock_events = []

        def _quiet_gen(_src, timeout=12.0, on_proc=None):
            ev = threading.Event()
            unblock_events.append(ev)

            class _Proc:
                def __init__(self):
                    self.dead = False

                def poll(self):
                    return 0 if self.dead else None

                def terminate(self):
                    self.dead = True
                    ev.set()

                def kill(self):
                    self.dead = True
                    ev.set()

                def wait(self, timeout=None):
                    return 0

            proc = _Proc()
            if on_proc is not None:
                on_proc(proc)
            ev.wait(timeout=5.0)
            if on_proc is not None:
                on_proc(None)
            return
            yield  # pragma: no cover

        with tempfile.TemporaryDirectory() as td:
            pm = printers.PrinterManager(
                printers=[{"id": "p3c-rot", "name": "P3C", "model": "P3C", "gateway_url": ""}],
                config_path=os.path.join(td, "p.json"),
                ams_cache_path=os.path.join(td, "a.json"),
            )
            try:
                ck = ("p3c-rot", "liveview")
                src_v1 = {"type": "bambu_rtsps", "ip": "10.20.30.40", "port": 322, "cam": "liveview", "code": "OLD_SECRET_111"}
                src_v2 = {"type": "bambu_rtsps", "ip": "10.20.30.40", "port": 322, "cam": "liveview", "code": "NEW_SECRET_222"}

                with mock.patch.object(camera, "open_camera_frames", side_effect=_quiet_gen):
                    w1 = pm._get_or_start_cam_worker(ck, src_v1)
                    # Raw secret must NEVER appear in src_sig
                    self.assertNotIn("OLD_SECRET_111", repr(w1._src_sig))

                    # Verify old worker is stopped OUTSIDE _cam_workers_guard
                    stop_calls = []
                    orig_stop = w1.stop

                    def _wrapped_stop():
                        acquired = pm._cam_workers_guard.acquire(blocking=False)
                        if acquired:
                            pm._cam_workers_guard.release()
                        stop_calls.append(acquired)
                        return orig_stop()

                    w1.stop = _wrapped_stop

                    # Same credential reuses existing worker
                    self.assertIs(pm._get_or_start_cam_worker(ck, src_v1), w1)
                    self.assertEqual(stop_calls, [])

                    # Rotated access code starts a fresh worker and stops w1 outside _cam_workers_guard
                    w2 = pm._get_or_start_cam_worker(ck, src_v2)
                    self.assertIsNot(w2, w1)
                    self.assertNotEqual(w1._src_sig, w2._src_sig)
                    self.assertNotIn("NEW_SECRET_222", repr(w2._src_sig))
                    self.assertEqual(stop_calls, [True], "old_worker.stop() must be called outside _cam_workers_guard")

                    # Eviction prevents stale worker callback from resurrecting _cam_cache entry
                    pm._camera_pool._store_worker_frame(ck, w2, (123.0, b"\xff\xd8ok\xff\xd9", "t"))
                    self.assertIn(ck, pm._cam_cache)
                    popped = pm._camera_pool.evict_printer_collect("p3c-rot")
                    self.assertNotIn(ck, pm._cam_cache)
                    pm._camera_pool._store_worker_frame(ck, w2, (124.0, b"\xff\xd8ghost\xff\xd9", "t2"))
                    self.assertNotIn(ck, pm._cam_cache, "stale worker must NOT resurrect cache after eviction")
                    pm._camera_pool.stop_workers(popped)
            finally:
                for ev in unblock_events:
                    ev.set()
                pm.close()

    def test_empty_printers_config_workspace_hub_startup_succeeds(self):
        """WorkspaceHub + PrintOrchestrator must start cleanly when persisted printers.json has {"printers": []}."""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "printers.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)
            ams_path = os.path.join(td, "ams_cache.json")
            old_env = {k: os.environ.get(k) for k in ("BAM_PRINTERS_CONFIG", "BAM_AMS_CACHE")}
            os.environ["BAM_PRINTERS_CONFIG"] = cfg_path
            os.environ["BAM_AMS_CACHE"] = ams_path
            hub = None
            try:
                hub = ws_server.WorkspaceHub()
                self.assertEqual(hub.printer_mgr.printers, [])
                self.assertIsNone(hub.orchestrator.selected_printer_id)
                self.assertEqual(hub.printer_mgr.list_public(), [])
                snap = hub.snapshot_state()
                self.assertIsNone(snap.get("selected_printer_id"))
                self.assertTrue(len(snap.get("bed_mm") or []) == 2)
            finally:
                if hub is not None:
                    hub.printer_mgr.close()
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_cloud_mqtt_hub_unchanged_set_devices_no_wake_and_no_lost_wake(self):
        """(a) Unchanged set_devices() must not wake backoff; (b) wake() before _wait_stop_or_wake() is never lost."""
        hub = bambu_cloud.BambuCloudMqttHub()
        try:
            # Seed initial devices without spawning network thread
            with hub._lock:
                hub._devices = {"SYNTH_A": {"model": "P1S", "online_hint": True}}
                hub._wake_pending = False

            # (a) Repeated unchanged set_devices() does NOT wake an active backoff wait
            wait_done = threading.Event()
            elapsed_holder = []

            def _waiter():
                t0 = time.monotonic()
                hub._wait_stop_or_wake(0.35)
                elapsed_holder.append(time.monotonic() - t0)
                wait_done.set()

            with mock.patch.object(hub, "start"):
                th = threading.Thread(target=_waiter, daemon=True)
                th.start()
                time.sleep(0.05)
                hub.set_devices({"SYNTH_A": {"model": "P1S", "online_hint": True}})
                hub.set_devices({"SYNTH_A": {"model": "P1S", "online_hint": False}})
                self.assertTrue(wait_done.wait(timeout=2.0))
                self.assertGreaterEqual(elapsed_holder[0], 0.28, "unchanged set_devices() must NOT defeat backoff")

                # Adding a new serial DOES wake an active wait immediately
                wait_done2 = threading.Event()
                elapsed_holder2 = []

                def _waiter2():
                    t0 = time.monotonic()
                    hub._wait_stop_or_wake(5.0)
                    elapsed_holder2.append(time.monotonic() - t0)
                    wait_done2.set()

                th2 = threading.Thread(target=_waiter2, daemon=True)
                th2.start()
                time.sleep(0.05)
                hub.set_devices({
                    "SYNTH_A": {"model": "P1S", "online_hint": True},
                    "SYNTH_B": {"model": "P3C", "online_hint": True},
                })
                self.assertTrue(wait_done2.wait(timeout=1.0))
                self.assertLess(elapsed_holder2[0], 0.5, "adding a serial must wake backoff promptly")

            # (b) wake() called right BEFORE _wait_stop_or_wake(5.0) must return immediately (never lost)
            hub.wake()
            t0 = time.monotonic()
            hub._wait_stop_or_wake(5.0)
            self.assertLess(time.monotonic() - t0, 0.2, "wake() arriving just before wait must not be lost")
        finally:
            hub.close()

    def test_synthesized_default_not_persisted_busy_defer_and_post_fetch_active_pids(self):
        """_synthesized_default is never persisted, busy synth default is deferred, and post-fetch active_pids blocks unbind."""
        with tempfile.TemporaryDirectory() as td:
            # 1. Adding a manual printer when _synthesized_default exists (legacy PRINTER_GATEWAY_URL mode)
            #    must NOT persist fake p1s-default
            cfg_path = os.path.join(td, "printers.json")
            with mock.patch.dict(os.environ, {"PRINTER_GATEWAY_URL": "http://127.0.0.1:8010"}, clear=False):
                pm = printers.PrinterManager(
                    config_path=cfg_path,
                    ams_cache_path=os.path.join(td, "ams.json"),
                )
            try:
                self.assertTrue(pm.printers[0].get("_synthesized_default"))
                with mock.patch.object(bambu_cloud.BambuCloudMqttHub, "start"):
                    pm.add_printer({
                        "id": "lan-a1",
                        "name": "A1 LAN",
                        "model": "A1",
                        "lan_ip": "10.0.0.55",
                        "serial": "SYNTH_A1_LAN",
                        "access_code": "12345678",
                    })
                    with open(cfg_path, "r", encoding="utf-8") as fh:
                        saved = json.load(fh)["printers"]
                    saved_ids = [p["id"] for p in saved]
                    self.assertEqual(saved_ids, ["lan-a1"])
                    self.assertNotIn("p1s-default", saved_ids)

                    # 2. Step 0 defers removing busy _synthesized_default
                    res = pm.sync_cloud_printers(
                        force=True,
                        fetcher=lambda: ("u1", [{"dev_id": "SYNTH_CLD_1", "name": "Cloud P1S", "dev_product_name": "P1S"}]),
                        active_printer_ids={"p1s-default"},
                    )
                    self.assertIn("p1s-default", res["deferred_removed"])
                    self.assertNotIn("p1s-default", res["removed"])
            finally:
                pm.close()

            # 3. WorkspaceHub.sync_cloud_printers evaluates active_pids AFTER fetcher() completes (no TOCTOU unbind)
            cfg2 = os.path.join(td, "printers2.json")
            with open(cfg2, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{
                    "id": "cloud-p1s",
                    "name": "Cloud P1S",
                    "model": "P1S",
                    "source": "cloud",
                    "serial": "SYNTH_UNBIND_RACE",
                    "gateway_url": "",
                }]}, fh)
            old_env = {k: os.environ.get(k) for k in ("BAM_PRINTERS_CONFIG", "BAM_AMS_CACHE")}
            os.environ["BAM_PRINTERS_CONFIG"] = cfg2
            os.environ["BAM_AMS_CACHE"] = os.path.join(td, "ams2.json")
            hub = None
            try:
                with mock.patch.object(bambu_cloud.BambuCloudMqttHub, "start"):
                    hub = ws_server.WorkspaceHub()

                    def _fetcher_starts_job():
                        # Simulate a print job starting while the cloud HTTP fetch is in flight
                        with hub.orchestrator.lock:
                            hub.orchestrator.jobs["cloud-p1s"] = {"state": "printing", "job_id": "j-race"}
                        return ("u1", [])

                    sync_res = hub.sync_cloud_printers(force=True, fetcher=_fetcher_starts_job)
                    self.assertIn("cloud-p1s", sync_res["deferred_removed"])
                    self.assertNotIn("cloud-p1s", sync_res["removed"])
                    self.assertIn("cloud-p1s", hub.printer_mgr.by_id)
            finally:
                if hub is not None:
                    hub.printer_mgr.close()
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_camera_pool_tls_stream_stops_on_eviction_and_blocks_cache_resurrection(self):
        """Evicting a printer closes active :6000 TLS camera sockets, terminates the stream, and prevents cache resurrection."""
        from workspace import camera_pool

        pool = camera_pool.CameraPool()
        sock_closed = threading.Event()
        gen_closed = threading.Event()
        first_frame_sent = threading.Event()
        proceed_second = threading.Event()

        class _FakeTlsSock:
            def close(self):
                sock_closed.set()
                proceed_second.set()

        def _fake_tls_frames(_src, timeout=15.0, on_sock=None):
            sock = _FakeTlsSock()
            if on_sock is not None:
                on_sock(sock)
            try:
                yield b"\xff\xd8FRAME1\xff\xd9"
                first_frame_sent.set()
                proceed_second.wait(timeout=5.0)
                yield b"\xff\xd8GHOST_AFTER_EVICT\xff\xd9"
            finally:
                if on_sock is not None:
                    on_sock(None)
                gen_closed.set()

        ck = ("p1s-evict", "liveview")
        src = {"type": "bambu_tls_jpeg", "ip": "10.0.0.5", "port": 6000, "code": "12345678", "cam": "liveview"}
        received = []

        def _consumer():
            for frame in pool.iter_mjpeg_frames(ck, src, timeout=5.0):
                received.append(frame)

        with mock.patch.object(camera, "open_camera_frames", side_effect=_fake_tls_frames):
            th = threading.Thread(target=_consumer, daemon=True)
            th.start()
            self.assertTrue(first_frame_sent.wait(timeout=2.0))
            self.assertIn(ck, pool._cam_cache)
            pool.evict_printer("p1s-evict")
            th.join(timeout=2.0)

        self.assertTrue(sock_closed.is_set(), "evict_printer must close active :6000 TLS socket")
        self.assertTrue(gen_closed.is_set(), "evict_printer must close active :6000 generator")
        self.assertEqual(received, [b"\xff\xd8FRAME1\xff\xd9"])
        self.assertNotIn(ck, pool._cam_cache, "evicted :6000 TLS stream must NOT resurrect _cam_cache")

    def test_discover_lan_rejects_cross_site_sec_fetch_site(self):
        """GET /api/printers/discover-lan must reject Sec-Fetch-Site: cross-site with 403."""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "printers.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": []}, fh)
            old_env = {k: os.environ.get(k) for k in ("BAM_PRINTERS_CONFIG", "BAM_AMS_CACHE")}
            os.environ["BAM_PRINTERS_CONFIG"] = cfg_path
            os.environ["BAM_AMS_CACHE"] = os.path.join(td, "ams.json")
            hub = None
            httpd = None
            try:
                hub = ws_server.WorkspaceHub()
                handler_cls = http_routes.make_handler(hub_getter=lambda: hub, web_dir_getter=lambda: td)
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()

                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/printers/discover-lan?timeout=0.5",
                    headers={"Sec-Fetch-Site": "cross-site"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()
            finally:
                if httpd is not None:
                    httpd.shutdown()
                    httpd.server_close()
                if hub is not None:
                    hub.printer_mgr.close()
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_server_signal_handler_is_async_signal_safe(self):
        """workspace/server_lifecycle.py (or server.py) _handle_term must only write to a pipe (no threading.Event/Thread in signal handler)."""
        import ast

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        handle_term = None
        for rel in ("workspace/server_lifecycle.py", "workspace/server.py"):
            fpath = os.path.join(repo_root, rel)
            with open(fpath, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=fpath)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "_handle_term":
                    handle_term = node
                    break
            if handle_term is not None:
                break
        self.assertIsNotNone(handle_term, "_handle_term not found in workspace/server_lifecycle.py or workspace/server.py")
        calls = []
        for sub in ast.walk(handle_term):
            if isinstance(sub, ast.Call):
                if isinstance(sub.func, ast.Attribute):
                    calls.append(sub.func.attr)
                elif isinstance(sub.func, ast.Name):
                    calls.append(sub.func.id)
        self.assertIn("write", calls)
        self.assertNotIn("Thread", calls)
        self.assertNotIn("start", calls)
        self.assertNotIn("set", calls)


if __name__ == "__main__":
    unittest.main()
