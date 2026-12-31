"""Unit tests for Bambu Cloud automatic printer sync, multi-device Cloud MQTT hub,
remove protection for cloud printers, and automatic cloud LAN camera resolution.
"""
import json
import os
import socket
import struct
import tempfile
import unittest

from cloud import bambu_cloud, lan_printer
from workspace import printers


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


if __name__ == "__main__":
    unittest.main()
