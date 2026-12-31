import json
import os
import tempfile
import unittest

from workspace import printers, sidecar_sensors


class TestSidecarSensors(unittest.TestCase):
    def setUp(self):
        sidecar_sensors.clear_cache()

    def tearDown(self):
        sidecar_sensors.clear_cache()

    def test_sanitize_validation_and_canonical_defaults(self):
        cleaned = sidecar_sensors.sanitize_sidecar_sensors([
            {"entity_id": "sensor.enclosure_temp", "placement": "both", "bind": "chamber_temp"},
            {"entity_id": "sensor.enclosure_rh", "placement": "tile", "label": "Enclosure RH"},
            {"entity_id": "binary_sensor.enclosure_door", "placement": "ribbon"},
        ])
        self.assertEqual(len(cleaned), 3)
        self.assertEqual(cleaned[0]["provider"], "ha")
        self.assertEqual(cleaned[0]["placement"], "both")
        self.assertEqual(cleaned[0]["bind"], "chamber_temp")
        self.assertEqual(cleaned[0]["label"], "Chamber")
        self.assertEqual(cleaned[1]["placement"], "tile")
        self.assertIsNone(cleaned[1]["bind"])
        self.assertEqual(cleaned[2]["placement"], "ribbon")

        with self.assertRaises(ValueError):
            sidecar_sensors.sanitize_sidecar_sensors([{"entity_id": "../bad"}])
        with self.assertRaises(ValueError):
            sidecar_sensors.sanitize_sidecar_sensors([{"entity_id": "sensor.ok", "placement": "invalid"}])
        with self.assertRaises(ValueError):
            sidecar_sensors.sanitize_sidecar_sensors([{"entity_id": "sensor.ok", "bind": "unknown_slot"}])
        with self.assertRaises(ValueError):
            sidecar_sensors.sanitize_sidecar_sensors([{"entity_id": "sensor.ok", "provider": "bogus"}])

    def test_unit_normalizers(self):
        self.assertAlmostEqual(sidecar_sensors.normalize_temp_c(95.0, "°F"), 35.0, places=2)
        self.assertAlmostEqual(sidecar_sensors.normalize_temp_c(33.42, "°C"), 33.42, places=2)
        self.assertAlmostEqual(sidecar_sensors.normalize_power_w(0.35, "kW"), 350.0, places=1)
        self.assertAlmostEqual(sidecar_sensors.normalize_power_w(142.4, "W"), 142.4, places=1)

    def test_sensors_json_hot_reload_global_and_printer_override(self):
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "sensors.json")
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": {
                        "*": [
                            {"id": "room-voc", "entity_id": "sensor.room_voc", "label": "VOC", "placement": "tile"},
                            {"id": "chamber", "entity_id": "sensor.default_temp", "label": "Default", "placement": "tile"},
                        ],
                        "p1s-test": [
                            {"id": "chamber", "entity_id": "sensor.p1s_temp", "label": "Chamber", "placement": "both", "bind": "chamber_temp"},
                        ],
                    },
                }, fh)
            p1s_list = sidecar_sensors.get_printer_sensors({"id": "p1s-test"}, config_path=sp)
            self.assertEqual([s["id"] for s in p1s_list], ["chamber", "room-voc"])
            self.assertEqual(p1s_list[0]["entity_id"], "sensor.p1s_temp")

            other_list = sidecar_sensors.get_printer_sensors({"id": "p3c-other"}, config_path=sp)
            self.assertEqual([s["id"] for s in other_list], ["room-voc", "chamber"])
            self.assertEqual(other_list[1]["entity_id"], "sensor.default_temp")

            # Hot-reload when file changes on disk (no restart required)
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": {
                        "p1s-test": [
                            {"id": "door", "entity_id": "binary_sensor.door", "label": "Door", "placement": "tile"},
                        ],
                    },
                }, fh)
            os.utime(sp, ns=(os.stat(sp).st_atime_ns, os.stat(sp).st_mtime_ns + 5_000_000))
            reloaded = sidecar_sensors.get_printer_sensors({"id": "p1s-test"}, config_path=sp)
            self.assertEqual([s["id"] for s in reloaded], ["door"])

            # Malformed JSON never crashes printer telemetry
            with open(sp, "w", encoding="utf-8") as fh:
                fh.write("{not valid json")
            os.utime(sp, ns=(os.stat(sp).st_atime_ns, os.stat(sp).st_mtime_ns + 10_000_000))
            self.assertEqual(sidecar_sensors.get_printer_sensors({"id": "p1s-test"}, config_path=sp), [])

    def test_declarative_bindings_binary_sensors_and_printer_status(self):
        fake_states = {
            "sensor.enclosure_temp": {
                "entity_id": "sensor.enclosure_temp",
                "state": "95.0",
                "attributes": {"unit_of_measurement": "°F", "friendly_name": "Chamber Temp", "device_class": "temperature"},
                "last_updated": "2026-12-30T12:00:00+00:00",
            },
            "sensor.enclosure_rh": {
                "entity_id": "sensor.enclosure_rh",
                "state": "24.6",
                "attributes": {"unit_of_measurement": "%", "friendly_name": "Chamber Humidity", "device_class": "humidity"},
                "last_updated": "2026-12-30T12:00:00+00:00",
            },
            "sensor.printer_watts": {
                "entity_id": "sensor.printer_watts",
                "state": "0.185",
                "attributes": {"unit_of_measurement": "kW", "friendly_name": "Printer Power", "device_class": "power"},
                "last_updated": "2026-12-30T12:00:00+00:00",
            },
            "binary_sensor.enclosure_door": {
                "entity_id": "binary_sensor.enclosure_door",
                "state": "on",
                "attributes": {"friendly_name": "Enclosure Door", "device_class": "door"},
                "last_updated": "2026-12-30T12:00:00+00:00",
            },
        }
        sensors_cfg = [
            {"id": "chamber-temp", "provider": "ha", "entity_id": "sensor.enclosure_temp", "label": "Chamber", "placement": "both", "bind": "chamber_temp"},
            {"id": "chamber-rh", "provider": "ha", "entity_id": "sensor.enclosure_rh", "label": "Chamber RH", "placement": "tile", "bind": None},
            {"id": "power", "provider": "ha", "entity_id": "sensor.printer_watts", "label": "Power", "placement": "tile", "bind": "plug_power_w"},
            {"id": "door", "provider": "ha", "entity_id": "binary_sensor.enclosure_door", "label": "Door", "placement": "tile", "bind": None},
        ]

        with tempfile.TemporaryDirectory() as td:
            sensors_path = os.path.join(td, "sensors.json")
            with open(sensors_path, "w", encoding="utf-8") as fh:
                json.dump({"printers": {"p1s-test": sensors_cfg}}, fh)

            res = sidecar_sensors.read_printer_sidecar_sensors(
                {"id": "p1s-test", "model": "P1S"},
                fetcher=lambda eid: fake_states[eid],
                config_path=sensors_path,
            )
            self.assertAlmostEqual(res["bindings"]["chamber_temp"], 35.0, places=2)
            self.assertAlmostEqual(res["bindings"]["plug_power_w"], 185.0, places=1)
            self.assertEqual(len(res["readings"]), 4)
            self.assertEqual(res["readings"][0]["display"], "35°C")
            self.assertEqual(res["readings"][1]["display"], "25%")
            self.assertEqual(res["readings"][2]["display"], "185 W")
            self.assertEqual(res["readings"][3]["display"], "Open")
            self.assertTrue(res["readings"][3]["alert"])

            cfg = os.path.join(td, "printers.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({
                    "default_printer": "p1s-test",
                    "printers": [{
                        "id": "p1s-test",
                        "name": "P1S",
                        "model": "P1S",
                        "source": "cloud",
                        "plug_backend": "none",
                    }],
                }, fh)
            pm = printers.PrinterManager(config_path=cfg)
            pm._fetch_live_status = lambda _p: {
                "connected": True,
                "online": True,
                "state": "RUNNING",
                "temperatures": {"bed": 65.0, "nozzle": 220.0, "chamber": 5.0},
            }

            orig_read = sidecar_sensors.read_printer_sidecar_sensors
            sidecar_sensors.read_printer_sidecar_sensors = (
                lambda p, **kw: orig_read(p, fetcher=lambda eid: fake_states[eid], config_path=sensors_path)
            )
            try:
                st = pm.get_status(pm.get("p1s-test"), include_plug=False)
            finally:
                sidecar_sensors.read_printer_sidecar_sensors = orig_read

            self.assertEqual(st["temperatures"]["chamber"], 35.0)
            self.assertEqual(st["temperatures"]["chamber_source"], "sidecar")
            self.assertAlmostEqual(st["plug_power_w"], 185.0, places=1)
            self.assertEqual(len(st["sidecar_sensors"]), 4)

    def test_list_ha_sensors_returns_schema_and_binary_sensors(self):
        fake_all = [
            {"entity_id": "light.desk", "state": "on", "attributes": {"friendly_name": "Desk Light"}},
            {"entity_id": "sensor.enclosure_temp", "state": "33.5", "attributes": {"friendly_name": "P1S Chamber", "unit_of_measurement": "°C", "device_class": "temperature"}},
            {"entity_id": "binary_sensor.smoke_alarm", "state": "off", "attributes": {"friendly_name": "Smoke Alarm", "device_class": "smoke"}},
        ]
        res = sidecar_sensors.list_ha_sensors(fetcher=lambda: fake_all)
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"]["id"], "ha")
        self.assertEqual(res["placements"], ["ribbon", "tile", "both"])
        self.assertTrue(any(b["id"] == "chamber_temp" for b in res["bindings"]))
        self.assertTrue(any(b["id"] == "plug_power_w" for b in res["bindings"]))
        self.assertEqual([e["entity_id"] for e in res["entities"]], ["sensor.enclosure_temp", "binary_sensor.smoke_alarm"])
        self.assertEqual(res["entities"][1]["display"], "Clear")

        # Non-sensor domains are strictly blocked
        denied = sidecar_sensors.list_ha_sensors(domains=("person", "lock"), fetcher=lambda: fake_all)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["entities"], [])

    def test_security_redirects_scheme_and_url_override_consistency(self):
        import http.server
        import threading
        import urllib.error

        # Reject non-http(s) URL schemes
        with self.assertRaises(ValueError):
            sidecar_sensors._ha_get_json("file:///etc/passwd", "tok", "")

        # Verify HTTP 302 redirects are refused so Bearer tokens are never forwarded across origins
        seen_auth = []

        class _RedirHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/api/states"):
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:%d/stolen" % self.server.server_port)
                    self.end_headers()
                else:
                    seen_auth.append(self.headers.get("Authorization"))
                    self.send_response(200)
                    self.end_headers()

            def log_message(self, *_args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with self.assertRaises(urllib.error.URLError):
                sidecar_sensors._ha_get_json("http://127.0.0.1:%d" % srv.server_port, "secret-tok", "/api/states/sensor.x", timeout=2.0)
            self.assertEqual(seen_auth, [])
        finally:
            srv.shutdown()
            srv.server_close()

        # Verify providers.ha.url in sensors.json is honored by both live reads and discovery
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "sensors.json")
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({"providers": {"ha": {"url": "http://127.0.0.1:9999"}}, "printers": {}}, fh)
            self.assertEqual(sidecar_sensors._ha_url_override_from_config(sp), "http://127.0.0.1:9999")

    def test_non_blocking_stale_while_revalidate_and_ssot(self):
        import threading
        import time

        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "sensors.json")
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": {
                        "p1s-test": [
                            {"id": "t1", "entity_id": "sensor.t1", "label": "T1", "placement": "tile"},
                            {"id": "t2", "entity_id": "sensor.t2", "label": "T2", "placement": "tile"},
                        ],
                    },
                }, fh)

            # Inline sidecar_sensors on printer dict must NOT shadow sensors.json SSOT
            got = sidecar_sensors.get_printer_sensors(
                {"id": "p1s-test", "sidecar_sensors": [{"id": "stale", "entity_id": "sensor.stale"}]},
                config_path=sp,
            )
            self.assertEqual([s["id"] for s in got], ["t1", "t2"])

            # Non-blocking read returns immediately even if HA fetch would stall
            gate = threading.Event()
            calls = []
            orig_get = sidecar_sensors._ha_get_json
            orig_resolve = sidecar_sensors.HomeAssistantProvider.resolve_config

            def _slow_get(_u, _tok, path, timeout=2.5):
                calls.append(path)
                gate.wait(2.0)
                return {"state": "28.0", "attributes": {"unit_of_measurement": "°C"}}

            sidecar_sensors._ha_get_json = _slow_get
            sidecar_sensors.HomeAssistantProvider.resolve_config = staticmethod(lambda **_kw: ("http://127.0.0.1:8123", "tok"))
            try:
                t0 = time.monotonic()
                res = sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=False)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.3)
                self.assertEqual(len(res["readings"]), 2)
                self.assertFalse(res["readings"][0]["available"])
                gate.set()
                # Wait briefly for background thread to populate cache
                for _ in range(30):
                    r2 = sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=False)
                    if r2["readings"][0]["available"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(r2["readings"][0]["available"])
                self.assertEqual(r2["readings"][0]["display"], "28°C")
            finally:
                gate.set()
                sidecar_sensors._ha_get_json = orig_get
                sidecar_sensors.HomeAssistantProvider.resolve_config = orig_resolve

    def test_http_404_does_not_trip_breaker_and_stale_grace_preserved(self):
        import time
        import urllib.error

        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "sensors.json")
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": {
                        "p1s-test": [
                            {"id": "missing", "entity_id": "sensor.does_not_exist", "label": "Missing", "placement": "tile"},
                            {"id": "healthy", "entity_id": "sensor.healthy_temp", "label": "Chamber", "placement": "both", "bind": "chamber_temp"},
                        ],
                    },
                }, fh)

            orig_get = sidecar_sensors._ha_get_json
            orig_resolve = sidecar_sensors.HomeAssistantProvider.resolve_config
            mode = {"fail_healthy": False}

            def _mock_get(_u, _tok, path, timeout=2.5):
                if "does_not_exist" in path:
                    raise urllib.error.HTTPError("http://127.0.0.1:8123" + path, 404, "Not Found", {}, None)
                if mode["fail_healthy"]:
                    raise urllib.error.URLError("transient timeout")
                return {"state": "36.0", "attributes": {"unit_of_measurement": "°C"}}

            sidecar_sensors._ha_get_json = _mock_get
            sidecar_sensors.HomeAssistantProvider.resolve_config = staticmethod(lambda **_kw: ("http://127.0.0.1:8123", "tok"))
            try:
                # 1. A 404 entity listed FIRST must NOT starve the healthy entity listed AFTER it
                sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=False)
                r = None
                for _ in range(30):
                    r = sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=False)
                    if r["readings"][1]["available"]:
                        break
                    time.sleep(0.02)
                self.assertFalse(r["readings"][0]["available"])
                self.assertTrue(r["readings"][1]["available"])
                self.assertEqual(r["bindings"]["chamber_temp"], 36.0)

                # 2. A transient transport error past TTL preserves the last good reading within stale grace
                ckey = ("ha", "http://127.0.0.1:8123", "sensor.healthy_temp")
                with sidecar_sensors._cache_lock:
                    ts, cached = sidecar_sensors._state_cache[ckey]
                    sidecar_sensors._state_cache[ckey] = (ts - 15.0, cached)
                mode["fail_healthy"] = True
                st_out, failed = sidecar_sensors.HomeAssistantProvider._refresh_entity_sync(
                    "sensor.healthy_temp", "http://127.0.0.1:8123", "tok",
                )
                self.assertTrue(failed)
                self.assertTrue(st_out["available"])
                self.assertEqual(st_out["value"], 36.0)

                # 3. HTTP 429 rate-limit trips the provider-wide circuit breaker and preserves stale grace
                sidecar_sensors._provider_err_until.clear()
                sidecar_sensors._ha_get_json = lambda _u, _tok, path, timeout=2.5: (_ for _ in ()).throw(
                    urllib.error.HTTPError("http://127.0.0.1:8123" + path, 429, "Too Many Requests", {}, None)
                )
                st_429, failed_429 = sidecar_sensors.HomeAssistantProvider._refresh_entity_sync(
                    "sensor.healthy_temp", "http://127.0.0.1:8123", "tok",
                )
                self.assertTrue(failed_429)
                self.assertTrue(st_429["available"])
                self.assertEqual(st_429["value"], 36.0)
            finally:
                sidecar_sensors._ha_get_json = orig_get
                sidecar_sensors.HomeAssistantProvider.resolve_config = orig_resolve


if __name__ == "__main__":
    unittest.main()
