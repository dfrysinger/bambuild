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


class Slice1SingleSpecAmsStrideTest(unittest.TestCase):
    """Slice 1 regressions: single PrinterSpec SSOT, exclude_mm [] trap, AMS slot codec & bsgui ams_set, multi-plate stride."""

    def test_single_printer_spec_machine_presets_and_plate_family(self):
        import shutil
        import subprocess
        from gui import slicer as gui_slicer
        from workspace import server as ws_server

        self.assertIs(gui_slicer.normalize_printer_model, printers.normalize_printer_model)
        self.assertEqual(len(printers.PRINTER_SPECS), 16)

        valid_families = {"a1_mini", "p_series", "p2s", "h_series"}
        machine_dir = "/Applications/BambuStudio.app/Contents/Resources/profiles/BBL/machine"
        has_studio = os.path.isdir(machine_dir)
        for key, spec in printers.PRINTER_SPECS.items():
            self.assertTrue(spec.get("slicer_machine_name"), f"missing slicer_machine_name for {key}")
            self.assertIn(spec.get("plate_family"), valid_families, f"bad plate_family for {key}")
            self.assertEqual(printers.slicer_machine_name_for_model(key), spec["slicer_machine_name"])
            if has_studio:
                name, path = gui_slicer.resolve_machine_preset_for_model(key)
                self.assertIsNotNone(name, f"failed to resolve 0.4 nozzle preset for {key}")
                self.assertTrue(os.path.isfile(path), f"preset JSON missing for {key}: {path}")

        self.assertEqual(printers.plate_family_for_model("A1 mini"), "a1_mini")
        self.assertEqual(printers.plate_family_for_model("P2S"), "p2s")
        self.assertEqual(printers.plate_family_for_model("P1S"), "p_series")
        self.assertEqual(printers.plate_family_for_model("H2D Pro"), "h_series")
        self.assertEqual(printers.plate_family_for_model("A2L"), "h_series")

        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "printers.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p2s", "name": "P2S", "model": "P2S"}]}, fh)
            old_cfg = os.environ.get("BAM_PRINTERS_CONFIG")
            os.environ["BAM_PRINTERS_CONFIG"] = cfg
            try:
                hub = ws_server.WorkspaceHub(os.path.join(td, "ws"))
                st = hub.snapshot_state()
                self.assertEqual(st["plate_family"], "p2s")
                pub = hub.printer_mgr.list_public()
                self.assertEqual(pub[0]["plate_family"], "p2s")
            finally:
                if old_cfg is None:
                    os.environ.pop("BAM_PRINTERS_CONFIG", None)
                else:
                    os.environ["BAM_PRINTERS_CONFIG"] = old_cfg

        # Verify bambu_plate.js normalizePlateProfile directly via node (zero 16-printer table)
        node_bin = shutil.which("node")
        if node_bin:
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            bp_url = pathlib.Path(repo_root, "workspace", "web", "three", "bambu_plate.js").as_uri()
            # Import only pure normalizePlateProfile by extracting or checking module behavior with stubbed three
            js_code = (
                "import fs from 'node:fs';"
                f"const src = fs.readFileSync({json.dumps(os.path.join(repo_root, 'workspace/web/three/bambu_plate.js'))}, 'utf8');"
                "const m = src.match(/const PLATE_FAMILIES[\\s\\S]*?\\n\\}/);"
                "if (!m) throw new Error('normalizePlateProfile not found');"
                "const fn = new Function(m[0].replace('export ', '') + '; return normalizePlateProfile;')();"
                "const out = [fn('a1_mini'), fn('p2s'), fn('p_series'), fn('p1_x1'), fn('h_series'), fn(null, [180, 180]), fn(null, [350, 320]), fn(null, [256, 256])];"
                "console.log(JSON.stringify(out));"
            )
            proc = subprocess.run([node_bin, "--input-type=module", "-e", js_code], capture_output=True, text=True, check=True)
            self.assertEqual(
                json.loads(proc.stdout.strip()),
                ["a1_mini", "p2s", "p_series", "p_series", "h_series", "a1_mini", "h_series", "p_series"],
            )

    def test_resolve_exclude_mm_empty_list_python_and_js(self):
        import shutil
        import subprocess
        from workspace import layout, server as ws_server

        # Python helper contract
        self.assertEqual(layout.resolve_exclude_mm([]), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(layout.resolve_exclude_mm(()), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(layout.resolve_exclude_mm(None), (0.0, 0.0, 18.0, 28.0))
        self.assertEqual(layout.resolve_exclude_mm([0, 0, 18, 28]), (0.0, 0.0, 18.0, 28.0))
        self.assertIs(printers.resolve_exclude_mm, layout.resolve_exclude_mm)

        # Front-left part at (5, 5) must NOT trigger cutter_zone when exclude_mm=[]
        corner_part = [{"id": "p1", "name": "CornerCube", "bbox": [2.0, 2.0, 0.0, 12.0, 12.0, 10.0]}]
        self.assertEqual(layout.detect_plate_violations(corner_part, bed_mm=(256.0, 256.0), exclude_mm=[]), [])
        v_def = layout.detect_plate_violations(corner_part, bed_mm=(256.0, 256.0), exclude_mm=None)
        self.assertEqual([v["kind"] for v in v_def], ["cutter_zone"])

        # WorkspaceHub.snapshot_state() preserves explicit exclude_mm=[] as [0, 0, 0, 0]
        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "printers.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "custom", "name": "Custom", "model": "P1S", "exclude_mm": []}]}, fh)
            old_cfg = os.environ.get("BAM_PRINTERS_CONFIG")
            os.environ["BAM_PRINTERS_CONFIG"] = cfg
            try:
                hub = ws_server.WorkspaceHub(os.path.join(td, "ws"))
                self.assertEqual(hub.snapshot_state()["exclude_mm"], [0.0, 0.0, 0.0, 0.0])
            finally:
                if old_cfg is None:
                    os.environ.pop("BAM_PRINTERS_CONFIG", None)
                else:
                    os.environ["BAM_PRINTERS_CONFIG"] = old_cfg

        # JS detectPlateViolationsClient with excludeMm: [] must NOT flag front-left (5, 5)
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to verify plate_violations.js")
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pv_url = pathlib.Path(repo_root, "workspace", "web", "shared", "plate_violations.js").as_uri()
        js_code = (
            f"import {{ detectPlateViolationsClient, resolveExcludeMm }} from {json.dumps(pv_url)};"
            "const part = [{ id: 'p1', name: 'Corner', bbox: [2, 2, 0, 12, 12, 10] }];"
            "const vEmpty = detectPlateViolationsClient(part, { bedMm: [256, 256], excludeMm: [] });"
            "const vDef = detectPlateViolationsClient(part, { bedMm: [256, 256] });"
            "console.log(JSON.stringify({ resolvedEmpty: resolveExcludeMm([]), vEmpty: vEmpty.map(v => v.kind), vDef: vDef.map(v => v.kind) }));"
        )
        proc = subprocess.run([node_bin, "--input-type=module", "-e", js_code], capture_output=True, text=True, check=True)
        res = json.loads(proc.stdout.strip())
        self.assertEqual(res["resolvedEmpty"], [0, 0, 0, 0])
        self.assertEqual(res["vEmpty"], [])
        self.assertEqual(res["vDef"], ["cutter_zone"])

    def test_ams_slot_codec_roundtrips_multiams_status_filaments_and_device_ams_set(self):
        from workspace import filaments
        from gui import device as gui_device, bsapp, cloud as gui_cloud, evidence as gui_evidence

        # 1. Roundtrip A1..D4 (4x 4-slot multi-AMS)
        for uid, letter in enumerate(("A", "B", "C", "D")):
            for tid in range(4):
                lbl = f"{letter}{tid + 1}"
                self.assertEqual(printers.parse_ams_slot(lbl), (uid, tid))
                self.assertEqual(printers.format_ams_slot(uid, tid), lbl)
                self.assertEqual(printers.normalize_bsgui_slot(lbl.lower()), lbl)

        # 2. Standalone 9-slot H3C (A1..A9) and 7-slot P3C (A1..A7) — zero collision with B1..C1
        h3c_units = [{"id": 32, "info": 6}]
        for tid in range(9):
            lbl = f"A{tid + 1}"
            uid, parsed_tid = printers.parse_ams_slot(lbl, ams_units=h3c_units)
            self.assertEqual((uid, parsed_tid), (32, tid))
            self.assertEqual(printers.format_ams_slot(uid, parsed_tid, has_regular_unit0=False), lbl)
        self.assertNotEqual(printers.parse_ams_slot("A5"), printers.parse_ams_slot("B1"))
        self.assertNotEqual(printers.parse_ams_slot("A9"), printers.parse_ams_slot("C1"))

        p3c_units = [{"id": 33, "info": 7}]
        for tid in range(7):
            lbl = f"A{tid + 1}"
            self.assertEqual(printers.parse_ams_slot(lbl, ams_units=p3c_units), (33, tid))

        # 3. Coexisting unit 0 + rack -> A1..A4 + R1..R9 with zero collision
        coexist_units = [{"id": 0, "info": 1}, {"id": 32, "info": 6}]
        self.assertEqual(printers.parse_ams_slot("A1", ams_units=coexist_units), (0, 0))
        for tid in range(9):
            lbl = f"R{tid + 1}"
            self.assertEqual(printers.parse_ams_slot(lbl, ams_units=coexist_units), (32, tid))
            self.assertEqual(printers.format_ams_slot(32, tid, has_regular_unit0=True), lbl)
            self.assertEqual(printers.normalize_bsgui_slot(lbl.lower()), lbl)
            gw_idx = printers.slot_to_gateway_index(lbl, ams_units=coexist_units)
            self.assertEqual(gw_idx, (32 << 8) | tid)
            self.assertEqual(printers.format_tray_now(gw_idx, ams_units=coexist_units), lbl)

        # 4. AMS-HT HT1..HT8 and EXT
        for i in range(1, 9):
            lbl = f"HT{i}"
            self.assertEqual(printers.parse_ams_slot(lbl), (127 + i, 0))
            self.assertEqual(printers.format_ams_slot(127 + i, 0), lbl)
            self.assertEqual(printers.format_tray_now(127 + i), lbl)
        self.assertEqual(printers.parse_ams_slot("EXT"), (254, 0))
        self.assertEqual(printers.format_ams_slot(254, 0), "EXT")
        self.assertEqual(printers.format_tray_now(254), "EXT")

        # 5. Multi-AMS get_status() must emit B1..D4 (NEVER A5..A16) and HT1 / R5
        st_payload = {
            "connected": True,
            "state": "RUNNING",
            "tray_now": 4,  # unit 1, tray 0 -> B1
            "ams": [
                {"id": 0, "info": 1, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF"}]},
                {"id": 1, "info": 1, "tray": [{"id": 0, "tray_type": "PETG", "tray_color": "00FF00FF"}]},
            ],
        }
        http = _RecordingHttpClient(status_by_pnum={1: lambda: dict(st_payload)})
        with tempfile.TemporaryDirectory() as td:
            pm = printers.PrinterManager(
                printers=[printers.default_printer_config()],
                ams_cache_path=os.path.join(td, "ams.json"),
                http_client=http,
            )
            st = pm.get_status(pm.get(), include_plug=False)
            self.assertEqual(st["active_slot"], "B1")
            st_payload["tray_now"] = 15
            self.assertEqual(pm.get_status(pm.get(), include_plug=False)["active_slot"], "D4")
            st_payload["tray_now"] = 128
            self.assertEqual(pm.get_status(pm.get(), include_plug=False)["active_slot"], "HT1")

            # Standalone H3C rack: tray_now=4 -> A5
            st_payload["ams"] = [{"id": 32, "info": 6, "tray": [{"id": i, "tray_type": "PLA", "tray_color": "FFFFFFFF"} for i in range(9)]}]
            st_payload["tray_now"] = 4
            self.assertEqual(pm.get_status(pm.get(), include_plug=False)["active_slot"], "A5")

            # filaments.load_ams_spools honors unit["id"] (A1, B1, HT1, R1)
            cpath = os.path.join(td, "cloud-status.json")
            with open(cpath, "w", encoding="utf-8") as fh:
                json.dump({
                    "at": 9999999999.0,
                    "print": {
                        "ams": {
                            "ams": [
                                {"id": 0, "info": 1, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF"}]},
                                {"id": 1, "info": 1, "tray": [{"id": 1, "tray_type": "PETG", "tray_color": "00AAFFFF"}]},
                                {"id": 128, "info": 4, "tray": [{"id": 0, "tray_type": "PA-CF", "tray_color": "222222FF"}]},
                                {"id": 32, "info": 6, "tray": [{"id": 4, "tray_type": "ABS", "tray_color": "FF0000FF"}]},
                            ],
                        },
                    },
                }, fh)
            spools = filaments.load_ams_spools(status_path=cpath)
            self.assertEqual([s["ams_slot"] for s in spools], ["A1", "B2", "HT1", "R5"])

        # 6. gui/device.py ams_set accepts both canonical string labels ("A1", "B2", "HT1", "R5") and legacy int indices
        fake_slots = [
            {"id": 0, "slot": "A1", "exists": True, "xy": (100, 100)},
            {"id": 1, "slot": "B2", "exists": True, "xy": (160, 100)},
            {"id": 2, "slot": "HT1", "exists": True, "xy": (220, 100)},
            {"id": 3, "slot": "R5", "exists": True, "xy": (280, 100)},
        ]
        d = gui_device.Device.__new__(gui_device.Device)
        d.pid = 0
        d.wid = 0
        d.read_ams = lambda: {"humidity_pct": 20, "slots": fake_slots}
        d.show_device_tab = lambda: None
        d.dialog = lambda *a, **k: {"id": 1, "x": 0, "y": 0, "w": 400, "h": 500}
        d._read_slot_dialog = lambda w: {"filament": "PLA Basic", "colour": "112233", "k": 0.02}
        d._find_plus_button = lambda im: (50, 50)
        d._close_dialog = lambda w, button="close": None

        orig_fg, orig_click, orig_cap, orig_cloud = bsapp.Foreground, bsapp.click, bsapp.capture, gui_cloud.read
        try:
            class _NoopCtx:
                def __init__(self, *a, **k): pass
                def __enter__(self): return self
                def __exit__(self, *a): return False
            bsapp.Foreground = _NoopCtx
            bsapp.click = lambda *a, **k: None
            bsapp.capture = lambda *a, **k: Image.new("RGB", (400, 500), (40, 40, 40))
            gui_cloud.read = lambda: None

            with gui_evidence.run("test-ams-set", {}, True):
                for spec, want_lbl in (("A1", "A1"), ("B2", "B2"), ("HT1", "HT1"), ("R5", "R5"), (0, "A1"), (1, "B2")):
                    r = d.ams_set(spec, dry_run=True)
                    self.assertTrue(r["dry_run"])
                    self.assertEqual(r["slot_label"], want_lbl)
                with self.assertRaises(bsapp.GuiError):
                    d.ams_set("D4", dry_run=True)
                with self.assertRaises(bsapp.GuiError):
                    d.ams_set(99, dry_run=True)
        finally:
            bsapp.Foreground, bsapp.click, bsapp.capture, gui_cloud.read = orig_fg, orig_click, orig_cap, orig_cloud

    def test_multi_plate_stride_and_non_256_3mf_loading(self):
        import zipfile
        from workspace import assembly, layout, plate_ops

        # Shared stride & center helpers
        self.assertEqual(layout.plate_stride_x([180.0, 180.0]), 216.0)
        self.assertEqual(layout.plate_stride_x([256.0, 256.0]), 307.2)
        self.assertEqual(layout.plate_stride_x([350.0, 320.0]), 420.0)
        self.assertEqual(layout.bed_center_xy([180.0, 180.0]), (90.0, 90.0))
        self.assertEqual(layout.bed_center_xy([256.0, 256.0]), (128.0, 128.0))
        self.assertEqual(layout.bed_center_xy([350.0, 320.0]), (175.0, 160.0))

        self.assertEqual(plate_ops._plate_grid_origin(2, bed_mm=(180.0, 180.0)), (216.0, 0.0))
        self.assertEqual(plate_ops._plate_grid_origin(2, bed_mm=(256.0, 256.0)), (307.2, 0.0))
        self.assertEqual(plate_ops._plate_grid_origin(2, bed_mm=(350.0, 320.0)), (420.0, 0.0))
        self.assertEqual(plate_ops._plate_grid_origin(4, bed_mm=(350.0, 320.0)), (0.0, 384.0))

        # Build a multi-plate A1 mini (180x180) 3MF with Plate 2 shifted by 216.0 mm and embedded printable_area
        def _box(x0, y0, z0, x1, y1, z1):
            v = [
                (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
                (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
            ]
            t = [
                (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
                (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
            ]
            return v, t

        with tempfile.TemporaryDirectory() as td:
            for label, bed, stride_x in (("a1_mini", (180.0, 180.0), 216.0), ("h2d", (350.0, 320.0), 420.0)):
                p3mf = os.path.join(td, f"{label}_multi.3mf")
                cx, cy = bed[0] / 2.0, bed[1] / 2.0
                v1, t1 = _box(-10, -10, 0, 10, 10, 10)
                assembly.write_assembly_3mf([
                    {"name": "P1Box", "vertices": v1, "triangles": t1},
                    {"name": "P2Box", "vertices": v1, "triangles": t1},
                ], p3mf)
                # Patch transforms & model_settings into 2 plates + printable_area
                with zipfile.ZipFile(p3mf, "r") as zin:
                    entries = {n: zin.read(n) for n in zin.namelist()}
                root_xml = entries["3D/3dmodel.model"].decode("utf-8")
                root_xml = root_xml.replace(
                    '<item objectid="1001" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>',
                    f'<item objectid="1001" transform="1 0 0 0 1 0 0 0 1 {cx:.3f} {cy:.3f} 0"/>',
                ).replace(
                    '<item objectid="1002" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>',
                    f'<item objectid="1002" transform="1 0 0 0 1 0 0 0 1 {stride_x + cx:.3f} {cy:.3f} 0"/>',
                )
                entries["3D/3dmodel.model"] = root_xml.encode("utf-8")
                ms_xml = entries["Metadata/model_settings.config"].decode("utf-8").replace(
                    "</config>",
                    '<plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value="Plate 1"/>'
                    '<model_instance><metadata key="object_id" value="1001"/><metadata key="instance_id" value="0"/></model_instance></plate>'
                    '<plate><metadata key="plater_id" value="2"/><metadata key="plater_name" value="Plate 2"/>'
                    '<model_instance><metadata key="object_id" value="1002"/><metadata key="instance_id" value="0"/></model_instance></plate>'
                    "</config>",
                )
                entries["Metadata/model_settings.config"] = ms_xml.encode("utf-8")
                cfg = json.loads(entries["Metadata/project_settings.config"])
                cfg["printable_area"] = ["0x0", f"{int(bed[0])}x0", f"{int(bed[0])}x{int(bed[1])}", f"0x{int(bed[1])}"]
                entries["Metadata/project_settings.config"] = json.dumps(cfg).encode("utf-8")
                with zipfile.ZipFile(p3mf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                    for k, data in entries.items():
                        zout.writestr(k, data)

                # Load plate 2 WITHOUT passing bed_mm -> must infer printable_area stride and center back at (cx, cy)!
                asm2 = assembly.load(p3mf, plate_num=2)
                self.assertEqual(len(asm2["parts"]), 1)
                self.assertAlmostEqual(asm2["parts"][0]["center"][0], cx, places=2)
                self.assertAlmostEqual(asm2["parts"][0]["center"][1], cy, places=2)

                # Verify PlateWorkingSession.move_parts_to_plate uses bed_mm stride
                sess = plate_ops.PlateWorkingSession(p3mf, work_root=os.path.join(td, f"work_{label}"))
                p1_parts = sess.get_plate_parts(1, bed_mm=bed)
                sess.move_parts_to_plate(1, [p1_parts[0]["id"]], 2, bed_mm=bed)
                sess.flush_to_disk(wait=True)
                asm2_after = assembly.load(sess.working_path, plate_num=2, bed_mm=bed)
                self.assertEqual(len(asm2_after["parts"]), 2)
                for pt in asm2_after["parts"]:
                    self.assertAlmostEqual(pt["center"][0], cx, places=2)
                    self.assertAlmostEqual(pt["center"][1], cy, places=2)


class Slice2OriginZHeightCacheRememberedPrinterTest(unittest.TestCase):
    """Slice 2: 3D origin, Z-height overflow, GPU LRU, printer-scoped caches, & remembered printer."""

    @staticmethod
    def _make_box(x0, y0, z0, x1, y1, z1):
        v = [
            (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
            (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
        ]
        t = [
            (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
            (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
            (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
        ]
        return v, t

    def _make_two_plate_3mf(self, path, tall_z_p1=200.0):
        import zipfile
        from workspace import assembly

        v1, t1 = self._make_box(-10, -10, 0, 10, 10, tall_z_p1)
        v2, t2 = self._make_box(-10, -10, 0, 10, 10, 40.0)
        assembly.write_assembly_3mf([
            {"name": "TallTower", "vertices": v1, "triangles": t1},
            {"name": "ShortBlock", "vertices": v2, "triangles": t2},
        ], path)
        with zipfile.ZipFile(path, "r") as zin:
            entries = {n: zin.read(n) for n in zin.namelist()}
        root_xml = entries["3D/3dmodel.model"].decode("utf-8")
        root_xml = root_xml.replace(
            '<item objectid="1001" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>',
            '<item objectid="1001" transform="1 0 0 0 1 0 0 0 1 90.000 90.000 0"/>',
        ).replace(
            '<item objectid="1002" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>',
            '<item objectid="1002" transform="1 0 0 0 1 0 0 0 1 397.200 90.000 0"/>',
        )
        entries["3D/3dmodel.model"] = root_xml.encode("utf-8")
        ms_xml = entries["Metadata/model_settings.config"].decode("utf-8").replace(
            "</config>",
            '<plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value="Plate 1"/>'
            '<model_instance><metadata key="object_id" value="1001"/><metadata key="instance_id" value="0"/></model_instance></plate>'
            '<plate><metadata key="plater_id" value="2"/><metadata key="plater_name" value="Plate 2"/>'
            '<model_instance><metadata key="object_id" value="1002"/><metadata key="instance_id" value="0"/></model_instance></plate>'
            "</config>",
        )
        entries["Metadata/model_settings.config"] = ms_xml.encode("utf-8")
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for k, data in entries.items():
                zout.writestr(k, data)

    def _make_multi_printer_hub(self, tmp_dir, persist_path=None):
        from workspace import server as ws_server

        http = _RecordingHttpClient(status_by_pnum={
            1: {"connected": False},
            2: {"connected": False},
            3: {"connected": False},
        }, plug_state="OFF")
        cfg_path = os.path.join(tmp_dir, "printers.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"printers": [
                {"id": "p1s", "name": "Studio P1S", "model": "P1S", "printer_num": 1},
                {"id": "a1mini", "name": "Desk A1 mini", "model": "A1 mini", "printer_num": 2},
                {"id": "h2d", "name": "Lab H2D", "model": "H2D", "printer_num": 3},
            ]}, fh)
        pr_list = printers.load_printers(cfg_path)
        hub = ws_server.WorkspaceHub(persist_path=persist_path)
        hub.printer_mgr = printers.PrinterManager(printers=pr_list, http_client=http)
        hub.orchestrator = print_pipeline.PrintOrchestrator(
            hub.printer_mgr,
            slice_runner=hub._execute_slice_request,
            persist_cb=lambda _snap: hub.save_session(strict=True),
            emit_cb=hub.broadcast,
        )
        return hub

    def test_z_overflow_python_and_js_client(self):
        import shutil
        import subprocess
        from workspace import layout

        tall_part = {
            "id": "p_tall",
            "object_id": "1001",
            "name": "TallTower",
            "bbox": [70.0, 70.0, 0.0, 110.0, 110.0, 200.0],
            "hull_2d": [[70.0, 70.0], [110.0, 70.0], [110.0, 110.0], [70.0, 110.0]],
        }
        # 200mm part on A1 mini (180mm Z limit) -> blocking z_overflow
        a1_viols = layout.detect_plate_violations(
            [tall_part], bed_mm=(180.0, 180.0), exclude_mm=(), max_z_mm=180.0, printer_model="A1 mini",
        )
        z_viols = [v for v in a1_viols if v.get("kind") == "z_overflow"]
        self.assertEqual(len(z_viols), 1)
        self.assertTrue(z_viols[0]["blocking"])
        self.assertFalse(z_viols[0]["autofix"])
        self.assertEqual(z_viols[0]["part_ids"], ["p_tall"])
        self.assertIn("180.0mm", z_viols[0]["detail"])
        self.assertIn("200.0mm", z_viols[0]["detail"])
        self.assertIn("A1 mini", z_viols[0]["detail"])

        # Same 200mm part on P1S (250mm Z limit) -> clean
        p1s_viols = layout.detect_plate_violations(
            [tall_part], bed_mm=(256.0, 256.0), exclude_mm=(0, 0, 18, 28), max_z_mm=250.0, printer_model="P1S",
        )
        self.assertEqual([v for v in p1s_viols if v.get("kind") == "z_overflow"], [])

        # JS client detector + buildPlateKey parity check via node or deno
        repo = pathlib.Path(__file__).resolve().parent.parent
        pv_url = (repo / "workspace/web/shared/plate_violations.js").as_uri()
        bc_url = (repo / "workspace/web/blob_cache.js").as_uri()
        js_script = (
            f"import {{ detectPlateViolationsClient }} from {json.dumps(pv_url)};\n"
            f"import {{ buildPlateKey }} from {json.dumps(bc_url)};\n"
            "const part = { id: 'p_tall', object_id: '1001', name: 'TallTower', "
            "bbox: [70, 70, 0, 110, 110, 200], hull_2d: [[70,70],[110,70],[110,110],[70,110]] };\n"
            "const vA1 = detectPlateViolationsClient([part], { bedMm: [180, 180], excludeMm: [], maxZMm: 180, printerModel: 'A1 mini' });\n"
            "const vP1 = detectPlateViolationsClient([part], { bedMm: [256, 256], excludeMm: [0,0,18,28], maxZMm: 250, printerModel: 'P1S' });\n"
            "const kP1 = buildPlateKey({ has_print_world: true, active_plate_id: 'pl1', plate: 1, print_file: 'a.3mf', print_sig: 's1', has_slice: true, slice_cache_key: 'ck', slice_version: 1, selected_printer_id: 'p1s', bed_mm: [256, 256] });\n"
            "const kA1 = buildPlateKey({ has_print_world: true, active_plate_id: 'pl1', plate: 1, print_file: 'a.3mf', print_sig: 's1', has_slice: true, slice_cache_key: 'ck', slice_version: 1, selected_printer_id: 'a1mini', bed_mm: [180, 180] });\n"
            "console.log(JSON.stringify({ vA1, vP1, kP1, kA1 }));\n"
        )
        runner = None
        if shutil.which("node"):
            runner = ["node", "--input-type=module", "-e", js_script]
        elif shutil.which("deno"):
            runner = ["deno", "eval", js_script]
        if runner:
            cp = subprocess.run(runner, capture_output=True, text=True, check=True)
            out = json.loads(cp.stdout.strip())
            self.assertEqual(len(out["vA1"]), 1)
            self.assertEqual(out["vA1"][0]["kind"], "z_overflow")
            self.assertTrue(out["vA1"][0]["blocking"])
            self.assertIn("180.0mm", out["vA1"][0]["detail"])
            self.assertEqual(out["vP1"], [])
            self.assertNotEqual(out["kP1"], out["kA1"])
            self.assertIn("a1mini", out["kA1"])
            self.assertIn("180x180", out["kA1"])

    def test_printer_scoped_slice_summaries_do_not_leak(self):
        with tempfile.TemporaryDirectory() as td:
            p3mf = os.path.join(td, "two_plate.3mf")
            self._make_two_plate_3mf(p3mf, tall_z_p1=40.0)
            hub = self._make_multi_printer_hub(td)
            st = hub.open_file(p3mf, world="print")
            p1_id = st["active_plate_id"]
            with hub.lock:
                pl = next(x for x in hub.plates if x["id"] == p1_id)
                pl["has_gcode"] = True
                hub.slice_summaries[(pl["file"], pl["plate_num"])] = {
                    "printer_model": "P1S",
                    "printer_id": "p1s",
                    "blocking_errors": [{
                        "id": "lint_1_OUTSIDE_BUILD_PLATE",
                        "kind": "OUTSIDE_BUILD_PLATE",
                        "blocking": True,
                        "title": "Stale P1S error",
                    }],
                }
                # On P1S, blocking error is visible
                p1s_errs = hub._get_slice_blocking_errors_locked(pl, printer_model="P1S")
                self.assertEqual(len(p1s_errs), 1)
                self.assertEqual(p1s_errs[0]["id"], "lint_1_OUTSIDE_BUILD_PLATE")
                # On A1 mini, stale P1S error MUST NOT leak even if summary dict is still present!
                a1_errs = hub._get_slice_blocking_errors_locked(pl, printer_model="A1 MINI")
                self.assertEqual(a1_errs, [])
                self.assertIsNone(hub._get_slice_summary_for_printer_locked(
                    pl["file"], pl["plate_num"], printer_model="A1 MINI", printer_id="a1mini",
                ))

    def test_remembered_printer_per_plate_project_persistence_and_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            p3mf = os.path.join(td, "remember_printer.3mf")
            persist = os.path.join(td, "session.json")
            self._make_two_plate_3mf(p3mf, tall_z_p1=200.0)

            hub = self._make_multi_printer_hub(td, persist_path=persist)
            st0 = hub.open_file(p3mf, world="print")
            self.assertEqual(len(st0["plates"]), 2)
            p1_id = st0["plates"][0]["id"]
            p2_id = st0["plates"][1]["id"]

            # On Plate 1 (200mm tall): default P1S has 0 z_overflow; selecting A1 mini triggers z_overflow & remembers a1mini
            self.assertEqual([v for v in hub.get_plate_violations(p1_id) if v["kind"] == "z_overflow"], [])
            res_a1 = hub.select_printer("a1mini", wake_new=False)
            self.assertEqual(res_a1["state"]["selected_printer_id"], "a1mini")
            self.assertEqual(res_a1["state"]["max_z_mm"], 180.0)
            p1_snap = next(p for p in res_a1["state"]["plates"] if p["id"] == p1_id)
            self.assertEqual(p1_snap["printer_id"], "a1mini")
            self.assertEqual(res_a1["state"]["projects"][0]["printer_id"], "a1mini")
            self.assertEqual(len([v for v in p1_snap["violations"] if v["kind"] == "z_overflow"]), 1)

            # Switch to Plate 2, select H2D -> Plate 2 remembers h2d while Plate 1 keeps a1mini
            hub.select_plate(p2_id)
            res_h2d = hub.select_printer("h2d", wake_new=False)
            self.assertEqual(res_h2d["state"]["selected_printer_id"], "h2d")
            self.assertEqual(res_h2d["state"]["bed_mm"], [350.0, 320.0])

            # Switch back to Plate 1 -> automatically switches workspace printer back to A1 mini!
            st_back_p1 = hub.select_plate(p1_id)
            self.assertEqual(st_back_p1["selected_printer_id"], "a1mini")
            self.assertEqual(st_back_p1["bed_mm"], [180.0, 180.0])
            self.assertEqual(st_back_p1["max_z_mm"], 180.0)

            # Switch back to Plate 2 -> automatically switches workspace printer back to H2D!
            st_back_p2 = hub.select_plate(p2_id)
            self.assertEqual(st_back_p2["selected_printer_id"], "h2d")
            self.assertEqual(st_back_p2["bed_mm"], [350.0, 320.0])

            # Persistence across session restart
            hub.save_session(strict=True)
            hub2 = self._make_multi_printer_hub(td, persist_path=persist)
            self.assertTrue(hub2.restore_session())
            st_restored = hub2.snapshot_state()
            self.assertEqual(st_restored["selected_printer_id"], "h2d")
            st_restored_p1 = hub2.select_plate(p1_id)
            self.assertEqual(st_restored_p1["selected_printer_id"], "a1mini")

            # Fallback when remembered printer ID no longer exists in printer_mgr
            with hub2.lock:
                pl2 = next(x for x in hub2.plates if x["id"] == p2_id)
                pl2["printer_id"] = "deleted-printer-999"
                proj_id = hub2._plate_project_id_locked(pl2)
                hub2.project_printers[proj_id] = "deleted-printer-999"
            st_missing = hub2.select_plate(p2_id)
            self.assertEqual(st_missing["selected_printer_id"], "a1mini")

            # Graceful handling if orchestrator.select_printer raises (e.g. active hardware lock)
            with hub2.lock:
                pl1 = next(x for x in hub2.plates if x["id"] == p1_id)
                pl1["printer_id"] = "h2d"
            orig_sel = hub2.orchestrator.select_printer
            hub2.orchestrator.select_printer = lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("active hardware print lock"))
            try:
                st_locked = hub2.select_plate(p1_id)
                self.assertEqual(st_locked["active_plate_id"], p1_id)
                self.assertEqual(st_locked["selected_printer_id"], "a1mini")
            finally:
                hub2.orchestrator.select_printer = orig_sel

    def test_frontend_slice2_static_invariants(self):
        repo = pathlib.Path(__file__).resolve().parent.parent
        se = (repo / "workspace/web/three/slice_engine.js").read_text(encoding="utf-8")
        self.assertNotIn("this.originOffset = { cx: 128.0, cy: 128.0, cz: 0.0 }", se)
        self.assertNotIn("pyMm >= 245", se)

        bp = (repo / "workspace/web/three/bambu_plate.js").read_text(encoding="utf-8")
        self.assertIn("_TEX_CACHE_MAX = 4", bp)
        self.assertIn("entry.map?.dispose()", bp)
        self.assertIn("entry.normalMap?.dispose()", bp)

        du = (repo / "workspace/web/dashboard_ui.js").read_text(encoding="utf-8")
        self.assertIn("buildPlateMode: true", du)
        self.assertIn("setBedDimensions", du)
        self.assertIn("setBedType", du)



