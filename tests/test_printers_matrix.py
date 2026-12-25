"""Topology & capability matrix tests covering multi-AMS, AMS-HT, P3C (7-slot), H3C (9-slot), and agentctl."""
import importlib.machinery
import importlib.util
import json
import pathlib
from PIL import Image

from sim import virtual_printer as vp
from workspace import printers


def _load_agentctl():
    repo = pathlib.Path(__file__).resolve().parent.parent
    loader = importlib.machinery.SourceFileLoader("agentctl_mod", str(repo / "agentctl"))
    spec = importlib.util.spec_from_loader("agentctl_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_ams_topology_matrix_parsing():
    """Verify PrinterManager._parse_trays handles every Bambu AMS topology with zero slot collisions."""
    pm = printers.PrinterManager(printers=[printers.default_printer_config()])

    # 1. No AMS (external spool only)
    st_none = vp.VirtualPrinterState(model="P1P", ams_preset="none").build_cloud_status()
    assert pm._parse_trays(st_none) == []

    # 2. Classic 1x 4-slot AMS (A1..A4)
    st_1 = vp.VirtualPrinterState(model="P1S", ams_preset="ams_1").build_cloud_status()
    t1 = pm._parse_trays(st_1)
    assert [t["slot"] for t in t1] == ["A1", "A2", "A3", "A4"]
    assert all(t["ams_type"] == "ams" for t in t1)

    # 3. 2x 4-slot AMS (A1..A4, B1..B4)
    st_2 = vp.VirtualPrinterState(model="X1C", ams_preset="ams_2").build_cloud_status()
    t2 = pm._parse_trays(st_2)
    assert [t["slot"] for t in t2] == ["A1", "A2", "A3", "A4", "B1", "B2", "B3", "B4"]

    # 4. 4x 4-slot AMS (16-slot capacity, D4 empty -> 15 unique slots A1..D3)
    st_4 = vp.VirtualPrinterState(model="X1C", ams_preset="ams_4").build_cloud_status()
    t4 = pm._parse_trays(st_4)
    slots_4 = [t["slot"] for t in t4]
    assert len(slots_4) == 15 and len(set(slots_4)) == 15
    assert slots_4[0] == "A1" and slots_4[-1] == "D3" and "D4" not in slots_4

    # 5. AMS 2 Pro + 2x AMS-HT (unit_ids 128, 129 -> HT1, HT2, NEVER A513!)
    st_ht = vp.VirtualPrinterState(model="H2C", ams_preset="ams_2pro_ht").build_cloud_status()
    tht = pm._parse_trays(st_ht)
    assert [t["slot"] for t in tht] == ["A1", "A2", "A3", "A4", "HT1", "HT2"]
    assert tht[4]["ams_type"] == "ams_ht" and tht[4]["unit_id"] == 128
    assert tht[5]["ams_type"] == "ams_ht" and tht[5]["unit_id"] == 129

    # 6. P3C 7-slot AMS 3P (unit_id=33, info=7 -> A1..A7, in_hotend via nozzle_rack snow)
    st_p3c = vp.VirtualPrinterState(model="P3C", ams_preset="ams_3p").build_cloud_status()
    tp3 = pm._parse_trays(st_p3c)
    assert [t["slot"] for t in tp3] == ["A1", "A2", "A3", "A4", "A5", "A6", "A7"]
    assert all(t["ams_type"] == "ams_3p" and t["unit_id"] == 33 and t["in_hotend"] is True for t in tp3)

    # 7. H3C 9-slot AMS 3H (unit_id=32, info=6 -> A1..A9, in_hotend via tray state == 27)
    st_h3c = vp.VirtualPrinterState(model="H3C", ams_preset="ams_3h").build_cloud_status()
    th3 = pm._parse_trays(st_h3c)
    assert [t["slot"] for t in th3] == ["A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "A9"]
    assert all(t["ams_type"] == "ams_3h" and t["unit_id"] == 32 and t["in_hotend"] is True for t in th3)

    # 8. Mixed H3C 9-slot AMS 3H + AMS-HT -> A1..A9 + HT1 with zero collisions
    st_mix = vp.VirtualPrinterState(model="H3C", ams_preset="mixed_h3c_ht").build_cloud_status()
    tmix = pm._parse_trays(st_mix)
    assert [t["slot"] for t in tmix] == ["A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "A9", "HT1"]


def test_slot_normalization_and_gateway_indices():
    """normalize_bsgui_slot and slot_to_gateway_index support A1..A9, B1..D4, HT1..HT8, and Ext."""
    assert printers.normalize_bsgui_slot("ext") == "Ext"
    assert printers.normalize_bsgui_slot("a9") == "A9"
    assert printers.normalize_bsgui_slot("d4") == "D4"
    assert printers.normalize_bsgui_slot("ht2") == "HT2"

    assert printers.slot_to_gateway_index("A1") == 0
    assert printers.slot_to_gateway_index("A9") == 8
    assert printers.slot_to_gateway_index("B1") == 4
    assert printers.slot_to_gateway_index("D4") == 15
    assert printers.slot_to_gateway_index("HT1") == 128
    assert printers.slot_to_gateway_index("HT8") == 135
    assert printers.slot_to_gateway_index("Ext") == 254

    for bad in ("", "E1", "B5", "HT9", "Z0", "A0"):
        try:
            printers.normalize_bsgui_slot(bad)
            raise AssertionError(f"expected ValueError for {bad!r}")
        except ValueError:
            pass


def test_printer_model_capabilities_in_load_printers(tmp_path):
    """load_printers derives accurate bed size, nozzle count, and thermal limits per Bambu model."""
    cfg = tmp_path / "printers.json"
    cfg.write_text(json.dumps({"printers": [
        {"id": "mini", "name": "Mini", "model": "A1 mini"},
        {"id": "p3c", "name": "My P3C", "model": "N11"},
        {"id": "h3c", "name": "My H3C", "model": "N10"},
    ]}), encoding="utf-8")
    loaded = {p["id"]: p for p in printers.load_printers(str(cfg))}
    assert loaded["mini"]["bed_mm"] == [180.0, 180.0] and loaded["mini"]["capabilities"]["max_bed_temp_c"] == 80
    assert loaded["p3c"]["bed_mm"] == [256.0, 256.0]
    assert loaded["p3c"]["capabilities"]["nozzle_count"] == 7
    assert loaded["p3c"]["capabilities"]["chamber_heater"] is False
    assert loaded["h3c"]["bed_mm"] == [330.0, 320.0]
    assert loaded["h3c"]["capabilities"]["nozzle_count"] == 9
    assert loaded["h3c"]["capabilities"]["max_nozzle_temp_c"] == 350
    assert loaded["h3c"]["capabilities"]["chamber_heater"] is True


def test_studio_capability_matrix_and_multicam_urls():
    """Verify full Bambu Studio capability matrix flags and multi-camera URL generation."""
    p1s = printers.printer_capabilities_for_model("P1S")
    x1c = printers.printer_capabilities_for_model("X1C")
    x1e = printers.printer_capabilities_for_model("X1E")
    a1m = printers.printer_capabilities_for_model("A1 mini")
    h2d = printers.printer_capabilities_for_model("H2D")
    p3c = printers.printer_capabilities_for_model("P3C")
    h3c = printers.printer_capabilities_for_model("H3C")

    assert p1s["bed_leveling_mode"] == 1 and p1s["flow_calibration"] is False and p1s["cameras"] == ["liveview"]
    assert x1c["first_layer_inspect"] is True and x1c["ai_monitoring"] is True
    assert x1e["chamber_heater"] is True and x1e["chamber_temp_max_c"] == 60
    assert a1m["motor_noise_cali"] is True and a1m["timelapse_slow_down"] is True
    assert h2d["bed_leveling_mode"] == 2 and h2d["auto_flow_calibration"] is True
    assert h2d["nozzle_offset_calibration"] is True and h2d["high_tempbed_calibration"] is True
    assert h2d["cameras"] == ["liveview", "nozzle", "birdseye"]
    assert p3c["bed_leveling_mode"] == 2 and p3c["nozzle_offset_calibration"] is True
    assert p3c["chamber_heater"] is False and p3c["cameras"] == ["liveview", "nozzle"]
    assert h3c["bed_leveling_mode"] == 2 and h3c["multi_diameter_calibration"] is True
    assert h3c["chamber_heater"] is True and h3c["chamber_temp_max_c"] == 65
    assert h3c["cameras"] == ["liveview", "nozzle", "birdseye"]

    pm = printers.PrinterManager(printers=[printers.default_printer_config()])
    pr = {"gateway_url": "http://127.0.0.1:8910", "printer_num": 1}
    assert pm.camera_stream_url(pr) == "http://127.0.0.1:8910/api/v1/printers/1/camera/stream"
    assert pm.camera_stream_url(pr, cam="nozzle") == "http://127.0.0.1:8910/api/v1/printers/1/camera/stream?cam=nozzle"
    assert pm.camera_stream_url(pr, cam="../bad") == "http://127.0.0.1:8910/api/v1/printers/1/camera/stream"


def test_agentctl_ams_get_and_redacted_fixture(tmp_path, monkeypatch):
    """agentctl ams_get resolves 9-slot H3C + HT slots, and capture_fixture redacts personal metadata."""
    ctl = _load_agentctl()
    st_mix = vp.VirtualPrinterState(model="H3C", ams_preset="mixed_h3c_ht").build_cloud_status()
    st_mix["serial"] = "33000REAL999999"
    st_mix["ip"] = "192.168.1.42"
    st_mix["subtask_name"] = "secret_client_part.gcode"

    a9 = ctl.ams_get(st_mix, "A9")
    ht1 = ctl.ams_get(st_mix, "HT1")
    assert a9["slot"] == "A9" and a9["exists"] is True and a9["unit_id"] == 32
    assert ht1["slot"] == "HT1" and ht1["exists"] is True and ht1["unit_id"] == 128

    monkeypatch.setattr(ctl, "status", lambda: st_mix)
    src_img = tmp_path / "raw.png"
    Image.new("RGB", (640, 400), (240, 240, 240)).save(src_img)
    out_dir = tmp_path / "fixture"
    res = ctl.capture_fixture(str(out_dir), redact=True, image_path=str(src_img))
    assert res["ok"] is True
    saved_st = json.loads((out_dir / "status.json").read_text())
    assert saved_st["serial"] == "<REDACTED>"
    assert saved_st["ip"] == "<REDACTED>"
    assert saved_st["subtask_name"] == "sample_job.gcode"
    assert saved_st["ams"][0]["tray"][0]["tag_uid"] == "REDACTED"
    saved_im = Image.open(out_dir / "screen.png")
    # Top title bar masked dark
    assert saved_im.getpixel((100, 10)) == (28, 28, 30)


import glob
import os
import tempfile
import time
import unittest

from workspace import auto_power, print_pipeline


class _RecordingHttpClient:
    """Minimal deterministic HTTP stub for testing PrinterManager, auto_power, and PrintOrchestrator."""

    def __init__(self, status_by_pnum=None, plug_state="ON"):
        self.status_by_pnum = status_by_pnum or {}
        self.plug_state = plug_state
        self.calls = []
        self.bed_targets = []
        self.nozzle_targets = []
        self.plug_commands = []
        self.send_prints = []
        self._next_hold = 1

    def request_json(self, method, url, body=None, timeout=15.0):
        self.calls.append((method, url, body))
        if "/smart-plugs/" in url and url.endswith("/status"):
            return 200, {"state": self.plug_state, "reachable": True}
        if "/smart-plugs/" in url and url.endswith("/control"):
            act = (body or {}).get("action")
            self.plug_commands.append((url, act))
            if act == "off":
                self.plug_state = "OFF"
            elif act == "on":
                self.plug_state = "ON"
            return 200, {"ok": True, "action": act}
        if "/temperature/bed" in url:
            self.bed_targets.append((body or {}).get("target"))
            return 200, {"ok": True, "target": (body or {}).get("target")}
        if "/temperature/nozzle" in url:
            self.nozzle_targets.append((body or {}).get("target"))
            return 200, {"ok": True, "target": (body or {}).get("target")}
        if url.endswith("/api/v1/queue") and method == "POST":
            hid = self._next_hold
            self._next_hold += 1
            return 200, {"id": hid}
        if "/api/v1/queue/" in url and method == "DELETE":
            return 200, {"ok": True}
        if url.endswith("/action") and (body or {}).get("cmd") == "print":
            self.send_prints.append(body)
            return 200, {"ok": True, "sent": True}
        if "/printers/" in url and url.endswith("/status"):
            pnum = int(url.split("/printers/")[1].split("/")[0])
            st = self.status_by_pnum.get(pnum)
            if callable(st):
                st = st()
            return 200, dict(st or {"connected": False})
        return 200, {}


class Slice0SafetyAndSpecsTest(unittest.TestCase):
    """Slice 0: Bambu Studio SSOT specs, dual-nozzle/chamber thermal safety, and A1 mini preheat clamp."""

    def test_printers_specs_match_bambu_studio_machine_jsons(self):
        machine_dir = "/Applications/BambuStudio.app/Contents/Resources/profiles/BBL/machine"
        if not os.path.isdir(machine_dir):
            self.skipTest("BambuStudio.app not installed at %s" % machine_dir)

        by_name = {}
        for fpath in sorted(glob.glob(os.path.join(machine_dir, "*.json"))):
            with open(fpath, encoding="utf-8") as fh:
                doc = json.load(fh)
            if "name" in doc:
                by_name[doc["name"]] = doc

        def _resolve(name):
            chain, cur, seen = [], name, set()
            while cur and cur not in seen and cur in by_name:
                seen.add(cur)
                doc = by_name[cur]
                chain.append(doc)
                cur = doc.get("inherits")
            merged = {}
            for doc in reversed(chain):
                merged.update(doc)
            return merged

        def _rect(pts):
            if not pts:
                return [0.0, 0.0, 0.0, 0.0]
            xs = [float(p.split("x")[0]) for p in pts]
            ys = [float(p.split("x")[1]) for p in pts]
            return [min(xs), min(ys), max(xs), max(ys)]

        models = [
            ("A1 mini", "Bambu Lab A1 mini"),
            ("A1", "Bambu Lab A1"),
            ("A2L", "Bambu Lab A2L"),
            ("P1P", "Bambu Lab P1P"),
            ("P1S", "Bambu Lab P1S"),
            ("P2S", "Bambu Lab P2S"),
            ("P3C", "Bambu Lab P3C"),
            ("X1", "Bambu Lab X1"),
            ("X1C", "Bambu Lab X1 Carbon"),
            ("X1E", "Bambu Lab X1E"),
            ("X2D", "Bambu Lab X2D"),
            ("H2S", "Bambu Lab H2S"),
            ("H2D", "Bambu Lab H2D"),
            ("H2D Pro", "Bambu Lab H2D Pro"),
            ("H2C", "Bambu Lab H2C"),
            ("H3C", "Bambu Lab H3C"),
        ]
        for label, studio_name in models:
            r = _resolve(f"{studio_name} 0.4 nozzle")
            mm = by_name[studio_name]
            area = _rect(r.get("printable_area"))
            want_bed = [area[2] - area[0], area[3] - area[1]]
            want_z = float(r["printable_height"])
            want_excl = _rect(r.get("bed_exclude_area"))

            for alias in (label, studio_name, mm["model_id"]):
                caps = printers.printer_capabilities_for_model(alias)
                self.assertEqual(caps["bed_mm"], want_bed, f"bed_mm mismatch for {alias!r}")
                self.assertEqual(caps["max_z_mm"], want_z, f"max_z_mm mismatch for {alias!r}")
                self.assertEqual(caps["exclude_mm"], want_excl, f"exclude_mm mismatch for {alias!r}")

    def test_specs_h2c_p2s_new_models_and_max_z_exposure(self):
        self.assertEqual(printers.printer_capabilities_for_model("H2C")["bed_mm"], [330.0, 320.0])
        self.assertEqual(printers.printer_capabilities_for_model("P2S")["exclude_mm"], [0.0, 0.0, 0.0, 0.0])
        self.assertEqual(printers.printer_capabilities_for_model("A2L")["bed_mm"], [330.0, 320.0])
        self.assertEqual(printers.printer_capabilities_for_model("A2L")["max_bed_temp_c"], 80)
        self.assertEqual(printers.printer_capabilities_for_model("H2D Pro")["max_z_mm"], 325.0)
        self.assertEqual(printers.printer_capabilities_for_model("X2D")["max_z_mm"], 261.0)
        self.assertEqual(printers.printer_capabilities_for_model("X1")["max_z_mm"], 250.0)
        self.assertIs(printers.PRINTER_SPECS, printers.PRINTER_MODEL_CAPABILITIES)

        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "printers.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [
                    {"id": "h2c", "name": "H2C", "model": "H2C"},
                    {"id": "p2s", "name": "P2S", "model": "P2S"},
                    {"id": "x2d", "name": "X2D", "model": "N6"},
                ]}, fh)
            pm = printers.PrinterManager(config_path=cfg)
            pub = {p["id"]: p for p in pm.list_public()}
            self.assertEqual(pub["h2c"]["bed_mm"], [330.0, 320.0])
            self.assertEqual(pub["h2c"]["max_z_mm"], 325.0)
            self.assertEqual(pub["p2s"]["exclude_mm"], [0.0, 0.0, 0.0, 0.0])
            self.assertEqual(pub["p2s"]["max_z_mm"], 256.0)
            self.assertEqual(pub["x2d"]["max_z_mm"], 261.0)

            from workspace import server as ws_server
            old_cfg = os.environ.get("BAM_PRINTERS_CONFIG")
            os.environ["BAM_PRINTERS_CONFIG"] = cfg
            try:
                hub = ws_server.WorkspaceHub(os.path.join(td, "ws"))
                st = hub.snapshot_state()
                self.assertEqual(st["bed_mm"], [330.0, 320.0])
                self.assertEqual(st["max_z_mm"], 325.0)
                self.assertEqual(st["exclude_mm"], [0.0, 0.0, 0.0, 0.0])
            finally:
                if old_cfg is None:
                    os.environ.pop("BAM_PRINTERS_CONFIG", None)
                else:
                    os.environ["BAM_PRINTERS_CONFIG"] = old_cfg

    def test_thermal_safety_helper_single_dual_nozzle_and_chamber(self):
        # Single-nozzle P1S backwards compatibility
        ok, reason = printers.is_printer_thermally_safe({"nozzle": 32.0, "bed": 25.0})
        self.assertTrue(ok, reason)

        # Dual-nozzle: hot right nozzle while left nozzle is cool MUST block
        ok, reason = printers.is_printer_thermally_safe({"nozzle": 35.0, "nozzle_right": 260.0, "bed": 25.0})
        self.assertFalse(ok)
        self.assertIn("right nozzle", reason.lower())

        # Active right nozzle target MUST block even if current temp is cool
        ok, reason = printers.is_printer_thermally_safe({"nozzle": 35.0, "nozzle_right": 35.0, "nozzle_right_target": 220.0})
        self.assertFalse(ok)
        self.assertIn("right nozzle", reason.lower())

        # Multi-nozzle list MUST block if any hotend >= 50 C
        ok, _ = printers.is_printer_thermally_safe({"nozzle": 35.0, "nozzle_temps": [32.0, 180.0, 30.0]})
        self.assertFalse(ok)

        # Active chamber heater MUST block
        ok, reason = printers.is_printer_thermally_safe({"nozzle": 35.0, "chamber": 45.0, "chamber_target": 60.0})
        self.assertFalse(ok)
        self.assertIn("chamber", reason.lower())

        # Hot chamber on chamber-heated printer MUST block
        h2d_spec = printers.printer_capabilities_for_model("H2D")
        ok, reason = printers.is_printer_thermally_safe({"nozzle": 35.0, "chamber": 62.0, "chamber_target": 0.0}, spec=h2d_spec)
        self.assertFalse(ok)
        self.assertIn("chamber", reason.lower())

        # Cool dual-nozzle + chamber off is safe
        ok, reason = printers.is_printer_thermally_safe(
            {"nozzle": 35.0, "nozzle_right": 38.0, "nozzle_target": 0.0, "nozzle_right_target": 0.0, "chamber": 35.0, "chamber_target": 0.0},
            spec=h2d_spec,
        )
        self.assertTrue(ok, reason)

    def test_auto_power_blocks_on_hot_right_nozzle_and_active_chamber(self):
        t = [0.0]
        h2d_pr = {"id": "h2d", "model": "H2D", "capabilities": printers.printer_capabilities_for_model("H2D")}
        w = auto_power.PrinterPowerWatcher(
            "h2d", policy={"enabled": True, "delay_min": 1, "cool_nozzle_c": 50},
            clock=lambda: t[0], printer_spec=h2d_pr,
        )
        fired = []
        plug = {"state": "ON"}

        def _mk(state, temps):
            return {"connected": True, "state": state, "drying": False, "ams_status_main": 0, "temperatures": temps, "hms_errors": []}

        # Arm via RUNNING -> FINISH
        st = [_mk("RUNNING", {"nozzle": 220.0, "nozzle_right": 260.0, "chamber_target": 60.0})]
        w.step(lambda: st[0], lambda: plug, lambda: [], lambda: fired.append(1))
        t[0] = 10.0
        st[0] = _mk("FINISH", {"nozzle": 35.0, "nozzle_right": 260.0, "chamber_target": 0.0})
        w.step(lambda: st[0], lambda: plug, lambda: [], lambda: fired.append(1))
        self.assertTrue(w.armed)

        # Past delay: left nozzle is 35 C, right nozzle is STILL 260 C -> MUST hold, NOT power off!
        t[0] = 120.0
        w.step(lambda: st[0], lambda: plug, lambda: [], lambda: fired.append(1))
        self.assertEqual(fired, [], "auto_power must NOT cut mains while nozzle_right is 260 C")
        self.assertIn("right nozzle", (w.armed["hold_reason"] or "").lower())

        # Right nozzle cools, but chamber_target is still 60 C -> MUST hold, NOT power off!
        st[0] = _mk("FINISH", {"nozzle": 35.0, "nozzle_right": 38.0, "chamber": 45.0, "chamber_target": 60.0})
        t[0] = 180.0
        w.step(lambda: st[0], lambda: plug, lambda: [], lambda: fired.append(1))
        self.assertEqual(fired, [], "auto_power must NOT cut mains while chamber_target=60 C")
        self.assertIn("chamber", (w.armed["hold_reason"] or "").lower())

        # Both nozzles cool & chamber off -> safe to cut mains!
        st[0] = _mk("FINISH", {"nozzle": 35.0, "nozzle_right": 38.0, "chamber": 38.0, "chamber_target": 0.0})
        t[0] = 240.0
        w.step(lambda: st[0], lambda: plug, lambda: [], lambda: fired.append(1))
        self.assertEqual(fired, [1])

    def test_select_printer_i3_blocks_on_hot_right_nozzle_and_active_chamber(self):
        h2d_temps = {"nozzle": 35.0, "nozzle_right": 260.0, "bed": 25.0, "bed_target": 0.0, "chamber": 35.0, "chamber_target": 0.0}
        http = _RecordingHttpClient(status_by_pnum={
            1: lambda: {"connected": True, "state": "IDLE", "drying": False, "temperatures": dict(h2d_temps)},
            2: lambda: {"connected": True, "state": "IDLE", "drying": False, "temperatures": {"nozzle": 25.0, "bed": 25.0}},
        })
        pr1 = {**printers.default_printer_config(), "id": "h2d", "name": "H2D", "model": "H2D", "printer_num": 1,
               "capabilities": printers.printer_capabilities_for_model("H2D")}
        pr2 = {**printers.default_printer_config(), "id": "p1s", "name": "P1S", "model": "P1S", "printer_num": 2,
               "capabilities": printers.printer_capabilities_for_model("P1S")}
        with tempfile.TemporaryDirectory() as td:
            pm = printers.PrinterManager(printers=[pr1, pr2], ams_cache_path=os.path.join(td, "ams.json"), http_client=http)
            orch = print_pipeline.PrintOrchestrator(pm, slice_runner=lambda req, cb: {})
            orch.owned_wake_printers.add("h2d")

            # Hot right nozzle (260 C) must veto power-off on switch
            res1 = orch.select_printer("p1s", wake_new=False)
            self.assertFalse(res1["powered_off_previous"])
            self.assertEqual(http.plug_commands, [])

            # Switch back and test active chamber_target=60 C veto
            orch.selected_printer_id = "h2d"
            h2d_temps["nozzle_right"] = 35.0
            h2d_temps["chamber_target"] = 60.0
            res2 = orch.select_printer("p1s", wake_new=False)
            self.assertFalse(res2["powered_off_previous"])
            self.assertEqual(http.plug_commands, [])

            # Once cool and chamber off, I3 allows power-off
            orch.selected_printer_id = "h2d"
            h2d_temps["chamber_target"] = 0.0
            res3 = orch.select_printer("p1s", wake_new=False)
            self.assertTrue(res3["powered_off_previous"])
            self.assertEqual(len(http.plug_commands), 1)
            self.assertEqual(http.plug_commands[0][1], "off")

    def test_a1_mini_preheat_clamps_to_80c_and_high_temp_nozzle_bounds(self):
        # 1. default_preheat_for_materials clamps to max_bed_temp_c
        self.assertEqual(print_pipeline.default_preheat_for_materials(["ABS"], max_bed_temp_c=80)["temp_c"], 80)
        self.assertEqual(print_pipeline.default_preheat_for_materials(["ABS"])["temp_c"], 100)

        # 2. High-temp nozzle bounds on X1E (320 C), H2D (350 C), and P1S (300 C)
        http_caps = _RecordingHttpClient()
        p1s = {**printers.default_printer_config(), "id": "p1s", "model": "P1S", "capabilities": printers.printer_capabilities_for_model("P1S")}
        x1e = {**printers.default_printer_config(), "id": "x1e", "model": "X1E", "capabilities": printers.printer_capabilities_for_model("X1E")}
        h2d = {**printers.default_printer_config(), "id": "h2d", "model": "H2D", "capabilities": printers.printer_capabilities_for_model("H2D")}
        mini = {**printers.default_printer_config(), "id": "mini", "name": "A1 mini", "model": "A1 mini",
                "bed_mm": [180.0, 180.0], "exclude_mm": [0.0, 0.0, 0.0, 0.0],
                "capabilities": printers.printer_capabilities_for_model("A1 mini")}
        with tempfile.TemporaryDirectory() as td:
            pm_caps = printers.PrinterManager(printers=[p1s, x1e, h2d, mini], ams_cache_path=os.path.join(td, "ams.json"), http_client=http_caps)
            self.assertEqual(pm_caps.set_nozzle_temp(x1e, 320)["target"], 320)
            self.assertEqual(pm_caps.set_nozzle_temp(h2d, 350)["target"], 350)
            self.assertEqual(pm_caps.set_nozzle_temp(h2d, 390)["target"], 350)
            self.assertEqual(pm_caps.set_nozzle_temp(p1s, 340)["target"], 300)
            self.assertEqual(pm_caps.set_bed_temp(mini, 100)["target"], 80)
            self.assertEqual(pm_caps.set_bed_temp(h2d, 120)["target"], 120)

            # 3. End-to-end A1 mini preheat: requesting 100 C clamps to 80 C and succeeds at 79 C (no deadlock!)
            sliced = os.path.join(td, "plate1.gcode.3mf")
            with open(sliced, "wb") as fh:
                fh.write(b"PK\x03\x04dummy")

            fake_t = [0.0]
            def _sleep(dt):
                fake_t[0] += max(dt, 10.0)

            http_mini = _RecordingHttpClient(status_by_pnum={
                1: lambda: {
                    "connected": True,
                    "state": "IDLE",
                    "drying": False,
                    "ams_status_main": 0,
                    "temperatures": {"nozzle": 30.0, "bed": 79.0, "bed_target": 80.0},
                    "ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF"}]}],
                },
            })
            pm_mini = printers.PrinterManager(printers=[mini], ams_cache_path=os.path.join(td, "ams2.json"), http_client=http_mini)
            orch = print_pipeline.PrintOrchestrator(
                pm_mini,
                slice_runner=lambda req, cb: {"file": sliced, "blocking_errors": []},
                clock=lambda: fake_t[0],
                sleeper=_sleep,
                warmup_timeout_s=30.0,
                poll_interval_s=1.0,
            )
            res = orch.start_print({
                "printer_id": "mini",
                "plate_num": 1,
                "print_sig": "sig-mini-preheat",
                "mapping": [{"slot": "A1", "model_material": "PLA"}],
                "options": {
                    "video": {},
                    "calib": {"bed_leveling": True},
                    "preheat": {"enabled": True, "temp_c": 100, "duration_min": 1},
                },
            })
            worker = orch._workers.get("mini")
            try:
                if worker:
                    worker.join(timeout=5.0)
            finally:
                if worker and worker.is_alive():
                    orch.cancel_print("mini")
                    worker.join(timeout=2.0)
            self.assertEqual(res["job"]["preheat_temp_c"], 80)
            final_job = orch.jobs["mini"]
            self.assertEqual(final_job["state"], "printing", f"A1 mini preheat failed/deadlocked: {final_job}")
            self.assertEqual(http_mini.bed_targets, [80])
            self.assertEqual(len(http_mini.send_prints), 1)

