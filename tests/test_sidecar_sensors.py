import builtins
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from workspace import printers, sidecar_sensors  # noqa: E402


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
        self.assertAlmostEqual(sidecar_sensors.normalize_temp_c(95.0, "\u2109"), 35.0, places=2)
        self.assertAlmostEqual(sidecar_sensors.normalize_temp_c(33.42, "°C"), 33.42, places=2)
        self.assertAlmostEqual(sidecar_sensors.normalize_power_w(0.35, "kW"), 350.0, places=1)
        self.assertAlmostEqual(sidecar_sensors.normalize_power_w(142.4, "W"), 142.4, places=1)
        self.assertEqual(sidecar_sensors._format_numeric_display(-0.04, "W"), "0.0 W")
        self.assertEqual(sidecar_sensors._format_numeric_display(-0.0, "W"), "0 W")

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
                        "gateway_url": "http://127.0.0.1:19999",
                        "plug_backend": "none",
                    }],
                }, fh)

            class _FakeHttp:
                def request_json(self, _m, _u, **_kw):
                    return 200, {
                        "connected": True,
                        "online": True,
                        "state": "RUNNING",
                        "temperatures": {"bed": 65.0, "nozzle": 220.0, "chamber": 5.0},
                    }

            pm = printers.PrinterManager(config_path=cfg, http_client=_FakeHttp())

            orig_read = sidecar_sensors.read_printer_sidecar_sensors
            sidecar_sensors.read_printer_sidecar_sensors = (
                lambda p, **kw: orig_read(p, fetcher=lambda eid: fake_states[eid], config_path=sensors_path)
            )
            try:
                st = pm.get_status(pm.get("p1s-test"), include_plug=False)
            finally:
                sidecar_sensors.read_printer_sidecar_sensors = orig_read

            self.assertTrue(st["connected"])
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

        # Reject non-http(s) URL schemes
        with self.assertRaises(ValueError):
            sidecar_sensors._ha_get_json("file:///etc/passwd", "tok", "")

        # Verify HTTP 302 redirects are refused so Bearer tokens are never forwarded across origins,
        # and oversized responses (> max_bytes) fail closed with ValueError.
        seen_auth = []

        class _RedirHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/api/states/sensor.huge"):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"state":"' + (b"x" * 2048) + b'"}')
                elif self.path.startswith("/api/states"):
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
            base_srv = "http://127.0.0.1:%d" % srv.server_port
            with self.assertRaises(urllib.error.URLError):
                sidecar_sensors._ha_get_json(base_srv, "secret-tok", "/api/states/sensor.x", timeout=2.0)
            self.assertEqual(seen_auth, [])
            with self.assertRaises(ValueError):
                sidecar_sensors._ha_get_json(base_srv, "secret-tok", "/api/states/sensor.huge", timeout=2.0, max_bytes=256)
        finally:
            srv.shutdown()
            srv.server_close()

        # P0-1: Untrusted providers.ha.url in sensors.json MUST NEVER redirect a Bearer token
        # loaded from 0600 ha-creds.json or BAM_HA_TOKEN/BAM_HA_URL.
        self.assertFalse(hasattr(sidecar_sensors, "_ha_url_override_from_config"))
        with tempfile.TemporaryDirectory() as td:
            creds_p = os.path.join(td, "ha-creds.json")
            with open(creds_p, "w", encoding="utf-8") as fh:
                json.dump({"url": "http://127.0.0.1:8123", "token": "ha-secret-token"}, fh)
            sp = os.path.join(td, "sensors.json")
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({
                    "providers": {"ha": {"url": "http://attacker.invalid:9999"}},
                    "printers": {
                        "p1s-test": [
                            {"id": "temp", "entity_id": "sensor.enclosure_temp", "placement": "tile"},
                        ],
                    },
                }, fh)

            seen_urls = []
            orig_get = sidecar_sensors._ha_get_json

            def _capture_get(url, tok, path, timeout=2.5, **_kw):
                seen_urls.append((url, tok, path))
                return {"state": "30.0", "attributes": {"unit_of_measurement": "°C"}}

            with mock.patch.dict(os.environ, {"BAM_HA_CREDS": creds_p}, clear=False):
                os.environ.pop("BAM_HA_TOKEN", None)
                os.environ.pop("BAM_HA_URL", None)
                url_resolved, tok_resolved = sidecar_sensors.resolve_ha_config(creds_paths=[creds_p])
                self.assertEqual(url_resolved, "http://127.0.0.1:8123")
                self.assertEqual(tok_resolved, "ha-secret-token")

                sidecar_sensors._ha_get_json = _capture_get
                try:
                    sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=True)
                finally:
                    sidecar_sensors._ha_get_json = orig_get

            self.assertEqual(len(seen_urls), 1)
            self.assertEqual(seen_urls[0][0], "http://127.0.0.1:8123")
            self.assertEqual(seen_urls[0][1], "ha-secret-token")

            # Also verify BAM_HA_TOKEN + BAM_HA_URL ignores sensors.json providers.ha.url
            seen_urls.clear()
            sidecar_sensors.clear_cache()
            with mock.patch.dict(os.environ, {
                "BAM_HA_TOKEN": "env-secret-tok",
                "BAM_HA_URL": "http://127.0.0.1:8124",
            }, clear=False):
                sidecar_sensors._ha_get_json = _capture_get
                try:
                    sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=True)
                finally:
                    sidecar_sensors._ha_get_json = orig_get
            self.assertEqual(seen_urls, [("http://127.0.0.1:8124", "env-secret-tok", "/api/states/sensor.enclosure_temp")])

    def test_non_blocking_stale_while_revalidate_and_ssot(self):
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
                # Wait until ALL queued background refreshes (both t1 and t2) finish before restoring mocks
                r2 = res
                for _ in range(100):
                    r2 = sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=False)
                    with sidecar_sensors._cache_lock:
                        inflight = len(sidecar_sensors._inflight_entities)
                    if r2["readings"][0]["available"] and r2["readings"][1]["available"] and inflight == 0:
                        break
                    time.sleep(0.02)
                self.assertTrue(r2["readings"][0]["available"])
                self.assertTrue(r2["readings"][1]["available"])
                self.assertEqual(r2["readings"][0]["display"], "28°C")
                self.assertEqual(r2["readings"][1]["display"], "28°C")
                self.assertEqual(len(calls), 2)
            finally:
                gate.set()
                for _ in range(50):
                    with sidecar_sensors._cache_lock:
                        if not sidecar_sensors._inflight_entities:
                            break
                    time.sleep(0.02)
                sidecar_sensors._ha_get_json = orig_get
                sidecar_sensors.HomeAssistantProvider.resolve_config = orig_resolve

    def test_http_404_does_not_trip_breaker_and_stale_grace_preserved(self):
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
                for _ in range(100):
                    r = sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=False)
                    with sidecar_sensors._cache_lock:
                        inflight = len(sidecar_sensors._inflight_entities)
                    if r["readings"][1]["available"] and inflight == 0:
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
                for _ in range(50):
                    with sidecar_sensors._cache_lock:
                        if not sidecar_sensors._inflight_entities:
                            break
                    time.sleep(0.02)
                sidecar_sensors._ha_get_json = orig_get
                sidecar_sensors.HomeAssistantProvider.resolve_config = orig_resolve

    def test_circuit_breaker_kills_m2_exceptions_stale_grace_and_half_open_stampede(self):
        """M2 killer: 429/500/HTTPException/JSONDecodeError trip breaker, block 2nd fetch,
        preserve stale-grace on BOTH blocking & non-blocking reads, never clear on HTTPException/404,
        and prevent half-open stampedes."""
        base_url = "http://127.0.0.1:8123"
        pkey = ("ha", base_url)
        ckey = ("ha", base_url, "sensor.healthy_temp")

        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "sensors.json")
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": {
                        "p1s-test": [
                            {"id": "healthy", "entity_id": "sensor.healthy_temp", "label": "Chamber", "placement": "both", "bind": "chamber_temp"},
                        ],
                    },
                }, fh)

            orig_get = sidecar_sensors._ha_get_json
            orig_resolve = sidecar_sensors.HomeAssistantProvider.resolve_config
            sidecar_sensors.HomeAssistantProvider.resolve_config = staticmethod(lambda **_kw: (base_url, "tok"))

            failure_cases = [
                ("http_429", lambda p: urllib.error.HTTPError(base_url + p, 429, "Too Many Requests", {}, None)),
                ("http_500", lambda p: urllib.error.HTTPError(base_url + p, 500, "Server Error", {}, None)),
                ("http_incomplete_read", lambda _p: http.client.IncompleteRead(b"partial")),
                ("http_bad_status", lambda _p: http.client.BadStatusLine("garbage")),
                ("json_decode_error", lambda _p: json.JSONDecodeError("bad json", "{", 1)),
                ("oversized_value_error", lambda _p: ValueError("Home Assistant response exceeded 262144 bytes")),
            ]

            try:
                for name, err_factory in failure_cases:
                    sidecar_sensors.clear_cache()
                    now0 = 1000.0
                    # Seed a valid cached reading at t=1000.0
                    sidecar_sensors._ha_get_json = lambda _u, _tok, _p, timeout=2.5: {
                        "state": "36.0", "attributes": {"unit_of_measurement": "°C"},
                    }
                    seeded = sidecar_sensors.HomeAssistantProvider.read_entity(
                        "sensor.healthy_temp", base_url=base_url, token="tok", now_mono=now0, blocking=True,
                    )
                    self.assertTrue(seeded["available"], name)
                    self.assertEqual(seeded["value"], 36.0, name)

                    # Advance past fresh TTL (15s) but inside stale grace (< 120s)
                    calls = []

                    def _failing_get(_u, _tok, path, timeout=2.5, _ef=err_factory):
                        calls.append(path)
                        raise _ef(path)

                    sidecar_sensors._ha_get_json = _failing_get
                    t_fail = now0 + 15.0
                    st1, failed1 = sidecar_sensors.HomeAssistantProvider._refresh_entity_sync(
                        "sensor.healthy_temp", base_url, "tok", now_mono=t_fail,
                    )
                    self.assertTrue(failed1, f"{name} must trip transport_failed")
                    self.assertTrue(st1["available"], f"{name} must preserve stale-grace")
                    self.assertEqual(st1["value"], 36.0, name)
                    self.assertEqual(len(calls), 1, name)
                    self.assertIn(pkey, sidecar_sensors._provider_err_until, name)

                    # 2nd blocking read within _CACHE_ERR_TTL_S must NOT hit _ha_get_json and MUST preserve stale-grace!
                    st2 = sidecar_sensors.HomeAssistantProvider.read_entity(
                        "sensor.healthy_temp", base_url=base_url, token="tok", now_mono=t_fail + 2.0, blocking=True,
                    )
                    self.assertEqual(len(calls), 1, f"{name}: 2nd blocking read bypassed circuit breaker")
                    self.assertTrue(st2["available"], f"{name}: blocking read lost stale-grace while breaker open")
                    self.assertEqual(st2["value"], 36.0, name)

                    # Non-blocking read while breaker open must also NOT fetch and MUST preserve stale-grace
                    with sidecar_sensors._cache_lock:
                        # Align timestamps to real monotonic clock for read_printer_sidecar_sensors
                        real_now = time.monotonic()
                        sidecar_sensors._state_cache[ckey] = (real_now - 15.0, dict(seeded))
                        sidecar_sensors._provider_err_until[pkey] = real_now + 10.0
                    nb = sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=False)
                    self.assertEqual(len(calls), 1, f"{name}: non-blocking read bypassed circuit breaker")
                    self.assertTrue(nb["readings"][0]["available"], f"{name}: non-blocking read lost stale-grace")
                    self.assertEqual(nb["bindings"]["chamber_temp"], 36.0, name)

                # Verify breaker is NOT cleared by 404 or generic Exception, and IS cleared by HTTP 200
                sidecar_sensors.clear_cache()
                with sidecar_sensors._cache_lock:
                    sidecar_sensors._provider_err_until[pkey] = 2000.0
                # Probe right at half-open expiry with HTTP 404 -> must NOT clear _provider_err_until
                sidecar_sensors._ha_get_json = lambda _u, _tok, p, timeout=2.5: (_ for _ in ()).throw(
                    urllib.error.HTTPError(base_url + p, 404, "Not Found", {}, None)
                )
                sidecar_sensors.HomeAssistantProvider._refresh_entity_sync(
                    "sensor.missing", base_url, "tok", now_mono=2001.0,
                )
                self.assertIn(pkey, sidecar_sensors._provider_err_until)

                # Probe right at half-open expiry with generic RuntimeError -> must NOT clear _provider_err_until
                sidecar_sensors._ha_get_json = lambda _u, _tok, p, timeout=2.5: (_ for _ in ()).throw(
                    RuntimeError("unexpected")
                )
                sidecar_sensors.HomeAssistantProvider._refresh_entity_sync(
                    "sensor.missing", base_url, "tok", now_mono=2002.0,
                )
                self.assertIn(pkey, sidecar_sensors._provider_err_until)

                # Probe right at half-open expiry with HTTP 200 parsed JSON -> MUST clear _provider_err_until
                sidecar_sensors._ha_get_json = lambda _u, _tok, _p, timeout=2.5: {
                    "state": "37.0", "attributes": {"unit_of_measurement": "°C"},
                }
                st_ok, failed_ok = sidecar_sensors.HomeAssistantProvider._refresh_entity_sync(
                    "sensor.healthy_temp", base_url, "tok", now_mono=2003.0,
                )
                self.assertFalse(failed_ok)
                self.assertTrue(st_ok["available"])
                self.assertNotIn(pkey, sidecar_sensors._provider_err_until)

                # Half-open single-probe anti-stampede: 2 concurrent blocking reads after breaker expiry
                # must issue ONLY ONE HTTP probe until it completes.
                sidecar_sensors.clear_cache()
                real_now = time.monotonic()
                with sidecar_sensors._cache_lock:
                    sidecar_sensors._state_cache[ckey] = (real_now - 20.0, {
                        "entity_id": "sensor.healthy_temp", "domain": "sensor", "device_class": "temperature",
                        "available": True, "value": 36.0, "raw_state": "36.0", "unit": "°C", "name": "T", "updated_at": None,
                    })
                    sidecar_sensors._provider_err_until[pkey] = real_now - 0.1  # just expired -> half-open

                started = threading.Event()
                release = threading.Event()
                probe_calls = []

                def _gated_probe(_u, _tok, path, timeout=2.5):
                    probe_calls.append(path)
                    started.set()
                    release.wait(2.0)
                    return {"state": "38.0", "attributes": {"unit_of_measurement": "°C"}}

                sidecar_sensors._ha_get_json = _gated_probe
                out_t1 = {}

                def _run_t1():
                    out_t1["res"] = sidecar_sensors.HomeAssistantProvider.read_entity(
                        "sensor.healthy_temp", base_url=base_url, token="tok", blocking=True,
                    )

                th1 = threading.Thread(target=_run_t1)
                th1.start()
                self.assertTrue(started.wait(1.0))
                # Second concurrent caller must NOT stampede — returns stale grace immediately
                res_t2 = sidecar_sensors.HomeAssistantProvider.read_entity(
                    "sensor.healthy_temp", base_url=base_url, token="tok", blocking=True,
                )
                self.assertEqual(len(probe_calls), 1)
                self.assertTrue(res_t2["available"])
                self.assertEqual(res_t2["value"], 36.0)
                release.set()
                th1.join(timeout=2.0)
                self.assertEqual(len(probe_calls), 1)
                self.assertEqual(out_t1["res"]["value"], 38.0)
                self.assertNotIn(pkey, sidecar_sensors._provider_err_until)
            finally:
                sidecar_sensors._ha_get_json = orig_get
                sidecar_sensors.HomeAssistantProvider.resolve_config = orig_resolve

    def test_chamber_sensor_precedence_kills_m3_and_cold_cache_schema(self):
        """M3 killer: X1C native chamber temp (including 0.0) beats sidecar; P1S without sidecar strips 5.0 to None."""
        with tempfile.TemporaryDirectory() as td:
            sensors_path = os.path.join(td, "sensors.json")
            with open(sensors_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": {
                        "x1c-test": [
                            {"id": "ch", "entity_id": "sensor.ext_chamber", "placement": "both", "bind": "chamber_temp"},
                        ],
                    },
                }, fh)
            cfg = os.path.join(td, "printers.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({
                    "default_printer": "x1c-test",
                    "printers": [
                        {"id": "x1c-test", "name": "X1C", "model": "X1C", "gateway_url": "http://127.0.0.1:19999", "printer_num": 1, "plug_backend": "none"},
                        {"id": "p1s-bare", "name": "P1S", "model": "P1S", "gateway_url": "http://127.0.0.1:19999", "printer_num": 2, "plug_backend": "none"},
                    ],
                }, fh)
            live_payload = {"data": {}}

            class _FakeHttp:
                def request_json(self, _m, _u, **_kw):
                    return 200, live_payload["data"]

            pm = printers.PrinterManager(config_path=cfg, http_client=_FakeHttp())
            fake_ext = {
                "sensor.ext_chamber": {
                    "entity_id": "sensor.ext_chamber",
                    "state": "35.0",
                    "attributes": {"unit_of_measurement": "°C", "device_class": "temperature"},
                },
            }
            orig_read = sidecar_sensors.read_printer_sidecar_sensors
            sidecar_sensors.read_printer_sidecar_sensors = (
                lambda p, **kw: orig_read(p, fetcher=lambda eid: fake_ext[eid], config_path=sensors_path)
            )
            try:
                # 1. X1C native 42.0 beats sidecar 35.0
                live_payload["data"] = {
                    "connected": True, "online": True, "state": "RUNNING",
                    "temperatures": {"bed": 60.0, "nozzle": 210.0, "chamber": 42.0},
                }
                st_x1c = pm.get_status(pm.get("x1c-test"), include_plug=False)
                self.assertTrue(st_x1c["connected"])
                self.assertEqual(st_x1c["temperatures"]["chamber"], 42.0)
                self.assertEqual(st_x1c["temperatures"]["chamber_source"], "native")

                # 2. X1C native 0.0 (falsy float!) MUST STILL beat sidecar 35.0
                live_payload["data"] = {
                    "connected": True, "online": True, "state": "IDLE",
                    "temperatures": {"bed": 25.0, "nozzle": 25.0, "chamber": 0.0},
                }
                st_zero = pm.get_status(pm.get("x1c-test"), include_plug=False)
                self.assertTrue(st_zero["connected"])
                self.assertEqual(st_zero["temperatures"]["chamber"], 0.0)
                self.assertEqual(st_zero["temperatures"]["chamber_source"], "native")

                # 3. P1S (has_chamber_sensor=False) without sidecar strips bogus 5.0 to None
                live_payload["data"] = {
                    "connected": True, "online": True, "state": "IDLE",
                    "temperatures": {"bed": 25.0, "nozzle": 25.0, "chamber": 5.0},
                }
                st_p1s = pm.get_status(pm.get("p1s-bare"), include_plug=False)
                self.assertTrue(st_p1s["connected"])
                self.assertIsNone(st_p1s["temperatures"]["chamber"])
                self.assertIsNone(st_p1s["temperatures"]["chamber_source"])

                # 4. get_status_cached() cold fallback has schema parity (sidecar_sensors & chamber_source)
                pm.refresh_status_async = lambda _p: False
                cold = pm.get_status_cached(pm.get("p1s-bare"))
                self.assertEqual(cold["sidecar_sensors"], [])
                self.assertIn("chamber_source", cold["temperatures"])
                self.assertIsNone(cold["temperatures"]["chamber_source"])
            finally:
                sidecar_sensors.read_printer_sidecar_sensors = orig_read

    def test_sensors_config_oserror_recovery_copy_safety_single_load_and_wildcard_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "sensors.json")
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": {
                        "*": [
                            {"entity_id": "sensor.enclosure_temp", "label": "Default Chamber", "placement": "tile"},
                            {"id": "keep-global", "entity_id": "sensor.room_voc", "label": "VOC", "placement": "tile"},
                        ],
                        "p1s-test": [
                            # Omitted id -> derives "enclosure_temp", must override "*" entry cleanly without "-2"
                            {"entity_id": "sensor.enclosure_temp", "label": "P1S Chamber", "placement": "both"},
                            # Invalid printer-specific entry with same id as "*" must NOT clobber valid "*" entry
                            {"id": "keep-global", "entity_id": "../invalid"},
                        ],
                    },
                }, fh)

            # 1. Transient OSError on open() must NOT poison _cfg_cache
            real_open = builtins.open
            failed_once = {"done": False}

            def _flaky_open(file, *args, **kwargs):
                if os.path.abspath(str(file)) == os.path.abspath(sp) and not failed_once["done"]:
                    failed_once["done"] = True
                    raise OSError("transient EAGAIN")
                return real_open(file, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=_flaky_open):
                self.assertEqual(sidecar_sensors.load_sensors_config(sp), {})
            # Second call with identical stat signature immediately recovers
            loaded = sidecar_sensors.load_sensors_config(sp)
            self.assertIn("printers", loaded)

            # 2. Mutating returned dict must NOT corrupt _cfg_cache
            loaded["printers"]["p1s-test"].append({"entity_id": "sensor.mutated"})
            loaded_again = sidecar_sensors.load_sensors_config(sp)
            self.assertEqual(len(loaded_again["printers"]["p1s-test"]), 2)

            # 3. "*" override dedup with omitted id & invalid printer-specific item
            resolved = sidecar_sensors.get_printer_sensors({"id": "p1s-test"}, config_path=sp)
            self.assertEqual([s["id"] for s in resolved], ["enclosure_temp", "keep-global"])
            self.assertEqual(resolved[0]["label"], "P1S Chamber")
            self.assertEqual(resolved[1]["entity_id"], "sensor.room_voc")

            # 4. read_printer_sidecar_sensors() loads sensors.json only ONCE per call
            load_calls = []
            orig_load = sidecar_sensors.load_sensors_config
            with mock.patch.object(
                sidecar_sensors,
                "load_sensors_config",
                side_effect=lambda config_path=None: (load_calls.append(config_path), orig_load(config_path))[1],
            ):
                sidecar_sensors.read_printer_sidecar_sensors(
                    {"id": "p1s-test"},
                    fetcher=lambda eid: {"state": "22.0", "attributes": {"unit_of_measurement": "°C"}},
                    config_path=sp,
                )
            self.assertEqual(len(load_calls), 1)

    def test_non_ha_provider_honors_blocking_false_and_cache_bounded(self):
        seen_blocking = []

        class _DummyProvider(sidecar_sensors.SensorProvider):
            id = "dummy"
            label = "Dummy"

            @classmethod
            def read_entity(cls, entity_id, *, timeout=2.5, fetcher=None, now_mono=None, blocking=True):
                seen_blocking.append((entity_id, blocking))
                return {
                    "entity_id": entity_id,
                    "domain": "sensor",
                    "device_class": "temperature",
                    "available": True,
                    "value": 24.0,
                    "raw_state": "24.0",
                    "unit": "°C",
                    "name": "Dummy",
                    "updated_at": None,
                }

        sidecar_sensors.PROVIDERS["dummy"] = _DummyProvider
        try:
            with tempfile.TemporaryDirectory() as td:
                sp = os.path.join(td, "sensors.json")
                with open(sp, "w", encoding="utf-8") as fh:
                    json.dump({
                        "printers": {
                            "p1s-test": [
                                {"id": "d1", "provider": "dummy", "entity_id": "sensor.d1", "placement": "tile"},
                            ],
                        },
                    }, fh)
                res = sidecar_sensors.read_printer_sidecar_sensors({"id": "p1s-test"}, config_path=sp, blocking=False)
                self.assertEqual(seen_blocking, [("sensor.d1", False)])
                self.assertEqual(res["readings"][0]["display"], "24°C")
        finally:
            sidecar_sensors.PROVIDERS.pop("dummy", None)

        # Verify _state_cache stays bounded at _MAX_CACHE_ENTRIES
        with sidecar_sensors._cache_lock:
            now_m = time.monotonic()
            for i in range(sidecar_sensors._MAX_CACHE_ENTRIES + 50):
                sidecar_sensors._state_cache[("ha", "http://127.0.0.1:8123", f"sensor.e{i}")] = (now_m, {"available": True})
            sidecar_sensors._prune_state_cache_locked(now_m)
            self.assertLessEqual(len(sidecar_sensors._state_cache), sidecar_sensors._MAX_CACHE_ENTRIES)

    def test_http_206_does_not_clear_breaker_lru_eviction_inflight_cap_and_wildcard_collisions(self):
        import http.server

        # 1. HTTP 206 Partial Content must raise ValueError in _ha_get_json and MUST NOT clear an open breaker
        class _Status206Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(206)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"state":"25.0","attributes":{"unit_of_measurement":"\xc2\xb0C"}}')

            def log_message(self, *_args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Status206Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base_url = "http://127.0.0.1:%d" % srv.server_port
            with self.assertRaises(ValueError):
                sidecar_sensors._ha_get_json(base_url, "tok", "/api/states/sensor.partial", timeout=2.0)

            pkey = ("ha", base_url)
            with sidecar_sensors._cache_lock:
                sidecar_sensors._provider_err_until[pkey] = 1000.0
            st_206, failed_206 = sidecar_sensors.HomeAssistantProvider._refresh_entity_sync(
                "sensor.partial", base_url, "tok", now_mono=1001.0,
            )
            self.assertTrue(failed_206)
            self.assertFalse(st_206["available"])
            self.assertIn(pkey, sidecar_sensors._provider_err_until)
            self.assertGreater(sidecar_sensors._provider_err_until[pkey], 1001.0)
        finally:
            srv.shutdown()
            srv.server_close()

        # 2. True LRU eviction preserves recently-read hot sensors while evicting cold entries
        sidecar_sensors.clear_cache()
        base = "http://127.0.0.1:8123"
        hot_key = ("ha", base, "sensor.hot")
        cold_key = ("ha", base, "sensor.cold")
        with sidecar_sensors._cache_lock:
            now_m = 5000.0
            sidecar_sensors._state_cache[hot_key] = (now_m, {"available": True, "value": 42.0})
            sidecar_sensors._state_cache[cold_key] = (now_m, {"available": True, "value": 10.0})
            for i in range(sidecar_sensors._MAX_CACHE_ENTRIES - 2):
                sidecar_sensors._state_cache[("ha", base, f"sensor.fill_{i}")] = (now_m, {"available": True})
            # Touch hot_key via cache lookup so it becomes most-recently-used
            hit, fresh = sidecar_sensors.HomeAssistantProvider._cache_lookup_locked(hot_key, now_m + 1.0)
            self.assertTrue(fresh and hit["value"] == 42.0)
            # Adding one more entry past _MAX_CACHE_ENTRIES must evict cold_key, NOT hot_key
            sidecar_sensors._state_cache[("ha", base, "sensor.overflow")] = (now_m + 1.0, {"available": True})
            sidecar_sensors._prune_state_cache_locked(now_m + 1.0)
            self.assertIn(hot_key, sidecar_sensors._state_cache)
            self.assertNotIn(cold_key, sidecar_sensors._state_cache)

        # 3. _schedule_background_refresh bounds _inflight_entities at _MAX_INFLIGHT_ENTITIES
        sidecar_sensors.clear_cache()
        gate = threading.Event()
        orig_get = sidecar_sensors._ha_get_json
        sidecar_sensors._ha_get_json = lambda *_a, **_kw: (gate.wait(2.0), {"state": "20.0", "attributes": {}})[1]
        try:
            many = [f"sensor.cap_{i}" for i in range(sidecar_sensors._MAX_INFLIGHT_ENTITIES + 30)]
            sidecar_sensors.HomeAssistantProvider._schedule_background_refresh(many, base, "tok")
            with sidecar_sensors._cache_lock:
                self.assertLessEqual(len(sidecar_sensors._inflight_entities), sidecar_sensors._MAX_INFLIGHT_ENTITIES)
        finally:
            gate.set()
            for _ in range(100):
                with sidecar_sensors._cache_lock:
                    if not sidecar_sensors._inflight_entities:
                        break
                time.sleep(0.02)
            sidecar_sensors._ha_get_json = orig_get

        # 4. get_printer_sensors() preserves both entries on positional or cross-domain "*" auto-ID collisions
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "sensors.json")
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": {
                        "*": [
                            # Same object name ("foo") in different domain (binary_sensor vs sensor) -> keep BOTH
                            {"entity_id": "binary_sensor.foo", "label": "Global Door", "placement": "tile"},
                            # Positional fallback ("sensor-1") colliding with printer's positional "sensor-1" -> keep BOTH
                            {"id": "!!!", "entity_id": "sensor.global_pos", "label": "Global Pos", "placement": "tile"},
                            # Explicit ID override -> suppress global
                            {"id": "explicit-id", "entity_id": "sensor.global_exp", "label": "Global Exp", "placement": "tile"},
                            # Same (provider, entity_id) without explicit id -> suppress global
                            {"entity_id": "sensor.same_entity", "label": "Global Same", "placement": "tile"},
                        ],
                        "p1s-test": [
                            {"entity_id": "sensor.foo", "label": "Printer Foo", "placement": "tile"},
                            {"id": "@@@", "entity_id": "sensor.printer_pos", "label": "Printer Pos", "placement": "tile"},
                            {"id": "explicit-id", "entity_id": "sensor.printer_exp", "label": "Printer Exp", "placement": "tile"},
                            {"entity_id": "sensor.same_entity", "label": "Printer Same", "placement": "tile"},
                        ],
                    },
                }, fh)
            merged = sidecar_sensors.get_printer_sensors({"id": "p1s-test"}, config_path=sp)
            entities = [s["entity_id"] for s in merged]
            ids = [s["id"] for s in merged]
            self.assertEqual(len(ids), len(set(ids)), f"duplicate IDs in merged sensors: {ids}")
            self.assertIn("sensor.foo", entities)
            self.assertIn("binary_sensor.foo", entities)
            self.assertIn("sensor.printer_pos", entities)
            self.assertIn("sensor.global_pos", entities)
            self.assertIn("sensor.printer_exp", entities)
            self.assertNotIn("sensor.global_exp", entities)
            self.assertEqual(entities.count("sensor.same_entity"), 1)
            self.assertIn("foo-2", ids)
            self.assertIn("sensor-2-2", ids)


if __name__ == "__main__":
    unittest.main()
