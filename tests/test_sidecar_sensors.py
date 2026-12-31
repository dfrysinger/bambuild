import json
import os
import stat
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
        pr = {
            "id": "p1s-test",
            "model": "P1S",
            "sidecar_sensors": [
                {"id": "chamber-temp", "provider": "ha", "entity_id": "sensor.enclosure_temp", "label": "Chamber", "placement": "both", "bind": "chamber_temp"},
                {"id": "chamber-rh", "provider": "ha", "entity_id": "sensor.enclosure_rh", "label": "Chamber RH", "placement": "tile", "bind": None},
                {"id": "power", "provider": "ha", "entity_id": "sensor.printer_watts", "label": "Power", "placement": "tile", "bind": "plug_power_w"},
                {"id": "door", "provider": "ha", "entity_id": "binary_sensor.enclosure_door", "label": "Door", "placement": "tile", "bind": None},
            ],
        }
        res = sidecar_sensors.read_printer_sidecar_sensors(pr, fetcher=lambda eid: fake_states[eid])
        self.assertAlmostEqual(res["bindings"]["chamber_temp"], 35.0, places=2)
        self.assertAlmostEqual(res["bindings"]["plug_power_w"], 185.0, places=1)
        self.assertEqual(len(res["readings"]), 4)
        self.assertEqual(res["readings"][0]["display"], "35°C")
        self.assertEqual(res["readings"][1]["display"], "25%")
        self.assertEqual(res["readings"][2]["display"], "185 W")
        self.assertEqual(res["readings"][3]["display"], "Open")
        self.assertTrue(res["readings"][3]["alert"])

        # Verify PrinterManager persists cleanly (0o600) and applies declarative bindings
        with tempfile.TemporaryDirectory() as td:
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
            pub = pm.set_sidecar_sensors("p1s-test", pr["sidecar_sensors"])
            self.assertEqual(len(pub["sidecar_sensors"]), 4)
            self.assertEqual(stat.S_IMODE(os.stat(cfg).st_mode), 0o600)

            orig_read = sidecar_sensors.read_printer_sidecar_sensors
            sidecar_sensors.read_printer_sidecar_sensors = lambda p, **kw: orig_read(p, fetcher=lambda eid: fake_states[eid])
            try:
                st = pm.get_status(pm.get("p1s-test"), include_plug=False)
            finally:
                sidecar_sensors.read_printer_sidecar_sensors = orig_read

            self.assertEqual(st["temperatures"]["chamber"], 35.0)
            self.assertEqual(st["temperatures"]["chamber_source"], "sidecar")
            self.assertAlmostEqual(st["plug_power_w"], 185.0, places=1)
            self.assertNotIn("chamber_humidity", st)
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

        res_q = sidecar_sensors.list_ha_sensors(query="smoke", fetcher=lambda: fake_all)
        self.assertEqual([e["entity_id"] for e in res_q["entities"]], ["binary_sensor.smoke_alarm"])


if __name__ == "__main__":
    unittest.main()
