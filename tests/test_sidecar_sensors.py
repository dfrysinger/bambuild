"""Unit tests for Home Assistant sidecar sensor augmentation."""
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

    def test_sanitize_sidecar_sensors_validation_and_defaults(self):
        cleaned = sidecar_sensors.sanitize_sidecar_sensors([
            {"role": "chamber_temp", "entity_id": "sensor.enclosure_temp"},
            {"role": "chamber_humidity", "entity_id": "sensor.enclosure_rh"},
            {"role": "custom", "entity_id": "sensor.air_voc", "label": "VOC", "unit": "ppb"},
        ])
        self.assertEqual(len(cleaned), 3)
        self.assertEqual(cleaned[0]["id"], "chamber_temp")
        self.assertEqual(cleaned[0]["label"], "Chamber")
        self.assertEqual(cleaned[1]["label"], "Chamber RH")
        self.assertEqual(cleaned[2]["label"], "VOC")

        with self.assertRaises(ValueError):
            sidecar_sensors.sanitize_sidecar_sensors([{"entity_id": "../bad"}])
        with self.assertRaises(ValueError):
            sidecar_sensors.sanitize_sidecar_sensors([{"entity_id": "sensor.ok", "role": "invalid"}])

    def test_normalize_temp_c_converts_fahrenheit(self):
        self.assertAlmostEqual(sidecar_sensors.normalize_temp_c(95.0, "°F"), 35.0, places=2)
        self.assertAlmostEqual(sidecar_sensors.normalize_temp_c(33.42, "°C"), 33.42, places=2)

    def test_read_printer_sidecar_sensors_and_p1s_chamber_augmentation(self):
        fake_states = {
            "sensor.enclosure_temp": {
                "state": "92.12",
                "attributes": {"unit_of_measurement": "°F", "friendly_name": "Enclosure Temp"},
                "last_updated": "2026-12-30T00:00:00Z",
            },
            "sensor.enclosure_rh": {
                "state": "24.6",
                "attributes": {"unit_of_measurement": "%", "friendly_name": "Enclosure RH"},
                "last_updated": "2026-12-30T00:00:00Z",
            },
        }
        pr = {
            "id": "p1s-test",
            "name": "P1S",
            "model": "P1S",
            "sidecar_sensors": [
                {"id": "chamber_temp", "role": "chamber_temp", "label": "Chamber", "source": "ha", "entity_id": "sensor.enclosure_temp"},
                {"id": "chamber_humidity", "role": "chamber_humidity", "label": "Chamber RH", "source": "ha", "entity_id": "sensor.enclosure_rh"},
            ],
        }
        res = sidecar_sensors.read_printer_sidecar_sensors(pr, fetcher=lambda eid: fake_states[eid])
        self.assertAlmostEqual(res["chamber_temp_c"], 33.4, places=1)
        self.assertAlmostEqual(res["chamber_humidity_pct"], 24.6, places=1)
        self.assertEqual(len(res["readings"]), 2)
        self.assertEqual(res["readings"][0]["display"], "33°C")
        self.assertEqual(res["readings"][1]["display"], "25%")

        # Verify PrinterManager persists sidecar_sensors cleanly (0o600) and augments P1S chamber temp
        class _StubHttp:
            def request_json(self, method, url, body=None, timeout=5.0):
                if "/status" in url and "/smart-plugs/" not in url:
                    return 200, {
                        "connected": True,
                        "state": "RUNNING",
                        "temperatures": {"bed": 65.0, "bed_target": 65.0, "nozzle": 220.0, "nozzle_target": 220.0, "chamber": 5.0},
                        "ams": [],
                    }
                return 200, {}

        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "printers.json")
            pm = printers.PrinterManager(
                printers=[{"id": "p1s-test", "name": "P1S", "model": "P1S", "gateway_url": "http://127.0.0.1:8010"}],
                config_path=cfg,
                ams_cache_path=os.path.join(td, "ams.json"),
                http_client=_StubHttp(),
            )
            pub = pm.set_sidecar_sensors("p1s-test", pr["sidecar_sensors"])
            self.assertEqual(len(pub["sidecar_sensors"]), 2)

            orig_read = sidecar_sensors.read_printer_sidecar_sensors
            sidecar_sensors.read_printer_sidecar_sensors = lambda p, **kw: orig_read(p, fetcher=lambda eid: fake_states[eid])
            try:
                st = pm.get_status(pm.get("p1s-test"), include_plug=False)
            finally:
                sidecar_sensors.read_printer_sidecar_sensors = orig_read

            # Bogus 5.0°C from P1S firmware is replaced by real sidecar 33.4°C
            self.assertAlmostEqual(st["temperatures"]["chamber"], 33.4, places=1)
            self.assertEqual(st["temperatures"]["chamber_source"], "sidecar")
            self.assertAlmostEqual(st["chamber_humidity"], 24.6, places=1)
            self.assertEqual(len(st["sidecar_sensors"]), 2)
            pm.close()

    def test_list_ha_sensors_filters_and_prioritizes_climate(self):
        fake_all = [
            {"entity_id": "sensor.printer_energy", "state": "12", "attributes": {"friendly_name": "Energy", "unit_of_measurement": "kWh", "device_class": "energy"}},
            {"entity_id": "sensor.box_temp", "state": "31.2", "attributes": {"friendly_name": "Chamber Probe", "unit_of_measurement": "°C", "device_class": "temperature"}},
            {"entity_id": "light.office", "state": "on", "attributes": {"friendly_name": "Office Light"}},
        ]
        res = sidecar_sensors.list_ha_sensors(fetcher=lambda: fake_all)
        self.assertTrue(res["ok"])
        self.assertEqual([e["entity_id"] for e in res["entities"]], ["sensor.box_temp", "sensor.printer_energy"])

        res_q = sidecar_sensors.list_ha_sensors(query="chamber", fetcher=lambda: fake_all)
        self.assertEqual([e["entity_id"] for e in res_q["entities"]], ["sensor.box_temp"])


if __name__ == "__main__":
    unittest.main()
